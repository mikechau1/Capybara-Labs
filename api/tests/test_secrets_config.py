"""Card M5-03: the secrets scan's allowlists can't quietly switch the scan off.

Checked with gitleaks 8.30.1 (#53 review): a top-level [[allowlists]] entry with `paths` skips
those files for every rule, whatever its `condition`, so a real token in a UI test would pass.
Allowlists belong on the one rule they're for, and must need every criterion they list (AND).
"""

import tomllib

from tests.conftest import REPO_ROOT

CONFIG = tomllib.loads((REPO_ROOT / ".gitleaks.toml").read_text(encoding="utf-8"))


def test_no_top_level_allowlist_skips_files_for_every_rule():
    for entry in [*CONFIG.get("allowlists", []), CONFIG.get("allowlist") or {}]:
        assert "paths" not in entry, entry.get("description", entry)


def test_a_rule_allowlist_with_several_criteria_needs_all_of_them():
    for rule in CONFIG.get("rules", []):
        for entry in rule.get("allowlists", []):
            criteria = [k for k in ("paths", "regexes", "stopwords", "commits") if entry.get(k)]
            if len(criteria) > 1:
                assert entry.get("condition") == "AND", (rule["id"], criteria)
