// Ambil/kirim data API Saweria lewat Chromium headless di box.
// Cloudflare memblokir klien non-browser dari IP server (fingerprint TLS),
// dan sejak 16 Des 2026 challenge-nya juga tidak lolos stealth manual
// (UA + navigator.webdriver) — puppeteer-extra-plugin-stealth yang lolos.
// Token dibaca dari env SAWERIA_TOKEN.
// Pakai: node saweria_fetch.mjs /donations/balance
//        node saweria_fetch.mjs /path POST '{"amount":50000}'
import puppeteer from "puppeteer-extra";
import StealthPlugin from "puppeteer-extra-plugin-stealth";

puppeteer.use(StealthPlugin());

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
    "--window-size=1366,768",
    "--lang=id-ID",
  ],
});
try {
  const page = await browser.newPage();
  await page.setViewport({ width: 1366, height: 768 });
  await page
    .goto("https://backend.saweria.co/", { waitUntil: "domcontentloaded", timeout: 45000 })
    .catch(() => {});
  // Kalau kena challenge Cloudflare, beri waktu JS-nya selesai (maks ±30 dtk).
  for (let i = 0; i < 6; i++) {
    const title = await page.title().catch(() => "");
    if (!/just a moment/i.test(title)) break;
    await new Promise((r) => setTimeout(r, 5000));
  }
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
