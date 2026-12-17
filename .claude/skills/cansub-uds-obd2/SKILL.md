---
name: cansub-uds-obd2
description: >
  Request data from a car with a CANsub: Send standard OBD2 (PIDs, VIN) and UDS / ISO-TP requests (ReadDataByIdentifier,
  DIDs), show which ones the car answers, decode the values and record a raw log. Read-only, via python-can and
  can-isotp, incl. multi-frame answers, 29-bit IDs and ISO-TP extended addressing (BMW, MINI, Toyota, Lexus). Use when
  the user has a CANsub connected to a car and wants to read, poll, scan or log OBD2 / UDS data (speed, RPM, EV battery
  SoC / SoH, cell voltages, temperatures, tire pressures), test the request list of the vehicle DBC database, try own
  DIDs, find out if a silent OBD2 connector answers, or record a reference for reverse engineering. This skill
  TRANSMITS on the CAN bus. NOT for clearing fault codes, coding, actuator tests, flashing or security access.
---

# CANsub UDS / OBD2

`scripts/uds_obd2.py` sends read requests and logs the answers. It has been tested with a simulated car over real CANsub
hardware, **not yet in a real car**. Tell the user this before the first use.

`python` is the project venv (`.venv\Scripts\python.exe` / `.venv/bin/python`). Run from the working directory root;
`scripts/` is short for `.claude/skills/cansub-uds-obd2/scripts/`. If `isotp` is missing, the user must run `install.bat`
(or `pip install -r requirements.txt`) again.

## Before anything is sent

1. Run the command **without** `--yes-transmit`. It sends nothing and lists what it would send.
2. Show the user that list in short, and ask for an explicit yes. Say that:
   - This sends diagnostic read requests to the car. It is normal traffic for a workshop tester, but at the user's own risk
   - The car must be parked with the ignition on for the first scan. Polling during a drive needs a passenger to operate the computer
   - Other devices on the OBD2 connector (dongles, loggers) must be removed
   - Ignition on drains the 12 V battery: Keep it under ~15 minutes, or run the engine (outdoors) / keep the EV in ready mode
3. Only then add `--yes-transmit`. A yes covers these requests, not others.

The script itself refuses everything except the read services 01, 09, 21 and 22. Do not work around that, and do not send
such requests with other code.

**`--allow-sessions`:** Some requests (about 4% of the database) are only answered after the ECU is switched to another
diagnostic session (`10 03` or similar). No password is involved, but the ECU can behave differently until ~5 s after the last
request. Without the option they are skipped and listed. Use it only if the user needs those signals, after a separate
yes, and only parked.

## Scan, then poll

```
# 1. Which requests does the car answer? Each is sent once
python scripts/uds_obd2.py scan --requests temp-output/vehicle-dbc/kia-ev6-2023/kia-ev6-2023-uds-requests.json --label ev6

# 2. Repeat the answered ones, and record the raw log
python scripts/uds_obd2.py poll --requests <same file> --duration 300 --label ev6-drive
```

Sources, which can be combined:
- `--requests <car>-uds-requests.json` from `vehicle-dbc-lookup`. The DBC files next to it are used for decoding
- `--obd2`: Asks the car which PIDs it supports, then reads them all. `--obd2 0C,0D`: Only these. `--obd2 0902`: VIN
- `--request 7E4:7EC:22:0101`: Own request (TX:RX:SERVICE:DID). Extended addressing: `6F1/07:607/F1:22:DDBC`

**Update rate:** Requests go out one at a time, one per 250 ms. 4 requests = each once per second, 40 = every 10 s. For
moving signals, poll few. `--spacing-ms 100` is usually fine. Not under 100 without a reason.

**Bit rate:** From `detect_bus.py` (cansub-reverse-engineering), which writes `temp-output/bus.json`. Select the CANsub with
`--device` / `--channel` if there are several.

**Silent connector** (`detect_bus.py` finds no traffic, common behind a gateway): The bit rate cannot be detected, but the car may
still answer. After the user's yes: `scan --obd2 --bitrate 500000 --yes-transmit`, then `--bitrate 250000`. If neither is
answered, try the request list of the car: Some EVs do not answer standard OBD2.

## Read the result

| Result | Meaning |
|---|---|
| `answered` | Works. Check that the values make sense: Compare with the dashboard |
| `[!] 20 bytes, expected 22` | Other software or model version. Values near the end can be wrong or missing |
| `negative (NRC 31 ...)` | This ECU does not have it. Normal for some requests in a list |
| `negative (NRC 7E / 7F ...)` | Needs another diagnostic session |
| `locked (NRC 33 ...)` | Needs security access. Not supported here, skip it |
| `no answer` | ECU not in this car, asleep, or blocked by the gateway. If all are silent: Ignition on? Right model year? |
| `not acknowledged` | Nobody on the bus: Wrong bit rate, ignition off, or wrong pins |

Some cars (e.g. many FCA / Stellantis models from about 2018) have a security gateway that blocks or limits requests from the OBD2
connector. Report it as a possible cause, not as a fact.

Files: `temp-output/scan_<label>.json` (all results) and `temp-output/trace_<label>.csv` (webCAN format, all traffic
incl. our requests). The log is made for the next step. Do not read it into the conversation.

## Use the log

- **Values over time / plot:** `decode_reference.py --trace <log> --dbc <file>` lists the signals, `--signal <name>` exports one
- **Check the UDS DBC against a reference:** `check_dbc.py --trace <log> --dbc <file>`
- **UDS or OBD2 as the reference for reverse engineering:** If the connector also shows broadcast data, this one log holds both:
  Follow the offline workflow of `cansub-reverse-engineering`
- **Broadcast data on another channel** (contactless reader on CAN2, requests on CAN1): Run both at the same time. Same device
  clock, one file per channel:
  ```
  python .claude/skills/cansub-reverse-engineering/scripts/capture.py --channel 2 --listen-only --bitrate 500000 --duration 320 --label bus2
  ```
  Export the reference from the CAN1 log, and search the CAN2 log with it

`python scripts/uds_obd2.py --selftest` tests the installation against a simulated car, without hardware.
