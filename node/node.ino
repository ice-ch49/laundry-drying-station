// Step 11 - NODE A: SHT31 + HX711 -> UART -> Gateway B
// Libraries: "SHT85" by Rob Tillaart, "HX711 Arduino Library" by Bogdan Necula
// UART2: A GPIO17 (TX) -> B GPIO16 (RX), A GPIO16 (RX) <- B GPIO17 (TX), GND<->GND
//        115200 8N1. Do NOT connect 3V3/5V between boards.
// Packet: $D,A,<boot>,<seq>,<uptime_ms>,<temp_C>,<rh_%>,<weight_g>,<flags>*CS\n
//         flags bit0 = SHT31 valid, bit1 = weight valid; CS = XOR of chars between $ and *
// USB Serial Monitor (115200, New Line) commands:
//   c = corrupt next packet's checksum   h = send HELLO   t = tare scale (EMPTY!)
//   p = stats   ? = help

#include <Arduino.h>
#include <Wire.h>
#include "SHT85.h"
#include <HX711.h>
#include <Preferences.h>

// ---------- settings ----------
const char NODE_ID = 'A';
const int  UART_RX = 16, UART_TX = 17;
const uint32_t UART_BAUD = 115200;
const int  SDA_PIN = 21, SCL_PIN = 22;
const int  HX_DT = 32, HX_SCK = 33;

const uint32_t SEND_INTERVAL_MS  = 2000;
const uint32_t ACK_TIMEOUT_MS    = 300;
const int      MAX_TRIES         = 3;
const uint32_t HELLO_INTERVAL_MS = 1000;

HardwareSerial& Link = Serial2;

// ---------- sensors ----------
SHT31 sht44(0x44, &Wire);
SHT31 sht45(0x45, &Wire);
SHT31* sht = nullptr;

HX711 hx;
Preferences prefs;
long  hxOffset = 0;
float hxFactor = 0;

// ---------- link state ----------
uint16_t bootId = 0;
uint32_t seq = 1;
enum LinkState { HELLO_WAIT, RUN };
LinkState state = HELLO_WAIT;

bool awaitingAck = false;
int  tries = 0;
uint32_t sentAt = 0, lastSend = 0, lastHello = 0;
String pending;                 // packet body waiting for ACK
bool corruptNext = false;
String rxBuf;

uint32_t statSent = 0, statAcked = 0, statRetries = 0, statLost = 0;

// ================= framing helpers =================
uint8_t xorSum(const String& s) {
  uint8_t c = 0;
  for (unsigned int i = 0; i < s.length(); i++) c ^= (uint8_t)s[i];
  return c;
}

String hex4(uint16_t v) { char h[5]; snprintf(h, sizeof(h), "%04X", v); return String(h); }

void sendFrame(const String& body, bool corrupt = false) {
  uint8_t cs = xorSum(body);
  if (corrupt) cs ^= 0xFF;      // deliberately wrong checksum (test)
  char tail[5];
  snprintf(tail, sizeof(tail), "*%02X", cs);
  Link.print('$'); Link.print(body); Link.print(tail); Link.print('\n');
}

// 0 = OK, 1 = bad format, 2 = bad checksum
int checkFrame(const String& line, String& body) {
  if (line.length() < 5 || line[0] != '$') return 1;
  int star = line.lastIndexOf('*');
  if (star < 0 || star + 3 != (int)line.length()) return 1;
  body = line.substring(1, star);
  uint8_t got = (uint8_t)strtoul(line.substring(star + 1).c_str(), nullptr, 16);
  return (got == xorSum(body)) ? 0 : 2;
}

int splitCSV(const String& s, String out[], int maxN) {
  int n = 0, start = 0;
  for (unsigned int i = 0; i <= s.length(); i++) {
    if (i == s.length() || s[i] == ',') {
      if (n < maxN) out[n++] = s.substring(start, i);
      start = i + 1;
    }
  }
  return n;
}

bool readLine(HardwareSerial& port, String& buf, String& out) {
  while (port.available()) {
    char c = port.read();
    if (c == '\r') continue;
    if (c == '\n') { out = buf; buf = ""; return true; }
    if (buf.length() < 160) buf += c; else buf = "";   // overflow -> discard
  }
  return false;
}

// ================= sensors =================
bool startSHT() {
  if (sht44.begin() && sht44.isConnected()) sht = &sht44;
  else if (sht45.begin() && sht45.isConnected()) sht = &sht45;
  else { sht = nullptr; return false; }
  sht->heatOff();
  return true;
}

bool readSHT(float& t, float& rh) {
  if (sht == nullptr && !startSHT()) return false;
  if (!sht->read(false)) { startSHT(); return false; }
  t = sht->getTemperature();
  rh = sht->getHumidity();
  return !isnan(t) && !isnan(rh);
}

bool readWeight(float& g) {
  if (hxFactor == 0) return false;                     // not calibrated
  long sum = 0;
  for (int i = 0; i < 5; i++) {
    if (!hx.wait_ready_timeout(500)) return false;     // never hang
    sum += hx.read();
  }
  g = ((double)sum / 5.0 - hxOffset) / hxFactor;
  return true;
}

void doTare() {
  Serial.println("Taring... scale must be EMPTY");
  long sum = 0;
  for (int i = 0; i < 20; i++) {
    if (!hx.wait_ready_timeout(500)) { Serial.println("HX711 TIMEOUT"); return; }
    sum += hx.read();
  }
  hxOffset = sum / 20;
  prefs.begin("scale", false);
  prefs.putLong("offset", hxOffset);
  prefs.end();
  Serial.printf("Tare saved: offset=%ld\n", hxOffset);
}

String buildDataBody() {
  float t = NAN, rh = NAN, w = NAN;
  uint8_t flags = 0;
  if (readSHT(t, rh)) flags |= 0x01;
  if (readWeight(w))  flags |= 0x02;

  String b = "D,";
  b += NODE_ID; b += ",";
  b += hex4(bootId); b += ",";
  b += String(seq); b += ",";
  b += String(millis()); b += ",";
  b += (flags & 0x01) ? String(t, 2)  : String("NA"); b += ",";
  b += (flags & 0x01) ? String(rh, 2) : String("NA"); b += ",";
  b += (flags & 0x02) ? String(w, 1)  : String("NA"); b += ",";
  b += String(flags);
  return b;
}

// ================= link handling =================
void handleLinkLine(const String& line) {
  String body;
  int r = checkFrame(line, body);
  if (r != 0) {
    Serial.printf("RX bad frame from B (%s) -> ignored: %s\n",
                  r == 1 ? "format" : "checksum", line.c_str());
    return;
  }
  String f[4];
  int n = splitCSV(body, f, 4);
  if (n != 3 || f[0] != "K" || f[1].length() != 1 || f[1][0] != NODE_ID) {
    Serial.printf("RX unknown packet: %s\n", line.c_str());
    return;
  }

  if (f[2] == "H") {
    if (state == HELLO_WAIT) {
      Serial.println("<<< ACK for HELLO -> link OK, starting data");
      state = RUN;
      lastSend = millis() - SEND_INTERVAL_MS;   // send first data now
    } else {
      Serial.println("<<< ACK for HELLO");
    }
    return;
  }

  uint32_t ackSeq = (uint32_t)f[2].toInt();
  if (awaitingAck && ackSeq == seq) {
    statAcked++;
    Serial.printf("<<< ACK seq %lu (try %d, %lu ms)\n", seq, tries, millis() - sentAt);
    awaitingAck = false;
    seq++;
  } else {
    Serial.printf("<<< ACK seq %lu ignored (old/unexpected)\n", ackSeq);
  }
}

// ================= commands =================
void printHelp() {
  Serial.println("Commands: c = corrupt next checksum   h = send HELLO   t = tare scale (EMPTY)");
  Serial.println("          p = stats   ? = help");
}

void printStats() {
  Serial.printf("Node %c boot %s | state=%s | sent=%lu acked=%lu retries=%lu lost=%lu | next seq=%lu\n",
                NODE_ID, hex4(bootId).c_str(), state == RUN ? "RUN" : "HELLO_WAIT",
                statSent, statAcked, statRetries, statLost, seq);
  Serial.printf("Scale: offset=%ld factor=%.4f %s\n", hxOffset, hxFactor,
                hxFactor == 0 ? "[NOT calibrated -> weight sent as NA]" : "");
}

void handleCommand(String cmd) {
  cmd.trim();
  if (cmd.length() == 0) return;
  switch (tolower(cmd[0])) {
    case 'c': corruptNext = true; Serial.println("Next DATA packet will have a WRONG checksum"); break;
    case 'h': sendFrame(String("H,") + NODE_ID + "," + hex4(bootId)); Serial.println(">>> HELLO sent"); break;
    case 't': doTare(); break;
    case 'p': printStats(); break;
    case '?': case 'h' + 100: printHelp(); break;
    default: printHelp();
  }
}

// ================= main =================
void setup() {
  Serial.begin(115200);
  delay(500);
  Link.begin(UART_BAUD, SERIAL_8N1, UART_RX, UART_TX);

  Wire.begin(SDA_PIN, SCL_PIN);
  Wire.setClock(100000);
  startSHT();

  hx.begin(HX_DT, HX_SCK);
  prefs.begin("scale", true);                 // calibration saved in step 4
  hxOffset = prefs.getLong("offset", 0);
  hxFactor = prefs.getFloat("factor", 0.0f);
  prefs.end();

  bootId = (uint16_t)(esp_random() & 0xFFFF);

  Serial.println();
  Serial.println("=== NODE_A Step 11: UART link to Gateway B ===");
  Serial.printf("SHT31: %s | Scale factor: %.4f | boot id %s\n",
                sht ? "found" : "NOT found", hxFactor, hex4(bootId).c_str());
  printHelp();
}

void loop() {
  if (Serial.available()) handleCommand(Serial.readStringUntil('\n'));

  String line;
  if (readLine(Link, rxBuf, line)) handleLinkLine(line);

  uint32_t now = millis();

  // ---- phase 1: HELLO until B answers ----
  if (state == HELLO_WAIT) {
    if (now - lastHello >= HELLO_INTERVAL_MS) {
      lastHello = now;
      sendFrame(String("H,") + NODE_ID + "," + hex4(bootId));
      Serial.println(">>> HELLO sent, waiting for ACK from B...");
    }
    return;
  }

  // ---- phase 2: data with ACK / retry ----
  if (awaitingAck && now - sentAt >= ACK_TIMEOUT_MS) {
    if (tries < MAX_TRIES) {
      tries++;
      statRetries++;
      sendFrame(pending);                     // same seq, correct checksum
      sentAt = millis();
      Serial.printf("!!! no ACK -> RETRY seq %lu (try %d/%d)\n", seq, tries, MAX_TRIES);
    } else {
      statLost++;
      Serial.printf("XXX seq %lu LOST after %d tries\n", seq, MAX_TRIES);
      awaitingAck = false;
      seq++;
    }
  }

  if (!awaitingAck && now - lastSend >= SEND_INTERVAL_MS) {
    lastSend = now;
    pending = buildDataBody();
    tries = 1;
    statSent++;
    bool bad = corruptNext;
    corruptNext = false;
    sendFrame(pending, bad);
    sentAt = millis();
    awaitingAck = true;
    Serial.printf(">>> DATA seq %lu%s: %s\n", seq, bad ? " (CORRUPTED checksum)" : "", pending.c_str());
  }
}