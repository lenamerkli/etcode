"""Window-scoped sequential input and screenshots on the logged-in guest's X11 desktop."""
from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..api import BackendClient
from ..models import text_part
from .bash import environment
from .cancel import CancelToken
from .files import FileToolError, resolve_path
from .image import view_image
from .schemas import ToolArgumentError

log = logging.getLogger(__name__)

MAX_ACTIONS = 100
MAX_ACTIONS_TEXT = 100_000
MAX_ACTION_DURATION = 30.0
MAX_TOTAL_ACTION_DURATION = 600.0
MAX_WAIT_SECONDS = 300.0
MAX_TOTAL_WAIT_SECONDS = 600.0
MIN_MOVE_DELTA = -1000
MAX_MOVE_DELTA = 1000
MAX_TYPE_LENGTH = 65535
MIN_RESIZE = 16
DEFAULT_TAP_SECONDS = 0.025
MOVE_STEP_INTERVAL = 0.025
MAX_KEY_LENGTH = 80
MAX_KEY_PARTS = 4

_XID = re.compile(r"0x[0-9a-fA-F]{1,8}")
_KEY = re.compile(r"[A-Za-z_][A-Za-z_0-9]*|[0-9]")
_FRACTION = re.compile(r"(-?\d+)\s*/\s*(-?\d+)")
_ACTION_CALL = re.compile(r"([a-z_]+)\((.*)\)", re.DOTALL)
_BUTTONS = {"left": 1, "middle": 2, "right": 3}
_XDOTOOL_MODIFIERS = {"ctrl", "control", "alt", "meta", "shift", "super", "win"}
_ACTION_NAMES = {
    "list_windows", "screenshot", "click", "drag", "hover",
    "move", "scroll", "type", "press", "wait", "resize",
}
_DESKTOP = threading.Lock()  # tool rounds in different chats otherwise run concurrently

_X11_LOCK = threading.Lock()
_X11_LIB: Any = None
_X11_LOAD_ATTEMPTED = False


def _load_x11() -> Any:
    global _X11_LIB, _X11_LOAD_ATTEMPTED
    with _X11_LOCK:
        if not _X11_LOAD_ATTEMPTED:
            _X11_LOAD_ATTEMPTED = True
            try:
                lib = ctypes.CDLL("libX11.so.6")
                lib.XStringToKeysym.argtypes = [ctypes.c_char_p]
                lib.XStringToKeysym.restype = ctypes.c_ulong
                _X11_LIB = lib
            except OSError:
                _X11_LIB = None
        return _X11_LIB


def _validate_key(key: str) -> None:
    if not key or len(key) > MAX_KEY_LENGTH:
        raise ToolArgumentError(f"key must be 1 to {MAX_KEY_LENGTH} characters")
    parts = key.split("+")
    if len(parts) > MAX_KEY_PARTS or not all(_KEY.fullmatch(part) for part in parts):
        raise ToolArgumentError("key must be an X11 keysym or a chord such as ctrl+l")
    lib = _load_x11()
    for part in parts:
        if part.lower() in _XDOTOOL_MODIFIERS:
            continue
        if lib is not None and lib.XStringToKeysym(part.encode("ascii")) == 0:
            raise ToolArgumentError(f"unknown X11 keysym {part!r}")


@dataclass(frozen=True)
class Action:
    name: str
    raw: str
    path: str | None = None
    x1: float | None = None
    y1: float | None = None
    x2: float | None = None
    y2: float | None = None
    button: int | None = None
    duration: float | None = None
    dx: int | None = None
    dy: int | None = None
    ticks: int | None = None
    text: str | None = None
    key: str | None = None
    seconds: float | None = None
    width: int | None = None
    height: int | None = None


def _short_raw(raw: str, limit: int = 80) -> str:
    single = " ".join(raw.split())
    if len(single) <= limit:
        return single
    return single[:limit - 3] + "..."


def _split_top_level(text: str, label: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    quoted = escaped = False
    depth = 0
    for i, char in enumerate(text):
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if char == '"':
            quoted = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise ToolArgumentError(f"unexpected ')' in {label}")
        elif char == "," and depth == 0:
            pieces.append(text[start:i].strip())
            start = i + 1
    if quoted or depth != 0:
        raise ToolArgumentError(f"unterminated string or parenthesis in {label}")
    pieces.append(text[start:].strip())
    return pieces


def _parse_args(name: str, raw_args: str) -> list[str]:
    stripped = raw_args.strip()
    if not stripped:
        return []
    parts = _split_top_level(stripped, f"{name}()")
    if any(not p for p in parts):
        raise ToolArgumentError(f"empty argument in {name}()")
    return parts


def _parse_json_string(token: str, label: str) -> str:
    try:
        value = json.loads(token)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ToolArgumentError(f"{label} must be a JSON string") from exc
    if not isinstance(value, str):
        raise ToolArgumentError(f"{label} must be a JSON string")
    return value


def _parse_coord(token: str, label: str) -> float:
    frac = _FRACTION.fullmatch(token.strip())
    if frac:
        num, den = int(frac.group(1)), int(frac.group(2))
        if den == 0:
            raise ToolArgumentError(f"{label} fraction denominator must not be zero")
        value = num / den
        if not 0.0 <= value <= 1.0:
            raise ToolArgumentError(f"{label} must be between 0.0 and 1.0")
        return value
    if "/" in token:
        raise ToolArgumentError(f"{label} fractions must use integers (e.g. 100/1920)")
    try:
        value = float(token)
    except ValueError as exc:
        raise ToolArgumentError(f"{label} must be a float in [0.0, 1.0] or an integer fraction") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise ToolArgumentError(f"{label} must be between 0.0 and 1.0")
    return value


def _parse_int(token: str, label: str, lower: int | None = None, upper: int | None = None) -> int:
    if not re.fullmatch(r"-?\d+", token.strip()):
        raise ToolArgumentError(f"{label} must be an integer")
    value = int(token.strip())
    if lower is not None and value < lower:
        raise ToolArgumentError(f"{label} must be at least {lower}")
    if upper is not None and value > upper:
        raise ToolArgumentError(f"{label} must be at most {upper}")
    return value


def _parse_duration(token: str, label: str, upper: float = MAX_ACTION_DURATION) -> float:
    try:
        value = float(token)
    except ValueError as exc:
        raise ToolArgumentError(f"{label} must be a number of seconds") from exc
    if not math.isfinite(value) or value < 0 or value > upper:
        raise ToolArgumentError(f"{label} must be between 0 and {upper:g} seconds")
    return value


def _parse_button(token: str, label: str) -> int:
    btn = _BUTTONS.get(token.strip())
    if btn is None:
        raise ToolArgumentError(f"{label} must be left, middle, or right")
    return btn


def parse_actions(text: str) -> list[Action]:
    if not isinstance(text, str) or len(text) > MAX_ACTIONS_TEXT:
        raise ToolArgumentError(f"actions must be text no longer than {MAX_ACTIONS_TEXT} characters")
    raw_items = [item for item in _split_top_level(text, "actions") if item]
    if not raw_items:
        raise ToolArgumentError("actions must contain at least one action")
    if len(raw_items) > MAX_ACTIONS:
        raise ToolArgumentError(f"actions may contain at most {MAX_ACTIONS} actions")

    actions: list[Action] = []
    total_wait = 0.0
    total_action_duration = 0.0

    for item in raw_items:
        match = _ACTION_CALL.fullmatch(item)
        if not match or match.group(1) not in _ACTION_NAMES:
            raise ToolArgumentError(f"invalid action {_short_raw(item)!r}")
        name = match.group(1)
        args = _parse_args(name, match.group(2))
        raw_label = _short_raw(item)

        if name == "list_windows":
            if args:
                raise ToolArgumentError("list_windows() takes no arguments")
            actions.append(Action(name="list_windows", raw="list_windows()"))

        elif name == "screenshot":
            if len(args) > 1:
                raise ToolArgumentError("screenshot() takes at most 1 argument (optional PNG path)")
            path = None
            if args:
                path = _parse_json_string(args[0], "screenshot() path")
                if not path or "\0" in path:
                    raise ToolArgumentError("screenshot() path must be a non-empty string without NULs")
            actions.append(Action(name="screenshot", raw=raw_label, path=path))

        elif name == "click":
            if len(args) not in (3, 4):
                raise ToolArgumentError("click() requires (x, y, button[, duration])")
            x = _parse_coord(args[0], "click() x")
            y = _parse_coord(args[1], "click() y")
            button = _parse_button(args[2], "click() button")
            duration = _parse_duration(args[3], "click() duration") if len(args) == 4 else None
            if duration is not None:
                total_action_duration += duration
            actions.append(Action(name="click", raw=raw_label, x1=x, y1=y, button=button, duration=duration))

        elif name == "drag":
            if len(args) != 6:
                raise ToolArgumentError("drag() requires (x1, y1, x2, y2, button, duration)")
            x1 = _parse_coord(args[0], "drag() x1")
            y1 = _parse_coord(args[1], "drag() y1")
            x2 = _parse_coord(args[2], "drag() x2")
            y2 = _parse_coord(args[3], "drag() y2")
            button = _parse_button(args[4], "drag() button")
            duration = _parse_duration(args[5], "drag() duration")
            total_action_duration += duration
            actions.append(Action(name="drag", raw=raw_label, x1=x1, y1=y1, x2=x2, y2=y2, button=button, duration=duration))

        elif name == "hover":
            if len(args) in (2, 3):
                x1 = _parse_coord(args[0], "hover() x")
                y1 = _parse_coord(args[1], "hover() y")
                duration = _parse_duration(args[2], "hover() duration") if len(args) == 3 else None
                if duration is not None:
                    total_action_duration += duration
                actions.append(Action(name="hover", raw=raw_label, x1=x1, y1=y1, duration=duration))
            elif len(args) == 5:
                x1 = _parse_coord(args[0], "hover() x1")
                y1 = _parse_coord(args[1], "hover() y1")
                x2 = _parse_coord(args[2], "hover() x2")
                y2 = _parse_coord(args[3], "hover() y2")
                duration = _parse_duration(args[4], "hover() duration")
                total_action_duration += duration
                actions.append(Action(name="hover", raw=raw_label, x1=x1, y1=y1, x2=x2, y2=y2, duration=duration))
            else:
                raise ToolArgumentError("hover() requires (x, y[, duration]) or (x1, y1, x2, y2, duration)")

        elif name == "move":
            if len(args) != 2:
                raise ToolArgumentError("move() requires (dx, dy)")
            dx = _parse_int(args[0], "move() dx", MIN_MOVE_DELTA, MAX_MOVE_DELTA)
            dy = _parse_int(args[1], "move() dy", MIN_MOVE_DELTA, MAX_MOVE_DELTA)
            actions.append(Action(name="move", raw=raw_label, dx=dx, dy=dy))

        elif name == "scroll":
            if len(args) != 3:
                raise ToolArgumentError("scroll() requires (ticks, x, y)")
            ticks = _parse_int(args[0], "scroll() ticks", -10, 10)
            if ticks == 0:
                raise ToolArgumentError("scroll() ticks must not be zero")
            x = _parse_coord(args[1], "scroll() x")
            y = _parse_coord(args[2], "scroll() y")
            actions.append(Action(name="scroll", raw=raw_label, ticks=ticks, x1=x, y1=y))

        elif name == "type":
            if len(args) != 1:
                raise ToolArgumentError("type() requires a single JSON string argument")
            typed = _parse_json_string(args[0], "type() text")
            if not 1 <= len(typed) <= MAX_TYPE_LENGTH or "\0" in typed:
                raise ToolArgumentError(f"type() text must be 1 to {MAX_TYPE_LENGTH} characters without NULs")
            actions.append(Action(name="type", raw=f"type({len(typed)} chars)", text=typed))

        elif name == "press":
            if len(args) not in (1, 2):
                raise ToolArgumentError("press() requires (key[, duration])")
            key = _parse_json_string(args[0], "press() key")
            _validate_key(key)
            duration = _parse_duration(args[1], "press() duration") if len(args) == 2 else None
            if duration is not None:
                total_action_duration += duration
            actions.append(Action(name="press", raw=raw_label, key=key, duration=duration))

        elif name == "wait":
            if len(args) != 1:
                raise ToolArgumentError("wait() requires (seconds)")
            seconds = _parse_duration(args[0], "wait() seconds", MAX_WAIT_SECONDS)
            total_wait += seconds
            actions.append(Action(name="wait", raw=raw_label, seconds=seconds))

        elif name == "resize":
            if len(args) != 2:
                raise ToolArgumentError("resize() requires (width, height)")
            width = _parse_int(args[0], "resize() width", MIN_RESIZE)
            height = _parse_int(args[1], "resize() height", MIN_RESIZE)
            actions.append(Action(name="resize", raw=raw_label, width=width, height=height))

    if any(a.name == "list_windows" for a in actions) and len(actions) > 1:
        raise ToolArgumentError("list_windows() must be the only action when used")
    if total_wait > MAX_TOTAL_WAIT_SECONDS:
        raise ToolArgumentError(f"total wait time may not exceed {MAX_TOTAL_WAIT_SECONDS:g} seconds")
    if total_action_duration > MAX_TOTAL_ACTION_DURATION:
        raise ToolArgumentError(
            f"total press/click/drag/hover duration may not exceed {MAX_TOTAL_ACTION_DURATION:g} seconds"
        )
    return actions


def _command(*argv: str, timeout: float = 2, stdin_text: str | None = None) -> str:
    try:
        proc = subprocess.run(
            argv,
            input=stdin_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env={**environment(None), "LC_ALL": "C.UTF-8"},
        )
    except FileNotFoundError:
        raise FileToolError(f"{argv[0]} is missing; install the interactive GUI guest dependencies") from None
    except subprocess.TimeoutExpired:
        raise FileToolError(f"{argv[0]} timed out") from None
    if proc.returncode or "(symbol) No such key name" in proc.stderr:
        raise FileToolError(f"{argv[0]} failed: {proc.stderr.strip()[:500] or proc.returncode}")
    return proc.stdout


def _running(cancel: CancelToken) -> None:
    if cancel.cancelled:
        raise FileToolError("GUI action was cancelled")


def _windows() -> dict[int, str]:
    windows = {}
    for line in _command("wmctrl", "-l").splitlines():
        fields = line.split(maxsplit=3)
        if len(fields) >= 3 and _XID.fullmatch(fields[0]):
            windows[int(fields[0], 16)] = fields[3] if len(fields) == 4 else "(untitled)"
    return windows


def _active(window: int) -> bool:
    return _command("xdotool", "getactivewindow").strip() == str(window)


def _is_focused(window: int) -> bool:
    return _active(window) and _command("xdotool", "getwindowfocus").strip() == str(window)


def _focused(window: int, cancel: CancelToken) -> None:
    _running(cancel)
    if not _is_focused(window):
        raise FileToolError("the target window lost keyboard focus; no further input was sent")
    _running(cancel)


def _activate(window: int, cancel: CancelToken) -> None:
    _running(cancel)
    if not _active(window):
        _command("wmctrl", "-i", "-a", hex(window))
        deadline = time.monotonic() + 1
        while not _active(window):
            if cancel.wait(0.025):
                _running(cancel)
            if time.monotonic() >= deadline:
                raise FileToolError("the window manager did not activate the target window")
    _running(cancel)


def _properties(output: str) -> dict[str, int]:
    return {key: int(value) for key, value in re.findall(r"^([A-Z]+)=(-?\d+)$", output, re.M)}


def _geometry(window: int) -> dict[str, int]:
    return _properties(_command("xdotool", "getwindowgeometry", "--shell", hex(window)))


def _coord_to_pixel(coord: float, size: int) -> int:
    if size <= 0:
        raise FileToolError("target window has zero size")
    return int(round(coord * (size - 1)))


def _pointer_over(window: int) -> None:
    # xdotool reports the root child beneath the pointer, which can be a WM frame.
    # Walk up from the client so an always-on-top window won't receive our click.
    pointed = _properties(_command("xdotool", "getmouselocation", "--shell")).get("WINDOW")
    child = window
    for _ in range(8):
        if pointed == child:
            return
        tree = _command("xwininfo", "-id", hex(child), "-tree")
        root = re.search(r"Root window id:\s*(0x[0-9a-f]+)", tree)
        parent = re.search(r"Parent window id:\s*(0x[0-9a-f]+)", tree)
        if not parent or not root or parent[1] == root[1]:
            break
        child = int(parent[1], 16)
    raise FileToolError("the pointer is outside the target window or another window covers it")


def _hold_input(
    window: int,
    down_argv: tuple[str, ...],
    up_argv: tuple[str, ...],
    seconds: float,
    cancel: CancelToken,
) -> None:
    # Release from Stop/close synchronously, even if the tool worker is a daemon.
    gate = threading.Lock()
    down = False

    def release() -> None:
        nonlocal down
        with gate:
            if down:
                _command(*up_argv)
                down = False

    remove = cancel.on_cancel(release)
    try:
        _focused(window, cancel)
        with gate:
            _running(cancel)
            down = True  # keydown/mousedown can partially succeed for a chord
            _command(*down_argv)
        if seconds > 0:
            deadline = time.monotonic() + seconds
            while (remaining := deadline - time.monotonic()) > 0:
                cancel.wait(min(0.05, remaining))
                _focused(window, cancel)
    finally:
        try:
            release()
        finally:
            remove()


def _interpolate_move(
    window: int,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    duration: float,
    cancel: CancelToken,
) -> None:
    if duration <= 0:
        _focused(window, cancel)
        _command("xdotool", "mousemove", "--window", hex(window), str(x2), str(y2))
        return
    start = time.monotonic()
    deadline = start + duration
    while True:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            break
        cancel.wait(min(MOVE_STEP_INTERVAL, remaining))
        _focused(window, cancel)
        t = min(1.0, (time.monotonic() - start) / duration)
        cx = int(round(x1 + (x2 - x1) * t))
        cy = int(round(y1 + (y2 - y1) * t))
        _command("xdotool", "mousemove", "--window", hex(window), str(cx), str(cy))
    _focused(window, cancel)
    _command("xdotool", "mousemove", "--window", hex(window), str(x2), str(y2))


def _wm_state(window: int) -> set[str]:
    out = _command("xprop", "-id", hex(window), "_NET_WM_STATE")
    return set(re.findall(r"_NET_WM_STATE_[A-Z0-9_]+", out))


def _workarea() -> tuple[int, int, int, int]:
    desktop_idx = 0
    try:
        desk_out = _command("xprop", "-root", "_NET_CURRENT_DESKTOP")
        match = re.search(r"=\s*(\d+)", desk_out)
        if match:
            desktop_idx = int(match.group(1))
    except FileToolError:
        pass
    try:
        out = _command("xprop", "-root", "_NET_WORKAREA")
        if "=" in out:
            nums = [int(n) for n in re.findall(r"-?\d+", out.split("=", 1)[1])]
            if len(nums) >= 4:
                offset = desktop_idx * 4
                if offset + 4 > len(nums):
                    offset = 0
                return nums[offset], nums[offset + 1], nums[offset + 2], nums[offset + 3]
    except FileToolError:
        pass
    dims = _command("xdotool", "getdisplaygeometry").strip().split()
    if len(dims) == 2:
        return 0, 0, int(dims[0]), int(dims[1])
    raise FileToolError("could not determine screen work area")


def _frame_extents(window: int) -> tuple[int, int, int, int]:
    try:
        out = _command("xprop", "-id", hex(window), "_NET_FRAME_EXTENTS")
        if "=" in out:
            nums = [int(n) for n in re.findall(r"-?\d+", out.split("=", 1)[1])]
            if len(nums) == 4:
                return nums[0], nums[1], nums[2], nums[3]
    except FileToolError:
        pass
    return 0, 0, 0, 0


def _resize_window(window: int, width: int, height: int, cancel: CancelToken) -> str:
    notes: list[str] = []
    state = _wm_state(window)
    if "_NET_WM_STATE_FULLSCREEN" in state:
        raise FileToolError("cannot resize a fullscreen window")
    if "_NET_WM_STATE_MAXIMIZED_VERT" in state or "_NET_WM_STATE_MAXIMIZED_HORZ" in state:
        _command("wmctrl", "-i", "-r", hex(window), "-b", "remove,maximized_vert,maximized_horz")
        deadline = time.monotonic() + 1.0
        while True:
            state = _wm_state(window)
            if "_NET_WM_STATE_MAXIMIZED_VERT" not in state and "_NET_WM_STATE_MAXIMIZED_HORZ" not in state:
                break
            if cancel.wait(0.025):
                _running(cancel)
            if time.monotonic() >= deadline:
                raise FileToolError("the window manager did not unmaximize the window")
        notes.append("unmaximized")

    wx, wy, ww, wh = _workarea()
    left, right, top, bottom = _frame_extents(window)
    outer_w = width + left + right
    outer_h = height + top + bottom
    if outer_w > ww or outer_h > wh:
        raise FileToolError(
            f"cannot resize to {width}x{height} (outer size {outer_w}x{outer_h} with frame "
            f"exceeds work area {ww}x{wh})"
        )

    geom = _geometry(window)
    cur_x = geom.get("X", wx + left)
    cur_y = geom.get("Y", wy + top)
    outer_x = cur_x - left
    outer_y = cur_y - top
    target_outer_x = min(max(outer_x, wx), wx + ww - outer_w)
    target_outer_y = min(max(outer_y, wy), wy + wh - outer_h)
    moved = target_outer_x != outer_x or target_outer_y != outer_y

    if moved:
        _command("xdotool", "windowmove", hex(window), str(target_outer_x), str(target_outer_y))

    _command("xdotool", "windowsize", hex(window), str(width), str(height))
    deadline = time.monotonic() + 1.0
    actual = _geometry(window)
    while (actual.get("WIDTH"), actual.get("HEIGHT")) != (width, height):
        if cancel.wait(0.025):
            _running(cancel)
        actual = _geometry(window)
        if time.monotonic() >= deadline:
            break

    actual_w = actual.get("WIDTH")
    actual_h = actual.get("HEIGHT")
    if (actual_w, actual_h) != (width, height):
        raise FileToolError(f"window manager resized window to {actual_w}x{actual_h} instead of {width}x{height}")

    # Verify outer frame fits in work area (correct once if WM gravity shifted it).
    left, right, top, bottom = _frame_extents(window)
    act_outer_x = actual.get("X", 0) - left
    act_outer_y = actual.get("Y", 0) - top
    fix_x = min(max(act_outer_x, wx), wx + ww - (width + left + right))
    fix_y = min(max(act_outer_y, wy), wy + wh - (height + top + bottom))
    if fix_x != act_outer_x or fix_y != act_outer_y:
        dx = fix_x - act_outer_x
        dy = fix_y - act_outer_y
        _command("xdotool", "windowmove", "--relative", hex(window), str(dx), str(dy))
        moved = True

    if moved:
        notes.append("moved on screen")
    if notes:
        return f"ok ({', '.join(notes)})"
    return "ok"


def _type_text(window: int, text: str, cancel: CancelToken) -> None:
    _focused(window, cancel)
    parts = text.split("\n")
    for idx, part in enumerate(parts):
        if part:
            _focused(window, cancel)
            timeout = max(5.0, len(part) / 500.0 + 5.0)
            _command("xdotool", "type", "--delay", "0", "--file", "-", timeout=timeout, stdin_text=part)
        if idx < len(parts) - 1:
            _focused(window, cancel)
            _command("xdotool", "key", "Return")


def _wait_action(window: int, seconds: float, cancel: CancelToken) -> str:
    if seconds <= 0:
        return "ok"
    start = time.monotonic()
    deadline = start + seconds
    lost_at: float | None = None
    events: list[str] = []

    if not _is_focused(window):
        lost_at = 0.0

    while (remaining := deadline - time.monotonic()) > 0:
        if cancel.wait(min(0.1, remaining)):
            _running(cancel)
        elapsed = time.monotonic() - start
        focused = _is_focused(window)
        if not focused and lost_at is None:
            lost_at = elapsed
        elif focused and lost_at is not None:
            events.append(f"lost focus at {lost_at:.1f}s, regained at {elapsed:.1f}s")
            lost_at = None

    if lost_at is not None:
        events.append(f"lost focus at {lost_at:.1f}s and did not regain it")
    if events:
        return f"ok ({'; '.join(events)})"
    return "ok"


def _save_screenshot(data: bytes, raw_path: str, home: Path) -> str:
    resolved = resolve_path(raw_path, home)
    notes = [f"resolved to {resolved}"]

    if resolved.suffix.lower() != ".png":
        ext_label = resolved.suffix if resolved.suffix else "no extension"
        notes.append(f"saved as PNG ({ext_label})")

    if resolved.exists() and resolved.is_dir():
        raise FileToolError(f"{resolved} is a directory, not a file")

    missing_dirs: list[Path] = []
    cur = resolved.parent
    while not cur.exists():
        missing_dirs.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    if missing_dirs:
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            raise FileToolError(f"permission denied creating directory: {resolved.parent}") from None
        except OSError as exc:
            raise FileToolError(f"cannot create directory {resolved.parent}: {exc.strerror or exc}") from None
        created = ", ".join(str(d) for d in reversed(missing_dirs))
        notes.append(f"created dirs: {created}")

    candidate = resolved
    count = 1
    while True:
        try:
            with candidate.open("xb") as out:
                out.write(data)
            break
        except FileExistsError:
            candidate = resolved.parent / f"{resolved.name}.{count}"
            count += 1
        except PermissionError:
            raise FileToolError(f"permission denied writing {candidate}") from None
        except OSError as exc:
            raise FileToolError(f"cannot write {candidate}: {exc.strerror or exc}") from None

    if candidate != resolved:
        notes.append(f"file existed, saved to {candidate}")
    return "; ".join(notes)


def _execute_action(
    window: int,
    action: Action,
    cancel: CancelToken,
    client: BackendClient | None,
    home: Path,
) -> list[dict[str, Any]]:
    _running(cancel)
    name = action.name

    if name == "screenshot":
        assert client is not None
        with tempfile.TemporaryDirectory(prefix="etcode-gui-") as tmp:
            shot = Path(tmp) / f"window-{window:#010x}.png"
            _activate(window, cancel)
            geometry = _geometry(window)
            _command("import", "-silent", "-window", hex(window), str(shot), timeout=5)
            data = shot.read_bytes()
            if len(data) < 24 or struct.unpack(">II", data[16:24]) != (geometry.get("WIDTH"), geometry.get("HEIGHT")):
                raise FileToolError("the screenshot was clipped or the window resized; move it fully onscreen and retry")
            _running(cancel)
            if not _active(window):
                raise FileToolError("the target window lost focus during capture; take another screenshot")
            uploaded = view_image(str(shot), Path(tmp), client)
            w, h = struct.unpack(">II", data[16:24])
            detail = f"captured {w}x{h}"
            if action.path is not None:
                detail += f" ({_save_screenshot(data, action.path, home)})"
            return [uploaded[0], text_part(f"{action.raw} -> {detail}")]

    if name == "click":
        assert action.x1 is not None and action.y1 is not None and action.button is not None
        geom = _geometry(window)
        px = _coord_to_pixel(action.x1, geom.get("WIDTH", 0))
        py = _coord_to_pixel(action.y1, geom.get("HEIGHT", 0))
        _focused(window, cancel)
        _command("xdotool", "mousemove", "--window", hex(window), str(px), str(py))
        _pointer_over(window)
        _focused(window, cancel)
        if action.duration is not None and action.duration > 0:
            _hold_input(window, ("xdotool", "mousedown", str(action.button)),
                        ("xdotool", "mouseup", str(action.button)), action.duration, cancel)
        else:
            _command("xdotool", "click", str(action.button))
        return [text_part(f"{action.raw} -> ok")]

    if name == "drag":
        assert (action.x1 is not None and action.y1 is not None
                and action.x2 is not None and action.y2 is not None
                and action.button is not None and action.duration is not None)
        geom = _geometry(window)
        w, h = geom.get("WIDTH", 0), geom.get("HEIGHT", 0)
        sx, sy = _coord_to_pixel(action.x1, w), _coord_to_pixel(action.y1, h)
        ex, ey = _coord_to_pixel(action.x2, w), _coord_to_pixel(action.y2, h)
        _focused(window, cancel)
        _command("xdotool", "mousemove", "--window", hex(window), str(sx), str(sy))
        _pointer_over(window)
        _focused(window, cancel)
        gate = threading.Lock()
        down = False

        def release() -> None:
            nonlocal down
            with gate:
                if down:
                    _command("xdotool", "mouseup", str(action.button))
                    down = False

        remove = cancel.on_cancel(release)
        try:
            with gate:
                _running(cancel)
                down = True
                _command("xdotool", "mousedown", str(action.button))
            _interpolate_move(window, sx, sy, ex, ey, action.duration, cancel)
        finally:
            try:
                release()
            finally:
                remove()
        return [text_part(f"{action.raw} -> ok")]

    if name == "hover":
        assert action.x1 is not None and action.y1 is not None
        geom = _geometry(window)
        w, h = geom.get("WIDTH", 0), geom.get("HEIGHT", 0)
        sx, sy = _coord_to_pixel(action.x1, w), _coord_to_pixel(action.y1, h)
        _focused(window, cancel)
        _command("xdotool", "mousemove", "--window", hex(window), str(sx), str(sy))
        _pointer_over(window)
        _focused(window, cancel)
        if action.x2 is not None and action.y2 is not None:
            assert action.duration is not None
            ex, ey = _coord_to_pixel(action.x2, w), _coord_to_pixel(action.y2, h)
            _interpolate_move(window, sx, sy, ex, ey, action.duration, cancel)
        elif action.duration is not None and action.duration > 0:
            deadline = time.monotonic() + action.duration
            while (remaining := deadline - time.monotonic()) > 0:
                cancel.wait(min(0.05, remaining))
                _focused(window, cancel)
        return [text_part(f"{action.raw} -> ok")]

    if name == "move":
        assert action.dx is not None and action.dy is not None
        _focused(window, cancel)
        _command("xdotool", "mousemove_relative", "--", str(action.dx), str(action.dy))
        return [text_part(f"{action.raw} -> ok")]

    if name == "scroll":
        assert action.ticks is not None and action.x1 is not None and action.y1 is not None
        geom = _geometry(window)
        px = _coord_to_pixel(action.x1, geom.get("WIDTH", 0))
        py = _coord_to_pixel(action.y1, geom.get("HEIGHT", 0))
        _focused(window, cancel)
        _command("xdotool", "mousemove", "--window", hex(window), str(px), str(py))
        button = "4" if action.ticks < 0 else "5"
        for _ in range(abs(action.ticks)):
            _pointer_over(window)
            _focused(window, cancel)
            _command("xdotool", "click", button)
        return [text_part(f"{action.raw} -> ok")]

    if name == "type":
        assert action.text is not None
        _type_text(window, action.text, cancel)
        return [text_part(f"{action.raw} -> ok")]

    if name == "press":
        assert action.key is not None
        seconds = DEFAULT_TAP_SECONDS if action.duration is None else action.duration
        _hold_input(window, ("xdotool", "keydown", action.key), ("xdotool", "keyup", action.key), seconds, cancel)
        return [text_part(f"{action.raw} -> ok")]

    if name == "wait":
        assert action.seconds is not None
        detail = _wait_action(window, action.seconds, cancel)
        return [text_part(f"{action.raw} -> {detail}")]

    if name == "resize":
        assert action.width is not None and action.height is not None
        detail = _resize_window(window, action.width, action.height, cancel)
        return [text_part(f"{action.raw} -> {detail}")]

    raise ToolArgumentError(f"unknown GUI action {name!r}")


def run_gui(
    args: dict[str, Any],
    cancel: CancelToken,
    client: BackendClient | None,
    home: Path | None = None,
) -> list[dict[str, Any]]:
    actions = parse_actions(args["actions"])
    is_list_only = len(actions) == 1 and actions[0].name == "list_windows"
    if not is_list_only:
        xid = args.get("window_id")
        if not isinstance(xid, str) or not _XID.fullmatch(xid):
            raise ToolArgumentError("window_id must be a hex ID from list_windows")
        window = int(xid, 16)
    else:
        window = 0

    if any(a.name == "screenshot" for a in actions) and client is None:
        raise FileToolError("screenshots cannot be uploaded: there is no connection to the backend")

    _running(cancel)
    if not os.environ.get("DISPLAY"):
        raise FileToolError("interactive GUI requires a logged-in X11 desktop (DISPLAY is missing)")

    if is_list_only:
        windows = _windows()
        listing = "\n".join(f"{win:#010x} {title}" for win, title in windows.items()) or "No managed windows are open."
        return [text_part(listing), text_part("Completed 1 action(s) (list_windows).")]

    base_home = Path.home() if home is None else home
    if not _DESKTOP.acquire(blocking=False):
        raise FileToolError("another GUI action is using the desktop; try again once it finishes")
    output: list[dict[str, Any]] = []
    try:
        _running(cancel)
        if window not in _windows():
            raise FileToolError("window is no longer listed; run list_windows again")
        _activate(window, cancel)
        _focused(window, cancel)
        for index, action in enumerate(actions, start=1):
            try:
                output.extend(_execute_action(window, action, cancel, client, base_home))
            except (FileToolError, ToolArgumentError) as exc:
                output.append(text_part(f"Error: action {index} ({action.raw}) failed: {exc}"))
                return output
            except Exception as exc:
                log.exception("GUI action %s failed", action.name)
                output.append(text_part(f"Error: action {index} ({action.raw}) failed: {type(exc).__name__}: {exc}"))
                return output
        output.append(text_part(f"Completed {len(actions)} action(s) for {window:#010x}."))
        return output
    finally:
        _DESKTOP.release()
