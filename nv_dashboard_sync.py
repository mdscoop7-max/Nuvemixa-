"""Opt-in test bridge. Atomic outbox; run explicitly, never in the checkout.

Usage: python nv_dashboard_sync.py --limit 20
Alwaysdata installation and a shared server-side secret are separate activation
steps. Only SIM orders and non-deliverable test email addresses are supported.
"""
import argparse
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import urlsplit

import requests


SCHEMA = """CREATE TABLE IF NOT EXISTS nv_dashboard_outbox (
 id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE, action TEXT NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 next_at INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', sent_at INTEGER);
 CREATE TABLE IF NOT EXISTS nv_dashboard_sequences(order_id TEXT PRIMARY KEY, sequence INTEGER NOT NULL);"""


def enabled():
    return os.getenv("NUVEMIXA_WEBSHOP_SYNC_TEST", "") == "1"


def enqueue(conn, order_id, withdrawal=False):
    if not enabled():
        return
    row = conn.execute("SELECT * FROM nv_orders WHERE id=?", (order_id,)).fetchone()
    if not row or row["mode"] != "simulation":
        return
    order = dict(row)
    address, totals, items = (json.loads(order[k]) for k in ("address", "totals", "items"))
    email = address.get("email", "").lower()
    if not email.endswith((".invalid", "@example.com", "@example.test", "@example.invalid")):
        return
    if withdrawal:
        record = conn.execute("SELECT * FROM nv_withdrawals WHERE order_id=?", (order_id,)).fetchone()
        payload = dict(order_number=order_id, created=record["created"])
        key, action = "withdrawal:" + order_id, "withdrawal-sync"
    else:
        seq = conn.execute("INSERT INTO nv_dashboard_sequences VALUES (?,1) ON CONFLICT(order_id) DO UPDATE SET sequence=sequence+1 RETURNING sequence", (order_id,)).fetchone()[0]
        lines = []
        for line in items:
            product = conn.execute("SELECT data FROM nv_products WHERE id=?", (line.get("product_url") or str(line["product_id"]),)).fetchone()
            product = json.loads(product[0]) if product else {}
            lines.append(dict(product_id=str(line["product_id"]), name=line["name"], sku=line.get("sku") or product.get("sku", ""),
                              supplier_slug=line.get("supplier_id") or product.get("supplier_id", ""), image=line.get("image", ""),
                              qty=line["qty"], unit_cents=line["unit_cents"], discount_cents=line["discount_cents"]))
        payload = dict(order_number=order_id, mode="simulation", sequence=seq, status=order["status"],
                       created=order["created"], email=email, name=address.get("name") or (address.get("first_name", "") + " " + address.get("last_name", "")).strip() or "TEST klant", country=address["country"],
                       lines=lines, shipping_cents=totals["shipping_cents"], total_cents=totals["total_cents"], discount_cents=totals["discount_cents"])
        key, action = "order:" + order_id + ":" + str(seq), "order-sync"
    conn.execute("INSERT INTO nv_dashboard_outbox(event_key,action,payload) VALUES (?,?,?) ON CONFLICT(event_key) DO NOTHING", (key, action, json.dumps(payload)))


def call(action, payload, http=requests):
    origin = os.getenv("NUVEMIXA_DASHBOARD_SYNC_URL", "https://trendmix.onrender.com").rstrip("/")
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or parsed.hostname != "trendmix.onrender.com" or parsed.port not in (None,443) or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError("invalid_dashboard_origin")
    key = os.getenv("NUVEMIXA_RETURNS_API_SECRET", "")
    if len(key) < 32:
        raise ValueError("missing_sync_secret")
    path = "/api/retouren/v1/" + action
    body = json.dumps(dict(payload, nonce=secrets.token_hex(12)), sort_keys=True).encode()
    stamp = str(int(time.time()))
    signature = hmac.new(key.encode(), (stamp + "\n" + path + "\n").encode() + body, hashlib.sha256).hexdigest()
    response = http.post(origin + path, data=body, headers={"Content-Type":"application/json", "X-NV-Timestamp":stamp, "X-NV-Signature":signature}, timeout=12, allow_redirects=False)
    if response.status_code != 200:
        raise ValueError("sync_http_" + str(response.status_code))
    result = response.json()
    if not result.get("ok"):
        raise ValueError("sync_not_confirmed")
    return result


def flush(limit=20, http=requests):
    if not enabled():
        return dict(enabled=False, sent=0, failed=0)
    import nv_store as store
    sent = failed = 0
    with store.db() as conn:
        pending = [dict(r) for r in conn.execute("SELECT * FROM nv_dashboard_outbox WHERE state='pending' AND next_at<=? ORDER BY id LIMIT ?", (store.now(), min(max(limit,1),100)))]
    for event in pending:
        try:
            call(event["action"], json.loads(event["payload"]), http)
        except (requests.RequestException, ValueError, TypeError):
            failed += 1
            with store.db(True) as conn:
                conn.execute("UPDATE nv_dashboard_outbox SET attempts=attempts+1,next_at=?,last_error='Synchronisatie niet bevestigd' WHERE id=? AND state='pending'", (store.now()+min(3600,2**min(event["attempts"]+4,12)),event["id"]))
            continue
        with store.db(True) as conn:
            conn.execute("UPDATE nv_dashboard_outbox SET state='sent',sent_at=?,last_error='' WHERE id=?", (store.now(),event["id"]))
        sent += 1
    return dict(enabled=True, sent=sent, failed=failed)


def reconcile_refund(order_id, http=requests):
    if not enabled():
        return False
    import nv_store as store
    with store.db() as conn:
        row = conn.execute("SELECT * FROM nv_orders WHERE id=? AND mode='simulation'", (order_id,)).fetchone()
    if not row:
        return False
    result = call("refund-status", dict(order_number=order_id), http)
    total = result.get("refunded_cents")
    if result.get("simulation") is not True or type(total) is not int or not row["refunded"] <= total <= json.loads(row["totals"])["total_cents"]:
        raise ValueError("invalid_refund_total")
    if total > row["refunded"]:
        store.refund(order_id, total-row["refunded"], "dashboard-refund:" + order_id + ":" + str(total))
        return True
    return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    print(json.dumps(flush(args.limit)))
