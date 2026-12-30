/**
 * جسر واتساب لـ MH AI.
 *
 * بيربط رقم واتساب حقيقي ببروتوكول الأجهزة المرتبطة (نفس فكرة WhatsApp Web)،
 * وبيحوّل الرسايل الجاية للـ FastAPI، والرد بيرجع يتبعت من نفس الرقم.
 *
 * ثلاث قواعد مقصودة:
 * 1) الجلسة بتتحفظ في Postgres (جدول wa_auth)، فالـ QR بيتطلب مرة واحدة بس مهما
 *    حصل restart أو نشر جديد.
 * 2) إعادة الاتصال محدودة: ٣ محاولات في ١٠ دقايق، وبعدها الجسر بيقف ويسجّل
 *    status=stopped — إعادة الاتصال بلا حدود هي أسرع طريق لقفل الرقم.
 * 3) مفيش إرسال من غير طلب واضح من التطبيق: الجسر مش بيبعت حاجة من نفسه.
 *
 * المخاطر معروفة ومقبولة من صاحب الرقم: ده مش المسار الرسمي، والرقم ممكن يتقفل.
 */
import http from 'node:http';
import makeWASocket, {
  BufferJSON,
  DisconnectReason,
  fetchLatestBaileysVersion,
  initAuthCreds,
  proto,
} from '@whiskeysockets/baileys';
import pino from 'pino';
import QRCode from 'qrcode';
import pg from 'pg';

const APP_URL = process.env.APP_URL || 'http://127.0.0.1:' + (process.env.PORT || '8000');
const BRIDGE_KEY = process.env.WHATSAPP_BRIDGE_KEY || '';
const BRIDGE_PORT = Number(process.env.WHATSAPP_BRIDGE_PORT || 8099);
const DB_URL = (process.env.DATABASE_URL || '').replace('postgresql+psycopg', 'postgresql');

const logger = pino({ level: process.env.WHATSAPP_LOG_LEVEL || 'warn' });

if (!BRIDGE_KEY) {
  console.log('[wa] WHATSAPP_BRIDGE_KEY is not set: the bridge stays off.');
  process.exit(0);
}
if (!DB_URL) {
  console.log('[wa] DATABASE_URL is missing: the bridge needs it to keep the session.');
  process.exit(0);
}

const pool = new pg.Pool({ connectionString: DB_URL, ssl: DB_URL.includes('neon.tech') ? { rejectUnauthorized: false } : undefined });

const logRing = [];
const origLog = console.log.bind(console);
console.log = (...args) => {
  const line = new Date().toISOString() + ' ' + args.map((a) => (typeof a === 'string' ? a : JSON.stringify(a))).join(' ');
  logRing.push(line);
  if (logRing.length > 400) logRing.shift();
  origLog(...args);
};

let state = { status: 'starting', qr: '', me: '', pair_code: '', pair_at: 0, pair_phone: '', updated_at: Date.now() };
let sock = null;
let reconnects = [];
let stopping = false;
let everConnected = false;
let pairingActive = false;

function setState(patch) {
  state = { ...state, ...patch, updated_at: Date.now() };
  console.log('[wa] state ->', state.status, state.me || '');
}

// ---------------------------------------------------------------- auth state
async function ensureTable() {
  await pool.query(`CREATE TABLE IF NOT EXISTS wa_auth (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_at BIGINT NOT NULL
  )`);
}

async function readAuth() {
  const { rows } = await pool.query('SELECT key, value FROM wa_auth');
  const credsRow = rows.find((r) => r.key === 'creds');
  const creds = credsRow ? JSON.parse(JSON.stringify(credsRow.value), BufferJSON.reviver) : initAuthCreds();
  const keys = {};
  for (const row of rows) {
    if (row.key.startsWith('key:')) {
      keys[row.key.slice(4)] = JSON.parse(JSON.stringify(row.value), BufferJSON.reviver);
    }
  }
  return { creds, keys };
}

async function saveCreds(creds) {
  await pool.query(
    'INSERT INTO wa_auth (key, value, updated_at) VALUES ($1, $2, $3) ON CONFLICT (key) DO UPDATE SET value = $2, updated_at = $3',
    ['creds', JSON.stringify(creds, BufferJSON.replacer), Date.now()],
  );
}

async function saveKey(id, value) {
  if (value === null || value === undefined) {
    await pool.query('DELETE FROM wa_auth WHERE key = $1', ['key:' + id]);
    return;
  }
  await pool.query(
    'INSERT INTO wa_auth (key, value, updated_at) VALUES ($1, $2, $3) ON CONFLICT (key) DO UPDATE SET value = $2, updated_at = $3',
    ['key:' + id, JSON.stringify(value, BufferJSON.replacer), Date.now()],
  );
}

function makeAuthState({ creds, keys }) {
  return {
    state: {
      creds,
      keys: {
        get: async (type, ids) => {
          const out = {};
          for (const id of ids) {
            const value = keys[type + '-' + id];
            if (value) out[id] = type === 'app-state-sync-key' ? proto.Message.AppStateSyncKeyData.fromObject(value) : value;
          }
          return out;
        },
        set: async (data) => {
          for (const [type, entries] of Object.entries(data)) {
            for (const [id, value] of Object.entries(entries)) {
              keys[type + '-' + id] = value;
              await saveKey(type + '-' + id, value);
            }
          }
        },
      },
    },
    saveCreds: () => saveCreds(creds),
  };
}

// ------------------------------------------------------------------ inbound
async function forwardToApp(from, text, name) {
  const response = await fetch(APP_URL + '/api/whatsapp/inbound', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Bridge-Key': BRIDGE_KEY },
    body: JSON.stringify({ from, text, name }),
  });
  if (!response.ok) {
    console.log('[wa] inbound rejected', response.status);
    return null;
  }
  const data = await response.json();
  return data && data.reply ? data.reply : null;
}

// ------------------------------------------------------------------- socket
function wireSocket(connection, { pairing = false } = {}) {
  connection.ev.on('connection.update', async (update) => {
    const { connection, lastDisconnect, qr } = update;
    if (qr) {
      if (pairing) {
        // In pair mode the code, not the QR, is what the owner uses; a QR here
        // would make the code look stale.
        return;
      }
      state.qr = qr;
      setState({ status: 'qr' });
    }
    if (connection === 'open') {
      reconnects = [];
      everConnected = true;
      pairingActive = false;
      state.qr = '';
      setState({ status: 'connected', me: connection.user?.id || '', pair_code: '', pair_at: 0, pair_phone: '' });
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode;
      if (stopping) return;
      // While a pairing code is pending, the old socket closing must not spawn a
      // normal socket: that one would show a QR and orphan the code.
      if (pairingActive) {
        console.log('[wa] socket closed while pairing, code', String(code));
        return;
      }
      if (code === DisconnectReason.loggedOut) {
        // The phone removed this device: pairing again needs a fresh QR, and a
        // reconnect loop would only hammer the account.
        setState({ status: 'logged_out', qr: '' });
        return;
      }
      // Before the first pairing the socket closes every time a QR code times
      // out. That is the normal pairing cycle, not a dropped session: counting
      // it would stop the bridge after three minutes and leave the owner with a
      // dead QR. The cap only guards a session that was actually connected.
      if (!everConnected) {
        setState({ status: 'reconnecting' });
        scheduleConnect(1000);
        return;
      }
      const now = Date.now();
      reconnects = reconnects.filter((t) => now - t < 10 * 60 * 1000);
      if (reconnects.length >= 3) {
        setState({ status: 'stopped' });
        console.log('[wa] too many reconnects in 10 minutes: stopped on purpose.');
        return;
      }
      reconnects.push(now);
      setState({ status: 'reconnecting' });
      scheduleConnect(4000);
    }
  });

  connection.ev.on('messages.upsert', async ({ messages, type }) => {
    if (type !== 'notify') return;
    for (const message of messages) {
      if (message.key.fromMe) continue;
      const jid = message.key.remoteJid || '';
      if (jid.endsWith('@g.us') || jid.endsWith('@broadcast') || jid === 'status@broadcast') continue;
      const text =
        message.message?.conversation ||
        message.message?.extendedTextMessage?.text ||
        message.message?.imageMessage?.caption ||
        '';
      if (!text.trim()) continue;
      const from = jid.split('@')[0];
      try {
        const reply = await forwardToApp(from, text.trim(), message.pushName || '');
        if (reply) await sendText(jid, reply);
      } catch (error) {
        console.log('[wa] forward failed', error.message);
      }
    }
  });
}

async function buildSocket({ pairing = false } = {}) {
  await ensureTable();
  const { creds, keys } = await readAuth();
  const { state: authState, saveCreds: persistCreds } = makeAuthState({ creds, keys });
  const { version } = await fetchLatestBaileysVersion();
  const connection = makeWASocket({
    version,
    auth: authState,
    logger,
    browser: ['MH AI', 'Chrome', '1.0.0'],
    markOnlineOnConnect: false,
  });
  connection.ev.on('creds.update', persistCreds);
  wireSocket(connection, { pairing });
  sock = connection;
  return connection;
}

let connectTimer = null;

function scheduleConnect(delay, label = 'reconnect') {
  // One pending socket at a time. Two sockets on the same session fight over the
  // pairing reference and the code the owner is typing stops working.
  if (connectTimer) return;
  connectTimer = setTimeout(() => {
    connectTimer = null;
    connect().catch((error) => console.log('[wa] ' + label + ' failed', error.message));
  }, delay);
}

async function connect() {
  if (pairingActive) {
    console.log('[wa] connect skipped: a pairing code is pending');
    return;
  }
  await buildSocket();
}

/**
 * A pairing code, on a socket that has never shown a QR.
 *
 * Baileys only accepts requestPairingCode before the first QR is emitted: on a
 * socket that already produced one, WhatsApp answers "couldn't link device".
 * So this clears the session, builds a socket in pair mode, and asks at once.
 */

function waitForSocket(connection, timeoutMs = 25000) {
  const ws = connection?.ws;
  if (!ws) return Promise.reject(new Error('no websocket yet'));
  if (ws.readyState === 1) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('websocket did not open in time')), timeoutMs);
    ws.once('open', () => {
      clearTimeout(timer);
      resolve();
    });
    ws.once('error', (error) => {
      clearTimeout(timer);
      reject(new Error('websocket error: ' + (error?.message || 'unknown')));
    });
  });
}

async function startPairing(phone) {
  if (connectTimer) {
    clearTimeout(connectTimer);
    connectTimer = null;
  }
  pairingActive = true;
  await pool.query('DELETE FROM wa_auth');
  everConnected = false;
  reconnects = [];
  try {
    sock?.end(undefined);
  } catch {}
  const connection = await buildSocket({ pairing: true });
  // requestPairingCode needs an open websocket; asking on a socket that is still
  // connecting answers "Connection Closed" and burns the attempt.
  await waitForSocket(connection);
  const registeredBefore = Boolean(connection.authState?.creds?.registered);
  const at = Date.now();
  const code = await connection.requestPairingCode(phone);
  const registeredAfter = Boolean(connection.authState?.creds?.registered);
  setState({ status: 'pairing', pair_code: code, pair_at: at, pair_phone: phone });
  return { code, phone, at, registered_before: registeredBefore, registered_after: registeredAfter };
}

async function sendText(jid, text) {
  if (!sock) throw new Error('not connected');
  const target = jid.includes('@') ? jid : jid.replace(/\D/g, '') + '@s.whatsapp.net';
  await sock.sendMessage(target, { text });
  return { to: target };
}

// ---------------------------------------------------------------- http api
const server = http.createServer(async (req, res) => {
  const key = req.headers['x-bridge-key'];
  if (key !== BRIDGE_KEY) {
    res.writeHead(401).end('no');
    return;
  }
  try {
    if (req.method === 'GET' && req.url.startsWith('/status')) {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ status: state.status, me: state.me, has_qr: Boolean(state.qr), pair_code: state.pair_code || '', pair_at: state.pair_at || 0, pair_phone: state.pair_phone || '', updated_at: state.updated_at }));
      return;
    }
    if (req.method === 'GET' && req.url.startsWith('/logs')) {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ lines: logRing.slice(-200) }));
      return;
    }
    if (req.method === 'GET' && req.url.startsWith('/qr')) {
      if (!state.qr) {
        res.writeHead(404, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ status: state.status }));
        return;
      }
      const png = await QRCode.toBuffer(state.qr, { margin: 1, width: 512, color: { dark: '#0E0F12', light: '#FFFFFF' } });
      res.writeHead(200, { 'Content-Type': 'image/png' });
      res.end(png);
      return;
    }
    if (req.method === 'POST' && req.url.startsWith('/reset')) {
      // A rejected pairing leaves creds that can never work again; the only way
      // back to a scannable QR is a clean session.
      await pool.query('DELETE FROM wa_auth');
      everConnected = false;
      reconnects = [];
      try {
        sock?.end(undefined);
      } catch {}
      state = { status: 'starting', qr: '', me: '', updated_at: Date.now() };
      scheduleConnect(800, 'reset connect');
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ reset: true }));
      return;
    }
    if (req.method === 'POST' && req.url.startsWith('/pair')) {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
      const phone = String(body.phone || '').replace(/\D/g, '');
      if (phone.length < 8) {
        res.writeHead(400).end('phone is required');
        return;
      }
      try {
        const out = await startPairing(phone);
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(out));
      } catch (error) {
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: error.message }));
      }
      return;
    }
    if (req.method === 'POST' && req.url.startsWith('/restart')) {
      reconnects = [];
      try {
        sock?.end(undefined);
      } catch {}
      scheduleConnect(500, 'restart');
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ restarted: true }));
      return;
    }
    if (req.method === 'POST' && req.url.startsWith('/send')) {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
      if (!body.to || !body.text) {
        res.writeHead(400).end('to and text are required');
        return;
      }
      const out = await sendText(String(body.to), String(body.text));
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(out));
      return;
    }
    res.writeHead(404).end('no');
  } catch (error) {
    console.log('[wa] api error', error.message);
    res.writeHead(500, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: error.message }));
  }
});

server.listen(BRIDGE_PORT, '127.0.0.1', () => console.log('[wa] bridge api on', BRIDGE_PORT));

connect().catch((error) => {
  console.log('[wa] first connect failed', error.message);
  setState({ status: 'error' });
});

process.on('SIGTERM', () => {
  stopping = true;
  server.close();
  try {
    sock?.end(undefined);
  } catch {}
  process.exit(0);
});
