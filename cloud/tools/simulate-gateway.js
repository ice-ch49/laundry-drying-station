// Fake gateway: sends readings to the API like Board B would — no hardware needed.
// Reads DEVICE_TOKEN from cloud/.env. Needs Node 18+ (built-in fetch).
//
// Run from the cloud/ folder:
//   node tools/simulate-gateway.js                      -> 20 readings, one every 2 s, to Render
//   node tools/simulate-gateway.js --count 60 --interval 1000 --batch 5
//   node tools/simulate-gateway.js --dup                -> also re-sends packets to test duplicate dropping
//   node tools/simulate-gateway.js --command medium     -> set a fan command, then exit
//   node tools/simulate-gateway.js --url http://localhost:3000   -> test your local server
require("dotenv").config();

const args = process.argv.slice(2);
const opt = (name, def) => {
  const i = args.indexOf(`--${name}`);
  if (i === -1) return def;
  const v = args[i + 1];
  return v === undefined || v.startsWith("--") ? true : v;
};

const API = (opt("url", process.env.SIM_API_URL || "https://laundry-api-g0l4.onrender.com")).replace(/\/$/, "");
const TOKEN = process.env.DEVICE_TOKEN;
const DEVICE_ID = opt("device", "gw-01");
const RUN_ID = opt("run", `sim-${new Date().toISOString().slice(0, 10)}`);
const COUNT = Number(opt("count", 20));        // number of POSTs
const INTERVAL = Number(opt("interval", 2000)); // ms between POSTs
const BATCH = Number(opt("batch", 1));          // readings per POST
const DUP = opt("dup", false) === true;
const COMMAND = opt("command", null);

if (!TOKEN) { console.error("DEVICE_TOKEN missing — run this from cloud/ so it can read cloud/.env"); process.exit(1); }

const sleep = ms => new Promise(r => setTimeout(r, ms));

async function post(path, body) {
  const t0 = Date.now();
  const res = await fetch(API + path, {
    method: "POST",
    headers: { "content-type": "application/json", "x-device-token": TOKEN },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(70000),        // Render free plan can take ~50 s to wake
  });
  const text = await res.text();
  let json; try { json = JSON.parse(text); } catch { json = { raw: text }; }
  return { status: res.status, ms: Date.now() - t0, json };
}

// Fake drying shirt: weight falls slowly, humidity follows
let seq = 0;
let weight = 650;
const bootMs = Date.now();
function fakeReading() {
  seq = (seq + 1) % 65536;
  weight = Math.max(420, weight - (0.3 + Math.random() * 0.4));
  return {
    node_id: 1, seq, node_ms: Date.now() - bootMs, gw_epoch_ms: Date.now(),
    weight_g: Math.round(weight * 10) / 10,
    temp_c: Math.round((28 + Math.random() * 0.4) * 100) / 100,
    rh: Math.round((55 + (weight - 420) / 25 + Math.random()) * 100) / 100,
    lux: 300 + Math.round(Math.random() * 50),
    fan_v: 12.0, fan_ma: 180 + Math.round(Math.random() * 10),
    fan_level: "low", leak: false, flags: 7,
  };
}

async function main() {
  console.log(`API ${API} · device ${DEVICE_ID} · run ${RUN_ID}`);

  if (COMMAND) {
    const r = await post("/api/commands", { device_id: DEVICE_ID, fan_level: COMMAND, source: "manual" });
    console.log(`set command -> HTTP ${r.status}`, r.json);
    return;
  }

  let totals = { inserted: 0, duplicates: 0, rejected: 0, failed: 0 };
  let lastBody = null;

  for (let i = 1; i <= COUNT; i++) {
    const body = { device_id: DEVICE_ID, run_id: RUN_ID, readings: Array.from({ length: BATCH }, fakeReading) };
    try {
      const r = await post("/api/readings", body);
      if (r.status === 200) {
        totals.inserted += r.json.inserted; totals.duplicates += r.json.duplicates; totals.rejected += r.json.rejected;
        const c = r.json.command;
        const cmd = !c ? "none -> fallback" : `${c.fan_level}${c.expired ? " (expired -> fallback)" : ""}`;
        console.log(`[${i}/${COUNT}] HTTP 200 ${r.ms} ms  inserted=${r.json.inserted} dup=${r.json.duplicates}  weight=${body.readings.at(-1).weight_g} g  command=${cmd}`);
      } else {
        totals.failed++;
        console.log(`[${i}/${COUNT}] HTTP ${r.status} ${r.ms} ms`, r.json);
        if (r.status === 401) { console.log("-> DEVICE_TOKEN in cloud/.env differs from Render"); return; }
      }

      if (DUP && lastBody && i % 5 === 0) {
        const d = await post("/api/readings", lastBody);
        console.log(`   [dup test] re-sent previous packet -> inserted=${d.json.inserted} duplicates=${d.json.duplicates} (expect 0 / ${lastBody.readings.length})`);
        totals.duplicates += d.json.duplicates || 0;
      }
      lastBody = body;
    } catch (err) {
      totals.failed++;
      console.log(`[${i}/${COUNT}] request failed: ${err.message}`);
    }
    if (i < COUNT) await sleep(INTERVAL);
  }

  console.log("\nTotals:", totals);
  console.log(`Check: ${API}/api/readings?run_id=${RUN_ID}&limit=5  or Atlas -> Data Explorer -> laundry -> readings`);
}

main();