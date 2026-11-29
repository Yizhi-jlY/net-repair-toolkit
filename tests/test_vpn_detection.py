from __future__ import annotations

import unittest
from unittest.mock import patch

from engine import cisco, win32_net


def adapter(name: str, desc: str, *, up: bool = True, ip: str = "") -> dict:
    return {
        "name": name,
        "desc": desc,
        "idx": 1,
        "if_type": 6,
        "oper_status": 1 if up else 2,
        "ips": [ip] if ip else [],
        "gateways": [],
        "dns": [],
    }


ATRUST_UP = adapter("aTrustVNIC", "aTrust Tunnel", ip="172.22.142.205")
ATRUST_OFF = adapter("以太网 2", "Sangfor aTrust VNIC", up=False)
CISCO_UP = adapter("以太网 3", "Cisco Secure Client Virtual Miniport", ip="10.8.0.6")
WLAN = adapter("WLAN", "Intel(R) Wi-Fi 6 AX200 160MHz", ip="192.168.31.99")


class VpnDetectionTests(unittest.TestCase):
    def test_atrust_tunnel_wins_over_disabled_vnic(self) -> None:
        with patch.object(win32_net, "get_all_adapters", return_value=[ATRUST_OFF, ATRUST_UP]):
            info = win32_net.get_cisco_status()
        self.assertTrue(info["present"])
        self.assertTrue(info["up"])
        self.assertEqual(info["provider"], "atrust")
        self.assertEqual(info["client"], "aTrust")
        self.assertEqual(info["ip"], "172.22.142.205")
        self.assertIn("aTrust", info["detail"])

    def test_cisco_is_still_supported(self) -> None:
        with patch.object(win32_net, "get_all_adapters", return_value=[CISCO_UP]):
            info = win32_net.get_cisco_status()
        self.assertTrue(info["up"])
        self.assertEqual(info["provider"], "cisco")
        self.assertEqual(info["ip"], "10.8.0.6")

    def test_no_client_reports_missing(self) -> None:
        with patch.object(win32_net, "get_all_adapters", return_value=[WLAN]):
            info = win32_net.get_cisco_status()
        self.assertFalse(info["present"])
        self.assertFalse(info["up"])
        self.assertEqual(info["provider"], "")

    def test_disconnected_atrust_is_not_up(self) -> None:
        with patch.object(win32_net, "get_all_adapters", return_value=[ATRUST_OFF]):
            info = win32_net.get_cisco_status()
        self.assertTrue(info["present"])
        self.assertFalse(info["up"])
        self.assertEqual(info["provider"], "atrust")

    def test_primary_link_ignores_atrust(self) -> None:
        with patch.object(win32_net, "get_all_adapters", return_value=[ATRUST_UP, WLAN]), \
                patch.object(win32_net, "get_wifi_ssid", return_value="美美美美美美_5G"):
            link = win32_net.get_primary_link()
        self.assertEqual(link["name"], "WLAN")
        self.assertEqual(link["ip"], "192.168.31.99")


class VpnBindTests(unittest.TestCase):
    def test_campus_direct_does_not_bind_detected_vpn(self) -> None:
        cfg = {"campus_direct": True, "lab_services_enabled": True, "bind_address": "auto"}
        with patch.object(cisco, "cisco_status", return_value={"up": True, "ip": "172.22.142.205"}):
            self.assertEqual(cisco.ssh_bind_ip(cfg), "0.0.0.0")

    def test_adaptive_bind_uses_atrust_address(self) -> None:
        info = {"up": True, "ip": "172.22.142.205", "provider": "atrust"}
        with patch.object(cisco, "cisco_status", return_value=info):
            self.assertEqual(cisco.ssh_bind_ip({"bind_address": "0.0.0.0"}), "172.22.142.205")
            self.assertEqual(cisco.ssh_bind_ip({"bind_address": ""}), "172.22.142.205")

    def test_explicit_bind_is_kept(self) -> None:
        info = {"up": True, "ip": "172.22.142.205", "provider": "atrust"}
        with patch.object(cisco, "cisco_status", return_value=info):
            self.assertEqual(cisco.ssh_bind_ip({"bind_address": "10.1.2.3"}), "10.1.2.3")

    def test_launch_does_nothing_when_atrust_is_up(self) -> None:
        info = {"up": True, "ip": "172.22.142.205", "provider": "atrust", "client": "aTrust"}
        messages = []
        with patch.object(cisco, "cisco_status", return_value=info):
            self.assertTrue(cisco.launch_cisco(messages.append))
        self.assertTrue(any("已经连上" in message for message in messages))

    def test_atrust_disconnect_asks_for_manual_logout(self) -> None:
        info = {"up": True, "ip": "172.22.142.205", "provider": "atrust", "client": "aTrust"}
        messages = []
        with patch.object(cisco, "cisco_status", return_value=info):
            self.assertFalse(cisco.disconnect_cisco(messages.append))
        self.assertTrue(any("手动" in message or "托盘" in message for message in messages))


if __name__ == "__main__":
    unittest.main()
