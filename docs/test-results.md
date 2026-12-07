# Test results

Tests run on the real boards. "How" says how each number was measured so it can be repeated.
Fill the `[ ]` cells from today's runs before submitting.

## Safety and control

| # | Test | How | Expected | Result |
| --- | --- | --- | --- | --- |
| 1 | Stop button cuts the fan | Press Stop while running; gateway logs the time from the interrupt to the relay write | < 200 ms | **0.1–0.3 ms** (Serial: `stop->relay OFF`) |
| 2 | Water leak | Touch the water probe while idle and while running | Fan off, fault latched, `leak` event + email | Pass: `WATER LEAK -> OFF`, `stop->relay OFF: 0.1 ms`, event at 12:19:59 |
| 3 | Fault needs a person to clear it | After a leak, dry the probe, type `reset` | Fan stays off until `reset` | Pass |
| 4 | Board A unplugged | Remove the UART wires | `NODE A TIMEOUT` after 6 s, fan off | Pass |
| 5 | Over-current | Fan current above 700 mA for 3 readings | Fan off, `OVER-CURRENT` fault | Pass: tripped 18:52:53 on 7 Dec (3 s after a reboot), fan off until reset |
| 6 | Commands expire | Send a command while the gateway is offline | Gateway reports `expired`, not applied | Pass (dashboard command log) |

## Link and cloud

| # | Test | How | Expected | Result |
| --- | --- | --- | --- | --- |
| 7 | UART delivery A → B | Board A `p`: sent / acked / retries / lost | 0 lost | **290 / 290 / 0 / 0** (one session) |
| 8 | Bad checksum | Board A `c`, watch Board B | Frame dropped, A resends | Pass: B dropped seq 74 (bad checksum), A resent on try 2, ACK in 10 ms |
| 9 | Cloud delivery | Gateway `p`: posts ok / fail, server inserted | ≥ 99 % | 348 ok / 2 fail = 99.4% (server: 356 inserted, 4 duplicates, 0 rejected) |
| 10 | Wi-Fi lost | Turn the hotspot off for ~3 min | Readings buffered, sent later; `wifi_lost` / `wifi_restored` events | Pass: `wifi_restored {"offline_s":204}`, no readings lost |
| 11 | Dashboard → fan | Press a speed; time from "sent" to "applied" | < 5 s | ~1.5 s (4 commands: 1, 2, 2, 1 s) |
| 12 | Email alerts | Send test email; trigger leak / Stop | Email within a minute | Pass (gateway restart emails at 14:12 and 14:22) |

## Sensors

| # | Test | How | Result |
| --- | --- | --- | --- |
| 13 | Weight noise | Empty hanger, 1 min, standard deviation after cleaning | **0.84 g** (`--check`) |
| 14 | Weight glitches | Readings removed by the cleaning step | **0.2 %** (`--check`) |
| 15 | Weight accuracy | Known masses vs kitchen scale | [ ] g |

## Problems found and fixed

| Problem | Cause | Fix |
| --- | --- | --- |
| Gateway would not boot | UART wires on boot-strap pins | Moved to UART2 (GPIO 16/17) |
| Weight about 35 % of real | Load-cell calibration | `WEIGHT_SCALE` 2.8615 in the cloud; Zero scale button |
| INA219 drops out when the fan switches | I2C noise | INA219 no longer stops the fan; fan power from the ARCTIC datasheet |
| Random gateway resets with the fan on | Power and noise after rewiring | Not fully fixed: interrupt-watchdog resets (reason 5) with the fan on; Board B counted 9,144 noise edges on the Stop line (GPIO 27), which points to fan noise on that wire. The fault latch keeps it safe. Planned fix: 100 nF on GPIO 27, fan wiring kept apart. |