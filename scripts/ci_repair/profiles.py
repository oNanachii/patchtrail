"""Project-owned, fixed tests and source boundaries. Target code only runs in PatchTrail's container."""
import ast
from dataclasses import dataclass
import textwrap


@dataclass(frozen=True)
class Profile:
    path: str
    function: str
    class_name: str | None
    imports: str
    tests: str
    description: str
    failed_step: str


PROFILES = {
    "oNanachii/patchtrail": Profile(
        "patchtrail/resources.py", "active_runs", "ResourcePool", "",
        """import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from subject import active_runs


class ActiveRuns(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(active_runs(SimpleNamespace(services=[])), 0)

    def test_sum_all_registered_services(self):
        a, b = Mock(), Mock()
        a.store.count_runs.return_value = 3
        b.store.count_runs.return_value = 2
        self.assertEqual(active_runs(SimpleNamespace(services=[a, b])), 5)
        a.store.count_runs.assert_called_once_with(active=True)
        b.store.count_runs.assert_called_once_with(active=True)
""",
        "Restore the resource pool's count of active runs across its registered services.",
        "Python unit tests (temporary fixtures and mocked providers)",
    ),
    "oNanachii/text-classification-workbench": Profile(
        "textlab/comparison_analysis.py", "_quantile", None,
        "from collections.abc import Sequence\nimport math\n\n\n",
        """import unittest
from subject import _quantile


class Quantile(unittest.TestCase):
    def test_empty_and_single_value(self):
        self.assertIsNone(_quantile([], 0.95))
        self.assertEqual(_quantile([9.0], 0.95), 9.0)

    def test_unsorted_samples_and_linear_interpolation(self):
        self.assertAlmostEqual(_quantile([30.0, 10.0, 20.0], 0.95), 29.0)
        self.assertEqual(_quantile([2.0, 1.0, 4.0, 3.0], 0.5), 2.5)
""",
        "Restore the fixed linear-interpolation quantile used in the SMS comparison latency report.",
        "Python unit tests (temporary synthetic fixtures only)",
    ),
}


def locate(source, profile):
    nodes = ast.parse(source).body
    if profile.class_name:
        classes = [node for node in nodes if isinstance(node, ast.ClassDef) and node.name == profile.class_name]
        if len(classes) != 1:
            raise ValueError("Expected one registered class")
        nodes = classes[0].body
    found = [node for node in nodes if isinstance(node, ast.FunctionDef) and node.name == profile.function]
    if len(found) != 1 or found[0].decorator_list:
        raise ValueError("Registered function could not be located unambiguously")
    fn = found[0]
    lines = source.splitlines(keepends=True)
    before, block, after = ("".join(piece) for piece in (lines[:fn.lineno-1],
                                                         lines[fn.lineno-1:fn.end_lineno],
                                                         lines[fn.end_lineno:]))
    return before, textwrap.dedent(block), after


def project_source(source, profile):
    return profile.imports + locate(source, profile)[1]


def splice(source, replacement, profile):
    """Restore the verified function to its exact original module location."""
    before, original, after = locate(source, profile)
    if not replacement.startswith(profile.imports):
        raise ValueError("The fixed projection imports changed")
    body = replacement[len(profile.imports):]
    parsed = ast.parse(body)
    if len(parsed.body) != 1 or not isinstance(parsed.body[0], ast.FunctionDef):
        raise ValueError("Expected only the registered function")
    updated, old = parsed.body[0], ast.parse(original).body[0]
    updated.body, old.body = [], []
    if ast.dump(updated) != ast.dump(old):
        raise ValueError("The fixed function signature changed")
    patched = before + textwrap.indent(body.rstrip('\n') + '\n', '    ' if profile.class_name else '') + after
    compile(patched, profile.path, "exec", dont_inherit=True)
    return patched


def validate_source_delta(source, reference, profile):
    if source == reference:
        raise ValueError("No change in registered source")
    if splice(reference, project_source(source, profile), profile) != source:
        raise ValueError("Failed branch changes code outside the registered function")
