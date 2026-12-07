// Step 13 - GATEWAY B (gw-01): Step 12 local control + Wi-Fi + HTTPS cloud
// Board A: keep the Step 11 A_send sketch unchanged.
// Files in this sketch folder:
//   gateway.ino   (this file)
//   secrets.h     (copy secrets.example.h -> secrets.h and fill it in; never commit it)
// No extra library needed: WiFi, WiFiClientSecure and HTTPClient come with the ESP32 core.
// Pins (Board B):
//   I2C  SDA=21 SCL=22 : BH1750 + INA219
//   UART RX=16 TX=17   : Node A (crossed), GND shared
//   Relay IN=26 (jumper H), Fan PWM=25 (via 2N3904, inverted)
//   Stop button=27 (to GND), Water sensor S=34
// Serial Monitor 115200, New Line. Type ? for commands.

#include <Arduino.h>
#include <Wire.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <time.h>
#include <sys/time.h>
#include <stdarg.h>
#include "esp_timer.h"
#include "esp_task_wdt.h"
#include "secrets.h"      // WIFI_SSID, WIFI_PASSWORD, API_BASE_URL, DEVICE_TOKEN, ROOT_CA_CERT
#ifndef ESP_ARDUINO_VERSION_MAJOR
#define ESP_ARDUINO_VERSION_MAJOR 2
#endif

// ======================= pins =======================
const int SDA_PIN = 21, SCL_PIN = 22;
const int UART_RX = 16, UART_TX = 17;
const int RELAY_PIN = 26, FAN_PWM_PIN = 25, STOP_PIN = 27, WATER_PIN = 34;
const int TACH_PIN = 33;                        // fan pin 3 (tach), 10k pull-up to 3V3
volatile uint32_t tachPulses = 0;               // counted by tachISR, read by the sensor task

// ======================= local control settings (as Step 12) =======================
const bool     RELAY_ACTIVE_HIGH = true;        // jumper on H
const uint32_t PWM_FREQ = 25000;
const uint8_t  PWM_BITS = 10;
const uint32_t PWM_MAX  = (1u << PWM_BITS) - 1;
#if ESP_ARDUINO_VERSION_MAJOR < 3
const int PWM_CH = 0;
#endif
const float    SHUNT_OHMS = 0.1f;
const float    MAX_CURRENT_mA = 700.0f;         // ~2x fan rated 0.33 A
const uint32_t SETTLE_MS = 1500;                // ignore fan inrush / speed-change surge
const uint32_t SAMPLE_MS = 500;                 // local sensor sampling
const uint32_t NODE_TIMEOUT_MS = 6000;          // Node A silent -> timeout
const uint32_t BOOT_GRACE_MS = 10000;           // wait for Node A after boot
const int      INVALID_LIMIT = 3;               // invalid readings in a row -> fault
const uint32_t STOP_CONFIRM_MS = 5;             // button must stay LOW (noise filter)
const uint32_t STOP_REARM_MS = 300;
const float    STOP_TARGET_MS = 200.0f;
const uint32_t STATUS_PRINT_MS = 2000;
const int      DEFAULT_MANUAL_PCT = 60;
const int      MIN_DRY_WET_DIFF_MV = 200;
const bool     REQUIRE_INA = false;             // INA219 unreliable when fan switches -> log it, don't fault on it
const bool     TACH_ENABLED = false;            // off: the tach line picks up fan noise -> interrupt storm / watchdog resets

// ======================= cloud settings (from the API spec) =======================
const char*    DEVICE_ID = "gw-01";
const int      NODE_ID = 1;
const uint32_t READINGS_POST_MS = 2000;         // batch every 2 s (Node A also sends every 2 s)
const uint16_t HTTP_TIMEOUT_MS = 60000;         // Render free plan can take ~50 s to wake
const int32_t  HTTP_CONNECT_TIMEOUT_MS = 20000;
const uint32_t WIFI_RETRY_MS = 10000;
const uint32_t CLOUD_LOST_MS = 90000;           // no reply this long -> fallback (longer than one 60 s timeout)
const int      FALLBACK_PCT = 30;               // fallback speed from the API spec
const int      READING_BUF = 300;               // ~10 min of Node A packets (every 2 s)
const uint32_t RETRY_BACKOFF_MS = 2000;         // wait after a failed request
const int      MAX_BATCH = 40;                  // readings per request (spec max is 500)

HardwareSerial& Link = Serial2;

// ======================= types =======================
enum CmdType   { CMD_STOP, CMD_START, CMD_RESET, CMD_MANUAL_SPEED, CMD_AUTO_MODE, CMD_AUTO_SET };
enum CmdSource { SRC_BUTTON, SRC_CONSOLE, SRC_REMOTE };
struct Command {
  CmdType type; CmdSource src; int pct; uint32_t ttlMs; int64_t t0us;
  char id[24];        // cloud command_id ("" = local command)
  char origin[8];     // cloud source: manual / ai / test
  bool expired;       // arrived already expired
};

enum State { ST_OFF, ST_RUNNING, ST_FAULT };
enum Mode  { MODE_MANUAL, MODE_AUTO };
enum Fault { F_NONE, F_WATER, F_WATER_NOT_CAL, F_OVERCURRENT, F_NODE_TIMEOUT, F_SENSOR_INVALID, F_COUNT };

const char* stateName[] = { "OFF", "RUNNING", "FAULT" };
const char* modeName[]  = { "MANUAL", "AUTO" };
const char* srcName[]   = { "button", "console", "cloud" };
const char* faultName[] = { "none", "WATER LEAK", "WATER SENSOR NOT CALIBRATED",
                            "OVER-CURRENT", "NODE A TIMEOUT", "SENSOR INVALID" };
const char* cmdName[]   = { "stop", "start", "reset", "set_pwm", "auto", "auto_set" };

struct SensorSnapshot {
  uint32_t takenMs;
  bool nodeOnline; uint32_t nodeAgeMs; long nodeSeq;
  bool shtValid; float tempC, rh;
  bool weightValid; float weightG;
  bool luxValid; float lux;
  bool inaValid; float busV, currentmA;
  bool rpmValid; float rpm;
  bool waterCal; bool waterWet; int waterMv;
};

struct StatusMsg {
  SensorSnapshot s;
  State state; Fault fault; uint8_t activeMask; Mode mode;
  int fanPct; bool relay; int manualPct; int autoPct; long autoLeftS;
};

// one reading = one Node A packet + Gateway values at that moment
struct Reading {
  char run[12]; long seq; uint32_t nodeMs; uint32_t gwMs;
  bool shtOk, wOk, luxOk, inaOk, fanOn, leak, rpmOk;
  float t, rh, w, lux, v, mA, rpm; uint8_t pwm; uint8_t flags;
};

struct CmdResult { char id[24]; char status[10]; char reason[16]; bool fanOn; int pwmActual; };
struct EventMsg  { char type[16]; char detail[160]; bool urgent; };

// ======================= RTOS objects =======================
QueueHandle_t cmdQueue, sensorMbox, statusMbox, readingQueue, resultQueue, eventQueue;
SemaphoreHandle_t printMutex;
volatile uint32_t hbSensor = 0, hbControl = 0, hbComm = 0;

// shared settings / link state
volatile bool     netUp = true;               // console "net down" turns Wi-Fi off
volatile uint32_t simNetDelayMs = 0;          // console "delay" (test 7)
volatile bool     cloudVerbose = false;
volatile int      waterDry = -1, waterWet = -1;
volatile uint32_t stopNoise = 0;
volatile float    lastStopLatencyMs = -1;
volatile bool     wifiUp = false, timeSynced = false;
volatile uint32_t lastCloudOkMs = 0;
volatile int      bufCount = 0;
volatile uint32_t postsOk = 0, postsFail = 0, readingsDropped = 0, srvInserted = 0, srvDuplicates = 0, srvRejected = 0;
volatile int      lastHttpCode = 0;
volatile uint32_t lastReqMs = 0;              // duration of the last request (keep-alive check)
volatile uint32_t slowestReqMs = 0, reqCount = 0, reqTotalMs = 0;
char gwBoot[5] = "0000";

// ======================= logging (never blocks control long) =======================
void logf(const char* fmt, ...) {
  char buf[320];
  va_list ap; va_start(ap, fmt); vsnprintf(buf, sizeof(buf), fmt, ap); va_end(ap);
  if (xSemaphoreTake(printMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
    Serial.print(buf);
    xSemaphoreGive(printMutex);
  }
}

// ======================= time helpers =======================
bool timeOk() { return time(nullptr) > 1700000000; }
int64_t epochMs() {
  struct timeval tv; gettimeofday(&tv, nullptr);
  return (int64_t)tv.tv_sec * 1000 + tv.tv_usec / 1000;
}
// "2026-11-18T07:10:00.000Z" (or +07:00) -> epoch ms, -1 if it can't be parsed
int64_t parseIsoMs(const char* s) {
  int Y, M, D, h, m; double sec;
  if (sscanf(s, "%4d-%2d-%2dT%2d:%2d:%lf", &Y, &M, &D, &h, &m, &sec) != 6) return -1;
  Y -= M <= 2;
  long era = (Y >= 0 ? Y : Y - 399) / 400;
  unsigned yoe = (unsigned)(Y - era * 400);
  unsigned doy = (153 * (M + (M > 2 ? -3 : 9)) + 2) / 5 + D - 1;
  unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  int64_t days = (int64_t)era * 146097 + (int64_t)doe - 719468;
  int64_t ms = ((days * 24 + h) * 60 + m) * 60000LL + (int64_t)(sec * 1000.0 + 0.5);
  if (strlen(s) > 19) {
    const char* tz = strpbrk(s + 19, "Z+-");
    if (tz && (*tz == '+' || *tz == '-')) {
      int oh = 0, om = 0; sscanf(tz + 1, "%2d:%2d", &oh, &om);
      int64_t off = (oh * 60 + om) * 60000LL;
      ms += (*tz == '+') ? -off : off;
    }
  }
  return ms;
}

// ======================= events (any task) =======================
extern volatile bool relayOn;
extern volatile int  fanPctOut;

// leak / stop / sensor fault are sent at once instead of waiting for the next upload
bool isUrgent(const char* type) {
  return !strcmp(type, "leak") || !strcmp(type, "stop_pressed") ||
         !strcmp(type, "stop_released") || !strcmp(type, "sensor_fault");
}

void pushEvent(const char* type, const char* fmt = "{}", ...) {
  EventMsg e = {};
  strncpy(e.type, type, sizeof(e.type) - 1);
  e.urgent = isUrgent(type);
  char inner[120];
  va_list ap; va_start(ap, fmt); vsnprintf(inner, sizeof(inner), fmt, ap); va_end(ap);
  if (e.urgent) {                               // urgent events also carry the fan's real state
    size_t L0 = strlen(inner);
    if (L0 >= 2 && inner[L0 - 1] == '}') {
      inner[L0 - 1] = 0;
      char fan[48];
      snprintf(fan, sizeof(fan), "%s\"fan_on\":%s,\"pwm_pct\":%d}", L0 > 2 ? "," : "",
               relayOn ? "true" : "false", relayOn ? (int)fanPctOut : 0);
      strncat(inner, fan, sizeof(inner) - strlen(inner) - 1);
    }
  }
  // add when it happened, so a queued event (e.g. wifi_lost) keeps its real time
  size_t L = strlen(inner);
  if (L >= 2 && inner[L - 1] == '}') {
    inner[L - 1] = 0;
    if (timeOk()) snprintf(e.detail, sizeof(e.detail), "%s%s\"at_epoch_ms\":%lld}", inner, L > 2 ? "," : "", (long long)epochMs());
    else          snprintf(e.detail, sizeof(e.detail), "%s%s\"uptime_ms\":%lu}", inner, L > 2 ? "," : "", (unsigned long)millis());
  } else {
    strncpy(e.detail, "{}", sizeof(e.detail));
  }
  if (eventQueue) xQueueSend(eventQueue, &e, 0);
}

// =====================================================================
//                       OUTPUTS (control task only)
// =====================================================================
volatile bool relayOn = false;
volatile int  fanPctOut = -1;
uint32_t onSinceMs = 0;
int64_t  relayOffUs = 0;

void pwmBegin() {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcAttach(FAN_PWM_PIN, PWM_FREQ, PWM_BITS);
#else
  ledcSetup(PWM_CH, PWM_FREQ, PWM_BITS);
  ledcAttachPin(FAN_PWM_PIN, PWM_CH);
#endif
}

void pwmWriteRaw(uint32_t d) {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcWrite(FAN_PWM_PIN, d);
#else
  ledcWrite(PWM_CH, d);
#endif
}

void setFanPct(int pct) {                       // transistor inverts the signal
  pct = constrain(pct, 0, 100);
  pwmWriteRaw((uint32_t)(((100 - pct) * PWM_MAX + 50) / 100));
  fanPctOut = pct;
  onSinceMs = millis();                         // ignore the surge after a speed change too
}

void setRelayHW(bool on) {
  digitalWrite(RELAY_PIN, (on == RELAY_ACTIVE_HIGH) ? HIGH : LOW);
  if (!on) relayOffUs = esp_timer_get_time();
  relayOn = on;
  if (on) onSinceMs = millis();
  logf("    relay -> %s\n", on ? "ON (fan powered)" : "OFF (fan power cut)");
}

// =====================================================================
//                       SENSOR TASK helpers
// =====================================================================
bool probe(uint8_t a) { Wire.beginTransmission(a); return Wire.endTransmission() == 0; }

// BH1750
uint8_t bhAddr = 0;
bool startBH() {
  if (probe(0x23)) bhAddr = 0x23; else if (probe(0x5C)) bhAddr = 0x5C; else { bhAddr = 0; return false; }
  Wire.beginTransmission(bhAddr); Wire.write(0x01); if (Wire.endTransmission() != 0) return false;
  Wire.beginTransmission(bhAddr); Wire.write(0x10); return Wire.endTransmission() == 0;
}
bool readLux(float& lux) {
  if (bhAddr == 0) return false;
  if (Wire.requestFrom((int)bhAddr, 2) != 2) return false;
  uint16_t raw = ((uint16_t)Wire.read() << 8) | Wire.read();
  lux = raw / 1.2f;
  return true;
}

// INA219
uint8_t inaAddr = 0;
bool inaWrite16(uint8_t reg, uint16_t v) {
  Wire.beginTransmission(inaAddr); Wire.write(reg); Wire.write(v >> 8); Wire.write(v & 0xFF);
  return Wire.endTransmission() == 0;
}
bool inaRead16(uint8_t reg, uint16_t& v) {
  Wire.beginTransmission(inaAddr); Wire.write(reg);
  if (Wire.endTransmission() != 0) return false;
  if (Wire.requestFrom((int)inaAddr, 2) != 2) return false;
  v = ((uint16_t)Wire.read() << 8) | Wire.read();
  return true;
}
const uint16_t INA_CONFIG = 0x3FFF;   // 32V range, ±320mV, 128-sample averaging (~68 ms), continuous

bool startINA() {
  inaAddr = 0;
  for (uint8_t a = 0x40; a <= 0x4F; a++) if (probe(a)) { inaAddr = a; break; }
  if (inaAddr == 0) return false;
  if (!inaWrite16(0x00, 0x8000)) return false;     // reset
  delay(2);
  if (!inaWrite16(0x00, INA_CONFIG)) return false;
  uint16_t cfg;
  return inaRead16(0x00, cfg) && cfg == INA_CONFIG;
}
bool readINA(float& busV, float& mA) {
  if (inaAddr == 0) return false;
  uint16_t s, b;
  if (!inaRead16(0x01, s) || !inaRead16(0x02, b)) return false;
  busV = (b >> 3) * 0.004f;
  mA = ((int16_t)s * 0.01f) / SHUNT_OHMS;
  return true;
}

// ---------- water sensor ----------
bool waterWetState = false;
int readWaterMv(int samples) {
  uint32_t sum = 0;
  for (int i = 0; i < samples; i++) { sum += analogReadMilliVolts(WATER_PIN); delayMicroseconds(500); }
  return sum / samples;
}
bool waterThresholds(int& onTh, int& offTh, bool& wetHigher) {
  int d = waterDry, w = waterWet;
  if (d < 0 || w < 0 || abs(w - d) < MIN_DRY_WET_DIFF_MV) return false;
  wetHigher = w > d;
  int mid = (d + w) / 2, h = abs(w - d) / 5;
  if (wetHigher) { onTh = mid + h / 2; offTh = mid - h / 2; }
  else           { onTh = mid - h / 2; offTh = mid + h / 2; }
  return true;
}

// ---------- UART framing (Node A link) ----------
String rxBuf;
uint8_t xorSum(const String& s) { uint8_t c = 0; for (unsigned i = 0; i < s.length(); i++) c ^= (uint8_t)s[i]; return c; }
void sendFrame(const String& body) {
  char tail[5]; snprintf(tail, sizeof(tail), "*%02X", xorSum(body));
  Link.print('$'); Link.print(body); Link.print(tail); Link.print('\n');
}
int checkFrame(const String& line, String& body) {
  if (line.length() < 5 || line[0] != '$') return 1;
  int star = line.lastIndexOf('*');
  if (star < 0 || star + 3 != (int)line.length()) return 1;
  body = line.substring(1, star);
  uint8_t got = (uint8_t)strtoul(line.substring(star + 1).c_str(), nullptr, 16);
  return got == xorSum(body) ? 0 : 2;
}
int splitCSV(const String& s, String out[], int maxN) {
  int n = 0, start = 0;
  for (unsigned i = 0; i <= s.length(); i++)
    if (i == s.length() || s[i] == ',') { if (n < maxN) out[n++] = s.substring(start, i); start = i + 1; }
  return n;
}
bool readLine(String& out) {
  while (Link.available()) {
    char c = Link.read();
    if (c == '\r') continue;
    if (c == '\n') { out = rxBuf; rxBuf = ""; return true; }
    if (rxBuf.length() < 160) rxBuf += c; else rxBuf = "";
  }
  return false;
}

// ---------- Node A data (sensor task only) ----------
bool haveNode = false;
uint32_t nodeRxMs = 0;
String nodeBoot = "";
long lastSeq = -1, nodeSeq = -1;
uint8_t nodeFlags = 0;
float nodeT = NAN, nodeRH = NAN, nodeW = NAN;
SensorSnapshot localSnap = {};                  // latest Gateway sensor values (sensor task)

void queueReading(long seq, uint32_t nodeMs) {
  Reading r = {};
  snprintf(r.run, sizeof(r.run), "%s-%s", gwBoot, nodeBoot.c_str());   // new run_id when either board restarts
  r.seq = seq; r.nodeMs = nodeMs; r.gwMs = millis();
  r.shtOk = nodeFlags & 1; r.wOk = nodeFlags & 2;
  r.t = nodeT; r.rh = nodeRH; r.w = nodeW;
  r.luxOk = localSnap.luxValid; r.lux = localSnap.lux;
  r.inaOk = localSnap.inaValid; r.v = localSnap.busV; r.mA = localSnap.currentmA;
  r.rpmOk = localSnap.rpmValid; r.rpm = localSnap.rpm;
  r.leak = localSnap.waterWet;
  r.fanOn = relayOn;
  r.pwm = relayOn ? (uint8_t)fanPctOut : 0;      // what the fan is ACTUALLY doing
  r.flags = (nodeFlags & 3) | ((r.luxOk && r.inaOk) ? 4 : 0);
  if (xQueueSend(readingQueue, &r, 0) != pdTRUE) readingsDropped++;
}

void handleNodeLine(const String& line) {
  String body;
  int r = checkFrame(line, body);
  if (r != 0) { logf("UART: %s -> dropped\n", r == 1 ? "bad frame" : "BAD CHECKSUM"); return; }
  String f[10];
  int n = splitCSV(body, f, 10);

  if (f[0] == "H" && n == 3) {                  // HELLO
    logf("UART: HELLO from node %s (boot %s)\n", f[1].c_str(), f[2].c_str());
    sendFrame(String("K,") + f[1] + ",H");
    return;
  }
  if (f[0] != "D" || n != 9) { logf("UART: unknown packet dropped\n"); return; }

  long s = f[3].toInt();
  if (f[2] != nodeBoot) {
    if (nodeBoot.length()) logf("UART: Node A restarted (boot %s)\n", f[2].c_str());
    nodeBoot = f[2]; lastSeq = -1;
  }
  sendFrame(String("K,") + f[1] + "," + f[3]);  // ACK (also for duplicates)
  if (s == lastSeq) { logf("UART: duplicate seq %ld -> not stored\n", s); return; }
  if (s < lastSeq)  return;
  if (lastSeq >= 0 && s > lastSeq + 1) logf("UART: missed %ld packet(s)\n", s - lastSeq - 1);

  lastSeq = s; nodeSeq = s;
  nodeFlags = (uint8_t)f[8].toInt();
  nodeT  = (nodeFlags & 1) ? f[5].toFloat() : NAN;   // never turn invalid into 0
  nodeRH = (nodeFlags & 1) ? f[6].toFloat() : NAN;
  nodeW  = (nodeFlags & 2) ? f[7].toFloat() : NAN;
  nodeRxMs = millis();
  haveNode = true;
  queueReading(s, (uint32_t)strtoul(f[4].c_str(), nullptr, 10));
}

// =====================================================================
//                            SENSOR TASK
// =====================================================================
void sensorTask(void*) {
  SensorSnapshot snap = {};
  uint32_t lastSample = 0, inaFails = 0;
  for (;;) {
    hbSensor++;
    String line;
    while (readLine(line)) handleNodeLine(line);  // UART handled every 10 ms

    if (millis() - lastSample >= SAMPLE_MS) {
      lastSample = millis();

      snap.luxValid = readLux(snap.lux);
      if (!snap.luxValid) startBH();
      snap.inaValid = readINA(snap.busV, snap.currentmA);
      if (!snap.inaValid && (++inaFails % 4 == 0)) startINA();
      if (snap.inaValid) inaFails = 0;

      snap.waterMv = readWaterMv(16);
      int onTh, offTh; bool wetHigher;
      snap.waterCal = waterThresholds(onTh, offTh, wetHigher);
      if (snap.waterCal) {
        if (!waterWetState && (wetHigher ? snap.waterMv >= onTh  : snap.waterMv <= onTh))  waterWetState = true;
        if ( waterWetState && (wetHigher ? snap.waterMv <= offTh : snap.waterMv >= offTh)) waterWetState = false;
      }
      snap.waterWet = waterWetState;

      snap.nodeAgeMs   = haveNode ? millis() - nodeRxMs : UINT32_MAX;
      snap.nodeOnline  = haveNode && snap.nodeAgeMs <= NODE_TIMEOUT_MS;
      snap.nodeSeq     = nodeSeq;
      snap.shtValid    = haveNode && (nodeFlags & 1);
      snap.weightValid = haveNode && (nodeFlags & 2);
      snap.tempC = nodeT; snap.rh = nodeRH; snap.weightG = nodeW;

      // fan speed from the tach wire: 2 pulses per revolution -> rpm = pulses * 30000 / ms
      static uint32_t lastTachMs = 0, lastPulses = 0;
      uint32_t pulses = tachPulses, tNow = millis();
      if (lastTachMs && tNow > lastTachMs) snap.rpm = (pulses - lastPulses) * 30000.0f / (tNow - lastTachMs);
      if (!relayOn) snap.rpm = 0;                // fan has no power: anything counted is noise
      lastTachMs = tNow; lastPulses = pulses;
      snap.rpmValid = TACH_ENABLED && lastTachMs;

      snap.takenMs = millis();
      localSnap = snap;
      xQueueOverwrite(sensorMbox, &snap);
    }
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

// =====================================================================
//                            CONTROL TASK
// =====================================================================
State state = ST_OFF;
Mode  mode  = MODE_MANUAL;
Fault latchedFault = F_NONE;
int   manualPct = DEFAULT_MANUAL_PCT;
int   autoPct = 0;
bool  haveAuto = false;
uint32_t autoExpiryMs = 0;
int64_t  pendingT0us = 0;
uint32_t lastStopAcceptMs = 0;
int   nodeInvalidCount = 0, inaInvalidCount = 0;
long  lastEvalSeq = -2;
uint32_t lastSnapTaken = 0;
CmdSource runStartedBy = SRC_CONSOLE;
bool  stopHeld = false;                         // physical Stop button is being held
bool  fallbackActive = false;

bool autoValid() { return haveAuto && (int32_t)(autoExpiryMs - millis()) > 0; }
bool cloudLost() {
  uint32_t ref = lastCloudOkMs;
  return ref == 0 ? millis() > CLOUD_LOST_MS : millis() - ref > CLOUD_LOST_MS;
}

String maskText(uint8_t m) {
  String s;
  for (int f = 1; f < F_COUNT; f++) if (m & (1 << f)) { if (s.length()) s += ", "; s += faultName[f]; }
  return s.length() ? s : String("-");
}

uint8_t computeActive(const SensorSnapshot& s, bool haveSnap) {
  uint8_t m = 0;
  if (millis() > BOOT_GRACE_MS && (!haveSnap || !s.nodeOnline)) m |= 1 << F_NODE_TIMEOUT;
  if (!haveSnap) return m;

  if (!s.waterCal)      m |= 1 << F_WATER_NOT_CAL;
  else if (s.waterWet)  m |= 1 << F_WATER;

  // over-current only after 3 readings in a row (~1.5 s), so one spike cannot trip it
  static int ocCount = 0;
  static uint32_t ocLastTaken = 0;
  bool ocNow = relayOn && millis() - onSinceMs > SETTLE_MS && s.inaValid && fabs(s.currentmA) > MAX_CURRENT_mA;
  if (s.takenMs != ocLastTaken) { ocLastTaken = s.takenMs; ocCount = ocNow ? ocCount + 1 : 0; }
  if (ocCount >= 3) m |= 1 << F_OVERCURRENT;

  if (s.nodeOnline && s.nodeSeq != lastEvalSeq) {
    lastEvalSeq = s.nodeSeq;
    nodeInvalidCount = (!s.shtValid || !s.weightValid) ? nodeInvalidCount + 1 : 0;
  }
  if (s.takenMs != lastSnapTaken) {
    lastSnapTaken = s.takenMs;
    inaInvalidCount = (REQUIRE_INA && !s.inaValid) ? inaInvalidCount + 1 : 0;
  }
  if (nodeInvalidCount >= INVALID_LIMIT || inaInvalidCount >= INVALID_LIMIT) m |= 1 << F_SENSOR_INVALID;
  return m;
}

// returns true if the command was carried out; why = short explanation
bool handleCommand(const Command& c, uint8_t activeMask, char* why, size_t n) {
  why[0] = 0;
  switch (c.type) {
    case CMD_STOP:
      if (c.src == SRC_BUTTON) {
        if (millis() - lastStopAcceptMs < STOP_REARM_MS) return false;
        vTaskDelay(pdMS_TO_TICKS(STOP_CONFIRM_MS));
        if (digitalRead(STOP_PIN) != LOW) { stopNoise++; return false; }   // noise spike
        lastStopAcceptMs = millis();
        stopHeld = true;
        pushEvent("stop_pressed", "{\"was\":\"%s\"}", stateName[state]);
      }
      if (state == ST_RUNNING) state = ST_OFF;
      pendingT0us = c.t0us;
      logf(">>> STOP (%s) -> OFF\n", srcName[c.src]);
      snprintf(why, n, "stopped");
      return true;

    case CMD_START:
      if (state == ST_FAULT) { snprintf(why, n, "fault latched: %s", faultName[latchedFault]); logf("START rejected: %s -> fix cause, then 'reset'\n", why); return false; }
      if (activeMask)        { snprintf(why, n, "%s", maskText(activeMask).c_str()); logf("START rejected: %s\n", why); return false; }
      if (c.pct >= 0) { manualPct = constrain(c.pct, 0, 100); mode = MODE_MANUAL; }
      if (state == ST_RUNNING) { snprintf(why, n, "already running"); logf("Already RUNNING (%d%%)\n", manualPct); return true; }
      if (mode == MODE_AUTO && !autoValid()) { snprintf(why, n, "AUTO mode but no valid auto command"); logf("START rejected: %s\n", why); return false; }
      state = ST_RUNNING;
      runStartedBy = c.src;
      fallbackActive = false;
      logf(">>> START (%s) -> RUNNING (%s, %d%%)\n", srcName[c.src], modeName[mode], mode == MODE_AUTO ? autoPct : manualPct);
      return true;

    case CMD_RESET:
      if (state != ST_FAULT) { snprintf(why, n, "no fault"); logf("No fault to reset\n"); return false; }
      if (activeMask) { snprintf(why, n, "cause still active"); logf("RESET rejected: cause still active (%s)\n", maskText(activeMask).c_str()); return false; }
      logf(">>> RESET: '%s' cleared -> OFF (type 'start' to run)\n", faultName[latchedFault]);
      latchedFault = F_NONE;
      state = ST_OFF;
      return true;

    case CMD_MANUAL_SPEED:
      manualPct = constrain(c.pct, 0, 100);
      mode = MODE_MANUAL;
      fallbackActive = false;
      logf(">>> SET PWM %d%% (%s)%s\n", manualPct, srcName[c.src], state == ST_RUNNING ? "" : " - stored, fan is not running");
      return true;

    case CMD_AUTO_MODE:
      mode = MODE_AUTO;
      logf(">>> mode AUTO %s\n", autoValid() ? "" : "(no valid auto command -> will fall back to OFF if running)");
      return true;

    case CMD_AUTO_SET:
      autoPct = constrain(c.pct, 0, 100);
      autoExpiryMs = millis() + c.ttlMs;
      haveAuto = true;
      logf(">>> AUTO command (%s): %d%% valid %lu s%s\n", srcName[c.src], autoPct, (unsigned long)(c.ttlMs / 1000),
           mode == MODE_MANUAL ? " (stored; MANUAL has priority)" : "");
      return true;
  }
  return false;
}

void applyOutputs() {                           // the ONLY place that drives fan outputs
  if (state == ST_RUNNING) {
    int pct = (mode == MODE_AUTO) ? autoPct : manualPct;
    if (pct != fanPctOut) setFanPct(pct);       // PWM before relay ON
    if (!relayOn) setRelayHW(true);
  } else {
    if (relayOn) setRelayHW(false);
  }
  if (pendingT0us && !relayOn) {
    int64_t endUs = relayOffUs > pendingT0us ? relayOffUs : esp_timer_get_time();
    float ms = (endUs - pendingT0us) / 1000.0f;
    lastStopLatencyMs = ms;
    logf("    stop->relay OFF: %.1f ms %s\n", ms, ms <= STOP_TARGET_MS ? "(OK <= 200 ms)" : "(TOO SLOW!)");
    pendingT0us = 0;
  }
}

// why the Gateway must refuse a cloud command (nullptr = allowed)
const char* blockReason(uint8_t active) {
  if (stopHeld) return "stop_pressed";
  if ((active & (1 << F_WATER)) || (state == ST_FAULT && latchedFault == F_WATER)) return "leak";
  if (state == ST_FAULT || active) return "sensor_fault";
  return nullptr;
}

void sendResult(const char* id, const char* status, const char* reason) {
  CmdResult r = {};
  strncpy(r.id, id, sizeof(r.id) - 1);
  strncpy(r.status, status, sizeof(r.status) - 1);
  if (reason) strncpy(r.reason, reason, sizeof(r.reason) - 1);
  r.fanOn = relayOn;
  r.pwmActual = relayOn ? fanPctOut : 0;
  xQueueSend(resultQueue, &r, pdMS_TO_TICKS(20));
}

void fallbackSpeed(const char* why) {
  if (state != ST_RUNNING || (manualPct == FALLBACK_PCT && mode == MODE_MANUAL)) return;
  manualPct = FALLBACK_PCT;
  mode = MODE_MANUAL;
  fallbackActive = true;
  logf("!!! %s -> fallback fan %d%%\n", why, FALLBACK_PCT);
}

void handleRemote(const Command& c, uint8_t active) {
  const char* status = "applied";
  const char* reason = nullptr;
  bool tooLate = c.ttlMs && (esp_timer_get_time() - c.t0us) / 1000 > (int64_t)c.ttlMs;
  if (c.expired || tooLate) {
    status = "expired";
    logf("CLOUD %s %s (%s): EXPIRED -> not applied\n", c.id, cmdName[c.type], c.origin);
    fallbackSpeed("cloud command expired");
  } else if (c.type != CMD_STOP && (reason = blockReason(active)) != nullptr) {
    status = "rejected";
    logf("CLOUD %s %s (%s): REJECTED (%s)\n", c.id, cmdName[c.type], c.origin, reason);
  } else {
    char why[64];
    if (!handleCommand(c, active, why, sizeof(why))) {
      status = "rejected";
      logf("CLOUD %s %s (%s): REJECTED (%s)\n", c.id, cmdName[c.type], c.origin, why);
    } else {
      logf("CLOUD %s %s (%s): applied\n", c.id, cmdName[c.type], c.origin);
    }
  }
  applyOutputs();
  sendResult(c.id, status, reason);
}

void controlTask(void*) {
  esp_task_wdt_add(NULL);                       // watchdog: control must never hang
  SensorSnapshot snap = {};
  bool haveSnap = false, prevLeak = false;
  uint32_t lastPublish = 0, stopHighSince = 0;
  Command cmd;

  for (;;) {
    esp_task_wdt_reset();
    hbControl++;

    if (xQueuePeek(sensorMbox, &snap, 0) == pdTRUE) haveSnap = true;
    uint8_t active = computeActive(snap, haveSnap);

    // leak event on the rising edge
    bool leakNow = active & (1 << F_WATER);
    if (leakNow && !prevLeak) pushEvent("leak", "{\"water_mv\":%d}", snap.waterMv);
    prevLeak = leakNow;

    // stop_released after the button is stable HIGH for 30 ms
    if (stopHeld) {
      if (digitalRead(STOP_PIN) == HIGH) {
        if (!stopHighSince) stopHighSince = millis();
        else if (millis() - stopHighSince > 30) { stopHeld = false; stopHighSince = 0; pushEvent("stop_released"); }
      } else stopHighSince = 0;
    }

    // 1) highest priority: faults (latched)
    if (active && state != ST_FAULT) {
      const Fault order[] = { F_WATER, F_WATER_NOT_CAL, F_OVERCURRENT, F_NODE_TIMEOUT, F_SENSOR_INVALID };
      for (Fault f : order) if (active & (1 << f)) { latchedFault = f; break; }
      state = ST_FAULT;
      pendingT0us = esp_timer_get_time();
      logf("!!! FAULT: %s -> OFF (latched; fix cause, then 'reset')\n", faultName[latchedFault]);
      if (latchedFault == F_OVERCURRENT)
        logf("    current at trip: %.0f mA, bus %.2f V (limit %.0f mA)\n", snap.currentmA, snap.busV, MAX_CURRENT_mA);
      if (latchedFault != F_WATER) pushEvent("sensor_fault", "{\"fault\":\"%s\"}", faultName[latchedFault]);
      applyOutputs();
    }

    // 2) commands (STOP is put at the front of the queue)
    if (xQueueReceive(cmdQueue, &cmd, pdMS_TO_TICKS(20)) == pdTRUE) {
      if (cmd.id[0]) handleRemote(cmd, active);
      else { char why[64]; handleCommand(cmd, active, why, sizeof(why)); applyOutputs(); }
    }

    // 3) lowest priority: local AUTO expiry -> OFF, cloud lost -> fallback speed
    if (state == ST_RUNNING && mode == MODE_AUTO && !autoValid()) {
      state = ST_OFF;
      logf("!!! AUTO command expired/missing -> fallback OFF\n");
    }
    if (state == ST_RUNNING && runStartedBy == SRC_REMOTE && cloudLost() && !fallbackActive)
      fallbackSpeed("no reply from cloud");

    applyOutputs();

    if (millis() - lastPublish >= 250) {
      lastPublish = millis();
      StatusMsg st;
      st.s = snap; st.state = state; st.fault = latchedFault; st.activeMask = active;
      st.mode = mode; st.fanPct = (mode == MODE_AUTO) ? autoPct : manualPct; st.relay = relayOn;
      st.manualPct = manualPct; st.autoPct = autoPct;
      st.autoLeftS = autoValid() ? (long)(autoExpiryMs - millis()) / 1000 : -1;
      xQueueOverwrite(statusMbox, &st);
    }
  }
}

// Stop button ISR: only queue the event (front of queue) with a timestamp
void IRAM_ATTR stopISR() {
  static int64_t lastUs = 0;
  int64_t now = esp_timer_get_time();
  if (now - lastUs < 50000) return;             // ignore edges within 50 ms: fan noise can't flood the CPU
  lastUs = now;
  Command c;
  c.type = CMD_STOP; c.src = SRC_BUTTON; c.pct = 0; c.ttlMs = 0;
  c.t0us = now;
  c.id[0] = 0; c.origin[0] = 0; c.expired = false;
  xQueueSendToFrontFromISR(cmdQueue, &c, NULL);
}

// Fan tach ISR (only attached when TACH_ENABLED): count pulses only. The P12 PRO tops out near 3000 RPM
// = 100 pulses/s (one every 10 ms), so an edge sooner than 5 ms after the last one is noise.
void IRAM_ATTR tachISR() {
  static int64_t lastUs = 0;
  int64_t now = esp_timer_get_time();
  if (now - lastUs < 5000) return;
  lastUs = now;
  tachPulses++;
}
// =====================================================================
//                     COMMUNICATION TASK (Wi-Fi + HTTPS)
// =====================================================================
WiFiClientSecure tls;
HTTPClient http;

// readings waiting to be sent (comm task only)
Reading  rbuf[READING_BUF];
int      rHead = 0, rCount = 0;
bool     overflowReported = false;
uint32_t overflowDropped = 0;
int      batchLimit = MAX_BATCH;

// acks / events waiting to be sent
CmdResult ackList[10]; int ackN = 0;
EventMsg  evList[20];  int evN = 0;
bool      ackRoute404 = false;

// command_ids already seen (ignore repeats)
char seen[32][24]; int seenPos = 0;
bool seenBefore(const char* id) { for (int i = 0; i < 32; i++) if (!strcmp(seen[i], id)) return true; return false; }
void markSeen(const char* id) { strncpy(seen[seenPos], id, 23); seen[seenPos][23] = 0; seenPos = (seenPos + 1) % 32; }

void bufPush(const Reading& r) {
  if (rCount == READING_BUF) {                  // full: drop the oldest
    rHead = (rHead + 1) % READING_BUF; rCount--;
    overflowDropped++;
    if (!overflowReported) { overflowReported = true; pushEvent("buffer_overflow", "{\"capacity\":%d}", READING_BUF); }
  }
  rbuf[(rHead + rCount) % READING_BUF] = r;
  rCount++;
  if (rCount < READING_BUF / 2) overflowReported = false;
}

// ---------- tiny JSON helpers (flat objects only) ----------
void jEsc(String& b, const char* s) {
  b += '"';
  for (; *s; s++) { if (*s == '"' || *s == '\\') b += '\\'; if ((uint8_t)*s >= 0x20) b += *s; }
  b += '"';
}
void jNum(String& b, const char* key, bool ok, float v, int dec, bool comma = true) {
  if (comma) b += ',';
  b += '"'; b += key; b += "\":";
  if (ok && !isnan(v)) b += String(v, dec); else b += "null";
}
int valueStart(const String& j, const char* key, int from = 0) {
  String k = String("\"") + key + "\"";
  int p = j.indexOf(k, from);
  if (p < 0) return -1;
  p += k.length();
  while (p < (int)j.length() && (j[p] == ' ' || j[p] == ':')) p++;
  return p;
}
String jGetStr(const String& j, const char* key) {
  int p = valueStart(j, key);
  if (p < 0 || p >= (int)j.length() || j[p] != '"') return "";
  int e = j.indexOf('"', p + 1);
  return e < 0 ? "" : j.substring(p + 1, e);
}
float jGetNum(const String& j, const char* key, float dflt) {
  int p = valueStart(j, key);
  if (p < 0 || p >= (int)j.length() || j[p] == 'n') return dflt;
  return j.substring(p, p + 16).toFloat();
}
bool jGetBool(const String& j, const char* key) {
  int p = valueStart(j, key);
  return p >= 0 && j.substring(p, p + 4) == "true";
}

// ---------- HTTP ----------
int httpPost(const char* path, const String& body, String* resp) {
  if (!wifiUp) return -100;
  if (simNetDelayMs) vTaskDelay(pdMS_TO_TICKS(simNetDelayMs));   // console "delay" (slow network test)
  String url = String(API_BASE_URL) + path;
  if (!http.begin(tls, url)) return -101;
  http.addHeader("Content-Type", "application/json");
  http.addHeader("x-device-token", DEVICE_TOKEN);
  uint32_t t0 = millis();
  int code = http.POST(body);
  String r = code > 0 ? http.getString() : String();
  lastReqMs = millis() - t0;
  if (code > 0) { reqCount++; reqTotalMs += lastReqMs; if (lastReqMs > slowestReqMs) slowestReqMs = lastReqMs; }
  if (code < 0) {
    char err[100] = "";
    tls.lastError(err, sizeof(err));
    logf("CLOUD %s: %s %s\n", path, http.errorToString(code).c_str(), err);
  } else if (cloudVerbose) {
    logf("CLOUD %s -> %d in %lu ms %s\n", path, code, (unsigned long)lastReqMs, r.substring(0, 200).c_str());
  }
  http.end();                                   // with setReuse(true) the TLS connection stays open
  if (code < 0) tls.stop();                     // broken connection: start a fresh one next time
  if (resp) *resp = r;
  lastHttpCode = code;
  return code;
}

// ---------- cloud command from a readings reply ----------
void handleCloudCommand(const String& resp) {
  int p = valueStart(resp, "command");
  if (p < 0 || resp[p] != '{') return;          // null or missing -> nothing new
  int e = resp.indexOf('}', p);
  if (e < 0) return;
  String c = resp.substring(p, e + 1);

  String id = jGetStr(c, "command_id");
  String action = jGetStr(c, "action");
  String source = jGetStr(c, "source");
  String expiresAt = jGetStr(c, "expires_at");
  float pct = jGetNum(c, "pwm_pct", -1);
  bool expired = jGetBool(c, "expired");

  bool idOk = id.length() > 0 && id.length() < 24;
  for (unsigned i = 0; idOk && i < id.length(); i++) {
    char ch = id[i];
    idOk = isalnum((unsigned char)ch) || ch == '-' || ch == '_' || ch == '.';
  }
  if (!idOk) { logf("CLOUD: command with an invalid command_id ignored\n"); return; }
  if (seenBefore(id.c_str())) return;           // same command_id again -> ignore
  markSeen(id.c_str());

  Command cmd = {};
  strncpy(cmd.id, id.c_str(), sizeof(cmd.id) - 1);
  strncpy(cmd.origin, source.length() ? source.c_str() : "?", sizeof(cmd.origin) - 1);
  cmd.src = SRC_REMOTE;
  cmd.t0us = esp_timer_get_time();
  cmd.pct = -1;

  // expiry: trust the server flag, and double-check with our own clock when it's synced
  int64_t expMs = expiresAt.length() ? parseIsoMs(expiresAt.c_str()) : -1;
  if (timeSynced && expMs > 0) {
    int64_t left = expMs - epochMs();
    if (left <= 0) expired = true;
    else cmd.ttlMs = (uint32_t)min<int64_t>(left, 3600000LL);
  }
  cmd.expired = expired;

  if (action == "start")        { cmd.type = CMD_START; if (pct >= 0) cmd.pct = constrain((int)lroundf(pct), 0, 100); }
  else if (action == "stop")    { cmd.type = CMD_STOP; }
  else if (action == "set_pwm") {
    if (pct < 0) { logf("CLOUD %s set_pwm without pwm_pct -> rejected\n", cmd.id); CmdResult r = {}; strncpy(r.id, cmd.id, 23); strcpy(r.status, "rejected"); r.fanOn = relayOn; r.pwmActual = relayOn ? fanPctOut : 0; if (ackN < 10) ackList[ackN++] = r; return; }
    cmd.type = CMD_MANUAL_SPEED; cmd.pct = constrain((int)lroundf(pct), 0, 100);
  } else {
    logf("CLOUD %s unknown action '%s' -> rejected\n", cmd.id, action.c_str());
    CmdResult r = {}; strncpy(r.id, cmd.id, 23); strcpy(r.status, "rejected"); r.fanOn = relayOn; r.pwmActual = relayOn ? fanPctOut : 0;
    if (ackN < 10) ackList[ackN++] = r;
    return;
  }

  logf("CLOUD: command %s %s %s%s\n", cmd.id, action.c_str(), cmd.pct >= 0 ? String(cmd.pct).c_str() : "", expired ? " (expired)" : "");
  BaseType_t ok = (cmd.type == CMD_STOP) ? xQueueSendToFront(cmdQueue, &cmd, pdMS_TO_TICKS(50))
                                         : xQueueSend(cmdQueue, &cmd, pdMS_TO_TICKS(50));
  if (ok != pdTRUE) logf("CLOUD: command queue full, %s dropped\n", cmd.id);
}

// ---------- POST /api/readings ----------
bool postReadings() {
  // one run_id per request: take consecutive readings with the same run
  int n = 0;
  const char* run = rCount ? rbuf[rHead].run : nullptr;
  while (n < rCount && n < batchLimit && !strcmp(rbuf[(rHead + n) % READING_BUF].run, run)) n++;

  String b; b.reserve(200 + n * 230);
  b += "{\"device_id\":"; jEsc(b, DEVICE_ID);
  b += ",\"run_id\":"; jEsc(b, run ? run : "none");
  b += ",\"readings\":[";
  bool tOk = timeSynced;
  int64_t nowEpoch = tOk ? epochMs() : 0;
  uint32_t nowMs = millis();
  for (int i = 0; i < n; i++) {
    const Reading& r = rbuf[(rHead + i) % READING_BUF];
    if (i) b += ',';
    char head[120];
    snprintf(head, sizeof(head), "{\"node_id\":%d,\"seq\":%ld,\"node_ms\":%lu,\"gw_epoch_ms\":", NODE_ID, r.seq, (unsigned long)r.nodeMs);
    b += head;
    if (tOk) { char ep[24]; snprintf(ep, sizeof(ep), "%lld", (long long)(nowEpoch - (int64_t)(nowMs - r.gwMs))); b += ep; }
    else b += "null";
    jNum(b, "weight_g", r.wOk, r.w, 1);
    jNum(b, "temp_c", r.shtOk, r.t, 2);
    jNum(b, "rh", r.shtOk, r.rh, 1);
    jNum(b, "lux", r.luxOk, r.lux, 0);
    jNum(b, "fan_v", r.inaOk, r.v, 2);
    jNum(b, "fan_ma", r.inaOk, r.mA, 0);
    jNum(b, "fan_rpm", r.rpmOk, r.rpm, 0);
    b += ",\"fan_on\":"; b += r.fanOn ? "true" : "false";
    b += ",\"pwm_pct\":"; b += String(r.pwm);
    b += ",\"leak\":"; b += r.leak ? "true" : "false";
    b += ",\"flags\":"; b += String(r.flags);
    b += '}';
  }
  b += "]}";

  String resp;
  int code = httpPost("/api/readings", b, &resp);
  if (code == 200 || code == 201) {
    rHead = (rHead + n) % READING_BUF; rCount -= n;
    lastCloudOkMs = millis();
    postsOk++;
    srvInserted += (uint32_t)jGetNum(resp, "inserted", 0);
    srvDuplicates += (uint32_t)jGetNum(resp, "duplicates", 0);
    srvRejected += (uint32_t)jGetNum(resp, "rejected", 0);
    if (batchLimit < MAX_BATCH) batchLimit++;
    handleCloudCommand(resp);
    return true;
  }
  postsFail++;
  if (code == 400 && n == 0) {                  // server may refuse an empty batch (Node A not sending)
    static bool told = false;
    if (!told) { told = true; logf("CLOUD /api/readings 400 for an empty batch: commands are fetched only while Node A data flows\n"); }
  } else if (code == 400) {                     // bad body: drop it so it can't block the queue forever
    logf("CLOUD /api/readings 400 (bad body), %d reading(s) dropped: %s\n", n, resp.substring(0, 160).c_str());
    rHead = (rHead + n) % READING_BUF; rCount -= n;
  } else if (code == 413) {
    batchLimit = max(1, n / 2);
    logf("CLOUD /api/readings 413 (too big) -> batch size %d\n", batchLimit);
  } else if (code == 401) {
    logf("CLOUD /api/readings 401: wrong DEVICE_TOKEN in secrets.h\n");
  } else if (code > 0) {
    logf("CLOUD /api/readings %d -> will retry\n", code);
  }
  return false;
}

// ---------- POST /api/command-ack (one per command_id) ----------
void postOneAck() {
  const CmdResult& r = ackList[0];
  String b; b.reserve(220);
  b += "{\"device_id\":"; jEsc(b, DEVICE_ID);
  b += ",\"command_id\":"; jEsc(b, r.id);
  b += ",\"status\":"; jEsc(b, r.status);
  b += ",\"reason\":"; if (r.reason[0]) jEsc(b, r.reason); else b += "null";
  b += ",\"fan_on\":"; b += r.fanOn ? "true" : "false";
  b += ",\"pwm_pct_actual\":"; b += String(r.pwmActual);
  b += '}';
  int code = httpPost("/api/command-ack", b, nullptr);
  bool done = (code >= 200 && code < 300) || code == 404 || (code >= 400 && code < 500 && code != 401);
  if (code == 404 && !ackRoute404) { ackRoute404 = true; logf("CLOUD /api/command-ack 404: route not ready on the server yet - continuing\n"); }
  if (code >= 200 && code < 300) logf("CLOUD ack %s %s%s%s sent\n", r.id, r.status, r.reason[0] ? " " : "", r.reason);
  if (done) { for (int i = 1; i < ackN; i++) ackList[i - 1] = ackList[i]; ackN--; }
}

// ---------- POST /api/events ----------
void postOneEvent() {
  const EventMsg& e = evList[0];
  String b; b.reserve(220);
  b += "{\"device_id\":"; jEsc(b, DEVICE_ID);
  b += ",\"type\":"; jEsc(b, e.type);
  b += ",\"detail\":"; b += e.detail;
  b += '}';
  int code = httpPost("/api/events", b, nullptr);
  bool done = (code >= 200 && code < 500 && code != 401);
  if (code >= 200 && code < 300) logf("CLOUD event %s sent\n", e.type);
  else if (code >= 400 && code < 500 && code != 401) logf("CLOUD event %s -> %d, dropped\n", e.type, code);
  if (done) { for (int i = 1; i < evN; i++) evList[i - 1] = evList[i]; evN--; }
}

// ---------- Wi-Fi ----------
void wifiTick() {
  static uint32_t lastTry = 0, lostAtMs = 0;
  static bool ntpStarted = false;
  bool up = (WiFi.status() == WL_CONNECTED);
  if (up && !wifiUp) {
    wifiUp = true;
    logf("WiFi: connected, IP %s, RSSI %d dBm\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
    if (!ntpStarted) { configTime(0, 0, "pool.ntp.org", "time.google.com"); ntpStarted = true; }
    if (lostAtMs) { pushEvent("wifi_restored", "{\"offline_s\":%lu}", (unsigned long)((millis() - lostAtMs) / 1000)); lostAtMs = 0; }
  } else if (!up && wifiUp) {
    wifiUp = false;
    lostAtMs = millis();
    logf("WiFi: LOST (local control keeps running)\n");
    pushEvent("wifi_lost");
  }
  if (!netUp) { if (up) WiFi.disconnect(); return; }
  if (!up && millis() - lastTry >= WIFI_RETRY_MS) {
    lastTry = millis();
    WiFi.disconnect();
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    logf("WiFi: connecting to %s ...\n", WIFI_SSID);
  }
}

void commTask(void*) {
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  tls.setCACert(ROOT_CA_CERT);                  // verify the server certificate
  http.setReuse(true);
  http.setConnectTimeout(HTTP_CONNECT_TIMEOUT_MS);
  http.setTimeout(HTTP_TIMEOUT_MS);
  uint32_t lastPost = 0, retryAt = 0;
  bool urgent = false;

  for (;;) {
    hbComm++;
    wifiTick();
    if (!timeSynced && timeOk()) { timeSynced = true; logf("TIME: synced by NTP\n"); }

    Reading r;
    while (xQueueReceive(readingQueue, &r, 0) == pdTRUE) bufPush(r);
    bufCount = rCount;
    CmdResult cr;
    while (ackN < 10 && xQueueReceive(resultQueue, &cr, 0) == pdTRUE) ackList[ackN++] = cr;
    EventMsg ev;
    while (evN < 20 && xQueueReceive(eventQueue, &ev, 0) == pdTRUE) {
      if (ev.urgent) {                          // urgent events jump the queue (kept in order)
        int pos = 0;
        while (pos < evN && evList[pos].urgent) pos++;
        for (int i = evN; i > pos; i--) evList[i] = evList[i - 1];
        evList[pos] = ev; evN++;
        urgent = true;
      } else evList[evN++] = ev;
    }

    if (wifiUp && netUp && (int32_t)(millis() - retryAt) >= 0) {
      if (urgent && evN && evList[0].urgent) {
        postOneEvent();                         // leak / stop / sensor fault: send now
        if (!(evN && evList[0].urgent)) {       // all urgent events sent -> push readings right away too
          urgent = false;
          if (rCount) { lastPost = millis(); postReadings(); }
        }
      } else if (millis() - lastPost >= READINGS_POST_MS) {
        lastPost = millis();
        postReadings();                         // batch every 2 s, also fetches a new command
      } else if (ackN) postOneAck();            // one ack per command_id
      else if (evN) postOneEvent();
      if (lastHttpCode <= 0 || lastHttpCode >= 500) retryAt = millis() + RETRY_BACKOFF_MS;   // back off after a failure
    }
    vTaskDelay(pdMS_TO_TICKS(50));
  }
}

// =====================================================================
//                      CONSOLE (Arduino loop task)
// =====================================================================
Preferences prefs;

void sendCmd(CmdType t, int pct = 0, uint32_t ttl = 0, CmdSource src = SRC_CONSOLE) {
  Command c = {};
  c.type = t; c.src = src; c.pct = pct; c.ttlMs = ttl; c.t0us = esp_timer_get_time();
  if (xQueueSend(cmdQueue, &c, pdMS_TO_TICKS(10)) != pdTRUE) logf("command queue full!\n");
}

String fv(bool ok, float v, int dec) { return ok ? String(v, dec) : String("NA"); }

void printHelp() {
  logf("Commands:\n");
  logf("  start | stop (or s) | reset          run / stop / clear latched fault\n");
  logf("  f <0-100>                            MANUAL speed\n");
  logf("  auto | a <pct> <sec>                 local AUTO test (as Step 12)\n");
  logf("  net up | net down                    Wi-Fi on / off (offline test)\n");
  logf("  delay <ms>                           slow every cloud request (test 7)\n");
  logf("  cloud                                toggle detailed cloud logs\n");
  logf("  dry | wet                            record water sensor calibration\n");
  logf("  p                                    details   ? help\n");
}

void printDetails() {
  StatusMsg st;
  if (xQueuePeek(statusMbox, &st, 0) != pdTRUE) { logf("no status yet\n"); return; }
  logf("state=%s fault=%s active=[%s] mode=%s manual=%d%% auto=%d%% (left %lds)\n",
       stateName[st.state], faultName[st.fault], maskText(st.activeMask).c_str(),
       modeName[st.mode], st.manualPct, st.autoPct, st.autoLeftS);
  logf("wifi=%s time=%s cloud=%s last HTTP=%d | posts ok=%lu fail=%lu | buffered=%d dropped=%lu\n",
       wifiUp ? "UP" : "DOWN", timeSynced ? "NTP" : "not synced", cloudLost() ? "NO REPLY" : "OK", lastHttpCode,
       (unsigned long)postsOk, (unsigned long)postsFail, bufCount, (unsigned long)(readingsDropped + overflowDropped));
  logf("server: inserted=%lu duplicates=%lu rejected=%lu | acks waiting=%d events waiting=%d\n",
       (unsigned long)srvInserted, (unsigned long)srvDuplicates, (unsigned long)srvRejected, ackN, evN);
  logf("requests: last %lu ms, average %lu ms, slowest %lu ms (keep-alive: most should be well under 1 s)\n",
       (unsigned long)lastReqMs, (unsigned long)(reqCount ? reqTotalMs / reqCount : 0), (unsigned long)slowestReqMs);
  logf("stop noise ignored=%lu | last stop latency=%.1f ms | water dry=%d wet=%d | heartbeats sensor=%lu control=%lu comm=%lu\n",
       (unsigned long)stopNoise, lastStopLatencyMs, waterDry, waterWet,
       (unsigned long)hbSensor, (unsigned long)hbControl, (unsigned long)hbComm);
}

void recordWater(bool wet) {
  int mv = readWaterMv(64);
  prefs.begin("water", false);
  prefs.putInt(wet ? "wet" : "dry", mv);
  prefs.end();
  if (wet) waterWet = mv; else waterDry = mv;
  logf("Water %s recorded: %d mV (dry=%d wet=%d)\n", wet ? "WET" : "DRY", mv, waterDry, waterWet);
}

void handleConsole(String line) {
  line.trim(); line.toLowerCase();
  if (line.length() == 0) return;
  int sp = line.indexOf(' ');
  String w = sp < 0 ? line : line.substring(0, sp);
  String rest = sp < 0 ? "" : line.substring(sp + 1);
  rest.trim();

  if (w == "start") sendCmd(CMD_START, -1);
  else if (w == "stop" || w == "s") sendCmd(CMD_STOP);
  else if (w == "reset") sendCmd(CMD_RESET);
  else if (w == "f" || w == "manual") {
    if (rest.length() == 0) logf("Usage: f 60\n"); else sendCmd(CMD_MANUAL_SPEED, rest.toInt());
  }
  else if (w == "auto") sendCmd(CMD_AUTO_MODE);
  else if (w == "a") {
    int sp2 = rest.indexOf(' ');
    int pct = rest.toInt();
    int sec = sp2 < 0 ? 30 : rest.substring(sp2 + 1).toInt();
    sendCmd(CMD_AUTO_SET, pct, (uint32_t)sec * 1000UL, SRC_CONSOLE);
  }
  else if (w == "net") { netUp = (rest == "up"); logf("Wi-Fi %s\n", netUp ? "ON (reconnecting)" : "OFF (offline test)"); }
  else if (w == "delay") { simNetDelayMs = rest.toInt(); logf("Extra delay per cloud request = %lu ms\n", (unsigned long)simNetDelayMs); }
  else if (w == "cloud") { cloudVerbose = !cloudVerbose; logf("Detailed cloud logs %s\n", cloudVerbose ? "ON" : "OFF"); }
  else if (w == "dry") recordWater(false);
  else if (w == "wet") recordWater(true);
  else if (w == "p") printDetails();
  else printHelp();
}

// =====================================================================
//                               SETUP / LOOP
// =====================================================================
void setup() {
  pinMode(RELAY_PIN, OUTPUT);                   // fan power OFF before anything else
  digitalWrite(RELAY_PIN, RELAY_ACTIVE_HIGH ? LOW : HIGH);

  Serial.begin(115200);
  Serial.setTimeout(50);
  delay(300);
  printMutex = xSemaphoreCreateMutex();
  snprintf(gwBoot, sizeof(gwBoot), "%04X", (unsigned)(esp_random() & 0xFFFF));

  pwmBegin();
  setFanPct(DEFAULT_MANUAL_PCT);

  pinMode(STOP_PIN, INPUT_PULLUP);
  pinMode(WATER_PIN, INPUT);
  if (TACH_ENABLED) pinMode(TACH_PIN, INPUT_PULLUP);   // external 10k to 3V3 does the real work

  prefs.begin("water", true);                   // calibration saved in step 7
  waterDry = prefs.getInt("dry", -1);
  waterWet = prefs.getInt("wet", -1);
  prefs.end();

  Wire.begin(SDA_PIN, SCL_PIN);
  Wire.setClock(100000);
  bool bhOk = startBH(), inaOk = startINA();
  Link.begin(115200, SERIAL_8N1, UART_RX, UART_TX);

  cmdQueue     = xQueueCreate(10, sizeof(Command));
  sensorMbox   = xQueueCreate(1, sizeof(SensorSnapshot));
  statusMbox   = xQueueCreate(1, sizeof(StatusMsg));
  readingQueue = xQueueCreate(40, sizeof(Reading));   // room for ~80 s while a request is waiting
  resultQueue  = xQueueCreate(10, sizeof(CmdResult));
  eventQueue   = xQueueCreate(20, sizeof(EventMsg));

  Serial.println();
  Serial.println("=== GATEWAY_B Step 13: local control + cloud (gw-01) ===");
  Serial.printf("Reset reason: %d | BH1750 %s | INA219 %s | water cal dry=%d wet=%d | boot %s\n",
                (int)esp_reset_reason(), bhOk ? "ok" : "MISSING", inaOk ? "ok" : "MISSING", waterDry, waterWet, gwBoot);
  Serial.printf("Cloud: %s\n", API_BASE_URL);
  Serial.println("Starts in OFF. Type 'start' to run, ? for help.");
  pushEvent("boot", "{\"reset_reason\":%d,\"fw\":\"step13\"}", (int)esp_reset_reason());

  xTaskCreatePinnedToCore(controlTask, "control", 4096, NULL, 5, NULL, 1);
  xTaskCreatePinnedToCore(sensorTask,  "sensor",  6144, NULL, 3, NULL, 1);
  xTaskCreatePinnedToCore(commTask,    "comm",   12288, NULL, 1, NULL, 0);

  attachInterrupt(digitalPinToInterrupt(STOP_PIN), stopISR, FALLING);
  if (TACH_ENABLED) attachInterrupt(digitalPinToInterrupt(TACH_PIN), tachISR, FALLING);
}

void loop() {
  if (Serial.available()) handleConsole(Serial.readStringUntil('\n'));

  static uint32_t lastPrint = 0, pS = 0, pC = 0, pM = 0;
  if (millis() - lastPrint >= STATUS_PRINT_MS) {
    lastPrint = millis();

    String stalled;
    if (hbSensor  == pS) stalled += "sensor ";
    if (hbControl == pC) stalled += "control ";
    if (hbComm    == pM) stalled += "comm(network busy) ";
    pS = hbSensor; pC = hbControl; pM = hbComm;

    StatusMsg st;
    if (xQueuePeek(statusMbox, &st, 0) == pdTRUE) {
      const SensorSnapshot& s = st.s;
      String stateTxt = st.state == ST_FAULT ? String("FAULT:") + faultName[st.fault] : String(stateName[st.state]);
      const char* net = !wifiUp ? "NO-WIFI" : (cloudLost() ? "NO-REPLY" : "OK");
      logf("[%s] relay=%s fan=%d%% %s | A:%s T=%s RH=%s W=%s | lux=%s | %sV %smA %srpm | water=%s(%dmV) | net:%s buf=%d | active:%s%s%s\n",
           stateTxt.c_str(), st.relay ? "ON" : "OFF", st.fanPct, modeName[st.mode],
           s.nodeOnline ? "online" : "TIMEOUT",
           fv(s.shtValid, s.tempC, 1).c_str(), fv(s.shtValid, s.rh, 1).c_str(), fv(s.weightValid, s.weightG, 1).c_str(),
           fv(s.luxValid, s.lux, 0).c_str(), fv(s.inaValid, s.busV, 2).c_str(), fv(s.inaValid, s.currentmA, 0).c_str(), fv(s.rpmValid, s.rpm, 0).c_str(),
           !s.waterCal ? "NOT-CAL" : (s.waterWet ? "WET" : "DRY"), s.waterMv, net, bufCount,
           maskText(st.activeMask).c_str(),
           stalled.length() ? " | STALLED: " : "", stalled.c_str());
    }
  }
  delay(10);
}