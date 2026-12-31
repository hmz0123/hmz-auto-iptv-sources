# -*- coding: utf-8 -*-
"""直播频道防串台校验与弱流降权单测（纯离线、不触网）"""
import os
import tempfile
import unittest
from unittest import mock

from core import live


class ChannelNameNoMergeTests(unittest.TestCase):
    """带明显后缀的频道不得被模糊并入主频道"""

    def test_cctv_two_digit_number_with_suffix_never_truncated(self):
        cases = {
            "CCTV13新闻": "CCTV13",
            "CCTV-13 新闻综合": "CCTV13",
            "CCTV13新闻HD": "CCTV13",
            "CCTV1新闻综合": "CCTV1",
            "CCTV17农业农村": "CCTV17",
            "CCTV130": "CCTV130",
            "CCTV5+体育赛事": "CCTV5+",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(live.normalize_channel_name(raw), expected)
        self.assertNotEqual(live.normalize_channel_name("CCTV13新闻"), "CCTV1")

    def test_province_prefixed_non_satellite_channels_not_merged_into_satellite(self):
        for raw in ("湖南都市", "湖南经视", "湖南卫视都市频道", "湖南卫视经视"):
            with self.subTest(raw=raw):
                norm = live.normalize_channel_name(raw)
                self.assertNotEqual(norm, "湖南卫视")
                self.assertFalse(live.is_priority_live_channel(raw))
        self.assertEqual(live.normalize_channel_name("湖南都市"), "湖南都市")
        self.assertEqual(live.normalize_channel_name("湖南经视"), "湖南经视")
        self.assertEqual(live.normalize_channel_name("湖南卫视高清"), "湖南卫视")

    def test_distinct_suffix_channels_stay_separate_in_group_sort(self):
        items = [
            {"name": "湖南卫视", "url": "https://a.test/1.m3u8", "score": 200, "latency": 200},
            {"name": "湖南都市", "url": "https://a.test/2.m3u8", "score": 10, "latency": 10},
            {"name": "湖南经视", "url": "https://a.test/3.m3u8", "score": 20, "latency": 20},
        ]
        ordered = live.sort_group_channels("地方卫视频道", items)
        self.assertEqual(
            [c["name"] for c in ordered], ["湖南卫视", "湖南经视", "湖南都市"]
        )
        self.assertNotIn("湖南卫视", [c["name"] for c in ordered[1:]])


class ChannelUrlCrossConflictTests(unittest.TestCase):
    """URL 路径与频道名交叉防串台"""

    def test_cctv_target_rejects_other_cctv_numbers_and_itv_codes(self):
        bad_urls = (
            "https://cdn.test/live/cctv5/index.m3u8",
            "https://cdn.test/tsfile/live/0008_1.m3u8",
            "https://cdn.test/gitv_live/G_CCTV-13-HQ/G_CCTV-13-HQ.m3u8",
            "https://cdn.test/live?channel=cctv5",
        )
        for url in bad_urls:
            with self.subTest(url=url):
                self.assertTrue(live.is_channel_url_mismatch("CCTV1", url))
                self.assertFalse(live.is_valid_channel_entry("CCTV1", url))

    def test_cctv_target_accepts_own_number_and_unmarked_path(self):
        good_urls = (
            "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-1-HQ/G_CCTV-1-HQ.m3u8",
            "https://cdn.test/tsfile/live/0001_1.m3u8",
            "https://59.172.112.202:8000/hls/20/index.m3u8",
        )
        for url in good_urls:
            with self.subTest(url=url):
                self.assertFalse(live.is_channel_url_mismatch("CCTV1", url))
                self.assertTrue(live.is_valid_channel_entry("CCTV1", url))
        self.assertFalse(
            live.is_channel_url_mismatch("CCTV5+", "https://cdn.test/G_CCTV-5-HQ/index.m3u8")
        )

    def test_satellite_target_rejects_other_province_pinyin(self):
        bad_urls = (
            "https://cdn.test/gitv_live/G_JIANGSU-HQ/G_JIANGSU-HQ.m3u8",
            "https://cdn.test/live/zhejiang.m3u8",
            "https://cdn.test/live?channel=guangdong",
        )
        for url in bad_urls:
            with self.subTest(url=url):
                self.assertTrue(live.is_channel_url_mismatch("湖南卫视", url))
                self.assertFalse(live.is_valid_channel_entry("湖南卫视", url))

    def test_satellite_target_accepts_own_province_and_pinned_urls(self):
        for name, url in (
            ("湖南卫视", "https://cdn.test/gitv_live/G_HUNAN-HQ/G_HUNAN-HQ.m3u8"),
            ("江苏卫视", "https://shangyan-livod-cdn.cmsrict.com/gitv_live/G_JIANGSU-HQ/G_JIANGSU-HQ.m3u8"),
            ("江苏卫视", "http://59.172.112.202:8000/hls/20/index.m3u8"),
            ("东方卫视", "http://bp-resource-dfl.bestv.cn/155/3/video.m3u8"),
        ):
            with self.subTest(name=name, url=url):
                self.assertFalse(live.is_channel_url_mismatch(name, url))
                self.assertTrue(live.is_valid_channel_entry(name, url))
        self.assertIn("湖南卫视", live.normalize_channel_name("湖南卫视"))

    def test_cross_type_conflict_and_host_only_false_positive_guard(self):
        # 省级卫视标注指向 CCTV 台号、CCTV 标注指向省份拼音均须拦截
        self.assertTrue(live.is_channel_url_mismatch("湖南卫视", "https://cdn.test/G_CCTV-13-HQ/1.m3u8"))
        self.assertTrue(live.is_channel_url_mismatch("CCTV1", "https://cdn.test/G_JIANGSU-HQ/1.m3u8"))
        # 仅 CDN 域名含地名、路径无归属时不误杀
        self.assertFalse(live.is_channel_url_mismatch("江苏卫视", "https://hunan-cdn.test/live/20/index.m3u8"))
        # 路径同时含目标台号与其它台号时保守放行，避免误伤复用地址
        self.assertFalse(live.is_channel_url_mismatch("CCTV1", "https://cdn.test/live/cctv1_cctv5/index.m3u8"))

    def test_shanxi_shaanxi_spelling_compatibility(self):
        self.assertFalse(live.is_channel_url_mismatch("陕西卫视", "https://cdn.test/G_SHANXI-HQ/1.m3u8"))
        self.assertTrue(live.is_channel_url_mismatch("广东卫视", "https://cdn.test/G_SHANXI-HQ/1.m3u8"))
        self.assertTrue(live.is_channel_url_mismatch("山西卫视", "https://cdn.test/G_SHAANXI-HQ/1.m3u8"))

    def test_parse_and_history_fallback_drop_mismatched_lines(self):
        data = (
            "地方卫视频道,#genre#\n"
            "湖南卫视,https://cdn.test/G_JIANGSU-HQ/G_JIANGSU-HQ.m3u8\n"
            "湖南卫视,https://cdn.test/G_HUNAN-HQ/G_HUNAN-HQ.m3u8\n"
            "CCTV央视频道,#genre#\n"
            "CCTV1,https://cdn.test/G_CCTV-13-HQ/1.m3u8\n"
            "CCTV1,https://cdn.test/G_CCTV-1-HQ/1.m3u8\n"
        )
        parsed = live.parse_live_content(data)
        self.assertEqual(
            [(c["name"], c["url"]) for c in parsed],
            [
                ("湖南卫视", "https://cdn.test/G_HUNAN-HQ/G_HUNAN-HQ.m3u8"),
                ("CCTV1", "https://cdn.test/G_CCTV-1-HQ/1.m3u8"),
            ],
        )
        # 历史兜底同样调用 is_valid_channel_entry，串台行不得复活
        self.assertFalse(
            live.is_valid_channel_entry("湖南卫视", "https://cdn.test/G_ZHEJIANG-HQ/1.m3u8")
        )


class WeakStreamDemotionTests(unittest.TestCase):
    """弱流/高延迟抖动线路降权，高带宽低延迟直连优先"""

    @staticmethod
    def make_line(idx, score, latency, slice_kbs, url_host="direct"):
        return {
            "name": "CCTV1",
            "url": f"https://{url_host}.test/live/{idx}.m3u8",
            "group": "CCTV央视频道",
            "score": score,
            "latency": latency,
            "slice_kbs": slice_kbs,
        }

    def test_weak_stream_penalty_weights_throughput_and_latency(self):
        self.assertEqual(live.live_weak_stream_penalty({"latency": 80, "slice_kbs": 900}), 0.0)
        low_kbps = live.live_weak_stream_penalty({"latency": 90, "slice_kbs": 120})
        high_latency = live.live_weak_stream_penalty({"latency": 400, "slice_kbs": 900})
        both_weak = live.live_weak_stream_penalty({"latency": 700, "slice_kbs": 120})
        self.assertGreater(low_kbps, 100)
        self.assertGreater(high_latency, 200)
        self.assertGreater(both_weak, high_latency)
        self.assertLessEqual(both_weak, live.WEAK_STREAM_MAX_PENALTY)

    def test_stable_high_bandwidth_lines_take_top_two_slots(self):
        # 弱流基础 score 反而更低，经吞吐/延迟惩罚后仍须排在两条稳定直连之后
        lines = [
            self.make_line(0, score=58, latency=600, slice_kbs=110, url_host="weak-jitter"),
            self.make_line(1, score=62, latency=80, slice_kbs=1200, url_host="fast-direct-1"),
            self.make_line(2, score=60, latency=520, slice_kbs=180, url_host="slow-cdn"),
            self.make_line(3, score=70, latency=95, slice_kbs=850, url_host="fast-direct-2"),
        ]
        ordered = live.sort_group_channels("CCTV央视频道", lines)
        self.assertEqual(
            [c["url"] for c in ordered[:2]],
            [
                "https://fast-direct-1.test/live/1.m3u8",
                "https://fast-direct-2.test/live/3.m3u8",
            ],
        )
        self.assertEqual(
            {c["url"] for c in ordered[2:]},
            {
                "https://weak-jitter.test/live/0.m3u8",
                "https://slow-cdn.test/live/2.m3u8",
            },
        )

    def test_score_calculation_demotes_weak_stream_in_build(self):
        response = mock.MagicMock()
        response.status = 200
        response.headers = {"Content-Type": "video/mp2t"}
        response.read.return_value = b"\x47" + b"x" * 16383
        response.__enter__.return_value = response
        parsed = [
            {"name": "CCTV1", "url": "https://weak.test/cctv1.m3u8", "group": "CCTV央视频道"},
            {"name": "CCTV1", "url": "https://direct.test/cctv1.m3u8", "group": "CCTV央视频道"},
            {"name": "CCTV2", "url": "https://direct.test/cctv2_1.m3u8", "group": "CCTV央视频道"},
            {"name": "CCTV2", "url": "https://direct.test/cctv2_2.m3u8", "group": "CCTV央视频道"},
            {"name": "CCTV2", "url": "https://direct.test/cctv2_3.m3u8", "group": "CCTV央视频道"},
        ]
        settings = {
            "thresholds": {
                "min_valid_live_channels": 1,
                "drop_slow_live_streams": False,
            },
            "registry": {},
            "pinned_live_channels": [],
        }
        # fetch_one_live_source 消耗 2 次 time.time，随后每条线路探测消耗 3 次（t0 / lat / 速率）
        clock = [1000.0, 1000.01]
        for slot in range(len(parsed)):
            if slot == 0:  # 弱流：500ms 延迟、32KB/s 吞吐
                clock += [3000.0, 3000.50, 3000.50]
            else:  # 稳定直连：50ms 延迟、320KB/s 吞吐
                clock += [2000.0 + slot, 2000.05 + slot, 2000.05 + slot]
        with tempfile.TemporaryDirectory(dir=".") as temp_dir:
            original_cwd = os.getcwd()
            os.chdir(temp_dir)
            try:
                with mock.patch.object(live, "fetch_url_text", return_value="playlist"), \
                        mock.patch.object(live, "parse_live_content", return_value=parsed), \
                        mock.patch.object(live.time, "time", side_effect=clock), \
                        mock.patch.object(
                            live, "run_parallel",
                            side_effect=lambda fn, items, workers=20: [fn(item) for item in items],
                        ), \
                        mock.patch.object(live.urllib.request, "urlopen", return_value=response):
                    live.process_live_sources_and_build(
                        {"live_sources": []}, ["https://source.test/list.m3u"], "tag", settings
                    )
                with open("tvbox_live.txt", encoding="utf-8") as stream:
                    cctv1_lines = [
                        ln.rsplit(",", 1)[1]
                        for ln in stream.read().splitlines()
                        if ln.startswith("CCTV1,")
                    ]
                self.assertEqual(
                    cctv1_lines,
                    ["https://direct.test/cctv1.m3u8", "https://weak.test/cctv1.m3u8"],
                )
            finally:
                os.chdir(original_cwd)


if __name__ == "__main__":
    unittest.main()
