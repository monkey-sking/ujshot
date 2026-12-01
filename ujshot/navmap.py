"""Navigation mind-map derivation, version-diff annotation, placeholders, and board meta sync."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import plistlib
import re
import shutil
import struct
import tempfile
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import board as _board
from . import device as _device

LONG_ASPECT_RATIO = 2.5
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_SOF_MARKERS = {
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
}


def _iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(target: Path, payload: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


# --------------------------------------------------------------------------- tree derivation

_DISMISS_ID_SUFFIXES = (
    ".done", ".cancel", ".close", ".dismiss", ".back",
    "_done", "_cancel", "_close", "_dismiss", ".cancel_edit",
)
_DISMISS_LABELS = {"取消", "完成", "关闭", "确定", "返回"}
_GROUP_KINDS = {"tab", "global", "category", "unlinked"}
_BARE_XY_RE = re.compile(r"^\d+(?:\.\d+)?,\d+(?:\.\d+)?$")


def _is_bare_xy_via(via: Optional[Dict[str, Any]]) -> bool:
    if not via or via.get("op") != "tap" or via.get("label"):
        return False
    return bool(_BARE_XY_RE.match(str(via.get("target") or "")))


def _is_keyboard_dismiss_tap(step: Dict[str, Any]) -> bool:
    sid = step.get("id")
    if isinstance(sid, str):
        sid_lower = sid.strip().lower()
        if "keyboard" in sid_lower and sid_lower.endswith((".dismiss", ".hide", ".done")):
            return True
    return False


def _is_overlay_node(node: Dict[str, Any]) -> bool:
    sid = str(node.get("id") or "")
    title = str(node.get("title") or "")
    via = node.get("via") or {}
    target = str(via.get("target") or "").lower()
    return (
        "-弹窗-" in sid
        or target.endswith((".menu", "_menu"))
        or title.endswith(("菜单", "下拉", "下拉菜单"))
    )


def _is_dismiss_tap(step: Dict[str, Any]) -> bool:
    """Return True if *step* represents a modal/sheet/navigation dismiss tap."""
    if _is_keyboard_dismiss_tap(step):
        return False
    if step.get("dismiss") is True:
        return True
    sid = step.get("id")
    if isinstance(sid, str):
        sid_lower = sid.strip().lower()
        if sid_lower == "backbutton" or sid_lower.endswith(_DISMISS_ID_SUFFIXES):
            return True
    for key in ("label", "text"):
        val = step.get(key)
        if isinstance(val, str) and val.strip() in _DISMISS_LABELS:
            return True
    return False


def _global_target_from_tap(step: Dict[str, Any]) -> Optional[str]:
    for key in ("id", "target", "label"):
        val = step.get(key)
        if isinstance(val, str) and (val.startswith("global.") or val.startswith("floating.")):
            return val
    if step.get("global") is True:
        for key in ("id", "target", "label"):
            val = step.get(key)
            if isinstance(val, str) and val:
                return val
        return "global"
    return None


def _tab_target_from_tap(step: Dict[str, Any], start_tab: Optional[str]) -> Optional[str]:
    for key in ("id", "target", "label"):
        val = step.get(key)
        if not isinstance(val, str) or not val:
            continue
        if val.startswith("tab.") or (start_tab and val == start_tab):
            return val
    if step.get("tab") is True:
        for key in ("id", "target", "label"):
            val = step.get(key)
            if isinstance(val, str) and val:
                return val
        return "tab"
    return None


def _child_title_prefix(child: Dict[str, Any]) -> str:
    title = str(child.get("title") or "").strip()
    sid = str(child.get("id") or "").strip()
    if title and title != sid:
        if re.match(r"^\d+[a-z]?-", title):
            parts = [p.strip() for p in title.split("-") if p.strip()]
            if len(parts) >= 2:
                return parts[1]
        prefix = re.split(r"[：:\-·]", title, maxsplit=1)[0].strip()
        if prefix:
            return prefix
    m = re.match(r"^\d+[a-z]?-(.+?)(?:-|$)", sid)
    if m and m.group(1).strip():
        return m.group(1).strip()
    return ""


def _infer_group_title(group_node: Dict[str, Any], explicit_titles: Dict[str, str], prefix_tag: str) -> str:
    raw_id = str(group_node.get("group_key") or group_node["id"].removeprefix(prefix_tag))
    explicit = explicit_titles.get(raw_id)
    if explicit:
        return explicit
    children = group_node.get("children") or []
    counts: Dict[str, int] = {}
    order: List[str] = []
    for ch in children:
        cands: List[str] = []
        c1 = _child_title_prefix(ch)
        if c1:
            cands.append(c1)
        sid = str(ch.get("id") or "").strip()
        m = re.match(r"^\d+[a-z]?-(.+?)(?:-|$)", sid)
        if m and m.group(1).strip():
            c2 = m.group(1).strip()
            if c2 not in cands:
                cands.append(c2)
        for cand in cands:
            if cand not in counts:
                order.append(cand)
            counts[cand] = counts.get(cand, 0) + 1
    if counts:
        return max(order, key=lambda c: counts[c])
    return raw_id


def _infer_tab_title(tab_node: Dict[str, Any], tab_titles: Dict[str, str]) -> str:
    return _infer_group_title(tab_node, tab_titles, "tab:")


def _via_from_step(step: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    op = step.get("op")
    if op == "tap":
        target = step.get("id") or step.get("target") or step.get("label")
        if not target and "x" in step and "y" in step:
            target = f"{step['x']},{step['y']}"
        via: Dict[str, Any] = {"op": "tap", "target": str(target or "")}
        if step.get("label") and step.get("label") != target:
            via["label"] = step["label"]
        return via
    if op == "swipe":
        via = {"op": "swipe"}
        if step.get("direction"):
            via["direction"] = step["direction"]
        elif "from" in step or "to" in step:
            if "from" in step:
                via["from"] = step.get("from")
            if "to" in step:
                via["to"] = step.get("to")
        target = step.get("id") or step.get("target") or step.get("label")
        if target:
            via["target"] = str(target)
        return via
    return None


def _stack_to_node(node: Dict[str, Any], nodes_by_id: Dict[str, Dict[str, Any]],
                   parent_of: Dict[str, str], root: Dict[str, Any]) -> List[Dict[str, Any]]:
    chain: List[Dict[str, Any]] = []
    seen = set()
    cur: Optional[Dict[str, Any]] = node
    while cur is not None and cur["id"] not in seen:
        chain.append(cur)
        seen.add(cur["id"])
        if cur["id"] == root["id"]:
            break
        pid = parent_of.get(cur["id"])
        cur = nodes_by_id.get(pid) if pid else root
    if not chain or chain[-1]["id"] != root["id"]:
        chain.append(root)
    chain.reverse()
    return chain


def _ensure_top_group(
    kind: str,
    target_id: str,
    root: Dict[str, Any],
    nodes_by_id: Dict[str, Dict[str, Any]],
    parent_of: Dict[str, str],
) -> Dict[str, Any]:
    prefix = f"{kind}:"
    nid = f"{prefix}{target_id}"
    if nid in nodes_by_id:
        return nodes_by_id[nid]
    node: Dict[str, Any] = {
        "id": nid,
        "group_key": target_id,
        "title": target_id,
        "kind": kind,
        "via": {"op": "tap", "target": target_id},
        "children": [],
    }
    root["children"].append(node)
    nodes_by_id[nid] = node
    parent_of[nid] = root["id"]
    return node


def _is_descendant_or_self(candidate_id: str, ancestor_id: str, parent_of: Dict[str, str]) -> bool:
    cur = candidate_id
    seen = set()
    while cur and cur not in seen:
        if cur == ancestor_id:
            return True
        seen.add(cur)
        cur = parent_of.get(cur, "")
    return False


def _top_group_id_of_stack(stack: List[Dict[str, Any]]) -> str:
    if len(stack) >= 2 and stack[1].get("kind") in ("tab", "global"):
        return str(stack[1]["id"])
    return str(stack[0]["id"])


_AX_INTERACTIVE_TYPES = {
    "Button", "RadioButton", "Link", "Cell", "Tab",
    "StaticText", "Switch", "CheckBox", "PopUpButton", "MenuButton",
}
_AX_CONTAINER_TYPES = {
    "Group", "ScrollArea", "Toolbar", "NavigationBar",
    "GenericElement", "Other", "CollectionView", "Table",
}
_AX_PEER_BAR_TYPES = {"TabGroup", "SegmentedControl", "RadioGroup"}
_AX_LABEL_MAX_LEN = 40


def _ax_round_sort_key(name: str) -> Tuple[int, int, str]:
    return (0, int(name), "") if re.fullmatch(r"\d+", name) else (1, 0, name)


def _clean_ax_str(val: Any) -> str:
    return val.strip() if isinstance(val, str) else ""


def _ax_node_idents(node: Dict[str, Any]) -> Set[str]:
    out: Set[str] = set()
    for key in ("AXUniqueId", "AXLabel", "AXTitle", "title"):
        val = _clean_ax_str(node.get(key))
        if val:
            out.add(val)
    return out


def _ax_screen_width(raw: Any) -> float:
    roots = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
    for r in roots:
        if isinstance(r, dict):
            fr = _device.frame_of(r)
            if fr and fr[2] > 0:
                return float(fr[2])
    return 440.0


def _extract_ax_hints_for_shot(
    raw: Any,
    shot_id: str,
    aliases: Dict[str, Set[str]],
    peer_groups: Dict[str, List[Set[str]]],
) -> None:
    screen_width = _ax_screen_width(raw)
    groups: List[Set[str]] = []
    for node in _device.flatten(raw):
        if not isinstance(node, dict):
            continue
        ntype = _clean_ax_str(node.get("type"))
        if ntype in _AX_INTERACTIVE_TYPES:
            uid = _clean_ax_str(node.get("AXUniqueId"))
            if uid:
                for lbl_key in ("AXLabel", "AXTitle", "title"):
                    lbl = _clean_ax_str(node.get(lbl_key))
                    if lbl and len(lbl) <= _AX_LABEL_MAX_LEN and lbl != uid:
                        aliases.setdefault(uid, set()).add(lbl)
                        aliases.setdefault(lbl, set()).add(uid)

        children = [c for c in (node.get("children") or []) if isinstance(c, dict)]
        if not children:
            continue

        radio_count = sum(1 for c in children if c.get("type") == "RadioButton")
        if ntype in _AX_PEER_BAR_TYPES or radio_count >= 2:
            pset: Set[str] = set()
            for c in children:
                if c.get("type") in ("RadioButton", "Button"):
                    pset.update(_ax_node_idents(c))
            if len(pset) >= 2 and pset not in groups:
                groups.append(pset)

        if ntype in _AX_CONTAINER_TYPES:
            btn_children = [c for c in children if c.get("type") == "Button"]
            if 3 <= len(btn_children) <= 8:
                frames = [_device.frame_of(c) for c in btn_children]
                if all(fr is not None and fr[2] > 0 and fr[3] > 0 for fr in frames):
                    ys = [fr[1] for fr in frames]  # type: ignore[index]
                    ws = [fr[2] for fr in frames]  # type: ignore[index]
                    hs = [fr[3] for fr in frames]  # type: ignore[index]
                    if (
                        max(ys) - min(ys) <= 10.0
                        and all(h <= 64.0 for h in hs)
                        and all(w <= 180.0 and w < 0.48 * screen_width for w in ws)
                    ):
                        pset = set()
                        for c in btn_children:
                            pset.update(_ax_node_idents(c))
                        if len(pset) >= 2 and pset not in groups:
                            groups.append(pset)

    if groups:
        peer_groups[shot_id] = groups


def load_ax_hints(directory: Path, appearance: str = "dark") -> Dict[str, Any]:
    """Load lightweight AX aliases and peer-control groups from ``<board>/.meta/``."""
    aliases: Dict[str, Set[str]] = {}
    peer_groups: Dict[str, List[Set[str]]] = {}
    try:
        meta_dir = Path(directory) / ".meta"
        if not meta_dir.is_dir():
            return {"aliases": aliases, "peer_groups": peer_groups}

        app_mode = "light" if appearance == "light" else "dark"
        search_dirs: List[Path] = []
        after_base = (meta_dir / "after" / "light") if app_mode == "light" else (meta_dir / "after")
        if after_base.is_dir():
            subdirs = [
                d for d in after_base.iterdir()
                if d.is_dir()
                and not d.name.startswith(".")
                and (app_mode == "light" or d.name not in ("light", "dark"))
            ]
            for sub in reversed(sorted(subdirs, key=lambda d: _ax_round_sort_key(d.name))):
                search_dirs.append(sub)
            search_dirs.append(after_base)
        search_dirs.append(meta_dir / ("light" if app_mode == "light" else "before"))
        search_dirs.append(meta_dir)

        ax_by_stem: Dict[str, Path] = {}
        for d in search_dirs:
            if not d.is_dir():
                continue
            try:
                entries = sorted(d.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for p in entries:
                if not p.is_file() or p.name.startswith(".") or not p.name.endswith(".ax.json"):
                    continue
                stem = p.name[:-8]
                if stem and stem not in ax_by_stem:
                    ax_by_stem[stem] = p

        try:
            fallback_files = sorted(meta_dir.rglob("*.ax.json"), key=lambda p: p.as_posix())
        except OSError:
            fallback_files = []
        for p in fallback_files:
            if not p.is_file() or p.name.startswith("."):
                continue
            stem = p.name[:-8]
            if stem and stem not in ax_by_stem:
                ax_by_stem[stem] = p

        for stem, ax_path in ax_by_stem.items():
            try:
                raw = json.loads(ax_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            _extract_ax_hints_for_shot(raw, stem, aliases, peer_groups)
    except Exception:
        pass
    return {"aliases": aliases, "peer_groups": peer_groups}


def _via_raw_keys(via: Optional[Dict[str, Any]]) -> Set[str]:
    if not isinstance(via, dict) or via.get("op") != "tap":
        return set()
    keys: Set[str] = set()
    for field in ("target", "label"):
        val = str(via.get(field) or "").strip()
        if val:
            keys.add(val)
    return keys


def _via_keys(via: Optional[Dict[str, Any]], aliases: Dict[str, Set[str]]) -> Set[str]:
    raw_keys = _via_raw_keys(via)
    expanded = set(raw_keys)
    for k in raw_keys:
        expanded.update(aliases.get(k, ()))
    return expanded


def _is_ax_peer_switch(
    cur_node: Dict[str, Any],
    out_via: Dict[str, Any],
    ax_hints: Optional[Dict[str, Any]],
) -> bool:
    if not ax_hints or not isinstance(cur_node, dict) or not isinstance(out_via, dict):
        return False
    if out_via.get("op") != "tap":
        return False
    cur_via = cur_node.get("via")
    if not isinstance(cur_via, dict) or cur_via.get("op") != "tap":
        return False
    if cur_via == out_via:
        return False

    peer_groups = (ax_hints.get("peer_groups") or {}).get(str(cur_node.get("id") or ""))
    if not peer_groups:
        return False
    cur_raw = _via_raw_keys(cur_via)
    out_raw = _via_raw_keys(out_via)
    if not cur_raw or not out_raw or not cur_raw.isdisjoint(out_raw):
        return False
    aliases = ax_hints.get("aliases") or {}
    cur_keys = _via_keys(cur_via, aliases)
    out_keys = _via_keys(out_via, aliases)
    return any(bool(g & cur_keys) and bool(g & out_keys) for g in peer_groups)


def _build_tap_target_lookup(
    flows: List[Dict[str, Any]],
    known_images: Optional[set] = None,
) -> Tuple[Dict[Tuple[str, str], str], Dict[str, str]]:
    """Pass 1: map (top_group_id, tap_target) -> canonical shot_id and global fallback."""
    scoped_candidates: Dict[Tuple[str, str], List[str]] = {}
    global_candidates: Dict[str, List[str]] = {}
    for flow in flows:
        if not isinstance(flow, dict):
            continue
        steps = flow.get("steps")
        if not isinstance(steps, list):
            continue
        raw_start = flow.get("startTab")
        start_tab = raw_start.strip() if isinstance(raw_start, str) and raw_start.strip() else None
        cur_group = f"tab:{start_tab}" if start_tab else "app"
        last_tap: Optional[str] = None

        for step in steps:
            if not isinstance(step, dict):
                continue
            op = step.get("op")
            if op == "shot" or (op == "longshot" and step.get("id")):
                sid = str(step.get("id") or "").strip()
                if sid and last_tap:
                    scoped_candidates.setdefault((cur_group, last_tap), []).append(sid)
                    global_candidates.setdefault(last_tap, []).append(sid)
                last_tap = None
            elif op == "tap":
                g_id = _global_target_from_tap(step)
                if g_id:
                    cur_group = f"global:{g_id}"
                    last_tap = None
                else:
                    t_id = _tab_target_from_tap(step, start_tab)
                    if t_id:
                        cur_group = f"tab:{t_id}"
                        last_tap = None
                    elif _is_dismiss_tap(step):
                        last_tap = None
                    else:
                        via = _via_from_step(step)
                        last_tap = via["target"] if via and via.get("target") else None
            elif op in ("wait", "wait_semantic", "ensure"):
                pass
            elif op in ("restart", "launch"):
                cur_group = f"tab:{start_tab}" if start_tab else "app"
                last_tap = None
            else:
                last_tap = None

    def _pick_best(sids: List[str]) -> str:
        freq: Dict[str, int] = {}
        first_idx: Dict[str, int] = {}
        for idx, sid in enumerate(sids):
            freq[sid] = freq.get(sid, 0) + 1
            if sid not in first_idx:
                first_idx[sid] = idx
        return min(
            freq.keys(),
            key=lambda sid: (
                0 if (known_images is not None and sid in known_images) else 1,
                -freq[sid],
                first_idx[sid],
            ),
        )

    tap_to_shots = {key: _pick_best(sids) for key, sids in scoped_candidates.items() if sids}
    global_tap_to_shots = {key: _pick_best(sids) for key, sids in global_candidates.items() if sids}
    return tap_to_shots, global_tap_to_shots


def build_tree(
    flows: List[Dict[str, Any]],
    app_title: str = "App",
    known_images: Optional[set] = None,
    ax_hints: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Derive a merged screen navigation tree from one or more flow dicts (two-pass stitching)."""
    root: Dict[str, Any] = {
        "id": "app",
        "title": app_title or "App",
        "via": None,
        "children": [],
    }
    nodes_by_id: Dict[str, Dict[str, Any]] = {"app": root}
    parent_of: Dict[str, str] = {}
    tab_titles: Dict[str, str] = {}
    global_titles: Dict[str, str] = {}
    ax_aliases: Dict[str, Set[str]] = (ax_hints or {}).get("aliases") or {}

    tap_lookup, global_tap_lookup = _build_tap_target_lookup(flows, known_images=known_images)
    deferred_stitches: List[Tuple[Dict[str, Any], str, List[Dict[str, Any]]]] = []

    def _resolve_tap(top_gid: str, t_via: Dict[str, Any]) -> Optional[str]:
        t_target = str(t_via.get("target") or "").strip()
        t_label = str(t_via.get("label") or "").strip()
        cands = [c for c in (t_target, t_label) if c]
        for cand in cands:
            hit = tap_lookup.get((top_gid, cand))
            if hit:
                return hit
        for cand in cands:
            for alias in sorted(ax_aliases.get(cand, ())):
                hit = tap_lookup.get((top_gid, alias))
                if hit:
                    return hit
        for cand in cands:
            hit = global_tap_lookup.get(cand)
            if hit:
                return hit
        for cand in cands:
            for alias in sorted(ax_aliases.get(cand, ())):
                hit = global_tap_lookup.get(alias)
                if hit:
                    return hit
        return None

    for flow in flows:
        if not isinstance(flow, dict):
            continue
        raw_tab_titles = flow.get("tabTitles")
        if isinstance(raw_tab_titles, dict):
            for k, v in raw_tab_titles.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    tab_titles[k] = v.strip()
        raw_global_titles = flow.get("globalTitles")
        if isinstance(raw_global_titles, dict):
            for k, v in raw_global_titles.items():
                if isinstance(k, str) and isinstance(v, str) and v.strip():
                    global_titles[k] = v.strip()

        steps = flow.get("steps")
        if not isinstance(steps, list):
            continue
        raw_start = flow.get("startTab")
        if isinstance(raw_start, str) and raw_start.strip():
            start_tab: Optional[str] = raw_start.strip()
            stack: List[Dict[str, Any]] = [root, _ensure_top_group("tab", start_tab, root, nodes_by_id, parent_of)]
        else:
            start_tab = None
            stack = [root]
        pending_taps: List[Dict[str, Any]] = []
        pending_via: Optional[Dict[str, Any]] = None

        for step in steps:
            if not isinstance(step, dict):
                continue
            op = step.get("op")

            if op == "shot" or (op == "longshot" and step.get("id")):
                sid = str(step.get("id") or "").strip()
                if not sid:
                    continue
                title = str(step.get("title") or sid)
                if sid in nodes_by_id:
                    node = nodes_by_id[sid]
                    if node.get("title") == sid and title != sid:
                        node["title"] = title
                    stack = _stack_to_node(node, nodes_by_id, parent_of, root)
                else:
                    explicit_parent = step.get("parent")
                    explicit_parent_id = explicit_parent.strip() if isinstance(explicit_parent, str) else ""
                    top_gid = _top_group_id_of_stack(stack)
                    # A leading bare-coordinate tap (x, y) followed by a semantic tap before the
                    # next shot is the standard iOS UI pattern for tapping outside a dropdown/sheet
                    # to dismiss it before opening a peer control on the parent screen.
                    eff_taps = list(pending_taps)
                    while (
                        len(eff_taps) >= 2
                        and _is_bare_xy_via(eff_taps[0])
                        and len(stack) > 1
                        and stack[-1].get("kind") not in ("tab", "global")
                    ):
                        stack.pop()
                        eff_taps.pop(0)
                    parent_node = stack[-1]
                    unresolved_prefix = False
                    if explicit_parent_id and explicit_parent_id in nodes_by_id:
                        parent_node = nodes_by_id[explicit_parent_id]
                    elif (
                        not explicit_parent_id
                        and len(eff_taps) == 1
                        and len(stack) > 1
                        and stack[-1].get("kind") == "screen"
                        and _is_ax_peer_switch(stack[-1], eff_taps[0], ax_hints)
                    ):
                        stack.pop()
                        parent_node = stack[-1]
                    elif len(eff_taps) >= 2:
                        cur_node = parent_node
                        for t_via in eff_taps[:-1]:
                            canon_sid = _resolve_tap(top_gid, t_via)
                            if canon_sid and canon_sid in nodes_by_id:
                                cand_node = nodes_by_id[canon_sid]
                                if (
                                    canon_sid != cur_node["id"]
                                    and canon_sid != sid
                                    and not _is_overlay_node(cand_node)
                                    and not _is_descendant_or_self(canon_sid, sid, parent_of)
                                ):
                                    cur_node = cand_node
                            elif canon_sid:
                                unresolved_prefix = True
                        parent_node = cur_node

                    via_edge = eff_taps[-1] if (pending_via is None or pending_via.get("op") == "tap") and eff_taps else pending_via
                    node = {
                        "id": sid,
                        "title": title,
                        "kind": "screen",
                        "via": via_edge,
                        "children": [],
                    }
                    parent_node["children"].append(node)
                    nodes_by_id[sid] = node
                    parent_of[sid] = parent_node["id"]
                    if unresolved_prefix and len(eff_taps) >= 2:
                        deferred_stitches.append((node, top_gid, list(eff_taps[:-1])))
                    stack = _stack_to_node(node, nodes_by_id, parent_of, root)
                pending_taps = []
                pending_via = None

            elif op == "tap":
                g_id = _global_target_from_tap(step)
                if g_id:
                    g_node = _ensure_top_group("global", g_id, root, nodes_by_id, parent_of)
                    stack = [root, g_node]
                    pending_taps = []
                    pending_via = None
                else:
                    tab_id = _tab_target_from_tap(step, start_tab)
                    if tab_id:
                        tab_node = _ensure_top_group("tab", tab_id, root, nodes_by_id, parent_of)
                        stack = [root, tab_node]
                        pending_taps = []
                        pending_via = None
                    elif _is_keyboard_dismiss_tap(step):
                        # Dismissing the software keyboard keeps the current screen and pending via intact.
                        pass
                    elif _is_dismiss_tap(step):
                        if pending_taps:
                            dismiss_id = str(step.get("id") or "").strip()
                            dismiss_stem = ""
                            if dismiss_id:
                                d_lower = dismiss_id.lower()
                                for suf in _DISMISS_ID_SUFFIXES:
                                    if d_lower.endswith(suf):
                                        dismiss_stem = dismiss_id[: len(dismiss_id) - len(suf)]
                                        break
                            cut_idx: Optional[int] = None
                            if dismiss_stem:
                                stem_aliases = ax_aliases.get(dismiss_stem, set())
                                for idx in range(len(pending_taps) - 1, -1, -1):
                                    t_keys = _via_raw_keys(pending_taps[idx])
                                    if dismiss_stem in t_keys or bool(t_keys & stem_aliases):
                                        cut_idx = idx
                                        break
                            if cut_idx is None:
                                top_gid = _top_group_id_of_stack(stack)
                                for idx in range(len(pending_taps) - 1, -1, -1):
                                    canon_sid = _resolve_tap(top_gid, pending_taps[idx])
                                    if canon_sid and canon_sid in nodes_by_id and _is_overlay_node(nodes_by_id[canon_sid]):
                                        cut_idx = idx
                                        break
                            if cut_idx is not None:
                                pending_taps = pending_taps[:cut_idx]
                            else:
                                pending_taps.pop()
                            pending_via = pending_taps[-1] if pending_taps else None
                        else:
                            if len(stack) > 1 and stack[-1].get("kind") not in ("tab", "global"):
                                stack.pop()
                            pending_taps = []
                            pending_via = None
                    else:
                        via = _via_from_step(step)
                        if via:
                            pending_taps.append(via)
                            pending_via = via

            elif op == "swipe":
                pending_via = _via_from_step(step)

            elif op == "back":
                if len(stack) > 1:
                    stack.pop()
                pending_taps = []
                pending_via = None

            elif op in ("restart", "launch"):
                if start_tab:
                    tab_node = _ensure_top_group("tab", start_tab, root, nodes_by_id, parent_of)
                    stack = [root, tab_node]
                else:
                    stack = [root]
                pending_taps = []
                pending_via = None

            elif op == "wait_semantic":
                pass

            else:
                # Other ops (type, wait, expect, ensure, clipboard, key, bare longshot) keep current.
                pass

    # Resolve any deferred jump-ahead stitches whose intermediate shot was defined in a later flow.
    for node, top_gid, tap_prefix in deferred_stitches:
        nid = str(node["id"])
        cur_parent_id = parent_of.get(nid, "")
        target_node = None
        cur_id = cur_parent_id
        for t_via in tap_prefix:
            canon_sid = _resolve_tap(top_gid, t_via)
            if (
                canon_sid
                and canon_sid in nodes_by_id
                and canon_sid != cur_id
                and canon_sid != nid
                and not _is_overlay_node(nodes_by_id[canon_sid])
                and not _is_descendant_or_self(canon_sid, nid, parent_of)
            ):
                target_node = nodes_by_id[canon_sid]
                cur_id = canon_sid
        if target_node is not None and target_node["id"] != cur_parent_id:
            old_parent = nodes_by_id.get(cur_parent_id)
            if old_parent is not None:
                old_parent["children"] = [c for c in old_parent.get("children", []) if c["id"] != nid]
            target_node["children"].append(node)
            parent_of[nid] = target_node["id"]

    merged_global_titles = {**tab_titles, **global_titles}
    kept_children: List[Dict[str, Any]] = []
    for ch in root["children"]:
        kind = ch.get("kind")
        if kind in ("tab", "global"):
            if not ch.get("children"):
                continue
            if kind == "tab":
                ch["title"] = _infer_tab_title(ch, tab_titles)
            else:
                ch["title"] = _infer_group_title(ch, merged_global_titles, "global:")
            ch.pop("group_key", None)
        kept_children.append(ch)
    root["children"] = kept_children

    return root


# --------------------------------------------------------------------------- IA clustering

_LEADING_CODE_RE = re.compile(r"^(?:[A-Za-z]{1,4}\d+[a-zA-Z]?|\d+[a-zA-Z]?)(?:[\s\-·:：]+)")
_PURE_STATE_WORDS = {
    "默认态", "默认", "空态", "空状态", "空白", "主页", "首页", "总览", "主页面",
    "加载中", "骨架屏", "失败", "错误", "成功", "完成", "状态", "态", "页", "页面",
    "列表", "详情", "弹窗", "弹框", "抽屉", "菜单", "浮层", "提示",
    "default", "empty", "main", "home", "index", "overview", "loading", "error",
    "list", "detail", "modal", "dialog", "sheet", "popup", "state",
}


def _is_pure_state_word(word: str) -> bool:
    w = word.strip()
    if not w:
        return True
    if w.lower() in _PURE_STATE_WORDS:
        return True
    if len(w) <= 5 and w.endswith(("默认态", "空态", "空状态")):
        return True
    return False


def _split_topic_segments(node: Dict[str, Any]) -> List[str]:
    title = str(node.get("title") or "").strip()
    sid = str(node.get("id") or "").strip()
    parts: List[str] = []
    if title and title != sid:
        cleaned = _LEADING_CODE_RE.sub("", title).strip()
        if cleaned:
            parts = [p.strip() for p in re.split(r"[：:·\-/]+", cleaned) if p.strip()]
    if not parts and sid:
        cleaned_id = _LEADING_CODE_RE.sub("", sid).strip() or sid
        parts = [p.strip() for p in re.split(r"[：:·\-/]+", cleaned_id) if p.strip()]
    return parts


def _infer_category_label(node: Dict[str, Any], group_title: str) -> str:
    parts = _split_topic_segments(node)
    if not parts:
        return "其他"
    seg0 = re.split(r"[（(]", parts[0], maxsplit=1)[0].strip() or parts[0]
    gt = group_title.strip()
    if gt and (seg0.lower() == gt.lower() or (len(seg0) > len(gt) and seg0.lower().startswith(gt.lower()))):
        if len(seg0) == len(gt):
            if len(parts) >= 2:
                seg1 = re.split(r"[（(]", parts[1], maxsplit=1)[0].strip() or parts[1]
                if not _is_pure_state_word(seg1):
                    return seg1
            return gt
        remainder = seg0[len(gt):].strip(" _-·:：")
        if remainder and not _is_pure_state_word(remainder):
            return remainder
        if len(parts) >= 2:
            seg1 = re.split(r"[（(]", parts[1], maxsplit=1)[0].strip() or parts[1]
            if not _is_pure_state_word(seg1):
                return seg1
        return gt
    return seg0


def _topic_prefix_key(topic: str) -> Optional[str]:
    if re.match(r"^[\u4e00-\u9fff]{2}", topic):
        return topic[:2]
    m = re.match(r"^([A-Za-z0-9]{2,})(?:[\s_]|(?=[\u4e00-\u9fff])|$)", topic)
    if m:
        return m.group(1)
    return None


def _common_prefix(topics: List[str]) -> str:
    if not topics:
        return ""
    prefix = topics[0]
    for t in topics[1:]:
        limit = min(len(prefix), len(t))
        i = 0
        while i < limit and prefix[i].lower() == t[i].lower():
            i += 1
        prefix = prefix[:i]
        if not prefix:
            return ""
    return prefix.rstrip(" _-·:：与和的及之")


def _normalize_topic_prefixes(raw_topics: List[str]) -> List[str]:
    distinct_topics = list(dict.fromkeys(raw_topics))
    by_key: Dict[str, List[str]] = {}
    for t in distinct_topics:
        pk = _topic_prefix_key(t)
        if pk:
            by_key.setdefault(pk.lower(), []).append(t)

    remap: Dict[str, str] = {}
    for group_topics in by_key.values():
        if len(group_topics) < 2:
            continue
        lcp = _common_prefix(group_topics)
        if len(lcp) < 2:
            first_pk = _topic_prefix_key(group_topics[0]) or ""
            lcp = first_pk if len(first_pk) >= 2 else ""
        if len(lcp) >= 2:
            for t in group_topics:
                remap[t] = lcp

    return [remap.get(t, t) for t in raw_topics]


def _cluster_group_children(group: Dict[str, Any]) -> None:
    children = list(group.get("children") or [])
    direct_screens = [c for c in children if c.get("kind") == "screen"]
    if len(direct_screens) <= 6:
        return

    group_id = str(group.get("id") or "app")
    group_title = str(group.get("title") or "")
    raw_topics = [_infer_category_label(ch, group_title) for ch in direct_screens]
    final_topics = _normalize_topic_prefixes(raw_topics)

    buckets: Dict[str, List[Dict[str, Any]]] = {}
    label_of: Dict[str, str] = {}
    for ch, lbl in zip(direct_screens, final_topics):
        label_of[str(ch["id"])] = lbl
        buckets.setdefault(lbl, []).append(ch)

    multi_labels = {lbl for lbl, items in buckets.items() if len(items) >= 2}
    singletons = [ch for ch in direct_screens if label_of[str(ch["id"])] not in multi_labels]
    group_other = bool(multi_labels) and len(singletons) >= 6
    other_merged_into_multi = group_other and ("其他" in multi_labels)

    new_children: List[Dict[str, Any]] = []
    emitted_cats: Set[str] = set()
    other_emitted = False

    def _emit_other() -> None:
        nonlocal other_emitted
        if not other_emitted and singletons and not other_merged_into_multi:
            other_emitted = True
            new_children.append({
                "id": f"cat:{group_id}:其他",
                "title": "其他",
                "kind": "category",
                "via": None,
                "children": list(singletons),
            })

    for ch in children:
        if ch.get("kind") != "screen":
            new_children.append(ch)
            continue
        lbl = label_of[str(ch["id"])]
        if lbl in multi_labels:
            if lbl not in emitted_cats:
                emitted_cats.add(lbl)
                items = list(buckets[lbl])
                if other_merged_into_multi and lbl == "其他":
                    items.extend(singletons)
                new_children.append({
                    "id": f"cat:{group_id}:{lbl}",
                    "title": lbl,
                    "kind": "category",
                    "via": None,
                    "children": items,
                })
        elif group_other:
            continue
        else:
            new_children.append(ch)

    if group_other:
        _emit_other()

    group["children"] = new_children


def _apply_ia_clustering(root: Dict[str, Any]) -> None:
    """Cluster direct screen children of large groups (tab, global, or root) into category groups."""
    for group in root.get("children") or []:
        if group.get("kind") in ("tab", "global"):
            _cluster_group_children(group)
    _cluster_group_children(root)


# --------------------------------------------------------------------------- image inspection

def image_dimensions(path: Path) -> Optional[Tuple[int, int]]:
    """Read (width, height) from PNG/JPEG headers without mandatory deps, falling back to Pillow."""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
            if len(head) >= 24 and head[:8] == _PNG_SIG and head[12:16] == b"IHDR":
                w, h = struct.unpack(">II", head[16:24])
                return int(w), int(h)
            if head[:2] == b"\xff\xd8":
                f.seek(2)
                while True:
                    marker_bytes = f.read(2)
                    if len(marker_bytes) < 2:
                        break
                    while marker_bytes[0] != 0xFF:
                        marker_bytes = marker_bytes[1:] + f.read(1)
                        if len(marker_bytes) < 2:
                            break
                    if len(marker_bytes) < 2:
                        break
                    marker = marker_bytes[1]
                    while marker == 0xFF:
                        nxt = f.read(1)
                        if not nxt:
                            marker = 0
                            break
                        marker = nxt[0]
                    if marker in (0xD8, 0xD9, 0x00) or (0xD0 <= marker <= 0xD7):
                        continue
                    seg_len_bytes = f.read(2)
                    if len(seg_len_bytes) < 2:
                        break
                    seg_len = struct.unpack(">H", seg_len_bytes)[0]
                    if marker in _SOF_MARKERS and seg_len >= 7:
                        sof = f.read(5)
                        if len(sof) == 5:
                            h, w = struct.unpack(">HH", sof[1:5])
                            return int(w), int(h)
                        break
                    if seg_len < 2:
                        break
                    f.seek(seg_len - 2, os.SEEK_CUR)
    except OSError:
        pass

    try:
        from PIL import Image
        with Image.open(path) as im:
            return int(im.size[0]), int(im.size[1])
    except Exception:
        return None


def is_long_image(path: Optional[Path], threshold: float = LONG_ASPECT_RATIO) -> bool:
    if not path or not path.is_file():
        return False
    dims = image_dimensions(path)
    if not dims:
        return False
    w, h = dims
    return w > 0 and (h / w) > threshold


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def images_differ(path_a: Path, path_b: Path) -> bool:
    """Return True if two screenshots differ meaningfully.

    Checks byte hash first; if different and Pillow is available, reuses
    ``board._screen_pixel_diff`` (which masks out the top iOS status bar).
    """
    try:
        if path_a.resolve() == path_b.resolve():
            return False
    except OSError:
        pass
    try:
        if path_a.stat().st_size == path_b.stat().st_size and _sha256_file(path_a) == _sha256_file(path_b):
            return False
    except OSError:
        return True

    diff = _board._screen_pixel_diff(str(path_a), str(path_b))
    if diff is not None:
        return diff >= _board.UNCHANGED_DIFF_THRESHOLD
    return True


# --------------------------------------------------------------------------- placeholders (.meta/map.json)

def _map_meta_path(directory: Path) -> Path:
    return directory / ".meta" / "map.json"


def load_map_meta(directory: Path) -> Dict[str, Any]:
    path = _map_meta_path(directory)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                phs = raw.get("placeholders")
                if isinstance(phs, list):
                    return {"placeholders": [dict(p) for p in phs if isinstance(p, dict) and p.get("id")]}
        except (OSError, json.JSONDecodeError):
            pass
    return {"placeholders": []}


def save_map_meta(directory: Path, placeholders: List[Dict[str, Any]]) -> Dict[str, Any]:
    payload = {"placeholders": placeholders}
    _atomic_write_json(_map_meta_path(directory), payload)
    return payload


def create_placeholder(
    directory: Path,
    parent: str = "app",
    title: str = "",
    note: str = "",
) -> Dict[str, Any]:
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("title is required")
    clean_parent = str(parent or "").strip() or "app"
    clean_note = str(note or "")
    meta = load_map_meta(directory)
    existing_ids = {str(p.get("id")) for p in meta["placeholders"]}
    ph_id = f"ph-{uuid.uuid4().hex[:8]}"
    while ph_id in existing_ids:
        ph_id = f"ph-{uuid.uuid4().hex[:8]}"
    record = {
        "id": ph_id,
        "parent": clean_parent,
        "title": clean_title,
        "note": clean_note,
        "created": _iso_now(),
    }
    meta["placeholders"].append(record)
    save_map_meta(directory, meta["placeholders"])
    return record


def _would_cycle(placeholders: List[Dict[str, Any]], ph_id: str, new_parent: str) -> bool:
    if new_parent == ph_id:
        return True
    parent_map = {str(p.get("id")): str(p.get("parent") or "app") for p in placeholders}
    cur = new_parent
    seen = {ph_id}
    while cur and cur != "app":
        if cur in seen:
            return True
        seen.add(cur)
        cur = parent_map.get(cur, "")
    return False


def update_placeholder(
    directory: Path,
    ph_id: str,
    title: Optional[str] = None,
    note: Optional[str] = None,
    parent: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    meta = load_map_meta(directory)
    phs = meta["placeholders"]
    target = next((p for p in phs if str(p.get("id")) == ph_id), None)
    if target is None:
        return None
    if title is not None:
        clean_title = str(title).strip()
        if not clean_title:
            raise ValueError("title cannot be empty")
        target["title"] = clean_title
    if note is not None:
        target["note"] = str(note)
    if parent is not None:
        clean_parent = str(parent).strip() or "app"
        if _would_cycle(phs, ph_id, clean_parent):
            raise ValueError("parent cycle detected")
        target["parent"] = clean_parent
    save_map_meta(directory, phs)
    return dict(target)


def delete_placeholder(directory: Path, ph_id: str) -> bool:
    meta = load_map_meta(directory)
    phs = meta["placeholders"]
    target = next((p for p in phs if str(p.get("id")) == ph_id), None)
    if target is None:
        return False
    fallback_parent = str(target.get("parent") or "app")
    remaining = []
    for p in phs:
        if str(p.get("id")) == ph_id:
            continue
        if str(p.get("parent") or "") == ph_id:
            p = dict(p)
            p["parent"] = fallback_parent
        remaining.append(p)
    save_map_meta(directory, remaining)
    return True


# --------------------------------------------------------------------------- board reading + map payload

def load_flows(directory: Path) -> List[Dict[str, Any]]:
    flows_dir = directory / ".meta" / "flows"
    if not flows_dir.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    for p in sorted(flows_dir.glob("*.json"), key=lambda x: x.name.lower()):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("steps"), list):
                out.append(data)
        except (OSError, json.JSONDecodeError):
            continue
    return out


def load_app_info(directory: Path, fallback_name: str = "") -> Dict[str, Any]:
    app_json = directory / ".meta" / "app.json"
    info: Dict[str, Any] = {"name": "", "bundle": "", "version": ""}
    if app_json.is_file():
        try:
            raw = json.loads(app_json.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                info["name"] = str(raw.get("name") or "")
                info["bundle"] = str(raw.get("bundle") or "")
                info["version"] = str(raw.get("version") or "")
        except (OSError, json.JSONDecodeError):
            pass
    if not info["name"]:
        info["name"] = fallback_name or directory.name or "App"
    return info


def list_map_rounds(directory: Path, appearance: str = "dark") -> List[Dict[str, Any]]:
    """Build ordered rounds list reusing reviewboard's before/after/versions helpers."""
    from . import reviewboard as _rb

    app_mode = "light" if appearance == "light" else "dark"
    versions = _rb.load_versions(directory)
    rounds: List[Dict[str, Any]] = []

    before_imgs = _rb.list_before_images(directory, app_mode)
    if before_imgs:
        base_dir = (directory / "light") if app_mode == "light" else directory
        img_prefix = "/images/light" if app_mode == "light" else "/images"
        entries: Dict[str, Dict[str, Any]] = {}
        for fname in before_imgs:
            stem = Path(fname).stem
            entries.setdefault(stem, {
                "filename": fname,
                "path": base_dir / fname,
                "rel_url": f"{img_prefix}/{urllib.parse.quote(fname)}",
            })
        rounds.append({
            "id": "before",
            "label": versions.get("before") or "改前",
            "images": entries,
            "filenames": before_imgs,
        })

    for r in _rb.list_rounds(directory, app_mode):
        build = str(r.get("build") or "")
        imgs = list(r.get("images") or [])
        if not imgs:
            continue
        if build:
            rid = build
            label = (versions.get("rounds") or {}).get(build) or build
            r_dir = (directory / "after" / "light" / build) if app_mode == "light" else (directory / "after" / build)
            url_base = (
                f"/after/light/{urllib.parse.quote(build)}"
                if app_mode == "light"
                else f"/after/{urllib.parse.quote(build)}"
            )
        else:
            rid = "after"
            label = versions.get("after") or "改后"
            r_dir = (directory / "after" / "light") if app_mode == "light" else (directory / "after")
            url_base = "/after/light" if app_mode == "light" else "/after"
        entries = {}
        for fname in imgs:
            stem = Path(fname).stem
            entries.setdefault(stem, {
                "filename": fname,
                "path": r_dir / fname,
                "rel_url": f"{url_base}/{urllib.parse.quote(fname)}",
            })
        rounds.append({
            "id": rid,
            "label": label,
            "images": entries,
            "filenames": imgs,
        })

    # ``board.copy_shots`` skips copying screens whose pixels did not change
    # versus the latest existing shot (any earlier round, including the
    # baseline). A screen absent from a round therefore means "unchanged",
    # not "removed": carry earlier entries forward so each round's image map
    # is the effective full set of screens as of that round.
    carried: Dict[str, Dict[str, Any]] = {}
    for r in rounds:
        own = r["images"]
        effective = {k: dict(v, inherited=True) for k, v in carried.items() if k not in own}
        effective.update(own)
        r["images"] = effective
        carried = effective

    return rounds


def _flat_tree_from_rounds(rounds: List[Dict[str, Any]], app_title: str) -> Dict[str, Any]:
    from . import reviewboard as _rb

    all_names = set()
    for r in rounds:
        all_names.update(r.get("filenames") or [])
    children: List[Dict[str, Any]] = []
    used_ids = {"app"}
    for fname in sorted(all_names, key=_rb.natural_key):
        stem = Path(fname).stem
        nid = stem if stem not in used_ids else fname
        used_ids.add(nid)
        children.append({
            "id": nid,
            "title": stem,
            "kind": "screen",
            "via": None,
            "children": [],
        })
    return {
        "id": "app",
        "title": app_title or "App",
        "via": None,
        "children": children,
    }


_STATUS_KEYS = ("added", "changed", "removed", "same", "missing")


def _summarize_descendants(children: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = {k: 0 for k in _STATUS_KEYS}

    def _walk(nodes: List[Dict[str, Any]]) -> None:
        for n in nodes:
            st = n.get("status")
            if st in counts:
                counts[st] += 1
            _walk(n.get("children") or [])

    _walk(children)
    return counts


def _first_descendant_images(children: List[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    for ch in children:
        if ch.get("kind") == "screen" and (ch.get("imgB") or ch.get("imgA")):
            return ch.get("imgA"), ch.get("imgB")
        sub_a, sub_b = _first_descendant_images(ch.get("children") or [])
        if sub_a or sub_b:
            return sub_a, sub_b
    return None, None


def _annotate_tree(
    node: Dict[str, Any],
    imgs_a: Dict[str, Dict[str, Any]],
    imgs_b: Dict[str, Dict[str, Any]],
    url_prefix: str,
) -> Dict[str, Any]:
    nid = str(node["id"])
    kind = str(node.get("kind") or "screen")
    children = [_annotate_tree(ch, imgs_a, imgs_b, url_prefix) for ch in node.get("children") or []]

    if kind in _GROUP_KINDS:
        img_a, img_b = _first_descendant_images(children)
        return {
            "id": nid,
            "title": node.get("title") or nid,
            "via": node.get("via"),
            "kind": kind,
            "status": "group",
            "long": False,
            "imgA": img_a,
            "imgB": img_b,
            "placeholder": None,
            "summary": _summarize_descendants(children),
            "children": children,
        }

    ea = imgs_a.get(nid)
    eb = imgs_b.get(nid)

    if ea and eb:
        status = "changed" if images_differ(ea["path"], eb["path"]) else "same"
    elif eb:
        status = "added"
    elif ea:
        status = "removed"
    else:
        status = "missing"

    long_flag = is_long_image(eb["path"] if eb else (ea["path"] if ea else None))
    return {
        "id": nid,
        "title": node.get("title") or nid,
        "via": node.get("via"),
        "kind": kind,
        "status": status,
        "long": long_flag,
        "imgA": f"{url_prefix}{ea['rel_url']}" if ea else None,
        "imgB": f"{url_prefix}{eb['rel_url']}" if eb else None,
        "placeholder": None,
        "children": children,
    }


def _collect_nodes_by_id(node: Dict[str, Any], acc: Dict[str, Dict[str, Any]]) -> None:
    acc[str(node["id"])] = node
    for ch in node.get("children") or []:
        _collect_nodes_by_id(ch, acc)


def _attach_placeholders(root: Dict[str, Any], placeholders: List[Dict[str, Any]]) -> None:
    if not placeholders:
        return
    nodes_by_id: Dict[str, Dict[str, Any]] = {}
    _collect_nodes_by_id(root, nodes_by_id)

    ph_nodes: List[Tuple[str, Dict[str, Any]]] = []
    for ph in placeholders:
        pid = str(ph.get("id") or "").strip()
        if not pid or pid in nodes_by_id:
            continue
        pnode: Dict[str, Any] = {
            "id": pid,
            "title": str(ph.get("title") or pid),
            "via": None,
            "kind": "placeholder",
            "status": "placeholder",
            "long": False,
            "imgA": None,
            "imgB": None,
            "placeholder": {
                "note": str(ph.get("note") or ""),
                "created": str(ph.get("created") or ""),
            },
            "children": [],
        }
        nodes_by_id[pid] = pnode
        ph_nodes.append((str(ph.get("parent") or "app"), pnode))

    for parent_id, pnode in ph_nodes:
        target_parent = nodes_by_id.get(parent_id)
        if target_parent is None or target_parent["id"] == pnode["id"]:
            target_parent = root
        target_parent["children"].append(pnode)


def load_map_tree(directory: Path) -> Optional[Dict[str, Any]]:
    """Load an explicit curated IA tree from ``<board>/.meta/map-tree.json`` if valid."""
    path = directory / ".meta" / "map-tree.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(raw, dict) and isinstance(raw.get("children"), list):
        return raw
    return None


def _build_tree_from_map_spec(
    spec: Dict[str, Any],
    app_title: str,
    flow_nodes: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """Construct a raw navigation tree from ``map-tree.json``, inheriting flow titles/via."""

    def _convert(raw: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        nid = str(raw.get("id") or "").strip()
        if not nid:
            return None
        raw_kind = str(raw.get("kind") or "").strip()
        kind = raw_kind if raw_kind in _GROUP_KINDS else "screen"
        flow_match = flow_nodes.get(nid)

        raw_title = raw.get("title")
        if isinstance(raw_title, str) and raw_title.strip():
            title = raw_title.strip()
        elif flow_match and isinstance(flow_match.get("title"), str) and flow_match["title"].strip():
            title = flow_match["title"].strip()
        else:
            title = nid

        if "via" in raw:
            via = raw.get("via")
        elif flow_match is not None:
            via = flow_match.get("via")
        else:
            via = None

        children: List[Dict[str, Any]] = []
        raw_children = raw.get("children")
        if isinstance(raw_children, list):
            for ch in raw_children:
                converted = _convert(ch)
                if converted is not None:
                    children.append(converted)

        return {
            "id": nid,
            "title": title,
            "kind": kind,
            "via": via,
            "children": children,
        }

    children: List[Dict[str, Any]] = []
    for ch in spec.get("children") or []:
        converted = _convert(ch)
        if converted is not None:
            children.append(converted)

    return {
        "id": "app",
        "title": app_title or "App",
        "via": None,
        "children": children,
    }


def _append_unlinked_group(
    raw_tree: Dict[str, Any],
    all_board_images: Dict[str, str],
    title: str,
    flow_nodes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> None:
    from . import reviewboard as _rb

    raw_nodes: Dict[str, Dict[str, Any]] = {}
    _collect_nodes_by_id(raw_tree, raw_nodes)
    referenced_ids = {
        nid for nid, n in raw_nodes.items()
        if n.get("kind") == "screen"
    }
    unlinked_items = [
        (stem, fname)
        for stem, fname in all_board_images.items()
        if stem not in referenced_ids
    ]
    if not unlinked_items:
        return
    unlinked_items.sort(key=lambda pair: _rb.natural_key(pair[1]))
    f_nodes = flow_nodes or {}
    unlinked_children = [
        {
            "id": stem,
            "title": (
                f_nodes[stem]["title"]
                if stem in f_nodes and isinstance(f_nodes[stem].get("title"), str) and f_nodes[stem]["title"].strip()
                else stem
            ),
            "kind": "screen",
            "via": f_nodes[stem].get("via") if stem in f_nodes else None,
            "children": [],
        }
        for stem, _ in unlinked_items
    ]
    existing = next(
        (ch for ch in raw_tree["children"] if ch.get("id") == "unlinked" and ch.get("kind") == "unlinked"),
        None,
    )
    if existing is not None:
        existing["children"].extend(unlinked_children)
    else:
        raw_tree["children"].append({
            "id": "unlinked",
            "title": title,
            "kind": "unlinked",
            "via": None,
            "children": unlinked_children,
        })


def build_map_payload(
    directory: Path,
    a: Optional[str] = None,
    b: Optional[str] = None,
    appearance: str = "dark",
    board_name: str = "",
    url_prefix: str = "",
    mode: str = "ia",
) -> Dict[str, Any]:
    resolved_mode = "flow" if mode == "flow" else "ia"
    app_info = load_app_info(directory, fallback_name=board_name or directory.name)
    icon_file = directory / ".meta" / "appicon.png"
    icon_url = f"{url_prefix}/api/map/icon" if icon_file.is_file() else None
    app_obj = {
        "name": app_info["name"],
        "bundle": app_info["bundle"],
        "icon": icon_url,
    }
    if app_info.get("version"):
        app_obj["version"] = app_info["version"]

    rounds = list_map_rounds(directory, appearance=appearance)
    round_by_id = {r["id"]: r for r in rounds}

    sel_b = b if b else (rounds[-1]["id"] if rounds else None)
    if a == "__none__":
        sel_a = None
    elif a:
        sel_a = a
    elif len(rounds) >= 2:
        sel_a = rounds[-2]["id"]
    elif len(rounds) == 1:
        sel_a = rounds[0]["id"]
    else:
        sel_a = None

    imgs_a = round_by_id.get(sel_a, {}).get("images", {}) if sel_a else {}
    imgs_b = round_by_id.get(sel_b, {}).get("images", {}) if sel_b else {}

    all_board_images: Dict[str, str] = {}
    for r in rounds:
        for stem, info in (r.get("images") or {}).items():
            all_board_images.setdefault(stem, info["filename"])
    known_images = set(all_board_images.keys())

    flows = load_flows(directory)
    ax_hints = load_ax_hints(directory, appearance=appearance) if flows else None
    map_spec = load_map_tree(directory) if resolved_mode == "ia" else None

    if map_spec is not None:
        flow_nodes: Dict[str, Dict[str, Any]] = {}
        if flows:
            flow_tree = build_tree(flows, app_title=app_info["name"], known_images=known_images, ax_hints=ax_hints)
            _collect_nodes_by_id(flow_tree, flow_nodes)
        raw_tree = _build_tree_from_map_spec(map_spec, app_title=app_info["name"], flow_nodes=flow_nodes)
        _append_unlinked_group(raw_tree, all_board_images, title="未归入分类", flow_nodes=flow_nodes)
    elif flows:
        raw_tree = build_tree(flows, app_title=app_info["name"], known_images=known_images, ax_hints=ax_hints)
        if resolved_mode == "ia":
            _apply_ia_clustering(raw_tree)
        _append_unlinked_group(raw_tree, all_board_images, title="未归入流程")
    else:
        raw_tree = _flat_tree_from_rounds(rounds, app_title=app_info["name"])
        if resolved_mode == "ia":
            _apply_ia_clustering(raw_tree)

    annotated_children = [
        _annotate_tree(ch, imgs_a, imgs_b, url_prefix=url_prefix)
        for ch in raw_tree.get("children") or []
    ]
    root: Dict[str, Any] = {
        "id": "app",
        "title": app_info["name"],
        "children": annotated_children,
    }

    placeholders = load_map_meta(directory).get("placeholders", [])
    _attach_placeholders(root, placeholders)

    summary = _summarize_descendants(root["children"])
    stats = {
        "nodes": sum(summary.values()),
        "missing": summary["missing"],
        "changed": summary["changed"],
        "added": summary["added"],
        "removed": summary["removed"],
        "same": summary["same"],
    }

    return {
        "app": app_obj,
        "mode": resolved_mode,
        "rounds": [{"id": r["id"], "label": r["label"]} for r in rounds],
        "a": sel_a,
        "b": sel_b,
        "stats": stats,
        "root": root,
    }


# --------------------------------------------------------------------------- CLI hand-off (.meta/flows, appicon, app.json)

def _find_app_bundle_dir(udid: str, bundle_id: str, app_path: str, version: Optional[Dict[str, Any]]) -> str:
    if version and version.get("source") and os.path.isfile(version["source"]):
        return os.path.dirname(version["source"])
    if app_path and os.path.isdir(app_path):
        return app_path
    if udid and bundle_id:
        try:
            r = _device.run(["xcrun", "simctl", "get_app_container", udid, bundle_id, "app"], timeout=30)
            if r.returncode == 0 and (r.stdout or "").strip():
                cand = r.stdout.strip()
                if os.path.isdir(cand):
                    return cand
        except Exception:
            pass
    return ""


def _icon_prefixes_from_plist(info: Dict[str, Any]) -> List[str]:
    prefixes: List[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str) and val.strip():
            base = os.path.splitext(val.strip())[0]
            if base not in prefixes:
                prefixes.append(base)
        elif isinstance(val, list):
            for item in val:
                _add(item)

    for key in ("CFBundleIcons", "CFBundleIcons~ipad"):
        icons = info.get(key)
        if isinstance(icons, dict):
            primary = icons.get("CFBundlePrimaryIcon")
            if isinstance(primary, dict):
                _add(primary.get("CFBundleIconFiles"))
                _add(primary.get("CFBundleIconName"))
    _add(info.get("CFBundleIconFiles"))
    _add(info.get("CFBundleIconFile"))
    if "AppIcon" not in prefixes:
        prefixes.append("AppIcon")
    return prefixes


def _extract_app_meta_and_icon(
    meta_dir: Path,
    udid: str = "",
    bundle_id: str = "",
    app_path: str = "",
    version: Optional[Dict[str, Any]] = None,
) -> None:
    app_dir = _find_app_bundle_dir(udid, bundle_id, app_path, version)
    info: Dict[str, Any] = {}
    if app_dir:
        plist_path = Path(app_dir) / "Info.plist"
        if plist_path.is_file():
            try:
                with open(plist_path, "rb") as f:
                    loaded = plistlib.load(f)
                if isinstance(loaded, dict):
                    info = loaded
            except Exception:
                pass

    existing = {}
    app_json = meta_dir / "app.json"
    if app_json.is_file():
        try:
            loaded_json = json.loads(app_json.read_text(encoding="utf-8"))
            if isinstance(loaded_json, dict):
                existing = loaded_json
        except Exception:
            pass

    name = str(
        info.get("CFBundleDisplayName")
        or info.get("CFBundleName")
        or info.get("CFBundleExecutable")
        or existing.get("name")
        or ""
    ).strip()
    bundle = str(info.get("CFBundleIdentifier") or bundle_id or existing.get("bundle") or "").strip()
    short = str(info.get("CFBundleShortVersionString") or "").strip()
    build = str(info.get("CFBundleVersion") or "").strip()
    ver_label = str(
        (version or {}).get("label")
        or (f"{short} ({build})" if short and build else (short or build))
        or existing.get("version")
        or ""
    ).strip()
    if name or bundle or ver_label:
        _atomic_write_json(app_json, {"name": name, "bundle": bundle, "version": ver_label})

    if app_dir and os.path.isdir(app_dir):
        prefixes = _icon_prefixes_from_plist(info)
        pngs = [
            p for p in Path(app_dir).iterdir()
            if p.is_file() and p.suffix.lower() == ".png"
        ]
        matched = [
            p for p in pngs
            if any(p.name.lower().startswith(pref.lower()) for pref in prefixes)
        ]
        if not matched:
            matched = [p for p in pngs if p.name.lower().startswith("appicon")]
        if matched:
            def _score(p: Path) -> Tuple[int, int]:
                dims = image_dimensions(p)
                area = (dims[0] * dims[1]) if dims else 0
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                return (area, size)

            best = max(matched, key=_score)
            meta_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".appicon-", suffix=".png", dir=str(meta_dir))
            os.close(fd)
            try:
                shutil.copy2(best, tmp_name)
                os.replace(tmp_name, meta_dir / "appicon.png")
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)


def sync_board_meta(
    board_dir: str,
    flow: Any = None,
    udid: str = "",
    bundle_id: str = "",
    app_path: str = "",
    version: Optional[Dict[str, Any]] = None,
) -> None:
    """Best-effort copy of flow JSON, app metadata, and AppIcon into <board>/.meta/."""
    meta_dir = Path(board_dir) / ".meta"
    if flow is not None:
        try:
            flows_dir = meta_dir / "flows"
            flows_dir.mkdir(parents=True, exist_ok=True)
            flow_name = str(getattr(flow, "name", "") or "flow")
            safe_name = re.sub(r'[\\/:*?"<>|]+', "_", flow_name).strip() or "flow"
            dst = flows_dir / f"{safe_name}.json"
            src_path = str(getattr(flow, "path", "") or "")
            if src_path and os.path.isfile(src_path):
                shutil.copy2(src_path, dst)
            elif isinstance(getattr(flow, "raw", None), dict):
                _atomic_write_json(dst, flow.raw)
        except Exception:
            pass

        try:
            src_path = str(getattr(flow, "path", "") or "")
            if src_path:
                flow_file = Path(src_path)
                for map_cand in (flow_file.parent / "map.json", flow_file.parent.parent / "map.json"):
                    if map_cand.is_file():
                        meta_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(map_cand, meta_dir / "map-tree.json")
                        break
        except Exception:
            pass

    try:
        _extract_app_meta_and_icon(
            meta_dir,
            udid=udid,
            bundle_id=bundle_id,
            app_path=app_path,
            version=version,
        )
    except Exception:
        pass
