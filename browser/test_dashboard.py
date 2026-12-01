"""Chromium smoke test for the real local, read-only PAPER dashboard."""

import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


class DashboardBrowserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with socket.socket() as available:
            available.bind(("127.0.0.1", 0))
            port = available.getsockname()[1]
        cls.url = f"http://127.0.0.1:{port}"
        launcher = Path(__file__).resolve().parents[1] / "scripts" / "dev_dashboard.py"
        server = subprocess.Popen([sys.executable, str(launcher), "--port", str(port)])
        cls.addClassCleanup(server.wait, 10)
        cls.addClassCleanup(server.terminate)
        for _ in range(60):
            if server.poll() is not None:
                raise RuntimeError(f"Dashboard exited with status {server.returncode}")
            try:
                with urlopen(cls.url + "/healthz", timeout=1) as response:
                    if response.status == 200:
                        return
            except URLError:
                time.sleep(0.1)
        raise RuntimeError("Local dashboard did not become ready")

    def test_dashboard_in_desktop_and_mobile(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE"))
            for device in ("Desktop Chrome", "Pixel 7"):
                with self.subTest(device=device):
                    context = browser.new_context(**playwright.devices[device], service_workers="block")
                    try:
                        context.route("**/*", lambda route: (
                            route.continue_() if route.request.url.startswith(self.url + "/") else route.abort()
                        ))
                        status = context.request.get(self.url + "/api/status")
                        self.assertTrue(status.ok)
                        self.assertTrue(status.json()["paper"])
                        self.assertTrue(status.json()["paused"])
                        self.assertEqual(status.json()["orders"], [])
                        self.assertEqual(context.request.post(self.url + "/api/control").status, 405)

                        page = context.new_page()
                        errors = []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        with page.expect_response("**/api/status?compact=1") as response:
                            page.goto(self.url)
                        self.assertTrue(response.value.ok)
                        expect(page).to_have_title("Trading Bot")
                        expect(page.locator("#headerRunChip")).to_have_text("TRADING PAUSET")
                        page.locator("#worldPanel summary").click()
                        expect(page.locator("#worldStatus")).to_be_visible()
                        picker = page.get_by_label("Velg analyseperiode")
                        expect(picker).to_be_visible()
                        picker.select_option("14")
                        expect(picker).to_have_value("14")
                        expect(page.locator(".symbolsTable th").last).to_have_text("Feil")
                        self.assertTrue(page.evaluate(
                            "document.documentElement.scrollWidth <= window.innerWidth + 1"
                        ))
                        self.assertEqual(errors, [])
                    finally:
                        context.close()


if __name__ == "__main__":
    unittest.main()
