"""Read-only remote process summary. Never emits tokens, argv or raw environment."""
import json
import os
from pathlib import Path
import sys


def inspect_processes(expected, proc_root=Path('/proc')):
    summary = {'codex_processes': 0, 'matching_proxy': 0, 'needs_restart': 0, 'unreadable': 0}
    for process in proc_root.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            if (process / 'comm').read_text().strip() != 'codex':
                continue
            summary['codex_processes'] += 1
            raw = (process / 'environ').read_bytes()
            env = dict(part.split(b'=', 1) for part in raw.split(b'\0') if b'=' in part)
            # HTTPS is what both sign-in and model requests need. NO_PROXY can bypass it.
            proxy = env.get(b'https_proxy') or env.get(b'HTTPS_PROXY') or env.get(b'all_proxy') or env.get(b'ALL_PROXY')
            bypass = env.get(b'no_proxy', env.get(b'NO_PROXY', b'')).decode(errors='replace')
            bypasses_openai = any(
                item.strip().lstrip('.').lower() in ('*', 'openai.com', 'auth.openai.com', 'chatgpt.com')
                for item in bypass.split(',')
            )
            if proxy == expected.encode() and not bypasses_openai:
                summary['matching_proxy'] += 1
            else:
                summary['needs_restart'] += 1
        except (OSError, ValueError):
            summary['unreadable'] += 1
    return summary


if __name__ == '__main__':
    print('CNRUNTIME ' + json.dumps(inspect_processes(sys.argv[1]), separators=(',', ':')))
