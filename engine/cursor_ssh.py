from __future__ import annotations

import json
import os
from pathlib import Path

from .cisco import CURSOR_SSH_CONFIG, bind_needs_repair, sync_lab_bind, write_cursor_ssh_config
from .common import resource_dir, run, scp_run, ssh_alias, ssh_configured, ssh_run, ssh_target

SETTINGS_PATH = Path.home() / "AppData" / "Roaming" / "Cursor" / "User" / "settings.json"
PRODUCT_CANDIDATES = (
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "cursor" / "resources" / "app" / "product.json",
    Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "cursor" / "resources" / "app" / "product.json",
    Path(os.environ.get("LOCALAPPDATA", "")) / "cursor" / "resources" / "app" / "product.json",
)


def find_product_json() -> Path | None:
    for path in PRODUCT_CANDIDATES:
        if path.is_file():
            return path
    which = run(["where", "cursor.cmd"], timeout=8)
    for line in (which.stdout or "").splitlines():
        candidate = Path(line.strip()).resolve()
        for parent in candidate.parents:
            product = parent / "resources" / "app" / "product.json"
            if product.is_file():
                return product
            product = parent / "product.json"
            if product.is_file():
                return product
    return None


def local_cursor_info() -> dict:
    product = find_product_json()
    if not product:
        return {"ok": False, "detail": "未找到本机 Cursor（product.json）"}
    try:
        data = json.loads(product.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "detail": f"无法读取 product.json: {exc}"}
    commit = str(data.get("commit") or "").strip()
    real = str(data.get("realCommit") or commit).strip()
    template = str(
        data.get("serverDownloadUrlTemplate")
        or "https://cursor.blob.core.windows.net/remote-releases/${commit}/vscode-reh-${os}-${arch}.tar.gz"
    )
    version = str(data.get("version") or data.get("vscodeVersion") or "")
    if len(commit) < 20:
        return {"ok": False, "detail": "product.json 缺少 commit"}
    return {
        "ok": True,
        "commit": commit,
        "realCommit": real,
        "template": template,
        "version": version,
        "product": str(product),
    }


def download_urls(info: dict) -> list[str]:
    commits = []
    for item in (info.get("commit"), info.get("realCommit")):
        if item and item not in commits:
            commits.append(item)
    urls: list[str] = []
    template = info.get("template") or ""
    for commit in commits:
        if template:
            urls.append(
                template.replace("${commit}", commit).replace("${os}", "linux").replace("${arch}", "x64")
            )
        urls.append(
            f"https://cursor.blob.core.windows.net/remote-releases/{commit}/vscode-reh-linux-x64.tar.gz"
        )
        urls.append(f"https://downloads.cursor.com/production/{commit}/linux/x64/cursor-reh-linux-x64.tar.gz")
    seen = set()
    unique = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            unique.append(url)
    return unique


def apply_local_settings(cfg: dict, log) -> dict:
    if not ssh_configured(cfg):
        log("未填写 SSH：不改 ~/.ssh 和 Cursor Remote-SSH（同学电脑只修 FastABC / ChatGPT）")
        return {"status": "na", "detail": "无 SSH，跳过 Cursor 远程配置"}
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if SETTINGS_PATH.is_file():
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
    host = ssh_alias(cfg)
    platform = dict(data.get("remote.SSH.remotePlatform") or {})
    if host:
        platform[host] = "linux"
        data["remote.SSH.remotePlatform"] = platform
    bind_info = sync_lab_bind(cfg, log)
    cursor_conf = write_cursor_ssh_config(cfg, log)
    data["remote.SSH.localServerDownload"] = "off"
    data["remote.SSH.connectTimeout"] = 600
    data["remote.SSH.lockfilesInTmp"] = True
    data["remote.SSH.configFile"] = str(cursor_conf)
    data["http.proxySupport"] = "off"
    data["http.noProxy"] = "localhost,127.0.0.1,::1,.local"
    data["cursor.general.disableHttp2"] = True
    SETTINGS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log("已写入 Cursor 设置：专用 SSH 配置绑到校园 VPN、远端自行下载、关闭编辑器 HTTP 代理")
    log("请在 Cursor 用 Remote-SSH 重新连接 lf2（不要把 Y: 或 \\\\sshfs.kr\\... 当本地文件夹打开）")
    return {
        "status": "ok",
        "detail": f"本机 Cursor 远程设置已更新，BindAddress {bind_info.get('bind')}",
    }


def _script() -> Path:
    return resource_dir() / "cursor-remote-install.sh"


def _ssh_script(cfg: dict, args: list[str], log, timeout: int = 240) -> str:
    script = _script()
    if not script.is_file():
        return "CURSOR_FAIL missing_script"
    text = script.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")
    result = ssh_run(cfg, ["bash", "-s", "--", *args], timeout=timeout, input_text=text)
    out = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    for line in out.splitlines():
        if line.startswith("CURSOR_"):
            if not line.startswith("CURSOR_"):
                log(line)
    return out


def _first_tag(text: str, prefix: str) -> str:
    for line in text.splitlines():
        if line.startswith(prefix):
            return line.strip()
    return ""


def diagnose_cursor(cfg: dict, log) -> dict:
    info = local_cursor_info()
    if not info.get("ok"):
        return {"status": "na", "detail": info.get("detail") or "未安装 Cursor"}
    settings_ok = False
    config_ok = CURSOR_SSH_CONFIG.is_file()
    if SETTINGS_PATH.is_file():
        try:
            settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            settings_ok = (
                settings.get("remote.SSH.localServerDownload") == "off"
                and str(settings.get("remote.SSH.configFile") or "") == str(CURSOR_SSH_CONFIG)
            )
        except ValueError:
            settings_ok = False
    if not cfg.get("cursor_ssh_enabled", True):
        return {"status": "na", "detail": "已关闭 Cursor 远程修复"}
    if not ssh_configured(cfg):
        return {"status": "na", "detail": "未填写 SSH，不配置 Cursor 远程（不影响本机 ChatGPT / FastABC）"}
    bind_bad, bind_detail = bind_needs_repair(cfg)
    if bind_bad:
        return {"status": "warn", "detail": bind_detail}
    if not settings_ok or not config_ok:
        return {"status": "warn", "detail": "Cursor 还在用默认 SSH 配置，热点下远程文件夹会连不上"}
    out = _ssh_script(cfg, ["check", info["commit"], info["realCommit"]], log, timeout=25)
    if "CURSOR_OK" in out:
        tag = _first_tag(out, "CURSOR_OK")
        return {"status": "ok", "detail": f"{ssh_alias(cfg)} 已有匹配服务 {info['commit'][:10]}…"}
    if "CURSOR_MISMATCH" in out:
        tag = _first_tag(out, "CURSOR_MISMATCH")
        found = ""
        for part in tag.split():
            if part.startswith("found="):
                found = part.split("=", 1)[1][:8]
        detail = f"{ssh_alias(cfg)} 核心版本不匹配 (远端 {found or '旧版'} != 本地 {info['commit'][:8]})"
        return {"status": "warn", "detail": detail}
    if "CURSOR_MISSING" in out:
        return {"status": "warn", "detail": f"{ssh_alias(cfg)} 缺少 cursor-server {info['commit'][:10]}…"}
    err = (out or "SSH 检查失败")[-180:]
    return {"status": "err", "detail": err}


def _local_download(urls: list[str], dest: Path, log) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    curl = "curl.exe"
    for url in urls:
        log(f"本机改下 cursor-server：{url}")
        if dest.is_file():
            dest.unlink()
        result = run(
            [curl, "--noproxy", "*", "-L", "--fail", "--retry", "2",
             "--ssl-no-revoke",
             "--connect-timeout", "20", "--max-time", "240", "-o", str(dest), url],
            timeout=260,
        )
        if result.returncode == 0 and dest.is_file() and dest.stat().st_size > 80_000_000:
            log(f"本机已下载 {dest.stat().st_size // 1024 // 1024} MB")
            return True
        log((result.stderr or result.stdout or f"exit {result.returncode}")[-160:])
    return False


def repair_cursor(cfg: dict, log) -> dict:
    local = apply_local_settings(cfg, log)
    if not cfg.get("cursor_ssh_enabled", True):
        log("设置中已关闭 Cursor 远程修复")
        return {**local, "remote": {"status": "na", "detail": "已关闭"}}
    info = local_cursor_info()
    if not info.get("ok"):
        log(info.get("detail") or "未找到 Cursor")
        return {"status": "na", "detail": info.get("detail"), "local": local}
    if not ssh_configured(cfg):
        log("未配置 SSH：不改 Cursor 远程，也不安装服务器端（同学电脑只修 FastABC / ChatGPT）")
        return {"status": "na", "detail": "无 SSH，已跳过 Cursor 远程", "local": local}

    log(f"确认 {ssh_target(cfg)} 上的 Cursor 远程服务 {info['commit'][:12]}…")
    urls = download_urls(info)
    log("已有正确服务则只补齐目录；缺失或版本不匹配时将清理旧版并部署匹配版本")
    out = _ssh_script(cfg, ["install", info["commit"], info["realCommit"], *urls], log, timeout=280)
    if "CURSOR_INSTALLED" in out:
        log("远端 cursor-server 部署完成，已清理残留进程。请在 Cursor 重新连接 Remote-SSH")
        return {"status": "ok", "detail": f"{ssh_alias(cfg)} cursor-server 已安装 ({info['commit'][:8]})", "local": local}
    if "CURSOR_OK" in out:
        log("远端 cursor-server 已完整且版本匹配，无需重装")
        return {"status": "ok", "detail": f"{ssh_alias(cfg)} cursor-server 已就绪", "local": local}

    log("服务器在线下载未完成，改由本机下载后再 scp 上传")
    tar_name = f"nrt-vscode-reh-{info['commit'][:16]}.tar.gz"
    tarball = Path(os.environ.get("TEMP", str(Path.home() / "AppData/Local/Temp"))) / tar_name
    if not _local_download(urls, tarball, log):
        return {"status": "err", "detail": "远端与本机都未能下载 cursor-server", "local": local}

    remote_tar = f"/tmp/{tar_name}"
    scp = scp_run(cfg, tarball, remote_tar, timeout=180)
    if scp.returncode != 0:
        log((scp.stderr or scp.stdout or "scp 失败")[-200:])
        return {"status": "err", "detail": "scp 上传 cursor-server 失败", "local": local}
    out = _ssh_script(cfg, ["extract", info["commit"], info["realCommit"], remote_tar], log, timeout=90)
    if "CURSOR_INSTALLED" in out or "CURSOR_OK" in out:
        log("远端 cursor-server 部署完成。请在 Cursor 重新连接 Remote-SSH")
        return {"status": "ok", "detail": f"{ssh_alias(cfg)} 已通过本机上传安装 cursor-server", "local": local}
    return {"status": "err", "detail": (out or "解压失败")[-180:], "local": local}
