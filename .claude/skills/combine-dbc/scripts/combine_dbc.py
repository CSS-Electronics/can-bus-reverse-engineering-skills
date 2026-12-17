"""
combine_dbc.py - combine individual single-signal DBCs into one application DBC.

Scans an application's decoding-output folder for per-signal DBC files and merges
them into a single combined DBC at the application level. Re-runnable at any time
as new signals are confirmed.

Layout it expects (produced by the cansub-reverse-engineering skill):
    decoding-output/<application>/<signal>/<signal>.dbc   # inputs (one per signal)
    decoding-output/<application>/<application>.dbc        # combined output

Inputs named canN-<signal>.dbc belong to that CAN channel. The same frame id on another
channel is another message, so each channel gets its own output: canN-<application>.dbc

Signals sharing a CAN frame id are merged into one message; a re-merged signal of
the same name replaces the previous definition (so re-running is idempotent).

Examples:
    python combine_dbc.py --app sensor-to-can
    python combine_dbc.py --app-dir decoding-output/sensor-to-can --out combined.dbc
    python combine_dbc.py --app sensor-to-can --inputs a/a.dbc b/b.dbc
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import cantools


def channel_prefix(path: Path) -> str:
    """"can1-" for can1-<name>.dbc, "" without a channel prefix."""
    m = re.match(r"can\d{1,2}-", path.name, re.I)
    return m.group(0).lower() if m else ""


def _rebuild_message(frame_id, name, is_ext, length, signals):
    return cantools.database.can.Message(
        frame_id=frame_id, name=name, length=length,
        is_extended_frame=is_ext, signals=signals)


def merge_databases(paths: list[Path]) -> cantools.database.Database:
    """Merge several DBCs, combining signals per frame id (replace-by-name)."""
    by_id: dict[int, cantools.database.can.Message] = {}
    for p in paths:
        db = cantools.database.load_file(str(p))
        for m in db.messages:
            if m.frame_id in by_id:
                existing = by_id[m.frame_id]
                names = {s.name for s in m.signals}
                kept = [s for s in existing.signals if s.name not in names]
                # keep the observed payload length from the inputs (build_dbc writes
                # the trace's DLC), not the extent of the signals decoded so far
                by_id[m.frame_id] = _rebuild_message(
                    m.frame_id, existing.name, existing.is_extended_frame,
                    max(existing.length, m.length), kept + list(m.signals))
            else:
                by_id[m.frame_id] = m
    return cantools.database.Database(messages=list(by_id.values()))


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--app", help="application name under --base, e.g. sensor-to-can")
    g.add_argument("--app-dir", help="explicit application folder path")
    ap.add_argument("--base", default="decoding-output",
                    help="base folder holding applications (default decoding-output)")
    ap.add_argument("--inputs", nargs="+",
                    help="explicit signal-DBC paths (relative to the app dir) "
                         "instead of auto-scanning */*.dbc")
    ap.add_argument("--out", help="combined DBC path (default <app-dir>/<app>.dbc)")
    args = ap.parse_args()

    app_dir = Path(args.app_dir) if args.app_dir else Path(args.base) / args.app
    if not app_dir.is_dir():
        print(f"ERROR: application folder not found: {app_dir}", file=sys.stderr)
        return 1
    app_name = app_dir.name

    out = Path(args.out) if args.out else app_dir / f"{app_name}.dbc"

    # Gather per-signal DBCs. Default: one folder level down (decoding-output/
    # <app>/<signal>/<signal>.dbc) — this naturally excludes the combined <app>.dbc
    # that sits at the app-dir root.
    if args.inputs:
        paths = [app_dir / p for p in args.inputs]
    else:
        paths = sorted(app_dir.glob("*/*.dbc"))
    paths = [p for p in paths if p.resolve() != out.resolve()]
    groups = {}
    for p in paths:
        groups.setdefault(channel_prefix(p), []).append(p)
    if args.out and len(groups) > 1:
        print("ERROR: the inputs are for several CAN channels (" + ", ".join(
            g.rstrip("-") or "no prefix" for g in sorted(groups)) + "), so they cannot go in one --out "
            "file. Leave out --out (one DBC per channel), or pick one channel with --inputs.", file=sys.stderr)
        return 1

    missing = [p for p in paths if not p.is_file()]
    if missing:
        print("ERROR: missing input DBC(s): " + ", ".join(str(m) for m in missing),
              file=sys.stderr)
        return 1
    if not paths:
        print(f"ERROR: no signal DBCs found under {app_dir} (looked for */*.dbc).",
              file=sys.stderr)
        return 1

    if "" in groups and len(groups) > 1:
        print("[!] Some inputs have no canN- prefix: they are combined separately. Add the prefix "
              "if you know their channel: " + ", ".join(p.name for p in groups[""]))
    for prefix, group in sorted(groups.items()):
        combine(group, out if args.out else app_dir / f"{prefix}{app_name}.dbc", app_name)
    return 0


def combine(paths: list[Path], out: Path, app_name: str) -> None:
    print(f"Combining {len(paths)} signal DBC(s) for '{app_name}':")
    for p in paths:
        print(f"  + {p}")

    db = merge_databases(paths)
    out.parent.mkdir(parents=True, exist_ok=True)
    # newline="" preserves cantools' CRLF line endings verbatim; without it,
    # text-mode writing on Windows translates each \n to \r\n, yielding \r\r\n.
    out.write_text(db.as_dbc_string(), encoding="utf-8", newline="")

    total_sigs = sum(len(m.signals) for m in db.messages)
    print(f"\nWrote {out}: {len(db.messages)} message(s) / {total_sigs} signal(s).")
    for m in sorted(db.messages, key=lambda m: m.frame_id):
        names = ", ".join(s.name for s in m.signals)
        print(f"  0x{m.frame_id:X}: {names}")


if __name__ == "__main__":
    raise SystemExit(main())
