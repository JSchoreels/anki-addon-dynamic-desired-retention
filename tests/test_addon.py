from __future__ import annotations

import logging
from types import SimpleNamespace

import aqt
from anki.scheduler_pb2 import SchedulingStates

import dynamic_desired_retention.addon as addon_module
from dynamic_desired_retention.addon import DynamicDesiredRetentionAddon
from dynamic_desired_retention.config import FieldRule, FieldThreshold, GradeRule, Rule
from dynamic_desired_retention.grade_state_adjuster import _review_stability
from dynamic_desired_retention.matcher import (
    DesiredRetentionMatch,
    DesiredRetentionMatcher,
)


class FakeDecks:
    def config_dict_for_deck_id(self, deck_id: int) -> dict:
        return {"rev": {"maxIvl": 36500}}


class FakeScheduler:
    def __init__(self) -> None:
        self.calls = []

    def get_scheduling_states(
        self, card_id: int, desired_retention_override: float | None = None
    ) -> SchedulingStates:
        self.calls.append((card_id, desired_retention_override))
        states = _states_with_again_review()
        if desired_retention_override == 0.99:
            states.again.normal.review.scheduled_days = 1
        return states


class FakeCollection:
    decks = FakeDecks()

    def __init__(self) -> None:
        self.sched = FakeScheduler()

    def build_search_string(self, *nodes: str, joiner: str = "AND") -> str:
        return f" {joiner} ".join(nodes)

    def find_cards(self, query: str, order: bool = False) -> list[int]:
        return [123] if query == "note:Japanese AND cid:123" else []

    def fsrs_interval_at_retrievability(
        self, card_id: int, stability: float, desired_retention: float
    ) -> float:
        return 1 if desired_retention == 0.99 else 4


class FakeReviewer:
    def __init__(self) -> None:
        self.mw = type("MainWindow", (), {"col": FakeCollection()})()
        self.card = FakeCard()
        self._v3 = type("V3", (), {"states": _states_with_again_review()})()
        self._desired_retention_override = None
        self._desired_retention_override_is_final = False


class FakeCard:
    id = 123

    def current_deck_id(self) -> int:
        return 1

    def note(self) -> object:
        return FakeNote()


class FakeNote:
    id = 456

    def note_type(self) -> dict[str, str]:
        return {"name": "Japanese"}

    def __getitem__(self, field: str) -> str:
        if field == "Frequency":
            return "999"
        raise KeyError(field)


def test_addon_updates_answer_button_state_for_absolute_grade_rule() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher(
        [Rule("note:Japanese", 0.6)],
        [],
        logger,
        grade_rules=[GradeRule("again", "absolute", 0.9)],
    )
    reviewer = FakeReviewer()

    returned_states = addon.update_scheduling_states(
        reviewer._v3.states, reviewer, reviewer.card
    )

    assert returned_states is reviewer._v3.states
    assert reviewer._v3.states.again.normal.review.scheduled_days == 1


def test_rwkv_curve_keeps_its_intervals_and_stores_the_grade_target(
    monkeypatch,
) -> None:
    addon = DynamicDesiredRetentionAddon(
        module="test", logger=logging.getLogger("test")
    )
    addon._grade_rules = [GradeRule("easy", "absolute", 0.8)]
    reviewer = FakeReviewer()
    reviewer._desired_retention_override = 0.6
    reviewer._desired_retention_override_is_final = False
    for grade, days in (("again", 1), ("hard", 5), ("good", 10), ("easy", 20)):
        state = getattr(reviewer._v3.states, grade).normal.review
        state.scheduled_days = days
        state.memory_state.stability = 10
    monkeypatch.setattr(
        aqt,
        "rwkv_scheduler",
        SimpleNamespace(
            current_reviewer_curve_grade_retentions=lambda *_: {"easy": 0.8}
        ),
        raising=False,
    )

    updated = addon.update_scheduling_states(
        reviewer._v3.states, reviewer, reviewer.card
    )

    assert [
        getattr(updated, grade).normal.review.scheduled_days
        for grade in ("again", "hard", "good", "easy")
    ] == [1, 5, 10, 20]
    addon.update_answer_desired_retention((True, 4), reviewer, reviewer.card)
    assert reviewer._desired_retention_override == 0.8
    assert reviewer._desired_retention_override_is_final is True


def test_rwkv_curve_uses_applied_relative_target_without_a_review_override(
    monkeypatch,
) -> None:
    addon = DynamicDesiredRetentionAddon(
        module="test", logger=logging.getLogger("test")
    )
    addon._grade_rules = [GradeRule("easy", "relative", 0.5)]
    reviewer = FakeReviewer()
    reviewer._desired_retention_override_is_final = False
    reviewer._v3.states.easy.normal.review.scheduled_days = 20
    monkeypatch.setattr(
        aqt,
        "rwkv_scheduler",
        SimpleNamespace(
            current_reviewer_curve_grade_retentions=lambda *_: {"easy": 0.875}
        ),
        raising=False,
    )

    addon.update_scheduling_states(reviewer._v3.states, reviewer, reviewer.card)
    addon.update_answer_desired_retention((True, 4), reviewer, reviewer.card)

    assert reviewer._desired_retention_override == 0.875
    assert reviewer._desired_retention_override_is_final is True


def test_rwkv_curve_still_applies_field_interval_bounds(monkeypatch) -> None:
    addon = DynamicDesiredRetentionAddon(
        module="test", logger=logging.getLogger("test")
    )
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._field_rule_interval_bounds_enabled = True
    addon._matcher = DesiredRetentionMatcher(
        [],
        [
            FieldRule(
                note_type="Japanese",
                field="Frequency",
                value_type="number",
                thresholds=[FieldThreshold("1000", 0.9, minimum_interval=10)],
            )
        ],
        logging.getLogger("test"),
    )
    reviewer = FakeReviewer()
    reviewer._v3.states.good.normal.review.scheduled_days = 20
    reviewer._v3.states.good.normal.review.memory_state.stability = 10
    monkeypatch.setattr(
        aqt,
        "rwkv_scheduler",
        SimpleNamespace(
            current_reviewer_curve_grade_retentions=lambda *_: {"again": 0.99}
        ),
        raising=False,
    )

    updated = addon.update_scheduling_states(
        reviewer._v3.states, reviewer, reviewer.card
    )

    assert updated.again.normal.review.scheduled_days == 10
    assert updated.good.normal.review.scheduled_days == 20


def test_rwkv_grade_retentions_only_include_resolved_grade_rules() -> None:
    addon = DynamicDesiredRetentionAddon(
        module="test", logger=logging.getLogger("test")
    )
    addon._grade_rules = [
        GradeRule("again", "relative", 0.5),
        GradeRule("easy", "absolute", 0.8),
    ]

    assert addon.review_grade_retentions(current_desired_retention=0.6) == {
        "again": 0.8,
        "easy": 0.8,
    }
    assert addon.review_grade_retentions(current_desired_retention=None) == {
        "easy": 0.8
    }


def test_config_update_reloads_before_notifying_rwkv(monkeypatch) -> None:
    events: list[str] = []
    addon = DynamicDesiredRetentionAddon(
        module="test",
        logger=logging.getLogger("test"),
    )
    monkeypatch.setattr(addon, "_reload_config", lambda: events.append("reload"))
    monkeypatch.setattr(
        addon_module,
        "_notify_rwkv_dynamic_desired_retention_changed",
        lambda logger: events.append("notify"),
    )

    addon._on_config_updated()

    assert events == ["reload", "notify"]


def test_rwkv_notification_is_optional_for_older_anki(monkeypatch) -> None:
    monkeypatch.setattr(addon_module, "mw", SimpleNamespace())
    monkeypatch.setattr(aqt, "rwkv_scheduler", SimpleNamespace())

    addon_module._notify_rwkv_dynamic_desired_retention_changed(
        logging.getLogger("test")
    )


def test_addon_recomputes_answer_state_with_core_dynamic_dr() -> None:
    class DynamicAdrDecks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict:
            return {
                "rev": {"maxIvl": 36500},
                "fsrsDynamicDesiredRetentionEnabled": True,
            }

    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher(
        [Rule("note:Japanese", 0.6)],
        [],
        logger,
        grade_rules=[GradeRule("again", "absolute", 0.99)],
    )
    reviewer = FakeReviewer()
    reviewer.mw.col.decks = DynamicAdrDecks()

    returned_states = addon.update_scheduling_states(
        reviewer._v3.states, reviewer, reviewer.card
    )

    assert returned_states is reviewer._v3.states
    assert reviewer._v3.states.again.normal.review.scheduled_days == 1
    assert (123, 0.99) in reviewer.mw.col.sched.calls


def test_addon_respects_absolute_grade_rule_with_core_dynamic_dr_and_field_rule() -> (
    None
):
    class DynamicAdrDecks:
        def config_dict_for_deck_id(self, deck_id: int) -> dict:
            return {
                "rev": {"maxIvl": 36500},
                "fsrsDynamicDesiredRetentionEnabled": True,
            }

    class DynamicAdrScheduler:
        def __init__(self) -> None:
            self.calls = []

        def get_scheduling_states(
            self, card_id: int, desired_retention_override: float | None = None
        ) -> object:
            self.calls.append((card_id, desired_retention_override))
            states = _states_with_again_review()
            states.again.normal.review.scheduled_days = 9
            states.hard.normal.review.scheduled_days = 6
            states.hard.normal.review.memory_state.stability = 10
            return SimpleNamespace(
                dynamic_desired_retentions=[0.5, 0.6, 0.7, 0.8],
                again=states.again,
                hard=states.hard,
            )

    class DynamicAdrCollection(FakeCollection):
        def __init__(self) -> None:
            self.decks = DynamicAdrDecks()
            self.sched = DynamicAdrScheduler()

        def fsrs_interval_at_retrievability(
            self, card_id: int, stability: float, desired_retention: float
        ) -> float:
            return 2 if desired_retention == 0.95 else 8

    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    grade_rules = [GradeRule("again", "absolute", 0.95)]
    addon._grade_rules = grade_rules
    addon._matcher = DesiredRetentionMatcher(
        [],
        [
            FieldRule(
                note_type="Japanese",
                field="Frequency",
                value_type="number",
                thresholds=[FieldThreshold("1000", 0.6)],
            )
        ],
        logger,
        grade_rules=grade_rules,
    )
    reviewer = FakeReviewer()
    reviewer.mw.col = DynamicAdrCollection()
    reviewer._v3.states.hard.normal.review.scheduled_days = 4
    reviewer._v3.states.hard.normal.review.memory_state.stability = 10

    returned_states = addon.update_scheduling_states(
        reviewer._v3.states, reviewer, reviewer.card
    )

    assert returned_states is reviewer._v3.states
    assert reviewer._v3.states.again.normal.review.scheduled_days == 2
    assert reviewer._v3.states.hard.normal.review.scheduled_days == 6
    assert (123, 0.95) in reviewer.mw.col.sched.calls


def test_addon_updates_answer_override_for_grade_rule() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher(
        [Rule("note:Japanese", 0.6)],
        [],
        logger,
        grade_rules=[GradeRule("again", "absolute", 0.99)],
    )
    reviewer = FakeReviewer()
    addon.update_scheduling_states(reviewer._v3.states, reviewer, reviewer.card)

    returned_answer = addon.update_answer_desired_retention(
        (True, 1), reviewer, reviewer.card
    )

    assert returned_answer == (True, 1)
    assert reviewer._desired_retention_override == 0.99
    assert reviewer._desired_retention_override_is_final is True


def test_grade_without_adjustable_interval_is_not_marked_final() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher([], [], logger, grade_rules=addon._grade_rules)
    reviewer = FakeReviewer()
    reviewer._v3.states.again.normal.review.ClearField("memory_state")

    addon.update_scheduling_states(reviewer._v3.states, reviewer, reviewer.card)
    addon.update_answer_desired_retention((True, 1), reviewer, reviewer.card)

    assert reviewer._desired_retention_override == 0.99
    assert reviewer._desired_retention_override_is_final is False


def test_native_grade_without_interval_api_keeps_native_mapping() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher([], [], logger, grade_rules=addon._grade_rules)
    reviewer = FakeReviewer()
    reviewer.mw.col.decks = SimpleNamespace(
        config_dict_for_deck_id=lambda _: {"fsrsDynamicDesiredRetentionEnabled": True}
    )
    source_states = _states_with_again_review()
    source_states.dynamic_desired_retentions.extend([0.84] * 4)
    reviewer.mw.col.sched.get_scheduling_states = lambda *args, **kwargs: source_states
    reviewer.mw.col.fsrs_interval_at_retrievability = None

    addon.update_scheduling_states(reviewer._v3.states, reviewer, reviewer.card)
    addon.update_answer_desired_retention((True, 1), reviewer, reviewer.card)

    assert reviewer._desired_retention_override == 0.99
    assert reviewer._desired_retention_override_is_final is False


def test_adjusted_grade_is_not_reused_for_a_different_card() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher([], [], logger, grade_rules=addon._grade_rules)
    reviewer = FakeReviewer()
    addon.update_scheduling_states(reviewer._v3.states, reviewer, reviewer.card)
    next_card = FakeCard()
    next_card.id = 456

    addon.update_answer_desired_retention((True, 1), reviewer, next_card)

    assert reviewer._desired_retention_override_is_final is False


def test_grade_modified_after_the_hook_is_not_marked_final() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher([], [], logger, grade_rules=addon._grade_rules)
    reviewer = FakeReviewer()
    addon.update_scheduling_states(reviewer._v3.states, reviewer, reviewer.card)
    reviewer._v3.states.again.normal.review.scheduled_days += 1

    addon.update_answer_desired_retention((True, 1), reviewer, reviewer.card)

    assert reviewer._desired_retention_override_is_final is False


def test_answer_without_a_grade_rule_keeps_the_base_override() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher(
        [Rule("note:Japanese", 0.6)], [], logger, grade_rules=addon._grade_rules
    )
    reviewer = FakeReviewer()

    addon.update_answer_desired_retention((True, 3), reviewer, reviewer.card)

    assert reviewer._desired_retention_override == 0.6
    assert reviewer._desired_retention_override_is_final is False


def test_answer_still_works_with_older_reviewers() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = [GradeRule("again", "absolute", 0.99)]
    addon._matcher = DesiredRetentionMatcher([], [], logger, grade_rules=addon._grade_rules)
    reviewer = FakeReviewer()
    del reviewer._desired_retention_override_is_final

    addon.update_answer_desired_retention((True, 1), reviewer, reviewer.card)

    assert reviewer._desired_retention_override == 0.99
    assert not hasattr(reviewer, "_desired_retention_override_is_final")


def test_addon_clamps_answer_button_state_for_field_slice_interval_bounds() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._field_rule_interval_bounds_enabled = True
    addon._matcher = DesiredRetentionMatcher(
        [],
        [
            FieldRule(
                note_type="Japanese",
                field="Frequency",
                value_type="number",
                thresholds=[
                    FieldThreshold("1000", 0.9, minimum_interval=10),
                ],
            )
        ],
        logger,
    )
    reviewer = FakeReviewer()

    returned_states = addon.update_scheduling_states(
        reviewer._v3.states, reviewer, reviewer.card
    )

    assert returned_states is reviewer._v3.states
    assert reviewer._v3.states.again.normal.review.scheduled_days == 10


def test_review_stability_prefers_internal_stability() -> None:
    memory_state = type(
        "MemoryState",
        (),
        {"stability": 4, "stability_internal": 12},
    )()
    review_state = type("ReviewState", (), {"memory_state": memory_state})()

    assert _review_stability(review_state) == 12


def test_addon_adds_dynamic_dr_card_info_rows(monkeypatch) -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._matcher = DesiredRetentionMatcher(
        [Rule("note:Japanese", 0.6)],
        [],
        logger,
    )
    rows = []

    monkeypatch.setattr(
        addon_module,
        "mw",
        SimpleNamespace(col=FakeCollection()),
    )

    addon.add_card_info_rows(rows, FakeCard())

    assert [(row.label, row.value) for row in rows] == [
        ("Dynamic DR", "0.60"),
        ("Dynamic DR Match", "search: note:Japanese"),
    ]


def test_addon_adds_dynamic_adr_card_info_row(monkeypatch) -> None:
    class DynamicAdrScheduler:
        def __init__(self) -> None:
            self.calls = []

        def get_scheduling_states(
            self, card_id: int, desired_retention_override: float | None = None
        ) -> object:
            self.calls.append((card_id, desired_retention_override))
            return SimpleNamespace(
                dynamic_desired_retentions=[0.7, 0.8, 0.9, 0.95],
            )

    class DynamicAdrCollection(FakeCollection):
        def __init__(self) -> None:
            self.sched = DynamicAdrScheduler()

    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._matcher = DesiredRetentionMatcher(
        [Rule("note:Japanese", 0.6)],
        [],
        logger,
    )
    collection = DynamicAdrCollection()
    rows = []

    monkeypatch.setattr(
        addon_module,
        "mw",
        SimpleNamespace(col=collection),
    )

    addon.add_card_info_rows(rows, FakeCard())

    assert [(row.label, row.value) for row in rows] == [
        ("Dynamic DR", "0.60"),
        ("Dynamic DR Match", "search: note:Japanese"),
        (
            "Dynamic DR Scheduling",
            "60.00% -> Again 70.00%, Hard 80.00%, Good 90.00%, Easy 95.00%",
        ),
    ]
    assert collection.sched.calls == [(123, 0.6)]


def test_addon_adds_grade_rule_card_info_row_with_dynamic_adr_and_field_rule(
    monkeypatch,
) -> None:
    class DynamicAdrScheduler:
        def __init__(self) -> None:
            self.calls = []

        def get_scheduling_states(
            self, card_id: int, desired_retention_override: float | None = None
        ) -> object:
            self.calls.append((card_id, desired_retention_override))
            return SimpleNamespace(
                dynamic_desired_retentions=[0.7, 0.8, 0.9, 0.95],
            )

    class DynamicAdrCollection(FakeCollection):
        def __init__(self) -> None:
            self.sched = DynamicAdrScheduler()

    logger = logging.getLogger("test")
    grade_rules = [GradeRule("again", "absolute", 0.95)]
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._grade_rules = grade_rules
    addon._matcher = DesiredRetentionMatcher(
        [],
        [
            FieldRule(
                note_type="Japanese",
                field="Frequency",
                value_type="number",
                thresholds=[FieldThreshold("1000", 0.6)],
            )
        ],
        logger,
        grade_rules=grade_rules,
    )
    collection = DynamicAdrCollection()
    rows = []

    monkeypatch.setattr(
        addon_module,
        "mw",
        SimpleNamespace(col=collection),
    )

    addon.add_card_info_rows(rows, FakeCard())

    assert [(row.label, row.value) for row in rows] == [
        ("Dynamic DR", "0.60"),
        (
            "Dynamic DR Match",
            "field: Japanese.Frequency: value 999; matched slice <= 1000.00",
        ),
        ("Dynamic DR Grade Rules", "Again 95.00%"),
        (
            "Dynamic DR Scheduling",
            "60.00% -> Again 70.00%, Hard 80.00%, Good 90.00%, Easy 95.00%",
        ),
    ]
    assert collection.sched.calls == [(123, 0.6)]


def test_addon_adds_fixed_dr_card_info_row_for_custom_dynamic_dr_fallback(
    monkeypatch,
) -> None:
    class FixedDrFallbackScheduler:
        def get_scheduling_states(
            self, card_id: int, desired_retention_override: float | None = None
        ) -> object:
            return SimpleNamespace(
                dynamic_desired_retention_enabled=True,
                dynamic_desired_retentions=[],
            )

    class FixedDrFallbackCollection(FakeCollection):
        def __init__(self) -> None:
            self.sched = FixedDrFallbackScheduler()

    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._matcher = DesiredRetentionMatcher(
        [Rule("note:Japanese", 0.6)],
        [],
        logger,
    )
    rows = []

    monkeypatch.setattr(
        addon_module,
        "mw",
        SimpleNamespace(col=FixedDrFallbackCollection()),
    )

    addon.add_card_info_rows(rows, FakeCard())

    assert [(row.label, row.value) for row in rows] == [
        ("Dynamic DR", "0.60"),
        ("Dynamic DR Match", "search: note:Japanese"),
        ("Dynamic DR Scheduling", "60.00% -> fixed FSRS DR"),
    ]


def test_addon_bulk_effective_desired_retention_info() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._matcher = DesiredRetentionMatcher(
        [],
        [
            FieldRule(
                note_type="Japanese",
                field="Frequency",
                value_type="number",
                thresholds=[FieldThreshold("1000", 0.9, minimum_interval=2)],
            )
        ],
        logger,
    )
    cards = [FakeCard()]

    results = addon.effective_desired_retention_info_for_cards(
        collection=FakeCollection(),
        cards=cards,
        current_desired_retentions={123: 0.7},
    )

    assert results[123].desired_retention == 0.9
    assert results[123].minimum_interval == 2


def test_addon_card_id_effective_desired_retention_info() -> None:
    logger = logging.getLogger("test")
    addon = DynamicDesiredRetentionAddon(module="test", logger=logger)
    addon._matcher = DesiredRetentionMatcher(
        [],
        [
            FieldRule(
                note_type="Japanese",
                field="Frequency",
                value_type="number",
                thresholds=[FieldThreshold("1000", 0.9, minimum_interval=2)],
            )
        ],
        logger,
    )

    class CardCollection(FakeCollection):
        def get_card(self, card_id: int) -> FakeCard:
            if card_id != 123:
                raise LookupError(f"card {card_id} was deleted")
            return FakeCard()

    results = addon.effective_desired_retention_info_for_card_ids(
        collection=CardCollection(),
        card_ids=[123, 456],
        current_desired_retentions={123: 0.7, 456: 0.8},
    )

    assert results[123].desired_retention == 0.9
    assert results[123].minimum_interval == 2
    assert results[456].desired_retention == 0.8


def test_bulk_matches_are_cached_only_for_the_current_review_session(
    monkeypatch,
) -> None:
    collection = FakeCollection()
    window = SimpleNamespace(col=collection, state="review")
    monkeypatch.setattr(addon_module, "mw", window)
    addon = DynamicDesiredRetentionAddon(
        module="test", logger=logging.getLogger("test")
    )
    addon._cache_matches_during_review = True

    class Matcher:
        def __init__(self) -> None:
            self.calls: list[list[int]] = []
            self.matches = {1: DesiredRetentionMatch(0.6, "search", "first")}

        def base_desired_retention_matches_for_card_ids(self, *, collection, card_ids):
            assert collection is window.col
            self.calls.append(list(card_ids))
            return {cid: self.matches[cid] for cid in card_ids if cid in self.matches}

        def base_desired_retention_match_for_card(self, *, collection, card):
            return self.matches.get(card.id)

    matcher = Matcher()
    addon._matcher = matcher
    first = addon.effective_desired_retention_info_for_card_ids(
        collection=collection,
        card_ids=[1, 2],
        current_desired_retentions={1: 0.9, 2: 0.8},
    )
    assert (first[1].desired_retention, first[2].desired_retention) == (0.6, 0.8)
    matcher.matches = {
        1: DesiredRetentionMatch(0.4, "search", "changed"),
        2: DesiredRetentionMatch(0.5, "search", "changed"),
    }
    cached = addon.effective_desired_retention_info_for_card_ids(
        collection=collection,
        card_ids=[1, 2],
        current_desired_retentions={1: 0.9, 2: 0.85},
    )
    assert (cached[1].desired_retention, cached[2].desired_retention) == (0.6, 0.85)
    assert matcher.calls == [[1, 2]]
    matcher.matches[3] = DesiredRetentionMatch(0.7, "search", "new card")
    added = addon.effective_desired_retention_info_for_card_ids(
        collection=collection,
        card_ids=[1, 2, 3],
        current_desired_retentions={1: 0.9, 2: 0.8, 3: 0.9},
    )
    assert added[3].desired_retention == 0.7
    assert matcher.calls == [[1, 2], [3]]
    single = addon.effective_desired_retention_info(
        collection=collection, card=SimpleNamespace(id=1), current_desired_retention=0.9
    )
    assert single.desired_retention == 0.4

    addon._on_state_will_change("overview", "review")
    addon._on_state_will_change("review", "overview")
    refreshed = addon.effective_desired_retention_info_for_card_ids(
        collection=collection,
        card_ids=[1, 2],
        current_desired_retentions={1: 0.9, 2: 0.8},
    )
    assert (refreshed[1].desired_retention, refreshed[2].desired_retention) == (
        0.4,
        0.5,
    )
    assert matcher.calls == [[1, 2], [3], [1, 2]]

    addon._cache_matches_during_review = False
    addon.effective_desired_retention_info_for_card_ids(
        collection=collection, card_ids=[1], current_desired_retentions={1: 0.9}
    )
    assert matcher.calls == [[1, 2], [3], [1, 2], [1]]


def test_in_flight_match_cannot_fill_the_next_session_cache(monkeypatch) -> None:
    collection = FakeCollection()
    monkeypatch.setattr(
        addon_module, "mw", SimpleNamespace(col=collection, state="review")
    )
    addon = DynamicDesiredRetentionAddon(
        module="test", logger=logging.getLogger("test")
    )
    addon._cache_matches_during_review = True

    class Matcher:
        def base_desired_retention_matches_for_card_ids(self, *, collection, card_ids):
            addon._on_state_will_change("overview", "review")
            return {1: DesiredRetentionMatch(0.6, "search", "old session")}

    addon._matcher = Matcher()
    addon.effective_desired_retention_info_for_card_ids(
        collection=collection, card_ids=[1], current_desired_retentions={1: 0.9}
    )
    assert addon._review_matches == {}


def test_reloading_config_applies_review_cache_setting_and_clears_matches(
    monkeypatch,
) -> None:
    config = {"rules": [], "cache_matches_during_review": False}
    manager = SimpleNamespace(getConfig=lambda module: config)
    monkeypatch.setattr(addon_module, "mw", SimpleNamespace(addonManager=manager))
    addon = DynamicDesiredRetentionAddon(
        module="test", logger=logging.getLogger("test")
    )
    addon._review_matches[1] = DesiredRetentionMatch(0.6, "search", "old")
    addon._reload_config()
    assert not addon._cache_matches_during_review
    assert addon._review_matches == {}

    config.pop("cache_matches_during_review")
    addon._reload_config()
    assert addon._cache_matches_during_review


def test_setup_registers_review_session_cache_reset(monkeypatch) -> None:
    hooks = SimpleNamespace(
        state_will_change=[],
        reviewer_will_compute_desired_retention=[],
        reviewer_will_update_scheduling_states=[],
        reviewer_will_answer_card=[],
        card_info_will_add_rows=[],
    )
    manager = SimpleNamespace(
        getConfig=lambda module: {"rules": []},
        setConfigUpdatedAction=lambda module, callback: None,
    )
    monkeypatch.setattr(addon_module, "gui_hooks", hooks)
    monkeypatch.setattr(addon_module, "mw", SimpleNamespace(addonManager=manager))
    monkeypatch.setattr(
        addon_module, "set_desired_retention_provider", lambda provider: None
    )
    addon = DynamicDesiredRetentionAddon(
        module="test", logger=logging.getLogger("test")
    )
    monkeypatch.setattr(addon, "_add_tools_menu_entry", lambda: None)
    addon.setup()
    addon._review_matches[1] = DesiredRetentionMatch(0.6, "search", "old session")
    hooks.state_will_change[0]("review", "overview")
    assert addon._review_matches == {}


def _states_with_again_review() -> SchedulingStates:
    states = SchedulingStates()
    states.again.normal.review.scheduled_days = 4
    states.again.normal.review.memory_state.stability = 10
    return states
