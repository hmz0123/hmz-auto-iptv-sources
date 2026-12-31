# -*- coding: utf-8 -*-
"""直播深度净化离线单测：分组白名单 fail-closed、二次归类、伪直播名、协议与域名黑名单"""
import json
import pathlib
import unittest

from core.live import (
    ALLOWED_LIVE_SCHEMES,
    LIVE_BLOCKED_DOMAINS_FALLBACK,
    LIVE_GENRE_ORDER,
    categorize_channel,
    is_abnormal_group_name,
    is_blocked_live_url,
    is_pseudo_live_name,
    is_valid_channel_entry,
    load_live_blocked_domains,
    parse_live_content,
)

ROOT = pathlib.Path(__file__).resolve().parent.parent


class GroupWhitelistTests(unittest.TestCase):
    """产物只保留六个白名单直播分组，其余分组 fail-closed 丢弃"""

    def test_whitelist_groups(self):
        self.assertEqual(
            LIVE_GENRE_ORDER,
            ["CCTV央视频道", "地方卫视频道", "港澳台", "体育频道", "儿童频道", "地方频道"],
        )

    def test_fuzzy_groups_normalized(self):
        cases = {
            ("CCTV1", "央视频道"): "CCTV央视频道",
            ("湖南卫视", "卫视"): "地方卫视频道",
            ("翡翠台", "HongKong"): "港澳台",
            ("無綫新聞", "新聞"): "港澳台",
            ("某综合台", "綜合"): "港澳台",
        }
        for (name, group), expected in cases.items():
            with self.subTest(name=name, group=group):
                self.assertEqual(categorize_channel(name, group), expected)

    def test_provincial_groups_merge_into_local(self):
        for group in ("四川频道", "江苏频道", "福建频道", "地方频道"):
            with self.subTest(group=group):
                self.assertEqual(categorize_channel("某地方台", group), "地方频道")

    def test_unknown_groups_dropped(self):
        for group in ("数字", "国际台", "港台综艺", "海外剧", "电影", "电视剧/国产剧", "一起看", "YouTubeP"):
            with self.subTest(group=group):
                self.assertIsNone(categorize_channel("某频道", group))

    def test_fallback_groups_reclassified_by_name(self):
        self.assertEqual(categorize_channel("卡酷少儿", "精选地方与轮播"), "儿童频道")
        self.assertEqual(categorize_channel("山东教育", "精选地方与轮播"), "地方频道")
        self.assertIsNone(categorize_channel("怀旧剧场", "精选地方与轮播"))

    def test_reject_rotation_and_gala_content(self):
        for name in ("2026央视春晚", "轮播剧场", "怀旧轮播"):
            with self.subTest(name=name):
                self.assertIsNone(categorize_channel(name, ""))
        self.assertIsNone(categorize_channel("CCTV1", "历年春晚"))

    def test_abnormal_group_names_dropped(self):
        for group in (
            "http://a.test/list.m3u",
            "https://raw.githubusercontent.com/x/y/main/tv.m3u",
            "raw.githubusercontent.com",
        ):
            with self.subTest(group=group):
                self.assertTrue(is_abnormal_group_name(group))
                self.assertIsNone(categorize_channel("某频道", group))


class PseudoLiveNameTests(unittest.TestCase):
    """点播切片伪直播条目在测速前拦截"""

    def test_episode_markers_rejected(self):
        for name in ("才女的侍从 第5集", "某综艺 第12期", "某动画 第3话", "正片", "某剧 完结", "某剧 全24集", "精选10首"):
            with self.subTest(name=name):
                self.assertTrue(is_pseudo_live_name(name))

    def test_numeric_prefix_rejected(self):
        for name in ("3289. 才女的侍从", "3359 魔法少女", "3246、某节目"):
            with self.subTest(name=name):
                self.assertTrue(is_pseudo_live_name(name))

    def test_real_channel_names_exempt(self):
        for name in ("CCTV1", "CCTV5+", "江苏卫视", "东方卫视4K", "四川频道", "山东教育台"):
            with self.subTest(name=name):
                self.assertFalse(is_pseudo_live_name(name))

    def test_entry_rejected_before_speedtest(self):
        self.assertFalse(is_valid_channel_entry("3289. 某剧 第5集", "https://a.test/1.m3u8"))


class ProtocolAndDomainTests(unittest.TestCase):
    """协议白名单与点播切片/违规域名黑名单"""

    def test_only_http_https_allowed(self):
        self.assertEqual(ALLOWED_LIVE_SCHEMES, ("http", "https"))
        for url in ("rtp://239.3.1.129:8008", "udp://239.1.1.1:1234", "rtmp://a.test/live", "rtsp://a.test/live"):
            with self.subTest(url=url):
                self.assertFalse(is_valid_channel_entry("CCTV1", url))

    def test_http_and_https_still_valid(self):
        self.assertTrue(is_valid_channel_entry("CCTV1", "http://a.test/live.m3u8"))
        self.assertTrue(is_valid_channel_entry("CCTV1", "https://a.test/live.m3u8"))

    def test_blocked_domains_loaded_from_rules(self):
        domains = load_live_blocked_domains()
        for domain in LIVE_BLOCKED_DOMAINS_FALLBACK:
            self.assertIn(domain, domains)
        rules = json.loads((ROOT / "config" / "rules.json").read_text(encoding="utf-8"))
        self.assertEqual(
            sorted(rules["live_blocked_domains"]), sorted(LIVE_BLOCKED_DOMAINS_FALLBACK)
        )

    def test_blocked_domain_urls_rejected(self):
        for url in (
            "https://sd8.taopianplay1.com:43333/x/playlist.m3u8",
            "https://bfikuncdn.com/20261115/AFhF6yfM/index.m3u8",
            "https://v.fengbao14.com/live.m3u8",
            "https://vd3.bdstatic.com/a.m3u8",
            "https://lunbo.ottiptv.cc/a.m3u8",
            "https://vodcdn.video.taobao.com/a.m3u8",
            "https://play.modujx17.com/a.m3u8",
            "https://bizcommon.alicdn.com/a.m3u8",
            "https://siauliairsavlt.pw/a.m3u8",
            "https://cdn2020.com/a.m3u8",
            "https://redtvbig.com/a.m3u8",
        ):
            with self.subTest(url=url):
                self.assertTrue(is_blocked_live_url(url))
                self.assertFalse(is_valid_channel_entry("CCTV1", url))

    def test_normal_domains_not_blocked(self):
        for url in (
            "https://shangyan-livod-cdn.cmsrict.com/a.m3u8",
            "https://live.fanmingming.com/tv.m3u",
        ):
            with self.subTest(url=url):
                self.assertFalse(is_blocked_live_url(url))


class ParsePurifyTests(unittest.TestCase):
    """解析阶段即完成净化：伪直播、点播域名、非 http 协议与未知分组全部丢弃"""

    def test_parse_drops_pseudo_live_blocked_domain_and_unknown_group(self):
        data = (
            "精选地方与轮播,#genre#\n"
            "3289. 某剧 第5集,https://sd8.taopianplay1.com:43333/a/playlist.m3u8\n"
            "怀旧剧场,https://a.test/1.m3u8\n"
            "卡酷少儿,https://a.test/2.m3u8\n\n"
            "数字,#genre#\n"
            "01 某台,https://a.test/3.m3u8\n\n"
            "CCTV央视频道,#genre#\n"
            "CCTV1,rtp://239.3.1.129:8008\n"
            "CCTV1,https://a.test/4.m3u8\n"
        )
        parsed = parse_live_content(data)
        self.assertEqual(
            [(c["name"], c["group"], c["url"]) for c in parsed],
            [
                ("卡酷少儿", "儿童频道", "https://a.test/2.m3u8"),
                ("CCTV1", "CCTV央视频道", "https://a.test/4.m3u8"),
            ],
        )

    def test_settings_group_limits_updated(self):
        settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(
            settings["thresholds"]["non_priority_group_limits"],
            {"港澳台": 80, "体育频道": 60, "儿童频道": 40, "地方频道": 120},
        )


if __name__ == "__main__":
    unittest.main()
