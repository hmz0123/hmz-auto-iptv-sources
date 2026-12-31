# -*- coding: utf-8 -*-
"""直播分组归属单测：上游 group-title="央视卫视" 混合组不得污染频道分类"""
import unittest

from core.live import (
    LIVE_AUDIO_ONLY_BLOCKLIST,
    LIVE_MISLABELED_BLOCKLIST,
    PINNED_LIVE_CHANNELS,
    categorize_channel,
    is_excluded_live_group,
    is_valid_channel_entry,
    itv_channel_code_mismatch,
    normalize_channel_name,
    parse_live_content,
)


class LiveGroupingTests(unittest.TestCase):
    MIX_GROUP = "央视卫视"

    def test_local_satellite_channels_not_misclassified_as_cctv(self):
        for name in ("湖南卫视", "东南卫视", "浙江卫视", "东方卫视4K", "北京卫视"):
            with self.subTest(name=name):
                self.assertEqual(
                    categorize_channel(name, self.MIX_GROUP), "地方卫视频道"
                )

    def test_cctv_channels_still_classified_as_cctv(self):
        for name in ("CCTV-1 综合", "CCTV5+体育赛事", "CGTN", "央视新闻", "中央1套"):
            with self.subTest(name=name):
                self.assertEqual(
                    categorize_channel(name, self.MIX_GROUP), "CCTV央视频道"
                )

    def test_mixed_group_local_channels_reclassified_by_name(self):
        # 淘汰分组条目按频道名二次归类：明确省市真电视频道归地方频道、少儿归儿童频道
        for name in ("山东教育", "齐鲁频道"):
            with self.subTest(name=name):
                self.assertEqual(categorize_channel(name, self.MIX_GROUP), "地方频道")
        self.assertEqual(categorize_channel("卡酷少儿", self.MIX_GROUP), "儿童频道")
        # 无明确电视归属的轮播/剧场条目直接丢弃（fail-closed）
        self.assertIsNone(categorize_channel("怀旧剧场", self.MIX_GROUP))

    def test_other_group_keywords_unchanged(self):
        self.assertEqual(categorize_channel("浙江卫视", "卫视频道"), "地方卫视频道")
        self.assertEqual(categorize_channel("CCTV-1 综合", ""), "CCTV央视频道")
        # 历年春晚分组已淘汰：轮播/晚会类内容直接丢弃
        self.assertIsNone(categorize_channel("2026央视春晚", "央视卫视"))

    def test_foreign_central_channels_not_misclassified(self):
        for name in ("韩国韩国中央", "韩国lKCTV中央台", "朝鲜中央台"):
            with self.subTest(name=name):
                self.assertNotEqual(
                    categorize_channel(name, self.MIX_GROUP), "CCTV央视频道"
                )
        self.assertEqual(categorize_channel("中央电视台", self.MIX_GROUP), "CCTV央视频道")

    def test_audio_only_blocklist_and_pinned_jiangsu(self):
        for url in LIVE_AUDIO_ONLY_BLOCKLIST:
            self.assertFalse(is_valid_channel_entry("江苏卫视", url))
        self.assertTrue(PINNED_LIVE_CHANNELS)
        for item in PINNED_LIVE_CHANNELS:
            self.assertEqual(normalize_channel_name(item["name"]), item["name"])
            self.assertIn(categorize_channel(item["name"]), ("CCTV央视频道", "地方卫视频道"))
            self.assertTrue(is_valid_channel_entry(item["name"], item["url"]))

    def test_radio_anime_and_timestamp_groups_excluded(self):
        for g in ("广播", "境外广播", "动漫/日本动漫", "中国动漫", "动画片", "更新时间"):
            with self.subTest(group=g):
                self.assertTrue(is_excluded_live_group(g))
        self.assertFalse(is_excluded_live_group("CCTV央视频道"))
        data = (
            "广播,#genre#\n音乐之声,https://a.test/1.m3u8\n\n"
            "动漫/日本动漫,#genre#\n某动画,https://b.test/2.m3u8\n\n"
            "更新时间,#genre#\n关于本源,https://c.test/3.m3u8\n\n"
            "CCTV央视频道,#genre#\nCCTV1,https://d.test/1.m3u8\n"
        )
        parsed = parse_live_content(data)
        self.assertEqual([(c["name"], c["url"]) for c in parsed], [("CCTV1", "https://d.test/1.m3u8")])

    def test_itv_channel_code_identity_gate(self):
        anhui = "http://112.99.193.34:9901/tsfile/live/0130_1.m3u8?key=txiptv"
        east = "http://112.123.243.37:50085/tsfile/live/0124_1.m3u8?key=txiptv"
        jiangsu = "http://218.104.239.114:9901/tsfile/live/0127_1.m3u8?key=txiptv"
        self.assertTrue(is_valid_channel_entry("安徽卫视", anhui))
        self.assertTrue(is_valid_channel_entry("东方卫视", east))
        self.assertTrue(is_valid_channel_entry("江苏卫视", jiangsu))
        # 0130 错标为东方卫视、0124 错标为安徽卫视均须拒绝
        self.assertTrue(itv_channel_code_mismatch("东方卫视", anhui))
        self.assertFalse(is_valid_channel_entry("东方卫视", anhui))
        self.assertTrue(itv_channel_code_mismatch("安徽卫视", east))
        self.assertFalse(is_valid_channel_entry("安徽卫视", east))
        for url in LIVE_MISLABELED_BLOCKLIST:
            self.assertFalse(is_valid_channel_entry("东方卫视", url))


if __name__ == "__main__":
    unittest.main()
