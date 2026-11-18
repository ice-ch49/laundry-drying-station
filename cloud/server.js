// Laundry Drying Station — backend API (Express + MongoDB Atlas)
// Env vars (cloud/.env locally, Render → Environment in the cloud):
//   DATABASE_URL, DEVICE_TOKEN, COMMAND_TTL_SECONDS, DASHBOARD_KEY, PORT (Render sets PORT itself)
//   DNS_SERVERS (local laptop only, e.g. 8.8.8.8,1.1.1.1 — fixes "querySrv ECONNREFUSED")
const dns = require("dns");
require("dotenv").config();
if (process.env.DNS_SERVERS) dns.setServers(process.env.DNS_SERVERS.split(","));

const path = require("path");
const express = require("express");
const cors = require("cors");
const { MongoClient } = require("mongodb");

const PORT = process.env.PORT || 3000;
const DEVICE_TOKEN = process.env.DEVICE_TOKEN;
const DASHBOARD_KEY = process.env.DASHBOARD_KEY;          // lets the dashboard send commands
const COMMAND_TTL_SECONDS = Number(process.env.COMMAND_TTL_SECONDS || 30);
const MAX_BATCH = 500;                                    // max readings per POST
const ONLINE_AFTER_S = 30;                                // gateway "online" if seen within 30 s
const ACTIONS = ["start", "stop", "set_pwm"];
const SOURCES = ["manual", "ai", "test"];
const ACK_STATUSES = ["applied", "rejected", "expired"];
const ACK_REASONS = ["leak", "stop_pressed", "sensor_fault"];
const LEGACY_LEVELS = { off: null, low: 30, medium: 60, high: 100 };   // old { fan_level } commands

if (!process.env.DATABASE_URL) console.error("Missing DATABASE_URL");
if (!DEVICE_TOKEN) console.error("Missing DEVICE_TOKEN — device routes will reject everything");
if (!DASHBOARD_KEY) console.warn("No DASHBOARD_KEY — dashboard buttons cannot send commands");

const app = express();
app.use(cors());
app.use(express.json({ limit: "1mb" }));
app.use(express.static(path.join(__dirname, "public")));   // dashboard page at "/"

// ---------------------------------------------------------------- database
const client = new MongoClient(process.env.DATABASE_URL || "mongodb://invalid");
let db = null;

async function connectDb() {
  try {
    await client.connect();
    db = client.db();                                     // name from the URL (…mongodb.net/laundry)
    const readings = db.collection("readings");
    await readings.createIndex({ device_id: 1, node_id: 1, seq: 1, node_ms: 1 }, { unique: true, name: "dedupe" });
    await readings.createIndex({ run_id: 1, ts: 1 }, { name: "run_time" });
    await readings.createIndex({ ts: -1 }, { name: "latest" });
    await db.collection("command_acks").createIndex({ device_id: 1, command_id: 1 }, { unique: true, name: "one_ack" });
    await db.collection("command_log").createIndex({ device_id: 1, issued_at: -1 }, { name: "latest" });
    await db.collection("events").createIndex({ device_id: 1, ts: -1 }, { name: "latest" });
    console.log(`MongoDB connected (database: ${db.databaseName})`);
  } catch (err) {
    console.error("MongoDB connection failed, retrying in 5 s:", err.message);
    setTimeout(connectDb, 5000);
  }
}

function needDb(req, res, next) {
  if (!db) return res.status(503).json({ ok: false, error: "database not connected yet" });
  next();
}

// Gateway / simulator:  x-device-token: <DEVICE_TOKEN>
function needDevice(req, res, next) {
  if (!DEVICE_TOKEN || req.get("x-device-token") !== DEVICE_TOKEN) {
    return res.status(401).json({ ok: false, error: "bad or missing device token" });
  }
  next();
}

// Commands may come from the device token (scripts) OR the dashboard key (browser buttons)
function needCommander(req, res, next) {
  const okDevice = DEVICE_TOKEN && req.get("x-device-token") === DEVICE_TOKEN;
  const okDash = DASHBOARD_KEY && req.get("x-dashboard-key") === DASHBOARD_KEY;
  if (!okDevice && !okDash) return res.status(401).json({ ok: false, error: "bad or missing dashboard key" });
  next();
}

const num = v => (typeof v === "number" && Number.isFinite(v) ? v : null);
const bool = v => (typeof v === "boolean" ? v : null);

// ---------------------------------------------------------------- commands
async function nextCommandId() {
  const doc = await db.collection("counters").findOneAndUpdate(
    { _id: "command" }, { $inc: { seq: 1 } }, { upsert: true, returnDocument: "after" });
  return `c-${doc.seq}`;
}

// What the gateway receives. Old commands without a command_id are not sent at all.
function publicCommand(cmd) {
  if (!cmd || !cmd.command_id) return null;
  return {
    command_id: cmd.command_id, action: cmd.action, pwm_pct: cmd.pwm_pct ?? null,
    source: cmd.source, issued_at: cmd.issued_at, expires_at: cmd.expires_at,
    expired: cmd.expires_at < new Date(),
  };
}

async function currentCommand(deviceId) {
  return publicCommand(await db.collection("commands").findOne({ device_id: deviceId }));
}

// ---------------------------------------------------------------- health
app.get("/health", (req, res) => res.json({ ok: true, time: new Date().toISOString() }));
app.get("/health/db", async (req, res) => {
  if (!db) return res.status(503).json({ ok: false, db: "not connected" });
  try {
    await db.command({ ping: 1 });
    const readings = await db.collection("readings").estimatedDocumentCount();
    res.json({ ok: true, db: db.databaseName, readings });
  } catch (err) {
    res.status(500).json({ ok: false, error: err.message });
  }
});

// ---------------------------------------------------------------- gateway → cloud
// POST /api/readings
// { "device_id":"gw-01", "run_id":"...",
//   "readings":[ { "node_id":1, "seq":42, "node_ms":123456, "gw_epoch_ms":1795400000000,
//                  "weight_g":512.3, "temp_c":28.41, "rh":61.2, "lux":350, "fan_v":12.0, "fan_ma":180,
//                  "fan_on":true, "pwm_pct":60, "leak":false, "flags":7 } ] }
// Reply: { ok, inserted, duplicates, rejected, command }
app.post("/api/readings", needDevice, needDb, async (req, res) => {
  const { device_id, run_id = null, readings } = req.body || {};
  if (typeof device_id !== "string" || !Array.isArray(readings) || readings.length === 0) {
    return res.status(400).json({ ok: false, error: "need device_id (string) and readings (non-empty array)" });
  }
  if (readings.length > MAX_BATCH) {
    return res.status(413).json({ ok: false, error: `max ${MAX_BATCH} readings per request` });
  }

  const now = new Date();
  const docs = [];
  let rejected = 0;
  for (const r of readings) {
    if (!r || !Number.isInteger(r.seq) || !Number.isInteger(r.node_ms)) { rejected++; continue; }
    docs.push({
      device_id, run_id: r.run_id ?? run_id,
      node_id: Number.isInteger(r.node_id) ? r.node_id : 1,
      seq: r.seq, node_ms: r.node_ms,
      ts: num(r.gw_epoch_ms) ? new Date(r.gw_epoch_ms) : now,
      received_at: now,
      weight_g: num(r.weight_g), temp_c: num(r.temp_c), rh: num(r.rh),
      lux: num(r.lux), fan_v: num(r.fan_v), fan_ma: num(r.fan_ma),
      fan_on: bool(r.fan_on), pwm_pct: num(r.pwm_pct),
      fan_level: typeof r.fan_level === "string" ? r.fan_level : null,   // older gateway / simulator
      leak: bool(r.leak),
      flags: Number.isInteger(r.flags) ? r.flags : 0,
    });
  }

  let inserted = 0, duplicates = 0;
  if (docs.length) {
    try {
      const result = await db.collection("readings").insertMany(docs, { ordered: false });
      inserted = result.insertedCount;
    } catch (err) {
      // ordered:false → good docs are still saved; duplicate-key errors (11000) are expected on retries
      inserted = err.result?.insertedCount ?? err.insertedCount ?? 0;
      const writeErrors = err.writeErrors ? [].concat(err.writeErrors) : [];
      duplicates = writeErrors.filter(e => (e.code ?? e.err?.code) === 11000).length;
      if (writeErrors.length !== duplicates || (!writeErrors.length && err.code !== 11000)) {
        console.error("insertMany error:", err.message);
        return res.status(500).json({ ok: false, error: "database write failed" });
      }
      if (!writeErrors.length) duplicates = docs.length - inserted;
    }
  }

  await db.collection("devices").updateOne(
    { device_id }, { $set: { device_id, last_seen: now } }, { upsert: true });

  res.json({ ok: true, inserted, duplicates, rejected, command: await currentCommand(device_id) });
});

// POST /api/command-ack — gateway confirms what it actually did with a command
// { "device_id":"gw-01", "command_id":"c-12", "status":"applied"|"rejected"|"expired",
//   "reason": null|"leak"|"stop_pressed"|"sensor_fault", "fan_on":true, "pwm_pct_actual":60 }
app.post("/api/command-ack", needDevice, needDb, async (req, res) => {
  const { device_id, command_id, status, reason = null, fan_on = null, pwm_pct_actual = null } = req.body || {};
  if (typeof device_id !== "string" || typeof command_id !== "string" || !ACK_STATUSES.includes(status)) {
    return res.status(400).json({ ok: false, error: `need device_id, command_id and status (${ACK_STATUSES.join(", ")})` });
  }
  const ack = {
    device_id, command_id, status,
    reason: ACK_REASONS.includes(reason) ? reason : (reason == null ? null : String(reason).slice(0, 40)),
    fan_on: bool(fan_on), pwm_pct_actual: num(pwm_pct_actual), acked_at: new Date(),
  };
  // One ack per command: a repeated ack (e.g. after reconnect) just updates the same record
  await db.collection("command_acks").updateOne({ device_id, command_id }, { $set: ack }, { upsert: true });
  await db.collection("command_log").updateOne({ device_id, command_id }, { $set: { ack } });
  res.json({ ok: true });
});

// POST /api/events
// { "device_id":"gw-01", "type":"leak", "detail":{...} }
app.post("/api/events", needDevice, needDb, async (req, res) => {
  const { device_id, type, detail = {} } = req.body || {};
  if (typeof device_id !== "string" || typeof type !== "string") {
    return res.status(400).json({ ok: false, error: "need device_id and type" });
  }
  await db.collection("events").insertOne({ device_id, type: type.slice(0, 40), detail, ts: new Date() });
  res.json({ ok: true });
});

// ---------------------------------------------------------------- commands (dashboard / scripts / AI)
// POST /api/commands   (header x-dashboard-key OR x-device-token)
// { "device_id":"gw-01", "action":"start"|"stop"|"set_pwm", "pwm_pct":60, "source":"manual"|"test"|"ai" }
// Old form still works: { "device_id":"gw-01", "fan_level":"medium" }
app.post("/api/commands", needCommander, needDb, async (req, res) => {
  let { device_id, action, pwm_pct, source = "manual", fan_level } = req.body || {};
  if (typeof device_id !== "string") return res.status(400).json({ ok: false, error: "need device_id" });

  if (!action && fan_level !== undefined) {               // legacy { fan_level }
    if (!(fan_level in LEGACY_LEVELS)) {
      return res.status(400).json({ ok: false, error: "fan_level must be off, low, medium or high" });
    }
    action = fan_level === "off" ? "stop" : "start";
    pwm_pct = LEGACY_LEVELS[fan_level];
  }
  if (!ACTIONS.includes(action)) {
    return res.status(400).json({ ok: false, error: `action must be one of ${ACTIONS.join(", ")}` });
  }
  if (pwm_pct !== undefined && pwm_pct !== null) {
    if (typeof pwm_pct !== "number" || !Number.isFinite(pwm_pct)) {
      return res.status(400).json({ ok: false, error: "pwm_pct must be a number 0–100" });
    }
    pwm_pct = Math.round(Math.min(100, Math.max(0, pwm_pct)));
  } else {
    pwm_pct = null;
  }
  if (action === "set_pwm" && pwm_pct === null) {
    return res.status(400).json({ ok: false, error: "set_pwm needs pwm_pct" });
  }
  if (action === "stop") pwm_pct = null;
  if (!SOURCES.includes(source)) source = "manual";

  const issued_at = new Date();
  const cmd = {
    device_id, command_id: await nextCommandId(), action, pwm_pct, source, issued_at,
    expires_at: new Date(issued_at.getTime() + COMMAND_TTL_SECONDS * 1000),
  };
  // Latest command per device (what the gateway gets) + full history (for the report)
  await db.collection("commands").replaceOne({ device_id }, cmd, { upsert: true });
  await db.collection("command_log").insertOne({ ...cmd });
  res.json({ ok: true, command: publicCommand(cmd) });
});

// ---------------------------------------------------------------- dashboard (read-only)
// GET /api/readings?run_id=...&device_id=gw-01&limit=300  → oldest → newest
app.get("/api/readings", needDb, async (req, res) => {
  const limit = Math.min(Number(req.query.limit) || 300, 5000);
  const filter = {};
  if (req.query.run_id) filter.run_id = req.query.run_id;
  if (req.query.device_id) filter.device_id = req.query.device_id;
  const rows = await db.collection("readings")
    .find(filter, { projection: { _id: 0 } }).sort({ ts: -1 }).limit(limit).toArray();
  res.json(rows.reverse());
});

// GET /api/status?device_id=gw-01
// { latest, requested, confirmed, gateway:{ online, last_seen, seconds_ago, fan_on, pwm_pct } }
app.get("/api/status", needDb, async (req, res) => {
  const device_id = req.query.device_id || "gw-01";
  const [latest, cmdDoc, confirmed, dev] = await Promise.all([
    db.collection("readings").find({ device_id }, { projection: { _id: 0 } }).sort({ received_at: -1, node_ms: -1 }).limit(1).next(),
    db.collection("commands").findOne({ device_id }, { projection: { _id: 0 } }),
    db.collection("command_acks").find({ device_id }, { projection: { _id: 0 } }).sort({ acked_at: -1 }).limit(1).next(),
    db.collection("devices").findOne({ device_id }),
  ]);
  const requested = publicCommand(cmdDoc);
  const lastSeen = dev?.last_seen || null;
  const secondsAgo = lastSeen ? Math.round((Date.now() - lastSeen.getTime()) / 1000) : null;
  res.json({
    device_id, latest, requested,
    // the ack that belongs to the CURRENT command, if the gateway has answered it yet
    requested_ack: requested && confirmed && confirmed.command_id === requested.command_id ? confirmed : null,
    confirmed,
    gateway: {
      online: secondsAgo !== null && secondsAgo <= ONLINE_AFTER_S,
      last_seen: lastSeen, seconds_ago: secondsAgo,
      fan_on: latest?.fan_on ?? null, pwm_pct: latest?.pwm_pct ?? null,   // what the fan is ACTUALLY doing
    },
  });
});

// GET /api/events?device_id=gw-01&limit=10  → newest first
app.get("/api/events", needDb, async (req, res) => {
  const limit = Math.min(Number(req.query.limit) || 10, 200);
  const filter = req.query.device_id ? { device_id: req.query.device_id } : {};
  const rows = await db.collection("events")
    .find(filter, { projection: { _id: 0 } }).sort({ ts: -1 }).limit(limit).toArray();
  res.json(rows);
});

// GET /api/commands/log?device_id=gw-01&limit=20  → newest first (with the gateway's ack)
app.get("/api/commands/log", needDb, async (req, res) => {
  const limit = Math.min(Number(req.query.limit) || 20, 200);
  const filter = req.query.device_id ? { device_id: req.query.device_id } : {};
  const rows = await db.collection("command_log")
    .find(filter, { projection: { _id: 0 } }).sort({ issued_at: -1 }).limit(limit).toArray();
  res.json(rows);
});

// ---------------------------------------------------------------- start
app.listen(PORT, () => console.log(`API running on port ${PORT}`));
connectDb();