# ml/ — data cleaning and the drying model (Pawat)

The AI picks the fan speed (50 / 75 / 100 %) that dries the laundry in time with the least fan energy.
This folder turns the drying runs stored in the cloud into that model.

```
MongoDB ──(cloud API)──> ml/data/<run>.csv ──clean_data.py──> per-minute data ──train_model.py──> cloud/model.json
                                                                                                        │
gateway <──── fan command (pwm_pct) in the reply to POST /api/readings <──── server.js aiDecide() ◄─────┘
```

| File | What it is |
|---|---|
| `clean_data.py` | Cleans one or more run CSVs: duplicates, leaks, sensor dropouts, weight spikes, fan off / spin-up / settling, wind offset. Writes per-minute data, a report and plots. |
| `train_model.py` | Downloads runs, cleans them with `clean_data.py`, grid-searches the model, tests it, writes `model.json`. |
| `data/` | Raw run CSVs from the API, `runs.json` (run list), `clean/<run>_minutes.csv` (what the model learns from). |
| `plots/` | `clean_<run>.png` (cleaning) and `<run>.png` (model vs. actual on a run it never saw). |

## How to run

From the repo folder (Python 3 with `numpy` and `matplotlib`):

```
pip install numpy matplotlib
python ml/train_model.py --check --runs run-2026-12-07-d run-2026-12-07-e run-2026-12-07-f
python ml/train_model.py --runs run-2026-12-07-d run-2026-12-07-e run-2026-12-07-f --plot --out cloud/model.json
```

- `--check`: only clean and check the runs (OK / WARN / BAD), save plots; no training.
- `--offline`: reuse the CSVs already in `ml/data/` instead of downloading.
- `--no-search`: skip the grid search (all 4 inputs, plain least squares).
- `--wind 50=0.3,75=1.55,100=3.1`: set the wind offsets by hand instead of measuring them.
- `python ml/clean_data.py <csv files or run ids> --plot` runs the cleaning on its own.

No key is needed: the run list and run CSVs are public read-only API routes.

## Data used

Three fixed-speed runs with the same small cotton cloth on 7 Dec 2026. Earlier runs were left out
(too noisy or test runs).

| Run | Fan | Dry weight (weighed) | Water at start | Clean minutes | Weight noise after cleaning | Check |
|---|---|---|---|---|---|---|
| run-2026-12-07-f | 50 % | 5.7 g | 4.3 g | 24 | 0.26 g | WARN: small amount of water |
| run-2026-12-07-e | 75 % | 5.4 g | 4.9 g | 17 | 0.34 g | WARN: small amount of water |
| run-2026-12-07-d | 100 % | 5.4 g | 4.6 g | 12 | 0.56 g | WARN: small amount of water, short run |

## Cleaning (`clean_data.py`)

Rule: **weight is what the model learns, so a bad weight is never filled in, only dropped.**
Temperature and humidity change slowly, so a missing value is filled from the minute before.

| Column | Problem seen in the data | What the script does |
|---|---|---|
| `weight_g` | HX711 spikes (23.1 g, 20.6 g in a ~4 g signal) | Hampel filter: drop a reading further than max(3 g, 5 × noise) from the median of the ~1 minute around it |
| `weight_g` | Wind from the fan pushes on the cloth (see below) | Drop the first 60 s after every fan start / stop / speed change; correct the offset |
| `weight_g` | Fan "on" but the wind reached the cloth ~100 s late (run d) | Detect the wind step in the weight; drop the readings before it |
| `weight_g` | `flags` bit 1 = 0, empty | Drop the row |
| `temp_c`, `rh` | Empty when the SHT31 dropped out (`flags` = 6) | Blank, then per-minute median; whole minute missing → value of the minute before |
| `temp_c`, `rh` | Out of range / jumps | Blank if outside 0–60 °C / 0–100 %, or a jump > 2 °C / 5 %RH within 10 s |
| `fan_v`, `fan_ma` | INA219: 0.03 V while the fan runs on 12 V, 16.51 V, −3174 mA | Not used. Fan power comes from the ARCTIC P12 PRO datasheet |
| `lux`, `fan_rpm` | 27519 lux glitches; tach disabled (empty) | Not used |
| `fan_on` | Fan off for ~10 s mid-run (gateway reboot) | Drop fan-off rows (used only to measure the wind offset) |
| `ts`, `seq` | Out of order (seq 1242 before 1241), duplicates | Sort by time, drop a repeated seq within 10 s |

Then one row per minute: median weight (a minute with < 10 good readings is left empty), median temp / rh.

Rows dropped per reason:

| Run | Rows in | Kept | Fan off | Fan spin-up | Fan settling | Weight spike |
|---|---|---|---|---|---|---|
| f (50 %) | 741 | 671 | 8 | 0 | 62 | 0 |
| e (75 %) | 512 | 441 | 7 | 0 | 63 | 1 |
| d (100 %) | 369 | 247 | 8 | 50 | 61 | 3 |

### Finding: the fan's wind makes the scale read low

When the fan blows, the air pushes on the hanging cloth and the load cell reads less. Each run had one short
fan stop (a gateway reboot) at the same speed, so the offset can be measured directly:
weight with the fan off minus the weight with the fan on just before and after.

| Fan | Fan off | Fan on | Wind offset |
|---|---|---|---|
| 50 % | 8.30 g | 8.00 g | 0.30 g |
| 75 % | 7.40 g | 5.85 g | 1.55 g |
| 100 % | 8.65 g | 5.55 g | 3.10 g |

Check against the dry weights (weighed with the fan off): without the correction the runs end **below**
the dry cloth, which is impossible; with it they end at about the dry weight.

| Run | Dry weight | Last clean weight | Water left (raw) | Water left (wind-corrected) |
|---|---|---|---|---|
| d (100 %) | 5.4 g | 3.4 g | −2.0 g | +1.1 g |
| e (75 %) | 5.4 g | 4.3 g | −1.1 g | +0.45 g |
| f (50 %) | 5.7 g | 5.4 g | −0.3 g | 0.0 g |

So the model uses **water left = clean weight + wind offset of the fan level − dry weight**.
The offsets are saved in `cloud/model.json` (`wind_offset_g`).

### Reading the cleaning plots (`plots/clean_<run>.png`)

- Grey dots: readings that were kept.
- Coloured crosses: dropped readings, the colour says why (fan off, spin-up, settling, spike).
- Dotted orange lines: fan changes (start, stop, reboot).
- Solid green line: clean per-minute weight. Dashed green line: the same plus the wind offset.

![cleaning, run d](plots/clean_run-2026-12-07-d.png)

## Model (`train_model.py`)

The model predicts the **drying rate** (grams of water lost per minute) from the current conditions:

```
rate = b0 + b1·pwm_pct + b2·water_left_g + b3·rh + b4·temp_c      (any subset that keeps pwm_pct)
```

The rate at each minute is minus the slope of the weight over the 5 minutes around it. The server turns a
rate into a drying time by stepping minute by minute (the rate falls as the water goes), for every fan
level, and multiplies by the fan power to get the energy.

### Grid search

- Inputs: every subset of {water_left_g, rh, temp_c} together with pwm_pct (the AI needs pwm_pct to tell
  the levels apart): 8 sets.
- Ridge strength alpha: 0, 0.01, 0.03, 0.1, 0.3, 1, 3 (inputs standardised first): 7 values.
- 56 settings, each scored with **leave-one-run-out**: train on two runs, predict the drying time of the
  third, repeat for all three. Lowest mean |drying-time error| wins (ties: rate error, fewer inputs, more ridge).
- **Physics check**: more fan, more water, warmer air → faster; more humid air → slower. A setting whose
  final fit breaks one of these signs is rejected (10 of 56).

The best raw score, `pwm + rh + temp` at 12.7 %, was rejected: it said *warmer air dries slower*.
Humidity and temperature hardly changed (58–61 %RH, 32.7–33.4 °C), so the fit used them to recognise
which run it was looking at instead of learning their real effect: overfitting with only three runs.

Top settings that pass the check:

| Inputs | alpha | Mean \|time error\| | Rate error (g/min) |
|---|---|---|---|
| **pwm + water_left + temp** | **0.01** | **14.9 %** | **0.065** |
| pwm + water_left + temp | 0 | 14.9 % | 0.065 |
| pwm + water_left + rh | 0.1 | 14.9 % | 0.066 |
| pwm + rh | 0 | 15.3 % | 0.069 |
| pwm + water_left | 0–0.1 | 16.6 % | 0.067 |

### Result

```
rate (g/min) = −0.2667 + 0.00086·pwm_pct + 0.01417·water_left_g + 0.01214·temp_c
```

Leave-one-run-out test (each run predicted by a model that never saw it):

| Run | Fan | Rate error | Actual | Predicted | Time error |
|---|---|---|---|---|---|
| f | 50 % | 0.058 g/min | 20 min | 17 min | −15.0 % |
| e | 75 % | 0.047 g/min | 13 min | 15 min | +15.4 % |
| d | 100 % | 0.091 g/min | 7 min | 8 min | +14.3 % |
| **Mean** | | **0.065 g/min** | | | **14.9 %** |

Example decision (2.1 g of water left, average room), the same calculation the server makes:

| Fan | Rate | Time to dry | Power (datasheet) | Energy |
|---|---|---|---|---|
| 50 % | 0.206 g/min | 11 min | 0.96 W | 10.6 Wmin |
| 75 % | 0.228 g/min | 10 min | 1.845 W | 18.4 Wmin |
| 100 % | 0.249 g/min | 9 min | 3.342 W | 30.1 Wmin |

With no deadline the AI picks 50 %: 2 minutes slower than 100 % for about a third of the energy.
With a tight deadline it moves up to the cheapest level that still finishes in time.

### Reading the model plots (`plots/<run>.png`)

Blue: actual water left (clean, wind-corrected). Orange dashed: the model's prediction from the first
minute on, **trained without this run**. The gap at the end is the drying-time error in the table.

![model vs actual, run e](plots/run-2026-12-07-e.png)

## How the server uses the model

1. The gateway posts readings every ~2 s; `server.js` stores them in MongoDB and calls `keepRunSpeed()`.
2. During an AI run, `aiDecide()` reads `cloud/model.json` (loaded at start-up), computes water left,
   simulates every fan level minute by minute and picks the least-energy level that finishes in time.
3. The command (`pwm_pct`) goes back to the gateway in the reply to its next `POST /api/readings`;
   the gateway applies it and sends an ACK. Commands expire after 30 s and are renewed.
4. When the weight stops falling (< 1 g in 10 min, run ≥ 20 min) the server ends the run and emails.

`model.json` stays in the format the server already reads (`features`, `intercept`, `coef`, …).
New fields (`ridge_alpha`, `wind_offset_g`, `grid_search`, `cleaning`) are ignored by the server.

## Limitations

- **Three runs, one fan level each, 40 usable minutes** (run d only 7). Leaving out the 50 % or 100 %
  run means predicting outside the levels the model saw.
- **Very little water**: 4.3–4.9 g, with 0.26–0.56 g of reading noise. Bigger or wetter garments
  would give cleaner curves.
- **Each wind offset comes from one fan stop.** More stops (or a planned off/on test) would make them firmer.
- **Humidity and temperature barely changed**, so their effect is not really learned (see the grid search).
- **The dry weight could not be estimated from the curve** (the server's no-weighing mode): the runs are
  too short for the curve to bend. For an AI run, type in the dry weight; otherwise the server stays in its
  75 % learning phase.
- The server computes water left from the raw weight. With a dry weight typed in (weighed fan-off) it sees
  `wind_offset_g` less water than the model did, so near the end it may think the cloth is drier than it is.

## Suggested next steps

- `server.js`: use the 30 s median weight (`latestWeight()`) in `aiDecide()` instead of the single latest
  reading, so one HX711 spike can't change the fan speed.
- `server.js`: add `wind_offset_g[pwm]` to the weight when the dry weight was typed in.
- Collect more runs: each level more than once, a bigger towel, different times of day (humidity / temperature).
- Fix the INA219 wiring so real fan power can replace the datasheet values.
