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


def per_minute(run, data_dir):
    """One dict per minute of the run, with the drying rate."""
    path = os.path.join(data_dir, f"{run['run_id']}.csv")
    if not os.path.exists(path):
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
            if num(r["fan_v"]) is not None and num(r["fan_ma"]) is not None:
                fan_w = num(r["fan_v"]) * num(r["fan_ma"]) / 1000.0
            rows.append((ts, w, num(r["pwm_pct"]), num(r["rh"]), num(r["temp_c"]), fan_w))
    if len(rows) < 60:
        return []

    t0 = rows[0][0]
    buckets = {}
    for ts, *vals in rows:
        buckets.setdefault(int((ts - t0).total_seconds() // 60), []).append(vals)

    def med(vals, i):
        v = [x[i] for x in vals if x[i] is not None]
        return statistics.median(v) if v else None

    minutes = []
    for m in sorted(buckets):
        b = buckets[m]
        minutes.append({"minute": m, "weight": med(b, 0), "pwm_pct": med(b, 1),
                        "rh": med(b, 2), "temp_c": med(b, 3), "fan_w": med(b, 4)})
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
            break
    by_min = {x["minute"]: x for x in minutes}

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
    return out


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
    per_run = {}
    for r in train_runs:
        pts = per_minute(r, args.data_dir)
        if pts:
            per_run[r["run_id"]] = (r, pts)
        else:
            print(f"  skip {r['run_id']}: too few usable readings")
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
            power.setdefault(str(int(round(p["pwm_pct"] / 10) * 10)), []).append(p["fan_w"])
    power_w = {k: round(float(np.median(v)), 3) for k, v in power.items() if len(v) >= 5}
    levels = sorted({int(round(p["pwm_pct"] / 10) * 10) for p in all_pts})
    counts = {lv: sum(1 for p in all_pts if int(round(p["pwm_pct"] / 10) * 10) == lv) for lv in levels}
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
    print(f"  fan power by PWM (W): {power_w or 'no INA219 data — server will use PWM as a proxy'}")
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