/**
 * Headless-browser smoke test for the Data Studio workspace.
 *
 * Drives the real UI in Microsoft Edge (via puppeteer-core — no browser
 * download) against a running server:
 *   1. open the workspace (project pre-opened by `serve --project`),
 *   2. import a generated CSV through Data -> Import,
 *   3. run the first catalog analysis synchronously,
 *   4. run it again as a background job and wait for the job bar to finish,
 *   5. save a screenshot and fail on any console/page error.
 *
 * Usage (from the repo root, after `npm install` inside scripts/):
 *   .\.venv\Scripts\data-studio.exe init $env:TEMP\ds-smoke-proj --name Smoke
 *   .\.venv\Scripts\data-studio.exe serve --project $env:TEMP\ds-smoke-proj --port 8791
 *   node scripts/web_smoke.mjs
 *
 * Env: SMOKE_URL (default http://127.0.0.1:8765), SMOKE_EDGE (path to
 * msedge.exe), SMOKE_CSV (file to import; a small one is generated),
 * SMOKE_SCREENSHOT (default docs/screenshots/web-e2e-smoke.png).
 */

import { existsSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import puppeteer from "puppeteer-core";

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
const baseUrl = process.env.SMOKE_URL || "http://127.0.0.1:8765";
const screenshotPath =
  process.env.SMOKE_SCREENSHOT || join(repoRoot, "docs", "screenshots", "web-e2e-smoke.png");

function findEdge() {
  if (process.env.SMOKE_EDGE) return process.env.SMOKE_EDGE;
  const candidates = [
    process.env["ProgramFiles(x86)"] &&
      join(process.env["ProgramFiles(x86)"], "Microsoft", "Edge", "Application", "msedge.exe"),
    process.env.ProgramFiles &&
      join(process.env.ProgramFiles, "Microsoft", "Edge", "Application", "msedge.exe"),
    process.env.LOCALAPPDATA &&
      join(process.env.LOCALAPPDATA, "Microsoft", "Edge", "Application", "msedge.exe"),
  ].filter(Boolean);
  const found = candidates.find((candidate) => existsSync(candidate));
  if (!found) throw new Error("msedge.exe not found; set SMOKE_EDGE to its path.");
  return found;
}

function smokeCsvPath() {
  if (process.env.SMOKE_CSV) return process.env.SMOKE_CSV;
  const path = join(tmpdir(), "ds-smoke-data.csv");
  writeFileSync(
    path,
    "region,amount,units\nNorth,10,1\nNorth,20,2\nSouth,5,3\nSouth,7,4\n",
    "utf8"
  );
  return path;
}

const sleepMs = 45_000;

async function main() {
  const problems = [];
  const browser = await puppeteer.launch({
    executablePath: findEdge(),
    headless: true,
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  let page = null;
  try {
    page = await browser.newPage();
    await page.setViewport({ width: 1400, height: 900 });
    page.on("console", (message) => {
      const url = message.location()?.url || "";
      if (
        message.type() === "error" &&
        !url.includes("favicon") &&
        !message.text().includes("favicon")
      ) {
        problems.push(`console: ${message.text()} (${url})`);
      }
    });
    page.on("pageerror", (error) => problems.push(`pageerror: ${error.message}`));
    page.on("requestfailed", (request) => {
      if (!request.url().includes("favicon")) {
        problems.push(`requestfailed: ${request.method()} ${request.url()}`);
      }
    });

    console.log(`smoke: opening ${baseUrl}`);
    await page.goto(baseUrl, { waitUntil: "networkidle2", timeout: sleepMs });

    // 1) Import a CSV through the Data view.
    await page.evaluate(() => {
      document.querySelector('button[data-view="data"]')?.click();
    });
    await page.waitForSelector("#datasetFile", { visible: true, timeout: sleepMs });
    const csvPath = smokeCsvPath();
    const input = await page.$("#datasetFile");
    await input.uploadFile(csvPath);
    await page.click("#importDataset");
    await page.waitForFunction(
      () =>
        Array.from(document.querySelectorAll("#datasetList .dataset-item")).some((el) =>
          el.textContent.includes("smoke")
        ),
      { timeout: sleepMs }
    );
    console.log("smoke: import visible in dataset list");
    // Select the imported dataset so analyses target it deterministically.
    await page.evaluate(() => {
      document.querySelector("#datasetList .dataset-item")?.click();
    });

    // 2) Pick "Descriptive statistics" (no required params) and run it synchronously.
    await page.evaluate(() => {
      document.querySelector('button[data-view="analyze"]')?.click();
    });
    await page.waitForSelector(".analysis-item", { timeout: sleepMs });
    await page.evaluate(() => {
      const items = Array.from(document.querySelectorAll(".analysis-item"));
      const target =
        items.find((el) => /descriptive statistics/i.test(el.textContent || "")) ||
        items[0];
      target?.click();
    });
    await page.waitForFunction(
      () => !document.getElementById("runAnalysis").disabled,
      { timeout: sleepMs }
    );
    await page.evaluate(() => {
      document.getElementById("runAnalysis")?.click();
    });
    await page.waitForFunction(
      () => {
        const kind = document.getElementById("analysisKind");
        return kind && !kind.hidden && kind.textContent.trim().length > 0;
      },
      { timeout: sleepMs }
    );
    console.log("smoke: synchronous analysis rendered");

    // 3) Run it again as a background job; the job bar must reach "finished".
    await page.evaluate(() => {
      document.getElementById("runAnalysisJob")?.click();
    });
    await page.waitForFunction(
      () => {
        const bar = document.getElementById("analysisJobBar");
        const status = document.getElementById("analysisJobStatus");
        return bar && !bar.hidden && /queued|running/i.test(status.textContent || "");
      },
      { timeout: sleepMs }
    );
    await page.waitForFunction(
      () =>
        /finished/i.test(
          document.getElementById("analysisJobStatus")?.textContent || ""
        ),
      { timeout: sleepMs }
    );
    console.log("smoke: background job finished");

    await page.screenshot({ path: screenshotPath, fullPage: false });
    console.log(`smoke: screenshot ${screenshotPath}`);
  } catch (error) {
    const failPath = screenshotPath.replace(/\.png$/i, "-fail.png");
    try {
      if (page) {
        const info = await page.evaluate(() => ({
          href: location.href,
          title: document.title,
          text: (document.body?.innerText || "").slice(0, 400),
          analysisItems: document.querySelectorAll(".analysis-item").length,
        }));
        console.error(`smoke: page at failure: ${JSON.stringify(info)}`);
        await page.screenshot({ path: failPath });
        console.error(`smoke: failure screenshot ${failPath}`);
      }
    } catch {
      /* browser already gone */
    }
    if (problems.length) {
      console.error("smoke: browser problems:\n" + problems.join("\n"));
    }
    throw error;
  } finally {
    await browser.close();
  }

  if (problems.length) {
    console.error("smoke: browser problems:\n" + problems.join("\n"));
    process.exit(1);
  }
  console.log("smoke: PASS");
}

main().catch((error) => {
  console.error(`smoke: FAIL ${error.message}`);
  process.exit(1);
});
