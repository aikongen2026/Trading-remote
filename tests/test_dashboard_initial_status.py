import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import control_server as cs


class InitialStatusTextTests(unittest.TestCase):
    def render(self, control, status):
        with tempfile.TemporaryDirectory() as d:
            c, s = Path(d) / "control.json", Path(d) / "status.json"
            c.write_text(json.dumps(control)), s.write_text(json.dumps(status))
            with patch.object(cs, "CONTROL_PATH", c), patch.object(cs, "STATUS_PATH", s):
                return cs._initial_status_text(cs.HTML)

    def test_running_bot_shows_real_state_without_javascript(self):
        page = self.render({"armed": True, "paused": False, "kill": False},
                           {"engine_state": "RUNNING", "auth_ok": True})
        self.assertIn('class="runChip on">PAPER AKTIV<', page)
        self.assertIn('id="liveText" class="sysValue">ONLINE<', page)
        self.assertNotIn("KOBLER TIL", page)

    def test_paused_bot_says_paused(self):
        page = self.render({"armed": True, "paused": True}, {"engine_state": "RUNNING", "auth_ok": True})
        self.assertIn('class="runChip off">TRADING PAUSET<', page)

    def test_unreadable_state_never_breaks_page(self):
        with patch.object(cs, "CONTROL_PATH", Path("/nonexistent/x")), patch.object(cs, "STATUS_PATH", Path("/nonexistent/y")):
            self.assertIn("<html", cs._initial_status_text(cs.HTML).lower())


if __name__ == "__main__":
    unittest.main()
