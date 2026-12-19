#!/usr/bin/env python3
"""Bot Telegram Saweria: notifikasi donasi (webhook resmi) + menu saldo/transaksi.

Satu file, hanya stdlib Python 3.10+. QR code opsional via paket `qrcode`.
Semua secret dibaca dari environment / file env (lihat saweria.env.example).

Cara kerja:
- Thread webhook: HTTP server kecil menerima POST dari Saweria Integration
  (path acak dari WEBHOOK_PATH), verifikasi HMAC-SHA256 pakai stream key
  (header Saweria-Callback-Signature), lalu kirim notifikasi ke admin.
- Thread bot: long-polling Telegram getUpdates, menu reply keyboard +
  inline keyboard untuk pagination transaksi.
- Saldo/transaksi: API tidak resmi backend.saweria.co dengan header
  Authorization = JWT sesi Saweria (SAWERIA_TOKEN). JWT berlaku ~72 jam,
  jadi token perlu diperbarui berkala dari browser.
"""
import hashlib
import hmac
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- konfigurasi

def load_env_file(path):
    """Baca file env sederhana KEY=VALUE (tanpa menimpa env yang sudah ada)."""
    if not path or not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env_file(os.environ.get("SAWERIA_ENV_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "saweria.env")))

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
# Multi-admin: ADMIN_CHAT_ID boleh berisi beberapa chat ID dipisah koma,
# mis. ADMIN_CHAT_ID=111111,222222 (ADMIN_CHAT_IDS juga diterima).
ADMIN_CHAT_IDS = [
    cid.strip()
    for cid in re.split(r"[,;\s]+", os.environ.get("ADMIN_CHAT_IDS") or os.environ.get("ADMIN_CHAT_ID", ""))
    if cid.strip()
]
SAWERIA_TOKEN = os.environ.get("SAWERIA_TOKEN", "")
SAWERIA_STREAM_KEY = os.environ.get("SAWERIA_STREAM_KEY", "")
SAWERIA_CF_CLEARANCE = os.environ.get("SAWERIA_CF_CLEARANCE", "")
SAWERIA_USER_AGENT = os.environ.get("SAWERIA_USER_AGENT", "")
SAWERIA_USERNAME = os.environ.get("SAWERIA_USERNAME", "cicigoodreall")
WEBHOOK_PATH = os.environ.get("WEBHOOK_PATH", "/saweria-webhook")
WEBHOOK_HOST = os.environ.get("WEBHOOK_HOST", "127.0.0.1")
WEBHOOK_PORT = int(os.environ.get("WEBHOOK_PORT", "8787"))
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"  # 1 = cetak pesan, jangan kirim ke Telegram
# Rekonsiliasi donasi yang webhook-nya kelewat (mis. box jeda paksa):
# cek berkala daftar transaksi, kirim notifikasi susulan untuk yang belum
# pernah dinotifikasi. Interval menit; 0 = mati.
RECONCILE_INTERVAL_MIN = int(os.environ.get("RECONCILE_INTERVAL_MIN", "30"))
NOTIFIED_STATE_FILE = os.environ.get(
    "NOTIFIED_STATE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "notified_donations.json"),
)

SAWERIA_API = "https://backend.saweria.co"
DONATION_LINK = f"https://saweria.co/{SAWERIA_USERNAME}"
PAGE_SIZE = 5

MENU = {
    "keyboard": [
        [{"text": "💰 Saldo"}, {"text": "🧾 Transaksi Terakhir"}],
        [{"text": "🏧 Cairkan"}, {"text": "🔗 Link Donasi"}],
        [{"text": "❓ Bantuan"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

CASHOUT_MIN = 50000
CASHOUT_FEE = 5000
# chat_id -> amount yang menunggu kode OTP 2FA (hanya bila TOTP aktif)
PENDING_OTP = {}


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


def rupiah(n):
    try:
        return "Rp" + f"{int(round(float(n))):,}".replace(",", ".")
    except (TypeError, ValueError):
        return f"Rp{n}"


# ------------------------------------------------------------------- Telegram

def tg_call(method, payload):
    if DRY_RUN:
        log("[DRY_RUN]", method, json.dumps(payload, ensure_ascii=False)[:500])
        return {"ok": True, "result": {}}
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=65) as resp:
        return json.loads(resp.read().decode())


def tg_send(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "link_preview_options": {"is_disabled": True}}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        return tg_call("sendMessage", payload)
    except Exception as exc:  # jangan sampai notifikasi gagal membunuh proses
        log("sendMessage gagal:", exc)
        return None


def tg_send_photo(chat_id, photo_bytes, caption):
    if DRY_RUN:
        log("[DRY_RUN] sendPhoto", len(photo_bytes), "bytes,", caption)
        return
    boundary = "----saweriaBotBoundary"
    body = b""
    for name, value in (("chat_id", str(chat_id)), ("caption", caption), ("parse_mode", "HTML")):
        body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; "
             f"filename=\"qr.png\"\r\nContent-Type: image/png\r\n\r\n").encode()
    body += photo_bytes + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


# ---------------------------------------------------------------- API Saweria

class SaweriaError(Exception):
    pass


FETCH_HELPER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "saweria_fetch.mjs"
)


def saweria_req(path, method="GET", payload=None):
    """Request ke backend.saweria.co lewat Chromium headless (saweria_fetch.mjs).

    Cloudflare memblokir klien non-browser dari IP server, jadi request
    dijalankan dari dalam halaman browser asli di box.
    """
    if not SAWERIA_TOKEN:
        raise SaweriaError("SAWERIA_TOKEN belum diisi di file env.")
    env = dict(os.environ, SAWERIA_TOKEN=SAWERIA_TOKEN)
    cmd = ["node", FETCH_HELPER, path, method]
    if payload is not None:
        cmd.append(json.dumps(payload))
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=120, env=env,
        )
    except Exception as exc:
        raise SaweriaError(f"Gagal menjalankan helper browser: {exc}") from exc
    try:
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        status = result["status"]
        raw = result["body"]
    except Exception as exc:
        raise SaweriaError(
            f"Helper browser gagal: {(proc.stderr or proc.stdout)[:200]}"
        ) from exc
    if "cloudflare" in raw.lower() or "<!DOCTYPE html" in raw:
        raise SaweriaError(
            "Saweria/Cloudflare memblokir akses dari box saat ini. "
            "Coba lagi beberapa menit; notifikasi donasi via webhook tetap jalan."
        )
    try:
        body = json.loads(raw)
    except Exception as exc:
        raise SaweriaError(f"Respons Saweria tidak dikenal (HTTP {status}).") from exc
    if status in (401, 403) or (
        isinstance(body, dict) and "authentication" in str(body.get("message", ""))
    ):
        raise SaweriaError(
            "Token sesi Saweria kedaluwarsa/ditolak (JWT berlaku ±72 jam). "
            "Ambil token baru dari browser lalu perbarui SAWERIA_TOKEN di box."
        )
    if status != 200:
        msg = body.get("message") if isinstance(body, dict) else None
        raise SaweriaError(
            f"API Saweria error HTTP {status}" + (f": {msg}" if msg else ".")
        )
    data = body.get("data", body) if isinstance(body, dict) else body
    if isinstance(data, dict) and "data" in data:
        data = data["data"]
    return data


def saweria_get(path):
    return saweria_req(path)


def get_balance():
    return saweria_get("/donations/balance")


def get_available_balance():
    return saweria_get("/donations/available-balance")


def get_transactions(page=1, page_size=PAGE_SIZE):
    result = saweria_get(f"/transactions?page={page}&page_size={page_size}")
    if isinstance(result, dict):  # jaga-jaga bentuk {transactions: [...]}
        for key in ("transactions", "items", "list"):
            if isinstance(result.get(key), list):
                return result[key]
        return []
    return result or []


# ------------------------------------------------------------- format pesan

def _pick(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def format_donation_notification(p):
    """Format payload webhook Saweria jadi pesan Telegram (HTML rapi)."""
    name = html.escape(str(_pick(p, "donator_name", "donatorName", default="Anonim")))
    amount = float(_pick(p, "amount_raw", "amountRaw", "amount", default=0) or 0)
    cut = _pick(p, "cut", default=None)
    message = _pick(p, "message", default="")
    etc = p.get("etc") or {}
    media = _pick(p, "media", default=None) or (etc.get("media") if isinstance(etc, dict) else None)
    lines = [
        "🎉 <b>DONASI MASUK</b>",
        f"💵 <b>{rupiah(amount)}</b>",
        f"👤 Dari <b>{name}</b>",
    ]
    if message:
        lines.append(f"<blockquote>{html.escape(str(message))}</blockquote>")
    if media:
        src = media.get("src") if isinstance(media, dict) else media
        if src:
            lines.append(f'🎬 <a href="{html.escape(str(src), quote=True)}">Media share</a>')
    if cut:
        cut = abs(float(cut))
        lines.append(f"🧾 Biaya {rupiah(cut)} · bersih <b>{rupiah(amount - cut)}</b>")
    return "\n".join(lines)


def _fmt_date_wib(raw):
    """'Tue, 15 Dec 2026 02:13:59 GMT' / ISO -> '15 Des 09:13 WIB'."""
    from datetime import datetime, timedelta, timezone
    s = str(raw or "").strip()
    for fmt in ("%a, %d %b %Y %H:%M:%S %Z", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            dt = dt.astimezone(timezone(timedelta(hours=7)))
            bulan = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
                     "Jul", "Agu", "Sep", "Okt", "Nov", "Des"][dt.month - 1]
            return f"{dt.day} {bulan} {dt:%H:%M} WIB"
        except ValueError:
            continue
    return s[:16].replace("T", " ")


def format_transaction(tx, idx=None):
    donator = tx.get("donator") or {}
    name = _pick(tx, "donator_name", "donatorName") or _pick(donator, "name", "username", default="-")
    amount = float(_pick(tx, "amount_raw", "amountRaw", "amount", default=0) or 0)
    status = str(_pick(tx, "status", default="") or "")
    typ = str(_pick(tx, "type", default="") or "").lower()
    created = _fmt_date_wib(_pick(tx, "created_at", "createdAt", default=""))
    message = _pick(tx, "message", default="")
    is_out = typ in ("cashout", "withdraw", "disbursement") or amount < 0
    icon = "🏧" if is_out else "💚"
    sign = "−" if is_out else "+"
    status_icon = {"SUCCESS": "✅", "PENDING": "⏳", "FAILED": "❌"}.get(status.upper(), "")
    head = f"{idx}. " if idx else ""
    lines = [f"{head}{icon} <b>{sign}{rupiah(abs(amount))}</b> — {html.escape(str(name))}"]
    meta = " · ".join(x for x in [created, f"{status_icon} {status.title()}" if status else ""] if x)
    if meta:
        lines.append(f"    🕐 {meta}")
    if message:
        lines.append(f"<blockquote>{html.escape(str(message))}</blockquote>")
    return "\n".join(lines)


def _amount_of(data, *keys):
    if isinstance(data, dict):
        for k in keys:
            if data.get(k) is not None:
                return float(data[k])
        return 0.0
    return float(data or 0)


def balance_text():
    total = _amount_of(get_balance(), "balance", "total", "amount")
    available = _amount_of(
        get_available_balance(), "available_balance", "available-balance", "balance"
    )
    lines = [
        "💰 <b>SALDO SAWERIA</b>",
        "",
        f"💵 Total        <b>{rupiah(total)}</b>",
        f"🏧 Siap cair    <b>{rupiah(available)}</b>",
        "",
    ]
    if available < 50000:
        lines.append(
            f"⏳ Kurang <b>{rupiah(50000 - available)}</b> lagi menuju "
            "minimum pencairan Rp50.000."
        )
    else:
        lines.append("✅ Sudah bisa dicairkan (biaya Rp5.000, lewat web).")
    return "\n".join(lines)


def transactions_view(page):
    txs = get_transactions(page)
    if not txs:
        text = "🧾 Belum ada transaksi." if page == 1 else "🧾 Sudah halaman terakhir."
    else:
        text = f"🧾 <b>TRANSAKSI TERAKHIR</b> · halaman {page}\n\n" + "\n\n".join(
            format_transaction(tx, i + 1) for i, tx in enumerate(txs)
        )
    buttons = []
    if page > 1:
        buttons.append({"text": "⬅️ Sebelumnya", "callback_data": f"tx:{page - 1}"})
    if len(txs) == PAGE_SIZE:
        buttons.append({"text": "Berikutnya ➡️", "callback_data": f"tx:{page + 1}"})
    markup = {"inline_keyboard": [buttons]} if buttons else None
    return text, markup


def cashout_info():
    """(available, bank_dict, totp_aktif) untuk menu Cairkan."""
    available = _amount_of(
        get_available_balance(), "available_balance", "available-balance", "balance"
    )
    bank = saweria_get("/auth/bank_info") or {}
    user = saweria_get("/users") or {}
    return available, bank, bool(user.get("totp"))


def _bank_label(bank):
    code = html.escape(str(bank.get("bank_code") or "-"))
    holder = html.escape(str(bank.get("account_holder_name") or "-"))
    tail = str(bank.get("account_number") or "")[-4:]
    return f"{code} ···{tail} a.n. {holder}"


def cashout_view():
    available, bank, _totp = cashout_info()
    amount = int(available)
    lines = [
        "🏧 <b>CAIRKAN SALDO</b>",
        "",
        f"💵 Siap cair     <b>{rupiah(amount)}</b>",
        f"🧾 Biaya         {rupiah(CASHOUT_FEE)}",
        f"✅ Diterima      <b>{rupiah(amount - CASHOUT_FEE)}</b>",
        f"🎯 Tujuan        {_bank_label(bank)}",
        "",
    ]
    if amount < CASHOUT_MIN:
        lines.append(
            f"⏳ Belum bisa cair — minimum {rupiah(CASHOUT_MIN)}, "
            f"kurang <b>{rupiah(CASHOUT_MIN - amount)}</b> lagi."
        )
        return "\n".join(lines), None
    lines.append("Cairkan semua saldo siap cair ke tujuan terdaftar?")
    markup = {"inline_keyboard": [[
        {"text": f"✅ Cairkan {rupiah(amount)}", "callback_data": f"co:confirm:{amount}"},
        {"text": "❌ Batal", "callback_data": "co:cancel"},
    ]]}
    return "\n".join(lines), markup


def cashout_confirm_view(amount):
    _available, bank, totp = cashout_info()
    lines = [
        "⚠️ <b>KONFIRMASI PENCAIRAN</b>",
        "",
        f"💵 Nominal       <b>{rupiah(amount)}</b>",
        f"🧾 Biaya         {rupiah(CASHOUT_FEE)}",
        f"✅ Diterima      <b>{rupiah(amount - CASHOUT_FEE)}</b>",
        f"🎯 Tujuan        {_bank_label(bank)}",
        "",
        "Tindakan ini tidak bisa dibatalkan sesudah dieksekusi.",
    ]
    if totp:
        lines.append("Akunmu memakai 2FA — sesudah konfirmasi, bot akan meminta kode OTP 6 digit.")
    markup = {"inline_keyboard": [[
        {"text": "🔥 Ya, cairkan sekarang", "callback_data": f"co:exec:{amount}"},
        {"text": "❌ Batal", "callback_data": "co:cancel"},
    ]]}
    return "\n".join(lines), markup


def cashout_execute(chat_id, amount, otp=None):
    """Eksekusi POST /donations/disburse sesudah cek ulang saldo."""
    available, bank, totp = cashout_info()
    if amount < CASHOUT_MIN:
        raise SaweriaError(f"Nominal di bawah minimum {rupiah(CASHOUT_MIN)}.")
    if amount > int(available):
        raise SaweriaError(
            f"Saldo siap cair berubah jadi {rupiah(available)} — pencairan dibatalkan, "
            "buka menu Cairkan lagi untuk nominal terbaru."
        )
    if totp and not otp:
        PENDING_OTP[chat_id] = amount
        return (
            "🔐 Akunmu memakai 2FA. Kirim kode OTP 6 digit dari aplikasi "
            f"authenticator untuk mencairkan <b>{rupiah(amount)}</b>, "
            "atau kirim /batal untuk membatalkan."
        )
    payload = {"amount": amount}
    if otp:
        payload["otp"] = otp
    saweria_req("/donations/disburse", method="POST", payload=payload)
    log("Pencairan dieksekusi:", amount)
    return (
        "✅ <b>PENCAIRAN DIAJUKAN</b>\n\n"
        f"💵 Nominal       <b>{rupiah(amount)}</b>\n"
        f"🧾 Biaya         {rupiah(CASHOUT_FEE)}\n"
        f"✅ Diterima      <b>{rupiah(amount - CASHOUT_FEE)}</b>\n"
        f"🎯 Tujuan        {_bank_label(bank)}\n\n"
        "Cek menu Transaksi Terakhir untuk statusnya."
    )


def qr_png_bytes():
    try:
        import io
        import qrcode  # opsional: pip install qrcode[pil]
    except ImportError:
        return None
    buf = io.BytesIO()
    qrcode.make(DONATION_LINK).save(buf, format="PNG")
    return buf.getvalue()


HELP_TEXT = (
    "❓ <b>BOT SAWERIA</b>\n\n"
    "💰 <b>Saldo</b> — total &amp; siap cair\n"
    "🧾 <b>Transaksi Terakhir</b> — riwayat dukungan &amp; pencairan\n"
    "🏧 <b>Cairkan</b> — cairkan saldo ke tujuan terdaftar (konfirmasi 2 langkah)\n"
    "🔗 <b>Link Donasi</b> — link publik + QR code\n\n"
    "<blockquote>Notifikasi donasi masuk dikirim otomatis lewat webhook Saweria. "
    "Pengaturan &amp; ganti rekening tetap lewat web saweria.co.</blockquote>"
)


# ------------------------------------------------- rekonsiliasi donasi susulan
# Webhook hanya jalan kalau box hidup saat donasi masuk. Box free plan jeda
# paksa ±2 jam 20 menit tiap ±10 jam 20 menit, jadi donasi yang masuk saat
# jeda bisa tidak pernah dinotifikasi. Thread ini mengecek daftar transaksi
# berkala dan mengirim notifikasi susulan untuk donasi yang belum tercatat
# pernah dinotifikasi (dedupe pakai id transaksi + sidik jari
# nominal/nama/pesan, karena id webhook belum tentu sama dengan id transaksi).

_state_lock = threading.Lock()


def _donation_fingerprint(amount, name, message):
    raw = f"{int(round(float(amount or 0)))}|{str(name or '').strip().lower()}|{str(message or '').strip()}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _load_notified_state():
    try:
        with open(NOTIFIED_STATE_FILE, encoding="utf-8") as fh:
            state = json.load(fh)
        if isinstance(state, dict):
            state.setdefault("ids", [])
            state.setdefault("fingerprints", [])
            state.setdefault("initialized", False)
            return state
    except (OSError, ValueError):
        pass
    return {"ids": [], "fingerprints": [], "initialized": False}


def _save_notified_state(state):
    now = time.time()
    state["ids"] = state["ids"][-500:]
    state["fingerprints"] = [
        f for f in state["fingerprints"] if now - f.get("ts", 0) < 7 * 86400
    ][-500:]
    tmp = NOTIFIED_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, NOTIFIED_STATE_FILE)


def record_notified(tx_id, amount, name, message):
    """Catat donasi yang sudah dinotifikasi (dipanggil handler webhook)."""
    with _state_lock:
        state = _load_notified_state()
        if tx_id and str(tx_id) not in state["ids"]:
            state["ids"].append(str(tx_id))
        fp = _donation_fingerprint(amount, name, message)
        if fp not in [f.get("fp") for f in state["fingerprints"]]:
            state["fingerprints"].append({"fp": fp, "ts": time.time()})
        state["initialized"] = True
        _save_notified_state(state)


def _tx_fields(tx):
    donator = tx.get("donator") or {}
    name = _pick(tx, "donator_name", "donatorName") or _pick(
        donator, "name", "username", default="Anonim")
    amount = float(_pick(tx, "amount_raw", "amountRaw", "amount", default=0) or 0)
    message = _pick(tx, "message", default="")
    tx_id = str(_pick(tx, "id", "_id", default="") or "")
    status = str(_pick(tx, "status", default="") or "").upper()
    typ = str(_pick(tx, "type", default="") or "").lower()
    return tx_id, amount, name, message, status, typ


def reconcile_once():
    """Satu putaran cek transaksi; kembalikan jumlah notifikasi susulan."""
    txs = get_transactions(1, 20)
    incoming = []
    for tx in txs:
        tx_id, amount, name, message, status, typ = _tx_fields(tx)
        if amount <= 0 or typ in ("cashout", "withdraw", "disbursement"):
            continue
        if status not in ("SUCCESS", ""):
            continue
        incoming.append((tx_id, amount, name, message))
    with _state_lock:
        state = _load_notified_state()
        if not state["initialized"]:
            # Pemasangan pertama: catat yang sudah ada tanpa notifikasi,
            # supaya donasi lama tidak terkirim ulang sebagai susulan.
            for tx_id, amount, name, message in incoming:
                if tx_id and tx_id not in state["ids"]:
                    state["ids"].append(tx_id)
                state["fingerprints"].append(
                    {"fp": _donation_fingerprint(amount, name, message),
                     "ts": time.time()})
            state["initialized"] = True
            _save_notified_state(state)
            log(f"Rekonsiliasi: {len(incoming)} transaksi lama dicatat, tanpa notifikasi.")
            return 0
        known_ids = set(state["ids"])
        known_fps = {f.get("fp") for f in state["fingerprints"]}
        sent = 0
        for tx_id, amount, name, message in reversed(incoming):
            fp = _donation_fingerprint(amount, name, message)
            if (tx_id and tx_id in known_ids) or fp in known_fps:
                if tx_id and tx_id not in known_ids:
                    state["ids"].append(tx_id)
                    known_ids.add(tx_id)
                continue
            lines = [
                "🎉 <b>DONASI MASUK</b> <i>(susulan)</i>",
                f"💵 <b>{rupiah(amount)}</b>",
                f"👤 Dari <b>{html.escape(str(name))}</b>",
            ]
            if message:
                lines.append(f"<blockquote>{html.escape(str(message))}</blockquote>")
            lines.append(
                "<i>Webhook-nya kelewat (box sempat jeda), "
                "ketahuan dari cek transaksi berkala.</i>")
            for admin_id in ADMIN_CHAT_IDS:
                tg_send(admin_id, "\n".join(lines))
            log("Rekonsiliasi: notifikasi susulan", tx_id, amount)
            if tx_id:
                state["ids"].append(tx_id)
                known_ids.add(tx_id)
            state["fingerprints"].append({"fp": fp, "ts": time.time()})
            known_fps.add(fp)
            sent += 1
        _save_notified_state(state)
        return sent


def reconcile_loop():
    if RECONCILE_INTERVAL_MIN <= 0:
        log("Rekonsiliasi donasi susulan mati (RECONCILE_INTERVAL_MIN=0).")
        return
    log(f"Rekonsiliasi donasi susulan jalan tiap {RECONCILE_INTERVAL_MIN} menit.")
    time.sleep(120)  # beri waktu proses utama settle dulu
    while True:
        try:
            reconcile_once()
        except Exception as exc:  # token kedaluwarsa/Cloudflare: log saja, jangan spam
            log("Rekonsiliasi gagal (dilewati):", exc)
        time.sleep(RECONCILE_INTERVAL_MIN * 60)


# ------------------------------------------------------------------- webhook

def verify_signature(payload, signature):
    """HMAC-SHA256 stream key atas version+id+amount_raw+donator_name+donator_email."""
    if not SAWERIA_STREAM_KEY:
        return True  # verifikasi mati kalau stream key tidak diisi (tidak disarankan)
    if not signature:
        return False
    data = "".join(str(payload.get(k, "")) for k in
                   ("version", "id", "amount_raw", "donator_name", "donator_email"))
    expected = hmac.new(SAWERIA_STREAM_KEY.encode(), data.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


class WebhookHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._reply(200, {"ok": True, "service": "saweria-bot"})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != WEBHOOK_PATH:
            self._reply(404, {"ok": False})
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode() or "{}")
        except (ValueError, UnicodeDecodeError):
            self._reply(400, {"ok": False, "error": "invalid json"})
            return
        signature = self.headers.get("Saweria-Callback-Signature", "")
        if not verify_signature(payload, signature):
            log("Webhook ditolak: signature tidak valid")
            self._reply(401, {"ok": False, "error": "invalid signature"})
            return
        log("Webhook donasi:", payload.get("id"), payload.get("amount_raw"))
        notification = format_donation_notification(payload)
        for admin_id in ADMIN_CHAT_IDS:
            tg_send(admin_id, notification)
        try:
            record_notified(
                payload.get("id"),
                _pick(payload, "amount_raw", "amountRaw", "amount", default=0),
                _pick(payload, "donator_name", "donatorName", default="Anonim"),
                _pick(payload, "message", default=""),
            )
        except Exception as exc:
            log("Catat notifikasi webhook gagal:", exc)
        self._reply(200, {"ok": True})

    def _reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # senyapkan log bawaan http.server
        pass


def run_webhook_server():
    server = ThreadingHTTPServer((WEBHOOK_HOST, WEBHOOK_PORT), WebhookHandler)
    log(f"Webhook server dengar di {WEBHOOK_HOST}:{WEBHOOK_PORT}{WEBHOOK_PATH}")
    server.serve_forever()


# ------------------------------------------------------------------ bot loop

def is_admin(chat_id):
    return str(chat_id) in ADMIN_CHAT_IDS


def handle_message(msg):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    if not is_admin(chat_id):
        log("Pesan dari non-admin diabaikan:", chat_id)
        return
    try:
        if chat_id in PENDING_OTP and text == "/batal":
            PENDING_OTP.pop(chat_id, None)
            tg_send(chat_id, "❌ Pencairan dibatalkan.", MENU)
        elif chat_id in PENDING_OTP and text.isdigit() and len(text) == 6:
            amount = PENDING_OTP.pop(chat_id)
            tg_send(chat_id, cashout_execute(chat_id, amount, otp=text), MENU)
        elif text in ("/start", "/menu"):
            tg_send(
                chat_id,
                "👋 <b>Bot Saweria siap!</b>\n\n"
                "Notifikasi donasi masuk otomatis ke sini. "
                "Pilih menu di bawah buat cek saldo &amp; transaksi. 👇",
                MENU,
            )
        elif text in ("💰 Saldo", "/saldo"):
            tg_send(chat_id, balance_text(), MENU)
        elif text in ("🧾 Transaksi Terakhir", "/transaksi"):
            view, markup = transactions_view(1)
            tg_send(chat_id, view, markup)
        elif text in ("🏧 Cairkan", "/cairkan"):
            view, markup = cashout_view()
            tg_send(chat_id, view, markup or MENU)
        elif text in ("🔗 Link Donasi", "/link"):
            qr = qr_png_bytes()
            if qr:
                tg_send_photo(chat_id, qr, f"🔗 {DONATION_LINK}")
            else:
                tg_send(chat_id, f"🔗 Link donasi:\n{DONATION_LINK}", MENU)
        elif text in ("❓ Bantuan", "/help"):
            tg_send(chat_id, HELP_TEXT, MENU)
        else:
            tg_send(chat_id, "Pakai menu di bawah ya. 👇", MENU)
    except SaweriaError as exc:
        tg_send(chat_id, f"⚠️ {html.escape(str(exc))}", MENU)
    except Exception as exc:
        log("handle_message error:", exc)
        tg_send(chat_id, "⚠️ Ada error, coba lagi sebentar.", MENU)


def handle_callback(cb):
    chat_id = cb["message"]["chat"]["id"]
    data = cb.get("data") or ""
    try:
        tg_call("answerCallbackQuery", {"callback_query_id": cb["id"]})
    except Exception:
        pass
    if not is_admin(chat_id):
        return
    try:
        if data.startswith("tx:"):
            page = max(1, int(data.split(":", 1)[1]))
            view, markup = transactions_view(page)
        elif data == "co:cancel":
            PENDING_OTP.pop(chat_id, None)
            view, markup = "❌ Pencairan dibatalkan.", None
        elif data.startswith("co:confirm:"):
            view, markup = cashout_confirm_view(int(data.rsplit(":", 1)[1]))
        elif data.startswith("co:exec:"):
            view, markup = cashout_execute(chat_id, int(data.rsplit(":", 1)[1])), None
        else:
            return
        payload = {"chat_id": chat_id, "message_id": cb["message"]["message_id"],
                   "text": view, "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": True}}
        if markup:
            payload["reply_markup"] = markup
        tg_call("editMessageText", payload)
    except SaweriaError as exc:
        tg_send(chat_id, f"⚠️ {html.escape(str(exc))}", MENU)
    except Exception as exc:
        log("handle_callback error:", exc)


def run_bot():
    if not BOT_TOKEN:
        log("TELEGRAM_BOT_TOKEN kosong — bot polling tidak jalan (webhook saja).")
        return
    offset = 0
    log("Bot polling mulai.")
    while True:
        try:
            resp = tg_call("getUpdates", {"offset": offset, "timeout": 50,
                                          "allowed_updates": ["message", "callback_query"]})
            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                if "message" in update:
                    handle_message(update["message"])
                elif "callback_query" in update:
                    handle_callback(update["callback_query"])
        except Exception as exc:
            log("Polling error:", exc)
            time.sleep(5)


def main():
    if not ADMIN_CHAT_IDS:
        log("PERINGATAN: ADMIN_CHAT_ID kosong, notifikasi & menu tidak akan terkirim ke siapa pun.")
    else:
        log(f"Admin terdaftar: {len(ADMIN_CHAT_IDS)} chat")
    if not SAWERIA_STREAM_KEY:
        log("PERINGATAN: SAWERIA_STREAM_KEY kosong, verifikasi signature webhook MATI.")
    threading.Thread(target=run_webhook_server, daemon=True).start()
    if SAWERIA_TOKEN and ADMIN_CHAT_IDS:
        threading.Thread(target=reconcile_loop, daemon=True).start()
    run_bot()
    # Kalau bot polling mati (token kosong), jaga proses tetap hidup untuk webhook.
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    sys.exit(main())
