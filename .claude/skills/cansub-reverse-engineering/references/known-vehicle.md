# Start from what is known about the car

For passenger cars, the signal may already be in a public DBC, or the car may answer a UDS / OBD2 request that can serve as the
reference. Both save most of the work. Skip this for sensor modules, trucks, machines and unknown buses.

## Ask once, at the start

Make, model, model year, market (US / EU / ...), and where the CANsub or logger was connected (OBD2 connector, contactless
reader on which wires, other). Tell the user why: "There may already be a DBC or a request list for your car, and the
connection point decides which of them can work."

Then offer the lookup (`vehicle-dbc-lookup`). If the user says no or the car is not known, continue as usual.

## Which path

| Found | User has | Do |
|---|---|---|
| Broadcast DBC | Log, or live broadcast traffic | `check_dbc.py` (below). Confirmed signals: Done. The rest: Reverse engineer |
| UDS list | CANsub on the OBD2 connector | `cansub-uds-obd2`: If the value itself is enough, stop there. Else use it as the reference |
| UDS list | Log that already holds UDS answers | `decode_reference.py` with the UDS DBC. Multi-frame and extended addressing are handled |
| Only OBD2 PIDs | Either | OBD2 speed / RPM / ... as the reference (offline workflow) |
| Nothing for this car | Log | Broadcast DBC files of 2-4 sister cars through `check_dbc.py` |

## check_dbc.py: Does the DBC fit, and which signals are right?

```
python scripts/check_dbc.py --trace <log.csv> --dbc <file.dbc>
python scripts/check_dbc.py --trace <log.csv> --dbc <file.dbc> --sidecar ref_speed.csv --ref-unit km/h
```

**Verdict per channel** (broadcast DBC):

- **MATCH:** Messages and rolling counters fit. Single signals can still be wrong
- **UNCLEAR:** Typical for a sister model or another year. Use only confirmed signals
- **NO MATCH:** Do not use it. Up to ~25% of the IDs match by chance between unrelated cars, so "some IDs match" means nothing.
  If the log is from the OBD2 connector and the DBC is for a bus behind the gateway, the DBC can still be right for the
  other bus

**Result per signal:**

- **confirmed:** Follows the reference in shape and scale. Only possible with `--sidecar`
- **other scale:** Right bits, wrong scale or unit. The factor is printed: Fix it with `build_dbc.py` / `calibrate.py`
- **plausible:** In range and moves. Not proof. Compare with the dashboard, or get a reference
- **contradicted:** Out of range, wraps or jumps. `--expect <signal>` also marks a signal that should follow the reference, but does not
- **no change:** Was not exercised in this log

A reference confirms only signals of the same quantity. Run it once per reference (speed, RPM, ...).

Report to the user: The verdict, the confirmed signals, the source and its license. Do not present "plausible" as decoded.

`verify.py --dbc <file> --signal <name> --sidecar <ref>` plots and gates one signal of a ready-made DBC.

## Keep the files apart

- Downloads stay in `temp-output/vehicle-dbc/<car>-<year>/`. `decoding-output/` only holds signals that were verified with this car's data
- Signals from the database keep their license (mostly CC BY-SA 4.0). Keep them in their own DBC file next to the user's DBC, unless
  the user accepts that license for the combined file

## Several CAN channels

The same ID on CAN1 and CAN2 is two different messages. The scripts never combine channels:

- `can1-<name>.dbc` is used on CAN1 only, `can2-<name>.dbc` on CAN2 only (same naming as for the CANedge). `--can <n>` overrides the name
- Without either, a log with the same ID on several channels stops the script. Run once per channel with `--can 1`, `--can 2`
- New DBC files from a log with several channels get the prefix by themselves, and `combine-dbc` writes one DBC per channel
- A reference from CAN1 (OBD2, UDS) can be used to search CAN2: Export it with `--can 1`, then search with `--can 2` and without `--exclude-ids`
