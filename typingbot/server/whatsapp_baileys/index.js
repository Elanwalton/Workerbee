const crypto = require("crypto");
const http = require("http");
const path = require("path");
const pino = require("pino");
const qrcode = require("qrcode-terminal");
const {
  default: makeWASocket,
  DisconnectReason,
  fetchLatestBaileysVersion,
  useMultiFileAuthState,
} = require("@whiskeysockets/baileys");

require("dotenv").config({ path: path.resolve(__dirname, "../.env") });

const HOST = process.env.BAILEYS_HOST || "127.0.0.1";
const PORT = Number(process.env.BAILEYS_PORT || 3001);
const AUTH_DIR = process.env.BAILEYS_AUTH_DIR || path.join(__dirname, "auth_info");
const WEBHOOK_SECRET = (process.env.WHATSAPP_WEBHOOK_SECRET || "").trim();

let sock = null;
let connected = false;
let connecting = false;

function secretsMatch(provided, expected) {
  if (!expected || !provided) return false;
  const a = Buffer.from(String(provided), "utf8");
  const b = Buffer.from(String(expected), "utf8");
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

async function startWhatsApp() {
  if (connecting) return;
  connecting = true;
  try {
    const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
    const { version } = await fetchLatestBaileysVersion();

    sock = makeWASocket({
      version,
      auth: state,
      logger: pino({ level: process.env.BAILEYS_LOG_LEVEL || "silent" }),
      browser: ["TypingBot", "Chrome", "1.0.0"],
    });

    sock.ev.on("creds.update", saveCreds);

    sock.ev.on("connection.update", (update) => {
      const { connection, lastDisconnect, qr } = update;
      if (qr) {
        console.log("\n[WhatsApp Baileys] Scan this QR code with your dedicated WhatsApp number:");
        qrcode.generate(qr, { small: true });
      }
      if (connection === "open") {
        connected = true;
        console.log("[WhatsApp Baileys] Connected as:", sock.user?.id || "unknown");
      } else if (connection === "close") {
        connected = false;
        const statusCode = lastDisconnect?.error?.output?.statusCode;
        const shouldReconnect = statusCode !== DisconnectReason.loggedOut;
        console.log(`[WhatsApp Baileys] Disconnected (code=${statusCode}). Reconnect=${shouldReconnect}`);
        if (shouldReconnect) {
          setTimeout(() => {
            connecting = false;
            startWhatsApp();
          }, 3000);
          return;
        }
        console.log("[WhatsApp Baileys] Logged out. Delete auth_info folder and restart to re-scan QR.");
      }
    });
  } catch (err) {
    console.error("[WhatsApp Baileys] Startup error:", err.message);
    setTimeout(() => {
      connecting = false;
      startWhatsApp();
    }, 5000);
    return;
  }
  connecting = false;
}

function readJson(req) {
  return new Promise((resolve, reject) => {
    let raw = "";
    req.on("data", (chunk) => {
      raw += chunk;
      if (raw.length > 65536) {
        reject(new Error("Payload too large"));
        req.destroy();
      }
    });
    req.on("end", () => {
      try {
        resolve(raw ? JSON.parse(raw) : {});
      } catch {
        reject(new Error("Invalid JSON"));
      }
    });
  });
}

function sendJson(res, code, obj) {
  res.writeHead(code, { "Content-Type": "application/json" });
  res.end(JSON.stringify(obj));
}

function createServer(customSendFn = null) {
  return http.createServer(async (req, res) => {
    if (req.method === "GET" && req.url === "/health") {
      return sendJson(res, 200, {
        ok: true,
        connected,
      });
    }

    if (req.method === "POST" && req.url === "/send") {
      const provided = req.headers["x-webhook-secret"] || "";
      if (!secretsMatch(provided, WEBHOOK_SECRET)) {
        return sendJson(res, 403, { error: "Unauthorized webhook secret" });
      }
      let body;
      try {
        body = await readJson(req);
      } catch (e) {
        return sendJson(res, 400, { error: e.message });
      }

      const digits = String(body.phone || "").replace(/\D+/g, "");
      const message = String(body.message || "").trim();
      if (!digits || !message) {
        return sendJson(res, 400, { error: "Missing phone or message" });
      }

      if (customSendFn) {
        const out = await customSendFn(digits, message, body);
        return sendJson(res, 200, { ok: true, ...out });
      }

      if (!sock || !connected) {
        return sendJson(res, 503, { error: "WhatsApp Baileys is not connected yet" });
      }

      try {
        const jid = `${digits}@s.whatsapp.net`;
        const [check] = await sock.onWhatsApp(jid);
        if (!check || !check.exists) {
          return sendJson(res, 404, { error: `Number ${digits} is not registered on WhatsApp` });
        }
        const sent = await sock.sendMessage(check.jid || jid, { text: message });
        return sendJson(res, 200, { ok: true, to: check.jid || jid, messageId: sent?.key?.id || null });
      } catch (err) {
        console.error("[WhatsApp Baileys] Send error:", err.message);
        return sendJson(res, 502, { error: err.message });
      }
    }

    return sendJson(res, 404, { error: "Not found" });
  });
}

if (require.main === module) {
  if (!WEBHOOK_SECRET) {
    console.error("[WhatsApp Baileys] FATAL: WHATSAPP_WEBHOOK_SECRET must be set in server/.env");
    process.exit(1);
  }
  startWhatsApp();
  const server = createServer();
  server.listen(PORT, HOST, () => {
    console.log(`[WhatsApp Baileys] Listening on http://${HOST}:${PORT}`);
  });
}

module.exports = { createServer, secretsMatch };
