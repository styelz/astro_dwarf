#!/usr/bin/env python3
"""Non-interactive command line for DWARF telescopes (Dwarf II, Dwarf 3, Dwarf Mini).

Wraps stevejcl/dwarf_python_api so each telescope action is one shell command
that prints a single JSON object on stdout. Library logging goes to stderr.

Run it with the Astro Dwarf virtualenv, which has the library installed:

    .venv/bin/python .claude/skills/dwarf/scripts/dwarf.py <command> [options]

Settings (IP, model, location) live in ~/.dwarf-cli/settings.json; the
library's config.py / config.ini are regenerated from them in that folder on
every run, because the library reads both from the current directory.
"""

from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import os
import socket
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

STATE_DIR = Path(os.environ.get("DWARF_CLI_HOME", Path.home() / ".dwarf-cli"))
SETTINGS = STATE_DIR / "settings.json"

DEFAULTS: dict[str, Any] = {
    "ip": "192.168.88.1",          # the telescope's own hotspot address
    "model": "dwarf3",
    "latitude": None,
    "longitude": None,
    "timezone": "UTC",
    "ble_password": "DWARF_12345678",
    "timeout": 60,                 # seconds the library waits for a reply
}

# Model -> (DWARF_ID written to config.py, dwarf_id used by the exposure tables)
MODELS = {"dwarf2": ("1", "2"), "dwarf3": ("2", "3"), "mini": ("4", "5")}

SOLAR = {"mercury": 1, "venus": 2, "mars": 3, "jupiter": 4, "saturn": 5,
         "uranus": 6, "neptune": 7, "moon": 8, "sun": 9}

FILTERS = {"vis": 0, "astro": 1, "duo": 2, "duo-band": 2}

# deviceInfo returns these in clear text; never echo them.
SECRET_KEYS = {"devicePwd", "staWifiPwd", "wifiPwd", "password", "pwd"}


class CliError(Exception):
    pass


# --------------------------------------------------------------------------- settings

def load_settings() -> dict[str, Any]:
    data = dict(DEFAULTS)
    if SETTINGS.exists():
        data.update(json.loads(SETTINGS.read_text(encoding="utf-8")))
    if os.environ.get("DWARF_IP"):
        data["ip"] = os.environ["DWARF_IP"]
    return data


def save_settings(data: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(data, indent=2), encoding="utf-8")
    SETTINGS.chmod(0o600)


def write_library_config(s: dict[str, Any]) -> None:
    """Same files Astro Dwarf's device worker writes (device_worker.configure)."""
    dwarf_id, _ = MODELS[s["model"]]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "config.py").write_text("\n".join([
        f'DWARF_IP = "{s["ip"]}"',
        f'DWARF_ID = "{dwarf_id}"',
        'DWARF_UI = "True"',
        'CLIENT_ID = "0000DAF2-0000-1000-8000-00805F9B34FB"',
        f'TIMEOUT_CMD = "{int(s["timeout"])}"',
        'LOG_FILE = "False"',
        "DEBUG = False",
        "TRACE = False",
    ]) + "\n", encoding="utf-8")
    lines = ["[CONFIG]"]
    if s.get("latitude") is not None and s.get("longitude") is not None:
        lines += [f"LATITUDE = {s['latitude']}", f"LONGITUDE = {s['longitude']}"]
    lines += [f"TIMEZONE = {s.get('timezone') or 'UTC'}",
              f"BLE_PSD = {s.get('ble_password') or 'DWARF_12345678'}"]
    (STATE_DIR / "config.ini").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- library access

_lib = None


def lib():
    """Import dwarf_utils from inside STATE_DIR (it reads config from the cwd)."""
    global _lib
    if _lib is None:
        write_library_config(SETTINGS_NOW)
        os.chdir(STATE_DIR)
        with contextlib.redirect_stdout(sys.stderr):
            try:
                from dwarf_python_api.lib import dwarf_utils
            except ImportError as exc:
                raise CliError(
                    "dwarf_python_api is not importable. Run this script with the "
                    "Astro Dwarf venv: .venv/bin/python (pip install -e '.[device]')."
                ) from exc
        _lib = dwarf_utils
    return _lib


def call(name: str, *args: Any, **kwargs: Any) -> Any:
    fn = getattr(lib(), name, None)
    if fn is None:
        raise CliError(f"dwarf_utils has no function {name!r}")
    with contextlib.redirect_stdout(sys.stderr):
        return fn(*args, **kwargs)


def need_control_port() -> None:
    ip = SETTINGS_NOW["ip"]
    try:
        socket.create_connection((ip, 9900), timeout=3).close()
    except OSError as exc:
        raise CliError(
            f"Telescope not reachable at {ip}:9900 ({exc}). Join its Wi-Fi hotspot "
            "or set the right IP with `setup --ip`. On macOS, the terminal app also "
            "needs Local Network permission."
        ) from exc


def http_post(path: str, body: dict | None = None, timeout: float = 8) -> Any:
    url = f"http://{SETTINGS_NOW['ip']}:8082{path}"
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("***" if k in SECRET_KEYS else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def ok_from(result: Any) -> bool:
    # The library returns True/False, 0 for success, negative codes for errors,
    # or None when it only logged the outcome.
    if result is False or result is None:
        return False
    if isinstance(result, bool):
        return result
    if isinstance(result, int):
        return result == 0
    return True


def jsonable(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except TypeError:
        return repr(value)


# --------------------------------------------------------------------------- commands

def cmd_setup(a) -> dict:
    s = load_settings()
    for key in ("ip", "model", "latitude", "longitude", "timezone", "ble_password", "timeout"):
        val = getattr(a, key, None)
        if val is not None:
            s[key] = val
    save_settings(s)
    shown = dict(s, ble_password="***" if s.get("ble_password") else "")
    return {"ok": True, "settings": shown, "file": str(SETTINGS)}


def cmd_show(a) -> dict:
    s = dict(SETTINGS_NOW, ble_password="***")
    return {"ok": True, "settings": s, "file": str(SETTINGS)}


def cmd_ping(a) -> dict:
    ip = SETTINGS_NOW["ip"]
    ports = {}
    for port in (9900, 8082, 8092, 80):
        try:
            socket.create_connection((ip, port), timeout=2).close()
            ports[port] = True
        except OSError:
            ports[port] = False
    return {"ok": ports[9900], "ip": ip, "open_ports": ports}


def cmd_info(a) -> dict:
    data = http_post("/deviceInfo")
    return {"ok": True, "device": redact(data.get("data", data))}


def cmd_connect(a) -> dict:
    need_control_port()
    steps = {}
    # 13004 master lock: upstream saw no reply on any model; non-blocking.
    steps["host_master"] = jsonable(call("set_HostMaster"))
    steps["time"] = jsonable(call("perform_time"))
    steps["timezone"] = jsonable(call("perform_timezone"))
    if SETTINGS_NOW.get("latitude") is not None:
        steps["location"] = jsonable(call("perform_set_location"))
    return {"ok": True, "steps": steps,
            "note": "Wait a few seconds before reading live parameters (firmware warm-up)."}


def cmd_state(a) -> dict:
    need_control_port()
    r = call("perform_get_device_state_info")
    return {"ok": ok_from(r) or r is not None, "result": jsonable(r)}


def cmd_params(a) -> dict:
    need_control_port()
    r = call("perform_read_camera_params_http_v3", a.mode)
    return {"ok": r is not None, "mode": a.mode, "params": jsonable(r)}


def cmd_mode(a) -> dict:
    need_control_port()
    fn = {"photo": "perform_enter_photo_mode", "astro": "perform_enter_astro_mode"}[a.which]
    r = call(fn)
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_exposure(a) -> dict:
    need_control_port()
    _, table_id = MODELS[SETTINGS_NOW["model"]]
    fn = "perform_set_astro_exposure_by_name_v3" if a.astro else "perform_set_exposure_by_name_v3"
    r = call(fn, a.value, dwarf_id=table_id, camera=a.camera, mode=2 if a.astro else 1)
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_gain(a) -> dict:
    need_control_port()
    _, table_id = MODELS[SETTINGS_NOW["model"]]
    if a.astro:
        r = call("perform_set_astro_gain_v3", a.value, camera=a.camera, mode=2)
    else:
        r = call("perform_set_gain_by_camera_v3", a.value, dwarf_id=table_id, camera=a.camera)
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_filter(a) -> dict:
    need_control_port()
    key = a.value.lower()
    idx = FILTERS.get(key, int(key) if key.isdigit() else None)
    if idx is None:
        raise CliError(f"unknown filter {a.value!r}; use vis, astro, duo or 0/1/2")
    r = call("perform_set_astro_ir_filter_v3" if a.astro else "perform_set_ir_filter_v3", idx)
    return {"ok": ok_from(r), "filter": idx, "result": jsonable(r)}


def cmd_photo(a) -> dict:
    need_control_port()
    r = call("perform_takeWidePhoto" if a.wide else "perform_takePhoto")
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_goto(a) -> dict:
    need_control_port()
    lib_ = lib()
    ra = float(a.ra) if _is_float(a.ra) else lib_.parse_ra_to_float(a.ra)
    dec = float(a.dec) if _is_float(a.dec) else lib_.parse_dec_to_float(a.dec)
    r = call("perform_goto", ra, dec, a.name, goto_only=a.goto_only)
    return {"ok": ok_from(r), "ra_hours": ra, "dec_deg": dec, "result": jsonable(r)}


def cmd_goto_solar(a) -> dict:
    need_control_port()
    if SETTINGS_NOW.get("latitude") is None:
        raise CliError("solar GOTO needs a location: run `setup --lat ... --lon ...` first")
    target = a.target.lower()
    if target not in SOLAR:
        raise CliError(f"unknown target {a.target!r}; choose from {', '.join(SOLAR)}")
    r = call("perform_goto_stellar", SOLAR[target], target.capitalize())
    return {"ok": ok_from(r), "target": target, "result": jsonable(r)}


def cmd_simple(fn_name: str):
    def run(a) -> dict:
        need_control_port()
        r = call(fn_name)
        return {"ok": ok_from(r), "result": jsonable(r)}
    return run


def cmd_autofocus(a) -> dict:
    need_control_port()
    if a.astro or a.infinity:
        r = call("perform_start_autofocus", infinite=a.infinity)
    else:
        r = call("perform_auto_focus_v3")
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_stack(a) -> dict:
    need_control_port()
    if a.action == "start":
        r = call("perform_takeAstroPhoto", ir_index=a.ir)
    elif a.action == "stop":
        r = call("perform_stopAstroPhoto")
    elif a.action == "count":
        if a.n is None:
            raise CliError("stack count needs a number")
        r = call("perform_set_astro_stack_count_v3", a.n)
    else:
        raise CliError(a.action)
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_move(a) -> dict:
    need_control_port()
    if not 0 < a.speed <= 1:
        raise CliError("--speed must be in (0, 1]")
    if not 0 < a.seconds <= 10:
        raise CliError("--seconds must be in (0, 10]")
    # The firmware treats the joystick like a held stick: it stops the motors
    # unless 14006 keeps arriving, and the library opens a fresh connection with
    # a 1 s wait per command. So hold one socket and repeat the vector every
    # 0.1 s, as Astro Dwarf's device worker does (_hold_joystick).
    import asyncio
    lib()  # makes the proto modules importable with config in place
    from dwarf_python_api.proto import base_pb2, motor_control_pb2
    import websockets.client

    def packet(cmd: int, body) -> bytes:
        pkt = base_pb2.WsPacket()
        pkt.major_version, pkt.minor_version, pkt.device_id = 1, 20, 4
        pkt.module_id, pkt.cmd, pkt.type = 6, cmd, 0
        pkt.client_id = "0000DAF2-0000-1000-8000-00805F9B34FB"
        pkt.data = body.SerializeToString()
        return pkt.SerializeToString()

    vec = motor_control_pb2.ReqMotorServiceJoystick()
    vec.vector_angle, vec.vector_length = float(a.angle), float(a.speed)
    stop = packet(14008, motor_control_pb2.ReqMotorServiceJoystickStop())

    async def hold() -> int:
        sent = 0
        uri = f"ws://{SETTINGS_NOW['ip']}:9900"
        async with websockets.client.connect(uri, ping_interval=None) as ws:
            try:
                deadline = time.monotonic() + a.seconds
                while time.monotonic() < deadline:
                    await ws.send(packet(14006, vec))
                    sent += 1
                    await asyncio.sleep(0.1)
            finally:
                await ws.send(stop)
                await asyncio.sleep(0.3)
        return sent

    sent = asyncio.run(hold())
    return {"ok": sent > 0, "angle": a.angle, "speed": a.speed, "seconds": a.seconds,
            "vectors_sent": sent, "stopped": True,
            "note": "Joystick stop unhomes the mount: calibrate again before a GOTO."}


def cmd_light(a) -> dict:
    need_control_port()
    fn = {("rgb", "on"): "perform_powerOpenRGB", ("rgb", "off"): "perform_powerCloseRGB",
          ("indicator", "on"): "perform_powerIndOn", ("indicator", "off"): "perform_powerIndOff"}
    r = call(fn[(a.which, a.state)])
    return {"ok": ok_from(r), "result": jsonable(r)}


def cmd_album(a) -> dict:
    data = http_post("/album/list/mediaInfos",
                     {"mediaType": a.media_type, "pageIndex": 0, "pageSize": 0}, timeout=20)
    items = data.get("data") or []
    if a.limit:
        items = items[: a.limit]
    return {"ok": data.get("code", 0) == 0, "count": len(items), "items": items}


def cmd_power(a) -> dict:
    if not a.yes:
        raise CliError(f"{a.action} needs --yes (the telescope will drop the connection)")
    need_control_port()
    r = call("perform_reboot" if a.action == "reboot" else "perform_powerdown")
    return {"ok": ok_from(r) or r is None, "result": jsonable(r)}


def cmd_wifi(a) -> dict:
    """Bluetooth: tell the telescope to join a home Wi-Fi network (STA mode)."""
    lib()  # writes config files and chdirs into STATE_DIR
    with contextlib.redirect_stdout(sys.stderr):
        from dwarf_ble_connect.lib.connect_direct_bluetooth import connect_ble_direct_dwarf
        import dwarf_python_api.get_config_data as gcd
        psd = a.ble_password or SETTINGS_NOW.get("ble_password") or "DWARF_12345678"
        result = connect_ble_direct_dwarf(psd, a.ssid, a.pwd, a.select or "")
        written = gcd.get_config_data()
    new_ip = written.get("ip")
    if result and new_ip and new_ip != SETTINGS_NOW["ip"] and not a.keep_ip:
        s = load_settings()
        s["ip"] = new_ip
        save_settings(s)
    return {"ok": bool(result), "ip": new_ip,
            "note": "The telescope now lives on your home network at this IP; settings updated."
            if result else "Bluetooth provisioning failed."}


def cmd_functions(a) -> dict:
    out = []
    for name, fn in inspect.getmembers(lib(), inspect.isfunction):
        if fn.__module__ != lib().__name__:
            continue
        if not name.startswith(("perform_", "start_", "stop_", "read_", "set_")):
            continue
        if a.grep and a.grep.lower() not in name.lower():
            continue
        doc = (inspect.getdoc(fn) or "").strip().splitlines()
        out.append({"name": name, "signature": str(inspect.signature(fn)),
                    "doc": doc[0] if doc else ""})
    return {"ok": True, "count": len(out), "functions": out}


def cmd_call(a) -> dict:
    need_control_port()
    args = [_literal(x) for x in a.args]
    kwargs = {}
    for kv in a.kw or []:
        k, _, v = kv.partition("=")
        kwargs[k] = _literal(v)
    r = call(a.function, *args, **kwargs)
    return {"ok": ok_from(r) or (r is not None and not isinstance(r, (bool, int))),
            "result": jsonable(r)}


def _is_float(text: str) -> bool:
    try:
        float(text)
        return True
    except ValueError:
        return False


def _literal(text: str) -> Any:
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return text


# --------------------------------------------------------------------------- argument parsing

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dwarf", description=__doc__.split("\n\n")[0])
    p.add_argument("--ip", dest="ip_override", help="override the saved telescope IP for this run")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("setup", help="save IP, model, location, Bluetooth password")
    s.add_argument("--ip")
    s.add_argument("--model", choices=sorted(MODELS))
    s.add_argument("--lat", dest="latitude", type=float)
    s.add_argument("--lon", dest="longitude", type=float)
    s.add_argument("--tz", dest="timezone", help="IANA name, e.g. America/New_York")
    s.add_argument("--ble-password", dest="ble_password")
    s.add_argument("--timeout", type=int, help="seconds to wait for a reply (default 60)")
    s.set_defaults(fn=cmd_setup)

    sub.add_parser("show", help="print saved settings").set_defaults(fn=cmd_show)
    sub.add_parser("ping", help="check which telescope ports answer").set_defaults(fn=cmd_ping)
    sub.add_parser("info", help="device identity over HTTP (passwords redacted)").set_defaults(fn=cmd_info)
    sub.add_parser("connect", help="host lock + sync time, timezone, location").set_defaults(fn=cmd_connect)
    sub.add_parser("state", help="device state (battery, mode, focus...)").set_defaults(fn=cmd_state)

    s = sub.add_parser("params", help="live camera parameters for a shooting mode")
    s.add_argument("--mode", type=int, default=1, help="1 = normal photo, 2 = astro/DSO")
    s.set_defaults(fn=cmd_params)

    s = sub.add_parser("mode", help="enter a shooting mode")
    s.add_argument("which", choices=["photo", "astro"])
    s.set_defaults(fn=cmd_mode)

    for name, fn, helptext in (("exposure", cmd_exposure, "exposure by name, e.g. 15, 1/30"),
                               ("gain", cmd_gain, "gain as displayed, e.g. 60")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("value")
        s.add_argument("--camera", choices=["tele", "wide"], default="tele")
        s.add_argument("--astro", action="store_true", help="set the astro (DSO) value")
        s.set_defaults(fn=fn)

    s = sub.add_parser("filter", help="IR filter: vis, astro, duo (or 0/1/2)")
    s.add_argument("value")
    s.add_argument("--astro", action="store_true", help="astro-mode filter (only astro/duo apply)")
    s.set_defaults(fn=cmd_filter)

    s = sub.add_parser("photo", help="take one photo")
    s.add_argument("--wide", action="store_true")
    s.set_defaults(fn=cmd_photo)

    s = sub.add_parser("goto", help="GOTO RA/Dec (needs prior calibration)")
    s.add_argument("--ra", required=True, help="hours, decimal or hh:mm:ss.s")
    s.add_argument("--dec", required=True, help="degrees, decimal or +dd:mm:ss.s")
    s.add_argument("--name", required=True)
    s.add_argument("--goto-only", action="store_true", help="slew without starting tracking")
    s.set_defaults(fn=cmd_goto)

    s = sub.add_parser("goto-solar", help="GOTO a planet, the Moon or the Sun")
    s.add_argument("target", help=", ".join(SOLAR))
    s.set_defaults(fn=cmd_goto_solar)

    sub.add_parser("stop-goto").set_defaults(fn=cmd_simple("perform_stop_goto"))
    sub.add_parser("calibrate", help="astro plate-solve calibration").set_defaults(fn=cmd_simple("perform_calibration"))
    sub.add_parser("stop-calibrate").set_defaults(fn=cmd_simple("perform_stop_calibration"))
    sub.add_parser("polar-align").set_defaults(fn=cmd_simple("start_polar_align"))
    sub.add_parser("stop-polar-align").set_defaults(fn=cmd_simple("stop_polar_align"))

    s = sub.add_parser("autofocus", help="photo autofocus, or --astro / --infinity")
    s.add_argument("--astro", action="store_true", help="astro (star) autofocus")
    s.add_argument("--infinity", action="store_true", help="fast astro focus to infinity")
    s.set_defaults(fn=cmd_autofocus)
    sub.add_parser("stop-autofocus").set_defaults(fn=cmd_simple("perform_stop_autofocus"))

    s = sub.add_parser("stack", help="astro stacking: start | stop | count N")
    s.add_argument("action", choices=["start", "stop", "count"])
    s.add_argument("n", nargs="?", type=int)
    s.add_argument("--ir", type=int, default=1, choices=[1, 2], help="1 astro, 2 duo-band")
    s.set_defaults(fn=cmd_stack)

    s = sub.add_parser("move", help="nudge the mount with the joystick, then stop")
    s.add_argument("--angle", type=float, required=True, help="degrees 0-360")
    s.add_argument("--speed", type=float, default=0.5, help="0-1")
    s.add_argument("--seconds", type=float, default=1.0)
    s.set_defaults(fn=cmd_move)

    s = sub.add_parser("light", help="rgb|indicator on|off")
    s.add_argument("which", choices=["rgb", "indicator"])
    s.add_argument("state", choices=["on", "off"])
    s.set_defaults(fn=cmd_light)

    s = sub.add_parser("album", help="list media on the telescope (HTTP)")
    s.add_argument("--media-type", type=int, default=6, help="6 = astro sessions")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_album)

    for action in ("reboot", "poweroff"):
        s = sub.add_parser(action)
        s.add_argument("--yes", action="store_true")
        s.set_defaults(fn=cmd_power, action=action)

    s = sub.add_parser("wifi", help="Bluetooth: join the telescope to a home Wi-Fi network")
    s.add_argument("--ssid", required=True)
    s.add_argument("--pwd", required=True)
    s.add_argument("--ble-password", dest="ble_password")
    s.add_argument("--select", help="exact device name if several are nearby")
    s.add_argument("--keep-ip", action="store_true", help="do not save the new IP")
    s.set_defaults(fn=cmd_wifi)

    s = sub.add_parser("functions", help="list dwarf_utils functions (for `call`)")
    s.add_argument("--grep")
    s.set_defaults(fn=cmd_functions)

    s = sub.add_parser("call", help="call any dwarf_utils function by name")
    s.add_argument("function")
    s.add_argument("args", nargs="*", help="positional args, parsed as JSON when possible")
    s.add_argument("--kw", action="append", help="keyword arg name=value (repeatable)")
    s.set_defaults(fn=cmd_call)
    return p


SETTINGS_NOW: dict[str, Any] = {}


def main(argv: list[str] | None = None) -> int:
    global SETTINGS_NOW
    args = build_parser().parse_args(argv)
    SETTINGS_NOW = load_settings()
    if args.ip_override:
        SETTINGS_NOW["ip"] = args.ip_override
    try:
        out = args.fn(args)
    except CliError as exc:
        out = {"ok": False, "error": str(exc)}
    except Exception as exc:  # report library failures as JSON too
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    out = {"command": args.command, **out}
    sys.stdout.write(json.dumps(out, indent=2, default=repr) + "\n")
    sys.stdout.flush()
    # The library leaves websocket threads running; don't hang on exit.
    os._exit(0 if out.get("ok") else 1)


if __name__ == "__main__":
    main()
