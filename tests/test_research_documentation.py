"""PAPER research documentation: bounded history, display and downloads."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask
from research_archive import append, archive_json, NAME
from research_routes import register_research


def report(stamp='2026-12-11T12:00:00+00:00'):
    return {'paper': True, 'mode': 'RESEARCH_ONLY', 'auto_promotion': False,
            'updated_at': stamp, 'symbols': {'BTC/USD': {'bars': 300,
            'state': 'WAIT_HISTORY', 'models': []}}}


class ResearchDocumentationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.app = Flask(__name__)

        def read(path, default):
            try:
                return json.loads(Path(path).read_text())
            except (OSError, ValueError):
                return default

        register_research(self.app, self.root, read, lambda: True)
        self.client = self.app.test_client()
        self.paper = patch.dict(os.environ, {'ALPACA_PAPER': 'true'})
        self.paper.start()
        self.addCleanup(self.paper.stop)

    def test_latest_download_recovers_from_archive_without_writing_cache(self):
        original = report()
        append(self.root, 'research_report', 'paper_research_results.json', original)
        self.assertFalse((self.root / 'paper_research_results.json').exists())
        response = self.client.get('/api/research/report')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), original)
        self.assertEqual(response.headers['X-Research-SHA256'],
                         hashlib.sha256(response.data).hexdigest())
        self.assertIn('attachment;', response.headers['Content-Disposition'])
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertFalse((self.root / 'paper_research_results.json').exists())

    def test_history_is_bounded_scoped_and_individually_downloadable(self):
        for hour in range(24):
            append(self.root, 'research_report', 'paper_research_results.json',
                   report(f'2026-12-11T{hour:02}:00:00+00:00'))
        append(self.root, 'model', 'unrelated.json', {'secret_fixture': 'not-a-report'})
        history = self.client.get('/api/research/history').get_json()
        self.assertEqual(len(history['items']), 20)
        latest = history['items'][0]
        self.assertEqual(latest['updated_at'], '2026-12-11T23:00:00+00:00')
        self.assertNotIn('payload', latest)
        response = self.client.get('/api/research/report?seq=' + str(latest['seq']))
        self.assertEqual(response.get_json()['updated_at'], latest['updated_at'])
        self.assertEqual(self.client.get('/api/research/report?seq=-1').status_code, 400)
        self.assertEqual(self.client.get('/api/research/report?seq=25').status_code, 404)

    def test_missing_report_and_nonpaper_are_explicit(self):
        self.assertEqual(self.client.get('/api/research/report').status_code, 404)
        self.assertEqual(self.client.get('/api/research/history').get_json()['items'], [])
        with patch.dict(os.environ, {'ALPACA_PAPER': 'false'}):
            self.assertEqual(self.client.get('/api/research/report').status_code, 403)
            self.assertEqual(self.client.get('/api/research/history').status_code, 403)

    def test_extended_archive_includes_completed_documentation(self):
        import zipfile
        from local_backup_export import make_archive, EVIDENCE_FILES
        import sqlite3
        for name in EVIDENCE_FILES:
            with sqlite3.connect(self.root / name) as db:
                db.execute('CREATE TABLE fixture(value INTEGER)')
        name = 'paper_research_results.json'
        (self.root / name).write_text(json.dumps(report()))
        archive_json(self.root, 'research_report', name)
        stream, _, manifest = make_archive(self.root, extended=True)
        try:
            with zipfile.ZipFile(stream) as z:
                self.assertIn(NAME, z.namelist())
                self.assertEqual(json.loads(z.read(name)), report())
        finally:
            stream.close()


@unittest.skipUnless(shutil.which('node'), 'Node is required for dashboard regression')
class ResearchDashboardTests(unittest.TestCase):
    def test_previous_result_survives_busy_error_and_cooldown(self):
        source = Path(__file__).resolve().parents[1] / 'static' / 'paper-research.js'
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const nodes = new Map();
function node() {
  return {textContent:'', children:[], disabled:false,
    appendChild(x){this.children.push(x)}, replaceChildren(){this.children=[]}};
}
function get(id){if(!nodes.has(id))nodes.set(id,node());return nodes.get(id)}
const report = {updated_at:'2026-12-11T12:00:00+00:00',
  symbols:{'BTC/USD':{state:'WAIT_HISTORY',bars:300,models:[]}}};
let calls=0;
const context={document:{hidden:false,getElementById:get,createElement:node,addEventListener(){}},
  AbortController, clearTimeout(){}, setTimeout(){return 1},
  apiFetch:async(url)=>{
    calls++;
    if(url.endsWith('/run'))return {ok:false,status:429,json:async()=>({error:'research_cooldown'})};
    return {ok:true,json:async()=>({results:report})};
  }};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),context);
(async()=>{
  for(const state of [{busy:true},{error:'heavy_work_in_progress'}]){
    context.renderResearch({...state,results:report});
    assert(get('researchRows').children.length>0,'last report must remain visible');
  }
  get('researchRows').replaceChildren();
  await context.runResearch();
  assert(calls>=2,'cooldown must still fetch the previous report');
  assert(get('researchRows').children.length>0,'cooldown must show the report');
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        result = subprocess.run(['node', '-e', script, str(source)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
