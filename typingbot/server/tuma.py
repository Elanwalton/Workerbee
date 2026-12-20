"""Tuma.co.ke payment API client (Auth + M-Pesa STK Push)."""
import re
import threading
import time
import requests

TUMA_BASE_URL = "https://api.tuma.co.ke"
_TOKEN_CACHE = {"token": None, "expires_at": 0.0}
_TOKEN_LOCK = threading.Lock()


def normalize_kenyan_phone(phone):
    """Normalize Kenyan phone numbers (07..., +2547..., 2547..., 01...) to 254XXXXXXXXX."""
    digits = re.sub(r"\D+", "", str(phone or ""))
    if digits.startswith("254") and len(digits) == 12:
        return digits
    if digits.startswith("0") and len(digits) == 10 and digits[1] in ("1", "7"):
        return "254" + digits[1:]
    if len(digits) == 9 and digits[0] in ("1", "7"):
        return "254" + digits
    raise ValueError("Enter a valid Kenyan phone number (e.g. 0712345678 or 254712345678).")


def _validate_base_url(base_url):
    url = base_url.rstrip("/")
    if not url.startswith("https://"):
        raise ValueError("Tuma API base URL must use HTTPS.")
    return url


def get_token(email, api_key, base_url=TUMA_BASE_URL, force_refresh=False):
    url = _validate_base_url(base_url)
    with _TOKEN_LOCK:
        now = time.time()
        if not force_refresh and _TOKEN_CACHE["token"] and now < _TOKEN_CACHE["expires_at"]:
            return _TOKEN_CACHE["token"]
        resp = requests.post(
            f"{url}/auth/token",
            json={"email": email, "api_key": api_key},
            headers={"Content-Type": "application/json"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        token = (data.get("data") or {}).get("token") or data.get("token")
        if not token:
            raise RuntimeError("Tuma authentication failed: missing access token.")
        _TOKEN_CACHE["token"] = token
        _TOKEN_CACHE["expires_at"] = now + 20 * 60
        return token


def stk_push(amount, phone, callback_url, description, email, api_key, base_url=TUMA_BASE_URL):
    """Initiate an M-Pesa STK Push via Tuma.co.ke over HTTPS."""
    url = _validate_base_url(base_url)
    if not str(callback_url).startswith("https://"):
        raise ValueError("Tuma callback_url must use HTTPS.")
    token = get_token(email, api_key, base_url=url)
    payload = {
        "amount": float(amount),
        "phone": normalize_kenyan_phone(phone),
        "callback_url": callback_url,
        "description": description,
    }
    resp = requests.post(
        f"{url}/payment/stk-push",
        json=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        timeout=20,
    )
    if resp.status_code == 401:
        token = get_token(email, api_key, base_url=url, force_refresh=True)
        resp = requests.post(
            f"{url}/payment/stk-push",
            json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=20,
        )
    resp.raise_for_status()
    return resp.json()
