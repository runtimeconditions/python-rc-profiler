// Drives the demo page in headless Chromium: the page people are shown, with
// Python and the profiler running in a Web Worker and the binding wheels
// fetched from PyPI by the browser itself (so CORS is exercised too).
//
//   npx playwright install chromium     # once
//   node --test test/browser.test.mjs
//
// RC_BROWSER_CHANNEL=chrome uses an installed Google Chrome instead of
// Playwright's Chromium. A full-page screenshot of the finished demo is saved
// to test-results/demo.png.

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { after, before, describe, test } from "node:test";
import { chromium } from "playwright";
import { index, readExample } from "./helpers.mjs";

const here = fileURLToPath(new URL("..", import.meta.url));
const results = `${here}test-results`;
// Loading Python takes a few seconds; generating, a few more.
const LOAD_TIMEOUT = 120_000;

function startServer() {
  return new Promise((resolve, reject) => {
    const server = spawn(process.execPath, [`${here}serve.mjs`, "0"], { stdio: ["ignore", "pipe", "inherit"] });
    server.on("error", reject);
    server.on("exit", (code) => reject(new Error(`serve.mjs exited with ${code}`)));
    server.stdout.on("data", (chunk) => {
      const match = /Serving (http:\/\/\S+)/.exec(String(chunk));
      if (match) resolve({ server, url: match[1] });
    });
  });
}

describe("demo page", () => {
  let server, url, otherServer, otherURL, browser, example;

  before(async () => {
    ({ server, url } = await startServer());
    // A second server is a second origin, standing in for runtimeconditions.io.
    ({ server: otherServer, url: otherURL } = await startServer());
    browser = await chromium.launch({ channel: process.env.RC_BROWSER_CHANNEL || undefined });
    example = await readExample();
    await mkdir(results, { recursive: true });
  });

  after(async () => {
    await browser?.close();
    server?.kill();
    otherServer?.kill();
  });

  async function openPage() {
    const page = await browser.newPage({ viewport: { width: 1320, height: 900 } });
    const pageErrors = [];
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await page.goto(`${url}?index=${encodeURIComponent(index)}`);
    await page.waitForSelector('#status[data-state="ready"], #status[data-state="error"]', { timeout: LOAD_TIMEOUT });
    assert.equal(await page.getAttribute("#status", "data-state"), "ready", await page.textContent("#error"));
    return { page, pageErrors };
  }

  async function generate(page) {
    await page.click("#generate");
    await page.waitForSelector('#status[data-state="done"], #status[data-state="error"]', { timeout: LOAD_TIMEOUT });
    return page.getAttribute("#status", "data-state");
  }

  test("generates the command line's profile for the example", async () => {
    const { page, pageErrors } = await openPage();
    assert.match(await page.textContent("#runtime"), /^runtimeconditions-profiler \S+ on Python 3\.\d+\.\d+ \(Pyodide \S+\)$/);
    const state = await generate(page);
    await page.screenshot({ path: `${results}/demo.png`, fullPage: true });
    assert.equal(state, "done", await page.textContent("#error"));
    assert.equal(await page.textContent("#profile"), example.profile);
    assert.deepEqual(await page.$$eval(".step", (steps) => steps.map((step) => step.dataset.state)), ["done", "done", "done", "done"]);
    assert.deepEqual(await page.$$eval("#packages-table tbody tr", (rows) => rows.map((row) => row.cells[0].textContent)), [
      "runtimeconditions-common-integrations", "runtimeconditions-env-configuration",
    ]);
    // Python ran in the worker, not on the page's main thread.
    assert.equal(await page.evaluate(() => typeof globalThis.loadPyodide), "undefined");
    assert.deepEqual(pageErrors, []);
    await page.close();
  });

  test("shows the profiler's error and stops at the failing step", async () => {
    const { page, pageErrors } = await openPage();
    await page.fill("#source", example.files["app.py"].replace('"REDIS_URL"', "input()"));
    assert.equal(await generate(page), "error");
    assert.match(await page.textContent("#error"), /^app\.py:\d+:\d+: /);
    assert.equal(await page.getAttribute('.step[data-step="generated"]', "data-state"), "error");
    assert.equal(await page.textContent("#profile"), "");
    assert.deepEqual(pageErrors, []);
    await page.close();
  });

  test("reads a second file and finds the bindings from the imports", async () => {
    const { page, pageErrors } = await openPage();
    await page.click("#files .add");
    await page.fill("#new-file-path", "settings.py");
    await page.click("#new-file-add");
    await page.fill("#source", 'CACHE_VARIABLE = "SESSION_CACHE_URL"\n');
    await page.click('#files [role="tab"]:has-text("app.py")');
    await page.fill("#source", `import settings\n${example.files["app.py"].replace('"REDIS_URL"', "settings.CACHE_VARIABLE")}`);
    await page.fill("#requirements", "");
    assert.equal(await generate(page), "done", await page.textContent("#error"));
    assert.equal(await page.inputValue("#requirements"), "runtimeconditions-common-integrations\nruntimeconditions-env-configuration");
    assert.match(await page.textContent("#profile"), /name: SESSION_CACHE_URL/);
    assert.deepEqual(pageErrors, []);
    await page.close();
  });

  test("loads the library and Python from another origin", async () => {
    // As a page elsewhere would use a release hosted at runtimeconditions.io/wasm/:
    // profiler.js is imported cross-origin and finds the worker and Python beside itself.
    const { page, pageErrors } = await openPage();
    assert.notEqual(new URL(otherURL).origin, new URL(url).origin);
    const result = await page.evaluate(
      async ({ base, example, index }) => {
        const { createWorkerProfiler, generateProfile } = await import(`${base}bundle/profiler.js`);
        const profiler = createWorkerProfiler();
        const info = await profiler.ready;
        const generated = await generateProfile({ sources: example.files, requirements: example.requirements, options: example.options, profiler, index });
        profiler.terminate();
        return { info, profile: generated.profile, error: generated.error };
      },
      { base: otherURL, example: { files: example.files, requirements: example.requirements, options: example.options }, index },
    );
    assert.equal(result.error, undefined);
    assert.match(result.info.python, /^3\./);
    assert.equal(result.profile, example.profile);
    assert.deepEqual(pageErrors, []);
    await page.close();
  });
});
