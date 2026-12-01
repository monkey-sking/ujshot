"""Thin wrappers over `xcrun simctl` and `axe`. No policy here — just commands.

Every function raises ``ToolError`` with an actionable message when the
underlying tool is missing or the device is gone, so callers can decide whether
to degrade or abort.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from .types import Device

MANAGED_SIM_PREFIX = "ujshot · "


class ToolError(RuntimeError):
    pass


def run(args, timeout=240):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"timeout after {timeout}s")
    except FileNotFoundError as exc:
        raise ToolError(f"找不到命令：{args[0]}（{exc}）") from exc


def _executable_path(candidate: str) -> Optional[str]:
    if not candidate:
        return None
    expanded = os.path.expanduser(candidate)
    if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
        return expanded
    return shutil.which(candidate)


def find_axe() -> Optional[str]:
    """Locate the AXe binary cleanly without raising when absent."""
    for env_key in ("UJSHOT_AXE", "FIXKIT_AXE"):
        env_val = os.environ.get(env_key, "").strip()
        hit = _executable_path(env_val)
        if hit:
            return hit

    found = shutil.which("axe")
    if found:
        return found

    for guess in ("/opt/homebrew/bin/axe", "/usr/local/bin/axe"):
        if os.path.isfile(guess) and os.access(guess, os.X_OK):
            return guess

    npx_cache = Path.home() / ".npm" / "_npx"
    if npx_cache.is_dir():
        candidates = []
        try:
            for folder in npx_cache.iterdir():
                bundled = folder / "node_modules" / "xcodebuildmcp" / "bundled" / "axe"
                if bundled.is_file() and os.access(bundled, os.X_OK):
                    try:
                        candidates.append((bundled.stat().st_mtime, str(bundled)))
                    except OSError:
                        pass
        except OSError:
            pass
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0][1]

    return None


def which_axe() -> str:
    found = find_axe()
    if found:
        return found
    raise ToolError(
        "找不到 axe。装法：brew install cameroncooke/axe/axe\n"
        "  或者 `axe init` 后按提示安装。没有 axe 就无法读取 AX 树，只剩坐标点击。"
    )


def require_xcrun() -> None:
    if not shutil.which("xcrun"):
        raise ToolError("找不到 xcrun：需要安装 Xcode 命令行工具（xcode-select --install）。")


# --------------------------------------------------------------------------- 设备

def list_devices() -> list:
    require_xcrun()
    r = run(["xcrun", "simctl", "list", "devices", "available", "-j"])
    if r.returncode != 0:
        raise ToolError("读不到模拟器列表（CoreSimulatorService 不可用？先打开一次 Simulator.app）")
    try:
        data = json.loads(r.stdout)["devices"]
    except Exception as exc:
        raise ToolError(f"模拟器列表解析失败：{exc}") from exc
    rows = []
    for runtime, devices in data.items():
        for d in devices:
            if d.get("isAvailable") is False:
                continue
            rows.append(Device(
                name=d.get("name", ""),
                udid=d["udid"],
                state=d.get("state", "Shutdown"),
                runtime=runtime.split(".")[-1] if runtime else "",
            ))
    return rows


def resolve_device(target: str) -> str:
    """Device name or UDID → UDID. Duplicate names prefer the booted one."""
    if not target:
        raise ToolError("没有指定设备，也没在 ujshot.toml 里配置 device.name")
    if re.fullmatch(r"[0-9A-Fa-f][0-9A-Fa-f-]{30,}", target):
        return target
    rows = list_devices()
    matches = [d for d in rows if d.name == target]
    if not matches:
        names = sorted({d.name for d in rows})
        raise ToolError(f"找不到模拟器「{target}」。可用：{', '.join(names) or '（无）'}")
    booted = [d for d in matches if d.state == "Booted"]
    return (booted or matches)[0].udid


def _dev_field(d, key: str, default: str = "") -> str:
    if isinstance(d, dict):
        return str(d.get(key, default) or default)
    return str(getattr(d, key, default) or default)


def is_managed_name(name: str) -> bool:
    """True iff `name` carries the ujshot-managed simulator prefix."""
    return isinstance(name, str) and name.startswith(MANAGED_SIM_PREFIX)


def list_managed_simulators() -> list[dict]:
    """Return only simulators whose name starts with ``MANAGED_SIM_PREFIX``."""
    out: list[dict] = []
    for d in list_devices():
        name = _dev_field(d, "name")
        if is_managed_name(name):
            out.append({
                "udid": _dev_field(d, "udid"),
                "name": name,
                "state": _dev_field(d, "state", "Shutdown"),
                "runtime": _dev_field(d, "runtime"),
            })
    return out


def _version_tuple(text: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums) if nums else (0,)


def find_device_type_and_runtime(base_model: str) -> tuple[str, str]:
    """Resolve `(devicetype_id, runtime_id)` for `base_model` using available iOS runtimes."""
    require_xcrun()
    model = (base_model or "").strip()
    if is_managed_name(model):
        model = model[len(MANAGED_SIM_PREFIX):].strip()
    if not model:
        raise ToolError("没有指定基础设备型号（例如 \"iPhone 18 Pro Max\"）")

    dt_res = run(["xcrun", "simctl", "list", "devicetypes", "-j"])
    rt_res = run(["xcrun", "simctl", "list", "runtimes", "-j"])

    devicetype_id = ""
    if dt_res.returncode == 0 and (dt_res.stdout or "").strip():
        try:
            dts = json.loads(dt_res.stdout).get("devicetypes", [])
        except Exception as exc:
            raise ToolError(f"解析 devicetypes 失败：{exc}") from exc
        low = model.lower()
        for dt in dts:
            if dt.get("name") == model:
                devicetype_id = dt.get("identifier", "")
                break
        if not devicetype_id:
            for dt in dts:
                if (dt.get("name") or "").lower() == low:
                    devicetype_id = dt.get("identifier", "")
                    break
        if not devicetype_id:
            for dt in dts:
                ident = dt.get("identifier") or ""
                if ident == model or ident.lower() == low:
                    devicetype_id = ident
                    break

    runtime_id = ""
    if rt_res.returncode == 0 and (rt_res.stdout or "").strip():
        try:
            rts = json.loads(rt_res.stdout).get("runtimes", [])
        except Exception as exc:
            raise ToolError(f"解析 runtimes 失败：{exc}") from exc
        ios_rts = [
            r for r in rts
            if r.get("isAvailable") is True and "iOS" in (r.get("identifier") or "")
        ]
        if devicetype_id and ios_rts:
            compat = [
                r for r in ios_rts
                if not r.get("supportedDeviceTypes")
                or any(sd.get("identifier") == devicetype_id for sd in r.get("supportedDeviceTypes", []))
            ]
            if compat:
                ios_rts = compat
        if ios_rts:
            ios_rts.sort(
                key=lambda r: (
                    _version_tuple(r.get("version") or r.get("identifier") or ""),
                    not r.get("supportedDeviceTypes"),
                    len(r.get("supportedDeviceTypes") or []),
                ),
                reverse=True,
            )
            runtime_id = ios_rts[0].get("identifier", "")

    if not runtime_id or not devicetype_id:
        try:
            existing = list_devices()
        except ToolError:
            existing = []
        low = model.lower()
        for d in existing:
            d_name = _dev_field(d, "name")
            d_rt = _dev_field(d, "runtime")
            if d_name.lower() == low and "ios" in d_rt.lower():
                if not runtime_id and d_rt:
                    runtime_id = (
                        d_rt
                        if d_rt.startswith("com.apple.CoreSimulator.SimRuntime.")
                        else f"com.apple.CoreSimulator.SimRuntime.{d_rt}"
                    )
                if not devicetype_id:
                    slug = re.sub(r"\s+", "-", d_name)
                    devicetype_id = f"com.apple.CoreSimulator.SimDeviceType.{slug}"
                break

    if not devicetype_id:
        raise ToolError(f"找不到设备型号「{model}」对应的 SimDeviceType")
    if not runtime_id:
        raise ToolError(f"找不到可用的 iOS Simulator Runtime（型号：{model}）")
    return devicetype_id, runtime_id


def ensure_managed_simulator(base_model: str) -> tuple[str, bool]:
    """Reuse an existing `ujshot · <base_model>` simulator or create one.

    Returns ``(udid, created)``.
    """
    raw = (base_model or "").strip()
    if not raw:
        raise ToolError("没有指定设备型号，无法创建托管模拟器")
    target_name = raw if is_managed_name(raw) else f"{MANAGED_SIM_PREFIX}{raw}"

    matches = []
    for d in list_devices():
        if _dev_field(d, "name") != target_name:
            continue
        rt = _dev_field(d, "runtime")
        if rt and "ios" not in rt.lower():
            continue
        matches.append(d)

    if matches:
        booted = [d for d in matches if _dev_field(d, "state") == "Booted"]
        chosen = (booted or matches)[0]
        return _dev_field(chosen, "udid"), False

    devicetype_id, runtime_id = find_device_type_and_runtime(target_name)
    r = run(["xcrun", "simctl", "create", target_name, devicetype_id, runtime_id], timeout=120)
    new_udid = (r.stdout or "").strip().splitlines()[-1].strip() if (r.stdout or "").strip() else ""
    if r.returncode != 0 or not new_udid:
        err = (r.stderr or r.stdout or "").strip()[-300:]
        raise ToolError(f"创建托管模拟器「{target_name}」失败：{err}")
    return new_udid, True


def shutdown(udid: str) -> bool:
    """Shut down simulator `udid`. Returns True if shut down or already shutdown."""
    require_xcrun()
    r = run(["xcrun", "simctl", "shutdown", udid], timeout=60)
    if r.returncode == 0:
        return True
    err = (r.stderr or "").lower()
    return "already shut down" in err or "current state: shutdown" in err


def delete_device(udid: str) -> bool:
    """Delete a ujshot-managed simulator. Refuses non-managed simulators with ToolError."""
    require_xcrun()
    target = None
    for d in list_devices():
        if _dev_field(d, "udid") == udid:
            target = d
            break
    if target is None:
        raise ToolError(f"找不到模拟器 {udid}，无法确认是否为托管设备，拒绝删除")
    name = _dev_field(target, "name")
    if not is_managed_name(name):
        raise ToolError(f"安全拦截：拒绝删除非 ujshot 托管模拟器「{name}」({udid})")
    r = run(["xcrun", "simctl", "delete", udid], timeout=60)
    return r.returncode == 0


def cleanup_managed_simulators(delete: bool = False) -> list[dict]:
    """Shut down (and optionally delete) ONLY `ujshot · *` managed simulators."""
    summary: list[dict] = []
    for sim in list_managed_simulators():
        udid = sim["udid"]
        name = sim["name"]
        state = sim.get("state", "Shutdown")
        if state == "Booted":
            shutdown(udid)
            action = "shutdown"
        else:
            action = "already_shutdown"
        if delete:
            delete_device(udid)
            action = "deleted"
        summary.append({"udid": udid, "name": name, "action": action})
    return summary


@contextlib.contextmanager
def device_lock(udid: str, timeout: float = 600.0):
    """Acquire an exclusive per-UDID `flock` under `~/.ujshot/locks/<udid>.lock`."""
    lock_dir = Path.home() / ".ujshot" / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe_udid = re.sub(r"[^A-Za-z0-9._-]", "_", udid or "unknown")
    lock_path = lock_dir / f"{safe_udid}.lock"
    f = open(lock_path, "a+", encoding="utf-8")
    fd = f.fileno()
    deadline = time.monotonic() + max(0.0, float(timeout))
    notified = False
    locked = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                now = time.monotonic()
                if now >= deadline:
                    raise ToolError(f"等待模拟器锁超时（{timeout:.1f}s）：{udid}") from exc
                if not notified:
                    warn(f"模拟器 {udid[:8]} 正被其他任务占用，等待锁释放…")
                    notified = True
                time.sleep(min(0.25, max(0.01, deadline - now)))
        yield str(lock_path)
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def ensure_booted(udid: str, headless: bool = False) -> bool:
    """Boot if needed. Returns True when it had to boot.

    When `headless=True`, boots strictly via `simctl boot` + `bootstatus -b`
    without opening Simulator.app GUI.
    """
    r = run(["xcrun", "simctl", "list", "devices", "-j"])
    try:
        for devices in json.loads(r.stdout)["devices"].values():
            for d in devices:
                if d["udid"] == udid and d.get("state") == "Booted":
                    return False
    except Exception:
        pass
    # Both paths use simctl directly; headless=True explicitly avoids opening Simulator.app GUI.
    _ = headless
    run(["xcrun", "simctl", "boot", udid], timeout=180)
    run(["xcrun", "simctl", "bootstatus", udid, "-b"], timeout=300)
    return True


def display_size(axe: str, udid: str, default=(440, 956)):
    r_json = run([axe, "--output", "json", "displays", "--udid", udid], timeout=120)
    if r_json.returncode == 0 and (r_json.stdout or "").strip():
        try:
            data = json.loads(r_json.stdout)
            screen = data.get("data", {}).get("result", {}).get("activeScreen", {})
            w = int(screen.get("width") or 0)
            h = int(screen.get("height") or 0)
            if w > 0 and h > 0:
                return (w, h)
        except Exception:
            pass
    r = run([axe, "displays", "--udid", udid], timeout=120)
    m = re.search(r"(\d+)×(\d+) pt", r.stdout or "")
    return (int(m.group(1)), int(m.group(2))) if m else default


def screenshot(udid: str, path: str) -> bool:
    """simctl, not `axe screenshot`: axe occasionally returns a stale frame."""
    if os.path.exists(path):
        os.remove(path)
    r = run(["xcrun", "simctl", "io", udid, "screenshot", path], timeout=180)
    return r.returncode == 0 and os.path.exists(path)


def prepare(udid: str, appearance: str = "dark", freeze_status_bar: bool = True) -> None:
    if appearance in ("dark", "light"):
        run(["xcrun", "simctl", "ui", udid, "appearance", appearance], timeout=60)
    if freeze_status_bar:
        run(["xcrun", "simctl", "status_bar", udid, "override",
             "--time", "9:41", "--batteryState", "charged", "--batteryLevel", "100",
             "--cellularMode", "active", "--cellularBars", "4", "--wifiBars", "3"], timeout=60)


def install(udid: str, app_path: str) -> None:
    if not os.path.isdir(app_path):
        raise ToolError(f"App 路径不存在：{app_path}")
    r = run(["xcrun", "simctl", "install", udid, app_path], timeout=300)
    if r.returncode != 0:
        raise ToolError(f"安装失败：{r.stderr[-500:]}")


def grant_permissions(udid: str, bundle: str) -> None:
    """Best-effort pre-grant all simulator privacy permissions to avoid system prompts."""
    if not bundle:
        return
    run(["xcrun", "simctl", "privacy", udid, "grant", "all", bundle], timeout=60)


def terminate(udid: str, bundle: str) -> None:
    if bundle:
        run(["xcrun", "simctl", "terminate", udid, bundle], timeout=60)


def launch(udid: str, bundle: str, args=None) -> bool:
    if not bundle:
        raise ToolError("没有 bundle id：请在 ujshot.toml 的 [app] bundle_id 或 --bundle 指定")
    r = run(["xcrun", "simctl", "launch", "--terminate-running-process", udid, bundle] + list(args or []), timeout=120)
    return r.returncode == 0


def app_bundle_path(udid: str, bundle: str) -> str:
    """Return the installed `.app` bundle path inside simulator `udid`, or `""`."""
    if not bundle:
        return ""
    r = run(["xcrun", "simctl", "get_app_container", udid, bundle, "app"], timeout=60)
    if r.returncode != 0:
        return ""
    return (r.stdout or "").strip()


def app_container(udid: str, bundle: str) -> str:
    r = run(["xcrun", "simctl", "get_app_container", udid, bundle, "data"], timeout=60)
    if r.returncode != 0:
        raise ToolError(f"取不到 App 数据容器（App 装了吗？）：{r.stderr[-300:]}")
    return r.stdout.strip()


def app_data_container(udid: str, bundle: str) -> str:
    """Return the simulator app's data container directory path."""
    return app_container(udid, bundle)


def app_version(udid: str, bundle: str, app_path: str = "") -> dict:
    """Read the version the *installed* app reports, not the repo's config.

    为什么必须读装上去的那份：构建号是从 project.yml 抄到 Info.plist 的，
    仓库里的数字和模拟器上那个包完全可能不是一回事（"本机改了但没出包"就是这样）。
    截图证据上写的版本，必须以实际跑起来的那份为准。

    Returns {"short": "0.1.0", "build": "237", "label": "0.1.0 (237)", "source": "..."}.
    Missing keys are empty strings, never guessed.
    """
    import plistlib

    plist = ""
    if app_path:
        candidate = os.path.join(app_path, "Info.plist")
        if os.path.exists(candidate):
            plist = candidate
    if not plist and bundle:
        r = run(["xcrun", "simctl", "get_app_container", udid, bundle, "app"], timeout=60)
        if r.returncode == 0 and r.stdout.strip():
            candidate = os.path.join(r.stdout.strip(), "Info.plist")
            if os.path.exists(candidate):
                plist = candidate

    short = build = ""
    if plist:
        try:
            with open(plist, "rb") as f:
                info = plistlib.load(f)
            short = str(info.get("CFBundleShortVersionString", "") or "")
            build = str(info.get("CFBundleVersion", "") or "")
        except Exception:
            pass

    if short and build:
        label = f"{short} ({build})"
    else:
        label = short or build
    return {"short": short, "build": build, "label": label, "source": plist}


# --------------------------------------------------------------------------- 交互

def tap_point(axe: str, udid: str, x: float, y: float, post_delay: float = 0.5) -> bool:
    r = run([axe, "tap", "-x", str(int(x)), "-y", str(int(y)),
             "--udid", udid, "--post-delay", str(post_delay)], timeout=120)
    return r.returncode == 0


def tap_id(axe: str, udid: str, ident: str, post_delay: float = 0.6) -> bool:
    r = run([axe, "tap", "--id", ident, "--udid", udid,
             "--post-delay", str(post_delay)], timeout=120)
    return r.returncode == 0


def swipe(
    axe: str,
    udid: str,
    x1,
    y1,
    x2,
    y2,
    duration: Optional[float] = None,
    delta: Optional[int] = None,
) -> bool:
    cmd = [axe, "swipe", "--start-x", str(int(x1)), "--start-y", str(int(y1)),
           "--end-x", str(int(x2)), "--end-y", str(int(y2)), "--udid", udid]
    if duration is not None:
        cmd.extend(["--duration", str(duration)])
    if delta is not None:
        cmd.extend(["--delta", str(int(delta))])
    r = run(cmd, timeout=120)
    return r.returncode == 0


def type_text(axe: str, udid: str, text: str) -> bool:
    """US keyboard only. Non-ASCII needs the clipboard route (see README)."""
    r = run([axe, "type", text, "--udid", udid], timeout=120)
    return r.returncode == 0


def copy_clipboard(axe: str, udid: str, text: str) -> bool:
    try:
        r = subprocess.run([axe, "clipboard", "copy", "--stdin", "--udid", udid],
                           input=text, capture_output=True, text=True, timeout=60)
        return r.returncode == 0
    except Exception:
        return False


def key_combo(axe: str, udid: str, modifiers, key: int) -> bool:
    r = run([axe, "key-combo", "--modifiers", ",".join(str(m) for m in modifiers),
             "--key", str(key), "--udid", udid], timeout=60)
    return r.returncode == 0


# --------------------------------------------------------------------------- AX 树

def flatten(node, acc=None) -> list:
    acc = acc if acc is not None else []
    if isinstance(node, list):
        for x in node:
            flatten(x, acc)
        return acc
    if not isinstance(node, dict):
        return acc
    acc.append(node)
    for child in node.get("children") or []:
        flatten(child, acc)
    return acc


def ax_tree(axe: str, udid: str, retries: int = 3, timeout: int = 240):
    """Return (raw, nodes). axe sometimes returns only the app root — retry.

    Callers must treat an empty/short tree as "unknown", not "nothing on screen":
    that distinction is why every flow keeps an OCR fallback.
    """
    best = []
    best_raw = None
    attempts = max(1, retries)
    for attempt in range(attempts):
        r = run([axe, "describe-ui", "--udid", udid], timeout=timeout)
        if r.returncode != 0 or not r.stdout.strip():
            if attempt + 1 < attempts:
                time.sleep(0.6)
            continue
        try:
            data = json.loads(r.stdout)
        except Exception:
            if attempt + 1 < attempts:
                time.sleep(0.6)
            continue
        nodes = flatten(data)
        if len(nodes) > len(best):
            best, best_raw = nodes, data
        if len(nodes) > 3:
            return data, nodes
        if attempt + 1 < attempts:
            time.sleep(0.6)
    return best_raw, best


def frame_of(node):
    if not isinstance(node, dict):
        return None
    fr = node.get("frame")
    if isinstance(fr, dict):
        x = fr.get("x")
        y = fr.get("y")
        w = fr.get("width", fr.get("w"))
        h = fr.get("height", fr.get("h"))
        if x is not None and y is not None and w is not None and h is not None:
            try:
                return (float(x), float(y), float(w), float(h))
            except (TypeError, ValueError):
                pass
    raw = node.get("AXFrame") or ""
    if not isinstance(raw, str):
        return None
    nums = re.findall(r"-?\d+\.?\d*", raw)
    if len(nums) != 4:
        return None
    return tuple(float(v) for v in nums)


def find(nodes, ident=None, label=None, contains=None, prefix=None):
    for n in nodes:
        i = n.get("AXUniqueId") or ""
        l = n.get("AXLabel") or ""
        if ident and i == ident:
            return n
        if prefix and i.startswith(prefix):
            return n
        if label and l == label:
            return n
        if contains and contains in l:
            return n
    return None


def warn(msg: str) -> None:
    sys.stderr.write(f"  ! {msg}\n")
