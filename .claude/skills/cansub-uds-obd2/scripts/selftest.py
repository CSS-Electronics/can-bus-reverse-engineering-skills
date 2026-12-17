"""Self-test of uds_obd2.py against a simulated car on a virtual bus: python uds_obd2.py --selftest"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import time
from pathlib import Path

import can
import uds_client as uds
import uds_obd2 as cli
import common

R = uds.make_request


def car_requests() -> tuple[list[dict], dict]:
    reqs = [R("7E4", "7EC", "22", "0101", response_length=62),              # multi-frame
            R("7E4", "7EC", "22", "0105", response_length=45),              # pending first
            R("7E4", "7EC", "22", "0106", response_length=20),              # shorter than stated
            R("770", "778", "22", "BC01", response_length=8),               # no answer
            R("770", "778", "22", "BC02", response_length=8),               # negative
            R("770", "778", "22", "BC03", response_length=8),               # locked
            R("7E0", "7E8", "21", "01", response_length=30),
            R("7DF", "7E9", "22", "1E1C", response_length=20),              # UDS on the functional ID
            R("18DA10F1", "18DAF110", "22", "F40C", response_length=270),   # 29-bit, long
            R("6F1", "607", "22", "DDBC", "07", "F1", response_length=40),  # extended addressing: one TX ID, two ECUs
            R("6F1", "612", "22", "4001", "12", "F1", response_length=6),
            R("18DB0700", "18DB0607", "22", "D001", "07", "F1", response_length=25),
            R("797", "79A", "22", "1234", session="C0", response_length=12)]
    n = uds.request_name
    return reqs, {n(reqs[1]): "pending", n(reqs[2]): "short", n(reqs[3]): "silent", n(reqs[4]): "negative",
                  n(reqs[5]): "locked"}


OBD2 = {"7E8": {0x00: bytes.fromhex("00180001"), 0x20: bytes.fromhex("00000000"), 0x0C: bytes.fromhex("1AF8"),
                0x0D: bytes([50])},
        "7E9": {0x00: bytes.fromhex("00080000"), 0x0D: bytes([51])}}


def run_cli(channel: str, argv: list[str]) -> tuple[int, str]:
    cli.capture.resolve_config = lambda *a, **k: {"interface": "virtual", "channel": channel, "nominal": 500_000,
                                                  "data": 500_000, "sample_point": 80.0}
    out = io.StringIO()
    out.reconfigure = lambda **k: None  # only real consoles have it
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            rc = cli.main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
            print(exc.code)
    return rc, out.getvalue()


def main() -> int:
    ok = True

    def check(name: str, good: bool, detail="") -> None:
        nonlocal ok
        ok &= bool(good)
        print(f"  {name} -> {'OK' if good else f'FAIL {detail}'}")

    # --- safety rules ---
    allowed = all(uds.check_request(R("7E4", "7EC", s, d), False) is None for s, d in
                  (("01", "0C"), ("09", "02"), ("21", "01"), ("22", "F190")))
    refused = [s for s in range(0x100) if s not in uds.READ_SERVICES and uds.check_request(R("7E4", "7EC", f"{s:02X}", "0101"), True)]
    check("only read services pass", allowed and len(refused) == 252)
    ses = {s: [uds.check_request(R("7E4", "7EC", "22", "0101", session=s), a) for a in (False, True)] for s in ("03", "C0", "02", "82")}
    check("sessions need opt-in, programming session never",
          ses["03"][0] and not ses["03"][1] and ses["C0"][0] and not ses["C0"][1] and ses["02"][1] and ses["82"][1], ses)
    check("identical request and response ID refused", uds.check_request(R("7E4", "7E4", "22", "0101"), True))

    old = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            reqs, special = car_requests()
            Path("r.json").write_text(json.dumps({"requests": reqs}), encoding="utf-8")
            car = uds.SimulatedCar(can.Bus(interface="virtual", channel="st-car"), reqs, special, OBD2)
            bus = can.Bus(interface="virtual", channel="st-car", receive_own_messages=True)
            mon = uds.Monitor()
            notifier = can.Notifier(bus, [mon])
            client = uds.Client(bus, notifier, mon)

            # the send function itself refuses, whatever calls it
            stack, bad = client.stack_for(0x7E4, 0x7EC), 0
            for p in (b"\x2e\x01\x01\x00", b"\x27\x01", b"\x11\x01", b"\x31\x01\x00\x00", b"\x14\xff\xff\xff", b"\x10\x03", b"\x3e\x00"):
                try:
                    client._send(stack, 0x7E4, p)
                except PermissionError:
                    bad += 1
            client.allow_sessions = True
            for p in (b"\x10\x02", b"\x10\x82", b"\x10\x03\x00"):
                try:
                    client._send(stack, 0x7E4, p)
                except PermissionError:
                    bad += 1
            time.sleep(0.1)
            check("send function refuses writes, security access, resets, programming session", bad == 10 and not car.log, (bad, car.log))

            # --- every kind of answer ---
            got = {uds.request_name(r): client.ask(r)[0] for r in reqs}
            want = ["answered"] * 3 + ["no answer", "negative", "locked"] + ["answered"] * 7
            check("answers: multi-frame, pending, negative, locked, silent, 21, functional, 29-bit, extended addressing, session",
                  [a.status for a in got.values()] == want, [(k, a.status, a.note) for k, a in got.items()])
            length_ok = all(len(a.payload) == r["response_length"] - (special.get(uds.request_name(r)) == "short")
                            for r, a in zip(reqs, got.values()) if a.status == "answered")
            check("payloads complete (up to 270 bytes)", length_ok, {k: len(a.payload) for k, a in got.items()})
            n = sum(q[:2] == b"\x10\xC0" for q in car.log)
            client.ask(reqs[-1])
            check("session is kept, not requested each time", n == 1 and sum(q[:2] == b"\x10\xC0" for q in car.log) == 1, n)
            found = client.discover("7DF", 0.01)
            check("OBD2: ECUs and supported PIDs", found == {"7E8": {0x0C, 0x0D, 0x20}, "7E9": {0x0D}}, found)
            check("OBD2: one answer per ECU", sorted((a.rx_id, a.payload[2]) for a in client.ask(R("7DF", None, "01", "0D")))
                  == [("7E8", 50), ("7E9", 51)])
            client.stop(); notifier.stop(); bus.shutdown()

            # --- command line ---
            car.log.clear()
            rc, text = run_cli("st-car", ["scan", "--requests", "r.json", "--obd2"])
            check("without --yes-transmit nothing is sent", rc == 0 and not car.log and "Nothing was sent" in text, text)
            rc, text = run_cli("st-car", ["scan", "--requests", "r.json", "--obd2", "--yes-transmit", "--spacing-ms", "50", "--label", "t"])
            res = json.loads(Path("temp-output/scan_t.json").read_text(encoding="utf-8"))
            rpm = [x for x in res["requests"] if x["did"] == "0C" and x["status"] == "answered"]
            check("scan: 1726 rpm decoded, wrong length and session request reported", rc == 0
                  and rpm[0]["values"]["S01PID0C_EngineRPM"]["value"] == 1726 and "expected 20" in text and "--allow-sessions" in text
                  and not any(q[0] == 0x10 for q in car.log), text)
            rc, text = run_cli("st-car", ["poll", "--request", "6F1/07:607/F1:22:DDBC", "--obd2", "0D", "--yes-transmit",
                                          "--spacing-ms", "50", "--duration", "2", "--label", "p"])
            df = common.load_trace("temp-output/trace_p.csv", rx_only=False)
            rx = common.load_trace("temp-output/trace_p.csv")
            check("poll: raw log holds requests and responses", rc == 0 and {0x6F1, 0x607, 0x7DF, 0x7E8, 0x7E9} <= set(df["id"])
                  and 0x6F1 not in set(rx["id"]), text)
            car.stop(); car.bus.shutdown()

            # --- bus problems ---
            bad_bus = can.Bus(interface="virtual", channel="st-err")
            stop = threading.Event()

            def noise():
                while not stop.wait(0.05):
                    bad_bus.send(can.Message(is_error_frame=True))
            th = threading.Thread(target=noise); th.start()
            rc, text = run_cli("st-err", ["scan", "--obd2", "--yes-transmit"])
            stop.set(); th.join(); bad_bus.shutdown()
            check("error frames while listening: stop before sending", rc == 1 and "Wrong bit rate" in text, text)
            with can.Bus(interface="virtual", channel="st-noack") as b:  # own frames never confirmed
                m = uds.Monitor(); nt = can.Notifier(b, [m]); c = uds.Client(b, nt, m)
                try:
                    c.ask(reqs[0]); stopped = False
                except uds.BusProblem:
                    stopped = True
                c.stop(); nt.stop()
            check("no acknowledge: stop", stopped)
        finally:
            os.chdir(old)
    print(f"uds_obd2 selftest: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1
