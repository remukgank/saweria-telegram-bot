# Bot Telegram Saweria

Notifikasi donasi masuk real-time (webhook resmi Saweria) + menu Telegram:
💰 Saldo · 🧾 Transaksi Terakhir (pagination inline) · 🏧 Cairkan ·
🔗 Link Donasi + QR · ❓ Bantuan.

Satu file `bot.py`, hanya stdlib Python 3.10+ (QR opsional: `pip install qrcode[pil]`).
Bot hanya melayani `ADMIN_CHAT_ID`; chat lain diabaikan.

## Cara kerja

- **Notifikasi**: Saweria POST ke URL webhook kita tiap donasi masuk.
  Payload diverifikasi HMAC-SHA256 dengan stream key
  (header `Saweria-Callback-Signature`, data
  `version+id+amount_raw+donator_name+donator_email`).
- **Saldo/transaksi**: API tidak resmi `backend.saweria.co`
  (`/donations/balance`, `/donations/available-balance`,
  `/transactions?page=&page_size=`) dengan header `Authorization` = JWT sesi.
  Cloudflare memblokir klien non-browser dari IP server, jadi request
  dijalankan lewat Chromium headless di box (`saweria_fetch.mjs`,
  puppeteer-core + stealth UA/`navigator.webdriver`).
  JWT berlaku ±72 jam — token harus diperbarui berkala; bot akan bilang
  kalau token kedaluwarsa.
- **Cairkan**: menu 🏧 menampilkan saldo siap cair, biaya, dan bersih
  diterima, lalu mencairkan ke tujuan terdaftar lewat
  `POST /donations/disburse` dengan konfirmasi dua langkah dan cek ulang
  saldo sebelum eksekusi. Tujuan tidak bisa diganti dari bot; di bawah
  minimum pencairan tombol eksekusi tidak ditampilkan. Pengaturan lain
  tetap lewat web.

## Pasang di box InstaBox

```bash
mkdir -p ~/saweria-bot && cp bot.py saweria_fetch.mjs saweria.env.example ~/saweria-bot/
cd ~/saweria-bot
cp saweria.env.example saweria.env && chmod 600 saweria.env
nano saweria.env   # isi semua nilai (lihat langkah pengguna di bawah)
pip install --user qrcode[pil]   # opsional, untuk QR
npm init -y && npm install puppeteer-core   # helper Chromium untuk API Saweria
# butuh chromium + node terpasang di box (CHROMIUM_PATH bila path-nya beda)

mkdir -p ~/.config/systemd/user
cp saweria-bot.service.example ~/.config/systemd/user/saweria-bot.service
systemctl --user daemon-reload
systemctl --user enable --now saweria-bot
systemctl --user status saweria-bot
```

Catatan: box free plan pause setelah 8 jam jalan terus — selama pause,
notifikasi webhook bisa gagal terkirim dan bot tidak merespons.

## Endpoint publik HTTPS untuk webhook

Saweria butuh URL HTTPS publik. Opsi termudah dari box: **Cloudflare Tunnel**.

```bash
# unduh cloudflared, lalu tunnel cepat (URL acak, berubah tiap restart):
cloudflared tunnel --url http://127.0.0.1:8787
# atau tunnel bernama dengan domain sendiri (URL tetap) — lebih disarankan
# supaya tidak perlu ganti URL di Saweria tiap box bangun.
```

URL yang didaftarkan di Saweria = `https://<tunnel>` + `WEBHOOK_PATH`
(mis. `https://abc.trycloudflare.com/saweria-wh-9f3ka7x2`).
Path acak + verifikasi signature = dua lapis pengaman.

## Langkah yang harus dilakukan pengguna

1. **Buat bot di BotFather** (`/newbot`), salin tokennya →
   `TELEGRAM_BOT_TOKEN` di `saweria.env` box. Jangan kirim token lewat chat.
2. **Chat ID admin**: kirim `/id` ke bot faucet Sepolia yang sudah ada,
   atau tanya agen. Isi ke `ADMIN_CHAT_ID`.
3. **Token sesi Saweria**: login saweria.co di Chrome → DevTools (F12) →
   tab Network → refresh halaman transaksi → klik request ke
   `backend.saweria.co` → salin nilai header `Authorization` →
   tempel sebagai `SAWERIA_TOKEN` di box (berlaku ±72 jam, ulangi kalau
   bot bilang token kedaluwarsa).
4. **Stream key**: dari URL widget overlay Saweria (parameter `streamKey`
   di Overlay → Alert) → `SAWERIA_STREAM_KEY`. Jangan tampilkan ke publik.
5. **Daftarkan webhook**: Saweria → Integration → Webhook (umum) →
   isi URL tunnel + `WEBHOOK_PATH`, aktifkan. Webhook Discord yang sudah
   aktif tidak terganggu.
6. Uji: kirim `/start` ke bot, cek menu Saldo; lalu donasi uji kecil /
   tombol Test di Integration untuk memastikan notifikasi masuk.

## Uji lokal (tanpa secret)

```bash
python3 test_webhook.py   # format notifikasi, signature, POST lokal
```
