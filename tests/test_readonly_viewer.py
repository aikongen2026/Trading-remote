import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import control_server as cs

TOKEN = 'v' * 40
H = {'X-Status-Token': TOKEN}


class ReadonlyViewerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for name, value in [('CONTROL_PATH', root / 'control.json'), ('STATUS_PATH', root / 'status.json'),
                            ('STATE_DIR', root), ('AUTH_REQUIRED', True)]:
            p = patch.object(cs, name, value)
            p.start()
            self.addCleanup(p.stop)
        env = patch.dict(os.environ, {'STATUS_READ_TOKEN': TOKEN})
        env.start()
        self.addCleanup(env.stop)
        cs._LOGIN_ATTEMPTS.clear()
        cs.safe_write_json(cs.CONTROL_PATH, {'armed': True, 'paused': False, 'kill': False})
        cs.safe_write_json(cs.STATUS_PATH, {'engine_state': 'RUNNING', 'paper': True})
        self.client = cs.app.test_client()

    def test_viewer_sees_dashboard_read_only_without_session(self):
        r = self.client.get('/', headers=H)
        self.assertEqual(r.status_code, 200)
        page = r.get_data(as_text=True)
        self.assertIn('KUN LESING', page)
        self.assertIn('READ_ONLY_VIEW', page)
        self.assertNotIn('Set-Cookie', r.headers)
        self.assertEqual(self.client.get('/api/status', headers=H).status_code, 200)
        self.assertEqual(self.client.get('/api/control', headers=H).status_code, 200)

    def test_normal_login_page_has_no_viewer_banner(self):
        with self.client.session_transaction() as sess:
            sess['auth'] = True
        self.assertNotIn('KUN LESING', self.client.get('/').get_data(as_text=True))

    def test_viewer_cannot_change_anything_or_download(self):
        self.assertEqual(self.client.post('/api/control', json={'kill': True}, headers=H).status_code, 401)
        self.assertEqual(self.client.post('/api/test_buy', json={'symbol': 'AAPL', 'qty': 1}, headers=H).status_code, 401)
        self.assertEqual(self.client.get('/api/export', headers=H).status_code, 401)
        self.assertEqual(self.client.get('/api/evidence-backup', headers=H).status_code, 401)
        self.assertEqual(cs.safe_read_json(cs.CONTROL_PATH, {})['kill'], False)

    def test_wrong_token_short_token_and_rate_limit(self):
        self.assertEqual(self.client.get('/api/status', headers={'X-Status-Token': 'x' * 40}).status_code, 401)
        with patch.dict(os.environ, {'STATUS_READ_TOKEN': 'short'}):
            self.assertEqual(self.client.get('/api/status', headers={'X-Status-Token': 'short'}).status_code, 401)
        for _ in range(8):
            self.client.get('/api/status', headers={'X-Status-Token': 'y' * 40})
        self.assertEqual(self.client.get('/api/status', headers=H).status_code, 401)

    def test_no_header_redirects_to_login(self):
        self.assertEqual(self.client.get('/').status_code, 302)


if __name__ == '__main__':
    unittest.main()
