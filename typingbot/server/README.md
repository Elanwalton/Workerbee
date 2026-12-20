# WorkerBee Licensing & Tuma.co.ke Payment Backend

## Setup
1. Copy `.env.example` to `.env` and fill in:
   - `TUMA_EMAIL` and `TUMA_API_KEY` (from `merchant.tuma.co.ke` -> Developer)
   - `TUMA_WEBHOOK_SECRET` (random hex string used to HMAC-sign per-order callback URLs `/webhooks/tuma/{order_id}/{sig}`)
   - `PUBLIC_BASE_URL` (the public **HTTPS** URL where Tuma reaches your server)
   - `SMTP_*` credentials for sending product keys by email
   - `WHATSAPP_PROVIDER` (`meta`, `twilio`, or `webhook`) and matching credentials for WhatsApp delivery
2. Install dependencies:
   ```powershell
   pip install -r server/requirements.txt
   ```
3. Run locally (or behind HTTPS on Render/Railway/VPS):
   ```powershell
   uvicorn server.app:app --host 0.0.0.0 --port 8000
   ```

## WhatsApp Delivery via Baileys (Optional)
1. Set `WHATSAPP_PROVIDER=webhook`, `WHATSAPP_WEBHOOK_URL=http://127.0.0.1:3001/send`, and `WHATSAPP_WEBHOOK_SECRET` in `server/.env`.
2. Install & start the Baileys sidecar (scan the QR code with a **dedicated** WhatsApp number on first run):
   ```powershell
   cd server\whatsapp_baileys
   npm install
   npm start
   ```

## Local Testing (No real money)
Set `ALLOW_DEV_SIMULATION=true` in `server/.env`, start the server, create an order from the WorkerBee UI (or `POST /checkout`), and trigger a simulated Tuma payment:
```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/dev/simulate-payment/ORD_XXXXXX
```
