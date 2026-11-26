"""Tests for screenshot safety guardrails: wrong-app, upstream-tap-failed, and board protection."""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ujshot import board, flow as flowmod, runner as runnermod  # noqa: E402
from ujshot.types import Step  # noqa: E402


def _make_runner(tmp_path, monkeypatch, steps=None, ocr_text="正常页面"):
    Image = pytest.importorskip("PIL.Image")

    monkeypatch.setattr(runnermod.dev, "display_size", lambda axe, udid: (200, 400))
    monkeypatch.setattr(runnermod.time, "sleep", lambda _s: None)

    call_idx = {"n": 0}

    def fake_screenshot(udid, path):
        call_idx["n"] += 1
        im = Image.new("RGB", (200, 400), (20 + call_idx["n"] * 15, 40, 60))
        im.save(path)
        return True

    monkeypatch.setattr(runnermod.dev, "screenshot", fake_screenshot)
    monkeypatch.setattr(
        runnermod.ocr,
        "recognize",
        lambda png_path: {
            "file": png_path,
            "w": 200,
            "h": 400,
            "lines": [
                {"t": ocr_text, "x": 0.1, "y": 0.2, "w": 0.4, "h": 0.05, "cx": 0.3, "cy": 0.225}
            ],
        },
    )

    fl = flowmod.Flow(name="guard-test", restart=False, steps=steps or [])
    return runnermod.Runner(
        axe="axe",
        udid="00000000-1111-2222-3333-444444444444",
        flow=fl,
        outdir=str(tmp_path / "out"),
        bundle="com.example.app",
    )


# --------------------------------------------------------------------------- _foreground_app_label

def test_foreground_app_label_extraction():
    assert runnermod._foreground_app_label([]) is None
    assert runnermod._foreground_app_label([{"type": "Button", "AXLabel": "OK"}]) is None
    # Synthetic mock Application node without label/title metadata returns None
    assert runnermod._foreground_app_label([{"type": "Application"}, {"type": "Button"}]) is None

    assert runnermod._foreground_app_label([{"type": "Application", "AXLabel": " "}]) == " "
    assert runnermod._foreground_app_label([{"role": "AXApplication", "AXTitle": "SpringBoard"}]) == "SpringBoard"
    assert runnermod._foreground_app_label([{"type": "Application", "AXLabel": "一记"}]) == "一记"


# --------------------------------------------------------------------------- Guardrail 1: wrong-app

@pytest.mark.parametrize(
    "ax_node",
    [
        {"type": "Application", "AXLabel": " "},
        {"type": "Application", "AXLabel": ""},
        {"type": "Application", "AXLabel": "SpringBoard"},
        {"role": "AXApplication", "AXTitle": "springboard"},
    ],
)
def test_shot_detects_home_screen_or_springboard_as_wrong_app(tmp_path, monkeypatch, ax_node):
    rn = _make_runner(tmp_path, monkeypatch)
    monkeypatch.setattr(runnermod.dev, "ax_tree", lambda axe, udid: ([ax_node], [ax_node]))

    step = rn.shot({"id": "01-home", "expect": ["不存在的文案"]})
    assert step.verdict == "wrong-app"
    assert step.ok is False
    assert rn.result.failures == 1


def test_shot_detects_switched_foreign_app(tmp_path, monkeypatch):
    rn = _make_runner(tmp_path, monkeypatch)
    trees = iter([
        [{"type": "Application", "AXLabel": "一记"}, {"type": "Button", "AXLabel": "保存"}],
        [{"type": "Application", "AXLabel": "Settings"}, {"type": "Button", "AXLabel": "General"}],
    ])
    monkeypatch.setattr(runnermod.dev, "ax_tree", lambda axe, udid: ([], next(trees)))

    s1 = rn.shot({"id": "01-app"})
    assert s1.verdict == "ok"
    assert s1.ok is True
    assert rn._expected_app_label == "一记"

    s2 = rn.shot({"id": "02-foreign"})
    assert s2.verdict == "wrong-app"
    assert s2.ok is False
    assert rn.result.failures == 1


# --------------------------------------------------------------------------- Guardrail 2: upstream-tap-failed

def test_mandatory_tap_failure_marks_subsequent_shot_upstream_tap_failed(tmp_path, monkeypatch):
    rn = _make_runner(tmp_path, monkeypatch)
    app_nodes = [{"type": "Application", "AXLabel": "一记"}]
    monkeypatch.setattr(runnermod.dev, "ax_tree", lambda axe, udid: (app_nodes, app_nodes))
    monkeypatch.setattr(rn, "tap", lambda target, wait=2.0: (False, "not-found"))

    rn._op_tap({"op": "tap", "id": "btn.settings"}, "btn.settings")
    assert rn._segment_tap_failed == "btn.settings"

    step = rn.shot({"id": "02-settings"})
    assert step.verdict == "upstream-tap-failed"
    assert step.ok is False
    assert "前置点击失败: btn.settings" in step.note


def test_optional_tap_failure_does_not_trigger_upstream_tap_failed(tmp_path, monkeypatch):
    rn = _make_runner(tmp_path, monkeypatch)
    app_nodes = [{"type": "Application", "AXLabel": "一记"}]
    monkeypatch.setattr(runnermod.dev, "ax_tree", lambda axe, udid: (app_nodes, app_nodes))
    monkeypatch.setattr(rn, "tap", lambda target, wait=2.0: (False, "not-found"))

    rn._op_tap({"op": "tap", "id": "btn.dismiss", "optional": True}, "btn.dismiss")
    assert rn._segment_tap_failed is None

    step = rn.shot({"id": "02-after-optional"})
    assert step.verdict == "ok"
    assert step.ok is True


def test_top_level_tap_and_launch_restart_clear_upstream_tap_failed(tmp_path, monkeypatch):
    rn = _make_runner(tmp_path, monkeypatch)
    app_nodes = [{"type": "Application", "AXLabel": "一记"}]
    monkeypatch.setattr(runnermod.dev, "ax_tree", lambda axe, udid: (app_nodes, app_nodes))

    # Mandatory tap fails
    monkeypatch.setattr(rn, "tap", lambda target, wait=2.0: (False, "not-found"))
    rn._op_tap({"op": "tap", "id": "btn.broken"}, "btn.broken")
    assert rn._segment_tap_failed == "btn.broken"

    # Non-top-level tap succeeding should NOT clear it
    monkeypatch.setattr(rn, "tap", lambda target, wait=2.0: (True, "id:btn.sub"))
    rn._op_tap({"op": "tap", "id": "btn.sub"}, "btn.sub")
    assert rn._segment_tap_failed == "btn.broken"

    # Top-level tab switch succeeding SHOULD clear it
    rn._op_tap({"op": "tap", "id": "tab.settings"}, "tab.settings")
    assert rn._segment_tap_failed is None
    s_ok = rn.shot({"id": "03-settings"})
    assert s_ok.verdict == "ok"
    assert s_ok.ok is True

    # Fail again, then launch / restart clears it
    monkeypatch.setattr(rn, "tap", lambda target, wait=2.0: (False, "not-found"))
    rn._op_tap({"op": "tap", "id": "btn.broken2"}, "btn.broken2")
    assert rn._segment_tap_failed == "btn.broken2"

    monkeypatch.setattr(runnermod.dev, "terminate", lambda u, b: None)
    monkeypatch.setattr(runnermod.dev, "launch", lambda u, b, a=None: True)
    monkeypatch.setattr(rn, "screen_text", lambda: "首页")
    monkeypatch.setattr(rn, "nodes", lambda: [{"type": "Button"}] * 6)
    assert rn.restart() is True
    assert rn._segment_tap_failed is None

    rn._segment_tap_failed = "btn.broken3"
    monkeypatch.setattr(rn, "restart", lambda: True)
    rn._op_launch({"op": "launch"}, "launch")
    assert rn._segment_tap_failed is None


# --------------------------------------------------------------------------- Board Protection

def test_board_copy_shots_skips_bad_verdicts_and_protects_existing_png(tmp_path):
    bdir = tmp_path / "board"
    out = tmp_path / "out"
    (out / "screens").mkdir(parents=True)
    (out / "trees").mkdir(parents=True)
    (out / "ocr").mkdir(parents=True)

    # Pre-existing good screenshot on the board (both root & after/246)
    bdir.mkdir(parents=True)
    existing_good = bdir / "01-home.png"
    existing_good.write_bytes(b"GOOD_ORIGINAL_PNG")

    # Bad shots & one good shot in run output
    (out / "screens" / "01-home.png").write_bytes(b"HOME_SCREEN_GARBAGE")
    (out / "trees" / "01-home.json").write_text("[]", encoding="utf-8")
    (out / "screens" / "02-detail.png").write_bytes(b"STALE_WRONG_SCREEN")
    (out / "screens" / "03-ok.png").write_bytes(b"REAL_OK_SCREEN")

    shots = [
        Step(id="01-home", title="首页", verdict="wrong-app", ok=False, note="前台应用异常: SpringBoard"),
        Step(id="02-detail", title="详情", verdict="upstream-tap-failed", ok=False, note="前置点击失败: row.1"),
        Step(id="03-ok", title="正常页", verdict="ok", ok=True),
    ]

    placed, _ = board.copy_shots(str(bdir), str(out), shots, as_after=False)
    assert placed == ["03-ok.png"]
    assert existing_good.read_bytes() == b"GOOD_ORIGINAL_PNG"
    assert not (bdir / "02-detail.png").exists()
    assert (bdir / "03-ok.png").read_bytes() == b"REAL_OK_SCREEN"
    assert not (bdir / ".meta" / "before" / "dark" / "01-home.ax.json").exists()
    assert board.copy_shots.last_skipped_bad == [
        ("01-home.png", "wrong-app"),
        ("02-detail.png", "upstream-tap-failed"),
    ]

    # Annotations still record open alerts explaining why they were skipped
    count = board.write_annotations(str(bdir), shots, as_after=False)
    assert count == 3
    anns = json.loads((bdir / "annotations.json").read_text(encoding="utf-8"))["annotations"]
    by_img = {a["image"]: a for a in anns}
    assert by_img["01-home.png"]["status"] == "open"
    assert "wrong-app" in by_img["01-home.png"]["text"]
    assert by_img["02-detail.png"]["status"] == "open"
    assert "前置点击失败: row.1" in by_img["02-detail.png"]["text"]
    assert by_img["03-ok.png"]["status"] == "accepted"

    # Dict-shaped shots are also guarded, and allow_bad=True overrides the protection
    dict_shots = [{"id": "02-detail", "verdict": "upstream-tap-failed"}]
    placed_dict, _ = board.copy_shots(str(bdir), str(out), dict_shots, as_after=True, round_build="250")
    assert placed_dict == []
    assert board.copy_shots.last_skipped_bad == [("02-detail.png", "upstream-tap-failed")]

    placed_override, _ = board.copy_shots(
        str(bdir), str(out), shots, as_after=True, round_build="250", allow_bad=True
    )
    assert placed_override == ["01-home.png", "02-detail.png", "03-ok.png"]
    assert board.copy_shots.last_skipped_bad == []
    assert (bdir / "after" / "250" / "01-home.png").read_bytes() == b"HOME_SCREEN_GARBAGE"
