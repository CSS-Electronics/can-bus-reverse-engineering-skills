---
name: vehicle-dbc-lookup
description: >
  Look up what is already known about a passenger car's CAN data before reverse engineering it: DBC files for
  proprietary CAN messages, UDS request lists with DBC files (EV battery SoC / SoH, cell voltages, tire pressures, ...)
  and the standard OBD2 PIDs each model year answers. Covers 800+ cars in the CSS Electronics vehicle DBC database and
  downloads only the files for the user's car. Use whenever the user names a car (make / model / year) and wants to
  decode, log, request or reverse engineer its data, or asks "is there a DBC for my ...", "which UDS / OBD2 data can I
  get from my ...", "battery SoC from my Kia EV6". NOT for trucks / J1939, machines, ships, sensor modules, or when the
  user already has the right DBC.
---

# Vehicle DBC lookup

The database is also a web app, for users who prefer to browse: https://www.csselectronics.com/pages/vehicle-dbc-file-lookup
The script downloads the data itself at runtime. It needs internet access, but no packages beyond Python.

`python` is the project venv (`.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on macOS / Linux). Run from the
working directory root; `scripts/` is short for `.claude/skills/vehicle-dbc-lookup/scripts/`.

## Steps

1. **Ask for what is missing:** Make, model, model year and market (US / EU / ...). The year decides which requests and
   DBC files apply.
2. **What exists:** `python scripts/vehicle_dbc.py kia ev6 --year 2023`
   If several cars match, the script lists them: Pick one, or ask. Tell the user in 2-4 lines what exists.
3. **Find signals:** `python scripts/vehicle_dbc.py kia-ev6 --year 2023 --find "soc"`
   Searches signal names, descriptions and groups. `?` = not confirmed for this car and year: Say so to the user.
4. **Download:**
   `python scripts/vehicle_dbc.py kia-ev6 --year 2023 --signals "*soc*,VSS" --out temp-output/vehicle-dbc/kia-ev6-2023/`
   Let the user choose signals first. Without `--signals` the request list holds everything (often 50-300 requests).
5. **Check before use:** A downloaded file is a lead, not a fact. Next section.

Do not read the DBC or JSON files into the conversation (up to 750 KB). Use `--find`, or grep.

## Which file is for what

| File | Data | Next step |
|---|---|---|
| `*-uds*.dbc` + `*-uds-requests.json` | Answers to requests. Works on the OBD2 connector | `cansub-uds-obd2` sends the requests and logs the answers |
| Other `.dbc` ("CAN: ..." in the overview) | Messages the car broadcasts by itself | `check_dbc.py` in `cansub-reverse-engineering`, with a log from the car |
| `*-vehicle.json` | Overview: OBD2 PIDs per year, notes, sources and licenses | `cansub-uds-obd2 --obd2` |

- **Broadcast DBC and the OBD2 connector:** Many cars from ~2015 on have a gateway, so the connector shows no broadcast data. The
  overview states the bus of each DBC. A contactless CAN reader on the right wires gets around the gateway.
- `*-uds-extaddr*.dbc` (mostly BMW, MINI, Toyota, Lexus) uses ISO-TP extended addressing. The scripts in this repo
  handle it. webCAN cannot decode these signals yet.

## No data, or no broadcast DBC, for the car

- **Car not found:** Try only the make, and other spellings. Then offer sister models (same platform or brand group) and call them what
  they are: A guess.
- **The user has a log, but the car has no broadcast DBC:** Sister cars often share messages (e.g. a Chevrolet / GM DBC
  fits an Opel Astra). Download the DBC files of 2-4 likely sisters, each to its own folder, and let `check_dbc.py` decide. Only
  a MATCH with counting counters is worth using.
- Otherwise: Reverse engineer the signal (`cansub-reverse-engineering`), with OBD2 or UDS as the reference if possible.

## Rules

- Keep downloads in `temp-output/vehicle-dbc/<car>-<year>/`. Never in `decoding-output/`: `combine-dbc` would merge
  unchecked signals into the user's results.
- When the CAN channel is known, put `can1-` / `can2-` in front of the DBC file name. The scripts then use it on that
  channel only.
- The server allows about 10 quick requests, then the script waits by itself. Do not loop over many cars.
- If the server cannot be reached, say so and give the web app link. Do not look for the data elsewhere.
- **License:** Most files are CC BY-SA 4.0 (from OBDb), some MIT. Own use is free. If the user shares a DBC that holds
  these signals, it must stay CC BY-SA 4.0 and name the source. The overview prints both.

Maintenance: `vehicle_dbc.py` is an unchanged copy of the database project's own script. Replace it, never edit it here.
