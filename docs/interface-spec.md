# Interface Spec — Laundry Drying Station

**Status:** DRAFT v0.1 for team agreement (17 Nov 2026)
**Owners:** Chayapol (spec), Paweenawatch (node), Pawat (cloud + dashboard)
**Rule:** once approved, change this file by pull request only, and tell the group. Code follows this file, not the other way round.

```
Sensor node (Board A) --UART--> Gateway (Board B) --HTTPS--> Cloud API (Render) --> MongoDB Atlas
                                       ^                           |
                                       +------ fan command --------+        Dashboard (reads API)
```

Items marked **[DECIDE]** must be agreed in the spec call.

---

## 1. UART link: node → gateway

### 1.1 Physical

| Setting | Value |
|---|---|
| Port | `Serial2` on both boards |
| Pins | Node TX **GPIO17** → Gateway RX **GPIO16** · Node RX **GPIO16** ← Gateway TX **GPIO17** |
| Ground | Node GND ↔ Gateway GND (**required**) · do **not** join the two 3V3 rails |
| Format | 115200 baud, 8N1 |

### 1.2 Frames (ASCII, one per line)

`$<body>*CS\n` — CS = XOR of every character between `$` and `*`, two hex digits.
A frame with a bad format or checksum is dropped; the node resends.

| Frame | Direction | Body |
|---|---|---|
| HELLO | node → gateway | `H,A,<boot>` |
| DATA | node → gateway | `D,A,<boot>,<seq>,<uptime_ms>,<temp_C>,<rh_%>,<weight_g>,<flags>` |
| ACK for HELLO | gateway → node | `K,A,H` |
| ACK for DATA | gateway → node | `K,A,<seq>` |

- `boot` = random 16-bit id (4 hex digits) chosen at each start-up, so a restart is not mistaken for lost frames.
- `seq` starts at 1 and goes up by 1 for each new DATA frame.
- temp and RH have 2 decimals, weight 1 decimal.

### 1.3 Status flags

| Bit | Meaning when 1 |
|---|---|
| 0 | SHT31 reading valid |
| 1 | HX711 reading valid |

If a bit is 0, that value is sent as `NA` and the gateway sends `null` to the cloud. A failed reading is never sent as 0.

### 1.4 Timing, retry, duplicates

| Rule | Value |
|---|---|
| Start-up | HELLO every 1 s until the gateway answers, then DATA starts |
| Node sends | 1 DATA frame every 2 s |
| ACK timeout | 300 ms |
| Tries | up to 3 sends of the same frame (same `seq`) |
| After 3 tries | counted as lost (`p` shows it); the node moves on to the next `seq` |
| Gateway on a repeated `seq` | ACK again but store once |

## 2. Gateway → cloud (HTTPS)

| Setting | Value |
|---|---|
| Base URL | `API_BASE_URL` in `gateway/secrets.h` (no trailing `/`) |
| Security | HTTPS with server certificate check (`ROOT_CA_CERT`) — E5 |
| Auth | header `x-device-token: <DEVICE_TOKEN>` on every device request |
| Device ID | `gw-01` |
| Send | a batch every 5 s **[DECIDE]**; max 500 readings per request |
| HTTP timeout | 60 s (Render free plan can take ~50 s to wake) |
| Offline | buffer readings, resend oldest first on reconnect; overflow policy: drop **oldest** **[DECIDE]** |

### 2.1 `POST /api/readings`

Request:

```json
{
  "device_id": "gw-01",
  "run_id": "run-2026-11-21-a",
  "readings": [
    {
      "node_id": 1, "seq": 42, "node_ms": 123456,
      "gw_epoch_ms": 1795400000000,
      "weight_g": 512.3, "temp_c": 28.41, "rh": 61.2,
      "lux": 350, "fan_v": 12.0, "fan_ma": 180,
      "fan_level": "low", "leak": false, "flags": 7
    }
  ]
}
```

| Field | Required | Notes |
|---|---|---|
| `seq`, `node_ms` | yes (integers) | copied from the UART frame; readings without them are counted as `rejected` |
| `node_id` | no | default 1 |
| `gw_epoch_ms` | no | gateway's NTP time when the frame arrived; server time is used if missing |
| `weight_g`, `temp_c`, `rh` | no | converted from UART units (÷10, ÷100, ÷100); `null` if the flag bit is 0 |
| `lux`, `fan_v`, `fan_ma`, `leak` | no | gateway's own sensors |
| `fan_level` | no | one of `off`, `low`, `medium`, `high` — what the fan is actually doing |
| `run_id` | no | per reading or once for the batch |

Reply (HTTP 200):

```json
{ "ok": true, "inserted": 1, "duplicates": 0, "rejected": 0,
  "command": { "fan_level": "medium", "source": "ai",
               "issued_at": "...", "expires_at": "...", "expired": false } }
```

- Duplicate = same `device_id` + `node_id` + `seq` + `node_ms` already stored → not saved again, counted in `duplicates`.
- Errors: `400` bad body · `401` wrong token · `413` batch too big · `503` database not connected.

### 2.2 Fan command rules

| Situation | Gateway does |
|---|---|
| `command` present and `expired: false` | run that `fan_level` |
| `command` is `null` or `expired: true`, or no reply | run the **fallback speed: `low`** **[DECIDE]** |
| Leak, sensor fault or stop button | fan **off** — always wins over any command |

Commands expire after `COMMAND_TTL_SECONDS` (30 s **[DECIDE]**).

| `fan_level` | PWM duty **[DECIDE]** |
|---|---|
| `off` | 0 % (power switched off) |
| `low` | 30 % |
| `medium` | 60 % |
| `high` | 100 % |

### 2.3 `POST /api/events`

```json
{ "device_id": "gw-01", "type": "leak", "detail": { "note": "water sensor wet" } }
```

Event types: `boot`, `leak`, `sensor_fault`, `stop_pressed`, `stop_released`, `wifi_lost`, `wifi_restored`, `buffer_overflow`, `ota_start`, `ota_done`.

### 2.4 `POST /api/commands` (testing now, AI later)

```json
{ "device_id": "gw-01", "fan_level": "medium", "source": "manual" }
```

Needs the device token. The AI will write here with `"source": "ai"`.

---

## 3. Dashboard (read-only)

| Route | Returns |
|---|---|
| `GET /api/readings?run_id=…&limit=300` | readings, oldest → newest (max 5000) |
| `GET /api/status?device_id=gw-01` | latest reading + current command |
| `GET /health`, `GET /health/db` | server / database check |

---

## 4. Database (MongoDB Atlas, database `laundry`)

| Collection | One document per | Key fields |
|---|---|---|
| `readings` | sensor reading | device_id, run_id, node_id, seq, node_ms, ts, received_at, weight_g, temp_c, rh, lux, fan_v, fan_ma, fan_level, leak, flags |
| `commands` | device (latest only) | device_id, fan_level, source, issued_at, expires_at |
| `events` | event | device_id, type, detail, ts |
| `runs` | drying run | run_id, garment, dry_weight_g, mode (fixed-low / fixed-medium / fixed-high / ai), start, end, notes |

`run_id` format: `run-YYYY-MM-DD-x` (e.g. `run-2026-11-21-a`). Test data uses `cloud-test` or `sim-…`.

---

## 5. To decide in the spec call

1. Node send rate (1 s?) and gateway batch interval (5 s?)
2. Fallback fan level when the command is old (`low`?)
3. `COMMAND_TTL_SECONDS` (30?)
4. PWM duty per fan level
5. Offline buffer size and overflow policy (drop oldest?)
6. Who starts a drying run and sets `run_id`: dashboard button, gateway button, or by hand?
7. Pins: confirm GPIO16/17 for UART are free on both boards

## 6. Approval

| Member | Approved |
|---|---|
| Chayapol | ☐ |
| Paweenawatch | ☐ |
| Pawat | ☐ |
