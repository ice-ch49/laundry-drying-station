"""
Clean the drying-run CSVs before training (Pawat).

Rules
  Weight is what the model learns, so a bad weight is never filled in: it is dropped.
  Temperature and humidity change slowly, so a missing one is filled from the minute before.
  Columns that are unreliable or unused (fan_v, fan_ma, lux, fan_rpm) are left out.

Steps (each run)
  1. Sort by time, remove duplicate readings (same seq a few seconds apart).
  2. Drop rows with a leak, or with no valid weight (empty, or flags bit 1 = 0).
  3. temp / rh -> empty when the SHT31 flag (bit 0) is off, the value is out of range,
     or it jumps more than 2 degC / 5 %RH from the last good value within 10 s.
  4. Wind on the scale: the fan's air pushes on the cloth and the scale reads LOW while it blows.
     Every time the fan stops for a moment and starts again at the same speed (a gateway reboot),
     we compare the weight with the fan off against the weight with the fan on just before and
     just after. That difference is the wind offset for that fan level, pooled over all runs.
  5. Drop rows with the fan off, and the first 60 s after the fan starts / stops / changes speed
     (the wind step and the swinging cloth). If the wind reached the cloth late (run d: fan_on was
     true but the weight only stepped down ~90 s later), the rows before the step are dropped too
     and the 60 s count from the step.
  6. Drop weight spikes (HX711 bit errors): Hampel filter, a reading further than
     max(3 g, 5 x noise) from the median of the ~1 minute around it.
  7. One row per minute: median weight (minutes with < 10 good readings are left empty, not
     filled), median temp / rh (filled from the minute before when missing), and
     weight_corr_g = weight + wind offset of that fan level.

Run (from the repo folder)
  python ml/clean_data.py                                   # every ml/data/run-*.csv
  python ml/clean_data.py run-2026-12-07-d run-2026-12-07-e run-2026-12-07-f --plot
  python ml/clean_data.py C:/path/to/run-x.csv --plot       # any CSV files
  python ml/clean_data.py ... --wind 50=0,75=1.8,100=2.8    # set the wind offsets yourself (g)

Output
  ml/data/clean/<run>_readings.csv   kept readings (2 s), with weight_corr_g
  ml/data/clean/<run>_minutes.csv    one row per minute: what the model should use
  ml/data/clean/clean_report.json    rows dropped per reason, wind offsets
  ml/plots/clean_<run>.png           raw readings, what was dropped and why, cleaned curve (--plot)
"""
import argparse
import csv
import glob
import json
import os
import statistics as st
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))

SETTLE_S = 60            # after a fan change: wind step + swinging cloth
OFF_SETTLE_S = 4         # first seconds after the fan stops: cloth still moving
WIND_BEFORE_S = 30       # fan-on window just before the fan stopped
WIND_AFTER_S = (10, 40)  # fan-on window after it restarted (the wind step takes < 10 s)
GAP_S = 10               # no reading for longer than this = treat as a fan change (reboot)
DUP_S = 10               # same seq within this many seconds = duplicate reading
HAMPEL_WIN = 31          # readings (~1 min)
HAMPEL_MIN_G = 3.0
HAMPEL_K = 5
TEMP_RANGE, RH_RANGE = (0.0, 60.0), (0.0, 100.0)
TEMP_JUMP, RH_JUMP, JUMP_DT_S = 2.0, 5.0, 10
MIN_PER_MINUTE = 10      # good weight readings needed for a minute to count (~30 per minute)
FLAG_SHT_OK, FLAG_WEIGHT_OK = 1, 2

SPIN_MAX_S = 180         # look this long after a fan start for the wind step

REASONS = ["duplicate", "leak", "weight invalid", "fan off", "fan spin-up", "fan settling", "weight spike"]


# ------------------------------------------------------------------ load
def num(v):
    try:
        return float(v) if v not in ("", None) else None
    except ValueError:
        return None


def load(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            flags = num(r.get("flags"))
            rows.append({
                "ts": datetime.fromisoformat(r["ts"].replace("Z", "+00:00")),
                "seq": r.get("seq") or None,
                "weight": num(r.get("weight_g")),
                "temp": num(r.get("temp_c")),
                "rh": num(r.get("rh")),
                "fan_on": r.get("fan_on") == "true",
                "pwm": num(r.get("pwm_pct")) or 0.0,
                "leak": r.get("leak") == "true",
                "flags": None if flags is None else int(flags),
            })
    return rows


def find_runs(args):
    """Positional args: CSV paths, or run ids looked up in --data-dir. None = every run CSV there."""
    if not args.runs:
        paths = sorted(glob.glob(os.path.join(args.data_dir, "run-*.csv")))
    else:
        paths = [a if a.lower().endswith(".csv") else os.path.join(args.data_dir, f"{a}.csv") for a in args.runs]
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        raise SystemExit("Not found: " + ", ".join(missing) + "\n(run python ml/train_model.py --check first to download the runs)")
    if not paths:
        raise SystemExit(f"No run CSVs in {args.data_dir} (run python ml/train_model.py --check first)")
    return {os.path.splitext(os.path.basename(p))[0]: p for p in paths}


# ------------------------------------------------------------------ step 1-3: per reading
def first_pass(rows, rep):
    """Order, duplicates, leak, invalid weight, temp/rh checks. Marks rows, removes nothing yet."""
    rep["reordered"] = sum(1 for a, b in zip(rows, rows[1:]) if b["ts"] < a["ts"])
    rows.sort(key=lambda r: r["ts"])
    t0 = rows[0]["ts"]
    seen = {}
    last_t = last_temp = last_rh = None
    for r in rows:
        r["t"] = (r["ts"] - t0).total_seconds()
        r["drop"] = None
        if r["seq"] is not None:
            if r["seq"] in seen and r["t"] - seen[r["seq"]] < DUP_S:
                r["drop"] = "duplicate"
                continue
            seen[r["seq"]] = r["t"]
        if r["leak"]:
            r["drop"] = "leak"
        elif r["weight"] is None or (r["flags"] is not None and not r["flags"] & FLAG_WEIGHT_OK):
            r["drop"] = "weight invalid"
        # temp / rh: keep the row, just blank a bad value
        sht_ok = r["flags"] is None or bool(r["flags"] & FLAG_SHT_OK)
        bad = 0
        recent = last_t is not None and r["t"] - last_t <= JUMP_DT_S
        if r["temp"] is not None and (not sht_ok or not TEMP_RANGE[0] <= r["temp"] <= TEMP_RANGE[1]
                                      or (recent and last_temp is not None and abs(r["temp"] - last_temp) > TEMP_JUMP)):
            r["temp"], bad = None, 1
        if r["rh"] is not None and (not sht_ok or not RH_RANGE[0] <= r["rh"] <= RH_RANGE[1]
                                    or (recent and last_rh is not None and abs(r["rh"] - last_rh) > RH_JUMP)):
            r["rh"], bad = None, 1
        if r["temp"] is None or r["rh"] is None:
            rep["temp_rh_blank"] = rep.get("temp_rh_blank", 0) + 1
        rep["temp_rh_rejected"] = rep.get("temp_rh_rejected", 0) + bad
        if r["temp"] is not None and r["rh"] is not None:
            last_t, last_temp, last_rh = r["t"], r["temp"], r["rh"]
    return rows


def fan_changes(rows):
    """Times (s) when the fan started, stopped, changed speed, or readings stopped for a while."""
    state = lambda r: (r["fan_on"], r["pwm"] if r["fan_on"] else 0.0)
    good = [r for r in rows if r["drop"] is None]
    changes = [0.0]
    for a, b in zip(good, good[1:]):
        if state(a) != state(b) or b["t"] - a["t"] > GAP_S:
            changes.append(b["t"])
    return changes


# ------------------------------------------------------------------ step 4: wind offset
def wind_events(run_id, rows):
    """Fan on (P %) -> off for a moment -> on again (P %): off weight minus on weight."""
    good = [r for r in rows if r["drop"] is None]
    events, i = [], 0
    while i < len(good):
        if good[i]["fan_on"]:
            i += 1
            continue
        j = i
        while j < len(good) and not good[j]["fan_on"]:
            j += 1
        if 0 < i and j < len(good) and good[i - 1]["pwm"] == good[j]["pwm"]:
            p, t_off, t_on = good[j]["pwm"], good[i]["t"], good[j]["t"]
            off = [r["weight"] for r in good[i:j] if r["t"] - t_off >= OFF_SETTLE_S]
            before = [r["weight"] for r in good[:i] if r["fan_on"] and t_off - WIND_BEFORE_S <= r["t"] < t_off]
            after = [r["weight"] for r in good[j:] if r["fan_on"] and t_on + WIND_AFTER_S[0] <= r["t"] <= t_on + WIND_AFTER_S[1]]
            if len(off) >= 2 and len(before) >= 5 and len(after) >= 5:
                on = (st.median(before) + st.median(after)) / 2
                events.append({"run_id": run_id, "pwm": p, "at_min": round(t_off / 60, 1),
                               "off_g": round(st.median(off), 2), "on_g": round(on, 2),
                               "offset_g": round(st.median(off) - on, 2)})
        i = j
    return events


def pool_offsets(events, levels, manual):
    """Median offset per fan level; a level with no event is interpolated (0 % = 0 g)."""
    if manual:
        return {p: manual.get(p, 0.0) for p in levels}, {p: "manual" for p in levels}
    measured = {}
    for e in events:
        measured.setdefault(e["pwm"], []).append(e["offset_g"])
    known = {0.0: 0.0, **{p: max(0.0, st.median(v)) for p, v in measured.items()}}
    xs = sorted(known)
    out, src = {}, {}
    for p in levels:
        if p in measured:
            out[p], src[p] = round(known[p], 2), f"measured ({len(measured[p])} event{'s' * (len(measured[p]) > 1)})"
        elif len(xs) > 1:
            lo = max([x for x in xs if x <= p], default=xs[0])
            hi = min([x for x in xs if x >= p], default=xs[-1])
            v = known[lo] if hi == lo else known[lo] + (known[hi] - known[lo]) * (p - lo) / (hi - lo)
            out[p], src[p] = round(v, 2), "interpolated"
        else:
            out[p], src[p] = 0.0, "no data (0)"
    return out, src


def spin_up(rows, c, offsets):
    """When the wind really reached the cloth after the fan change at c (s).
    Run d: fan_on = true at 0 s, but the weight only dropped (the wind step) at ~90 s.
    Found as the first time the weight (median of 7 readings) falls 60 % of the level's
    wind offset below the weight at the change. Levels with < 1 g offset: can't see it, use c."""
    good = [r for r in rows if r["drop"] is None]
    after = [r for r in good if c <= r["t"] <= c + SPIN_MAX_S]
    if not after or not after[0]["fan_on"] or offsets.get(after[0]["pwm"], 0.0) < 1.0:
        return c
    off_before = [r["weight"] for r in good if not r["fan_on"] and c - 30 <= r["t"] < c]
    base = st.median(off_before[-3:] if off_before else [r["weight"] for r in after[:3]])
    limit = base - 0.6 * offsets[after[0]["pwm"]]
    w = [r["weight"] for r in after]
    for i in range(len(after)):
        if st.median(w[max(0, i - 3):i + 4]) < limit:
            return after[max(0, i - 3)]["t"]
    return c


# ------------------------------------------------------------------ step 5-6: drop
def second_pass(rows, changes, offsets, rep):
    starts = [(c, spin_up(rows, c, offsets)) for c in changes]
    rep["late_spin_up_s"] = [round(s - c) for c, s in starts if s - c > 10]
    for r in rows:
        if r["drop"]:
            continue
        if not r["fan_on"]:
            r["drop"] = "fan off"
        elif any(c <= r["t"] < s for c, s in starts if s - c > 10):
            r["drop"] = "fan spin-up"
        elif any(0 <= r["t"] - s < SETTLE_S for c, s in starts):
            r["drop"] = "fan settling"
    kept = [r for r in rows if r["drop"] is None]
    w, h = [r["weight"] for r in kept], HAMPEL_WIN // 2
    roll = [st.median(w[max(0, i - h):i + h + 1]) for i in range(len(w))]
    resid = [a - b for a, b in zip(w, roll)]
    noise = st.median(abs(x) for x in resid) * 1.4826 if resid else 0.0
    limit = max(HAMPEL_MIN_G, HAMPEL_K * noise)
    for r, e in zip(kept, resid):
        if abs(e) > limit:
            r["drop"] = "weight spike"
    left = [e for r, e in zip(kept, resid) if r["drop"] is None]
    rep["noise_g"] = round(st.pstdev(left), 2) if len(left) > 1 else None
    rep["spike_limit_g"] = round(limit, 2)
    for r in rows:
        if r["drop"]:
            rep["dropped"][r["drop"]] = rep["dropped"].get(r["drop"], 0) + 1
    return [r for r in rows if r["drop"] is None]


# ------------------------------------------------------------------ step 7: per minute
def per_minute(kept, offsets, rep):
    buckets = {}
    for r in kept:
        buckets.setdefault(int(r["t"] // 60), []).append(r)
    out, prev_temp, prev_rh = [], None, None
    rep["minutes_too_few"] = rep["temp_rh_filled_min"] = 0
    for m in range(0, max(buckets) + 1 if buckets else 0):
        b = buckets.get(m, [])
        if not b:
            continue
        temps = [r["temp"] for r in b if r["temp"] is not None]
        rhs = [r["rh"] for r in b if r["rh"] is not None]
        temp = st.median(temps) if temps else prev_temp
        rh = st.median(rhs) if rhs else prev_rh
        filled = int(not temps or not rhs)
        rep["temp_rh_filled_min"] += filled
        prev_temp, prev_rh = temp, rh
        pwm = st.median(r["pwm"] for r in b)
        weight = st.median(r["weight"] for r in b) if len(b) >= MIN_PER_MINUTE else None
        if weight is None:
            rep["minutes_too_few"] += 1
        out.append({"minute": m, "n": len(b), "pwm_pct": pwm,
                    "weight_g": None if weight is None else round(weight, 2),
                    "weight_corr_g": None if weight is None else round(weight + offsets.get(pwm, 0.0), 2),
                    "temp_c": None if temp is None else round(temp, 2),
                    "rh": None if rh is None else round(rh, 1), "temp_rh_filled": filled})
    rep["minutes"] = sum(1 for x in out if x["weight_g"] is not None)
    return out


# ------------------------------------------------------------------ output
def write_csv(path, rows, cols):
    with open(path, "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        wr.writeheader()
        for r in rows:
            wr.writerow({c: ("" if r.get(c) is None else r[c]) for c in cols})


def plot(run_id, rows, minutes, changes, offsets, plot_dir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    os.makedirs(plot_dir, exist_ok=True)
    colors = {None: "tab:gray", "fan off": "tab:blue", "fan spin-up": "tab:cyan", "fan settling": "tab:orange",
              "weight spike": "tab:red", "weight invalid": "black", "leak": "purple", "duplicate": "olive"}
    fig, ax = plt.subplots(figsize=(9, 4.5))
    for reason, c in colors.items():
        pts = [(r["t"] / 60, r["weight"]) for r in rows if r["drop"] == reason and r["weight"] is not None]
        if pts:
            ax.plot(*zip(*pts), "." if reason is None else "x", ms=3 if reason is None else 5, color=c,
                    alpha=.35 if reason is None else .9, label="kept reading" if reason is None else f"dropped: {reason}")
    good = [x for x in minutes if x["weight_g"] is not None]
    if good:
        ax.plot([x["minute"] + .5 for x in good], [x["weight_g"] for x in good], "-", lw=2, color="tab:green",
                label="clean (per-minute median)")
        if any(offsets.get(x["pwm_pct"], 0) for x in good):
            ax.plot([x["minute"] + .5 for x in good], [x["weight_corr_g"] for x in good], "--", lw=2,
                    color="tab:green", alpha=.6, label="clean + wind offset")
    for c in changes:
        ax.axvline(c / 60, color="tab:orange", lw=.8, ls=":")
    ws = [r["weight"] for r in rows if r["drop"] is None]
    if ws:
        lo, hi = min(ws), max(ws)
        ax.set_ylim(lo - max(2, (hi - lo) * .4), hi + max(4, (hi - lo) * .6))
    pwm = st.median(x["pwm_pct"] for x in minutes) if minutes else 0
    ax.set_title(f"{run_id} · fan {pwm:.0f} % · wind offset {offsets.get(pwm, 0):.1f} g")
    ax.set_xlabel("minutes from run start"); ax.set_ylabel("weight (g)")
    ax.grid(alpha=.3); ax.legend(fontsize=8, loc="upper right")
    fig.tight_layout()
    path = os.path.join(plot_dir, f"clean_{run_id}.png")
    fig.savefig(path, dpi=120)
    plt.close(fig)
    return path


def parse_wind(text):
    if not text:
        return None
    out = {}
    for part in text.split(","):
        k, v = part.split("=")
        out[float(k)] = float(v)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("runs", nargs="*", help="run ids (looked up in --data-dir) or CSV paths; default: all")
    ap.add_argument("--data-dir", default=os.path.join(HERE, "data"))
    ap.add_argument("--out-dir", default=os.path.join(HERE, "data", "clean"))
    ap.add_argument("--plot-dir", default=os.path.join(HERE, "plots"))
    ap.add_argument("--plot", action="store_true", help="save ml/plots/clean_<run>.png")
    ap.add_argument("--wind", help='wind offsets in g instead of measuring them, e.g. "50=0,75=1.8,100=2.8"')
    args = ap.parse_args()

    runs = find_runs(args)
    os.makedirs(args.out_dir, exist_ok=True)
    data, events = {}, []
    for run_id, path in runs.items():
        rep = {"run_id": run_id, "source": os.path.basename(path), "dropped": {}}
        rows = load(path)
        rep["rows_in"] = len(rows)
        if not rows:
            print(f"  {run_id}: empty file, skipped")
            continue
        rows = first_pass(rows, rep)
        events += wind_events(run_id, rows)
        data[run_id] = (rows, rep)

    levels = sorted({r["pwm"] for rows, _ in data.values() for r in rows if r["fan_on"]})
    offsets, source = pool_offsets(events, levels, parse_wind(args.wind))

    print("Wind on the scale (fan off minus fan on, same speed):")
    for e in events:
        print(f"  {e['run_id']:<20} fan {e['pwm']:>3.0f} % at min {e['at_min']:>5}: off {e['off_g']:>5} g, "
              f"on {e['on_g']:>5} g -> offset {e['offset_g']:+.2f} g")
    if not events:
        print("  no fan off/on events found")
    print("  offset used: " + ", ".join(f"{p:.0f} % = {offsets[p]:.2f} g ({source[p]})" for p in levels))

    reports = []
    for run_id, (rows, rep) in data.items():
        changes = fan_changes(rows)
        kept = second_pass(rows, changes, offsets, rep)
        minutes = per_minute(kept, offsets, rep)
        rep["rows_kept"] = len(kept)
        rep["fan_changes_min"] = [round(c / 60, 2) for c in changes]
        for r in kept:
            r["weight_corr_g"] = round(r["weight"] + offsets.get(r["pwm"], 0.0), 2)
            r["t_s"] = round(r["t"], 1)
            r["ts_iso"] = r["ts"].isoformat().replace("+00:00", "Z")
        write_csv(os.path.join(args.out_dir, f"{run_id}_readings.csv"),
                  [{**r, "ts": r["ts_iso"], "weight_g": r["weight"], "temp_c": r["temp"], "pwm_pct": r["pwm"]} for r in kept],
                  ["ts", "t_s", "seq", "weight_g", "weight_corr_g", "temp_c", "rh", "pwm_pct"])
        write_csv(os.path.join(args.out_dir, f"{run_id}_minutes.csv"), minutes,
                  ["minute", "n", "pwm_pct", "weight_g", "weight_corr_g", "temp_c", "rh", "temp_rh_filled"])
        if args.plot:
            try:
                rep["plot"] = os.path.relpath(plot(run_id, rows, minutes, changes, offsets, args.plot_dir), HERE)
            except ImportError:
                print("  (matplotlib not installed: no plots)")
        good = [x for x in minutes if x["weight_g"] is not None]
        if good:
            rep["weight_first_g"], rep["weight_last_g"] = good[0]["weight_g"], good[-1]["weight_g"]
        reports.append(rep)

    print("\nCleaning per run (rows dropped by reason):")
    head = f"  {'run':<20} {'in':>5} {'kept':>5} " + " ".join(f"{r:>14}" for r in REASONS) + f" {'noise':>6} {'min':>4}  weight first->last"
    print(head)
    for rep in reports:
        d = rep["dropped"]
        print(f"  {rep['run_id']:<20} {rep['rows_in']:>5} {rep['rows_kept']:>5} "
              + " ".join(f"{d.get(r, 0):>14}" for r in REASONS)
              + f" {str(rep['noise_g']) + ' g':>6} {rep['minutes']:>4}  "
              + f"{rep.get('weight_first_g', '—')} -> {rep.get('weight_last_g', '—')} g")
    for rep in reports:
        notes = []
        if rep.get("reordered"):
            notes.append(f"{rep['reordered']} readings out of time order (sorted)")
        if rep.get("late_spin_up_s"):
            notes.append("wind reached the cloth late after a fan start: " + ", ".join(f"{s} s" for s in rep["late_spin_up_s"]))
        if rep.get("temp_rh_blank"):
            notes.append(f"{rep['temp_rh_blank']} readings without temp/rh (SHT31)")
        if rep.get("temp_rh_rejected"):
            notes.append(f"{rep['temp_rh_rejected']} temp/rh values rejected (range/jump/flag)")
        if rep.get("temp_rh_filled_min"):
            notes.append(f"{rep['temp_rh_filled_min']} minutes with temp/rh filled from the minute before")
        if rep.get("minutes_too_few"):
            notes.append(f"{rep['minutes_too_few']} minutes left empty (< {MIN_PER_MINUTE} good readings)")
        if notes:
            print(f"  {rep['run_id']}: " + "; ".join(notes))

    report = {"created": datetime.now().astimezone().isoformat(timespec="seconds"),
              "settings": {"settle_s": SETTLE_S, "hampel_window": HAMPEL_WIN, "hampel_min_g": HAMPEL_MIN_G,
                           "hampel_k": HAMPEL_K, "min_readings_per_minute": MIN_PER_MINUTE},
              "wind_events": events,
              "wind_offset_g": {f"{p:.0f}": offsets[p] for p in levels},
              "wind_offset_source": {f"{p:.0f}": source[p] for p in levels},
              "runs": reports}
    with open(os.path.join(args.out_dir, "clean_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1)
    print(f"\nSaved in {args.out_dir}: <run>_readings.csv, <run>_minutes.csv, clean_report.json"
          + (f"\nPlots in {args.plot_dir}: clean_<run>.png" if args.plot else ""))


if __name__ == "__main__":
    main()
