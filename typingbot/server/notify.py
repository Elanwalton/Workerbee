"""Email (UseSendy / SMTP) and WhatsApp product-key delivery helpers."""
import html
import os
import smtplib
from email.message import EmailMessage
import requests


def build_message_text(license_key, amount, order_id):
    return (
        f"Thank you for purchasing WorkerBee!\n\n"
        f"Your Product Key: {license_key}\n"
        f"Order Reference: {order_id}\n"
        f"Amount Paid: KES {amount:.2f}\n\n"
        f"To activate:\n"
        f"1. Open WorkerBee\n"
        f"2. Click 'Pay / Activate' -> 'Enter Product Key'\n"
        f"3. Paste {license_key} and click Activate.\n\n"
        f"Note: Each key is bound to one computer."
    )


def send_usesendy_email(to_email, license_key, amount, order_id):
    api_key = os.environ.get("USESENDY_API_KEY", "").strip()
    sender = os.environ.get("USESENDY_FROM", os.environ.get("SMTP_FROM", "")).strip()
    if not api_key or not sender:
        return {"ok": False, "skipped": True, "reason": "USESENDY_API_KEY or USESENDY_FROM not configured"}

    text_body = build_message_text(license_key, amount, order_id)
    html_body = (
        f"<h2>Thank you for purchasing WorkerBee!</h2>"
        f"<p><strong>Your Product Key:</strong> <code>{html.escape(license_key)}</code></p>"
        f"<p><strong>Order Reference:</strong> {html.escape(order_id)}<br>"
        f"<strong>Amount Paid:</strong> KES {amount:.2f}</p>"
        f"<ol>"
        f"<li>Open WorkerBee</li>"
        f"<li>Click <strong>Pay / Activate</strong></li>"
        f"<li>Paste <code>{html.escape(license_key)}</code> and click <strong>Activate Key</strong></li>"
        f"</ol>"
        f"<p><em>Note: Each key is bound to one computer.</em></p>"
    )
    payload = {
        "data": {
            "type": "emails",
            "attributes": {
                "from": sender,
                "to": to_email,
                "subject": f"Your WorkerBee Product Key ({license_key})",
                "text": text_body,
                "html": html_body,
            },
        }
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/vnd.api+json",
        "Accept": "application/vnd.api+json",
        "Idempotency-Key": f"workerbee-{order_id}",
    }
    r = requests.post("https://usesendy.com/api/v1/emails", json=payload, headers=headers, timeout=15)
    r.raise_for_status()
    return {"ok": True, "provider": "usesendy", "to": to_email, "status_code": r.status_code}


def send_email_key(to_email, license_key, amount, order_id):
    provider = os.environ.get("EMAIL_PROVIDER", "").strip().lower()
    if provider == "usesendy" or (not provider and os.environ.get("USESENDY_API_KEY", "").strip()):
        return send_usesendy_email(to_email, license_key, amount, order_id)

    host = os.environ.get("SMTP_HOST", "").strip()
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "").strip()
    sender = os.environ.get("SMTP_FROM", user).strip()
    port = int(os.environ.get("SMTP_PORT", "587"))
    if not host or not sender:
        return {"ok": False, "skipped": True, "reason": "SMTP_HOST/SMTP_FROM not configured"}

    msg = EmailMessage()
    msg["Subject"] = f"Your WorkerBee Product Key ({license_key})"
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(build_message_text(license_key, amount, order_id))

    with smtplib.SMTP(host, port, timeout=15) as smtp:
        if os.environ.get("SMTP_STARTTLS", "true").lower() != "false":
            smtp.starttls()
        if user and password:
            smtp.login(user, password)
        smtp.send_message(msg)
    return {"ok": True, "provider": "smtp", "to": to_email}


def send_whatsapp_key(to_phone, license_key, amount, order_id):
    provider = os.environ.get("WHATSAPP_PROVIDER", "none").strip().lower()
    body = build_message_text(license_key, amount, order_id)

    if provider == "meta":
        phone_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "").strip()
        token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "").strip()
        template = os.environ.get("WHATSAPP_TEMPLATE_NAME", "").strip()
        lang = os.environ.get("WHATSAPP_TEMPLATE_LANG", "en").strip()
        if not phone_id or not token:
            return {"ok": False, "skipped": True, "reason": "Meta WhatsApp credentials missing"}
        url = f"https://graph.facebook.com/v20.0/{phone_id}/messages"
        if template:
            payload = {
                "messaging_product": "whatsapp",
                "to": to_phone,
                "type": "template",
                "template": {
                    "name": template,
                    "language": {"code": lang},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [
                                {"type": "text", "text": license_key},
                                {"type": "text", "text": order_id},
                            ],
                        }
                    ],
                },
            }
        else:
            payload = {
                "messaging_product": "whatsapp",
                "to": to_phone,
                "type": "text",
                "text": {"body": body},
            }
        r = requests.post(url, json=payload, headers={"Authorization": f"Bearer {token}"}, timeout=15)
        r.raise_for_status()
        return {"ok": True, "provider": "meta", "to": to_phone}

    if provider == "twilio":
        sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
        token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
        from_wa = os.environ.get("TWILIO_WHATSAPP_FROM", "").strip()
        if not sid or not token or not from_wa:
            return {"ok": False, "skipped": True, "reason": "Twilio WhatsApp credentials missing"}
        to_wa = to_phone if to_phone.startswith("whatsapp:") else f"whatsapp:+{to_phone.lstrip('+')}"
        r = requests.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
            auth=(sid, token),
            data={"From": from_wa, "To": to_wa, "Body": body},
            timeout=15,
        )
        r.raise_for_status()
        return {"ok": True, "provider": "twilio", "to": to_wa}

    if provider == "webhook":
        hook = os.environ.get("WHATSAPP_WEBHOOK_URL", "").strip()
        if not hook:
            return {"ok": False, "skipped": True, "reason": "WHATSAPP_WEBHOOK_URL not set"}
        headers = {}
        wh_secret = os.environ.get("WHATSAPP_WEBHOOK_SECRET", "").strip()
        if wh_secret:
            headers["X-Webhook-Secret"] = wh_secret
        r = requests.post(
            hook,
            json={"phone": to_phone, "license_key": license_key, "order_id": order_id, "amount": amount, "message": body},
            headers=headers,
            timeout=15,
        )
        r.raise_for_status()
        return {"ok": True, "provider": "webhook", "to": to_phone}

    return {"ok": False, "skipped": True, "reason": f"WHATSAPP_PROVIDER={provider}"}


def deliver_license(email, phone, license_key, amount, order_id):
    results = {}
    try:
        results["email"] = send_email_key(email, license_key, amount, order_id)
    except Exception as e:
        results["email"] = {"ok": False, "error": str(e)}
    try:
        results["whatsapp"] = send_whatsapp_key(phone, license_key, amount, order_id)
    except Exception as e:
        results["whatsapp"] = {"ok": False, "error": str(e)}
    return results
