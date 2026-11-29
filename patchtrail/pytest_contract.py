"""Test identities for operator-registered upstream regressions."""
from dataclasses import dataclass

from .check_profiles import build_check_command


@dataclass(frozen=True)
class PytestContract:
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]

    def __post_init__(self):
        nodes = self.fail_to_pass + self.pass_to_pass
        if not self.fail_to_pass or not self.pass_to_pass or any("::" not in node for node in nodes):
            raise ValueError("Both partitions must contain explicit pytest nodes")
        build_check_command("pytest", nodes)  # also checks selectors, duplicates and the product limit

    def as_dict(self):
        return {"fail_to_pass": list(self.fail_to_pass), "pass_to_pass": list(self.pass_to_pass)}

    def matches(self, check, *, repaired):
        expected = dict.fromkeys(self.pass_to_pass, "passed")
        expected.update(dict.fromkeys(self.fail_to_pass, "passed" if repaired else "failed"))
        footer = check.completion_report or {}
        printed = check.test_outcomes
        return (check.complete and check.tests_run == len(expected) and check.passed == repaired
                and footer.get("skipped") == 0 and footer.get("node_outcomes") == expected
                and len(printed) == len(expected) and {row["name"]: row["state"] for row in printed} == expected)
