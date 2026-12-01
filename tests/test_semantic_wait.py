"""Unit tests for semantic snapshot waiting (`wait_semantic` and `wait_for`).

Zero simulator required: uses temporary JSON files and stubbed device/runner hooks.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ujshot import config, flow as flowmod, navmap, runner as runnermod  # noqa: E402


def _write_flow(tmp_path, data):
    p = tmp_path / "flow.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(p)


def _write_snapshot(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def _make_runner(tmp_path, monkeypatch, semantic_snapshot_path="", container_dir=None, sleep_noop=False):
    monkeypatch.setattr(runnermod.dev, "display_size", lambda axe, udid: (440, 956))
    if sleep_noop:
        monkeypatch.setattr(runnermod.time, "sleep", lambda _s: None)
    container_calls = {"count": 0}

    def fake_container(udid, bundle):
        container_calls["count"] += 1
        return str(container_dir or tmp_path)

    monkeypatch.setattr(runnermod.dev, "app_data_container", fake_container)

    fl = flowmod.Flow(name="semantic-test", restart=False, steps=[])
    rn = runnermod.Runner(
        axe="axe",
        udid="00000000-1111-2222-3333-444444444444",
        flow=fl,
        outdir=str(tmp_path / "out"),
        bundle="com.example.app",
        semantic_snapshot_path=semantic_snapshot_path,
    )
    rn._test_container_calls = container_calls
    return rn


# --------------------------------------------------------------------------- config


def test_config_loads_semantic_snapshot_path_and_env_override(tmp_path, monkeypatch):
    (tmp_path / "ujshot.toml").write_text(
        '[app]\n'
        'bundle_id = "com.example.app"\n'
        'state_path = "Documents/MyApp/state.json"\n'
        'semantic_snapshot_path = "Documents/MyApp/semantic-snapshot.json"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("UJSHOT_SEMANTIC_SNAPSHOT", raising=False)
    cfg = config.load(str(tmp_path))
    assert cfg.semantic_snapshot_path == "Documents/MyApp/semantic-snapshot.json"

    monkeypatch.setenv("UJSHOT_SEMANTIC_SNAPSHOT", "Documents/Alt/snapshot.json")
    cfg_env = config.load(str(tmp_path))
    assert cfg_env.semantic_snapshot_path == "Documents/Alt/snapshot.json"


# --------------------------------------------------------------------------- flow validation


def test_flow_validates_wait_semantic_and_inline_wait_for(tmp_path):
    path = _write_flow(tmp_path, {
        "steps": [
            {
                "op": "launch",
                "wait_for": {"ref": "home.root", "timeout": 5.0, "poll_interval": 0.1},
            },
            {
                "op": "tap",
                "id": "btn.settings",
                "wait": 2.4,
                "wait_for": {"component": "SettingsScreen", "label_contains": "设置", "timeout": 3},
            },
            {
                "op": "type",
                "text": "hello",
                "wait_for": {"ref": "input.search", "value": "hello"},
            },
            {
                "op": "swipe",
                "from": 0.8,
                "to": 0.2,
                "wait_for": {"ref": "list.footer", "is_enabled": True},
            },
            {
                "op": "back",
                "wait_for": {"ref": "settings.root", "absent": True, "timeout": 2.0},
            },
            {
                "op": "wait_semantic",
                "ref": "toast.saved",
                "action": "dismiss",
                "label": "已保存",
                "timeout": 4.0,
                "poll_interval": 0.05,
                "fallback_wait": 1.2,
                "optional": True,
            },
            {"op": "shot", "id": "01-home-ready"},
        ]
    })
    fl = flowmod.load(path)
    assert len(fl.steps) == 7
    assert fl.steps[5]["op"] == "wait_semantic"


@pytest.mark.parametrize("bad_step", [
    {"op": "wait_semantic"},
    {"op": "wait_semantic", "absent": True},
    {"op": "wait_semantic", "ref": "   "},
    {"op": "wait_semantic", "ref": "x", "timeout": -1},
    {"op": "wait_semantic", "ref": "x", "timeout": True},
    {"op": "wait_semantic", "ref": "x", "poll_interval": 0},
    {"op": "wait_semantic", "ref": "x", "fallback_wait": -0.5},
    {"op": "wait_semantic", "ref": "x", "is_enabled": "true"},
    {"op": "tap", "id": "a", "wait_for": "not-a-dict"},
    {"op": "tap", "id": "a", "wait_for": {"ref_typo": "x"}},
    {"op": "tap", "id": "a", "wait_for": {"absent": True}},
    {"op": "shot", "id": "01-a", "wait_for": {"ref": "x"}},
    {"op": "wait", "seconds": 1, "wait_for": {"ref": "x"}},
])
def test_flow_rejects_invalid_wait_semantic_and_wait_for(tmp_path, bad_step):
    path = _write_flow(tmp_path, {"steps": [bad_step]})
    with pytest.raises(flowmod.FlowError):
        flowmod.load(path)


# --------------------------------------------------------------------------- wait_semantic behavior


def test_wait_semantic_immediate_match_and_container_caching(tmp_path, monkeypatch):
    rel = "Documents/App/semantic-snapshot.json"
    snap = tmp_path / rel
    _write_snapshot(str(snap), {
        "schemaVersion": 1,
        "updatedAt": "2026-12-01T08:00:00Z",
        "nodes": [
            {
                "ref": "settings.currency",
                "component": "Row",
                "label": "默认货币 · 人民币",
                "value": "CNY",
                "actions": ["tap", "select"],
                "isEnabled": True,
                "isVisible": True,
            },
            {
                "ref": "hidden.banner",
                "component": "Banner",
                "label": "隐藏项",
                "isVisible": False,
            },
        ],
    })

    rn = _make_runner(tmp_path, monkeypatch, semantic_snapshot_path=rel, container_dir=tmp_path)

    ok, detail = rn.wait_semantic({
        "component": "Row",
        "label_contains": "人民币",
        "value": "CNY",
        "action": "select",
        "is_enabled": True,
    }, timeout=1.0, poll_interval=0.02)
    assert ok is True
    assert detail.startswith("semantic:settings.currency(")

    # Hidden node is ignored by default, matched when include_hidden=True
    ok_hidden, _ = rn.wait_semantic({"ref": "hidden.banner"}, timeout=0.04, poll_interval=0.02)
    assert ok_hidden is False
    ok_included, detail_inc = rn.wait_semantic(
        {"ref": "hidden.banner", "include_hidden": True}, timeout=0.5, poll_interval=0.02
    )
    assert ok_included is True
    assert "hidden.banner" in detail_inc

    # Data container lookup is cached across calls in the same run
    assert rn._test_container_calls["count"] == 1


def test_wait_semantic_handles_raw_list_and_delayed_async_appearance(tmp_path, monkeypatch):
    rel = "Documents/App/semantic-snapshot.json"
    snap = tmp_path / rel

    def delayed_writer():
        time.sleep(0.05)
        snap.parent.mkdir(parents=True, exist_ok=True)
        # Simulate a transient half-written JSON file first
        snap.write_text('{"schemaVersion": 1, "nodes": [{"ref": "incomp', encoding="utf-8")
        time.sleep(0.10)
        # Then write a valid raw-list snapshot containing the target node
        _write_snapshot(str(snap), [
            {"ref": "sheet.confirm", "component": "Sheet", "label": "确认提交", "actions": ["submit"], "isVisible": True}
        ])

    t = threading.Thread(target=delayed_writer, daemon=True)
    t.start()

    rn = _make_runner(tmp_path, monkeypatch, semantic_snapshot_path=rel, container_dir=tmp_path)
    t0 = time.monotonic()
    ok, detail = rn.wait_semantic(
        {"ref": "sheet.confirm", "action": "submit", "label_contains": "确认"},
        timeout=2.0,
        poll_interval=0.02,
    )
    elapsed = time.monotonic() - t0
    t.join(timeout=2.0)

    assert ok is True
    assert detail.startswith("semantic:sheet.confirm(")
    assert elapsed < 1.5


def test_wait_semantic_absent_waits_for_dismissal_and_ignores_missing_file(tmp_path, monkeypatch):
    rel = "Documents/App/semantic-snapshot.json"
    snap = tmp_path / rel

    # Missing file must NOT satisfy absent=True
    rn = _make_runner(tmp_path, monkeypatch, semantic_snapshot_path=rel, container_dir=tmp_path)
    ok_missing, diag_missing = rn.wait_semantic(
        {"ref": "modal.loading", "absent": True}, timeout=0.05, poll_interval=0.02
    )
    assert ok_missing is False
    assert "unreadable" in diag_missing

    # Initially present, dismissed after 0.12s
    _write_snapshot(str(snap), {
        "schemaVersion": 1,
        "nodes": [
            {"ref": "home.root", "isVisible": True},
            {"ref": "modal.loading", "label": "加载中", "isVisible": True},
        ],
    })

    def dismiss_later():
        time.sleep(0.12)
        _write_snapshot(str(snap), {
            "schemaVersion": 1,
            "nodes": [
                {"ref": "home.root", "isVisible": True},
                {"ref": "modal.loading", "label": "加载中", "isVisible": False},
            ],
        })

    t = threading.Thread(target=dismiss_later, daemon=True)
    t.start()
    ok, detail = rn.wait_semantic({"ref": "modal.loading", "absent": True}, timeout=2.0, poll_interval=0.02)
    t.join(timeout=2.0)

    assert ok is True
    assert detail.startswith("semantic:absent(")


def test_wait_semantic_graceful_fallback_when_unconfigured(tmp_path, monkeypatch):
    slept = []
    rn = _make_runner(tmp_path, monkeypatch, semantic_snapshot_path="")
    monkeypatch.setattr(runnermod.time, "sleep", lambda s: slept.append(s))

    ok, detail = rn.wait_semantic({"ref": "home.root"}, fallback_wait=0.75)
    assert ok is True
    assert detail == "fallback-wait:0.75s"
    assert slept == [0.75]
    assert rn._test_container_calls["count"] == 0

    ok2, detail2 = rn.wait_semantic({"ref": "home.root"})
    assert ok2 is True
    assert detail2 == "fallback-noop"


def test_wait_semantic_timeout_diagnostic_and_optional_handling(tmp_path, monkeypatch, capsys):
    rel = "Documents/App/semantic-snapshot.json"
    snap = tmp_path / rel
    _write_snapshot(str(snap), {
        "schemaVersion": 1,
        "nodes": [
            {"ref": "home.header", "isVisible": True},
            {"ref": "home.list", "isVisible": True},
            {"ref": "secret.hidden", "isVisible": False},
        ],
    })

    rn = _make_runner(tmp_path, monkeypatch, semantic_snapshot_path=rel, container_dir=tmp_path)

    rn._op_wait_semantic(
        {"op": "wait_semantic", "ref": "settings.panel", "timeout": 0.05, "poll_interval": 0.02},
        "wait-settings",
    )
    err_out = capsys.readouterr().err
    assert "home.header" in err_out
    assert "home.list" in err_out
    assert "secret.hidden" not in err_out
    assert rn.result.failures == 1
    assert rn.result.steps[-1].ok is False
    assert rn.result.steps[-1].verdict == "semantic-timeout"
    assert "home.header" in rn.result.steps[-1].error

    # Optional wait_semantic times out without incrementing failures
    rn._op_wait_semantic(
        {"op": "wait_semantic", "ref": "promo.banner", "timeout": 0.04, "poll_interval": 0.02, "optional": True},
        "wait-promo",
    )
    assert rn.result.failures == 1
    assert rn.result.steps[-1].ok is True
    assert rn.result.steps[-1].verdict == "optional-timeout"


# --------------------------------------------------------------------------- wait_for on action ops


def test_tap_swipe_type_back_launch_with_wait_for_uses_minimal_settle(tmp_path, monkeypatch):
    rel = "Documents/App/semantic-snapshot.json"
    snap = tmp_path / rel
    _write_snapshot(str(snap), {
        "schemaVersion": 1,
        "nodes": [
            {"ref": "screen.ready", "label": "已就绪", "isVisible": True},
        ],
    })

    rn = _make_runner(tmp_path, monkeypatch, semantic_snapshot_path=rel, container_dir=tmp_path)
    recorded_waits = []

    monkeypatch.setattr(rn, "tap", lambda target, wait=2.0: (recorded_waits.append(("tap", wait)) or True, "id:btn"))
    monkeypatch.setattr(rn, "swipe", lambda y1, y2, wait=1.4: recorded_waits.append(("swipe", wait)))
    monkeypatch.setattr(runnermod.dev, "type_text", lambda axe, udid, txt: True)
    monkeypatch.setattr(rn, "wait", lambda s: recorded_waits.append(("wait", s)))
    monkeypatch.setattr(rn, "back", lambda wait=None: recorded_waits.append(("back", wait)) or True)
    monkeypatch.setattr(runnermod.dev, "terminate", lambda u, b: None)
    monkeypatch.setattr(runnermod.dev, "launch", lambda u, b, a=None: True)

    rn._op_tap({"op": "tap", "id": "btn", "wait": 2.4, "wait_for": {"ref": "screen.ready"}}, "tap-btn")
    rn._op_swipe({"op": "swipe", "wait": 1.8, "wait_for": {"ref": "screen.ready"}}, "swipe-1")
    rn._op_type({"op": "type", "text": "abc", "wait": 1.2, "wait_for": {"ref": "screen.ready"}}, "type-1")
    rn._op_back({"op": "back", "wait": 1.6, "wait_for": {"ref": "screen.ready"}}, "back-1")
    rn._op_launch({"op": "launch", "wait_for": {"ref": "screen.ready"}}, "launch-1")

    assert rn.result.failures == 0
    assert all(s.ok for s in rn.result.steps)
    assert ("tap", 0.05) in recorded_waits
    assert ("swipe", 0.05) in recorded_waits
    assert ("back", 0.05) in recorded_waits
    assert ("wait", 0.05) in recorded_waits
    assert all(w <= 0.05 for _, w in recorded_waits)
    assert "semantic:screen.ready(" in rn.result.steps[0].how


def test_tap_with_wait_for_falls_back_to_wait_when_unconfigured(tmp_path, monkeypatch):
    rn = _make_runner(tmp_path, monkeypatch, semantic_snapshot_path="")
    seen = []
    monkeypatch.setattr(rn, "tap", lambda target, wait=2.0: (seen.append(wait) or True, "id:btn"))

    rn._op_tap({"op": "tap", "id": "btn", "wait": 2.4, "wait_for": {"ref": "screen.ready"}}, "tap-1")
    rn._op_tap({"op": "tap", "id": "btn", "wait_for": {"ref": "screen.ready", "fallback_wait": 1.7}}, "tap-2")

    assert seen == [2.4, 1.7]
    assert rn.result.failures == 0


def test_tap_with_wait_for_timeout_marks_failure(tmp_path, monkeypatch):
    rel = "Documents/App/semantic-snapshot.json"
    snap = tmp_path / rel
    _write_snapshot(str(snap), {"schemaVersion": 1, "nodes": [{"ref": "still.home", "isVisible": True}]})

    rn = _make_runner(tmp_path, monkeypatch, semantic_snapshot_path=rel, container_dir=tmp_path)
    monkeypatch.setattr(rn, "tap", lambda target, wait=2.0: (True, "id:btn.detail"))

    rn._op_tap(
        {"op": "tap", "id": "btn.detail", "wait_for": {"ref": "detail.root", "timeout": 0.04, "poll_interval": 0.02}},
        "btn.detail",
    )
    assert rn.result.failures == 1
    assert rn.result.steps[-1].ok is False
    assert rn.result.steps[-1].verdict == "semantic-timeout"
    assert "still.home" in rn.result.steps[-1].error
    assert rn._segment_tap_failed == "btn.detail"


# --------------------------------------------------------------------------- navmap compatibility


def test_navmap_preserves_tap_edges_across_wait_semantic():
    flow_spec = {
        "name": "semantic-nav",
        "startTab": "tab.home",
        "steps": [
            {"op": "shot", "id": "01-home-default", "title": "Home"},
            {"op": "tap", "id": "btn.detail", "label": "详情", "wait_for": {"ref": "detail.root"}},
            {"op": "wait_semantic", "ref": "detail.list", "timeout": 3.0},
            {"op": "shot", "id": "02-home-detail", "title": "Detail"},
        ],
    }
    tree = navmap.build_tree([flow_spec])
    tab_node = tree["children"][0]
    home_node = tab_node["children"][0]
    assert home_node["id"] == "01-home-default"
    assert len(home_node["children"]) == 1
    detail_node = home_node["children"][0]
    assert detail_node["id"] == "02-home-detail"
    assert detail_node["via"]["target"] == "btn.detail"
