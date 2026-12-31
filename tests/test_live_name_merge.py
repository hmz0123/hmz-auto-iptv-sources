# -*- coding: utf-8 -*-
"""央视/CGTN 频道名归一化合源单测：同频道不同写法必须收敛到同一标准名"""
import unittest

from core.live import normalize_channel_name


class LiveChannelNameMergeTests(unittest.TestCase):
    def test_cctv_number_variants_merge(self):
        cases = {
            "CCTV1": "CCTV1",
            "CCTV-1": "CCTV1",
            "CCTV 1": "CCTV1",
            "CCTV-1 综合": "CCTV1",
            "CCTV1新闻综合": "CCTV1",
            "CCTV-1高清": "CCTV1",
            "CCTV1 综合HD": "CCTV1",
            "CCTV5+": "CCTV5+",
            "CCTV-5+ 体育赛事": "CCTV5+",
            "CCTV5+ HD": "CCTV5+",
            "CCTV16 奥林匹克": "CCTV16",
            "CCTV-17 农业农村": "CCTV17",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_channel_name(raw), expected)

    def test_cctv_regional_versions_do_not_merge_with_main(self):
        cases = {
            "CCTV-4 America": "CCTV4美洲",
            "CCTV-4 中文国际美洲": "CCTV4美洲",
            "CCTV-4 Europe": "CCTV4欧洲",
            "CCTV-4 中文国际欧洲": "CCTV4欧洲",
            "CCTV-4 中文国际": "CCTV4",
            "CCTV4": "CCTV4",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_channel_name(raw), expected)
        self.assertNotEqual(
            normalize_channel_name("CCTV-4 America"),
            normalize_channel_name("CCTV4"),
        )

    def test_nonstandard_cctv_names_not_forced_merge(self):
        for raw in ("CCTV+ 1", "CCTV+ 2", "Red CCTV", "CCTV"):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_channel_name(raw), raw)

    def test_cgtn_language_aliases_merge(self):
        cases = {
            "CGTN英语": "CGTN英语",
            "CGTN-英语": "CGTN英语",
            "CGTN ENGLISH": "CGTN英语",
            "CGTNFRENCH": "CGTN法语",
            "CGTN法语": "CGTN法语",
            "CGTNSPANISH": "CGTN西语",
            "CGTN西语": "CGTN西语",
            "CGTNARABIC": "CGTN阿语",
            "CGTNRUSSIAN": "CGTN俄语",
            "CGTNDOCUMENTARY": "CGTN纪录",
            "CGTN记录": "CGTN纪录",
            "CGTN纪录": "CGTN纪录",
            "CGTN": "CGTN",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_channel_name(raw), expected)

    def test_satellite_channels_unchanged(self):
        self.assertEqual(normalize_channel_name("江苏卫视"), "江苏卫视")
        self.assertEqual(normalize_channel_name("浙江卫视高清"), "浙江卫视")

    def test_dongfang_uhd_kept_separate(self):
        for raw in ("东方卫视4K", "看东方4K", "东方卫视4K超高清", "看东方4K超高清"):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_channel_name(raw), "东方卫视4K")
        self.assertNotEqual(normalize_channel_name("东方卫视4K"), "东方卫视")


if __name__ == "__main__":
    unittest.main()
