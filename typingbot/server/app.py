"""Licensing, 7-minute trial, Tuma.co.ke STK Push, and key delivery backend."""
import base64
from collections import defaultdict
from contextlib import closing
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel

try:
    from . import notify, tuma
except ImportError:
    import notify
    import tuma

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logger = logging.getLogger("workerbee.server")

DB_PATH = Path(os.environ.get("DB_PATH", str(BASE_DIR / "workerbee.db")))
TRIAL_SECONDS = int(os.environ.get("TRIAL_SECONDS", "420"))
LICENSE_PRICE_KES = float(os.environ.get("LICENSE_PRICE_KES", "500"))
ALLOW_DEV_SIMULATION = os.environ.get("ALLOW_DEV_SIMULATION", "false").lower() == "true"
_EPHEMERAL_WEBHOOK_SECRET = secrets.token_hex(32)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
KEY_FORMAT_RE = re.compile(r"^(WBEE|TBOT)-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS = defaultdict(list)


def _check_rate_limit(bucket_key, limit, window_s):
    now = time.monotonic()
    with _RATE_LOCK:
        if len(_RATE_BUCKETS) > 5000:
            stale = [k for k, ts in _RATE_BUCKETS.items() if not ts or now - ts[-1] >= window_s]
            for k in stale:
                del _RATE_BUCKETS[k]
        hits = [t for t in _RATE_BUCKETS[bucket_key] if now - t < window_s]
        if len(hits) >= limit:
            _RATE_BUCKETS[bucket_key] = hits
            raise HTTPException(status_code=429, detail="Too many requests. Please wait a moment and try again.")
        hits.append(now)
        _RATE_BUCKETS[bucket_key] = hits


def _client_ip(request: Request):
    xff = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return xff or (request.client.host if request.client else "unknown")


def _webhook_secret():
    secret = os.environ.get("TUMA_WEBHOOK_SECRET", "").strip()
    if secret:
        return secret
    if ALLOW_DEV_SIMULATION:
        return _EPHEMERAL_WEBHOOK_SECRET
    return ""


def _sign_order_callback(order_id, secret):
    return hmac.new(secret.encode("utf-8"), order_id.encode("utf-8"), hashlib.sha256).hexdigest()


def _load_private_key():
    b64 = os.environ.get("ED25519_PRIVATE_KEY_B64", "").strip()
    if not b64:
        key_file = BASE_DIR / "ed25519_private.b64"
        if key_file.exists():
            b64 = key_file.read_text(encoding="utf-8").strip()
    if not b64:
        raise RuntimeError("Missing ED25519_PRIVATE_KEY_B64 or server/ed25519_private.b64")
    return Ed25519PrivateKey.from_private_bytes(base64.b64decode(b64))


PRIVATE_KEY = _load_private_key()


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return closing(conn)


def init_db():
    with _db() as conn:
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS trials (
                    machine_id TEXT PRIMARY KEY,
                    started_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    order_secret TEXT NOT NULL DEFAULT '',
                    checkout_request_id TEXT,
                    transaction_id TEXT,
                    machine_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    amount REAL NOT NULL,
                    status TEXT NOT NULL,
                    license_key TEXT,
                    created_at INTEGER NOT NULL,
                    paid_at INTEGER,
                    result_desc TEXT,
                    delivery_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_orders_checkout ON orders(checkout_request_id);
                CREATE TABLE IF NOT EXISTS licenses (
                    license_key TEXT PRIMARY KEY,
                    order_id TEXT,
                    machine_id TEXT,
                    email TEXT,
                    phone TEXT,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    activated_at INTEGER
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            if "order_secret" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN order_secret TEXT NOT NULL DEFAULT ''")


init_db()
app = FastAPI(title="WorkerBee Licensing & Tuma Payment API")


def generate_license_key():
    groups = ["".join(secrets.choice(KEY_ALPHABET) for _ in range(4)) for _ in range(3)]
    return "WBEE-" + "-".join(groups)


def sign_license_token(license_key, machine_id, email):
    payload = {
        "license_key": license_key,
        "machine_id": machine_id,
        "email": email,
        "issued_at": int(time.time()),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = base64.b64encode(PRIVATE_KEY.sign(canonical)).decode("utf-8")
    return {"payload": payload, "sig": sig}


class TrialStartReq(BaseModel):
    machine_id: str


class CheckoutReq(BaseModel):
    machine_id: str
    email: str
    phone: str


class ActivateReq(BaseModel):
    license_key: str
    machine_id: str


def _deliver_and_record(order_id, email, phone, license_key, amount):
    res = notify.deliver_license(email, phone, license_key, amount, order_id)
    with _db() as conn:
        with conn:
            conn.execute(
                "UPDATE orders SET delivery_json = ? WHERE order_id = ?",
                (json.dumps(res), order_id),
            )


def _fulfill_order(conn, order_row, transaction_id, background_tasks=None):
    if order_row["status"] == "paid" and order_row["license_key"]:
        return order_row["license_key"]
    key = generate_license_key()
    now = int(time.time())
    cur = conn.execute(
        """
        UPDATE orders
        SET status = 'paid', transaction_id = COALESCE(?, transaction_id), license_key = ?, paid_at = ?
        WHERE order_id = ? AND status != 'paid'
        """,
        (transaction_id, key, now, order_row["order_id"]),
    )
    if cur.rowcount == 0:
        existing = conn.execute("SELECT license_key FROM orders WHERE order_id = ?", (order_row["order_id"],)).fetchone()
        return existing["license_key"] if existing else key

    conn.execute(
        """
        INSERT INTO licenses (license_key, order_id, machine_id, email, phone, status, created_at, activated_at)
        VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
        """,
        (key, order_row["order_id"], order_row["machine_id"], order_row["email"], order_row["phone"], now, now),
    )
    if background_tasks is not None:
        background_tasks.add_task(
            _deliver_and_record,
            order_row["order_id"],
            order_row["email"],
            order_row["phone"],
            key,
            order_row["amount"],
        )
    else:
        _deliver_and_record(order_row["order_id"], order_row["email"], order_row["phone"], key, order_row["amount"])
    return key


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    return {"ok": True, "trial_seconds": TRIAL_SECONDS, "price_kes": LICENSE_PRICE_KES}


@app.post("/trial/start")
def trial_start(req: TrialStartReq, request: Request):
    _check_rate_limit(f"trial:{_client_ip(request)}", limit=30, window_s=60)
    mid = req.machine_id.strip()
    if len(mid) < 8 or len(mid) > 128:
        raise HTTPException(status_code=400, detail="Invalid machine_id")
    now = int(time.time())
    with _db() as conn:
        with conn:
            row = conn.execute("SELECT started_at, expires_at FROM trials WHERE machine_id = ?", (mid,)).fetchone()
            if not row:
                expires_at = now + TRIAL_SECONDS
                conn.execute(
                    "INSERT INTO trials (machine_id, started_at, expires_at) VALUES (?, ?, ?)",
                    (mid, now, expires_at),
                )
                rem = TRIAL_SECONDS
            else:
                rem = max(0, int(row["expires_at"]) - now)
    return {
        "machine_id": mid,
        "seconds_remaining": rem,
        "trial_seconds": TRIAL_SECONDS,
        "price_kes": LICENSE_PRICE_KES,
    }


@app.post("/checkout")
def checkout(req: CheckoutReq, request: Request):
    ip = _client_ip(request)
    mid = req.machine_id.strip()
    _check_rate_limit(f"checkout_ip:{ip}", limit=8, window_s=60)
    _check_rate_limit(f"checkout_mid:{mid}", limit=5, window_s=60)

    email = req.email.strip()
    if len(mid) < 8 or len(mid) > 128:
        raise HTTPException(status_code=400, detail="Invalid machine_id")
    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    try:
        phone = tuma.normalize_kenyan_phone(req.phone)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    order_id = "ORD_" + secrets.token_hex(6).upper()
    order_secret = secrets.token_urlsafe(24)
    tuma_email = os.environ.get("TUMA_EMAIL", "").strip()
    tuma_key = os.environ.get("TUMA_API_KEY", "").strip()
    public_base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    wh_secret = _webhook_secret()

    checkout_req_id = None
    if tuma_email and tuma_key:
        if not public_base.startswith("https://"):
            raise HTTPException(status_code=500, detail="PUBLIC_BASE_URL must be an HTTPS URL for Tuma callbacks.")
        if not wh_secret:
            raise HTTPException(status_code=500, detail="TUMA_WEBHOOK_SECRET must be set when live Tuma API is enabled.")
        order_sig = _sign_order_callback(order_id, wh_secret)
        callback_url = f"{public_base}/webhooks/tuma/{order_id}/{order_sig}"
        try:
            res = tuma.stk_push(
                amount=LICENSE_PRICE_KES,
                phone=phone,
                callback_url=callback_url,
                description=f"WorkerBee License {order_id}",
                email=tuma_email,
                api_key=tuma_key,
            )
            data = res.get("data") or res
            checkout_req_id = data.get("checkout_request_id") or data.get("CheckoutRequestID")
            if not checkout_req_id:
                raise RuntimeError("Missing checkout_request_id in Tuma response")
        except Exception as e:
            logger.exception("Tuma STK Push error for %s: %s", order_id, e)
            raise HTTPException(status_code=502, detail="Could not initiate M-Pesa payment prompt. Please try again.")
    elif ALLOW_DEV_SIMULATION:
        checkout_req_id = "DEV_" + order_id
    else:
        raise HTTPException(status_code=500, detail="Tuma credentials are not configured on the server.")

    now = int(time.time())
    with _db() as conn:
        with conn:
            conn.execute(
                """
                INSERT INTO orders (order_id, order_secret, checkout_request_id, machine_id, email, phone, amount, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (order_id, order_secret, checkout_req_id, mid, email, phone, LICENSE_PRICE_KES, now),
            )

    return {
        "order_id": order_id,
        "order_secret": order_secret,
        "checkout_request_id": checkout_req_id,
        "amount": LICENSE_PRICE_KES,
        "currency": "KES",
        "phone": phone,
        "message": f"M-Pesa prompt sent to {phone}. Enter your PIN to complete payment.",
    }


@app.get("/orders/{order_id}")
def get_order(order_id: str, request: Request, x_order_secret: str = Header(default="")):
    _check_rate_limit(f"order:{_client_ip(request)}", limit=60, window_s=60)
    with _db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Order not found.")
    expected_secret = row["order_secret"] or ""
    if not expected_secret or not hmac.compare_digest(x_order_secret, expected_secret):
        raise HTTPException(status_code=403, detail="Unauthorized order access.")
    resp = {
        "order_id": row["order_id"],
        "status": row["status"],
        "amount": row["amount"],
        "result_desc": row["result_desc"],
    }
    if row["status"] == "paid" and row["license_key"]:
        resp["license_key"] = row["license_key"]
        resp["license_token"] = sign_license_token(row["license_key"], row["machine_id"], row["email"])
    return resp


def _verify_webhook_auth(request: Request, raw_body: bytes, path_order_id=None, path_sig=None):
    allowed_ips = [ip.strip() for ip in os.environ.get("TUMA_ALLOWED_IPS", "").split(",") if ip.strip()]
    if allowed_ips:
        src_ip = _client_ip(request)
        if src_ip not in allowed_ips:
            raise HTTPException(status_code=403, detail="Webhook source IP not allowed.")

    secret = _webhook_secret()
    if not secret:
        raise HTTPException(status_code=500, detail="TUMA_WEBHOOK_SECRET is not configured.")

    if path_order_id and path_sig:
        expected = _sign_order_callback(path_order_id, secret)
        if not hmac.compare_digest(path_sig, expected):
            raise HTTPException(status_code=403, detail="Invalid callback signature.")
        return

    q_secret = request.query_params.get("secret", "")
    if q_secret and hmac.compare_digest(q_secret, secret):
        return

    sig_hdr = request.headers.get("x-tuma-signature") or request.headers.get("x-webhook-signature") or ""
    if sig_hdr:
        expected_hmac = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        cleaned = sig_hdr.replace("sha256=", "").strip()
        if hmac.compare_digest(cleaned.lower(), expected_hmac.lower()):
            return

    raise HTTPException(status_code=403, detail="Webhook authentication failed.")


def _process_tuma_webhook(body: dict, background_tasks: BackgroundTasks, path_order_id=None):
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    checkout_id = data.get("checkout_request_id") or data.get("CheckoutRequestID")
    tx_id = data.get("mpesa_receipt_number") or data.get("transaction_id")
    reference = str(data.get("reference") or "")
    result_code = data.get("result_code")
    status_str = str(data.get("status") or "").strip().lower()

    with _db() as conn:
        with conn:
            row = None
            if path_order_id:
                row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (path_order_id,)).fetchone()
            if not row and checkout_id:
                row = conn.execute("SELECT * FROM orders WHERE checkout_request_id = ?", (checkout_id,)).fetchone()
            if not row and "ORD_" in reference:
                m = re.search(r"ORD_[A-Z0-9]+", reference)
                if m:
                    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (m.group(0),)).fetchone()
            if not row:
                return {"ok": True, "ignored": "order not found"}

            if checkout_id and row["checkout_request_id"] and checkout_id != row["checkout_request_id"]:
                raise HTTPException(status_code=400, detail="checkout_request_id mismatch.")

            is_success = (
                (result_code == 0)
                or (result_code is None and status_str in ("success", "completed"))
            )
            if is_success:
                paid_amount = data.get("amount")
                if paid_amount is not None:
                    try:
                        if float(paid_amount) + 0.01 < float(row["amount"]):
                            conn.execute(
                                "UPDATE orders SET status = 'failed', result_desc = ? WHERE order_id = ? AND status != 'paid'",
                                (f"Underpaid amount: {paid_amount} < {row['amount']}", row["order_id"]),
                            )
                            return {"ok": True, "rejected": "amount mismatch"}
                    except (TypeError, ValueError):
                        raise HTTPException(status_code=400, detail="Invalid amount in callback.")
                _fulfill_order(conn, row, tx_id, background_tasks=background_tasks)
            else:
                if row["status"] != "paid":
                    conn.execute(
                        "UPDATE orders SET status = 'failed', result_desc = ? WHERE order_id = ?",
                        (str(data.get("result_desc") or "Payment failed"), row["order_id"]),
                    )
    return {"ok": True}


@app.post("/webhooks/tuma/{order_id}/{sig}")
async def tuma_webhook_signed(order_id: str, sig: str, request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()
    _verify_webhook_auth(request, raw_body, path_order_id=order_id, path_sig=sig)
    try:
        body = json.loads(raw_body.decode("utf-8"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    return _process_tuma_webhook(body, background_tasks, path_order_id=order_id)


@app.post("/webhooks/tuma")
async def tuma_webhook(request: Request, background_tasks: BackgroundTasks):
    raw_body = await request.body()
    _verify_webhook_auth(request, raw_body)
    try:
        body = json.loads(raw_body.decode("utf-8"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")
    return _process_tuma_webhook(body, background_tasks)


@app.post("/activate")
def activate(req: ActivateReq, request: Request):
    ip = _client_ip(request)
    mid = req.machine_id.strip()
    _check_rate_limit(f"activate_ip:{ip}", limit=15, window_s=60)
    _check_rate_limit(f"activate_mid:{mid}", limit=10, window_s=60)

    key = req.license_key.strip().upper()
    if len(mid) < 8 or len(mid) > 128:
        raise HTTPException(status_code=400, detail="Invalid machine_id")
    if not KEY_FORMAT_RE.match(key):
        raise HTTPException(status_code=400, detail="Invalid product key format.")
    now = int(time.time())
    with _db() as conn:
        with conn:
            row = conn.execute("SELECT * FROM licenses WHERE license_key = ?", (key,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Invalid product key.")
            if row["status"] != "active":
                raise HTTPException(status_code=403, detail="This product key has been revoked.")
            if row["machine_id"] and row["machine_id"] != mid:
                raise HTTPException(status_code=403, detail="This product key is already activated on another PC.")
            if not row["machine_id"]:
                conn.execute(
                    "UPDATE licenses SET machine_id = ?, activated_at = ? WHERE license_key = ?",
                    (mid, now, key),
                )
    return {
        "ok": True,
        "license_key": key,
        "license_token": sign_license_token(key, mid, row["email"] or ""),
    }


@app.post("/dev/simulate-payment/{order_id}")
def dev_simulate_payment(order_id: str, request: Request, background_tasks: BackgroundTasks):
    if not ALLOW_DEV_SIMULATION or _client_ip(request) not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Dev simulation is disabled.")
    with _db() as conn:
        with conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Order not found.")
            key = _fulfill_order(conn, row, "DEV_TX_" + order_id, background_tasks=background_tasks)
    return {"ok": True, "order_id": order_id, "license_key": key}
