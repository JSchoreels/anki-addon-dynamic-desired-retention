from __future__ import annotations

import logging
from types import SimpleNamespace

from dynamic_desired_retention.ui import RulesTableDialog


def test_saving_rules_keeps_the_review_cache_setting() -> None:
    saved = []
    manager = SimpleNamespace(
        getConfig=lambda module: {"rules": [], "cache_matches_during_review": False},
        writeConfig=lambda module, config: saved.append(config),
    )
    dialog = SimpleNamespace(
        _table_rows=list,
        _field_rules_editor=SimpleNamespace(field_rule_rows=list),
        _grade_rules_editor=SimpleNamespace(grade_rule_rows=list),
        _addon_manager=manager,
        _module="test",
        _logger=logging.getLogger("test"),
        _on_saved=lambda: None,
        accept=lambda: None,
    )
    RulesTableDialog._save(dialog)
    assert saved == [
        {
            "rules": [],
            "field_rules": [],
            "grade_rules": [],
            "cache_matches_during_review": False,
        }
    ]
