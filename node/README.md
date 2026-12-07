# Board A — sensor node

ESP32 that reads the air and the laundry weight and sends them to Board B over a wired UART link.

## Hardware

| Part | Board A pin | Notes |
| --- | --- | --- |
| SHT31 (temperature, humidity) | SDA 21, SCL 22 | I2C address 0x44 or 0x45 (found at start-up) |
| Load cell + HX711 | DT 32, SCK 33 | HX711 VCC to 3V3. Load cell: red E+, black E−, white A−, green A+ |
| UART2 to Board B | TX 17 → B RX 16, RX 16 ← B TX 17 | 115200 8N1, **GND shared**, no 3V3/5V between boards |

Libraries: SHT85 (Rob Tillaart), HX711 Arduino Library (Bogdan Necula).

## What it sends

Every 2 s, one frame:

```
$D,A,<boot>,<seq>,<uptime_ms>,<temp_C>,<rh_%>,<weight_g>,<flags>*CS
```

- `flags` bit 0 = SHT31 valid, bit 1 = weight valid. An invalid value is sent as `NA`, never as 0.
- `CS` = XOR of the characters between `$` and `*`, two hex digits.
- `boot` is a random id per start-up, so Board B and the cloud can tell a restart from a lost frame.

## Reliability

- Board B answers every frame with `$K,A,<seq>*CS`. No ACK within **300 ms** → resend, up to **3 tries**.
- At start-up Board A sends `HELLO` once a second until Board B answers, then starts sending data.
- Duplicate frames (a resend after a lost ACK) are acknowledged but stored only once by Board B.

## Serial Monitor (115200, New Line)

| Command | What it does |
| --- | --- |
| `t` | tare: the current load becomes 0 (hanger must be empty) |
| `k <grams>` | calibrate with a known weight hanging, after `t` |
| `w` | show the weight now |
| `p` | link statistics (sent / acked / retries / lost) and scale calibration |
| `c` | corrupt the next frame's checksum (tests Board B's checksum check) |
| `h` | send HELLO |
| `?` | help |

Tare and calibration are saved in flash and survive restarts. In the final system the cloud also
applies a scale factor (`WEIGHT_SCALE`) and the dashboard's **Zero scale** button, so `k` is not needed day to day.
