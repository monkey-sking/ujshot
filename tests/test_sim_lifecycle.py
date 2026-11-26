"""Unit tests for managed simulator lifecycle rules and per-UDID locking.

All `xcrun simctl` / `list_devices` calls are mocked; no live simulator state is mutated.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ujshot import cli, device as dev  # noqa: E402
from ujshot.types import Device  # noqa: E402


def _cp(args, rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args, rc, stdout, stderr)


# --------------------------------------------------------------------------- naming & listing

def test_is_managed_name():
    assert dev.is_managed_name("ujshot · iPhone 18 Pro Max") is True
    assert dev.is_managed_name(f"{dev.MANAGED_SIM_PREFIX}iPhone 17") is True
    assert dev.is_managed_name("iPhone 18 Pro Max") is False
    assert dev.is_managed_name("ujshot-iPhone") is False
    assert dev.is_managed_name("") is False


def test_list_managed_simulators_excludes_user_devices(monkeypatch):
    sample = [
        Device(name="iPhone 18 Pro Max", udid="USER-1", state="Booted", runtime="iOS-27-2"),
        Device(name="ujshot · iPhone 18 Pro Max", udid="MGD-1", state="Shutdown", runtime="iOS-27-2"),
        Device(name="My Test Phone", udid="USER-2", state="Shutdown", runtime="iOS-26-0"),
        Device(name="ujshot · iPhone 17", udid="MGD-2", state="Booted", runtime="iOS-27-2"),
    ]
    monkeypatch.setattr(dev, "list_devices", lambda: sample)

    managed = dev.list_managed_simulators()
    assert [m["udid"] for m in managed] == ["MGD-1", "MGD-2"]
    assert all(m["name"].startswith(dev.MANAGED_SIM_PREFIX) for m in managed)


# --------------------------------------------------------------------------- safety: delete & cleanup

def test_delete_device_refuses_non_managed_simulator(monkeypatch):
    sample = [
        Device(name="iPhone 18 Pro Max", udid="USER-1", state="Shutdown", runtime="iOS-27-2"),
        Device(name="ujshot · iPhone 18 Pro Max", udid="MGD-1", state="Shutdown", runtime="iOS-27-2"),
    ]
    calls = []

    monkeypatch.setattr(dev, "require_xcrun", lambda: None)
    monkeypatch.setattr(dev, "list_devices", lambda: sample)
    monkeypatch.setattr(dev, "run", lambda args, timeout=60: calls.append(args) or _cp(args, 0))

    with pytest.raises(dev.ToolError, match="拒绝删除非 ujshot 托管模拟器"):
        dev.delete_device("USER-1")
    assert calls == []

    with pytest.raises(dev.ToolError, match="找不到模拟器"):
        dev.delete_device("UNKNOWN-UDID")
    assert calls == []

    assert dev.delete_device("MGD-1") is True
    assert calls == [["xcrun", "simctl", "delete", "MGD-1"]]


def test_cleanup_managed_simulators_strictly_touches_only_managed(monkeypatch):
    sample = [
        Device(name="iPhone 18 Pro Max", udid="USER-BOOTED", state="Booted", runtime="iOS-27-2"),
        Device(name="ujshot · iPhone 18 Pro Max", udid="MGD-BOOTED", state="Booted", runtime="iOS-27-2"),
        Device(name="ujshot · iPhone 17", udid="MGD-SHUT", state="Shutdown", runtime="iOS-27-2"),
    ]
    calls = []

    monkeypatch.setattr(dev, "require_xcrun", lambda: None)
    monkeypatch.setattr(dev, "list_devices", lambda: sample)
    monkeypatch.setattr(dev, "run", lambda args, timeout=60: calls.append(args) or _cp(args, 0))

    summary_shut = dev.cleanup_managed_simulators(delete=False)
    assert summary_shut == [
        {"udid": "MGD-BOOTED", "name": "ujshot · iPhone 18 Pro Max", "action": "shutdown"},
        {"udid": "MGD-SHUT", "name": "ujshot · iPhone 17", "action": "already_shutdown"},
    ]
    assert calls == [["xcrun", "simctl", "shutdown", "MGD-BOOTED"]]

    calls.clear()
    summary_del = dev.cleanup_managed_simulators(delete=True)
    assert summary_del == [
        {"udid": "MGD-BOOTED", "name": "ujshot · iPhone 18 Pro Max", "action": "deleted"},
        {"udid": "MGD-SHUT", "name": "ujshot · iPhone 17", "action": "deleted"},
    ]
    assert calls == [
        ["xcrun", "simctl", "shutdown", "MGD-BOOTED"],
        ["xcrun", "simctl", "delete", "MGD-BOOTED"],
        ["xcrun", "simctl", "delete", "MGD-SHUT"],
    ]
    assert all("USER-BOOTED" not in cmd for cmd in calls)


# --------------------------------------------------------------------------- ensure_managed_simulator & runtime resolution

def test_ensure_managed_simulator_reuses_existing_device(monkeypatch):
    sample = [
        Device(name="iPhone 18 Pro Max", udid="USER-1", state="Booted", runtime="iOS-27-2"),
        Device(name="ujshot · iPhone 18 Pro Max", udid="MGD-EXIST", state="Shutdown", runtime="iOS-27-2"),
    ]
    calls = []
    monkeypatch.setattr(dev, "list_devices", lambda: sample)
    monkeypatch.setattr(dev, "run", lambda args, timeout=60: calls.append(args) or _cp(args, 0))

    udid, created = dev.ensure_managed_simulator("iPhone 18 Pro Max")
    assert (udid, created) == ("MGD-EXIST", False)
    assert calls == []

    # Passing already-prefixed name should not double-prefix.
    udid2, created2 = dev.ensure_managed_simulator("ujshot · iPhone 18 Pro Max")
    assert (udid2, created2) == ("MGD-EXIST", False)


def test_ensure_managed_simulator_creates_new_with_latest_ios_runtime(monkeypatch):
    devicetypes_json = json.dumps({
        "devicetypes": [
            {"name": "iPhone 18 Pro Max", "identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro-Max"},
        ]
    })
    runtimes_json = json.dumps({
        "runtimes": [
            {
                "isAvailable": True,
                "version": "26.1",
                "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-26-1",
                "supportedDeviceTypes": [
                    {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro-Max"},
                ],
            },
            {
                "isAvailable": True,
                "version": "27.2",
                "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-2-iPhone19-4",
                "supportedDeviceTypes": [
                    {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-Duo"},
                ],
            },
            {
                "isAvailable": True,
                "version": "27.2",
                "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-2",
                "supportedDeviceTypes": [
                    {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro-Max"},
                ],
            },
            {
                "isAvailable": False,
                "version": "28.0",
                "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-28-0",
            },
        ]
    })

    calls = []

    def fake_run(args, timeout=60):
        calls.append(args)
        if args[:4] == ["xcrun", "simctl", "list", "devicetypes"]:
            return _cp(args, 0, stdout=devicetypes_json)
        if args[:4] == ["xcrun", "simctl", "list", "runtimes"]:
            return _cp(args, 0, stdout=runtimes_json)
        if args[:3] == ["xcrun", "simctl", "create"]:
            return _cp(args, 0, stdout="NEW-MANAGED-UDID\n")
        return _cp(args, 1)

    monkeypatch.setattr(dev, "require_xcrun", lambda: None)
    monkeypatch.setattr(dev, "list_devices", lambda: [])
    monkeypatch.setattr(dev, "run", fake_run)

    udid, created = dev.ensure_managed_simulator("iphone 18 pro max")
    assert (udid, created) == ("NEW-MANAGED-UDID", True)
    create_cmd = [c for c in calls if c[:3] == ["xcrun", "simctl", "create"]][0]
    assert create_cmd == [
        "xcrun",
        "simctl",
        "create",
        "ujshot · iphone 18 pro max",
        "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro-Max",
        "com.apple.CoreSimulator.SimRuntime.iOS-27-2",
    ]


# --------------------------------------------------------------------------- device_lock

def test_device_lock_serializes_concurrent_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    events = []
    entered_first = threading.Event()
    allow_first_exit = threading.Event()

    def worker_one():
        with dev.device_lock("SIM-UDID-1234", timeout=5.0) as lock_path:
            assert os.path.exists(lock_path)
            events.append(("enter", 1))
            entered_first.set()
            allow_first_exit.wait(timeout=2.0)
            time.sleep(0.05)
            events.append(("exit", 1))

    def worker_two():
        entered_first.wait(timeout=2.0)
        with dev.device_lock("SIM-UDID-1234", timeout=5.0):
            events.append(("enter", 2))
            events.append(("exit", 2))

    t1 = threading.Thread(target=worker_one)
    t2 = threading.Thread(target=worker_two)
    t1.start()
    t2.start()
    entered_first.wait(timeout=2.0)
    time.sleep(0.1)
    allow_first_exit.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert events == [("enter", 1), ("exit", 1), ("enter", 2), ("exit", 2)]


def test_device_lock_raises_tool_error_on_timeout(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    held = threading.Event()
    release = threading.Event()

    def holder():
        with dev.device_lock("SIM-BUSY-9999", timeout=5.0):
            held.set()
            release.wait(timeout=3.0)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(timeout=2.0)

    try:
        with pytest.raises(dev.ToolError, match="超时"):
            with dev.device_lock("SIM-BUSY-9999", timeout=0.3):
                pass
    finally:
        release.set()
        t.join(timeout=3.0)

    err = capsys.readouterr().err
    assert "等待锁释放" in err


# --------------------------------------------------------------------------- ensure_booted & app_bundle_path

def test_ensure_booted_headless_avoids_simulator_gui(monkeypatch):
    calls = []

    def fake_run(args, timeout=60):
        calls.append(args)
        if args[:4] == ["xcrun", "simctl", "list", "devices"]:
            return _cp(args, 0, stdout=json.dumps({"devices": {"iOS-27-2": [{"udid": "MGD-1", "state": "Shutdown"}]}}))
        return _cp(args, 0)

    monkeypatch.setattr(dev, "run", fake_run)
    assert dev.ensure_booted("MGD-1", headless=True) is True
    assert ["xcrun", "simctl", "boot", "MGD-1"] in calls
    assert ["xcrun", "simctl", "bootstatus", "MGD-1", "-b"] in calls
    assert not any("Simulator" in " ".join(c) for c in calls)


def test_app_bundle_path(monkeypatch):
    monkeypatch.setattr(
        dev,
        "run",
        lambda args, timeout=60: _cp(args, 0, stdout="/path/to/My.app\n")
        if args[3] == "U1"
        else _cp(args, 2, stderr="not installed"),
    )
    assert dev.app_bundle_path("U1", "com.example.app") == "/path/to/My.app"
    assert dev.app_bundle_path("U2", "com.example.app") == ""
    assert dev.app_bundle_path("U1", "") == ""


# --------------------------------------------------------------------------- cli integration (mocked)

def test_cli_devices_tags_and_cleanup(monkeypatch, capsys):
    sample = [
        Device(name="iPhone 18 Pro Max", udid="USER-1", state="Booted", runtime="iOS-27-2"),
        Device(name="ujshot · iPhone 18 Pro Max", udid="MGD-1", state="Shutdown", runtime="iOS-27-2"),
    ]
    monkeypatch.setattr(dev, "list_devices", lambda: sample)

    rc = cli.main(["devices", "--all"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "USER-1" in out and "USER-1  Booted    iPhone 18 Pro Max  (iOS-27-2)\n" in out
    assert "MGD-1" in out and "[ujshot]" in out

    clean_calls = []
    monkeypatch.setattr(
        dev,
        "cleanup_managed_simulators",
        lambda delete=False: clean_calls.append(delete) or [{"udid": "MGD-1", "name": "ujshot · iPhone 18 Pro Max", "action": "deleted" if delete else "shutdown"}],
    )
    assert cli.main(["devices", "--shutdown"]) == 0
    assert cli.main(["devices", "--clean"]) == 0
    assert clean_calls == [False, True]


def test_cli_run_isolated_locks_syncs_newer_app_and_auto_shuts_down(tmp_path, monkeypatch):
    (tmp_path / "ujshot.toml").write_text(
        '[app]\nbundle_id = "com.example.app"\n[device]\nname = "iPhone 18 Pro Max"\n',
        encoding="utf-8",
    )
    flow_file = tmp_path / "flows" / "smoke.json"
    flow_file.parent.mkdir()
    flow_file.write_text(json.dumps({"name": "smoke", "steps": [{"op": "shot", "id": "01-home"}]}), encoding="utf-8")

    # Create a fake .app dir on another booted simulator with newer build
    other_app_dir = tmp_path / "Other.app"
    other_app_dir.mkdir()

    events = []
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(dev, "which_axe", lambda: "/usr/local/bin/axe")
    monkeypatch.setattr(dev, "ensure_managed_simulator", lambda model: ("MGD-1", True))
    monkeypatch.setattr(dev, "ensure_booted", lambda udid, headless=False: events.append(("boot", udid, headless)) or True)
    monkeypatch.setattr(
        dev,
        "list_devices",
        lambda: [
            Device(name="iPhone 18 Pro Max", udid="USER-BOOTED", state="Booted", runtime="iOS-27-2"),
            Device(name="ujshot · iPhone 18 Pro Max", udid="MGD-1", state="Booted", runtime="iOS-27-2"),
        ],
    )
    monkeypatch.setattr(
        dev,
        "app_bundle_path",
        lambda udid, bundle: "" if udid == "MGD-1" else str(other_app_dir),
    )
    monkeypatch.setattr(
        dev,
        "app_version",
        lambda udid, bundle, app_path="": {"short": "1.0", "build": "42", "label": "1.0 (42)", "source": ""},
    )
    monkeypatch.setattr(dev, "install", lambda udid, path: events.append(("install", udid, path)))
    monkeypatch.setattr(dev, "prepare", lambda udid, app: events.append(("prepare", udid)))
    monkeypatch.setattr(dev, "shutdown", lambda udid: events.append(("shutdown", udid)) or True)

    from ujshot.types import RunResult, Step

    class _DummyRunner:
        def __init__(self, axe, udid, flow, outdir, bundle, wait_scale=1.0, danger_words=None):
            self.udid = udid
            self.outdir = outdir

        def run(self):
            events.append(("run", self.udid))
            return RunResult(
                flow="smoke",
                outdir=self.outdir,
                device=Device(name="ujshot · iPhone 18 Pro Max", udid=self.udid),
                steps=[Step(id="01-home", title="Home", ok=True, verdict="ok", diff_pct=1.0, nodes=5)],
                failures=0,
            )

    monkeypatch.setattr(cli.runner, "Runner", _DummyRunner)
    monkeypatch.setattr(cli.gallery, "write", lambda res, flow_note="", extra_meta=None: str(tmp_path / "index.html"))

    rc = cli.main(["-C", str(tmp_path), "run", "--flow", "smoke", "--isolated"])
    assert rc == 0
    assert events == [
        ("boot", "MGD-1", True),
        ("install", "MGD-1", str(other_app_dir)),
        ("prepare", "MGD-1"),
        ("run", "MGD-1"),
        ("shutdown", "MGD-1"),
    ]

    # Now test --keep-booted skips shutdown
    events.clear()
    rc2 = cli.main(["-C", str(tmp_path), "run", "--flow", "smoke", "--isolated", "--keep-booted"])
    assert rc2 == 0
    assert ("shutdown", "MGD-1") not in events
