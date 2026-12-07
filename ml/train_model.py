"""
Train the drying-rate model for the Laundry Drying Station.

What it does
  1. Downloads every finished drying run (details + readings CSV) from the cloud API.
  2. Turns each run into one row per minute: water left, fan PWM, humidity, temperature,
     fan power, and the drying RATE (grams of water lost per minute).
  3. Fits a small linear model:  rate = b0 + b1*pwm + b2*water_left + b3*rh + b4*temp
  4. Tests it honestly with leave-one-run-out: train on all runs except one, predict the
     run it never saw, repeat for every run. Reports rate error and drying-time error.
  5. Trains the final model on all runs and writes ml/model.json.
  6. Checks the dry-weight estimate used in real use (no dry weighing): fits
     weight = dry + A*exp(-k*t) to each run's curve using the first 15 / 20 / 30 minutes
     and the whole run, and compares the estimate with the dry weight you measured.

How the server uses model.json (AI runs)
  Every ~20 s it tries each fan level the model was trained on, predicts
  minutes_left = water_left / rate and energy = fan_power * minutes_left,
  and picks the LEAST-ENERGY level that still finishes within the run's target time
  (fastest level if none can; lowest level when nearly dry).

Run (from the repo folder):
  pip install numpy matplotlib
  python ml/train_model.py                 # download runs + train + write ml/model.json
  python ml/train_model.py --offline       # reuse the CSVs already in ml/data/
  python ml/train_model.py --plot          # also save ml/plots/<run>.png (actual vs predicted)
  python ml/train_model.py --check         # ONLY check each run's data quality (+ plots), no training
  python ml/train_model.py --power datasheet   # fan power from ARCTIC's official curve, not the INA219
  Runs with "[skip]" in their notes (start or end notes) are left out of training.
"""
import argparse
import csv
import json
import os
import statistics
import sys
import urllib.request
from datetime import datetime, timezone

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_API = "https://laundry-api-g0l4.onrender.com"
FEATURES = ["pwm_pct", "water_left_g", "rh", "temp_c"]   # model inputs, in this order
SKIP_FIRST_MIN = 3        # first minutes: shirt still dripping / settling on the hanger
RATE_WINDOW_MIN = 2       # rate at minute i uses minutes i-2 .. i+2
SPIKE_WINDOW = 31         # readings (~1 min) for the rolling median used to find glitches
SPIKE_MIN_G = 3.0         # a reading further than max(3 g, 5 x noise) from the rolling median is a glitch
# ARCTIC P12 PRO, official PWM curve at 12.0 V (ARCTIC test report 20241231, power in W by PWM %).
# Used for fan power when the INA219 is not fitted or its readings are missing (--power datasheet forces it).
P12_PRO_W = {5: 0.216, 10: 0.264, 15: 0.312, 20: 0.372, 25: 0.444, 30: 0.528, 35: 0.588, 40: 0.719,
             45: 0.816, 50: 0.960, 55: 1.104, 60: 1.259, 65: 1.451, 70: 1.653, 75: 1.845, 80: 2.074,
             85: 2.348, 90: 2.648, 95: 3.055, 100: 3.342}
NOMINAL_FAN_V = 12.0      # used when the INA219 voltage reading is clearly wrong (< 5 V)
STABLE_WINDOW_MIN, STABLE_DROP_G, STABLE_MIN_RUN_MIN = 10, 1.0, 20   # same "dry" rule as the server
MIN_RATE_GPM = 0.05       # never predict slower than this (avoids dividing by ~0)
DRY_THRESHOLD_PCT = 2.0   # "dry" = water left below 2 % of the dry weight


# ------------------------------------------------------------------ download
def fetch(url, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": "laundry-ml"})
    with urllib.request.urlopen(req, timeout=timeout) as r:   # Render free plan may take ~50 s to wake
        return r.read()


def download(api, data_dir):
    os.makedirs(data_dir, exist_ok=True)
    print(f"Downloading run list from {api}/api/runs (first call can take ~1 min) ...")
    runs = json.loads(fetch(f"{api}/api/runs?device_id=gw-01&limit=200"))
    with open(os.path.join(data_dir, "runs.json"), "w", encoding="utf-8") as f:
        json.dump(runs, f, indent=1)
    for r in runs:
        if not r.get("end"):
            print(f"  skip {r['run_id']}: still running")
            continue
        path = os.path.join(data_dir, f"{r['run_id']}.csv")
        with open(path, "wb") as f:
            f.write(fetch(f"{api}/api/runs/{r['run_id']}/readings.csv"))
        print(f"  saved {r['run_id']}.csv ({r.get('readings', '?')} readings, mode {r['mode']})")
    return runs


# ------------------------------------------------------------------ prepare
def num(v):
    try:
        return float(v) if v not in ("", None) else None
    except ValueError:
        return None


def clean_weights(rows):
    """Remove single-reading weight glitches (HX711 bit errors, electrical noise from the fan wiring).
    Each reading is compared with the median of the ~1 minute around it; readings far from it are dropped.
    Returns (kept rows, number removed, noise in g after cleaning)."""
    w = [r[1] for r in rows]
    n, h = len(w), SPIKE_WINDOW // 2
    roll = [statistics.median(w[max(0, i - h):i + h + 1]) for i in range(n)]
    resid = [w[i] - roll[i] for i in range(n)]
    mad = statistics.median(abs(x) for x in resid) * 1.4826 if n else 0.0
    limit = max(SPIKE_MIN_G, 5 * mad)
    kept = [rows[i] for i in range(n) if abs(resid[i]) <= limit]
    k_resid = [resid[i] for i in range(n) if abs(resid[i]) <= limit]
    noise = statistics.pstdev(k_resid) if len(k_resid) > 1 else 0.0
    return kept, n - len(kept), noise


def per_minute(run, data_dir, quality=None):
    """One dict per minute of the run, with the drying rate. Fills `quality` (dict) if given."""
    path = os.path.join(data_dir, f"{run['run_id']}.csv")
    q = quality if quality is not None else {}
    if not os.path.exists(path):
        q.update(status="BAD", problems=["CSV file missing"])
        return []
    dry = float(run["dry_weight_g"])
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            w = num(r["weight_g"])
            if w is None or r.get("leak") == "true" or r.get("fan_on") == "false":
                continue
            ts = datetime.fromisoformat(r["ts"].replace("Z", "+00:00"))
            fan_w = None
            # INA219 on the fan's negative side reads ~0 V: fall back to the adapter's nominal 12 V
            if num(r["fan_v"]) is not None and num(r["fan_ma"]) is not None:
                v = num(r["fan_v"])
                fan_w = (v if v >= 5 else NOMINAL_FAN_V) * num(r["fan_ma"]) / 1000.0
            rows.append((ts, w, num(r["pwm_pct"]), num(r["rh"]), num(r["temp_c"]), fan_w))
    q.update(readings=len(rows))
    if len(rows) < 60:
        q.update(status="BAD", problems=[f"only {len(rows)} usable readings"])
        return []
    rows, removed, noise = clean_weights(rows)
    q.update(glitches=removed, glitch_pct=round(100 * removed / max(1, q["readings"]), 1), noise_g=round(noise, 2))

    t0 = rows[0][0]
    buckets = {}
    for ts, *vals in rows:
        buckets.setdefault(int((ts - t0).total_seconds() // 60), []).append(vals)

    def mean(vals, i):          # fan current comes in pulses: energy needs the average, not the median
        v = [x[i] for x in vals if x[i] is not None]
        return statistics.fmean(v) if v else None

    def med(vals, i):
        v = [x[i] for x in vals if x[i] is not None]
        return statistics.median(v) if v else None

    minutes = []
    for m in sorted(buckets):
        b = buckets[m]
        minutes.append({"minute": m, "weight": med(b, 0), "pwm_pct": med(b, 1),
                        "rh": med(b, 2), "temp_c": med(b, 3), "fan_w": mean(b, 4)})
    # A run left on after the shirt was dry (e.g. overnight) would add hours of flat weight and
    # make "actual drying time" wrong: cut it where the weight stopped falling (server's rule)
    for i, x in enumerate(minutes):
        m = x["minute"]
        if m < STABLE_MIN_RUN_MIN:
            continue
        before = [y["weight"] for y in minutes if m - STABLE_WINDOW_MIN - 1 <= y["minute"] <= m - STABLE_WINDOW_MIN + 1]
        now = [y["weight"] for y in minutes if m - 1 <= y["minute"] <= m]
        if before and now and statistics.mean(before) - statistics.mean(now) < STABLE_DROP_G:
            if len(minutes) - i > 10:
                print(f"  {run['run_id']}: weight stable from minute {m} -> using minutes 0-{m} "
                      f"(dropped {len(minutes) - i - 1} flat minutes)")
            minutes = minutes[:i + 1]
            q["dry_at_min"] = m
            break
    by_min = {x["minute"]: x for x in minutes}
    q["minutes"] = minutes[-1]["minute"] if minutes else 0
    q["water_start_g"] = round(minutes[0]["weight"] - dry, 1) if minutes else None
    tail = [x["weight"] for x in minutes if x["minute"] >= q["minutes"] - 10]
    q["last10_drop_g"] = round(tail[0] - tail[-1], 1) if len(tail) > 1 else None

    out = []
    k = RATE_WINDOW_MIN
    for x in minutes:
        m = x["minute"]
        if m < SKIP_FIRST_MIN or (m - k) not in by_min or (m + k) not in by_min:
            continue
        rate = (by_min[m - k]["weight"] - by_min[m + k]["weight"]) / (2 * k)   # g lost per minute
        if x["pwm_pct"] is None:
            continue
        out.append({**x, "run_id": run["run_id"], "water_left_g": x["weight"] - dry, "rate_gpm": rate})
    judge_quality(q)
    return out if q["status"] != "BAD" else []


def fit_dry_curve(series, skip_min=3, min_points=10):
    """Same fit as the server: weight = dry + A*exp(-k*m). Returns dry estimate in g, or None."""
    pts = [(m, w) for m, w in series if m >= skip_min]
    if len(pts) < min_points:
        return None
    m = np.array([p[0] for p in pts], dtype=float)
    w = np.array([p[1] for p in pts], dtype=float)
    best = None
    for i in range(81):
        k = 0.002 * 250 ** (i / 80)
        x = np.exp(-k * m)
        A_mat = np.vstack([np.ones_like(x), x]).T
        (D, A), *_ = np.linalg.lstsq(A_mat, w, rcond=None)
        if A <= 0:
            continue
        sse = float(np.sum((w - (D + A * x)) ** 2))
        if best is None or sse < best[0]:
            best = (sse, i, D)
    if best is None:
        return None
    D, first, last = best[2], w[0], w[-1]
    progress = (first - last) / (first - D) if first > D else 0
    if best[1] == 0 or not (0 < D <= last) or not (first / 3 <= D <= first / 1.15) or progress < 0.35:
        return None      # curve hasn't bent enough yet: the server keeps learning instead of guessing
    return float(D)


def dry_fit_test(per_run):
    """Estimated vs measured dry weight, using the first N minutes of each run."""
    cut = [15, 20, 30, 45, None]
    print("\nDry weight from the drying curve (what real use does — no dry weighing):")
    print(f"  {'run':<20} {'measured':>9} " + " ".join(f"{('@' + str(c) + ' min') if c else 'whole run':>10}" for c in cut))
    rows, errs = [], {c: [] for c in cut}
    for rid, (run, pts) in per_run.items():
        series = [(p["minute"], p["weight"]) for p in pts]
        measured = float(run["dry_weight_g"])
        est = {}
        for c in cut:
            part = series if c is None else [x for x in series if x[0] <= c]
            e = fit_dry_curve(part)
            est[c] = e
            if e is not None:
                errs[c].append(e - measured)
        cells = " ".join(f"{(f'{est[c]:.0f} ({est[c] - measured:+.0f})' if est[c] is not None else '—'):>10}" for c in cut)
        first_ok = next((c for c in range(10, int(series[-1][0]) + 1)
                         if fit_dry_curve([x for x in series if x[0] <= c]) is not None), None)
        print(f"  {rid:<20} {measured:>8.0f}g {cells}   trusted from min {first_ok if first_ok else '—'}")
        rows.append({"run_id": rid, "measured_g": measured,
                     "est_g": {("whole" if c is None else f"{c}min"): (round(est[c], 1) if est[c] is not None else None) for c in cut}})
    summary = {}
    for c in cut:
        key = "whole" if c is None else f"{c}min"
        if errs[c]:
            a = np.abs(errs[c])
            summary[key] = {"runs": len(a), "mean_abs_err_g": round(float(a.mean()), 1),
                            "max_abs_err_g": round(float(a.max()), 1)}
            print(f"  using {key:<6}: mean |error| {a.mean():.1f} g, max {a.max():.1f} g ({len(a)} runs)")
    return {"runs": rows, "summary": summary}


MIN_WATER_G = 5.0          # absolute floor for the water in a run
WATER_NOISE_RATIO = 6      # water must be at least this many times the weight noise


def judge_quality(q):
    """OK / WARN / BAD for one run, with reasons. BAD runs are left out of training."""
    bad, warn = [], []
    # Enough water to see the drying curve above the scale noise: at least ~6x the noise (and 5 g).
    # Small cloths (5-10 g dry) pass when soaked well; per-minute averaging cuts the noise ~5x more.
    w = q.get("water_start_g")
    need = max(MIN_WATER_G, round(WATER_NOISE_RATIO * (q.get("noise_g") or 0), 1))
    if w is None or w < need:
        bad.append(f"too little water ({w} g; need >= {need} g = {WATER_NOISE_RATIO}x noise: soak more, wring less)")
    elif w < 20:
        warn.append(f"small amount of water ({w} g): usable, more water gives a cleaner curve")
    if q.get("glitch_pct", 0) > 40:
        bad.append(f"{q['glitch_pct']} % of readings were glitches (check the 12 V / HX711 wiring)")
    elif q.get("glitch_pct", 0) > 10:
        warn.append(f"{q['glitch_pct']} % glitches removed")
    if q.get("noise_g", 0) > 5:
        bad.append(f"weight noise {q['noise_g']} g after cleaning (swinging or electrical noise)")
    elif q.get("noise_g", 0) > 2:
        warn.append(f"weight noise {q['noise_g']} g")
    if q.get("minutes", 0) < 8:
        bad.append(f"only {q.get('minutes', 0)} minutes long")
    elif q.get("minutes", 0) < 15:
        warn.append(f"short run ({q.get('minutes', 0)} min): few points per run")
    if "dry_at_min" not in q and (q.get("last10_drop_g") or 0) > 3:
        warn.append(f"still drying when stopped (lost {q['last10_drop_g']} g in the last 10 min)")
    q["problems"] = q.get("problems", []) + bad + warn
    q["status"] = "BAD" if bad or q.get("status") == "BAD" else ("WARN" if warn else "OK")
    return q


def print_quality(table):
    print("\nData check per run (BAD runs are left out; WARN runs are used):")
    print(f"  {'run':<20} {'mode':<10} {'status':<6} {'water':>7} {'minutes':>8} {'glitches':>9} {'noise':>7}  notes")
    for rid, (run, q) in table.items():
        water = f"{q['water_start_g']:.0f} g" if q.get("water_start_g") is not None else "—"
        print(f"  {rid:<20} {run.get('mode', ''):<10} {q.get('status', '?'):<6} {water:>7} {q.get('minutes', 0):>8} "
              f"{str(q.get('glitch_pct', '—')) + ' %':>9} {str(q.get('noise_g', '—')) + ' g':>7}  "
              f"{'; '.join(q.get('problems', [])) or 'clean'}")


def plot_check(run, data_dir, pts):
    """Raw readings vs the cleaned per-minute weight, to see a run's quality at a glance."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    os.makedirs(os.path.join(HERE, "plots"), exist_ok=True)
    t, w = [], []
    with open(os.path.join(data_dir, f"{run['run_id']}.csv"), newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f) if num(r["weight_g"]) is not None]
    if not rows:
        return
    t0 = datetime.fromisoformat(rows[0]["ts"].replace("Z", "+00:00"))
    for r in rows:
        t.append((datetime.fromisoformat(r["ts"].replace("Z", "+00:00")) - t0).total_seconds() / 60)
        w.append(num(r["weight_g"]))
    plt.figure(figsize=(8, 4))
    plt.plot(t, w, ".", ms=2, alpha=.35, label="raw readings")
    if pts:
        plt.plot([p["minute"] for p in pts], [p["weight"] for p in pts], "-", lw=2, label="cleaned (used)")
        lo, hi = min(p["weight"] for p in pts), max(p["weight"] for p in pts)
        pad = max(5, (hi - lo) * 0.3)
        plt.ylim(lo - pad, hi + pad)
    plt.axhline(float(run["dry_weight_g"]), ls=":", c="gray", label="dry weight")
    plt.xlabel("minutes"); plt.ylabel("weight (g)"); plt.title(f"{run['run_id']} · {run.get('mode', '')}")
    plt.legend(); plt.grid(alpha=.3); plt.tight_layout()
    plt.savefig(os.path.join(HERE, "plots", f"check_{run['run_id']}.png"), dpi=120)
    plt.close()


def matrix(points, fill):
    X = np.array([[p[f] if p[f] is not None else fill[f] for f in FEATURES] for p in points], dtype=float)
    y = np.array([p["rate_gpm"] for p in points], dtype=float)
    return X, y


def fit(points, fill):
    X, y = matrix(points, fill)
    A = np.hstack([np.ones((len(X), 1)), X])
    coef, *_ = np.linalg.lstsq(A, y, rcond=None)
    return float(coef[0]), [float(c) for c in coef[1:]]


def predict(intercept, coef, x):
    return max(MIN_RATE_GPM, intercept + float(np.dot(coef, x)))


def simulate_minutes(intercept, coef, start_water, end_water, pwm, rh, temp):
    """Predicted minutes to go from start_water to end_water at a fixed fan level."""
    water, t = start_water, 0
    while water > end_water and t < 24 * 60:
        water -= predict(intercept, coef, [pwm, water, rh, temp])
        t += 1
    return t


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default=DEFAULT_API)
    ap.add_argument("--data-dir", default=os.path.join(HERE, "data"))
    ap.add_argument("--out", default=os.path.join(HERE, "model.json"))
    ap.add_argument("--offline", action="store_true", help="use CSVs already in --data-dir")
    ap.add_argument("--plot", action="store_true", help="save actual vs predicted plots to ml/plots/")
    ap.add_argument("--power", choices=["auto", "datasheet"], default="auto",
                    help="fan power per level: auto = INA219 if measured, else the ARCTIC datasheet; datasheet = always")
    ap.add_argument("--check", action="store_true",
                    help="only check each run's data quality and save ml/plots/check_<run>.png; no training")
    args = ap.parse_args()

    if args.offline:
        with open(os.path.join(args.data_dir, "runs.json"), encoding="utf-8") as f:
            runs = json.load(f)
    else:
        runs = download(args.api, args.data_dir)

    # Runs whose notes contain "[skip]" (e.g. a test run, something touched the hanger) are left out
    skipped = [r["run_id"] for r in runs if "[skip]" in str(r.get("notes", "")).lower()]
    if skipped:
        print(f"Skipping runs marked [skip]: {', '.join(skipped)}")
    train_runs = [r for r in runs if r.get("end") and str(r.get("mode", "")).startswith("fixed")
                  and r["run_id"] not in skipped]
    per_run, table = {}, {}
    for r in train_runs:
        q = {}
        pts = per_minute(r, args.data_dir, q)
        table[r["run_id"]] = (r, q)
        if pts:
            per_run[r["run_id"]] = (r, pts)
        if args.check:
            try:
                plot_check(r, args.data_dir, pts)
            except ImportError:
                pass
    print_quality(table)
    if args.check:
        print("\nPlots: ml/plots/check_<run>.png (raw dots vs the cleaned line the model uses).")
        return
    if not per_run:
        sys.exit("No usable fixed-speed runs yet. Do some drying runs first.")

    all_pts = [p for _, pts in per_run.values() for p in pts]
    fill = {f: float(np.mean([p[f] for p in all_pts if p[f] is not None] or [0.0])) for f in FEATURES}
    print(f"\n{len(per_run)} runs, {len(all_pts)} usable minutes. Features: {', '.join(FEATURES)}")

    # ---- leave-one-run-out test
    results = []
    if len(per_run) >= 2:
        print("\nLeave-one-run-out test (model never saw the run it predicts):")
        print(f"  {'run':<20} {'fan':>5} {'rate MAE':>10} {'actual min':>11} {'predicted min':>14} {'time error':>11}")
        for rid, (run, pts) in per_run.items():
            others = [p for k, (_, ps) in per_run.items() if k != rid for p in ps]
            b0, b = fit(others, fill)
            X, y = matrix(pts, fill)
            mae = float(np.mean([abs(predict(b0, b, x) - t) for x, t in zip(X, y)]))
            start_w, end_w = pts[0]["water_left_g"], pts[-1]["water_left_g"]
            actual = pts[-1]["minute"] - pts[0]["minute"]
            pwm = statistics.median(p["pwm_pct"] for p in pts)
            pred = simulate_minutes(b0, b, start_w, end_w, pwm, fill["rh"] if pts[0]["rh"] is None else statistics.median(p["rh"] for p in pts if p["rh"] is not None),
                                    fill["temp_c"] if pts[0]["temp_c"] is None else statistics.median(p["temp_c"] for p in pts if p["temp_c"] is not None))
            err = (pred - actual) / actual * 100 if actual else float("nan")
            results.append({"run_id": rid, "pwm_pct": pwm, "rate_mae_gpm": round(mae, 3),
                            "actual_min": actual, "predicted_min": pred, "time_error_pct": round(err, 1)})
            print(f"  {rid:<20} {pwm:>4.0f}% {mae:>9.3f}  {actual:>10}  {pred:>13}  {err:>+9.1f} %")
            if args.plot:
                plot_run(rid, pts, b0, b, pwm, fill)
        print(f"  mean rate error: {np.mean([r['rate_mae_gpm'] for r in results]):.3f} g/min · "
              f"mean |time error|: {np.mean([abs(r['time_error_pct']) for r in results]):.1f} %")
    else:
        print("\nOnly 1 run: skipping the leave-one-run-out test (need 2+).")

    dry_test = dry_fit_test(per_run)

    # ---- final model on all runs
    b0, b = fit(all_pts, fill)
    power = {}
    for p in all_pts:
        if p["fan_w"] is not None:
            power.setdefault(str(int(round(p["pwm_pct"] / 5) * 5)), []).append(p["fan_w"])
    measured_w = {k: round(float(np.mean(v)), 3) for k, v in power.items() if len(v) >= 5}
    levels = sorted({int(round(p["pwm_pct"] / 5) * 5) for p in all_pts})
    power_w, power_src = {}, {}
    for lv in levels:
        k = str(lv)
        if args.power == "auto" and k in measured_w and measured_w[k] > 0.05:
            power_w[k], power_src[k] = measured_w[k], "INA219"
        elif lv in P12_PRO_W:
            power_w[k], power_src[k] = P12_PRO_W[lv], "datasheet"
    print("\nFan power per level (W): " + ", ".join(
        f"{k}% = {power_w[k]} ({power_src[k]}" + (f"; datasheet {P12_PRO_W.get(int(k))}" if power_src[k] == "INA219" else "") + ")"
        for k in power_w))
    counts = {lv: sum(1 for p in all_pts if int(round(p["pwm_pct"] / 5) * 5) == lv) for lv in levels}
    candidates = [lv for lv in levels if counts[lv] >= 20]   # only fan levels the model has really seen

    model = {
        "version": 1,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "type": "linear_rate",
        "features": FEATURES,
        "intercept": round(b0, 6),
        "coef": [round(c, 6) for c in b],
        "feature_fill": {k: round(v, 3) for k, v in fill.items()},
        "candidates_pwm": candidates,
        "power_w_by_pwm": power_w,
        "power_source": power_src,
        "policy": "min_energy_within_target",
        "min_rate_gpm": MIN_RATE_GPM,
        "dry_threshold_pct": DRY_THRESHOLD_PCT,
        "trained_runs": list(per_run),
        "test": results,
        "dry_fit_test": dry_test,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(model, f, indent=2)

    print(f"\nFinal model (all {len(per_run)} runs):")
    print(f"  rate = {b0:.4f} " + " ".join(f"{c:+.5f}*{n}" for c, n in zip(b, FEATURES)))
    print(f"  fan power by PWM (W): {power_w}")
    print(f"  AI chooses between: {candidates} %")
    example = fill["water_left_g"]
    end_water = DRY_THRESHOLD_PCT / 100 * statistics.median(float(r["dry_weight_g"]) for r, _ in per_run.values())
    print(f"\nExample decision (water left {example:.0f} g, average room) — same calculation as the server:")
    for c in candidates:
        r = predict(b0, b, [c, example, fill["rh"], fill["temp_c"]])
        mins = simulate_minutes(b0, b, example, end_water, c, fill["rh"], fill["temp_c"])
        e = power_w.get(str(c), c / 100) * mins
        print(f"  {c:>3} %: rate {r:.2f} g/min -> {mins:5.0f} min, energy {e:7.1f} {'Wmin' if power_w else 'units'}")
    print(f"\nSaved {args.out}  ->  send it to Chayapol (or commit it to cloud/model.json).")


def plot_run(rid, pts, b0, b, pwm, fill):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    os.makedirs(os.path.join(HERE, "plots"), exist_ok=True)
    mins = [p["minute"] for p in pts]
    actual = [p["water_left_g"] for p in pts]
    sim, water = [], actual[0]
    for p in pts:
        sim.append(water)
        water -= predict(b0, b, [pwm, water, p["rh"] if p["rh"] is not None else fill["rh"],
                                  p["temp_c"] if p["temp_c"] is not None else fill["temp_c"]])
    plt.figure(figsize=(7, 4))
    plt.plot(mins, actual, label="actual water left")
    plt.plot(mins, sim, "--", label="model (never saw this run)")
    plt.xlabel("minutes"); plt.ylabel("water left (g)"); plt.title(f"{rid} · fan {pwm:.0f} %")
    plt.legend(); plt.grid(alpha=.3); plt.tight_layout()
    plt.savefig(os.path.join(HERE, "plots", f"{rid}.png"), dpi=120)
    plt.close()


if __name__ == "__main__":
    main()