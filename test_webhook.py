#!/usr/bin/env python3
"""Uji lokal tanpa secret asli: format notifikasi, signature, POST webhook."""
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.request

os.environ.update({
    "DRY_RUN": "1",
    "ADMIN_CHAT_ID": "12345",
    "SAWERIA_STREAM_KEY": "stream-key-contoh",
    "WEBHOOK_PATH": "/saweria-wh-test",
    "WEBHOOK_PORT": "18787",
})

import bot  # noqa: E402

PAYLOAD = {
    "version": "2022.01",
    "created_at": "2026-12-15T02:00:00+00:00",
    "id": "00000000-0000-0000-0000-000000000001",
    "type": "donation",
    "amount_raw": 69420,
    "cut": 3471,
    "donator_name": "Someguy <b>",
    "donator_email": "someguy@example.com",
    "donator_is_user": False,
    "message": "SEMANGAT STREAMNYA!",
    "etc": {"amount_to_display": 69420},
}


def signature(payload, key):
    data = "".join(str(payload[k]) for k in
                   ("version", "id", "amount_raw", "donator_name", "donator_email"))
    return hmac.new(key.encode(), data.encode(), hashlib.sha256).hexdigest()


def post(payload, sig):
    req = urllib.request.Request(
        "http://127.0.0.1:18787/saweria-wh-test",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Saweria-Callback-Signature": sig},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def main():
    print("== format notifikasi ==")
    print(bot.format_donation_notification(PAYLOAD))
    assert "Rp69.420" in bot.format_donation_notification(PAYLOAD)
    assert "<b>" not in bot.format_donation_notification(PAYLOAD).split("Dari:")[1].split("\n")[0].replace("<b>Someguy", "")

    print("\n== format transaksi ==")
    tx = {"amount_raw": 10000, "donator": {"name": "Budi"}, "status": "SUCCESS",
          "type": "donation", "created_at": "2026-12-14T10:30:00+07:00",
          "message": "halo"}
    print(bot.format_transaction(tx))

    good = signature(PAYLOAD, "stream-key-contoh")
    assert bot.verify_signature(PAYLOAD, good), "signature valid harus lolos"
    assert not bot.verify_signature(PAYLOAD, "0" * 64), "signature palsu harus ditolak"
    print("\nverifikasi signature: OK")

    threading.Thread(target=bot.run_webhook_server, daemon=True).start()
    time.sleep(0.5)
    assert post(PAYLOAD, good) == 200, "POST valid harus 200"
    assert post(PAYLOAD, "0" * 64) == 401, "POST signature palsu harus 401"
    print("POST webhook lokal: 200 untuk valid, 401 untuk palsu — OK")
    print("\nSEMUA UJI LULUS")


if __name__ == "__main__":
    main()
