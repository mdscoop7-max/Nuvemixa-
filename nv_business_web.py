"""Owner-only profile editing, with the existing CSRF, 2FA and freeze guards."""
import re
from pathlib import Path
from urllib.parse import urlsplit, unquote

from flask import Blueprint, abort, current_app, flash, redirect, request, url_for

import nv_freeze
import nv_orders_store as store

bp = Blueprint("nv_business", __name__)


@bp.post("/admin/business/profile")
def profile_save():
    from nv_dashboard_manager import admin
    if not admin():
        abort(403)
    if nv_freeze.frozen():
        abort(503)
    values = {k: request.form.get(k, "").strip() for k in ("name", "legal_name", "kvk", "vat", "email", "address", "color", "logo")}
    error = None
    if not values["name"] or any(len(v) > (250 if k in ("address", "logo") else 80) for k, v in values.items()):
        error = "Vul een bedrijfsnaam in en houd de velden binnen de aangegeven lengte."
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", values["color"]):
        error = "Kies een geldige bedrijfskleur."
    if values["email"] and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", values["email"]):
        error = "Vul een geldig zakelijk e-mailadres in."
    parsed = urlsplit(values["logo"])
    static = Path(current_app.static_folder).resolve()
    target = (static / unquote(parsed.path).removeprefix("/static/")).resolve()
    if (parsed.scheme or parsed.netloc or not parsed.path.startswith("/static/")
            or not target.is_relative_to(static) or not target.is_file()
            or target.suffix.lower() not in (".png", ".jpg", ".jpeg", ".svg", ".webp")):
        error = "Kies een bestaand afbeeldingsbestand onder /static/."
    if error:
        flash(error, "error")
    else:
        try:
            with store.connect() as db:
                for k, value in values.items():
                    store.set_setting(db, "business_" + k, value, "eigenaar")
            flash("Bedrijfsprofiel opgeslagen.", "success")
        except store.StoreUnavailable:
            flash("Opslag niet beschikbaar. Profiel niet opgeslagen.", "error")
    return redirect(url_for("control", section="bedrijfsprofiel"), code=303)
