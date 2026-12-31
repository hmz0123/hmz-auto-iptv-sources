# -*- coding: utf-8 -*-
"""上游抓源发现与分片测速封顶离线单测（纯离线、不触网）"""
import json
import pathlib
import unittest
from unittest import mock

from core.builder import CMS_SEGMENT_SPEEDTEST_CAP, speedtest_cms_segments
from core.vod import CMS_API_URL_PATTERN, discover_new_upstream_sources

ROOT = pathlib.Path(__file__).resolve().parent.parent


def empty_registry(purged=()):
    return {
        "live_sources": [],
        "vod_sources": [],
        "cms_apis": [],
        "purged_seeds": list(purged),
        "discovery_pages": [],
    }


def discovery_settings(max_disc=25):
    return {
        "registry": {
            "max_new_discoveries_per_run": max_disc,
            "max_discovery_pages": 60,
            "max_discovery_pages_per_run": 32,
        }
    }


class DiscoveryExtractionTests(unittest.TestCase):
    """发现页语料提取：TXT 直播列表与放宽后的 CMS 接口路径"""

    def _discover(self, texts, purged=(), existing=None, max_disc=25):
        registry = empty_registry(purged)
        if existing:
            registry["live_sources"] = [{"url": u} for u in existing.get("live", [])]
            registry["cms_apis"] = [{"api": u} for u in existing.get("cms", [])]
        return discover_new_upstream_sources(
            registry, {}, discovery_settings(max_disc), (), extra_texts=texts
        )

    def test_txt_live_playlist_discovered(self):
        new_live, _, _ = self._discover(["https://a.test/iptv/list.txt"])
        self.assertEqual(new_live, ["https://a.test/iptv/list.txt"])

    def test_non_live_txt_ignored(self):
        new_live, new_vod, new_cms = self._discover(["https://a.test/docs/readme.txt"])
        self.assertEqual((new_live, new_vod, new_cms), ([], [], []))

    def test_m3u_still_discovered(self):
        new_live, _, _ = self._discover(["https://a.test/tv/index.m3u"])
        self.assertEqual(new_live, ["https://a.test/tv/index.m3u"])

    def test_cms_api_path_variants_discovered(self):
        text = (
            "https://a.test/api.php/provide/vod\n"
            "https://b.test/api/provide/vod\n"
            "https://c.test/provide/vod/from/jinyingm3u8/at/xml\n"
        )
        _, _, new_cms = self._discover([text])
        self.assertEqual(
            new_cms,
            [
                "https://a.test/api.php/provide/vod/",
                "https://b.test/api/provide/vod/",
                "https://c.test/provide/vod/from/jinyingm3u8/at/xml/",
            ],
        )

    def test_cms_api_query_stripped(self):
        _, _, new_cms = self._discover(["https://a.test/api.php/provide/vod?ac=list&pg=1"])
        self.assertEqual(new_cms, ["https://a.test/api.php/provide/vod/"])

    def test_cms_pattern_does_not_match_unrelated_paths(self):
        self.assertIsNone(CMS_API_URL_PATTERN.search("https://a.test/vod/list"))
        self.assertIsNotNone(CMS_API_URL_PATTERN.search("https://a.test/api/provide/vod"))

    def test_multi_repo_entry_not_treated_as_live_or_vod(self):
        new_live, new_vod, new_cms = self._discover(["https://raw.githubusercontent.com/x/y/main/dc.json"])
        self.assertEqual((new_live, new_vod, new_cms), ([], [], []))

    def test_purged_and_existing_urls_skipped(self):
        new_live, _, new_cms = self._discover(
            [
                "https://a.test/iptv/purged.txt",
                "https://b.test/iptv/existing.txt",
                "https://c.test/api.php/provide/vod",
            ],
            purged=("https://a.test/iptv/purged.txt",),
            existing={
                "live": ["https://b.test/iptv/existing.txt"],
                "cms": ["https://c.test/api.php/provide/vod"],
            },
        )
        self.assertEqual(new_live, [])
        self.assertEqual(new_cms, [])

    def test_discovery_quota_from_settings(self):
        texts = [f"https://a.test/iptv/list{i}.txt" for i in range(10)]
        new_live, _, _ = self._discover(texts, max_disc=3)
        self.assertEqual(len(new_live), 3)


class SpeedtestCapTests(unittest.TestCase):
    """分片真测速抽测封顶（探测函数打桩，不触网）"""

    def _sites(self, count):
        return [
            {"key": f"s{i}", "name": f"站点{i}", "api": f"https://a.test/{i}/api.php/provide/vod/", "type": 1}
            for i in range(count)
        ]

    def test_default_cap_limits_probe_count(self):
        sites = self._sites(40)
        with mock.patch(
            "core.builder._probe_single_cms_segment_speed", return_value=(0, 9999)
        ) as probe:
            result = speedtest_cms_segments(sites, top_n=40, workers=4)
        self.assertEqual(probe.call_count, CMS_SEGMENT_SPEEDTEST_CAP)
        self.assertEqual(len(result), len(sites))

    def test_top_n_below_cap_is_respected(self):
        sites = self._sites(40)
        with mock.patch(
            "core.builder._probe_single_cms_segment_speed", return_value=(0, 9999)
        ) as probe:
            speedtest_cms_segments(sites, top_n=20, workers=4)
        self.assertEqual(probe.call_count, 20)

    def test_cap_can_be_overridden(self):
        sites = self._sites(40)
        with mock.patch(
            "core.builder._probe_single_cms_segment_speed", return_value=(0, 9999)
        ) as probe:
            speedtest_cms_segments(sites, top_n=40, workers=4, cap=10)
        self.assertEqual(probe.call_count, 10)

    def test_zero_top_n_returns_input_untouched(self):
        sites = self._sites(3)
        with mock.patch("core.builder._probe_single_cms_segment_speed") as probe:
            result = speedtest_cms_segments(sites, top_n=0)
        self.assertIs(result, sites)
        probe.assert_not_called()


class SettingsAndSeedsTests(unittest.TestCase):
    """第 ② 步参数与种子完整性"""

    @classmethod
    def setUpClass(cls):
        cls.settings = json.loads((ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        cls.seeds = json.loads((ROOT / "config" / "seeds.json").read_text(encoding="utf-8"))

    def test_registry_expansion_values(self):
        reg = self.settings["registry"]
        self.assertEqual(reg["max_live_sources_cap"], 90)
        self.assertEqual(reg["max_new_discoveries_per_run"], 25)
        self.assertEqual(reg["max_discovery_pages_per_run"], 32)
        self.assertEqual(reg["max_discovered_fail_streak"], 4)

    def test_untouched_registry_guards(self):
        reg = self.settings["registry"]
        self.assertEqual(reg["max_seed_suspend_streak"], 6)
        self.assertEqual(reg["max_vod_sources_cap"], 80)
        self.assertEqual(reg["max_cms_apis_cap"], 180)
        self.assertEqual(reg["purge_seed_fail_streak"], 15)
        self.assertEqual(reg["purge_seed_fail_days"], 15)

    def test_speedtest_top_n_values(self):
        self.assertEqual(self.settings["thresholds"]["cms_segment_speedtest_top_n"], 32)
        self.assertEqual(self.settings["editions"]["lite_cms_speedtest_top_n"], 20)

    def test_new_high_confidence_seeds_present(self):
        live = self.seeds["live_source_urls"]
        cms = {c["api"].rstrip("/") for c in self.seeds["cms_api_list"]}
        self.assertIn("https://iptv-org.github.io/iptv/languages/zho.m3u", live)
        self.assertIn("https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u", live)
        for api in (
            "https://api.douapi.cc/api.php/provide/vod",
            "https://api.ddapi.cc/api.php/provide/vod",
            "https://bhziyuan.com/api.php/provide/vod",
        ):
            self.assertIn(api, cms)

    def test_seed_entries_are_well_formed(self):
        live = self.seeds["live_source_urls"]
        self.assertEqual(len(live), len(set(live)))
        for url in live:
            self.assertTrue(url.startswith(("http://", "https://")), url)
            self.assertNotIn(" ", url)
        cms_list = self.seeds["cms_api_list"]
        keys = [c["key"] for c in cms_list]
        self.assertEqual(len(keys), len(set(keys)))
        apis = [c["api"].rstrip("/") for c in cms_list]
        self.assertEqual(len(apis), len(set(apis)))
        for entry in cms_list:
            self.assertTrue(entry["api"].startswith(("http://", "https://")), entry["api"])
            self.assertTrue(str(entry.get("name", "")).strip())


if __name__ == "__main__":
    unittest.main()
