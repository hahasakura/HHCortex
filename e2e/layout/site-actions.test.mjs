import test from 'node:test';
import assert from 'node:assert/strict';
import { chromium } from 'playwright';

const site = new URL('../../web/site/index.html', import.meta.url).href;

test('the demo background leaves both homepage links clickable and node details visible', async (t) => {
  const browser = await chromium.launch({ executablePath: process.env.E2E_CHROMIUM });
  t.after(() => browser.close());
  for (const [width, height] of [[1280, 720], [390, 844]]) {
    await t.test(`${width} x ${height}`, async (t) => {
      const page = await browser.newPage({
        viewport: { width, height },
        hasTouch: width < 600,
        reducedMotion: 'reduce',
      });
      t.after(() => page.close());
      page.setDefaultTimeout(4000);
      await page.goto(site);
      assert.equal(await page.evaluate(() => scrollY), 0);

      const activate = (locator) => width < 600 ? locator.tap() : locator.click();
      // Check the actual click target without sending a request to GitHub.
      await page.getByRole('link', { name: '阅读文档' }).click({ trial: true });

      await activate(page.locator('[data-node="code"]'));
      assert.equal(await page.locator('#node-title').textContent(), '代码实现');
      assert.ok(await page.locator('#detail').evaluate(el => el.getBoundingClientRect().bottom <= innerHeight));

      await activate(page.getByRole('link', { name: '快速开始' }));
      await page.waitForURL(site + '#deploy');
      assert.ok(await page.locator('#deploy-title').evaluate(el => el.getBoundingClientRect().bottom <= innerHeight));
      for (const [tab, heading] of [['Docker Compose', 'docker-compose'], ['Python', '本地运行-python'], ['Kubernetes', 'kubernetes']]) {
        await activate(page.getByRole('button', { name: tab, exact: true }));
        const link = page.getByRole('link', { name: '查看中文部署文档' });
        assert.equal(await link.getAttribute('href'), 'https://github.com/hahasakura/HHCortex/blob/main/docs/deployment.zh-CN.md#' + heading);
      }
    });
  }
});
