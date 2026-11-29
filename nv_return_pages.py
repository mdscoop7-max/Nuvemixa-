"""NUVEMIXA retourformulier, bestelling volgen en 'Mijn bestellingen' voor de webshop.

Dit bestand is identiek in de webshop (Alwaysdata) en het dashboard (Render). Het bevat GEEN retourlogica en
GEEN database: alles gaat via de ondertekende API van het dashboard (nv_orders_api), zodat er maar één
retoursysteem is. Instellingen (alleen omgevingsvariabelen, nooit in Git):

- NUVEMIXA_RETURNS_API_URL     bijv. https://trendmix.onrender.com  (webshop -> dashboard)
- NUVEMIXA_RETURNS_API_SECRET  gedeeld geheim, minimaal 32 tekens, op beide servers gelijk
- NUVEMIXA_RETURNS_DIRECT=1    alleen op het dashboard zelf / lokaal: rechtstreeks aanroepen zonder HTTP
"""
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import time

import requests
from flask import Blueprint, abort, current_app, jsonify, redirect, render_template, request, session, url_for

bp = Blueprint("nv_return_pages", __name__)
UPLOAD_ENDPOINTS = ("nv_return_pages.return_form", "nv_return_pages.track_proof")
MAX_PHOTO = 5 * 1024 * 1024
MAX_PHOTOS = 6
REASONS = (("bedenktijd", "Bedenktijd / niet meer nodig"), ("bevalt_niet", "Past of bevalt niet"),
           ("defect", "Defect of beschadigd"), ("verkeerd", "Verkeerd product ontvangen"), ("anders", "Anders"))
UNAVAILABLE = "Het retourformulier is tijdelijk niet beschikbaar. Probeer het later opnieuw of neem contact met ons op."


class ReturnServiceError(RuntimeError):
    pass


# ------------------------------------------------------------------ koppeling met het dashboard ---------------------
def _client_id():
    ip = (request.headers.get("X-Forwarded-For") or request.remote_addr or "").split(",")[0].strip()
    return hashlib.sha256(("nv-retour|" + ip).encode()).hexdigest()[:32]


def call(action, payload, http=requests):
    """Roept het dashboard aan. Geeft het JSON-antwoord terug (met ok/error) of gooit ReturnServiceError."""
    payload = dict(payload, client=_client_id(), nonce=secrets.token_hex(12))  # unieke handtekening per aanvraag
    if os.getenv("NUVEMIXA_RETURNS_DIRECT") == "1":
        import nv_orders_public as public
        from nv_orders import OrderError
        from nv_orders_store import StoreUnavailable
        try:
            if action == "verify":
                return public.verify(payload.get("order_number", ""), payload.get("email", ""))
            if action == "create":
                return public.create(payload["order_number"], payload["email"], payload["name"], payload["line_id"], payload["qty"],
                                     payload.get("reason", ""), payload.get("note", ""), payload.get("photos") or [])
            if action == "customer-orders":
                return {"ok": True, "orders": public.customer_orders(payload.get("email", ""))}
            if action == "track":
                return public.track(payload.get("token", ""))
            if action == "proof":
                return public.add_proof(payload["token"], payload["return_number"], payload.get("filename", ""),
                                        payload.get("content_b64", ""), payload.get("tracking_number", ""), payload.get("carrier", ""))
        except OrderError as exc:
            return {"ok": False, "error": str(exc)}
        except StoreUnavailable as exc:
            raise ReturnServiceError(str(exc)) from exc
        raise ReturnServiceError("Onbekende actie")
    base = os.getenv("NUVEMIXA_RETURNS_API_URL", "").strip().rstrip("/")
    secret = os.getenv("NUVEMIXA_RETURNS_API_SECRET", "").strip()
    if not base.startswith("https://") or len(secret) < 32:
        raise ReturnServiceError("Retourkoppeling niet ingesteld")
    path = f"/api/retouren/v1/{action}"
    body = json.dumps(payload, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    mac = hmac.new(secret.encode(), f"{ts}\n{path}\n".encode(), hashlib.sha256)
    mac.update(body)
    try:
        # Render (gratis plan) kan na inactiviteit tot ±50 s nodig hebben om op te starten.
        resp = http.post(base + path, data=body, timeout=(6, 60), allow_redirects=False,
                         headers={"Content-Type": "application/json", "X-NV-Timestamp": ts, "X-NV-Signature": mac.hexdigest(),
                                  "User-Agent": "NUVEMIXA-Webshop-Retour/1.0"})
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise ReturnServiceError(exc.__class__.__name__) from exc
    if resp.status_code in (401, 409, 413, 503) or not isinstance(data, dict):
        raise ReturnServiceError(f"HTTP {resp.status_code}")
    return data


def _customer():
    getter = current_app.extensions.get("nuvemixa_current_customer")
    try:
        return getter() if getter else None
    except Exception:  # noqa: BLE001
        return None


def _render(template, status=200, **context):
    resp = current_app.make_response((render_template(template, reasons=REASONS, **context), status))
    resp.headers["Cache-Control"] = "no-store, private"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


def _shrink(data):
    """Verkleint foto's vóór verzending (kleiner, sneller) en verwijdert EXIF/GPS. Zonder Pillow: ongewijzigd."""
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            img.thumbnail((1800, 1800))
            out = io.BytesIO()
            img.convert("RGB").save(out, "JPEG", quality=82, optimize=True)
            return out.getvalue()
    except Exception:  # noqa: BLE001
        return data


def _read_photos(field):
    files = [f for f in request.files.getlist(field) if f and f.filename]
    if len(files) > MAX_PHOTOS:
        raise ValueError(f"Je kunt maximaal {MAX_PHOTOS} foto's toevoegen.")
    photos = []
    for f in files:
        data = f.read(MAX_PHOTO + 1)
        if len(data) > MAX_PHOTO:
            raise ValueError("Een foto mag maximaal 5 MB zijn.")
        if not (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"):
            raise ValueError("Alleen JPG- of PNG-foto's zijn toegestaan.")
        photos.append({"filename": re.sub(r"[^A-Za-z0-9._-]+", "_", f.filename)[-80:],
                       "content_b64": base64.b64encode(_shrink(data)).decode()})
    return photos


# ------------------------------------------------------------------ retourformulier -----------------------------------
@bp.route("/retour-aanmelden", methods=["GET", "POST"])
def return_form():
    customer = _customer()
    form = {"name": (customer or {}).get("name", ""), "email": (customer or {}).get("email", ""),
            "order_number": request.args.get("bestelling", "")[:40]}
    lines, errors = None, {}
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip()[:2000 if k == "note" else 254] for k in
                ("name", "email", "order_number", "product", "qty", "reason", "note")}
        form["email"] = form["email"].lower()
        form["order_number"] = form["order_number"].upper()
        if not form["name"]:
            errors["name"] = "Vul je voor- en achternaam in."
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", form["email"]):
            errors["email"] = "Vul een geldig e-mailadres in."
        if not form["order_number"]:
            errors["order_number"] = "Vul je bestelnummer in."
        if form["reason"] and form["reason"] not in dict(REASONS):
            errors["reason"] = "Kies een reden uit de lijst."
        try:
            if not errors:
                checked = call("verify", {"order_number": form["order_number"], "email": form["email"]})
                if not checked.get("ok"):
                    errors["order_number"] = checked.get("error") or "Bestelling niet gevonden."
                else:
                    lines = [l for l in checked["lines"] if l["available"] > 0]
                    if not lines:
                        errors["product"] = "Alle producten van deze bestelling zijn al aangemeld voor retour."
                    elif not form["product"].isdigit() or int(form["product"]) not in {l["id"] for l in lines}:
                        errors["product"] = "Selecteer het product dat je wilt retourneren."
            if not errors:
                photos = _read_photos("photos")
                result = call("create", {"order_number": form["order_number"], "email": form["email"], "name": form["name"],
                                         "line_id": int(form["product"]), "qty": int(form["qty"] or 1) if form["qty"].isdigit() else 1,
                                         "reason": form["reason"], "note": form["note"], "photos": photos})
                if result.get("ok"):
                    session["nv_retour_result"] = {"returns": result["returns"], "duplicate": result.get("duplicate", False),
                                                   "token": result["token"], "at": time.time()}
                    return redirect(url_for("nv_return_pages.return_done"), code=303)
                errors["form"] = result.get("error") or "De retour kon niet worden aangemeld."
        except ValueError as exc:
            errors["photos"] = str(exc)
        except ReturnServiceError:
            current_app.logger.warning("Retourkoppeling niet bereikbaar")
            errors["form"] = UNAVAILABLE
    return _render("retour_aanmelden.html", 400 if errors else 200, step="form", form=form, lines=lines, errors=errors,
                   customer=customer)


@bp.post("/retour-aanmelden/producten")
def return_products():
    """Vult het productmenu nadat e-mail en bestelnummer zijn ingevuld (zelfde controle als bij verzenden)."""
    email = request.form.get("email", "").strip().lower()[:254]
    number = request.form.get("order_number", "").strip().upper()[:40]
    if not email or not number:
        return jsonify(ok=False, error="Vul je e-mailadres en bestelnummer in."), 400
    try:
        checked = call("verify", {"order_number": number, "email": email})
    except ReturnServiceError:
        return jsonify(ok=False, error=UNAVAILABLE), 503
    if not checked.get("ok"):
        return jsonify(ok=False, error=checked.get("error") or "Bestelling niet gevonden."), 404
    lines = [{k: l.get(k, "") for k in ("id", "name", "available", "sku", "image")} for l in checked["lines"] if l["available"] > 0]
    if not lines:
        return jsonify(ok=False, error="Alle producten van deze bestelling zijn al aangemeld voor retour."), 409
    return jsonify(ok=True, lines=lines, withdrawal_open=checked.get("withdrawal_open", True))


@bp.get("/retour-aanmelden/bevestiging")
def return_done():
    result = session.get("nv_retour_result")
    if not result or time.time() - result.get("at", 0) > 3600:
        return redirect(url_for("nv_return_pages.return_form"))
    return _render("retour_aanmelden.html", step="done", result=result,
                   track_url=url_for("nv_return_pages.track_view", token=result["token"]))


# ------------------------------------------------------------------ bestelling en retour volgen -----------------------
@bp.route("/bestelling-volgen", methods=["GET", "POST"])
def track_lookup():
    error = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()[:254]
        number = request.form.get("order_number", "").strip().upper()[:40]
        try:
            checked = call("verify", {"order_number": number, "email": email}) if email and number else {"ok": False}
            if checked.get("ok"):
                orders = call("customer-orders", {"email": email}).get("orders", [])
                match = next((o for o in orders if o["order_number"] == checked["order_number"]), None)
                if match:
                    return redirect(url_for("nv_return_pages.track_view", token=match["token"]), code=303)
            error = checked.get("error") or "Vul je bestelnummer en e-mailadres in."
        except ReturnServiceError:
            error = UNAVAILABLE
    return _render("bestelling_volgen.html", 400 if error else 200, mode="lookup", error=error)


@bp.get("/bestelling-volgen/<token>")
def track_view(token):
    if not re.fullmatch(r"[A-Za-z0-9._-]{20,400}", token):
        abort(404)
    try:
        data = call("track", {"token": token})
    except ReturnServiceError:
        return _render("bestelling_volgen.html", 503, mode="lookup", error=UNAVAILABLE)
    if not data.get("ok"):
        return _render("bestelling_volgen.html", 403, mode="lookup", error=data.get("error", ""))
    return _render("bestelling_volgen.html", mode="view", data=data, token=token, message=request.args.get("m", ""))


@bp.post("/bestelling-volgen/<token>/verzendbewijs")
def track_proof(token):
    if not re.fullmatch(r"[A-Za-z0-9._-]{20,400}", token):
        abort(404)
    upload = request.files.get("proof")
    content, filename = "", ""
    if upload and upload.filename:
        data = upload.read(MAX_PHOTO + 1)
        if len(data) > MAX_PHOTO:
            return redirect(url_for("nv_return_pages.track_view", token=token, m="Het bestand is groter dan 5 MB."), code=303)
        if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
            data = _shrink(data)
        content, filename = base64.b64encode(data).decode(), upload.filename
    try:
        result = call("proof", {"token": token, "return_number": request.form.get("return_number", "")[:40],
                                "filename": filename, "content_b64": content,
                                "tracking_number": request.form.get("tracking_number", "").strip()[:60],
                                "carrier": request.form.get("carrier", "")[:20]})
        message = "Dank je! We hebben je verzendbewijs ontvangen." if result.get("ok") else result.get("error", "")
    except ReturnServiceError:
        message = UNAVAILABLE
    return redirect(url_for("nv_return_pages.track_view", token=token, m=message), code=303)


@bp.get("/account/bestellingen")
def my_orders():
    customer = _customer()
    if not customer:
        return redirect(url_for("account"))
    try:
        orders = call("customer-orders", {"email": customer["email"]}).get("orders", [])
        error = ""
    except ReturnServiceError:
        orders, error = [], UNAVAILABLE
    return _render("bestelling_volgen.html", mode="account", orders=orders, error=error, customer=customer)
