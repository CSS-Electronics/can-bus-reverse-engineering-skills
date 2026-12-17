#!/usr/bin/env python3
"""uds_obd2.py - ask a car for OBD2 / UDS values with a CANsub. THIS SCRIPT TRANSMITS.

    scan   Sends each request once. Shows which ones the car answers, and the decoded values.
           Writes temp-output/scan_<label>.json
    poll   Same, then repeats the requests that were answered for --duration seconds. Writes the raw log
           temp-output/trace_<label>.csv (webCAN format: requests, responses and all other traffic)

Requests come from one or more of:
    --requests <car>-uds-requests.json   from the vehicle-dbc-lookup skill (its DBC files are found in the same folder)
    --obd2 [PIDS]                        standard OBD2. Without PIDs: All that the car supports. E.g. 0C,0D or 0902 (VIN)
    --request 7E4:7EC:22:0101            own request, TX:RX:SERVICE:DID. Extended addressing: 6F1/07:607/F1:22:DDBC

Examples:
    python uds_obd2.py scan --requests temp-output/vehicle-dbc/kia-ev6-2023/kia-ev6-2023-uds-requests.json
    python uds_obd2.py scan --obd2 --bitrate 500000 --yes-transmit
    python uds_obd2.py poll --obd2 0C,0D --duration 300 --label drive --yes-transmit

Safety, enforced here:
  * Without --yes-transmit nothing is sent: The script only lists what it would send.
  * Only services that read: 01, 09, 21, 22. Never writing, resetting or security access (27).
  * Diagnostic sessions (service 10) only with --allow-sessions, the programming session never.
  * Listens first, without acknowledging. Error frames = wrong bit rate = stop, nothing is sent.
  * Stops when its frames are not acknowledged, and when the car stops answering (ignition off).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

import can
import uds_client as uds  # also puts the cansub-reverse-engineering scripts on the path
import capture  # noqa: E402
import common  # noqa: E402

OBD2_DBC = next(iter(sorted((uds.RE_SCRIPTS.parent / "assets" / "obd2-dbc").glob("*.dbc"), reverse=True)), None)
LISTEN_S = 1.0
MIN_SPACING_MS = 50
SILENT_STOP_S = 30.0
OPEN_RETRY_S = 60.0


# ---------------------------------------------------------------------------
# What to send
# ---------------------------------------------------------------------------
def parse_request(text: str) -> dict:
    m = re.fullmatch(r"([0-9A-F]{3}|[0-9A-F]{8})(?:/([0-9A-F]{2}))?:([0-9A-F]{3}|[0-9A-F]{8})(?:/([0-9A-F]{2}))?"
                     r":([0-9A-F]{2}):((?:[0-9A-F]{2})+)", text.strip().upper())
    if not m or bool(m[2]) != bool(m[4]) or len(m[1]) != len(m[3]):
        raise SystemExit(f"ERROR: '{text}' is not TX:RX:SERVICE:DID, e.g. 7E4:7EC:22:0101 (3 or 8 hex digits per ID)")
    return uds.make_request(m[1], m[3], m[5], m[6], m[2], m[4])


def parse_pids(text: str) -> list[tuple[str, str]]:
    """'0C,0D,0902' -> [(service, PID)]"""
    out = []
    for p in (x.strip().upper() for x in text.split(",") if x.strip()):
        if not re.fullmatch(r"(0[19])?[0-9A-F]{2}", p):
            raise SystemExit(f"ERROR: '{p}' is not an OBD2 PID (e.g. 0C, or with service: 010C, 0902)")
        out.append((p[:2], p[2:]) if len(p) == 4 else ("01", p))
    return out


def load_requests(args) -> tuple[list[dict], list[Path]]:
    """Requests from files and --request, and the DBC files that decode them."""
    reqs, dbcs = [], [Path(d) for d in args.dbc or []]
    for f in args.requests or []:
        doc = json.loads(Path(f).read_text(encoding="utf-8"))
        reqs += doc["requests"]
        for d in doc.get("dbc_files", []) if not args.dbc else []:
            name = Path(d["file"]).name
            dbcs += [p for p in (Path(f).parent / f"{c}{name}" for c in ("", "can1-", "can2-", "can3-", "can4-")) if p.exists()]
    reqs += [parse_request(t) for t in args.request or []]
    return reqs, list(dict.fromkeys(dbcs))


def split_refused(reqs: list[dict], allow_sessions: bool) -> tuple[list[dict], Counter]:
    ok, refused = [], Counter()
    for r in reqs:
        why = uds.check_request(r, allow_sessions)
        if why:
            refused[why] += 1
        else:
            ok.append(r)
    return ok, refused


def show_plan(args, reqs: list[dict], refused: Counter) -> None:
    ecus = {(r["tx_id"], r["rx_id"], r.get("tx_ext_addr")) for r in reqs}
    if reqs:
        services = ", ".join(f"{s} ({uds.READ_SERVICES[int(s, 16)]})" for s in sorted({r["service"] for r in reqs}))
        print(f"{len(reqs)} requests to {len(ecus)} ECUs, one every {args.spacing_ms} ms "
              f"({len(reqs) * args.spacing_ms / 1000:.1f} s per round). Services: {services}")
    if args.obd2 is not None:
        print(f"OBD2 on the functional ID: {args.obd2 or 'all PIDs that the car reports as supported'}")
    sessions = sorted({r["session"] for r in reqs if r.get("session")})
    if sessions:
        print(f"  Switches ECUs to diagnostic session {', '.join(sessions)} (10 xx). They leave it 5 s after the last request")
    for why, n in refused.items():
        print(f"  Skipped {n}: {why}")


# ---------------------------------------------------------------------------
# Bus
# ---------------------------------------------------------------------------
def open_bus(cfg: dict, listen_only: bool) -> can.BusABC:
    if cfg["interface"] == "virtual":
        return can.Bus(interface="virtual", channel=cfg["channel"], receive_own_messages=True)
    start, told = time.monotonic(), False
    while True:
        try:
            return can.Bus(interface=cfg["interface"], channel=cfg["channel"], listen_only=listen_only, error_frames=True,
                           timing=common.make_timing(cfg["nominal"], cfg["data"], cfg["sample_point"]),
                           receive_own_messages=True, auto_reset=False, shutdown_timeout=0.5)
        except can.CanInitializationError as exc:
            # Windows can lose the .local name of a connected device for up to a minute; other errors: one short retry
            if time.monotonic() - start > (OPEN_RETRY_S if "resolve" in str(exc) else 3):
                raise
            if not told:
                told = True
                print(f"  {exc}. Trying again for a moment ...", flush=True)
            time.sleep(2)


def listen(cfg: dict, reqs: list[dict]) -> bool:
    """Listen only, before anything is sent. Exits if the bit rate is wrong. -> Is there traffic?"""
    mon = uds.Monitor()
    with open_bus(cfg, listen_only=True) as bus, can.Notifier(bus, [mon]):
        time.sleep(LISTEN_S)
    if mon.errors:
        raise SystemExit(f"ERROR: {mon.errors} error frames at {cfg['nominal']} bit/s: Wrong bit rate or wiring. Nothing was "
                         "sent.\nRun detect_bus.py (cansub-reverse-engineering), or pass another --bitrate.")
    print(f"Listened {LISTEN_S:g} s: " + (f"{mon.frames} frames, {len(mon.ids)} IDs, no errors" if mon.frames else
                                           "No traffic. Normal for an OBD2 connector behind a gateway"))
    other = sorted({r["tx_id"] for r in reqs if int(r["tx_id"], 16) in mon.ids} | {f"{i:03X}" for i in uds.FUNCTIONAL if i in mon.ids})
    if other:
        print(f"  [!] Another device already sends diagnostic requests ({', '.join(other)}): An OBD2 dongle, data logger or "
              "workshop tester. Remove it, or answers can get mixed up.")
    return mon.frames > 0


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def fmt_values(values: dict, limit: int = 4) -> str:
    items = [f"{k} = {v:.6g}{f' {u}' if u else ''}" if isinstance(v, (int, float)) else f"{k} = {v}"
             for k, (v, u) in list(values.items())[:limit]]
    return ", ".join(items) + (f", +{len(values) - limit} more" if len(values) > limit else "")


def describe(r: dict, a: uds.Answer) -> str:
    want = r.get("response_length")
    if want and len(a.payload) != want:
        a.note = f"{len(a.payload)} bytes, expected {want}"
    text = fmt_values(a.values)
    if r["service"] == "09" and len(a.payload) > 3:
        text = "".join(chr(b) for b in a.payload[3:] if 32 <= b < 127)
    return (text or a.payload.hex(" ").upper()[:60]) + (f"   [!] {a.note}" if a.note else "")


def scan_round(client: uds.Client, decoder: uds.Decoder, reqs: list[dict], spacing: float) -> list[tuple[dict, uds.Answer]]:
    """Each request once, printed as it goes."""
    rows = []
    for r in reqs:
        t0 = time.monotonic()
        for a in client.ask(r):
            if a.status == "answered":
                a.values = decoder.decode(r, a)
                print(f"  {uds.request_name(r):<22} {a.rx_id:<9} {describe(r, a)}", flush=True)
            rows.append((r, a))
        time.sleep(max(0.0, spacing - (time.monotonic() - t0)))
    failed = Counter((r["rx_id"] or "", a.status, a.note) for r, a in rows if a.status != "answered")
    for (rx, status, note), n in failed.items():
        which = [uds.request_name(r) for r, a in rows if (r["rx_id"] or "", a.status, a.note) == (rx, status, note)]
        print(f"  {status + (f' ({note})' if note else '')}: {n} {f'from {rx} ' if rx else ''}- {', '.join(which[:4])}"
              + (f", +{n - 4} more" if n > 4 else ""))
    return rows


def write_scan(args, cfg: dict, rows: list, refused: Counter) -> None:
    out = Path("temp-output") / f"scan_{args.label}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "label": args.label, "channel": cfg["channel"], "bitrate": cfg["nominal"],
        "time": time.strftime("%Y-%m-%dT%H:%M:%S"), "skipped": dict(refused),
        "requests": [{k: r.get(k) for k in ("tx_id", "rx_id", "tx_ext_addr", "rx_ext_addr", "service", "did", "session")}
                     | {"status": a.status, "note": a.note, "answer_id": a.rx_id, "length": len(a.payload),
                        "expected_length": r.get("response_length"), "payload": a.payload.hex().upper(),
                        "values": {k: {"value": v, "unit": u} for k, (v, u) in a.values.items()}} for r, a in rows],
    }, indent=1, default=str), encoding="utf-8")
    n = Counter(a.status for _, a in rows)
    print(f"\n{n['answered']} of {len(rows)} answered" + "".join(f", {v} {k}" for k, v in n.items() if k != "answered")
          + f"\nWrote {out}")


def poll(client, decoder, rows, args, mon) -> None:
    reqs = list({id(r): r for r, a in rows if a.status == "answered"}.values())
    spacing = args.spacing_ms / 1000
    print(f"\nPolling {len(reqs)} requests, each every {max(spacing * len(reqs), spacing):.2g} s, for {args.duration:g} s",
          flush=True)
    asked, answered, ranges = Counter(), Counter(), {}
    start = last_ok = last_print = time.monotonic()
    why = ""
    try:
        while not why and time.monotonic() - start < args.duration:
            for r in reqs:
                t0 = time.monotonic()
                asked[id(r)] += 1
                answers = [a for a in client.ask(r) if a.status == "answered"]
                answered[id(r)] += bool(answers)
                for a in answers:
                    last_ok = t0
                    for k, (v, u) in decoder.decode(r, a).items():
                        if isinstance(v, (int, float)):
                            lo, hi, _ = ranges.get((a.rx_id, k), (v, v, u))
                            ranges[(a.rx_id, k)] = (min(lo, v), max(hi, v), u)
                if t0 - last_ok > SILENT_STOP_S:
                    why = f"no answer for {SILENT_STOP_S:g} s (ignition off?)"
                    break
                if t0 - last_print > 10:
                    last_print = t0
                    print(f"  {t0 - start:5.0f} s  {mon.frames} frames, {sum(answered.values())} answers", flush=True)
                time.sleep(max(0.0, spacing - (time.monotonic() - t0)))
                if time.monotonic() - start >= args.duration:
                    break
    except KeyboardInterrupt:
        why = "Ctrl+C"
    except (uds.BusProblem, can.CanError) as exc:  # ignition off, or the CANsub is gone: keep what was logged
        why = str(exc)
    if why:
        print(f"Stopped early: {why}")
    for r in reqs:
        n, k = asked[id(r)], answered[id(r)]
        print(f"  {uds.request_name(r):<22} answered {k} of {n}" + ("" if k >= 0.9 * n else "   [!]"))
    moving = [(k, v) for k, v in ranges.items() if v[0] != v[1]]
    for (rx, name), (lo, hi, unit) in moving[:40]:
        print(f"    {rx} {name}: {lo:.5g} .. {hi:.5g} {unit}")
    if len(ranges) > len(moving[:40]):
        print(f"    ({len(ranges) - len(moving[:40])} more signals, {len(ranges) - len(moving)} of them did not change)")


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
def add_obd2(client: uds.Client, args, spacing: float) -> list[dict]:
    """Find the ECUs that answer OBD2 and build the requests (11-bit IDs first, then 29-bit)."""
    for i, tx in enumerate(("7DF", "18DB33F1")):
        time.sleep(spacing if i else 0)
        found = client.discover(tx, spacing)
        if found:
            print(f"OBD2 on {tx}: " + ", ".join(f"{rx} ({len(p)} PIDs)" for rx, p in sorted(found.items())))
            supported = sorted(set().union(*found.values()))
            pids = parse_pids(args.obd2) if args.obd2 else [("01", f"{p:02X}") for p in supported if p % 0x20]
            missing = [p for s, p in pids if s == "01" and int(p, 16) not in supported]
            if missing:
                print(f"  Not supported by this car: {', '.join(missing)}")
            return [uds.make_request(tx, None, s, p) for s, p in pids if p not in missing or s != "01"]
    print("OBD2: No answer on 7DF or 18DB33F1 (ignition on? Some EVs do not answer standard OBD2)")
    return []


def run(args, cfg: dict, reqs: list[dict], refused: Counter, dbcs: list[Path]) -> int:
    decoder = uds.Decoder(dbcs, OBD2_DBC)
    traffic = listen(cfg, reqs)
    spacing = args.spacing_ms / 1000
    trace = None
    if args.cmd == "poll":
        trace = Path("temp-output") / f"trace_{args.label}.csv"
        trace.parent.mkdir(parents=True, exist_ok=True)
    mon = uds.Monitor()
    with open_bus(cfg, listen_only=False) as bus:
        logger = can.Logger(str(trace)) if trace else None
        # short timeout: the bus can only close once the notifier has stopped
        notifier = can.Notifier(bus, [mon] + ([capture._DataOnly(logger)] if logger else []), timeout=0.05)
        client = uds.Client(bus, notifier, mon, args.allow_sessions, args.timeout,
                            uds.ACK_S if traffic else uds.ACK_SILENT_S)
        try:
            if args.obd2 is not None:
                reqs = reqs + add_obd2(client, args, spacing)
            rows = scan_round(client, decoder, reqs, spacing)
            write_scan(args, cfg, rows, refused)
            ok = any(a.status == "answered" for _, a in rows)
            if ok and args.cmd == "poll":
                poll(client, decoder, rows, args, mon)
        except (uds.BusProblem, can.CanError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            ok = False
        finally:
            client.stop()
            time.sleep(0.1)
            notifier.stop()  # also closes the log
    if mon.errors:
        print(f"  [!] {mon.errors} error frames on the bus")
    if trace:
        print(f"Wrote {trace}  ({mon.frames} frames received, {mon.sent} sent)")
        if ok:
            print(f"\nNext: python decode_reference.py --trace {trace} --dbc {(dbcs or [OBD2_DBC])[0]}"
                  "   (cansub-reverse-engineering)")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", choices=("scan", "poll"))
    ap.add_argument("--requests", action="append", help="uds-requests.json (repeatable)")
    ap.add_argument("--obd2", nargs="?", const="", metavar="PIDS", help="standard OBD2, optionally only these PIDs")
    ap.add_argument("--request", action="append", metavar="TX:RX:SERVICE:DID", help="own request (repeatable)")
    ap.add_argument("--dbc", action="append", help="UDS DBC to decode with (default: those next to --requests)")
    ap.add_argument("--yes-transmit", action="store_true", help="send. Only after the user has agreed")
    ap.add_argument("--allow-sessions", action="store_true", help="also send requests that need 10 xx first. Parked car only")
    ap.add_argument("--duration", type=float, default=60, help="poll: seconds (default 60)")
    ap.add_argument("--spacing-ms", type=int, default=250, help="time between requests (default 250, min 50)")
    ap.add_argument("--timeout", type=float, default=0.5, help="wait for an answer (s)")
    ap.add_argument("--label", default="uds", help="names the output files")
    ap.add_argument("--device", help="CANsub, e.g. the 8-digit ID")
    ap.add_argument("--channel", type=int, help="CANsub channel")
    ap.add_argument("--bitrate", type=int, help="default: from detect_bus.py (temp-output/bus.json)")
    ap.add_argument("--data-bitrate", type=int, default=common.DEFAULT_DATA_BITRATE)
    ap.add_argument("--bus-json", default="temp-output/bus.json")
    ap.add_argument("--selftest", action="store_true", help="test against a simulated car, no hardware")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if args.selftest:
        import selftest
        return selftest.main()
    if not args.cmd:
        ap.error("scan or poll?")
    if args.spacing_ms < MIN_SPACING_MS:
        ap.error(f"--spacing-ms: at least {MIN_SPACING_MS}")

    reqs, dbcs = load_requests(args)
    reqs, refused = split_refused(reqs, args.allow_sessions)
    if args.obd2:
        parse_pids(args.obd2)
    show_plan(args, reqs, refused)
    if not reqs and args.obd2 is None:
        print("ERROR: nothing to send. Use --requests, --obd2 or --request", file=sys.stderr)
        return 1
    if not args.yes_transmit:
        print("\nNothing was sent. Ask the user first (car parked, ignition on), then add --yes-transmit")
        return 0
    try:
        cfg = capture.resolve_config(args.bus_json, args.device, args.channel, args.bitrate, args.data_bitrate)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"CANsub {cfg['channel']} @ {cfg['nominal']} bit/s")
    try:
        return run(args, cfg, reqs, refused, dbcs)
    except can.CanError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
