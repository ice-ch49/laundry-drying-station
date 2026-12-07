"""
Train the drying-rate model for the Laundry Drying Station.

What it does
  1. Downloads every finished drying run (details + readings CSV) from the cloud API.
  2. Cleans each run with ml/clean_data.py: duplicates, leaks, SHT31 dropouts, HX711 weight
     spikes, fan off / late spin-up / settling after a fan change, and the WIND OFFSET (the fan's
     air pushes on the cloth, so the scale reads ~0.3 / 1.6 / 3.1 g low at 50 / 75 / 100 %).
  3. One row per minute: water left = (clean weight + wind offset) - dry weight, fan PWM,
     humidity, temperature, and the drying RATE (g of water lost per minute = minus the slope
     of the weight over the 5 minutes around it).
  4. Grid search: every set of inputs that contains pwm_pct (the AI needs it to compare fan
     levels) x ridge strength alpha. Each setting is tested with leave-one-run-out: train on all
     runs except one, predict the run it never saw, repeat for every run. The setting with the
     smallest drying-time error wins (ties: smaller rate error, then fewer inputs, then more
     ridge). Settings whose final fit says "more fan = slower drying" are rejected.
  5. Trains the winner on all runs and writes the model (the format cloud/server.js reads:
     rate = intercept + sum(coef[i] * feature[i]) ).
  6. Checks the dry-weight estimate used in real use (no dry weighing): fits
     weight = dry + A*exp(-k*t) using the first 15 / 20 / 30 / 45 minutes and the whole run.

How the server uses model.json (AI runs)
  Every ~20 s it tries each fan level the model was trained on, predicts
  minutes_left = water_left / rate and energy = fan_power * minutes_left,
  and picks the LEAST-ENERGY level that still finishes within the run's target time
  (fastest level if none can; lowest level when nearly dry).
  Note: the server computes water_left from the raw weight. With an estimated dry weight (real
  use, fitted on fan-on weights) the wind offset cancels out. With a dry weight typed in by hand
  (weighed with the fan off) the server sees wind_offset_g less water than this model did.

Run (from the repo folder):
  pip install numpy matplotlib
  python ml/train_model.py                 # download runs + clean + grid search + write ml/model.json
  python ml/train_model.py --offline       # reuse the CSVs already in ml/data/
  python ml/train_model.py --runs run-2026-12-07-d run-2026-12-07-e run-2026-12-07-f
                                           # only these runs
  python ml/train_model.py --check         # ONLY clean + check each run (+ plots), no training
  python ml/train_model.py --plot          # also save ml/plots/<run>.png (actual vs predicted)
  python ml/train_model.py --no-search     # skip the grid search: all 4 inputs, plain least squares
  Runs with "[skip]" in their notes (start or end notes) are left out of training.
  Fan power always comes from ARCTIC's datasheet (the INA219 readings are not reliable).
"""
import argparse
import itertools
import json
import os
import statistics
import sys
import urllib.request
from datetime import datetime, timezone

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import clean_data  # noqa: E402  (ml/clean_data.py)

DEFAULT_API = "https://laundry-api-g0l4.onrender.com"
FEATURE_POOL = ["pwm_pct", "water_left_g", "rh", "temp_c"]   # inputs the server knows how to fill
REQUIRED_FEATURE = "pwm_pct"                                 # without it every fan level looks the same
# Physics: more fan, more water, warmer air -> faster drying; more humid air -> slower.
# With only a few runs, rh / temp differ a little from run to run and a fit can use them to
# "recognise" a run with the wrong sign (e.g. warmer = slower). Such fits are rejected.
EXPECTED_SIGN = {"pwm_pct": +1, "water_left_g": +1, "temp_c": +1, "rh": -1}
ALPHAS = [0.0, 0.01, 0.03, 0.1, 0.3, 1.0, 3.0]               # ridge strength (inputs standardised first)
SKIP_FIRST_MIN = 3        # first minutes: shirt still dripping / settling on the hanger
RATE_WINDOW_MIN = 2       # rate at minute i = slope over minutes i-2 .. i+2 (needs 3+ of them)
MIN_LEVEL_POINTS = 5      # a fan level needs this many training minutes before the AI may pick it
# ARCTIC P12 PRO, official PWM curve at 12.0 V (ARCTIC test report 20241231, power in W by PWM %).
P12_PRO_W = {5: 0.216, 10: 0.264, 15: 0.312, 20: 0.372, 25: 0.444, 30: 0.528, 35: 0.588, 40: 0.719,
             45: 0.816, 50: 0.960, 55: 1.104, 60: 1.259, 65: 1.451, 70: 1.653, 75: 1.845, 80: 2.074,
             85: 2.348, 90: 2.648, 95: 3.055, 100: 3.342}
STABLE_WINDOW_MIN, STABLE_DROP_G, STABLE_MIN_RUN_MIN = 10, 1.0, 20   # same "dry" rule as the server
MIN_RATE_GPM = 0.05       # never predict slower than this (avoids dividing by ~0)
DRY_THRESHOLD_PCT = 2.0   # "dry" = water left below 2 % of the dry weight
MIN_WATER_G = 3.0         # absolute floor for the water in a run (small cloths hold ~4-5 g)
WATER_NOISE_RATIO = 6     # water must be at least this many times the weight noise (after cleaning)


# ------------------------------------------------------------------ download
def fetch(url, timeout=90):
    req = urllib.request.Request(url, headers={"User-Agent": "laundry-ml"})
    with urllib.request.urlopen(req, timeout=timeout) as r:   # Render free plan may take ~50 s to wake
        return r.read()


def download(api, data_dir, only=None):
    os.makedirs(data_dir, exist_ok=True)
    print(f"Downloading run list from {api}/api/runs (first call can take ~1 min) ...")
    runs = json.loads(fetch(f"{api}/api/runs?device_id=gw-01&limit=200"))
    with open(os.path.join(data_dir, "runs.json"), "w", encoding="utf-8") as f:
        json.dump(runs, f, indent=1, ensure_ascii=False)
    for r in runs:
        if only and r["run_id"] not in only:
            continue
        if not r.get("end"):
            print(f"  skip {r['run_id']}: still running")
            continue
        path = os.path.join(data_dir, f"{r['run_id']}.csv")
        with open(path, "wb") as f:
            f.write(fetch(f"{api}/api/runs/{r['run_id']}/readings.csv"))
        print(f"  saved {r['run_id']}.csv ({r.get('readings', '?')} readings, mode {r['mode']})")
    return runs


# ------------------------------------------------------------------ prepare (clean_data.py)
def slope(pairs):
    n = len(pairs)
    mx, my = sum(m for m, _ in pairs) / n, sum(w for _, w in pairs) / n
    sxx = sum((m - mx) ** 2 for m, _ in pairs)
    return None if sxx == 0 else sum((m - mx) * (w - my) for m, w in pairs) / sxx


def prepare_runs(train_runs, data_dir, wind=None, out_dir=None):
    """Clean every run together (the wind offset is pooled over all runs), then per-minute points.
    Returns offsets, wind events, and {run_id: (run, quality, points, minutes, rows, changes)}."""
    loaded, events, prepared = {}, [], {}
    for run in train_runs:
        rid = run["run_id"]
        path = os.path.join(data_dir, f"{rid}.csv")
        rep = {"run_id": rid, "dropped": {}}
        rows = clean_data.load(path) if os.path.exists(path) else []
        rep["rows_in"] = len(rows)
        if not rows:
            prepared[rid] = (run, {"status": "BAD", "problems": ["CSV file missing or empty"]}, [], [], [], [])
            continue
        rows = clean_data.first_pass(rows, rep)
        events += clean_data.wind_events(rid, rows)
        loaded[rid] = (run, rows, rep)
    levels = sorted({r["pwm"] for _, rows, _ in loaded.values() for r in rows if r["fan_on"]})
    offsets, source = clean_data.pool_offsets(events, levels, wind)
    for rid, (run, rows, rep) in loaded.items():
        changes = clean_data.fan_changes(rows)
        kept = clean_data.second_pass(rows, changes, offsets, rep)
        minutes = clean_data.per_minute(kept, offsets, rep)
        rep["rows_kept"] = len(kept)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            clean_data.write_csv(os.path.join(out_dir, f"{rid}_minutes.csv"), minutes,
                                 ["minute", "n", "pwm_pct", "weight_g", "weight_corr_g", "temp_c", "rh", "temp_rh_filled"])
        q = {"clean": rep}
        pts = minute_points(run, rows, minutes, rep, q)
        prepared[rid] = (run, q, pts, minutes, rows, changes)
    return offsets, source, events, prepared


def minute_points(run, rows, minutes, rep, q):
    """Per-minute training points with the drying rate. Fills `q` with the data-quality check."""
    if run.get("dry_weight_g") is None:
        q.update(status="BAD", problems=["no dry weight on this run"])
        return []
    dry = float(run["dry_weight_g"])
    mins = [{"minute": x["minute"], "weight": x["weight_corr_g"], "weight_raw": x["weight_g"],
             "pwm_pct": x["pwm_pct"], "rh": x["rh"], "temp_c": x["temp_c"]}
            for x in minutes if x["weight_g"] is not None]
    q.update(readings=rep["rows_in"], glitches=rep["dropped"].get("weight spike", 0),
             glitch_pct=round(100 * rep["dropped"].get("weight spike", 0) / max(1, rep["rows_in"]), 1),
             noise_g=rep.get("noise_g") or 0.0)
    # water in the cloth at the start: first readings, before the wind reached it
    first = [r["weight"] for r in rows if r["drop"] not in ("duplicate", "leak", "weight invalid")][:5]
    q["water_start_g"] = round(statistics.median(first) - dry, 1) if first else None
    if len(mins) < 5:
        q.update(status="BAD", problems=[f"only {len(mins)} clean minutes"])
        return []
    # A run left on after the shirt was dry would add flat minutes: cut where the weight stopped falling
    for i, x in enumerate(mins):
        m = x["minute"]
        if m < STABLE_MIN_RUN_MIN:
            continue
        before = [y["weight"] for y in mins if m - STABLE_WINDOW_MIN - 1 <= y["minute"] <= m - STABLE_WINDOW_MIN + 1]
        now = [y["weight"] for y in mins if m - 1 <= y["minute"] <= m]
        if before and now and statistics.mean(before) - statistics.mean(now) < STABLE_DROP_G:
            if len(mins) - i > 10:
                print(f"  {run['run_id']}: weight stable from minute {m} -> using minutes 0-{m} "
                      f"(dropped {len(mins) - i - 1} flat minutes)")
            mins = mins[:i + 1]
            q["dry_at_min"] = m
            break
    q["minutes"] = mins[-1]["minute"]
    q["water_end_g"] = round(mins[-1]["weight"] - dry, 1)
    tail = [x["weight"] for x in mins if x["minute"] >= q["minutes"] - 10]
    q["last10_drop_g"] = round(tail[0] - tail[-1], 1) if len(tail) > 1 else None

    out, k = [], RATE_WINDOW_MIN
    for x in mins:
        m = x["minute"]
        win = [(y["minute"], y["weight"]) for y in mins if abs(y["minute"] - m) <= k]
        if m < SKIP_FIRST_MIN or len(win) < 3 or win[0][0] >= m or win[-1][0] <= m:
            continue
        s = slope(win)
        if s is None:
            continue
        out.append({**x, "run_id": run["run_id"], "water_left_g": x["weight"] - dry, "rate_gpm": -s})
    judge_quality(q)
    return out if q["status"] != "BAD" else []


def judge_quality(q):
    """OK / WARN / BAD for one run, with reasons. BAD runs are left out of training."""
    bad, warn = [], []
    w = q.get("water_start_g")
    need = max(MIN_WATER_G, round(WATER_NOISE_RATIO * (q.get("noise_g") or 0), 1))
    if w is None or w < need:
        bad.append(f"too little water ({w} g; need >= {need} g = {WATER_NOISE_RATIO}x noise, min {MIN_WATER_G} g)")
    elif w < 20:
        warn.append(f"small amount of water ({w} g)")
    if q.get("glitch_pct", 0) > 40:
        bad.append(f"{q['glitch_pct']} % of readings were spikes (check the 12 V / HX711 wiring)")
    elif q.get("glitch_pct", 0) > 10:
        warn.append(f"{q['glitch_pct']} % spikes removed")
    if q.get("noise_g", 0) > 5:
        bad.append(f"weight noise {q['noise_g']} g after cleaning (swinging or electrical noise)")
    elif q.get("noise_g", 0) > 2:
        warn.append(f"weight noise {q['noise_g']} g")
    if q.get("minutes", 0) < 8:
        bad.append(f"only {q.get('minutes', 0)} minutes long")
    elif q.get("minutes", 0) < 15:
        warn.append(f"short run ({q.get('minutes', 0)} min)")
    if "dry_at_min" not in q and (q.get("last10_drop_g") or 0) > 3:
        warn.append(f"still drying when stopped (lost {q['last10_drop_g']} g in the last 10 min)")
    if q.get("water_end_g") is not None and q["water_end_g"] < -1:
        warn.append(f"ends {q['water_end_g']} g below the dry weight (dry weight or wind offset off?)")
    q["problems"] = q.get("problems", []) + bad + warn
    q["status"] = "BAD" if bad or q.get("status") == "BAD" else ("WARN" if warn else "OK")
    return q


def print_quality(prepared, offsets, source, events):
    print("\nWind on the scale (fan off minus fan on at the same speed):")
    for e in events:
        print(f"  {e['run_id']:<20} fan {e['pwm']:>3.0f} % at min {e['at_min']:>5}: offset {e['offset_g']:+.2f} g")
    print("  used: " + (", ".join(f"{p:.0f} % = {offsets[p]:.2f} g ({source[p]})" for p in offsets) or "none"))
    print("\nCleaning (rows dropped by reason):")
    print(f"  {'run':<20} {'in':>5} {'kept':>5} " + " ".join(f"{r:>12}" for r in clean_data.REASONS))
    for rid, (_, q, *_rest) in prepared.items():
        rep = q.get("clean")
        if rep:
            print(f"  {rid:<20} {rep['rows_in']:>5} {rep.get('rows_kept', 0):>5} "
                  + " ".join(f"{rep['dropped'].get(r, 0):>12}" for r in clean_data.REASONS))
    print("\nData check per run (BAD runs are left out; WARN runs are used):")
    print(f"  {'run':<20} {'mode':<10} {'status':<6} {'water':>7} {'minutes':>8} {'spikes':>7} {'noise':>7}  notes")
    for rid, (run, q, *_rest) in prepared.items():
        water = f"{q['water_start_g']:.1f} g" if q.get("water_start_g") is not None else "—"
        print(f"  {rid:<20} {run.get('mode', ''):<10} {q.get('status', '?'):<6} {water:>7} {q.get('minutes', 0):>8} "
              f"{str(q.get('glitch_pct', '—')) + ' %':>7} {str(q.get('noise_g', '—')) + ' g':>7}  "
              f"{'; '.join(q.get('problems', [])) or 'clean'}")


# ------------------------------------------------------------------ model
def xrow(p, feats, fill):
    return [p[f] if p.get(f) is not None else fill[f] for f in feats]


def fit(points, feats, fill, alpha=0.0):
    """Ridge regression on standardised inputs; returns (intercept, coef) in the ORIGINAL units,
    so the server can use rate = intercept + sum(coef * x) unchanged. alpha = 0 is least squares."""
    X = np.array([xrow(p, feats, fill) for p in points], dtype=float)
    y = np.array([p["rate_gpm"] for p in points], dtype=float)
    mu, sd = X.mean(axis=0), X.std(axis=0)
    sd[sd < 1e-9] = 1.0                       # an input that never changes gets no weight
    Z = (X - mu) / sd
    n, k = Z.shape
    b = np.linalg.solve(Z.T @ Z + alpha * n * np.eye(k) + 1e-9 * np.eye(k), Z.T @ (y - y.mean()))
    coef = b / sd
    return float(y.mean() - coef @ mu), [float(c) for c in coef]


def predict(intercept, coef, x):
    return max(MIN_RATE_GPM, intercept + float(np.dot(coef, x)))


def state(pwm, water, rh, temp):
    return {"pwm_pct": pwm, "water_left_g": water, "rh": rh, "temp_c": temp}


def simulate_minutes(intercept, coef, feats, fill, start_water, end_water, pwm, rh, temp):
    """Predicted minutes to go from start_water to end_water at a fixed fan level (same as the server)."""
    water, t = start_water, 0
    while water > end_water and t < 24 * 60:
        water -= predict(intercept, coef, xrow(state(pwm, water, rh, temp), feats, fill))
        t += 1
    return t


def run_conditions(pts, fill):
    pwm = statistics.median(p["pwm_pct"] for p in pts)
    rhs = [p["rh"] for p in pts if p["rh"] is not None]
    temps = [p["temp_c"] for p in pts if p["temp_c"] is not None]
    return pwm, statistics.median(rhs) if rhs else fill["rh"], statistics.median(temps) if temps else fill["temp_c"]


def leave_one_run_out(per_run, feats, alpha, fill):
    results = []
    for rid, (run, pts) in per_run.items():
        others = [p for k, (_, ps) in per_run.items() if k != rid for p in ps]
        b0, b = fit(others, feats, fill, alpha)
        mae = float(np.mean([abs(predict(b0, b, xrow(p, feats, fill)) - p["rate_gpm"]) for p in pts]))
        start_w, end_w = pts[0]["water_left_g"], pts[-1]["water_left_g"]
        actual = pts[-1]["minute"] - pts[0]["minute"]
        pwm, rh, temp = run_conditions(pts, fill)
        pred = simulate_minutes(b0, b, feats, fill, start_w, end_w, pwm, rh, temp)
        err = (pred - actual) / actual * 100 if actual else float("nan")
        results.append({"run_id": rid, "pwm_pct": pwm, "rate_mae_gpm": round(mae, 3), "actual_min": actual,
                        "predicted_min": pred, "time_error_pct": round(err, 1), "model": (b0, b)})
    return results


def grid_search(per_run, fill, all_pts):
    """Every input set containing pwm_pct x every alpha, scored by leave-one-run-out."""
    others = [f for f in FEATURE_POOL if f != REQUIRED_FEATURE]
    rows = []
    for r in range(len(others) + 1):
        for extra in itertools.combinations(others, r):
            feats = [REQUIRED_FEATURE, *extra]
            for alpha in ALPHAS:
                res = leave_one_run_out(per_run, feats, alpha, fill)
                b0, b = fit(all_pts, feats, fill, alpha)
                wrong = [f for f, c in zip(feats, b) if EXPECTED_SIGN[f] * c <= 0]
                rows.append({"features": feats, "alpha": alpha,
                             "time_err_pct": round(float(np.mean([abs(x["time_error_pct"]) for x in res])), 1),
                             "rate_mae_gpm": round(float(np.mean([x["rate_mae_gpm"] for x in res])), 3),
                             "coef": {f: round(c, 5) for f, c in zip(feats, b)},
                             "physical": not wrong, "wrong_sign": wrong})
    rows.sort(key=lambda x: (not x["physical"], x["time_err_pct"], x["rate_mae_gpm"], len(x["features"]), -x["alpha"]))
    return rows


# ------------------------------------------------------------------ dry weight from the curve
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
        cells = " ".join(f"{(f'{est[c]:.1f} ({est[c] - measured:+.1f})' if est[c] is not None else '—'):>10}" for c in cut)
        print(f"  {rid:<20} {measured:>8.1f}g {cells}")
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
    if not summary:
        print("  no estimate: the runs are too short / the curve never bent enough (the server would keep learning)")
    return {"runs": rows, "summary": summary}


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default=DEFAULT_API)
    ap.add_argument("--data-dir", default=os.path.join(HERE, "data"))
    ap.add_argument("--plot-dir", default=os.path.join(HERE, "plots"))
    ap.add_argument("--out", default=os.path.join(HERE, "model.json"))
    ap.add_argument("--runs", nargs="+", help="only these run ids (default: every finished fixed-speed run)")
    ap.add_argument("--offline", action="store_true", help="use CSVs already in --data-dir")
    ap.add_argument("--plot", action="store_true", help="save actual vs predicted plots to ml/plots/")
    ap.add_argument("--check", action="store_true",
                    help="only clean + check each run and save ml/plots/clean_<run>.png; no training")
    ap.add_argument("--no-search", action="store_true", help="no grid search: all 4 inputs, least squares")
    ap.add_argument("--wind", help='wind offsets in g instead of measuring them, e.g. "50=0,75=1.6,100=3.1"')
    ap.add_argument("--power", choices=["auto", "datasheet"], default="datasheet",
                    help="kept for old commands; fan power always comes from the ARCTIC datasheet now")
    args = ap.parse_args()

    if args.offline:
        with open(os.path.join(args.data_dir, "runs.json"), encoding="utf-8") as f:
            runs = json.load(f)
    else:
        runs = download(args.api, args.data_dir, set(args.runs) if args.runs else None)

    skipped = [r["run_id"] for r in runs if "[skip]" in str(r.get("notes", "")).lower()]
    if skipped and not args.runs:
        print(f"Skipping runs marked [skip]: {', '.join(skipped)}")
    train_runs = [r for r in runs if r.get("end") and str(r.get("mode", "")).startswith("fixed")]
    if args.runs:
        missing = [x for x in args.runs if x not in {r["run_id"] for r in train_runs}]
        if missing:
            print(f"Not a finished fixed-speed run, ignored: {', '.join(missing)}")
        train_runs = [r for r in train_runs if r["run_id"] in args.runs]
    else:
        train_runs = [r for r in train_runs if r["run_id"] not in skipped]
    if not train_runs:
        sys.exit("No finished fixed-speed runs to use.")

    offsets, source, events, prepared = prepare_runs(train_runs, args.data_dir, clean_data.parse_wind(args.wind),
                                                     out_dir=os.path.join(args.data_dir, "clean"))
    print_quality(prepared, offsets, source, events)
    if args.check or args.plot:
        for rid, (run, q, pts, minutes, rows, changes) in prepared.items():
            if rows:
                try:
                    clean_data.plot(rid, rows, minutes, changes, offsets, args.plot_dir)
                except ImportError:
                    break
    if args.check:
        print(f"\nPlots: {args.plot_dir}/clean_<run>.png · per-minute data: {args.data_dir}/clean/<run>_minutes.csv")
        return

    per_run = {rid: (run, pts) for rid, (run, q, pts, *_r) in prepared.items() if pts}
    if not per_run:
        sys.exit("No usable fixed-speed runs (all BAD). Do some drying runs first.")
    all_pts = [p for _, pts in per_run.values() for p in pts]
    fill = {f: float(np.mean([p[f] for p in all_pts if p.get(f) is not None] or [0.0])) for f in FEATURE_POOL}
    print(f"\n{len(per_run)} runs, {len(all_pts)} usable minutes "
          f"({', '.join(f'{rid}: {len(pts)}' for rid, (_, pts) in per_run.items())})")

    # ---- grid search (needs 2+ runs for leave-one-run-out)
    search = []
    if args.no_search or len(per_run) < 2:
        feats, alpha = list(FEATURE_POOL), 0.0
        if len(per_run) < 2:
            print("Only 1 run: no leave-one-run-out test and no grid search (need 2+).")
    else:
        search = grid_search(per_run, fill, all_pts)
        ok = [s for s in search if s["physical"]]
        print(f"\nGrid search ({len(search)} settings, leave-one-run-out): {len(ok)} pass the physics check, "
              f"{len(search) - len(ok)} rejected (a coefficient with the wrong sign)")
        print(f"  {'inputs':<40} {'alpha':>6} {'|time err|':>11} {'rate MAE':>9}  coefficients")
        for s in (ok or search)[:10]:
            print(f"  {' + '.join(s['features']):<40} {s['alpha']:>6} {s['time_err_pct']:>9.1f} % "
                  f"{s['rate_mae_gpm']:>9.3f}  " + ", ".join(f"{f} {c:+.4f}" for f, c in s["coef"].items()))
        best_bad = next((s for s in search if not s["physical"]), None)
        if best_bad and (not ok or best_bad["time_err_pct"] < ok[0]["time_err_pct"]):
            print(f"  (best rejected: {' + '.join(best_bad['features'])} alpha {best_bad['alpha']}, "
                  f"{best_bad['time_err_pct']} % — wrong sign on {', '.join(best_bad['wrong_sign'])})")
        if not ok:
            print("  WARNING: no setting passes the physics check; using the best one anyway")
        best = (ok or search)[0]
        feats, alpha = best["features"], best["alpha"]
        print(f"  -> chosen: {' + '.join(feats)}, alpha {alpha}")

    # ---- leave-one-run-out of the chosen setting
    results = []
    if len(per_run) >= 2:
        print(f"\nLeave-one-run-out test of the chosen model (model never saw the run it predicts):")
        print(f"  {'run':<20} {'fan':>5} {'rate MAE':>10} {'actual min':>11} {'predicted min':>14} {'time error':>11}")
        for res in leave_one_run_out(per_run, feats, alpha, fill):
            print(f"  {res['run_id']:<20} {res['pwm_pct']:>4.0f}% {res['rate_mae_gpm']:>9.3f}  {res['actual_min']:>10}  "
                  f"{res['predicted_min']:>13}  {res['time_error_pct']:>+9.1f} %")
            if args.plot:
                run, pts = per_run[res["run_id"]]
                plot_run(res["run_id"], pts, *res["model"], feats, fill, args.plot_dir)
            results.append({k: v for k, v in res.items() if k != "model"})
        print(f"  mean rate error: {np.mean([r['rate_mae_gpm'] for r in results]):.3f} g/min · "
              f"mean |time error|: {np.mean([abs(r['time_error_pct']) for r in results]):.1f} %")

    dry_test = dry_fit_test(per_run)

    # ---- final model on all runs
    b0, b = fit(all_pts, feats, fill, alpha)
    levels = sorted({int(round(p["pwm_pct"] / 5) * 5) for p in all_pts})
    counts = {lv: sum(1 for p in all_pts if int(round(p["pwm_pct"] / 5) * 5) == lv) for lv in levels}
    candidates = [lv for lv in levels if counts[lv] >= MIN_LEVEL_POINTS]
    power_w = {str(lv): P12_PRO_W[lv] for lv in levels if lv in P12_PRO_W}
    print("\nFan power per level (W, ARCTIC datasheet): " + ", ".join(f"{k}% = {v}" for k, v in power_w.items()))

    model = {
        "version": 2,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "type": "linear_rate",
        "features": feats,
        "intercept": round(b0, 6),
        "coef": [round(c, 6) for c in b],
        "ridge_alpha": alpha,
        "feature_fill": {k: round(v, 3) for k, v in fill.items()},
        "candidates_pwm": candidates,
        "power_w_by_pwm": power_w,
        "power_source": {k: "datasheet" for k in power_w},
        "policy": "min_energy_within_target",
        "min_rate_gpm": MIN_RATE_GPM,
        "dry_threshold_pct": DRY_THRESHOLD_PCT,
        "water_left": "clean weight + wind_offset_g[pwm] - dry weight",
        "wind_offset_g": {f"{p:.0f}": v for p, v in offsets.items()},
        "trained_runs": list(per_run),
        "points_per_level": {str(k): v for k, v in counts.items()},
        "test": results,
        "grid_search": [{k: v for k, v in s.items()} for s in search[:15]],
        "dry_fit_test": dry_test,
        "cleaning": {rid: {"rows_in": q["clean"]["rows_in"], "rows_kept": q["clean"].get("rows_kept"),
                           "dropped": q["clean"]["dropped"], "noise_g": q["clean"].get("noise_g"),
                           "status": q.get("status")}
                     for rid, (_, q, *_r) in prepared.items() if q.get("clean")},
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(model, f, indent=2)

    print(f"\nFinal model (all {len(per_run)} runs):")
    print(f"  rate = {b0:.4f} " + " ".join(f"{c:+.5f}*{n}" for c, n in zip(b, feats)))
    print(f"  AI chooses between: {candidates} %  (minutes per level: {counts})")
    if len(candidates) < len(levels):
        print(f"  (levels with < {MIN_LEVEL_POINTS} minutes are left out)")
    example = fill["water_left_g"]
    end_water = DRY_THRESHOLD_PCT / 100 * statistics.median(float(r["dry_weight_g"]) for r, _ in per_run.values())
    print(f"\nExample decision (water left {example:.1f} g, average room) — same calculation as the server:")
    for c in candidates:
        r = predict(b0, b, xrow(state(c, example, fill["rh"], fill["temp_c"]), feats, fill))
        mins = simulate_minutes(b0, b, feats, fill, example, end_water, c, fill["rh"], fill["temp_c"])
        e = power_w.get(str(c), c / 100) * mins
        print(f"  {c:>3} %: rate {r:.3f} g/min -> {mins:5.0f} min, energy {e:7.1f} Wmin")
    print(f"\nSaved {args.out}  ->  commit it as cloud/model.json (or use --out cloud/model.json).")


def plot_run(rid, pts, b0, b, feats, fill, plot_dir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    os.makedirs(plot_dir, exist_ok=True)
    mins = [p["minute"] for p in pts]
    actual = [p["water_left_g"] for p in pts]
    pwm, _, _ = run_conditions(pts, fill)
    sim, water = [], actual[0]
    for p in pts:
        sim.append(water)
        water -= predict(b0, b, xrow({**p, "water_left_g": water, "pwm_pct": pwm}, feats, fill))
    plt.figure(figsize=(7, 4))
    plt.plot(mins, actual, "o-", label="actual water left (clean, wind-corrected)")
    plt.plot(mins, sim, "--", label="model (never saw this run)")
    plt.xlabel("minutes"); plt.ylabel("water left (g)"); plt.title(f"{rid} · fan {pwm:.0f} %")
    plt.legend(); plt.grid(alpha=.3); plt.tight_layout()
    plt.savefig(os.path.join(plot_dir, f"{rid}.png"), dpi=120)
    plt.close()


if __name__ == "__main__":
    main()
