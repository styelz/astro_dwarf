"""Isolated telescope SDK worker.

One process is launched per physical telescope. JSON messages use stdout;
all SDK output and tracebacks use stderr so the Qt log panel can display them.
"""
from __future__ import annotations

import contextlib
import asyncio
import heapq
import html
import itertools
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import queue
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from .device_telemetry import (
    CMD_ASTRO_DEL_DARK_FRAME_LIST,
    CMD_ASTRO_DEL_WIDE_DARK_FRAME_LIST,
    CMD_ASTRO_GET_DARK_FRAME_LIST,
    CMD_ASTRO_GET_WIDE_DARK_FRAME_LIST,
    CODE_STEP_MOTOR_NEED_RESET,
    DEVICE_OCCUPIED_MESSAGE,
    CMD_TRACK_START_TRACK,
    CODE_TRACK_TRACKER_INITING,
    TelemetryTap,
    box_track_reply_failed,
    clear_device_occupied,
    device_occupied,
    goto_search_cleared,
    install_sdk_logging,
    link_telemetry,
    track_box_off,
)
from .telemetry_view import (
    auto_parameter_cameras,
    exposure_seconds_from_text,
    photo_capture_seconds,
    reconnect_infers_panorama_framing,
    telemetry_operation_live,
    timelapse_shoot_seconds,
)
from .domain import (
    ALBUM_IMAGE_SUFFIXES,
    ASTRO_LIST_MEDIA_TYPE,
    ASTRO_MEDIA_TYPE,
    PHOTO_MEDIA_TYPE,
    album_apply_listing_preview,
    album_canonical_media_type,
    album_delete_batches,
    album_delete_outcome,
    album_delete_payload,
    album_delete_walk_path,
    album_is_astro_type,
    album_entry_key,
    album_entry_preview_path,
    album_folder_download_paths,
    album_folder_parent,
    album_folder_preview_path,
    album_sharpest_tile_folder,
    album_model_prefix_candidates,
    album_root_from_entries,
    album_root_from_path,
    album_unindexed_listing,
    album_http_path,
    album_http_url,
    album_is_astro_media,
    album_is_astro_session_folder,
    album_is_astronomy_category_folder,
    album_is_cali_frame_path,
    album_is_category_name,
    album_is_media_file,
    album_is_skip_dir,
    album_sidecar_thumbnail_path,
    album_is_stack_display_image,
    album_join_path,
    album_listing_entries,
    album_needs_preview_check,
    album_path_in_root,
    album_path_matches_model,
    album_prefixed_path,
    album_session_dir,
    album_stack_result_path,
    album_stack_session_camera,
    album_stack_session_target,
    capture_defaults_from_dict,
    choose_latest_astro_stack,
    device_name_model,
    device_supports_wide,
    camera_fov,
    firmware_binning,
    firmware_exposure_name,
    panorama_frame_counts,
    solar_system_target_id,
    firmware_stack_format,
    mosaic_stack_camera,
    resolved_frame_count,
    restack_result_text,
    restack_session_dirs,
)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_write_lock = threading.Lock()
_api = None
_tap: TelemetryTap | None = None
_device: dict[str, Any] = {}
_stop = threading.Event()
# (priority, sequence, message): urgent commands (stop/disconnect) jump the queue.
_commands: queue.PriorityQueue[tuple[int, int, dict[str, Any]]] = queue.PriorityQueue()
_command_sequence = itertools.count()
_PRIORITY_URGENT = 0
_PRIORITY_NORMAL = 1
_connected = threading.Event()
_connecting = threading.Event()
_connect_cancel = threading.Event()
_discover_cancel = threading.Event()
_session_active = threading.Event()
_session_phase: str | None = None
_stop_phase: str | None = None
_in_flight: str | None = None
_interrupt_pending = False
_INTERRUPT_MARKER = "astro-dwarf-interrupt"
_QUIET_OPERATIONS = {"device_state", "stack_status"}
_STATE_REFRESH_SECONDS = 30.0
_STATUS_POLL_SECONDS = 2.0
_PHOTO_AF_SETTLE_S = 2.5
_PHOTO_AF_TIMEOUT_S = 60.0
_LINKAGE_AF_WATCH_S = 8.0
_LINKAGE_AF_POLL_S = 0.75
# Photo or DSO mode to restore when a panorama framing session ends.
# A finished shoot always returns to Photo, even if framing is still marked running.
_panorama_return_mode: tuple[int, int] | None = None
_panorama_seen_active = False
_panorama_shot_seen = False
_autofocus_started = 0.0
_autofocus_last_move = 0.0
_autofocus_last_pos: int | None = None
_focus_moving = False
_focus_cancel = threading.Event()
_linkage_af_until = 0.0
_MODEL_IDS = {"Dwarf II": "2", "Dwarf 3": "3", "Dwarf Mini": "5"}
# Set once the steppers answer CODE_STEP_MOTOR_NEED_RESET: absolute position
# reads keep failing until the mount is homed, so stop probing this session.
_motors_unhomed = False
# Dual Lenses Locating (cmd 14009) always works in wide-camera 1920x1080 pixels.
_LINKAGE_W = 1920
_LINKAGE_H = 1080
# Object track (module 7). 14800 starts a box on the live frame; 14801 stops it.
_MODULE_TRACK = 7
CMD_TRACK_STOP_TRACK = 14801


def emit(payload: dict[str, Any]) -> None:
    with _write_lock:
        sys.__stdout__.write(json.dumps(payload, default=str) + "\n")
        sys.__stdout__.flush()


_SESSION_LOG: Path | None = None
_session_log_lock = threading.Lock()


def _session_log_path() -> Path:
    global _SESSION_LOG
    if _SESSION_LOG is None:
        raw = str(os.environ.get("ASTRO_DWARF_LOG") or "").strip()
        _SESSION_LOG = Path(raw) if raw else Path.cwd() / "app-session.log"
    return _SESSION_LOG


def _write_session_log(level: str, message: str) -> None:
    text = str(message or "").strip()
    if not text:
        return
    try:
        line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {str(level or 'info').upper():<7} {text}\n"
        with _session_log_lock:
            path = _session_log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
    except OSError:
        pass


def log(message: str, level: str = "info") -> None:
    emit({"event": "log", "level": level, "message": message})
    _write_session_log(level, message)


def report_status(kind: str, step: str) -> None:
    emit({"event": "status", "kind": kind, "step": step})


def _client_status() -> Any:
    try:
        from dwarf_python_api.lib import websockets_utils

        if getattr(websockets_utils, "client_instance", None) is None:
            return None
        return websockets_utils.get_client_status()
    except Exception:
        return None


def _queued_internal(command: str) -> bool:
    with _commands.mutex:
        return any(
            item.get("internal") and item.get("command") == command
            for _priority, _sequence, item in _commands.queue
        )


def _put_command(message: dict[str, Any], priority: int = _PRIORITY_NORMAL) -> None:
    _commands.put((priority, next(_command_sequence), message))


def request_state_refresh() -> None:
    """Queue a full device-state read behind the current SDK command."""
    if _connected.is_set() and not _queued_internal("device_state"):
        _put_command({"command": "device_state", "internal": True})


def _sdk_socket() -> tuple[Any, Any]:
    """Return the SDK's live websocket client and its event loop (or Nones)."""
    try:
        from dwarf_python_api.lib import websockets_utils

        client = getattr(websockets_utils, "client_instance", None)
        loop = getattr(websockets_utils, "event_loop", None)
        if client is None or loop is None or loop.is_closed():
            return None, None
        return client, loop
    except Exception:
        return None, None


def _interrupt_sdk_wait(reason: str) -> bool:
    """Wake the SDK call blocked on the result queue so it returns False.

    The SDK waits on ``client_instance.result_queue`` for the device reply;
    pushing a warning result makes ``send_socket_message`` return immediately.
    """
    global _interrupt_pending
    client, loop = _sdk_socket()
    if client is None:
        return False
    try:
        from dwarf_python_api.lib import websockets_utils

        payload = {
            "result": websockets_utils.Dwarf_Result.WARNING,
            "message": _INTERRUPT_MARKER,
            "code": websockets_utils.ERROR_INTERRUPTED,
            "reason": reason,
        }
        loop.call_soon_threadsafe(client.result_queue.put_nowait, payload)
        _interrupt_pending = True
        return True
    except Exception:
        return False


def _drain_result_queue() -> None:
    """Drop leftover SDK results so a prior fire-and-forget command cannot complete the next wait."""
    global _interrupt_pending
    _interrupt_pending = False
    client, loop = _sdk_socket()
    if client is None:
        return

    async def drain() -> None:
        while True:
            try:
                client.result_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    try:
        asyncio.run_coroutine_threadsafe(drain(), loop).result(timeout=2)
    except Exception:
        pass


def request_stop(reason: str = "Session stopped") -> None:
    """Abort the running session from the reader thread without touching the SDK.

    Sets the stop flag (checked between steps) and wakes any SDK call that is
    waiting for a device reply. The actual stop commands run afterwards on the
    command thread so they never race the interrupted call.
    """
    global _stop_phase
    _stop_phase = _session_phase
    _stop.set()
    if _session_active.is_set() or _in_flight is not None:
        report_status("stop", _stop_wait_label(_session_phase or _in_flight))
    else:
        report_status("stop", "Sending stop commands")
    if _in_flight is not None:
        _interrupt_sdk_wait(reason)


def _telemetry_loop() -> None:
    """Flush buffered telemetry, mirror the SDK cache, and refresh device state."""
    last_status = 0.0
    last_refresh = time.monotonic()
    while True:
        time.sleep(0.25)
        tap = _tap
        if tap is None:
            continue
        if not _connected.is_set():
            _reset_linkage_autofocus_watch()
            last_refresh = time.monotonic()
            continue
        try:
            tap.flush()
        except Exception:
            pass
        if tap.snapshot().get("power_off"):
            _connected.clear()
            continue
        now = time.monotonic()
        if now - last_status >= _STATUS_POLL_SECONDS:
            last_status = now
            status = _client_status()
            if status is not None:
                tap.poll_client_status(status)
        snapshot = tap.snapshot()
        _maybe_restore_after_panorama(snapshot)
        _maybe_poll_linkage_autofocus(now, snapshot)
        _maybe_finish_photo_autofocus(snapshot, now)
        # Command-triggered refreshes stamp state_snapshot_at too, so they push the periodic one out.
        snapshot_at = snapshot.get("state_snapshot_at")
        if isinstance(snapshot_at, (int, float)):
            last_refresh = max(last_refresh, now - max(0.0, time.time() - float(snapshot_at)))
        refresh_s = _state_refresh_seconds(snapshot, now)
        if now - last_refresh >= refresh_s:
            last_refresh = now
            request_state_refresh()


_SEND_TIMEOUT_S = 5.0
_call_timeout_s: float | None = None


def send_without_response(
    message: Any,
    command: int,
    module_id: int,
    timeout: float | None = None,
) -> bool:
    """Send a V3 command without waiting for the SDK's blocking reply."""
    if _api is None:
        return False
    seconds = float(_SEND_TIMEOUT_S if timeout is None else timeout)
    if _call_timeout_s is not None and timeout is None:
        seconds = min(seconds, max(0.25, float(_call_timeout_s)))
    client, loop = _sdk_socket()
    send = None
    try:
        socket_globals = _api.connect_socket.__globals__
        send = socket_globals.get("send_socket")
        if client is None:
            client = socket_globals.get("client_instance")
        if loop is None and client is not None:
            task = getattr(client, "task", None)
            loop = task.get_loop() if task is not None else None
    except Exception:
        return False
    if client is None or send is None or loop is None or getattr(loop, "is_closed", lambda: False)():
        return False
    future = asyncio.run_coroutine_threadsafe(
        asyncio.wait_for(send(message, command, 0, module_id), timeout=seconds),
        loop,
    )
    try:
        return bool(future.result(timeout=seconds + 0.5))
    except (TimeoutError, asyncio.TimeoutError):
        future.cancel()
        _interrupt_sdk_wait("send timed out")
        log(f"Command {command} send timed out after {seconds:.0f}s", "warning")
        return False


def _forget_pending_command(command: int) -> None:
    """Drop a fire-and-forget command so its reply cannot finish the next SDK wait.

    dwarf_python_api 3.1.2 records panorama replies against ``client.command``.
    This app does not wait on those replies.
    """
    client, loop = _sdk_socket()
    if client is not None and loop is not None and not getattr(loop, "is_closed", lambda: True)():

        async def release() -> None:
            if getattr(client, "command", None) == command:
                client.command = None

        try:
            asyncio.run_coroutine_threadsafe(release(), loop).result(timeout=2)
        except Exception:
            pass
    _drain_result_queue()


FUNCTIONS = {
    "disconnect": "perform_disconnect",
    "reboot": "perform_reboot",
    "power_down": "perform_powerdown",
    "lights_on": "perform_powerOpenRGB",
    "lights_off": "perform_powerCloseRGB",
    "indicator_on": "perform_powerIndOn",
    "indicator_off": "perform_powerIndOff",
    "time": "perform_time",
    "timezone": "perform_timezone",
    "location": "perform_set_location",
    "host_master": "set_HostMaster",
    "host_release": "unset_HostMaster",
    "device_state": "perform_get_device_state_info",
    "go_live": "perform_GoLive",
    "photo_mode": "perform_enter_photo_mode",
    "astro_mode": "perform_enter_astro_mode",
    "enter_camera": "perform_enter_camera",
    "shooting_mode": "perform_enter_shooting_mode",
    "open_camera": "perform_open_camera",
    "open_wide_camera": "perform_open_widecamera",
    "set_preview_quality": "perform_set_preview_quality",
    "calibrate": "perform_calibration",
    "stop_calibrate": "perform_stop_calibration",
    "autofocus": "perform_start_autofocus",
    "stop_autofocus": "perform_stop_autofocus",
    "polar": "start_polar_align",
    "stop_polar": "stop_polar_align",
    "goto": "perform_goto",
    "goto_solar": "perform_goto_stellar",
    "stop_goto": "perform_stop_goto",
    "joystick": "perform_motor_joystick_v3",
    "stop_motors": "perform_motor_joystick_stop_v3",
    "set_exposure": "perform_set_astro_exposure_by_name_v3",
    "set_gain": "perform_set_astro_gain_v3",
    "set_photo_exposure": "perform_set_exposure_by_name_v3",
    "set_photo_gain": "perform_set_gain_by_camera_v3",
    "set_ir": "perform_set_ir_filter_v3",
    "set_count": "perform_set_astro_stack_count_v3",
    "set_mosaic_count": "perform_set_astro_mosaic_count_v3",
    "set_binning": "perform_set_astro_stack_binning_v3",
    "astro": "perform_takeAstroPhoto",
    "wait_astro": "perform_waitEndAstroPhoto",
    "wait_astro_resume": "perform_waitRetryEndAstroPhoto",
    "stop_astro": "perform_stopAstroPhoto",
    "wide_astro": "perform_takeAstroWidePhoto",
    "wait_wide": "perform_waitEndAstroWidePhoto",
    "wait_wide_resume": "perform_waitRetryEndAstroWidePhoto",
    "stop_wide": "perform_stopAstroWidePhoto",
    "mosaic": "perform_start_mosaic_v3",
    "stack_status": "perform_read_astro_stacking_status_v3",
    "burst_start": "perform_start_burst_v3",
    "burst_stop": "perform_stop_burst_v3",
    "record_start": "perform_start_record_v3",
    "record_stop": "perform_stop_record_v3",
    "timelapse_start": "perform_start_timelapse_v3",
    "timelapse_stop": "perform_stop_timelapse_v3",
    "photo": "perform_takePhoto",
    "wide_photo": "perform_takeWidePhoto",
    "set_wb": "perform_set_wb_v3",
    "set_wb_preset": "perform_set_wb_preset_by_name_v3",
    "set_brightness": "perform_set_brightness_v3",
    "set_contrast": "perform_set_contrast_v3",
    "set_saturation": "perform_set_saturation_v3",
    "set_hue": "perform_set_hue_v3",
    "set_sharpness": "perform_set_sharpness_v3",
    "set_burst_count": "perform_set_burst_count_v3",
    "set_burst_interval": "perform_set_burst_interval_v3",
    "set_timelapse_interval": "perform_set_timelapse_interval_v3",
    "set_timelapse_duration": "perform_set_timelapse_duration_v3",
    "set_stack_format": "perform_set_astro_stack_format_v3",
    "set_auto_calibration": "perform_set_astro_auto_calibration_v3",
    "read_camera": "perform_read_camera_params_http_v3",
}

_OPERATION_LABELS = {
    "go_live": "Closing previous capture",
}

# Firmware DSO stacking mode. Sun/Moon/Planet use 8/9/10 instead.
_ASTRO_SHOOTING_MODE = 2
_ASTRO_SHOOTING_TECH = 2
_PHOTO_SHOOTING_MODE = 1
_PHOTO_STILL_TECH = 1
# Official app: panorama is shooting mode 7 and technique 6. The stored
# row/column grid is ignored unless those are set first.
_PANORAMA_SHOOTING_MODE = 7
_PANORAMA_SHOOTING_TECH = 6
_MODULE_DEVICE_CONFIG = 14
_CMD_SWITCH_SHOOTING_MODE = 16402
_CMD_SWITCH_SHOOTING_TECH = 16403
_PARAM_PANORAMA_ROWS = 0x0702F0000000001C
_PARAM_PANORAMA_COLS = 0x0702F0000000001D
# PHOTO mode techniques: 1 still, 3 burst, 4 video, 5 timelapse.
_CAPTURE_TECHNIQUES = {
    "photo": 1,
    "wide_photo": 1,
    "burst_start": 3,
    "record_start": 4,
    "timelapse_start": 5,
}
# Photo-mode capture: tele uses module 1 / 100xx; wide uses module 2 / 120xx.
# The installed SDK only exposes tele start/stop helpers.
_PHOTO_CAPTURE_STARTS = {"burst_start", "record_start", "timelapse_start"}
_PHOTO_CAPTURE_STOPS = {"burst_stop", "record_stop", "timelapse_stop"}
_PHOTO_CAPTURE_STATES = {
    "burst_start": "burst_state",
    "burst_stop": "burst_state",
    "record_start": "record_state",
    "record_stop": "record_state",
    "timelapse_start": "timelapse_state",
    "timelapse_stop": "timelapse_state",
}
_TELE_PHOTO_CAPTURE = {
    "burst_start": ("ReqBurstPhoto", 10003, 1),
    "burst_stop": ("ReqStopBurstPhoto", 10004, 1),
    "record_start": ("ReqStartRecord", 10005, 1),
    "record_stop": ("ReqStopRecord", 10006, 1),
    "timelapse_start": ("ReqStartTimeLapse", 10033, 1),
    "timelapse_stop": ("ReqStopTimeLapse", 10034, 1),
}
_WIDE_PHOTO_CAPTURE = {
    "burst_start": ("ReqBurstPhoto", 12023, 2),
    "burst_stop": ("ReqStopBurstPhoto", 12024, 2),
    "record_start": ("ReqStartRecord", 12030, 2),
    "record_stop": ("ReqStopRecord", 12031, 2),
    "timelapse_start": ("ReqStartTimeLapse", 12025, 2),
    "timelapse_stop": ("ReqStopTimeLapse", 12026, 2),
}
# Camera that accepted the current burst/record/timelapse start, so stop
# stays on that sensor if the HUD selection changes mid-capture.
_photo_capture_camera = ""


def _photo_capture_route(
    operation: str,
    camera: str,
    model: str = "",
    active_camera: str = "",
) -> tuple[str, int, int] | None:
    """Protobuf name, firmware command, and module for a photo-mode capture."""
    if operation not in _TELE_PHOTO_CAPTURE:
        return None
    selected = "wide" if str(camera or "").strip().lower() == "wide" else "tele"
    if operation in _PHOTO_CAPTURE_STOPS:
        selected = "wide" if str(active_camera or selected).strip().lower() == "wide" else "tele"
    if selected == "wide" and str(model or "") != "Dwarf II":
        return _WIDE_PHOTO_CAPTURE[operation]
    return _TELE_PHOTO_CAPTURE[operation]


def configure(device: dict[str, Any]) -> bool:
    global _api, _device, _SESSION_LOG
    _device = device
    raw = str(os.environ.get("ASTRO_DWARF_LOG") or "").strip()
    _SESSION_LOG = Path(raw) if raw else Path.cwd() / "app-session.log"
    folder = Path(tempfile.mkdtemp(prefix=f"astro-dwarf-{device['id'][:8]}-"))
    actual_id = {"Dwarf II": 2, "Dwarf 3": 3, "Dwarf Mini": 5}.get(device.get("model"), 3)
    (folder / "config.py").write_text(
        "\n".join(
            [
                f'DWARF_IP = "{device.get("ip_address", "")}"',
                f'DWARF_ID = "{actual_id - 1}"',
                'DWARF_UI = "True"',
                'CLIENT_ID = "0000DAF2-0000-1000-8000-00805F9B34FB"',
                'TIMEOUT_CMD = "0"',
                'LOG_FILE = "False"',
                "DEBUG = False",
                "TRACE = False",
            ]
        ),
        encoding="utf-8",
    )
    (folder / "config.ini").write_text(
        "\n".join(
            [
                "[CONFIG]",
                f"LATITUDE = {device.get('latitude', 0)}",
                f"LONGITUDE = {device.get('longitude', 0)}",
                f"TIMEZONE = {device.get('timezone_name', 'UTC')}",
                f"BLE_STA_SSID = {device.get('wifi_ssid', '')}",
                f"BLE_STA_PWD = {device.get('wifi_password', '')}",
                f"BLE_PSD = {device.get('ble_password') or 'DWARF_12345678'}",
            ]
        ),
        encoding="utf-8",
    )
    os.chdir(folder)
    with contextlib.redirect_stdout(sys.stderr):
        from dwarf_python_api.lib import dwarf_utils, websockets_utils

        _api = dwarf_utils
    install_sdk_logging(emit)
    global _tap
    _tap = TelemetryTap(emit, _MODEL_IDS.get(str(device.get("model")), "3"), device_id=str(device.get("id") or ""))
    if not _tap.install(websockets_utils):
        log("Telemetry tap unavailable; only SDK cache values will be shown", "warning")
    threading.Thread(target=_telemetry_loop, name="telemetry", daemon=True).start()
    log(f"Worker ready for {device.get('name')} at {device.get('ip_address')}")
    return True


def _timezone_values() -> list[str]:
    name = str(_device.get("timezone_name") or "UTC").strip() or "UTC"
    values = [name]
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        offset = datetime.now(ZoneInfo(name)).utcoffset()
        if offset is not None:
            total = int(offset.total_seconds() // 60)
            sign = "+" if total >= 0 else "-"
            hours, minutes = divmod(abs(total), 60)
            for prefix in ("GMT", "UTC"):
                stamp = f"{prefix}{sign}{hours:02d}:{minutes:02d}"
                if stamp not in values:
                    values.append(stamp)
    except Exception:
        pass
    return values


def _set_timezone() -> Any:
    """CMD_SYSTEM_SET_TIME_ZONE (13001). Try IANA name, then GMT/UTC offsets."""
    from dwarf_python_api.proto import system_pb2

    last: Any = False
    for value in _timezone_values():
        message = system_pb2.ReqSetTimezone()
        message.timezone = value
        log(f"Timezone is : {value}", "notice")
        last = _send_request("timezone", message, 13001, 4, "Set Timezone")
        if last == 0:
            return True
        if last is False:
            return False
        log(f"Timezone {value} rejected ({last}), trying next format", "debug")
    log(
        "Firmware rejected timezone strings; clock offset was already applied by SET_TIME",
        "debug",
    )
    return False


def _site_coordinates() -> tuple[float, float]:
    try:
        latitude = float(_device.get("latitude") or 0)
        longitude = float(_device.get("longitude") or 0)
    except (TypeError, ValueError):
        return 0.0, 0.0
    return latitude, longitude


def _set_location() -> Any:
    """CMD_SYSTEM_SET_LOCATION (13010) using the worker's device coordinates.

    The SDK wrapper reads config.ini from the process cwd. Sending the proto
    from ``_device`` keeps a cwd/config miss from silently writing 0,0.
    """
    from dwarf_python_api.proto import system_pb2

    latitude, longitude = _site_coordinates()
    if abs(latitude) < 1e-9 and abs(longitude) < 1e-9:
        log(
            "Telescope location is lat=0, long=0 — set your site coordinates or polar alignment and tracking will be wrong",
            "warning",
        )
        return False
    message = system_pb2.ReqSetLocation()
    message.latitude = latitude
    message.longitude = longitude
    message.altitude = 0
    log(f"Location is : lat={latitude}, long={longitude}", "notice")
    return _send_request("location", message, 13010, 4, "Set Location")


def _motor_position(motor_id: int) -> float | None:
    """Read one axis via CMD 14011. Position is degrees.

    Returns None straight away when the firmware replies with an error (most
    often NEED_RESET on a mount that has not been homed) instead of waiting
    for the timeout, and remembers NEED_RESET so later taps skip the probe.
    """
    global _motors_unhomed
    from dwarf_python_api.proto import motor_control_pb2

    if _tap is None or _motors_unhomed:
        return None
    before = time.monotonic()
    message = motor_control_pb2.ReqMotorGetPosition()
    message.id = int(motor_id)
    send_without_response(message, 14011, 6)
    deadline = time.monotonic() + 1.5
    key = f"motor_pos_{int(motor_id)}"
    stamp_key = f"{key}_at"
    while time.monotonic() < deadline:
        snap = _tap.snapshot()
        stamped = snap.get(stamp_key)
        if isinstance(stamped, (int, float)) and float(stamped) >= before - 0.05:
            try:
                return float(snap[key])
            except (KeyError, TypeError, ValueError):
                return None
        last_at = snap.get("motor_pos_last_at")
        if isinstance(last_at, (int, float)) and float(last_at) >= before - 0.05:
            try:
                code = int(snap.get("motor_pos_last_code") or 0)
            except (TypeError, ValueError):
                code = 0
            if code != 0:
                if code == CODE_STEP_MOTOR_NEED_RESET:
                    _motors_unhomed = True
                return None
        time.sleep(0.04)
    return None


def _wide_linkage_pixels(nx: float, ny: float) -> tuple[int, int]:
    """Map a 0-1 wide-view tap onto firmware DualCameraLinkage pixels.

    Cmd 14009 already slews that wide-frame pixel onto the tele camera.
    Do not add the PictureMatching box: live taps showed that shift pulling
    a left-side click (raw 553) to near-centre (838).
    """
    x = nx * (_LINKAGE_W - 1)
    y = ny * (_LINKAGE_H - 1)
    return (
        int(round(max(0.0, min(float(_LINKAGE_W - 1), x)))),
        int(round(max(0.0, min(float(_LINKAGE_H - 1), y)))),
    )


def _send_dual_camera_linkage(x: int, y: int) -> bool:
    """Dual Lenses Locating (official app double-tap). CMD 14009, MODULE_MOTOR."""
    from dwarf_python_api.proto import motor_control_pb2

    message = motor_control_pb2.ReqDualCameraLinkage()
    message.x = int(x)
    message.y = int(y)
    return send_without_response(message, 14009, 6)


def _center_wide_view(nx: float, ny: float) -> dict[str, Any]:
    """Send a 0-1 wide-frame tap as Dual Lenses Locating in 1920x1080 pixels."""
    nx = max(0.0, min(1.0, float(nx)))
    ny = max(0.0, min(1.0, float(ny)))
    x, y = _wide_linkage_pixels(nx, ny)
    detail = {
        "path": "14009",
        "x": x,
        "y": y,
        "nx": nx,
        "ny": ny,
        "ok": False,
    }
    log(
        f"Center tap ({nx:.3f}, {ny:.3f}) → Dual Lenses Locating ({x}, {y}) of "
        f"{_LINKAGE_W}×{_LINKAGE_H}",
        "debug",
    )
    if _send_dual_camera_linkage(x, y):
        detail["ok"] = True
        _arm_linkage_autofocus_watch()
        return detail
    log("Dual Lenses Locating failed", "error")
    return detail


_FOCUS_FAR = 0
_FOCUS_NEAR = 1
_FOCUS_STEP_TIMEOUT = 2.5
# One manual command moves one step. A larger jump is a stale packet.
_FOCUS_STEP_MAX = 1
# CMD 15002 keeps running after 15003. Two logged stops (a 600 target that
# landed on 527, and a 527→600 slew that ran on to 681) both coasted ~80 steps.
_FOCUS_COAST = 80
# Below this, the coast is longer than the move, so single steps are faster.
_FOCUS_SLEW_MIN = 56
# Steps per second while 15002 is held, used when position packets lag the motor.
_FOCUS_SLEW_RATE = 100
_FOCUS_BURST_MAX_S = 4.0


def _focus_position() -> int | None:
    snap = _tap.snapshot() if _tap else {}
    value = snap.get("focus_position")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _reset_photo_autofocus_watch() -> None:
    global _autofocus_started, _autofocus_last_move, _autofocus_last_pos
    _autofocus_started = 0.0
    _autofocus_last_move = 0.0
    _autofocus_last_pos = None
    if _tap is not None:
        _tap._hold_photo_autofocus = False


def _mark_photo_autofocus_running() -> None:
    """Latch photo AF until the motor settles, exclusive-state idle, or timeout."""
    global _autofocus_started, _autofocus_last_move, _autofocus_last_pos
    now = time.monotonic()
    _autofocus_started = now
    _autofocus_last_move = now
    _autofocus_last_pos = _focus_position()
    if _tap is not None:
        _tap._hold_photo_autofocus = True
        _tap.update({"autofocus_state": "running"}, force=True)


def _clear_photo_autofocus(reason: str, *, warning: bool = False) -> None:
    if not _autofocus_started:
        return
    _reset_photo_autofocus_watch()
    if _tap is not None:
        _tap.update({"autofocus_state": "idle"}, force=True)
    log(reason, "warning" if warning else "debug")


def _reset_linkage_autofocus_watch() -> None:
    global _linkage_af_until
    _linkage_af_until = 0.0


def _linkage_autofocus_modes() -> set[int]:
    """Photo and DSO. A wide tap can run tele focus in either."""
    return {_PHOTO_SHOOTING_MODE, 2}


def _arm_linkage_autofocus_watch() -> None:
    """After a wide tap, read focus exclusive-state while the hunt can still be running.

    Dual Lenses Locating starts tele autofocus without a focus-state notify.
    The focus-position packet is the position after that hunt, so it must not
    light AUTO FOCUS. Device state carries normal_auto_focus_state while the
    motor is actually moving.
    """
    global _linkage_af_until
    snap = _tap.snapshot() if _tap is not None else {}
    try:
        mode = int(snap.get("shooting_mode"))
    except (TypeError, ValueError):
        mode = 0
    if mode not in _linkage_autofocus_modes() or snap.get("autofocus_state") in ("running", "stopping"):
        _reset_linkage_autofocus_watch()
        return
    _linkage_af_until = time.monotonic() + _LINKAGE_AF_WATCH_S
    request_state_refresh()


def _state_refresh_seconds(snapshot: dict[str, Any], now: float) -> float:
    if snapshot.get("autofocus_state") in ("running", "stopping"):
        return _STATUS_POLL_SECONDS
    if 0 < _linkage_af_until and now < _linkage_af_until:
        return _LINKAGE_AF_POLL_S
    return _STATE_REFRESH_SECONDS


def _maybe_poll_linkage_autofocus(now: float, snapshot: dict[str, Any]) -> None:
    """Stop the fast device-state poll once the hunt is visible or the window ends.

    A running exclusive state already lights the pad. Do not invent a second
    autofocus from the focus position that arrives when the hunt is over.
    """
    if _linkage_af_until <= 0:
        return
    if _autofocus_started or now >= _linkage_af_until or snapshot.get("autofocus_state") in ("running", "stopping"):
        _reset_linkage_autofocus_watch()


def _maybe_finish_photo_autofocus(snapshot: dict[str, Any], now: float) -> None:
    """Release photo AF when the focus motor stops or firmware reports idle."""
    global _autofocus_last_move, _autofocus_last_pos
    if not _autofocus_started:
        return
    state = snapshot.get("autofocus_state")
    if state in ("idle", "stopped"):
        _reset_photo_autofocus_watch()
        return
    position = snapshot.get("focus_position")
    try:
        pos = int(position) if position is not None else None
    except (TypeError, ValueError):
        pos = None
    if pos is not None and pos != _autofocus_last_pos:
        _autofocus_last_pos = pos
        _autofocus_last_move = now
    if now - _autofocus_started >= _PHOTO_AF_TIMEOUT_S:
        _clear_photo_autofocus("Photo autofocus timed out waiting for firmware idle", warning=True)
        return
    if now - _autofocus_started >= 3.0 and now - _autofocus_last_move >= _PHOTO_AF_SETTLE_S:
        _clear_photo_autofocus("Photo autofocus settled")


def _focus_interrupted() -> bool:
    return _stop.is_set() or _focus_cancel.is_set()


def _begin_manual_focus_activity() -> None:
    """Light AUTO FOCUS for a typed move so that pad can stop it."""
    global _focus_moving
    _focus_moving = True
    _focus_cancel.clear()
    if _tap is not None:
        _tap._hold_photo_autofocus = True
        _tap.update({"autofocus_state": "running"}, force=True)


def _end_manual_focus_activity() -> None:
    global _focus_moving
    _focus_moving = False
    if _tap is not None:
        _tap._hold_photo_autofocus = False
        _tap.update({"autofocus_state": "idle"}, force=True)


def _focus_advanced(direction: int, previous: int, position: int) -> bool:
    return position < previous if direction == _FOCUS_NEAR else position > previous


def _focus_past(direction: int, target: int, position: int) -> bool:
    """True when a reading has gone beyond the target in the latched direction."""
    return position < target if direction == _FOCUS_NEAR else position > target


def _focus_one_step(
    direction: int,
    step_from: int,
    deadline: float,
    *,
    max_advance: int | None = None,
) -> int | None:
    """One acknowledged step. None means the command was not sent.

    Readings that go backward, or jump by more than one step when a limit is
    set, are ignored. The motor direction is not changed to chase them.
    """
    from dwarf_python_api.proto import focus_pb2

    message = focus_pb2.ReqManualSingleStepFocus()
    message.direction = direction
    if send_without_response(message, 15001, 8) is False:
        return None
    step_deadline = min(deadline, time.monotonic() + _FOCUS_STEP_TIMEOUT)
    while time.monotonic() < step_deadline:
        if _focus_interrupted():
            raise InterruptedError("Focus move stopped")
        time.sleep(0.05)
        position = _focus_position()
        if position is None or not _focus_advanced(direction, step_from, position):
            continue
        if max_advance is not None and abs(position - step_from) > max_advance:
            continue
        return position
    raise RuntimeError("Focus motor did not move")


def _nudge_focus(direction: int) -> bool:
    """One telephoto step. Completes when telemetry advances in that direction."""
    direction = _FOCUS_NEAR if int(direction) else _FOCUS_FAR
    current = _focus_position()
    if current is None:
        raise RuntimeError("Focus position is unknown. Wait for telemetry, then try again.")
    moved = _focus_one_step(direction, current, time.monotonic() + _FOCUS_STEP_TIMEOUT)
    if moved is None:
        return False
    return True


def _focus_remaining(direction: int, target: int, position: int) -> int:
    return position - target if direction == _FOCUS_NEAR else target - position


def _focus_slew(direction: int, target: int, current: int, deadline: float) -> int | None:
    """Run continuous focus until the remainder is about one coast, then stop.

    CMD 15002 moves about 100 steps per second and keeps going for about 80
    steps after 15003. Stopping on the live position, and on that rate when
    packets lag, covers a long gap in one burst. None means the start was
    not sent.
    """
    from dwarf_python_api.proto import focus_pb2

    message = focus_pb2.ReqManualContinuFocus()
    message.direction = direction
    if send_without_response(message, 15002, 8) is False:
        return None
    started = time.monotonic()
    start_pos = current
    try:
        while True:
            if _focus_interrupted():
                raise InterruptedError("Focus move stopped")
            if time.monotonic() >= deadline or time.monotonic() - started >= _FOCUS_BURST_MAX_S:
                break
            position = _focus_position()
            if position is not None:
                current = position
            remaining = _focus_remaining(direction, target, current)
            predicted = abs(target - start_pos) - int((time.monotonic() - started) * _FOCUS_SLEW_RATE)
            if remaining <= _FOCUS_COAST or predicted <= _FOCUS_COAST or _focus_past(direction, target, current):
                break
            time.sleep(0.05)
    finally:
        send_without_response(focus_pb2.ReqStopManualContinuFocus(), 15003, 8)
    return _wait_focus_settled(current, deadline)


def _wait_focus_settled(fallback: int, deadline: float) -> int:
    """Read until the step count stops changing, so the coast is included."""
    last = _focus_position()
    if last is None:
        last = fallback
    stable = time.monotonic()
    limit = min(deadline, time.monotonic() + 1.5)
    while time.monotonic() < limit:
        if _focus_interrupted():
            raise InterruptedError("Focus move stopped")
        time.sleep(0.05)
        position = _focus_position()
        if position is None or position == last:
            if time.monotonic() - stable >= 1.5:
                return last
            continue
        last = position
        stable = time.monotonic()
    return last


def _focus_trim(target: int, current: int, deadline: float) -> int | None:
    """Single-step a settled remainder. None means a step command was not sent."""
    misses = 0
    while current != target:
        if _focus_interrupted():
            raise InterruptedError("Focus move stopped")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Focus stopped at {current}, wanted {target}")
        direction = _FOCUS_NEAR if target < current else _FOCUS_FAR
        try:
            moved = _focus_one_step(direction, current, deadline, max_advance=_FOCUS_STEP_MAX)
        except RuntimeError:
            misses += 1
            if misses > 8:
                raise RuntimeError(f"Focus stopped at {current}, wanted {target}") from None
            continue
        if moved is None:
            return None
        misses = 0
        current = moved
    return current


def _set_focus_position(target: int) -> bool:
    """Move the telephoto focus motor to a step count.

    There is no absolute focus command. CMD 15002 runs until 15003 and then
    coasts about 80 steps, so a long gap is one timed burst. CMD 15001 only
    walks the last few steps. AUTO FOCUS stays lit until the move ends, and
    that pad's stop cancels the burst.
    """
    target = int(target)
    current = _focus_position()
    if current is None:
        raise RuntimeError("Focus position is unknown. Wait for telemetry, then try again.")
    if current == target:
        return True

    gap = abs(target - current)
    deadline = time.monotonic() + min(60.0, max(12.0, gap / _FOCUS_SLEW_RATE + 8.0))
    log(f"Focus {current} → {target}", "info")
    _begin_manual_focus_activity()
    slews = 0
    try:
        while current != target:
            if _focus_interrupted():
                raise InterruptedError("Focus move stopped")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Focus stopped at {current}, wanted {target}")
            gap = abs(target - current)
            direction = _FOCUS_NEAR if target < current else _FOCUS_FAR
            if gap > _FOCUS_SLEW_MIN and slews < 3:
                slews += 1
                moved = _focus_slew(direction, target, current, deadline)
                if moved is None:
                    return False
                if moved == current and gap > _FOCUS_SLEW_MIN:
                    raise RuntimeError("Focus motor did not move")
                current = moved
                continue
            trimmed = _focus_trim(target, current, deadline)
            if trimmed is None:
                return False
            current = trimmed
    finally:
        _end_manual_focus_activity()
    log(f"Focus at {current}", "info")
    return True


_NUDGE_FULL_SCALE_DEG = 45.0
# How long a 100% nudge holds the stick, after the move command is on the wire.
# The stop is sent immediately. 3s is the old 2s hold plus the 1s the stop used to wait.
_NUDGE_FULL_HOLD_S = 3.0
_NUDGE_STEP_CAP = 80


def nudge_step_degrees(degrees: float) -> float:
    """How far one nudge should turn. The slew slider's 100% mark is 45°."""
    try:
        value = float(degrees)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(_NUDGE_FULL_SCALE_DEG, value))


def _shortest_deg(start: float, now: float) -> float | None:
    try:
        delta = (float(now) - float(start) + 180.0) % 360.0 - 180.0
    except (TypeError, ValueError):
        return None
    if not math.isfinite(delta) or abs(delta) > 150.0:
        return None
    return delta


def _motor_travel(start: tuple[float, float], now: tuple[float, float]) -> float | None:
    azimuth = _shortest_deg(start[0], now[0])
    altitude = _shortest_deg(start[1], now[1])
    if azimuth is None or altitude is None:
        return None
    return math.hypot(azimuth, altitude)


def _nudge_should_stop() -> bool:
    if _stop.is_set():
        return True
    with _commands.mutex:
        for item in _commands.queue:
            command = item[2].get("command")
            if command in ("stop_motors", "joystick", "joystick_nudge", "stop_all"):
                return True
    return False


def _send_joystick_vector(angle: float, length: float, *, fixed: bool) -> bool:
    from dwarf_python_api.proto import motor_control_pb2

    length = max(0.0, min(1.0, float(length)))
    if fixed:
        message = motor_control_pb2.ReqMotorServiceJoystickFixedAngle()
        command = 14007
    else:
        message = motor_control_pb2.ReqMotorServiceJoystick()
        command = 14006
    message.vector_angle = float(angle)
    message.vector_length = length
    return send_without_response(message, command, 6) is not False


def _send_joystick_stop() -> None:
    from dwarf_python_api.proto import motor_control_pb2

    try:
        send_without_response(motor_control_pb2.ReqMotorServiceJoystickStop(), 14008, 6)
    except Exception:
        pass


def _read_motor_pair() -> tuple[float, float] | None:
    """Azimuth and altitude in degrees, or None when the steppers are unhomed."""
    global _motors_unhomed
    if _tap is None:
        return None
    from dwarf_python_api.proto import motor_control_pb2

    before = time.monotonic()
    for motor_id in (1, 2):
        message = motor_control_pb2.ReqMotorGetPosition()
        message.id = motor_id
        send_without_response(message, 14011, 6, timeout=0.4)
    deadline = before + 0.45
    while True:
        snap = _tap.snapshot()
        stamped_code = snap.get("motor_pos_last_at")
        if isinstance(stamped_code, (int, float)) and float(stamped_code) >= before - 0.05:
            try:
                code = int(snap.get("motor_pos_last_code") or 0)
            except (TypeError, ValueError):
                code = 0
            if code == CODE_STEP_MOTOR_NEED_RESET:
                _motors_unhomed = True
                return None
            if code != 0:
                return None
        pair: list[float] = []
        fresh = True
        for motor_id in (1, 2):
            stamped = snap.get(f"motor_pos_{motor_id}_at")
            if not isinstance(stamped, (int, float)) or float(stamped) < before - 0.05:
                fresh = False
                break
            try:
                pair.append(float(snap[f"motor_pos_{motor_id}"]))
            except (KeyError, TypeError, ValueError):
                fresh = False
                break
        if fresh and len(pair) == 2:
            return (pair[0], pair[1])
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.03)


def _await_nudge_step(previous: tuple[float, float], timeout: float = 0.8) -> tuple[float, float] | None:
    """Wait until a fixed-angle step shows up on the encoders and settles."""
    deadline = time.monotonic() + timeout
    last = previous
    stable = 0
    while time.monotonic() < deadline:
        if _nudge_should_stop():
            return None
        current = _read_motor_pair()
        if current is None:
            time.sleep(0.04)
            continue
        moved = _motor_travel(previous, current)
        creep = _motor_travel(last, current)
        if moved is not None and moved >= 0.2:
            if creep is not None and creep < 0.2:
                stable += 1
                if stable >= 1:
                    return current
            else:
                stable = 0
            last = current
        time.sleep(0.04)
    if (_motor_travel(previous, last) or 0.0) >= 0.2:
        return last
    return None


def _repeat_fixed_steps(angle: float, degrees: float, origin: tuple[float, float]) -> float | None:
    """Replay the short firmware step until the encoders have turned `degrees`."""
    moved = 0.0
    step_size: float | None = None
    misses = 0
    previous = origin
    limit = time.monotonic() + min(22.0, max(6.0, degrees * 0.45 + 2.0))
    for _pulse in range(_NUDGE_STEP_CAP):
        if _nudge_should_stop() or time.monotonic() >= limit or moved >= degrees - 0.3:
            break
        remain = max(0.0, degrees - moved)
        if step_size is not None and step_size > 0.2 and remain < step_size:
            length = max(0.15, min(1.0, remain / step_size))
        else:
            length = 1.0
        if not _send_joystick_vector(angle, length, fixed=True):
            break
        landed = _await_nudge_step(previous)
        if landed is None:
            misses += 1
            if misses >= 2:
                break
            continue
        misses = 0
        step = _motor_travel(previous, landed)
        total = _motor_travel(origin, landed)
        if step is None or total is None or step < 0.2:
            misses += 1
            if misses >= 2:
                break
            continue
        step_size = step
        previous = landed
        moved = total
    return moved


def nudge_stick_length(degrees: float) -> float:
    """Stick power for a nudge. 100% is full stick; 50% is half stick."""
    span = nudge_step_degrees(degrees)
    if _NUDGE_FULL_SCALE_DEG <= 0:
        return 0.0
    return max(0.0, min(1.0, span / _NUDGE_FULL_SCALE_DEG))


def nudge_hold_seconds(degrees: float) -> float:
    """100% holds for the tuned full-stick time. Lower speeds hold for that fraction."""
    span = nudge_step_degrees(degrees)
    if span <= 0.0 or _NUDGE_FULL_SCALE_DEG <= 0:
        return 0.0
    return _NUDGE_FULL_HOLD_S * (span / _NUDGE_FULL_SCALE_DEG)


def _send_motor_packet_immediate(command: int, body: Any) -> bool:
    """Send a motor packet on the socket, skipping the SDK's 1-second wait."""
    client, loop = _sdk_socket()
    websocket = getattr(client, "websocket", None) if client is not None else None
    if websocket is None or loop is None:
        return False
    from dwarf_python_api.proto import base_pb2

    packet = base_pb2.WsPacket()
    packet.data = body.SerializeToString()
    packet.major_version = 1
    packet.minor_version = 20
    packet.device_id = 4
    packet.module_id = 6
    packet.cmd = int(command)
    packet.type = 0
    packet.client_id = str(getattr(client, "client_id", "") or "")
    try:
        future = asyncio.run_coroutine_threadsafe(websocket.send(packet.SerializeToString()), loop)
        future.result(timeout=0.5)
    except Exception:
        return False
    return True


def _send_joystick_immediate(angle: float, length: float) -> bool:
    """Send a stick vector without the SDK's 1-second delay before every packet."""
    from dwarf_python_api.proto import motor_control_pb2

    body = motor_control_pb2.ReqMotorServiceJoystick()
    body.vector_angle = float(angle)
    body.vector_length = max(0.0, min(1.0, float(length)))
    if _send_motor_packet_immediate(14006, body):
        return True
    return _send_joystick_vector(angle, length, fixed=False)


def _send_nudge_stop() -> None:
    """Stop a nudge as soon as the hold ends, without the SDK's 1-second wait."""
    from dwarf_python_api.proto import motor_control_pb2

    if not _send_motor_packet_immediate(14008, motor_control_pb2.ReqMotorServiceJoystickStop()):
        _send_joystick_stop()


def _hold_joystick(angle: float, degrees: float) -> None:
    """Hold the stick for exactly `nudge_hold_seconds`, then the caller stops it."""
    seconds = nudge_hold_seconds(degrees)
    length = nudge_stick_length(degrees)
    if seconds <= 0.0 or length <= 0.0:
        return
    if not _send_joystick_immediate(angle, length):
        return
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _nudge_should_stop():
            break
        remaining = deadline - time.monotonic()
        time.sleep(min(0.1, max(0.0, remaining)))
        if time.monotonic() >= deadline or _nudge_should_stop():
            break
        _send_joystick_immediate(angle, length)


def _slew_nudge_degrees(angle: float, degrees: float) -> bool:
    """Turn the head by `degrees` along a joystick heading.

    CMD 14007 ignores a length above 1 and always takes the same short step,
    so a single packet cannot be a 45° turn. Repeat that step until the
    encoders show the requested travel. Without encoders, hold the stick at
    that fraction of full power for the same fraction of the 100% time.
    """
    degrees = nudge_step_degrees(degrees)
    if degrees < 0.05:
        return True
    try:
        heading = float(angle) % 360.0
    except (TypeError, ValueError):
        return False
    _send_nudge_stop()
    try:
        origin = _read_motor_pair()
        if origin is None:
            log(f"Nudge {heading:.0f}° held for {degrees:.1f}° without encoder position", "info")
            _hold_joystick(heading, degrees)
            return True
        moved = _repeat_fixed_steps(heading, degrees, origin)
        shown = f"{moved:.1f}°" if isinstance(moved, float) else "unknown"
        log(f"Nudge {heading:.0f}° moved {shown} (asked {degrees:.1f}°)", "info")
        return True
    finally:
        _send_nudge_stop()


def sdk_call(operation: str, *args: Any) -> Any:
    global _motors_unhomed, _photo_capture_camera
    if _api is None:
        raise RuntimeError("Telescope worker is not configured")
    if operation == "astro_mode":
        return _ensure_astro_mode()
    if operation == "polar_position":
        _motors_unhomed = False
        return polar_position()
    if operation == "timezone":
        return _set_timezone()
    if operation == "location":
        return _set_location()
    if operation in ("calibrate", "polar", "goto", "goto_solar"):
        # These home the steppers, so later pointing reads can probe again.
        _motors_unhomed = False
    if operation in ("joystick", "stop_motors", "joystick_nudge"):
        from dwarf_python_api.proto import motor_control_pb2

        if operation == "joystick":
            message = motor_control_pb2.ReqMotorServiceJoystick()
            message.vector_angle = float(args[0])
            message.vector_length = float(args[1])
            return send_without_response(message, 14006, 6)
        if operation == "joystick_nudge":
            heading = float(args[0]) if args else 0.0
            travel = float(args[1]) if len(args) > 1 else 0.0
            return _slew_nudge_degrees(heading, travel)
        return send_without_response(motor_control_pb2.ReqMotorServiceJoystickStop(), 14008, 6)
    if operation == "center_tap":
        nx = float(args[0]) if args else 0.5
        ny = float(args[1]) if len(args) > 1 else 0.5
        return _center_wide_view(nx, ny)
    if operation == "manual_focus":
        return _nudge_focus(int(args[0]) if args else _FOCUS_FAR)
    if operation == "set_focus":
        return _set_focus_position(int(args[0]))
    if operation == "stop_autofocus" and _focus_cancel.is_set():
        from dwarf_python_api.proto import focus_pb2

        _focus_cancel.clear()
        send_without_response(focus_pb2.ReqStopManualContinuFocus(), 15003, 8)
        return True
    if operation in {"set_burst_interval", "set_timelapse_interval", "set_timelapse_duration"}:
        seconds = photo_capture_seconds(args[0] if args else None)
        if seconds is None:
            raise RuntimeError(f"{operation} needs a duration in seconds")
        args = (seconds,) + tuple(args[1:])
    if operation in {"set_exposure", "set_photo_exposure"} and args:
        model_id = str(args[1]) if len(args) > 1 and str(args[1]) in {"2", "3", "5"} else _MODEL_IDS.get(
            str(_device.get("model") or ""), "2"
        )
        args = (clamp_exposure_name(args[0], model_id, _param_camera(args) == "wide"),) + tuple(args[1:])
    if (
        not _force_camera_write
        and operation in {
            "set_ir",
            "set_exposure",
            "set_gain",
            "set_photo_exposure",
            "set_photo_gain",
            "set_auto_calibration",
            "set_stack_format",
            "set_auto_params",
            "set_burst_count",
            "set_burst_interval",
            "set_timelapse_interval",
            "set_timelapse_duration",
        }
        and camera_param_unchanged(
            operation,
            args,
            _tap.snapshot() if _tap is not None else {},
            _device if isinstance(_device, dict) else {},
        )
    ):
        log(f"{operation} already matches; skipping", "debug")
        return True
    if operation == "set_ir":
        return _set_ir_filter(args)
    if operation == "set_count":
        # img_to_take plus both cameras' stackCount. A matching local cache
        # must not skip this; wide stays at 999 until it is written.
        return _set_stack_count(args)
    if operation == "stop_goto":
        snapshot = _tap.snapshot() if _tap is not None else {}
        if snapshot.get("tracking_kind") == "object":
            from dwarf_python_api.proto import track_pb2

            ok = send_without_response(track_pb2.ReqStopTrack(), CMD_TRACK_STOP_TRACK, _MODULE_TRACK)
            if ok and _tap is not None:
                _tap.update(
                    {
                        "tracking_state": "idle",
                        "tracking_kind": "",
                        "tracking_target": "",
                        **track_box_off(),
                    },
                    force=True,
                )
            return ok
    if operation in ("stop_goto", "stop_astro", "stop_wide"):
        from dwarf_python_api.proto import astro_pb2

        stops = {
            "stop_goto": ("ReqStopGoto", 11004),
            "stop_astro": ("ReqStopCaptureRawLiveStacking", 11006),
            "stop_wide": ("ReqStopCaptureWideRawLiveStacking", 11017),
        }
        name, command = stops[operation]
        factory = getattr(astro_pb2, name, None)
        if factory is None and operation == "stop_wide":
            factory = getattr(astro_pb2, "ReqStopCaptureRawLiveStacking", None)
        if factory is None:
            raise NotImplementedError(f"Installed SDK does not provide '{operation}'")
        return send_without_response(factory(), command, 3)
    if operation == "normal_autofocus":
        # Live/photo AF (15000). Contrast-detects a bright scene; on a night
        # sky it racks toward infinity or fails. Keep for photo mode only.
        from dwarf_python_api.proto import focus_pb2

        _mark_photo_autofocus_running()
        return send_without_response(focus_pb2.ReqNormalAutoFocus(), 15000, 8)
    capture_spec = _photo_capture_route(
        operation,
        str(_device.get("camera") or ""),
        str(_device.get("model") or ""),
        _photo_capture_camera,
    )
    if capture_spec is not None:
        from dwarf_python_api.proto import camera_pb2

        message_name, command, module_id = capture_spec
        message = getattr(camera_pb2, message_name)()
        if operation == "burst_start":
            # Empty ReqBurstPhoto; count is a camera param. Do not call
            # perform_set_burst_count_v3 here — connect_socket can block 150 s
            # and the start packet never goes out.
            count = _param_int(args[0] if args else None)
            if not count and _tap is not None:
                count = _param_int(_tap.snapshot().get("burst_count"))
            if count:
                from dwarf_python_api.lib.dwarf_utils import PARAM_ID_BURST_COUNT
                from dwarf_python_api.proto import param_pb2

                param_msg = param_pb2.ReqSetGeneralIntParam()
                param_msg.param_id = PARAM_ID_BURST_COUNT
                param_msg.value = int(count)
                send_without_response(param_msg, 16703, 15)
        ok = send_without_response(message, command, module_id)
        if ok:
            state_key = _PHOTO_CAPTURE_STATES.get(operation)
            if operation in _PHOTO_CAPTURE_STARTS:
                _photo_capture_camera = "wide" if module_id == 2 else "tele"
                if _tap is not None and state_key:
                    running: dict[str, Any] = {state_key: "running"}
                    if state_key == "record_state":
                        running["record_seconds"] = 0
                    elif state_key == "timelapse_state":
                        running["timelapse_elapsed_s"] = 0
                        snap = _tap.snapshot()
                        video = photo_capture_seconds(snap.get("timelapse_duration")) or 0
                        interval = photo_capture_seconds(snap.get("timelapse_interval")) or 1
                        if video:
                            shoot = timelapse_shoot_seconds(video, interval)
                            running["timelapse_shoot_s"] = shoot
                            running["timelapse_total_s"] = shoot
                    elif state_key == "burst_state":
                        running["burst_completed"] = 0
                    _tap.update(running, force=True)
            elif operation in _PHOTO_CAPTURE_STOPS:
                _photo_capture_camera = ""
                if _tap is not None and state_key:
                    idle = {state_key: "idle"}
                    if state_key == "record_state":
                        idle["record_seconds"] = 0
                    elif state_key == "timelapse_state":
                        idle["timelapse_elapsed_s"] = 0
                    elif state_key == "burst_state":
                        idle["burst_completed"] = 0
                    _tap.update(idle, force=True)
        return ok
    if _device.get("model") in ("Dwarf 3", "Dwarf Mini"):
        if operation in ("calibrate", "stop_calibrate", "polar", "stop_polar", "goto", "goto_solar"):
            from dwarf_python_api.proto import astro_pb2

            if operation == "goto":
                message = astro_pb2.ReqGotoDSO()
                message.ra = float(args[0])
                message.dec = float(args[1])
                message.target_name = str(args[2] if len(args) > 2 else "")
                # Match astro_dwarf_session / perform_goto: goto_only=False so
                # the firmware starts sidereal tracking after the slew/solve.
                message.goto_only = bool(args[3]) if len(args) > 3 else False
                if len(args) > 4 and args[4] is not None:
                    message.rotation = int(args[4])
                return send_without_response(message, 11002, 3)
            if operation == "goto_solar":
                message = astro_pb2.ReqGotoSolarSystem()
                message.index = int(args[0])
                message.lon = float(_device.get("longitude", 0))
                message.lat = float(_device.get("latitude", 0))
                message.target_name = str(args[1] if len(args) > 1 else "")
                if len(args) > 2:
                    message.force_start = bool(args[2])
                return send_without_response(message, 11003, 3)
            astro_messages = {
                "calibrate": ("ReqStartCalibration", 11000),
                "stop_calibrate": ("ReqStopCalibration", 11001),
                "polar": ("ReqStartEqSolving", 11018),
                "stop_polar": ("ReqStopEqSolving", 11019),
            }
            message_name, command = astro_messages[operation]
            message = getattr(astro_pb2, message_name)()
            if operation == "polar":
                message.lon = float(_device.get("longitude", 0))
                message.lat = float(_device.get("latitude", 0))
            return send_without_response(message, command, 3)
        if operation in ("autofocus", "stop_autofocus"):
            from dwarf_python_api.proto import focus_pb2

            if operation == "autofocus":
                _mark_autofocus_jpeg_preview()
                message = focus_pb2.ReqAstroAutoFocus()
                message.mode = int(args[0]) if args else 0
                return send_without_response(message, 15004, 8)
            _clear_photo_autofocus("Photo autofocus stopped")
            return send_without_response(focus_pb2.ReqStopAstroAutoFocus(), 15005, 8)
    if operation in {"set_timelapse_duration", "set_timelapse_interval"}:
        return _apply_timelapse_param(operation, args)
    if operation in {
        "panorama_frame_start",
        "panorama_frame_update",
        "panorama_frame_reset",
        "panorama_frame_stop",
        "panorama_shoot",
        "panorama_stop",
    }:
        return _panorama_command(operation, args)
    function_name = FUNCTIONS.get(operation)
    function = getattr(_api, function_name, None) if function_name else None
    if function is None:
        raise NotImplementedError(f"Installed SDK does not provide '{operation}'")
    return _invoke_sdk(operation, function, *args)


def _panorama_param_ids() -> tuple[int, int]:
    """Rows then columns. The installed SDK names win when it has them."""
    rows = _PARAM_PANORAMA_ROWS
    cols = _PARAM_PANORAMA_COLS
    try:
        from dwarf_python_api.lib import dwarf_utils

        rows = int(getattr(dwarf_utils, "PARAM_ID_PANORAMA_ROWS", rows))
        cols = int(getattr(dwarf_utils, "PARAM_ID_PANORAMA_COLS", cols))
    except Exception:
        pass
    return rows, cols


def _remember_panorama_return(mode: int | None) -> None:
    """Keep the Photo or DSO mode that was selected before panorama."""
    global _panorama_return_mode
    if mode == _PHOTO_SHOOTING_MODE:
        _panorama_return_mode = (_PHOTO_SHOOTING_MODE, _PHOTO_STILL_TECH)
    elif mode == _ASTRO_SHOOTING_MODE:
        _panorama_return_mode = (_ASTRO_SHOOTING_MODE, _ASTRO_SHOOTING_TECH)


def _leave_panorama_mode() -> bool:
    """Return to the Photo or DSO mode saved when panorama started."""
    global _panorama_return_mode, _panorama_seen_active, _panorama_shot_seen
    mode_tech = _panorama_return_mode
    if mode_tech is None:
        _panorama_seen_active = False
        _panorama_shot_seen = False
        return True
    snap = _tap.snapshot() if _tap is not None else {}
    if _shooting_int(snap.get("shooting_mode")) != _PANORAMA_SHOOTING_MODE:
        _panorama_return_mode = None
        _panorama_seen_active = False
        _panorama_shot_seen = False
        return True
    mode, tech = mode_tech
    from dwarf_python_api.proto import task_center_pb2

    mode_message = task_center_pb2.ReqSwitchShootingMode()
    mode_message.mode = int(mode)
    if send_without_response(mode_message, _CMD_SWITCH_SHOOTING_MODE, _MODULE_DEVICE_CONFIG) is False:
        log("Could not leave panorama mode", "warning")
        return False
    _forget_pending_command(_CMD_SWITCH_SHOOTING_MODE)
    tech_message = task_center_pb2.ReqSwitchShootingTech()
    tech_message.tech = int(tech)
    if send_without_response(tech_message, _CMD_SWITCH_SHOOTING_TECH, _MODULE_DEVICE_CONFIG) is False:
        log("Could not restore the shooting technique", "warning")
        return False
    _forget_pending_command(_CMD_SWITCH_SHOOTING_TECH)
    _panorama_return_mode = None
    _panorama_seen_active = False
    _panorama_shot_seen = False
    _remember_shooting(int(mode), int(tech))
    log("PHOTO mode" if mode == _PHOTO_SHOOTING_MODE else "DSO mode")
    return True


def _note_reconnect_pose() -> None:
    """Remember a power cycle. Unhomed steppers mean the head was restarted.

    A job that is already running is this same power cycle, so the position
    read is skipped. NEED_RESET is the reboot signal; a timeout is not.
    """
    global _motors_unhomed
    if _tap is None:
        return
    snap = _tap.snapshot()
    if telemetry_operation_live(snap):
        _motors_unhomed = False
        _tap.update({"motors_unhomed": False}, force=True)
        return
    # Pitch is homed on every model. Mini yaw has no home sensor, so an
    # azimuth read must not mark a live head as restarted.
    _motor_position(2)
    _tap.update({"motors_unhomed": bool(_motors_unhomed)}, force=True)


def _adopt_device_activity() -> None:
    """Rejoin panorama framing or a shoot the telescope is still in.

    The framing state notify is not part of the device snapshot. Mode 7 with
    homed steppers is that session. The rectangle is push-only, so the last
    corners saved with the scan are what the canvas draws. A restarted head
    drops that cache so yesterday's frame is not shown as live.
    """
    global _panorama_return_mode, _panorama_seen_active, _panorama_shot_seen
    if _tap is None:
        return
    snap = _tap.snapshot()
    if str(snap.get("panorama_state") or "") == "running":
        _panorama_shot_seen = True
        _panorama_seen_active = True
        if _panorama_return_mode is None:
            _panorama_return_mode = (_PHOTO_SHOOTING_MODE, _PHOTO_STILL_TECH)
        _tap.load_cached_panorama_scan()
        log("Panorama shoot is still running")
        return
    if reconnect_infers_panorama_framing(snap):
        _panorama_seen_active = True
        if _panorama_return_mode is None:
            _panorama_return_mode = (_PHOTO_SHOOTING_MODE, _PHOTO_STILL_TECH)
        if str(snap.get("panorama_framing_state") or "") != "running":
            _tap.update({"panorama_framing_state": "running"}, force=True)
        _tap.load_cached_panorama_scan()
        log("Panorama framing is still running")
        return
    if not snap.get("motors_unhomed"):
        return
    cache = _tap._panorama_cache_path()
    leftover = cache is not None and cache.is_file()
    if not leftover and _shooting_int(snap.get("shooting_mode")) != _PANORAMA_SHOOTING_MODE:
        return
    _tap.clear_panorama_scan_cache()
    _tap.update(
        {
            "panorama_scan_path": "",
            "panorama_scan_rev": 0,
            "panorama_framing_state": "idle",
            "panorama_has_rect": False,
        },
        force=True,
    )
    log("The telescope restarted, so the previous panorama was cleared")


def _maybe_restore_after_panorama(snapshot: dict[str, Any]) -> None:
    """Return to Photo when a shoot ends. Framing alone restores the prior mode."""
    global _panorama_seen_active, _panorama_shot_seen, _panorama_return_mode
    framing = str(snapshot.get("panorama_framing_state") or "")
    state = str(snapshot.get("panorama_state") or "")
    if state == "running":
        _panorama_shot_seen = True
        _panorama_seen_active = True
        return
    if _panorama_shot_seen:
        if _queued_internal("leave_panorama_mode"):
            return
        # The shoot is finished. Framing can still read as running, and the
        # mode to restore may be DSO. Photo is the mode the operator expects.
        _panorama_return_mode = (_PHOTO_SHOOTING_MODE, _PHOTO_STILL_TECH)
        if _tap is not None:
            _tap.update({"panorama_framing_state": "idle"}, force=True)
        _put_command({"command": "leave_panorama_mode", "internal": True})
        return
    if _panorama_return_mode is None:
        return
    if framing == "running":
        _panorama_seen_active = True
        return
    if not _panorama_seen_active:
        return
    if _queued_internal("leave_panorama_mode"):
        return
    _put_command({"command": "leave_panorama_mode", "internal": True})


def _ensure_panorama_mode() -> bool:
    """Switch to panorama mode 7 and technique 6. No camera re-entry.

    The official app does this before the grid write. A 16703 write while
    Photo or DSO is still selected leaves the previous grid in place.
    """
    snap = _tap.snapshot() if _tap is not None else {}
    mode = _shooting_int(snap.get("shooting_mode"))
    _remember_panorama_return(mode)
    tech = _shooting_int(snap.get("shooting_tech"))
    if mode == _PANORAMA_SHOOTING_MODE and tech == _PANORAMA_SHOOTING_TECH:
        return True
    from dwarf_python_api.proto import task_center_pb2

    mode_message = task_center_pb2.ReqSwitchShootingMode()
    mode_message.mode = _PANORAMA_SHOOTING_MODE
    if send_without_response(mode_message, _CMD_SWITCH_SHOOTING_MODE, _MODULE_DEVICE_CONFIG) is False:
        log("Panorama shooting mode was not sent", "warning")
        return False
    _forget_pending_command(_CMD_SWITCH_SHOOTING_MODE)
    tech_message = task_center_pb2.ReqSwitchShootingTech()
    tech_message.tech = _PANORAMA_SHOOTING_TECH
    if send_without_response(tech_message, _CMD_SWITCH_SHOOTING_TECH, _MODULE_DEVICE_CONFIG) is False:
        log("Panorama shooting technique was not sent", "warning")
        return False
    _forget_pending_command(_CMD_SWITCH_SHOOTING_TECH)
    _remember_shooting(_PANORAMA_SHOOTING_MODE, _PANORAMA_SHOOTING_TECH)
    log("Panorama mode")
    return True


def _panorama_grid_size(args: tuple[Any, ...]) -> tuple[int, int] | None:
    """Columns × rows for this frame. HUD counts win; otherwise count tele cells."""
    columns = _param_int(args[4]) if len(args) > 4 else None
    rows = _param_int(args[5]) if len(args) > 5 else None
    if columns is not None and rows is not None and columns >= 1 and rows >= 1:
        return columns, rows
    if len(args) < 4:
        return None
    snap = _tap.snapshot() if _tap is not None else {}

    def coord(key: str, default: float) -> float:
        try:
            value = snap.get(key)
            if value is None or value == "":
                return default
            return float(value)
        except (TypeError, ValueError):
            return default

    tele_h, tele_v = camera_fov(str((_device or {}).get("model") or ""), "tele")
    return panorama_frame_counts(
        args[0],
        args[1],
        args[2],
        args[3],
        limit_left=coord("panorama_limit_left", 0.0),
        limit_top=coord("panorama_limit_top", 0.0),
        limit_right=coord("panorama_limit_right", 1.0),
        limit_bottom=coord("panorama_limit_bottom", 1.0),
        tele_fov_h=tele_h,
        tele_fov_v=tele_v,
    )


def _set_panorama_grid(columns: int, rows: int) -> bool:
    """Store the panorama grid the way the official app does, after mode 7."""
    from dwarf_python_api.proto import param_pb2

    row_id, col_id = _panorama_param_ids()
    for value, param_id, label in (
        (int(rows), row_id, "rows"),
        (int(columns), col_id, "columns"),
    ):
        if value < 1:
            log(f"Panorama {label} must be at least 1", "warning")
            return False
        message = param_pb2.ReqSetGeneralIntParam()
        message.param_id = param_id
        message.value = value
        if send_without_response(message, 16703, 15) is False:
            log(f"Panorama {label} {value} was not sent", "warning")
            return False
        _forget_pending_command(16703)
    log(f"Panorama grid {int(columns)}×{int(rows)}")
    return True


def _send_panorama_rect(args: tuple[Any, ...]) -> bool:
    """Send ReqUpdatePanoramaFramingRect. Does not start a capture."""
    from dwarf_python_api.proto import panorama_pb2

    from .device_telemetry import CMD_PANORAMA_UPDATE_FRAMING_RECT

    if len(args) < 4:
        raise RuntimeError("Panorama framing needs four normalized corners")
    message = panorama_pb2.ReqUpdatePanoramaFramingRect()
    message.norm_x_tl = float(args[0])
    message.norm_y_tl = float(args[1])
    message.norm_x_br = float(args[2])
    message.norm_y_br = float(args[3])
    log(
        "Panorama frame "
        f"{message.norm_x_tl:.3f},{message.norm_y_tl:.3f} "
        f"{message.norm_x_br:.3f},{message.norm_y_br:.3f}"
    )
    sent = send_without_response(message, CMD_PANORAMA_UPDATE_FRAMING_RECT, 10)
    _forget_pending_command(CMD_PANORAMA_UPDATE_FRAMING_RECT)
    return sent


def _apply_panorama_frame(args: tuple[Any, ...], *, required: bool) -> bool:
    """Send the rectangle, then the stored row and column counts."""
    updated = _send_panorama_rect(args)
    grid = _panorama_grid_size(args)
    if grid is None:
        if required:
            log("Panorama grid size is missing", "warning")
        return updated if not required else False
    stored = _set_panorama_grid(*grid)
    if required:
        return updated and stored
    return updated and stored


def _panorama_command(operation: str, args: tuple[Any, ...]) -> bool:
    """Panorama framing and grid capture.

    Command ids come from the SDK protocol enum. Reset framing is still a
    local id: protocol.proto does not declare 15511. The grid size is a
    camera parameter written only after panorama mode is selected.
    """
    from dwarf_python_api.proto import panorama_pb2

    from .device_telemetry import (
        CMD_PANORAMA_RESET_FRAMING,
        CMD_PANORAMA_START_FRAMING,
        CMD_PANORAMA_STOP,
        CMD_PANORAMA_STOP_FRAMING,
        CMD_PANORAMA_STOP_FRAMING_AND_START_GRID,
    )

    module_id = 10
    if operation in {
        "panorama_frame_start",
        "panorama_frame_update",
        "panorama_frame_reset",
        "panorama_shoot",
    }:
        if not _ensure_panorama_mode():
            return False
    if operation == "panorama_frame_update" or (
        operation == "panorama_shoot" and len(args) >= 4
    ):
        applied = _apply_panorama_frame(args, required=operation == "panorama_shoot")
        if operation != "panorama_shoot":
            return applied
        if not applied:
            return False
    global _panorama_seen_active, _panorama_shot_seen
    messages = {
        "panorama_frame_start": (panorama_pb2.ReqStartPanoramaFraming, CMD_PANORAMA_START_FRAMING),
        "panorama_frame_reset": (panorama_pb2.ReqResetPanoramaFraming, CMD_PANORAMA_RESET_FRAMING),
        "panorama_frame_stop": (panorama_pb2.ReqStopPanoramaFraming, CMD_PANORAMA_STOP_FRAMING),
        "panorama_shoot": (panorama_pb2.ReqStopPanoramaFramingAndStartGrid, CMD_PANORAMA_STOP_FRAMING_AND_START_GRID),
        "panorama_stop": (panorama_pb2.ReqStopPanorama, CMD_PANORAMA_STOP),
    }
    factory, command = messages[operation]
    ok = send_without_response(factory(), command, module_id)
    _forget_pending_command(command)
    if ok and operation == "panorama_shoot" and _tap is not None:
        # Mark the shoot before the framing close. Firmware often rejects
        # that close once 15513 has already started the grid.
        _tap.update(
            {
                "panorama_state": "running",
                "panorama_framing_state": "idle",
                "panorama_error": "",
                "panorama_completed": 0,
                "panorama_total": 0,
            },
            force=True,
        )
        # Grid capture sends no further framing thumbnails; keep a copy so a
        # reconnect mid-shoot has the background back instead of a blank pane.
        _tap.persist_panorama_scan()
    if ok and operation == "panorama_shoot":
        closed = send_without_response(panorama_pb2.ReqStopPanoramaFraming(), CMD_PANORAMA_STOP_FRAMING, module_id)
        _forget_pending_command(CMD_PANORAMA_STOP_FRAMING)
        if not closed:
            log("Panorama framing close was not sent", "warning")
    if ok and operation == "panorama_frame_start" and _tap is not None:
        _tap.update(
            {
                "panorama_framing_state": "running",
                "panorama_has_rect": False,
                "panorama_error": "",
                "panorama_completed": 0,
                "panorama_total": 0,
            },
            force=True,
        )
    if ok and operation in {"panorama_frame_start", "panorama_shoot"}:
        _panorama_seen_active = True
    if ok and operation == "panorama_shoot":
        _panorama_shot_seen = True
    if not ok and operation == "panorama_frame_start":
        _leave_panorama_mode()
    if ok and operation == "panorama_stop" and _tap is not None:
        _tap.update(
            {
                "panorama_state": "idle",
                "panorama_framing_state": "idle",
                "panorama_scan_path": "",
                "panorama_scan_rev": 0,
            },
            force=True,
        )
        _tap.clear_panorama_scan_cache()
    if ok and operation == "panorama_frame_stop" and _tap is not None:
        _tap.update({"panorama_framing_state": "idle"}, force=True)
    if ok and operation in {"panorama_frame_stop", "panorama_stop"}:
        _leave_panorama_mode()
    return ok


def _scalar_log_arg(value: Any) -> str | None:
    """Return a short log fragment for a primitive SDK argument, or None."""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(value)
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 48:
            return None
        return text
    return None


def _format_operation_label(operation: str, label: str, args: tuple[Any, ...]) -> str:
    """Append set-values (and tele/wide) to a worker log label; skip protobuf blobs."""
    if not args:
        return label
    scalars: list[str] = []
    camera = ""
    for arg in args:
        fragment = _scalar_log_arg(arg)
        if fragment is None:
            continue
        lowered = fragment.lower()
        if lowered in {"tele", "wide"}:
            camera = lowered
            continue
        # Firmware model ids ("2"/"3"/"5") are not the value the user set.
        if fragment in {"2", "3", "5"} and (scalars or camera or operation.startswith("set_")):
            continue
        scalars.append(fragment)
    if not scalars and not camera:
        return label
    bits = list(scalars)
    if camera:
        bits.append(f"({camera})")
    return f"{label} {' '.join(bits)}"


def _format_sdk_result(result: Any) -> str:
    """Show success as 'ok' so firmware code 0 is not mistaken for a setting."""
    if result is False:
        return "failed"
    if result is True or result == 0:
        return "ok"
    return str(result)


def _invoke_sdk(operation: str, function: Any, *args: Any, label: str | None = None) -> Any:
    """Run one blocking SDK call with the shared stop/interrupt bookkeeping."""
    explicit = label is not None
    label = label or _OPERATION_LABELS.get(operation) or operation.replace("_", " ").title()
    if not explicit:
        label = _format_operation_label(operation, label, args)
    # Periodic state refreshes are plumbing; keep them out of the main log.
    call_level = "debug" if operation in _QUIET_OPERATIONS else "sdk"
    global _in_flight
    _drain_result_queue()
    _in_flight = operation
    try:
        # Publish _in_flight before reading _stop; request_stop() does the
        # reverse, so a stop can never slip between the check and the call.
        if _session_active.is_set() and _stop.is_set():
            raise InterruptedError("Session stopped")
        log(f"{label}…", call_level)
        with contextlib.redirect_stdout(sys.stderr):
            result = function(*args)
    finally:
        _in_flight = None
    log(f"{label}: {_format_sdk_result(result)}", call_level)
    return result


def _send_request(operation: str, message: Any, command: int, module_id: int, label: str) -> Any:
    """Send a protobuf request through the SDK socket and return the raw reply code.

    Unlike the ``perform_*`` wrappers (which collapse every failure to ``False``),
    ``connect_socket`` hands back the device's error code, e.g. -11503 when no
    matching dark frames exist.
    """
    if _api is None:
        raise RuntimeError("Telescope worker is not configured")
    return _invoke_sdk(operation, _api.connect_socket, message, command, 0, module_id, label=label)


def serializable_state(value: Any) -> Any:
    """Convert SDK/protobuf state into JSON-safe values without inventing fields."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): serializable_state(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [serializable_state(item) for item in value]
    try:
        from google.protobuf.json_format import MessageToDict
        from google.protobuf.message import Message

        if isinstance(value, Message):
            return MessageToDict(value, preserving_proto_field_name=True)
    except ImportError:
        pass
    if hasattr(value, "__dict__"):
        data = {
            str(key): serializable_state(item)
            for key, item in vars(value).items()
            if not str(key).startswith("_")
        }
        if data:
            return data
    return {"value": str(value)}


_BLE_NAME_PREFIXES = {
    "Dwarf II": ("DWARF2", "DWARFII"),
    "Dwarf 3": ("DWARF3",),
    "Dwarf Mini": ("DWARF_MINI", "DWARFMINI"),
}


def _patch_bleak_for_dwarf_sdk() -> None:
    """dwarf_ble_connect still uses Bleak 0.x methods removed in Bleak 3."""
    import functools

    from bleak import BleakClient

    if not hasattr(BleakClient, "set_disconnected_callback"):
        def set_disconnected_callback(self, callback=None, **_kwargs):
            backend = getattr(self, "_backend", None)
            if backend is None:
                return
            backend._disconnected_callback = (
                None if callback is None else functools.partial(callback, self)
            )

        BleakClient.set_disconnected_callback = set_disconnected_callback

    if not hasattr(BleakClient, "get_services"):
        async def get_services(self, **_kwargs):
            return self.services

        BleakClient.get_services = get_services


def _run_async(factory):
    result: dict[str, Any] = {}

    def target() -> None:
        try:
            from bleak.backends.winrt.util import allow_sta

            allow_sta()
        except Exception:
            pass
        try:
            _patch_bleak_for_dwarf_sdk()
        except Exception:
            pass
        try:
            result["value"] = asyncio.run(factory())
        except RuntimeError as exc:
            if "Event loop is closed" not in str(exc):
                result["error"] = exc
                return
            loop = asyncio.new_event_loop()
            try:
                asyncio.set_event_loop(loop)
                result["value"] = loop.run_until_complete(factory())
            except Exception as retry_exc:
                result["error"] = retry_exc
            finally:
                loop.close()
        except Exception as exc:
            result["error"] = exc

    thread = threading.Thread(target=target, name="dwarf-ble", daemon=True)
    thread.start()
    deadline = time.monotonic() + 90
    while thread.is_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Bluetooth operation timed out")
        thread.join(timeout=min(0.2, remaining))
        if _stop.is_set() or _connect_cancel.is_set() or _discover_cancel.is_set():
            raise InterruptedError("Connection cancelled")
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _write_config_ip(ip: str, dwarf_id: Any = None) -> None:
    path = Path("config.py")
    lines = path.read_text(encoding="utf-8").splitlines()
    updated = []
    for line in lines:
        if line.startswith("DWARF_IP "):
            updated.append(f'DWARF_IP = "{ip}"')
        elif dwarf_id is not None and line.startswith("DWARF_ID "):
            updated.append(f'DWARF_ID = "{dwarf_id}"')
        else:
            updated.append(line)
    path.write_text("\n".join(updated) + "\n", encoding="utf-8")
    _device["ip_address"] = ip


def _ble_name_key(name: str) -> str:
    return (name or "").replace(" ", "").replace("-", "_").upper()


def _ble_devices_for_model(devices: list[Any], model: str) -> list[Any]:
    prefixes = _BLE_NAME_PREFIXES.get(model, ())
    matches = [
        device
        for device in devices
        if any(_ble_name_key(device.name).startswith(prefix) for prefix in prefixes)
    ]
    return matches or list(devices)


def _pick_ble_device(devices: list[Any], model: str) -> Any:
    chosen_list = _ble_devices_for_model(devices, model)
    chosen = chosen_list[0]
    if len(chosen_list) > 1:
        log(f"Several Dwarf Bluetooth devices found; using {chosen.name}")
    return chosen


def _is_dwarf_hotspot(ssid: str) -> bool:
    name = (ssid or "").replace(" ", "").replace("-", "_").upper()
    return name.startswith(("DWARF3", "DWARF_MINI", "DWARFMINI", "DWARF2", "DWARFII", "DWARF_"))


def _station_credentials(ssid: str, password: str) -> tuple[str, str]:
    if not ssid or not password or _is_dwarf_hotspot(ssid):
        return "", ""
    return ssid, password


def sta_wifi_already_joined(config: dict[str, Any], ssid: str, password: str) -> bool:
    """The telescope is already on this station network with a usable address.

    dwarf_python_api 3.1.8 leaves that Wi-Fi in place. A hotspot address
    still needs the station join.
    """
    if not ssid or not password or config.get("code") != 0:
        return False
    current_ssid = str(config.get("ssid") or "")
    ip = str(config.get("ip") or "").strip()
    if not ip or ip == "192.168.88.1" or _is_dwarf_hotspot(current_ssid):
        return False
    return current_ssid == ssid and str(config.get("psd") or "") == password


def _run_netsh(*args: str) -> str:
    completed = subprocess.run(
        ["netsh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_NO_WINDOW,
    )
    return f"{completed.stdout or ''}{completed.stderr or ''}"


def _visible_wifi_ssids() -> list[str]:
    names: list[str] = []
    for line in _run_netsh("wlan", "show", "networks").splitlines():
        stripped = line.strip()
        if stripped.startswith("SSID") and ":" in stripped:
            name = stripped.split(":", 1)[1].strip()
            if name:
                names.append(name)
    return names


def _hotspot_password() -> str:
    return str(_device.get("wifi_password") or _device.get("ble_password") or "DWARF_12345678")


_AP_IP = "192.168.88.1"


def _allows_ble_fallback(ip: str) -> bool:
    """BLE rediscovery is for an empty IP or the default telescope hotspot."""
    return not str(ip or "").strip() or str(ip).strip() == _AP_IP


def _claimed_ip_set() -> set[str]:
    raw = _device.get("_claimed_ips") or []
    return {str(ip).strip() for ip in raw if str(ip).strip()}


def _claimed_ip_conflict(ip: str) -> str:
    address = str(ip or "").strip()
    if address and address in _claimed_ip_set():
        return (
            f"Bluetooth found a telescope at {address}, "
            "but that address is already saved on another device."
        )
    return ""


def _host_reachable(host: str, port: int = 8092, timeout: float = 1.5) -> bool:
    try:
        socket.create_connection((host, port), timeout).close()
        return True
    except OSError:
        return False


# Control websocket. The stream preview uses 8092; connect does not.
_CONTROL_PORT = 9900
# Lab DWARF at 192.168.1.42 on 25 Oct 2026: port 9900 accepted again 48.3 s
# after reboot was confirmed. A few extra seconds cover a head that wakes
# at the end of that sample. Three probes land on this window, and the
# last one is the give-up.
_CONNECT_STARTUP_S = 52.0
_CONNECT_STARTUP_TRIES = 3


def _choose_hotspot_ssid(preferred: str) -> str:
    visible = _visible_wifi_ssids()
    candidates: list[str] = []
    for name in (preferred, str(_device.get("_ble_ssid") or ""), str(_device.get("wifi_ssid") or "")):
        if name and name not in candidates:
            candidates.append(name)
    for name in visible:
        if _is_dwarf_hotspot(name) and name not in candidates:
            candidates.append(name)
    for name in candidates:
        if name in visible:
            return name
    raise RuntimeError(
        "No Dwarf hotspot is visible on this computer's Wi-Fi. "
        "Power the telescope on and keep it close."
    )


def _join_dwarf_hotspot(preferred_ssid: str, control_ip: str) -> None:
    if _host_reachable(control_ip):
        return
    if sys.platform != "win32":
        raise RuntimeError("Automatic hotspot join is only available on Windows.")
    ssid = _choose_hotspot_ssid(preferred_ssid)
    password = _hotspot_password()
    log(f"Joining telescope hotspot {ssid}…")
    profile = f"""<?xml version="1.0"?>
<WLANProfile xmlns="http://www.microsoft.com/networking/WLAN/profile/v1">
    <name>{html.escape(ssid)}</name>
    <SSIDConfig>
        <SSID>
            <name>{html.escape(ssid)}</name>
        </SSID>
    </SSIDConfig>
    <connectionType>ESS</connectionType>
    <connectionMode>manual</connectionMode>
    <MSM>
        <security>
            <authEncryption>
                <authentication>WPA2PSK</authentication>
                <encryption>AES</encryption>
                <useOneX>false</useOneX>
            </authEncryption>
            <sharedKey>
                <keyType>passPhrase</keyType>
                <protected>false</protected>
                <keyMaterial>{html.escape(password)}</keyMaterial>
            </sharedKey>
        </security>
    </MSM>
</WLANProfile>
"""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "dwarf-hotspot.xml"
        path.write_text(profile, encoding="utf-8")
        added = _run_netsh("wlan", "add", "profile", f"filename={path}", "user=current")
        if "error" in added.lower() and "added" not in added.lower() and "updated" not in added.lower():
            raise RuntimeError(f"Could not save the hotspot profile: {added.strip() or 'netsh failed'}")
        connected = _run_netsh("wlan", "connect", f"name={ssid}", f"ssid={ssid}")
        if "error" in connected.lower() and "success" not in connected.lower():
            raise RuntimeError(f"Could not join {ssid}: {connected.strip() or 'netsh failed'}")
    for _ in range(20):
        _check_connect_cancelled()
        if _host_reachable(control_ip):
            log(f"Reached the telescope at {control_ip}")
            return
        if _stop.wait(1):
            _check_connect_cancelled()
    raise RuntimeError(
        f"This computer joined {ssid}, but {control_ip} is still unreachable."
    )


def _ensure_hotspot_link(ip: str) -> None:
    if ip != "192.168.88.1" and not _is_dwarf_hotspot(str(_device.get("_ble_ssid") or "")):
        return
    _join_dwarf_hotspot(str(_device.get("_ble_ssid") or ""), ip or "192.168.88.1")


_LE_BEARER_INTERFACE = "org.bluez.Bearer.LE1"


def _bluez_device_path(dwarf: Any) -> str:
    details = getattr(dwarf, "details", None)
    if isinstance(details, dict):
        return str(details.get("path") or "")
    return ""


def _le_bearer_missing(error_name: str) -> bool:
    return error_name.endswith(("UnknownMethod", "UnknownInterface", "NotSupported"))


async def _connect_bluez_le(device_path: str) -> str:
    """Open the LE bearer. Empty means the link is up.

    BlueZ 5.87 Device1.Connect() picks a classic profile when the telescope
    advertises simultaneous BR/EDR. That returns ProfileUnavailable and never
    opens GATT. Bearer.LE1.Connect() is the experimental LE link.
    """
    if sys.platform != "linux" or not device_path:
        return ""
    try:
        from dbus_fast.aio import MessageBus
        from dbus_fast.constants import BusType, MessageType
        from dbus_fast.message import Message
    except Exception:
        return "org.freedesktop.DBus.Error.UnknownMethod"
    try:
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    except Exception as exc:
        return str(exc)
    try:
        reply = await bus.call(
            Message(
                destination="org.bluez",
                path=device_path,
                interface=_LE_BEARER_INTERFACE,
                member="Connect",
            )
        )
    except Exception as exc:
        return str(exc)
    finally:
        try:
            bus.disconnect()
        except Exception:
            pass
    if reply is None or getattr(reply, "message_type", None) != MessageType.ERROR:
        return ""
    return str(getattr(reply, "error_name", "") or "org.bluez.Error.Failed")


def _classic_profile_error(exc: BaseException) -> bool:
    text = str(exc)
    return "ProfileUnavailable" in text or "No more profiles to connect to" in text


def _experimental_le_message() -> str:
    return (
        "Linux Bluetooth has no BLE connect method for this telescope. "
        "Set Experimental = true in /etc/bluetooth/main.conf, restart bluetooth, "
        "and try Discover again."
    )


async def _open_dwarf_ble(dwarf: Any):
    """Connect GATT, using the Linux LE bearer when BlueZ would pick classic."""
    from bleak import BleakClient

    path = _bluez_device_path(dwarf)
    address = str(getattr(dwarf, "address", "") or "")
    target: Any = dwarf if path else (address or dwarf)
    if path:
        error = await _connect_bluez_le(path)
        if _le_bearer_missing(error):
            raise RuntimeError(_experimental_le_message())
        if error and not error.endswith("AlreadyConnected"):
            if "UnknownObject" in error:
                target = address or target
            else:
                raise RuntimeError(f"Bluetooth LE connect failed: {error}")
    client = BleakClient(target, timeout=15)
    try:
        await client.connect()
        return client
    except Exception as exc:
        resolved = str(getattr(client, "_device_path", "") or "")
        if not _classic_profile_error(exc) or not resolved or resolved == path:
            if _classic_profile_error(exc):
                raise RuntimeError(_experimental_le_message()) from exc
            raise
        error = await _connect_bluez_le(resolved)
        if _le_bearer_missing(error):
            raise RuntimeError(_experimental_le_message()) from exc
        if error and not error.endswith("AlreadyConnected"):
            raise RuntimeError(f"Bluetooth LE connect failed: {error}") from exc
        client = BleakClient(target, timeout=15)
        await client.connect()
        return client


def _set_wifi_ap_message(ble_password: str) -> bytes:
    import dwarf_python_api.proto.ble_pb2 as ble
    from dwarf_ble_connect.lib.dwarf_protocol_ble import create_packet_ble

    message = ble.ReqAp()
    message.cmd = 2
    message.wifi_type = 0
    message.auto_start = 1
    message.country_list = 0
    message.ble_psd = ble_password
    return create_packet_ble(2, message)


async def _ble_wifi_session(
    dwarf: Any,
    ble_password: str,
    sta_ssid: str,
    sta_password: str,
    preferred: str = "auto",
    on_log: Any = None,
) -> dict[str, Any]:
    from dwarf_ble_connect.lib.dwarf_lib_ble import DWARF_CHARACTERISTIC_UUID
    from dwarf_ble_connect.lib.dwarf_protocol_ble import (
        analyze_packet_ble,
        get_wifi_config_message,
        set_wifi_STA_message,
    )

    report = on_log or log
    replies: dict[int, dict[str, Any]] = {}
    wanted = {"cmd": 1}
    ready = asyncio.Event()

    def on_notify(_sender, data) -> None:
        parsed = analyze_packet_ble(data)
        if not parsed or parsed.get("cmd") != wanted["cmd"]:
            return
        replies[int(parsed["cmd"])] = parsed
        ready.set()

    async def write_and_wait(payload: bytes, cmd: int, timeout: float) -> dict[str, Any]:
        wanted["cmd"] = cmd
        ready.clear()
        await client.write_gatt_char(DWARF_CHARACTERISTIC_UUID, payload)
        await asyncio.wait_for(ready.wait(), timeout)
        return replies.get(cmd) or {}

    client = await _open_dwarf_ble(dwarf)
    try:
        await client.start_notify(DWARF_CHARACTERISTIC_UUID, on_notify)
        config = await write_and_wait(get_wifi_config_message(ble_password), 1, 8)
        code = config.get("code")
        if code not in (0, None):
            if code == -1:
                raise RuntimeError(
                    "Bluetooth password rejected. Set it under Settings (factory default is DWARF_12345678)."
                )
            raise RuntimeError(f"Bluetooth config error: {code}")

        current_ip = str(config.get("ip") or "").strip()
        current_ssid = str(config.get("ssid") or "").strip()
        wifi_mode = config.get("wifi_mode")
        mode_name = {1: "AP", 2: "STA"}.get(wifi_mode, f"mode {wifi_mode}")
        report(f"Telescope Wi-Fi is {mode_name}" + (f" ({current_ssid} at {current_ip})" if current_ip else ""))

        async def start_hotspot() -> dict[str, Any]:
            report("Starting telescope hotspot…")
            try:
                ap = await write_and_wait(_set_wifi_ap_message(ble_password), 2, 15)
            except TimeoutError:
                ap = {}
            if ap.get("code") not in (0, None):
                raise RuntimeError(f"Could not start telescope hotspot: {ap.get('code')}")
            return {
                "ip_address": "192.168.88.1",
                "ssid": str(ap.get("ssid") or current_ssid),
                "wifi_mode": 1,
            }

        if preferred == "read":
            return {"ip_address": current_ip, "ssid": current_ssid, "wifi_mode": wifi_mode}

        if preferred == "ap":
            if wifi_mode == 1:
                return {"ip_address": current_ip or "192.168.88.1", "ssid": current_ssid, "wifi_mode": 1}
            return await start_hotspot()

        if preferred == "sta":
            if not sta_ssid:
                raise RuntimeError(
                    "Station mode needs the router's Wi-Fi name and password. "
                    "Do not enter the Dwarf hotspot name."
                )
            if sta_wifi_already_joined(config, sta_ssid, sta_password):
                report(f"Telescope is already on {sta_ssid} at {current_ip}")
                return {
                    "ip_address": current_ip,
                    "ssid": current_ssid or sta_ssid,
                    "wifi_mode": 2,
                }
            report(f"Asking the telescope to join {sta_ssid}…")
            try:
                sta = await write_and_wait(
                    set_wifi_STA_message(1, ble_password, sta_ssid, sta_password),
                    3,
                    20,
                )
            except TimeoutError:
                sta = {}
            if sta.get("code") == 0 and sta.get("ip"):
                return {"ip_address": str(sta["ip"]), "ssid": str(sta.get("ssid") or sta_ssid), "wifi_mode": 2}
            raise RuntimeError(str(sta.get("error") or f"The telescope could not join {sta_ssid}"))

        if current_ip:
            return {"ip_address": current_ip, "ssid": current_ssid, "wifi_mode": wifi_mode}
        return await start_hotspot()
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def ble_wifi_mode(wifi_mode: Any, ip: str = "", ssid: str = "") -> str:
    if wifi_mode in (1, "1", "ap", "AP"):
        return "ap"
    if wifi_mode in (2, "2", "sta", "STA"):
        return "sta"
    ip_text = str(ip or "").strip()
    if ip_text == "192.168.88.1" or _is_dwarf_hotspot(str(ssid or "")):
        return "ap"
    if ip_text:
        return "sta"
    return "auto"


def nearby_dwarf_record(
    name: str,
    address: str = "",
    state: dict[str, Any] | None = None,
    error: str = "",
) -> dict[str, Any]:
    state = state or {}
    ip = str(state.get("ip_address") or "").strip()
    ssid = str(state.get("ssid") or "").strip()
    mode = ble_wifi_mode(state.get("wifi_mode"), ip, ssid)
    router = "" if mode == "ap" or _is_dwarf_hotspot(ssid) else ssid
    return {
        "name": str(name or "").strip(),
        "address": str(address or "").strip(),
        "model": device_name_model(name),
        "ip_address": ip,
        "wifi_mode": mode,
        "wifi_ssid": router,
        "error": str(error or "").strip(),
    }


def cancel_nearby_discovery() -> None:
    _discover_cancel.set()


def discover_nearby_dwarfs(
    ble_password: str = "DWARF_12345678",
    model: str = "",
    on_log: Any = None,
) -> list[dict[str, Any]]:
    try:
        from dwarf_ble_connect.lib.dwarf_lib_ble import discover_dwarf_devices
    except ImportError as exc:
        raise RuntimeError("Bluetooth support is not available in this install") from exc

    report = on_log or log
    password = str(ble_password or "DWARF_12345678")
    _discover_cancel.clear()
    report("Scanning Bluetooth for nearby telescopes…")
    with contextlib.redirect_stdout(sys.stderr):
        found = _run_async(discover_dwarf_devices)
    if _discover_cancel.is_set():
        raise InterruptedError("Connection cancelled")
    devices = (found or {}).get("dwarf_devices") or []
    if found and found.get("error"):
        raise RuntimeError(f"Bluetooth scan failed: {found['error']}")
    if not devices:
        raise RuntimeError("No Dwarf found over Bluetooth. Power it on and keep it near this computer.")

    names = ", ".join(device.name or device.address for device in devices)
    report(f"Bluetooth found: {names}")
    chosen = _ble_devices_for_model(devices, str(model or ""))
    items: list[dict[str, Any]] = []
    for dwarf in chosen:
        if _discover_cancel.is_set():
            raise InterruptedError("Connection cancelled")
        label = dwarf.name or dwarf.address
        report(f"Reading Wi-Fi from {label}…")
        try:
            with contextlib.redirect_stdout(sys.stderr):
                state = _run_async(
                    lambda item=dwarf: _ble_wifi_session(item, password, "", "", "read", on_log=report)
                )
            items.append(nearby_dwarf_record(dwarf.name, dwarf.address, state))
        except InterruptedError:
            raise
        except Exception as exc:
            report(str(exc), "warning")
            items.append(nearby_dwarf_record(dwarf.name, dwarf.address, error=str(exc)))
    return items


def _mark_disconnected() -> None:
    global _motors_unhomed, _photo_capture_camera
    _connected.clear()
    # A reconnect may follow a calibration/home; probe the encoders again.
    _motors_unhomed = False
    _photo_capture_camera = ""
    if _tap is not None:
        _tap.reset()


def _control_client_open() -> bool:
    """True once the SDK websocket has finished opening."""
    client, loop = _sdk_socket()
    if client is None or loop is None:
        return False
    return bool(getattr(client, "start_client", False))


def _websocket_is_open(websocket: Any) -> bool:
    """True when the SDK client still has an open control socket."""
    if not websocket:
        return False
    try:
        import websockets

        open_state = getattr(websockets.protocol, "OPEN", None)
        if open_state is None:
            open_state = websockets.protocol.State.OPEN
        return websocket.state == open_state
    except Exception:
        return bool(getattr(websocket, "open", False))


def _control_socket_live() -> bool:
    """True when the telescope can still deliver capture progress.

    ``start_client`` stays true for a moment after the ping loop has already
    closed the socket. A capture wait that only checks the last notification
    then sits on that frame count.
    """
    client, loop = _sdk_socket()
    if client is None or loop is None:
        return False
    if not getattr(client, "start_client", False):
        return False
    stop_task = getattr(client, "stop_task", None)
    if stop_task is not None and stop_task.is_set():
        return False
    return _websocket_is_open(getattr(client, "websocket", None))


def _safe_disconnect() -> None:
    _mark_disconnected()
    # No client was opened, so there is nothing for the SDK to close.
    if not _control_client_open():
        return
    try:
        sdk_call("disconnect")
    except Exception:
        pass


def _check_connect_cancelled() -> None:
    if not (_stop.is_set() or _connect_cancel.is_set()):
        return
    _mark_disconnected()
    raise InterruptedError("Connection cancelled")


def _cancel_queued_connects() -> bool:
    dropped: list[dict[str, Any]] = []
    with _commands.mutex:
        retained = [item for item in _commands.queue if item[2].get("command") != "connect"]
        dropped = [item[2] for item in _commands.queue if item[2].get("command") == "connect"]
        if not dropped:
            return False
        _commands.queue.clear()
        _commands.queue.extend(retained)
        heapq.heapify(_commands.queue)
    _connecting.clear()
    for queued in dropped:
        emit({
            "event": "response",
            "id": queued.get("id"),
            "ok": False,
            "error": "Connection cancelled",
        })
    return True


def _raise_if_device_occupied() -> None:
    if not device_occupied():
        return
    _safe_disconnect()
    raise RuntimeError(DEVICE_OCCUPIED_MESSAGE)


def _claim_host() -> bool:
    """Ask firmware for master lock.

    False means the control socket never opened, so the handshake must stop.
    A live DWARF 3 often ACKs the lock with no payload; that still continues.
    """
    try:
        result = sdk_call("host_master")
    except NotImplementedError as exc:
        log(str(exc), "warning")
        return True
    except Exception as exc:
        log(f"MASTER LOCK skipped: {exc}", "warning")
        return _control_client_open()
    if result is False:
        if device_occupied():
            return True
        if not _control_client_open():
            return False
        log("MASTER LOCK: no response (expected on V3). Continuing.", "warning")
    return True


def _handshake() -> dict[str, Any] | None:
    _check_connect_cancelled()
    if _tap is not None:
        # Reboot/power-down POWER_OFF arrives after the disconnect reset.
        # Start this link clean so a later connect does not replay it.
        _tap.reset()
    if not _claim_host():
        return None
    _raise_if_device_occupied()
    _check_connect_cancelled()
    if sdk_call("time") is False:
        _check_connect_cancelled()
        _raise_if_device_occupied()
        return None
    for operation in ("timezone", "location", "device_state"):
        _check_connect_cancelled()
        try:
            sdk_call(operation)
        except NotImplementedError as exc:
            log(str(exc), "warning")
        except Exception as exc:
            log(f"{operation} skipped: {exc}", "warning")
    if _tap is not None and _tap.snapshot().get("host_mode") is False:
        # A leftover websocket from this app, or the first lock arriving
        # before we were assigned host, can report follower on connect.
        log("Device reported follower mode; retrying master lock", "debug")
        if not _claim_host():
            return None
        try:
            sdk_call("device_state")
        except NotImplementedError as exc:
            log(str(exc), "warning")
        except Exception as exc:
            log(f"device_state skipped: {exc}", "warning")
    _check_connect_cancelled()
    _note_reconnect_pose()
    _adopt_device_activity()
    _connected.set()
    # Sessions connect on their own; tell the UI so STOP/DISCONNECT stay usable.
    emit({"event": "connected", "ip_address": str(_device.get("ip_address") or "")})
    if _tap is None:
        return {}
    status = _client_status()
    if status is not None:
        _tap.poll_client_status(status)
    _tap.publish_host_mode()
    _tap.flush()
    snapshot = link_telemetry(_tap.snapshot())
    _tap.accept_power_off()
    return snapshot


def provision_bluetooth() -> str:
    try:
        from dwarf_ble_connect.lib.dwarf_lib_ble import discover_dwarf_devices
    except ImportError as exc:
        raise RuntimeError("Bluetooth support is not available in this install") from exc

    ssid = str(_device.get("wifi_ssid") or "")
    password = str(_device.get("wifi_password") or "")
    ble_password = str(_device.get("ble_password") or "DWARF_12345678")
    preferred = str(_device.get("wifi_mode") or "auto").lower()
    if preferred == "sta":
        sta_ssid, sta_password = _station_credentials(ssid, password)
        if not sta_ssid:
            raise RuntimeError(
                "Station mode needs the router's Wi-Fi name and password. "
                "Do not enter the Dwarf hotspot name."
            )
        log(f"Scanning Bluetooth to put the telescope on {sta_ssid}…")
    else:
        sta_ssid, sta_password = "", ""
        if preferred == "ap":
            log("Scanning Bluetooth to use the telescope hotspot…")
        else:
            log("Scanning Bluetooth to read the telescope Wi-Fi…")

    _check_connect_cancelled()
    with contextlib.redirect_stdout(sys.stderr):
        found = _run_async(discover_dwarf_devices)
    _check_connect_cancelled()
    devices = (found or {}).get("dwarf_devices") or []
    if found and found.get("error"):
        raise RuntimeError(f"Bluetooth scan failed: {found['error']}")
    if not devices:
        raise RuntimeError("No Dwarf found over Bluetooth. Power it on and keep it near this computer.")

    names = ", ".join(device.name or device.address for device in devices)
    log(f"Bluetooth found: {names}")
    dwarf = _pick_ble_device(devices, str(_device.get("model") or ""))
    log(f"Connecting to {dwarf.name} over Bluetooth…")
    _check_connect_cancelled()

    with contextlib.redirect_stdout(sys.stderr):
        state = _run_async(lambda: _ble_wifi_session(dwarf, ble_password, sta_ssid, sta_password, preferred))
    _check_connect_cancelled()
    if not state or not state.get("ip_address"):
        raise RuntimeError("Bluetooth connected but did not return an IP address")

    ip = str(state["ip_address"])
    conflict = _claimed_ip_conflict(ip)
    if conflict:
        raise RuntimeError(conflict)
    _device["_ble_ssid"] = str(state.get("ssid") or "")
    _write_config_ip(ip, state.get("device_dwarf_id"))
    log(f"Bluetooth assigned IP {ip}")
    return ip


def _wait_for_control_port(ip: str) -> bool:
    """Probe the control port up to three times across one reboot.

    The last probe is the measured ready time. A port that accepts sooner
    stops the wait. A miss before the last try says the telescope may
    still be starting.
    """
    tries = _CONNECT_STARTUP_TRIES
    if tries < 1:
        return False
    started = time.monotonic()
    gap = _CONNECT_STARTUP_S / (tries - 1) if tries > 1 else 0.0
    for attempt in range(1, tries + 1):
        _check_connect_cancelled()
        if _host_reachable(ip, _CONTROL_PORT, 1.5):
            return True
        if attempt >= tries:
            return False
        log(
            f"The telescope at {ip} may still be starting up. Retrying ({attempt}/{tries})…",
            "warning",
        )
        target = started + gap * attempt
        remaining = target - time.monotonic()
        if remaining > 0 and _stop.wait(remaining):
            _check_connect_cancelled()
    return False


def connect() -> bool | dict[str, Any]:
    # Mark in-flight even if stdin already did, so disconnect can abort this
    # call. A leftover session stop must not abort a fresh connect; a cancel
    # latched on _connect_cancel still wins after that clear.
    _connecting.set()
    clear_device_occupied()
    try:
        _stop.clear()
        _check_connect_cancelled()
        return _connect()
    finally:
        _connecting.clear()
        clear_device_occupied()


def _connect() -> bool | dict[str, Any]:
    _check_connect_cancelled()
    ip = str(_device.get("ip_address") or "").strip()
    ble_enabled = bool(_device.get("ble_enabled"))
    if ip:
        log(f"Connecting to {ip}…")
        if ip == _AP_IP and not _host_reachable(ip):
            _ensure_hotspot_link(ip)
        telemetry = _handshake() if _wait_for_control_port(ip) else None
        if telemetry is not None:
            return {"ip_address": ip, "telemetry": telemetry}
        _check_connect_cancelled()
        can_ble = ble_enabled and _allows_ble_fallback(ip)
        log("IP connection failed" + (", trying Bluetooth…" if can_ble else ""), "warning")
        _safe_disconnect()
        if not can_ble:
            if ble_enabled:
                raise RuntimeError(f"Could not reach {ip}.")
            raise RuntimeError(
                f"Could not reach {ip}. Enable Bluetooth to search, or check the IP."
            )
    elif not ble_enabled:
        raise RuntimeError("Set a telescope IP, or enable Bluetooth and try again")

    if not ble_enabled:
        raise RuntimeError("Could not reach the telescope. Check the IP address, or enable Bluetooth.")

    discovered = provision_bluetooth()
    _check_connect_cancelled()
    _ensure_hotspot_link(discovered)
    for attempt in range(1, 6):
        telemetry = _handshake()
        if telemetry is not None:
            return {"ip_address": discovered, "telemetry": telemetry}
        _check_connect_cancelled()
        log(f"Waiting for the telescope at {discovered} ({attempt}/5)…")
        if _stop.wait(3):
            _check_connect_cancelled()
        _safe_disconnect()
    hotspot = str(_device.get("_ble_ssid") or "")
    mode = str(_device.get("wifi_mode") or "auto").lower()
    if discovered == "192.168.88.1" or _is_dwarf_hotspot(hotspot) or mode == "ap":
        name = hotspot or "the Dwarf hotspot"
        raise RuntimeError(
            f"The telescope hotspot {name} is on at {discovered}, but this computer still cannot reach it."
        )
    if mode == "sta":
        raise RuntimeError(
            f"The telescope joined Wi-Fi at {discovered}, but this computer cannot reach it. "
            "Connect this computer to the same router network."
        )
    raise RuntimeError(
        f"Bluetooth found {discovered}, but this computer cannot reach the telescope over Wi-Fi."
    )


def _error_name(code: int) -> str:
    try:
        from dwarf_python_api.lib.websockets_utils import getErrorCodeValueName

        name = str(getErrorCodeValueName(code) or "").strip()
        if name and name != str(code):
            return f"{name} ({code})"
    except Exception:
        pass
    return f"code {code}"


# Fire-and-forget V3 commands: (reply command id, telemetry state key, done-on-reply, timeout s)
_V3_OPERATION_WAITS: dict[str, tuple[int, str | None, bool, float]] = {
    "autofocus": (15004, "autofocus_state", True, 180.0),
    "calibrate": (11000, "calibration_state", False, 600.0),
    "polar": (11018, "eq_state", True, 600.0),
    "goto": (11002, "goto_state", False, 300.0),
    "goto_solar": (11003, "goto_state", False, 300.0),
}
# A slew that is still moving can run past the 5 min GOTO budget.
# Plate-solving uses the same 10 minute cap. A healthy solve is often done
# inside a minute, and a hard field can stay in solving well past that.
# Stopping at 90s left the search running so the official app could not
# stop it, and the mosaic aborted because another slew must not be sent
# while that search is up. Leave the search running.
_GOTO_SOLVE_TIMEOUT_S = 600.0
# Log once past this point. It does not stop the search or send another slew.
_GOTO_SOLVE_STALL_S = 90.0
# After a real stop, 11002 was still FUNCTION_BUSY 9s later. The retry
# waits this long once the search has actually cleared.
_GOTO_RETRY_QUIET_S = 12.0
_GOTO_RETRY_STOP_S = 40.0
_NON_FATAL_REPLIES = {
    11000: {-11500},  # plate solving retry during calibration
    11002: {-11500},
    11003: {-11500},
}
_BUSY_ASTRO = {"running", "solving", "stopping"}
# A new GOTO is running/solving. "stopping" is leftover unwind from stop_goto
# after the previous pane, and must not count as this slew having started.
_GOTO_STARTED = {"running", "solving"}


def _goto_started(state: Any) -> bool:
    return str(state or "") in _GOTO_STARTED


def _goto_solve_stalled(state: Any, elapsed_s: float) -> bool:
    """True when plate-solving has used the long budget and still has no result.

    Solving past a minute is still this search. It is not stopped, and
    another slew is not sent on top of it.
    """
    return str(state or "") == "solving" and float(elapsed_s) >= _GOTO_SOLVE_TIMEOUT_S


def _goto_keep_waiting_for_solve(state: Any, elapsed_s: float, timeout_s: float) -> bool:
    """True when this GOTO is still inside the long cap.

    ``running`` is a slew. ``solving`` is the plate-solve for the slew
    already sent. Both keep the 10 minute budget.
    """
    if _goto_solve_stalled(state, elapsed_s):
        return False
    if str(state or "") == "solving" and float(elapsed_s) > float(timeout_s):
        return True
    return bool(_goto_started(state) and elapsed_s > timeout_s and elapsed_s < _GOTO_SOLVE_TIMEOUT_S)


def _goto_wait_complete(
    *,
    seen_goto_busy: bool,
    tracking: bool,
    tracking_at_start: bool,
    elapsed_s: float,
    seen_tracking_drop: bool = False,
) -> bool:
    """True when THIS goto has handed off to sidereal tracking.

    Leftover tracking from the previous pane must not count as completion.
    Mosaic stacks keep sidereal tracking latched, so a new 11002 can report
    goto_state=running while that old tracking is still on. That is the slew
    starting, not a handoff — every later pane would stack the same field.
    Require tracking to have dropped. A finished GOTO while leftover
    sidereal tracking never dropped is the previous pointing, not a handoff.
    """
    if not tracking:
        return False
    if tracking_at_start and not seen_tracking_drop:
        return False
    if seen_goto_busy:
        return True
    return elapsed_s > 5.0


def _await_operation(
    name: str,
    operation: str,
    since: float,
    *,
    ignore_codes: set[int] | frozenset[int] | None = None,
) -> None:
    """Block until a fire-and-forget V3 operation finishes, fails or times out.

    Dwarf 3 / Mini start calibration, autofocus, polar alignment and GOTO
    without waiting for the slew/solve to finish. The session watches
    telemetry: calibration/EQ/autofocus send a reply when they end, GOTO
    is acknowledged up front, and state notifications report
    running → solving → idle/stopped. GOTO then has to hand off to
    tracking (same as astro_dwarf_session) before capture can start.

    ``ignore_codes`` is for joining a slew that is already running: a later
    11002 FUNCTION_BUSY must not abort the wait for the first GOTO.
    """
    if _tap is None:
        return
    reply_cmd, state_key, done_on_reply, timeout = _V3_OPERATION_WAITS[operation]
    extra_ok = ignore_codes or set()
    goto = operation in ("goto", "goto_solar")
    snapshot = _tap.snapshot()
    state = snapshot.get(state_key) if state_key else None
    seen_running = _goto_started(state) if goto else state in _BUSY_ASTRO
    tracking_at_start = snapshot.get("tracking_state") == "running"
    seen_tracking_drop = not tracking_at_start
    code = _tap.response_after(reply_cmd, since)
    if (
        code is not None
        and code != 0
        and code not in _NON_FATAL_REPLIES.get(reply_cmd, set())
        and code not in extra_ok
    ):
        raise RuntimeError(f"{name} failed: {_error_name(code)}")
    log(f"{name} started; waiting for the telescope to finish…")
    logged_tracking_wait = False
    logged_solve_extend = False
    logged_long_solve = False
    last_heartbeat = 0.0
    while True:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        snapshot = _tap.snapshot()
        code = _tap.response_after(reply_cmd, since)
        if (
            code is not None
            and code != 0
            and code not in _NON_FATAL_REPLIES.get(reply_cmd, set())
            and code not in extra_ok
        ):
            raise RuntimeError(f"{name} failed: {_error_name(code)}")
        if code == 0 and done_on_reply:
            return
        state = snapshot.get(state_key) if state_key else None
        if goto:
            if _goto_started(state):
                seen_running = True
        elif state in _BUSY_ASTRO:
            seen_running = True
        tracking = snapshot.get("tracking_state") == "running"
        if goto and not tracking:
            seen_tracking_drop = True
        elapsed = time.monotonic() - since
        if goto and _goto_wait_complete(
            seen_goto_busy=seen_running,
            tracking=tracking,
            tracking_at_start=tracking_at_start,
            elapsed_s=elapsed,
            seen_tracking_drop=seen_tracking_drop,
        ):
            return
        if goto and seen_running and state in ("idle", "stopped") and not logged_tracking_wait:
            log("GOTO finished; waiting for tracking to start…")
            logged_tracking_wait = True
        if seen_running and state in ("idle", "stopped") and not goto:
            return
        if (
            goto
            and str(state or "") == "solving"
            and elapsed >= _GOTO_SOLVE_STALL_S
            and not logged_long_solve
        ):
            log(
                f"{name} still plate-solving after {int(elapsed)} s; leaving this search running",
                "notice",
            )
            logged_long_solve = True
        if goto and seen_running and elapsed - last_heartbeat >= _CAPTURE_HEARTBEAT_S:
            label = "plate-solving" if state == "solving" else (str(state or "slewing"))
            log(f"Still slewing · {label} · {int(elapsed)}s")
            last_heartbeat = elapsed
        if elapsed > timeout:
            if _goto_keep_waiting_for_solve(state, elapsed, timeout):
                if not logged_solve_extend:
                    log(
                        f"{name} still plate-solving after {int(timeout)} s; continuing to wait…",
                        "notice",
                    )
                    logged_solve_extend = True
                time.sleep(0.5)
                continue
            if goto and _goto_started(state):
                raise RuntimeError(
                    f"{name} timed out after {int(elapsed)} s while plate-solving"
                )
            if goto and not tracking:
                raise RuntimeError(
                    f"{name} finished but tracking did not start. "
                    "Set the telescope to your observing site, then retry."
                )
            raise RuntimeError(f"{name} timed out after {int(timeout)} s")
        if state_key and not seen_running and elapsed > 30:
            raise RuntimeError(f"{name} did not start")
        time.sleep(0.5)


def _wait_for_capture_slot(progress: Any = None) -> None:
    """Do not start stacking while GOTO or calibration still owns the astro engine.

    Tracking taking over means the GOTO has finished, even if a stale GOTO
    state lingers in telemetry. When the wait runs out we still try to
    capture: the firmware is the authority and ``_start_capture`` retries on
    a real busy reply.
    """
    if _tap is None:
        return
    deadline = time.monotonic() + 60.0
    logged = False
    while time.monotonic() < deadline:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        snapshot = _tap.snapshot()
        if snapshot.get("tracking_state") == "running":
            return
        if snapshot.get("goto_state") not in _BUSY_ASTRO and snapshot.get("calibration_state") not in _BUSY_ASTRO:
            return
        if not logged:
            log("Waiting for the telescope to finish slewing before capture…")
            if progress:
                progress("Waiting for slew to finish")
            logged = True
        time.sleep(0.5)
    log("Telemetry still reports the telescope busy; asking it to start capture anyway", "warning")


# Capture starts: worker operation -> request command id (all on the astro module)
_MODULE_ASTRO = 3
_CAPTURE_STARTS: dict[str, int] = {"astro": 11005, "wide_astro": 11016, "mosaic": 11031}
CMD_ASTRO_CONTINUE_SHOOTING = 11050
CODE_CAMERA_TELE_CLOSED = -10501
CODE_ASTRO_FUNCTION_BUSY = -11501
CODE_ASTRO_DARK_NOT_FOUND = -11503
CODE_ASTRO_GOTO_FAILED = -11505
CODE_ASTRO_GOTO_RUNNING = -11508
CODE_ASTRO_NEED_CALIBRATION = -11511
CODE_ASTRO_NEED_GOTO = -11513
CODE_ASTRO_NEED_GOTO_DSO = -11518
CODE_ASTRO_NEED_EQ = -11528
CODE_ASTRO_DARK_TEMP_MISMATCH = -11530
CODE_ASTRO_DARK_GAIN_OUT_OF_RANGE = -11502
CMD_ASTRO_STOP_CAPTURE_RAW_DARK = 11008
CMD_ASTRO_START_CAPTURE_RAW_DARK_WITH_PARAM = 11021
CMD_ASTRO_STOP_CAPTURE_RAW_DARK_WITH_PARAM = 11022
CMD_ASTRO_START_CAPTURE_WIDE_RAW_DARK_WITH_PARAM = 11025
CMD_ASTRO_STOP_CAPTURE_WIDE_RAW_DARK_WITH_PARAM = 11026
# DWARF 3 dark filename example is stack_10. Mini libraries accept more.
DARK_FRAME_COUNT = 10
# Firmware treats a stored dark as usable when the sensor is within this
# many degrees of the temperature it was taken at.
DARK_TEMP_MATCH_C = 8
# A direct 11021/11025 reject is real only if the dark run never starts.
# WS_DEVICE_NOT_ACTIVATED (-5) also collides with the SDK's own timeout code,
# and the installed client never completes the dark command, so a late -5
# must not erase a capture that already ran.
_DARK_REFUSAL_GRACE_S = 3.0
_DARK_START_TIMEOUT_S = 45.0
# After the last long-exposure progress packet, wait one exposure plus this
# pad before treating the set as saved. Packets can arrive at the start of
# a frame, so the pad alone is not enough.
_DARK_FRAME_QUIET_S = 4.0
_DARK_LIBRARY_WAIT_S = 8.0
# Tele darks: both manuals set 40 as the minimum. Firmware rejects
# gain outside 30–150 with CODE_ASTRO_DARK_GAIN_OUT_OF_RANGE.
_DARK_GAIN_MIN = 40
_DARK_GAIN_MAX = 150
CODE_FOCUS_ASTRO_AUTO_FOCUS_SLOW_ERROR = -15100
CODE_FOCUS_ASTRO_AUTO_FOCUS_FAST_ERROR = -15101
CODE_FOCUS_EXP_TOO_LONG = -15106
# Astro AF finished but did not lock. Overnight sessions keep going with
# the current (or infinity) focus instead of aborting the mosaic.
_FOCUS_SOFT_FAIL_CODES = {
    CODE_FOCUS_ASTRO_AUTO_FOCUS_SLOW_ERROR,
    CODE_FOCUS_ASTRO_AUTO_FOCUS_FAST_ERROR,
    CODE_FOCUS_EXP_TOO_LONG,
}
_GOTO_ACCEPT_TIMEOUT_S = 8.0
# The astro engine is still winding down GOTO/calibration; try again shortly.
_CAPTURE_BUSY_CODES = {CODE_ASTRO_FUNCTION_BUSY, CODE_ASTRO_GOTO_RUNNING}
# Recoverable warnings the official app lets the user bypass ("continue shooting").
_CAPTURE_DARK_WARNINGS = {
    CODE_ASTRO_DARK_NOT_FOUND: "No matching dark frames for this exposure/gain/binning",
    CODE_ASTRO_DARK_TEMP_MISMATCH: "Matching dark frames were taken at a different sensor temperature",
}
_CAPTURE_BUSY_TIMEOUT_S = 45.0
_CAPTURE_BUSY_RETRY_S = 5.0
# After a pane stack, 11002 can stay FUNCTION_BUSY until GoLive releases
# the capture function. Give that recovery more room than a capture start.
_GOTO_BUSY_TIMEOUT_S = 90.0
_CONTINUE_SHOOTING_TIMEOUT_S = 30.0
_CAPTURE_CONTINUE_AFTER_S = 10.0
_CAPTURE_START_TIMEOUT_S = 45.0
_CAPTURE_HEARTBEAT_S = 60.0
# The control socket can close while the last stacked count is still in the
# tap. A one-packet blip is not a drop. After this grace, read device state
# instead of logging that frozen count as "still capturing". If that read
# leaves the old count in place, ask again once this long has passed with
# no new frame. A healthy 15s exposure stays under it.
_CAPTURE_LINK_GRACE_S = 3.0
_CAPTURE_LINK_RETRY_S = 15.0
_CAPTURE_REJOIN_QUIET_S = 90.0
# Firmware mosaic slews between panes with capture idle. Wait long enough
# for the next pane to start, but finish quickly once the last pane ends.
_MOSAIC_PANE_GAP_S = 90.0
_MOSAIC_LAST_PANE_IDLE_S = 8.0
# After GOTO, tracking needs a few seconds before the last live frame is on-target.
_MOSAIC_TRACK_SETTLE_S = 5.0
_RECOVERED_CAPTURE_WAIT_S = 6.0
# A person-started stack waits here. A schedule run waits at most
# `_dark_prompt_timeout_s`, then continues without darks. The stdin thread
# delivers the answer because the command thread is blocked inside the capture start.
_dark_prompt = threading.Event()
_dark_lock = threading.Lock()
_dark_token = 0
_dark_choice: str | None = None
_dark_run_choice: str | None = None
_prompt_darks = False
_dark_prompt_timeout_s = 0.0
# Every dark modal counts down this long, then continues without darks.
_DARK_PROMPT_LIMIT_S = 60.0
_stack_exposure_name = ""
_stack_gain: int | None = None
_stack_bin_index = 0
# The dark check reads the live shutter. A cache hit must not skip the rewrite.
_force_camera_write = False


def _ir_index(name: Any) -> int:
    """IR index on START_CAPTURE: Duo-Band is 2, everything else is 1.

    VIS is applied with ``set_ir``; the capture command itself matches the
    SDK/session-app default (``perform_takeAstroPhoto(ir_index=1)``).
    DWARF II has no Duo-Band position, so that name stays on IR-pass.
    """
    text = str(name or "").strip().lower()
    if (text.startswith("duo") or text == "2") and str(_device.get("model") or "") != "Dwarf II":
        return 2
    return 1


def _set_ir_filter(args: tuple[Any, ...] | list[Any]) -> Any:
    """Set the tele filter with that model's wheel.

    DSO uses the general-int parameter confirmed on all three. Photo stays
    on the legacy IR-cut command. Mini slot 0 is the dark shutter and is
    not a filter. DWARF II has IR-cut and IR-pass only.
    """
    from .domain import ir_filter_index

    raw = args[0] if args else ""
    index = ir_filter_index(raw)
    if index is None:
        raise RuntimeError(f"Unknown IR filter '{raw}'")
    model = str(_device.get("model") or "")
    if model == "Dwarf Mini" and index == 0:
        log("Mini slot 0 is the dark shutter, not a selectable filter", "notice")
        return True
    if model == "Dwarf II" and index == 2:
        raise RuntimeError("DWARF II has IR-cut and IR-pass only")
    snap = _tap.snapshot() if _tap is not None else {}
    dso = _shooting_int(snap.get("shooting_mode")) == 2
    if _api is None:
        raise RuntimeError("Telescope worker is not configured")
    if dso:
        function = getattr(_api, "perform_set_astro_ir_filter_v3", None)
        sent: Any = int(index)
    else:
        function = getattr(_api, "perform_set_ir_filter_v3", None)
        sent = raw
    if function is None:
        raise RuntimeError("IR filter command is not available")
    result = _invoke_sdk("set_ir", function, sent)
    if result is not False and isinstance(_device, dict):
        _device["ir_filter"] = raw
    return result


def _capture_request(operation: str, args: list[Any], force_start: bool) -> Any:
    from dwarf_python_api.proto import astro_pb2

    if operation == "astro":
        message = astro_pb2.ReqCaptureRawLiveStacking()
        message.ir_index = int(args[0]) if args else 1
        message.force_start = force_start
        return message
    if operation == "mosaic":
        from .domain import clamp_firmware_mosaic_scale

        message = astro_pb2.ReqStartMosaic()
        message.horizontal_scale = clamp_firmware_mosaic_scale(args[0] if args else 100, default=100)
        message.vertical_scale = clamp_firmware_mosaic_scale(args[1] if len(args) > 1 else 100, default=100)
        message.rotation = int(round(float(args[2]))) if len(args) > 2 else 0
        message.ir_index = int(args[3]) if len(args) > 3 else 1
        message.force_start = force_start
        return message
    wide_factory = getattr(astro_pb2, "ReqCaptureWideRawLiveStacking", None)
    if wide_factory is not None:
        message = wide_factory()
        if force_start and hasattr(message, "force_start"):
            message.force_start = True
        return message
    # Older SDK protos only ship the tele request; the wide start accepts an empty body.
    return astro_pb2.ReqCaptureRawLiveStacking()


def _capture_running(snapshot: dict[str, Any]) -> bool:
    return bool(snapshot.get("capture_active")) or snapshot.get("capture_state") == "running"


def capture_wait_should_rejoin(*, socket_live: bool, seen: bool, down_for_s: float) -> bool:
    """True when a stack wait must stop trusting the last frame count.

    A live socket keeps the normal idle and heartbeat path, including a
    scheduled session on this same wait. Once the stack has been seen and
    the socket has been down past the grace, the frozen count is not the
    shutter. Rejoin and read the telescope before starting the next pane.
    """
    if socket_live or not seen:
        return False
    try:
        down = float(down_for_s)
    except (TypeError, ValueError):
        down = 0.0
    return down >= _CAPTURE_LINK_GRACE_S


def _snapshot_exposure_s(snapshot: dict[str, Any]) -> float:
    camera = str(snapshot.get("capture_camera") or "")
    texts = (
        (snapshot.get("wide_exposure_text"), snapshot.get("exposure_text"))
        if camera == "wide"
        else (snapshot.get("exposure_text"), snapshot.get("wide_exposure_text"))
    )
    for text in texts:
        seconds = exposure_seconds_from_text(text)
        if seconds:
            return float(seconds)
    return 0.0


def capture_should_skip_dark_hold(
    *,
    needs_continue: bool,
    continued: bool,
    frames: int,
    elapsed_s: float,
    exposure_s: float,
    taken: int = 0,
) -> bool:
    """True when a stack is held on the missing-darks warning.

    Firmware can accept START_CAPTURE and report running at 0 frames while
    it waits for continue-shooting. A real first exposure is allowed to
    finish before a 0-frame hold counts. ``taken`` is subframes captured:
    the stacked count can still be 0 for a few seconds after that exposure,
    and continue-shooting then makes the firmware burn the rest of the
    count in short rejected frames.
    """
    if continued:
        return False
    try:
        progressed = max(int(frames or 0), int(taken or 0))
    except (TypeError, ValueError):
        progressed = 0
    if progressed > 0:
        return False
    if needs_continue:
        return True
    if exposure_s and exposure_s > 0:
        limit = float(exposure_s) + 45.0
    else:
        limit = 90.0
    return elapsed_s >= limit


def _sdk_client() -> Any:
    try:
        from dwarf_python_api.lib import websockets_utils

        return getattr(websockets_utils, "client_instance", None)
    except Exception:
        return None


def _sdk_needs_continue() -> bool:
    """True when the SDK turned a missing-darks reply into a fake success."""
    client = _sdk_client()
    return bool(client is not None and getattr(client, "needsContinueShooting", False))


def _clear_sdk_continue() -> None:
    client = _sdk_client()
    if client is None:
        return
    client.needsContinueShooting = False
    for attr in ("needsContinueShootingPhoto", "needsContinueShootingWide"):
        if hasattr(client, attr):
            setattr(client, attr, False)


def _mark_capture_started() -> None:
    """Show the STACK panel as soon as START_CAPTURE is accepted.

    Firmware often sits in running for tens of seconds (preview switch)
    before the first ``current_count >> 0 - stacked_count >> 0`` packet,
    which is what starts the per-frame countdown.
    """
    if _tap is None:
        return
    _tap.update({"capture_active": True, "capture_state": "running"}, force=True)


def _firmware_mosaic_layout(session: dict[str, Any] | None) -> tuple[int, int, int, int] | None:
    from .domain import resolve_firmware_mosaic

    mosaic = (session or {}).get("mosaic") or {}
    if not isinstance(mosaic, dict):
        return None
    return resolve_firmware_mosaic(
        rows=mosaic.get("rows") or 1,
        columns=mosaic.get("columns") or 1,
        grid_rows=mosaic.get("grid_rows") or 0,
        grid_columns=mosaic.get("grid_columns") or 0,
        horizontal_scale=mosaic.get("horizontal_scale", 150),
        vertical_scale=mosaic.get("vertical_scale", 150),
    )


def _firmware_mosaic(session: dict[str, Any] | None) -> bool:
    return _firmware_mosaic_layout(session) is not None


def _mosaic_pane_count(session: dict[str, Any] | None) -> int:
    layout = _firmware_mosaic_layout(session)
    if layout is None:
        return 1
    columns, rows, _horizontal, _vertical = layout
    return max(1, columns * rows)


def _goto_busy(snapshot: dict[str, Any]) -> bool:
    return str(snapshot.get("goto_state") or "") in _BUSY_ASTRO


def _mosaic_busy(snapshot: dict[str, Any]) -> bool:
    return _capture_running(snapshot) or bool(snapshot.get("mosaic_active")) or _goto_busy(snapshot)


def _mosaic_idle_timeout_s(snapshot: dict[str, Any], panes: int) -> float:
    if _firmware_mosaic_grid_finished(snapshot, panes):
        return _MOSAIC_LAST_PANE_IDLE_S
    return _MOSAIC_PANE_GAP_S


def _firmware_mosaic_grid_finished(snapshot: dict[str, Any] | None, panes: int) -> bool:
    """True when the device mosaic has shot every pane and then gone idle.

    ``mosaic_index`` counts the pane the firmware last reported. An idle
    telescope below that count stopped early and must be started again.
    """
    data = snapshot or {}
    try:
        index = int(data.get("mosaic_index") or 0)
    except (TypeError, ValueError):
        index = 0
    if panes < 1 or index < panes:
        return False
    return not _capture_running(data) and not _goto_busy(data)


def _reset_session_capture(session: dict[str, Any] | None = None) -> None:
    """Drop leftover stacking counts so the HUD does not keep the previous run."""
    if _tap is None:
        return
    total = None
    target = ""
    if session is not None:
        camera = session.get("camera") or {}
        target = str((session.get("target") or {}).get("name") or "")
        try:
            total = int(camera.get("frame_count") or 0) or None
        except (TypeError, ValueError):
            total = None
    else:
        snapshot = _tap.snapshot()
        try:
            total = int(snapshot.get("capture_total") or 0) or None
        except (TypeError, ValueError):
            total = None
        target = str(snapshot.get("capture_target") or "")
    _tap.reset_capture_progress(total=total, target=target)


def _arm_sdk_capture_rejoin(wide: bool) -> None:
    """Mark the SDK cache so a reconnect still treats STOPPED as this capture ending."""
    try:
        from dwarf_python_api.lib import websockets_utils

        client = getattr(websockets_utils, "client_instance", None)
        if client is None:
            return
        if wide:
            client.RestartAstroWideCapture = True
            client.takeWidePhotoStarted = True
            client.AstroWideCapture = True
        else:
            client.RestartAstroCapture = True
            client.takePhotoStarted = True
            client.AstroCapture = True
    except Exception:
        pass


def _same_capture_target(session: dict[str, Any], snapshot: dict[str, Any]) -> bool:
    session_name = str((session.get("target") or {}).get("name") or "").strip().lower()
    live_name = str(snapshot.get("capture_target") or snapshot.get("tracking_target") or "").strip().lower()
    if not session_name or not live_name:
        return True
    return session_name == live_name or session_name in live_name or live_name in session_name


def _format_duration(seconds: float) -> str:
    value = max(0, int(round(float(seconds or 0))))
    hours, rem = divmod(value, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _capture_counts(snapshot: dict[str, Any]) -> tuple[int, int]:
    """Stacked frames are the HUD / heartbeat counter; taken is a fallback."""
    stacked = snapshot.get("capture_stacked")
    current = snapshot.get("capture_current")
    frames = 0
    try:
        if stacked is not None:
            frames = int(stacked)
        elif current is not None:
            frames = int(current)
    except (TypeError, ValueError):
        try:
            frames = int(current or 0)
        except (TypeError, ValueError):
            frames = 0
    try:
        total = int(snapshot.get("capture_total") or 0)
    except (TypeError, ValueError):
        total = 0
    return max(0, frames), total


def _capture_wait_label(name: str, snapshot: dict[str, Any]) -> str:
    frames, total = _capture_counts(snapshot)
    if total:
        return f"{name} · {frames}/{total}"
    if frames:
        return f"{name} · {frames} frames"
    return name


def _reopen_control_link() -> bool:
    """Read device state, which opens the control socket when it has closed.

    ``connect_socket`` calls ``init_socket`` once ``start_client`` is false.
    That is the read that came back six seconds after the pane-4 drop, but
    only once this wait had already been stopped. Firmware often keeps
    stacking through the drop. The fresh state says whether to keep waiting
    or move to the next pane.
    """
    try:
        _sdk_call_bounded("device_state", 45.0)
    except InterruptedError:
        raise
    except Exception as exc:
        log(f"Could not rejoin the telescope: {exc}", "warning")
        return False
    return _control_socket_live()


def _wait_for_capture_end(
    on_progress: Any = None,
    name: str = "Waiting for capture",
    mosaic: bool = False,
    mosaic_panes: int = 1,
) -> None:
    """Watch telemetry until stacking stops.

    The SDK ``wait_astro`` call parks on an empty socket wait with no HUD
    updates. A missing-darks warning is turned into a fake success and sets
    ``needsContinueShooting``; the telescope stays at 0 frames until
    CONTINUE SHOOTING is sent.

    Firmware mosaics go idle between panes. Keep watching through those gaps
    until the last pane finishes or no next pane starts.

    A dropped control socket leaves the last stacked count in place. This
    wait is the command thread, so a queued device-state read never runs
    until the wait returns. Rejoin from here and follow the fresh state.
    """
    seen = False
    continued = False
    quiet_since: float | None = None
    started = time.monotonic()
    last_label = ""
    last_heartbeat = started
    link_down_since: float | None = None
    last_rejoin_at = 0.0
    logged_rejoin = False
    last_rejoin_log = 0.0
    link_was_rejoined = False
    rejoin_frames = -1
    rejoin_progress_at = 0.0
    log(f"{name}; watching the telescope for stacking progress…")
    while True:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        snapshot = _tap.snapshot() if _tap is not None else {}
        now = time.monotonic()
        elapsed = now - started
        socket_live = _control_socket_live()
        if socket_live:
            if logged_rejoin:
                log(f"{name}: telescope link is back", "notice")
                logged_rejoin = False
                link_was_rejoined = True
                rejoin_frames = -1
                rejoin_progress_at = now
            link_down_since = None
        elif link_down_since is None:
            link_down_since = now
        down_for = 0.0 if link_down_since is None else now - link_down_since
        if capture_wait_should_rejoin(socket_live=socket_live, seen=seen, down_for_s=down_for):
            if not logged_rejoin:
                log(f"{name}: telescope link dropped; reconnecting to keep this capture", "warning")
                logged_rejoin = True
                last_rejoin_log = now
            elif now - last_rejoin_log >= _CAPTURE_HEARTBEAT_S:
                last_rejoin_log = now
                log(f"{name}: telescope link still down · {_format_duration(down_for)}", "warning")
            if last_rejoin_at <= 0 or now - last_rejoin_at >= _CAPTURE_LINK_RETRY_S:
                last_rejoin_at = now
                _reopen_control_link()
            time.sleep(0.5)
            continue
        frames_now, _total_now = _capture_counts(snapshot)
        try:
            taken_now = max(0, int(snapshot.get("capture_current") or 0))
        except (TypeError, ValueError):
            taken_now = 0
        if capture_should_skip_dark_hold(
            needs_continue=_sdk_needs_continue(),
            continued=continued,
            frames=frames_now,
            elapsed_s=elapsed,
            exposure_s=_snapshot_exposure_s(snapshot),
            taken=taken_now,
        ):
            continued = True
            _clear_sdk_continue()
            log(f"{name}: skipping the missing-darks hold", "debug")
            if _continue_shooting(name):
                continue
        capturing = _capture_running(snapshot)
        slewing = mosaic and _goto_busy(snapshot)
        if capturing or slewing:
            if capturing and not seen:
                frames, total = _capture_counts(snapshot)
                detail = f"{frames}/{total}" if total else "stacking started"
                log(f"Capture running · {detail}")
            seen = True
            quiet_since = None
            if link_was_rejoined and socket_live:
                frames_live, _total_live = _capture_counts(snapshot)
                if rejoin_frames < 0:
                    rejoin_frames = frames_live
                    rejoin_progress_at = now
                elif frames_live != rejoin_frames:
                    link_was_rejoined = False
                elif (
                    rejoin_progress_at
                    and now - rejoin_progress_at >= _CAPTURE_REJOIN_QUIET_S
                    and now - last_rejoin_at >= _CAPTURE_LINK_RETRY_S
                ):
                    last_rejoin_at = now
                    rejoin_progress_at = now
                    log(
                        f"{name}: no new frames for {_format_duration(_CAPTURE_REJOIN_QUIET_S)}; checking the telescope",
                        "notice",
                    )
                    _reopen_control_link()
        elif mosaic and snapshot.get("mosaic_active"):
            if not seen:
                seen = True
                log(f"{name}: mosaic still active; waiting for the next pane")
            if quiet_since is None:
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= _mosaic_idle_timeout_s(snapshot, mosaic_panes):
                if _stop.is_set():
                    raise InterruptedError("Session stopped")
                log(f"{name} finished after {_format_duration(elapsed)}")
                return
        elif seen:
            state = str(snapshot.get("capture_state") or "")
            if mosaic:
                if quiet_since is None:
                    quiet_since = time.monotonic()
                    if mosaic_panes > 1:
                        log(f"{name}: pane gap; waiting for the next mosaic pane")
                elif time.monotonic() - quiet_since >= _mosaic_idle_timeout_s(snapshot, mosaic_panes):
                    if _stop.is_set():
                        raise InterruptedError("Session stopped")
                    log(f"{name} finished after {_format_duration(elapsed)}")
                    return
            elif state in ("stopped", "idle"):
                if _stop.is_set():
                    raise InterruptedError("Session stopped")
                log(f"{name} finished after {_format_duration(elapsed)}")
                return
            elif quiet_since is None:
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= 20.0:
                if _stop.is_set():
                    raise InterruptedError("Session stopped")
                log(f"{name} finished after {_format_duration(elapsed)}")
                return
        elif elapsed >= _CAPTURE_CONTINUE_AFTER_S and not continued:
            continued = True
            log("Capture has not started yet; trying CONTINUE SHOOTING", "warning")
            if _continue_shooting("Capture"):
                continue
        elif elapsed >= _CAPTURE_START_TIMEOUT_S:
            raise RuntimeError(
                f"{name} failed: the telescope never started stacking. "
                "If dark frames are missing, add matching darks or retry."
            )
        if on_progress:
            label = _capture_wait_label(name, snapshot)
            if label != last_label:
                on_progress(label)
                last_label = label
        if seen and socket_live and now - last_heartbeat >= _CAPTURE_HEARTBEAT_S:
            last_heartbeat = time.monotonic()
            frames, total = _capture_counts(snapshot)
            count = f"{frames}/{total}" if total else f"{frames} frames"
            log(f"Still capturing · {count} · {_format_duration(elapsed)}")
        time.sleep(0.5)


def _join_existing_capture(session: dict[str, Any], step: Any) -> bool:
    if _tap is None:
        return False
    snapshot = _tap.snapshot()
    firmware_mosaic = _firmware_mosaic(session)
    if not _capture_running(snapshot) and not (firmware_mosaic and _mosaic_busy(snapshot)):
        return False
    if _capture_running(snapshot) and not _same_capture_target(session, snapshot):
        live = snapshot.get("capture_target") or snapshot.get("tracking_target") or "another target"
        log(f"Telescope is stacking {live}; not joining this session", "warning")
        return False
    wide = snapshot.get("capture_camera") == "wide" or str((session.get("camera") or {}).get("camera") or "") == "wide"
    if firmware_mosaic:
        log("Telescope is already running a mosaic; joining the in-progress run", "notice")
        step("Waiting for mosaic", "wait_astro_resume")
        return True
    log("Telescope is already stacking; joining the in-progress capture", "notice")
    step(
        "Waiting for wide capture" if wide else "Waiting for capture",
        "wait_wide_resume" if wide else "wait_astro_resume",
    )
    return True


def _continue_shooting(name: str) -> bool:
    """Send CMD_ASTRO_CONTINUE_SHOOTING after a recoverable capture warning.

    This is what the official app does when the user taps through the
    missing-darks warning. The SDK has no reply handler for it, so send it
    fire-and-forget and watch the reply code / capture state via telemetry.
    """
    if _tap is None:
        return False
    try:
        from dwarf_python_api.proto import astro_pb2

        factory = getattr(astro_pb2, "ReqContinueShooting", None)
    except Exception:
        factory = None
    if factory is None:
        log("Installed SDK has no ReqContinueShooting message", "debug")
        return False
    since = time.monotonic()
    # A leftover "running" flag from an earlier capture must not count as success.
    stale_running = _capture_running(_tap.snapshot())
    baseline_frames, _baseline_total = _capture_counts(_tap.snapshot())
    log(f"{name}: continuing without matching dark frames (CONTINUE SHOOTING)", "debug")
    try:
        if not send_without_response(factory(), CMD_ASTRO_CONTINUE_SHOOTING, _MODULE_ASTRO):
            return False
    except Exception as exc:
        log(f"Continue shooting could not be sent: {exc}", "debug")
        return False
    while time.monotonic() - since < _CONTINUE_SHOOTING_TIMEOUT_S:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        code = _tap.response_after(CMD_ASTRO_CONTINUE_SHOOTING, since)
        if code is not None and code != 0:
            log(f"Continue shooting rejected: {_error_name(code)}", "warning")
            return False
        frames_now, _total_now = _capture_counts(_tap.snapshot())
        if frames_now > baseline_frames:
            log(f"{name}: capture running without dark-frame calibration", "notice")
            return True
        if _capture_running(_tap.snapshot()) and (code == 0 or not stale_running):
            log(f"{name}: capture running without dark-frame calibration", "notice")
            return True
        time.sleep(0.5)
    log("Continue shooting sent, but the telescope did not start capturing", "warning")
    return False


def _optional_int(value: Any) -> int | None:
    if value in (None, "", "—"):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def dark_gain_allowed(gain: Any, *, wide: bool) -> bool:
    """Tele darks are gain 40–150. Wide darks use whatever gain the stack has."""
    value = _optional_int(gain)
    if value is None:
        return False
    if wide:
        return True
    return _DARK_GAIN_MIN <= value <= _DARK_GAIN_MAX


def dark_gain_index(gain: Any, model_id: str, wide: bool) -> int | None:
    """Gain-table index for a displayed gain. Unknown gains stay unknown.

    The dark library stores this index (gain 60 is 18 on DWARF 3) and puts
    the displayed value in gain_name. Sending the displayed gain as the
    index makes the next stack miss the set it just took.
    """
    value = _optional_int(gain)
    if value is None:
        return None
    name = str(value)
    try:
        if wide:
            from dwarf_python_api.lib import data_wide_utils as tables

            if model_id in ("3", "5"):
                table = tables.allowed_wide_gainsD3
            else:
                table = tables.allowed_wide_gains
        else:
            from dwarf_python_api.lib import data_utils as tables

            if model_id in ("3", "5"):
                table = tables.allowed_gainsD3
            else:
                table = tables.allowed_gains
    except Exception:
        return None
    for option in getattr(table, "values", []) or []:
        if str(option.get("name")) == name:
            try:
                return int(option["index"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def _exposure_option_table(model_id: str, wide: bool) -> Any:
    """SDK exposure table for one model and lens. None if the package is missing."""
    try:
        if wide:
            from dwarf_python_api.lib import data_wide_utils as tables

            if model_id == "5":
                return tables.allowed_wide_exposuresMini
            if model_id == "3":
                return tables.allowed_wide_exposuresD3
            return tables.allowed_wide_exposures
        from dwarf_python_api.lib import data_utils as tables

        if model_id == "5":
            return tables.allowed_exposuresMini
        if model_id == "3":
            return tables.allowed_exposuresD3
        return tables.allowed_exposures
    except Exception:
        return None


def _gain_option_table(model_id: str, wide: bool) -> Any:
    """SDK gain table for one model and lens. None if the package is missing."""
    try:
        if wide:
            from dwarf_python_api.lib import data_wide_utils as tables

            if model_id in ("3", "5"):
                return tables.allowed_wide_gainsD3
            return tables.allowed_wide_gains
        from dwarf_python_api.lib import data_utils as tables

        if model_id in ("3", "5"):
            return tables.allowed_gainsD3
        return tables.allowed_gains
    except Exception:
        return None


def clamp_exposure_name(value: Any, model_id: str, wide: bool = False) -> str:
    """Nearest shutter name that exists on this model and lens.

    The shared name list runs to 180s. DWARF II tele stops at 15s, DWARF 3
    tele at 120s, and DWARF II wide at 1s. A missing name makes the SDK
    substitute 1/30s.
    """
    text = firmware_exposure_name(value)
    table = _exposure_option_table(str(model_id or "2"), bool(wide))
    names = [
        str(option.get("name"))
        for option in (getattr(table, "values", None) or [])
        if option.get("name")
    ]
    if not names or text in names:
        return text
    seconds = exposure_seconds_from_text(text)
    if not seconds:
        return text

    def distance(name: str) -> float:
        other = exposure_seconds_from_text(name)
        if not other:
            return 1e9
        return abs(float(other) - float(seconds))

    return min(names, key=distance)


def dark_exposure_index(name: str, model_id: str, wide: bool) -> int | None:
    """Exposure-table index for the live name. Unknown names stay unknown."""
    text = str(name or "").strip()
    if not text:
        return None
    text = clamp_exposure_name(text, model_id, wide)
    try:
        if wide:
            from dwarf_python_api.lib import data_wide_utils as tables

            if model_id == "5":
                table = tables.allowed_wide_exposuresMini
            elif model_id == "3":
                table = tables.allowed_wide_exposuresD3
            else:
                table = tables.allowed_wide_exposures
        else:
            from dwarf_python_api.lib import data_utils as tables

            if model_id == "5":
                table = tables.allowed_exposuresMini
            elif model_id == "3":
                table = tables.allowed_exposuresD3
            else:
                table = tables.allowed_exposures
    except Exception:
        return None
    for option in getattr(table, "values", []) or []:
        if str(option.get("name")) == text:
            try:
                return int(option["index"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def dark_frame_steps(model: str) -> str:
    """Cover steps from that model's help-center manual."""
    if model == "Dwarf Mini":
        return (
            "Leave filters off and leave the scope where it is. "
            "The Mini retracts the barrel and uses its built-in dark shutter. "
            "These 10 frames use this stack's exposure, gain, and resolution."
        )
    if model == "Dwarf 3":
        return (
            "Fit the ND filter and fully retract the lens cylinder. "
            "These 10 frames use this stack's exposure, gain, and resolution. "
            "Keep the sensor within 8°C of the temperature you will shoot at. "
            "Retracting the cylinder clears alignment, so do this before calibration and GOTO."
        )
    return (
        "Close the lens cover. These 10 frames use this stack's exposure, gain, and resolution, "
        "near this session's temperature. Moving the lens to take darks clears the previous "
        "calibration, so calibrate again before the next GOTO."
    )


def dark_library_steps(model: str) -> str:
    """Cover steps for a dark set saved from the media library, not a stack."""
    if model == "Dwarf Mini":
        return (
            "Leave filters off and leave the scope where it is. "
            "The Mini retracts the barrel and uses its built-in dark shutter. "
            "These 10 frames are stored for this exposure, gain, and resolution."
        )
    if model == "Dwarf 3":
        return (
            "Fit the ND filter and fully retract the lens cylinder. "
            "These 10 frames are stored for this exposure, gain, and resolution. "
            "Keep the sensor within 8°C of the temperature you will shoot at. "
            "Retracting the cylinder clears alignment, so do this before calibration and GOTO."
        )
    return (
        "Close the lens cover. These 10 frames are stored for this exposure, gain, and resolution, "
        "near the sensor temperature now. Moving the lens to take darks clears the previous "
        "calibration, so calibrate again before the next GOTO."
    )


def dark_warning_summary(code: int) -> str:
    if int(code) == CODE_ASTRO_DARK_TEMP_MISMATCH:
        return "Stored darks were taken at a different sensor temperature."
    return "No matching darks for this exposure, gain, and resolution."


def dark_block_reason(*, wide: bool, gain: Any, exposure_ok: bool) -> str:
    if not dark_gain_allowed(gain, wide=wide):
        if not wide and _optional_int(gain) is not None:
            return "Tele darks need gain from 40 to 150. This stack is outside that range."
        return "Gain is not known yet, so darks cannot be sent."
    if not exposure_ok:
        return "The exposure is not known yet, so darks cannot be sent."
    return ""


def dark_resolution_label(bin_index: int) -> str:
    return "2K" if int(bin_index) == 1 else "4K"


def dark_capture_command(wide: bool) -> int:
    if wide:
        return CMD_ASTRO_START_CAPTURE_WIDE_RAW_DARK_WITH_PARAM
    return CMD_ASTRO_START_CAPTURE_RAW_DARK_WITH_PARAM


def build_dark_capture_message(exp_index: int, gain: int, bin_index: int, cap_size: int = DARK_FRAME_COUNT) -> Any:
    from dwarf_python_api.proto import astro_pb2

    message = astro_pb2.ReqCaptureDarkFrameWithParam()
    message.exp_index = int(exp_index)
    message.gain_index = int(gain)
    message.bin_index = int(bin_index)
    message.cap_size = int(cap_size)
    return message


def _dark_table_rows(table: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for option in getattr(table, "values", []) or []:
        name = str(option.get("name") or "").strip()
        if not name:
            continue
        try:
            index = int(option["index"])
        except (KeyError, TypeError, ValueError):
            continue
        rows.append({"name": name, "index": index})
    return rows


def dark_capture_choices(model_id: str, wide: bool) -> dict[str, list[dict[str, Any]]]:
    """Exposure, gain, and resolution rows the dark library can shoot on one lens.

    Tele gain stays inside 40–150. Wide darks keep the whole gain table, and
    the wide resolution is fixed by firmware so this list has no bin choice.
    """
    gains = _dark_table_rows(_gain_option_table(str(model_id or "2"), bool(wide)))
    if not wide:
        gains = [row for row in gains if dark_gain_allowed(row["name"], wide=False)]
    bins: list[dict[str, Any]] = []
    if not wide:
        bins = [{"name": "4K", "index": 0}, {"name": "2K", "index": 1}]
    return {
        "exposures": _dark_table_rows(_exposure_option_table(str(model_id or "2"), bool(wide))),
        "gains": gains,
        "bins": bins,
    }


def dark_library_media_item(camera: str, frame: dict[str, Any]) -> dict[str, Any]:
    """One stored dark set, shaped like a media tile."""
    lens = "wide" if str(camera) == "wide" else "tele"
    try:
        exp_index = int(frame.get("exp_index") or 0)
    except (TypeError, ValueError):
        exp_index = 0
    try:
        gain_index = int(frame.get("gain_index") or 0)
    except (TypeError, ValueError):
        gain_index = 0
    try:
        bin_index = int(frame.get("bin_index") or 0)
    except (TypeError, ValueError):
        bin_index = 0
    temperature = frame.get("temperature")
    temp = temperature if isinstance(temperature, int) else _optional_int(temperature)
    exp_name = str(frame.get("exp_name") or "").strip() or "—"
    gain_name = str(frame.get("gain_name") or "").strip() or str(gain_index)
    bin_label = dark_resolution_label(bin_index)
    raw_bin = str(frame.get("bin_name") or "").replace(" ", "").upper()
    if raw_bin in {"4K", "2K"}:
        bin_label = raw_bin
    temp_label = "—" if temp is None else f"{temp}°C"
    title = f"{exp_name}  ·  GAIN {gain_name}"
    subtitle = f"{'WIDE' if lens == 'wide' else 'TELE'}  ·  {bin_label}  ·  {temp_label}"
    temp_key = "na" if temp is None else str(temp)
    return {
        "id": f"{lens}:{exp_index}:{gain_index}:{bin_index}:{temp_key}",
        "kind": "dark",
        "source": "darks",
        "camera": lens,
        "target": title,
        "file_name": title,
        "subtitle": subtitle,
        "exp_index": exp_index,
        "gain_index": gain_index,
        "bin_index": bin_index,
        "exp_name": exp_name,
        "gain_name": gain_name,
        "bin_name": bin_label,
        "temperature": temp,
        "is_dir": False,
    }


def _dark_library_sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    seconds = exposure_seconds_from_text(str(item.get("exp_name") or "")) or 0
    gain = _optional_int(item.get("gain_name"))
    if gain is None:
        gain = _optional_int(item.get("gain_index")) or 0
    temp = item.get("temperature")
    return (
        1 if item.get("camera") == "wide" else 0,
        float(seconds),
        int(gain),
        int(item.get("bin_index") or 0),
        0 if temp is None else int(temp),
    )


def split_dark_delete_groups(frames: list[dict[str, Any]] | None) -> dict[str, list[dict[str, Any]]]:
    """Tele and wide deletes are different firmware commands."""
    groups: dict[str, list[dict[str, Any]]] = {"tele": [], "wide": []}
    for frame in frames or []:
        if not isinstance(frame, dict):
            continue
        lens = "wide" if str(frame.get("camera") or "") == "wide" else "tele"
        groups[lens].append(frame)
    return groups


def build_dark_delete_message(frames: list[dict[str, Any]]) -> Any:
    """ReqDelDarkFrameList for one lens. Temperature 0 means the row had none."""
    from dwarf_python_api.proto import astro_pb2

    message = astro_pb2.ReqDelDarkFrameList()
    for frame in frames:
        item = message.dark_list.add()
        item.exp_index = int(frame.get("exp_index") or 0)
        item.gain_index = int(frame.get("gain_index") or 0)
        item.bin_index = int(frame.get("bin_index") or 0)
        temp = frame.get("temperature")
        number = temp if isinstance(temp, int) else _optional_int(temp)
        item.temp_value = 0 if number is None else int(number)
    return message


def _begin_dark_prompt_run(prompt: bool, timeout_s: float = 0) -> None:
    """Arm or skip the dark modal for this stack, and forget the last answer."""
    global _prompt_darks, _dark_run_choice, _dark_prompt_timeout_s
    _prompt_darks = bool(prompt)
    _dark_run_choice = None
    try:
        limit = float(timeout_s or 0)
    except (TypeError, ValueError):
        limit = 0.0
    _dark_prompt_timeout_s = limit if _prompt_darks and limit > 0 else 0.0


def _clear_stack_exposure() -> None:
    """HUD and live-mosaic stacks read exposure and gain from telemetry."""
    global _stack_exposure_name, _stack_gain
    _stack_exposure_name = ""
    _stack_gain = None


def _remember_bin_index(value: Any) -> None:
    global _stack_bin_index
    number = _optional_int(value)
    if number is None:
        return
    _stack_bin_index = number


def _remember_stack_settings(camera: dict[str, Any]) -> None:
    """Keep the settings just sent, in case the notify has not arrived yet."""
    global _stack_exposure_name, _stack_gain, _stack_bin_index
    _stack_exposure_name = firmware_exposure_name(camera.get("exposure_seconds"))
    _stack_gain = _optional_int(camera.get("gain"))
    _stack_bin_index = firmware_binning(camera.get("binning"))


def accept_dark_prompt_reply(token: int, choice: str) -> bool:
    """Record a HUD answer. Called on the stdin thread, not the command thread."""
    global _dark_choice
    text = str(choice or "").strip().lower()
    if text not in {"capture", "continue", "cancel"}:
        return False
    with _dark_lock:
        if int(token) != _dark_token or _dark_token == 0:
            return False
        _dark_choice = text
        _dark_prompt.set()
    return True


def _format_sensor_temp(value: Any) -> str:
    number = _optional_int(value)
    if number is None:
        return "—"
    return f"{number}°C"


def _dark_capture_settings(wide: bool) -> dict[str, Any]:
    snap = _tap.snapshot() if _tap is not None else {}
    if _stack_exposure_name:
        exposure = _stack_exposure_name
    elif wide:
        exposure = str(snap.get("astro_wide_exposure_text") or snap.get("wide_exposure_text") or "")
    else:
        exposure = str(snap.get("astro_exposure_text") or snap.get("exposure_text") or "")
    if _stack_gain is not None:
        gain = _stack_gain
    elif wide:
        gain = snap.get("astro_wide_gain")
        if gain in (None, "", "—"):
            gain = snap.get("wide_gain")
    else:
        gain = snap.get("astro_gain")
        if gain in (None, "", "—"):
            gain = snap.get("gain")
    temp = snap.get("cmos_wide_c") if wide else snap.get("cmos_tele_c")
    if temp in (None, "", "—"):
        temp = snap.get("temperature_c")
    model = str(_device.get("model") or "")
    model_id = _MODEL_IDS.get(model, "2")
    gain_value = _optional_int(gain)
    exp_index = dark_exposure_index(str(exposure or ""), model_id, wide)
    gain_index = dark_gain_index(gain_value, model_id, wide)
    exposure_ok = exp_index is not None
    gain_ok = dark_gain_allowed(gain_value, wide=wide) and gain_index is not None
    return {
        "wide": wide,
        "model": model or "Dwarf II",
        "exposure": str(exposure or ""),
        "gain": gain_value,
        "gain_index": gain_index,
        "exp_index": exp_index,
        "bin_index": int(_stack_bin_index),
        "temperature": _format_sensor_temp(temp),
        "exposure_ok": exposure_ok,
        "gain_ok": gain_ok,
        "block_reason": dark_block_reason(wide=wide, gain=gain_value, exposure_ok=exposure_ok),
    }


def _emit_dark_prompt(
    phase: str,
    token: int,
    code: int,
    settings: dict[str, Any],
    error: str = "",
    *,
    done: int = 0,
    elapsed_s: int = 0,
    frame_s: int = 0,
    timeout_s: int = 0,
) -> None:
    gain = settings.get("gain")
    emit({
        "event": "dark_prompt",
        "phase": phase,
        "token": int(token),
        "kind": "mismatch" if int(code) == CODE_ASTRO_DARK_TEMP_MISMATCH else "missing",
        "heading": "DARK TEMPERATURE" if int(code) == CODE_ASTRO_DARK_TEMP_MISMATCH else "DARK FRAMES",
        "summary": dark_warning_summary(code),
        "steps": str(settings.get("steps") or dark_frame_steps(str(settings.get("model") or ""))),
        "library": bool(settings.get("library")),
        "camera": "WIDE" if settings.get("wide") else "TELE",
        "exposure": str(settings.get("exposure") or "—"),
        "gain": "—" if gain is None else str(gain),
        "resolution": dark_resolution_label(int(settings.get("bin_index") or 0)),
        "temperature": str(settings.get("temperature") or "—"),
        "frames": DARK_FRAME_COUNT,
        "done": int(done),
        "elapsed_s": int(elapsed_s),
        "frame_s": int(frame_s),
        "gain_ok": bool(settings.get("gain_ok")),
        "exposure_ok": bool(settings.get("exposure_ok")),
        "block_reason": str(settings.get("block_reason") or ""),
        "error": str(error or ""),
        "timeout_s": int(timeout_s or 0),
    })


def _close_dark_prompt(token: int) -> None:
    _emit_dark_prompt("closed", token, CODE_ASTRO_DARK_NOT_FOUND, {"wide": False, "model": "", "gain_ok": False, "exposure_ok": False})


def _next_dark_token() -> int:
    global _dark_token, _dark_choice
    with _dark_lock:
        _dark_token += 1
        token = _dark_token
        _dark_choice = None
        _dark_prompt.clear()
    return token


def _wait_dark_choice(token: int, timeout_s: float = 0) -> str:
    global _dark_choice
    deadline = None
    try:
        limit = float(timeout_s or 0)
    except (TypeError, ValueError):
        limit = 0.0
    if limit > 0:
        deadline = time.monotonic() + limit
    while True:
        if _dark_prompt.wait(0.25):
            with _dark_lock:
                if _dark_token != token:
                    return "cancel"
                choice = _dark_choice or "cancel"
                _dark_choice = None
                _dark_prompt.clear()
            return choice
        if _stop.is_set():
            return "stopped"
        if deadline is not None and time.monotonic() >= deadline:
            return "timeout"


def _dark_cancel_requested(token: int) -> bool:
    global _dark_choice
    if _stop.is_set():
        return False
    with _dark_lock:
        if _dark_token != token or _dark_choice != "cancel":
            return False
        _dark_choice = None
        _dark_prompt.clear()
        return True


def _stop_dark_capture(wide: bool) -> None:
    """Tell the telescope to leave the dark exposure.

    The with-param stop matches the command that started the run. The plain
    tele stop is sent as well because a DWARF 3 wide run has kept exposing
    after 11026 alone.
    """
    try:
        from dwarf_python_api.proto import astro_pb2
    except Exception as exc:
        log(f"Stop dark frames skipped: {exc}", "warning")
        return
    commands: list[tuple[Any, int]] = []
    param = getattr(astro_pb2, "ReqStopCaptureDarkFrameWithParam", None)
    if param is not None:
        commands.append((
            param,
            CMD_ASTRO_STOP_CAPTURE_WIDE_RAW_DARK_WITH_PARAM
            if wide
            else CMD_ASTRO_STOP_CAPTURE_RAW_DARK_WITH_PARAM,
        ))
    plain = getattr(astro_pb2, "ReqStopCaptureDarkFrame", None)
    if plain is not None:
        commands.append((plain, CMD_ASTRO_STOP_CAPTURE_RAW_DARK))
    if not commands:
        log("Stop dark frames skipped: no stop message in this SDK", "warning")
        return
    for factory, command in commands:
        try:
            sent = send_without_response(factory(), command, _MODULE_ASTRO)
        except Exception as exc:
            log(f"Stop dark frames skipped ({command}): {exc}", "warning")
            continue
        if sent:
            log(f"Stop dark frames sent ({command})", "notice")
        else:
            log(f"Stop dark frames was not sent ({command})", "warning")


def _wait_dark_capture_idle(wide: bool, frame_s: float) -> None:
    """Stay on cancel until the open dark exposure has stopped notifying."""
    if _tap is None:
        return
    snap = _tap.snapshot()
    mark = float(snap.get("exposure_progress_at") or 0)
    if not mark and str(snap.get("dark_state") or "") != "running":
        return
    deadline = time.monotonic() + min(20.0, max(3.0, float(frame_s) + 2.0))
    while time.monotonic() < deadline:
        if _stop.is_set():
            return
        snap = _tap.snapshot()
        progress_at = float(snap.get("exposure_progress_at") or 0)
        if progress_at > mark:
            mark = progress_at
            _stop_dark_capture(wide)
        state = str(snap.get("dark_state") or "")
        # 15288 is once per frame, so a couple of quiet seconds still means
        # the shutter is open. Wait out this exposure unless state says it stopped.
        if state in ("stopped", "idle") and mark and (time.monotonic() - mark) >= 2.0:
            return
        if mark and (time.monotonic() - mark) >= float(frame_s):
            return
        time.sleep(0.25)
    log("Dark frames were still running after stop", "warning")


def _tapped_dark_code(command: int, since: float) -> int | None:
    if _tap is None:
        return None
    code = _tap.response_after(command, since)
    if code in _CAPTURE_DARK_WARNINGS:
        return code
    return None


def _sensor_celsius(value: Any) -> int | None:
    text = str(value or "").replace("°C", "").replace("°", "").strip()
    return _optional_int(text)


def _dark_gain_matches(frame: dict[str, Any], settings: dict[str, Any]) -> bool:
    """True when this library row is the stack's gain.

    Firmware publishes the displayed gain in gain_name and the table index
    in gain_index. A row with no name still matches that table index.
    """
    gain = _optional_int(settings.get("gain"))
    if gain is None:
        return False
    name = str(frame.get("gain_name") or "").strip()
    if name:
        return name == str(gain)
    stored = _optional_int(frame.get("gain_index"))
    table_index = _optional_int(settings.get("gain_index"))
    return stored is not None and table_index is not None and stored == table_index


def dark_library_status(frames: list[dict[str, Any]], settings: dict[str, Any]) -> str:
    """'match', 'mismatch', or 'missing' for this stack's exposure, gain, and binning."""
    exp_index = settings.get("exp_index")
    bin_index = int(settings.get("bin_index") or 0)
    current = _sensor_celsius(settings.get("temperature"))
    mismatch = False
    for frame in frames:
        if int(frame.get("exp_index") or -1) != exp_index:
            continue
        if not _dark_gain_matches(frame, settings):
            continue
        if int(frame.get("bin_index") or 0) != bin_index:
            continue
        stored = frame.get("temperature")
        stored_c = stored if isinstance(stored, int) else _optional_int(stored)
        if stored_c is None or current is None or abs(stored_c - current) <= DARK_TEMP_MATCH_C:
            return "match"
        mismatch = True
    return "mismatch" if mismatch else "missing"


def _query_dark_library(wide: bool) -> list[dict[str, Any]] | None:
    """Stored darks for this lens, or None when the telescope does not answer."""
    if _tap is None:
        return None
    try:
        from dwarf_python_api.proto import astro_pb2
    except Exception:
        return None
    command = CMD_ASTRO_GET_WIDE_DARK_FRAME_LIST if wide else CMD_ASTRO_GET_DARK_FRAME_LIST
    since = time.monotonic()
    if not send_without_response(astro_pb2.ReqGetDarkFrameList(), command, _MODULE_ASTRO):
        return None
    deadline = time.monotonic() + _DARK_LIBRARY_WAIT_S
    while time.monotonic() < deadline:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        status, frames = _tap.dark_library_after(command, since)
        if status == "ready":
            return frames
        if status == "failed":
            return None
        time.sleep(0.1)
    log("Dark-frame library did not answer; the stack will check again at capture", "debug")
    return None


def dark_library_list(include_wide: bool = True) -> dict[str, Any]:
    """Tele darks, plus wide when this model has that camera."""
    tele = _query_dark_library(False)
    wide: list[dict[str, Any]] | None = _query_dark_library(True) if include_wide else []
    if tele is None and (not include_wide or wide is None):
        return {"ok": False, "error": "The telescope did not return its dark library", "frames": []}
    notes: list[str] = []
    if tele is None:
        notes.append("Tele dark library did not answer")
        tele = []
    if include_wide and wide is None:
        notes.append("Wide dark library did not answer")
        wide = []
    items = [dark_library_media_item("tele", row) for row in tele or []]
    items.extend(dark_library_media_item("wide", row) for row in wide or [])
    items.sort(key=_dark_library_sort_key)
    return {"ok": True, "frames": items, "status": " · ".join(notes)}


def _delete_dark_group(wide: bool, frames: list[dict[str, Any]]) -> str:
    """Send one lens delete and wait for its reply code. Empty string means it landed."""
    if _tap is None or not frames:
        return "Dark frames could not be deleted"
    command = CMD_ASTRO_DEL_WIDE_DARK_FRAME_LIST if wide else CMD_ASTRO_DEL_DARK_FRAME_LIST
    try:
        message = build_dark_delete_message(frames)
    except Exception as exc:
        return f"Could not build the dark delete: {exc}"
    since = time.monotonic()
    if not send_without_response(message, command, _MODULE_ASTRO):
        return "Dark frames could not be deleted"
    deadline = time.monotonic() + _DARK_LIBRARY_WAIT_S
    while time.monotonic() < deadline:
        if _stop.is_set() and _session_active.is_set():
            raise InterruptedError("Session stopped")
        code = _tap.response_after(command, since)
        if code == 0:
            return ""
        if code is not None:
            return f"Dark frames were not deleted ({_error_name(code)})"
        time.sleep(0.1)
    return "The telescope did not confirm the dark delete"


def dark_library_delete(frames: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Delete the selected tele and wide sets. Each lens is its own command."""
    groups = split_dark_delete_groups(frames)
    if not groups["tele"] and not groups["wide"]:
        return {"ok": False, "error": "Nothing to delete", "deleted": 0}
    errors: list[str] = []
    deleted = 0
    for wide, rows in ((False, groups["tele"]), (True, groups["wide"])):
        if not rows:
            continue
        error = _delete_dark_group(wide, rows)
        if error:
            errors.append(error)
        else:
            deleted += len(rows)
    if errors and deleted == 0:
        return {"ok": False, "error": errors[0], "deleted": 0}
    return {"ok": not errors, "error": " · ".join(errors), "deleted": deleted}


def dark_library_capture_settings(camera: str, exposure: str, gain: Any, bin_index: int) -> dict[str, Any]:
    """Settings for a library shoot. Wide binning is fixed; Mini has no wide camera."""
    wide = str(camera or "") == "wide"
    model = str(_device.get("model") or "") or "Dwarf II"
    model_id = _MODEL_IDS.get(model, "2")
    gain_value = _optional_int(gain)
    exp_index = dark_exposure_index(str(exposure or ""), model_id, wide)
    gain_index = dark_gain_index(gain_value, model_id, wide)
    bin_value = 1 if wide else (1 if int(bin_index) == 1 else 0)
    exposure_ok = exp_index is not None
    gain_ok = dark_gain_allowed(gain_value, wide=wide) and gain_index is not None
    snap = _tap.snapshot() if _tap is not None else {}
    temp = snap.get("cmos_wide_c") if wide else snap.get("cmos_tele_c")
    if temp in (None, "", "—"):
        temp = snap.get("temperature_c")
    if model == "Dwarf Mini" and wide:
        reason = "DWARF Mini has no wide camera."
        gain_ok = False
    elif not wide and gain_value is not None and not dark_gain_allowed(gain_value, wide=False):
        reason = "Tele darks need gain from 40 to 150."
    else:
        reason = dark_block_reason(wide=wide, gain=gain_value, exposure_ok=exposure_ok)
    return {
        "wide": wide,
        "model": model,
        "exposure": str(exposure or ""),
        "gain": gain_value,
        "gain_index": gain_index,
        "exp_index": exp_index,
        "bin_index": bin_value,
        "temperature": _format_sensor_temp(temp),
        "exposure_ok": exposure_ok,
        "gain_ok": gain_ok,
        "block_reason": reason,
        "library": True,
        "steps": dark_library_steps(model),
    }


def dark_library_capture(camera: str, exposure: str, gain: Any, bin_index: int) -> dict[str, Any]:
    """Shoot one 10-frame set and store it in the dark library."""
    if _session_active.is_set():
        return {"ok": False, "error": "A session is running. Stop it before taking darks."}
    snap = _tap.snapshot() if _tap is not None else {}
    if _capture_running(snap) or str(snap.get("dark_state") or "") == "running":
        return {"ok": False, "error": "The telescope is capturing. Wait until it finishes."}
    settings = dark_library_capture_settings(camera, exposure, gain, bin_index)
    if not settings.get("gain_ok") or not settings.get("exposure_ok"):
        return {"ok": False, "error": str(settings.get("block_reason") or "Darks cannot be taken for these settings")}
    token = _next_dark_token()
    _emit_dark_prompt("capturing", token, CODE_ASTRO_DARK_NOT_FOUND, settings)
    try:
        result = _take_dark_frames("Dark library", bool(settings.get("wide")), settings, token)
    finally:
        _close_dark_prompt(token)
    if result == "":
        return {"ok": True, "error": ""}
    if result in {"cancel", "stopped"}:
        return {"ok": False, "cancelled": True, "error": ""}
    return {"ok": False, "error": str(result)}


def _offer_darks_before_alignment(name: str, *, wide: bool) -> None:
    """Ask for missing darks before calibration or GOTO moves the telescope.

    Taking DWARF 3 darks retracts the lens cylinder, which clears alignment.
    A prompted run checks the library first and only opens the dialog when
    this exposure, gain, and resolution are absent or too warm or cold.
    """
    if not _prompt_darks or _dark_run_choice == "continue":
        return
    settings = _dark_capture_settings(wide)
    if not settings.get("gain_ok") or not settings.get("exposure_ok"):
        return
    frames = _query_dark_library(wide)
    if frames is None:
        return
    status = dark_library_status(frames, settings)
    if status == "match":
        log(f"{name}: matching dark frames are already on the telescope", "notice")
        return
    code = CODE_ASTRO_DARK_TEMP_MISMATCH if status == "mismatch" else CODE_ASTRO_DARK_NOT_FOUND
    _handle_missing_darks(name, code, wide=wide)


def _offer_darks_before_manual_alignment(name: str) -> None:
    """HUD calibrate / track / polar. An unattended session does not ask."""
    global _prompt_darks, _dark_run_choice, _dark_prompt_timeout_s
    if _session_active.is_set():
        return
    # stop_all used to leave _stop set after the session was already gone.
    # The dark-library check treats that latch as "Session stopped", so
    # calibrate, polar, polar pos, and track never reach the telescope.
    _stop.clear()
    if _dark_run_choice == "continue":
        return
    # A cancelled stack must not fail the next calibrate, polar, or track.
    if _dark_run_choice == "cancel":
        _dark_run_choice = None
    saved = _prompt_darks
    saved_timeout = _dark_prompt_timeout_s
    _prompt_darks = True
    _dark_prompt_timeout_s = _DARK_PROMPT_LIMIT_S
    try:
        wide = str(_device.get("camera") or "") == "wide"
        _offer_darks_before_alignment(name, wide=wide)
    finally:
        _prompt_darks = saved
        _dark_prompt_timeout_s = saved_timeout


def _release_engine_for_darks(name: str) -> None:
    """Stop tracking so a dark run can be stored as a calibration set.

    A stack that is already aligned is still tracking when the missing-dark
    warning arrives. Dark frames written in that state show up on the camera
    but are not the set the next stack looks up, so the prompt comes back.
    """
    snapshot = _tap.snapshot() if _tap is not None else {}
    tracking = snapshot.get("tracking_state") == "running" or _goto_busy(snapshot)
    capturing = _capture_running(snapshot)
    if not tracking and not capturing:
        return
    log(f"{name}: stopping tracking so dark frames can be saved", "notice")
    try:
        sdk_call("stop_goto")
    except Exception as exc:
        log(f"Stop tracking before darks skipped: {exc}", "warning")
    if capturing:
        try:
            sdk_call("stop_astro")
        except Exception as exc:
            log(f"Stop capture before darks skipped: {exc}", "debug")
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        snapshot = _tap.snapshot() if _tap is not None else {}
        if snapshot.get("tracking_state") != "running" and not _goto_busy(snapshot) and not _capture_running(snapshot):
            return
        time.sleep(0.25)
    log(f"{name}: telescope still busy; starting dark frames anyway", "warning")


def _take_dark_frames(name: str, wide: bool, settings: dict[str, Any], token: int, code: int = CODE_ASTRO_DARK_NOT_FOUND) -> str:
    """Return '' when darks finish, 'cancel', 'stopped', or an error to show.

    The command is fire-and-forget. The installed SDK never queues a reply
    for 11021/11025, and its 150 s wait uses code -5, the same number as
    WS_DEVICE_NOT_ACTIVATED. Completion is the dark-state notification.
    """
    if not settings.get("gain_ok") or not settings.get("exposure_ok"):
        return str(settings.get("block_reason") or "Darks cannot be taken for these settings")
    try:
        message = build_dark_capture_message(
            int(settings["exp_index"]),
            int(settings["gain_index"]),
            int(settings["bin_index"]),
        )
    except Exception as exc:
        return f"Could not build the dark-frame request: {exc}"
    command = dark_capture_command(wide)
    since = time.monotonic()
    log(f"{name}: taking {DARK_FRAME_COUNT} dark frames", "notice")
    try:
        _release_engine_for_darks(name)
        sent = send_without_response(message, command, _MODULE_ASTRO)
    except InterruptedError:
        _stop_dark_capture(wide)
        return "stopped"
    if not sent:
        return "Dark frames could not be sent"
    if _stop.is_set():
        _stop_dark_capture(wide)
        return "stopped"
    if _dark_cancel_requested(token):
        _stop_dark_capture(wide)
        _wait_dark_capture_idle(wide, exposure_seconds_from_text(settings.get("exposure")) or 15.0)
        return "cancel"
    seconds = exposure_seconds_from_text(settings.get("exposure")) or 30.0
    limit = max(90.0, float(seconds) * DARK_FRAME_COUNT + 120.0)
    opened = _tap.snapshot() if _tap is not None else {}
    progress_mark = float(opened.get("exposure_progress_at") or 0)
    last_progress = progress_mark
    frames_seen = 0
    started = time.monotonic()
    seen = False
    state_seen = False
    frame_s = max(1, int(round(float(seconds))))
    reported = (-1, -1)
    while True:
        if _stop.is_set():
            _stop_dark_capture(wide)
            return "stopped"
        if _dark_cancel_requested(token):
            _stop_dark_capture(wide)
            _wait_dark_capture_idle(wide, frame_s)
            return "cancel"
        snap = _tap.snapshot() if _tap is not None else {}
        state = str(snap.get("dark_state") or "")
        progress_at = float(snap.get("exposure_progress_at") or 0)
        if progress_at > last_progress:
            last_progress = progress_at
            frames_seen += 1
            seen = True
        if state == "running":
            seen = True
            state_seen = True
        elif state_seen and state in ("stopped", "idle"):
            return ""
        now = time.monotonic()
        elapsed = now - started
        if (
            frames_seen >= DARK_FRAME_COUNT
            and last_progress > progress_mark
            and (now - last_progress) >= float(seconds) + _DARK_FRAME_QUIET_S
        ):
            return ""
        elapsed_s = 0
        if frames_seen and last_progress > 0:
            try:
                reported_elapsed = int(float(snap.get("exposure_elapsed_s") or 0))
            except (TypeError, ValueError):
                reported_elapsed = 0
            # 15288 arrives once per frame and exposured_time stays 0, so the
            # open shutter is the time since that packet. Show the second now
            # in progress, 1 through frame_s, rather than the completed seconds.
            since_packet = int(now - last_progress) if now >= last_progress else 0
            clock = min(frame_s, since_packet + 1)
            elapsed_s = max(0, min(frame_s, max(reported_elapsed, clock)))
        stamp = (frames_seen, elapsed_s)
        if stamp != reported:
            reported = stamp
            _emit_dark_prompt(
                "capturing", token, code, settings,
                done=min(frames_seen, DARK_FRAME_COUNT), elapsed_s=elapsed_s, frame_s=frame_s,
            )
        # -5 is WS_DEVICE_NOT_ACTIVATED and also the SDK socket timeout.
        # A dark run that is already writing frames must not be cancelled
        # for it; the state notification is what says the set was saved.
        # Keep this reply off `code`: that value is the warning shown in
        # the prompt, and a missing reply is None.
        if not seen and elapsed >= _DARK_REFUSAL_GRACE_S and _tap is not None:
            reply = _tap.response_after(command, since)
            if reply not in (None, 0, -5):
                _stop_dark_capture(wide)
                return f"Dark frames were refused: {_error_name(reply)}"
        if not seen and elapsed >= _DARK_START_TIMEOUT_S:
            _stop_dark_capture(wide)
            reply = _tap.response_after(command, since) if _tap is not None else None
            if reply not in (None, 0):
                return f"Dark frames were refused: {_error_name(reply)}"
            return "Dark frames did not start"
        if elapsed >= limit:
            _stop_dark_capture(wide)
            return "Dark frames did not finish"
        time.sleep(0.25)


def _matching_stored_dark(wide: bool) -> dict[str, Any] | None:
    """The library row for this shutter, or None when the telescope has no match.

    Track and calibrate already trust this list. Stack start used to ignore it
    and open the create-darks dialog on the capture reply alone.
    """
    settings = _dark_capture_settings(wide)
    if not settings.get("gain_ok") or not settings.get("exposure_ok"):
        return None
    frames = _query_dark_library(wide)
    if not frames or dark_library_status(frames, settings) != "match":
        return None
    listed = ", ".join(
        f"exp {frame.get('exp_index')} gain {frame.get('gain_name') or frame.get('gain_index')} "
        f"bin {frame.get('bin_index')} {frame.get('temperature')}C"
        for frame in frames
    )
    log(f"Stored dark library: {listed}", "debug")
    return settings


def _reassert_stack_camera(wide: bool) -> None:
    """Write the stack shutter again so the capture check cannot keep a stale preset."""
    global _force_camera_write
    settings = _dark_capture_settings(wide)
    camera = "wide" if wide else "tele"
    model_id = _MODEL_IDS.get(str(_device.get("model") or ""), "2")
    exposure = str(settings.get("exposure") or "")
    gain = settings.get("gain")
    bin_index = int(settings.get("bin_index") or 0)
    log(
        f"Rewriting {camera} exposure {exposure}, gain {gain}, bin {bin_index} before the dark check",
        "notice",
    )
    _force_camera_write = True
    try:
        if exposure:
            sdk_call("set_exposure", exposure, model_id, camera)
        if gain is not None:
            sdk_call("set_gain", int(gain), camera)
        sdk_call("set_binning", bin_index)
    finally:
        _force_camera_write = False


def _handle_missing_darks(name: str, code: int, *, wide: bool) -> str:
    """Return 'continue', 'retry', or 'stored'. Cancel and stop raise."""
    global _dark_run_choice
    detail = _CAPTURE_DARK_WARNINGS.get(code, _CAPTURE_DARK_WARNINGS[CODE_ASTRO_DARK_NOT_FOUND])
    if _dark_run_choice == "continue" or not _prompt_darks:
        log(f"{name}: {detail} ({_error_name(code)})", "warning")
        return "continue"
    stored = _matching_stored_dark(wide)
    if stored is not None:
        log(
            f"{name}: matching dark frames are already on the telescope "
            f"({stored.get('exposure')}s, gain {stored.get('gain')}, "
            f"{dark_resolution_label(int(stored.get('bin_index') or 0))}, {stored.get('temperature')}); "
            f"not asking to create them ({_error_name(code)})",
            "notice",
        )
        return "stored"
    log(f"{name}: {detail} ({_error_name(code)})", "warning")
    if _dark_run_choice == "cancel":
        raise RuntimeError(f"{name} cancelled: matching dark frames were not taken")
    error = ""
    while True:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        settings = _dark_capture_settings(wide)
        token = _next_dark_token()
        limit = _dark_prompt_timeout_s if _dark_prompt_timeout_s > 0 else 0
        _emit_dark_prompt("ask", token, code, settings, error, timeout_s=int(limit or 0))
        choice = _wait_dark_choice(token, limit)
        if choice == "stopped" or _stop.is_set():
            _close_dark_prompt(token)
            raise InterruptedError("Session stopped")
        if choice in {"continue", "timeout"}:
            _dark_run_choice = "continue"
            if choice == "timeout":
                waited = int(limit) if limit else 0
                log(f"{name}: dark prompt timed out after {waited}s; continuing without dark frames", "notice")
                _emit_dark_prompt("timeout", token, code, settings)
            else:
                _close_dark_prompt(token)
            return "continue"
        if choice != "capture":
            _dark_run_choice = "cancel"
            _close_dark_prompt(token)
            raise RuntimeError(f"{name} cancelled: matching dark frames were not taken")
        _emit_dark_prompt("capturing", token, code, settings)
        try:
            result = _take_dark_frames(name, wide, settings, token, code)
        except Exception:
            _close_dark_prompt(token)
            raise
        if result == "stopped":
            _close_dark_prompt(token)
            raise InterruptedError("Session stopped")
        if result == "cancel":
            _dark_run_choice = "cancel"
            _close_dark_prompt(token)
            raise RuntimeError(f"{name} cancelled: matching dark frames were not taken")
        if result:
            log(f"{name}: {result}", "warning")
            error = result
            continue
        _close_dark_prompt(token)
        return "retry"


def _after_dark_warning(name: str, code: int, *, wide: bool) -> str:
    """'started' after continue-shooting, 'retry' after darks, 'stored', or 'force'."""
    action = _handle_missing_darks(name, code, wide=wide)
    if action == "stored":
        return "stored"
    if action == "retry":
        _clear_sdk_continue()
        return "retry"
    if _continue_shooting(name):
        _clear_sdk_continue()
        _mark_capture_started()
        return "started"
    _clear_sdk_continue()
    return "force"


def _start_capture(name: str, operation: str, args: list[Any]) -> None:
    """Start tele/wide/mosaic stacking, surfacing the real firmware reply.

    - Engine busy (GOTO/calibration still winding down): wait and retry.
    - Tele camera closed after GO LIVE or a finished stack: open it and retry.
    - Missing or mismatched darks: ask when a person started the stack, then
      take darks or continue shooting. A set the library already has is not
      asked for again. A schedule run asks once and times out into
      continue-shooting; later sessions in that run do not ask.
    - Anything else: fail with the decoded error name and code.
    """
    command = _CAPTURE_STARTS[operation]
    label = name
    deadline = time.monotonic() + _CAPTURE_BUSY_TIMEOUT_S
    force_start = False
    camera_retried = False
    dark_reasserted = False

    def _refuse_stored_darks(outcome: str, wide_camera: bool) -> str:
        nonlocal dark_reasserted
        if outcome != "stored":
            return outcome
        if dark_reasserted:
            raise RuntimeError(
                f"{name} failed: matching dark frames are already on the telescope, "
                "but the capture check refused them"
            )
        dark_reasserted = True
        _reassert_stack_camera(wide_camera)
        _clear_sdk_continue()
        return "retry"

    _reset_session_capture()
    while True:
        since = time.monotonic()
        if _tap is not None:
            _tap.release_capture_progress()
        message = _capture_request(operation, args, force_start)
        try:
            result = _send_request(operation, message, command, _MODULE_ASTRO, label)
        except RuntimeError as exc:
            if _camera_closed_error(exc) and not camera_retried:
                camera_retried = True
                log(f"{name}: tele camera was closed; opening it and retrying", "warning")
                _reopen_astro_camera()
                continue
            raise
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        # connect_socket returns the reply code (0 = accepted) or False; never
        # compare with == 0 directly because False == 0 in Python.
        code = result if isinstance(result, int) and not isinstance(result, bool) else None
        wide = operation == "wide_astro"
        if result is True or code == 0:
            if _sdk_needs_continue() and not force_start:
                warning = _tapped_dark_code(command, since) or CODE_ASTRO_DARK_NOT_FOUND
                outcome = _refuse_stored_darks(_after_dark_warning(name, warning, wide=wide), wide)
                if outcome == "started":
                    return
                if outcome == "retry":
                    continue
                log(f"{name}: retrying with a forced start", "warning")
                force_start = True
                label = f"{name} (forced)"
                continue
            _mark_capture_started()
            return
        if code is None and _tap is not None:
            code = _tap.response_after(command, since)
            if code == 0:
                # Accepted, but the SDK gave up before the running notification.
                if _capture_running(_tap.snapshot()):
                    if _sdk_needs_continue() and not force_start:
                        warning = _tapped_dark_code(command, since) or CODE_ASTRO_DARK_NOT_FOUND
                        outcome = _refuse_stored_darks(_after_dark_warning(name, warning, wide=wide), wide)
                        if outcome == "started":
                            return
                        if outcome == "retry":
                            continue
                        log(f"{name}: retrying with a forced start", "warning")
                        force_start = True
                        label = f"{name} (forced)"
                        continue
                    _mark_capture_started()
                    return
                raise RuntimeError(f"{name} failed: the telescope accepted the request but never started capturing")
        if code is None:
            raise RuntimeError(f"{name} failed: no reply from the telescope")
        if code == CODE_CAMERA_TELE_CLOSED and not camera_retried:
            camera_retried = True
            log(f"{name}: tele camera was closed; opening it and retrying", "warning")
            _reopen_astro_camera()
            continue
        if code in _CAPTURE_BUSY_CODES:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{name} failed: {_error_name(code)}")
            log(f"{name}: astro engine still busy ({_error_name(code)}); retrying in {int(_CAPTURE_BUSY_RETRY_S)} s", "warning")
            _reset_session_capture()
            if _stop.wait(_CAPTURE_BUSY_RETRY_S):
                raise InterruptedError("Session stopped")
            continue
        if code in _CAPTURE_DARK_WARNINGS and not force_start:
            outcome = _refuse_stored_darks(_after_dark_warning(name, code, wide=wide), wide)
            if outcome == "started":
                return
            if outcome == "retry":
                continue
            log(f"{name}: retrying with a forced start", "warning")
            force_start = True
            label = f"{name} (forced)"
            continue
        if code in {CODE_ASTRO_NEED_GOTO, CODE_ASTRO_NEED_GOTO_DSO}:
            raise RuntimeError("Track a target first, then start the stack")
        raise RuntimeError(f"{name} failed: {_error_name(code)}")


def run_session(session: dict[str, Any], prompt_darks: bool = False, dark_timeout_s: float = 0) -> bool:
    global _session_phase, _stop_phase, _dark_run_choice, _dark_prompt_timeout_s
    _begin_dark_prompt_run(prompt_darks, dark_timeout_s)
    _stop.clear()
    _session_active.set()
    _session_phase = None
    v3_model = _device.get("model") in ("Dwarf 3", "Dwarf Mini")
    completed = False

    def step(name: str, operation: str | None = None, *args: Any, wait_seconds: float = 0) -> None:
        global _session_phase
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        emit({
            "event": "progress",
            "session_id": session["id"],
            "step": name,
            "wait_seconds": wait_seconds,
        })
        if not operation:
            return
        _session_phase = operation
        started = time.monotonic()
        if operation in _CAPTURE_STARTS:
            _start_capture(name, operation, list(args))
            return
        if operation in ("wait_astro", "wait_astro_resume", "wait_wide", "wait_wide_resume"):
            wide = operation in ("wait_wide", "wait_wide_resume")
            firmware_mosaic = _firmware_mosaic(session)
            if _tap is None:
                sdk_op = "wait_wide_resume" if operation == "wait_wide_resume" else (
                    "wait_astro_resume" if operation == "wait_astro_resume" else (
                        "wait_wide" if wide else "wait_astro"
                    )
                )
                if operation.endswith("_resume"):
                    _arm_sdk_capture_rejoin(wide=wide)
                if sdk_call(sdk_op) is False:
                    raise RuntimeError(f"{name} failed")
                return
            if operation.endswith("_resume"):
                _arm_sdk_capture_rejoin(wide=wide)
            _wait_for_capture_end(
                on_progress=lambda text: step(text),
                name=name.split(" · ")[0],
                mosaic=firmware_mosaic and not wide,
                mosaic_panes=_mosaic_pane_count(session),
            )
            if _stop.is_set():
                raise InterruptedError("Session stopped")
            return
        if sdk_call(operation, *args) is False:
            if _stop.is_set():
                raise InterruptedError("Session stopped")
            raise RuntimeError(f"{name} failed")
        if v3_model and operation in _V3_OPERATION_WAITS:
            _await_operation(name, operation, started)

    try:
        completed = _run_session_steps(session, step)
        return completed
    finally:
        leftover = not completed and not _stop.is_set()
        phase = _session_phase
        _session_active.clear()
        _session_phase = None
        if not completed and _dark_token:
            _close_dark_prompt(_dark_token)
        if not completed:
            _dark_run_choice = None
        _dark_prompt_timeout_s = 0
        if leftover:
            _stop_phase = phase
            try:
                log("Stopping leftover telescope activity after session ended", "warning")
                stop_all(include_motors=False)
            except Exception as exc:
                log(f"Could not stop leftover activity: {exc}", "warning")
        elif completed:
            _exit_tracking_if_needed("Stopping tracking after session completed")


def _wait_seconds(seconds: float, message: str | None = None, progress: Any = None) -> None:
    seconds = max(0.0, float(seconds or 0))
    if seconds <= 0:
        return
    label = (message or "Waiting").rstrip("…").strip() or "Waiting"
    if message:
        log(f"{label} ({_format_duration(seconds)})")
    if progress:
        progress(label, wait_seconds=seconds)
    if _stop.wait(seconds):
        raise InterruptedError("Session stopped")


def _exit_tracking_if_needed(reason: str) -> None:
    """Send CMD_ASTRO_STOP_GOTO when sidereal tracking is still running."""
    snapshot = _tap.snapshot() if _tap is not None else {}
    if snapshot.get("tracking_state") != "running":
        return
    log(reason)
    try:
        sdk_call("stop_goto")
    except Exception as exc:
        log(f"Stop tracking skipped: {exc}", "debug")


def _stop_stalled_plate_solve(name: str) -> None:
    """Stop the search and wait until firmware has left it.

    Raises when the search is still up, so the caller must not send GOTO.
    """
    log(f"Stopping stalled plate-solve before retrying {name}")
    try:
        if sdk_call("stop_goto") is False:
            log("Stop plate-solve did not confirm; retrying", "warning")
            sdk_call("stop_goto")
    except Exception as exc:
        log(f"Stop plate-solve skipped: {exc}", "warning")
    deadline = time.monotonic() + _GOTO_RETRY_STOP_S
    while time.monotonic() < deadline:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        snapshot = _tap.snapshot() if _tap is not None else {}
        if goto_search_cleared(snapshot):
            _wait_seconds(_GOTO_RETRY_QUIET_S, "Waiting after the plate-solve stopped")
            snapshot = _tap.snapshot() if _tap is not None else {}
            if goto_search_cleared(snapshot):
                return
        time.sleep(0.25)
    raise RuntimeError(
        f"{name} is still searching after stop. Not sending another slew."
    )


def _stop_tracking_for_goto(label: str = "Stopping leftover tracking before GOTO") -> None:
    """Clear tracking/GOTO so the next pane slew is a fresh command.

    Mosaic stacks keep sidereal tracking on after each pane. Issuing the
    next GOTO while that tracking is still latched makes the wait treat
    the previous pointing as already complete, so every pane stacks the
    same field.

    ReqStopGoto (11004) is the official stop-tracking command. Do not send
    joystick stop (14008) here: that unhomes the steppers and the next
    calibrate/GOTO then sits in CALIBRATION_FAILED / motor-need-reset.
    """
    snapshot = _tap.snapshot() if _tap is not None else {}
    if goto_search_cleared(snapshot):
        return
    log(label)
    try:
        if sdk_call("stop_goto") is False:
            log("Stop tracking did not confirm; retrying", "warning")
            if sdk_call("stop_goto") is False:
                log("Stop tracking still did not confirm; waiting for leftover tracking to drop", "warning")
    except Exception as exc:
        log(f"Stop tracking skipped: {exc}", "warning")
    deadline = time.monotonic() + _GOTO_RETRY_STOP_S
    while time.monotonic() < deadline:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        snapshot = _tap.snapshot() if _tap is not None else {}
        if goto_search_cleared(snapshot):
            # Telemetry goes idle before the astro engine will accept 11002.
            # A pane stack plus stop_goto was still FUNCTION_BUSY 9s later.
            # A synthetic idle after STOPPING is not that clear: the search
            # can still be up, and the next 11002 must wait.
            _wait_seconds(_CAPTURE_BUSY_RETRY_S, "Waiting after stop GOTO")
            snapshot = _tap.snapshot() if _tap is not None else {}
            if goto_search_cleared(snapshot):
                return
        time.sleep(0.25)
    raise RuntimeError(
        "Could not stop leftover tracking before the next slew. "
        "Retry this pane so later panes do not stack the same field."
    )


def _release_stack_for_goto() -> None:
    """Close a finished stack so the next pane GOTO can own the astro engine.

    ASTRO CAPTURE ENDING leaves the capture function latched. stop_goto then
    11002 stay FUNCTION_BUSY until GoLive releases it. GoLive also closes
    the tele camera, so reopen before the slew. Mosaic stacks keep sidereal
    tracking on; clear that leftover tracking after GoLive or the next GOTO
    wait treats the previous pointing as already complete.
    """
    log("Closing the finished stack before the next pane")
    try:
        if sdk_call("go_live") is False:
            log("GoLive after stack did not confirm; opening the tele camera anyway", "warning")
    except Exception as exc:
        log(f"GoLive after stack skipped: {exc}", "warning")
    _reopen_astro_camera()
    _stop_tracking_for_goto("Stopping leftover tracking after closing the stack")


def _clear_tracking(progress: Any = None) -> None:
    """Stop leftover GOTO/tracking so calibration or EQ can own the astro engine."""
    log("Stopping leftover GOTO/tracking")
    try:
        sdk_call("stop_goto")
    except Exception as exc:
        log(f"Stop GOTO skipped: {exc}", "debug")
    _wait_seconds(5, "Waiting after stop GOTO", progress)


def _engine_busy_error(exc: BaseException) -> bool:
    text = str(exc)
    return any(token in text for token in ("FUNCTION_BUSY", "GOTO_RUNNING", "-11501", "-11508"))


def _camera_closed_error(exc: BaseException) -> bool:
    text = str(exc)
    return "TELE_CLOSED" in text or str(CODE_CAMERA_TELE_CLOSED) in text


def _focus_soft_fail(exc: BaseException) -> bool:
    """True when astro AF ended without locking, and the session can continue."""
    text = str(exc)
    return any(
        token in text
        for token in (
            "ASTRO_AUTO_FOCUS_SLOW_ERROR",
            "ASTRO_AUTO_FOCUS_FAST_ERROR",
            "FOCUS_EXP_TOO_LONG",
            *(str(code) for code in _FOCUS_SOFT_FAIL_CODES),
        )
    )


def _session_needs_infinity_after_autofocus(workflow: dict[str, Any], autofocus_failed: bool) -> bool:
    """True when a failed AF step should try the stored infinity position next.

    Polar alignment and an explicit infinity step already send that command.
    """
    return bool(
        autofocus_failed
        and not workflow.get("infinite_focus")
        and not workflow.get("polar_align")
    )


def _goto_never_started_error(exc: BaseException) -> bool:
    """True only for the 30s idle-after-11002 case, not tracking timeouts.

    'GOTO pane N finished but tracking did not start' also contains those
    words. Treating that as a closed camera reopens tele and sends another
    11002 while plate-solving is still running.
    """
    return str(exc).strip().lower().endswith("did not start")


def _goto_solve_timeout_error(exc: BaseException) -> bool:
    return "while plate-solving" in str(exc).lower()


def _goto_terminal_fail(exc: BaseException) -> bool:
    """True when a pane GOTO cannot acquire the field and must not start a stack.

    CODE_ASTRO_GOTO_FAILED (-11505) is usually not calibrated or a scene that
    will not plate-solve. Busy / closed-camera replies are retried instead.
    """
    text = str(exc)
    return any(
        token in text
        for token in (
            "GOTO_FAILED",
            str(CODE_ASTRO_GOTO_FAILED),
            "NEED_CALIBRATION",
            str(CODE_ASTRO_NEED_CALIBRATION),
            "while plate-solving",
            "will not plate-solve",
            "not calibrated",
        )
    )


def _goto_fail_reason(exc: BaseException) -> str:
    text = str(exc)
    if "NEED_CALIBRATION" in text or str(CODE_ASTRO_NEED_CALIBRATION) in text:
        return "not calibrated"
    if "GOTO_FAILED" in text or str(CODE_ASTRO_GOTO_FAILED) in text:
        return "not calibrated or this scene will not plate-solve"
    if "while plate-solving" in text.lower() or "will not plate-solve" in text.lower():
        return "will not plate-solve"
    return text.strip() or "GOTO failed"


def mosaic_pane_goto_fail_message(
    *,
    pane: int,
    total: int,
    ra: float,
    dec: float,
    name: str,
    error: BaseException,
) -> str:
    """Operator-facing reason a mosaic pane GOTO stopped without stacking."""
    reason = _goto_fail_reason(error)
    label = str(name or f"Pane {pane}").strip() or f"Pane {pane}"
    return (
        f"Mosaic pane {pane}/{total} GOTO failed · RA {ra:.4f}h Dec {dec:+.3f}° "
        f"({label}) · {reason}. Not stacking this pane."
    )


def _goto_needs_camera_reopen(exc: BaseException) -> bool:
    """True when the next pane slew failed because tele is still closed.

    A finished stack often accepts 11002 with code 0, then never leaves
    idle. That surfaces as 'did not start', not TELE_CLOSED.
    """
    return _camera_closed_error(exc) or _goto_never_started_error(exc)


def _reopen_astro_camera() -> None:
    if _ensure_astro_mode() is False:
        raise RuntimeError("Could not open the tele camera")


def _run_session_op(name: str, operation: str, step: Any, *args: Any) -> None:
    """Run a session step; if the tele camera is closed, open it and retry once."""
    try:
        step(name, operation, *args)
    except RuntimeError as exc:
        if not _camera_closed_error(exc):
            raise
        log(f"{name}: tele camera was closed; opening it and retrying", "warning")
        _reopen_astro_camera()
        step(name, operation, *args)


def _run_v3_until_ready(name: str, operation: str, step: Any, *args: Any) -> None:
    """Start a V3 astro operation, retrying if the engine is still busy."""
    deadline = time.monotonic() + _CAPTURE_BUSY_TIMEOUT_S
    camera_retried = False
    while True:
        try:
            step(name, operation, *args)
            return
        except RuntimeError as exc:
            if _camera_closed_error(exc) and not camera_retried:
                camera_retried = True
                log(f"{name}: tele camera was closed; opening it and retrying", "warning")
                _reopen_astro_camera()
                continue
            if not _engine_busy_error(exc) or time.monotonic() >= deadline:
                raise
            log(f"{name}: astro engine still busy; clearing GOTO and retrying", "warning")
            _clear_tracking(step)


def _session_capture_action(session: dict[str, Any]) -> str:
    action = str(session.get("action") or "astro").strip().lower()
    if action in _CAMERA_SESSION_ACTIONS:
        return action
    return "astro"


def _session_positive(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if number != number or number <= 0:
        return float(default)
    return number


def _select_session_camera(camera: str) -> str:
    lens = "wide" if str(camera or "").strip().lower() == "wide" else "tele"
    if isinstance(_device, dict):
        _device["camera"] = lens
    return lens


def _enter_session_technique(tech: int, label: str, step: Any) -> None:
    step(label)
    if _ensure_capture_technique(tech) is False:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        raise RuntimeError(f"{label} failed")


def _wait_capture_state(
    state_key: str,
    step: Any,
    label: str,
    timeout: float,
    *,
    require_start: bool,
    idle_after: float = 2.0,
) -> None:
    """Wait until firmware leaves the capture, not merely until the command was sent."""
    step(label)
    limit = max(5.0, float(timeout))
    if _tap is None:
        _wait_seconds(limit, label, step)
        return
    started = time.monotonic()
    deadline = started + limit
    # A still can finish without a running pulse. Wait out the exposure first.
    arm = started + max(2.0, float(idle_after if not require_start else 2.0))
    saw_running = False
    while time.monotonic() < deadline:
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        state = str((_tap.snapshot() or {}).get(state_key) or "")
        if state == "running":
            saw_running = True
        elif saw_running and time.monotonic() >= started + 2.0 and state in {"idle", "stopped"}:
            return
        elif not require_start and not saw_running and time.monotonic() >= arm and state in {"", "idle", "stopped"}:
            return
        time.sleep(0.25)
    raise RuntimeError(f"{label} timed out")


def _run_capture_session(session: dict[str, Any], step: Any) -> bool:
    """Photo, video, burst, or timelapse at the current pointing."""
    camera = session.get("camera") or {}
    action = _session_capture_action(session)
    lens = str(camera.get("camera") or "tele")
    if not device_supports_wide(_device.get("model")) and lens.lower() == "wide":
        raise RuntimeError("The Dwarf Mini only has a telephoto camera")
    if not connect():
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        raise RuntimeError("Could not connect to telescope")
    lens = _select_session_camera(lens)
    model_id = {"Dwarf II": "2", "Dwarf 3": "3", "Dwarf Mini": "5"}.get(_device.get("model"), "3")
    exposure_name = firmware_exposure_name(camera.get("exposure_seconds"))
    try:
        gain = int(round(float(camera.get("gain") or 0)))
    except (TypeError, ValueError):
        gain = 0
    step("Selecting camera")
    step("Entering photo mode", "photo_mode")
    exposure = _session_positive(camera.get("exposure_seconds"), 1)

    def apply_exposure() -> None:
        step("Set exposure", "set_photo_exposure", exposure_name, model_id, lens)
        step("Set gain", "set_photo_gain", gain, model_id, lens)

    if action == "photo":
        _enter_session_technique(1, "Preparing photo", step)
        apply_exposure()
        step("Take photo", "wide_photo" if lens == "wide" else "photo")
        _wait_capture_state(
            "photo_state",
            step,
            "Waiting for photo",
            exposure + 45,
            require_start=False,
            idle_after=exposure,
        )
    elif action == "video":
        seconds = _session_positive(session.get("video_seconds"), 30)
        _enter_session_technique(4, "Preparing recording", step)
        apply_exposure()
        step("Start recording", "record_start")
        _wait_seconds(seconds, "Recording", step)
        step("Stop recording", "record_stop")
        _wait_capture_state("record_state", step, "Waiting for recording to finish", 30, require_start=False)
    elif action == "burst":
        count = max(1, int(round(_session_positive(session.get("burst_count"), 10))))
        interval = max(1, int(round(_session_positive(session.get("burst_interval_seconds"), 1))))
        _enter_session_technique(3, "Preparing burst", step)
        apply_exposure()
        step("Set burst interval", "set_burst_interval", interval)
        step("Start burst", "burst_start", count)
        timeout = count * (exposure + interval) + 90
        _wait_capture_state("burst_state", step, "Waiting for burst", timeout, require_start=True)
    else:
        interval = max(1, int(round(_session_positive(session.get("timelapse_interval_seconds"), 5))))
        video = max(1, int(round(_session_positive(session.get("timelapse_video_seconds"), 30))))
        _enter_session_technique(5, "Preparing timelapse", step)
        apply_exposure()
        step("Set timelapse interval", "set_timelapse_interval", interval)
        step("Set timelapse length", "set_timelapse_duration", video)
        step("Start timelapse", "timelapse_start")
        timeout = timelapse_shoot_seconds(video, interval) + 120
        _wait_capture_state("timelapse_state", step, "Waiting for timelapse", timeout, require_start=True)
    return True


def _run_session_steps(session: dict[str, Any], step: Any) -> bool:
    if _session_capture_action(session) != "astro":
        return _run_capture_session(session, step)
    target = session["target"]
    camera = session["camera"]
    workflow = session["workflow"]
    mosaic = session["mosaic"]
    model_id = {"Dwarf II": "2", "Dwarf 3": "3", "Dwarf Mini": "5"}.get(_device.get("model"), "3")
    if not device_supports_wide(_device.get("model")) and str(camera.get("camera") or "").lower() == "wide":
        raise RuntimeError("The Dwarf Mini only has a telephoto camera")

    if not connect():
        if _stop.is_set():
            raise InterruptedError("Session stopped")
        raise RuntimeError("Could not connect to telescope")
    latitude, longitude = _site_coordinates()
    if abs(latitude) < 1e-9 and abs(longitude) < 1e-9:
        raise RuntimeError(
            "Telescope location is lat=0, long=0. Set your observing site before running a session."
        )
    recovered = str(session.get("current_step") or "") in {"Joining capture", "Recovered after restart"}
    firmware_mosaic = _firmware_mosaic(session)
    if recovered:
        deadline = time.monotonic() + (_MOSAIC_PANE_GAP_S if firmware_mosaic else _RECOVERED_CAPTURE_WAIT_S)
        while time.monotonic() < deadline:
            if _stop.is_set():
                raise InterruptedError("Session stopped")
            snapshot = _tap.snapshot() if _tap is not None else {}
            if _capture_running(snapshot) or (firmware_mosaic and _mosaic_busy(snapshot)):
                break
            time.sleep(0.25)
    if _join_existing_capture(session, step):
        return True
    if recovered and firmware_mosaic:
        snapshot = _tap.snapshot() if _tap is not None else {}
        if _firmware_mosaic_grid_finished(snapshot, _mosaic_pane_count(session)):
            log("Recovered mosaic already finished on the telescope", "notice")
            return True
        log("Recovered mosaic is no longer running; starting it again", "notice")
    _reset_session_capture(session)
    step("Closing previous capture", "go_live")
    _reset_session_capture(session)
    if target.get("kind") == "solar":
        solar_name = (target.get("solar_name") or target["name"]).lower()
        step("Entering solar mode", "shooting_mode", 8 if solar_name == "sun" else 9 if solar_name == "moon" else 10, 2)
    else:
        step("Entering astro mode", "astro_mode")
    # Darks retract the DWARF 3 lens cylinder and clear alignment. Ask while
    # the mount is still free, using the stack's exposure and gain rather
    # than the short calibration exposure applied further down.
    _remember_stack_settings(camera)
    if _prompt_darks:
        step("Checking dark frames")
        _offer_darks_before_alignment(
            "Stack",
            wide=str(camera.get("camera") or "") == "wide",
        )
    # A follow-on mosaic pane slews and stacks. The first pane already waited.
    continuing = bool(session.get("mosaic_continue"))
    if not continuing:
        _wait_seconds(workflow.get("wait_before_seconds", 0), "Waiting before workflow", step)
    # Focus the field already in frame. Calibration plate-solves stars, and the
    # polar-home slew often leaves a field with none.
    autofocus_failed = False

    def _run_autofocus(label: str) -> None:
        nonlocal autofocus_failed
        try:
            _run_session_op(label, "autofocus", step, False)
        except RuntimeError as exc:
            if not _focus_soft_fail(exc):
                raise
            autofocus_failed = True
            log(
                f"{label} did not lock ({exc}). "
                "Continuing so calibration, GOTO, and stacking can still run.",
                "warning",
            )
            return
        autofocus_failed = False

    if workflow.get("autofocus"):
        _run_autofocus("Auto focus")
    if workflow.get("infinite_focus"):
        _run_session_op("Infinity focus", "autofocus", step, True)
    elif _session_needs_infinity_after_autofocus(workflow, autofocus_failed):
        try:
            _run_session_op("Infinity focus after autofocus failed", "autofocus", step, True)
        except RuntimeError as exc:
            log(f"Infinity focus fallback skipped: {exc}", "warning")
    # Dwarf 3 calibration plate-solves from the polar-home pose. Skipping this
    # after a power-on or leftover stop_motors fails with CALIBRATION_FAILED.
    # Only a session that calibrates forces that slew.
    if workflow.get("calibrate"):
        step("Polar positioning", "polar_position")
    if workflow.get("polar_align"):
        if not workflow.get("infinite_focus"):
            _run_session_op("Infinity focus before polar alignment", "autofocus", step, True)
            _wait_seconds(5, "Waiting after infinity focus", step)
        _clear_tracking(step)
        _run_v3_until_ready("Polar alignment", "polar", step)
    if workflow.get("calibrate"):
        step("Calibration exposure", "set_exposure", "1", model_id, camera["camera"])
        step("Calibration gain", "set_gain", 80, camera["camera"])
        if camera["camera"] != "wide":
            step("Calibration filter", "set_ir", "1")
        step("Calibration binning", "set_binning", 0)
        _wait_seconds(5, "Waiting for calibration camera settings to apply", step)
        _clear_tracking(step)
        _run_v3_until_ready("Calibration", "calibrate", step)
        if workflow.get("autofocus") and autofocus_failed:
            _run_autofocus("Auto focus after calibration")
    if workflow.get("goto") and target.get("ra_hours") is not None:
        session_name = str(session.get("name") or "").strip()
        goto_name = session_name if " pane " in session_name.lower() else str(target.get("name") or "")
        _run_session_op("GOTO target", "goto", step, target["ra_hours"], target["dec_degrees"], goto_name, False)
    elif workflow.get("goto") and target.get("kind") == "solar":
        name = str(target.get("solar_name") or target.get("name") or "").strip()
        index = solar_system_target_id(name)
        if index is None:
            raise RuntimeError(f"Unknown solar system target '{name}'")
        _run_session_op("GOTO solar target", "goto_solar", step, index, name.title())
    _apply_stack_format(session.get("stack_format"))
    exposure_name = firmware_exposure_name(camera["exposure_seconds"])
    log(f"Astro photo: exposure {exposure_name}s, gain {camera['gain']}, count {camera['frame_count']}", "notice")
    step("Set exposure", "set_exposure", exposure_name, model_id, camera["camera"])
    step("Set gain", "set_gain", camera["gain"], camera["camera"])
    if camera["camera"] != "wide":
        step("Set filter", "set_ir", camera["ir_filter"])
    step("Set count", "set_count", camera["frame_count"], camera["camera"])
    step("Set binning", "set_binning", firmware_binning(camera["binning"]))
    _remember_stack_settings(camera)
    _wait_seconds(5, "Waiting for capture camera settings to apply", step)
    if not continuing:
        _wait_seconds(workflow.get("wait_after_seconds", 10), "Waiting after setup", step)
        _wait_seconds(2, "Waiting before capture", step)
    _wait_for_capture_slot(step)
    ir_index = _ir_index(camera.get("ir_filter"))
    firmware = _firmware_mosaic_layout(session)
    if firmware is not None and str(camera.get("camera") or "").lower() == "wide":
        raise RuntimeError("Device mosaic uses the telephoto camera")
    if firmware is not None:
        _columns, _rows, horizontal_scale, vertical_scale = firmware
        step("Set mosaic count", "set_mosaic_count", camera["frame_count"])
        step(
            "Start mosaic",
            "mosaic",
            horizontal_scale,
            vertical_scale,
            mosaic.get("rotation_degrees") or 0,
            ir_index,
        )
        step("Waiting for mosaic", "wait_astro")
    elif camera["camera"] == "wide":
        step("Start wide capture", "wide_astro")
        step("Waiting for wide capture", "wait_wide")
    else:
        step("Start capture", "astro", ir_index)
        step("Waiting for capture", "wait_astro")
    return True


# Used when a session or disconnect stop finds no live activity. stop_wide is
# deliberately absent: the Dwarf 3 never answers it unless a wide capture is
# active, which stalls the SDK for its full 150 s timeout.
_FALLBACK_STOPS = ("stop_astro", "stop_goto", "stop_calibrate", "stop_autofocus", "stop_polar")
_STOP_COMMAND_TIMEOUT = 6.0
# Wall clock for the whole stop sequence. Fire-and-forget motor/GOTO stops
# do not set _in_flight, so a hung send used to wedge the command thread.
_STOP_ALL_BUDGET_S = 20.0
# START_CAPTURE can be accepted before the firmware is actually stacking.
# A stop sent in that gap is a no-op, then stacking starts and keeps going.
_CAPTURE_STOP_GRACE_S = 8.0
_CAPTURE_STOP_WAIT_S = 35.0
_STOP_STEP_LABELS = {
    "stop_astro": "Stopping capture",
    "stop_wide": "Stopping wide capture",
    "stop_goto": "Stopping GOTO / tracking",
    "stop_calibrate": "Stopping calibration",
    "stop_autofocus": "Stopping autofocus",
    "stop_polar": "Stopping polar alignment",
    "stop_motors": "Stopping motors",
    "burst_stop": "Stopping burst",
    "record_stop": "Stopping recording",
    "timelapse_stop": "Stopping timelapse",
}
_PHASE_STOP_LABELS = {
    "astro": "Waiting for capture to stop",
    "wait_astro": "Waiting for capture to stop",
    "wait_astro_resume": "Waiting for capture to stop",
    "mosaic": "Waiting for mosaic to stop",
    "set_mosaic_count": "Waiting for mosaic to stop",
    "wide_astro": "Waiting for wide capture to stop",
    "wait_wide": "Waiting for wide capture to stop",
    "wait_wide_resume": "Waiting for wide capture to stop",
    "goto": "Waiting for GOTO to stop",
    "goto_solar": "Waiting for GOTO to stop",
    "calibrate": "Waiting for calibration to stop",
    "autofocus": "Waiting for autofocus to stop",
    "polar": "Waiting for polar alignment to stop",
    "polar_position": "Waiting for polar positioning to stop",
    "record_start": "Waiting for recording to stop",
    "burst_start": "Waiting for burst to stop",
    "timelapse_start": "Waiting for timelapse to stop",
}

_CAMERA_SESSION_ACTIONS = frozenset({"photo", "video", "burst", "timelapse"})
_CAMERA_PHASE_STOPS = {
    "burst_start": "burst_stop",
    "record_start": "record_stop",
    "timelapse_start": "timelapse_stop",
}


def _stop_wait_label(phase: str | None) -> str:
    if not phase:
        return "Waiting for the current command to unwind"
    return _PHASE_STOP_LABELS.get(phase, f"Waiting for {phase.replace('_', ' ')} to stop")


def _stop_step_label(operation: str) -> str:
    return _STOP_STEP_LABELS.get(operation, operation.replace("_", " ").title())


def _activity_still_running(snapshot: dict[str, Any]) -> bool:
    if running_photo_capture_stop(snapshot):
        return True
    if _capture_running(snapshot):
        return True
    if snapshot.get("goto_state") in _BUSY_ASTRO:
        return True
    if snapshot.get("tracking_state") == "running":
        return True
    if snapshot.get("calibration_state") in _BUSY_ASTRO:
        return True
    if snapshot.get("autofocus_state") == "running":
        return True
    if snapshot.get("eq_state") in _BUSY_ASTRO:
        return True
    return False


def _retry_stop_capture(snapshot: dict[str, Any]) -> None:
    photo_stop = running_photo_capture_stop(snapshot)
    if photo_stop:
        label = _stop_step_label(photo_stop)
        report_status("stop", label)
        log(f"Capture still running after stop; {label.lower()} again", "warning")
        try:
            _sdk_call_bounded(photo_stop, _STOP_COMMAND_TIMEOUT)
        except Exception as exc:
            log(f"{label} retry skipped: {exc}", "debug")
        return
    wide = snapshot.get("capture_camera") == "wide"
    operation = "stop_wide" if wide else "stop_astro"
    label = _stop_step_label(operation)
    report_status("stop", label)
    log(f"Capture still running after stop; {label.lower()} again", "warning")
    try:
        _sdk_call_bounded(operation, _STOP_COMMAND_TIMEOUT)
    except Exception as exc:
        log(f"{label} retry skipped: {exc}", "debug")


def _wait_for_stop_idle(max_seconds: float | None = None) -> None:
    """Stay on the stop until stacking actually ends, and catch a late start.

    Firmware often accepts START_CAPTURE, then begins stacking a few seconds
    later. A stop sent in that window looks successful and the session is
    already unwound, so we have to watch and send stop again.
    """
    if _tap is None:
        return
    limit = _CAPTURE_STOP_WAIT_S if max_seconds is None else min(
        _CAPTURE_STOP_WAIT_S, max(0.0, float(max_seconds))
    )
    if limit <= 0:
        return
    deadline = time.monotonic() + limit
    snapshot = _tap.snapshot()
    if not _activity_still_running(snapshot):
        report_status("stop", "Waiting to confirm the telescope stopped")
        grace = min(deadline, time.monotonic() + _CAPTURE_STOP_GRACE_S)
        while time.monotonic() < grace:
            snapshot = _tap.snapshot()
            if _activity_still_running(snapshot):
                break
            time.sleep(0.3)
        else:
            return
    report_status("stop", "Waiting for the telescope to stop")
    retried = False
    while time.monotonic() < deadline:
        snapshot = _tap.snapshot()
        if not _activity_still_running(snapshot):
            return
        if (_capture_running(snapshot) or running_photo_capture_stop(snapshot)) and not retried:
            retried = True
            _retry_stop_capture(snapshot)
        time.sleep(0.4)
    if _activity_still_running(_tap.snapshot()):
        log("Telescope is still busy after stop commands", "warning")


def _stop_targets(*, include_motors: bool = True) -> list[str]:
    """Pick the stop commands that match what the telescope is actually doing."""
    phase = _stop_phase or _session_phase
    snapshot = _tap.snapshot() if _tap is not None else {}
    capturing = _capture_running(snapshot)
    wide_capture = capturing and snapshot.get("capture_camera") == "wide"
    operations: list[str] = []
    for operation in (_CAMERA_PHASE_STOPS.get(phase or ""), running_photo_capture_stop(snapshot)):
        if operation and operation not in operations:
            operations.append(operation)
    if phase in ("astro", "wait_astro", "wait_astro_resume", "mosaic", "set_mosaic_count") or (capturing and not wide_capture):
        operations.append("stop_astro")
    if phase in ("wide_astro", "wait_wide", "wait_wide_resume") or wide_capture:
        operations.append("stop_wide")
    if (
        phase in ("goto", "goto_solar")
        or snapshot.get("goto_state") in _BUSY_ASTRO
        or snapshot.get("tracking_state") == "running"
    ):
        operations.append("stop_goto")
    if phase == "calibrate" or snapshot.get("calibration_state") in _BUSY_ASTRO:
        operations.append("stop_calibrate")
    if phase == "autofocus" or snapshot.get("autofocus_state") == "running":
        operations.append("stop_autofocus")
    if phase == "polar" or snapshot.get("eq_state") in _BUSY_ASTRO:
        operations.append("stop_polar")
    if not operations and phase is None:
        operations.extend(_FALLBACK_STOPS)
    # Joystick stop (14008) is only for a held pad. After a stack/GOTO it
    # unhomes the steppers; the next calibrate then stalls or fails.
    if include_motors:
        operations.append("stop_motors")
    return operations


def _sdk_call_bounded(operation: str, seconds: float, *args: Any) -> Any:
    """Run one SDK command but give up if the device never answers.

    Fire-and-forget V3 stops never set ``_in_flight``, so the old timer
    only helped ``_invoke_sdk`` waits. Always poke the result queue and
    cap ``send_without_response`` with the same deadline.
    """
    global _in_flight, _call_timeout_s
    timer = threading.Timer(seconds, lambda: _interrupt_sdk_wait(f"{operation} timed out"))
    timer.daemon = True
    previous_flight = _in_flight
    previous_timeout = _call_timeout_s
    _in_flight = operation
    _call_timeout_s = seconds
    timer.start()
    try:
        return sdk_call(operation, *args)
    finally:
        timer.cancel()
        _in_flight = previous_flight
        _call_timeout_s = previous_timeout


def stop_all(*, include_motors: bool = True) -> bool:
    """Send the stop commands. Runs on the command thread after the interrupted step unwinds."""
    global _stop_phase
    _stop.set()
    try:
        operations = _stop_targets(include_motors=include_motors)
        _stop_phase = None
        if not _connected.is_set() or (_tap is not None and _tap.snapshot().get("power_off")):
            log("Stop skipped; telescope is not connected", "debug")
            report_status("stop", "Telescope is not connected")
            return True
        report_status("stop", "Sending stop commands")
        started = time.monotonic()
        for operation in operations:
            remaining = _STOP_ALL_BUDGET_S - (time.monotonic() - started)
            if remaining <= 0.25:
                log("Stop timed out; skipping remaining commands", "warning")
                break
            label = _stop_step_label(operation)
            report_status("stop", label)
            log(f"{label}…")
            try:
                _sdk_call_bounded(operation, min(_STOP_COMMAND_TIMEOUT, remaining))
            except Exception as exc:
                log(f"{label} skipped: {exc}", "warning")
        remaining = _STOP_ALL_BUDGET_S - (time.monotonic() - started)
        if remaining > 0.25:
            _wait_for_stop_idle(max_seconds=remaining)
        elif _tap is not None and _activity_still_running(_tap.snapshot()):
            log("Telescope is still busy after stop commands", "warning")
        report_status("stop", "Stop complete")
        if _connected.is_set():
            request_state_refresh()
        return True
    finally:
        # Leftover cleanup and a finished Stop run after the session is gone.
        # Leaving the latch set makes the next calibrate, polar, or polar pos
        # fail with "Session stopped" before the telescope sees the command.
        if not _session_active.is_set():
            _stop.clear()


_REFRESH_AFTER = {
    "lights_on", "lights_off", "indicator_on", "indicator_off", "go_live",
    "photo_mode", "astro_mode", "shooting_mode", "set_ir", "set_binning",
    "photo", "wide_photo", "set_wb", "set_wb_preset", "set_brightness",
    "set_contrast", "set_saturation", "set_hue", "set_sharpness",
}


def _enter_astro_camera() -> Any:
    """Open the V3 tele camera without switching shooting mode.

    CMD_GLOBAL_TASK_MANAGER_ENTER_CAMERA is the Dwarf 3 / Mini camera init.
    GO_LIVE and a finished stack can leave DSO mode set with the tele
    camera closed; autofocus and GOTO then fail with TELE_CLOSED.
    """
    function = getattr(_api, "perform_enter_camera", None) if _api is not None else None
    if function is None:
        log("Installed SDK cannot initialize the camera", "debug")
        return True
    result = _invoke_sdk("enter_camera", function, label="Opening tele camera")
    return True if result is not False else False


def _ensure_astro_mode(*, enter_camera: bool = True) -> Any:
    """Enter DSO mode (2) unless the telescope already reports it.

    Firmware mode 8 is Sun, not generic astro. SWITCH_SHOOTING_MODE(2)
    when already in mode 2 can stall the Dwarf 3 for the SDK's 150 s
    timeout, so skip that switch. ENTER_CAMERA is kept on by default because
    GO LIVE and a finished stack can leave DSO on with the tele camera off.
    Manual STACK skips that reopen and retries on TELE_CLOSED instead.
    """
    if _tap is not None and _tap.snapshot().get("shooting_mode") == _ASTRO_SHOOTING_MODE:
        if not enter_camera:
            log("Already in DSO astro mode; skipping camera init", "debug")
            return True
        log("Already in DSO astro mode; initializing camera", "debug")
        result = _enter_astro_camera()
    else:
        function = getattr(_api, "perform_enter_astro_mode", None) if _api is not None else None
        if function is None:
            result = sdk_call("shooting_mode", _ASTRO_SHOOTING_MODE, _ASTRO_SHOOTING_TECH)
        else:
            result = _invoke_sdk("astro_mode", function)
    if result is not False:
        _remember_shooting(_ASTRO_SHOOTING_MODE, _ASTRO_SHOOTING_TECH)
    return result


def _shooting_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def shooting_state_changes(
    snapshot: dict[str, Any],
    *,
    mode: int | None = None,
    tech: int | None = None,
    photo_primed: bool | None = None,
) -> dict[str, Any]:
    """Build a telemetry delta for shooting mode, technique, and stills priming."""
    changes: dict[str, Any] = {}
    if mode is not None:
        changes["shooting_mode"] = int(mode)
    if tech is not None:
        changes["shooting_tech"] = int(tech)
    next_mode = int(mode) if mode is not None else _shooting_int(snapshot.get("shooting_mode"))
    next_tech = int(tech) if tech is not None else _shooting_int(snapshot.get("shooting_tech"))
    primed = photo_primed
    if next_mode != _PHOTO_SHOOTING_MODE:
        primed = False
    elif next_tech is not None and next_tech != _PHOTO_STILL_TECH:
        primed = False
    if primed is not None:
        changes["photo_primed"] = bool(primed)
    return changes


def capture_prime_needs_mode_reset(snapshot: dict[str, Any] | None) -> bool:
    """True when BURST / RECORD / TIMELAPSE technique is latched on the telescope."""
    snap = snapshot or {}
    mode = _shooting_int(snap.get("shooting_mode"))
    tech = _shooting_int(snap.get("shooting_tech"))
    return mode == _PHOTO_SHOOTING_MODE and tech in {3, 4, 5}


_CAPTURE_PRIME_LABELS = {
    "photo": "PHOTO",
    "burst_start": "BURST",
    "record_start": "RECORD",
    "timelapse_start": "TIMELAPSE",
}
# Starts that would replace the latched technique or leave PHOTO mode.
# Stops, cancel, lights, camera settings, and manual focus stay available.
_CAPTURE_PRIME_EXCLUSIVE = frozenset({
    "photo",
    "wide_photo",
    "burst_start",
    "record_start",
    "timelapse_start",
    "panorama_frame_start",
    "panorama_frame_reset",
    "panorama_shoot",
    "calibrate",
    "autofocus",
    "infinity",
    "polar",
    "polar_position",
    "track",
    "sky_track",
    "stack",
    "photo_mode",
    "astro_mode",
})


def latched_capture_operation(snapshot: dict[str, Any] | None) -> str:
    """PHOTO still, burst, record, or timelapse technique currently latched.

    Technique 1 without ``photo_primed`` is ordinary photo mode, not a latch.
    """
    snap = snapshot or {}
    if _shooting_int(snap.get("shooting_mode")) != _PHOTO_SHOOTING_MODE:
        return ""
    tech = _shooting_int(snap.get("shooting_tech"))
    if tech == 3:
        return "burst_start"
    if tech == 4:
        return "record_start"
    if tech == 5:
        return "timelapse_start"
    if snap.get("photo_primed"):
        return "photo"
    return ""


def capture_prime_blocks_action(operation: str, snapshot: dict[str, Any] | None) -> str:
    """Refuse a command that would drop a latched capture before it is cancelled."""
    latched = latched_capture_operation(snapshot)
    if not latched:
        return ""
    name = str(operation or "")
    if not name or name == latched or name not in _CAPTURE_PRIME_EXCLUSIVE:
        return ""
    if name == "wide_photo" and latched == "photo":
        return ""
    label = _CAPTURE_PRIME_LABELS.get(latched, "capture")
    return f"Cancel the primed {label} first"


def running_photo_capture_stop(snapshot: dict[str, Any] | None, activity: str = "") -> str:
    """Stop command for a burst, record, or timelapse that is still running."""
    snap = snapshot or {}
    for key, operation in (
        ("burst_state", "burst_stop"),
        ("record_state", "record_stop"),
        ("timelapse_state", "timelapse_stop"),
    ):
        if snap.get(key) == "running":
            return operation
    return {
        "burst": "burst_stop",
        "record": "record_stop",
        "timelapse": "timelapse_stop",
    }.get(str(activity or ""), "")


def capture_handshake_needed(snapshot: dict[str, Any], tech: int) -> bool:
    """True unless PHOTO mode is already on the requested capture technique."""
    mode = _shooting_int(snapshot.get("shooting_mode"))
    current = _shooting_int(snapshot.get("shooting_tech"))
    return not (mode == _PHOTO_SHOOTING_MODE and current == int(tech))


def _param_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _param_camera(args: list[Any] | tuple[Any, ...]) -> str:
    for value in reversed(args):
        text = str(value or "").strip().lower()
        if text in {"tele", "wide"}:
            return text
    return "tele"


def _ir_name(value: Any) -> str:
    return str(value or "").strip().lower().replace(" filter", "")


def _timelapse_interval_seconds(snapshot: dict[str, Any]) -> int:
    interval = photo_capture_seconds(snapshot.get("timelapse_interval")) or 1
    return interval if interval > 0 else 1


def _apply_timelapse_param(operation: str, args: tuple[Any, ...] | list[Any]) -> Any:
    """Send shoot seconds for a finished-video length, and keep them in step.

    The HUD duration is the MP4 length. Firmware duration is how long to shoot.
    Changing the interval without rewriting that shoot time would change the
    finished video.
    """
    snap = _tap.snapshot() if _tap is not None else {}
    values = tuple(args or ())
    if operation == "set_timelapse_duration":
        video = int(values[0]) if values else 0
        interval = _timelapse_interval_seconds(snap)
        shoot = timelapse_shoot_seconds(video, interval)
        values = (shoot,) + values[1:]
    else:
        interval = int(values[0]) if values and int(values[0]) > 0 else 1
        video = photo_capture_seconds(snap.get("timelapse_duration")) or 0
        shoot = timelapse_shoot_seconds(video, interval) if video else 0
    function_name = FUNCTIONS.get(operation)
    function = getattr(_api, function_name, None) if function_name else None
    if function is None:
        raise NotImplementedError(f"Installed SDK does not provide '{operation}'")
    ok = _invoke_sdk(operation, function, *values)
    if ok and operation == "set_timelapse_interval" and shoot:
        dur_name = FUNCTIONS.get("set_timelapse_duration")
        dur_fn = getattr(_api, dur_name, None) if dur_name else None
        if dur_fn is None:
            raise NotImplementedError("Installed SDK does not provide 'set_timelapse_duration'")
        ok = _invoke_sdk("set_timelapse_duration", dur_fn, shoot)
    if ok and _tap is not None:
        update: dict[str, Any] = {}
        if operation == "set_timelapse_duration":
            update["timelapse_duration"] = str(video)
            update["timelapse_shoot_s"] = int(values[0])
        else:
            update["timelapse_interval"] = str(interval)
            if video:
                update["timelapse_duration"] = str(video)
                update["timelapse_shoot_s"] = shoot
        _tap.update(update, force=True)
    return ok


def mosaic_pane_change_label(stacked_pane: int, panes: int, reported_index: int = 0) -> str:
    """Progress step while firmware moves from a finished pane to the next one.

    The base name is ``Changing mosaic pane`` so session timing can measure
    the gap. The ``N/M`` suffix is what the HUD shows.
    """
    try:
        done = int(stacked_pane or 0)
        total = int(panes or 0)
        reported = int(reported_index or 0)
    except (TypeError, ValueError):
        return ""
    if total <= 1 or done < 1 or done >= total:
        return ""
    nxt = done + 1
    if reported > done:
        nxt = min(total, reported)
    if nxt <= done or nxt > total:
        return ""
    return f"Changing mosaic pane · {nxt}/{total}"


def camera_param_unchanged(
    operation: str,
    args: list[Any] | tuple[Any, ...],
    snapshot: dict[str, Any],
    device: dict[str, Any],
) -> bool:
    """True when the firmware already has this exposure, gain, count, or IR."""
    values = list(args or [])
    snapshot = snapshot or {}
    device = device or {}
    if operation == "set_count":
        wanted = _param_int(values[0] if values else None)
        camera = _param_camera(values)
        key = "wide_stack_count" if camera == "wide" else "stack_count"
        have = _param_int(snapshot.get(key))
        return wanted is not None and have is not None and wanted == have
    if operation == "set_ir":
        wanted = _ir_name(values[0] if values else "")
        have = _ir_name(device.get("ir_filter") or snapshot.get("ir_filter"))
        return bool(wanted) and wanted == have
    if operation == "set_auto_calibration":
        wanted = values[0] if values else None
        if isinstance(wanted, str):
            wanted = wanted.strip().lower() in {"1", "true", "yes", "on"}
        have = snapshot.get("auto_calibration")
        return isinstance(wanted, bool) and have is wanted
    if operation == "set_stack_format":
        wanted = firmware_stack_format(values[0] if values else None)
        have = firmware_stack_format(snapshot.get("stack_format"))
        return wanted is not None and wanted == have
    if operation == "set_auto_params":
        camera = _param_camera(values)
        wanted = values[1] if len(values) > 1 else (values[0] if values else None)
        if isinstance(wanted, str):
            wanted = wanted.strip().lower() in {"1", "true", "yes", "on"}
        key = "auto_parameters_wide" if camera == "wide" else "auto_parameters_tele"
        return isinstance(wanted, bool) and snapshot.get(key) is wanted
    if operation == "set_burst_count":
        wanted = _param_int(values[0] if values else None)
        have = _param_int(snapshot.get("burst_count"))
        return wanted is not None and wanted == have
    if operation in {"set_burst_interval", "set_timelapse_interval", "set_timelapse_duration"}:
        key = {
            "set_burst_interval": "burst_interval",
            "set_timelapse_interval": "timelapse_interval",
            "set_timelapse_duration": "timelapse_duration",
        }[operation]
        wanted = photo_capture_seconds(values[0] if values else None)
        have = photo_capture_seconds(snapshot.get(key))
        return wanted is not None and wanted == have
    camera = _param_camera(values)
    wide = camera == "wide"
    if operation in {"set_exposure", "set_photo_exposure"}:
        if operation == "set_photo_exposure":
            keys = ("photo_wide_exposure_text", "wide_exposure_text") if wide else ("photo_exposure_text", "exposure_text")
        else:
            keys = ("astro_wide_exposure_text", "wide_exposure_text") if wide else ("astro_exposure_text", "exposure_text")
        live = next((snapshot.get(key) for key in keys if snapshot.get(key) not in (None, "", "—")), None)
        if live in (None, "", "—"):
            return False
        wanted = firmware_exposure_name(values[0] if values else "")
        return wanted == firmware_exposure_name(live)
    if operation in {"set_gain", "set_photo_gain"}:
        wanted = _param_int(values[0] if values else None)
        if operation == "set_photo_gain":
            keys = ("photo_wide_gain", "wide_gain") if wide else ("photo_gain", "gain")
        else:
            keys = ("astro_wide_gain", "wide_gain") if wide else ("astro_gain", "gain")
        live = next((_param_int(snapshot.get(key)) for key in keys if snapshot.get(key) not in (None, "", "—")), None)
        return wanted is not None and wanted == live
    return False


def photo_jpeg_leftover(snapshot: dict[str, Any] | None) -> bool:
    """True when the tele camera is idle on the stacking JPEG encoder.

    ``perform_enter_photo_mode`` then waits 150 s for a shooting-mode reply
    that never comes, treats that timeout as success, and leaves tele on JPEG.
    A running stack is the normal JPEG preview and is not this case.

    Astro autofocus also selects that JPEG encoder, then leaves it selected
    after the hunt even though no stack ran. That mark is not a leftover.
    """
    snap = snapshot or {}
    if snap.get("capture_active") or snap.get("capture_state") == "running":
        return False
    if str(snap.get("stream_type") or "").strip().upper() != "JPEG":
        return False
    if snap.get("jpeg_from_autofocus"):
        return False
    return True


def _mark_autofocus_jpeg_preview() -> None:
    """Remember a tele JPEG that astro autofocus is about to select.

    Skip the mark when tele is already on JPEG or a stack is running, so a
    finished stack cannot be reclassified as focus.
    """
    if _tap is None:
        return
    snap = _tap.snapshot()
    if snap.get("capture_active") or snap.get("capture_state") == "running":
        return
    if str(snap.get("stream_type") or "").strip().upper() == "JPEG":
        return
    _tap.update({"jpeg_from_autofocus": True}, force=True)


def _enter_photo_mode() -> Any:
    """Enter photo mode without the 150 s stall left by a finished stack.

    After a mosaic the tele camera can sit on the stacking JPEG encoder while
    capture is already idle. ``perform_enter_photo_mode`` then waits 150 s for
    a shooting-mode reply, another 150 s for the technique, and another 150 s
    for enter-camera. Each timeout comes back as code -5, which the SDK treats
    as success, and the encoder never leaves JPEG. While that wait owns the
    command queue, the next GOTO fails with CODE_ASTRO_FUNCTION_BUSY.

    A telescope that just powered on is already in photo mode, with the tele
    camera closed. ``perform_enter_photo_mode`` starts with
    SWITCH_SHOOTING_MODE(1), which is not answered in that state. The photo
    test opens the live stream with ENTER_CAMERA (16404) instead of the old
    open-camera command. Skip the mode switch and still run that camera init.
    A live RTSP encoder, a running capture, and a leftover stacking JPEG stay
    on the paths they already had: ENTER_CAMERA does not leave the JPEG encoder.
    """
    snap = _tap.snapshot() if _tap is not None else {}
    if _shooting_int(snap.get("shooting_mode")) == _PHOTO_SHOOTING_MODE:
        capturing = bool(snap.get("capture_active") or snap.get("capture_state") == "running")
        stream = str(snap.get("stream_type") or "").strip().upper()
        if capturing or stream in {"RTSP", "JPEG"}:
            log("Already in photo mode; skipping shooting-mode switch", "debug")
            return True
        log("Already in photo mode; initializing the tele camera", "debug")
        return _enter_astro_camera()
    if photo_jpeg_leftover(snap) or snap.get("jpeg_from_autofocus"):
        # Astro autofocus leaves tele on JPEG with no stack running, and the
        # mode switch still answers. A finished stack can sit on that encoder
        # and never answer, so cap the wait instead of blocking for 150 s.
        result = _sdk_call_bounded("photo_mode", 20.0)
        if result is False and photo_jpeg_leftover(snap):
            log(
                "Tele camera is still on the stacking JPEG stream; not switching shooting mode",
                "warning",
            )
        return result
    return sdk_call("photo_mode")


def _remember_shooting(
    mode: int | None = None,
    tech: int | None = None,
    photo_primed: bool | None = None,
) -> None:
    if _tap is None:
        return
    changes = shooting_state_changes(
        _tap.snapshot(),
        mode=mode,
        tech=tech,
        photo_primed=photo_primed,
    )
    if changes:
        _tap.update(changes, force=True)


def _ensure_capture_technique(tech: int) -> Any:
    """Enter PHOTO mode + technique unless the worker already primed that pair.

    ``perform_enter_shooting_mode`` is four sequential firmware commands and is
    what makes PHOTO / BURST / RECORD / TIMELAPSE feel slow. Skip it when
    telemetry already reports mode 1 with the same technique.
    """
    snap = _tap.snapshot() if _tap is not None else {}
    if not capture_handshake_needed(snap, tech):
        log(f"Already in photo technique {tech}; skipping shooting-mode handshake", "debug")
        return True
    result = sdk_call("shooting_mode", _PHOTO_SHOOTING_MODE, tech)
    if result is not False:
        _remember_shooting(_PHOTO_SHOOTING_MODE, tech)
    return result


def _album_camera(name: str = "") -> str:
    choice = str(name or _device.get("camera") or "tele").strip().lower()
    return "WIDE" if choice == "wide" else "TELE"


def _album_model_matches() -> bool:
    """Raise if the telescope at this IP is a different model. True if confirmed."""
    expected = str(_device.get("model") or "")
    if not expected:
        return False
    try:
        result = _http_json(f"http://{_device_ip()}:8082/deviceInfo", {})
    except Exception:
        return False
    payload = result.get("data") if isinstance(result, dict) else None
    if not isinstance(payload, dict):
        payload = result if isinstance(result, dict) else {}
    name = str(payload.get("deviceName") or payload.get("device_name") or "")
    actual = device_name_model(name)
    if actual and actual != expected:
        raise RuntimeError(
            f"This telescope is a {actual}, not a {expected}. "
            "Select the matching profile or update Settings."
        )
    return bool(actual) and actual == expected


def _album_connect():
    from ftplib import FTP, error_perm

    ip = str(_device.get("ip_address") or "").strip()
    if not ip:
        raise RuntimeError("Telescope IP is not set")
    confirmed = _album_model_matches()
    ftp = FTP()
    ftp.connect(ip, timeout=12)
    ftp.login("Anonymous", "")
    ftp.set_pasv(True)
    model = str(_device.get("model") or "")
    prefixes = {
        "Dwarf II": ("DWARF_",),
        "Dwarf 3": ("DWARF3_",),
        "Dwarf Mini": ("DWARF_mini_", "DWARF3_") if confirmed else ("DWARF_mini_",),
    }.get(model, ("DWARF3_", "DWARF_mini_", "DWARF_"))
    for remote in ("/Normal_Photos", "/DWARF_II/Normal_Photos"):
        try:
            ftp.cwd(remote)
            return ftp, remote, prefixes
        except error_perm:
            continue
    ftp.close()
    raise RuntimeError("Could not open the telescope photo album over FTP")


def album_list(limit: int = 12, camera: str = "", any_camera: bool = False) -> dict[str, Any]:
    ftp, remote, prefixes = _album_connect()
    try:
        names = ftp.nlst()
    finally:
        try:
            ftp.close()
        except Exception:
            pass
    camera_name = _album_camera(camera)
    starts = tuple(f"{prefix}{camera_name}" for prefix in prefixes)
    photos = []
    for name in names:
        suffix = Path(str(name)).suffix.lower()
        if suffix not in ALBUM_IMAGE_SUFFIXES and not str(name).lower().endswith(".jpg"):
            continue
        if not any_camera and not str(name).startswith(starts):
            continue
        photos.append(name)
    photos = sorted(photos, reverse=True)[: max(1, int(limit))]
    return {"camera": camera_name.lower(), "directory": remote, "files": photos}


def album_download(name: str = "", dest_dir: str = "", camera: str = "") -> dict[str, Any]:
    listing = album_list(1 if not name else 40, camera)
    files = listing.get("files") or []
    chosen = str(name or (files[0] if files else "")).strip()
    if not chosen:
        raise RuntimeError("No stills found on the telescope")
    if chosen not in files and name:
        listing = album_list(80, camera)
        files = listing.get("files") or []
        if chosen not in files:
            raise RuntimeError(f"{chosen} is not in the telescope album")
    folder = Path(dest_dir) if dest_dir else Path(tempfile.mkdtemp(prefix="astro-dwarf-album-"))
    folder.mkdir(parents=True, exist_ok=True)
    local = folder / chosen
    ftp, remote, _prefixes = _album_connect()
    try:
        with local.open("wb") as handle:
            ftp.retrbinary(f"RETR {chosen}", handle.write)
    finally:
        try:
            ftp.close()
        except Exception:
            pass
    log(f"Downloaded {chosen} from {remote}")
    return {"path": str(local), "file": chosen, "directory": remote, "camera": listing.get("camera")}


def _device_ip() -> str:
    ip = str(_device.get("ip_address") or "").strip()
    if not ip:
        raise RuntimeError("Telescope IP is not set")
    return ip


def _http_json(url: str, payload: dict[str, Any], timeout: float = 20) -> Any:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach {url}: {exc.reason}") from exc


def _http_download(url: str, dest: Path, timeout: float = 90) -> None:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, dest.open("wb") as handle:
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach {url}: {exc.reason}") from exc


def _media_url(ip: str, path: str) -> str:
    return album_http_url(ip, path)


def _album_http_exists(ip: str, path: str) -> bool:
    url = album_http_url(ip, path)
    if not url:
        return False
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(request, timeout=4) as response:
            return 200 <= int(response.status) < 300
    except urllib.error.HTTPError:
        return False
    except Exception as exc:
        log(f"Album preview check failed: {exc}", "debug")
        return False


def _album_dir_listing(ip: str, folder: str) -> list[dict[str, Any]] | None:
    directory = album_http_path(folder).rstrip("/")
    if not directory:
        return None
    url = album_http_url(ip, directory + "/")
    if not url:
        return None
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            content_type = str(response.headers.get("Content-Type") or "").lower()
            body = response.read(1024 * 1024)
    except urllib.error.HTTPError:
        return None
    except Exception as exc:
        log(f"Album folder listing failed: {exc}", "debug")
        return None
    text = body.decode("utf-8", errors="replace")
    if "html" not in content_type and not text.lstrip().lower().startswith("<html"):
        return None
    return album_listing_entries(text)


def _album_dir_names(ip: str, folder: str) -> list[str] | None:
    listing = _album_dir_listing(ip, folder)
    if listing is None:
        return None
    return [str(item.get("name") or "") for item in listing if not item.get("is_dir")]


def _album_resolve_session_previews(ip: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    folders: list[str] = []
    seen: set[str] = set()
    pending: list[tuple[int, dict[str, Any], str]] = []
    resolved: list[dict[str, Any] | None] = [None] * len(entries)
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        thumb = str(entry.get("thumbnailPath") or "").strip()
        remote = str(entry.get("filePath") or "").strip()
        name = str(entry.get("fileName") or "").strip()
        if album_is_cali_frame_path(remote or thumb, name):
            continue
        if entry.get("previewResolved") or not album_needs_preview_check(
            remote or thumb,
            name,
            entry.get("mediaType"),
        ):
            resolved[index] = entry
            continue
        folder = album_session_dir(thumb or remote or name)
        pending.append((index, entry, folder))
        if folder and folder not in seen:
            seen.add(folder)
            folders.append(folder)
    listings: dict[str, list[str] | None] = {}
    if folders:
        workers = min(8, len(folders))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_album_dir_names, ip, folder): folder for folder in folders}
            for fut in as_completed(futs):
                listings[futs[fut]] = fut.result()
    for index, entry, folder in pending:
        listing = listings.get(folder)
        if listing is not None:
            resolved[index] = album_apply_listing_preview(entry, listing)
            continue
        updated = dict(entry)
        exists_remote = bool(str(entry.get("filePath") or "").strip()) and _album_http_exists(
            ip,
            str(entry.get("filePath") or ""),
        )
        thumb = str(entry.get("thumbnailPath") or "").strip()
        if thumb and _album_http_exists(ip, thumb):
            preview = thumb
        elif exists_remote and album_is_stack_display_image(str(entry.get("filePath") or "")):
            preview = str(entry.get("filePath") or "")
        else:
            preview = ""
        updated["thumbnailPath"] = preview
        updated["fileAvailable"] = exists_remote
        updated["previewResolved"] = True
        resolved[index] = updated
    return [item for item in resolved if item is not None]


def _ftp_download_file(ip: str, remote_path: str, dest: Path) -> None:
    from ftplib import FTP

    path = album_http_path(remote_path)
    parts = [part for part in path.split("/") if part]
    if not parts:
        raise RuntimeError("No session file path to download")
    ftp = FTP()
    ftp.connect(ip, timeout=12)
    ftp.login("Anonymous", "")
    ftp.set_pasv(True)
    try:
        if len(parts) > 1:
            ftp.cwd("/" + "/".join(parts[:-1]))
        with dest.open("wb") as handle:
            ftp.retrbinary(f"RETR {parts[-1]}", handle.write)
    finally:
        try:
            ftp.close()
        except Exception:
            pass


def _album_media_infos(ip: str, media_type: int) -> list[dict[str, Any]]:
    result = _http_json(
        f"http://{ip}:8082/album/list/mediaInfos",
        {"mediaType": int(media_type), "pageIndex": 0, "pageSize": 0},
    )
    if not isinstance(result, dict) or result.get("code") != 0:
        raise RuntimeError(f"Unexpected album response: {result}")
    sessions = result.get("data") or []
    if not isinstance(sessions, list):
        return []
    return [entry for entry in sessions if isinstance(entry, dict)]


def _album_filter_model(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    model = str(_device.get("model") or "")
    if not model:
        return entries
    matched = []
    for entry in entries:
        key = album_entry_key(entry)
        if key and album_path_matches_model(key, model):
            matched.append(entry)
    return matched


def _album_unique_entries(groups: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for group in groups:
        for entry in group:
            key = album_entry_key(entry)
            if not key or key in seen:
                continue
            seen.add(key)
            items.append(entry)
    return items


def _album_media_types_for_camera(ip: str) -> list[int]:
    try:
        result = _http_json(f"http://{ip}:8082/album/list/mediaCounts", {})
        data = result.get("data") if isinstance(result, dict) else None
        types: list[int] = []
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                try:
                    media_type = int(item.get("mediaType"))
                    count = int(item.get("count") or 0)
                except (TypeError, ValueError):
                    continue
                if count > 0 and not album_is_astro_type(media_type):
                    types.append(media_type)
        if types:
            return types
    except Exception as exc:
        log(f"Album media counts unavailable: {exc}", "debug")
    return [0, 1, 2, 3, 4, 5]


def _ftp_camera_entries() -> list[dict[str, Any]]:
    listing = album_list(200, "", True)
    directory = str(listing.get("directory") or "/Normal_Photos")
    model = str(_device.get("model") or "")
    entries: list[dict[str, Any]] = []
    for name in listing.get("files") or []:
        remote = album_prefixed_path(f"{directory.rstrip('/')}/{name}", model)
        sidecar = album_sidecar_thumbnail_path(directory, name)
        thumb = album_prefixed_path(sidecar, model) if sidecar else ""
        entries.append({
            "fileName": str(name),
            "filePath": remote,
            "thumbnailPath": thumb,
            "mediaType": PHOTO_MEDIA_TYPE,
        })
    return entries


def astro_sessions_list() -> dict[str, Any]:
    ip = _device_ip()
    _album_model_matches()
    groups: list[list[dict[str, Any]]] = []
    for media_type in (ASTRO_MEDIA_TYPE, ASTRO_LIST_MEDIA_TYPE):
        try:
            groups.append(_album_media_infos(ip, media_type))
        except Exception as exc:
            log(f"Album type-{media_type} astro list skipped: {exc}", "debug")
    extra: list[dict[str, Any]] = []
    try:
        extra = [
            entry for entry in _album_media_infos(ip, 0)
            if album_is_astro_media(
                str(entry.get("filePath") or ""),
                str(entry.get("fileName") or ""),
                entry.get("mediaType"),
            )
        ]
    except Exception as exc:
        log(f"Album type-0 astro scan skipped: {exc}", "debug")
    sessions = _album_filter_model(_album_unique_entries([*groups, extra]))
    sessions = _album_resolve_session_previews(ip, sessions)
    log(f"Listed {len(sessions)} astro sessions on {ip}")
    return {"ip": ip, "sessions": sessions}


def album_camera_media_list() -> dict[str, Any]:
    ip = _device_ip()
    _album_model_matches()
    types = _album_media_types_for_camera(ip)
    groups: list[list[dict[str, Any]]] = []
    errors: list[str] = []
    for media_type in types:
        try:
            batch = [
                entry for entry in _album_media_infos(ip, media_type)
                if not album_is_astro_media(
                    str(entry.get("filePath") or ""),
                    str(entry.get("fileName") or ""),
                    entry.get("mediaType"),
                )
            ]
            groups.append(batch)
        except Exception as exc:
            errors.append(str(exc))
    entries = _album_filter_model(_album_unique_entries(groups))
    if not entries:
        try:
            entries = _album_filter_model(_ftp_camera_entries())
        except Exception as exc:
            if errors:
                raise RuntimeError(errors[0]) from exc
            raise
    entries = [
        entry for entry in entries
        if album_is_media_file(str(entry.get("filePath") or ""), str(entry.get("fileName") or ""))
    ]
    entries = _album_resolve_session_previews(ip, entries)
    log(f"Listed {len(entries)} camera files on {ip}")
    return {"ip": ip, "sessions": entries}


def _album_folder_media_type(path: str, is_dir: bool) -> int:
    return album_canonical_media_type(path, "", None, is_dir)


def _album_astro_session_folder_entries() -> list[dict[str, Any]]:
    ip = _device_ip()
    groups: list[list[dict[str, Any]]] = []
    for media_type in (ASTRO_LIST_MEDIA_TYPE, ASTRO_MEDIA_TYPE):
        try:
            groups.append(_album_media_infos(ip, media_type))
        except Exception as exc:
            log(f"Album type-{media_type} astro list skipped: {exc}", "debug")
    sessions = _album_filter_model(_album_unique_entries(groups))
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in sessions:
        remote = str(entry.get("filePath") or "").strip()
        name = str(entry.get("fileName") or "").strip()
        session = album_session_dir(remote or name)
        if not session or session in seen or not album_is_astro_session_folder(session):
            continue
        seen.add(session)
        session_name = name if name and not album_is_category_name(name) else session.rsplit("/", 1)[-1]
        try:
            modified = int(entry.get("modificationTime") or 0)
        except (TypeError, ValueError):
            modified = 0
        try:
            sub_type = int(entry.get("astroSubType") or entry.get("subType") or 0)
        except (TypeError, ValueError):
            sub_type = 0
        thumb = str(entry.get("thumbnailPath") or "").strip() or album_folder_preview_path(session)
        entries.append({
            "fileName": session_name,
            "filePath": session,
            "thumbnailPath": thumb,
            "mediaType": ASTRO_MEDIA_TYPE,
            "astroSubType": sub_type,
            "modificationTime": modified,
            "isDir": True,
            "fileAvailable": False,
            "previewResolved": bool(thumb),
        })
    return entries


def _album_synthetic_astronomy_folder(root: str) -> dict[str, Any]:
    remote = album_join_path(root, "Astronomy")
    return {
        "fileName": "Astronomy",
        "filePath": remote,
        "thumbnailPath": "",
        "mediaType": ASTRO_MEDIA_TYPE,
        "modificationTime": 0,
        "isDir": True,
        "fileAvailable": False,
    }


def _album_all_media_infos(ip: str) -> list[dict[str, Any]]:
    groups: list[list[dict[str, Any]]] = []
    for media_type in (0, ASTRO_MEDIA_TYPE, ASTRO_LIST_MEDIA_TYPE, 1, 2, 3, 5):
        try:
            groups.append(_album_media_infos(ip, media_type))
        except Exception as exc:
            log(f"Album type-{media_type} list skipped: {exc}", "debug")
    return _album_filter_model(_album_unique_entries(groups))


def _album_discover_root(ip: str, entries: list[dict[str, Any]]) -> tuple[str, bool]:
    found = album_root_from_entries(entries)
    if found:
        _device["_album_root"] = found
    remembered = str(_device.get("_album_root") or "").strip()
    known = _device.get("_album_autoindex")
    if remembered and known is True:
        return remembered, True
    if remembered and known is False:
        return remembered, False
    model = str(_device.get("model") or "")
    candidates = [remembered] if remembered else list(album_model_prefix_candidates(model) or ("/DWARF3",))
    for candidate in candidates:
        listing = _album_dir_listing(ip, candidate)
        if listing:
            _device["_album_root"] = candidate
            _device["_album_autoindex"] = True
            return candidate, True
    root = remembered or candidates[0]
    _device["_album_root"] = root
    _device["_album_autoindex"] = False
    return root, False


def _album_confirm_files(ip: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    confirmed: list[dict[str, Any]] = []
    for entry in entries:
        remote = str(entry.get("filePath") or "").strip()
        name = str(entry.get("fileName") or "").strip()
        if album_is_cali_frame_path(remote, name) or album_is_cali_frame_path(
            str(entry.get("thumbnailPath") or "")
        ):
            continue
        if entry.get("isDir"):
            confirmed.append(entry)
            continue
        if not remote or not _album_http_exists(ip, remote):
            continue
        updated = dict(entry)
        thumb = str(entry.get("thumbnailPath") or "").strip()
        if thumb and not _album_http_exists(ip, thumb):
            updated["thumbnailPath"] = ""
        updated["fileAvailable"] = True
        updated["previewResolved"] = True
        confirmed.append(updated)
    return confirmed


def album_folder_list(folder: str = "") -> dict[str, Any]:
    ip = _device_ip()
    requested = album_http_path(folder).rstrip("/")
    if album_is_cali_frame_path(requested):
        root = album_root_from_path(requested)
        return {
            "ip": ip,
            "directory": requested,
            "parent": album_folder_parent(requested, root),
            "root": root,
            "sessions": [],
            "notice": "",
        }
    _album_model_matches()
    api_entries = _album_all_media_infos(ip)
    root, indexed = _album_discover_root(ip, api_entries)
    requested = album_http_path(folder).rstrip("/")
    if not requested or not album_path_in_root(requested, root):
        requested = root
    listing = _album_dir_listing(ip, requested) if indexed else None
    if not indexed or listing is None:
        built = album_unindexed_listing(api_entries, requested, root)
        sessions = _album_confirm_files(ip, built.get("sessions") or [])
        log(f"Listed {len(sessions)} album items in {requested} on {ip} without a folder index")
        return {"ip": ip, **built, "sessions": sessions}
    entries: list[dict[str, Any]] = []
    if album_is_astronomy_category_folder(requested):
        entries = _album_astro_session_folder_entries()
    seen = {
        album_http_path(str(entry.get("filePath") or "")).rstrip("/")
        for entry in entries
        if str(entry.get("filePath") or "").strip()
    }
    if listing is not None:
        for item in listing:
            name = str(item.get("name") or "").strip()
            is_dir = bool(item.get("is_dir"))
            if not name:
                continue
            if is_dir and album_is_skip_dir(name):
                continue
            if not is_dir and not album_is_media_file(name):
                continue
            remote = album_join_path(requested, name)
            key = album_http_path(remote).rstrip("/")
            if key in seen:
                continue
            seen.add(key)
            thumb = album_entry_preview_path({
                "fileName": name,
                "filePath": remote,
                "isDir": is_dir,
            }, requested)
            entries.append({
                "fileName": name,
                "filePath": remote,
                "thumbnailPath": thumb,
                "mediaType": _album_folder_media_type(remote, is_dir),
                "modificationTime": int(item.get("modification_time") or 0),
                "isDir": is_dir,
                "fileAvailable": not is_dir,
            })
    if album_http_path(requested).rstrip("/") == album_http_path(root).rstrip("/"):
        if not any(album_is_astronomy_category_folder(str(entry.get("filePath") or ""), str(entry.get("fileName") or "")) for entry in entries):
            if _album_astro_session_folder_entries():
                entries.append(_album_synthetic_astronomy_folder(root))
    file_names = [str(entry.get("fileName") or "") for entry in entries if not entry.get("isDir")]
    pending_dirs = [entry for entry in entries if entry.get("isDir")]
    dir_resolved = _album_resolve_session_previews(ip, pending_dirs)
    dir_iter = iter(dir_resolved)
    resolved: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("isDir"):
            resolved.append(next(dir_iter, entry))
            continue
        if album_needs_preview_check(
            str(entry.get("filePath") or ""),
            str(entry.get("fileName") or ""),
            entry.get("mediaType"),
        ):
            resolved.append(album_apply_listing_preview(entry, file_names))
        else:
            resolved.append(entry)
    entries = resolved
    log(f"Listed {len(entries)} album items in {requested} on {ip}")
    return {
        "ip": ip,
        "directory": requested,
        "parent": album_folder_parent(requested, root),
        "root": root,
        "sessions": entries,
        "notice": "",
    }


def album_delete(items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    ip = _device_ip()
    _album_model_matches()
    listings: dict[str, list[dict[str, Any]]] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("isDir") is not True and item.get("is_dir") is not True:
            continue
        remote = album_delete_walk_path(str(item.get("filePath") or item.get("file_path") or ""))
        if not remote:
            continue
        found = _album_dir_listing(ip, remote)
        if found is not None:
            listings[remote] = found
    batches = album_delete_batches(items, listings)
    deleted: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    requested = 0
    failed = 0
    for batch in batches:
        payload = album_delete_payload(batch)
        if not payload["datas"]:
            continue
        result = _http_json(f"http://{ip}:8082/album/delete", payload, timeout=300)
        outcome = album_delete_outcome(result, len(payload["datas"]))
        deleted.extend(outcome["deleted"])
        results.extend(outcome["results"])
        requested += int(outcome["requested"])
        failed += int(outcome["failed"])
    if requested == 0:
        raise RuntimeError("No album files to delete")
    log(f"Deleted {len(deleted)} album file{'s' if len(deleted) != 1 else ''} on {ip}")
    return {"ip": ip, "deleted": deleted, "failed": failed, "results": results, "requested": requested}


def album_folder_download(folder: str = "", dest_dir: str = "", preview: str = "") -> dict[str, Any]:
    """Save the files in a session folder, not only its grid thumbnail."""
    remote_folder = album_http_path(folder).rstrip("/")
    if not remote_folder:
        raise RuntimeError("No session folder to download")
    if album_is_cali_frame_path(remote_folder):
        raise RuntimeError("This folder has no files to download")
    listing = album_folder_list(remote_folder)
    entries = listing.get("sessions") if isinstance(listing, dict) else None
    listed = entries if isinstance(entries, list) else []
    paths = album_folder_download_paths(listed)
    if not paths:
        child = album_sharpest_tile_folder(listed)
        if child and album_http_path(child).rstrip("/") != remote_folder:
            nested = album_folder_list(child)
            nested_entries = nested.get("sessions") if isinstance(nested, dict) else None
            nested_listed = nested_entries if isinstance(nested_entries, list) else []
            paths = album_folder_download_paths(nested_listed) or album_folder_download_paths(
                nested_listed,
                include_previews=True,
            )
    if not paths:
        paths = album_folder_download_paths(listed, include_previews=True)
    preview_path = album_http_path(preview)
    if not paths and preview_path and album_is_media_file(preview_path):
        paths = [preview_path]
    if not paths:
        raise RuntimeError("This folder has no files to download")
    saved: list[dict[str, Any]] = []
    failed: list[str] = []
    for remote in paths:
        try:
            saved.append(astro_session_download(remote, dest_dir))
        except Exception as exc:
            failed.append(f"{Path(str(remote)).name}: {exc}")
    if not saved:
        raise RuntimeError(failed[0] if failed else "This folder has no files to download")
    display = _folder_download_display(saved)
    log(f"Downloaded {len(saved)} file{'s' if len(saved) != 1 else ''} from {remote_folder}")
    return {
        "path": str(display.get("path") or "") if display else "",
        "file": str(display.get("file") or "") if display else "",
        "paths": [str(item.get("path") or "") for item in saved if item.get("path")],
        "files": [str(item.get("file") or "") for item in saved],
        "failed": failed,
        "count": len(saved),
        "file_path": remote_folder,
    }


def _folder_download_display(saved: list[dict[str, Any]]) -> dict[str, Any] | None:
    """One JPEG that can stand in for the folder. A tile set keeps its preview."""
    for item in saved:
        name = Path(str(item.get("file") or "")).name.lower()
        if name.endswith("_stacked.jpg") or name.endswith("_stacked.jpeg") or name in {"stacked.jpg", "stacked.jpeg"}:
            if "thumbnail" not in name:
                return item
    if len(saved) == 1 and album_is_stack_display_image(str(saved[0].get("file") or "")):
        return saved[0]
    return None


def astro_session_download(file_path: str = "", dest_dir: str = "") -> dict[str, Any]:
    ip = _device_ip()
    remote = str(file_path or "").strip()
    if not remote:
        raise RuntimeError("No session file path to download")
    if album_is_cali_frame_path(remote):
        raise RuntimeError("This folder has no files to download")
    url = _media_url(ip, remote)
    folder = Path(dest_dir) if dest_dir else Path(tempfile.mkdtemp(prefix="astro-dwarf-album-"))
    folder.mkdir(parents=True, exist_ok=True)
    web_path = album_http_path(remote)
    parts = [part for part in Path(web_path).parts if part not in {"/", "\\"}]
    name = f"{parts[-2]}_{parts[-1]}" if len(parts) >= 2 else (parts[-1] if parts else "stacked.jpg")
    local = folder / name
    try:
        _http_download(url, local)
    except RuntimeError as exc:
        try:
            _ftp_download_file(ip, web_path, local)
        except Exception as ftp_exc:
            raise RuntimeError(f"{exc}; FTP fallback failed: {ftp_exc}") from ftp_exc
    if not local.exists() or local.stat().st_size <= 0:
        raise RuntimeError(f"Download produced an empty file from {url}")
    log(f"Downloaded {name} from {url}")
    return {"path": str(local), "file": name, "url": url, "file_path": remote}


def astro_stack_result_image(
    target: str = "",
    camera: str = "",
    since: int = 0,
) -> dict[str, Any]:
    """Download the newest completed stack JPEG for live preview. One attempt."""
    listing = astro_sessions_list()
    sessions = listing.get("sessions") or []
    ip = str(listing.get("ip") or _device_ip())
    entry = choose_latest_astro_stack(
        sessions if isinstance(sessions, list) else [],
        target=target,
        camera=camera,
        since=int(since or 0),
    )
    if not entry:
        raise RuntimeError("No completed stack session found yet")
    remote = album_stack_result_path(entry)
    if not album_is_stack_display_image(remote):
        folder = album_session_dir(
            str(entry.get("thumbnailPath") or entry.get("filePath") or "")
        )
        remote = album_stack_result_path(entry, _album_dir_names(ip, folder) or [])
    if not remote or not album_is_stack_display_image(remote):
        raise RuntimeError("Completed stack has no JPEG preview yet")
    url = _media_url(ip, remote)
    name = album_http_path(remote).rsplit("/", 1)[-1] or "stacked.jpg"
    folder = Path(tempfile.mkdtemp(prefix="astro-dwarf-stack-"))
    local = folder / name
    try:
        try:
            _http_download(url, local, timeout=30)
        except RuntimeError as exc:
            try:
                _ftp_download_file(ip, remote, local)
            except Exception as ftp_exc:
                raise RuntimeError(f"{exc}; FTP fallback failed: {ftp_exc}") from ftp_exc
        if not local.exists() or local.stat().st_size <= 0:
            raise RuntimeError(f"Download produced an empty stacked JPEG from {url}")
    except Exception:
        try:
            if local.exists():
                local.unlink()
            folder.rmdir()
        except OSError:
            pass
        raise
    log(f"Fetched completed stack {name} from {url}")
    return {
        "path": str(local),
        "file": name,
        "url": url,
        "file_path": remote,
        "target": album_stack_session_target(entry),
        "camera": album_stack_session_camera(entry),
    }


def _goto_accept_error(code: int) -> str | None:
    """User-facing reason a live TRACK/GOTO start was rejected, or None if accepted."""
    if code in (0, -11500):
        return None
    if code in (CODE_ASTRO_NEED_CALIBRATION, CODE_ASTRO_GOTO_FAILED):
        return (
            "Telescope needs calibration. Run CALIBRATE and wait for it to complete, "
            "then try TRACK again"
        )
    if code == CODE_ASTRO_NEED_EQ:
        return "Telescope needs equatorial alignment. Run POLAR / EQ before tracking"
    return f"GOTO to start tracking failed: {_error_name(code)}"


def _wait_goto_accepted(since: float) -> None:
    """Wait for the 11002 ACK so live TRACK fails before the HUD pad stays lit.

    V3 GOTO is fire-and-forget. NEED_CALIBRATION arrives as the command
    reply and never starts goto_state=running, which used to leave STOP GOTO
    latched with no toast.
    """
    if _tap is None:
        return
    deadline = time.monotonic() + _GOTO_ACCEPT_TIMEOUT_S
    while time.monotonic() < deadline:
        if _session_active.is_set() and _stop.is_set():
            raise InterruptedError("Tracking stopped")
        code = _tap.response_after(11002, since)
        if code is not None:
            message = _goto_accept_error(code)
            if message:
                raise RuntimeError(message)
            return
        snapshot = _tap.snapshot()
        if _goto_started(snapshot.get("goto_state")) or snapshot.get("tracking_state") == "running":
            return
        time.sleep(0.1)


def _start_goto_for_tracking(ra: float, dec: float, name: str) -> None:
    """Send a tracking GOTO, and retry once if a stuck STOPPING still owns the engine."""
    if not _session_active.is_set():
        # Live TRACK is not a session. A stop latch from a finished session
        # must not abort the FUNCTION_BUSY retry.
        _stop.clear()
    snapshot = _tap.snapshot() if _tap is not None else {}
    if not goto_search_cleared(snapshot):
        _stop_stalled_plate_solve(name)
    started = time.monotonic()
    if sdk_call("goto", ra, dec, name, False) is False:
        raise RuntimeError("GOTO to start tracking failed")
    try:
        _wait_goto_accepted(started)
    except RuntimeError as exc:
        snapshot = _tap.snapshot() if _tap is not None else {}
        if (
            not _engine_busy_error(exc)
            or _goto_started(snapshot.get("goto_state"))
            or snapshot.get("tracking_state") == "running"
        ):
            raise
        log(
            "Leftover GOTO stop is still holding the astro engine; clearing it and retrying",
            "warning",
        )
        try:
            sdk_call("stop_goto")
        except Exception as stop_exc:
            log(f"Stop leftover GOTO skipped: {stop_exc}", "warning")
        _wait_seconds(2.0, "Waiting after leftover GOTO stop")
        started = time.monotonic()
        if sdk_call("goto", ra, dec, name, False) is False:
            raise RuntimeError("GOTO to start tracking failed")
        _wait_goto_accepted(started)


def _start_sky_track(ra_hours: float, dec_degrees: float, target_name: str = "") -> dict[str, Any]:
    """Slew to a sky-map RA/Dec and start sidereal tracking (goto_only=False)."""
    if _ensure_astro_mode(enter_camera=False) is False:
        raise RuntimeError("Could not enter astro mode")
    latitude, longitude = _site_coordinates()
    if abs(latitude) < 1e-9 and abs(longitude) < 1e-9:
        raise RuntimeError("Set your observing site before starting tracking")
    try:
        ra = (float(ra_hours) % 24.0 + 24.0) % 24.0
        dec = max(-90.0, min(90.0, float(dec_degrees)))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Sky map target is missing RA/Dec") from exc
    if ra != ra or dec != dec:
        raise RuntimeError("Sky map target is missing RA/Dec")
    name = str(target_name or "").strip() or "Sky map target"
    log(f"TRACK from sky map → RA {ra:.4f}h Dec {dec:+.3f}° ({name})")
    _offer_darks_before_manual_alignment("Stack")
    _start_goto_for_tracking(ra, dec, name)
    return {
        "ok": True,
        "ra_hours": ra,
        "dec_degrees": dec,
        "name": name,
    }


def object_track_box(
    width: Any = None,
    height: Any = None,
    *,
    wide: bool = False,
) -> tuple[int, int, int, int, int]:
    """Box around the center of the camera the user is looking through.

    x, y are the top-left of the box in that camera's pixels. cam_id 0 is tele
    and 1 is wide.
    """
    try:
        frame_w = int(width)
    except (TypeError, ValueError):
        frame_w = 0
    try:
        frame_h = int(height)
    except (TypeError, ValueError):
        frame_h = 0
    if frame_w < 2:
        frame_w = _LINKAGE_W
    if frame_h < 2:
        frame_h = _LINKAGE_H
    box = max(64, min(frame_w, frame_h) // 10)
    box = min(box, frame_w, frame_h)
    left = max(0, (frame_w - box) // 2)
    top = max(0, (frame_h - box) // 2)
    return left, top, box, box, 1 if wide else 0


def box_track_blocked(snapshot: dict[str, Any] | None) -> str:
    """Why a drawn box must not be sent, or an empty string when it can."""
    snap = snapshot or {}
    # A running sidereal track, including one whose kind is not labeled yet.
    # Center object track and an existing box can be replaced.
    if (
        snap.get("tracking_state") == "running"
        and not snap.get("track_box")
        and snap.get("tracking_kind") != "object"
    ):
        return "Stop sidereal tracking before locking a box"
    if snap.get("goto_state") in ("running", "solving", "stopping"):
        return "Wait for the slew to finish before locking a box"
    if snap.get("calibration_state") in ("running", "solving"):
        return "Wait for calibration to finish before locking a box"
    if snap.get("capture_active") or snap.get("capture_state") == "running":
        return "Stop the stack before locking a box"
    return ""


def box_track_rect(
    width: Any = None,
    height: Any = None,
    nx: Any = 0,
    ny: Any = 0,
    nw: Any = 0,
    nh: Any = 0,
    *,
    wide: bool = False,
) -> dict[str, Any]:
    """Map a normalized top-left box onto one camera's pixels.

    nx, ny, nw, nh are fractions of that frame. cam_id 0 is tele and 1 is wide.
    """
    try:
        frame_w = int(width)
    except (TypeError, ValueError):
        frame_w = 0
    try:
        frame_h = int(height)
    except (TypeError, ValueError):
        frame_h = 0
    if frame_w < 2:
        frame_w = _LINKAGE_W
    if frame_h < 2:
        frame_h = _LINKAGE_H
    try:
        left_n = float(nx)
        top_n = float(ny)
        width_n = float(nw)
        height_n = float(nh)
    except (TypeError, ValueError) as exc:
        raise ValueError("Box lock needs a rectangle on the picture") from exc
    if left_n != left_n or top_n != top_n or width_n != width_n or height_n != height_n:
        raise ValueError("Box lock needs a rectangle on the picture")
    left_n = max(0.0, min(1.0, left_n))
    top_n = max(0.0, min(1.0, top_n))
    width_n = max(0.0, min(1.0 - left_n, width_n))
    height_n = max(0.0, min(1.0 - top_n, height_n))
    x = int(round(left_n * frame_w))
    y = int(round(top_n * frame_h))
    box_w = int(round(width_n * frame_w))
    box_h = int(round(height_n * frame_h))
    if x + box_w > frame_w:
        box_w = frame_w - x
    if y + box_h > frame_h:
        box_h = frame_h - y
    if box_w < 32 or box_h < 32 or width_n < 0.02 or height_n < 0.02:
        raise ValueError("Drag a larger box on the live view")
    return {
        "x": x,
        "y": y,
        "w": box_w,
        "h": box_h,
        "cam_id": 1 if wide else 0,
        "nx": x / frame_w,
        "ny": y / frame_h,
        "nw": box_w / frame_w,
        "nh": box_h / frame_h,
        "frame_w": frame_w,
        "frame_h": frame_h,
        "camera": "wide" if wide else "tele",
    }


def _await_box_track_reply(since: float, timeout: float = 2.0) -> int | None:
    """Reply code for cmd 14800, or None when firmware does not answer.

    ``CODE_TRACK_TRACKER_INITING`` means the tracker is still starting, so the
    wait continues until a real code or the timeout.
    """
    if _tap is None:
        return None
    deadline = time.monotonic() + timeout
    while True:
        code = _tap.response_after(CMD_TRACK_START_TRACK, since)
        if code not in (None, CODE_TRACK_TRACKER_INITING):
            return code
        if time.monotonic() >= deadline or _stop.is_set():
            return code
        time.sleep(0.05)


def _start_box_track(nx: Any, ny: Any, nw: Any, nh: Any, wide: bool = False) -> dict[str, Any]:
    """Lock object tracking on a box the user drew. Does not enter astro mode."""
    snapshot = _tap.snapshot() if _tap is not None else {}
    blocked = box_track_blocked(snapshot)
    if blocked:
        raise RuntimeError(blocked)
    wide_flag = bool(wide)
    # Cmd 14800 is the live 1920×1080 frame. The still resolution (3840×2160
    # on DWARF 3 tele) would place the box in the wrong half of that frame.
    # A result that comes back in the doubled still frame is scaled later.
    rect = box_track_rect(_LINKAGE_W, _LINKAGE_H, nx, ny, nw, nh, wide=wide_flag)
    from dwarf_python_api.proto import track_pb2

    message = track_pb2.ReqStartTrack()
    message.x = int(rect["x"])
    message.y = int(rect["y"])
    message.w = int(rect["w"])
    message.h = int(rect["h"])
    message.cam_id = int(rect["cam_id"])
    camera = str(rect["camera"])
    log(
        f"Box lock on the {camera} frame "
        f"({rect['x']}, {rect['y']}, {rect['w']}×{rect['h']})"
    )
    since = time.monotonic()
    if send_without_response(message, CMD_TRACK_START_TRACK, _MODULE_TRACK) is False:
        raise RuntimeError("Box lock failed to start")
    code = _await_box_track_reply(since)
    if box_track_reply_failed(code):
        raise RuntimeError(f"Box lock failed: {_error_name(int(code))}")
    if _tap is not None:
        _tap.update(
            {
                "tracking_state": "running",
                "tracking_kind": "object",
                "tracking_target": "Box lock",
                "goto_state": "idle",
                "track_box": True,
                "track_box_nx": rect["nx"],
                "track_box_ny": rect["ny"],
                "track_box_nw": rect["nw"],
                "track_box_nh": rect["nh"],
                "track_box_frame_w": int(rect["frame_w"]),
                "track_box_frame_h": int(rect["frame_h"]),
                "track_box_camera": camera,
            },
            force=True,
        )
    return {"ok": True, "kind": "object", "name": "Box lock", **rect}


def _start_tracking(target_name: str = "") -> dict[str, Any]:
    """Lock object tracking on the star already in the tele center."""
    if _ensure_astro_mode(enter_camera=False) is False:
        raise RuntimeError("Could not enter astro mode")
    snapshot = _tap.snapshot() if _tap is not None else {}
    if snapshot.get("tracking_state") == "running" and not snapshot.get("track_box"):
        log("Already tracking", "notice")
        return {"ok": True, "already": True, "kind": snapshot.get("tracking_kind") or "object"}
    from dwarf_python_api.proto import track_pb2

    wide = str(_device.get("camera") or "") == "wide"
    frame_w = snapshot.get("wide_width") if wide else snapshot.get("tele_width")
    frame_h = snapshot.get("wide_height") if wide else snapshot.get("tele_height")
    x, y, box_w, box_h, cam_id = object_track_box(frame_w, frame_h, wide=wide)
    message = track_pb2.ReqStartTrack()
    message.x = int(x)
    message.y = int(y)
    message.w = int(box_w)
    message.h = int(box_h)
    message.cam_id = int(cam_id)
    name = str(target_name or "").strip() or "Live view"
    camera = "wide" if wide else "tele"
    log(f"Object track box on the {camera} center ({x}, {y}, {box_w}×{box_h}) ({name})")
    if send_without_response(message, CMD_TRACK_START_TRACK, _MODULE_TRACK) is False:
        raise RuntimeError("Object tracking failed to start")
    if _tap is not None:
        _tap.update(
            {
                "tracking_state": "running",
                "tracking_kind": "object",
                "tracking_target": name,
                "goto_state": "idle",
                **track_box_off(),
            },
            force=True,
        )
    return {"ok": True, "kind": "object", "name": name, "x": x, "y": y, "cam_id": cam_id}


def _set_feature_frame_count(count: int) -> bool:
    """Set Astro img_to_take. This is the frame total a DSO capture runs.

    The general stackCount parameter can change without this. The capture
    then stays on the firmware default, 999.
    """
    from dwarf_python_api.proto import camera_pb2

    message = camera_pb2.ReqSetFeatureParams()
    message.param.hasAuto = False
    message.param.auto_mode = 1
    message.param.id = 1
    message.param.mode_index = 1
    message.param.index = 0
    message.param.continue_value = int(count)
    return send_without_response(message, 10037, 1) is not False


def _set_general_stack_count(count: int, *, wide: bool) -> bool:
    """Write the settings-catalog stackCount for one camera."""
    from dwarf_python_api.lib.dwarf_utils import (
        PARAM_ID_ASTRO_STACK_COUNT_TELE,
        PARAM_ID_ASTRO_STACK_COUNT_WIDE,
    )
    from dwarf_python_api.proto import param_pb2

    message = param_pb2.ReqSetGeneralIntParam()
    message.param_id = PARAM_ID_ASTRO_STACK_COUNT_WIDE if wide else PARAM_ID_ASTRO_STACK_COUNT_TELE
    message.value = int(count)
    return send_without_response(message, 16703, 15) is not False


# Photo stills are technique 1. DSO stacking is technique 2.
_AUTO_PARAM_TECH = {1: 1, 2: 2}
_AUTO_PARAM_CAMERA = {"tele": 0, "wide": 1}


def photo_exposure_param_id(camera: str, model: str) -> int:
    """PHOTO shutter parameter. Wide on DWARF II uses its own id."""
    from dwarf_python_api.lib import dwarf_utils

    if camera == "wide" and model == "Dwarf II":
        return int(dwarf_utils.PARAM_ID_PHOTO_WIDE_EXPOSURE_D2)
    if camera == "wide":
        return int(dwarf_utils.PARAM_ID_PHOTO_WIDE_EXPOSURE)
    return int(dwarf_utils.PARAM_ID_PHOTO_TELE_EXPOSURE)


def photo_auto_sets_exposure_mode(tech: int, enabled: bool) -> bool:
    """PHOTO has no ``autoParams`` record. Mode 0 is that mode's auto shutter.

    DSO uses ``ReqSetAutoParam`` (tech 2). The same packet in PHOTO leaves
    the manual shutter where it is.
    """
    return int(tech) == 1 and bool(enabled)


def _set_photo_exposure_auto(camera: str) -> bool:
    """Put one PHOTO camera's shutter into firmware auto mode."""
    from dwarf_python_api.proto import param_pb2

    message = param_pb2.ReqSetExposure()
    message.param_id = photo_exposure_param_id(camera, str(_device.get("model") or ""))
    message.mode = 0
    message.value = 0
    log(f"Photo auto exposure ({camera})…", "sdk")
    return send_without_response(message, 16700, 15) is not False


def _set_auto_params(camera: str, tech: int, enabled: bool) -> bool:
    """Turn the mobile app's Auto Parameters switch on or off for one camera.

    CMD 16706 on the camera-params module. ``camera_type`` 0 is tele and 1 is
    wide, matching the temperature notify. ``is_auto`` false restores manual
    exposure, gain, and stack count. PHOTO also needs the shutter mode set to
    auto, because that mode's catalog has no Auto Parameters record.
    """
    from dwarf_python_api.proto import param_pb2

    message = param_pb2.ReqSetAutoParam()
    message.camera_type = _AUTO_PARAM_CAMERA[camera]
    message.shooting_tech = int(tech)
    message.is_auto = bool(enabled)
    state = "on" if enabled else "off"
    log(f"Auto parameters {state} ({camera})…", "sdk")
    ok = send_without_response(message, 16706, 15) is not False
    if photo_auto_sets_exposure_mode(tech, enabled):
        ok = _set_photo_exposure_auto(camera) and ok
    return ok


def _clear_auto_params(result: Any, mode_id: int) -> list[str]:
    """Disable Auto Parameters on each camera that currently has it on."""
    tech = _AUTO_PARAM_TECH.get(int(mode_id))
    if tech is None:
        return []
    mini = str(_device.get("model") or "") == "Dwarf Mini"
    cleared: list[str] = []
    for camera in auto_parameter_cameras(result):
        if camera == "wide" and mini:
            continue
        if camera not in _AUTO_PARAM_CAMERA:
            continue
        if _set_auto_params(camera, tech, False):
            cleared.append(camera)
            log(f"Auto parameters turned off for {camera}", "notice")
    return cleared


def _set_stack_count(args: tuple[Any, ...] | list[Any]) -> bool:
    """Apply one DSO frame total to the capture and to both cameras.

    Tele and wide each keep a stackCount. Wide is left at 999 until it is
    written on its own. The capture itself uses Astro img_to_take.
    """
    count = _param_int(args[0] if args else None)
    if count is None or count < 1 or count > 999:
        raise RuntimeError("Stack count must be from 1 to 999")
    frames = int(count)
    log(f"Stack count {frames}…", "sdk")
    wrote = _set_feature_frame_count(frames)
    wrote = _set_general_stack_count(frames, wide=False) or wrote
    wrote = _set_general_stack_count(frames, wide=True) or wrote
    if not wrote:
        return False
    _device["frame_count"] = frames
    if _tap is not None:
        _tap.update({"stack_count": frames, "wide_stack_count": frames}, force=True)
    return True


def _apply_stack_format(value: Any) -> None:
    """Write the saved subframe format. 2 is FITS and 3 is TIFF."""
    fmt = firmware_stack_format(value)
    if fmt is None:
        return
    if sdk_call("set_stack_format", fmt) is False:
        raise RuntimeError("Could not set stack format")


def _prepare_manual_stack(camera: str = "", count: Any = None, stack_format: Any = None) -> tuple[str, list[Any]]:
    """Enter astro mode and write the DSO stackCount used for a live stack."""
    if _ensure_astro_mode(enter_camera=False) is False:
        raise RuntimeError("Could not enter astro mode")
    _apply_stack_format(stack_format)
    choice = str(camera or _device.get("camera") or "tele").strip().lower()
    if not device_supports_wide(_device.get("model")) and choice == "wide":
        raise RuntimeError("The Dwarf Mini only has a telephoto camera")
    _device["camera"] = choice
    defaults = capture_defaults_from_dict(_device.get("capture_defaults") or {})
    chosen = _param_int(count)
    if chosen is None or chosen < 1:
        chosen = resolved_frame_count(_device.get("frame_count"), defaults)
    if sdk_call("set_count", chosen, choice) is False:
        raise RuntimeError("Could not set stack count")
    _device["frame_count"] = chosen
    operation = "wide_astro" if choice == "wide" else "astro"
    ir_index = _ir_index(_device.get("ir_filter"))
    args = [ir_index] if operation == "astro" else []
    return operation, args


def _start_manual_stack(camera: str = "", count: Any = None, stack_format: Any = None) -> bool:
    """Start live stacking without waiting for the run to finish."""
    if not _session_active.is_set():
        # stop_all leaves _stop set after the session is gone. A live stack
        # is not a session; that latch must not cancel the dark-frame prompt.
        _stop.clear()
    _begin_dark_prompt_run(True, _DARK_PROMPT_LIMIT_S)
    _clear_stack_exposure()
    snapshot = _tap.snapshot() if _tap is not None else {}
    if _capture_running(snapshot):
        raise RuntimeError("Stack is already running")
    operation, args = _prepare_manual_stack(camera, count, stack_format)
    _start_capture("Stack", operation, args)
    return True


def _goto_target(
    name: str,
    ra: float,
    dec: float,
    target_name: str,
    *,
    v3_model: bool,
    release_stack: bool = False,
) -> None:
    """GOTO one mosaic pane. Reopen the tele camera and retry if needed.

    A finished stack leaves DSO mode on with the tele camera closed, so the
    next 11002 often comes back TELE_CLOSED. Leftover stop_goto can also
    keep goto_state=stopping; that must not be treated as this slew.
    After a pane stack, stop_goto plus 11002 stays FUNCTION_BUSY until
    GoLive releases the capture function. Close the stack first, then slew.
    """
    released = False
    if release_stack:
        _release_stack_for_goto()
        released = True
    else:
        _stop_tracking_for_goto(f"Stopping tracking before {name}")
    deadline = time.monotonic() + _GOTO_BUSY_TIMEOUT_S
    camera_retried = False
    while True:
        started = time.monotonic()
        try:
            if sdk_call("goto", ra, dec, target_name, False) is False:
                raise RuntimeError(f"{name} failed")
            if v3_model:
                _await_operation(name, "goto", started)
            return
        except RuntimeError as exc:
            if _stop.is_set():
                raise
            if _goto_needs_camera_reopen(exc) and not camera_retried:
                camera_retried = True
                deadline = time.monotonic() + _GOTO_BUSY_TIMEOUT_S
                log(f"{name}: tele camera was closed or the slew never started; opening it and retrying", "warning")
                _reopen_astro_camera()
                if _goto_never_started_error(exc):
                    unwind = time.monotonic() + 15.0
                    while time.monotonic() < unwind:
                        if _stop.is_set():
                            raise InterruptedError("Session stopped")
                        snapshot = _tap.snapshot() if _tap is not None else {}
                        if not _goto_busy(snapshot) and snapshot.get("tracking_state") != "running":
                            break
                        time.sleep(0.25)
                continue
            if _engine_busy_error(exc):
                snapshot = _tap.snapshot() if _tap is not None else {}
                if v3_model and _goto_started(snapshot.get("goto_state")):
                    log(f"{name}: a slew is already running; waiting for it to finish", "notice")
                    _await_operation(
                        name,
                        "goto",
                        started,
                        ignore_codes=_CAPTURE_BUSY_CODES,
                    )
                    return
                if not released:
                    released = True
                    deadline = time.monotonic() + _GOTO_BUSY_TIMEOUT_S
                    log(f"{name}: astro engine still busy; closing leftover capture and retrying", "warning")
                    _release_stack_for_goto()
                    continue
                if time.monotonic() >= deadline:
                    raise
                log(
                    f"{name}: astro engine still busy; retrying in {int(_CAPTURE_BUSY_RETRY_S)} s",
                    "warning",
                )
                _wait_seconds(_CAPTURE_BUSY_RETRY_S, "Waiting for the astro engine")
                continue
            if _goto_terminal_fail(exc):
                raise RuntimeError(f"{name} failed: {_goto_fail_reason(exc)}") from exc
            raise


def _stack_mosaic(
    panes: list[Any],
    camera: str = "",
    start_index: int = 1,
    join_current: bool = False,
    prompt_darks: bool = False,
    stack_format: Any = None,
    frame_count: Any = None,
) -> bool:
    """GOTO each planned pane and stack it. Stoppable like a session."""
    global _session_phase, _stop_phase
    _begin_dark_prompt_run(prompt_darks, _DARK_PROMPT_LIMIT_S if prompt_darks else 0)
    _clear_stack_exposure()
    if not isinstance(panes, list) or not panes:
        raise RuntimeError("Mosaic has no panes")
    if str(camera or "").strip().lower() == "wide":
        log("Mosaic stack stays on the tele camera", "notice")
    operation, args = _prepare_manual_stack(
        mosaic_stack_camera(camera).value,
        frame_count,
        stack_format,
    )
    _stop.clear()
    if prompt_darks:
        _offer_darks_before_alignment("Stack", wide=False)
    _session_active.set()
    _session_phase = None
    v3_model = _device.get("model") in ("Dwarf 3", "Dwarf Mini")
    completed = False
    total = len(panes)
    try:
        resume_from = max(1, int(start_index or 1))
    except (TypeError, ValueError):
        resume_from = 1
    join_first = bool(join_current)
    stacked_previous = False

    def report(pane: int, step: str, wait_seconds: float = 0) -> None:
        emit({
            "event": "progress",
            "session_id": "live-mosaic",
            "step": step,
            "pane": pane,
            "total": total,
            "wait_seconds": wait_seconds,
        })

    try:
        for item in panes:
            if _stop.is_set():
                raise InterruptedError("Session stopped")
            if not isinstance(item, dict):
                raise RuntimeError("Mosaic pane is missing coordinates")
            try:
                index = max(1, int(item.get("index") or 0))
                ra = float(item["ra_hours"])
                dec = float(item["dec_degrees"])
            except (TypeError, ValueError, KeyError) as exc:
                raise RuntimeError("Mosaic pane is missing coordinates") from exc
            if ra != ra or dec != dec:
                raise RuntimeError("Mosaic pane is missing coordinates")
            if index < resume_from:
                continue
            name = str(item.get("name") or f"Pane {index}").strip() or f"Pane {index}"
            if join_first and index == resume_from:
                join_first = False
                snapshot = _tap.snapshot() if _tap is not None else {}
                if _capture_running(snapshot):
                    log(f"Joining in-progress mosaic pane {index}/{total}", "notice")
                    report(index, f"Stacking pane {index}/{total}")
                    _session_phase = operation
                    _wait_for_capture_end(
                        on_progress=lambda text, pane=index: report(pane, text),
                        name=f"Waiting for pane {index}",
                    )
                    if _stop.is_set():
                        raise InterruptedError("Session stopped")
                    report(index, f"Pane {index}/{total} complete")
                    stacked_previous = True
                    continue
                log(
                    f"Mosaic pane {index}/{total} capture already stopped; retrying the pane",
                    "notice",
                )
                stacked_previous = True
            report(index, f"GOTO pane {index}/{total}")
            log(f"Mosaic pane {index}/{total} → RA {ra:.4f}h Dec {dec:+.3f}° ({name})")
            _session_phase = "goto"
            try:
                _goto_target(
                    f"GOTO pane {index}",
                    ra,
                    dec,
                    name,
                    v3_model=v3_model,
                    release_stack=stacked_previous,
                )
            except InterruptedError:
                raise
            except RuntimeError as exc:
                message = mosaic_pane_goto_fail_message(
                    pane=index,
                    total=total,
                    ra=ra,
                    dec=dec,
                    name=name,
                    error=exc,
                )
                log(message, "error")
                report(index, f"GOTO pane {index}/{total} failed")
                raise RuntimeError(message) from exc
            _wait_for_capture_slot(lambda text, pane=index, **_k: report(pane, text))
            _reset_session_capture({
                "camera": {"frame_count": _device.get("frame_count")},
                "target": {"name": name},
            })
            _wait_seconds(
                _MOSAIC_TRACK_SETTLE_S,
                "Settling before stack",
                lambda text, pane=index, **_k: report(pane, text),
            )
            report(index, f"Stacking pane {index}/{total}")
            _session_phase = operation
            _start_capture(f"Stack pane {index}", operation, args)
            _wait_for_capture_end(
                on_progress=lambda text, pane=index: report(pane, text),
                name=f"Waiting for pane {index}",
            )
            if _stop.is_set():
                raise InterruptedError("Session stopped")
            report(index, f"Pane {index}/{total} complete")
            stacked_previous = True
            if index < total:
                _wait_seconds(3, "Settling after pane stack", lambda text, pane=index, **_k: report(pane, text))
        completed = True
        return True
    finally:
        leftover = not completed and not _stop.is_set()
        phase = _session_phase
        _session_active.clear()
        _session_phase = None
        if leftover:
            _stop_phase = phase
            try:
                log("Stopping leftover telescope activity after mosaic ended", "warning")
                stop_all(include_motors=False)
            except Exception as exc:
                log(f"Could not stop leftover activity: {exc}", "warning")


def _polar_position_stopped() -> None:
    if _stop.is_set():
        raise InterruptedError("Session stopped" if _session_active.is_set() else "Polar positioning stopped")


def polar_position() -> bool:
    """Home both axes and slew to the polar-alignment pose (POLAR POS)."""
    global _motors_unhomed
    function = getattr(_api, "motor_action", None) if _api is not None else None
    if function is None:
        raise RuntimeError("motor_action is not available in this SDK")
    model = str(_device.get("model") or "")
    if model == "Dwarf Mini":
        # Mini rotation has no home sensor. Pitch reset is 6; pitch slew is 11.
        steps = ((6, "Resetting pitch motor"), (11, "Slewing pitch to polar pose"))
    elif model == "Dwarf 3":
        steps = ((5, "Resetting rotation motor"), (6, "Resetting pitch motor"), (9, "Slewing rotation to polar pose"), (7, "Slewing pitch to polar pose"))
    else:
        steps = ((5, "Resetting rotation motor"), (6, "Resetting pitch motor"), (2, "Slewing rotation to polar pose"), (3, "Slewing pitch to polar pose"))
    for action, label in steps:
        _polar_position_stopped()
        result = _invoke_sdk("polar_position", function, action, label=label)
        _polar_position_stopped()
        if result is False:
            return False
    _motors_unhomed = False
    return True


def stop_polar_position() -> bool:
    """Halt both axes after POLAR POS is interrupted.

    CMD_STEP_MOTOR_STOP (14002) stops the stepper that polar positioning
    started. Joystick stop (14008) is a different command and unhomes the
    mount, so it is not used here.
    """
    global _motors_unhomed
    from dwarf_python_api.proto import motor_control_pb2

    aborted = _stop.is_set()
    ok = True
    for motor_id in (1, 2):
        message = motor_control_pb2.ReqMotorStop()
        message.id = motor_id
        if send_without_response(message, 14002, 6) is False:
            ok = False
    if aborted:
        _motors_unhomed = True
    if not _session_active.is_set():
        _stop.clear()
    return ok


def restack_begin(dirs: list[str]) -> dict[str, Any]:
    """Ask the telescope to stack finished astronomy sessions into one new session."""
    paths = restack_session_dirs(dirs)
    if len(paths) < 2:
        return {
            "ok": False,
            "phase": "check",
            "message": "Select at least two astronomy sessions on the telescope",
        }
    if not _connected.is_set():
        return {"ok": False, "phase": "check", "message": "Telescope is not connected"}
    check_fn = getattr(_api, "perform_check_restackable", None) if _api is not None else None
    start_fn = getattr(_api, "perform_start_restack", None) if _api is not None else None
    if check_fn is None or start_fn is None:
        return {"ok": False, "phase": "check", "message": "This telescope API cannot restack sessions"}
    try:
        check = _invoke_sdk("restack_check", check_fn, paths, label="Check megastack")
    except Exception as exc:
        return {"ok": False, "phase": "check", "message": str(exc) or "Restack check failed"}
    if not isinstance(check, dict) or not check.get("ok"):
        payload = check if isinstance(check, dict) else None
        return {**(payload or {}), "ok": False, "phase": "check", "message": restack_result_text(payload)}
    try:
        started = _invoke_sdk("restack_start", start_fn, paths, label="Start megastack")
    except Exception as exc:
        return {"ok": False, "phase": "start", "message": str(exc) or "Restack did not start"}
    if not isinstance(started, dict) or not started.get("ok"):
        payload = started if isinstance(started, dict) else None
        return {**(payload or {}), "ok": False, "phase": "start", "message": restack_result_text(payload)}
    return {**started, "ok": True, "phase": "start", "message": restack_result_text(started)}


def restack_stop() -> dict[str, Any]:
    """Stop a megastack the telescope is running."""
    if not _connected.is_set():
        return {"ok": False, "phase": "stop", "message": "Telescope is not connected"}
    stop_fn = getattr(_api, "perform_stop_restack", None) if _api is not None else None
    if stop_fn is None:
        return {"ok": False, "phase": "stop", "message": "This telescope API cannot stop a restack"}
    try:
        stopped = _invoke_sdk("restack_stop", stop_fn, label="Stop megastack")
    except Exception as exc:
        return {"ok": False, "phase": "stop", "message": str(exc) or "Restack stop failed"}
    if not isinstance(stopped, dict) or not stopped.get("ok"):
        payload = stopped if isinstance(stopped, dict) else None
        text = restack_result_text(payload) if payload else "The telescope did not stop the restack"
        return {**(payload or {}), "ok": False, "phase": "stop", "message": text}
    return {**stopped, "ok": True, "phase": "stop", "message": "Stopping the restack"}


def restack_progress() -> dict[str, Any]:
    """Latest megastack task reported on this connection.

    A running record stays in the client after the telescope goes idle. An
    idle notice newer than that record means the restack has finished.
    """
    empty = {"running": False, "ended": False, "state": "", "result_dir": "", "updated": 0.0, "detail": ""}
    try:
        from dwarf_python_api.lib import websockets_utils
        from dwarf_python_api.proto import notify_pb2, task_center_pb2
    except Exception:
        return empty
    client = getattr(websockets_utils, "client_instance", None)
    if client is None:
        return empty
    try:
        task_id = int(task_center_pb2.TaskId.Value("TASK_ID_ASTRO_MULTI_STACK"))
        idle_id = int(task_center_pb2.TaskId.Value("TASK_ID_IDLE"))
    except Exception:
        return empty
    states = getattr(client, "task_states", None) or {}
    if not isinstance(states, dict):
        states = {}
    entry = states.get(task_id)
    if not isinstance(entry, dict):
        entry = {}
    state_name = ""
    if entry.get("state") is not None:
        try:
            state_name = notify_pb2.OperationState.Name(int(entry["state"]))
        except (TypeError, ValueError):
            state_name = ""
    try:
        updated = float(entry.get("updated") or 0)
    except (TypeError, ValueError):
        updated = 0.0
    idle = states.get(idle_id)
    try:
        idle_updated = float(idle.get("updated") or 0) if isinstance(idle, dict) else 0.0
    except (TypeError, ValueError):
        idle_updated = 0.0
    try:
        active = getattr(client, "active_task_id", None)
        active_id = int(active) if active is not None else None
    except (TypeError, ValueError):
        active_id = None
    result_dir = str(entry.get("result_dir") or "")
    running = state_name in {"OPERATION_STATE_RUNNING", "OPERATION_STATE_STOPPING"} or active_id == task_id
    ended = state_name in {"OPERATION_STATE_STOPPED", "OPERATION_STATE_IDLE"}
    if (
        active_id in {None, idle_id}
        and state_name == "OPERATION_STATE_RUNNING"
        and updated > 0
        and idle_updated >= updated
    ):
        running = False
        ended = True
        updated = idle_updated
    name = result_dir.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if running and state_name == "OPERATION_STATE_STOPPING":
        detail = "Stopping the restack"
    elif running:
        detail = f"Stacking on the telescope · {name}" if name else "Stacking on the telescope"
    elif ended:
        detail = f"Megastack finished · {name}" if name else "Megastack finished"
    else:
        detail = ""
    return {
        "running": running,
        "ended": ended,
        "state": state_name,
        "result_dir": result_dir,
        "updated": updated,
        "detail": detail,
    }


def dispatch(message: dict[str, Any]) -> Any:
    command = message["command"]
    if command == "configure":
        return configure(message["device"])
    if command == "connect":
        claimed = message.get("claimed_ips")
        if claimed is not None:
            _device["_claimed_ips"] = list(claimed)
        return connect()
    if command == "run_session":
        session = dict(message["session"] or {})
        if message.get("stack_format") is not None:
            session["stack_format"] = message.get("stack_format")
        if message.get("mosaic_continue"):
            session["mosaic_continue"] = True
        return run_session(
            session,
            prompt_darks=bool(message.get("prompt_darks")),
            dark_timeout_s=float(message.get("dark_timeout_s") or 0),
        )
    if command == "stop_all":
        return stop_all()
    if command == "telemetry":
        return _tap.snapshot() if _tap else {}
    if command == "leave_panorama_mode":
        return _leave_panorama_mode()
    if command == "device_state":
        if not _connected.is_set() and message.get("internal"):
            return False
        result = sdk_call("device_state")
        if _tap is not None:
            _tap.flush()
        return serializable_state(result)
    if command == "stack_status":
        return serializable_state(sdk_call(command))
    if command == "album_list":
        args = list(message.get("args") or [])
        limit = int(args[0]) if args else 12
        camera = str(args[1]) if len(args) > 1 else ""
        return album_list(limit, camera)
    if command == "album_download":
        args = list(message.get("args") or [])
        return album_download(
            str(args[0] if args else ""),
            str(args[1] if len(args) > 1 else ""),
            str(args[2] if len(args) > 2 else ""),
        )
    if command == "astro_sessions_list":
        return astro_sessions_list()
    if command == "album_camera_list":
        return album_camera_media_list()
    if command == "album_folder_list":
        args = list(message.get("args") or [])
        return album_folder_list(str(args[0] if args else message.get("folder") or ""))
    if command == "album_delete":
        args = list(message.get("args") or [])
        items = args[0] if args else message.get("items") or []
        if not isinstance(items, list):
            items = []
        return album_delete(items)
    if command == "dark_library_list":
        include_wide = message.get("include_wide")
        if include_wide is None:
            include_wide = str(_device.get("model") or "") != "Dwarf Mini"
        return dark_library_list(bool(include_wide))
    if command == "dark_library_delete":
        frames = message.get("frames") or []
        if not isinstance(frames, list):
            frames = []
        return dark_library_delete(frames)
    if command == "dark_library_capture":
        try:
            bin_index = int(message.get("bin_index") or 0)
        except (TypeError, ValueError):
            bin_index = 0
        return dark_library_capture(
            str(message.get("camera") or "tele"),
            str(message.get("exposure") or ""),
            message.get("gain"),
            bin_index,
        )
    if command == "album_folder_download":
        args = list(message.get("args") or [])
        return album_folder_download(
            str(args[0] if args else ""),
            str(args[1] if len(args) > 1 else ""),
            str(args[2] if len(args) > 2 else ""),
        )
    if command == "astro_session_download":
        args = list(message.get("args") or [])
        return astro_session_download(
            str(args[0] if args else ""),
            str(args[1] if len(args) > 1 else ""),
        )
    if command == "astro_stack_result_image":
        args = list(message.get("args") or [])
        try:
            since = int(message.get("since") if message.get("since") not in (None, "") else (args[2] if len(args) > 2 else 0) or 0)
        except (TypeError, ValueError):
            since = 0
        return astro_stack_result_image(
            str(message.get("target") or (args[0] if args else "") or ""),
            str(message.get("camera") or (args[1] if len(args) > 1 else "") or ""),
            since,
        )
    if command == "restack_begin":
        return restack_begin(list(message.get("dirs") or []))
    if command == "restack_stop":
        return restack_stop()
    if command == "restack_status":
        return restack_progress()
    if command == "polar_position":
        _offer_darks_before_manual_alignment("Stack")
        return polar_position()
    if command == "stop_polar_position":
        return stop_polar_position()
    if command == "track":
        args = list(message.get("args") or [])
        return _start_tracking(str(args[0]) if args else "")
    if command == "box_track":
        args = list(message.get("args") or [])
        return _start_box_track(
            args[0] if args else 0,
            args[1] if len(args) > 1 else 0,
            args[2] if len(args) > 2 else 0,
            args[3] if len(args) > 3 else 0,
            bool(args[4]) if len(args) > 4 else False,
        )
    if command == "sky_track":
        args = list(message.get("args") or [])
        return _start_sky_track(
            args[0] if args else None,
            args[1] if len(args) > 1 else None,
            str(args[2]) if len(args) > 2 else "",
        )
    if command == "stack":
        args = list(message.get("args") or [])
        return _start_manual_stack(
            str(args[0]) if args else "",
            args[1] if len(args) > 1 else None,
            args[2] if len(args) > 2 else None,
        )
    if command == "stack_mosaic":
        args = list(message.get("args") or [])
        panes = message.get("panes")
        if panes is None and args:
            panes = args[0]
        camera = str(message.get("camera") or (args[1] if len(args) > 1 else "") or "")
        try:
            start_index = int(message.get("start_index") or 1)
        except (TypeError, ValueError):
            start_index = 1
        return _stack_mosaic(
            panes if isinstance(panes, list) else [],
            camera,
            start_index=start_index,
            join_current=bool(message.get("join_current")),
            prompt_darks=bool(message.get("prompt_darks")),
            stack_format=message.get("stack_format"),
            frame_count=message.get("frame_count"),
        )
    if command == "read_camera":
        args = list(message.get("args") or [])
        mode_id = int(args[0]) if args else 1
        return serializable_state(sdk_call("read_camera", mode_id))
    if command == "set_auto_params":
        args = list(message.get("args") or [])
        if camera_param_unchanged(
            "set_auto_params",
            args,
            _tap.snapshot() if _tap is not None else {},
            _device if isinstance(_device, dict) else {},
        ):
            return True
        camera = _param_camera(args)
        enabled = args[1] if len(args) > 1 else (args[0] if args else False)
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
        mode_id = _param_int(args[2]) if len(args) > 2 else _shooting_int((_tap.snapshot() if _tap else {}).get("shooting_mode"))
        tech = _AUTO_PARAM_TECH.get(int(mode_id or 0))
        if tech is None or camera not in _AUTO_PARAM_CAMERA:
            return False
        ok = _set_auto_params(camera, tech, bool(enabled))
        if ok and _tap is not None:
            key = "auto_parameters_wide" if camera == "wide" else "auto_parameters_tele"
            _tap.update({key: bool(enabled)}, force=True)
        return ok
    if command == "set_camera":
        args = list(message.get("args") or [])
        choice = str(args[0] if args else "").strip().lower()
        if choice in {"tele", "wide"} and isinstance(_device, dict):
            _device["camera"] = choice
        return True
    if command == "photo" and str(_device.get("camera") or "") == "wide":
        command = "wide_photo"
    if command == "disconnect":
        # Firmware keeps this client as host until SET_MASTERLOCK(false).
        # The socket close alone leaves the telescope looking connected.
        # host_release goes through connect_socket, which opens that socket
        # when none is up and then waits for a reply. A connect that never
        # reached the telescope has no lock to drop, so cancelling it must
        # not start that attempt.
        opened = _control_client_open()
        if opened:
            try:
                _sdk_call_bounded("host_release", 8.0)
            except Exception as exc:
                log(f"Host release skipped: {exc}", "debug")
        _mark_disconnected()
        if opened or _sdk_socket()[0] is not None:
            return sdk_call("disconnect")
        return True
    if command in {"reboot", "power_down"}:
        _mark_disconnected()
        return sdk_call(command)
    if command in {"calibrate", "autofocus", "infinity", "polar", "track", "stack"}:
        # Already in DSO after connect: ENTER_CAMERA / SWITCH_SHOOTING_MODE(2)
        # can sit on the SDK's 150 s reply wait. Reopen only on TELE_CLOSED.
        if _ensure_astro_mode(enter_camera=False) is False:
            return False
        if command in {"calibrate", "polar"}:
            _offer_darks_before_manual_alignment("Stack")
    if command == "astro_mode":
        result = _ensure_astro_mode()
        if result is not False:
            request_state_refresh()
        return result
    if command == "photo_mode":
        # A leftover stacking JPEG makes the SDK mode switch wait 150 s per
        # step and blocks the next GOTO. Refuse that switch here.
        result = _enter_photo_mode()
        if result is not False:
            _remember_shooting(_PHOTO_SHOOTING_MODE, _PHOTO_STILL_TECH)
        request_state_refresh()
        return result
    if command == "enter_camera":
        return _enter_astro_camera()
    if command == "open_camera":
        # Legacy TELE open can sit on the SDK's 150 s wait after wide is up.
        # Bound it so a reconnect IDR kick cannot freeze the worker.
        return _sdk_call_bounded(command, 8.0)
    if command == "set_preview_quality":
        # V3 tele open / IDR kick. Official app sends this after enter
        # camera. A missing reply must not sit on the SDK's 150 s wait.
        args = list(message.get("args") or [])
        try:
            level = int(args[0]) if args else 1
        except (TypeError, ValueError):
            level = 1
        return _sdk_call_bounded(command, 8.0, level)
    if command == "set_auto_calibration":
        # Firmware often already has this flag. The V3 setter then never
        # replies and the SDK sits on its 150 s wait, freezing connect.
        return _sdk_call_bounded(command, 8.0, *list(message.get("args") or []))
    if command == "autofocus":
        # Astro AF mode 0. Mode 1 is infinity (the INFINITY pad).
        result = sdk_call("autofocus", False)
    elif command == "infinity":
        result = sdk_call("autofocus", True)
    else:
        if command in _CAPTURE_TECHNIQUES:
            if _ensure_capture_technique(_CAPTURE_TECHNIQUES[command]) is False:
                return False
        result = sdk_call(command, *message.get("args", []))
        if result is not False:
            if command == "shooting_mode":
                args = list(message.get("args") or [])
                if args:
                    mode = _shooting_int(args[0])
                    tech = _shooting_int(args[1]) if len(args) > 1 else None
                    if mode is not None:
                        _remember_shooting(mode, tech)
            elif command in {"photo", "wide_photo"}:
                _remember_shooting(_PHOTO_SHOOTING_MODE, _PHOTO_STILL_TECH, photo_primed=True)
            elif command == "set_binning":
                args = list(message.get("args") or [])
                if args:
                    _remember_bin_index(args[0])
    if command in _REFRESH_AFTER and result is not False:
        request_state_refresh()
    return result


def execute(message: dict[str, Any]) -> None:
    request_id = message.get("id")
    internal = bool(message.get("internal"))
    try:
        result = dispatch(message)
        if not internal:
            if message.get("command") == "photo_mode" and result is False:
                emit({
                    "event": "response",
                    "id": request_id,
                    "ok": False,
                    "error": "Tele camera stayed on the stacking JPEG stream",
                })
                return
            emit({"event": "response", "id": request_id, "ok": True, "result": result})
    except Exception as exc:
        if internal:
            log(f"Background {message.get('command')} failed: {exc}", "debug")
            return
        # Step failures and stops are expected outcomes; only dump real crashes.
        if not isinstance(exc, (RuntimeError, InterruptedError, NotImplementedError, TimeoutError)):
            traceback.print_exc(file=sys.stderr)
        emit({"event": "response", "id": request_id, "ok": False, "error": str(exc)})


def enqueue_command(message: dict[str, Any], priority: int = _PRIORITY_NORMAL) -> None:
    """Queue a command; keep only the newest joystick vector before a move, stop, or nudge."""
    command = message.get("command")
    superseded: list[dict[str, Any]] = []
    if command in ("joystick", "stop_motors", "joystick_nudge"):
        with _commands.mutex:
            retained = []
            for item in _commands.queue:
                if item[2].get("command") == "joystick":
                    superseded.append(item[2])
                else:
                    retained.append(item)
            _commands.queue.clear()
            _commands.queue.extend(retained)
            heapq.heapify(_commands.queue)
    for queued in superseded:
        emit({
            "event": "response",
            "id": queued.get("id"),
            "ok": True,
            "result": "superseded",
        })
    _put_command(message, priority)


_URGENT_COMMANDS = {"stop_all", "disconnect", "reboot", "power_down", "stop_polar_position"}
_SESSION_STOP_COMMANDS = {"stop_astro", "stop_wide"}


def main() -> None:
    def command_loop() -> None:
        while True:
            _priority, _sequence, message = _commands.get()
            execute(message)

    threading.Thread(target=command_loop, daemon=True).start()
    try:
        for raw in sys.stdin:
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                log(f"Invalid worker message: {raw!r}", "error")
                continue
            command = message.get("command")
            if command == "dark_prompt_reply":
                try:
                    token = int(message.get("token") or 0)
                except (TypeError, ValueError):
                    token = 0
                accept_dark_prompt_reply(token, str(message.get("choice") or ""))
                continue
            if command == "connect":
                _connecting.set()
                _connect_cancel.clear()
                enqueue_command(message)
            elif command == "stop_autofocus" and _focus_moving:
                _focus_cancel.set()
                enqueue_command(message, _PRIORITY_URGENT)
            elif command in _URGENT_COMMANDS or (
                command in _SESSION_STOP_COMMANDS and _session_active.is_set()
            ):
                # The SDK is not thread-safe, so stop/disconnect never run alongside
                # another SDK call. Instead they wake the blocked call (which then
                # fails fast) and jump ahead of everything else in the queue.
                if command == "disconnect":
                    _cancel_queued_connects()
                    if _connecting.is_set():
                        _connect_cancel.set()
                if (
                    command in {"stop_all", "stop_polar_position"}
                    or command in _SESSION_STOP_COMMANDS
                    or _session_active.is_set()
                    or _in_flight is not None
                    or _connecting.is_set()
                ):
                    request_stop(
                        "Polar positioning stopped"
                        if command == "stop_polar_position"
                        else "Session stopped"
                        if command in {"stop_all", *_SESSION_STOP_COMMANDS}
                        else "Telescope disconnected"
                    )
                enqueue_command(message, _PRIORITY_URGENT)
            else:
                enqueue_command(message)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        os._exit(0)


if __name__ == "__main__":
    main()
