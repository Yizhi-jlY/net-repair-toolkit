"""Opt-in VS Code Codex UI diagnostics; independent of the proxy watchdog."""
from __future__ import annotations

import csv
from html.parser import HTMLParser  # noqa: F401 - bundled runpy remote helper
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import uuid

from .common import process_table, resource_dir, ssh_configured, ssh_run, ssh_target

CACHE_PARTS = (('Cache',), ('Code Cache',), ('GPUCache',),
               ('Service Worker', 'CacheStorage'), ('Service Worker', 'ScriptCache'))
LOG_PATTERNS = {
    'renderer_ready_timeout': r'renderer_ready_timeout|Webview renderer did not become ready',
    'service_worker': r'(?:failed|error|invalid).{0,100}service\s*worker|service\s*worker.{0,100}(?:failed|error|invalid)',
    'missing_ui_resource': r'(?:ENOENT|ERR_FILE_NOT_FOUND).{0,120}(?:webview|\.js|\.css)',
    'permission': r'EACCES|permission denied',
}


def _profile() -> Path:
    return Path(os.environ.get('APPDATA', str(Path.home() / 'AppData/Roaming'))) / 'Code'


def _helpers() -> dict:
    return runpy.run_path(str(resource_dir() / 'tools/codex-ide-remote.py'))


def _log_summary(profile: Path) -> list[dict]:
    root = profile / 'logs'
    if not root.is_dir():
        return []
    sessions = sorted((p for p in root.iterdir() if p.is_dir()), reverse=True)[:2]
    candidates = []
    for session in sessions:
        for pattern in ('window*/renderer.log', 'window*/exthost*/exthost.log',
                        'window*/exthost*/openai.chatgpt/*.log'):
            candidates.extend(session.glob(pattern))
    files = sorted((p for p in candidates if p.is_file() and not p.is_symlink()),
                   key=lambda p: p.stat().st_mtime, reverse=True)[:6]
    summaries = []
    for path in files:
        try:
            with path.open('rb') as stream:
                stream.seek(max(0, path.stat().st_size - 131072))
                content = stream.read(131072).decode('utf-8', errors='replace')
            counts = {key: len(re.findall(pattern, content, re.I)) for key, pattern in LOG_PATTERNS.items()}
            if any(counts.values()):
                summaries.append({'path': str(path.relative_to(profile)), 'signals': counts})
        except OSError:
            continue
    return summaries


def diagnose_local(profile: Path | None = None, extensions: Path | None = None) -> dict:
    profile = profile or _profile()
    extensions = extensions or Path.home() / '.vscode/extensions'
    inspect = _helpers()['inspect_extension']
    packages = [inspect(path) for path in sorted(extensions.glob('openai.chatgpt-*')) if path.is_dir()]
    return {'extensions': packages, 'log_signals': _log_summary(profile),
            'detail': '仅检查扩展文件与历史日志，未验证实际界面是否能打开。'}


def remote_action(cfg: dict, action: str, log, *, expected_user: str | None = None,
                  expected_proxy: str | None = None) -> dict:
    if action not in ('check', 'repair', 'repair-stop-codex', 'repair-stop-codex-no-backup',
                      'restart-stale-network'):
        raise ValueError('Unsupported IDE operation')
    if not ssh_configured(cfg):
        return {'status': 'unconfigured', 'detail': '未配置 SSH 主机，已跳过服务器扩展检查。'}
    args = ['python3', '-', action]
    if action in ('repair-stop-codex-no-backup', 'restart-stale-network'):
        target = ssh_target(cfg)
        expected_user = expected_user or (target.rsplit('@', 1)[0] if '@' in target else '')
        if not expected_user:
            return {'status': 'blocked', 'detail': '请先只读检查，并确认服务器的实际用户名。'}
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]*\$?', expected_user):
            raise ValueError('Invalid confirmed SSH username')
        args.append(expected_user)
    if action == 'restart-stale-network':
        expected_proxy = str(expected_proxy or '').strip()
        if not re.fullmatch(r'(?:http|https|socks5h?)://127\.0\.0\.1:\d{1,5}', expected_proxy):
            return {'status': 'blocked', 'detail': '当前 Codex 隧道代理地址无效，没有停止进程。'}
        args.append(expected_proxy)
    script = (resource_dir() / 'tools/codex-ide-remote.py').read_text(encoding='utf-8')
    try:
        result = ssh_run(cfg, args, timeout=35 if action in ('check', 'restart-stale-network') else 150,
                         input_text=script)
    except (OSError, subprocess.TimeoutExpired):
        return {'status': 'failed' if action == 'check' else 'unknown',
                'detail': ('SSH 操作未能完成；会话是否已退出未知，请先重新检查。' if action == 'restart-stale-network'
                           else 'SSH 操作未能完成；若已选择停止并修复，任务可能已经停止，安装结果尚未确认，请先重新检查，勿反复重试。')}
    for line in reversed((result.stdout or '').splitlines()):
        if line.startswith('NRT_IDE '):
            report = json.loads(line[len('NRT_IDE '):])
            if isinstance(report, dict):
                log('服务器扩展操作：' + str(report.get('detail') or report.get('status') or '完成'))
                return report
    return {'status': 'failed', 'detail': f'服务器扩展检查未返回有效结果（SSH exit {result.returncode}），未将其当作网络故障。'}


def diagnose(cfg: dict, log) -> dict:
    log('检查 VS Code 的 Codex 扩展界面（只读，不重启任何服务）')
    return {'local': diagnose_local(), 'remote': remote_action(cfg, 'check', log)}


def _code_running() -> bool:
    result = process_table(timeout=10)
    if result.returncode != 0:
        raise OSError('Cannot determine VS Code process state')
    names = {row[0].lower() for row in csv.reader((result.stdout or '').splitlines()) if row}
    if not names:
        raise OSError('Empty process inventory cannot prove VS Code is closed')
    return bool(names & {'code.exe', 'code - insiders.exe', 'code-insiders.exe'})


def _plain_path(path: Path, root: Path) -> None:
    path.resolve().relative_to(root.resolve())
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
            raise ValueError('Refusing linked cache paths')
        if part == root:
            return
    raise ValueError('Cache path outside VS Code profile')


def repair_local_cache(profile: Path | None = None) -> dict:
    """Rename only regenerable UI caches; never close VS Code or touch User storage."""
    profile = profile or _profile()
    moved: list[tuple[Path, Path]] = []
    try:
        if _code_running():
            return {'status': 'blocked', 'detail': 'VS Code 仍在运行。为避免影响工作，本次没有修改缓存。请等任务结束后正常关闭 VS Code 再执行。'}
        stamp = uuid.uuid4().hex
        for parts in CACHE_PARTS:
            target = profile.joinpath(*parts)
            if not target.exists():
                continue
            _plain_path(target, profile)
            if not target.is_dir():
                raise ValueError('Expected a cache directory')
            backup = target.with_name(target.name + '.nrt-backup-' + stamp)
            _plain_path(backup, profile)
            if _code_running():
                raise OSError('VS Code started during cache backup')
            target.rename(backup)
            moved.append((target, backup))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        rollback_failed = []
        for target, backup in reversed(moved):
            try:
                if target.exists():
                    raise OSError('Cache was recreated; preserve both copies')
                backup.rename(target)
            except OSError:
                rollback_failed.append(str(backup))
        return {'status': 'blocked' if not moved else 'failed',
                'detail': '缓存操作未完成，未能确定安全条件或路径不符合要求；已尝试恢复原缓存。',
                'reason': type(exc).__name__, 'remaining_backups': rollback_failed}
    if not moved:
        return {'status': 'no_changes', 'detail': '没有发现可重建的 VS Code 界面缓存，未修改任何文件。'}
    return {'status': 'needs_reload', 'detail': '界面缓存已备份，重新打开 VS Code 后会自动重建；仍需打开 Codex 侧栏确认恢复。',
            'backups': [str(backup) for _, backup in moved]}


def format_report(report: dict) -> str:
    lines = ['这条提示表示 Codex 界面未完成初始化，不能据此判定模型网络故障。',
             '只读检查不停止任务；只有明确选择“停止 Codex 并修复”才会中断当前 SSH 用户的 Codex 会话。',
             '不会重建隧道、清除账号或停止 VS Code Server。', '']
    for title, section in (('本机 VS Code', report.get('local') or {}), ('服务器 VS Code', report.get('remote') or {})):
        messages = {
            'files_ok_ui_unverified': '扩展文件静态检查通过；实际界面是否恢复尚未验证。',
            'extension_files_invalid': '发现扩展文件缺失或无效，可能影响界面启动。',
            'ui_failure_detected': '历史日志记录了 Codex 界面等待就绪超时，不能据此判断模型网络故障。',
            'extension_not_found': '未在标准服务器目录找到扩展，需结合 VS Code 扩展面板确认安装位置。',
        }
        detail = messages.get(section.get('status'), str(section.get('detail') or ''))
        if section.get('reason') == 'codex_running':
            detail = '服务器存在 Codex 进程，为避免影响任务，本次没有重装扩展。'
        elif section.get('reason') == 'process_state_unknown':
            detail = '无法确认服务器任务是否空闲，本次没有重装扩展。'
        lines.extend([title, detail])
        extensions = section.get('extensions') or []
        if 'extensions' in section and not extensions:
            lines.append('未找到该位置的扩展包；扩展也可能安装在另一端，请结合 VS Code 扩展面板确认。')
        for ext in extensions:
            lines.append(f"- 扩展：{ext.get('name') or ext.get('path') or 'openai.chatgpt'} 版本 {ext.get('version') or '未知'}")
            for issue in ext.get('issues') or []:
                lines.append('  文件检查：' + str(issue))
        signals = section.get('log_signals') or []
        if isinstance(signals, dict):
            counts = {key: value for key, value in (signals.get('counts') or {}).items() if value}
            lines.append('历史日志信号（不等于当前仍故障）：' + (
                json.dumps(counts, ensure_ascii=False) if counts else '本次读取范围未见已知信号'))
        elif signals:
            lines.append('历史日志信号（不等于当前仍故障）：' + json.dumps(signals, ensure_ascii=False))
        active = section.get('active_codex')
        if section.get('login_user'):
            lines.append(f"服务器账号：{section['login_user']}（UID {section.get('login_uid')}）")
        if active is not None:
            lines.append('服务器 Codex 进程检查：' + json.dumps(active, ensure_ascii=False))
        if section.get('backups'):
            lines.append('备份：' + json.dumps(section['backups'], ensure_ascii=False))
        if section.get('backup_location'):
            lines.append('扩展包备份：' + str(section['backup_location']))
        if section.get('stop_summary'):
            lines.append('Codex 停止结果：' + json.dumps(section['stop_summary'], ensure_ascii=False))
        if section.get('backup_status'):
            backup_labels = {'not_started': '尚未开始', 'prepared': '备份位置已准备，原目录尚未移动',
                             'moved': '旧目录已原子移到备份位置', 'retained': '完整旧目录备份已保留',
                             'restored': '旧目录已恢复原位', 'partial': '部分目录已移动，等待恢复',
                             'move_failed': '目录移动失败', 'disabled': '本次不创建备份'}
            value = section['backup_status']
            lines.append('扩展目录备份状态：' + backup_labels.get(value, str(value)))
        if section.get('rollback_status'):
            rollback_labels = {'not_needed': '无需恢复', 'restored': '已自动恢复旧目录',
                               'pending': '进程状态不允许自动恢复，备份已保留', 'failed': '自动恢复未完成，备份已保留',
                               'unavailable': '未创建备份，不执行自动回滚'}
            value = section['rollback_status']
            lines.append('失败恢复状态：' + rollback_labels.get(value, str(value)))
        lines.append('')
    lines.extend(['可选处理：',
                  '1. renderer_ready_timeout / Service Worker 等界面信号：任务结束后关闭 VS Code，再用“备份并重建本机界面缓存”。',
                  '2. 选择“停止 Codex 并修复服务器扩展”：核对实际用户名，仅终止该账号的 Codex 会话，随后直接覆盖安装官方扩展，不备份。当前任务会被中断。',
                  '3. 安装完成不代表界面已恢复；在确认没有其他重要编辑器任务后执行 Developer: Reload Window，再打开 Codex 侧栏验证。',
                  '如果日志没有明确原因或出现兼容性/系统库问题，需进一步查看 VS Code 开发者工具；本工具不会盲目清空远端服务。'])
    return '\n'.join(lines)
