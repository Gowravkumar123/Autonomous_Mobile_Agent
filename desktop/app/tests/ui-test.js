// Drives the REAL Zoro desktop app (Electron + its Python engine) like a user would:
// pair -> ask for a task -> click "Allow once" on the permission card -> click "Deny" on
// the payment approval -> see the result -> settings (permissions, kill switch).
// Launched by backend/tests/test_desktop_ui.py, which provides a test server + code.
'use strict';
const { _electron: electron } = require('playwright');
const path = require('path');

const SERVER = process.env.ZORO_TEST_SERVER;
const CODE = process.env.ZORO_TEST_CODE;
const SHOTS = process.env.ZORO_TEST_SHOTS || '.';
let failed = 0;
function check(cond, label) {
  console.log(`${cond ? 'PASS' : 'FAIL'} ${label}`);
  if (!cond) failed += 1;
}

(async () => {
  const app = await electron.launch({
    args: [path.join(__dirname, '..')],
    env: { ...process.env, ZORO_OFFSCREEN: '1', ZORO_BACKGROUND_ONLY: '1',
           ZORO_USER_DATA: require('fs').mkdtempSync(require('path').join(require('os').tmpdir(), 'zoro-ui-')) },
  });
  const page = await app.firstWindow();
  page.on('pageerror', (e) => { console.log('FAIL page error: ' + e.message); failed += 1; });
  try {
    // ---- pairing ----
    await page.waitForSelector('#pairView:not(.hidden)', { timeout: 30000 });
    check(true, 'app starts on the sign-in screen (fresh install)');
    await page.fill('#pairServer', SERVER);
    await page.click('#pairBtn');
    check((await page.textContent('#pairError')).includes('username and password'),
          'sign-in form asks for username and password');
    await page.click('#useCodeBtn');
    check(!(await page.isVisible('#loginPass')) && await page.isVisible('#pairCode'),
          '"Use a pairing code instead" switches the form');
    await page.fill('#pairCode', '12');
    await page.fill('#pairServer', SERVER);
    await page.click('#pairBtn');
    check((await page.textContent('#pairError')).includes('6 digits'), 'pairing form validates the code');
    await page.fill('#pairCode', CODE);
    await page.click('#pairBtn');
    await page.waitForSelector('#mainView:not(.hidden)', { timeout: 30000 });
    await page.waitForSelector('#status.ok', { timeout: 30000 });
    check(true, 'paired + connected (status shows Connected)');
    await page.screenshot({ path: path.join(SHOTS, 'zoro-1-home.png') });

    // ---- a task, with the permission card ----
    await page.fill('#prompt', 'Pick seat A1 for Scene in the CineTest app');
    await page.press('#prompt', 'Enter');
    await page.waitForSelector('.task .task-title', { timeout: 10000 });
    check((await page.textContent('.task .task-title')).includes('Pick seat A1'), 'your request is the task card title');
    check(await page.isVisible('#stopBtn'), 'Stop button shows while Zoro works');
    const perm = await page.waitForSelector('.ask:has-text("Allow Zoro to use")', { timeout: 60000 });
    check((await perm.textContent()).includes('Windows PowerShell'),
          'permission card names the app ("Allow Zoro to use Windows PowerShell?")');
    await page.screenshot({ path: path.join(SHOTS, 'zoro-2-permission.png') });
    await perm.$('button:has-text("Allow once")').then((b) => b.click());

    // ---- live steps, then the approval card for the payment ----
    const appr = await page.waitForSelector('.ask.danger:has-text("Approve and take over")', { timeout: 90000 });
    const steps = await page.$$eval('.step', (els) => els.map((e) => e.textContent));
    check(steps.some((s) => /Type/.test(s) && /Scene/.test(s)) && steps.some((s) => /seat A1/i.test(s)),
          `live steps show what Zoro is doing (${steps.length} steps)`);
    check((await appr.textContent()).includes('payment'), 'payment step -> red approval card explains the hand-over');
    check((await appr.textContent()).includes('Zoro wants to press: Proceed to pay'),
          'approval card says what Zoro wants to press, in plain words');
    const order = await page.locator('.timeline > *').allTextContents();
    const iPerm = order.findIndex((t) => t.includes('Allow Zoro to use'));
    const iType = order.findIndex((t) => /^Type/.test(t));
    check(iPerm >= 0 && iType > iPerm, 'timeline is chronological (permission card before the steps it allowed)');
    await page.screenshot({ path: path.join(SHOTS, 'zoro-3-approval.png') });
    await appr.$('button:has-text("Deny")').then((b) => b.click());
    await page.waitForSelector('.result:has-text("Stopped")', { timeout: 60000 });
    check(true, 'Deny -> task stopped, result shown in the chat');
    check(await page.isVisible('#sendBtn') && !(await page.isVisible('#stopBtn')),
          'Send is back, Stop hidden, after the task ends');

    // ---- settings: permissions + kill switch ----
    await page.click('#settingsBtn');
    await page.waitForSelector('#drawer:not(.hidden)');
    check((await page.textContent('#permList')).includes('None yet'),
          '"Allow once" was not saved as a permanent permission');
    await page.locator('#chromeProfile option').first().waitFor({ state: 'attached', timeout: 10000 });
    const opts = await page.locator('#chromeProfile option').count();
    if (opts > 1) {                          // this PC has Chrome profiles: pick one
      const dir = await page.locator('#chromeProfile option').nth(1).getAttribute('value');
      await page.selectOption('#chromeProfile', dir);
      await page.waitForTimeout(500);
      await page.click('#closeDrawer');
      await page.click('#settingsBtn');
      await page.locator('#chromeProfile option').nth(1).waitFor({ state: 'attached' });
      check((await page.inputValue('#chromeProfile')) === dir,
            `Chrome profile picker lists profiles and remembers the choice (${opts - 1} found)`);
    } else {
      check(opts === 1, 'Chrome profile picker shows (no Chrome profiles on this PC)');
    }
    await page.click('#killBtn');
    await page.locator('#killState', { hasText: 'Kill switch ON' }).waitFor({ timeout: 10000 });
    check(true, 'kill switch from Settings engages');
    await page.screenshot({ path: path.join(SHOTS, 'zoro-4-settings.png') });
    await page.click('#resetKillBtn');
    await page.locator('#killState', { hasText: 'Kill switch off' }).waitFor({ timeout: 10000 });
    check(true, 'reset clears it');
    await page.click('#closeDrawer');

    // ---- no HTML injection from agent text ----
    const injected = await page.locator('.messages script, .messages img').count();
    check(injected === 0, 'chat renders agent text as text (no injected elements)');

    // ---- voice ----
    check(await page.isVisible('#micBtn') && (await page.textContent('#micBtn')).trim() === 'Talk',
          'Talk button (Ctrl+Alt+Z) is in the header');
    const csp = await page.getAttribute('meta[http-equiv="Content-Security-Policy"]', 'content');
    check(!/unsafe-eval/.test(csp) && /script-src 'self';/.test(csp) && /frame-src zoro-wake:/.test(csp),
          "main window stays strict: no eval; the wake-word engine only in its zoro-wake frame");
    await page.click('#settingsBtn');
    check(!(await page.isChecked('#wakeToggle')), '"Hey Zoro" wake word is OFF until the user turns it on');
    await page.click('#closeDrawer');
  } catch (e) {
    console.log('FAIL ' + e.message.split('\n')[0]);
    failed += 1;
    try { await page.screenshot({ path: path.join(SHOTS, 'zoro-failure.png') }); } catch (_) {}
  } finally {
    await app.close();
  }
  console.log(failed ? `UI FAILED (${failed})` : 'UI OK');
  process.exit(failed ? 1 : 0);
})();
