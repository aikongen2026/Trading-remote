"""Offline invariants for the no-new-Microsoft-login Windows backup mode."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


class NoMicrosoftLoginBackupTests(unittest.TestCase):
    def test_existing_onedrive_sync_is_used(self):
        source = (ROOT / "scripts/install-local-onedrive-backup.ps1").read_text(encoding="utf-8")
        self.assertIn("$env:OneDriveCommercial", source)
        self.assertIn(r"AI\TR bots\Lagring", source)
        self.assertIn("Register-ScheduledTask", source)
        self.assertIn("New-ScheduledTaskTrigger -AtLogOn", source)
        self.assertIn("New-ScheduledTaskTrigger -Daily", source)
        self.assertIn("New-ScheduledTaskTrigger -Daily -At '03:30'", source)
        self.assertIn("New-ScheduledTaskTrigger -Daily -At '08:15'", source)
        self.assertIn("backup_deferred_equity_session", (ROOT / "evidence_backup_jobs.py").read_text(encoding="utf-8"))
        self.assertIn("BACKUP UTSATT: Ingen ny ZIP bekreftet.", source)
        self.assertIn("if ($httpStatus -eq 429)", source)
        self.assertIn("MinHoursBetweenBackups", source)
        self.assertIn("Assert-Archive", source)
        self.assertIn("DPAPI", source)
        self.assertNotIn("rclone authorize", source.lower())
        self.assertNotIn("C:\\Users\\Emil", source)
        self.assertNotIn("Remove-Item -Path $oneDriveRoot", source)
        self.assertNotIn("ALPACA_LIVE", source)
        self.assertIn("-RunBackup", source)
        self.assertIn('Trading Bot-passordet', source)

    def test_bat_has_no_other_windows_user_path(self):
        source = (ROOT / "scripts/Hent_TradingBot_til_OneDrive.bat").read_text(encoding="utf-8")
        self.assertNotIn("C:\\Users\\", source)
        self.assertIn('%~dp0install-local-onedrive-backup.ps1', source)

    def test_selected_cloud_mode_does_not_require_windows_or_entra_registration(self):
        html = (ROOT / "templates/onedrive-server-setup.html").read_text(encoding="utf-8")
        self.assertIn("rclone.exe authorize", html)
        self.assertIn("uten Entra-registrering", html)
        self.assertRegex(html, r"trengs ikke Windows-PC-en til backup|uten at Windows-PC-en må være på")
        self.assertNotIn("entra.microsoft.com", html)
        self.assertNotIn("graphClientSecret", html)
        self.assertNotIn("Download raw file", html)


if __name__ == "__main__":
    unittest.main()
