// Read-only dashboard screenshots for monitoring.
// Usage: DASHBOARD_VIEW_TOKEN=... node tools/dashboard_screenshots.js OUT_DIR [BASE_URL]
// The token is read from the environment only and never printed. It is sent
// as the X-Status-Token header, which the server accepts for GET requests on
// the dashboard page and its read APIs; no controls can be used.
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

(async () => {
  const out = process.argv[2];
  const base = (process.argv[3] || 'https://trading-remote.onrender.com').replace(/\/$/, '');
  const token = process.env.DASHBOARD_VIEW_TOKEN || '';
  if (!out || token.length < 32) { console.error('usage or token missing'); process.exit(2); }
  fs.mkdirSync(out, { recursive: true });
  const browser = await chromium.launch();
  const headers = { 'X-Status-Token': token };
  const errors = [];
  const shoot = async (name, viewport, scale) => {
    const ctx = await browser.newContext({ viewport, deviceScaleFactor: scale, extraHTTPHeaders: headers });
    const page = await ctx.newPage();
    page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.goto(base + '/', { waitUntil: 'networkidle', timeout: 60000 });
    if (page.url().includes('/login')) { console.error('viewer_refused'); process.exit(3); }
    await page.waitForTimeout(4000);
    await page.screenshot({ path: path.join(out, name + '_full.png'), fullPage: true });
    if (name === 'desktop') await page.screenshot({ path: path.join(out, 'desktop_top.png') });
    await ctx.close();
  };
  await shoot('desktop', { width: 1400, height: 900 }, 1);
  await shoot('mobile', { width: 390, height: 844 }, 2);
  fs.writeFileSync(path.join(out, 'console_errors.txt'), errors.slice(0, 200).join('\n'));
  await browser.close();
  console.log('screenshots', fs.readdirSync(out).sort().join(' '));
})();
