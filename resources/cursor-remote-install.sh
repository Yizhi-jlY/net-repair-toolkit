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
tarball="$HOME/.cursor-server/nrt-vscode-reh-$commit.tar.gz"
legacy_tarball="$HOME/.cursor-server/nrt-vscode-reh.tar.gz"
mkdir -p "$HOME/.cursor-server"

get_server_commit() {
  local d=${1:-}
  local p=""
  if [[ -f "$d/product.json" ]]; then
    p="$d/product.json"
  elif [[ -f "$d/../product.json" ]]; then
    p="$d/../product.json"
  fi
  if [[ -n "$p" ]]; then
    grep -oE '"commit"\s*:\s*"[^"]+"' "$p" 2>/dev/null | head -n 1 | cut -d'"' -f4 || echo ""
  fi
}

is_complete() {
  local d=${1:-}
  [[ -n "$d" && -d "$d" ]] || return 1
  [[ -x "$d/node" || -x "$d/bin/node" ]] || return 1
  [[ -e "$d/bin/cursor-server" || -e "$d/bin/code-server" || -e "$d/out/server-main.js" \
     || -e "$d/out/vs/server/node/server.main.js" || -e "$d/out/vs/code/node/cli.js" ]] || return 1
  # Verify product.json commit if present
  local c
  c=$(get_server_commit "$d")
  if [[ -n "$c" ]]; then
    if [[ "$c" != "$commit" && "$c" != "$real" ]]; then
      return 1
    fi
  fi
  return 0
}

kill_stale_processes() {
  local target_dir=${1:-}
  if [[ -n "$target_dir" && -d "$target_dir" ]]; then
    fuser -k -9 "$target_dir" 2>/dev/null || true
    pkill -9 -f "node.*$target_dir" 2>/dev/null || true
  fi
  pkill -9 -f "node.*out/server-main.js" 2>/dev/null || true
  pkill -9 -f "bin/cursor-server" 2>/dev/null || true
  pkill -9 -f "multiplex-server" 2>/dev/null || true
  pgrep -f "node.*$commit" 2>/dev/null | grep -v "^$$$" | xargs -r kill -9 2>/dev/null || true
  if [[ "$real" != "$commit" ]]; then
    pgrep -f "node.*$real" 2>/dev/null | grep -v "^$$$" | xargs -r kill -9 2>/dev/null || true
  fi
  sleep 1
}

clean_invalid_target() {
  local target=$1
  if [[ -L "$target" ]]; then
    rm -f "$target" 2>/dev/null || true
  elif [[ -e "$target" ]] && ! is_complete "$target"; then
    echo "CURSOR_PURGE_MISMATCH path=$target"
    kill_stale_processes "$target"
    rm -rf "$target" 2>/dev/null || true
    if [[ -d "$target" ]] && ! is_complete "$target"; then
      local trash="$HOME/.cursor-server/.trash-$(date +%s%N 2>/dev/null || date +%s)"
      mv "$target" "$trash" 2>/dev/null || true
      rm -rf "$target" 2>/dev/null || true
    fi
  fi
}

report_ok() {
  echo "CURSOR_OK path=$1 commit=$commit"
}

link_aliases() {
  local src=$1
  mkdir -p "$base/linux-x64"
  if [[ "$src" != "$dest" ]] && ! is_complete "$dest"; then
    rm -rf "$dest" 2>/dev/null || true
    ln -sfn "$src" "$dest" || true
  fi
  if [[ "$real" != "$commit" && "$src" != "$dest_real" ]] && ! is_complete "$dest_real"; then
    rm -rf "$dest_real" 2>/dev/null || true
    ln -sfn "$commit" "$dest_real" || ln -sfn "$src" "$dest_real" || true
  fi
  if [[ "$src" != "$dest_nested" ]] && ! is_complete "$dest_nested"; then
    rm -rf "$dest_nested" 2>/dev/null || true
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
  found_c=""
  for cand in "$dest" "$dest_nested" "$dest_real"; do
    if [[ -d "$cand" ]]; then
      fc=$(get_server_commit "$cand")
      if [[ -n "$fc" ]]; then
        found_c=$fc
        break
      fi
    fi
  done
  if [[ -n "$found_c" ]]; then
    echo "CURSOR_MISMATCH found=$found_c expected=$commit real=$real"
  else
    echo "CURSOR_MISSING commit=$commit real=$real"
  fi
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
  local extracted_commit
  extracted_commit=$(get_server_commit "$srcdir")
  if [[ -n "$extracted_commit" && "$extracted_commit" != "$commit" && "$extracted_commit" != "$real" ]]; then
    rm -rf "$tmp"
    echo "CURSOR_FAIL archive_mismatch_commit found=$extracted_commit expected=$commit"
    rm -f "$archive"
    return 1
  fi

  mkdir -p "$base"
  clean_invalid_target "$dest"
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
  kill_stale_processes "$dest"
  echo "CURSOR_INSTALLED path=$dest commit=$commit"
  return 0
}

if [[ "$mode" == extract ]]; then
  archive=${1:-$tarball}
  extract_tarball "$archive"
  exit $?
fi

# Clean invalid/mismatched targets before attempting download/install
clean_invalid_target "$dest"
clean_invalid_target "$dest_nested"
if [[ "$real" != "$commit" ]]; then
  clean_invalid_target "$dest_real"
fi

# Clean legacy unversioned tarball if its commit doesn't match
if [[ -f "$legacy_tarball" ]]; then
  leg_commit=$(tar -xzOf "$legacy_tarball" vscode-reh-linux-x64/product.json 2>/dev/null | grep -oE '"commit"\s*:\s*"[^"]+"' | head -n 1 | cut -d'"' -f4 || echo "")
  if [[ -n "$leg_commit" && "$leg_commit" != "$commit" && "$leg_commit" != "$real" ]]; then
    rm -f "$legacy_tarball"
  fi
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
