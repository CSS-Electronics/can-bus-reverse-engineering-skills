"""Find a car, see which data exists for it, and download DBC files and request lists. Python standard library only.

    python vehicle_dbc.py kia ev6                                      # search; with one match, show what exists
    python vehicle_dbc.py kia-ev6 --year 2023 --find speed             # signals with this text in name or description
    python vehicle_dbc.py kia-ev6 --year 2023 --out dbc                # download DBC files and request list
    python vehicle_dbc.py kia-ev6 --year 2023 --signals "*soc*" --out dbc --canedge 1   # + transmit list for CAN1

The file works on its own: Copy it to another project (e.g. an AI skill). It reads the data from our server (DATA).

Files in --out: the DBC files for the model year, <car>-vehicle.json (overview: OBD2 PIDs, flags, sources and licenses),
<car>-uds-requests.json (the selected requests, all fields filled in; format: dist/README.md) and with --canedge
<car>-canedge-transmit.json (only the transmit list: merge it in the CANedge configuration editor, set the channel to
Normal mode and the car's bit rate).
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
import time
import urllib.request
from pathlib import Path, PurePosixPath

WEB_APP = "https://www.csselectronics.com/pages/vehicle-dbc-file-lookup"
DATA = "https://canlogger.csselectronics.com/tools/vehicle-dbc/data/v1"

# --- data format: values left out of uds-requests.json (a published contract, see dist/README.md) ---
REQUEST_DEFAULTS = {
    "addressing": "normal", "tx_ext_addr": None, "rx_ext_addr": None, "fc_required": False, "session": None,
    "suggested_period_s": None, "years": None, "unverified_years": None, "unverified": False, "confirmed_years": [],
    "obd2": False, "source_ref": None,
}
SIGNAL_DEFAULTS = {"unit": "", "description": "", "group": "", "source_name": ""}

# --- CANedge limits ---
MAX_FRAMES = 224        # transmit entries of all channels combined
MAX_DATA_BYTES = 4096


def expand(request: dict) -> dict:
    """A request with its default values, and the fields that follow from its IDs, filled in."""
    r = {**REQUEST_DEFAULTS, **request}
    ext = len(r["tx_id"]) == 8
    r["id_format"] = "extended" if ext else "standard"
    if r["addressing"] == "extended":  # settings for python-can + can-isotp
        r["isotp"] = {"addressing_mode": "Extended_29bits" if ext else "Extended_11bits",
                      "txid": f"{int(r['tx_id'], 16):#x}", "rxid": f"{int(r['rx_id'], 16):#x}",
                      "target_address": f"{int(r['tx_ext_addr'], 16):#04x}",
                      "source_address": f"{int(r['rx_ext_addr'], 16):#04x}"}
    r["signals"] = [{**SIGNAL_DEFAULTS, **s} for s in r["signals"]]
    return r


# --- model years ---
def applies(years: dict | None, year: int | None) -> bool:
    """Year filter of a request: None (all), {"years": [...]}, {"from": a, "to": b} or one of the two. from > to wraps."""
    if not years or year is None:
        return True
    if year in (years.get("years") or ()):
        return True
    lo, hi = years.get("from"), years.get("to")
    if lo is not None and hi is not None:
        return lo <= year <= hi if lo <= hi else year <= hi or year >= lo
    return (lo is not None and year >= lo) or (hi is not None and year <= hi)


def covers(band: str | None, year: int | None) -> bool:
    """Model years of a UDS DBC: None (all), "<=2017", "2018+" or "2015-2017"."""
    if not band or year is None:
        return True
    if band.startswith("<="):
        return year <= int(band[2:])
    if band.endswith("+"):
        return year >= int(band[:-1])
    lo, hi = map(int, band.split("-"))
    return lo <= year <= hi


def is_unverified(r: dict, year: int | None) -> bool:
    """The source has not confirmed this request for the car (and model year)."""
    return r["unverified"] or (year is not None and bool(r["unverified_years"]) and applies(r["unverified_years"], year))


def band_file(doc: dict, year: int, addressing: str = "normal") -> str | None:
    """DBC file of the model year, when the car has several for this addressing (None if it has one)."""
    files = [f for f in doc["dbc_files"] if f.get("addressing", "normal") == addressing]
    return next((f["file"] for f in files if covers(f["years"], year)), None) if len(files) > 1 else None


# --- selection and transmit list ---
def select(doc: dict, signals: list[str], groups: list[str], year: int | None, verified_only: bool,
           addressing: str = "all") -> tuple[list, list]:
    """Returns (requests to send, signal names matched). Signal patterns: fnmatch, case-insensitive."""
    pats = [p.strip().lower() for p in signals if p.strip()]
    grps = {g.strip().lower() for g in groups if g.strip()}
    used = set()
    out = []
    for r in doc["requests"]:
        if addressing != "all" and r.get("addressing", "normal") != addressing:
            continue
        if not applies(r["years"], year) or (verified_only and is_unverified(r, year)):
            continue
        if pats or grps:
            hit = [s["name"] for s in signals_for(doc, r, year)
                   if any(fnmatch.fnmatch(s["name"].lower(), p) for p in pats) or s.get("group", "").lower() in grps]
            if not hit:
                continue
            used.update(hit)
        out.append(r)
    missing = [p for p in pats if not any(fnmatch.fnmatch(n.lower(), p) for n in used)]
    if missing:
        raise SystemExit(f"no signal matches: {', '.join(missing)} (names as in the DBC / uds-requests.json)")
    return out, sorted(used)


def signals_for(doc: dict, r: dict, year: int | None) -> list[dict]:
    """Signals of a request that the DBC file of the model year holds."""
    band = band_file(doc, year, r.get("addressing", "normal")) if year is not None else None
    return [s for s in r["signals"] if band is None or band in s.get("dbc_files", [band])]


def frame(data: list[int], pad: int) -> str:
    return bytes(data + [pad] * (8 - len(data))).hex().upper()


def send_id(r: dict) -> str:
    """CAN ID a request is sent to. A long response needs a Flow Control frame, and that must go to the one ECU that
    answers (ISO 15765-4). So a request to all ECUs (7DF, 18DB33F1) with a long response goes to that ECU instead:
    7ED -> 7E5, 18DAF1xx -> 18DAxxF1. The source lists these requests with the functional ID (OBDb, MG cars)."""
    tx, rx = r["tx_id"], r["rx_id"]
    if not (r["fc_required"] and tx in ("7DF", "18DB33F1")):
        return tx
    return f"{int(rx, 16) - 8:X}" if len(rx) == 3 else f"18DA{rx[-2:]}F1"


def send_order(reqs: list[dict]) -> list[dict]:
    """Requests in the order they are sent, each frame once. Several ECUs can answer the same request (e.g. 7DF 22 B001
    in MG cars): it is sent once, with a Flow Control frame and a session if any of them needs one."""
    out: dict[tuple, dict] = {}
    for r in sorted(({**r, "tx_id": send_id(r)} for r in reqs), key=lambda r: (r["tx_id"], r["service"], r["did"])):
        key = (r["tx_id"], r.get("tx_ext_addr"), r["service"], r["did"])
        if key in out:
            m = out[key]
            m["fc_required"] = m["fc_required"] or r["fc_required"]
            m["session"] = m.get("session") or r.get("session")
        else:
            out[key] = r
    return list(out.values())


def build_transmit(reqs: list[dict], spacing_ms: int, pad: int = 0xAA, log: bool = False) -> list[dict]:
    """CANedge transmit entries: one request every `spacing_ms`, all in one cycle. Same timing as the OBD tool of the
    CANedge configuration editor. The vehicle DBC lookup app has the same function (src/data/transmit.ts)."""
    entries: list[dict] = []
    session_done = set()
    slots = 0  # a Flow Control frame shares the slot of its request
    fc_offset = min(50, spacing_ms // 20 * 10)
    for r in send_order(reqs):
        ext = r["id_format"] == "extended"
        tx = r["tx_id"]

        def add(name, data, delay):
            entries.append({"name": name[:16], "state": 1, "id_format": 1 if ext else 0, "frame_format": 0,
                            "brs": 0, "log": 1 if log else 0, "period": 0, "delay": delay, "id": tx, "data": data})
        ea = [int(r["tx_ext_addr"], 16)] if r.get("tx_ext_addr") else []  # extended addressing: address byte first
        tag = f"{tx[-3:]}x{r['tx_ext_addr']}" if ea else tx[-4:]
        if r.get("session") and (tx, *ea, r["session"]) not in session_done:
            session_done.add((tx, *ea, r["session"]))
            add(f"DS_10{r['session']}_{tag}", frame([*ea, 0x02, 0x10, int(r["session"], 16)], pad),
                slots * spacing_ms)
            slots += 1
        req = [int(r["service"], 16), *bytes.fromhex(r["did"])]
        add(f"SF_{r['service']}{r['did']}_{tag}", frame([*ea, len(req), *req], pad), slots * spacing_ms)
        if r["fc_required"]:
            add(f"FC_{r['service']}{r['did']}_{tag}", frame([*ea, 0x30, 0x00, 0x00], 0x00),
                slots * spacing_ms + fc_offset)
        slots += 1
    for e in entries:
        e["period"] = slots * spacing_ms
    return entries


def check_limits(entries: list[dict]) -> None:
    nbytes = sum(len(e["data"]) // 2 for e in entries)
    if len(entries) > MAX_FRAMES or nbytes > MAX_DATA_BYTES:
        raise SystemExit(f"{len(entries)} frames / {nbytes} bytes exceed the CANedge transmit limits "
                         f"({MAX_FRAMES} / {MAX_DATA_BYTES}); select fewer signals (--signals)")


def transmit_config(entries: list[dict], channel: int) -> dict:
    """Partial configuration for the CANedge configuration editor: only the transmit list, no channel settings."""
    return {f"can_{channel}": {"transmit": entries}}


# --- reading the data ---
def get(base: str, rel: str) -> bytes:
    """One file from the server (or, for development, from a local dist/ folder)."""
    if not base.startswith(("http://", "https://")):
        return (Path(base) / rel).read_bytes()
    req = urllib.request.Request(f"{base.rstrip('/')}/{rel}", headers={"User-Agent": "vehicle-dbc/1"})
    for wait in (2, 4, 6, 8, 0):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except OSError as e:  # includes URLError and HTTPError
            if getattr(e, "code", None) == 429 and wait:  # many quick requests: the server wants a short pause
                time.sleep(wait)
                continue
            raise SystemExit(f"Could not read the vehicle data from our server ({e}).\n"
                             f"Try again later, or use the web app: {WEB_APP}") from None


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def search(index: dict, words: list[str]) -> list[dict]:
    """Cars whose make + model contain every word; an exact key or name wins."""
    query = norm("".join(words))
    hits = []
    for v in index["vehicles"]:
        names = [norm(m + v["model"]) for m in [v["make"], *index["make_aliases"].get(v["make"], [])]]
        if v["key"] == "-".join(words).lower() or query in names:
            return [v]
        if any(all(norm(w) in n for w in words) for n in names):
            hits.append(v)
    return hits


def show(car: dict, year: int | None) -> list[str]:
    """Print what exists for the car. Returns the DBC files for the model year."""
    print(f"{car['make']} {car['model']} ({car['key']})" + (f", model year {year}" if year else ""))
    years = car["years"] or []
    if year and years and year not in years:
        print(f"  NOTE: No data from model year {year}. The data covers {years[0]} to {years[-1]}")
    files = []
    if car["obd2"]:
        pids = {y: p for y, p in car["obd2"]["supported_pids_by_year"].items() if not year or y == str(year)}
        ids = {i for y in pids for i in car["obd2"]["request_ids_by_year"].get(y, [])}
        if year and pids:
            print(f"  OBD2: PIDs answered (request ID {', '.join(sorted(ids)) or 'unknown'}): {' '.join(pids[str(year)])}")
        elif pids:
            print("  OBD2: PIDs answered per model year: " + ", ".join(f"{y}: {len(p)}" for y, p in pids.items()))
    if car["uds"]:
        u = car["uds"]
        print(f"  UDS: {u['requests']} requests, {u['signals']} car-specific signals ({u['signals_verified']} verified), "
              f"{u['signals_obd2']} standard OBD2 signals over UDS")
        files += [d["file"] for d in u["dbc_files"] if covers(d["years"], year)]
        if any(d["addressing"] == "extended" for d in u["dbc_files"]):
            print("  NOTE: *-uds-extaddr*.dbc uses ISO-TP extended addressing: Decode with Python (python-can + can-isotp), "
                  "not yet supported by the CSS MF4 decoders and webCAN")
    for c in car["can"]:
        if c["file"] and (not year or not c["years"] or year in c["years"]):
            print(f"  CAN: {c['name']} ({c['signals']} signals, bus: {c['bus'] or 'unknown'}, {c['source']}). {c['note']}")
            files.append(c["file"])
    for f in car["flags"]:
        print(f"  NOTE: {f['note']} {f['years'] or ''}")
    print("  Sources: " + ", ".join(sorted({f"{s['ref']} ({s['license']})" for s in car["sources"]})))
    return files


def find(doc: dict, text: str, year: int | None, verified_only: bool) -> None:
    """Print the signals that have every word of `text` in their name, description or group."""
    words = text.lower().split()
    n = 0
    for r in doc["requests"]:
        if not applies(r["years"], year) or (verified_only and is_unverified(r, year)):
            continue
        for s in signals_for(doc, r, year):
            if all(w in f"{s['name']} {s['description']} {s['group']}".lower() for w in words):
                unit = f" [{s['unit']}]" if s["unit"] else ""
                mark = "?" if is_unverified(r, year) else " "
                print(f"  {mark} {r['tx_id']} -> {r['rx_id']}  {r['service']} {r['did']}  {s['name']}{unit}: {s['description']}")
                n += 1
    print(f"  {n} signals match (? = request not confirmed for this car). Select them with --signals")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("car", nargs="+", help="make and model, or the car's key")
    ap.add_argument("--year", type=int, help="model year")
    ap.add_argument("--find", metavar="TEXT", help="list the UDS signals with this text in their name or description")
    ap.add_argument("--signals", default="", help='comma-separated signal names or patterns, e.g. "*soc*,HVBAT_V"')
    ap.add_argument("--verified-only", action="store_true", help="skip requests the source has not confirmed for this car")
    ap.add_argument("--out", type=Path, help="download to this folder")
    ap.add_argument("--canedge", type=int, choices=(1, 2), metavar="CHANNEL", help="also write a CANedge transmit list (1 or 2)")
    ap.add_argument("--spacing-ms", type=int, default=250, help="transmit list: time between requests (default 250)")
    ap.add_argument("--base", default=DATA, help="for development: local dist/ folder, or another URL")
    a = ap.parse_args(argv)
    if a.canedge and not a.out:
        ap.error("--canedge needs --out")
    if a.spacing_ms % 10 or not 20 <= a.spacing_ms <= 10000:
        ap.error("--spacing-ms must be 20 to 10000 in steps of 10 ms (CANedge)")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    index = json.loads(get(a.base, "index.json"))
    hits = search(index, a.car)
    if len(hits) != 1:
        print(f"{len(hits)} cars match" + (":" if hits else ". Try only the make, or another spelling"))
        for v in hits:
            print(f"  {v['key']:<36} {'-'.join(map(str, v['years'])) if v['years'] else ''}")
        return 1
    raw_car = get(a.base, f"vehicles/{hits[0]['key']}.json")
    car = json.loads(raw_car)
    files = show(car, a.year)

    doc, reqs = None, []
    if car["uds"]:
        doc = json.loads(get(a.base, car["uds"]["requests_file"]))
        doc["requests"] = [expand(r) for r in doc["requests"]]
        if a.find:
            find(doc, a.find, a.year, a.verified_only)
            return 0
        reqs, matched = select(doc, a.signals.split(","), [], a.year, a.verified_only)
        print(f"  Selected: {len(reqs)} requests" + (f", {len(matched)} signals: {', '.join(matched)}" if a.signals else ""))
    elif a.find or a.signals or a.canedge:
        raise SystemExit("no UDS requests for this car")

    print()
    if not a.out:
        print("DBC files (download with --out <folder>):\n" + "\n".join(f"  {f}" for f in files))
        return 0
    a.out.mkdir(parents=True, exist_ok=True)

    def save(name: str, data: bytes) -> None:
        (a.out / name).write_bytes(data)
        print(f"saved {a.out / name}")
    stem = f"{car['key']}{f'-{a.year}' if a.year else ''}"
    for f in files:
        save(PurePosixPath(f).name, get(a.base, f))
    save(f"{car['key']}-vehicle.json", raw_car)
    if doc:
        head = {k: v for k, v in doc.items() if k != "requests"}
        lines = ",\n".join(json.dumps(r, ensure_ascii=False) for r in reqs)
        save(f"{stem}-uds-requests.json", (json.dumps(head, ensure_ascii=False)[:-1] + ', "requests": [\n' + lines + "\n]}\n").encode())
    if a.canedge:
        entries = build_transmit(reqs, a.spacing_ms)
        check_limits(entries)
        save(f"{stem}-canedge-transmit.json", (json.dumps(transmit_config(entries, a.canedge), indent=2) + "\n").encode())
        print(f"  {len(entries)} transmit entries, each request every {entries[0]['period'] / 1000:g} s" if entries else "  no requests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
