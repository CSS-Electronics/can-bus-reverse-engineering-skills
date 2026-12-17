"""
check_dbc.py - check a ready-made DBC against a recorded log before trusting it.

For DBC files that were not made from this car: downloaded from the vehicle database
(vehicle-dbc-lookup skill), found online, or made for a sister model. It answers two
questions:

  1. Does the DBC fit this bus? (broadcast CAN DBC files)
     MATCH / UNCLEAR / NO MATCH, from the messages found with the right ID + length and
     from the rolling counters the DBC defines. IDs alone are weak evidence: A DBC of an
     unrelated car often matches 10-20% of the messages by chance, but its counters do
     not count. One verdict per CAN channel, so this also shows which bus a DBC is for.
  2. Can each signal be trusted?
     confirmed     tracks the reference (--sidecar), and the scale fits
     other scale   tracks the reference, but with another factor: wrong scale / unit in
                   the DBC, or a related quantity
     plausible     within the DBC's range and moves without jumping. NOT proof
     no change     constant in this log: cannot be judged, exercise the signal
     contradicted  out of the DBC's range, wraps around, or does not track the reference
                   although it should (--expect)
     wrong length  the message has another length in the log

UDS / OBD2 DBC files (TransportProtocolType ISOTP) work too: The responses in the log are
reassembled first. For them there is no bus verdict, only the signals.

Examples:
    python check_dbc.py --trace log.csv --dbc temp-output/vehicle-dbc/car/car.dbc
    python check_dbc.py --trace log.csv --dbc car.dbc --sidecar temp-output/sidecar_speed_ref.csv \
        --ref-unit km/h --expect WHEEL_SPEED_FL,WHEEL_SPEED_FR
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import cantools
import numpy as np

import common

# --- does the DBC fit the bus? Set on 64 database DBC files x 3 cars: The fitting ones had
# 56-71% of their messages in the log and all counters counting, the others at most 23% and none
MATCH_SHARE = 0.40
NO_MATCH_SHARE = 0.25
CHANCE_SHARE = 0.10       # one counting counter only means something above this share
MIN_HITS = 3              # messages found, below this a share says nothing
COUNTER_RE = re.compile(r"counter|^ctr|_ctr$|_cnt$|alive|rolling", re.I)
CHECKSUM_RE = re.compile(r"checksum|chksum|^crc|_crc|^chk|_chk", re.I)

# --- signals ---
RUN = 1500                # frames in a row: counters, jumps
SPREAD = 4000             # frames across the whole log: range, reference
MIN_VALUES = 10
TRACK_RHO = 0.95          # rank correlation with the reference ...
TRACK_R2 = 0.95           # ... and linear fit
SCALE_TOL = 0.10          # indicated speed, tire size etc. give a few percent
OFFSET_TOL = 0.05         # of the reference's range

# unit -> (quantity, factor, offset) to a common unit
UNITS = {"km/h": ("speed", 1, 0), "kph": ("speed", 1, 0), "kmh": ("speed", 1, 0), "mph": ("speed", 1.609344, 0),
         "m/s": ("speed", 3.6, 0), "degc": ("temp", 1, 0), "c": ("temp", 1, 0), "celsius": ("temp", 1, 0),
         "degf": ("temp", 5 / 9, -160 / 9), "f": ("temp", 5 / 9, -160 / 9), "k": ("temp", 1, -273.15),
         "v": ("voltage", 1, 0), "mv": ("voltage", 1e-3, 0), "a": ("current", 1, 0), "ma": ("current", 1e-3, 0),
         "bar": ("pressure", 100, 0), "kpa": ("pressure", 1, 0), "psi": ("pressure", 6.894757, 0),
         "km": ("distance", 1, 0), "mi": ("distance", 1.609344, 0), "miles": ("distance", 1.609344, 0)}
VERDICT_ORDER = ["confirmed", "other scale", "contradicted", "plausible", "no change", "wrong length"]


def unit_of(text: str | None):
    return UNITS.get((text or "").lower().replace("°", "deg").replace(" ", ""))


def sample(t: np.ndarray, data: list, n: int) -> list:
    idx = np.unique(np.linspace(0, len(data) - 1, min(n, len(data))).astype(int))
    return [(t[i], data[i]) for i in idx]


def column(decoded: list, name: str) -> tuple[np.ndarray, np.ndarray]:
    rows = [(t, float(v[name])) for t, v in decoded if name in v]
    return np.array([r[0] for r in rows]), np.array([r[1] for r in rows])


def counts_up(raw: np.ndarray, length: int) -> bool:
    """True if the raw series increases by one per frame (some counters skip 0 or pause)."""
    d = np.diff(raw) % (1 << length)
    if len(d) < 30 or np.ptp(raw) == 0:
        return False
    return bool(np.mean(d == 1) > 0.9 or np.mean((d == 1) | (raw[1:] == 0)) > 0.95)


def check_reference(t, v, sig, ref, ref_unit, max_lag):
    """-> None (does not track) or {rho, factor, offset, ok}: value = factor * reference + offset."""
    ref_t, ref_v = ref
    best = (0.0, 0.0)
    for lag in np.linspace(-max_lag, max_lag, common.LAG_STEPS):
        r = common.sample_hold(ref_t + lag, ref_v, t)
        ok = np.isfinite(r)
        if ok.sum() >= 30 and np.ptp(r[ok]) > 0 and np.ptp(v[ok]) > 0:
            rho = abs(common.stats.spearmanr(r[ok], v[ok]).statistic)
            if np.isfinite(rho) and rho > best[0]:
                best = (float(rho), float(lag))
    if best[0] < TRACK_RHO:
        return None
    r = common.sample_hold(ref_t + best[1], ref_v, t)
    ok = np.isfinite(r)
    a, b = unit_of(sig.unit), unit_of(ref_unit)
    converted = bool(a and b and a[0] == b[0])
    if converted:  # compare in the reference's unit
        v = ((v * a[1] + a[2]) - b[2]) / b[1]
    factor, offset = np.polyfit(r[ok], v[ok], 1)
    if np.corrcoef(r[ok], v[ok])[0, 1] ** 2 < TRACK_R2:
        return None
    good = abs(factor - 1) <= SCALE_TOL and abs(offset) <= OFFSET_TOL * np.ptp(r[ok])
    # units of different quantities (rpm vs km/h) can correlate, but never confirm each other
    good = good and not (a and b and a[0] != b[0])
    return {"rho": round(best[0], 3), "factor": float(f"{factor:.4g}"), "offset": float(f"{offset:.3g}"),
            "lag_s": round(best[1], 2), "unit_converted": converted, "ok": bool(good)}


def check_signal(sig, run, spread, ref, args, expected: bool) -> dict:
    t, v = column(spread, sig.name)
    out = {"signal": sig.name, "unit": sig.unit or "", "n": len(v)}
    if len(v) < MIN_VALUES:
        return out | {"result": "no change", "why": f"only {len(v)} values"}
    out |= {"min": float(v.min()), "max": float(v.max())}
    if np.ptp(v) == 0:
        return out | {"result": "no change", "why": "constant"}
    raw = np.round((v - float(sig.offset)) / float(sig.scale))
    masked, invalid = common.auto_mask_outliers(raw, sig.length, t=t)  # "no value" codes, e.g. 0xFF
    keep = np.isfinite(masked)
    if invalid is not None and keep.sum() >= MIN_VALUES and np.ptp(v[keep]) > 0:
        t, v = t[keep], v[keep]
        out |= {"min": float(v.min()), "max": float(v.max()), "invalid_values": int((~keep).sum())}
    hit = check_reference(t, v, sig, ref, args.ref_unit, args.max_lag) if ref else None
    if hit:
        out["reference"] = hit
        if hit["ok"]:
            return out | {"result": "confirmed", "why": f"tracks the reference (rho {hit['rho']}, factor {hit['factor']:g}"
                          + (", unit converted)" if hit["unit_converted"] else ")")}
        return out | {"result": "other scale", "why": f"tracks the reference (rho {hit['rho']}), but value = "
                      f"{hit['factor']:g} x reference {hit['offset']:+g}"}
    lo, hi = sig.minimum, sig.maximum
    placeholder = sig.length > 1 and (lo, hi) == (0, 1)  # common in community DBC files
    if lo is not None and hi is not None and hi > lo and not placeholder:
        tol = 1e-6 * (hi - lo)
        outside = float(np.mean((v < lo - tol) | (v > hi + tol)))
        if outside > 0.01:
            return out | {"result": "contradicted", "why": f"{outside:.0%} of the values outside the DBC range "
                          f"{lo:g}..{hi:g} (signal or range wrong)"}
    if expected:
        return out | {"result": "contradicted", "why": "does not track the reference"}
    if sig.length >= 8:
        _, r = column(run, sig.name)
        raw = np.round((r - float(sig.offset)) / float(sig.scale))
        raw = raw + (1 << (sig.length - 1)) if sig.is_signed else raw
        p = common.plausibility(raw, sig.length)
        # angles and timers may wrap now and then, a wrong field does it all the time
        if p["wrap_rate"] > 0.05:
            return out | {"result": "contradicted", "why": f"wraps around in {p['wrap_rate']:.0%} of the frames"}
        if p["jump_rate"] > 0.3 and np.ptp(raw) >= 16:  # few levels: a status, may toggle
            return out | {"result": "contradicted", "why": f"jumps in {p['jump_rate']:.0%} of the frames (looks like noise)"}
    return out | {"result": "plausible", "why": "in range, moves"}


def is_diagnostic(m) -> bool:
    """OBD2 / UDS message without ISO-TP attributes, e.g. the bundled OBD2 DBC (found by its standard ID)."""
    return m.frame_id >> 16 in (0x18DA, 0x18DB) if m.is_extended_frame else 0x7DF <= m.frame_id <= 0x7EF


def check_channel(df, db, ref, args) -> dict:
    frames = {int(i): g for i, g in df.groupby("id")}
    plain = [m for m in db.messages if not common.isotp_config(m) and not is_diagnostic(m)]
    hits = wrong = tested = counting = 0
    signals = []
    expect = {x.strip().lower() for x in (args.expect or "").split(",") if x.strip()}
    for m in db.messages:
        g = frames.get(m.frame_id)
        if g is None or bool(g["ext"].iloc[0]) != m.is_extended_frame:
            continue
        isotp = common.isotp_config(m) is not None
        tag = {"message": m.name, "id": f"0x{m.frame_id:X}"}
        if not isotp:
            modal = int(np.bincount(g["length"]).argmax())
            if modal != m.length:
                wrong += 1
                signals += [tag | {"signal": s.name, "unit": s.unit or "", "result": "wrong length",
                                   "why": f"{modal} bytes in the log, {m.length} in the DBC"} for s in m.signals]
                continue
            g = g[g["length"] == modal]
            hits += 1
        t, data = g["t"].to_numpy(), list(g["data"])
        if isotp:
            spread = run = common.decode_message(m, zip(t, data))
            if not spread:
                continue
            hits += 1
        else:
            run = common.decode_message(m, list(zip(t[:RUN], data[:RUN])))
            spread = common.decode_message(m, sample(t, data, SPREAD))
        for s in m.signals:
            if s.is_multiplexer:
                continue
            if COUNTER_RE.search(s.name) and 2 <= s.length <= 8 and not isotp:
                _, v = column(run, s.name)
                if len(v) > 30:
                    tested += 1
                    counting += counts_up(np.round((v - float(s.offset)) / float(s.scale)), s.length)
                continue
            if CHECKSUM_RE.search(s.name):
                continue
            if isotp and not any(s.name in d for _, d in spread):
                continue  # its request was not answered in this log
            signals.append(tag | check_signal(s, run, spread, ref, args,
                                              {s.name.lower(), f"{m.name}.{s.name}".lower()} & expect != set()))
    res = {"messages": len(db.messages), "found": hits, "wrong_length": wrong, "ids_in_log": len(frames),
           "counters_tested": tested, "counters_counting": counting, "signals": signals}
    if not plain:
        res["verdict"] = "UDS"
        res["why"] = f"{hits} of {len(db.messages)} response IDs answered in this log"
        return res
    share = hits / len(plain)
    if counting >= 2 and counting >= 0.5 * tested or (hits >= MIN_HITS and share >= MATCH_SHARE and (counting or not tested)):
        res["verdict"] = "MATCH"
    elif (share < NO_MATCH_SHARE or hits < MIN_HITS) and not (counting and share >= CHANCE_SHARE):
        res["verdict"] = "NO MATCH"
    else:
        res["verdict"] = "UNCLEAR"
    res["why"] = (f"{hits} of {len(plain)} messages found with the right length ({share:.0%})"
                  + (f", {wrong} with another length" if wrong else "")
                  + (f", {counting} of {tested} counters count" if tested else ", no counters to test"))
    return res


ADVICE = {
    "MATCH": "The DBC fits this bus. Single signals can still be wrong: See below.",
    "UNCLEAR": "Partly fits: Typical for a sister model or another model year. Use only confirmed signals.",
    "NO MATCH": "Wrong car, model year or bus. Do not use it for this log. (A DBC for a bus behind the gateway never "
                "matches a log from the OBD2 connector.)",
    "UDS": "UDS / OBD2 responses: Check the signals below.",
}


def report(ch, res, show_all: bool) -> None:
    print(f"\n== {f'CAN{ch}' if ch is not None else 'Log'}: {res['verdict']} == {res['why']}")
    print(f"   {ADVICE[res['verdict']]}")
    if res["verdict"] == "NO MATCH":
        return
    n = {k: [s for s in res["signals"] if s["result"] == k] for k in VERDICT_ORDER}
    print("   Signals: " + ", ".join(f"{len(v)} {k}" for k, v in n.items() if v))
    for k in VERDICT_ORDER:
        rows = n[k]
        limit = len(rows) if show_all or k in ("confirmed", "other scale") else 0 if k in ("no change", "wrong length") else 12
        for s in rows[:limit]:
            rng = f"{s['min']:.4g}..{s['max']:.4g} {s['unit']}" if "min" in s else ""
            name = f"{s['message']}.{s['signal']}"
            print(f"   {k:<13} {s['id']:<10} {name:<42} {rng:<22} {s['why']}")
        if len(rows) > limit and limit:
            print(f"   {'':<13} ... {len(rows) - limit} more {k} (--all, or the JSON)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trace", required=True, help="recorded webCAN CSV")
    ap.add_argument("--dbc", required=True, help="DBC to check. can1-<name>.dbc = only on CAN1 (--can overrides). "
                    "Without prefix: Every channel of the log, one verdict each")
    common.add_can_arg(ap)
    ap.add_argument("--sidecar", help="reference from decode_reference.py (any continuous sidecar)")
    ap.add_argument("--ref-unit", help="unit of the reference, e.g. km/h: Converted if the DBC uses another one (mph)")
    ap.add_argument("--expect", help="comma-separated signals that should show the reference value: "
                    "'contradicted' if they do not track it")
    ap.add_argument("--max-lag", type=float, default=common.LAG_WINDOW_S, help="+/- time shift to the reference (s)")
    ap.add_argument("--all", action="store_true", help="print every signal")
    ap.add_argument("--json", help="full result (default temp-output/check_<dbc>.json)")
    args = ap.parse_args()

    db = cantools.database.load_file(args.dbc, strict=False)
    if not db.messages:
        print(f"ERROR: no messages in {args.dbc}", file=sys.stderr)
        return 1
    ref = None
    if args.sidecar:
        ref = common.continuous_reference(common.load_sidecar(args.sidecar))
        if len(ref[0]) < 3:
            print(f"ERROR: no continuous reference values in {args.sidecar}", file=sys.stderr)
            return 1
    channel = args.can if args.can is not None else common.dbc_channel(args.dbc)
    if channel is not None:
        parts = {channel: common.load_trace(args.trace, channel=channel)}
    else:  # each channel on its own: the same ID on two channels is never combined
        df = common.load_trace(args.trace, channel=common.ALL_CHANNELS)
        parts = {int(c): g for c, g in df.groupby("ch")} or {None: df}

    print(f"{Path(args.dbc).name}: {len(db.messages)} messages, {sum(len(m.signals) for m in db.messages)} signals")
    results = {}
    for ch, df in parts.items():
        results[ch] = check_channel(df, db, ref, args)
        report(ch, results[ch], args.all)
    fits = [c for c, r in results.items() if r["verdict"] in ("MATCH", "UNCLEAR", "UDS") and r["found"]]
    if channel is None and len(results) > 1 and len(fits) == 1:
        print(f"\nThe DBC belongs to CAN{fits[0]}: Rename it to can{fits[0]}-{Path(args.dbc).name}")

    out = Path(args.json) if args.json else Path("temp-output") / f"check_{Path(args.dbc).stem}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"dbc": str(args.dbc), "trace": str(args.trace), "reference": args.sidecar,
                               "channels": {str(c): r for c, r in results.items()}}, indent=1), encoding="utf-8")
    print(f"\nWrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
