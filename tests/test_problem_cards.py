import unittest

from engine import problems, roles


def _snap(*, chatgpt: str, baidu: str) -> dict:
    return {
        "captive": {"status": "ok", "detail": "已联网"},
        "captive_info": {},
        "network_summary": {"kind": "ok"},
        "sites": {
            "chatgpt": {"status": chatgpt, "detail": "ChatGPT"},
            "baidu": {"status": baidu, "detail": "百度"},
            "scholar": {"status": "ok", "detail": "谷歌学术"},
        },
        "abc": {"status": "ok", "detail": "代理分流"},
        "proxy": {"status": "ok", "detail": "7890 可用"},
        "antigravity": {"status": "na"},
        "campus": {"status": "na"},
        "ssh": {"status": "na"},
        "cursor": {"status": "na"},
        "codex": {"status": "na"},
        "ydrive": {"status": "na"},
        "ecnu_portal": {"status": "na"},
    }


def _card(snap: dict) -> dict:
    cfg = {"lab_services_enabled": False, "need_campus_with_chatgpt": False, "ssh_host": ""}
    return next(item for item in problems.from_snapshot(cfg, snap) if item["key"] == "abc_gpt")


class ChatGptCardTest(unittest.TestCase):
    def test_baidu_proxy_failure_does_not_break_chatgpt_card(self) -> None:
        card = _card(_snap(chatgpt="ok", baidu="err"))
        self.assertEqual(card["status"], "ok")
        self.assertFalse(any("百度" in line for line in card["evidence"]))

    def test_chatgpt_failure_still_breaks_card(self) -> None:
        card = _card(_snap(chatgpt="err", baidu="ok"))
        self.assertIn(card["status"], ("err", "off", "warn"))


class CampusDirectModeTest(unittest.TestCase):
    def test_lab_and_proxy_enabled_without_vpn_requirement(self) -> None:
        cfg = {"lab_services_enabled": True, "campus_direct": True,
               "need_campus_with_chatgpt": True, "ssh_host": "lab", "codex_enabled": True}
        self.assertEqual(roles.scope_mode(cfg), "campus_direct")
        self.assertTrue(roles.want_socks_split(cfg))
        self.assertFalse(roles.need_campus_with_chatgpt(cfg))
        self.assertTrue(roles.effective_scope(cfg)["codex"])
        snap = _snap(chatgpt="ok", baidu="ok")
        snap["lab"] = True
        snap["ssh"] = {"status": "ok", "detail": "SSH 可连接"}
        rows = problems.from_snapshot(cfg, snap)
        vpn = next(item for item in rows if item["key"] == "dorm_vpn")
        self.assertFalse(vpn["visible"])


class AntigravityCardTest(unittest.TestCase):
    def test_light_check_does_not_claim_antigravity_is_missing(self) -> None:
        snap = _snap(chatgpt="ok", baidu="ok")
        snap["light"] = True
        snap["antigravity"] = {"status": "na"}
        card = next(item for item in problems.from_snapshot(
            {"lab_services_enabled": False, "need_campus_with_chatgpt": False, "ssh_host": ""}, snap
        ) if item["key"] == "antigravity")
        self.assertEqual(card["user_status"], "unchecked")
        self.assertNotIn("未安装", card["reason_short"])


def _dorm_card(campus_detail: str, abc_detail: str, abc_status: str = "warn") -> dict:
    snap = _snap(chatgpt="err", baidu="ok")
    snap["campus"] = {"status": "ok", "detail": campus_detail}
    snap["abc"] = {"status": abc_status, "detail": abc_detail}
    cfg = {"lab_services_enabled": True, "need_campus_with_chatgpt": True, "ssh_host": ""}
    return next(item for item in problems.from_snapshot(cfg, snap) if item["key"] == "dorm_vpn")


class DormVpnCardTest(unittest.TestCase):
    def test_connected_vpn_does_not_tell_user_to_log_in_again(self) -> None:
        card = _dorm_card("aTrust 已连接 172.22.143.32", "进程在跑但未发现 SOCKS/TAP")
        self.assertEqual(card["status"], "warn")
        self.assertIn("已连接", card["reason_short"])
        self.assertIn("代理未就绪", card["reason_short"])
        self.assertNotIn("打开 aTrust 登录", card["next_action"])
        self.assertIn("再试一次", card["next_action"])

    def test_tap_conflict_points_to_mode_switch(self) -> None:
        card = _dorm_card("aTrust 已连接 172.22.143.32", "校园 VPN+ABC 全局 TAP 冲突，请改 ABC 为代理/规则模式")
        self.assertIn("规则/代理模式", card["next_action"])
        self.assertNotIn("打开 aTrust 登录", card["next_action"])

    def test_abc_not_running_tells_user_to_start_it(self) -> None:
        card = _dorm_card("aTrust 已连接 172.22.143.32", "未运行", abc_status="off")
        self.assertIn("FastABC 未运行", card["reason_short"])
        self.assertIn("启动 FastABC", card["next_action"])
        self.assertNotIn("再试一次", card["next_action"])
        self.assertNotIn("打开 aTrust 登录", card["next_action"])


class WifiOnlyModeTest(unittest.TestCase):
    def _cfg(self) -> dict:
        return {
            "wifi_only": True,
            "lab_services_enabled": False,
            "need_campus_with_chatgpt": False,
            "ssh_host": "lf2",
        }

    def _rows(self, kind: str = "online", **captive) -> list[dict]:
        snap = _snap(chatgpt="err", baidu="ok")
        snap["network_summary"] = {
            "kind": kind, "ssid": "Home WiFi",
            "detail": captive.pop("detail", "已联网"),
        }
        snap["captive"] = {"status": captive.pop("status", "ok"), **captive}
        snap["captive_info"] = captive
        return problems.from_snapshot(self._cfg(), snap)

    def test_only_wifi_card_is_visible(self) -> None:
        rows = self._rows()
        visible = [row["key"] for row in rows if row["visible"]]
        self.assertEqual(visible, ["cafe"])
        cafe = next(row for row in rows if row["key"] == "cafe")
        self.assertEqual(cafe["label"], "Wi-Fi 上网")
        self.assertEqual(cafe["user_status"], "ok")
        self.assertEqual(problems.actionable_keys(rows), [])

    def test_portal_login_still_works_without_vpn_cards(self) -> None:
        rows = self._rows(
            "need_login", status="err", needs_release=True,
            portal_url="http://wifi.local/login", detail="需要网页登录",
        )
        cafe = next(row for row in rows if row["key"] == "cafe")
        self.assertTrue(cafe["actionable"])
        self.assertEqual(problems.actionable_keys(rows), ["cafe"])
        self.assertFalse(any(row["visible"] for row in rows if row["key"] != "cafe"))

    def test_wifi_flag_wins_over_stale_lab_flag(self) -> None:
        cfg, _ = roles.ensure_migrated({
            "wifi_only": True,
            "lab_services_enabled": True,
            "need_campus_with_chatgpt": True,
        })
        self.assertFalse(roles.lab_services_enabled(cfg))
        self.assertFalse(roles.need_campus_with_chatgpt(cfg))
        self.assertEqual(roles.scope_mode(cfg), "wifi")
        self.assertEqual(roles.scope_label(cfg), "Wi-Fi 直连")


if __name__ == "__main__":
    unittest.main()
