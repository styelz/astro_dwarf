---
name: dwarf
description: Control a DWARF smart telescope (Dwarf II, Dwarf 3, Dwarf Mini) from the command line through stevejcl/dwarf_python_api - check it's reachable, read device info and camera parameters, set exposure/gain/filter, take photos, calibrate, GOTO a sky object or planet, autofocus, start/stop astro stacking, nudge the mount, list the album, join it to home Wi-Fi over Bluetooth, reboot. Use this whenever the user wants to talk to, test, poke, or script their telescope directly ("take a photo with the dwarf", "goto M31", "is the telescope reachable", "what's the gain set to", "try command 10037 on the hardware"), even if they don't say "CLI".
---

# DWARF telescope CLI

`scripts/dwarf.py` turns the library's functions into one-shot shell commands.
Each run prints exactly one JSON object on stdout (`{"command", "ok", ...}`)
and exits 0 when `ok` is true; the library's chatty logs go to stderr. The
upstream interactive menu (`main_v3.py`) waits on `input()` prompts, so use
this script instead.

## Running it

From the Astro Dwarf repo root, use the project venv (it has the library):

```bash
dwarf() { .venv/bin/python .claude/skills/dwarf/scripts/dwarf.py "$@"; }
dwarf ping 2>/dev/null
```

(Use a function, not `DWARF="..."; $DWARF`: zsh doesn't split variables into
words, so the variable form fails on macOS.)

If `.venv` is missing, create it: `python3 -m venv .venv && .venv/bin/pip install -e ".[device]"`.
Append `2>/dev/null` to keep output to the JSON; drop it when a command fails
and you need the library's log to see why.

Settings live in `~/.dwarf-cli/settings.json` (override with `DWARF_CLI_HOME`).
The first time, save the model and location; the IP defaults to the
telescope's own hotspot, `192.168.88.1`:

```bash
dwarf setup --model mini --lat 40.71 --lon -74.0 --tz America/New_York
dwarf setup --ip 192.168.1.42        # when it's on home Wi-Fi
dwarf --ip 192.168.1.42 info         # one-off override
```

Models: `dwarf2`, `dwarf3`, `mini`. The model picks the exposure table and the
`DWARF_ID` the library needs, so get it right (ask if unknown, or read
`deviceName` from `info`).

## Before anything that moves or shoots

1. `ping`: port 9900 must be open. If it isn't: the computer must be on the
   telescope's Wi-Fi (or the same LAN), and on macOS the terminal app needs
   Local Network permission (System Settings → Privacy & Security → Local
   Network).
2. Only one controller at a time. If the Astro Dwarf app or the phone app is
   connected, commands can be refused or the other client kicked. Ask the user
   to disconnect the other app first.
3. `connect` once per power-on: it syncs time, timezone and location. Then
   give the firmware a few seconds before reading `params`.

The telescope is physical hardware outdoors. Motion (`goto`, `goto-solar`,
`move`, `calibrate`, `polar-align`), `reboot`, `poweroff` and `wifi` act on
the real device, so do them when the user asked for that action, not as a
side-effect of exploring. Read-only commands (`ping`, `info`, `state`,
`params`, `album`, `functions`, `show`) are always fine. Don't point at the
Sun unless the user explicitly asks and has a solar filter on.

## Commands

| Command | What it does |
|---|---|
| `ping` | Which ports answer (9900 control, 8082 HTTP, 8092 MJPEG, 80 files) |
| `info` | Identity over HTTP: name, serial, firmware, IPs, SD card. Passwords are redacted |
| `connect` | Host lock + time, timezone, location |
| `state` | Device state info (results land in the stderr log) |
| `params [--mode 1\|2]` | Live camera parameters and current values (1 photo, 2 astro) |
| `mode photo\|astro` | Enter a shooting mode; needed before that mode's settings and captures |
| `exposure VALUE [--camera wide] [--astro]` | By displayed name: `15`, `1/30`, `0.5` |
| `gain VALUE [--camera wide] [--astro]` | Displayed gain value, e.g. `60` |
| `filter vis\|astro\|duo [--astro]` | IR filter. In astro mode only `astro`/`duo` apply |
| `photo [--wide]` | Take one photo |
| `calibrate` / `stop-calibrate` | Plate-solve calibration. Needed before `goto` |
| `goto --ra 00:42:44 --dec +41:16:09 --name M31 [--goto-only]` | RA hours, Dec degrees (decimal or sexagesimal) |
| `goto-solar mercury…neptune\|moon\|sun` | Needs a saved location. Moon/Sun fail with -11531 if not visible |
| `stop-goto` | Stop slewing/tracking |
| `autofocus [--astro] [--infinity]` / `stop-autofocus` | Photo AF, astro AF, or fast infinity AF (needs one slow AF first) |
| `stack count N` / `stack start [--ir 1\|2]` / `stack stop` | Astro stacking; start needs a GOTO first (-11513 otherwise) |
| `move --angle 90 --speed 0.5 --seconds 1` | Joystick nudge: re-sends the stick every 0.1 s on one connection, then stops. Max 10 s. The stop unhomes the mount, so `calibrate` before the next `goto` |
| `light rgb\|indicator on\|off` | LEDs |
| `album [--media-type 6] [--limit 20]` | Astro sessions on the SD card |
| `wifi --ssid NAME --pwd PASS` | Bluetooth: join home Wi-Fi; saves the new IP |
| `reboot --yes` / `poweroff --yes` | |
| `functions [--grep word]` | List every library function with signature, for `call` |
| `call FUNC [args…] [--kw name=value]` | Run any library function; args parsed as JSON |

A typical deep-sky run:

```bash
dwarf connect && dwarf mode astro && dwarf calibrate
dwarf goto --ra 5:35:17 --dec -5:23:28 --name M42
dwarf exposure 15 --astro && dwarf gain 80 --astro && dwarf filter astro --astro
dwarf stack count 50 && dwarf stack start
```

Calibration and stacking keep going on the telescope after the command
returns. A one-shot process can't follow progress (the library only learns it
from notifications on an open connection), so check results with `album`, or
ask the user what the phone app shows.

## Reading results

- `ok: false` with `error` = the script refused or couldn't reach the device.
- `ok: false` with a negative `result` = the firmware answered with an error
  code. Common ones: -11511/-11505 needs calibration, -11513 needs a GOTO
  first, -11531 Sun/Moon not found, -15101 fast AF needs a slow AF first,
  -5 timeout (also used for "not activated"). The full table is in the API
  reference artifact: https://claude.ai/artifact/X3SYErNQLXumKBmHfJyAvs
- Many library functions return nothing and only log; `ok` is then false even
  if the command worked, so read the stderr log before concluding it failed.

## Experimenting with raw commands

For commands the table doesn't cover, find the function and call it:

```bash
dwarf functions --grep burst 2>/dev/null
dwarf call perform_set_burst_count_v3 5
dwarf call perform_goto 5.588 -5.391 M42 --kw goto_only=true
```

Use `call` for testing evidence gaps (e.g. whether 10037 sets the frame count)
and report what the stderr log shows, since that's where the replies appear.

The reply wait is 60 s by default (`setup --timeout N`); a command that never
gets a reply costs that long. (Tested on a Dwarf Mini: `connect` takes about
5 s, and the 13004 host lock was acknowledged via notification 15223, though
upstream reports no reply on some firmware.)

Known gap: `call perform_get_motor_position_full 1` returns null on the Mini
(the firmware reports 0.0 and the library discards it), so you can't confirm
a `move` by reading the position back. Trust the 14006/14008 replies in the
stderr log, or ask the user whether the mount moved.
