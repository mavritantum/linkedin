import copy
import json
import unittest
from pathlib import Path
from linkedin_harness.core import audit, contains, draft, lint, metrics_summary, recommend


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.p = json.loads(Path('examples/profile.json').read_text())

    def test_empty_profile_has_no_credit(self):
        self.assertEqual(audit({})['score'], 0)

    def test_keyword_boundaries(self):
        self.assertFalse(contains('JavaScript', 'Java'))
        self.assertTrue(contains('Python, C++ and .NET', 'C++'))
        self.assertTrue(contains('Python, C++ and .NET', '.NET'))

    def test_unverified_and_private_facts_blocked(self):
        for verified, publishable in [(False, True), (True, False), (False, False)]:
            self.p['facts'][0].update(verified=verified, publishable=publishable)
            with self.assertRaises(ValueError):
                draft(self.p, ['example-1'])

    def test_unknown_fact_blocked(self):
        with self.assertRaises(ValueError):
            draft(self.p, ['made-up'])

    def test_draft_preserves_exact_fact_and_requires_comment_context(self):
        self.p['facts'][0].update(verified=True, publishable=True)
        result = draft(self.p, ['example-1'])
        self.assertEqual(result['seed'], self.p['facts'][0]['text'])
        self.assertFalse(result['published'])
        with self.assertRaises(ValueError):
            draft(self.p, ['example-1'], 'comment')

    def test_invalid_boolean_is_not_truthy_approval(self):
        self.p['facts'][0]['verified'] = 'false'
        with self.assertRaises(ValueError):
            audit(self.p)

    def test_duplicate_ids(self):
        self.p['facts'].append(copy.deepcopy(self.p['facts'][0]))
        with self.assertRaises(ValueError):
            audit(self.p)

    def test_zero_denominator_and_invalid_metrics(self):
        self.assertIsNone(metrics_summary([])['qualified_share'])
        row = {'week': '2026-11-02', 'inbound': 1, 'qualified_inbound': 2, 'screens': 0}
        with self.assertRaises(ValueError):
            metrics_summary([row])
        row['qualified_inbound'] = 1
        with self.assertRaises(ValueError):
            metrics_summary([row, row])
        row['week'] = '2026-11-03'
        with self.assertRaises(ValueError):
            metrics_summary([row])

    def test_profile_gaps_precede_posting(self):
        self.assertTrue(all(a['type'] == 'profile' for a in recommend({})['actions']))

    def test_recent_post_not_recommended_again(self):
        self.p['facts'][0]['verified'] = True
        self.p['target_keywords'] = ['Python']
        result = recommend(self.p, state={'last_post': '2026-11-17'}, today='2026-11-18')
        self.assertNotIn('post_optional', [a['type'] for a in result['actions']])
        with self.assertRaises(ValueError):
            recommend(self.p, state={'last_post': '2026-11-19'}, today='2026-11-18')

    def test_recent_results_not_hidden_by_historical_success(self):
        self.p['facts'][0]['verified'] = True
        self.p['target_keywords'] = ['Python']
        rows = [
            {'week': '2026-10-26', 'inbound': 10, 'qualified_inbound': 8, 'screens': 0},
            {'week': '2026-11-02', 'inbound': 1, 'qualified_inbound': 0, 'screens': 0},
            {'week': '2026-11-09', 'inbound': 0, 'qualified_inbound': 0, 'screens': 0},
        ]
        result = recommend(self.p, rows, today='2026-11-18')
        self.assertEqual(result['actions'][0]['type'], 'targeting_review')
        self.assertEqual(result['metrics']['qualified_inbound'], 8)

    def test_lint_both_languages(self):
        self.assertEqual(len(lint('Важно отметить: leverage.')['issues']), 2)


if __name__ == '__main__':
    unittest.main()
