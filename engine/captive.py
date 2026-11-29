"""Cafe / public Wi-Fi captive portal: leftover proxy/VPN blocks the login page."""
from __future__ import annotations

import re
import socket
import time
import webbrowser
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse

from . import abc_local, cisco
from .common import APP_DIR, run, save_config, tcp_open
from .check_round import round_cached

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
NEVERSSL = "http://neverssl.com/"
# Generic HTTP probes used by Windows / iOS / Android / Firefox. Any cafe Wi-Fi
# may hijack or redirect these to *its own* login page. Do not hardcode a school.
DETECT_URLS = (
    NEVERSSL,
    "http://www.gstatic.com/generate_204",
    "http://connectivitycheck.gstatic.com/generate_204",
    "http://www.msftconnecttest.com/redirect",
    "http://www.msftconnecttest.com/connecttest.txt",
    "http://captive.apple.com/hotspot-detect.html",
    "http://detectportal.firefox.com/canonical.html",
    "http://clients3.google.com/generate_204",
)
DETECT_HOST_MARKERS = (
    "neverssl", "msftconnecttest", "captive.apple", "gstatic.com",
    "detectportal.firefox", "clients3.google", "connectivitycheck",
    "generate_204", "connecttest", "hotspot-detect",
)
MSFT = "http://www.msftconnecttest.com/connecttest.txt"
APPLE = "http://captive.apple.com/hotspot-detect.html"
FOUND_METHODS = ("redirect", "html", "hijack", "dns", "gateway", "hint")
# Cafe portals often listen on these HTTP ports. Software tries them itself; user does not fill them.
CAPTIVE_PORTS = (80, 8080, 8088, 8000, 8888, 8800, 8090)
TRACKING_KEYS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "fbclid", "gclid", "msclkid", "dclid", "twclid", "igshid",
    "mc_cid", "mc_eid", "spm", "scm", "_ga", "_gl", "_gid",
    "ref", "referer", "referrer", "from_wecom",
})

_PS_LINK = r"""
$skip = 'aTrust|Sangfor|Cisco AnyConnect|Cisco Secure Client|TAP-Windows|Wintun|WireGuard|Loopback|Bluetooth|vEthernet|Pseudo|VMware|Hyper-V|VirtualBox'
$up = @(Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -notmatch $skip })
$wifi = @($up | Where-Object { $_.MediaType -match '802.11' -or $_.InterfaceDescription -match 'Wi-Fi|Wireless|WLAN|802.11' })
$a = $null
if ($wifi.Count) { $a = $wifi[0] } elseif ($up.Count) { $a = $up[0] }
if (-not $a) { Write-Output 'NONE'; exit 0 }
$ip = (
  Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -EA SilentlyContinue |
  Where-Object { $_.IPAddress -notlike '169.254*' } |
  Select-Object -First 1
).IPAddress
$gw = (Get-NetRoute -InterfaceIndex $a.ifIndex -DestinationPrefix '0.0.0.0/0' -EA SilentlyContinue | Select-Object -First 1).NextHop
$prof = Get-NetConnectionProfile -InterfaceIndex $a.ifIndex -EA SilentlyContinue
$dns = @(
  Get-DnsClientServerAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -EA SilentlyContinue |
  Select-Object -ExpandProperty ServerAddresses -EA SilentlyContinue
) -join ','
Write-Output ('NAME={0}|IP={1}|GW={2}|CONN={3}|SSID={4}|IDX={5}|DNS={6}' -f $a.Name, $ip, $gw, $prof.IPv4Connectivity, $prof.Name, $a.ifIndex, $dns)
"""

_CACHE: dict = {"info": {}, "awaiting_user_login": False}


def last() -> dict:
    return dict(_CACHE.get("info") or {})


def awaiting_user_login() -> bool:
    return bool(_CACHE.get("awaiting_user_login"))


def mark_awaiting_login(flag: bool = True) -> None:
    _CACHE["awaiting_user_login"] = bool(flag)


@round_cached
def link_info() -> dict:
    try:
        from .win32_net import get_primary_link
        link = get_primary_link()
        if link.get("present"):
            return link
    except Exception:
        pass
    result = run(["powershell", "-NoProfile", "-Command", _PS_LINK], timeout=20)
    text = (result.stdout or "").strip().splitlines()
    line = next((x for x in reversed(text) if x.strip()), "")
    if not line or line == "NONE" or "NAME=" not in line:
        return {"present": False, "ip": "", "gateway": "", "conn": "", "ssid": "", "name": "", "idx": "", "dns": []}
    fields = dict(part.split("=", 1) for part in line.split("|") if "=" in part)
    ip = (fields.get("IP") or "").strip()
    gw = (fields.get("GW") or "").strip()
    dns = [
        part.strip()
        for part in (fields.get("DNS") or "").split(",")
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", part.strip())
    ]
    return {
        "present": True,
        "name": (fields.get("NAME") or "").strip(),
        "ip": ip,
        "gateway": gw,
        "dns": dns,
        "conn": (fields.get("CONN") or "").strip(),
        "ssid": (fields.get("SSID") or "").strip(),
        "idx": (fields.get("IDX") or "").strip(),
        "has_ip": bool(re.match(r"\d+\.\d+\.\d+\.\d+", ip)),
        "has_gw": bool(re.match(r"\d+\.\d+\.\d+\.\d+", gw)),
    }


def _curl_direct(url: str, timeout: int = 8) -> dict:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    body = APP_DIR / "captive-body.txt"
    hdr = APP_DIR / "captive-hdr.txt"
    for p in (body, hdr):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
    cmd = [
        "curl.exe", "-sS", "--noproxy", "*", "--max-redirs", "0",
        "-A", UA, "-D", str(hdr), "-o", str(body),
        "-w", "%{http_code}|%{redirect_url}|%{url_effective}",
        "--connect-timeout", "5", "--max-time", str(timeout),
        url,
    ]
    r = run(cmd, timeout=timeout + 4)
    out = (r.stdout or "").strip().splitlines()
    token = out[-1] if out else ""
    parts = token.split("|")
    code = None
    redir = ""
    if len(parts) >= 1:
        try:
            code = int(parts[0])
        except ValueError:
            code = None
    if len(parts) >= 2:
        redir = parts[1].strip()
    raw = b""
    try:
        if body.is_file():
            raw = body.read_bytes()[:8000]
    except OSError:
        raw = b""
    text = raw.decode("utf-8", errors="replace")
    headers = ""
    try:
        if hdr.is_file():
            headers = hdr.read_text(encoding="utf-8", errors="replace")[:2000]
    except OSError:
        headers = ""
    loc = ""
    for line in headers.splitlines():
        if line.lower().startswith("location:"):
            loc = line.split(":", 1)[-1].strip()
            break
    err = ""
    if r.returncode != 0 and code is None:
        err = ((r.stderr or r.stdout or "fail").strip().replace("\n", " "))[:120]
    return {
        "url": url,
        "code": code,
        "redirect": redir or loc,
        "body": text,
        "err": err,
        "ok_run": r.returncode == 0 or code is not None,
    }


def _looks_html(text: str) -> bool:
    low = (text or "").lower()
    return any(x in low for x in ("<html", "<!doctype", "<head", "<body", "<form", "<meta", "<div"))


def _looks_login_html(text: str) -> bool:
    raw = text or ""
    low = raw.lower()
    strong = (
        "验证码", "短信", "上网认证", "访客认证", "认证登录", "用户登录",
        'type="password"', "type='password'",
        "wifidog", "wispr",
    )
    if any(x in raw or x in low for x in strong):
        return True
    if "<form" in low and any(
        x in raw or x in low for x in ("登录", "认证", "password", "username", "user name", "login", "auth")
    ):
        return True
    return False


def _internet_ok(probe: dict) -> bool:
    body = probe.get("body") or ""
    code = probe.get("code")
    if code == 200 and "Microsoft Connect Test" in body:
        return True
    if code == 200 and body.strip() == "Success":
        return True
    return False


def _is_public_ok_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    suffixes = (
        "microsoft.com", "msftconnecttest.com", "msftncsi.com",
        "google.com", "gstatic.com", "googleapis.com",
        "apple.com", "icloud.com",
        "firefox.com", "mozilla.org", "mozilla.com",
        "neverssl.com",
        "baidu.com", "bdstatic.com",
        "bing.com", "live.com", "office.com", "msn.com",
    )
    return any(host == item or host.endswith("." + item) for item in suffixes)


def _portal_url(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    if not host:
        return False
    if host.startswith(("10.", "192.168.", "127.", "100.64.")):
        return True
    if re.match(r"172\.(1[6-9]|2\d|3[01])\.", host):
        return True
    if _is_public_ok_host(host):
        return False
    return any(x in host for x in ("login", "portal", "gateway", "wifidog", "auth", "captive", "wispr"))


def _portal_hit(probe: dict) -> bool:
    code = probe.get("code")
    redir = (probe.get("redirect") or "").strip()
    if redir and _portal_url(redir):
        return True
    if code in (301, 302, 303, 307, 308) and _portal_url(redir or probe.get("url") or ""):
        return True
    if _looks_login_html(probe.get("body") or ""):
        return True
    return False


def _is_detect_url(url: str) -> bool:
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    hay = f"{host} {path}"
    return any(marker in hay for marker in DETECT_HOST_MARKERS)


def _expected_online(probe: dict) -> bool:
    """True when a well-known captive-detect URL behaves as 'internet already works'."""
    url = probe.get("url") or ""
    code = probe.get("code")
    body = probe.get("body") or ""
    redir = (probe.get("redirect") or "").strip()
    host = (urlparse(url).hostname or "").lower()
    path = (urlparse(url).path or "").lower()
    dest_host = (urlparse(urljoin(url, redir)).hostname or "").lower() if redir else ""
    if "generate_204" in path or "generate_204" in url.lower():
        return code == 204
    if "connecttest.txt" in path:
        return code == 200 and "Microsoft Connect Test" in body
    if "msftconnecttest.com" in host and "redirect" in path:
        return dest_host == "go.microsoft.com" or "fwlink" in redir.lower()
    if "captive.apple" in host:
        return code == 200 and "success" in body.strip().lower() and not (dest_host and dest_host != host)
    if "detectportal.firefox" in host:
        text = body.lower()
        if dest_host.endswith(("mozilla.org", "firefox.com")):
            return True
        return code == 200 and (
            "success" in text or "support.mozilla.org" in text
        ) and not (dest_host and dest_host != host and not dest_host.endswith(("mozilla.org", "firefox.com")))
    if "neverssl" in host:
        if dest_host and "neverssl" not in dest_host:
            return False
        return code == 200 and not _looks_login_html(body)
    if "baidu.com" in host:
        if dest_host and "baidu" not in dest_host:
            return False
        return code in (200, 301, 302, 303)
    return False


def _is_portal_target(url: str) -> bool:
    """Unknown / LAN hosts can be this Wi-Fi's login page. Public check hosts cannot."""
    if not url or _is_detect_url(url):
        return False
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    if _private_ip(host):
        return True
    ip = _ipv4(host)
    if _private_ip(ip):
        return True
    if _is_public_ok_host(host):
        return False
    return True


def _private_ip(ip: str) -> bool:
    ip = (ip or "").strip()
    if ip.startswith(("10.", "192.168.", "127.", "100.64.")):
        return True
    return bool(re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip))


def _ipv4(host: str) -> str:
    host = (host or "").strip()
    if not host:
        return ""
    if re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        return host
    try:
        infos = socket.getaddrinfo(host, 80, socket.AF_INET, socket.SOCK_STREAM)
        return (infos[0][4][0] if infos else "") or ""
    except OSError:
        return ""


def _lan_hosts(gateway: str = "", dns=None, hint_seeds=None) -> list[str]:
    hosts: list[str] = []
    for item in [gateway, *(dns or [])]:
        text = (item or "").strip()
        if text and _private_ip(text) and not text.startswith("127.") and text not in hosts:
            hosts.append(text)
    for seed in hint_seeds or []:
        host = (urlparse(seed).hostname or "").strip()
        if not host:
            continue
        ip = host if _private_ip(host) else _ipv4(host)
        if ip and _private_ip(ip) and not ip.startswith("127.") and ip not in hosts:
            hosts.append(ip)
    return hosts[:3]


def _probe_lan_login(hosts: list[str], log=None) -> str:
    """Find a login page on this Wi-Fi's gateway/DNS by probing common HTTP ports."""
    for host in hosts:
        opened = [port for port in CAPTIVE_PORTS if tcp_open(host, port, 0.35)]
        if not opened:
            continue
        if log:
            log(f"自行探测 {host} 上开放的 HTTP 端口：" + ",".join(str(p) for p in opened))
        for port in opened:
            url = f"http://{host}/" if port == 80 else f"http://{host}:{port}/"
            probe = _curl_direct(url, timeout=4)
            body = probe.get("body") or ""
            redir = (probe.get("redirect") or "").strip()
            if redir:
                abs_url = urljoin(url, redir)
                if _is_portal_target(abs_url):
                    return abs_url
            if _login_page_ok(probe) or _looks_login_html(body):
                return url
            if _looks_html(body) and any(x in body for x in ("验证码", "上网认证", "访客认证", "wifidog", "captive")):
                return url
    return ""


def _force_http(url: str) -> str:
    text = (url or "").strip()
    if text.lower().startswith("https://"):
        return "http://" + text[8:]
    return text


def _http_candidates(url: str) -> list[str]:
    raw = (url or "").strip()
    if not raw:
        return []
    http = _force_http(raw)
    ordered = [http]
    if raw.lower().startswith("https://"):
        ordered.append(raw)
    host = urlparse(http).hostname or ""
    if host and not re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        ip = _ipv4(host)
        if ip:
            parsed = urlparse(http)
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            ordered.append(f"http://{ip}{path}")
    seen: set[str] = set()
    out: list[str] = []
    for item in ordered:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _extract_urls_from_html(html: str, base: str) -> list[str]:
    text = html or ""
    found: list[str] = []
    patterns = (
        r'http-equiv=["\']refresh["\'][^>]*content=["\'][^"\']*url=([^"\'>\s]+)',
        r'content=["\'][^"\']*url=([^"\'>\s]+)["\'][^>]*http-equiv=["\']refresh',
        r'(?:window\.)?location(?:\.href)?\s*=\s*[\'"]([^\'"]+)',
        r'<form[^>]+action=["\']([^"\']+)',
        r'href=["\']([^"\']+)["\']',
    )
    for rx in patterns:
        for match in re.finditer(rx, text, re.I):
            token = match.group(1).strip().strip("'\"")
            if not token or token.startswith(("#", "javascript:", "mailto:")):
                continue
            low = token.lower()
            if any(low.endswith(ext) for ext in (".css", ".js", ".png", ".jpg", ".gif", ".svg", ".ico", ".woff")):
                continue
            found.append(urljoin(base, token))
    return found


def _portal_path_score(url: str) -> int:
    path = (urlparse(url).path or "").lower()
    score = 0
    for word, points in (
        ("portal", 6), ("login", 6), ("auth", 5), ("wlan", 4),
        ("wifi", 3), ("srun", 5), ("wifidog", 5), ("wispr", 5),
    ):
        if word in path:
            score += points
    return score


def _unescape_paste(text: str) -> str:
    raw = (text or "").replace("\ufeff", "")
    raw = re.sub(r"[\u200b\u200c\u200d]", "", raw)
    raw = raw.replace("：", ":").replace("／", "/").replace("．", ".")
    for src, dst in (("&amp;", "&"), ("&quot;", '"'), ("&#39;", "'"), ("&lt;", "<"), ("&gt;", ">")):
        raw = raw.replace(src, dst)
    return raw.strip()


def _looks_nested_url(value: str) -> bool:
    text = unquote(value or "").strip().lower()
    if text.startswith(("http://", "https://", "//www.", "www.")):
        return True
    return "%3a%2f%2f" in (value or "").lower()


def _drop_junk_query(url: str) -> str:
    parsed = urlparse(url)
    kept = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        low = key.lower()
        if low in TRACKING_KEYS or low.startswith("utm_"):
            continue
        if _looks_nested_url(value):
            continue
        kept.append((key, value))
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.params, urlencode(kept), ""))


def _clean_glued_url(url: str) -> str:
    """Repair accidental paste repetitions like https://domainhttp//domain/home/ or domain.cnhttp//..."""
    raw = (url or "").strip().strip("《》<>\"'")
    if not raw:
        return ""
    # Case 1: https://byyt.ecnu.edu.cnhttp//byyt.ecnu.edu.cn/home/
    m = re.match(r"^(https?://[a-zA-Z0-9.-]+?)(https?[:/]+)([a-zA-Z0-9.-]+)(/.*)?$", raw, re.I)
    if m:
        first_prefix = m.group(1)
        glued_proto = m.group(2)
        second_host = m.group(3)
        path = m.group(4) or "/"
        scheme = "https" if "https" in (first_prefix[:6] + glued_proto).lower() else "http"
        return f"{scheme}://{second_host}{path}"
    # Case 2: glued in the middle without scheme prefix on second part
    m2 = re.match(r"^(https?://[a-zA-Z0-9.-]+?)(?:https?)+/*([a-zA-Z0-9.-]+)?(/.*)?$", raw, re.I)
    if m2:
        base = m2.group(1)
        tail_host = m2.group(2)
        path = m2.group(3) or "/"
        target_host = tail_host or base.split("://", 1)[1]
        scheme = base.split("://", 1)[0]
        return f"{scheme}://{target_host}{path}"
    return raw


def _extract_urls_from_text(text: str) -> list[str]:
    found: list[str] = []
    # Strip common enclosing punctuation like 《 》
    cleaned_text = (text or "").replace("《", " ").replace("》", " ")
    for match in re.finditer(r"https?://[^\s<>\"'\]\)，。；、]+", cleaned_text, re.I):
        token = match.group(0).rstrip(".,;，。、)]}>\"'《》")
        token = _clean_glued_url(token)
        found.append(token)
    if not found:
        host_re = (
            r"\b((?:\d{1,3}\.){3}\d{1,3}|"
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
            r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+)"
            r"(?::\d{2,5})?(?:/[^\s<>\"'《》]*)?"
        )
        for match in re.finditer(host_re, cleaned_text):
            token = match.group(0).rstrip(".,;，。、)]}>\"'《》")
            low = token.lower()
            if any(low.endswith(ext) for ext in (".exe", ".png", ".jpg", ".gif", ".css", ".js", ".zip", ".dll")):
                continue
            token = _clean_glued_url("http://" + token)
            found.append(token)
    seen: set[str] = set()
    out: list[str] = []
    for item in found:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _stripped_variants(url: str) -> list[str]:
    http = _force_http(url)
    parsed = urlparse(http)
    if not parsed.netloc:
        return []
    out: list[str] = []

    def add(item: str) -> None:
        item = (item or "").rstrip()
        if item and item not in out:
            out.append(item)

    no_frag = urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.params, parsed.query, ""))
    stripped = _drop_junk_query(no_frag)
    add(stripped)
    add(urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", "", "", "")))
    segs = [part for part in (parsed.path or "").split("/") if part]
    for count in range(len(segs) - 1, 0, -1):
        add(f"{parsed.scheme}://{parsed.netloc}/{'/'.join(segs[:count])}")
    add(f"{parsed.scheme}://{parsed.netloc}/")
    host = parsed.hostname or ""
    if host and not re.match(r"^\d+\.\d+\.\d+\.\d+$", host):
        ip = _ipv4(host)
        if _private_ip(ip):
            path = urlparse(stripped).path or "/"
            add(f"http://{ip}{path}")
            add(f"http://{ip}/")
    return out[:8]


def parse_user_hints(text: str) -> dict:
    """Turn a messy paste into login-page clues. Public sites are not treated as the portal."""
    notes: list[str] = []
    seeds: list[str] = []
    detect: list[str] = []
    hosts: list[str] = []
    raw_urls = _extract_urls_from_text(_unescape_paste(text))
    if not raw_urls:
        if (text or "").strip():
            notes.append("粘贴内容里没有识别出网址，将完全靠当前 Wi-Fi 自动搜索登录页")
        return {"seeds": [], "detect": [], "hosts": [], "notes": notes, "raw": []}
    for item in raw_urls:
        url = normalize_user_url(item)
        if not url:
            continue
        host = (urlparse(url).hostname or "").lower()
        if _is_detect_url(url) or _is_public_ok_host(host):
            detect.extend(_http_candidates(url)[:1])
            notes.append(f"「{host}」是公共检测站，不当成登录页，只用来看当前 Wi-Fi 会不会跳转")
            continue
        variants = _stripped_variants(url)
        first = variants[0] if variants else _force_http(url)
        if first != url and first != _force_http(url):
            notes.append(f"已去掉多余参数/片段：{url} → {first}")
        elif url.lower().startswith("https://"):
            notes.append(f"优先改用 HTTP：{_force_http(url)}")
        for variant in variants:
            if variant not in seeds:
                seeds.append(variant)
        if host and host not in hosts:
            hosts.append(host)
    return {"seeds": seeds, "detect": detect, "hosts": hosts, "notes": notes, "raw": raw_urls}


def normalize_user_url(text: str) -> str:
    """Pull one http(s) URL out of pasted text. Further junk stripping is parse_user_hints."""
    raw = _unescape_paste(text)
    if not raw:
        return ""
    found = _extract_urls_from_text(raw)
    raw = found[0] if found else raw.split()[0]
    raw = raw.rstrip(".,;，。")
    low = raw.lower()
    if low.startswith(("javascript:", "data:", "file:", "about:", "mailto:", "vbscript:")):
        return ""
    if re.match(r"^https?://", raw, re.I):
        return raw
    if "://" in raw:
        return ""
    if re.match(r"^[\w.-]+(?::\d+)?(/.*)?$", raw):
        return "http://" + raw
    return ""


def hint_for_ssid(cfg: dict | None, ssid: str = "") -> str:
    hints = (cfg or {}).get("portal_hints")
    key = (ssid or "").strip()
    if not key or not isinstance(hints, dict):
        return ""
    parsed = parse_user_hints(str(hints.get(key) or ""))
    seeds = parsed.get("seeds") or []
    if seeds:
        return seeds[0]
    return normalize_user_url(str(hints.get(key) or ""))


def remember_portal_hint(cfg: dict | None, ssid: str, url: str) -> None:
    parsed = parse_user_hints(url)
    text = (parsed.get("seeds") or [normalize_user_url(url)])[0] if (parsed.get("seeds") or url) else ""
    key = (ssid or "").strip()
    if not text or not key:
        return
    data = dict(cfg or {})
    hints = dict(data.get("portal_hints") or {}) if isinstance(data.get("portal_hints"), dict) else {}
    hints.pop(key, None)
    hints[key] = text
    while len(hints) > 12:
        hints.pop(next(iter(hints)))
    data["portal_hints"] = hints
    save_config(data)
    if cfg is not None:
        cfg["portal_hints"] = hints


def _login_page_ok(probe: dict) -> bool:
    if _expected_online(probe):
        return False
    err = (probe.get("err") or "").lower()
    code = probe.get("code")
    if code in (301, 302, 303, 307, 308):
        return False
    if any(x in err for x in ("connection", "reset", "closed", "refused", "timed out", "timeout")):
        if code in (None, 0):
            return False
    url = probe.get("url") or ""
    host = (urlparse(url).hostname or "").lower()
    body = probe.get("body") or ""
    ip = host if _private_ip(host) else _ipv4(host)
    lan = _private_ip(host) or _private_ip(ip)
    if lan and code in (200, 401, 403):
        return True
    if code in (200, 401, 403) and _looks_login_html(body):
        return True
    if _is_portal_target(url) and code in (200, 401, 403) and _looks_html(body):
        return True
    return False


def _follow_http(url: str, log=None, hops: int = 5) -> dict:
    """Follow Location hops, keeping HTTP. 301/302 is a clue, not the login page."""
    current = _force_http(url)
    last: dict = {"url": current, "code": None, "redirect": "", "body": "", "err": "empty"}
    seen: set[str] = set()
    for _ in range(max(1, hops)):
        if not current or current in seen:
            break
        seen.add(current)
        last = _curl_direct(current, timeout=6)
        last["url"] = current
        code = last.get("code")
        redir = (last.get("redirect") or "").strip()
        if code in (301, 302, 303, 307, 308) and redir:
            nxt = _force_http(urljoin(current, redir))
            if nxt and nxt not in seen and (_is_portal_target(nxt) or _same_login_host(current, nxt)):
                if log:
                    log(f"登录页继续跳转：{current} → {nxt}")
                current = nxt
                continue
        break
    last["final_url"] = current
    return last


def _same_login_host(a: str, b: str) -> bool:
    ha = (urlparse(a).hostname or "").lower()
    hb = (urlparse(b).hostname or "").lower()
    if ha and hb and ha == hb:
        return True
    ia, ib = _ipv4(ha), _ipv4(hb)
    return bool(ia and ib and ia == ib)


def _finalize_login_url(url: str, log=None) -> dict:
    followed = _follow_http(url, log)
    final = followed.get("final_url") or url
    if _login_page_ok(followed):
        return {"url": final, "ok": True, "probe": followed}
    for candidate in _http_candidates(final):
        if candidate == followed.get("url"):
            continue
        page = _follow_http(candidate, log)
        if _login_page_ok(page):
            return {"url": page.get("final_url") or candidate, "ok": True, "probe": page}
    return {"url": final, "ok": False, "probe": followed}


def discover_login_url(gateway: str = "", log=None, thorough: bool = True, hint: str = "", dns=None) -> dict:
    """Find whatever login page *this* Wi-Fi currently serves. User paste is only a clue."""
    parsed = parse_user_hints(hint) if hint else {"seeds": [], "detect": [], "notes": []}
    hint_seeds = list(parsed.get("seeds") or [])
    extra_detect = list(parsed.get("detect") or [])
    probes = list(extra_detect)
    for item in (DETECT_URLS if thorough else DETECT_URLS[:5]):
        if item not in probes:
            probes.append(item)
    chain: list[str] = []
    discovered = ""
    method = ""
    hijacked_probe = ""
    online_hits = 0

    for url in probes:
        probe = _curl_direct(url, timeout=6)
        if _expected_online(probe):
            online_hits += 1
            continue
        redir = (probe.get("redirect") or "").strip()
        if redir:
            abs_url = urljoin(url, redir)
            chain.append(f"{url} → {abs_url}")
            if log:
                log("检测页被转到：" + chain[-1])
            if _is_portal_target(abs_url):
                discovered = abs_url
                method = "redirect"
                break
        if _looks_login_html(probe.get("body") or "") or (
            _portal_hit(probe) and _looks_html(probe.get("body") or "")
        ):
            hijacked_probe = url
            method = "hijack"
            discovered = url
            if log:
                log(f"检测页 {url} 被当前 Wi-Fi 直接换成了登录页")
            break
        html_urls = [
            abs_url for abs_url in _extract_urls_from_html(probe.get("body") or "", url)
            if abs_url and _is_portal_target(abs_url) and not _is_detect_url(abs_url)
        ]
        html_urls.sort(key=_portal_path_score, reverse=True)
        if html_urls:
            abs_url = html_urls[0]
            chain.append(f"{url} HTML → {abs_url}")
            discovered = abs_url
            method = "html"
            if log:
                log("检测页 HTML 里出现登录地址：" + abs_url)
            break
        if discovered:
            break

    if not discovered:
        for host in ("neverssl.com", "www.msftconnecttest.com", "captive.apple.com"):
            ip = _ipv4(host)
            if ip and _private_ip(ip):
                discovered = f"http://{ip}/"
                method = "dns"
                if log:
                    log(f"DNS 把 {host} 指到内网 {ip}，按当前 Wi-Fi 给出的地址打开")
                break

    if not discovered and online_hits == 0:
        lan_url = _probe_lan_login(_lan_hosts(gateway, dns, hint_seeds), log)
        if lan_url:
            discovered = lan_url
            method = "gateway"
            if log:
                log("自行找到当前网络的登录页：" + lan_url)

    if not discovered and hint_seeds:
        if log:
            log("自动检测没拿到登录页，再按你提供的线索（已去掉多余部分）试")
        for seed in hint_seeds:
            probe = _curl_direct(seed, timeout=6)
            redir = (probe.get("redirect") or "").strip()
            if redir:
                abs_url = urljoin(seed, redir)
                if _is_portal_target(abs_url):
                    discovered = abs_url
                    method = "hint"
                    if log:
                        log(f"线索地址转到登录页：{seed} → {abs_url}")
                    break
            if _login_page_ok(probe) or _looks_login_html(probe.get("body") or ""):
                discovered = seed
                method = "hint"
                if log:
                    log("线索地址本身就是登录页：" + seed)
                break

    working = ""
    page_ok = False
    tried: list[str] = []
    candidates: list[str] = []
    for item in [discovered, hijacked_probe, *hint_seeds]:
        for candidate in _http_candidates(item):
            if candidate not in candidates:
                candidates.append(candidate)
    candidates.sort(key=_portal_path_score, reverse=True)
    for candidate in candidates:
        if not candidate or candidate in tried:
            continue
        tried.append(candidate)
        hit = _finalize_login_url(candidate, log)
        working_url = hit.get("url") or candidate
        if hit.get("ok"):
            working = working_url
            page_ok = True
            if not method:
                method = "hint"
            code = (hit.get("probe") or {}).get("code")
            if log:
                log(f"发现可打开的登录页：{working}（HTTP {code or '?'}）")
            break
        err = (hit.get("probe") or {}).get("err") or str((hit.get("probe") or {}).get("code") or "无响应")
        if log:
            log(f"候选登录页 {candidate} 还不是最终页面：{err}")

    if not page_ok and hijacked_probe:
        working = hijacked_probe
        page_ok = True
    if not working:
        working = NEVERSSL
        method = method or "probe"
        page_ok = False
    return {
        "url": working,
        "discovered": discovered,
        "ok": page_ok,
        "method": method,
        "chain": chain,
        "tried": tried,
        "online_hits": online_hits,
    }


def _open_url(url: str, log=None) -> None:
    target = _force_http(url) or NEVERSSL
    try:
        webbrowser.open(target)
    except Exception:
        run(["cmd", "/c", "start", "", target], timeout=10)
    if log:
        log(f"已在浏览器打开：{target}")


def _looks_guest(ssid: str, name: str = "") -> bool:
    text = f"{ssid} {name}".lower()
    return any(
        x in text
        for x in ("guest", "访客", "starbucks", "free-wifi", "freewifi")
    )


def _curl_https_baidu(proxy: str | None = None) -> tuple[bool, str]:
    cmd = [
        "curl.exe", "-sS", "-o", "NUL", "-w", "%{http_code}",
        "--connect-timeout", "3", "--max-time", "5", "-A", UA,
        # Campus / guest Wi-Fi often blocks CRL and OCSP, which makes schannel fail every HTTPS probe.
        "--ssl-no-revoke",
    ]
    if proxy:
        cmd += ["-x", proxy]
    else:
        cmd[1:1] = ["--noproxy", "*"]
    cmd.append("https://www.baidu.com/")
    r = run(cmd, timeout=8)
    token = (r.stdout or "").strip().splitlines()
    code = None
    if token:
        try:
            code = int(token[-1])
        except ValueError:
            code = None
    if code is not None and 200 <= code < 600:
        via = f"代理 {proxy}" if proxy else "直连"
        return True, f"HTTPS {code}（{via}）"
    err = ((r.stderr or r.stdout or "timeout").strip().replace("\n", " "))[:80]
    return False, err or "百度 HTTPS 不通"


def _https_reachable(url: str = "https://www.baidu.com/") -> tuple[bool, str]:
    del url
    return _curl_https_baidu(None)


def _proxy_addr() -> str | None:
    ie = abc_local.ie_proxy()
    if ie.get("enable") and ie.get("port"):
        return f"http://127.0.0.1:{ie['port']}"
    winhttp = abc_local.winhttp_proxy()
    if winhttp.get("port"):
        return f"http://127.0.0.1:{winhttp['port']}"
    return None


def probe_baidu(log=None) -> dict:
    """First check: can this machine already open Baidu? That is the network gate."""
    ok, detail = _curl_https_baidu(None)
    if log:
        log("先探测百度（直连）：" + detail)
    if ok:
        return {"usable": True, "portal": False, "detail": detail, "https_ok": True}
    proxy = _proxy_addr()
    if proxy:
        ok2, detail2 = _curl_https_baidu(proxy)
        if log:
            log("再探测百度（走当前代理）：" + detail2)
        if ok2:
            return {"usable": True, "portal": False, "detail": detail2, "https_ok": True}
    http = _curl_direct("http://www.baidu.com/", timeout=6)
    if _portal_hit(http):
        if log:
            log("百度 HTTP 被转到登录页，当前是弹窗网络")
        return {"usable": False, "portal": True, "detail": http.get("redirect") or "登录页", "https_ok": False}
    if log:
        log("百度打不开：" + detail)
    return {"usable": False, "portal": False, "detail": detail, "https_ok": False}


def blockers() -> list[str]:
    found: list[str] = []
    ie = abc_local.ie_proxy()
    if ie.get("enable") and (ie.get("server") or ie.get("port")):
        found.append(f"系统代理 {ie.get('server') or ie.get('port')}")
    winhttp = abc_local.winhttp_proxy()
    if winhttp.get("port"):
        found.append(f"WinHTTP 127.0.0.1:{winhttp.get('port')}")
    if abc_local.tap_up():
        found.append("FastABC 全局 TAP")
    elif abc_local.abc_running():
        found.append("FastABC 仍在运行")
    campus = cisco.cisco_status()
    if campus.get("up"):
        client = campus.get("client") or "校园 VPN"
        found.append(f"{client} {campus.get('ip') or ''}".strip())
    return found


def diagnose(log=None, cfg=None) -> dict:
    link = link_info()
    blocked = blockers()
    info = {
        "status": "na",
        "detail": "未检测到可用网络",
        "needs_release": False,
        "portal": False,
        "online": False,
        "ssid": link.get("ssid") or "",
        "gateway": link.get("gateway") or "",
        "blockers": blocked,
        "link": link,
    }
    if not link.get("present"):
        _CACHE["info"] = info
        if log:
            log("网页登录检查：没有正在使用的 Wi-Fi/有线网卡")
        return info
    ssid = link.get("ssid") or link.get("name") or "当前网络"
    gw = link.get("gateway") or ""
    if not link.get("has_ip"):
        info.update(status="warn", detail=f"已连 {ssid}，但还没有地址。请等 DHCP，或重新连一次 Wi-Fi")
        _CACHE["info"] = info
        if log:
            log("网页登录检查：" + info["detail"])
        return info

    guest = _looks_guest(ssid, link.get("name") or "")
    baidu = probe_baidu(log)
    https_ok = bool(baidu.get("https_ok"))
    portal = bool(baidu.get("portal"))
    if not baidu.get("usable") and not portal and gw:
        gw_probe = _curl_direct(f"http://{gw}/", timeout=5)
        if _portal_hit(gw_probe) or (
            gw_probe.get("code") in (200, 401)
            and _looks_html(gw_probe.get("body") or "")
            and any(x in (gw_probe.get("body") or "") for x in ("验证码", "登录", "认证", "wifi", "portal"))
        ):
            portal = True
    leftover = bool(blocked)
    hint = hint_for_ssid(cfg, ssid)
    disc = {"url": "", "ok": False, "discovered": "", "method": ""}
    if not baidu.get("usable"):
        disc = discover_login_url(gw, log, thorough=False, hint=hint, dns=link.get("dns"))
        if disc.get("method") in FOUND_METHODS or disc.get("ok") or disc.get("discovered"):
            portal = True
    # 能打开百度 = 已经不是弹窗网（手机热点 / 已认证校园网）。
    # 残留代理不是访客登录的充分条件；必须有门户跳转或访客 SSID 证据。
    online = bool(baidu.get("usable")) and not portal
    needs = (not online) and (portal or guest)
    if online:
        mark_awaiting_login(False)

    info["portal"] = portal
    info["online"] = online
    info["https_ok"] = https_ok
    info["guest"] = guest
    info["portal_url"] = disc.get("url") or ""
    info["login_page_ok"] = bool(disc.get("ok"))
    info["hint_url"] = hint
    info["portal_method"] = disc.get("method") or ""
    why = "、".join(blocked) if blocked else "旧网络配置"
    if online:
        info["status"] = "ok"
        info["detail"] = f"{ssid} 已联网，未弹出登录页"
    elif needs:
        info["status"] = "err"
        if leftover:
            where = disc.get("url") or "当前 Wi-Fi 的登录页"
            info["detail"] = (
                f"{ssid} 已找到登录页 {where}，但被本机配置挡住：{why}。"
                "点「处理网页登录」会先退出加速器、清掉代理，再打开这一页，不必再手填网址"
            )
        elif portal:
            where = disc.get("url") or baidu.get("detail") or "当前 Wi-Fi 给出的登录页"
            info["detail"] = f"{ssid} 需要网页登录（{where}）"
        else:
            info["detail"] = f"{ssid} 百度打不开。点此项清空旧配置并打开登录页"
    else:
        info["status"] = "ok"
        info["detail"] = f"{ssid} 未检测到弹窗登录"

    info["needs_release"] = needs
    info["awaiting_user_login"] = bool(_CACHE.get("awaiting_user_login")) and not online
    info["uncertain"] = (not online) and (not needs) and bool(link.get("has_ip"))
    _CACHE["info"] = info
    if log:
        extra = f"；残留：{'、'.join(blocked)}" if blocked else ""
        log("网页登录检查：" + info["detail"] + extra)
    return info


def summarize(info: dict | None = None) -> dict:
    """Homepage network banner: online / need_login / offline / unknown."""
    info = dict(info or last() or {})
    link = info.get("link") or {}
    ssid = info.get("ssid") or link.get("ssid") or link.get("name") or ""
    blockers = list(info.get("blockers") or [])
    evidence = []
    if ssid:
        evidence.append(f"当前网络：{ssid}")
    if info.get("https_ok") or info.get("online"):
        evidence.append("百度 HTTPS：可以访问")
    elif link.get("present") and link.get("has_ip"):
        evidence.append("百度 HTTPS：未能正常到达")
    if info.get("portal"):
        evidence.append("网页登录：发现疑似认证跳转")
    if info.get("portal_url"):
        evidence.append("当前 Wi-Fi 的登录页：" + str(info.get("portal_url")))
    if info.get("login_page_ok"):
        evidence.append("登录页 HTTP 已能打开（各家地址不同，不写死）")
    if info.get("portal_method") in ("hint", "user"):
        evidence.append("登录页结合了你提供的网址线索，并由当前 Wi-Fi 自行确认")
    if blockers:
        evidence.append("本机配置：" + "、".join(blockers) + "（残留不等于必须清登录页）")
    if not link.get("present"):
        kind = "offline"
        title = "当前没有可用的网络连接"
        detail = "请先连接 Wi-Fi 或网线。"
        next_step = "连上网络后再检查。"
    elif not link.get("has_ip"):
        kind = "offline"
        title = "已连上网络，但还没有地址"
        detail = f"已连 {ssid or '当前网络'}，正在等待地址。"
        next_step = "请稍等，或重新连接一次 Wi-Fi。"
    elif info.get("online"):
        kind = "online"
        title = "当前网络：网页可以访问"
        detail = f"{ssid or '当前网络'} · 百度 HTTPS 访问成功 · 未发现网页登录阻断"
        next_step = "网页能打开，不等于 ChatGPT 一定可用。可继续检查 FastABC 与 ChatGPT。"
    elif info.get("needs_release") or info.get("portal") or info.get("awaiting_user_login"):
        kind = "need_login"
        title = "当前网络需要先完成网页登录"
        detail = info.get("detail") or "检测到疑似访客网络认证。"
        next_step = "先处理网页登录。完成前不要开 FastABC。"
    else:
        kind = "unknown"
        title = "暂时无法判断网络状态"
        detail = info.get("detail") or "基础网页访问未成功，但还不能确认是访客登录。"
        next_step = "请复检。证据不足时不会自动清理代理。"
    return {
        "kind": kind,
        "title": title,
        "detail": detail,
        "next_step": next_step,
        "ssid": ssid,
        "evidence": evidence,
        "blockers": blockers,
        "online": kind == "online",
        "needs_release": bool(info.get("needs_release")),
        "awaiting_user_login": bool(info.get("awaiting_user_login")) and kind != "online",
        "https_ok": bool(info.get("https_ok") or info.get("online")),
    }


def _ping(host: str) -> bool:
    r = run(["ping", "-n", "1", "-w", "800", host], timeout=4)
    return r.returncode == 0


def _reset_wifi_dns(log) -> None:
    link = link_info()
    name = link.get("name")
    ok = False
    if name:
        r = run(["netsh", "interface", "ip", "set", "dns", f"name={name}", "source=dhcp"], timeout=8)
        ok = (r.returncode == 0)
    if not ok:
        r = run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "$skip = 'aTrust|Sangfor|Cisco AnyConnect|Cisco Secure Client|TAP-Windows|Wintun|WireGuard|Loopback'; "
                "Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and $_.InterfaceDescription -notmatch $skip } | "
                "ForEach-Object { Set-DnsClientServerAddress -InterfaceIndex $_.ifIndex -ResetServerAddresses -EA SilentlyContinue }",
            ],
            timeout=15,
        )
        ok = (r.returncode == 0)
    run(["ipconfig", "/flushdns"], timeout=10)
    if ok:
        log("已把当前网卡 DNS 恢复成自动获取，并刷新缓存")
    else:
        log("已刷新 DNS 缓存。若登录页仍打不开，可在适配器里把 DNS 改回自动")


def _clear_portal_blockers(log) -> None:
    abc_local._stop_forwarder()
    abc_local.stop_abc(log)
    time.sleep(0.6)
    if abc_local.abc_running():
        abc_local.stop_abc(log)
    abc_local.clear_dead_proxy(log)
    abc_local.reset_winhttp(log, elevate=True)
    if cisco.cisco_status().get("up"):
        cisco.disconnect_cisco(log)
    _reset_wifi_dns(log)
    time.sleep(0.8)
    leftover = blockers()
    if leftover:
        log("清完后仍有挡登录页的配置，再清一次：" + "、".join(leftover))
        abc_local.stop_abc(log)
        abc_local.clear_dead_proxy(log)
        abc_local.reset_winhttp(log, elevate=False)


def release_portal(cfg: dict | None, log) -> dict:
    """Clear leftover proxy/TAP/VPN, then open the login page this Wi-Fi actually serves."""
    log("—— 放开当前 Wi-Fi 的登录页 ——")
    log("先清掉会挡住弹窗的本机配置，再按当前网络自己给出的地址打开登录页。各家 Wi-Fi 地址不同，不写死。")
    _clear_portal_blockers(log)
    link = link_info()
    gw = link.get("gateway") or ""
    ssid = link.get("ssid") or link.get("name") or ""
    disc = discover_login_url(gw, log, thorough=True, hint=hint_for_ssid(cfg, ssid), dns=link.get("dns"))
    found = bool(disc.get("ok") and disc.get("method") in FOUND_METHODS)
    if not found:
        baidu = probe_baidu(log)
        if baidu.get("usable"):
            log("清完挡弹窗的配置后，百度已能打开。当前不是需要网页登录的网络，不再打开登录页。")
            mark_awaiting_login(False)
            return diagnose(log, cfg)
        url = NEVERSSL
        _open_url(url, log)
        log("还没拿到明确的登录地址，已打开通用 HTTP 检测页，由当前 Wi-Fi 自己跳转或替换。若浏览器改成 HTTPS 后失败，请改回地址栏里的 http，或用「手动填写登录网址」。")
    else:
        url = disc.get("url") or NEVERSSL
        _open_url(url, log)
        log(f"登录页已能打开：{url}。请在这一页完成验证。这是当前 Wi-Fi 自己给出的地址，不是写死的网站。")
    log("不要再开 FastABC。登录成功后点「我已完成登录，重新检查」。")
    mark_awaiting_login(True)
    info = diagnose(log, cfg)
    info["portal_url"] = url if found else (info.get("portal_url") or "")
    info["login_page_ok"] = bool(found)
    info["awaiting_user_login"] = bool(_CACHE.get("awaiting_user_login")) and not info.get("online")
    return info


def apply_user_portal_url(raw_url: str, cfg: dict | None, log) -> dict:
    """User paste is a clue. Discover the real login page, then clear whatever blocks it."""
    parsed = parse_user_hints(raw_url)
    log("—— 按你提供的线索寻找真正的登录页 ——")
    log("粘贴内容只作引导。真正打开哪一页，由当前 Wi-Fi 的跳转/劫持决定，不按原文原样打开。")
    for note in parsed.get("notes") or []:
        log(note)
    if parsed.get("seeds"):
        log("从粘贴中抽出的登录线索：" + " 、".join(parsed["seeds"][:4]))
    link = link_info()
    ssid = link.get("ssid") or link.get("name") or "当前网络"
    gw = link.get("gateway") or ""
    blocked = blockers()
    log(f"当前网络：{ssid}，本机 {link.get('ip') or '无地址'}，网关 {gw or '无'}")
    if blocked:
        log("可能挡住登录页的本机配置：" + "、".join(blocked))
        _clear_portal_blockers(log)
    else:
        log("未发现系统代理 / FastABC TAP / 校园 VPN 残留")

    disc = {"ok": False, "url": "", "method": ""}
    found = False
    for round_i in range(2):
        disc = discover_login_url(gw, log, thorough=True, hint=raw_url, dns=link.get("dns"))
        found = bool(disc.get("ok") and disc.get("method") in FOUND_METHODS)
        if found:
            break
        if round_i == 0:
            log("还没确认登录页，再清一次挡弹窗的配置后重试")
            _clear_portal_blockers(log)
            link = link_info()
            gw = link.get("gateway") or ""

    if found:
        working = disc.get("url") or NEVERSSL
        hint_host = (urlparse((parsed.get("seeds") or [""])[0]).hostname or "").lower()
        real_host = (urlparse(working).hostname or "").lower()
        if hint_host and real_host and hint_host != real_host:
            log(f"你粘贴的主机是 {hint_host}，当前 Wi-Fi 实际登录页是 {working}")
        _open_url(working, log)
        remember_portal_hint(cfg, ssid, working)
        log(f"登录页已能打开：{working}。请在这一页完成验证。")
    else:
        baidu = probe_baidu(log)
        if baidu.get("usable"):
            log("清完配置后百度已能打开，当前不必再打开登录页。")
            mark_awaiting_login(False)
            return diagnose(log, cfg)
        fallback = (parsed.get("seeds") or [NEVERSSL])[0]
        _open_url(fallback, log)
        remember_portal_hint(cfg, ssid, fallback)
        log("还不能确定唯一登录页。已打开清洗后的线索地址（HTTP），由当前 Wi-Fi 自己跳转或替换。若浏览器改成 HTTPS 后失败，请改回 http。")
        working = fallback

    log("不要再开 FastABC。登录成功后点「我已完成登录，重新检查」。")
    mark_awaiting_login(True)
    info = diagnose(log, cfg)
    info["portal_url"] = working
    info["login_page_ok"] = bool(found)
    info["awaiting_user_login"] = bool(_CACHE.get("awaiting_user_login")) and not info.get("online")
    info["portal_method"] = disc.get("method") or "hint"
    return info
