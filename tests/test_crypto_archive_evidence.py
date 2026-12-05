import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from market_learning import HISTORY_UNIVERSE,PERIOD
from research_archive import archive_bars,NAME
from crypto_archive_evidence import history_report_from_archive,archived_windows
from tests.test_market_learning import bars,BASE

class ArchiveEvidenceTests(unittest.TestCase):
    def test_extended_history_and_test_period_isolation(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            now=BASE+16*86400
            n=16*1440
            original={s:bars(now,n,slope=.0002) for s in HISTORY_UNIVERSE}
            # Archive writes are bounded per chunk, including history >14 days.
            for offset in range(0,n,1440):
                archive_bars(root,{s:rows[offset:offset+1440] for s,rows in original.items()},
                             'crypto_rolling_history',now=now)
            before=(root/NAME).read_bytes()
            a=history_report_from_archive(root,now)
            self.assertEqual(a['state'],'EVALUATED_RESEARCH_ONLY')
            self.assertGreater(a['coverage_days']['30'],a['coverage_days']['14'])
            self.assertGreater(a['span_days'],14)
            self.assertEqual(a['barrier_evaluation']['selection_basis'],'training_only')
            self.assertFalse(a['order_authority'])
            self.assertEqual(before,(root/NAME).read_bytes())
            cut=a['split_utc_epoch'][1]
            # Revisions seen later cannot replace the first archived version.
            changed={s:[{**b,'v':2} for b in rows if b['t']>=cut] for s,rows in original.items()}
            archive_bars(root,changed,'crypto_rolling_history',now=now+60)
            b=history_report_from_archive(root,now+60)
            self.assertEqual(a['dataset_sha256'],b['dataset_sha256'])
            self.assertEqual(a['learned_regimes'],b['learned_regimes'])
            self.assertEqual(a['partitions']['validation'],b['partitions']['validation'])

    def test_missing_path_zero_volume_and_memory_deferral(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);now=BASE+4*PERIOD
            data={s:bars(now,240,slope=.001) for s in HISTORY_UNIVERSE}
            for rows in data.values():
                for b in rows:
                    if b['t']==BASE+PERIOD:b['v']=0
            del data[HISTORY_UNIVERSE[0]][120+35]
            archive_bars(root,data,'crypto_rolling_history',now=now)
            by,r=archived_windows(root,now)
            self.assertGreater(sum(x['zero_volume_paths'] for x in r['coverage'].values()),0)
            self.assertFalse(r['order_authority'])
            empty,blocked=archived_windows(root,now,memory_ok=lambda:False)
            self.assertEqual(empty,{})
            self.assertEqual(blocked['state'],'ARCHIVE_DEFERRED')
