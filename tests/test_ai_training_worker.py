import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime,timezone
from unittest.mock import patch
from ai_training_worker import tick
from trading_intelligence_v6 import MODEL_FILE,VERSION
from memory_runtime import HEAVY_WORK_LOCK

NOW=1780000000
BUDGET={'small_research_allowed':True,'telemetry_allowed':False}
class TrainingWorkerTests(unittest.TestCase):
    def test_fresh_paper_only_and_no_order_or_storage_override(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            def status(paper):
                (root/'status.json').write_text(json.dumps({'paper':paper,'auth_ok':True,'last_update':datetime.fromtimestamp(NOW,timezone.utc).isoformat()}))
            status(False)
            self.assertEqual(tick(root,NOW)['state'],'PAPER_STATUS_UNAVAILABLE')
            status(True)
            with patch('ai_training_worker.disk_budget',return_value={'small_research_allowed':False}):
                self.assertEqual(tick(root,NOW)['state'],'STORAGE_DEFERRED')
            with patch('ai_training_worker.disk_budget',return_value=BUDGET),patch('ai_training_worker.admission',return_value=False):
                self.assertEqual(tick(root,NOW)['stage'],'before_history')
            with patch('ai_training_worker.disk_budget',return_value=BUDGET),patch('ai_training_worker.admission',return_value=True):
                r=tick(root,NOW)
                self.assertEqual(r['state'],'COMPLETED')
                model=json.loads((root/MODEL_FILE).read_text())
                self.assertFalse(model['order_authority'])
                self.assertEqual(model['trained_models'],0)
                self.assertEqual(model['version'],VERSION)
                self.assertEqual(tick(root,NOW+1)['state'],'CURRENT')
            self.assertFalse(HEAVY_WORK_LOCK.locked())
