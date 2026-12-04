import unittest
from ai_knowledge import metadata,recommendations,library

class KnowledgeTests(unittest.TestCase):
    def test_reviewed_library(self):
        meta=metadata()
        self.assertEqual(meta['source_count'],50)
        self.assertEqual(meta['rule_count'],42)
        self.assertEqual(len(meta['sha256']),64)
        self.assertFalse(library()[0]['order_authority'])
        self.assertFalse(library()[0]['auto_promotion'])
    def test_contextual_rules(self):
        ids=lambda alerts:{r['id'] for r in recommendations(alerts)}
        self.assertIn('COST_STRESS',ids([]))
        self.assertNotIn('EXECUTION_RECONCILIATION',ids([]))
        self.assertIn('EXECUTION_RECONCILIATION',ids(['PNL_NOT_VERIFIED']))
        self.assertIn('ETF_INTRADAY',ids(['NO_MODEL_BEATS_BASELINE']))

    def test_expanded_knowledge_is_contextual_and_read_only(self):
        self.assertIn('AS_OF_MACRO',{r['id'] for r in recommendations([])})
        self.assertNotIn('PILOT_COHORT_COVERAGE',{r['id'] for r in recommendations([])})
        self.assertIn('PILOT_COHORT_COVERAGE',{r['id'] for r in recommendations(['AI_PILOT_NOT_READY'])})
        self.assertFalse(library()[0]['order_authority'])
