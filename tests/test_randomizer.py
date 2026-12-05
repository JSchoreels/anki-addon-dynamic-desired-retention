from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from dynamic_desired_retention.addon import DynamicDesiredRetentionAddon
from dynamic_desired_retention.randomizer import (
    RandomizerSettings,
    interval_factor,
    load_randomizer_settings,
    randomize,
    randomized_retention,
)

LOGGER = logging.getLogger("test")
ON = RandomizerSettings(enabled=True, rate=0.1, max_factor=2.0)


def _selected_card(settings: RandomizerSettings = ON) -> SimpleNamespace:
    for card_id in range(10_000):
        if interval_factor(card_id, 3, settings) is not None:
            return SimpleNamespace(id=card_id, reps=3, did=1, odid=0)
    raise AssertionError("no selected card")


def _unselected_card() -> SimpleNamespace:
    for card_id in range(10_000):
        if interval_factor(card_id, 3, ON) is None:
            return SimpleNamespace(id=card_id, reps=3, did=1, odid=0)
    raise AssertionError("no unselected card")


def test_disabled_is_identity() -> None:
    card = SimpleNamespace(id=1, reps=1)
    assert interval_factor(1, 1, RandomizerSettings(rate=1.0)) is None
    assert randomize(0.9, card, 1, RandomizerSettings(rate=0.1), LOGGER) == 0.9
    assert randomize(None, card, 1, ON, LOGGER) is None


def test_draw_is_deterministic_and_depends_on_reps() -> None:
    settings = RandomizerSettings(enabled=True, rate=1.0)
    assert interval_factor(5, 2, settings) == interval_factor(5, 2, settings)
    factors = {interval_factor(5, reps, settings) for reps in range(50)}
    assert len(factors) > 40


def test_selection_share_matches_rate() -> None:
    settings = RandomizerSettings(enabled=True, rate=0.05)
    selected = sum(interval_factor(i, 7, settings) is not None for i in range(20_000))
    assert 0.04 < selected / 20_000 < 0.06


def test_factors_stay_within_bounds() -> None:
    settings = RandomizerSettings(enabled=True, rate=1.0, max_factor=3.0)
    factors = [interval_factor(i, 1, settings) for i in range(5_000)]
    assert all(f is not None and 1 / 3 <= f <= 3 for f in factors)
    assert min(factors) < 0.5 and max(factors) > 2


def test_retention_follows_factor() -> None:
    assert randomized_retention(0.9, 1.0) == pytest.approx(0.9)
    assert randomized_retention(0.9, 2.0) < 0.9
    assert randomized_retention(0.9, 0.5) > 0.9
    assert randomized_retention(0.9, 1000.0) == 0.5
    assert randomized_retention(0.98, 0.001) == 0.99


def test_settings_validation() -> None:
    assert load_randomizer_settings({}, LOGGER) == RandomizerSettings()
    assert load_randomizer_settings(
        {"randomizer": {"enabled": True, "rate": 0.05, "max_factor": 3}}, LOGGER
    ) == RandomizerSettings(True, 0.05, 3.0)
    loaded = load_randomizer_settings(
        {"randomizer": {"enabled": True, "rate": 0.5, "max_factor": 0.5}}, LOGGER
    )
    assert loaded == RandomizerSettings(True, 0.02, 2.0)
    assert not load_randomizer_settings({"randomizer": {"enabled": "yes"}}, LOGGER).enabled


class _Decks:
    def config_dict_for_deck_id(self, deck_id: int) -> dict:
        return {"desiredRetention": 0.85}


def _addon(config: dict) -> DynamicDesiredRetentionAddon:
    addon = DynamicDesiredRetentionAddon(module="test", logger=LOGGER)
    addon._randomizer = load_randomizer_settings(config, LOGGER)
    return addon


def _effective(addon, card, current):
    collection = SimpleNamespace(decks=_Decks())
    return addon.effective_desired_retention(
        collection=collection, card=card, current_desired_retention=current
    )


def test_addon_randomizes_selected_card_and_falls_back_to_preset() -> None:
    addon = _addon({"randomizer": {"enabled": True, "rate": 0.1}})
    card = _selected_card()
    addon._matcher.desired_retention_for_card = lambda **kwargs: kwargs[
        "current_desired_retention"
    ]
    assert _effective(addon, card, 0.9) != 0.9
    from_preset = _effective(addon, card, None)
    assert from_preset is not None and from_preset != 0.85


def test_addon_leaves_unselected_card_unchanged() -> None:
    addon = _addon({"randomizer": {"enabled": True, "rate": 0.1}})
    card = _unselected_card()
    addon._matcher.desired_retention_for_card = lambda **kwargs: kwargs[
        "current_desired_retention"
    ]
    assert _effective(addon, card, 0.9) == 0.9
    assert _effective(addon, card, None) is None


def test_reviewer_hook_matches_provider_after_answer() -> None:
    addon = _addon({"randomizer": {"enabled": True, "rate": 0.1}})
    addon._matcher.desired_retention_for_card = lambda **kwargs: kwargs[
        "current_desired_retention"
    ]
    addon._matcher.base_desired_retention_matches_for_cards = lambda **kwargs: {}
    collection = SimpleNamespace(decks=_Decks())
    reviewer = SimpleNamespace(mw=SimpleNamespace(col=collection))
    card = next(
        c
        for c in (SimpleNamespace(id=i, reps=3, did=1, odid=0) for i in range(10_000))
        if interval_factor(c.id, 4, ON) is not None
    )
    after = SimpleNamespace(id=card.id, reps=4, did=1, odid=0)
    info = addon.effective_desired_retention_info_for_cards(
        collection=collection, cards=[after], current_desired_retentions={card.id: 0.9}
    )
    hook = addon.compute_desired_retention(0.9, reviewer, card)
    assert hook == info[card.id].desired_retention != 0.9


class _Db:
    def __init__(self, cards: list[SimpleNamespace]) -> None:
        self.rows = [(c.id, c.reps, c.did, c.odid) for c in cards]
        self.queries = 0

    def all(self, sql: str) -> list[tuple[int, int, int, int]]:
        self.queries += 1
        return self.rows


def test_card_id_provider_reads_reps_in_bulk() -> None:
    card = _selected_card()
    other = _unselected_card()
    for config, expected_queries in (
        ({"randomizer": {"enabled": True, "rate": 0.1}}, 1),
        ({}, 0),
    ):
        addon = _addon(config)
        addon._matcher.base_desired_retention_matches_for_cards = lambda **kwargs: {}
        addon._matcher.base_desired_retention_matches_for_card_ids = lambda **kwargs: {}
        db = _Db([card, other])
        collection = SimpleNamespace(decks=_Decks(), db=db)
        current = {card.id: 0.9, other.id: 0.9}
        by_id = addon.effective_desired_retention_info_for_card_ids(
            collection=collection,
            card_ids=[card.id, other.id],
            current_desired_retentions=current,
        )
        by_card = addon.effective_desired_retention_info_for_cards(
            collection=collection, cards=[card, other], current_desired_retentions=current
        )
        assert by_id == by_card
        assert by_id[other.id].desired_retention == 0.9
        assert (by_id[card.id].desired_retention != 0.9) == bool(expected_queries)
        assert db.queries == expected_queries
