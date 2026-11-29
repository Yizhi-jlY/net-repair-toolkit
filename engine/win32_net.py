"""High-performance Win32 native networking helpers using ctypes.
Eliminates powershell.exe cold start and WMI/CIM query overhead (8.6s -> 0.015s).
"""
from __future__ import annotations

import ctypes
import os
import re
import socket
import struct
import subprocess
import time
from ctypes import wintypes
from .check_round import current_round


def get_process_names() -> dict[int, str]:
    """Read executable names via Toolhelp; never opens or changes a process."""
    if os.name != "nt":
        raise OSError("Toolhelp is available on Windows only")

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.Process32FirstW.restype = wintypes.BOOL
    kernel.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel.Process32NextW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel.Process32FirstW(handle, ctypes.byref(entry))
        names = {}
        while found:
            names[int(entry.th32ProcessID)] = entry.szExeFile
            found = kernel.Process32NextW(handle, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(error)
        return names
    finally:
        kernel.CloseHandle(handle)

class SOCKET_ADDRESS(ctypes.Structure):
    _fields_ = [("lpSockaddr", ctypes.c_void_p), ("iSockaddrLength", ctypes.c_int)]

class IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
    pass
IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
    ("Length", wintypes.ULONG),
    ("Flags", wintypes.DWORD),
    ("Next", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
    ("Address", SOCKET_ADDRESS),
]

class IP_ADAPTER_GATEWAY_ADDRESS(ctypes.Structure):
    pass
IP_ADAPTER_GATEWAY_ADDRESS._fields_ = [
    ("Length", wintypes.ULONG),
    ("Flags", wintypes.DWORD),
    ("Next", ctypes.POINTER(IP_ADAPTER_GATEWAY_ADDRESS)),
    ("Address", SOCKET_ADDRESS),
]

class IP_ADAPTER_DNS_SERVER_ADDRESS(ctypes.Structure):
    pass
IP_ADAPTER_DNS_SERVER_ADDRESS._fields_ = [
    ("Length", wintypes.ULONG),
    ("Reserved", wintypes.DWORD),
    ("Next", ctypes.POINTER(IP_ADAPTER_DNS_SERVER_ADDRESS)),
    ("Address", SOCKET_ADDRESS),
]

class IP_ADAPTER_ADDRESSES(ctypes.Structure):
    pass
IP_ADAPTER_ADDRESSES._fields_ = [
    ("Length", wintypes.ULONG),
    ("IfIndex", wintypes.DWORD),
    ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESSES)),
    ("AdapterName", ctypes.c_char_p),
    ("FirstUnicastAddress", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
    ("FirstAnycastAddress", ctypes.c_void_p),
    ("FirstMulticastAddress", ctypes.c_void_p),
    ("FirstDnsServerAddress", ctypes.POINTER(IP_ADAPTER_DNS_SERVER_ADDRESS)),
    ("DnsSuffix", wintypes.LPWSTR),
    ("Description", wintypes.LPWSTR),
    ("FriendlyName", wintypes.LPWSTR),
    ("PhysicalAddress", ctypes.c_ubyte * 8),
    ("PhysicalAddressLength", wintypes.DWORD),
    ("Flags", wintypes.DWORD),
    ("Mtu", wintypes.DWORD),
    ("IfType", wintypes.DWORD),
    ("OperStatus", wintypes.DWORD),
    ("Ipv6IfIndex", wintypes.DWORD),
    ("ZoneIndices", wintypes.DWORD * 16),
    ("FirstPrefix", ctypes.c_void_p),
    ("TransmitLinkSpeed", ctypes.c_uint64),
    ("ReceiveLinkSpeed", ctypes.c_uint64),
    ("FirstWinsServerAddress", ctypes.c_void_p),
    ("FirstGatewayAddress", ctypes.POINTER(IP_ADAPTER_GATEWAY_ADDRESS)),
]

def _sockaddr_to_ipv4(sockaddr_ptr) -> str:
    if not sockaddr_ptr:
        return ""
    try:
        data = ctypes.string_at(sockaddr_ptr, 16)
        family = struct.unpack("H", data[:2])[0]
        if family == socket.AF_INET:
            return socket.inet_ntoa(data[4:8])
    except Exception:
        pass
    return ""

_ADAPTER_CACHE: list[dict] = []
_ADAPTER_CACHE_AT: float = 0.0
_CACHE_TTL = 1.5

def get_all_adapters(force: bool = False) -> list[dict]:
    round_state = current_round()
    if round_state is None:
        return _get_all_adapters(force=force)
    if force:
        round_state.invalidate("network_adapters")
    return round_state.cached("network_adapters", lambda: _get_all_adapters(force=True))


def _get_all_adapters(force: bool = False) -> list[dict]:
    global _ADAPTER_CACHE, _ADAPTER_CACHE_AT
    now = time.monotonic()
    if not force and _ADAPTER_CACHE and (now - _ADAPTER_CACHE_AT < _CACHE_TTL):
        return _ADAPTER_CACHE

    try:
        iphlpapi = ctypes.windll.iphlpapi
        buf_len = wintypes.ULONG(32768)
        buf = ctypes.create_string_buffer(buf_len.value)
        # flags: GAA_FLAG_INCLUDE_GATEWAYS = 0x0080, GAA_FLAG_INCLUDE_ALL_INTERFACES = 0x0100
        flags = 0x0080 | 0x0010 | 0x0004
        ret = iphlpapi.GetAdaptersAddresses(socket.AF_INET, flags, None, buf, ctypes.byref(buf_len))
        if ret == 111:  # ERROR_BUFFER_OVERFLOW
            buf = ctypes.create_string_buffer(buf_len.value)
            ret = iphlpapi.GetAdaptersAddresses(socket.AF_INET, flags, None, buf, ctypes.byref(buf_len))
        if ret != 0:
            if current_round() is not None:
                raise OSError(f"GetAdaptersAddresses failed: {ret}")
            return _ADAPTER_CACHE
    except Exception:
        if current_round() is not None:
            raise
        return _ADAPTER_CACHE

    adapters = []
    curr = ctypes.cast(buf, ctypes.POINTER(IP_ADAPTER_ADDRESSES))
    while curr:
        a = curr.contents
        ips = []
        u = a.FirstUnicastAddress
        while u:
            ip = _sockaddr_to_ipv4(u.contents.Address.lpSockaddr)
            if ip and not ip.startswith("169.254."):
                ips.append(ip)
            u = u.contents.Next

        gws = []
        g = a.FirstGatewayAddress
        while g:
            gw = _sockaddr_to_ipv4(g.contents.Address.lpSockaddr)
            if gw and not gw.startswith("169.254."):
                gws.append(gw)
            g = g.contents.Next

        dns = []
        d = a.FirstDnsServerAddress
        while d:
            ds = _sockaddr_to_ipv4(d.contents.Address.lpSockaddr)
            if ds and not ds.startswith("169.254."):
                dns.append(ds)
            d = d.contents.Next

        name = str(a.FriendlyName or "")
        desc = str(a.Description or "")
        adapters.append({
            "name": name,
            "desc": desc,
            "idx": int(a.IfIndex),
            "if_type": int(a.IfType),
            "oper_status": int(a.OperStatus),  # 1 = IfOperStatusUp
            "ips": ips,
            "gateways": gws,
            "dns": dns,
        })
        if not a.Next:
            break
        curr = a.Next

    _ADAPTER_CACHE = adapters
    _ADAPTER_CACHE_AT = now
    return adapters


_WIFI_CACHE: tuple[str, float] = ("", 0.0)

def get_wifi_ssid(timeout: float = 1.0) -> str:
    round_state = current_round()
    if round_state is not None:
        return round_state.cached(("wifi_ssid", timeout), lambda: _get_wifi_ssid(timeout, force=True))
    return _get_wifi_ssid(timeout)


def _get_wifi_ssid(timeout: float = 1.0, *, force: bool = False) -> str:
    global _WIFI_CACHE
    now = time.monotonic()
    if not force and _WIFI_CACHE[0] and (now - _WIFI_CACHE[1] < 3.0):
        return _WIFI_CACHE[0]

    ssid = ""
    try:
        r = subprocess.run(
            ["netsh", "wlan", "show", "interfaces"],
            capture_output=True,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        raw = r.stdout
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gbk", errors="replace")
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("SSID") and ":" in line and not line.startswith("BSSID"):
                ssid = line.split(":", 1)[1].strip()
                break
    except Exception:
        pass

    if ssid:
        _WIFI_CACHE = (ssid, now)
    return ssid


SKIP_VIRTUAL = (
    "cisco anyconnect", "cisco secure client", "atrust", "sangfor",
    "tap-windows", "wintun", "wireguard", "loopback", "bluetooth",
    "vethernet", "pseudo", "vmware", "hyper-v", "virtualbox",
    "tailscale", "zerotier",
)

def get_primary_link(force: bool = False) -> dict:
    """Fast replacement for captive.link_info() (0.015s vs 8.6s)."""
    adapters = get_all_adapters(force=force)
    up_adapters = [a for a in adapters if a["oper_status"] == 1]
    
    # Filter out virtual / tunnel adapters
    candidates = []
    for a in up_adapters:
        hay = f"{a['name']} {a['desc']}".lower()
        if any(skip in hay for skip in SKIP_VIRTUAL):
            continue
        candidates.append(a)

    chosen = None
    # Priority 1: Wi-Fi adapter with default gateway & IP
    for a in candidates:
        if (a["if_type"] == 71 or any(w in a["desc"].lower() for w in ("wi-fi", "wlan", "wireless"))) and a["gateways"] and a["ips"]:
            chosen = a
            break

    # Priority 2: Any adapter with default gateway & IP
    if not chosen:
        for a in candidates:
            if a["gateways"] and a["ips"]:
                chosen = a
                break

    # Priority 3: Wi-Fi adapter with IP
    if not chosen:
        for a in candidates:
            if (a["if_type"] == 71 or any(w in a["desc"].lower() for w in ("wi-fi", "wlan", "wireless"))) and a["ips"]:
                chosen = a
                break

    # Priority 4: Any adapter with IP
    if not chosen and candidates:
        chosen = candidates[0]

    if not chosen:
        return {
            "present": False,
            "ip": "",
            "gateway": "",
            "conn": "",
            "ssid": "",
            "name": "",
            "idx": "",
            "dns": [],
            "has_ip": False,
            "has_gw": False,
        }

    is_wifi = chosen["if_type"] == 71 or any(w in chosen["desc"].lower() for w in ("wi-fi", "wlan", "wireless"))
    ssid = get_wifi_ssid() if is_wifi else ""
    ip = chosen["ips"][0] if chosen["ips"] else ""
    gw = chosen["gateways"][0] if chosen["gateways"] else ""

    return {
        "present": True,
        "name": chosen["name"],
        "ip": ip,
        "gateway": gw,
        "dns": chosen["dns"],
        "conn": "Connected",
        "ssid": ssid or chosen["name"],
        "idx": str(chosen["idx"]),
        "has_ip": bool(re.match(r"^\d+\.\d+\.\d+\.\d+$", ip)),
        "has_gw": bool(re.match(r"^\d+\.\d+\.\d+\.\d+$", gw)),
    }


VPN_ADAPTER_MATCHERS = (
    ("atrust", "aTrust", ("atrust", "sangfor")),
    ("cisco", "Cisco Secure Client", ("cisco anyconnect", "cisco secure client")),
)


def _vpn_adapter(adapters: list[dict]) -> tuple[str, str, dict] | None:
    """Pick the active adapter when a client leaves both an Up tunnel and a disabled NIC."""
    matches = []
    for adapter in adapters:
        hay = f"{adapter['name']} {adapter['desc']}".lower()
        for provider, client, needles in VPN_ADAPTER_MATCHERS:
            if any(needle in hay for needle in needles):
                matches.append((provider, client, adapter))
                break
    if not matches:
        return None
    matches.sort(
        key=lambda item: (
            item[2]["oper_status"] == 1 and bool(item[2]["ips"]),
            bool(item[2]["ips"]),
            item[2]["oper_status"] == 1,
        ),
        reverse=True,
    )
    return matches[0]


def get_cisco_status(force: bool = False) -> dict:
    """Fast campus-VPN probe covering aTrust (Sangfor) and Cisco Secure Client."""
    adapters = get_all_adapters(force=force)
    match = _vpn_adapter(adapters)
    if match is None:
        return {
            "present": False,
            "up": False,
            "ip": "",
            "name": "",
            "provider": "",
            "client": "校园 VPN",
            "status": "na",
            "detail": "未检测到 aTrust / Cisco 校园 VPN",
        }

    provider, client, adapter = match
    up = adapter["oper_status"] == 1 and bool(adapter["ips"])
    ip = adapter["ips"][0] if adapter["ips"] else ""
    if up:
        st, detail = "ok", f"{client} 已连接 {ip}"
    elif adapter["ips"]:
        st, detail = "na", f"{client} 有地址但网卡未启用"
    else:
        st, detail = "na", f"{client} 已安装但未连接"

    return {
        "present": True,
        "up": up,
        "ip": ip,
        "name": adapter["name"],
        "desc": adapter["desc"],
        "provider": provider,
        "client": client,
        "adapter_status": "Up" if up else "Disconnected",
        "status": st,
        "detail": detail,
    }


def is_tap_up(force: bool = False) -> bool:
    """Fast replacement for abc_local.tap_up() (0.001s vs 2.02s)."""
    adapters = get_all_adapters(force=force)
    for a in adapters:
        hay = f"{a['name']} {a['desc']}".lower()
        if "tap-windows" in hay and a["oper_status"] == 1 and a["ips"]:
            return True
    return False


def get_drive_provider(letter: str) -> str:
    """Fast replacement for ydrive.drive_status() using WNetGetConnectionW (0.007s vs 2.5s)."""
    drive = f"{letter.rstrip(':').upper()}:"
    try:
        buf = ctypes.create_unicode_buffer(512)
        sz = wintypes.DWORD(512)
        res = ctypes.windll.mpr.WNetGetConnectionW(drive, buf, ctypes.byref(sz))
        if res == 0 and buf.value:
            return buf.value
    except Exception:
        pass
    return ""


def set_user_env_fast(mapping: dict[str, str]) -> None:
    """Set Windows user environment variables directly via winreg in 1ms instead of powershell 7.5s."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_SET_VALUE) as key:
            for k, v in mapping.items():
                winreg.SetValueEx(key, k, 0, winreg.REG_SZ, str(v))
                ctypes.windll.kernel32.SetEnvironmentVariableW(k, str(v))
                os.environ[k] = str(v)
        # Broadcast environment change
        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        res = ctypes.c_ulong()
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
            SMTO_ABORTIFHUNG, 300, ctypes.byref(res)
        )
    except Exception:
        pass


def get_user_env_fast(names: tuple[str, ...] | list[str]) -> dict[str, str]:
    """Read Windows user environment variables directly from registry in sub-millisecond time."""
    import winreg
    res = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_READ) as key:
            for name in names:
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                    res[name] = str(val)
                except OSError:
                    res[name] = ""
    except Exception:
        pass
    return res

