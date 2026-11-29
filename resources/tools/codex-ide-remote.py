"""Inspect and safely reinstall the Codex extension on a remote VS Code server.

The script is intentionally self-contained (stdlib only) so it can be sent to a
server over stdin and executed with ``python3 - check`` or ``python3 - repair``.
It never reads Codex authentication, user storage, process arguments, or raw
process environments, and it never emits raw extension logs.
"""

from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import time
import uuid
from urllib.parse import unquote, urlsplit


PREFIX = "NRT_IDE "
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_LOG_TAIL = 128 * 1024
MAX_LOG_FILES = 6
PROC_ROOT = Path("/proc")
CHANNELS = {
    "stable": ".vscode-server",
    "insiders": ".vscode-server-insiders",
}
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,127}$")
OFFICIAL_CODEX_EXE_RE = re.compile(
    r"^(?:codex|codex-(?:x86_64|aarch64)(?:-unknown)?-linux(?:-(?:gnu|musl))?|"
    r"codex-linux-(?:x64|arm64))$"
)


def _is_within(path, root, strict=True):
    try:
        resolved = path.resolve(strict=strict)
        resolved_root = root.resolve(strict=strict)
        resolved.relative_to(resolved_root)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _safe_existing_file(path, root):
    return path.exists() and path.is_file() and _is_within(path, root, strict=True)


class _LocalAssets(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.references = []

    def handle_starttag(self, tag, attrs):
        wanted = "src" if tag.lower() == "script" else "href" if tag.lower() == "link" else None
        if not wanted:
            return
        for name, value in attrs:
            if name.lower() == wanted and value:
                self.references.append(value)


def _local_reference(value):
    value = value.strip()
    if not value or value.startswith(("#", "//")):
        return None
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return None
    path = unquote(parsed.path).replace("\\", "/")
    if not path:
        return None
    return path.lstrip("/") if path.startswith("/") else path


def _read_limited_text(path, limit):
    with path.open("rb") as stream:
        return stream.read(limit + 1)[:limit].decode("utf-8", errors="replace")


def _main_candidates(package, main):
    raw = str(main or "").strip().replace("\\", "/")
    if not raw:
        return []
    relative = Path(raw)
    if relative.is_absolute() or ".." in relative.parts:
        return []
    candidates = [package / relative]
    if not relative.suffix:
        candidates.append(package / (raw + ".js"))
    return candidates


def inspect_extension(path):
    """Inspect one extension package without running logs, process, or CLI checks."""
    package = Path(path)
    result = {
        "path": str(package),
        "publisher": "",
        "name": "",
        "version": "",
        "main": "",
        "issues": [],
    }
    manifest_path = package / "package.json"
    if not _safe_existing_file(manifest_path, package):
        result["issues"].append("manifest_missing:package.json")
        return result
    try:
        if manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValueError("manifest too large")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest is not an object")
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        result["issues"].append("manifest_invalid:package.json")
        return result

    for key in ("publisher", "name", "version", "main"):
        value = manifest.get(key)
        if isinstance(value, str):
            result[key] = value
    if result["publisher"].lower() != "openai":
        result["issues"].append("manifest_identity_invalid:publisher")
    if result["name"].lower() != "chatgpt":
        result["issues"].append("manifest_identity_invalid:name")
    if not result["version"]:
        result["issues"].append("manifest_field_missing:version")
    if not result["main"]:
        result["issues"].append("manifest_field_missing:main")

    candidates = _main_candidates(package, result["main"])
    entrypoint = next((candidate for candidate in candidates if _safe_existing_file(candidate, package)), None)
    if result["main"] and entrypoint is None:
        display = result["main"].lstrip("./") or "main"
        result["issues"].append("entrypoint_missing:" + display)

    webview = package / "webview"
    main_mentions_index = False
    if entrypoint is not None:
        try:
            source = _read_limited_text(entrypoint, MAX_SOURCE_BYTES).replace("\\", "/")
            main_mentions_index = "webview/index.html" in source
        except OSError:
            result["issues"].append("entrypoint_unreadable:" + str(entrypoint.relative_to(package)))

    webview_present = webview.exists()
    index = webview / "index.html"
    if webview_present or main_mentions_index:
        if not _safe_existing_file(index, package):
            result["issues"].append("webview_index_missing:webview/index.html")
        else:
            try:
                parser = _LocalAssets()
                parser.feed(_read_limited_text(index, MAX_SOURCE_BYTES))
                for reference in parser.references:
                    local = _local_reference(reference)
                    if local is None:
                        continue
                    asset = index.parent / local
                    if not _safe_existing_file(asset, package):
                        result["issues"].append("webview_asset_missing:webview/" + local)
            except (OSError, ValueError):
                result["issues"].append("webview_index_unreadable:webview/index.html")
    return result


def _extension_packages(home, channel):
    server_root = home / CHANNELS[channel]
    extensions_root = server_root / "extensions"
    if not extensions_root.is_dir() or not _is_within(extensions_root, server_root, strict=True):
        return []
    packages = []
    try:
        children = list(extensions_root.iterdir())
    except OSError:
        return []
    for child in children:
        if not child.name.startswith("openai.chatgpt-"):
            continue
        if child.is_symlink() or not child.is_dir() or not _is_within(child, extensions_root, strict=True):
            packages.append({
                "path": str(child), "publisher": "", "name": "", "version": "", "main": "",
                "issues": ["extension_path_unsafe:" + child.name], "channel": channel,
            })
            continue
        item = inspect_extension(child)
        item["channel"] = channel
        packages.append(item)
    packages.sort(key=lambda item: item["path"])
    return packages


def _read_codex_candidate(process, current_uid):
    """Return (classification, record); never reads argv or environment."""
    try:
        uid = process.stat().st_uid
        if uid != current_uid:
            return "skip", None
        comm = (process / "comm").read_text(encoding="utf-8", errors="replace").strip()
        if comm != "codex" and not comm.startswith("codex-"):
            return "skip", None
        stat = (process / "stat").read_text(encoding="utf-8", errors="replace")
        closing = stat.rfind(")")
        fields = stat[closing + 1:].strip().split() if closing >= 0 else []
        if len(fields) <= 19:
            return "unknown", None
        if fields[0] == "Z":
            return "skip", None
        exe = (process / "exe").resolve(strict=True)
        if not exe.is_file() or not OFFICIAL_CODEX_EXE_RE.fullmatch(exe.name):
            return "unknown", None
        return "candidate", {
            "pid": int(process.name),
            "starttime": fields[19],
            "uid": uid,
            "exe": str(exe),
        }
    except FileNotFoundError:
        # A live process can have an unreadable/deleted executable target. Only
        # classify it as gone when the proc directory itself disappeared.
        try:
            return ("unknown", None) if process.exists() else ("gone", None)
        except OSError:
            return "unknown", None
    except (OSError, RuntimeError, ValueError):
        return "unknown", None


def _scan_codex_processes(proc_root=PROC_ROOT):
    if not hasattr(os, "getuid"):
        return {"status": "unknown", "count": None, "records": [], "stop_safe": False}
    try:
        entries = list(Path(proc_root).iterdir())
    except OSError:
        return {"status": "unknown", "count": None, "records": [], "stop_safe": False}
    records = []
    uncertain = False
    current_uid = os.getuid()
    for process in entries:
        if not process.name.isdigit():
            continue
        classification, record = _read_codex_candidate(process, current_uid)
        if classification == "candidate":
            records.append(record)
        elif classification == "unknown":
            uncertain = True
    if uncertain:
        return {"status": "unknown", "count": None, "records": records, "stop_safe": False}
    return {
        "status": "active" if records else "idle",
        "count": len(records),
        "records": records,
        "stop_safe": True,
    }


def inspect_codex_processes(proc_root=PROC_ROOT):
    """Return a secret-free same-UID, non-zombie Codex process summary."""
    result = _scan_codex_processes(proc_root)
    return {key: result[key] for key in ("status", "count", "stop_safe")}


def _stale_network_codex_records(expected_proxy, proc_root=PROC_ROOT):
    """Select only same-UID Codex processes with missing or outdated proxy env."""
    if not hasattr(os, "getuid"):
        return None, {"status": "unknown", "count": None, "records": [], "stop_safe": False}
    try:
        entries = list(Path(proc_root).iterdir())
    except OSError:
        return None, {"status": "unknown", "count": None, "records": [], "stop_safe": False}
    records = []
    uncertain = False
    uid = os.getuid()
    for process in entries:
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != uid:
                continue
            # Helper processes such as codex-code-mode-host are not Codex sessions.
            if (process / "comm").read_text(encoding="utf-8", errors="replace").strip() != "codex":
                continue
        except FileNotFoundError:
            continue
        except OSError:
            uncertain = True
            continue
        classification, record = _read_codex_candidate(process, uid)
        if classification == "candidate":
            records.append(record)
        elif classification == "unknown":
            uncertain = True
    scan = {"status": "unknown" if uncertain else ("active" if records else "idle"),
            "count": None if uncertain else len(records), "records": records,
            "stop_safe": not uncertain}
    if uncertain:
        return None, scan
    stale = []
    unreadable = 0
    for record in scan["records"]:
        process = Path(proc_root) / str(record["pid"])
        try:
            raw = (process / "environ").read_bytes()
            env = dict(part.split(b"=", 1) for part in raw.split(b"\0") if b"=" in part)
        except (OSError, ValueError):
            unreadable += 1
            continue
        proxy = (env.get(b"https_proxy") or env.get(b"HTTPS_PROXY") or
                 env.get(b"all_proxy") or env.get(b"ALL_PROXY") or b"").decode(errors="replace")
        bypass = (env.get(b"no_proxy") or env.get(b"NO_PROXY") or b"").decode(errors="replace")
        bypasses_openai = any(
        item.strip().lstrip("*.").lower() in ("*", "openai.com", "auth.openai.com", "chatgpt.com")
            for item in bypass.split(",")
        )
        if proxy != expected_proxy or bypasses_openai:
            stale.append(record)
    return (None if unreadable else stale), scan


def restart_stale_network_codex(expected_user, expected_proxy):
    """Stop only this SSH user's Codex processes whose network env is stale."""
    try:
        import pwd
        actual_user = pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, AttributeError, KeyError, OSError):
        return {"status": "blocked", "reason": "user_identity_unknown",
                "detail": "无法确认 SSH 用户身份，没有停止进程。"}
    if not expected_user or actual_user != expected_user:
        return {"status": "blocked", "reason": "user_identity_mismatch",
                "detail": "SSH 登录用户与确认的用户不一致，没有停止进程。"}
    match = re.fullmatch(r"(?:http|https|socks5h?)://127\.0\.0\.1:(\d{1,5})", expected_proxy or "")
    if not match or not 1024 < int(match.group(1)) < 65536:
        return {"status": "blocked", "reason": "proxy_identity_invalid",
                "detail": "当前隧道代理地址无效，没有停止进程。"}
    records, scan = _stale_network_codex_records(expected_proxy)
    if records is None:
        return {"status": "blocked", "reason": "process_state_unknown",
                "detail": "无法安全确认所有 Codex 进程的网络环境，没有停止进程。"}
    if not records:
        return {"status": "no_changes", "detail": "没有发现代理环境过期的 Codex 进程。",
                "runtime": {"codex_processes": scan["count"], "matching_proxy": scan["count"],
                            "needs_restart": 0, "unreadable": 0}}
    if not _pidfd_available():
        return {"status": "blocked", "reason": "pidfd_unavailable",
                "detail": "系统不支持安全的进程身份绑定信号，没有停止进程。"}
    stopped, summary = _terminate_codex_records(records)
    remaining, after = _stale_network_codex_records(expected_proxy)
    if not stopped or remaining is None:
        return {"status": "partial", "reason": summary["status"],
                "detail": "部分过期 Codex 会话未能安全退出；没有扩大停止范围。",
                "stop_summary": summary}
    return {
        "status": "stopped",
        "detail": f"已停止 {summary['stopped_count']} 个代理环境过期的 Codex 会话。请在 VS Code 重新加载窗口，或在原终端重新打开 Codex。",
        "stop_summary": summary,
        "runtime": {"codex_processes": after["count"], "matching_proxy": after["count"] - len(remaining),
                    "needs_restart": len(remaining), "unreadable": 0},
    }


def _pidfd_available():
    return callable(getattr(os, "pidfd_open", None)) and callable(getattr(signal, "pidfd_send_signal", None))


def _verify_record(record, proc_root=PROC_ROOT):
    process = Path(proc_root) / str(record["pid"])
    classification, current = _read_codex_candidate(process, record["uid"])
    if classification in ("gone", "skip"):
        return "gone"
    if classification != "candidate":
        return "unknown"
    expected = (record["pid"], record["starttime"], record["uid"], record["exe"])
    actual = (current["pid"], current["starttime"], current["uid"], current["exe"])
    return "same" if actual == expected else "changed"


def _wait_for_pidfds(pidfds, timeout=10.0):
    pending = set(pidfds)
    deadline = time.monotonic() + min(float(timeout), 10.0)
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            ready, _write, _error = select.select(list(pending), [], [], min(0.1, remaining))
        except (OSError, ValueError):
            break
        pending.difference_update(ready)
    return set(pidfds) - pending


def _stop_summary(status, signalled=0, stopped=0, remaining=0):
    return {
        "status": status,
        "signalled_count": signalled,
        "stopped_count": stopped,
        "remaining_count": remaining,
    }


def _terminate_codex_records(records, proc_root=PROC_ROOT, deadline=None):
    """SIGTERM verified records through pidfds; never falls back to numeric kill."""
    if not records:
        return True, _stop_summary("not_needed")
    if not _pidfd_available():
        return False, _stop_summary("pidfd_unavailable", remaining=len(records))

    def wait_budget():
        if deadline is None:
            return 10.0
        return min(10.0, max(0.0, deadline - time.monotonic()))

    handles = []
    already_gone = 0
    for record in records:
        if deadline is not None and time.monotonic() >= deadline:
            for _record, opened in handles:
                os.close(opened)
            return False, _stop_summary("deadline_exceeded", stopped=already_gone,
                                        remaining=len(records) - already_gone)
        try:
            pidfd = os.pidfd_open(record["pid"], 0)
        except ProcessLookupError:
            already_gone += 1
            continue
        except OSError:
            for _record, opened in handles:
                os.close(opened)
            return False, _stop_summary("pidfd_error", stopped=already_gone,
                                        remaining=len(records) - already_gone)
        identity = _verify_record(record, proc_root)
        if identity == "gone":
            os.close(pidfd)
            already_gone += 1
            continue
        if identity != "same":
            os.close(pidfd)
            for _record, opened in handles:
                os.close(opened)
            return False, _stop_summary("identity_changed", stopped=already_gone,
                                        remaining=len(records) - already_gone)
        handles.append((record, pidfd))

    signalled = []
    for _record, pidfd in handles:
        if deadline is not None and time.monotonic() >= deadline:
            exited = _wait_for_pidfds(signalled, wait_budget())
            for _item, opened in handles:
                os.close(opened)
            stopped = already_gone + len(exited)
            return False, _stop_summary("deadline_exceeded", len(signalled), stopped,
                                        len(records) - stopped)
        try:
            signal.pidfd_send_signal(pidfd, signal.SIGTERM, None, 0)
            signalled.append(pidfd)
        except ProcessLookupError:
            already_gone += 1
        except OSError:
            exited = _wait_for_pidfds(signalled, wait_budget())
            for _item, opened in handles:
                os.close(opened)
            stopped = already_gone + len(exited)
            return False, _stop_summary("signal_error", len(signalled), stopped,
                                        len(records) - stopped)
    exited = _wait_for_pidfds(signalled, wait_budget())
    for _record, pidfd in handles:
        os.close(pidfd)
    stopped = already_gone + len(exited)
    remaining = len(records) - stopped
    if remaining:
        return False, _stop_summary("timeout", len(signalled), stopped, remaining)
    return True, _stop_summary("stopped", len(signalled), stopped, 0)


LOG_PATTERNS = {
    "renderer_ready_timeout": re.compile(r"renderer_ready_timeout", re.IGNORECASE),
    "webview_renderer_not_ready": re.compile(r"Webview renderer did not become ready", re.IGNORECASE),
    "module_missing": re.compile(r"(?:cannot find module|module_not_found)", re.IGNORECASE),
    "extension_activation_error": re.compile(
        r"(?:openai\.chatgpt.{0,160}(?:activation|activate).{0,80}(?:fail|error))|"
        r"(?:(?:activation|activate).{0,80}(?:fail|error).{0,160}openai\.chatgpt)", re.IGNORECASE
    ),
}


def _latest_log_files(home):
    candidates = []
    for server_name in CHANNELS.values():
        server_root = home / server_name
        logs_root = server_root / "data/logs"
        if not logs_root.is_dir() or not _is_within(logs_root, server_root, strict=True):
            continue
        try:
            rounds = [item for item in logs_root.iterdir() if item.is_dir() and not item.is_symlink()]
        except OSError:
            continue
        rounds.sort(key=lambda item: item.name, reverse=True)
        for round_dir in rounds[:2]:
            for root, dirs, files in os.walk(round_dir, followlinks=False):
                root_path = Path(root)
                dirs[:] = [name for name in dirs if not (root_path / name).is_symlink()]
                for name in files:
                    path = root_path / name
                    try:
                        relative_round = path.relative_to(round_dir)
                        relevant = name.lower() == "exthost.log" or "openai.chatgpt" in str(relative_round).lower()
                        if not relevant or path.is_symlink() or not _safe_existing_file(path, logs_root):
                            continue
                        candidates.append((path.stat().st_mtime_ns, path, server_root))
                    except (OSError, ValueError):
                        continue
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[:MAX_LOG_FILES]


def _inspect_logs(home):
    totals = {name: 0 for name in LOG_PATTERNS}
    files = []
    for _mtime, path, server_root in _latest_log_files(home):
        counts = {name: 0 for name in LOG_PATTERNS}
        try:
            size = path.stat().st_size
            with path.open("rb") as stream:
                stream.seek(max(0, size - MAX_LOG_TAIL))
                text = stream.read(MAX_LOG_TAIL).decode("utf-8", errors="replace")
        except OSError:
            continue
        for name, pattern in LOG_PATTERNS.items():
            counts[name] = len(pattern.findall(text))
            totals[name] += counts[name]
        try:
            relative = path.relative_to(home)
        except ValueError:
            relative = path.relative_to(server_root)
        files.append({"path": str(relative).replace("\\", "/"), "counts": counts})
    return {"files_scanned": len(files), "counts": totals, "files": files}


def _find_server_cli(home, channel):
    server_root = home / CHANNELS[channel]
    if not server_root.is_dir():
        return None
    server_label = "Stable-*" if channel == "stable" else "Insiders-*"
    patterns = (
        "bin/*/bin/code-server",
        "cli/servers/" + server_label + "/server/bin/code-server",
    )
    candidates = []
    for pattern in patterns:
        try:
            candidates.extend(server_root.glob(pattern))
        except OSError:
            continue
    valid = []
    for candidate in candidates:
        try:
            if not _safe_existing_file(candidate, server_root) or not os.access(candidate, os.X_OK):
                continue
            valid.append((candidate.stat().st_mtime_ns, candidate))
        except OSError:
            continue
    valid.sort(key=lambda item: item[0], reverse=True)
    return valid[0][1] if valid else None


def _choose_target(home, extensions):
    installed = sorted({item["channel"] for item in extensions})
    if len(installed) > 1:
        return None, "manual_channel_selection"
    if installed:
        return installed[0], None
    available = [channel for channel in CHANNELS if _find_server_cli(home, channel) is not None]
    if len(available) > 1:
        return None, "manual_channel_selection"
    if not available:
        return None, "server_cli_not_found"
    return available[0], None


def _current_login_identity():
    try:
        import pwd
        uid = os.getuid()
        return pwd.getpwuid(uid).pw_name, uid
    except (ImportError, AttributeError, KeyError, OSError):
        return None, None


def diagnose(home=None):
    home = Path.home() if home is None else Path(home)
    extensions = []
    for channel in CHANNELS:
        extensions.extend(_extension_packages(home, channel))
    issues = []
    for item in extensions:
        for issue in item["issues"]:
            issues.append({"channel": item["channel"], "extension": item["path"],
                           "kind": issue.split(":", 1)[0], "detail": issue})
    logs = _inspect_logs(home)
    renderer_failure = (
        logs["counts"]["renderer_ready_timeout"] > 0
        or logs["counts"]["webview_renderer_not_ready"] > 0
    )
    active = inspect_codex_processes()
    target, target_error = _choose_target(home, extensions)
    cli = _find_server_cli(home, target) if target else None
    extensions_root = _safe_extensions_root(home, target) if target else None
    target_safe = target_error is None and cli is not None and extensions_root is not None
    can_repair = active["status"] == "idle" and target_safe
    can_repair_after_stop = target_safe and active["status"] != "unknown" and (
        active["status"] == "idle"
        or (active.get("stop_safe", False) and _pidfd_available())
    )
    login_user, login_uid = _current_login_identity()
    can_repair_no_backup = (
        target_safe and login_user is not None and active["status"] != "unknown" and
        (active["status"] == "idle" or (active.get("stop_safe", False) and _pidfd_available()))
    )

    if issues:
        status = "extension_files_invalid"
        detail = "Codex extension files are incomplete or invalid."
    elif renderer_failure:
        status = "ui_failure_detected"
        detail = "VS Code logs contain a Codex webview renderer readiness failure."
    elif not extensions:
        status = "extension_not_found"
        detail = "No Codex extension package was found in the supported remote VS Code roots."
    else:
        status = "files_ok_ui_unverified"
        detail = "Extension files passed static checks; the user interface was not verified."
    return {
        "status": status,
        "detail": detail,
        "ui_verified": False,
        "extensions": extensions,
        "issues": issues,
        "log_signals": logs,
        "active_codex": active,
        "repair_target": target,
        "can_repair": can_repair,
        "can_repair_after_stop": can_repair_after_stop,
        "can_repair_no_backup": can_repair_no_backup,
        "login_user": login_user,
        "login_uid": login_uid,
        "repair_blocker": target_error if target_error else (
            "codex_running" if active["status"] == "active" else
            "process_state_unknown" if active["status"] == "unknown" else
            "server_cli_not_found" if cli is None else None
        ),
    }


def _safe_extensions_root(home, channel):
    server_root = home / CHANNELS[channel]
    if not server_root.is_dir() or not _is_within(server_root, home, strict=True):
        return None
    extensions_root = server_root / "extensions"
    if extensions_root.exists() and not _is_within(extensions_root, server_root, strict=True):
        return None
    return extensions_root


def _backup_extensions(home, packages, create_empty=False):
    if not packages and not create_empty:
        return None
    state_root = home / ".local/state/NetRepairToolkit/codex-extension-backups"
    existing = state_root if state_root.exists() else next(
        (parent for parent in state_root.parents if parent.exists()), None
    )
    if existing is None or not _is_within(existing, home, strict=True):
        raise OSError("unsafe backup destination")
    destination = state_root / str(uuid.uuid4())
    destination.mkdir(parents=True, exist_ok=False)
    for package in packages:
        source = Path(package["path"])
        if source.is_symlink() or not source.is_dir():
            raise OSError("unsafe extension package")
        target = destination / source.name
        shutil.copytree(source, target, symlinks=True)
    return destination


def _prepare_atomic_backup(home, extensions_root):
    """Create an empty same-filesystem transaction container."""
    state_root = home / ".local/state/NetRepairToolkit/codex-extension-backups"
    existing = state_root if state_root.exists() else next(
        (parent for parent in state_root.parents if parent.exists()), None
    )
    if existing is None or not _is_within(existing, home, strict=True):
        raise OSError("unsafe backup destination")
    state_root.mkdir(parents=True, exist_ok=True)
    anchor = extensions_root if extensions_root.exists() else extensions_root.parent
    if not anchor.exists() or state_root.stat().st_dev != anchor.stat().st_dev:
        raise OSError("backup destination is on a different filesystem")
    destination = state_root / str(uuid.uuid4())
    destination.mkdir(exist_ok=False)
    return destination


def _atomic_move_packages(packages, destination):
    moved = []
    try:
        for package in packages:
            source = Path(package["path"])
            target = destination / source.name
            if source.is_symlink() or not source.is_dir() or target.exists():
                raise OSError("unsafe package move")
            source.rename(target)
            moved.append((source, target))
    except OSError:
        return False, moved
    return True, moved


def _rollback_partial_moves(moved):
    try:
        for source, saved in reversed(moved):
            if source.exists() or not saved.is_dir():
                return False
            saved.rename(source)
        return True
    except OSError:
        return False


def _restore_atomic_backup(extensions_root, destination, moved):
    """Preserve failed install output, then atomically restore old packages."""
    try:
        current = []
        if extensions_root.is_dir():
            current = [item for item in extensions_root.iterdir()
                       if item.name.startswith("openai.chatgpt-")]
        for item in current:
            if item.is_symlink() or not item.is_dir():
                return False
            failed = destination / ("failed-" + str(uuid.uuid4()) + "-" + item.name)
            item.rename(failed)
        for source, saved in reversed(moved):
            if source.exists() or not saved.is_dir():
                return False
            saved.rename(source)
        return True
    except OSError:
        return False


def _existing_version(packages):
    ordered = sorted(
        packages,
        key=lambda item: Path(item["path"]).stat().st_mtime_ns if Path(item["path"]).exists() else 0,
        reverse=True,
    )
    if not ordered:
        return None
    version = ordered[0].get("version", "")
    return version if VERSION_RE.fullmatch(version) else ""


def _install_verified(home, channel, version):
    packages = _extension_packages(home, channel)
    if version:
        packages = [item for item in packages if item.get("version") == version]
    return any(not item["issues"] for item in packages)


def repair(home=None, stop_codex=False):
    home = Path.home() if home is None else Path(home)
    stop_summary = _stop_summary("not_attempted") if stop_codex else None
    backup_status = "not_started"
    rollback_status = "not_needed"
    stop_deadline = time.monotonic() + 20.0 if stop_codex else None

    def finish(result):
        if stop_summary is not None:
            result["stop_summary"] = stop_summary
            result["backup_status"] = backup_status
            result["rollback_status"] = rollback_status
        return result

    checked = diagnose(home)
    channel, target_error = _choose_target(home, checked["extensions"])
    if target_error:
        return finish({"status": "blocked", "reason": target_error,
                       "detail": "A single safe remote VS Code target could not be selected."})
    extensions_root = _safe_extensions_root(home, channel)
    cli = _find_server_cli(home, channel)
    if extensions_root is None or cli is None:
        return finish({"status": "blocked", "reason": "server_cli_not_found",
                       "detail": "A safe VS Code server CLI and extension root were not found."})

    packages = [item for item in checked["extensions"] if item["channel"] == channel]
    if any(Path(item["path"]).is_symlink() for item in packages):
        return finish({"status": "blocked", "reason": "unsafe_extension_path",
                       "detail": "A symlinked Codex extension package cannot be repaired safely."})
    version = _existing_version(packages)
    if packages and not version:
        return finish({"status": "blocked", "reason": "invalid_existing_version",
                       "detail": "The installed Codex version is not safe to pass to the server CLI."})
    extension_spec = "openai.chatgpt" + (("@" + version) if version else "")

    # Default repair remains non-disruptive. The stop mode is explicit and
    # requires every candidate to have a verified official executable identity.
    if not stop_codex:
        active = inspect_codex_processes()
        if checked["active_codex"]["status"] == "active" or active["status"] == "active":
            return finish({"status": "blocked", "reason": "codex_running",
                           "detail": "A Codex process is running; no repair was attempted."})
        if checked["active_codex"]["status"] == "unknown" or active["status"] == "unknown":
            return finish({"status": "blocked", "reason": "process_state_unknown",
                           "detail": "Codex process state could not be determined; no repair was attempted."})
    else:
        pre_stop = _scan_codex_processes()
        if checked["active_codex"]["status"] == "unknown" or pre_stop["status"] == "unknown":
            return finish({"status": "blocked", "reason": "process_state_unknown",
                           "detail": "Codex process identity could not be verified; no task was stopped."})
        if pre_stop["status"] == "active" and not _pidfd_available():
            return finish({"status": "blocked", "reason": "pidfd_unavailable",
                           "detail": "Safe PID-bound signalling is unavailable; no task was stopped."})

    backup = None
    moved = []
    try:
        if stop_codex:
            backup = _prepare_atomic_backup(home, extensions_root)
            backup_status = "prepared"
        else:
            backup = _backup_extensions(home, packages)
    except OSError:
        return finish({"status": "failed", "reason": "backup_failed",
                       "detail": "The existing extension could not be backed up; installation was not attempted.",
                       "backup_location": str(backup) if backup else None})

    if stop_codex:
        if time.monotonic() >= stop_deadline:
            return finish({"status": "blocked", "reason": "preparation_deadline_exceeded",
                           "detail": "Repair preparation exceeded 20 seconds; no task was stopped.",
                           "backup_location": str(backup)})
        after_backup = _scan_codex_processes()
        if after_backup["status"] == "unknown":
            stop_summary = _stop_summary("identity_unknown")
            return finish({"status": "blocked", "reason": "process_state_unknown",
                           "detail": "Codex process identity changed during preparation; no task was stopped.",
                           "backup_location": str(backup)})
        stopped_ok, stop_summary = _terminate_codex_records(
            after_backup["records"], deadline=stop_deadline
        )
        if not stopped_ok:
            return finish({"status": "blocked", "reason": "codex_stop_failed",
                           "detail": "Codex did not stop safely within 10 seconds; installation was not attempted.",
                           "backup_location": str(backup)})
        if time.monotonic() >= stop_deadline:
            return finish({"status": "blocked", "reason": "preparation_deadline_exceeded",
                           "detail": "The safe repair deadline expired after stopping; installation was not attempted.",
                           "backup_location": str(backup)})

        before_move = _scan_codex_processes()
        if before_move["status"] == "active":
            stop_summary = dict(stop_summary)
            stop_summary["status"] = "respawned"
            stop_summary["remaining_count"] = before_move["count"]
            return finish({"status": "blocked", "reason": "codex_restarted",
                           "detail": "A new Codex process appeared before backup; it was left running.",
                           "backup_location": str(backup)})
        if before_move["status"] == "unknown":
            stop_summary = dict(stop_summary)
            stop_summary["status"] = "unknown_after_stop"
            return finish({"status": "blocked", "reason": "process_state_unknown",
                           "detail": "Process state became unknown before backup; files were not moved.",
                           "backup_location": str(backup)})

        moved_ok, moved = _atomic_move_packages(packages, backup)
        if not moved_ok:
            current = _scan_codex_processes()
            if current["status"] != "idle":
                backup_status = "partial"
                rollback_status = "pending"
                return finish({"status": "blocked", "reason": "rollback_pending",
                               "detail": "Package move failed and process state is not idle; files were left untouched.",
                               "backup_location": str(backup)})
            rollback_status = "restored" if _rollback_partial_moves(moved) else "failed"
            backup_status = "move_failed"
            return finish({"status": "failed", "reason": "atomic_backup_failed",
                           "detail": "The extension could not be moved atomically; moved packages were restored where possible.",
                           "backup_location": str(backup)})
        backup_status = "moved"

        # Do not chase a respawn or newly launched task after files move.
        final_busy = _scan_codex_processes()
        if final_busy["status"] == "active":
            stop_summary = dict(stop_summary)
            stop_summary["status"] = "respawned"
            stop_summary["remaining_count"] = final_busy["count"]
            rollback_status = "pending"
            return finish({"status": "blocked", "reason": "rollback_pending",
                           "detail": "A new Codex process appeared after backup; it was left running and files were not changed again.",
                           "backup_location": str(backup)})
        if final_busy["status"] == "unknown":
            stop_summary = dict(stop_summary)
            stop_summary["status"] = "unknown_after_stop"
            rollback_status = "pending"
            return finish({"status": "blocked", "reason": "rollback_pending",
                           "detail": "Process state became unknown after backup; files were not changed again.",
                           "backup_location": str(backup)})
        if time.monotonic() >= stop_deadline:
            rollback_status = "restored" if _restore_atomic_backup(extensions_root, backup, moved) else "failed"
            backup_status = "restored" if rollback_status == "restored" else "moved"
            return finish({"status": "blocked", "reason": "preparation_deadline_exceeded",
                           "detail": "The repair deadline expired; the old extension was restored where possible.",
                           "backup_location": str(backup)})
    else:
        # A large package backup can overlap the start of a new Codex task.
        before_install = inspect_codex_processes()
        if before_install["status"] == "active":
            return finish({"status": "blocked", "reason": "codex_running",
                           "detail": "A Codex process started during backup; no installation was attempted.",
                           "backup_location": str(backup) if backup else None})
        if before_install["status"] == "unknown":
            return finish({"status": "blocked", "reason": "process_state_unknown",
                           "detail": "Codex process state changed during backup; no installation was attempted.",
                           "backup_location": str(backup) if backup else None})

    args = [str(cli), "--install-extension", extension_spec, "--force",
            "--extensions-dir", str(extensions_root)]

    def install_failure(reason, detail):
        nonlocal backup_status, rollback_status
        if not stop_codex:
            return finish({"status": "failed", "reason": reason, "detail": detail,
                           "backup_location": str(backup) if backup else None})
        busy = _scan_codex_processes()
        if busy["status"] != "idle":
            rollback_status = "pending"
            return finish({"status": "blocked", "reason": "rollback_pending",
                           "detail": detail + " A Codex process is present, so rollback was not attempted.",
                           "backup_location": str(backup)})
        restored = _restore_atomic_backup(extensions_root, backup, moved)
        rollback_status = "restored" if restored else "failed"
        backup_status = "restored" if restored else "moved"
        return finish({"status": "failed", "reason": reason if restored else "rollback_failed",
                       "detail": detail + (" The old extension was restored." if restored else
                                            " Automatic rollback did not complete."),
                       "backup_location": str(backup)})

    try:
        completed = subprocess.run(
            args, shell=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            text=True, timeout=120, check=False, cwd=str(home)
        )
    except subprocess.TimeoutExpired:
        if stop_codex:
            rollback_status = "pending"
            return finish({"status": "blocked", "reason": "rollback_pending",
                           "detail": "The installer timed out and may still have child processes; files were left untouched.",
                           "backup_location": str(backup)})
        return install_failure("extension_install_timeout",
                               "The VS Code server extension installation timed out.")
    except OSError:
        return install_failure("extension_install_failed",
                               "The VS Code server extension installation did not complete.")
    if completed.returncode != 0:
        return install_failure("extension_install_failed",
                               "The VS Code server CLI reported an installation failure.")
    if not _install_verified(home, channel, version):
        return install_failure("post_install_validation_failed",
                               "Installation finished, but the extension files still failed validation.")
    if stop_codex:
        backup_status = "retained"
    return finish({
        "status": "needs_reload",
        "detail": "Extension installation completed. Reload the VS Code remote window after current tasks finish to confirm the UI.",
        "channel": channel,
        "backup_location": str(backup) if backup else None,
    })


def repair_without_backup(home=None, expected_user=None):
    """Explicitly stop the confirmed login user's Codex and reinstall in place."""
    home = Path.home() if home is None else Path(home)
    deadline = time.monotonic() + 20.0
    stop_summary = _stop_summary("not_attempted")

    def finish(result):
        result["stop_summary"] = stop_summary
        result["backup_status"] = "disabled"
        result["rollback_status"] = "unavailable"
        result["login_user"] = login_user
        result["login_uid"] = login_uid
        return result

    login_user, login_uid = _current_login_identity()
    if not expected_user or login_user is None or expected_user != login_user:
        return finish({"status": "blocked", "reason": "login_user_mismatch",
                       "detail": "The confirmed login name does not match the current server UID.",
                       "login_user": login_user, "login_uid": login_uid})

    checked = diagnose(home)
    channel, target_error = _choose_target(home, checked["extensions"])
    if target_error:
        return finish({"status": "blocked", "reason": target_error,
                       "detail": "A single safe remote VS Code target could not be selected."})
    extensions_root = _safe_extensions_root(home, channel)
    cli = _find_server_cli(home, channel)
    if extensions_root is None or cli is None:
        return finish({"status": "blocked", "reason": "server_cli_not_found",
                       "detail": "A safe VS Code server CLI and extension root were not found."})
    packages = [item for item in checked["extensions"] if item["channel"] == channel]
    if any(Path(item["path"]).is_symlink() for item in packages):
        return finish({"status": "blocked", "reason": "unsafe_extension_path",
                       "detail": "A symlinked Codex extension package cannot be repaired safely."})
    version = _existing_version(packages)
    if packages and not version:
        return finish({"status": "blocked", "reason": "invalid_existing_version",
                       "detail": "The installed Codex version is not safe to pass to the server CLI."})
    extension_spec = "openai.chatgpt" + (("@" + version) if version else "")

    if time.monotonic() >= deadline:
        return finish({"status": "blocked", "reason": "preparation_deadline_exceeded",
                       "detail": "Repair preparation exceeded 20 seconds; no task was stopped."})
    active = _scan_codex_processes()
    if active["status"] == "unknown":
        return finish({"status": "blocked", "reason": "process_state_unknown",
                       "detail": "Codex process identity could not be verified."})
    if active["status"] == "active" and not _pidfd_available():
        return finish({"status": "blocked", "reason": "pidfd_unavailable",
                       "detail": "Safe PID-bound signalling is unavailable."})
    stopped_ok, stop_summary = _terminate_codex_records(active["records"], deadline=deadline)
    if not stopped_ok:
        return finish({"status": "blocked", "reason": "codex_stop_failed",
                       "detail": "Codex did not stop safely within the allowed time."})
    final_busy = _scan_codex_processes()
    if final_busy["status"] != "idle":
        stop_summary = dict(stop_summary)
        stop_summary["status"] = "respawned" if final_busy["status"] == "active" else "unknown_after_stop"
        if final_busy["status"] == "active":
            stop_summary["remaining_count"] = final_busy["count"]
        return finish({"status": "blocked", "reason": "codex_restarted",
                       "detail": "A new or unverified Codex process appeared; installation was not attempted."})
    if time.monotonic() >= deadline:
        return finish({"status": "blocked", "reason": "preparation_deadline_exceeded",
                       "detail": "The repair deadline expired after stopping; installation was not attempted."})

    args = [str(cli), "--install-extension", extension_spec, "--force",
            "--extensions-dir", str(extensions_root)]
    try:
        completed = subprocess.run(
            args, shell=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            text=True, timeout=120, check=False, cwd=str(home)
        )
    except subprocess.TimeoutExpired:
        return finish({"status": "failed", "reason": "extension_install_timeout",
                       "detail": "The VS Code server extension installation timed out."})
    except OSError:
        return finish({"status": "failed", "reason": "extension_install_failed",
                       "detail": "The VS Code server extension installation did not complete."})
    if completed.returncode != 0:
        return finish({"status": "failed", "reason": "extension_install_failed",
                       "detail": "The VS Code server CLI reported an installation failure."})
    if not _install_verified(home, channel, version):
        return finish({"status": "failed", "reason": "post_install_validation_failed",
                       "detail": "Installation finished, but extension files still failed validation."})
    return finish({"status": "needs_reload", "channel": channel,
                   "detail": "Extension installation completed. Reload the VS Code remote window to confirm the UI."})


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    action = argv[0].lower() if argv else "check"
    try:
        if action == "check":
            result = diagnose()
        elif action == "repair":
            result = repair()
        elif action == "repair-stop-codex":
            result = repair(stop_codex=True)
        elif action == "repair-stop-codex-no-backup":
            result = repair_without_backup(expected_user=argv[1] if len(argv) > 1 else None)
        elif action == "restart-stale-network":
            result = restart_stale_network_codex(
                expected_user=argv[1] if len(argv) > 1 else None,
                expected_proxy=argv[2] if len(argv) > 2 else None,
            )
        else:
            result = {"status": "error", "reason": "unsupported_action",
                      "detail": "Unsupported remote Codex operation."}
    except Exception:
        result = {"status": "error", "reason": "unexpected_error",
                  "detail": "The remote IDE check could not be completed safely."}
    print(PREFIX + json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("status") not in ("error", "failed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
