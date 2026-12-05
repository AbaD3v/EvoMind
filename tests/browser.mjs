import assert from "node:assert/strict";
import { once } from "node:events";
import { chromium } from "playwright-core";
import { serve } from "../scripts/serve.mjs";

const server = serve(0);
await once(server, "listening");
const base = `http://127.0.0.1:${server.address().port}`;
let browser;
try {
  browser = await chromium.launch(process.env.PLAYWRIGHT_EXECUTABLE_PATH
    ? { executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH }
    : { channel: process.env.PLAYWRIGHT_CHANNEL || "chrome" });
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const ticket = "a".repeat(32);
  const submissions = [];
  await page.route("**/api/chat*", (route) => {
    const req = route.request();
    if (req.method() === "POST") {
      submissions.push(req.postDataJSON());
      return route.fulfill({ status: 202, json: { ticket } });
    }
    assert.equal(new URL(req.url()).searchParams.get("ticket"), ticket);
    return route.fulfill({ json: { state: "done", text: "Получилось 14." } });
  });
  await page.route("**/api/workspace?**", (route) => {
    const path = new URL(route.request().url()).searchParams.get("route");
    return route.fulfill({ json: path === "/api/tools" ? { tools: [], unreadable: 0 }
      : { buttons: [], overrides: {}, revision: "0".repeat(64), can_undo: false } });
  });
  await page.goto(base);
  await page.locator("#question").fill("Удвой 7");
  await page.locator("#send").click();
  await page.locator("#thread").getByText("Получилось 14.", { exact: true }).waitFor();
  assert.equal(await page.locator("#hf-account").isVisible(), false);
  assert.equal(await page.locator("#open-home-gpu").isVisible(), false);
  await page.locator("#question").fill("А теперь утрой");
  await page.locator("#send").click();
  await page.locator("#thread").getByText("Получилось 14.", { exact: true }).nth(1).waitFor();
  assert.equal(submissions[1].previous_turn.question, "Удвой 7");
  assert.equal(submissions[1].previous_turn.answer, "Получилось 14.");
  assert.equal(submissions[1].workspace.ui_editor, true);
  assert.equal(await page.locator("#open-library").isVisible(), true);
  assert.deepEqual(errors, []);
  console.log("Anonymous mobile chat and follow-up passed");
} finally {
  if (browser) await browser.close();
  server.close();
}
