from __future__ import annotations

from pathlib import Path

from .common import resource_dir, run, ssh_alias, ssh_configured


def sshfs_installed() -> bool:
    return Path(r"C:\Program Files\SSHFS-Win\bin\sshfs-win.exe").is_file()


def drive_status(letter: str) -> dict:
    letter = letter.rstrip(":").upper()
    try:
        from .win32_net import get_drive_provider
        prov = get_drive_provider(letter)
        if prov:
            return {"status": "ok", "detail": prov}
        return {"status": "off", "detail": f"{letter} 盘未挂载"}
    except Exception:
        pass
    r = run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"$d = Get-CimInstance Win32_LogicalDisk -Filter \"DeviceID='{letter}:'\" -EA SilentlyContinue; "
            "if ($d) { $d.ProviderName } else { '' }",
        ],
        timeout=15,
    )
    provider = (r.stdout or "").strip()
    if not provider:
        return {"status": "off", "detail": f"{letter} 盘未挂载"}
    return {"status": "ok", "detail": provider}


def mount(cfg: dict, log) -> dict:
    if not cfg.get("ydrive_enabled"):
        log("Y 盘未启用，已跳过")
        return {"status": "na", "detail": "未启用"}
    if not ssh_configured(cfg):
        log("Y 盘需要 SSH 主机，当前未填写，已跳过")
        return {"status": "na", "detail": "未配置 SSH"}
    if not sshfs_installed():
        log("未安装 SSHFS-Win，无法挂载 Y 盘")
        return {"status": "err", "detail": "缺少 SSHFS-Win"}
    user = str(cfg.get("ssh_user") or "").strip() or "USER"
    host = ssh_alias(cfg)
    remote_path = str(cfg.get("ydrive_remote_path") or f"/mnt/local/home/{user}").replace("USER", user)
    letter = str(cfg.get("ydrive_letter") or "Y").rstrip(":").upper()
    probe = str(cfg.get("ydrive_probe") or f"{letter}:\\")
    remote = f"\\sshfs.kr\\{user}@{host}{remote_path.replace('/', '\\')}"
    # sshfs-win svc uses \sshfs.kr\user@host\posix/path with forward slashes after host
    remote = f"\\sshfs.kr\\{user}@{host}{remote_path}"
    ps1 = resource_dir() / "mount-remote-drive.ps1"
    r = run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ps1),
            "-Remote",
            remote,
            "-Drive",
            f"{letter}:",
            "-ProbePath",
            probe,
        ],
        timeout=90,
    )
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    for line in out.splitlines()[-8:]:
        log(line)
    if r.returncode == 0:
        return {"status": "ok", "detail": f"{letter}: 已挂载"}
    return {"status": "err", "detail": out[-180:] or f"exit {r.returncode}"}
