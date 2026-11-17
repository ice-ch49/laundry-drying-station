// Laundry Drying Station — backend API (Express + MongoDB Atlas)
// Env vars (cloud/.env locally, Render → Environment in the cloud):
//   DATABASE_URL, DEVICE_TOKEN, COMMAND_TTL_SECONDS, PORT (Render sets PORT itself)
const dns = require("dns");
require("dotenv").config();
if (process.env.DNS_SERVERS) dns.setServers(process.env.DNS_SERVERS.split(","));
const express = require("express");
const cors = require("cors");
const { MongoClient } = require("mongodb");

const PORT = process.env.PORT || 3000;
const DEVICE_TOKEN = process.env.DEVICE_TOKEN;
const COMMAND_TTL_SECONDS = Number(process.env.COMMAND_TTL_SECONDS || 30);
const MAX_BATCH = 500;          // max readings per POST
const FAN_LEVELS = ["off", "low", "medium", "high"];

if (!process.env.DATABASE_URL) console.error("Missing DATABASE_URL");
if (!DEVICE_TOKEN) console.error("Missing DEVICE_TOKEN — device routes will reject everything");

const app = express();
app.use(cors());                          // dashboard on another domain (e.g. Vercel) can call the API
app.use(express.json({ limit: "1mb" }));

// ---------------------------------------------------------------- database
const client = new MongoClient(process.env.DATABASE_URL || "mongodb://invalid");
let db = null;                            // set once connected

async function connectDb() {
  try {
    await client.connect();
    db = client.db();                     // database name comes from the URL (…mongodb.net/laundry)
    // Same (device, node, seq, node_ms) twice = a retried packet → rejected as a duplicate
    await db.collection("readings").createIndex(
      { device_id: 1, node_id: 1, seq: 1, node_ms: 1 }, { unique: true, name: "dedupe" });
    await db.collection("readings").createIndex({ run_id: 1, ts: 1 }, { name: "run_time" });
    await db.collection("readings").createIndex({ ts: -1 }, { name: "latest" });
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

// Device routes need header:  x-device-token: <DEVICE_TOKEN>
function needDevice(req, res, next) {
  if (!DEVICE_TOKEN || req.get("x-device-token") !== DEVICE_TOKEN) {
    return res.status(401).json({ ok: false, error: "bad or missing device token" });
  }
  next();
}

const num = v => (typeof v === "number" && Number.isFinite(v) ? v : null);

// Current fan command for a device. Expired or missing → gateway uses its fallback speed.
async function currentCommand(deviceId) {
  const cmd = await db.collection("commands").findOne({ device_id: deviceId });
  if (!cmd) return null;
  return { fan_level: cmd.fan_level, source: cmd.source,
           issued_at: cmd.issued_at, expires_at: cmd.expires_at,
           expired: cmd.expires_at < new Date() };
}

// ---------------------------------------------------------------- health
app.get("/", (req, res) => res.send("Laundry Drying Station API is running"));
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
// Body:
// { "device_id": "gw-01", "run_id": "test-001" (optional),
//   "readings": [ { "node_id": 1, "seq": 42, "node_ms": 123456, "gw_epoch_ms": 1795000000000 (optional),
//                   "weight_g": 512.3, "temp_c": 28.4, "rh": 61.2,
//                   "lux": 350, "fan_v": 12.0, "fan_ma": 180, "fan_level": "low", "leak": false, "flags": 0 } ] }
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
      ts: num(r.gw_epoch_ms) ? new Date(r.gw_epoch_ms) : now,   // gateway's NTP time if it has one
      received_at: now,
      weight_g: num(r.weight_g), temp_c: num(r.temp_c), rh: num(r.rh),
      lux: num(r.lux), fan_v: num(r.fan_v), fan_ma: num(r.fan_ma),
      fan_level: FAN_LEVELS.includes(r.fan_level) ? r.fan_level : null,
      leak: typeof r.leak === "boolean" ? r.leak : null,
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

  res.json({ ok: true, inserted, duplicates, rejected, command: await currentCommand(device_id) });
});

// Faults, manual stop, leak, OTA version changes
// Body: { "device_id": "gw-01", "type": "leak" | "stop" | "sensor_fault" | "ota" | ..., "detail": {...} }
app.post("/api/events", needDevice, needDb, async (req, res) => {
  const { device_id, type, detail = {} } = req.body || {};
  if (typeof device_id !== "string" || typeof type !== "string") {
    return res.status(400).json({ ok: false, error: "need device_id and type" });
  }
  await db.collection("events").insertOne({ device_id, type, detail, ts: new Date() });
  res.json({ ok: true });
});

// ---------------------------------------------------------------- fan commands
// For now: set by hand for testing. Later the AI writes here with source "ai".
// Body: { "device_id": "gw-01", "fan_level": "low", "source": "manual" }
app.post("/api/commands", needDevice, needDb, async (req, res) => {
  const { device_id, fan_level, source = "manual" } = req.body || {};
  if (typeof device_id !== "string" || !FAN_LEVELS.includes(fan_level)) {
    return res.status(400).json({ ok: false, error: `fan_level must be one of ${FAN_LEVELS.join(", ")}` });
  }
  const issued_at = new Date();
  const expires_at = new Date(issued_at.getTime() + COMMAND_TTL_SECONDS * 1000);
  await db.collection("commands").updateOne(
    { device_id },
    { $set: { device_id, fan_level, source, issued_at, expires_at } },
    { upsert: true });
  res.json({ ok: true, command: { fan_level, source, issued_at, expires_at } });
});

// ---------------------------------------------------------------- dashboard (read-only)
// GET /api/readings?run_id=test-001&limit=300
app.get("/api/readings", needDb, async (req, res) => {
  const limit = Math.min(Number(req.query.limit) || 300, 5000);
  const filter = req.query.run_id ? { run_id: req.query.run_id } : {};
  const rows = await db.collection("readings")
    .find(filter, { projection: { _id: 0 } }).sort({ ts: -1 }).limit(limit).toArray();
  res.json(rows.reverse());                // oldest → newest, ready for a line chart
});

// GET /api/status?device_id=gw-01  → latest reading + current command
app.get("/api/status", needDb, async (req, res) => {
  const filter = req.query.device_id ? { device_id: req.query.device_id } : {};
  const latest = await db.collection("readings")
    .find(filter, { projection: { _id: 0 } }).sort({ ts: -1 }).limit(1).next();
  const command = latest ? await currentCommand(latest.device_id) : null;
  res.json({ latest, command });
});

// ---------------------------------------------------------------- start
app.listen(PORT, () => console.log(`API running on port ${PORT}`));
connectDb();