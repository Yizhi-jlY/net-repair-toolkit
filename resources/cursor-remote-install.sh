#!/usr/bin/env bash
# Install the Cursor remote SSH server that matches the Windows client.
# Usage: bash cursor-remote-install.sh check|install|extract COMMIT REALCOMMIT [urls or tarball]
set -euo pipefail
mode=${1:?mode}
commit=${2:?commit}
real=${3:-$commit}
shift 3 || true
[[ "$commit" =~ ^[a-fA-F0-9]{20,}$ ]] || { echo "CURSOR_FAIL bad_commit"; exit 2; }

base="$HOME/.cursor-server/bin"
dest="$base/$commit"
dest_real="$base/$real"
dest_nested="$base/linux-x64/$commit"
tarball="$HOME/.cursor-server/nrt-vscode-reh.tar.gz"
mkdir -p "$HOME/.cursor-server"

is_complete() {
  local d=${1:-}
  [[ -n "$d" && -d "$d" ]] || return 1
  [[ -x "$d/node" || -x "$d/bin/node" ]] || return 1
  [[ -e "$d/bin/cursor-server" || -e "$d/bin/code-server" || -e "$d/out/server-main.js" \
     || -e "$d/out/vs/server/node/server.main.js" || -e "$d/out/vs/code/node/cli.js" ]] || return 1
  return 0
}

report_ok() {
  echo "CURSOR_OK path=$1 commit=$commit"
}

# Never rm -rf an existing server tree; a live Cursor session may have those files open.
link_aliases() {
  local src=$1
  mkdir -p "$base/linux-x64"
  if [[ "$src" != "$dest" ]] && ! is_complete "$dest"; then
    ln -sfn "$src" "$dest" || true
  fi
  if [[ "$real" != "$commit" && "$src" != "$dest_real" ]] && ! is_complete "$dest_real"; then
    ln -sfn "$commit" "$dest_real" || ln -sfn "$src" "$dest_real" || true
  fi
  if [[ "$src" != "$dest_nested" ]] && ! is_complete "$dest_nested"; then
    ln -sfn "../$commit" "$dest_nested" || ln -sfn "$src" "$dest_nested" || true
  fi
}

complete_src=""
if is_complete "$dest"; then
  complete_src=$dest
elif is_complete "$dest_real"; then
  complete_src=$dest_real
elif is_complete "$dest_nested"; then
  complete_src=$dest_nested
fi

if [[ -n "$complete_src" ]]; then
  if [[ "$mode" != check ]]; then
    link_aliases "$complete_src"
  fi
  report_ok "$complete_src"
  exit 0
fi

if [[ "$mode" == check ]]; then
  echo "CURSOR_MISSING commit=$commit real=$real"
  exit 0
fi

extract_tarball() {
  local archive=$1
  [[ -f "$archive" ]] || return 1
  local tmp
  tmp=$(mktemp -d "$HOME/.cursor-server/nrt-extract.XXXXXX")
  tar -xzf "$archive" -C "$tmp"
  local nodefile
  nodefile=$(set +o pipefail; find "$tmp" -type f -name node | head -n 1)
  if [[ -z "$nodefile" ]]; then
    rm -rf "$tmp"
    echo "CURSOR_FAIL extract_no_node"
    return 1
  fi
  local srcdir
  srcdir=$(dirname "$nodefile")
  if [[ "$(basename "$srcdir")" == "bin" && -f "$srcdir/../product.json" ]]; then
    srcdir=$(dirname "$srcdir")
  fi
  mkdir -p "$base"
  if [[ -L "$dest" ]]; then
    rm -f "$dest"
  fi
  mkdir -p "$dest"
  cp -a "$srcdir"/. "$dest"/
  chmod +x "$dest/node" 2>/dev/null || true
  chmod +x "$dest/bin/cursor-server" 2>/dev/null || true
  chmod +x "$dest/bin/code-server" 2>/dev/null || true
  rm -rf "$tmp"
  if ! is_complete "$dest"; then
    echo "CURSOR_FAIL incomplete_after_extract"
    return 1
  fi
  link_aliases "$dest"
  echo "CURSOR_INSTALLED path=$dest commit=$commit"
  return 0
}

if [[ "$mode" == extract ]]; then
  archive=${1:-$tarball}
  extract_tarball "$archive"
  exit $?
fi

if [[ -f "$tarball" ]] && [[ "$(stat -c%s "$tarball" 2>/dev/null || echo 0)" -gt 80000000 ]]; then
  echo "CURSOR_RETRY local_tarball"
  if extract_tarball "$tarball"; then
    exit 0
  fi
fi

download_one() {
  local url=$1
  echo "CURSOR_DOWNLOAD $url"
  rm -f "$tarball"
  if command -v curl >/dev/null 2>&1; then
    curl --noproxy '*' -L --fail --retry 2 --connect-timeout 20 --max-time 240 -o "$tarball" "$url"
  elif command -v wget >/dev/null 2>&1; then
    wget --no-proxy --timeout=20 --tries=2 -O "$tarball" "$url"
  else
    echo "CURSOR_FAIL no_curl_wget"
    return 1
  fi
  local size
  size=$(stat -c%s "$tarball" 2>/dev/null || echo 0)
  [[ "$size" -gt 80000000 ]]
}

ok=0
for url in "$@"; do
  if download_one "$url"; then
    if extract_tarball "$tarball"; then
      ok=1
      break
    fi
  fi
  echo "CURSOR_RETRY next_url"
done

if [[ "$ok" -ne 1 ]]; then
  echo "CURSOR_FAIL download"
  exit 1
fi
exit 0
