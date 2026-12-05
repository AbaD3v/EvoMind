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
  await page.route("https://cdn.jsdelivr.net/npm/@gradio/client@**", (route) => route.fulfill({
    contentType: "text/javascript",
    body: `export const Client = { connect: async () => ({
      config: { dependencies: [{api_name: "respond_events"}] },
      async *submit(name, {message}) {
        if (name !== "/respond_events" || message !== "Удвой 7") throw Error("Wrong request");
        yield { type: "data", data: [{type: "answer", ok: true, text: "Получилось 14."}] };
      }
    }) };`,
  }));
  const privateSite = "https://pc.example.ts.net/";
  await page.route(privateSite, (route) => route.fulfill({ contentType: "text/html", body: "Домашний EvoMind" }));
  await page.goto(base);
  await page.locator("#question").fill("Удвой 7");
  await page.locator("#send").click();
  await page.locator("#thread").getByText("Получилось 14.", { exact: true }).waitFor();
  await page.locator("#chat-menu summary").click();
  await page.locator("#open-home-gpu").click();
  await page.locator("#home-gpu-url").fill("https://example.com");
  await page.locator("#home-gpu-form button[type=submit]").click();
  assert.equal(await page.locator("#home-gpu-url").evaluate((el) => el.validity.customError), true);
  await page.locator("#home-gpu-url").fill(privateSite);
  await page.locator("#home-gpu-form button[type=submit]").click();
  await page.waitForURL(privateSite);
  await page.goto(base);
  await page.locator("#chat-menu summary").click();
  await page.locator("#open-home-gpu").click();
  assert.equal(await page.locator("#home-gpu-url").inputValue(), new URL(privateSite).origin);
  assert.deepEqual(errors, []);
  console.log("Public chat reply and mobile home-PC navigation passed");
} finally {
  if (browser) await browser.close();
  server.close();
}
