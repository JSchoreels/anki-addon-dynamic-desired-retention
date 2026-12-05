from __future__ import annotations

import hashlib
from dataclasses import dataclass
from logging import Logger
from typing import Any

# FSRS-6 default decay, used to convert an interval factor into a retention.
REFERENCE_DECAY = 0.1542
MIN_RETENTION = 0.5
MAX_RETENTION = 0.99
MAX_RATE = 0.1
MAX_FACTOR_LIMIT = 4.0


@dataclass(frozen=True)
class RandomizerSettings:
    enabled: bool = False
    rate: float = 0.02
    max_factor: float = 2.0


def load_randomizer_settings(
    config: dict[str, Any] | None, logger: Logger
) -> RandomizerSettings:
    raw = config.get("randomizer") if config else None
    if raw is None:
        return RandomizerSettings()
    if not isinstance(raw, dict):
        logger.warning("ignored config: randomizer must be an object")
        return RandomizerSettings()
    defaults = RandomizerSettings()
    enabled = raw.get("enabled", defaults.enabled)
    if not isinstance(enabled, bool):
        logger.warning("ignored config: randomizer.enabled must be a boolean")
        enabled = defaults.enabled
    return RandomizerSettings(
        enabled=enabled,
        rate=_number(raw, "rate", 0.0, MAX_RATE, defaults.rate, logger),
        max_factor=_number(raw, "max_factor", 1.0, MAX_FACTOR_LIMIT, defaults.max_factor, logger),
    )


def _number(
    raw: dict[str, Any], key: str, low: float, high: float, default: float, logger: Logger
) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        logger.warning("ignored config: randomizer.%s must be between %s and %s", key, low, high)
        return default
    return float(value)


def interval_factor(card_id: int, reps: int, settings: RandomizerSettings) -> float | None:
    """Return the interval multiplier for this answer, or None if not selected.

    The draw is per answer (`reps` changes after each answer), stable until the
    next answer (RWKV-Instant re-scores its queues many times), and follows the
    card through sync and undo with nothing stored. `card_id` decorrelates cards
    that share the same `reps`.
    """
    if not settings.enabled:
        return None
    digest = hashlib.sha256(f"{card_id}:{reps}".encode()).digest()
    u1 = int.from_bytes(digest[:8], "big") / 2**64
    u2 = int.from_bytes(digest[8:16], "big") / 2**64
    if u1 >= settings.rate:
        return None
    return settings.max_factor ** (2 * u2 - 1)  # log-uniform on [1/a, a]


def randomized_retention(retention: float, factor: float) -> float:
    """Retention reached at `factor` times the interval the usual one gives.

    Uses the FSRS power forgetting curve with `REFERENCE_DECAY`, which makes
    the result independent of stability. It is approximate for other decays
    and for RWKV curves.
    """
    d = REFERENCE_DECAY
    result = (1 + factor * (retention ** (-1 / d) - 1)) ** (-d)
    return min(MAX_RETENTION, max(MIN_RETENTION, result))


def randomize(
    retention: float | None,
    card: Any,
    reps: int,
    settings: RandomizerSettings,
    logger: Logger,
) -> float | None:
    if retention is None or not settings.enabled:
        return retention
    factor = interval_factor(card.id, reps, settings)
    if factor is None:
        return retention
    new = randomized_retention(retention, factor)
    logger.debug(
        "randomized card %s reps %s: factor %.3f, retention %.4f -> %.4f",
        card.id, reps, factor, retention, new,
    )
    return new
