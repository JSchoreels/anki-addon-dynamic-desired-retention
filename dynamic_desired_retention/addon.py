from __future__ import annotations

from collections.abc import Mapping, Sequence
from logging import Logger
from types import SimpleNamespace
from typing import Any

from aqt import gui_hooks, mw
from aqt.addons import AddonManager
from aqt.qt import QAction, qconnect

from .api import EffectiveDesiredRetention, set_desired_retention_provider
from .config import (
    FieldRule,
    GradeRule,
    Rule,
    load_field_rules,
    load_grade_rules,
    load_rules,
)
from .grade_rules import GRADE_LABELS, Grade, apply_grade_rule, grade_from_ease
from .grade_state_adjuster import (
    apply_grade_rules_to_scheduling_states,
    apply_interval_bounds_to_scheduling_states,
)
from .matcher import DesiredRetentionMatch, DesiredRetentionMatcher
from .native_scheduler import (
    apply_grade_rules_with_scheduler_states,
    core_dynamic_desired_retention_enabled,
)
from .synced_rules import (
    MISSING,
    UNAVAILABLE,
    backup_local_rules,
    local_config_with_rules,
    read_rules,
    write_rules,
)
from .randomizer import (
    RandomizerSettings,
    interval_factor,
    load_randomizer_settings,
    randomize,
)
from .ui import RulesTableDialog


class DynamicDesiredRetentionAddon:
    def __init__(self, *, module: str, logger: Logger) -> None:
        self._module = module
        self._logger = logger
        self._rules: list[Rule] = []
        self._field_rules: list[FieldRule] = []
        self._grade_rules: list[GradeRule] = []
        self._field_rule_interval_bounds_enabled = False
        self._randomizer = RandomizerSettings()
        self._matcher = DesiredRetentionMatcher([], [], logger)
        self._cache_matches_during_review = False
        self._review_matches: dict[int, DesiredRetentionMatch | None] = {}
        self._rules_action: QAction | None = None
        self._local_rules_pending = False

    def setup(self) -> None:
        self._reload_config()
        set_desired_retention_provider(self)
        if mw is not None:
            mw.addonManager.setConfigUpdatedAction(self._module, self._on_config_updated)
            self._add_tools_menu_entry()
        for hook_name, callback in (
            ("profile_did_open", self._on_profile_opened),
            ("sync_did_finish", self._on_sync_finished),
        ):
            hook = getattr(gui_hooks, hook_name, None)
            if hook is not None:
                hook.append(callback)
        gui_hooks.state_will_change.append(self._on_state_will_change)
        gui_hooks.reviewer_will_compute_desired_retention.append(
            self.compute_desired_retention
        )
        scheduling_states_hook = getattr(
            gui_hooks, "reviewer_will_update_scheduling_states", None
        )
        if scheduling_states_hook is not None:
            scheduling_states_hook.append(self.update_scheduling_states)
        elif self._grade_rules or self._field_rule_interval_bounds_enabled:
            self._logger.warning(
                "grade rules and field interval bounds require reviewer_will_update_scheduling_states"
            )
        answer_hook = getattr(gui_hooks, "reviewer_will_answer_card", None)
        if answer_hook is not None:
            answer_hook.append(self.update_answer_desired_retention)
        card_info_hook = getattr(gui_hooks, "card_info_will_add_rows", None)
        if card_info_hook is not None:
            card_info_hook.append(self.add_card_info_rows)

    def compute_desired_retention(
        self, desired_retention: float | None, reviewer: Any, card: Any
    ) -> float | None:
        collection = reviewer.mw.col
        # The card is about to be answered: its reps is still n, but RWKV-Instant
        # and FSRS Helper score the same waiting period with reps n + 1.
        return self._randomize(
            collection,
            card,
            self._matcher.desired_retention_for_card(
                collection=collection,
                card=card,
                current_desired_retention=desired_retention,
                answer_grade=None,
            ),
            reps_offset=1,
        )

    def effective_desired_retention(
        self,
        *,
        collection: Any,
        card: Any,
        current_desired_retention: float | None,
        answer_grade: Grade | None = None,
    ) -> float | None:
        return self._randomize(
            collection,
            card,
            self._matcher.desired_retention_for_card(
                collection=collection,
                card=card,
                current_desired_retention=current_desired_retention,
                answer_grade=answer_grade,
            ),
        )

    def review_grade_retentions(
        self, *, current_desired_retention: float | None
    ) -> dict[str, float]:
        targets: dict[str, float] = {}
        for rule in self._grade_rules:
            target = apply_grade_rule(
                desired_retention=current_desired_retention,
                grade=rule.grade,
                grade_rules=self._grade_rules,
                logger=self._logger,
            )
            if target is not None:
                targets[rule.grade] = target
        return targets

    def effective_desired_retention_info(
        self,
        *,
        collection: Any,
        card: Any,
        current_desired_retention: float | None,
        answer_grade: Grade | None = None,
    ) -> EffectiveDesiredRetention:
        base_match = self._matcher.base_desired_retention_match_for_card(
            collection=collection,
            card=card,
        )
        desired_retention = (
            base_match.desired_retention
            if base_match is not None
            else current_desired_retention
        )
        adjusted_desired_retention = apply_grade_rule(
            desired_retention=desired_retention,
            grade=answer_grade,
            grade_rules=self._grade_rules,
            logger=self._logger,
        )
        return EffectiveDesiredRetention(
            desired_retention=self._randomize(
                collection, card, adjusted_desired_retention
            ),
            minimum_interval=(
                base_match.minimum_interval if base_match is not None else None
            ),
            maximum_interval=(
                base_match.maximum_interval if base_match is not None else None
            ),
        )

    def effective_desired_retention_info_for_cards(
        self,
        *,
        collection: Any,
        cards: Sequence[Any],
        current_desired_retentions: Mapping[int, float | None],
        answer_grades: Mapping[int, Grade | None] | None = None,
    ) -> dict[int, EffectiveDesiredRetention]:
        base_matches = self._matcher.base_desired_retention_matches_for_cards(
            collection=collection,
            cards=cards,
        )
        return self._effective_desired_retention_infos(
            collection,
            {card.id: card for card in cards},
            [card.id for card in cards],
            base_matches,
            current_desired_retentions,
            answer_grades,
        )

    def effective_desired_retention_info_for_card_ids(
        self,
        *,
        collection: Any,
        card_ids: Sequence[int],
        current_desired_retentions: Mapping[int, float | None],
        answer_grades: Mapping[int, Grade | None] | None = None,
    ) -> dict[int, EffectiveDesiredRetention]:
        base_matches = self._base_matches_for_card_ids(collection, card_ids)
        return self._effective_desired_retention_infos(
            collection,
            self._randomizer_cards(collection, card_ids),
            card_ids,
            base_matches,
            current_desired_retentions,
            answer_grades,
        )

    def _base_matches_for_card_ids(
        self, collection: Any, card_ids: Sequence[int]
    ) -> dict[int, DesiredRetentionMatch]:
        if not (
            self._cache_matches_during_review
            and mw is not None
            and getattr(mw, "col", None) is collection
            and getattr(mw, "state", None) == "review"
        ):
            return self._matcher.base_desired_retention_matches_for_card_ids(
                collection=collection, card_ids=card_ids
            )

        # Keep a reference to this session's cache: an in-flight calculation
        # cannot populate a new session's cache after a state/config change.
        cached = self._review_matches
        missing = list(dict.fromkeys(cid for cid in card_ids if cid not in cached))
        if missing:
            matches = self._matcher.base_desired_retention_matches_for_card_ids(
                collection=collection, card_ids=missing
            )
            cached.update({cid: matches.get(cid) for cid in missing})
        return {
            cid: match for cid in card_ids if (match := cached.get(cid)) is not None
        }

    def _on_state_will_change(self, new_state: str, old_state: str) -> None:
        if (new_state == "review") != (old_state == "review"):
            self._review_matches = {}

    def _randomizer_cards(
        self, collection: Any, card_ids: Sequence[int]
    ) -> dict[int, Any]:
        """Read what the randomizer needs (reps, decks) in one query.

        RWKV-Instant passes only card ids; without `reps` the randomizer would
        skip every card it scores in bulk.
        """
        if not self._randomizer.enabled or not card_ids:
            return {}
        try:
            ids = "(" + ",".join(str(int(card_id)) for card_id in card_ids) + ")"
            return {
                card_id: SimpleNamespace(id=card_id, reps=reps, did=did, odid=odid)
                for card_id, reps, did, odid in collection.db.all(
                    f"select id, reps, did, odid from cards where id in {ids}"
                )
            }
        except Exception:
            self._logger.warning(
                "randomizer skipped: could not read card reps", exc_info=True
            )
            return {}

    def _effective_desired_retention_infos(
        self,
        collection: Any,
        cards_by_id: Mapping[int, Any],
        card_ids: Sequence[int],
        base_matches: Mapping[int, DesiredRetentionMatch],
        current_desired_retentions: Mapping[int, float | None],
        answer_grades: Mapping[int, Grade | None] | None,
    ) -> dict[int, EffectiveDesiredRetention]:
        answer_grades = answer_grades or {}
        results: dict[int, EffectiveDesiredRetention] = {}
        for card_id in card_ids:
            base_match = base_matches.get(card_id)
            desired_retention = (
                base_match.desired_retention
                if base_match is not None
                else current_desired_retentions.get(card_id)
            )
            adjusted_desired_retention = apply_grade_rule(
                desired_retention=desired_retention,
                grade=answer_grades.get(card_id),
                grade_rules=self._grade_rules,
                logger=self._logger,
            )
            card = cards_by_id.get(card_id)
            if card is not None:
                adjusted_desired_retention = self._randomize(
                    collection, card, adjusted_desired_retention
                )
            results[card_id] = EffectiveDesiredRetention(
                desired_retention=adjusted_desired_retention,
                minimum_interval=(
                    base_match.minimum_interval if base_match is not None else None
                ),
                maximum_interval=(
                    base_match.maximum_interval if base_match is not None else None
                ),
            )
        return results

    def _randomize(
        self, collection: Any, card: Any, retention: float | None, reps_offset: int = 0
    ) -> float | None:
        settings = self._randomizer
        reps = card.reps + reps_offset if settings.enabled else 0
        if not settings.enabled or interval_factor(card.id, reps, settings) is None:
            return retention
        if retention is None:
            retention = _preset_retention(collection, card)
        return randomize(retention, card, reps, settings, self._logger)

    def update_scheduling_states(self, states: Any, reviewer: Any, card: Any) -> Any:
        applied_grade_targets: dict[Grade, float] = {}
        applied_grade_states: dict[Grade, bytes] = {}
        reviewer._dynamic_dr_applied_grade_targets = (
            card.id, applied_grade_targets, applied_grade_states
        )
        if not self._grade_rules and not self._field_rule_interval_bounds_enabled:
            return states

        collection = getattr(getattr(reviewer, "mw", None), "col", None)
        if collection is None:
            return states

        base_match = None
        if self._field_rule_interval_bounds_enabled:
            base_match = self._matcher.base_desired_retention_match_for_card(
                collection=collection,
                card=card,
            )

        override = getattr(reviewer, "_desired_retention_override", None)
        base_desired_retention = override
        if base_desired_retention is None and base_match is not None:
            base_desired_retention = base_match.desired_retention
        if base_desired_retention is None and self._grade_rules:
            base_desired_retention = self._matcher.base_desired_retention_for_card(
                collection=collection,
                card=card,
                current_desired_retention=None,
            )
        if override is None:
            base_desired_retention = self._randomize(
                collection, card, base_desired_retention, reps_offset=1
            )

        changed = False
        curve_grade_targets = _current_rwkv_curve_grade_retentions(reviewer, card)
        if curve_grade_targets is not None:
            applied_grade_targets.update(curve_grade_targets)
        elif self._grade_rules:
            if core_dynamic_desired_retention_enabled(
                collection=collection,
                card=card,
                logger=self._logger,
            ):
                changed = apply_grade_rules_with_scheduler_states(
                    collection=collection,
                    card=card,
                    states=states,
                    base_desired_retention=base_desired_retention,
                    grade_rules=self._grade_rules,
                    applied_grade_targets=applied_grade_targets,
                    logger=self._logger,
                )
            else:
                changed = apply_grade_rules_to_scheduling_states(
                    collection=collection,
                    card=card,
                    states=states,
                    base_desired_retention=base_desired_retention,
                    grade_rules=self._grade_rules,
                    applied_grade_targets=applied_grade_targets,
                    logger=self._logger,
                )
        if base_match is not None:
            changed = (
                apply_interval_bounds_to_scheduling_states(
                    states=states,
                    minimum_interval=base_match.minimum_interval,
                    maximum_interval=base_match.maximum_interval,
                )
                or changed
            )

        for grade in applied_grade_targets:
            state = getattr(states, grade, None)
            serialize = getattr(state, "SerializeToString", None)
            if callable(serialize):
                applied_grade_states[grade] = serialize()

        if changed:
            self._logger.debug(
                "applied dynamic desired retention scheduling state changes for card %s",
                card.id,
            )
        return states

    def update_answer_desired_retention(
        self, answer: tuple[bool, int], reviewer: Any, card: Any
    ) -> tuple[bool, int]:
        proceed, ease = answer
        if not proceed or not self._grade_rules:
            return answer

        grade = grade_from_ease(ease)
        if grade is None:
            return answer

        collection = getattr(getattr(reviewer, "mw", None), "col", None)
        if collection is None:
            return answer

        applied_card, applied_targets, applied_states = getattr(
            reviewer, "_dynamic_dr_applied_grade_targets", (None, {}, {})
        )
        desired_retention = (
            applied_targets.get(grade) if applied_card == card.id else None
        )
        if desired_retention is None:
            base_desired_retention = getattr(
                reviewer, "_desired_retention_override", None
            )
            if base_desired_retention is None:
                base_desired_retention = self._matcher.base_desired_retention_for_card(
                    collection=collection,
                    card=card,
                    current_desired_retention=None,
                )
                base_desired_retention = self._randomize(
                    collection, card, base_desired_retention, reps_offset=1
                )

            desired_retention = apply_grade_rule(
                desired_retention=base_desired_retention,
                grade=grade,
                grade_rules=self._grade_rules,
                logger=self._logger,
            )
        if desired_retention is not None:
            reviewer._desired_retention_override = desired_retention
            # Mark a target final only when it was applied to this card's
            # scheduling state. Otherwise native Dynamic DR may still own it.
            if hasattr(reviewer, "_desired_retention_override_is_final"):
                states = getattr(getattr(reviewer, "_v3", None), "states", None)
                serialize = getattr(
                    getattr(states, grade, None), "SerializeToString", None
                )
                reviewer._desired_retention_override_is_final = (
                    applied_card == card.id
                    and applied_targets.get(grade) == desired_retention
                    and callable(serialize)
                    and applied_states.get(grade) == serialize()
                )
        return answer

    def add_card_info_rows(self, rows: list[Any], card: Any) -> None:
        if mw is None or mw.col is None:
            return

        match = self._matcher.base_desired_retention_match_for_card(
            collection=mw.col,
            card=card,
        )
        if match is None:
            return

        rows.append(
            _card_info_row(
                label="Dynamic DR",
                value=f"{match.desired_retention:.2f}",
            )
        )
        rows.append(
            _card_info_row(
                label="Dynamic DR Match",
                value=f"{match.source}: {match.details}",
            )
        )
        grade_rules_value = _card_info_grade_rules_value(
            desired_retention=match.desired_retention,
            grade_rules=self._grade_rules,
            logger=self._logger,
        )
        if grade_rules_value is not None:
            rows.append(
                _card_info_row(
                    label="Dynamic DR Grade Rules",
                    value=grade_rules_value,
                )
            )
        adr_mapping = _card_info_adr_mapping_value(
            collection=mw.col,
            card=card,
            desired_retention=match.desired_retention,
            logger=self._logger,
        )
        if adr_mapping is not None:
            rows.append(
                _card_info_row(
                    label="Dynamic DR Scheduling",
                    value=adr_mapping,
                )
            )

    def _on_config_updated(self, _config: Any = None) -> None:
        self._reload_config()
        collection = getattr(mw, "col", None) if mw is not None else None
        config = self._local_config()
        if collection is None:
            self._local_rules_pending = True
        else:
            self._local_rules_pending = False
            write_rules(collection, config, self._logger)
        _notify_rwkv_dynamic_desired_retention_changed(self._logger)

    def _on_profile_opened(self) -> None:
        self._refresh_synced_rules()

    def _on_sync_finished(self) -> None:
        self._refresh_synced_rules()

    def _refresh_synced_rules(self) -> None:
        if mw is None or (collection := getattr(mw, "col", None)) is None:
            return
        local = self._local_config()
        synced = read_rules(collection, self._logger)
        if synced is UNAVAILABLE:
            self._reload_config()
            _notify_rwkv_dynamic_desired_retention_changed(self._logger)
            return
        if self._local_rules_pending:
            self._local_rules_pending = not write_rules(collection, local, self._logger)
        elif synced is MISSING:
            # The local add-on config may predate an unseen remote collection
            # config. Do not make the collection newer merely by opening it.
            pass
        else:
            assert isinstance(synced, dict)
            updated = local_config_with_rules(local, synced)
            if updated != local:
                if not backup_local_rules(mw.addonManager, self._module, local, self._logger):
                    # Use the synced rules for this profile but do not replace
                    # the user's local configuration if the backup failed.
                    self._reload_config(synced)
                    _notify_rwkv_dynamic_desired_retention_changed(self._logger)
                    return
                mw.addonManager.writeConfig(self._module, updated)
        self._reload_config()
        _notify_rwkv_dynamic_desired_retention_changed(self._logger)

    def _local_config(self) -> dict[str, Any]:
        if mw is None:
            return {}
        config = mw.addonManager.getConfig(self._module)
        return config if isinstance(config, dict) else {}

    def _reload_config(self, override: dict[str, Any] | None = None) -> None:
        config = override if override is not None else self._local_config()
        self._cache_matches_during_review = (
            config.get("cache_matches_during_review", True) is True
            if isinstance(config, dict)
            else True
        )
        self._review_matches = {}
        self._rules = load_rules(config, self._logger)
        self._field_rules = load_field_rules(config, self._logger)
        self._grade_rules = load_grade_rules(config, self._logger)
        self._randomizer = load_randomizer_settings(config, self._logger)
        self._field_rule_interval_bounds_enabled = _field_rules_have_interval_bounds(
            self._field_rules
        )
        self._matcher = DesiredRetentionMatcher(
            self._rules,
            self._field_rules,
            self._logger,
            grade_rules=self._grade_rules,
        )
        self._logger.info(
            "loaded %s search rules, %s field rules and %s grade rules",
            len(self._rules),
            len(self._field_rules),
            len(self._grade_rules),
        )

    def _add_tools_menu_entry(self) -> None:
        if self._rules_action is not None or mw is None:
            return
        self._rules_action = QAction("FSRS Dynamic Desired Retention Table", mw)
        qconnect(self._rules_action.triggered, self._open_rules_table)
        mw.form.menuTools.addAction(self._rules_action)

    def _open_rules_table(self) -> None:
        if mw is None:
            return
        self._logger.info("opening dynamic desired retention table")
        dialog = RulesTableDialog(
            parent=mw,
            addon_manager=mw.addonManager,
            module=self._module,
            rules=self._rules,
            field_rules=self._field_rules,
            grade_rules=self._grade_rules,
            collection=mw.col,
            logger=self._logger,
            on_saved=self._on_config_updated,
        )
        dialog.exec()


def setup() -> None:
    logger = AddonManager.get_logger(__name__)
    DynamicDesiredRetentionAddon(module=__name__, logger=logger).setup()


def _current_rwkv_curve_grade_retentions(
    reviewer: Any, card: Any
) -> dict[str, float] | None:
    try:
        from aqt import rwkv_scheduler
    except ImportError:
        return None
    resolve = getattr(rwkv_scheduler, "current_reviewer_curve_grade_retentions", None)
    if not callable(resolve):
        return None
    return resolve(reviewer, card)


def _notify_rwkv_dynamic_desired_retention_changed(logger: Logger) -> None:
    if mw is None:
        return

    try:
        from aqt import rwkv_scheduler
    except ImportError:
        return

    notify = getattr(rwkv_scheduler, "dynamic_desired_retention_did_change", None)
    if not callable(notify):
        return

    try:
        notify(mw)
    except Exception:
        logger.exception("failed to invalidate RWKV after Dynamic DR config update")


def _preset_retention(collection: Any, card: Any) -> float | None:
    try:
        config = collection.decks.config_dict_for_deck_id(card.odid or card.did)
        retention = config.get("desiredRetention")
    except Exception:
        return None
    valid = isinstance(retention, (int, float)) and 0 < retention < 1
    return float(retention) if valid else None


def _field_rules_have_interval_bounds(field_rules: list[FieldRule]) -> bool:
    for rule in field_rules:
        if (
            rule.minimum_retention_minimum_interval is not None
            or rule.minimum_retention_maximum_interval is not None
        ):
            return True
        if any(
            threshold.minimum_interval is not None
            or threshold.maximum_interval is not None
            for threshold in rule.thresholds
        ):
            return True
    return False


def _card_info_row(label: str, value: str) -> Any:
    try:
        from aqt.browser.card_info import CardInfoRow
    except ImportError:
        return SimpleNamespace(label=label, value=value)

    return CardInfoRow(label=label, value=value)


def _card_info_adr_mapping_value(
    *,
    collection: Any,
    card: Any,
    desired_retention: float,
    logger: Logger,
) -> str | None:
    scheduler = getattr(collection, "sched", None)
    get_scheduling_states = getattr(scheduler, "get_scheduling_states", None)
    if not callable(get_scheduling_states):
        logger.debug("Card Info ADR mapping skipped: scheduling-state API unavailable")
        return None

    try:
        states = get_scheduling_states(
            card.id,
            desired_retention_override=desired_retention,
        )
    except Exception:
        logger.debug(
            "Card Info ADR mapping skipped: scheduling-state read failed for card %s",
            getattr(card, "id", None),
            exc_info=True,
        )
        return None

    if not hasattr(states, "dynamic_desired_retentions"):
        return None

    retentions = list(getattr(states, "dynamic_desired_retentions"))
    requested = _format_retention_percent(desired_retention)
    if len(retentions) == 4:
        grade_parts = [
            f"{grade} {_format_retention_percent(retention)}"
            for grade, retention in zip(("Again", "Hard", "Good", "Easy"), retentions)
        ]
        return f"{requested} -> {', '.join(grade_parts)}"

    dynamic_desired_retention_enabled = bool(
        getattr(states, "dynamic_desired_retention_enabled", False)
    ) or core_dynamic_desired_retention_enabled(
        collection=collection,
        card=card,
        logger=logger,
    )
    if dynamic_desired_retention_enabled:
        return f"{requested} -> fixed FSRS DR"

    return None


def _card_info_grade_rules_value(
    *,
    desired_retention: float,
    grade_rules: list[GradeRule],
    logger: Logger,
) -> str | None:
    if not grade_rules:
        return None

    rules_by_grade = {rule.grade: rule for rule in grade_rules}
    grade_parts = []
    for grade, label in GRADE_LABELS.items():
        if grade not in rules_by_grade:
            continue

        adjusted_retention = apply_grade_rule(
            desired_retention=desired_retention,
            grade=grade,
            grade_rules=grade_rules,
            logger=logger,
        )
        if adjusted_retention is None:
            continue

        grade_parts.append(f"{label} {_format_retention_percent(adjusted_retention)}")

    if not grade_parts:
        return None
    return ", ".join(grade_parts)


def _format_retention_percent(value: float) -> str:
    return f"{value * 100:.2f}%"
