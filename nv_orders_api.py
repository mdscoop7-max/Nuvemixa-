"""Beveiligde server-naar-serverkoppeling Alwaysdata-webshop -> Render-dashboard voor retouren en volgen.

Elke aanvraag is ondertekend met HMAC-SHA256 over tijdstempel, pad en inhoud met het gedeelde geheim
NUVEMIXA_RETURNS_API_SECRET (minimaal 32 tekens, alleen als omgevingsvariabele op beide servers).
Aanvragen ouder dan 5 minuten of met een al gebruikte handtekening worden geweigerd (replaybescherming).
Zonder geheim is de API uitgeschakeld (503). Er is geen CSRF-token nodig: browsers kunnen deze API niet gebruiken.
"""
import hashlib
import hmac
import json
import os
import time
from collections import defaultdict

from flask import Blueprint, jsonify, request

import nv_orders_public as public
import nv_orders_store as store
from nv_orders import OrderError

bp = Blueprint("nv_orders_api", __name__)
SECRET_ENV = "NUVEMIXA_RETURNS_API_SECRET"
MAX_SKEW = 300
MAX_BODY = 12 * 1024 * 1024
ENDPOINTS = ("nv_orders_api.api",)
_ATTEMPTS = defaultdict(list)


def secret():
    value = os.getenv(SECRET_ENV, "").strip()
    return value if len(value) >= 32 else ""


def signature(key, timestamp, path, body):
    mac = hmac.new(key.encode(), f"{timestamp}\n{path}\n".encode(), hashlib.sha256)
    mac.update(body)
    return mac.hexdigest()


def _limited(client, action):
    if action not in ("verify", "create", "proof"):
        return False
    key = f"{action}:{client}"
    now = time.monotonic()
    _ATTEMPTS[key] = [t for t in _ATTEMPTS[key] if now - t < 900] + [now]
    return len(_ATTEMPTS[key]) > (10 if action == "verify" else 20)


@bp.post("/api/retouren/v1/<action>")
def api(action):
    key = secret()
    if not key:
        return jsonify(ok=False, error="Koppeling niet geactiveerd."), 503
    body = request.get_data(cache=False)
    if len(body) > MAX_BODY:
        return jsonify(ok=False, error="Te groot."), 413
    ts = request.headers.get("X-NV-Timestamp", "")
    sig = request.headers.get("X-NV-Signature", "")
    if not ts.isdigit() or abs(time.time() - int(ts)) > MAX_SKEW:
        return jsonify(ok=False, error="Verlopen aanvraag."), 401
    if not hmac.compare_digest(signature(key, ts, request.path, body), sig):
        return jsonify(ok=False, error="Ongeldige handtekening."), 401
    with store.connect() as db:
        fresh = store.one(db.execute("INSERT INTO nv_webhook_events (provider, event_key, received_at, verified, detail)"
                                     " VALUES ('retour-api', ?, ?, 1, ?) ON CONFLICT (event_key) DO NOTHING RETURNING id",
                                     (sig, store.now(), action[:20])))
    if fresh is None:
        return jsonify(ok=False, error="Aanvraag al verwerkt."), 409
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return jsonify(ok=False, error="Ongeldige inhoud."), 400
    if not isinstance(data, dict):
        return jsonify(ok=False, error="Ongeldige inhoud."), 400
    client = str(data.get("client") or "")[:64]
    if _limited(client, action):
        return jsonify(ok=False, error="Te veel pogingen. Probeer het over 15 minuten opnieuw."), 429
    try:
        if action == "order-sync":
            import nv_webshop_sync
            return jsonify(nv_webshop_sync.ingest(data))
        if action == "withdrawal-sync":
            import nv_webshop_sync
            return jsonify(nv_webshop_sync.withdrawal(data))
        if action == "refund-status":
            import nv_webshop_sync
            return jsonify(nv_webshop_sync.refunds(data))
        if action == "verify":
            return jsonify(public.verify(data.get("order_number", ""), data.get("email", "")))
        if action == "create":
            return jsonify(public.create(data.get("order_number", ""), data.get("email", ""), data.get("name", ""),
                                         data.get("line_id"), data.get("qty"), data.get("reason", ""), data.get("note", ""),
                                         data.get("photos") or []))
        if action == "customer-orders":
            return jsonify(ok=True, orders=public.customer_orders(data.get("email", "")))
        if action == "track":
            return jsonify(public.track(data.get("token", "")))
        if action == "proof":
            return jsonify(public.add_proof(data.get("token", ""), data.get("return_number", ""), data.get("filename", ""),
                                            data.get("content_b64", ""), data.get("tracking_number", ""), data.get("carrier", "")))
        if action == "ping":
            return jsonify(ok=True, storage=store.backend())
    except OrderError as exc:
        return jsonify(ok=False, error=str(exc)), 422
    except store.StoreUnavailable:
        return jsonify(ok=False, error="Tijdelijk niet beschikbaar."), 503
    return jsonify(ok=False, error="Onbekende actie."), 404
