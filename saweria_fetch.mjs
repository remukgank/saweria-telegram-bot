// Ambil/kirim data API Saweria lewat Chromium headless di box.
// Cloudflare memblokir klien non-browser dari IP server (fingerprint TLS),
// tapi browser asli lolos. Token dibaca dari env SAWERIA_TOKEN.
// Pakai: node saweria_fetch.mjs /donations/balance
//        node saweria_fetch.mjs /path POST '{"amount":50000}'
import puppeteer from "puppeteer-core";

const path = process.argv[2];
const method = (process.argv[3] || "GET").toUpperCase();
const bodyJson = process.argv[4] || null;
const token = process.env.SAWERIA_TOKEN || "";
if (!path || !token) {
  console.error(JSON.stringify({ error: "path/token kosong" }));
  process.exit(2);
}

const browser = await puppeteer.launch({
  executablePath: process.env.CHROMIUM_PATH || "/usr/bin/chromium",
  headless: true,
  args: [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
  ],
});
try {
  const page = await browser.newPage();
  await page.setUserAgent(
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
  );
  await page.evaluateOnNewDocument(() => {
    Object.defineProperty(navigator, "webdriver", { get: () => undefined });
  });
  await page
    .goto("https://backend.saweria.co/", { waitUntil: "domcontentloaded", timeout: 45000 })
    .catch(() => {});
  const result = await page.evaluate(
    async (p, t, m, b) => {
      const opts = {
        method: m,
        headers: { Authorization: t, Accept: "application/json" },
      };
      if (b) {
        opts.headers["Content-Type"] = "application/json";
        opts.body = b;
      }
      const r = await fetch("https://backend.saweria.co" + p, opts);
      return { status: r.status, body: await r.text() };
    },
    path,
    token,
    method,
    bodyJson
  );
  console.log(JSON.stringify(result));
} finally {
  await browser.close();
}
