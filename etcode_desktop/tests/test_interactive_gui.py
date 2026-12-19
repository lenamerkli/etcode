"""Tests for interactive_gui parsing, validation, execution, and live X11 behavior."""
from __future__ import annotations

import ctypes
import os
import select
import shutil
import struct
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from etcode_desktop.core.tools import ToolContext, execute_tool
from etcode_desktop.core.tools import interactive_gui as gui


def call(actions, context=None, window_id=None):
    args = {"actions": actions}
    if window_id is not None:
        args["window_id"] = window_id
    return execute_tool("interactive_gui", args, context or ToolContext())


def text_of(parts):
    return "\n".join(p["text"] for p in parts if p.get("type") == "text")


class DummyUploader:
    def __init__(self, expected_name=None, expected_size=None):
        self.calls = []
        self.expected_name = expected_name
        self.expected_size = expected_size

    def upload_image(self, data, name):
        self.calls.append((name, data))
        if self.expected_name is not None:
            assert name == self.expected_name
        assert data.startswith(b"\x89PNG\r\n\x1a\n")
        if self.expected_size is not None:
            assert struct.unpack(">II", data[16:24]) == self.expected_size
        return SimpleNamespace(hash="a" * 64)


# --- parser & upfront validation tests -------------------------------------------------------------------------

def test_parse_valid_sequences():
    parsed = gui.parse_actions(
        'screenshot(),click(0.151, 950 / 1080, left, 0.5),drag(0.1,0.2,0.8,0.9,right,0),'
        'hover(0.2,0.3),hover(0.2,0.3,1.5),hover(0.1,0.1,0.5,0.5,0.4),'
        'move(-1000,1000),scroll(4, 1000/1920, 700/1080),'
        'type("line1\\n\\"quoted\\""),press("Return"),press("ctrl+l", 0.2),'
        'wait(1.5),resize(800,600),screenshot("/tmp/out.png"),'
    )
    assert [a.name for a in parsed] == [
        "screenshot", "click", "drag", "hover", "hover", "hover",
        "move", "scroll", "type", "press", "press", "wait", "resize", "screenshot",
    ]
    assert parsed[1].x1 == pytest.approx(0.151)
    assert parsed[1].y1 == pytest.approx(950 / 1080)
    assert parsed[1].button == 1 and parsed[1].duration == 0.5
    assert parsed[2].button == 3 and parsed[2].duration == 0.0
    assert parsed[8].text == 'line1\n"quoted"'
    assert parsed[10].key == "ctrl+l" and parsed[10].duration == 0.2


def test_parse_list_windows_rules():
    assert gui.parse_actions("list_windows()")[0].name == "list_windows"
    assert gui.parse_actions("list_windows(),")[0].name == "list_windows"
    with pytest.raises(gui.ToolArgumentError, match="only action"):
        gui.parse_actions("list_windows(),screenshot()")
    with pytest.raises(gui.ToolArgumentError, match="no arguments"):
        gui.parse_actions("list_windows(1)")


@pytest.mark.parametrize("bad, match", [
    ("", "at least one"),
    ("   ,  ", "at least one"),
    ("launch()", "invalid action"),
    ("click(0.5,0.5,left", "unterminated"),
    ("click(0.5,0.5,left))", "unexpected"),
    ("click(1.1,0.5,left)", "between 0.0 and 1.0"),
    ("click(-0.1,0.5,left)", "between 0.0 and 1.0"),
    ("click(1/0,0.5,left)", "zero"),
    ("click(1.5/2,0.5,left)", "integers"),
    ("click(0.5,0.5,top)", "left, middle, or right"),
    ("click(0.5,0.5,left,30.1)", "between 0 and 30"),
    ("click(0.5,0.5,left,-1)", "between 0 and 30"),
    ("click(0.5,0.5)", "click\\(\\) requires"),
    ("drag(0.1,0.1,0.5,0.5,left)", "drag\\(\\) requires"),
    ("drag(0.1,0.1,0.5,0.5,left,31)", "between 0 and 30"),
    ("hover(0.1)", "hover\\(\\) requires"),
    ("hover(0.1,0.1,0.5,0.5)", "hover\\(\\) requires"),
    ("move(-101,0)", "at least -100"),
    ("move(0,101)", "at most 100"),
    ("move(1.5,0)", "integer"),
    ("scroll(0,0.5,0.5)", "must not be zero"),
    ("scroll(11,0.5,0.5)", "at most 10"),
    ("scroll(-11,0.5,0.5)", "at least -10"),
    ('type("")', "1 to 65535"),
    ('type("a\\u0000b")', "without NULs"),
    ('type("' + "x" * 65536 + '")', "1 to 65535"),
    ('press("NotAnX11Key")', "unknown X11 keysym"),
    ('press("ctrl+NotAnX11Key")', "unknown X11 keysym"),
    ('press("w",31)', "between 0 and 30"),
    ("wait(301)", "between 0 and 300"),
    ("wait(-0.1)", "between 0 and 300"),
    ("resize(15,100)", "at least 16"),
    ("resize(100,15)", "at least 16"),
    ("screenshot(123)", "JSON string"),
    ('screenshot("")', "non-empty"),
])
def test_parse_rejects_invalid_actions(bad, match):
    with pytest.raises(gui.ToolArgumentError, match=match):
        gui.parse_actions(bad)


def test_parse_limits_and_separate_duration_pools():
    # 65535 chars including newlines is allowed.
    gui.parse_actions(f'type("{"a" * 65533}\\n")')
    # Separate 600s pools: 600s wait + 600s press is allowed.
    many_waits = ",".join(["wait(300)", "wait(300)"])
    many_presses = ",".join(["press(\"w\",30)"] * 20)
    gui.parse_actions(many_waits + "," + many_presses)
    with pytest.raises(gui.ToolArgumentError, match="total wait time"):
        gui.parse_actions("wait(300),wait(300),wait(0.1)")
    with pytest.raises(gui.ToolArgumentError, match="total press/click/drag/hover duration"):
        gui.parse_actions(many_presses + ',click(0.5,0.5,left,0.1)')
    with pytest.raises(gui.ToolArgumentError, match="at most 100"):
        gui.parse_actions(",".join(["wait(0)"] * 101))
    with pytest.raises(gui.ToolArgumentError, match="100000"):
        gui.parse_actions("x" * 100_001)


def test_requires_x11_and_window_id_and_client(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    assert "DISPLAY is missing" in text_of(call("list_windows()"))
    assert "hex ID" in text_of(call("click(0.5,0.5,left)"))
    assert "hex ID" in text_of(call("click(0.5,0.5,left)", window_id="-invalid"))
    assert "no connection to the backend" in text_of(call("screenshot()", window_id="0x1234"))
    assert "no connection to the backend" in text_of(call('screenshot("a.png")', window_id="0x1234"))


def test_validation_rejects_whole_batch_before_running(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":99")
    called = []
    monkeypatch.setattr(gui, "_windows", lambda: called.append("windows") or {0x1234: "win"})
    res = call('click(0.5,0.5,left),press("NotAnX11Key")', window_id="0x1234")
    assert "unknown X11 keysym" in text_of(res)
    assert called == []


def test_save_screenshot_path_dirs_ext_and_no_overwrite(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"payload"
    # Relative path with missing parent dirs and non-.png extension.
    note = gui._save_screenshot(png, "shots/sub/out.jpg", tmp_path)
    target = tmp_path / "shots" / "sub" / "out.jpg"
    assert target.read_bytes() == png
    assert f"resolved to {target}" in note
    assert "saved as PNG (.jpg)" in note
    assert "created dirs:" in note
    assert str(tmp_path / "shots") in note
    assert str(tmp_path / "shots" / "sub") in note

    # Saving again does not overwrite -> .1, then .2.
    note2 = gui._save_screenshot(png + b"2", "shots/sub/out.jpg", tmp_path)
    assert target.read_bytes() == png
    assert (tmp_path / "shots" / "sub" / "out.jpg.1").read_bytes() == png + b"2"
    assert "file existed" in note2 and "out.jpg.1" in note2

    note3 = gui._save_screenshot(png + b"3", "shots/sub/out.jpg", tmp_path)
    assert (tmp_path / "shots" / "sub" / "out.jpg.2").read_bytes() == png + b"3"
    assert "out.jpg.2" in note3

    # No extension also notes saved as PNG.
    note4 = gui._save_screenshot(png, "noext", tmp_path)
    assert (tmp_path / "noext").read_bytes() == png
    assert "saved as PNG (no extension)" in note4


# --- live X11 tests (skipped when Xvfb/openbox/etc. are unavailable) --------------------------------------------

@pytest.fixture
def x11(monkeypatch):
    for name in ("Xvfb", "openbox", "wmctrl", "xdotool", "xwininfo", "xprop", "xev", "import"):
        if not shutil.which(name):
            pytest.skip(f"live GUI test needs {name}")
    with ExitStack() as stack:
        def start(*args, **kwargs):
            proc = subprocess.Popen(args, stderr=subprocess.DEVNULL, **kwargs)
            stack.callback(proc.wait)
            stack.callback(proc.terminate)
            return proc

        with tempfile_pipe() as (fd, reader):
            start("Xvfb", "-displayfd", str(fd), "-screen", "0", "1024x768x24", "-nolisten", "tcp", "-noreset", pass_fds=(fd,))
            assert select.select([reader], [], [], 5)[0], "Xvfb did not start"
            display = ":" + reader.readline().strip()
        monkeypatch.setenv("DISPLAY", display)
        monkeypatch.delenv("XAUTHORITY", raising=False)
        start("openbox", "--sm-disable", stdout=subprocess.DEVNULL)
        eventually(lambda: subprocess.run(["wmctrl", "-m"], capture_output=True).returncode == 0)
        for title, at in (("et-gui-test", "+40+50"), ("et-gui-other", "+400+300")):
            start("xev", "-name", title, "-geometry", "240x180" + at, stdout=subprocess.DEVNULL)

            def find_xev():
                result = subprocess.run(["xdotool", "search", "--name", f"^{title}$"], capture_output=True, text=True)
                return result.stdout.strip()

            eventually(find_xev)
            subprocess.run(["xprop", "-id", find_xev(), "-f", "WM_CLIENT_MACHINE", "8s",
                            "-set", "WM_CLIENT_MACHINE", "test"], check=True)
        yield


@contextmanager
def tempfile_pipe():
    read, write = os.pipe()
    try:
        with os.fdopen(read) as reader:
            yield write, reader
    finally:
        os.close(write)


def eventually(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < deadline, "condition did not become true"
        time.sleep(0.02)


def test_windows_screenshot_actions_and_safety(x11, tmp_path):
    def find(title):
        return next((line.split()[0] for line in text_of(call("list_windows()")).splitlines() if title in line), None)

    eventually(lambda: find("et-gui-test") and find("et-gui-other"))
    window, other = find("et-gui-test"), find("et-gui-other")
    # list_windows ignores window_id if set.
    assert window in text_of(call("list_windows()", window_id="not-checked"))

    assert "run list_windows again" in text_of(call("click(0.5,0.5,left)", window_id="0xffff"))

    # Focuses target window automatically.
    subprocess.run(["wmctrl", "-i", "-a", other], check=True)
    eventually(lambda: subprocess.check_output(["xdotool", "getactivewindow"], text=True).strip() == str(int(other, 16)))

    uploader = DummyUploader(expected_name=f"window-{window}.png", expected_size=(240, 180))
    ctx = ToolContext(client=uploader, home=tmp_path)
    res = call(
        'click(0.25, 0.25, left),click(60/240, 45/180, right, 0.05),'
        'drag(0.2, 0.2, 0.7, 0.7, left, 0.1),drag(0.2, 0.2, 0.5, 0.5, left, 0),'
        'hover(0.3, 0.3),hover(0.3, 0.3, 0.05),hover(0.2, 0.2, 0.6, 0.6, 0.1),'
        'scroll(2, 0.5, 0.5),type("--literal\\nline2"),press("ctrl+l"),'
        'screenshot("shots/first.png")',
        ctx,
        window_id=window,
    )
    txt = text_of(res)
    assert "Completed 11 action(s)" in txt, txt
    assert any(part.get("type") == "image" for part in res)
    assert (tmp_path / "shots" / "first.png").is_file()
    assert subprocess.check_output(["xdotool", "getactivewindow"], text=True).strip() == str(int(window, 16))

    def pointer():
        x, y, *_ = subprocess.check_output(["xdotool", "getmouselocation"], text=True).split()
        return int(x[2:]), int(y[2:])

    x, y = pointer()
    assert "Completed 1 action(s)" in text_of(call("move(-10, 5)", window_id=window))
    assert pointer() == (x - 10, y + 5)

    # wait keeps waiting through focus loss and reports it.
    with ThreadPoolExecutor(max_workers=1) as pool:
        wait_fut = pool.submit(call, "wait(0.8)", ToolContext(), window)
        time.sleep(0.15)
        subprocess.run(["wmctrl", "-i", "-a", other], check=True)
        time.sleep(0.2)
        subprocess.run(["wmctrl", "-i", "-a", window], check=True)
        wait_txt = text_of(wait_fut.result(timeout=3))
        assert "Completed 1 action(s)" in wait_txt and "lost focus" in wait_txt, wait_txt

    # Logical keyboard release check on cancel and focus loss.
    lib = ctypes.CDLL("libX11.so.6")
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XQueryKeymap.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lib.XKeysymToKeycode.restype = ctypes.c_ubyte
    display = lib.XOpenDisplay(None)
    assert display
    try:
        key = lib.XKeysymToKeycode(display, ord("w"))

        def down():
            bits = (ctypes.c_ubyte * 32)()
            lib.XQueryKeymap(display, bits)
            return bool(bits[key // 8] & (1 << (key % 8)))

        with ThreadPoolExecutor(max_workers=1) as pool:
            cctx = ToolContext()
            hold = pool.submit(call, 'press("w", 2.0)', cctx, window)
            eventually(down)
            assert "another GUI action" in text_of(call('press("a")', window_id=other))
            cctx.cancel.cancel()
            assert "cancelled" in text_of(hold.result(timeout=1))
            assert not down()

            hold = pool.submit(call, 'press("w", 2.0)', ToolContext(), window)
            eventually(down)
            subprocess.run(["wmctrl", "-i", "-a", other], check=True)
            assert "lost keyboard focus" in text_of(hold.result(timeout=1))
            assert not down()

            hov = pool.submit(call, "hover(0.5, 0.5, 2.0)", ToolContext(), window)
            time.sleep(0.1)
            subprocess.run(["wmctrl", "-i", "-a", other], check=True)
            assert "lost keyboard focus" in text_of(hov.result(timeout=1))
    finally:
        lib.XCloseDisplay(display)

    # resize: normal, unmaximize, fullscreen fail, overflow fail.
    resize_res = text_of(call("resize(300, 220)", window_id=window))
    assert "Completed 1 action(s)" in resize_res, resize_res
    assert "too large" not in resize_res
    assert "exceeds work area" in text_of(call("resize(5000, 5000)", window_id=window))

    subprocess.run(["wmctrl", "-i", "-r", window, "-b", "add,maximized_vert,maximized_horz"], check=True)
    eventually(lambda: "_NET_WM_STATE_MAXIMIZED" in subprocess.check_output(["xprop", "-id", window, "_NET_WM_STATE"], text=True))
    unmax_res = text_of(call("resize(260, 200)", window_id=window))
    assert "unmaximized" in unmax_res and "Completed 1 action(s)" in unmax_res, unmax_res

    subprocess.run(["wmctrl", "-i", "-r", window, "-b", "add,fullscreen"], check=True)
    eventually(lambda: "_NET_WM_STATE_FULLSCREEN" in subprocess.check_output(["xprop", "-id", window, "_NET_WM_STATE"], text=True))
    assert "fullscreen" in text_of(call("resize(260, 200)", window_id=window))
    subprocess.run(["wmctrl", "-i", "-r", window, "-b", "remove,fullscreen"], check=True)
    eventually(lambda: "_NET_WM_STATE_FULLSCREEN" not in subprocess.check_output(["xprop", "-id", window, "_NET_WM_STATE"], text=True))

    # Mid-sequence failure returns already collected output (including screenshot).
    subprocess.run(["xdotool", "windowmove", window, "-70", "70"], check=True)
    eventually(lambda: "Absolute upper-left X:  -" in subprocess.check_output(["xwininfo", "-id", window], text=True))
    assert "screenshot was clipped" in text_of(call("screenshot()", ToolContext(client=DummyUploader()), window))

    subprocess.run(["xdotool", "windowmove", window, "40", "50"], check=True)
    eventually(lambda: "Absolute upper-left X:  -" not in subprocess.check_output(["xwininfo", "-id", window], text=True))
    mid_res = call('screenshot(),resize(5000,5000),click(0.5,0.5,left)', ToolContext(client=DummyUploader()), window)
    assert mid_res[0]["type"] == "image"
    mid_txt = text_of(mid_res)
    assert "action 2" in mid_txt and "exceeds work area" in mid_txt and "Completed" not in mid_txt

    subprocess.run(["wmctrl", "-i", "-c", window], check=True)
    eventually(lambda: not find("et-gui-test"))
    assert "run list_windows again" in text_of(call('press("w", 0.1)', window_id=window))
)
