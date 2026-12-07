// Laundry Drying Station — backend API (Express + MongoDB Atlas)
// Env vars (cloud/.env locally, Render → Environment in the cloud):
//   DATABASE_URL, DEVICE_TOKEN, COMMAND_TTL_SECONDS, DASHBOARD_KEY, PORT (Render sets PORT itself)
//   DNS_SERVERS (local laptop only, e.g. 8.8.8.8,1.1.1.1 — fixes "querySrv ECONNREFUSED")
//   BREVO_API_KEY, ALERT_EMAIL_FROM, ALERT_EMAIL_TO (comma-separated) — email alerts (M6) via Brevo's HTTP API
//                 (Render's free plan blocks SMTP ports, so no SMTP). OFFLINE_ALERT_S (default 120).
//   WEIGHT_SCALE (optional, default 1) — multiplies every weight from the gateway (load cell calibration
//                 fix in the cloud: real grams ÷ shown grams). The raw value is kept as weight_raw_g.
//                 The dashboard's "Zero scale" button then subtracts a tare (devices.weight_zero_g).
//   AI_LEARN_MIN (optional, default 15) — AI runs without a dry weight: minutes at a fixed speed
//                 to measure the garment's drying curve before the AI takes over
const dns = require("dns");
require("dotenv").config();
if (process.env.DNS_SERVERS) dns.setServers(process.env.DNS_SERVERS.split(","));

const path = require("path");
const fs = require("fs");
const express = require("express");
const cors = require("cors");
const { MongoClient } = require("mongodb");

const PORT = process.env.PORT || 3000;
const DEVICE_TOKEN = process.env.DEVICE_TOKEN;
const DASHBOARD_KEY = process.env.DASHBOARD_KEY;          // lets the dashboard send commands
const COMMAND_TTL_SECONDS = Number(process.env.COMMAND_TTL_SECONDS || 30);
const WEIGHT_SCALE = Number(process.env.WEIGHT_SCALE) > 0 ? Number(process.env.WEIGHT_SCALE) : 1;
console.log(`Weight scale: ×${WEIGHT_SCALE}`);
const MAX_BATCH = 500;                                    // max readings per POST
const ONLINE_AFTER_S = 30;                                // gateway "online" if seen within 30 s
const ACTIONS = ["start", "stop", "set_pwm"];
const SOURCES = ["manual", "ai", "test"];
// Fan levels for training runs: below ~50 % the fan moves almost no air over the garment
const RUN_MODES = { "fixed-50": 50, "fixed-75": 75, "fixed-100": 100, "ai": null, "manual": null };
const RENEW_WHEN_LEFT_S = 12;
const AI_MIN_CHANGE_S = 60;                               // AI runs: change fan level at most once a minute

// ---------------------------------------------------------------- AI model (ml/train_model.py → cloud/model.json)
const MODEL_PATH = process.env.MODEL_PATH || path.join(__dirname, "model.json");
let MODEL = null;
try {
  MODEL = JSON.parse(fs.readFileSync(MODEL_PATH, "utf8"));
  console.log(`AI model loaded: ${MODEL.trained_runs?.length ?? "?"} runs, levels ${MODEL.candidates_pwm}`);
} catch (e) {
  console.warn("No AI model (cloud/model.json) — AI runs are disabled until it is added");
}

// ---------------------------------------------------------------- notifications (M6): email via Brevo
const BREVO_API_KEY = process.env.BREVO_API_KEY;
const ALERT_EMAIL_FROM = process.env.ALERT_EMAIL_FROM;
const ALERT_EMAIL_TO = (process.env.ALERT_EMAIL_TO || "").split(",").map(s => s.trim()).filter(Boolean);
const OFFLINE_ALERT_S = Number(process.env.OFFLINE_ALERT_S || 120);
// Which events send an email, how often at most (per device and type), and what it says
const ALERTS = {
  leak:            { cooldown_s: 600,  subject: "Water leak detected - fan stopped",
                     text: d => `The water sensor detected water${d.water_mv != null ? ` (${d.water_mv} mV)` : ""}. The gateway switched the fan OFF. Check the tray and keep water away from the electronics.` },
  stop_pressed:    { cooldown_s: 60,   subject: "Stop button pressed - fan stopped",
                     text: () => "Someone pressed the Stop button on the station. The fan stays OFF until the button is released." },
  sensor_fault:    { cooldown_s: 600,  subject: "Sensor fault - fan stopped",
                     text: d => `The gateway reported a sensor fault (${d.fault ?? "unknown"}). The fan is OFF for safety. Check the sensor wiring.` },
  buffer_overflow: { cooldown_s: 1800, subject: "Gateway buffer full - some readings lost",
                     text: d => `The gateway could not upload for a long time and its buffer (${d.capacity ?? "?"} readings) filled up. Check the Wi-Fi.` },
  boot:            { cooldown_s: 300,  subject: "Gateway restarted",
                     text: d => `The gateway restarted (reset reason ${d.reset_reason ?? "?"}), for example after a power loss, and is sending data again.` },
  wifi_restored:   { cooldown_s: 300,  subject: "Gateway back online",
                     text: d => `The gateway lost Wi-Fi for ${d.offline_s ?? "?"} s and is back online. Buffered readings are being uploaded.` },
  gateway_offline: { cooldown_s: 0,    subject: "Gateway offline",
                     text: d => `No data from the gateway for ${d.seconds ?? "?"} s. It may have lost power or Wi-Fi. The fan falls back to 30 % if it is still powered.` },
  run_done:        { cooldown_s: 0,    subject: "Laundry is dry",
                     text: d => `Run ${d.run_id} finished after ${d.minutes} min: the weight stopped falling. Final weight ${d.end_weight_g ?? "?"} g`
                                + `${d.dry_est_g != null ? ` (estimated dry weight ${d.dry_est_g} g)` : ""}. The fan is off.` },
  test:            { cooldown_s: 0,    subject: "Test notification",
                     text: () => "Test email from the Laundry Drying Station. Notifications are working." },
};
const lastAlert = new Map();                               // "device|type" → time of the last email

async function sendEmail(subject, text) {
  if (!BREVO_API_KEY || !ALERT_EMAIL_FROM || !ALERT_EMAIL_TO.length) return { ok: false, error: "email not configured" };
  try {
    const r = await fetch("https://api.brevo.com/v3/smtp/email", {
      method: "POST",
      headers: { "api-key": BREVO_API_KEY, "content-type": "application/json", accept: "application/json" },
      body: JSON.stringify({ sender: { email: ALERT_EMAIL_FROM, name: "Laundry Drying Station" },
                             to: ALERT_EMAIL_TO.map(email => ({ email })), subject, textContent: text }),
      signal: AbortSignal.timeout(10000),
    });
    return r.ok ? { ok: true, status: r.status } : { ok: false, status: r.status, error: (await r.text()).slice(0, 200) };
  } catch (e) {
    return { ok: false, error: e.message };
  }
}

// Send the alert for an event type (if it has one and isn't in its cooldown). Never throws.
async function notify(deviceId, type, detail = {}) {
  const a = ALERTS[type];
  if (!a) return null;
  const key = `${deviceId}|${type}`, now = Date.now();
  if (a.cooldown_s && now - (lastAlert.get(key) || 0) < a.cooldown_s * 1000) return null;
  lastAlert.set(key, now);
  const subject = `[Drying station] ${a.subject}`;
  const result = await sendEmail(subject, `${a.text(detail || {})}\n\nDevice: ${deviceId}\nTime: ${new Date().toLocaleString("en-GB", { timeZone: "Asia/Bangkok" })} (Bangkok)`);
  if (!result.ok) console.warn(`notify ${type} failed: ${result.error || result.status}`);
  try {   // log for the report (no addresses stored)
    await db?.collection("notifications").insertOne({ device_id: deviceId, type, subject, ok: result.ok,
      status: result.status ?? null, error: result.error ?? null, to_count: ALERT_EMAIL_TO.length, ts: new Date() });
  } catch (e) { /* logging is best effort */ }
  return result;
}

// Gateway offline watchdog: one email when a gateway goes quiet (flag kept in the DB, so a server restart
// doesn't send it again); cleared when data comes back (the gateway then sends wifi_restored or boot).
setInterval(async () => {
  if (!db) return;
  try {
    const now = Date.now();
    for (const dev of await db.collection("devices").find({}).toArray()) {
      const quietS = dev.last_seen ? (now - new Date(dev.last_seen).getTime()) / 1000 : Infinity;
      if (quietS > OFFLINE_ALERT_S && quietS < 24 * 3600 && !dev.offline_alerted) {
        await db.collection("devices").updateOne({ device_id: dev.device_id }, { $set: { offline_alerted: true } });
        await db.collection("events").insertOne({ device_id: dev.device_id, type: "gateway_offline",
          detail: { seconds: Math.round(quietS) }, ts: new Date() });
        notify(dev.device_id, "gateway_offline", { seconds: Math.round(quietS) });
      } else if (quietS <= OFFLINE_ALERT_S && dev.offline_alerted) {
        await db.collection("devices").updateOne({ device_id: dev.device_id }, { $set: { offline_alerted: false } });
      }
    }
  } catch (e) { console.warn("offline watchdog:", e.message); }
}, 60 * 1000);

// ---------------------------------------------------------------- dry weight without weighing the dry shirt
// Real use: the user just hangs a wet garment. The weight falls fast, then slower, and levels off at the
// dry weight:  weight(t) ≈ dry + A·e^(−k·t).  Fitting that curve to the run's per-minute weights gives
// the dry weight. "Dry" = the weight stopped falling (no dry weight needed for that at all).
const LEARN_MIN = Number(process.env.AI_LEARN_MIN || 15);  // AI run, no dry weight: fixed speed first
const LEARN_PWM = 75;             // a trained level, in the middle of the range
const FIT_EVERY_S = 60;          // refit at most once a minute per run
const FIT_SKIP_MIN = 3;          // first minutes: load cell settling, garment still swinging
const FIT_MIN_POINTS = 10;       // minutes of data before the first estimate
const FIT_MIN_PROGRESS = 0.35;   // trust the fit once ≥ 35 % of the estimated water is gone
const STABLE_WINDOW_MIN = 10;    // "dry" = weight fell less than STABLE_DROP_G over the last 10 min …
const STABLE_DROP_G = 1.0;       // (strict, so slow drying at low fan / high humidity isn't mistaken for dry)
const STABLE_MIN_RUN_MIN = 20;   // … and the run is at least 20 min old
const fitCache = new Map();      // run_id → time of the last fit

const median = v => { const a = [...v].sort((x, y) => x - y), h = a.length >> 1; return a.length % 2 ? a[h] : (a[h - 1] + a[h]) / 2; };

// One median weight per minute since the run started
async function minuteSeries(run) {
  const rows = await db.collection("readings").find({ run_id: run.run_id, weight_g: { $ne: null } },
    { projection: { _id: 0, ts: 1, weight_g: 1 } }).sort({ ts: 1 }).toArray();
  const t0 = new Date(run.start).getTime(), buckets = new Map();
  for (const r of rows) {
    const m = Math.floor((new Date(r.ts).getTime() - t0) / 60000);
    if (m < 0) continue;
    if (!buckets.has(m)) buckets.set(m, []);
    buckets.get(m).push(r.weight_g);
  }
  return [...buckets.entries()].sort((a, b) => a[0] - b[0]).map(([m, ws]) => ({ m, w: median(ws) }));
}

// Fit weight = dry + A·e^(−k·m): try k on a grid, solve dry and A by least squares, keep the best
function fitDryCurve(series) {
  const pts = series.filter(p => p.m >= FIT_SKIP_MIN);
  if (pts.length < FIT_MIN_POINTS) return null;
  const n = pts.length;
  let best = null;
  for (let i = 0; i <= 80; i++) {
    const k = 0.002 * Math.pow(250, i / 80);                 // 0.002 … 0.5 per minute
    let sx = 0, sy = 0, sxx = 0, sxy = 0;
    for (const p of pts) { const x = Math.exp(-k * p.m); sx += x; sy += p.w; sxx += x * x; sxy += x * p.w; }
    const den = n * sxx - sx * sx;
    if (Math.abs(den) < 1e-12) continue;
    const A = (n * sxy - sx * sy) / den, D = (sy - A * sx) / n;
    if (!(A > 0)) continue;
    let sse = 0;
    for (const p of pts) { const e = p.w - (D + A * Math.exp(-k * p.m)); sse += e * e; }
    if (!best || sse < best.sse) best = { i, k, A, D, sse };
  }
  if (!best) return null;
  // Trust the estimate only when the curve has really started to bend:
  //  - k not stuck at the lowest grid value (that means "still a straight line")
  //  - a plausible garment: wet weight 1.15–3 × dry weight
  //  - at least FIT_MIN_PROGRESS of the (estimated) water already gone, so it isn't a long extrapolation
  const first = pts[0].w, last = pts[n - 1].w;
  const progress = first > best.D ? (first - last) / (first - best.D) : 0;
  const ok = best.i > 0 && best.D > 0 && best.D <= last && best.D >= first / 3 && best.D <= first / 1.15
             && progress >= FIT_MIN_PROGRESS;
  return { ok, dry_g: +best.D.toFixed(1), k: +best.k.toFixed(4), rmse_g: +Math.sqrt(best.sse / n).toFixed(2),
           minutes: n, progress: +progress.toFixed(2) };
}

// Has the weight stopped falling?
function weightStable(series) {
  if (!series.length) return null;
  const last = series[series.length - 1].m;
  if (last < STABLE_MIN_RUN_MIN) return null;
  const avg = (a, b) => { const v = series.filter(p => p.m >= a && p.m <= b).map(p => p.w);
                          return v.length ? v.reduce((s, x) => s + x, 0) / v.length : null; };
  const before = avg(last - STABLE_WINDOW_MIN - 1, last - STABLE_WINDOW_MIN + 1), now = avg(last - 1, last);
  if (before == null || now == null) return null;
  return { drop_g: +(before - now).toFixed(1), over_min: STABLE_WINDOW_MIN, stable: before - now < STABLE_DROP_G };
}

// Refit (at most once a minute) and save the estimate on the run
async function updateDryEstimate(run, { force = false } = {}) {
  if (!force && Date.now() - (fitCache.get(run.run_id) || 0) < FIT_EVERY_S * 1000) return run;
  fitCache.set(run.run_id, Date.now());
  const series = await minuteSeries(run);
  const fit = fitDryCurve(series), st = weightStable(series);
  const set = { dry_fit: fit ? { ...fit, at: new Date() } : null, weight_stable: st };
  if (fit && fit.ok) set.dry_est_g = fit.dry_g;
  await db.collection("runs").updateOne({ run_id: run.run_id }, { $set: set });
  return { ...run, ...set };
}

// End a run (Stop run button, or an AI run that finished drying by itself)
async function finishRun(run, { notes, stopFan = true, reason = "manual", source = "manual" } = {}) {
  run = await updateDryEstimate(run, { force: true });       // final dry-weight estimate, for the report
  const set = { active: false, end: new Date(), end_weight_g: await latestWeight(run.device_id), end_reason: reason };
  if (typeof notes === "string" && notes.trim()) {
    set.notes = [run.notes, notes.trim()].filter(Boolean).join(" · ").slice(0, 300);
  }
  await db.collection("runs").updateOne({ run_id: run.run_id }, { $set: set });
  fitCache.delete(run.run_id);
  if (stopFan) await issueCommand({ device_id: run.device_id, action: "stop", source });
  return { ...run, ...set };
}

// Pick the fan level for an AI run.
// Goal: finish drying by the run's target time using the least fan energy.
// No target → least energy. Behind schedule → fastest level. Nearly dry → lowest level.
// No measured dry weight → first LEARN_MIN minutes at LEARN_PWM to learn the curve, then use the estimate.
function aiDecide(run, reading) {
  if (!MODEL || !reading || reading.weight_g == null) return null;
  const elapsedMin = (Date.now() - new Date(run.start).getTime()) / 60000;
  const remainingMin = run.target_minutes ? run.target_minutes - elapsedMin : null;
  const measured = run.dry_weight_g != null;
  const dry = measured ? run.dry_weight_g : run.dry_est_g ?? null;
  if (!measured && (elapsedMin < LEARN_MIN || dry == null)) {
    return { pwm: LEARN_PWM, phase: "learning", options: [], water_left_g: null, dry_g: null,
             remaining_min: remainingMin == null ? null : Math.round(remainingMin),
             reason: elapsedMin < LEARN_MIN
               ? `learning this garment: fixed ${LEARN_PWM} % for the first ${LEARN_MIN} min to measure its drying curve`
               : `still measuring the drying curve (fixed ${LEARN_PWM} %)` };
  }
  // The fan's air pushes the cloth up, so the scale reads low while it runs. A dry weight weighed
  // with the fan off needs that offset added back (an estimated dry weight already includes it).
  const lv = String(Math.round((reading.pwm_pct ?? 0) / 5) * 5);
  const wind = measured && reading.fan_on ? (MODEL.wind_offset_g?.[lv] ?? 0) : 0;
  const water = reading.weight_g + wind - dry;
  const fill = MODEL.feature_fill || {};
  const rh = reading.rh ?? fill.rh, temp = reading.temp_c ?? fill.temp_c;
  const rateAt = (pwm, w) => {                              // the model: drying rate in g/min
    const x = { pwm_pct: pwm, water_left_g: Math.max(0, w), rh, temp_c: temp };
    return Math.max(MODEL.min_rate_gpm ?? 0.05,
      MODEL.intercept + MODEL.features.reduce((sum, f, i) => sum + MODEL.coef[i] * (x[f] ?? fill[f] ?? 0), 0));
  };
  // Minutes to dry: step minute by minute, the rate falling as the water goes (same as
  // simulate_minutes() in ml/train_model.py, so the tested accuracy is what the server really uses)
  const endWater = dry * (MODEL.dry_threshold_pct ?? 2) / 100;
  const simulateMinutes = pwm => {
    let w = water, t = 0;
    while (w > endWater && t < 24 * 60) { w -= rateAt(pwm, w); t += 1; }
    return t;
  };
  const options = MODEL.candidates_pwm.map(pwm => {
    const rate = rateAt(pwm, water);                        // rate right now (shown on the dashboard)
    const minutes = simulateMinutes(pwm);
    const power = MODEL.power_w_by_pwm?.[String(pwm)] ?? pwm / 100;   // no INA219 data → PWM as a proxy
    return { pwm, rate: +rate.toFixed(3), minutes: Math.round(minutes), energy: +(power * minutes).toFixed(1) };
  });
  const base = { phase: "ai", dry_g: dry, dry_source: measured ? "measured" : "estimated",
                 water_left_g: +water.toFixed(1), remaining_min: remainingMin == null ? null : Math.round(remainingMin), options };
  if (water <= dry * (MODEL.dry_threshold_pct ?? 2) / 100) {
    return { ...base, pwm: Math.min(...MODEL.candidates_pwm), reason: "nearly dry" };
  }
  const inTime = remainingMin == null ? options : options.filter(o => o.minutes <= remainingMin);
  if (inTime.length) {
    const best = inTime.reduce((a, b) => (b.energy < a.energy ? b : a));
    return { ...base, pwm: best.pwm, predicted_min: best.minutes,
             reason: remainingMin == null ? "least energy" : "least energy that finishes in time" };
  }
  const fastest = options.reduce((a, b) => (b.minutes < a.minutes ? b : a));
  return { ...base, pwm: fastest.pwm, predicted_min: fastest.minutes, reason: "behind target: fastest level" };
}                             // fixed-speed runs: renew the command before it expires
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
    await db.collection("runs").createIndex({ run_id: 1 }, { unique: true, name: "run_id" });
    await db.collection("runs").createIndex({ device_id: 1, start: -1 }, { name: "latest" });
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

// Create + store a new command (used by POST /api/commands and by fixed-speed runs)
async function issueCommand({ device_id, action, pwm_pct = null, source = "manual", auto_renew = false, run_id = null, ai = null }) {
  const issued_at = new Date();
  const cmd = {
    device_id, command_id: await nextCommandId(), action, pwm_pct: action === "stop" ? null : pwm_pct,
    source, issued_at, expires_at: new Date(issued_at.getTime() + COMMAND_TTL_SECONDS * 1000), run_id,
  };
  // Latest command per device (what the gateway gets) + full history (for the report)
  await db.collection("commands").replaceOne({ device_id }, cmd, { upsert: true });
  await db.collection("command_log").insertOne({ ...cmd, auto_renew, ...(ai ? { ai } : {}) });
  return cmd;
}

// ---------------------------------------------------------------- drying runs
const activeRun = deviceId => db.collection("runs").findOne({ device_id: deviceId, active: true }, { projection: { _id: 0 } });

// Median of the last 15 readings (~30 s): one glitched HX711 sample can't become the start/end weight
// ---- scale zero (tare from the dashboard) ----
// grams subtracted after WEIGHT_SCALE; set by POST /api/scale/zero, kept in devices.weight_zero_g
const zeroCache = new Map();
async function weightZero(deviceId) {
  if (!zeroCache.has(deviceId)) {
    const d = await db.collection("devices").findOne({ device_id: deviceId }, { projection: { _id: 0, weight_zero_g: 1 } });
    zeroCache.set(deviceId, num(d?.weight_zero_g) ?? 0);
  }
  return zeroCache.get(deviceId);
}

async function latestWeight(deviceId) {
  const rows = await db.collection("readings").find({ device_id: deviceId, weight_g: { $ne: null } },
    { projection: { _id: 0, weight_g: 1 } }).sort({ received_at: -1, node_ms: -1 }).limit(15).toArray();
  if (!rows.length) return null;
  const v = rows.map(r => r.weight_g).sort((a, b) => a - b), h = v.length >> 1;
  return +(v.length % 2 ? v[h] : (v[h - 1] + v[h]) / 2).toFixed(1);
}

// run-2026-11-24-a, -b, -c … (Bangkok date)
async function nextRunId() {
  const day = new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Bangkok" });
  const n = await db.collection("runs").countDocuments({ run_id: { $regex: `^run-${day}-` } });
  let suffix = "", k = n;
  do { suffix = String.fromCharCode(97 + (k % 26)) + suffix; k = Math.floor(k / 26) - 1; } while (k >= 0);
  return `run-${day}-${suffix}`;
}

// Fixed-speed run: keep the fan at the run's speed by renewing the command before it expires.
// A manual command still wins for its 30 s; after that the run's speed comes back.
async function keepRunSpeed(deviceId, { force = false } = {}) {
  let run = await activeRun(deviceId);
  if (!run) return;
  run = await updateDryEstimate(run);                     // every run: dry-weight estimate + "stopped falling?"
  if (run.mode === "ai" && run.weight_stable?.stable) {   // AI run: dry → stop the fan and end the run
    const done = await finishRun(run, { reason: "auto: weight stable", source: "ai",
                                        notes: "auto-finished: weight stopped falling" });
    const detail = { run_id: done.run_id, minutes: Math.round((done.end - new Date(done.start)) / 60000),
                     end_weight_g: done.end_weight_g, dry_est_g: done.dry_est_g ?? null };
    await db.collection("events").insertOne({ device_id: deviceId, type: "run_done", ts: new Date(), detail });
    notify(deviceId, "run_done", detail);
    return;
  }
  const cmd = await db.collection("commands").findOne({ device_id: deviceId });
  const leftS = cmd ? (cmd.expires_at.getTime() - Date.now()) / 1000 : -1;
  const isRunCmd = cmd && cmd.run_id === run.run_id;
  const needRenew = force || !cmd || !cmd.command_id || leftS < (isRunCmd ? RENEW_WHEN_LEFT_S : 0);

  if (run.pwm_pct != null) {                              // fixed-speed run
    if (!needRenew) return;
    return issueCommand({ device_id: deviceId, action: "start", pwm_pct: run.pwm_pct,
                          source: "manual", auto_renew: true, run_id: run.run_id });
  }

  if (run.mode !== "ai" || !MODEL) return;                // manual runs: nothing automatic
  if (!needRenew && !isRunCmd) return;                    // a manual command is active: it wins for 30 s
  const reading = await db.collection("readings").find({ device_id: deviceId, weight_g: { $ne: null } })
    .sort({ received_at: -1, node_ms: -1 }).limit(1).next();
  const d = aiDecide(run, reading);
  if (!d) return;
  const lastChange = run.ai_last_change ? new Date(run.ai_last_change).getTime() : 0;
  const changes = !isRunCmd || cmd.pwm_pct !== d.pwm;
  const mayChange = !isRunCmd || Date.now() - lastChange >= AI_MIN_CHANGE_S * 1000;
  if (!(needRenew || (changes && mayChange))) return;
  const pwm = changes && !mayChange ? cmd.pwm_pct : d.pwm;   // too soon to change: renew the current level
  const changed = !isRunCmd || cmd.pwm_pct !== pwm;
  await db.collection("runs").updateOne({ run_id: run.run_id },
    { $set: { ai_last: { ...d, at: new Date() }, ...(changed ? { ai_last_change: new Date() } : {}) } });
  return issueCommand({ device_id: deviceId, action: "start", pwm_pct: pwm, source: "ai",
                        auto_renew: !changed, run_id: run.run_id, ai: d });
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
  const run = await activeRun(device_id);                 // readings during a run get its run_id
  const zero = await weightZero(device_id);                // dashboard tare
  const docs = [];
  let rejected = 0;
  for (const r of readings) {
    if (!r || !Number.isInteger(r.seq) || !Number.isInteger(r.node_ms)) { rejected++; continue; }
    docs.push({
      device_id, run_id: run ? run.run_id : (r.run_id ?? run_id ?? null),
      node_id: Number.isInteger(r.node_id) ? r.node_id : 1,
      seq: r.seq, node_ms: r.node_ms,
      ts: num(r.gw_epoch_ms) ? new Date(r.gw_epoch_ms) : now,
      received_at: now,
      weight_g: num(r.weight_g) == null ? null : +(num(r.weight_g) * WEIGHT_SCALE - zero).toFixed(1),
      weight_raw_g: num(r.weight_g), weight_zero_g: zero, temp_c: num(r.temp_c), rh: num(r.rh),
      lux: num(r.lux), fan_v: num(r.fan_v), fan_ma: num(r.fan_ma), fan_rpm: num(r.fan_rpm),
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
  if (run) await keepRunSpeed(device_id);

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
  notify(device_id, type, detail);                        // email for leak / stop / fault / restart … (after replying)
});

// POST /api/scale/zero   (x-dashboard-key)  { device_id, reset?:true }
// Tare from the dashboard: the current median weight becomes 0 g (no USB / Serial needed on Board A).
// Refused during a run, because it would shift that run's weights. reset:true removes the zero.
app.post("/api/scale/zero", needCommander, needDb, async (req, res) => {
  const device_id = typeof req.body?.device_id === "string" ? req.body.device_id : "gw-01";
  if (await activeRun(device_id)) {
    return res.status(409).json({ ok: false, error: "Stop the run first: zeroing during a run would shift its weights." });
  }
  let zero = 0;
  if (!req.body?.reset) {
    const since = new Date(Date.now() - 60000);
    const rows = await db.collection("readings").find(
      { device_id, weight_raw_g: { $ne: null }, received_at: { $gte: since } },
      { projection: { _id: 0, weight_raw_g: 1 } }).sort({ received_at: -1, node_ms: -1 }).limit(15).toArray();
    if (rows.length < 5) {
      return res.status(409).json({ ok: false, error: "Not enough fresh weight readings: the gateway must be online for ~30 s." });
    }
    const v = rows.map(r => r.weight_raw_g * WEIGHT_SCALE).sort((a, b) => a - b), h = v.length >> 1;
    zero = +(v.length % 2 ? v[h] : (v[h - 1] + v[h]) / 2).toFixed(1);   // median: one spike can't set the zero
  }
  await db.collection("devices").updateOne({ device_id },
    { $set: { device_id, weight_zero_g: zero, weight_zero_at: new Date() } }, { upsert: true });
  zeroCache.set(device_id, zero);
  console.log(`Scale zero for ${device_id}: ${zero} g`);
  res.json({ ok: true, weight_zero_g: zero });
});

// POST /api/notify/test   (x-dashboard-key) → sends a test email, for checking the setup (and for the video)
app.post("/api/notify/test", needCommander, async (req, res) => {
  const result = await notify(req.body?.device_id || "gw-01", "test");
  res.status(result?.ok ? 200 : 502).json({ ok: !!result?.ok, ...(result || {}) });
});

// GET /api/notifications?limit=20 → what was emailed (for the dashboard / report)
app.get("/api/notifications", needDb, async (req, res) => {
  const limit = Math.min(Number(req.query.limit) || 20, 200);
  res.json(await db.collection("notifications").find({}, { projection: { _id: 0 } }).sort({ ts: -1 }).limit(limit).toArray());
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

  const cmd = await issueCommand({ device_id, action, pwm_pct, source });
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
// { latest, requested, confirmed, gateway:{ online, last_seen, seconds_ago, fan_on, pwm_pct, fan_rpm } }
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
      fan_rpm: latest?.fan_rpm ?? null,                                   // measured by the tach wire, if connected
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
  if (!req.query.all) filter.auto_renew = { $ne: true };   // hide fixed-speed renewals by default
  const rows = await db.collection("command_log")
    .find(filter, { projection: { _id: 0 } }).sort({ issued_at: -1 }).limit(limit).toArray();
  res.json(rows);
});

// ---------------------------------------------------------------- drying run routes
// POST /api/runs/start   (x-dashboard-key or x-device-token)
// { "device_id":"gw-01", "garment":"cotton T-shirt", "dry_weight_g":180, "mode":"fixed-75", "notes":"" }
app.post("/api/runs/start", needCommander, needDb, async (req, res) => {
  const { device_id = "gw-01", garment = "", dry_weight_g, mode, notes = "", target_minutes = null } = req.body || {};
  if (!(mode in RUN_MODES)) {
    return res.status(400).json({ ok: false, error: `mode must be one of ${Object.keys(RUN_MODES).join(", ")}` });
  }
  // Fixed-speed (training) runs need the measured dry weight; AI and manual runs can estimate it
  const dryOptional = mode === "ai" || mode === "manual";
  if ((dry_weight_g != null || !dryOptional) && (typeof dry_weight_g !== "number" || !(dry_weight_g > 0))) {
    return res.status(400).json({ ok: false, error: dryOptional
      ? "dry_weight_g must be a positive number, or leave it out to estimate it"
      : "dry_weight_g must be a positive number (weigh the shirt dry first — training runs need it)" });
  }
  if (mode === "ai" && !MODEL) {
    return res.status(400).json({ ok: false, error: "AI model not loaded — add cloud/model.json and redeploy" });
  }
  if (target_minutes != null && !(typeof target_minutes === "number" && target_minutes > 0)) {
    return res.status(400).json({ ok: false, error: "target_minutes must be a positive number" });
  }
  const current = await activeRun(device_id);
  if (current) return res.status(409).json({ ok: false, error: `run ${current.run_id} is still active — stop it first` });

  const run = {
    run_id: await nextRunId(), device_id, active: true,
    garment: String(garment).slice(0, 80), dry_weight_g: dry_weight_g ?? null, dry_est_g: null, mode, pwm_pct: RUN_MODES[mode],
    notes: String(notes).slice(0, 300),
    start: new Date(), start_weight_g: await latestWeight(device_id),
    end: null, end_weight_g: null,
    target_minutes: mode === "ai" ? target_minutes : null,
    ...(mode === "ai" ? { model_created: MODEL.created, model_runs: MODEL.trained_runs } : {}),
  };
  await db.collection("runs").insertOne({ ...run });
  if (run.pwm_pct != null) {                                // fixed speed: the fan starts at once
    await issueCommand({ device_id, action: "start", pwm_pct: run.pwm_pct, source: "manual", run_id: run.run_id });
  } else if (mode === "ai") {
    await keepRunSpeed(device_id, { force: true });         // AI picks the first level now
  }
  res.json({ ok: true, run });
});

// POST /api/runs/stop   { "device_id":"gw-01", "stop_fan":true, "notes":"looked dry" }
app.post("/api/runs/stop", needCommander, needDb, async (req, res) => {
  const { device_id = "gw-01", stop_fan = true, notes } = req.body || {};
  const run = await activeRun(device_id);
  if (!run) return res.status(404).json({ ok: false, error: "no active run" });
  res.json({ ok: true, run: await finishRun(run, { notes, stopFan: stop_fan, reason: "manual" }) });
});

// GET /api/runs?device_id=gw-01&limit=20   → newest first, with reading counts
app.get("/api/runs", needDb, async (req, res) => {
  const limit = Math.min(Number(req.query.limit) || 20, 200);
  const filter = req.query.device_id ? { device_id: req.query.device_id } : {};
  const runs = await db.collection("runs").find(filter, { projection: { _id: 0 } })
    .sort({ start: -1 }).limit(limit).toArray();
  for (const r of runs) r.readings = await db.collection("readings").countDocuments({ run_id: r.run_id });
  res.json(runs);
});

// GET /api/model → is the AI model loaded, what it was trained on, how it tested
app.get("/api/model", (req, res) => {
  if (!MODEL) return res.json({ loaded: false });
  const { created, trained_runs, candidates_pwm, power_w_by_pwm, features, test, policy } = MODEL;
  res.json({ loaded: true, created, trained_runs, candidates_pwm, power_w_by_pwm, features, policy, test });
});

// GET /api/runs/active?device_id=gw-01
app.get("/api/runs/active", needDb, async (req, res) => {
  res.json(await activeRun(req.query.device_id || "gw-01"));
});

// GET /api/runs/<run_id>/readings.csv   → one run's readings, ready for AI training
app.get("/api/runs/:run_id/readings.csv", needDb, async (req, res) => {
  const cols = ["ts", "seq", "weight_g", "temp_c", "rh", "lux", "fan_v", "fan_ma", "fan_rpm", "fan_on", "pwm_pct", "leak", "flags"];
  const rows = await db.collection("readings").find({ run_id: req.params.run_id }, { projection: { _id: 0 } })
    .sort({ ts: 1, node_ms: 1 }).toArray();
  const cell = v => (v == null ? "" : v instanceof Date ? v.toISOString() : String(v).replace(/[",\n]/g, " "));
  const csv = [cols.join(",")].concat(rows.map(r => cols.map(c => cell(r[c])).join(","))).join("\n");
  res.set("Content-Type", "text/csv");
  res.set("Content-Disposition", `attachment; filename="${req.params.run_id.replace(/[^\w-]/g, "")}.csv"`);
  res.send(csv);
});

// ---------------------------------------------------------------- start
app.listen(PORT, () => console.log(`API running on port ${PORT}`));
connectDb();