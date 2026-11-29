import unittest

from scripts.benchmark_syntax_feedback import paired_comparison


class PairedStudyTests(unittest.TestCase):
    def test_two_sided_discordant_counts_match_the_original_paired_table(self):
        pairs = [(True, True)] * 12 + [(True, False)] * 7 + [(False, True)] * 3 + [(False, False)] * 21
        value = paired_comparison([{"old_agent_fixed": a, "result": "succeeded" if b else "failed"}
                                   for a, b in pairs])
        self.assertEqual((value["old_only"], value["new_only"], value["pairs"]), (7, 3, 43))
        self.assertEqual(value["mcnemar_exact_two_sided"], 0.34375)

    def test_no_disagreement_gives_unit_probability(self):
        self.assertEqual(paired_comparison([])["mcnemar_exact_two_sided"], 1)
