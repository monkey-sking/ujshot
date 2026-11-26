"""Tests for navigation mind-map derivation, version diffing, placeholders, meta sync, and HTTP endpoints."""

from __future__ import annotations

import json
import plistlib
import struct
import threading
import urllib.error
import urllib.request
import zlib
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from ujshot import navmap, reviewboard


def _make_png(width: int, height: int, rgb: tuple = (20, 30, 40)) -> bytes:
    """Create a valid minimal RGB PNG in pure Python (no Pillow required)."""
    row = b"\x00" + bytes(rgb) * width
    raw = row * height

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _child_map(node: dict) -> dict:
    return {c["id"]: c for c in node.get("children", [])}


# --------------------------------------------------------------------------- build_tree

def test_build_tree_tabs_back_launch_and_via():
    flow = {
        "name": "nav",
        "startTab": "HomeTab",
        "steps": [
            {"op": "shot", "id": "01-home", "title": "首页：默认态"},
            {"op": "tap", "label": "详情", "wait": 1.0},
            {"op": "wait", "seconds": 0.5},
            {"op": "shot", "id": "02-detail", "title": "详情页"},
            {"op": "swipe", "direction": "up"},
            {"op": "longshot", "id": "02b-detail-long", "title": "详情长图"},
            {"op": "back"},
            {"op": "back"},
            {"op": "tap", "id": "tab.records"},
            {"op": "shot", "id": "03-records", "title": "记录"},
            {"op": "tap", "id": "HomeTab"},
            {"op": "shot", "id": "01-home"},
            {"op": "tap", "label": "设置", "tab": True},
            {"op": "shot", "id": "04-settings", "title": "设置"},
            {"op": "tap", "label": "关于"},
            {"op": "shot", "id": "05-about", "title": "关于"},
            {"op": "launch"},
            {"op": "shot", "id": "06-restarted", "title": "重启后"},
        ],
    }

    tree = navmap.build_tree([flow], app_title="DemoApp")
    assert tree["id"] == "app"
    assert tree["title"] == "DemoApp"

    root_children = _child_map(tree)
    assert list(root_children.keys()) == ["tab:HomeTab", "tab:tab.records", "tab:设置"]

    tab_home = root_children["tab:HomeTab"]
    assert tab_home["kind"] == "tab"
    assert tab_home["title"] == "首页"
    assert tab_home["via"] == {"op": "tap", "target": "HomeTab"}
    home_children = _child_map(tab_home)
    assert list(home_children.keys()) == ["01-home", "06-restarted"]

    home = home_children["01-home"]
    assert home["kind"] == "screen"
    assert home["via"] is None
    detail = _child_map(home)["02-detail"]
    assert detail["via"] == {"op": "tap", "target": "详情"}
    long_node = _child_map(detail)["02b-detail-long"]
    assert long_node["via"] == {"op": "swipe", "direction": "up"}

    tab_records = root_children["tab:tab.records"]
    assert tab_records["via"] == {"op": "tap", "target": "tab.records"}
    assert tab_records["title"] == "记录"
    assert list(_child_map(tab_records).keys()) == ["03-records"]

    tab_settings = root_children["tab:设置"]
    assert tab_settings["via"] == {"op": "tap", "target": "设置"}
    assert _child_map(_child_map(tab_settings)["04-settings"])["05-about"]["via"] == {"op": "tap", "target": "关于"}


def test_build_tree_without_start_tab_and_tab_title_heuristics():
    f_no_tab = {
        "name": "onboarding",
        "steps": [
            {"op": "shot", "id": "00-welcome", "title": "欢迎"},
            {"op": "tap", "label": "下一步"},
            {"op": "shot", "id": "00b-step2", "title": "第二步"},
            {"op": "launch"},
            {"op": "shot", "id": "00c-after-launch", "title": "重启欢迎"},
        ],
    }
    f_id_tab = {
        "name": "id-only",
        "startTab": "tab.archive",
        "steps": [
            {"op": "shot", "id": "01-归档-默认态"},
        ],
    }
    f_explicit = {
        "name": "explicit",
        "startTab": "tab.me",
        "tabTitles": {"tab.me": "我的"},
        "steps": [
            {"op": "shot", "id": "99-profile", "title": "个人资料设置"},
        ],
    }

    tree = navmap.build_tree([f_no_tab, f_id_tab, f_explicit])
    root_children = _child_map(tree)
    assert list(root_children.keys()) == ["00-welcome", "00c-after-launch", "tab:tab.archive", "tab:tab.me"]
    assert root_children["00-welcome"]["kind"] == "screen"
    assert root_children["tab:tab.archive"]["title"] == "归档"
    assert root_children["tab:tab.me"]["title"] == "我的"


def test_build_tree_merges_multiple_flows_and_shared_prefixes():
    f1 = {
        "name": "flow1",
        "steps": [
            {"op": "shot", "id": "01-home", "title": "首页"},
            {"op": "tap", "id": "tab.settings"},
            {"op": "shot", "id": "02-settings", "title": "设置"},
            {"op": "tap", "label": "关于"},
            {"op": "shot", "id": "03-about", "title": "关于"},
        ],
    }
    f2 = {
        "name": "flow2",
        "steps": [
            {"op": "shot", "id": "01-home"},
            {"op": "tap", "id": "tab.settings"},
            {"op": "shot", "id": "02-settings"},
            {"op": "tap", "label": "币种"},
            {"op": "shot", "id": "04-currency", "title": "币种"},
            {"op": "back"},
            {"op": "tap", "label": "语言"},
            {"op": "shot", "id": "05-lang", "title": "语言"},
        ],
    }

    tree = navmap.build_tree([f1, f2])
    root_children = _child_map(tree)
    assert list(root_children.keys()) == ["01-home", "tab:tab.settings"]
    tab_settings = root_children["tab:tab.settings"]
    assert list(_child_map(tab_settings).keys()) == ["02-settings"]
    settings_children = _child_map(_child_map(tab_settings)["02-settings"])
    assert list(settings_children.keys()) == ["03-about", "04-currency", "05-lang"]


# --------------------------------------------------------------------------- status annotation + longshot + fallback

def test_status_annotation_and_long_detection(tmp_path):
    bdir = tmp_path / "board"
    (bdir / ".meta" / "flows").mkdir(parents=True)
    (bdir / ".meta" / "flows" / "smoke.json").write_text(json.dumps({
        "name": "smoke",
        "steps": [
            {"op": "shot", "id": "01-same", "title": "不变"},
            {"op": "tap", "id": "tab.changed"},
            {"op": "shot", "id": "02-changed", "title": "有改动"},
            {"op": "tap", "id": "tab.removed"},
            {"op": "shot", "id": "03-removed", "title": "已移除"},
            {"op": "tap", "id": "tab.added"},
            {"op": "shot", "id": "04-added", "title": "新增长图"},
            {"op": "tap", "id": "tab.missing"},
            {"op": "shot", "id": "05-missing", "title": "未截到"},
        ],
    }), encoding="utf-8")

    # Round "before": 01-same, 02-changed, 03-removed + 99-orphan (unlinked)
    (bdir / "01-same.png").write_bytes(_make_png(100, 200, (10, 10, 10)))
    (bdir / "02-changed.png").write_bytes(_make_png(100, 200, (20, 20, 20)))
    (bdir / "03-removed.png").write_bytes(_make_png(100, 200, (30, 30, 30)))
    (bdir / "99-orphan.png").write_bytes(_make_png(100, 200, (55, 55, 55)))

    # Round "234": 01-same (identical), 02-changed (different), 04-added (tall PNG > 2.5x)
    r234 = bdir / "after" / "234"
    r234.mkdir(parents=True)
    (r234 / "01-same.png").write_bytes(_make_png(100, 200, (10, 10, 10)))
    (r234 / "02-changed.png").write_bytes(_make_png(100, 200, (99, 88, 77)))
    (r234 / "04-added.png").write_bytes(_make_png(100, 300, (40, 50, 60)))

    (bdir / "versions.json").write_text(json.dumps({
        "before": "0.1.0 (233)",
        "after": "0.1.0 (234)",
        "rounds": {"234": "0.1.0 (234)"},
    }), encoding="utf-8")

    payload = navmap.build_map_payload(bdir, appearance="dark", board_name="demo", url_prefix="/b/demo")
    assert payload["a"] == "before"
    assert payload["b"] == "234"
    assert [r["id"] for r in payload["rounds"]] == ["before", "234"]
    assert payload["rounds"][0]["label"] == "0.1.0 (233)"
    assert payload["rounds"][1]["label"] == "0.1.0 (234)"

    assert payload["stats"] == {
        "nodes": 6,
        "missing": 1,
        "changed": 1,
        "added": 1,
        "removed": 0,
        "same": 3,
    }

    nodes = _child_map(payload["root"])
    assert nodes["01-same"]["kind"] == "screen"
    assert nodes["01-same"]["status"] == "same"
    assert nodes["01-same"]["long"] is False
    assert nodes["01-same"]["imgA"] == "/b/demo/images/01-same.png"
    assert nodes["01-same"]["imgB"] == "/b/demo/after/234/01-same.png"

    tab_changed = nodes["tab:tab.changed"]
    assert tab_changed["kind"] == "tab"
    assert tab_changed["status"] == "group"
    assert tab_changed["summary"] == {"added": 0, "changed": 1, "removed": 0, "same": 0, "missing": 0}
    assert tab_changed["imgA"] == "/b/demo/images/02-changed.png"
    assert tab_changed["imgB"] == "/b/demo/after/234/02-changed.png"
    assert _child_map(tab_changed)["02-changed"]["status"] == "changed"

    # Absent from round 234 = skipped by copy_shots as unchanged: carried forward.
    n03 = _child_map(nodes["tab:tab.removed"])["03-removed"]
    assert n03["status"] == "same"
    assert n03["imgA"] == "/b/demo/images/03-removed.png"
    assert n03["imgB"] == "/b/demo/images/03-removed.png"

    # Comparing backwards (A newer than B) surfaces screens that B lacks.
    rev = _child_map(navmap.build_map_payload(bdir, a="234", b="before", appearance="dark",
                                              board_name="demo", url_prefix="/b/demo")["root"])
    assert _child_map(rev["tab:tab.added"])["04-added"]["status"] == "removed"

    n04 = _child_map(nodes["tab:tab.added"])["04-added"]
    assert n04["status"] == "added"
    assert n04["long"] is True
    assert n04["imgA"] is None
    assert n04["imgB"] == "/b/demo/after/234/04-added.png"
    assert nodes["tab:tab.added"]["imgB"] == "/b/demo/after/234/04-added.png"

    n05 = _child_map(nodes["tab:tab.missing"])["05-missing"]
    assert n05["status"] == "missing"
    assert n05["imgA"] is None
    assert n05["imgB"] is None

    unlinked = nodes["unlinked"]
    assert unlinked["kind"] == "unlinked"
    assert unlinked["title"] == "未归入流程"
    assert unlinked["status"] == "group"
    assert unlinked["summary"] == {"added": 0, "changed": 0, "removed": 0, "same": 1, "missing": 0}
    assert _child_map(unlinked)["99-orphan"]["kind"] == "screen"
    assert _child_map(unlinked)["99-orphan"]["status"] == "same"


def test_flat_fallback_when_no_flows_exist(tmp_path):
    bdir = tmp_path / "board"
    bdir.mkdir()
    (bdir / "10-ten.png").write_bytes(_make_png(100, 200))
    (bdir / "2-two.png").write_bytes(_make_png(100, 200))
    (bdir / "1-one.png").write_bytes(_make_png(100, 200))

    payload = navmap.build_map_payload(bdir, appearance="dark")
    ids = [c["id"] for c in payload["root"]["children"]]
    assert ids == ["1-one", "2-two", "10-ten"]
    assert all(c["status"] == "same" for c in payload["root"]["children"])


# --------------------------------------------------------------------------- placeholder CRUD + meta sync

def test_placeholder_crud_and_nesting(tmp_path):
    bdir = tmp_path / "board"
    bdir.mkdir()

    p1 = navmap.create_placeholder(bdir, parent="app", title="空状态弹窗", note="还没截")
    p2 = navmap.create_placeholder(bdir, parent=p1["id"], title="二次确认", note="挂在占位下")

    payload = navmap.build_map_payload(bdir)
    root_children = _child_map(payload["root"])
    assert p1["id"] in root_children
    n1 = root_children[p1["id"]]
    assert n1["status"] == "placeholder"
    assert n1["placeholder"]["note"] == "还没截"
    assert p2["id"] in _child_map(n1)

    updated = navmap.update_placeholder(bdir, p1["id"], title="空状态弹框 v2", note="已补充")
    assert updated["title"] == "空状态弹框 v2"
    assert updated["note"] == "已补充"

    with pytest.raises(ValueError):
        navmap.update_placeholder(bdir, p1["id"], parent=p2["id"])

    assert navmap.delete_placeholder(bdir, p1["id"]) is True
    assert navmap.delete_placeholder(bdir, p1["id"]) is False

    # Child placeholder p2 gets reparented to app rather than lost
    payload2 = navmap.build_map_payload(bdir)
    assert p2["id"] in _child_map(payload2["root"])


def test_sync_board_meta_copies_flow_and_extracts_app_info_and_icon(tmp_path):
    bdir = tmp_path / "board"
    bdir.mkdir()

    flow_file = tmp_path / "smoke.json"
    flow_data = {"name": "smoke", "steps": [{"op": "shot", "id": "01-home"}]}
    flow_file.write_text(json.dumps(flow_data), encoding="utf-8")
    fake_flow = SimpleNamespace(name="smoke", path=str(flow_file), raw=flow_data)

    app_dir = tmp_path / "Demo.app"
    app_dir.mkdir()
    plist_path = app_dir / "Info.plist"
    with open(plist_path, "wb") as f:
        plistlib.dump({
            "CFBundleDisplayName": "Demo Wallet",
            "CFBundleIdentifier": "com.example.wallet",
            "CFBundleShortVersionString": "1.2.0",
            "CFBundleVersion": "88",
            "CFBundleIcons": {
                "CFBundlePrimaryIcon": {
                    "CFBundleIconFiles": ["AppIcon60x60"],
                }
            },
        }, f)
    (app_dir / "AppIcon60x60@2x.png").write_bytes(_make_png(120, 120, (1, 2, 3)))
    (app_dir / "AppIcon60x60@3x.png").write_bytes(_make_png(180, 180, (4, 5, 6)))

    navmap.sync_board_meta(
        str(bdir),
        flow=fake_flow,
        bundle_id="com.example.wallet",
        app_path=str(app_dir),
        version={"label": "1.2.0 (88)", "source": str(plist_path)},
    )

    assert (bdir / ".meta" / "flows" / "smoke.json").is_file()
    app_meta = json.loads((bdir / ".meta" / "app.json").read_text(encoding="utf-8"))
    assert app_meta == {
        "name": "Demo Wallet",
        "bundle": "com.example.wallet",
        "version": "1.2.0 (88)",
    }
    icon_bytes = (bdir / ".meta" / "appicon.png").read_bytes()
    assert navmap.image_dimensions(bdir / ".meta" / "appicon.png") == (180, 180)
    assert icon_bytes == (app_dir / "AppIcon60x60@3x.png").read_bytes()

    # Best-effort: missing app never raises
    navmap.sync_board_meta(str(bdir), flow=None, bundle_id="com.missing", app_path=str(tmp_path / "nope.app"))


# --------------------------------------------------------------------------- HTTP endpoint smoke

def test_http_map_and_placeholder_endpoints(tmp_path):
    bdir = tmp_path / "board"
    (bdir / ".meta" / "flows").mkdir(parents=True)
    (bdir / ".meta" / "flows" / "smoke.json").write_text(json.dumps({
        "name": "smoke",
        "steps": [
            {"op": "shot", "id": "01-home", "title": "首页"},
            {"op": "tap", "id": "tab.settings"},
            {"op": "shot", "id": "02-settings", "title": "设置"},
        ],
    }), encoding="utf-8")
    (bdir / ".meta" / "app.json").write_text(json.dumps({
        "name": "SampleApp",
        "bundle": "com.example.sample",
        "version": "1.0 (10)",
    }), encoding="utf-8")
    (bdir / ".meta" / "appicon.png").write_bytes(_make_png(64, 64, (9, 9, 9)))

    (bdir / "01-home.png").write_bytes(_make_png(100, 200, (10, 20, 30)))
    (bdir / "after" / "light" / "11").mkdir(parents=True)
    (bdir / "light").mkdir(parents=True)
    (bdir / "light" / "01-home.png").write_bytes(_make_png(100, 200, (240, 240, 240)))
    (bdir / "after" / "light" / "11" / "01-home.png").write_bytes(_make_png(100, 200, (240, 240, 240)))
    (bdir / "after" / "light" / "11" / "02-settings.png").write_bytes(_make_png(100, 300, (220, 220, 220)))

    reg = reviewboard.BoardRegistry(tmp_path / "boards.json")
    reg.add(bdir, "demo")
    sim = SimpleNamespace(available=False, status=lambda: {"available": False})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), reviewboard.make_handler(reg, sim))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        base = f"http://127.0.0.1:{port}/b/demo"

        # 1. GET /b/demo/api/map (light appearance, default mode="ia")
        with urllib.request.urlopen(f"{base}/api/map?appearance=light", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["mode"] == "ia"
        assert data["app"]["name"] == "SampleApp"
        assert data["app"]["bundle"] == "com.example.sample"
        assert data["app"]["icon"] == "/b/demo/api/map/icon"
        assert data["a"] == "before"
        assert data["b"] == "11"

        # Explicit mode=flow
        with urllib.request.urlopen(f"{base}/api/map?appearance=light&mode=flow", timeout=3) as resp:
            flow_data = json.loads(resp.read().decode("utf-8"))
        assert flow_data["mode"] == "flow"

        # Verify icon & image URLs actually serve 200
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{data['app']['icon']}", timeout=3) as resp:
            assert resp.status == 200
            assert resp.read().startswith(b"\x89PNG")

        nodes = _child_map(data["root"])
        assert nodes["01-home"]["status"] == "same"
        assert nodes["01-home"]["kind"] == "screen"
        tab_settings = nodes["tab:tab.settings"]
        assert tab_settings["kind"] == "tab"
        assert tab_settings["status"] == "group"
        n02 = _child_map(tab_settings)["02-settings"]
        assert n02["status"] == "added"
        assert n02["long"] is True
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{n02['imgB']}", timeout=3) as resp:
            assert resp.status == 200

        # 2. POST /b/demo/api/map/placeholder
        post_req = urllib.request.Request(
            f"{base}/api/map/placeholder",
            data=json.dumps({"parent": "01-home", "title": "空状态", "note": "待补截图"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(post_req, timeout=3) as resp:
            created = json.loads(resp.read().decode("utf-8"))
        assert created["ok"] is True
        ph_id = created["placeholder"]["id"]

        # 3. PATCH /b/demo/api/map/placeholder/<id>
        patch_req = urllib.request.Request(
            f"{base}/api/map/placeholder/{ph_id}",
            data=json.dumps({"title": "空状态 v2", "note": "更新备注"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PATCH",
        )
        with urllib.request.urlopen(patch_req, timeout=3) as resp:
            patched = json.loads(resp.read().decode("utf-8"))
        assert patched["ok"] is True
        assert patched["placeholder"]["title"] == "空状态 v2"

        # Verify placeholder appears under 01-home in GET /api/map
        with urllib.request.urlopen(f"{base}/api/map?appearance=light", timeout=3) as resp:
            data2 = json.loads(resp.read().decode("utf-8"))
        home_children = _child_map(_child_map(data2["root"])["01-home"])
        assert ph_id in home_children
        assert home_children[ph_id]["status"] == "placeholder"
        assert home_children[ph_id]["placeholder"]["note"] == "更新备注"

        # 4. DELETE /b/demo/api/map/placeholder/<id>
        del_req = urllib.request.Request(f"{base}/api/map/placeholder/{ph_id}", method="DELETE")
        with urllib.request.urlopen(del_req, timeout=3) as resp:
            deleted = json.loads(resp.read().decode("utf-8"))
        assert deleted["ok"] is True

        with urllib.request.urlopen(f"{base}/api/map?appearance=light", timeout=3) as resp:
            data3 = json.loads(resp.read().decode("utf-8"))
        assert ph_id not in _child_map(_child_map(data3["root"])["01-home"])
    finally:
        srv.shutdown()


# --------------------------------------------------------------------------- global entries, two-pass stitching, IA mode

def test_global_entries_and_two_pass_stitching():
    # Flow 1 jumps ahead (2 taps before shot) while Flow 2 (later alphabetically) defines the intermediate shot.
    f_jump = {
        "name": "a-jump",
        "startTab": "tab.home",
        "steps": [
            {"op": "tap", "id": "global.quick.add"},
            {"op": "tap", "id": "quick.manual"},
            {"op": "tap", "id": "quick.save"},
            {"op": "shot", "id": "12-saved", "title": "快捷：保存成功"},
            {"op": "tap", "id": "floating.capture"},
            {"op": "shot", "id": "30-float", "title": "悬浮录入"},
        ],
    }
    f_def = {
        "name": "b-def",
        "startTab": "tab.home",
        "tabTitles": {"floating.capture": "悬浮入口"},
        "steps": [
            {"op": "tap", "id": "global.quick.add"},
            {"op": "wait", "seconds": 0.5},
            {"op": "shot", "id": "10-quick-listen", "title": "快捷：语音浮层"},
            {"op": "tap", "id": "quick.manual"},
            {"op": "shot", "id": "11-quick-manual", "title": "快捷：手动录入"},
            {"op": "tap", "label": "工具", "global": True},
            {"op": "shot", "id": "20-tool", "title": "工具面板"},
        ],
    }

    tree = navmap.build_tree([f_jump, f_def], known_images={"10-quick-listen", "11-quick-manual", "12-saved", "30-float"})
    root_children = _child_map(tree)
    assert "global:global.quick.add" in root_children
    assert "global:floating.capture" in root_children
    assert "global:工具" in root_children

    g_quick = root_children["global:global.quick.add"]
    assert g_quick["kind"] == "global"
    assert g_quick["title"] == "快捷"
    assert g_quick["via"] == {"op": "tap", "target": "global.quick.add"}
    # 12-saved was stitched under 11-quick-manual (via quick.manual -> quick.save) rather than directly under global!
    assert "10-quick-listen" in _child_map(g_quick)
    assert "12-saved" not in _child_map(g_quick)
    n11 = _child_map(_child_map(g_quick)["10-quick-listen"])["11-quick-manual"]
    n12 = _child_map(n11)["12-saved"]
    assert n12["via"] == {"op": "tap", "target": "quick.save"}

    g_float = root_children["global:floating.capture"]
    assert g_float["kind"] == "global"
    assert g_float["title"] == "悬浮入口"


def test_two_pass_stitching_prefers_known_images_and_global_fallback():
    f_missing = {
        "name": "f1",
        "startTab": "tab.home",
        "steps": [
            {"op": "tap", "id": "open.detail"},
            {"op": "shot", "id": "01-ghost", "title": "幽灵屏"},
        ],
    }
    f_real = {
        "name": "f2",
        "startTab": "tab.home",
        "steps": [
            {"op": "tap", "id": "open.detail"},
            {"op": "shot", "id": "02-real", "title": "真实屏"},
        ],
    }
    f_child = {
        "name": "f3",
        "startTab": "tab.home",
        "steps": [
            {"op": "tap", "id": "open.detail"},
            {"op": "tap", "id": "open.sub"},
            {"op": "shot", "id": "03-sub", "title": "子页面"},
        ],
    }
    # Cross-scope fallback via global_tap_to_shots (flow without startTab taps open.detail)
    f_cross = {
        "name": "f4",
        "steps": [
            {"op": "tap", "id": "open.detail"},
            {"op": "tap", "id": "open.cross"},
            {"op": "shot", "id": "04-cross", "title": "跨作用域子页"},
        ],
    }

    tree = navmap.build_tree([f_missing, f_real, f_child, f_cross], known_images={"02-real", "03-sub", "04-cross"})
    tab_home = _child_map(tree)["tab:tab.home"]
    # 03-sub must attach under 02-real (which is in known_images), not 01-ghost
    real_children = _child_map(_child_map(tab_home)["02-real"])
    assert "03-sub" in real_children
    assert "04-cross" in real_children
    assert "03-sub" not in _child_map(_child_map(tab_home)["01-ghost"])


def test_ia_mode_clustering_prefix_merge_and_other_bucket(tmp_path):
    bdir = tmp_path / "board"
    (bdir / ".meta" / "flows").mkdir(parents=True)
    steps = [
        {"op": "shot", "id": "01-home-a", "title": "首页：默认态"},
        {"op": "tap", "id": "tab.home"},
        {"op": "shot", "id": "02-home-b", "title": "首页：空态"},
        {"op": "tap", "id": "home.child"},
        {"op": "shot", "id": "02b-home-child", "title": "空态子弹窗"},
        {"op": "tap", "id": "tab.home"},
        {"op": "shot", "id": "03-a3-1", "title": "A3 筛选 · 日历"},
        {"op": "tap", "id": "tab.home"},
        {"op": "shot", "id": "04-a3-2", "title": "TF252 筛选 · 标签"},
        {"op": "tap", "id": "tab.home"},
        {"op": "shot", "id": "05-storage-1", "title": "收纳列表"},
        {"op": "tap", "id": "tab.home"},
        {"op": "shot", "id": "06-storage-2", "title": "收纳详情"},
        {"op": "tap", "id": "tab.home"},
        {"op": "shot", "id": "07-storage-3", "title": "收纳弹窗"},
        {"op": "tap", "id": "tab.records"},
        {"op": "shot", "id": "10-rec-main", "title": "记录：默认态"},
        {"op": "tap", "id": "tab.records"},
        {"op": "shot", "id": "11-rec-note", "title": "记录 · 记账"},
        {"op": "tap", "id": "tab.records"},
        {"op": "shot", "id": "12-rec-note-pop", "title": "记录 · 记账弹窗"},
        {"op": "tap", "id": "tab.records"},
        {"op": "shot", "id": "13-rec-a", "title": "日历"},
        {"op": "tap", "id": "tab.records"},
        {"op": "shot", "id": "14-rec-b", "title": "搜索"},
        {"op": "tap", "id": "tab.records"},
        {"op": "shot", "id": "15-rec-c", "title": "统计"},
        {"op": "tap", "id": "tab.records"},
        {"op": "shot", "id": "16-rec-d", "title": "模板"},
    ]
    # Add 6 singletons with distinct topics under tab.home -> >= 6 grouped under 其他
    singleton_titles = ["关于我们", "意见反馈", "隐私协议", "版本日志", "帮助中心", "联系客服"]
    for i, stitle in enumerate(singleton_titles, start=1):
        steps.append({"op": "tap", "id": "tab.home"})
        steps.append({"op": "shot", "id": f"s{i}", "title": f"{stitle}：详情"})

    (bdir / ".meta" / "flows" / "ia.json").write_text(json.dumps({
        "name": "ia",
        "startTab": "tab.home",
        "tabTitles": {"tab.home": "首页", "tab.records": "记录"},
        "steps": steps,
    }), encoding="utf-8")
    (bdir / "01-home-a.png").write_bytes(_make_png(100, 200, (1, 2, 3)))

    ia = navmap.build_map_payload(bdir, mode="ia")
    assert ia["mode"] == "ia"
    tab_home = _child_map(ia["root"])["tab:tab.home"]
    cats = _child_map(tab_home)
    assert "cat:tab:tab.home:首页" in cats
    assert "cat:tab:tab.home:筛选" in cats
    assert "cat:tab:tab.home:收纳" in cats
    assert "cat:tab:tab.home:其他" in cats

    main_cat = cats["cat:tab:tab.home:首页"]
    assert main_cat["kind"] == "category"
    assert main_cat["status"] == "group"
    assert main_cat["via"] is None
    assert main_cat["imgB"] == "/images/01-home-a.png"
    # Includes 01-home-a (same), 02-home-b (missing), and its preserved child 02b-home-child (missing)
    assert main_cat["summary"] == {"added": 0, "changed": 0, "removed": 0, "same": 1, "missing": 2}
    assert "02b-home-child" in _child_map(_child_map(main_cat)["02-home-b"])
    assert len(cats["cat:tab:tab.home:筛选"]["children"]) == 2
    assert len(cats["cat:tab:tab.home:收纳"]["children"]) == 3
    assert len(cats["cat:tab:tab.home:其他"]["children"]) == 6

    # tab.records has sub-module extraction (记录 · 记账 + 记录 · 记账弹窗 -> 记账) and < 6 singletons kept flat
    tab_rec = _child_map(ia["root"])["tab:tab.records"]
    rec_children = _child_map(tab_rec)
    assert "cat:tab:tab.records:记账" in rec_children
    assert len(rec_children["cat:tab:tab.records:记账"]["children"]) == 2
    assert "10-rec-main" in rec_children
    assert "cat:tab:tab.records:其他" not in rec_children

    flow = navmap.build_map_payload(bdir, mode="flow")
    assert flow["mode"] == "flow"
    flow_tab_home = _child_map(flow["root"])["tab:tab.home"]
    assert all(c["kind"] == "screen" for c in flow_tab_home["children"])
    assert len(flow_tab_home["children"]) == 13


def test_ia_mode_clusters_root_loose_screens_and_http_mode_param(tmp_path):
    bdir = tmp_path / "board"
    (bdir / ".meta" / "flows").mkdir(parents=True)
    steps = []
    auth_titles = ["登录页面", "登录验证", "登录密码", "登录成功"]
    for i, atitle in enumerate(auth_titles, start=1):
        steps.append({"op": "launch"})
        steps.append({"op": "shot", "id": f"0{i}-auth-{i}", "title": atitle})
    guide_titles = ["引导首页", "引导权限", "引导完成"]
    for i, gtitle in enumerate(guide_titles, start=1):
        steps.append({"op": "launch"})
        steps.append({"op": "shot", "id": f"1{i}-guide-{i}", "title": gtitle})
    (bdir / ".meta" / "flows" / "loose.json").write_text(json.dumps({
        "name": "loose",
        "steps": steps,
    }), encoding="utf-8")

    reg = reviewboard.BoardRegistry(tmp_path / "boards.json")
    reg.add(bdir, "demo")
    sim = SimpleNamespace(available=False, status=lambda: {"available": False})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), reviewboard.make_handler(reg, sim))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}/b/demo"
        with urllib.request.urlopen(f"{base}/api/map", timeout=3) as resp:
            ia_data = json.loads(resp.read().decode("utf-8"))
        assert ia_data["mode"] == "ia"
        root_kids = _child_map(ia_data["root"])
        assert "cat:app:登录" in root_kids
        assert "cat:app:引导" in root_kids
        assert len(root_kids["cat:app:登录"]["children"]) == 4
        assert len(root_kids["cat:app:引导"]["children"]) == 3

        with urllib.request.urlopen(f"{base}/api/map?mode=flow", timeout=3) as resp:
            flow_data = json.loads(resp.read().decode("utf-8"))
        assert flow_data["mode"] == "flow"
        assert len(flow_data["root"]["children"]) == 7
        assert all(c["kind"] == "screen" for c in flow_data["root"]["children"])
    finally:
        srv.shutdown()


# --------------------------------------------------------------------------- dismiss tap, step.parent, curated map-tree.json

def test_build_tree_dismiss_tap_pops_modal_and_does_not_pop_top_group():
    flow = {
        "name": "modal-chain",
        "startTab": "tab.home",
        "tabTitles": {"tab.home": "首页"},
        "steps": [
            {"op": "shot", "id": "A", "title": "首页-录入"},
            {"op": "tap", "id": "date"},
            {"op": "shot", "id": "B", "title": "日期选择"},
            {"op": "tap", "id": "date.done"},
            {"op": "tap", "id": "currency"},
            {"op": "shot", "id": "C", "title": "币种选择"},
            {"op": "tap", "label": "取消"},
            {"op": "tap", "id": "BackButton"},
            # At stack=[root, tab:tab.home, A]; "返回" pops A -> [root, tab:tab.home],
            # then "dismiss": True must NOT pop past top-group tab:tab.home.
            {"op": "tap", "label": "返回"},
            {"op": "tap", "id": "extra.btn", "dismiss": True},
            {"op": "shot", "id": "D", "title": "首页-另一屏"},
        ],
    }

    tree = navmap.build_tree([flow])
    root_children = _child_map(tree)
    assert list(root_children.keys()) == ["tab:tab.home"]

    tab_home = root_children["tab:tab.home"]
    home_children = _child_map(tab_home)
    assert list(home_children.keys()) == ["A", "D"]
    assert home_children["D"]["via"] is None

    a_children = _child_map(home_children["A"])
    assert list(a_children.keys()) == ["B", "C"]
    assert a_children["B"]["via"] == {"op": "tap", "target": "date"}
    assert a_children["C"]["via"] == {"op": "tap", "target": "currency"}
    assert _child_map(a_children["B"]) == {}


def test_build_tree_dismiss_tap_variants_without_start_tab():
    assert navmap._is_dismiss_tap({"op": "tap", "dismiss": True}) is True
    for sid in ("sheet.done", "modal.CANCEL", "popup.close", "tip.dismiss", "nav.back", "BackButton"):
        assert navmap._is_dismiss_tap({"op": "tap", "id": sid}) is True
    for lbl in ("取消", "完成", "关闭", "确定", "返回"):
        assert navmap._is_dismiss_tap({"op": "tap", "label": lbl}) is True
        assert navmap._is_dismiss_tap({"op": "tap", "text": lbl}) is True
    assert navmap._is_dismiss_tap({"op": "tap", "id": "open.detail", "label": "详情"}) is False

    flow = {
        "name": "dismiss-no-tab",
        "steps": [
            {"op": "shot", "id": "root-screen", "title": "根屏"},
            {"op": "tap", "id": "open.m1"},
            {"op": "shot", "id": "m1", "title": "弹层1"},
            {"op": "tap", "text": "关闭"},
            {"op": "tap", "id": "open.m2"},
            {"op": "shot", "id": "m2", "title": "弹层2"},
            {"op": "tap", "id": "m2.cancel"},
            {"op": "tap", "id": "m2.close"},  # pops root-screen -> [root], next tap at [root] must not crash
            {"op": "tap", "id": "m2.dismiss"},
            {"op": "shot", "id": "sibling-root", "title": "同级根屏"},
        ],
    }
    tree = navmap.build_tree([flow])
    root_children = _child_map(tree)
    assert list(root_children.keys()) == ["root-screen", "sibling-root"]
    assert list(_child_map(root_children["root-screen"]).keys()) == ["m1", "m2"]


def test_build_tree_bare_xy_dismiss_makes_peer_menus_siblings():
    flow = {
        "name": "menu-peers",
        "startTab": "tab.home",
        "steps": [
            {"op": "shot", "id": "form", "title": "表单"},
            {"op": "tap", "label": "币种"},
            {"op": "shot", "id": "m-currency", "title": "币种菜单"},
            {"op": "tap", "x": 30, "y": 140},  # tap outside to dismiss dropdown
            {"op": "tap", "id": "form.account.menu"},
            {"op": "shot", "id": "m-account", "title": "账户菜单"},
            {"op": "tap", "x": 30, "y": 140},
            {"op": "tap", "id": "form.location"},
            {"op": "shot", "id": "m-location", "title": "地点选择"},
            {"op": "tap", "label": "线上平台"},
            {"op": "shot", "id": "m-location-online", "title": "地点线上平台"},
        ],
    }
    tree = navmap.build_tree([flow])
    form_node = _child_map(_child_map(tree)["tab:tab.home"])["form"]
    form_children = _child_map(form_node)
    assert list(form_children.keys()) == ["m-currency", "m-account", "m-location"]
    assert list(_child_map(form_children["m-location"]).keys()) == ["m-location-online"]


def test_build_tree_explicit_step_parent_pins_node_and_updates_stack():
    flow = {
        "name": "pinned",
        "startTab": "tab.home",
        "steps": [
            {"op": "shot", "id": "A", "title": "页面A"},
            {"op": "tap", "id": "open.B"},
            {"op": "shot", "id": "B", "title": "页面B"},
            {"op": "tap", "id": "open.C"},
            {"op": "shot", "id": "C", "title": "页面C", "parent": "A"},
            {"op": "tap", "id": "open.D"},
            {"op": "longshot", "id": "D", "title": "长图D"},
            {"op": "shot", "id": "E", "title": "顶层E", "parent": "tab:tab.home"},
            {"op": "shot", "id": "F", "title": "回退F", "parent": "nonexistent"},
        ],
    }
    tree = navmap.build_tree([flow])
    tab_home = _child_map(tree)["tab:tab.home"]
    assert list(_child_map(tab_home).keys()) == ["A", "E"]
    assert list(_child_map(_child_map(tab_home)["E"]).keys()) == ["F"]

    a_children = _child_map(_child_map(tab_home)["A"])
    assert list(a_children.keys()) == ["B", "C"]
    assert a_children["C"]["via"] == {"op": "tap", "target": "open.C"}
    assert list(_child_map(a_children["C"]).keys()) == ["D"]
    assert _child_map(a_children["C"])["D"]["via"] == {"op": "tap", "target": "open.D"}


def test_map_tree_json_ia_mode_flow_fallback_and_unlinked(tmp_path):
    bdir = tmp_path / "board"
    (bdir / ".meta" / "flows").mkdir(parents=True)
    (bdir / ".meta" / "flows" / "nav.json").write_text(json.dumps({
        "name": "nav",
        "startTab": "tab.home",
        "steps": [
            {"op": "shot", "id": "01-首页-默认态", "title": "首页默认（流程标题）"},
            {"op": "tap", "id": "scroll.day"},
            {"op": "shot", "id": "02-首页-跨天滚动", "title": "首页：跨天滚动"},
            {"op": "tap", "id": "open.modal"},
            {"op": "shot", "id": "03-弹窗", "title": "弹窗"},
            {"op": "tap", "id": "modal.done"},
            {"op": "tap", "id": "open.other"},
            {"op": "shot", "id": "04-其他", "title": "其他"},
        ],
    }), encoding="utf-8")

    # Curated map-tree.json omits title/via on 02-首页-跨天滚动 & omits title on 05-无流程截图
    (bdir / ".meta" / "map-tree.json").write_text(json.dumps({
        "children": [
            {
                "id": "tab:tab.home",
                "title": "首页",
                "kind": "tab",
                "children": [
                    {
                        "id": "cat:home:core",
                        "title": "核心视图",
                        "kind": "category",
                        "children": [
                            {
                                "id": "01-首页-默认态",
                                "title": "首页：默认有数据态",
                                "children": [
                                    {"id": "02-首页-跨天滚动"},
                                ],
                            },
                            {"id": "05-无流程截图"},
                        ],
                    },
                ],
            },
        ],
    }, ensure_ascii=False), encoding="utf-8")

    # Round images: 01 same, 02 changed, 05 missing, 03+04 unlinked in map-tree, 99 extra unlinked
    (bdir / "01-首页-默认态.png").write_bytes(_make_png(100, 200, (10, 10, 10)))
    (bdir / "02-首页-跨天滚动.png").write_bytes(_make_png(100, 200, (20, 20, 20)))
    (bdir / "04-其他.png").write_bytes(_make_png(100, 200, (30, 30, 30)))
    after = bdir / "after" / "100"
    after.mkdir(parents=True)
    (after / "01-首页-默认态.png").write_bytes(_make_png(100, 200, (10, 10, 10)))
    (after / "02-首页-跨天滚动.png").write_bytes(_make_png(100, 200, (80, 90, 100)))
    (after / "99-新图.png").write_bytes(_make_png(100, 200, (50, 60, 70)))

    ph = navmap.create_placeholder(bdir, parent="cat:home:core", title="待补充空态")

    ia = navmap.build_map_payload(bdir, mode="ia")
    assert ia["mode"] == "ia"
    root_kids = _child_map(ia["root"])
    assert list(root_kids.keys()) == ["tab:tab.home", "unlinked"]

    tab_home = root_kids["tab:tab.home"]
    assert tab_home["status"] == "group"
    assert tab_home["summary"] == {"added": 0, "changed": 1, "removed": 0, "same": 1, "missing": 1}

    cat_core = _child_map(tab_home)["cat:home:core"]
    assert cat_core["kind"] == "category"
    assert cat_core["status"] == "group"
    assert cat_core["summary"] == {"added": 0, "changed": 1, "removed": 0, "same": 1, "missing": 1}
    assert ph["id"] in _child_map(cat_core)

    n01 = _child_map(cat_core)["01-首页-默认态"]
    assert n01["title"] == "首页：默认有数据态"
    assert n01["status"] == "same"
    n02 = _child_map(n01)["02-首页-跨天滚动"]
    assert n02["title"] == "首页：跨天滚动"
    assert n02["via"] == {"op": "tap", "target": "scroll.day"}
    assert n02["status"] == "changed"
    n05 = _child_map(cat_core)["05-无流程截图"]
    assert n05["title"] == "05-无流程截图"
    assert n05["via"] is None
    assert n05["status"] == "missing"

    unlinked = root_kids["unlinked"]
    assert unlinked["kind"] == "unlinked"
    assert unlinked["title"] == "未归入分类"
    assert unlinked["status"] == "group"
    assert unlinked["summary"] == {"added": 1, "changed": 0, "removed": 0, "same": 1, "missing": 0}
    assert set(_child_map(unlinked).keys()) == {"04-其他", "99-新图"}

    # mode="flow" still derives strictly from flows (with dismiss-tap fix: 03 and 04 siblings under 02)
    flow = navmap.build_map_payload(bdir, mode="flow")
    assert flow["mode"] == "flow"
    flow_tab = _child_map(flow["root"])["tab:tab.home"]
    flow_n02 = _child_map(_child_map(flow_tab)["01-首页-默认态"])["02-首页-跨天滚动"]
    assert list(_child_map(flow_n02).keys()) == ["03-弹窗", "04-其他"]
    assert _child_map(flow["root"])["unlinked"]["title"] == "未归入流程"


def test_map_tree_json_omits_unlinked_when_all_images_covered_and_sync_copies_map(tmp_path):
    proj = tmp_path / "proj"
    flows_dir = proj / "flows"
    sub_dir = flows_dir / "sub"
    sub_dir.mkdir(parents=True)

    # 1. map.json in parent.parent (flows/map.json) when flow is in flows/sub/smoke.json
    map_payload = {
        "children": [
            {"id": "01-home", "title": "首页"},
        ]
    }
    (flows_dir / "map.json").write_text(json.dumps(map_payload, ensure_ascii=False), encoding="utf-8")
    flow_file = sub_dir / "smoke.json"
    flow_data = {"name": "smoke", "steps": [{"op": "shot", "id": "01-home", "title": "首页"}]}
    flow_file.write_text(json.dumps(flow_data), encoding="utf-8")

    bdir = tmp_path / "board"
    bdir.mkdir()
    (bdir / "01-home.png").write_bytes(_make_png(100, 200, (1, 2, 3)))

    fake_flow = SimpleNamespace(name="smoke", path=str(flow_file), raw=flow_data)
    navmap.sync_board_meta(str(bdir), flow=fake_flow)
    assert (bdir / ".meta" / "map-tree.json").is_file()
    assert json.loads((bdir / ".meta" / "map-tree.json").read_text(encoding="utf-8")) == map_payload

    ia = navmap.build_map_payload(bdir, mode="ia")
    assert list(_child_map(ia["root"]).keys()) == ["01-home"]

    # 2. map.json directly next to flow.path overrides parent.parent
    local_map = {"children": [{"id": "01-home", "title": "本地覆盖首页"}]}
    (sub_dir / "map.json").write_text(json.dumps(local_map, ensure_ascii=False), encoding="utf-8")
    navmap.sync_board_meta(str(bdir), flow=fake_flow)
    ia2 = navmap.build_map_payload(bdir, mode="ia")
    assert _child_map(ia2["root"])["01-home"]["title"] == "本地覆盖首页"


# --------------------------------------------------------------------------- AX-tree-assisted hierarchy inference

def test_load_ax_hints_round_preference_corrupt_json_and_label_cap(tmp_path):
    bdir = tmp_path / "board"
    bdir.mkdir()
    # Missing .meta returns empty hints without raising
    empty = navmap.load_ax_hints(bdir)
    assert empty == {"aliases": {}, "peer_groups": {}}

    # Older round 10, newer round 12, plus corrupt fallback and light round 15
    r10 = bdir / ".meta" / "after" / "10"
    r12 = bdir / ".meta" / "after" / "12"
    r_light = bdir / ".meta" / "after" / "light" / "15"
    r10.mkdir(parents=True)
    r12.mkdir(parents=True)
    r_light.mkdir(parents=True)

    (r10 / "s1.ax.json").write_text(json.dumps([
        {"type": "Application", "frame": {"x": 0, "y": 0, "width": 440, "height": 956}, "children": [
            {"type": "Button", "AXUniqueId": "btn.old", "AXLabel": "OldLabel"},
        ]}
    ]), encoding="utf-8")
    (r12 / "s1.ax.json").write_text(json.dumps([
        {"type": "Application", "frame": {"x": 0, "y": 0, "width": 440, "height": 956}, "children": [
            {"type": "Button", "AXUniqueId": "btn.new", "AXLabel": "NewLabel"},
            {"type": "Button", "AXUniqueId": "btn.title", "AXTitle": "TitleOnly"},
            {"type": "Button", "AXUniqueId": "btn.noisy", "AXLabel": "X" * 41},
        ]}
    ]), encoding="utf-8")
    (r12 / "corrupt.ax.json").write_text("{not valid json", encoding="utf-8")
    (r_light / "s2.ax.json").write_text(json.dumps([
        {"type": "Application", "frame": {"x": 0, "y": 0, "width": 440, "height": 956}, "children": [
            {"type": "Switch", "AXUniqueId": "sw.mode", "AXLabel": "LightSwitch"},
        ]}
    ]), encoding="utf-8")

    hints_dark = navmap.load_ax_hints(bdir, appearance="dark")
    assert "btn.new" in hints_dark["aliases"]
    assert hints_dark["aliases"]["btn.new"] == {"NewLabel"}
    assert hints_dark["aliases"]["NewLabel"] == {"btn.new"}
    assert hints_dark["aliases"]["btn.title"] == {"TitleOnly"}
    assert "btn.old" not in hints_dark["aliases"]  # round 12 shadowed round 10
    assert "btn.noisy" not in hints_dark["aliases"]  # > 40 chars capped
    assert hints_dark["aliases"]["sw.mode"] == {"LightSwitch"}  # fallback from .meta/

    hints_light = navmap.load_ax_hints(bdir, appearance="light")
    assert hints_light["aliases"]["sw.mode"] == {"LightSwitch"}


def test_ax_tabgroup_radiobutton_peer_segments_without_manual_parent(tmp_path):
    bdir = tmp_path / "board"
    (bdir / ".meta" / "flows").mkdir(parents=True)
    ax_dir = bdir / ".meta" / "after" / "10"
    ax_dir.mkdir(parents=True)

    seg_ax = [
        {
            "type": "Application",
            "frame": {"x": 0, "y": 0, "width": 440, "height": 956},
            "children": [
                {
                    "type": "TabGroup",
                    "AXUniqueId": "entry.module.picker",
                    "children": [
                        {"type": "RadioButton", "AXUniqueId": "seg.expense", "AXLabel": "记账"},
                        {"type": "RadioButton", "AXUniqueId": "seg.food", "AXLabel": "饮食"},
                        {"type": "RadioButton", "AXUniqueId": "seg.todo", "AXLabel": "待办"},
                        {"type": "RadioButton", "AXUniqueId": "seg.storage", "AXLabel": "收纳"},
                    ],
                }
            ],
        }
    ]
    for sid in ("form", "s1", "s2", "s3"):
        (ax_dir / f"{sid}.ax.json").write_text(json.dumps(seg_ax, ensure_ascii=False), encoding="utf-8")

    flow = {
        "name": "manual",
        "startTab": "tab.home",
        "steps": [
            {"op": "shot", "id": "form", "title": "手动录入 · 记账"},
            {"op": "tap", "label": "饮食"},
            {"op": "shot", "id": "s1", "title": "手动录入 · 饮食"},
            {"op": "tap", "label": "待办"},
            {"op": "shot", "id": "s2", "title": "手动录入 · 待办"},
            {"op": "tap", "label": "收纳"},
            {"op": "shot", "id": "s3", "title": "手动录入 · 收纳"},
        ],
    }
    (bdir / ".meta" / "flows" / "manual.json").write_text(json.dumps(flow, ensure_ascii=False), encoding="utf-8")

    payload = navmap.build_map_payload(bdir, mode="flow")
    tab_home = _child_map(payload["root"])["tab:tab.home"]
    form_node = _child_map(tab_home)["form"]
    assert list(_child_map(form_node).keys()) == ["s1", "s2", "s3"]
    assert _child_map(form_node)["s1"]["via"] == {"op": "tap", "target": "饮食"}
    assert _child_map(form_node)["s2"]["via"] == {"op": "tap", "target": "待办"}
    assert _child_map(form_node)["s3"]["via"] == {"op": "tap", "target": "收纳"}


def test_ax_custom_pill_bar_peer_segments_and_full_width_row_drilldown(tmp_path):
    bdir = tmp_path / "board"
    (bdir / ".meta" / "flows").mkdir(parents=True)
    ax_dir = bdir / ".meta"
    ax_dir.mkdir(parents=True, exist_ok=True)

    def _screen_ax():
        return [
            {
                "type": "Application",
                "frame": {"x": 0, "y": 0, "width": 440, "height": 956},
                "children": [
                    {
                        "type": "Group",
                        "frame": {"x": 16, "y": 120, "width": 320, "height": 44},
                        "children": [
                            {"type": "Button", "AXUniqueId": "pill.all", "AXLabel": "All", "frame": {"x": 16, "y": 120, "width": 60, "height": 44}},
                            {"type": "Button", "AXUniqueId": "pill.t1", "AXLabel": "tab1", "frame": {"x": 82, "y": 122, "width": 70, "height": 44}},
                            {"type": "Button", "AXUniqueId": "pill.t2", "AXLabel": "tab2", "frame": {"x": 158, "y": 120, "width": 70, "height": 44}},
                            {"type": "Button", "AXUniqueId": "pill.t3", "AXLabel": "tab3", "frame": {"x": 234, "y": 124, "width": 70, "height": 44}},
                        ],
                    },
                    {
                        "type": "Group",
                        "frame": {"x": 16, "y": 200, "width": 408, "height": 300},
                        "children": [
                            {"type": "Button", "AXUniqueId": "row.1", "AXLabel": "Row 1", "frame": {"x": 16, "y": 200, "width": 400, "height": 52}},
                            {"type": "Button", "AXUniqueId": "row.2", "AXLabel": "Row 2", "frame": {"x": 16, "y": 260, "width": 400, "height": 52}},
                            {"type": "Button", "AXUniqueId": "row.3", "AXLabel": "Row 3", "frame": {"x": 16, "y": 320, "width": 400, "height": 52}},
                        ],
                    },
                ],
            }
        ]

    for sid in ("all", "s1", "s2", "s3", "s3_detail"):
        (ax_dir / f"{sid}.ax.json").write_text(json.dumps(_screen_ax()), encoding="utf-8")

    flow = {
        "name": "pills",
        "startTab": "tab.records",
        "steps": [
            {"op": "shot", "id": "all", "title": "All"},
            {"op": "tap", "label": "tab1"},
            {"op": "shot", "id": "s1", "title": "Tab 1"},
            {"op": "tap", "label": "tab2"},
            {"op": "shot", "id": "s2", "title": "Tab 2"},
            {"op": "tap", "label": "tab3"},
            {"op": "shot", "id": "s3", "title": "Tab 3"},
            {"op": "tap", "id": "row.1"},
            {"op": "shot", "id": "s3_detail", "title": "Row Detail"},
        ],
    }
    (bdir / ".meta" / "flows" / "pills.json").write_text(json.dumps(flow), encoding="utf-8")

    payload = navmap.build_map_payload(bdir, mode="flow")
    tab_rec = _child_map(payload["root"])["tab:tab.records"]
    all_node = _child_map(tab_rec)["all"]
    all_kids = _child_map(all_node)
    assert list(all_kids.keys()) == ["s1", "s2", "s3"]
    assert list(_child_map(all_kids["s3"]).keys()) == ["s3_detail"]


def test_ax_id_label_alias_bridge_and_dismiss_pending(tmp_path):
    bdir = tmp_path / "board"
    (bdir / ".meta" / "flows").mkdir(parents=True)
    ax_dir = bdir / ".meta" / "after" / "5"
    ax_dir.mkdir(parents=True)

    (ax_dir / "settings.ax.json").write_text(json.dumps([
        {
            "type": "Application",
            "frame": {"x": 0, "y": 0, "width": 440, "height": 956},
            "children": [
                {"type": "Button", "AXUniqueId": "row.currency", "AXLabel": "Currency"},
            ],
        }
    ]), encoding="utf-8")

    flow1 = {
        "name": "f1",
        "startTab": "tab.settings",
        "steps": [
            {"op": "shot", "id": "settings", "title": "Settings"},
            {"op": "tap", "label": "Currency"},
            {"op": "shot", "id": "currency", "title": "Currency"},
        ],
    }
    flow2 = {
        "name": "f2",
        "startTab": "tab.settings",
        "steps": [
            {"op": "tap", "id": "row.currency"},
            {"op": "tap", "id": "add.currency"},
            {"op": "tap", "id": "add.currency.USD"},
            {"op": "tap", "id": "add.currency.cancel", "optional": True},
            {"op": "tap", "id": "edit.rate"},
            {"op": "shot", "id": "rate", "title": "Edit Rate"},
        ],
    }
    (bdir / ".meta" / "flows" / "f1.json").write_text(json.dumps(flow1), encoding="utf-8")
    (bdir / ".meta" / "flows" / "f2.json").write_text(json.dumps(flow2), encoding="utf-8")

    payload = navmap.build_map_payload(bdir, mode="flow")
    tab_settings = _child_map(payload["root"])["tab:tab.settings"]
    currency_node = _child_map(_child_map(tab_settings)["settings"])["currency"]
    assert list(_child_map(currency_node).keys()) == ["rate"]
    assert _child_map(currency_node)["rate"]["via"] == {"op": "tap", "target": "edit.rate"}
