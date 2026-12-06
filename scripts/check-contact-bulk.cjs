/* Real browser, synthetic local HTML only; never submit or contact a service. */
const { chromium } = require(process.env.LSA_PLAYWRIGHT_MODULE || "playwright");
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const assert = require("node:assert/strict");

(async () => {
  const output = process.env.LSA_CONTACT_VISUAL_DIR;
  if (!output) throw new Error("Set LSA_CONTACT_VISUAL_DIR to synthetic contact fixtures");
  const executablePath = process.env.LSA_BROWSER_EXECUTABLE ||
    execFileSync("which", ["google-chrome"], { encoding: "utf8" }).trim();
  const browser = await chromium.launch({ executablePath, args: ["--allow-file-access-from-files"] });
  try {
    for (const width of [360, 390, 820, 1366]) {
      const page = await browser.newPage({ viewport: { width, height: 900 }, colorScheme: "light" });
      await page.route(/^https?:/, route => route.abort());
      for (const name of ["bulk", "bulk-confirm"]) {
        await page.goto(pathToFileURL(path.join(output, `${name}.html`)).href);
        if (name === "bulk") {
          const apply = page.locator("[data-bulk-apply]");
          const rows = page.locator("[data-select-contact]");
          const selectPage = page.locator("[data-select-page]");
          assert(await apply.isDisabled());
          await selectPage.check();
          assert.equal(await rows.evaluateAll(items => items.filter(row => row.checked).length), 3);
          assert(await apply.isEnabled());
          await rows.first().uncheck();
          assert(await selectPage.evaluate(el => el.indeterminate));
          assert((await page.locator("[data-selection-count]").innerText()).includes("2"));
          await page.locator("[data-selection-scope]").selectOption("all");
          assert.equal(await rows.evaluateAll(items => items.filter(row => row.checked).length), 3);
          assert((await page.locator("[data-selection-count]").innerText()).includes("جميع الصفحات"));
          await rows.first().uncheck();
          assert.equal(await page.locator("[data-selection-scope]").inputValue(), "selected");
          await selectPage.check();
          await selectPage.uncheck();
          assert(await apply.isDisabled());
          await page.locator("[data-selection-scope]").selectOption("all");
          await page.locator('[name="action"]').selectOption("read");
        }
        const metrics = await page.evaluate(() => ({
          viewport: window.innerWidth,
          width: document.documentElement.scrollWidth,
          small: [...document.querySelectorAll(".lsa-contact__button, .lsa-contact__check, .lsa-contact select")]
            .filter(el => el.getClientRects().length && el.getBoundingClientRect().height < 44).length,
          nestedSelection: Boolean(document.querySelector("a input[type=checkbox]")),
        }));
        assert(metrics.width <= metrics.viewport + 1, `${name}: overflow ${JSON.stringify(metrics)}`);
        assert.equal(metrics.small, 0, `${name}: small touch targets`);
        assert.equal(metrics.nestedSelection, false);
        await page.screenshot({ path: path.join(output, `${name}-${width}.png`), fullPage: true });
        console.log(`${name} ${width}px: no overflow, 44px targets, selection behavior passed`);
      }
      await page.close();
    }
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exit(1); });
