"""uds_client.py - read-only UDS / OBD2 client on python-can + can-isotp (used by uds_obd2.py).

One bus and one notifier are shared by the raw log and one ISO-TP stack per ECU, so the log
holds everything: Broadcast traffic, requests and responses.

Safety: check_request() is applied before anything is sent, and again in the send function.
Only services that READ data pass. There is no way to reach writes, resets, routines or
security access (27) from here.
"""
from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import can
import cantools
import isotp

RE_SCRIPTS = Path(__file__).resolve().parents[2] / "cansub-reverse-engineering" / "scripts"
sys.path.insert(0, str(RE_SCRIPTS))
import common  # noqa: E402

READ_SERVICES = {0x01: "OBD2 current data", 0x09: "OBD2 vehicle information",
                 0x21: "ReadDataByLocalIdentifier", 0x22: "ReadDataByIdentifier"}
SESSION_CONTROL = 0x10
PROGRAMMING_SESSION = 0x02
FUNCTIONAL = (0x7DF, 0x18DB33F1)
NRC = {0x10: "general reject", 0x11: "service not supported", 0x12: "sub-function not supported",
       0x13: "wrong length or format", 0x14: "response too long", 0x21: "busy", 0x22: "conditions not correct",
       0x24: "wrong request sequence", 0x31: "not available in this ECU", 0x33: "security access needed",
       0x78: "response pending", 0x7E: "not available in this session", 0x7F: "not available in this session"}
ACK_S = 1.5            # time for our frame to be acknowledged on a busy bus (lower IDs go first)
ACK_SILENT_S = 0.2     # same on a silent bus: short, as the CANsub repeats a frame until someone acknowledges it
PENDING_S = 5.0        # P2*: wait this long after "response pending"
SESSION_IDLE_S = 2.0   # ECUs fall back to the default session after 5 s without a request
PAD = 0xAA
ISOTP_PARAMS = {"tx_padding": PAD, "tx_data_min_length": 8, "stmin": 0, "blocksize": 0}


# ---------------------------------------------------------------------------
# Requests: same fields as <car>-uds-requests.json from the vehicle DBC database
# ---------------------------------------------------------------------------
def make_request(tx: str, rx: str | None, service: str, did: str, tx_ext: str | None = None,
                 rx_ext: str | None = None, **extra) -> dict:
    return {"tx_id": tx.upper(), "rx_id": rx.upper() if rx else None, "tx_ext_addr": tx_ext, "rx_ext_addr": rx_ext,
            "service": service.upper(), "did": did.upper(), "session": None, "response_length": None,
            "signals": [], **extra}


def request_name(r: dict) -> str:
    ext = f"/{r['tx_ext_addr']}" if r.get("tx_ext_addr") else ""
    return f"{r['tx_id']}{ext} {r['service']} {r['did']}"


def check_request(r: dict, allow_sessions: bool) -> str | None:
    """Why this request must not be sent, or None if it may."""
    service = int(r["service"], 16)
    if service not in READ_SERVICES:
        return f"service {r['service']} refused: Only reading is allowed (01, 09, 21, 22)"
    if r.get("session"):
        if int(r["session"], 16) & 0x7F == PROGRAMMING_SESSION:
            return "programming session refused"
        if not allow_sessions:
            return f"needs diagnostic session {r['session']} (--allow-sessions)"
    if r["rx_id"] and r["rx_id"] == r["tx_id"]:
        return "request and response ID are identical"
    if 1 + len(bytes.fromhex(r["did"])) > 6:
        return "request too long"
    return None


@dataclass
class Answer:
    status: str                      # answered / negative / locked / no answer
    rx_id: str = ""
    payload: bytes = b""
    note: str = ""
    values: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Bus side
# ---------------------------------------------------------------------------
class Monitor(can.Listener):
    """Counts frames, error frames and our own acknowledged frames; remembers the IDs on the bus."""

    def __init__(self):
        self.frames = self.errors = self.sent = 0
        self.ids: dict[int, int] = {}
        self.diagnostic: list[can.Message] | None = None  # single frames of unknown ECUs, while discovering

    def on_message_received(self, msg: can.Message) -> None:
        if msg.is_error_frame:
            self.errors += 1
        elif not msg.is_rx:
            self.sent += 1
        else:
            self.frames += 1
            self.ids[msg.arbitration_id] = self.ids.get(msg.arbitration_id, 0) + 1
            if self.diagnostic is not None and is_obd2_response(msg.arbitration_id, msg.is_extended_id):
                self.diagnostic.append(msg)


def is_obd2_response(can_id: int, extended: bool) -> bool:
    return can_id >> 8 == 0x18DAF1 if extended else 0x7E8 <= can_id <= 0x7EF


def physical_request_id(rx: int) -> int:
    """Request ID of one ECU from its response ID: 7E8 -> 7E0, 18DAF110 -> 18DA10F1."""
    return rx - 8 if rx < 0x800 else (rx & 0x1FFF0000) | ((rx & 0xFF) << 8) | ((rx >> 8) & 0xFF)


class EcuStack(isotp.NotifierBasedCanStack):
    """ISO-TP stack that only queues the frames of its own ECU. The base class queues all bus
    traffic once per ECU, which is too slow on a busy bus."""

    def __init__(self, bus, notifier, address, rx_id: int):
        self.rx_id, self.last_error = rx_id, ""
        super().__init__(bus, notifier, address=address, params=ISOTP_PARAMS, error_handler=self._note)

    def _note(self, error) -> None:
        self.last_error = str(error)

    def _on_message_received(self, msg: can.Message) -> None:
        if msg.arbitration_id == self.rx_id and msg.is_rx:
            super()._on_message_received(msg)

    def flush(self) -> None:
        while self.available():
            self.recv()


def make_address(tx: int, rx: int, tx_ext: str | None, rx_ext: str | None, extended_id: bool) -> isotp.Address:
    bits = "29bits" if extended_id else "11bits"
    if tx_ext:
        return isotp.Address(isotp.AddressingMode[f"Extended_{bits}"], txid=tx, rxid=rx,
                             target_address=int(tx_ext, 16), source_address=int(rx_ext, 16))
    return isotp.Address(isotp.AddressingMode[f"Normal_{bits}"], txid=tx, rxid=rx)


class BusProblem(RuntimeError):
    """Nobody acknowledges our frames, or the bus reports errors: Stop sending."""


class Client:
    def __init__(self, bus: can.BusABC, notifier: can.Notifier, monitor: Monitor, allow_sessions: bool = False,
                 timeout: float = 0.5, ack_s: float = ACK_S):
        self.ack_s = ack_s
        self.bus, self.notifier, self.monitor = bus, notifier, monitor
        self.allow_sessions, self.timeout = allow_sessions, timeout
        self.stacks: dict[tuple, EcuStack] = {}
        self.obd2_ecus: dict[str, list[str]] = {}       # functional request ID -> response IDs
        self._session: dict[tuple, tuple[str, float]] = {}  # ECU -> (session, time of the last request)

    # -- sending (the only two functions that put data on the bus) --
    def _send(self, stack: EcuStack | None, tx_id: int, payload: bytes) -> None:
        sid = payload[0]
        session_ok = (sid == SESSION_CONTROL and self.allow_sessions and len(payload) == 2
                      and payload[1] & 0x7F != PROGRAMMING_SESSION)
        if sid not in READ_SERVICES and not session_ok:
            raise PermissionError(f"refusing to send service {sid:02X}")
        before = self.monitor.sent, self.monitor.errors
        if stack is None or tx_id in FUNCTIONAL:  # functional ID: single frame, flow control goes to the ECU's own ID
            data = bytes([len(payload)]) + payload
            self.bus.send(can.Message(arbitration_id=tx_id, is_extended_id=tx_id > 0x7FF, is_fd=False,
                                      data=data.ljust(8, bytes([PAD]))))
        else:
            stack.send(payload)
        self._require_ack(*before)

    def _require_ack(self, sent: int, errors: int) -> None:
        end = time.monotonic() + self.ack_s
        while time.monotonic() < end:
            if self.monitor.sent > sent:
                return
            if self.monitor.errors - errors > 5:
                break
            time.sleep(0.001)
        self.bus.shutdown_timeout = 0.0  # drop the frame at once when the bus is closed
        raise BusProblem("The request was not acknowledged on the bus "
                         f"({self.monitor.errors - errors} error frames). Wrong bit rate, ignition off, "
                         "or no bus on these pins. Stopped sending.")

    # -- receiving --
    def stack_for(self, tx: int, rx: int, tx_ext=None, rx_ext=None, extended_id=False) -> EcuStack:
        if tx in FUNCTIONAL:
            tx = physical_request_id(rx)
        key = (tx, rx, tx_ext)
        if key not in self.stacks:
            self.stacks[key] = EcuStack(self.bus, self.notifier, make_address(tx, rx, tx_ext, rx_ext, extended_id), rx)
            self.stacks[key].start()
        return self.stacks[key]

    def _wait(self, stacks: dict[str, EcuStack], request: bytes, echo: int) -> list[Answer]:
        """Answers to `request` from each stack. `echo`: Number of request bytes the response repeats."""
        end = time.monotonic() + self.timeout
        out: dict[str, Answer] = {}
        while len(out) < len(stacks) and (time.monotonic() < end or any(s.is_rx_active() for s in stacks.values())):
            got = False
            for rx_id, s in stacks.items():
                if rx_id in out or not s.available():
                    continue
                got = True
                p = bytes(s.recv())
                if len(p) > 2 and p[0] == 0x7F and p[1] == request[0]:
                    if p[2] == 0x78:
                        end = time.monotonic() + PENDING_S
                        continue
                    status = "locked" if p[2] == 0x33 else "negative"
                    out[rx_id] = Answer(status, rx_id, p, f"NRC {p[2]:02X} {NRC.get(p[2], 'manufacturer specific')}")
                elif p and p[0] == request[0] + 0x40 and p[1:echo] == request[1:echo]:
                    out[rx_id] = Answer("answered", rx_id, p)
                # anything else: late answer to an earlier request
                if out and len(stacks) > 1:  # several ECUs: the others answer within a few ms
                    end = min(end, time.monotonic() + 0.15)
            if not got:
                time.sleep(0.001)
        for rx_id, s in stacks.items():
            if rx_id in out or not s.last_error:
                continue
            out[rx_id] = Answer("no answer", rx_id, note=f"incomplete: {s.last_error}")
        return list(out.values()) or [Answer("no answer")]

    # -- requests --
    def ask(self, r: dict) -> list[Answer]:
        """Send one request. One answer per ECU (several only for OBD2 on the functional ID)."""
        refused = check_request(r, self.allow_sessions)
        if refused:
            raise PermissionError(refused)
        tx = int(r["tx_id"], 16)
        request = bytes.fromhex(r["service"] + r["did"])
        if r["rx_id"] is None:  # OBD2, all ECUs found by discover()
            stacks = {rx: self.stack_for(tx, int(rx, 16), extended_id=tx > 0x7FF)
                      for rx in self.obd2_ecus.get(r["tx_id"], [])}
            if not stacks:
                return [Answer("no answer")]
        else:
            stacks = {r["rx_id"]: self.stack_for(tx, int(r["rx_id"], 16), r.get("tx_ext_addr"), r.get("rx_ext_addr"),
                                                 len(r["tx_id"]) == 8)}
        for s in stacks.values():
            s.flush()
            s.last_error = ""
        stack = next(iter(stacks.values()))
        ecu = (tx, r["rx_id"], r.get("tx_ext_addr"))
        if r.get("session"):
            active, last = self._session.get(ecu, ("", 0.0))
            if active != r["session"] or time.monotonic() - last > SESSION_IDLE_S:
                switch = bytes([SESSION_CONTROL, int(r["session"], 16)])
                self._send(stack, tx, switch)
                a = self._wait(stacks, switch, 2)[0]
                if a.status != "answered":
                    self._session.pop(ecu, None)
                    return [Answer(a.status, a.rx_id, a.payload, f"session {r['session']}: {a.note or a.status}")]
        self._send(stack, tx, request)
        answers = self._wait(stacks, request, len(request))
        if r.get("session"):
            self._session[ecu] = (r["session"], time.monotonic())
        return answers

    def discover(self, tx_id: str, spacing: float = 0.25) -> dict[str, set[int]]:
        """Which ECUs answer OBD2 on this functional ID, and which service 01 PIDs does each support?"""
        self.monitor.diagnostic = frames = []
        self._send(None, int(tx_id, 16), bytes([0x01, 0x00]))
        time.sleep(self.timeout)
        self.monitor.diagnostic = None
        found: dict[str, set[int]] = {}
        for m in list(frames):
            done = common.Reassembler().feed(m.timestamp, bytes(m.data))
            if done and done[1][:2] == b"\x41\x00" and len(done[1]) >= 6 and m.is_extended_id == (len(tx_id) == 8):
                found[f"{m.arbitration_id:08X}" if m.is_extended_id else f"{m.arbitration_id:03X}"] = pid_bits(done[1])
        self.obd2_ecus[tx_id] = sorted(found)
        base = 0x20
        while base < 0x100 and any(base in p for p in found.values()):
            time.sleep(spacing)
            for a in self.ask(make_request(tx_id, None, "01", f"{base:02X}")):
                if a.status == "answered" and len(a.payload) >= 6:
                    found[a.rx_id] |= pid_bits(a.payload)
            base += 0x20
        return found

    def stop(self) -> None:
        for s in self.stacks.values():
            s.stop()


def pid_bits(payload: bytes) -> set[int]:
    """Supported PIDs from the answer to PID 00, 20, 40, ..."""
    base, bits = payload[1], int.from_bytes(payload[2:6], "big")
    return {base + 1 + i for i in range(32) if bits >> (31 - i) & 1}


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------
class Decoder:
    """Decodes reassembled payloads with UDS DBC files, and OBD2 with the bundled OBD2 DBC."""

    def __init__(self, dbc_files: list[Path], obd2_dbc: Path | None = None):
        self.messages = {}
        for f in dbc_files:
            for m in cantools.database.load_file(str(f), strict=False).messages:
                cfg = common.isotp_config(m)
                if cfg:
                    self.messages[(m.frame_id, cfg["rx_addr"])] = m
        self.obd2 = None
        if obd2_dbc:  # its layout starts with the length byte (the raw CAN frame)
            self.obd2 = next(m for m in cantools.database.load_file(str(obd2_dbc), strict=False).messages
                             if m.name == "OBD_RX")

    def decode(self, r: dict, a: Answer) -> dict[str, tuple[float, str]]:
        """{signal: (value, unit)}; empty if no DBC covers the answer."""
        data, message, skip = a.payload, None, set()
        if r["service"] in ("01", "09"):
            if r["service"] == "01" and len(data) <= 7:
                message, data, skip = self.obd2, (bytes([len(data)]) + data).ljust(8, b"\x00"), {"Length"}
        else:
            ext = int(r["rx_ext_addr"], 16) if r.get("rx_ext_addr") else None
            message = self.messages.get((int(a.rx_id, 16), ext))
        if message is None:
            return {}
        try:
            dec = message.decode(data, decode_choices=False, allow_truncated=True, allow_excess=True)
        except Exception:  # noqa: BLE001 - DID not in this DBC
            return {}
        sig = {s.name: s for s in message.signals}
        return {k: (v, sig[k].unit or "") for k, v in dec.items() if not sig[k].is_multiplexer and k not in skip}


# ---------------------------------------------------------------------------
# Simulated car (self-test and bench tests with two CANsub channels)
# ---------------------------------------------------------------------------
class SimulatedCar:
    """Answers the given requests with the stated length, on any python-can bus.

    special: {request_name: "silent" | "negative" | "locked" | "pending" | "short"}
    obd2:    {response ID: {PID: data bytes}} answered on the functional IDs.
    """

    def __init__(self, bus: can.BusABC, requests: list[dict], special: dict | None = None, obd2: dict | None = None):
        self.bus, self.notifier = bus, can.Notifier(bus, [self._on_frame], timeout=0.05)
        self.special, self.obd2, self.log = special or {}, obd2 or {}, []
        self.answers, self.stacks = {}, {}
        for r in requests:
            tx, rx = int(r["tx_id"], 16), int(r["rx_id"], 16)
            if tx in FUNCTIONAL:
                tx = physical_request_id(rx)
            key = (tx, rx, r.get("tx_ext_addr"))
            self._stack(key, r.get("rx_ext_addr"), len(r["tx_id"]) == 8)
            self.answers[(key, bytes.fromhex(r["service"] + r["did"]))] = r
        for rx in self.obd2:
            self._stack((physical_request_id(int(rx, 16)), int(rx, 16), None), None, len(rx) == 8)
        self.functional = []
        self._run = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _stack(self, key, rx_ext, extended_id):
        if key not in self.stacks:
            tx, rx, tx_ext = key
            self.stacks[key] = EcuStack(self.bus, self.notifier, make_address(rx, tx, rx_ext, tx_ext, extended_id), tx)
            self.stacks[key].start()

    def _on_frame(self, msg: can.Message) -> None:
        if msg.arbitration_id in FUNCTIONAL and msg.is_rx and not msg.is_error_frame:
            self.functional.append(bytes(msg.data[1:1 + msg.data[0]]))

    def _reply(self, key, q: bytes) -> None:
        s = self.stacks[key]
        if q[0] == SESSION_CONTROL:
            s.send(bytes([0x50, q[1], 0, 50, 1, 244]))
            return
        if q[0] in (0x01, 0x09):
            pids = self.obd2.get(f"{key[1]:08X}" if key[1] > 0x7FF else f"{key[1]:03X}", {})
            if q[0] == 0x01 and q[1] in pids:
                s.send(bytes([0x41, q[1]]) + pids[q[1]])
            return
        r = self.answers.get((key, q))
        how = self.special.get(request_name(r), "") if r else "negative"
        if how == "silent":
            return
        if how in ("negative", "locked"):
            s.send(bytes([0x7F, q[0], 0x33 if how == "locked" else 0x31]))
            return
        if how == "pending":
            s.send(bytes([0x7F, q[0], 0x78]))
            time.sleep(0.8)  # longer than the normal timeout
        head = bytes([q[0] + 0x40]) + q[1:]
        n = (r["response_length"] or 8) - (1 if how == "short" else 0)
        s.send(head + bytes((7 * k + 3) % 120 for k in range(max(0, n - len(head)))))

    def _loop(self) -> None:
        while self._run:
            for key, s in self.stacks.items():
                if s.available():
                    q = bytes(s.recv())
                    self.log.append(q)
                    self._reply(key, q)
            while self.functional:
                q = self.functional.pop(0)
                self.log.append(q)
                for key in self.stacks:
                    if q[0] in (0x01, 0x09) or (key, q) in self.answers:
                        self._reply(key, q)
            time.sleep(0.001)

    def stop(self) -> None:
        self._run = False
        self.thread.join(2)
        for s in self.stacks.values():
            s.stop()
        self.notifier.stop()
