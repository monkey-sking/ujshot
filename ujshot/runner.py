"""The executor: walks a flow, drives the device, records everything.

Two rules that come from real failures on this project (2026-11-20 walkthrough)
and are worth keeping in any port:

1. **Never trust the AX tree alone.** ``axe describe-ui`` intermittently returns
   only the app root node. Every lookup therefore falls back to OCR coordinates.
2. **A shot is a claim, not a screenshot.** ``expect`` / ``expectAbsent`` and a
   pixel diff decide ``verdict``; a file that exists but shows the previous
   screen must not count as evidence.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from typing import List, Optional, Tuple

from . import device as dev
from . import ocr
from . import stitch
from .flow import Flow
from .types import Device, RunResult, Step

DEFAULT_DANGER = (
    # 通用「会改数据」的按钮文案。命中即跳过，除非步骤显式写 dangerous: false。
    # 换语言/换项目可用 ujshot.toml 的 [safety] danger_words 覆盖。
    "删除", "移除", "清空", "清除", "重置", "恢复默认",
    "退出登录", "注销", "解绑", "取消订阅",
    "确认支付", "立即购买", "提交订单",
)


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    sys.stderr.write(f"  ! {msg}\n")


def pixel_diff(a: str, b: str):
    """Percent of differing pixels (>8 grey levels). None when Pillow is absent."""
    try:
        from PIL import Image, ImageChops
    except ImportError:
        return None
    try:
        ia, ib = Image.open(a).convert("RGB"), Image.open(b).convert("RGB")
    except Exception:
        return None
    if ia.size != ib.size:
        return 100.0
    hist = ImageChops.difference(ia, ib).convert("L").histogram()
    return round(sum(hist[8:]) / (ia.size[0] * ia.size[1]) * 100, 2)


def is_blank(png: str, max_colors: int = 40) -> bool:
    """Near-solid image = desktop / black / white splash, not a real screen.

    Home screen and a normal app screen both have hundreds of colours; a blank
    or single-colour frame has a handful. Used only when OCR found no text at
    all, so the cost of a wrong guess is low.
    """
    try:
        from PIL import Image
    except ImportError:
        return False
    try:
        im = Image.open(png).convert("RGB")
    except Exception:
        return False
    colors = im.getcolors(maxcolors=100000)
    if colors is None:          # more colours than the cap → definitely not blank
        return False
    return len(colors) < max_colors


def match_text_rule(rule: str, text: str) -> bool:
    """Match plain substring or `re:<pattern>` regex against screen text."""
    if rule.startswith("re:"):
        return bool(re.search(rule[3:], text))
    return rule in text


def _foreground_app_label(nodes: list) -> Optional[str]:
    """Return the root Application node's label/title if metadata is present, else None."""
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        if node.get("type") == "Application" or node.get("role") == "AXApplication":
            if "AXLabel" not in node and "AXTitle" not in node:
                return None
            return str(node.get("AXLabel") or node.get("AXTitle") or "")
    return None


def evaluate_verdict(
    text: str,
    expect=(),
    expect_absent=(),
    diff_pct: Optional[float] = None,
    ocr_available: bool = True,
    blank: bool = False,
) -> Tuple[str, List[str], List[str]]:
    """Evaluate a screen capture verdict (`ok` or failure reason, missing, leaked)."""
    if not text.strip() and blank:
        return "blank-or-not-app", [], []
    if expect or expect_absent:
        if not ocr_available:
            return "ocr-unavailable", [], []
        missing = [e for e in expect if not match_text_rule(e, text)]
        leaked = [e for e in expect_absent if match_text_rule(e, text)]
        if missing:
            return "expect-missing", missing, leaked
        if leaked:
            return "unexpected-text", missing, leaked
    if diff_pct is not None and diff_pct < 0.5:
        return "no-visible-change", [], []
    return "ok", [], []


# --------------------------------------------------------------------------- 语义快照


def _flatten_semantic_nodes(raw_nodes) -> List[dict]:
    """Flatten a list of semantic snapshot nodes (supporting optional nested `children`)."""
    out: List[dict] = []

    def _walk(items) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            out.append(item)
            children = item.get("children")
            if isinstance(children, list):
                _walk(children)

    _walk(raw_nodes)
    return out


def read_semantic_snapshot(path: str) -> Optional[List[dict]]:
    """Read a semantic snapshot JSON file; return None on missing/partial/invalid JSON."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(data, list):
        return _flatten_semantic_nodes(data)
    if isinstance(data, dict) and isinstance(data.get("nodes"), list):
        return _flatten_semantic_nodes(data["nodes"])
    return None


def _node_is_visible(node: dict) -> bool:
    vis = node.get("isVisible") if "isVisible" in node else node.get("is_visible")
    return vis is not False


def _node_is_enabled(node: dict) -> Optional[bool]:
    if "isEnabled" in node:
        val = node["isEnabled"]
    elif "is_enabled" in node:
        val = node["is_enabled"]
    else:
        return True
    return val if isinstance(val, bool) else None


def match_semantic_node(node: dict, predicate: dict) -> bool:
    """Return True iff `node` satisfies every specified field in `predicate`."""
    if not isinstance(node, dict):
        return False

    if not predicate.get("include_hidden", False) and not _node_is_visible(node):
        return False

    if predicate.get("ref") is not None and node.get("ref") != predicate["ref"]:
        return False

    if predicate.get("component") is not None and node.get("component") != predicate["component"]:
        return False

    if predicate.get("label") is not None and node.get("label") != predicate["label"]:
        return False

    if predicate.get("label_contains") is not None:
        node_label = node.get("label")
        if not isinstance(node_label, str) or predicate["label_contains"] not in node_label:
            return False

    if predicate.get("value") is not None:
        pred_val = predicate["value"]
        node_val = node.get("value")
        if node_val is None:
            return False
        if isinstance(pred_val, bool) or isinstance(node_val, bool):
            if type(node_val) is not type(pred_val) or node_val != pred_val:
                return False
        elif node_val != pred_val and str(node_val) != str(pred_val):
            return False

    if predicate.get("action") is not None:
        actions = node.get("actions")
        if not isinstance(actions, list) or predicate["action"] not in actions:
            return False

    if predicate.get("is_enabled") is not None:
        if _node_is_enabled(node) is not bool(predicate["is_enabled"]):
            return False

    return True


def format_semantic_predicate(predicate: dict) -> str:
    keys = ("ref", "component", "label", "label_contains", "value", "action", "is_enabled", "absent", "include_hidden")
    parts = [f"{k}={predicate[k]!r}" for k in keys if predicate.get(k) is not None]
    return ", ".join(parts) or "(empty)"


def summarize_semantic_refs(
    nodes: Optional[List[dict]],
    include_hidden: bool = False,
    limit: int = 20,
) -> str:
    if nodes is None:
        return "(snapshot unreadable)"
    refs: List[str] = []
    seen = set()
    for n in nodes:
        if not include_hidden and not _node_is_visible(n):
            continue
        key = str(n.get("ref") or n.get("component") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        refs.append(key)
    if not refs:
        return "(none)"
    shown = refs[:limit]
    extra = f" (+{len(refs) - limit} more)" if len(refs) > limit else ""
    return ", ".join(shown) + extra


class Runner:
    def __init__(self, axe: str, udid: str, flow: Flow, outdir: str,
                 bundle: str = "", wait_scale: float = 1.0,
                 danger_words=None, semantic_snapshot_path: str = ""):
        self.axe = axe
        self.udid = udid
        self.flow = flow
        self.out = outdir
        self.bundle = bundle
        self.scale = max(0.2, float(wait_scale))
        self.danger = tuple(danger_words or DEFAULT_DANGER)
        self.semantic_snapshot_path = (semantic_snapshot_path or "").strip()
        self._app_data_container: Optional[str] = None

        self.screens = os.path.join(outdir, "screens")
        self.trees = os.path.join(outdir, "trees")
        self.ocrs = os.path.join(outdir, "ocr")
        for d in (self.screens, self.trees, self.ocrs):
            os.makedirs(d, exist_ok=True)

        self.result = RunResult(flow=flow.name, outdir=outdir,
                                device=Device(name="", udid=udid))
        self.prev_png = None
        self.size = dev.display_size(axe, udid)
        self._expected_app_label: Optional[str] = None
        self._segment_tap_failed: Optional[str] = None

    # ------------------------------------------------------------------ 动作
    def wait(self, seconds: float) -> None:
        time.sleep(seconds * self.scale)

    def _resolve_semantic_snapshot_path(self) -> Optional[str]:
        if not self.semantic_snapshot_path:
            return None
        if os.path.isabs(self.semantic_snapshot_path):
            return self.semantic_snapshot_path
        if not self.bundle:
            return None
        if self._app_data_container and not os.path.isdir(self._app_data_container):
            self._app_data_container = None
        if not self._app_data_container:
            try:
                container = dev.app_data_container(self.udid, self.bundle)
            except Exception:
                return None
            if container:
                self._app_data_container = container
        if not self._app_data_container:
            return None
        return os.path.join(self._app_data_container, self.semantic_snapshot_path.lstrip("/"))

    def wait_semantic(
        self,
        predicate: dict,
        timeout: Optional[float] = None,
        poll_interval: Optional[float] = None,
        fallback_wait: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """Poll the app's semantic snapshot until `predicate` matches (or times out).

        When `semantic_snapshot_path` is not configured, falls back cleanly to
        `fallback_wait` (or no-op) so non-semantic apps never break.
        """
        eff_fallback = fallback_wait if fallback_wait is not None else predicate.get("fallback_wait")
        if not self.semantic_snapshot_path:
            if eff_fallback is not None and float(eff_fallback) > 0:
                self.wait(float(eff_fallback))
                return True, f"fallback-wait:{float(eff_fallback):.2f}s"
            return True, "fallback-noop"

        raw_timeout = timeout if timeout is not None else predicate.get("timeout", 6.0)
        eff_timeout = max(0.0, float(raw_timeout)) * self.scale
        raw_poll = poll_interval if poll_interval is not None else predicate.get("poll_interval", 0.1)
        eff_poll = max(0.01, float(raw_poll))
        absent = bool(predicate.get("absent", False))
        include_hidden = bool(predicate.get("include_hidden", False))

        start = time.monotonic()
        deadline = start + eff_timeout
        last_nodes: Optional[List[dict]] = None
        last_path: Optional[str] = None

        while True:
            path = self._resolve_semantic_snapshot_path()
            if path:
                last_path = path
                nodes = read_semantic_snapshot(path)
                if nodes is not None:
                    last_nodes = nodes
                    matched = [n for n in nodes if match_semantic_node(n, predicate)]
                    if absent:
                        if not matched:
                            return True, f"semantic:absent({time.monotonic() - start:.2f}s)"
                    elif matched:
                        hit = matched[0].get("ref") or matched[0].get("component") or "node"
                        return True, f"semantic:{hit}({time.monotonic() - start:.2f}s)"
            now = time.monotonic()
            if now >= deadline:
                break
            time.sleep(min(eff_poll, max(0.0, deadline - now)))

        pred_desc = format_semantic_predicate(predicate)
        if last_nodes is None:
            loc = last_path or self.semantic_snapshot_path
            diag = f"semantic-timeout ({eff_timeout:.2f}s) for [{pred_desc}]; snapshot unreadable at {loc}"
        else:
            avail = summarize_semantic_refs(last_nodes, include_hidden=include_hidden)
            diag = f"semantic-timeout ({eff_timeout:.2f}s) for [{pred_desc}]; available refs: {avail}"
        warn(diag)
        return False, diag

    def _apply_wait_for(
        self,
        wait_for: dict,
        label: str,
        optional: bool = False,
    ) -> Tuple[bool, str, Optional[str]]:
        ok, detail = self.wait_semantic(wait_for)
        is_opt = bool(wait_for.get("optional")) or optional
        if ok:
            return True, detail, None
        if is_opt:
            log(f"  · wait_for 超时（可选） {label} ({detail})")
            return True, detail, "optional-timeout"
        log(f"  ✗ wait_for 超时 {label} ({detail})")
        return False, detail, "semantic-timeout"

    def probe_png(self) -> str:
        """Probe shots go to the temp dir so they never pollute the evidence."""
        return os.path.join(os.environ.get("TMPDIR", "/tmp"), f"ujshot-probe-{self.udid[:8]}.png")

    def grab(self, path: str) -> bool:
        return dev.screenshot(self.udid, path)

    def screen_info(self):
        p = self.probe_png()
        return ocr.recognize(p) if self.grab(p) else None

    def screen_text(self) -> str:
        return ocr.text_of(self.screen_info())

    def tap_point(self, x, y, wait=1.4) -> None:
        if wait < 0.5:
            dev.tap_point(self.axe, self.udid, x, y, post_delay=max(0.0, float(wait)))
        else:
            dev.tap_point(self.axe, self.udid, x, y)
        self.wait(wait)

    def tap_ocr(self, needle: str, wait=1.6, ymin=0.0, ymax=1.0) -> bool:
        w, h = self.size
        for text, cx, cy in ocr.lines_of(self.screen_info()):
            if not (ymin <= cy <= ymax):
                continue
            if needle == text.strip() or needle in text:
                self.tap_point(cx * w, cy * h, wait)
                return True
        return False

    _SYS_ALERT_DENY = frozenset({"不允许", "Don't Allow", "Don’t Allow"})
    _SYS_ALERT_ALLOW = frozenset({
        "允许", "Allow", "使用App时允许", "使用 App 时允许",
        "Allow While Using App", "好", "OK",
    })

    def _dismiss_system_alert(self, nodes) -> bool:
        """Auto-accept iOS SpringBoard system permission alerts (e.g. Speech Recognition)."""
        fg = _foreground_app_label(nodes)
        if fg is None or fg.strip().lower() not in ("", "springboard"):
            return False
        deny_hit = None
        allow_hit = None
        for n in nodes or ():
            if not isinstance(n, dict):
                continue
            if n.get("type") not in ("Button", "AXButton"):
                continue
            lbl = str(n.get("AXLabel") or n.get("AXTitle") or "").strip()
            if lbl in self._SYS_ALERT_DENY:
                deny_hit = n
            elif lbl in self._SYS_ALERT_ALLOW and allow_hit is None:
                allow_hit = n
        if deny_hit is None or allow_hit is None:
            return False
        fr = dev.frame_of(allow_hit)
        if not fr:
            return False
        lbl = str(allow_hit.get("AXLabel") or allow_hit.get("AXTitle") or "").strip()
        log(f"  · 自动允许系统权限弹窗（{lbl}）")
        dev.tap_point(self.axe, self.udid, fr[0] + fr[2] / 2, fr[1] + fr[3] / 2)
        self.wait(1.0)
        return True

    def nodes(self):
        _, nodes = dev.ax_tree(self.axe, self.udid)
        for _ in range(2):
            if not self._dismiss_system_alert(nodes):
                break
            _, nodes = dev.ax_tree(self.axe, self.udid)
        return nodes

    def tap(self, spec: dict, wait=2.0):
        """id → id prefix → label → label contains → OCR → (x,y). Returns (ok, how)."""
        if "x" in spec and "y" in spec:
            self.tap_point(spec["x"], spec["y"], wait)
            return True, "xy"

        ident, label = spec.get("id"), spec.get("label")
        if ident:
            nodes = self.nodes()
            if not dev.find(nodes, ident=ident) and not dev.find(nodes, prefix=ident):
                self.wait(1.0)
                nodes = self.nodes()
            if dev.find(nodes, ident=ident):
                ok = (
                    dev.tap_id(self.axe, self.udid, ident, post_delay=max(0.0, float(wait)))
                    if wait < 0.5
                    else dev.tap_id(self.axe, self.udid, ident)
                )
                self.wait(wait)
                if ok:
                    return True, f"id:{ident}"
            if dev.find(nodes, prefix=ident):
                hit = dev.find(nodes, prefix=ident)
                key = hit.get("AXUniqueId")
                if wait < 0.5:
                    dev.tap_id(self.axe, self.udid, key, post_delay=max(0.0, float(wait)))
                else:
                    dev.tap_id(self.axe, self.udid, key)
                self.wait(wait)
                return True, f"id~{ident}"
        if label:
            node = dev.find(self.nodes(), label=label) or dev.find(self.nodes(), contains=label)
            if node:
                fr = dev.frame_of(node)
                if fr:
                    self.tap_point(fr[0] + fr[2] / 2, fr[1] + fr[3] / 2, wait)
                    return True, f"label:{label}"
            if self.tap_ocr(label, wait):
                return True, f"ocr:{label}"
        return False, "not-found"

    def swipe(self, y1: float, y2: float, wait=1.4) -> None:
        w, h = self.size
        dev.swipe(self.axe, self.udid, w // 2, y1 * h, w // 2, y2 * h)
        self.wait(wait)

    def back(self, wait: Optional[float] = None) -> bool:
        if dev.find(self.nodes(), ident="BackButton"):
            if wait is not None and wait < 0.5:
                dev.tap_id(self.axe, self.udid, "BackButton", post_delay=max(0.0, float(wait)))
            else:
                dev.tap_id(self.axe, self.udid, "BackButton")
            self.wait(1.6 if wait is None else wait)
            return True
        w, h = self.size
        dev.swipe(self.axe, self.udid, 6, h // 2, w * 0.75, h // 2)
        self.wait(1.4 if wait is None else wait)
        return True

    def restart(self) -> bool:
        self._segment_tap_failed = None
        if not self.bundle:
            warn("没有 bundle id，跳过重启（流程从当前界面继续）")
            return False
        dev.terminate(self.udid, self.bundle)
        self.wait(0.8)
        if not dev.launch(self.udid, self.bundle, self.flow.launch_args):
            # 起不来就停：继续截图只会拍到桌面，那种"证据"比没有更糟
            raise dev.ToolError(
                f"App 起不来：{self.bundle}。先确认已安装"
                f"（xcrun simctl install <UDID> <X.app>），或用 --app 指定构建产物。"
            )
        for _ in range(20):
            self.wait(1.2)
            text = self.screen_text()
            if text and len(self.nodes()) > 5:
                return True
            # 首次启动可能弹系统授权，点掉
            self.tap_ocr("使用App时允许", 1.2) or self.tap_ocr("允许", 1.2)
        return False

    def _check_foreground_app(self, nodes: list) -> Tuple[bool, str]:
        """Verify the foreground Application node is neither SpringBoard nor another app."""
        fg = _foreground_app_label(nodes)
        if fg is None:
            return False, ""
        fg_clean = fg.strip()
        if fg_clean == "" or fg_clean.lower() == "springboard":
            return True, fg_clean or "SpringBoard"
        if self._expected_app_label is not None and fg_clean != self._expected_app_label:
            return True, fg_clean
        if self._expected_app_label is None:
            self._expected_app_label = fg_clean
        return False, fg_clean

    def _apply_guardrails(self, step: Step, verdict: str, nodes: list) -> str:
        """Apply wrong-app and upstream-tap-failed safety guardrails to a shot verdict."""
        wrong_app, fg_label = self._check_foreground_app(nodes)
        if wrong_app:
            detail = f"前台应用异常: {fg_label}"
            step.note = f"{step.note}；{detail}" if step.note else detail
            return "wrong-app"
        if self._segment_tap_failed:
            detail = f"前置点击失败: {self._segment_tap_failed}"
            step.note = f"{step.note}；{detail}" if step.note else detail
            return "upstream-tap-failed"
        return verdict

    # ------------------------------------------------------------------ 截图
    def shot(self, spec: dict) -> Step:
        sid = spec["id"]
        title = spec.get("title") or sid
        png = os.path.join(self.screens, f"{sid}.png")
        step = Step(id=sid, title=title, note=spec.get("note", ""),
                    parent=spec.get("parent"),
                    expect=list(spec.get("expect") or []),
                    expect_absent=list(spec.get("expectAbsent") or []))

        if not self.grab(png):
            step.ok, step.error = False, "screenshot failed"
            self.result.failures += 1
            self.result.steps.append(step)
            log(f"  ✗ 截图失败 {sid}")
            return step

        if self.prev_png and os.path.exists(self.prev_png):
            step.diff_pct = pixel_diff(self.prev_png, png)
        self.prev_png = png

        raw, nodes = dev.ax_tree(self.axe, self.udid)
        if self._dismiss_system_alert(nodes):
            self.grab(png)
            raw, nodes = dev.ax_tree(self.axe, self.udid)
        step.nodes = len(nodes)
        if raw is not None:
            with open(os.path.join(self.trees, f"{sid}.json"), "w", encoding="utf-8") as f:
                json.dump(raw, f, ensure_ascii=False)

        info = ocr.recognize(png)
        if info:
            with open(os.path.join(self.ocrs, f"{sid}.json"), "w", encoding="utf-8") as f:
                json.dump(info, f, ensure_ascii=False)
        text = ocr.text_of(info)
        step.text = text[:400]

        verdict, _, _ = evaluate_verdict(
            text=text,
            expect=step.expect,
            expect_absent=step.expect_absent,
            diff_pct=step.diff_pct,
            ocr_available=bool(info),
            blank=is_blank(png),
        )
        verdict = self._apply_guardrails(step, verdict, nodes)

        step.verdict = verdict
        step.ok = verdict == "ok"
        if not step.ok:
            self.result.failures += 1

        self.result.steps.append(step)
        flag = "" if step.ok else (
            f"  ⚠ {verdict}（{step.note}）"
            if verdict in ("wrong-app", "upstream-tap-failed") and step.note
            else f"  ⚠ {verdict}"
        )
        log(f"  ✔ {sid}  nodes={step.nodes} diff={step.diff_pct}%{flag}")
        return step

    def _collect_longshot_ocr(self, frame_paths: List[str], stitched, out_png: str):
        """Run OCR across all captured frames and merge text + stitched coordinates."""
        frame_infos = [ocr.recognize(fp) for fp in frame_paths]
        ocr_available = any(bool(info) for info in frame_infos)

        seen_text = set()
        union_lines: List[str] = []
        for info in frame_infos:
            if not info:
                continue
            for ln in info.get("lines") or []:
                t = str(ln.get("t") or "")
                key = t.strip()
                if key and key not in seen_text:
                    seen_text.add(key)
                    union_lines.append(t)
        full_text = " ".join(union_lines)

        merged_info = None
        if ocr_available:
            stitched_w, stitched_h = stitched.image.size
            orig_h = float(stitched.frame_height or stitched_h)
            combined_lines = []
            last_slice_idx = len(stitched.slices) - 1
            for s_idx, sl in enumerate(stitched.slices):
                info = frame_infos[sl.frame_index] if sl.frame_index < len(frame_infos) else None
                if not info:
                    continue
                fh = float(info.get("h") or orig_h)
                if fh <= 0 or stitched_h <= 0:
                    continue
                for ln in info.get("lines") or []:
                    cy_px = float(ln.get("cy", 0.5)) * fh
                    in_slice = (
                        sl.src_y_start <= cy_px <= sl.src_y_end
                        if s_idx == last_slice_idx
                        else sl.src_y_start <= cy_px < sl.src_y_end
                    )
                    if not in_slice:
                        continue
                    y_px = float(ln.get("y", 0.0)) * fh
                    lh_px = float(ln.get("h", 0.0)) * fh
                    mapped = dict(ln)
                    mapped["y"] = round(max(0.0, min(1.0, (sl.dst_y_start + (y_px - sl.src_y_start)) / stitched_h)), 4)
                    mapped["h"] = round(max(0.0, min(1.0, lh_px / stitched_h)), 4)
                    mapped["cy"] = round(max(0.0, min(1.0, (sl.dst_y_start + (cy_px - sl.src_y_start)) / stitched_h)), 4)
                    combined_lines.append(mapped)
            merged_info = {
                "file": out_png,
                "w": stitched_w,
                "h": stitched_h,
                "lines": combined_lines,
            }
        return full_text, merged_info, ocr_available

    def longshot(self, spec: dict) -> Step:
        """Capture a scrollable screen by swiping down, stitching, and scrolling back to top."""
        if not stitch.pillow_available():
            warn(f"Pillow 未安装，longshot {spec['id']} 降级为普通单屏 shot")
            return self.shot(spec)

        sid = spec["id"]
        title = spec.get("title") or sid
        max_scrolls = max(0, int(spec.get("maxScrolls", 8)))
        scroll_ratio = float(spec.get("scrollRatio", 0.6))
        wait_s = float(spec.get("wait", 0.8))
        swipe_duration = float(spec.get("duration", 1.8))
        png = os.path.join(self.screens, f"{sid}.png")

        step = Step(
            id=sid,
            title=title,
            note=spec.get("note", ""),
            parent=spec.get("parent"),
            expect=list(spec.get("expect") or []),
            expect_absent=list(spec.get("expectAbsent") or []),
        )

        with tempfile.TemporaryDirectory(prefix="ujshot-long-") as tmpdir:
            frame0 = os.path.join(tmpdir, "frame-0.png")
            if not self.grab(frame0):
                step.ok, step.error = False, "screenshot failed"
                self.result.failures += 1
                self.result.steps.append(step)
                log(f"  ✗ 截图失败 {sid}")
                return step

            raw, nodes = dev.ax_tree(self.axe, self.udid)
            step.nodes = len(nodes)
            if raw is not None:
                with open(os.path.join(self.trees, f"{sid}.json"), "w", encoding="utf-8") as f:
                    json.dump(raw, f, ensure_ascii=False)

            w, h = self.size
            cx = w // 2
            y_start = int(0.82 * h)
            y_end = int(max(0.15, 0.82 - scroll_ratio) * h)

            frame_paths = [frame0]
            scrolls_done = 0
            try:
                for i in range(1, max_scrolls + 1):
                    if not dev.swipe(
                        self.axe, self.udid, cx, y_start, cx, y_end,
                        duration=swipe_duration, delta=10,
                    ):
                        break
                    scrolls_done += 1
                    self.wait(wait_s)
                    next_path = os.path.join(tmpdir, f"frame-{i}.png")
                    if not self.grab(next_path):
                        break
                    diff = pixel_diff(frame_paths[-1], next_path)
                    if diff is not None and diff < 0.5:
                        break
                    frame_paths.append(next_path)
            finally:
                for _ in range(scrolls_done):
                    dev.swipe(self.axe, self.udid, cx, y_end, cx, y_start, duration=0.6)
                    self.wait(0.4)

            stitched = stitch.stitch_files(frame_paths, png)
            step.frames = stitched.frames_used

            if self.prev_png and os.path.exists(self.prev_png):
                step.diff_pct = pixel_diff(self.prev_png, png)
            self.prev_png = png

            full_text, merged_info, ocr_available = self._collect_longshot_ocr(frame_paths, stitched, png)
            if merged_info:
                with open(os.path.join(self.ocrs, f"{sid}.json"), "w", encoding="utf-8") as f:
                    json.dump(merged_info, f, ensure_ascii=False)
            step.text = full_text[:400]

            verdict, _, _ = evaluate_verdict(
                text=full_text,
                expect=step.expect,
                expect_absent=step.expect_absent,
                diff_pct=step.diff_pct,
                ocr_available=ocr_available,
                blank=is_blank(png),
            )
            verdict = self._apply_guardrails(step, verdict, nodes)

        step.verdict = verdict
        step.ok = verdict == "ok"
        if not step.ok:
            self.result.failures += 1

        self.result.steps.append(step)
        flag = "" if step.ok else (
            f"  ⚠ {verdict}（{step.note}）"
            if verdict in ("wrong-app", "upstream-tap-failed") and step.note
            else f"  ⚠ {verdict}"
        )
        log(f"  ✔ {sid}  longshot({step.frames}) nodes={step.nodes} diff={step.diff_pct}%{flag}")
        return step

    # ------------------------------------------------------------------ 流程
    def run(self) -> RunResult:
        self.restart()
        if self.flow.start_tab:
            self.tap({"id": self.flow.start_tab}, 2.2)

        for index, spec in enumerate(self.flow.steps, 1):
            op = spec["op"]
            label = spec.get("id") or spec.get("title") or f"{op}#{index}"
            getattr(self, f"_op_{op}")(spec, label)
        return self.result

    # 每个 op 一个方法，加新 op 只改 here + flow.OPS
    def _op_shot(self, spec, label):
        self.shot(spec)

    def _op_longshot(self, spec, label):
        self.longshot(spec)

    def _op_tap(self, spec, label):
        if spec.get("dangerous") or any(w in str(spec.get("label", "")) for w in self.danger):
            self.result.steps.append(Step(id=label, title="跳过危险点击", verdict="skipped"))
            log(f"  · 跳过危险点击 {label}")
            return
        target = {k: spec[k] for k in ("id", "label", "x", "y") if k in spec}
        wait_for = spec.get("wait_for")
        use_semantic = bool(isinstance(wait_for, dict) and self.semantic_snapshot_path)
        fallback_wait = (
            spec["wait"]
            if "wait" in spec
            else (wait_for.get("fallback_wait", 2.0) if isinstance(wait_for, dict) else 2.0)
        )
        ok, how = self.tap(target, 0.05 if use_semantic else fallback_wait)
        optional = bool(spec.get("optional"))
        verdict = None if ok else ("optional-missing" if optional else "tap-failed")
        step_note = ""
        step_error = ""

        if ok and use_semantic:
            wf_ok, wf_detail, wf_verdict = self._apply_wait_for(wait_for, label, optional=optional)
            how = f"{how} -> {wf_detail}"
            if not wf_ok:
                ok = False
                verdict = wf_verdict
                step_note = wf_detail
                step_error = wf_detail
            elif wf_verdict is not None:
                verdict = wf_verdict
                step_note = wf_detail

        if not ok and not optional:
            self._segment_tap_failed = label
        elif ok:
            sid = str(spec.get("id") or "")
            if (
                sid.startswith(("tab.", "global.", "floating."))
                or bool(spec.get("tab"))
                or bool(spec.get("global"))
            ):
                self._segment_tap_failed = None
        step = Step(id=label, title=f"点击 {label}", ok=ok or optional, how=how,
                    verdict=verdict, note=step_note, error=step_error)
        self.result.steps.append(step)
        log(f"  · 点击 {label} → {'ok' if ok else ('不存在（可选）' if optional else 'FAIL')} ({how})")
        if not ok and not optional:
            self.result.failures += 1

    def _op_swipe(self, spec, label):
        wait_for = spec.get("wait_for")
        use_semantic = bool(isinstance(wait_for, dict) and self.semantic_snapshot_path)
        fallback_wait = (
            spec["wait"]
            if "wait" in spec
            else (wait_for.get("fallback_wait", 1.4) if isinstance(wait_for, dict) else 1.4)
        )
        self.swipe(spec.get("from", 0.75), spec.get("to", 0.32), 0.05 if use_semantic else fallback_wait)
        ok = True
        how = ""
        verdict = None
        note = ""
        error = ""
        if use_semantic:
            ok, how, verdict = self._apply_wait_for(wait_for, label, optional=bool(spec.get("optional")))
            if not ok:
                note = error = how
            elif verdict is not None:
                note = how
        self.result.steps.append(Step(id=label, title=f"滑动 {label}", ok=ok, how=how,
                                      verdict=verdict, note=note, error=error))
        if not ok:
            self.result.failures += 1

    def _op_type(self, spec, label):
        wait_for = spec.get("wait_for")
        use_semantic = bool(isinstance(wait_for, dict) and self.semantic_snapshot_path)
        fallback_wait = (
            spec["wait"]
            if "wait" in spec
            else (wait_for.get("fallback_wait", 0.8) if isinstance(wait_for, dict) else 0.8)
        )
        ok = dev.type_text(self.axe, self.udid, spec["text"])
        self.wait(0.05 if use_semantic else fallback_wait)
        how = ""
        verdict = None
        note = ""
        error = ""
        if ok and use_semantic:
            ok, how, verdict = self._apply_wait_for(wait_for, label, optional=bool(spec.get("optional")))
            if not ok:
                note = error = how
            elif verdict is not None:
                note = how
        self.result.steps.append(Step(id=label, title=f"输入 {spec['text'][:20]}", ok=ok, how=how,
                                      verdict=verdict, note=note, error=error))
        if not ok:
            self.result.failures += 1

    def _op_clipboard(self, spec, label):
        """非 ASCII 文本走剪贴板（模拟器没有中文键盘）。"""
        ok = dev.copy_clipboard(self.axe, self.udid, spec["text"])
        if ok and spec.get("paste", True):
            dev.key_combo(self.axe, self.udid, [227], 9)  # Cmd+V
            self.wait(0.8)
        self.result.steps.append(Step(id=label, title="粘贴文本", ok=ok))
        if not ok:
            self.result.failures += 1

    def _op_key(self, spec, label):
        if spec.get("modifiers"):
            ok = dev.key_combo(self.axe, self.udid, spec["modifiers"], int(spec["code"]))
        else:
            r = dev.run([self.axe, "key", str(int(spec["code"])), "--udid", self.udid], timeout=60)
            ok = r.returncode == 0
        self.wait(0.4)
        self.result.steps.append(Step(id=label, title=f"按键 {spec['code']}", ok=ok))
        if not ok:
            self.result.failures += 1

    def _op_wait(self, spec, label):
        self.wait(float(spec.get("seconds", 1.5)))

    def _op_wait_semantic(self, spec, label):
        optional = bool(spec.get("optional"))
        ok, detail = self.wait_semantic(spec, fallback_wait=spec.get("fallback_wait"))
        verdict = None if ok else ("optional-timeout" if optional else "semantic-timeout")
        step = Step(
            id=label,
            title=f"语义等待 {label}",
            ok=ok or optional,
            how=detail,
            verdict=verdict,
            note="" if ok else detail,
            error="" if (ok or optional) else detail,
        )
        self.result.steps.append(step)
        log(f"  · 语义等待 {label} → {'ok' if ok else ('超时（可选）' if optional else 'TIMEOUT')} ({detail})")
        if not ok and not optional:
            self.result.failures += 1

    def _op_expect(self, spec, label):
        text = self.screen_text()
        hit = all(match_text_rule(k, text) for k in spec["text"])
        self.result.steps.append(Step(id=label, title=f"期望 {spec['text']}", ok=hit))
        log(f"  ? 期望 {spec['text']} → {'在' if hit else '不在'}")
        if not hit:
            self.result.failures += 1

    def _op_launch(self, spec, label):
        self._segment_tap_failed = None
        if spec.get("args") is not None:
            merged = list(spec["args"])
            for a in getattr(self.flow, "extra_launch_args", []) or []:
                if a not in merged:
                    merged.append(a)
            self.flow.launch_args = merged
        wait_for = spec.get("wait_for")
        use_semantic = bool(isinstance(wait_for, dict) and self.semantic_snapshot_path)
        if use_semantic:
            if not self.bundle:
                warn("没有 bundle id，跳过重启（流程从当前界面继续）")
            else:
                dev.terminate(self.udid, self.bundle)
                self.wait(0.05)
                if not dev.launch(self.udid, self.bundle, self.flow.launch_args):
                    raise dev.ToolError(
                        f"App 起不来：{self.bundle}。先确认已安装"
                        f"（xcrun simctl install <UDID> <X.app>），或用 --app 指定构建产物。"
                    )
            self.wait(0.05)
            ok, how, verdict = self._apply_wait_for(wait_for, label, optional=bool(spec.get("optional")))
            self.result.steps.append(Step(
                id=label,
                title="重启 App",
                ok=ok,
                how=how,
                verdict=verdict,
                note="" if (ok and verdict is None) else how,
                error="" if ok else how,
            ))
            if not ok:
                self.result.failures += 1
            return

        self.restart()
        fallback = spec.get("wait")
        if fallback is None and isinstance(wait_for, dict):
            fallback = wait_for.get("fallback_wait")
        if fallback is not None and float(fallback) > 0:
            self.wait(float(fallback))
        self.result.steps.append(Step(id=label, title="重启 App"))

    def _op_back(self, spec, label):
        wait_for = spec.get("wait_for")
        use_semantic = bool(isinstance(wait_for, dict) and self.semantic_snapshot_path)
        if use_semantic:
            self.back(wait=0.05)
            ok, how, verdict = self._apply_wait_for(wait_for, label, optional=bool(spec.get("optional")))
            self.result.steps.append(Step(
                id=label,
                title="返回",
                ok=ok,
                how=how,
                verdict=verdict,
                note="" if (ok and verdict is None) else how,
                error="" if ok else how,
            ))
            if not ok:
                self.result.failures += 1
            return

        fallback = spec.get("wait")
        if fallback is None and isinstance(wait_for, dict):
            fallback = wait_for.get("fallback_wait")
        if fallback is not None:
            self.back(wait=float(fallback))
        else:
            self.back()
        self.result.steps.append(Step(id=label, title="返回"))

    def _op_ensure(self, spec, label):
        """确保某段文案在屏幕上；不在就依次点 then 里的目标再试。

        用于穿过**已知缺陷**（比如点 chip 后 TabView 跳回首页），让流程能继
        续走，而不是把缺陷写进流程或加一堆 sleep。
        """
        want = list(spec["text"])
        recovery = spec.get("then") or []
        if isinstance(recovery, dict):
            recovery = [recovery]
        ok = False
        rounds = int(spec.get("retries", 3))
        for _ in range(rounds):
            screen_txt = self.screen_text()
            if all(match_text_rule(k, screen_txt) for k in want):
                ok = True
                break
            if not recovery:
                self.wait(1.0)
                continue
            for target in recovery:
                self.tap({k: target[k] for k in ("id", "label", "x", "y") if k in target},
                         spec.get("wait", 2.2))
        self.result.steps.append(Step(id=label, title=f"确保出现 {want}", ok=ok))
        log(f"  ? 确保 {'/'.join(want)} → {'在' if ok else '不在'}")
        if not ok:
            self.result.failures += 1
