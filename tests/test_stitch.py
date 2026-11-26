"""Tests for long-screenshot stitching, flow validation, and Runner.longshot."""

from __future__ import annotations

import json
import os
import sys

import pytest
PIL = pytest.importorskip("PIL")
from PIL import Image, ImageChops, ImageDraw  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ujshot import flow as flowmod, runner as runnermod, stitch  # noqa: E402


# --------------------------------------------------------------------------- helpers

def _make_tall_canvas(width: int = 240, body_height: int = 1200, header_h: int = 60, footer_h: int = 80):
    """Build a synthetic tall canvas with distinct non-repeating visual blocks."""
    total_h = header_h + body_height + footer_h
    img = Image.new("RGB", (width, total_h), (245, 245, 248))
    draw = ImageDraw.Draw(img)

    if header_h > 0:
        draw.rectangle([0, 0, width - 1, header_h - 1], fill=(24, 34, 52))
        draw.rectangle([16, 16, width - 17, max(20, header_h - 16)], fill=(70, 130, 180))
        draw.line([0, header_h - 1, width - 1, header_h - 1], fill=(200, 200, 210))

    # Draw distinct numbered cards along the scrollable body so every vertical band is unique
    y = header_h
    card_idx = 0
    palette = [
        (220, 70, 70),
        (60, 165, 95),
        (65, 115, 215),
        (215, 145, 45),
        (150, 80, 195),
        (45, 165, 175),
    ]
    while y < header_h + body_height:
        card_h = 80 + (card_idx % 3) * 20
        bottom = min(header_h + body_height - 1, y + card_h - 10)
        if bottom > y + 8:
            color = palette[card_idx % len(palette)]
            accent = ((card_idx * 47) % 255, (card_idx * 89) % 255, (card_idx * 131) % 255)
            draw.rectangle([14, y + 4, width - 15, bottom], fill=color, outline=(40, 40, 50))
            bar_w = 30 + ((card_idx * 29) % max(40, width - 80))
            draw.rectangle([26, y + 14, min(width - 26, 26 + bar_w), min(bottom - 4, y + 32)], fill=accent)
            # Small asymmetric notch varying by card_idx
            notch_x = 26 + ((card_idx * 37) % max(20, width - 60))
            draw.rectangle([notch_x, max(y + 4, bottom - 18), notch_x + 18, bottom - 4], fill=(250, 250, 250))
        y += card_h
        card_idx += 1

    if footer_h > 0:
        fy = header_h + body_height
        draw.rectangle([0, fy, width - 1, total_h - 1], fill=(32, 34, 38))
        draw.line([0, fy, width - 1, fy], fill=(90, 95, 105))
        for k in range(3):
            cx = 40 + k * 75
            draw.rectangle([cx, fy + 18, cx + 28, min(total_h - 12, fy + 52)], fill=(140 + k * 25, 160, 210))

    return img


def _slice_viewport_frames(
    canvas: Image.Image,
    view_h: int,
    header_h: int,
    footer_h: int,
    step_px: int,
):
    """Slice a tall canvas into overlapping viewport screenshots with fixed header & footer."""
    w, total_h = canvas.size
    body_start = header_h
    body_end = total_h - footer_h
    sh = view_h - header_h - footer_h
    assert sh > 0
    assert body_end - body_start >= sh

    header = canvas.crop((0, 0, w, header_h)) if header_h > 0 else None
    footer = canvas.crop((0, body_end, w, total_h)) if footer_h > 0 else None

    frames = []
    offset = body_start
    max_offset = body_end - sh
    while True:
        frame = Image.new("RGB", (w, view_h))
        if header is not None:
            frame.paste(header, (0, 0))
        frame.paste(canvas.crop((0, offset, w, offset + sh)), (0, header_h))
        if footer is not None:
            frame.paste(footer, (0, view_h - footer_h))
        frames.append(frame)
        if offset >= max_offset:
            break
        offset = min(max_offset, offset + step_px)
    return frames


def _images_equal(a: Image.Image, b: Image.Image) -> bool:
    if a.size != b.size:
        return False
    diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox()
    return diff is None


# --------------------------------------------------------------------------- stitch unit tests

def test_stitch_reconstructs_tall_image_with_header_and_footer():
    canvas = _make_tall_canvas(width=240, body_height=1100, header_h=64, footer_h=72)
    frames = _slice_viewport_frames(canvas, view_h=460, header_h=64, footer_h=72, step_px=190)
    assert len(frames) >= 4

    res = stitch.stitch_images(frames)
    assert res.header_height == 64
    assert res.footer_height == 72
    assert res.frames_used == len(frames)
    assert res.image.size == canvas.size
    assert _images_equal(res.image, canvas)


def test_stitch_footerless_case():
    canvas = _make_tall_canvas(width=220, body_height=960, header_h=56, footer_h=0)
    frames = _slice_viewport_frames(canvas, view_h=420, header_h=56, footer_h=0, step_px=210)

    res = stitch.stitch_images(frames)
    assert res.header_height == 56
    assert res.footer_height == 0
    assert res.image.size == canvas.size
    assert _images_equal(res.image, canvas)


def test_stitch_chrome_less_horizontal_bands():
    # Rows are horizontally uniform (only vertical color transitions), testing vertical-diff anchors.
    w, total_h = 180, 900
    canvas = Image.new("RGB", (w, total_h))
    draw = ImageDraw.Draw(canvas)
    for idx, y in enumerate(range(0, total_h, 30)):
        color = ((idx * 37) % 240 + 10, (idx * 71) % 240 + 10, (idx * 113) % 240 + 10)
        draw.rectangle([0, y, w - 1, min(total_h - 1, y + 29)], fill=color)

    frames = _slice_viewport_frames(canvas, view_h=360, header_h=0, footer_h=0, step_px=180)
    res = stitch.stitch_images(frames)
    assert res.header_height == 0
    assert res.footer_height == 0
    assert _images_equal(res.image, canvas)


def test_stitch_no_scroll_single_and_duplicate_frames():
    canvas = _make_tall_canvas(width=200, body_height=300, header_h=40, footer_h=60)
    single = stitch.stitch_images([canvas])
    assert single.frames_used == 1
    assert _images_equal(single.image, canvas)

    dup = stitch.stitch_images([canvas, canvas.copy(), canvas.copy()])
    assert dup.frames_used == 1
    assert dup.skipped_frames == 2
    assert _images_equal(dup.image, canvas)


def test_stitch_handles_bounce_gracefully():
    canvas = _make_tall_canvas(width=220, body_height=760, header_h=50, footer_h=50)
    frames = _slice_viewport_frames(canvas, view_h=400, header_h=50, footer_h=50, step_px=180)
    # Insert a backward-bounced frame (shifted up 40px relative to frames[1]) after frames[1]
    bounced = _slice_viewport_frames(canvas, view_h=400, header_h=50, footer_h=50, step_px=140)[1]
    with_bounce = [frames[0], frames[1], bounced] + frames[2:]

    res = stitch.stitch_images(with_bounce)
    assert res.skipped_frames >= 1
    assert _images_equal(res.image, canvas)


def test_stitch_files_roundtrip(tmp_path):
    canvas = _make_tall_canvas(width=200, body_height=680, header_h=48, footer_h=48)
    frames = _slice_viewport_frames(canvas, view_h=360, header_h=48, footer_h=48, step_px=150)
    paths = []
    for i, f in enumerate(frames):
        p = str(tmp_path / f"f-{i}.png")
        f.save(p)
        paths.append(p)
    out = str(tmp_path / "stitched.png")
    res = stitch.stitch_files(paths, out)
    assert os.path.exists(out)
    loaded = Image.open(out)
    assert loaded.width == 200
    assert _images_equal(loaded, canvas)
    assert res.frames_used == len(frames)


# --------------------------------------------------------------------------- flow validation

def _write_flow(tmp_path, data):
    p = tmp_path / "flow.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(p)


def test_flow_validates_longshot_op(tmp_path):
    path = _write_flow(tmp_path, {
        "steps": [
            {
                "op": "longshot",
                "id": "04-settings-long",
                "title": "设置（长图）",
                "maxScrolls": 8,
                "scrollRatio": 0.6,
                "expect": ["设置"],
                "expectAbsent": ["TODO"],
            }
        ],
        "beforeMap": {"04-settings-long": "04-settings-long.png"},
    })
    fl = flowmod.load(path, shot_id_style="en")
    assert fl.shot_ids == ["04-settings-long"]


@pytest.mark.parametrize("bad_step", [
    {"op": "longshot", "title": "missing id"},
    {"op": "longshot", "id": "01-a-b", "maxScrolls": 0},
    {"op": "longshot", "id": "01-a-b", "maxScrolls": -2},
    {"op": "longshot", "id": "01-a-b", "maxScrolls": True},
    {"op": "longshot", "id": "01-a-b", "scrollRatio": 0},
    {"op": "longshot", "id": "01-a-b", "scrollRatio": 1.2},
    {"op": "longshot", "id": "01-a-b", "scrollRatio": "0.6"},
    {"op": "longshot", "id": "01-a-b", "duration": -1},
])
def test_flow_rejects_invalid_longshot(tmp_path, bad_step):
    path = _write_flow(tmp_path, {"steps": [bad_step]})
    with pytest.raises(flowmod.FlowError):
        flowmod.load(path)


def test_flow_rejects_duplicate_id_across_shot_and_longshot(tmp_path):
    path = _write_flow(tmp_path, {"steps": [
        {"op": "shot", "id": "01-home-default"},
        {"op": "longshot", "id": "01-home-default"},
    ]})
    with pytest.raises(flowmod.FlowError):
        flowmod.load(path)


# --------------------------------------------------------------------------- runner integration (mocked device)

def test_runner_longshot_loop_ocr_union_and_scroll_back(tmp_path, monkeypatch):
    canvas = _make_tall_canvas(width=200, body_height=620, header_h=40, footer_h=40)
    frames = _slice_viewport_frames(canvas, view_h=340, header_h=40, footer_h=40, step_px=160)
    # Add duplicate end frame to verify early stop when diff < 0.5%
    seq = frames + [frames[-1].copy()]
    state = {"idx": 0, "swipes": []}

    monkeypatch.setattr(runnermod.dev, "display_size", lambda axe, udid: (200, 340))
    monkeypatch.setattr(runnermod.dev, "ax_tree", lambda axe, udid: ([{"type": "Application"}], [{"type": "Application"}, {"type": "Button"}]))
    monkeypatch.setattr(runnermod.dev, "terminate", lambda udid, b: None)
    monkeypatch.setattr(runnermod.dev, "launch", lambda udid, b, a=None: True)

    def fake_screenshot(udid, path):
        i = min(state["idx"], len(seq) - 1)
        seq[i].save(path)
        return True

    def fake_swipe(axe, udid, x1, y1, x2, y2, duration=None, delta=None):
        state["swipes"].append((y1, y2, duration, delta))
        if y1 > y2:  # swipe up (scroll down)
            state["idx"] = min(len(seq) - 1, state["idx"] + 1)
        else:        # swipe down (scroll back to top)
            state["idx"] = max(0, state["idx"] - 1)
        return True

    monkeypatch.setattr(runnermod.dev, "screenshot", fake_screenshot)
    monkeypatch.setattr(runnermod.dev, "swipe", fake_swipe)
    monkeypatch.setattr(runnermod.time, "sleep", lambda _s: None)

    def fake_ocr(png_path):
        # Return frame-dependent OCR lines based on current frame filename
        name = os.path.basename(png_path)
        if "frame-0" in name:
            return {"file": png_path, "w": 200, "h": 340, "lines": [
                {"t": "设置", "x": 0.1, "y": 0.02, "w": 0.2, "h": 0.05, "cx": 0.2, "cy": 0.045},
                {"t": "顶部项", "x": 0.1, "y": 0.25, "w": 0.3, "h": 0.05, "cx": 0.25, "cy": 0.275},
            ]}
        if "frame-1" in name:
            return {"file": png_path, "w": 200, "h": 340, "lines": [
                {"t": "设置", "x": 0.1, "y": 0.02, "w": 0.2, "h": 0.05, "cx": 0.2, "cy": 0.045},
                {"t": "中部项", "x": 0.1, "y": 0.60, "w": 0.3, "h": 0.05, "cx": 0.25, "cy": 0.625},
            ]}
        return {"file": png_path, "w": 200, "h": 340, "lines": [
            {"t": "设置", "x": 0.1, "y": 0.02, "w": 0.2, "h": 0.05, "cx": 0.2, "cy": 0.045},
            {"t": "底部隐私政策", "x": 0.1, "y": 0.75, "w": 0.4, "h": 0.05, "cx": 0.3, "cy": 0.775},
        ]}

    monkeypatch.setattr(runnermod.ocr, "recognize", fake_ocr)

    fl = flowmod.Flow(
        name="long-test",
        restart=False,
        steps=[{
            "op": "longshot",
            "id": "04-settings-long",
            "title": "设置（长图）",
            "maxScrolls": 8,
            "scrollRatio": 0.6,
            "expect": ["顶部项", "底部隐私政策"],
            "expectAbsent": ["TODO"],
        }],
    )
    rn = runnermod.Runner(axe="axe", udid="00000000-1111-2222-3333-444444444444",
                          flow=fl, outdir=str(tmp_path / "out"), bundle="")
    # Skip restart by calling run() with patched restart
    monkeypatch.setattr(rn, "restart", lambda: True)
    result = rn.run()

    assert result.ok
    assert len(result.shots) == 1
    step = result.steps[0]
    assert step.verdict == "ok"
    assert step.frames == len(frames)
    assert step.nodes == 2

    out_png = tmp_path / "out" / "screens" / "04-settings-long.png"
    assert out_png.is_file()
    stitched_im = Image.open(out_png)
    assert stitched_im.width == 200
    assert _images_equal(stitched_im, canvas)

    # Verify scroll-up swipes used slow duration & small delta, and scrolled back down same count
    up_swipes = [s for s in state["swipes"] if s[0] > s[1]]
    down_swipes = [s for s in state["swipes"] if s[0] < s[1]]
    assert len(up_swipes) == len(frames)  # stopped on duplicate final frame
    assert all(s[2] == 1.8 and s[3] == 10 for s in up_swipes)
    assert len(down_swipes) == len(up_swipes)
    assert state["idx"] == 0  # back at top

    # Verify AX & merged OCR sidecars exist and coordinates are scaled to stitched height
    assert (tmp_path / "out" / "trees" / "04-settings-long.json").is_file()
    ocr_json = json.loads((tmp_path / "out" / "ocr" / "04-settings-long.json").read_text(encoding="utf-8"))
    assert ocr_json["w"] == canvas.width
    assert ocr_json["h"] == canvas.height
    line_texts = [ln["t"] for ln in ocr_json["lines"]]
    assert "顶部项" in line_texts
    assert "底部隐私政策" in line_texts


def test_runner_longshot_detects_expect_absent_below_fold(tmp_path, monkeypatch):
    canvas = _make_tall_canvas(width=200, body_height=500, header_h=40, footer_h=40)
    frames = _slice_viewport_frames(canvas, view_h=320, header_h=40, footer_h=40, step_px=180)
    state = {"idx": 0}

    monkeypatch.setattr(runnermod.dev, "display_size", lambda axe, udid: (200, 320))
    monkeypatch.setattr(runnermod.dev, "ax_tree", lambda axe, udid: ([], []))
    monkeypatch.setattr(runnermod.dev, "screenshot", lambda u, p: (frames[min(state["idx"], len(frames) - 1)].save(p) or True))
    monkeypatch.setattr(runnermod.dev, "swipe", lambda a, u, x1, y1, x2, y2, **kw: (state.__setitem__("idx", state["idx"] + (1 if y1 > y2 else -1)) or True))
    monkeypatch.setattr(runnermod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(runnermod.ocr, "recognize", lambda p: {
        "file": p, "w": 200, "h": 320,
        "lines": [{"t": "CNY" if "frame-1" in p else "人民币", "x": 0.1, "y": 0.5, "w": 0.2, "h": 0.05, "cx": 0.2, "cy": 0.525}],
    })

    fl = flowmod.Flow(
        name="leak-test",
        steps=[{"op": "longshot", "id": "01-long", "maxScrolls": 1, "expectAbsent": ["CNY"]}],
    )
    rn = runnermod.Runner(axe="axe", udid="00000000-1111-2222-3333-444444444444",
                          flow=fl, outdir=str(tmp_path / "out"))
    monkeypatch.setattr(rn, "restart", lambda: True)
    result = rn.run()
    assert not result.ok
    assert result.steps[0].verdict == "unexpected-text"


def test_runner_longshot_falls_back_when_pillow_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runnermod.dev, "display_size", lambda axe, udid: (200, 320))
    monkeypatch.setattr(runnermod.stitch, "pillow_available", lambda: False)

    called = {"shot": 0}
    fl = flowmod.Flow(name="fallback", steps=[{"op": "longshot", "id": "01-long"}])
    rn = runnermod.Runner(axe="axe", udid="00000000-1111-2222-3333-444444444444",
                          flow=fl, outdir=str(tmp_path / "out"))
    monkeypatch.setattr(rn, "restart", lambda: True)

    def fake_shot(spec):
        called["shot"] += 1
        st = runnermod.Step(id=spec["id"], title=spec["id"], verdict="ok", nodes=1)
        rn.result.steps.append(st)
        return st

    monkeypatch.setattr(rn, "shot", fake_shot)
    res = rn.run()
    assert res.ok
    assert called["shot"] == 1
    assert "Pillow" in capsys.readouterr().err
