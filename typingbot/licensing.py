"""Client-side trial, hardware binding, M-Pesa (Tuma) checkout, and Ed25519 license verification."""
import base64
import hashlib
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# Public key matching server/ed25519_private.b64 (safe to embed in client binaries)
PUBLIC_KEY_B64 = "BJqQGXPCgvt7Gp9JfO0dMzWQnJ+oUClZlMeaxYQvVR8="
DEFAULT_API_URL = "https://workerbee.onrender.com"
TRIAL_SECONDS = 7 * 60


def api_url(cfg=None):
    # In compiled/frozen builds, lock to DEFAULT_API_URL so config.json cannot redirect trials to a fake server
    if getattr(sys, "frozen", False) or ("__compiled__" in globals()):
        return DEFAULT_API_URL.rstrip("/")
    env = os.environ.get("WORKERBEE_API_URL", "").strip() or os.environ.get("TYPINGBOT_API_URL", "").strip()
    if env:
        return env.rstrip("/")
    if cfg and cfg.get("license_api_url"):
        return str(cfg["license_api_url"]).rstrip("/")
    return DEFAULT_API_URL


def get_machine_id():
    """Stable SHA-256 fingerprint derived from Windows MachineGuid and host identity."""
    parts = [socket.gethostname()]
    if os.name == "nt":
        try:
            import winreg
            access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0, access) as key:
                guid, _ = winreg.QueryValueEx(key, "MachineGuid")
                parts.append(str(guid))
        except OSError:
            pass
    parts.append(os.environ.get("USERNAME", ""))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def license_file_path():
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".config"))
    wb = local / "WorkerBee" / "license.dat"
    if not wb.exists():
        legacy = local / "TypingBot" / "license.dat"
        if legacy.exists():
            try:
                wb.parent.mkdir(parents=True, exist_ok=True)
                wb.write_text(legacy.read_text(encoding="utf-8"), encoding="utf-8")
            except OSError:
                return legacy
    return wb


def _canonical_bytes(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_token(token_data, pub_b64=PUBLIC_KEY_B64):
    """Verify an Ed25519-signed license token and bind check to this PC."""
    if not isinstance(token_data, dict):
        return False, "Invalid license token format."
    payload = token_data.get("payload")
    sig_b64 = token_data.get("sig")
    if not isinstance(payload, dict) or not isinstance(sig_b64, str):
        return False, "Malformed license token."
    try:
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(pub_b64))
        pub.verify(base64.b64decode(sig_b64), _canonical_bytes(payload))
    except (InvalidSignature, ValueError):
        return False, "Invalid license signature."
    if payload.get("machine_id") != get_machine_id():
        return False, "License is bound to a different computer."
    return True, payload


def load_local_license():
    path = license_file_path()
    if not path.exists():
        return False, "No license installed."
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "Could not read local license file."
    return verify_token(data)


def save_local_license(token_data):
    ok, res = verify_token(token_data)
    if not ok:
        raise ValueError(res)
    path = license_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token_data), encoding="utf-8")
    return res


def mask_key(key):
    parts = str(key or "").split("-")
    if len(parts) >= 2:
        return f"{parts[0]}-••••-{parts[-1]}"
    return "••••"


def _http_json(method, url, body=None, headers=None, timeout=45):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="ignore")
        try:
            detail = json.loads(raw).get("detail") or raw
        except ValueError:
            detail = raw or str(e)
        raise RuntimeError(str(detail)) from e
    except urllib.error.URLError as e:
        raise ConnectionError(f"Cannot reach licensing server ({url}): {e.reason}") from e


def check_access(cfg=None):
    """Return current access state: licensed, trial (with seconds_remaining), expired, or offline_blocked."""
    ok, payload = load_local_license()
    if ok:
        return {
            "status": "licensed",
            "license_key": payload.get("license_key", ""),
            "email": payload.get("email", ""),
            "seconds_remaining": None,
        }
    base = api_url(cfg)
    try:
        res = _http_json("POST", f"{base}/trial/start", {"machine_id": get_machine_id()})
        rem = max(0, int(res.get("seconds_remaining", 0)))
        return {
            "status": "trial" if rem > 0 else "expired",
            "seconds_remaining": rem,
            "price_kes": res.get("price_kes", 500),
        }
    except ConnectionError as e:
        return {"status": "offline_blocked", "seconds_remaining": 0, "error": str(e)}


def start_checkout(email, phone, cfg=None):
    base = api_url(cfg)
    return _http_json(
        "POST",
        f"{base}/checkout",
        {"machine_id": get_machine_id(), "email": email.strip(), "phone": phone.strip()},
        timeout=20,
    )


def poll_order(order_id, order_secret="", cfg=None):
    base = api_url(cfg)
    hdrs = {"X-Order-Secret": order_secret} if order_secret else {}
    res = _http_json("GET", f"{base}/orders/{order_id}", headers=hdrs, timeout=45)
    if res.get("status") == "paid" and res.get("license_token"):
        save_local_license(res["license_token"])
    return res


def activate_key(license_key, cfg=None):
    base = api_url(cfg)
    res = _http_json(
        "POST",
        f"{base}/activate",
        {"license_key": license_key.strip().upper(), "machine_id": get_machine_id()},
        timeout=45,
    )
    if not res.get("license_token"):
        raise RuntimeError("Server did not return a license token.")
    return save_local_license(res["license_token"])
