# AI-Assisted Laundry Drying Station

Embedded Systems final project (CEDT, Chulalongkorn University), team สามหัวหอก.

A fan-driven drying station that weighs the clothes while they dry, decides how fast the fan should run so the clothes are dry by a target time with the least energy, and switches itself off when the clothes stop losing water.

| Student ID | Name | Role |
| --- | --- | --- |
| 6833040521 | ชยพล ชัมพูนทะ | System Architect & Integration, Gateway & Cloud |
| 6833209321 | ภวัต ลิลาพันธิสิทธิ | UI/UX & Dashboard, AI development |
| 6833163021 | ปรีณวัจน์ จันทร์ยัง | Sensor Node, Project Manager & Test Lead |

## How it fits together

```
Board A (sensor node)  --UART2 + ACK-->  Board B (gateway, control)  --HTTPS-->  Cloud (Render + MongoDB)  <--HTTPS--  Dashboard
 SHT31, load cell/HX711                   BH1750, INA219, water probe,            Express API, AI decision,           live values,
                                          Stop button, relay, PWM fan             runs, events, email alerts          commands
```

All safety logic (Stop button, leak fault, over-current, fan to 30 % when the cloud is unreachable for 90 s) runs on Board B, so the station stays safe without the internet.

## Folders

| Folder | What is in it |
| --- | --- |
| `node/` | Board A firmware (`node.ino`): SHT31 + HX711, framed UART with ACK and retry, tare stored in flash |
| `gateway/` | Board B firmware (`gateway.ino`): FreeRTOS tasks, Stop ISR, fan control, 300-reading buffer, HTTPS upload |
| `cloud/` | Node.js + Express server (`server.js`), AI decision, trained model (`model.json`), dashboard in `public/` |
| `ml/` | Data cleaning (`clean_data.py`), model training (`train_model.py`), run data and plots |
| `docs/` | Interface spec (`interface-spec.md`) and test results (`test-results.md`) |

## Running it

1. **Secrets.** Copy `gateway/secrets.example.h` to `gateway/secrets.h` and `cloud/.env.example` to `cloud/.env`, then fill them in. Both real files are in `.gitignore`; never commit them.
2. **Firmware.** Open `node/node.ino` and `gateway/gateway.ino` in the Arduino IDE with the ESP32 core, install the libraries below, and flash each board.
3. **Server.** In `cloud/`, run `npm install` and `npm start`. The dashboard is served at `/`.
4. **Model.** In `ml/`, run `python clean_data.py` and then `python train_model.py`; copy the result into `cloud/model.json`.

## Libraries and services used

| Part | Library or service | Author / source |
| --- | --- | --- |
| Firmware | Arduino-ESP32 core (includes FreeRTOS, WiFi, WiFiClientSecure, HTTPClient, Preferences, Wire) | Espressif Systems |
| Firmware | SHT85 (used for the SHT31) | Rob Tillaart, https://github.com/RobTillaart/SHT85 |
| Firmware | HX711 | Bogdan Necula, https://github.com/bogde/HX711 |
| Server | Express, MongoDB Node.js driver, cors, dotenv | npm packages listed in `cloud/package.json` |
| Server | Brevo transactional email API | https://www.brevo.com |
| Dashboard | Chart.js | https://www.chartjs.org |
| ML | NumPy, Matplotlib | https://numpy.org, https://matplotlib.org |
| Hosting | Render, MongoDB Atlas | https://render.com, https://www.mongodb.com/atlas |

Fan power figures used for the energy estimate come from the ARCTIC P12 PRO PST datasheet: https://www.arctic.de/p12-pro-pst/

## Use of AI tools

We used AI assistants during this project. Every piece of AI-drafted code or text was read, changed where needed, and tested on the real hardware by the team before we used it. All measured results in this repository come from our own logs and CSV files.

| Tool | What we used it for |
| --- | --- |
| Claude (claude.ai and Claude Code) | Help designing the UART protocol and the FreeRTOS task layout; debugging (UART on boot-strap pins, noisy Stop interrupt, load-cell scale factor); reviewing the server code; analysing the AI test runs; drafting slides, the report and presentation notes |
| ChatGPT | Early advice on wiring and choosing parts |

<!-- Each member: add or correct the parts where you used AI so this list matches what you actually did. -->
