"""NUVEMIXA orderregister: permanente opslag voor bestellingen, verzendingen, retouren en terugbetalingen.

Productie: PostgreSQL op Neon (schema ``nuvemixa_dashboard``) via de bestaande dashboardverbinding.
Lokaal en in tests: een SQLite-bestand. Op Render (omgevingsvariabele ``RENDER``) wordt SQLite geweigerd,
zodat productiegegevens nooit in tijdelijke opslag terechtkomen.

De applicatierol heeft alleen SELECT/INSERT/UPDATE: er wordt nooit iets verwijderd. Het auditlogboek en de
statusgeschiedenis zijn daardoor alleen-toevoegen.
"""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import nv_dashboard_postgres
from nv_storage_paths import database_path


class StoreUnavailable(RuntimeError):
    """Opslag niet bereikbaar of niet veilig ingesteld (melding is veilig om te tonen)."""


ORDERS_DB = database_path("NUVEMIXA_ORDERS_DB", "nuvemixa_orders.sqlite3")

# {ID} = automatisch oplopende sleutel, {BLOB} = binaire inhoud. Zelfde structuur in beide databases.
TABLES = {
    "nv_orders": """
        id {ID}, order_number text NOT NULL UNIQUE, source text NOT NULL, is_test integer NOT NULL DEFAULT 0,
        customer_name text NOT NULL DEFAULT '', customer_email text NOT NULL DEFAULT '', customer_account_id bigint,
        country text NOT NULL DEFAULT '', currency text NOT NULL DEFAULT 'EUR',
        total_cents bigint NOT NULL DEFAULT 0, shipping_cents bigint NOT NULL DEFAULT 0,
        standard_shipping_cents bigint NOT NULL DEFAULT 0, payment_method text NOT NULL DEFAULT '',
        payment_provider text NOT NULL DEFAULT '', payment_reference text NOT NULL DEFAULT '',
        status text NOT NULL DEFAULT 'Ontvangen', ordered_at text NOT NULL, delivered_at text,
        external_id text NOT NULL DEFAULT '', created_at text NOT NULL, updated_at text NOT NULL""",
    "nv_order_lines": """
        id {ID}, order_id bigint NOT NULL, line_no integer NOT NULL, product_id text NOT NULL DEFAULT '',
        sku text NOT NULL DEFAULT '', name text NOT NULL, qty integer NOT NULL, unit_price_cents bigint NOT NULL,
        supplier_slug text NOT NULL DEFAULT '', UNIQUE (order_id, line_no)""",
    "nv_product_suppliers": """
        product_key text PRIMARY KEY, supplier_slug text NOT NULL, updated_at text NOT NULL""",
    "nv_supplier_settings": """
        slug text PRIMARY KEY, name text NOT NULL, payload text NOT NULL DEFAULT '{}', updated_at text NOT NULL""",
    "nv_shipments": """
        id {ID}, order_id bigint NOT NULL, return_id bigint, kind text NOT NULL, supplier_slug text NOT NULL DEFAULT '',
        carrier text NOT NULL, tracking_number text NOT NULL, tracking_url text NOT NULL DEFAULT '',
        shipped_at text, expected_at text, delivered_at text, last_status text NOT NULL DEFAULT 'Aangemeld',
        last_status_at text, last_sync_at text, last_sync_result text NOT NULL DEFAULT '', problem text NOT NULL DEFAULT '',
        source text NOT NULL, created_at text NOT NULL, UNIQUE (carrier, tracking_number, kind)""",
    "nv_shipment_events": """
        id {ID}, shipment_id bigint NOT NULL, at text NOT NULL, status text NOT NULL,
        description text NOT NULL DEFAULT '', location text NOT NULL DEFAULT '', source text NOT NULL,
        fingerprint text NOT NULL UNIQUE""",
    "nv_returns": """
        id {ID}, return_number text NOT NULL UNIQUE, order_id bigint NOT NULL, supplier_slug text NOT NULL DEFAULT '',
        request_group text NOT NULL, kind text NOT NULL, status text NOT NULL, is_test integer NOT NULL DEFAULT 0,
        customer_name text NOT NULL DEFAULT '', customer_email text NOT NULL DEFAULT '',
        reason text NOT NULL DEFAULT '', note text NOT NULL DEFAULT '', withdrawal_at text NOT NULL,
        within_withdrawal_period integer, collected_by_nuvemixa integer NOT NULL DEFAULT 0,
        product_received_at text, proof_received_at text, idempotency_key text NOT NULL UNIQUE,
        forward_state text NOT NULL DEFAULT 'niet_gestart', forward_method text NOT NULL DEFAULT '',
        forward_attempts integer NOT NULL DEFAULT 0, forwarded_at text, forward_error text NOT NULL DEFAULT '',
        supplier_rma text NOT NULL DEFAULT '', supplier_confirmed_at text, supplier_confirmation_source text NOT NULL DEFAULT '',
        label_url text NOT NULL DEFAULT '', created_at text NOT NULL, updated_at text NOT NULL""",
    "nv_return_lines": """
        id {ID}, return_id bigint NOT NULL, order_line_id bigint NOT NULL, qty integer NOT NULL,
        UNIQUE (return_id, order_line_id)""",
    "nv_return_files": """
        id {ID}, return_id bigint, request_group text NOT NULL, kind text NOT NULL, filename text NOT NULL,
        mime text NOT NULL, size_bytes bigint NOT NULL, sha256 text NOT NULL, content {BLOB} NOT NULL,
        uploaded_at text NOT NULL""",
    "nv_return_status_log": """
        id {ID}, return_id bigint NOT NULL, at text NOT NULL, from_status text NOT NULL DEFAULT '',
        to_status text NOT NULL, origin text NOT NULL, actor text NOT NULL DEFAULT '', note text NOT NULL DEFAULT ''""",
    "nv_refunds": """
        id {ID}, return_id bigint, order_id bigint NOT NULL, kind text NOT NULL, amount_cents bigint NOT NULL,
        shipping_refund_cents bigint NOT NULL DEFAULT 0, currency text NOT NULL DEFAULT 'EUR',
        method text NOT NULL DEFAULT '', provider text NOT NULL, provider_refund_id text NOT NULL DEFAULT '',
        status text NOT NULL, idempotency_key text NOT NULL UNIQUE, is_test integer NOT NULL DEFAULT 0,
        requested_at text NOT NULL, confirmed_at text, confirmation_source text NOT NULL DEFAULT '',
        actor text NOT NULL DEFAULT '', note text NOT NULL DEFAULT '', error text NOT NULL DEFAULT ''""",
    "nv_email_templates": """
        key text PRIMARY KEY, subject text NOT NULL, body text NOT NULL, updated_at text NOT NULL,
        updated_by text NOT NULL DEFAULT ''""",
    "nv_email_outbox": """
        id {ID}, template_key text NOT NULL, to_email text NOT NULL, subject text NOT NULL, body text NOT NULL,
        order_id bigint, return_id bigint, status text NOT NULL, error text NOT NULL DEFAULT '',
        dedupe_key text NOT NULL UNIQUE, created_at text NOT NULL, sent_at text""",
    "nv_audit_log": """
        id {ID}, at text NOT NULL, actor text NOT NULL, action text NOT NULL, entity text NOT NULL,
        entity_id text NOT NULL DEFAULT '', detail text NOT NULL DEFAULT ''""",
    "nv_settings": """
        key text PRIMARY KEY, value text NOT NULL, updated_at text NOT NULL, updated_by text NOT NULL DEFAULT ''""",
    # Centrale financiële administratie (Beheer → Administratie). Bedragen in centen, positief = inkomsten.
    "fin_entries": """
        id {ID}, entry_key text NOT NULL UNIQUE, is_test integer NOT NULL DEFAULT 0, kind text NOT NULL, state text NOT NULL,
        occurred_on text NOT NULL, amount_cents bigint NOT NULL, vat_cents bigint NOT NULL DEFAULT 0, vat_rate_bps integer NOT NULL DEFAULT 0,
        country text NOT NULL DEFAULT '', vat_scheme text NOT NULL DEFAULT '', order_ref text NOT NULL DEFAULT '',
        return_ref text NOT NULL DEFAULT '', invoice_ref text NOT NULL DEFAULT '', payment_ref text NOT NULL DEFAULT '',
        refund_ref text NOT NULL DEFAULT '', bank_ref text NOT NULL DEFAULT '', counterparty text NOT NULL DEFAULT '',
        description text NOT NULL DEFAULT '', source text NOT NULL, ebh_state text NOT NULL DEFAULT 'niet_geexporteerd',
        ebh_ref text NOT NULL DEFAULT '', created_at text NOT NULL, updated_at text NOT NULL""",
    "fin_bank_transactions": """
        id {ID}, fingerprint text NOT NULL UNIQUE, is_test integer NOT NULL DEFAULT 0, booked_on text NOT NULL,
        amount_cents bigint NOT NULL, counterparty text NOT NULL DEFAULT '', iban_masked text NOT NULL DEFAULT '',
        description text NOT NULL DEFAULT '', category text NOT NULL DEFAULT 'onbekend', payout_ref text NOT NULL DEFAULT '',
        entry_key text NOT NULL DEFAULT '', source text NOT NULL, created_at text NOT NULL""",
    "fin_payouts": """
        id {ID}, settlement_ref text NOT NULL UNIQUE, is_test integer NOT NULL DEFAULT 0, settled_on text NOT NULL,
        amount_cents bigint NOT NULL, payments_cents bigint NOT NULL DEFAULT 0, refunds_cents bigint NOT NULL DEFAULT 0,
        fees_cents bigint NOT NULL DEFAULT 0, status text NOT NULL, bank_fingerprint text NOT NULL DEFAULT '', created_at text NOT NULL""",
    "fin_invoices": """
        id {ID}, number text NOT NULL UNIQUE, kind text NOT NULL, is_test integer NOT NULL DEFAULT 0, source_key text NOT NULL UNIQUE,
        order_ref text NOT NULL DEFAULT '', return_ref text NOT NULL DEFAULT '', credit_of text NOT NULL DEFAULT '',
        issued_on text NOT NULL, customer_name text NOT NULL DEFAULT '', country text NOT NULL DEFAULT '',
        lines text NOT NULL, net_cents bigint NOT NULL, vat_cents bigint NOT NULL, gross_cents bigint NOT NULL,
        vat_scheme text NOT NULL DEFAULT '', payment_ref text NOT NULL DEFAULT '', created_at text NOT NULL""",
    "fin_counters": """
        key text PRIMARY KEY, value bigint NOT NULL""",
    "nv_webhook_events": """
        id {ID}, provider text NOT NULL, event_key text NOT NULL UNIQUE, received_at text NOT NULL,
        verified integer NOT NULL, detail text NOT NULL DEFAULT ''""",
}

INDEXES = (
    "CREATE INDEX IF NOT EXISTS nv_order_lines_order ON nv_order_lines (order_id)",
    "CREATE INDEX IF NOT EXISTS nv_orders_email ON nv_orders (lower(customer_email))",
    "CREATE INDEX IF NOT EXISTS nv_shipments_order ON nv_shipments (order_id)",
    "CREATE INDEX IF NOT EXISTS nv_returns_order ON nv_returns (order_id)",
    "CREATE INDEX IF NOT EXISTS nv_returns_status ON nv_returns (status)",
    "CREATE INDEX IF NOT EXISTS nv_return_log_return ON nv_return_status_log (return_id)",
    "CREATE INDEX IF NOT EXISTS nv_refunds_order ON nv_refunds (order_id)",
    "CREATE INDEX IF NOT EXISTS nv_return_files_group ON nv_return_files (request_group)",
    "CREATE INDEX IF NOT EXISTS fin_entries_day ON fin_entries (occurred_on)",
    "CREATE INDEX IF NOT EXISTS fin_entries_order ON fin_entries (order_ref)",
    "CREATE INDEX IF NOT EXISTS fin_bank_day ON fin_bank_transactions (booked_on)",
)


def ddl(backend):
    ident = "bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY" if backend == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    blob = "bytea" if backend == "postgres" else "BLOB"
    statements = [f"CREATE TABLE IF NOT EXISTS {name} ({body.replace("{ID}", ident).replace("{BLOB}", blob)})"
                  for name, body in TABLES.items()]
    return statements + list(INDEXES)


def postgres_migration_sql(app_role="nuvemixa_dashboard_app"):
    """Volledige, idempotente migratie voor de eigenaarsrol (alleen CREATE ... IF NOT EXISTS en GRANT)."""
    lines = ["BEGIN;", "SET LOCAL search_path TO nuvemixa_dashboard, pg_catalog;"]
    lines += [s + ";" for s in ddl("postgres")]
    tables = ", ".join(TABLES)
    lines.append(f"GRANT SELECT, INSERT, UPDATE ON {tables} TO {app_role};")
    lines.append(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA nuvemixa_dashboard TO {app_role};")
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def backend():
    if nv_dashboard_postgres.runtime_enabled():
        return "postgres"
    if os.environ.get("RENDER") and os.environ.get("NUVEMIXA_ORDERS_ALLOW_SQLITE") != "1":
        return "unsafe"
    return "sqlite"


_SQLITE_READY = set()


@contextmanager
def connect():
    kind = backend()
    if kind == "unsafe":
        raise StoreUnavailable("Permanente PostgreSQL-opslag is niet ingesteld; tijdelijke opslag wordt geweigerd.")
    if kind == "postgres":
        try:
            with nv_dashboard_postgres.application_db() as db:
                yield db
        except sqlite3.OperationalError as exc:
            raise StoreUnavailable("Orderregister (PostgreSQL) is tijdelijk niet bereikbaar.") from exc
        return
    path = ORDERS_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA busy_timeout=10000")
        if str(path) not in _SQLITE_READY:
            for statement in ddl("sqlite"):
                db.execute(statement)
            db.commit()
            _SQLITE_READY.add(str(path))
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def rows(cursor):
    return [dict(r) for r in cursor.fetchall()]


def one(cursor):
    r = cursor.fetchone()
    return dict(r) if r is not None else None


def audit(db, actor, action, entity, entity_id="", detail=""):
    if isinstance(detail, (dict, list)):
        detail = json.dumps(detail, ensure_ascii=False, sort_keys=True)
    db.execute("INSERT INTO nv_audit_log (at, actor, action, entity, entity_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
               (now(), str(actor)[:120], action[:80], entity[:60], str(entity_id)[:80], str(detail)[:2000]))


# ------------------------------------------------------------------ instellingen (veilige standaarden: UIT) ---------
DEFAULT_SETTINGS = {
    "business_name": "NUVEMIXA", "business_color": "#0878f9",
    "business_logo": "/static/nuvemixa-logo-test.png?v=20261110-logo-test",
    "business_legal_name": "", "business_kvk": "", "business_vat": "", "business_email": "", "business_address": "",
    "customer_emails_live": "0",       # klantmails echt versturen (anders alleen in de uitgaande wachtrij)
    "supplier_forward_live": "0",      # retouraanmeldingen echt naar leveranciers sturen
    "refunds_auto_enabled": "0",       # automatische terugbetaling via de betaalprovider
    "refunds_provider_tested": "0",    # gezet na een geslaagde, bewuste verbindingstest
    "tracking_provider": "geen",       # geen | 17track | aftership
    "fin_oss_registered": "0",         # NUVEMIXA is aangemeld voor de OSS-regeling (EU-verkopen op afstand)
    "fin_ioss_registered": "0",        # aangemeld voor IOSS (import ≤ € 150 van buiten de EU)
    "fin_ebh_export_enabled": "0",     # echte export naar e-Boekhouden.nl (anders alleen proefexport)
    "fin_invoice_prefix": "NV",
    "deadline_warning_days": "3",
}


def setting(db, key):
    row = one(db.execute("SELECT value FROM nv_settings WHERE key = ?", (key,)))
    return row["value"] if row else DEFAULT_SETTINGS.get(key, "")


def set_setting(db, key, value, actor):
    if key not in DEFAULT_SETTINGS:
        raise ValueError("Onbekende instelling")
    old = setting(db, key)
    db.execute("INSERT INTO nv_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)"
               " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at,"
               " updated_by = excluded.updated_by", (key, str(value), now(), actor))
    audit(db, actor, "instelling_gewijzigd", "instelling", key, {"van": old, "naar": str(value)})
