#!/usr/bin/env bash
# Managed by codex-network.py. No credentials are read by this installer.
set -euo pipefail
mode=${1:?mode required}
port=${2:?port required}
scheme=${3:-http}
[[ "$port" =~ ^[0-9]+$ ]] && ((port > 1024 && port < 65536)) || exit 2
case "$scheme" in http|https|socks5h|socks4a) ;; *) exit 2 ;; esac
command -v python3 >/dev/null
command -v curl >/dev/null

python3 - "$mode" "$port" "$scheme" <<'PY'
import datetime
import hashlib
import json
import os
import pathlib
import re
import sys

mode, port, scheme = sys.argv[1:]
home = pathlib.Path.home()
directory = home / '.config/codex-network'
begin = '# >>> codex adaptive network >>>'
end = '# <<< codex adaptive network <<<'
stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')

def update(path, content):
    if path.is_symlink():
        path = path.resolve(strict=True)
    old = path.read_bytes() if path.exists() else b''
    new = content.encode('utf-8')
    if old == new:
        return
    if path.exists():
        tag = hashlib.sha256(str(path).encode()).hexdigest()[:8]
        backup = directory / ('backup-' + path.name + '-' + tag + '-' + stamp)
        backup.write_bytes(old)
        backup.chmod(0o600)
    temp = path.with_name(path.name + '.codex-network.tmp')
    temp.write_bytes(new)
    temp.chmod(path.stat().st_mode & 0o777 if path.exists() else 0o600)
    temp.replace(path)

def strip_block(text):
    if begin not in text and end not in text:
        return text
    if text.count(begin) != 1 or text.count(end) != 1:
        raise RuntimeError('Malformed managed block; refusing to change startup file')
    start = text.index(begin)
    finish = text.index(end) + len(end)
    if finish < len(text) and text[finish] == '\n':
        finish += 1
    if finish < start:
        raise RuntimeError('Malformed managed block order')
    return text[:start] + text[finish:]

directory.mkdir(parents=True, exist_ok=True, mode=0o700)
directory.chmod(0o700)
paths = [home / '.bashrc', home / '.profile', home / '.zshrc']
# Bash skips .profile when either of these login files already exists.
paths.extend(p for p in (home / '.bash_profile', home / '.bash_login') if p.exists())
legacy = home / '.config/clash-tunnel/env.sh'
if legacy.exists():
    paths.append(legacy)
# Validate all files before writing any of them. Preserve UTF-8 and shebangs.
contents = {p: strip_block(p.read_text(encoding='utf-8') if p.exists() else '') for p in paths}
created_file = directory / 'created-files.json'
created = json.loads(created_file.read_text()) if created_file.exists() else []

# Codex loads CODEX_HOME/.env and overrides the inherited environment with it.
# A .env that pins a loopback proxy port goes stale whenever the adaptive port
# changes, silently breaking every Codex session. Comment out pins that no
# longer match the current tunnel port; the env.sh hook stays authoritative.
PROXY_PIN = re.compile(
    r'^\s*(?:export\s+)?[A-Za-z_]*'
    r'(?:https?_proxy|all_proxy|wss?_proxy)[A-Za-z_]*'
    r'\s*=\s*["\']?[A-Za-z0-9]+://127\.0\.0\.1:(\d+)["\']?\s*(?:#.*)?$',
    re.IGNORECASE)

def sanitize_env_files():
    candidates = [home / '.codex' / '.env']
    custom = os.environ.get('CODEX_HOME')
    if custom:
        candidates.append(pathlib.Path(custom) / '.env')
    for pattern in ('codex-home*/.env', '*/codex-home*/.env'):
        candidates.extend(home.glob(pattern))
    seen = set()
    for path in candidates:
        if str(path) in seen or path.is_symlink() or not path.is_file():
            continue
        seen.add(str(path))
        try:
            lines = path.read_text(encoding='utf-8').splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        out = []
        changed = False
        for line in lines:
            match = PROXY_PIN.match(line)
            if match and match.group(1) != port and not line.lstrip().startswith('#'):
                changed = True
                out.append('# disabled by codex-network.py ' + stamp
                           + ': stale pinned proxy port ' + match.group(1)
                           + '; adaptive proxy comes from ~/.config/codex-network/env.sh')
                out.append('# ' + line)
            else:
                out.append(line)
        if not changed:
            continue
        tag = hashlib.sha256(str(path).encode()).hexdigest()[:8]
        backup = directory / ('backup-' + path.name + '-' + tag + '-' + stamp)
        backup.write_bytes(path.read_bytes())
        backup.chmod(0o600)
        temp = path.with_name(path.name + '.codex-network.tmp')
        temp.write_text('\n'.join(out) + '\n', encoding='utf-8')
        temp.chmod(path.stat().st_mode & 0o777)
        temp.replace(path)
        print('CODEX_ENV_SANITIZED ' + str(path))

if mode == 'install':
    env = '''# Managed by codex-network.py
# Clear only proxy values previously exported by this tool, including inherited tmux values.
if [ -n "${CODEX_NETWORK_PROXY:-}" ]; then
    [ "${http_proxy:-}" = "$CODEX_NETWORK_PROXY" ] && unset http_proxy
    [ "${https_proxy:-}" = "$CODEX_NETWORK_PROXY" ] && unset https_proxy
    [ "${HTTP_PROXY:-}" = "$CODEX_NETWORK_PROXY" ] && unset HTTP_PROXY
    [ "${HTTPS_PROXY:-}" = "$CODEX_NETWORK_PROXY" ] && unset HTTPS_PROXY
    [ "${all_proxy:-}" = "$CODEX_NETWORK_PROXY" ] && unset all_proxy
    [ "${ALL_PROXY:-}" = "$CODEX_NETWORK_PROXY" ] && unset ALL_PROXY
    [ "${ws_proxy:-}" = "$CODEX_NETWORK_PROXY" ] && unset ws_proxy
    [ "${wss_proxy:-}" = "$CODEX_NETWORK_PROXY" ] && unset wss_proxy
    [ "${WS_PROXY:-}" = "$CODEX_NETWORK_PROXY" ] && unset WS_PROXY
    [ "${WSS_PROXY:-}" = "$CODEX_NETWORK_PROXY" ] && unset WSS_PROXY
    [ "${no_proxy:-}" = 'localhost,127.0.0.1,::1' ] && unset no_proxy
    [ "${NO_PROXY:-}" = 'localhost,127.0.0.1,::1' ] && unset NO_PROXY
    :
fi
unset CODEX_NETWORK_ACTIVE CODEX_NETWORK_PROXY
if [ -r "$HOME/.config/codex-network/enabled" ] && \\
   (command -v ss >/dev/null 2>&1 && ss -H -ltn 'sport = :PORT' 2>/dev/null | grep -q '127.0.0.1:PORT'); then
    export http_proxy='SCHEME://127.0.0.1:PORT'
    export https_proxy="$http_proxy" HTTP_PROXY="$http_proxy" HTTPS_PROXY="$http_proxy"
    export all_proxy="$http_proxy" ALL_PROXY="$http_proxy"
    export ws_proxy="$http_proxy" wss_proxy="$http_proxy" WS_PROXY="$http_proxy" WSS_PROXY="$http_proxy"
    export no_proxy='localhost,127.0.0.1,::1' NO_PROXY='localhost,127.0.0.1,::1'
    export CODEX_NETWORK_ACTIVE=1 CODEX_NETWORK_PROXY="$http_proxy"
fi
# Sourcing under a caller's set -e must succeed even while the tunnel is down.
:
'''.replace('PORT', port).replace('SCHEME', scheme)
    update(directory / 'env.sh', env)
    (directory / 'enabled').touch(mode=0o600)
    hook = begin + '\n[ -r "$HOME/.config/codex-network/env.sh" ] && . "$HOME/.config/codex-network/env.sh"\n'
    for path, original in contents.items():
        if not path.exists() and str(path) not in created:
            created.append(str(path))
        block = hook
        if path == legacy:
            block += '[ "${CODEX_NETWORK_ACTIVE:-}" = 1 ] && return 0\n'
        block += end + '\n'
        if original.startswith('#!') and '\n' in original:
            first, rest = original.split('\n', 1)
            updated = first + '\n' + block + rest
        else:
            updated = block + original
        update(path, updated)
    created_file.write_text(json.dumps(created))
    created_file.chmod(0o600)
    sanitize_env_files()
    print('REMOTE_CONFIG_INSTALLED port=' + port + ' scheme=' + scheme)
elif mode == 'uninstall':
    for path, content in contents.items():
        if path.exists():
            if str(path) in created and content == '' and not path.is_symlink():
                path.unlink()
            else:
                update(path, content)
    (directory / 'enabled').unlink(missing_ok=True)
    created_file.unlink(missing_ok=True)
    print('REMOTE_HOOKS_REMOVED backups=' + str(directory))
else:
    raise SystemExit('Unknown installer mode')
PY
