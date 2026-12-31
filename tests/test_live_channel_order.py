# -*- coding: utf-8 -*-
"""直播分组内频道排序单测：同频道聚合、线路测速优先与各分组固定频道顺序（纯离线）"""
import os
import tempfile
import unittest
from unittest import mock

from core import live


def make_line(name, idx, score=999, group="", latency=None):
    return {
        "name": name,
        "url": f"https://order.test/{group or 'g'}/{name}/{idx}.m3u8",
        "group": group,
        "score": score,
        "latency": latency if latency is not None else score,
    }


def channel_sequence(items):
    """按连续线路块提取频道名；同名频道再次出现即说明线路被打散"""
    seq = []
    for item in items:
        name = item["name"]
        if not seq or seq[-1] != name:
            seq.append(name)
    return seq


class LiveChannelOrderTests(unittest.TestCase):
    def assert_aggregated_best_first(self, items):
        names = [c["name"] for c in items]
        self.assertEqual(channel_sequence(items), list(dict.fromkeys(names)), "同一频道线路被打散")
        blocks = []
        for item in items:
            name = item["name"]
            if blocks and blocks[-1][0] == name:
                blocks[-1][1].append(item)
            else:
                blocks.append((name, [item]))
        for name, lines in blocks:
            quality = [(c.get("score", 999), c.get("latency", 999)) for c in lines]
            self.assertEqual(quality, sorted(quality), f"{name} 线路未按测速从优到劣排列")

    def test_same_channel_aggregated_best_first_in_all_groups(self):
        # 交错输入多个频道与不同评分，六个白名单分组均须同频道紧挨且线路按评分升序
        for group in live.LIVE_GENRE_ORDER:
            with self.subTest(group=group):
                names = ["乙频道", "甲频道", "丙频道", "丁频道"]
                lines = [
                    make_line(name, idx, score=(idx * 37 + offset * 11) % 90 + 1, group=group)
                    for offset in range(4)
                    for idx, name in enumerate(names)
                ]
                trimmed, _ = live.allocate_channel_quota(
                    {group: lines}, max_live_total=200, max_per_ch=6
                )
                self.assert_aggregated_best_first(trimmed[group])

    def test_normalized_name_variants_form_one_contiguous_block(self):
        # 模拟解析阶段归一化后的产出：三种写法均收敛为 CCTV1
        lines = [
            make_line(live.normalize_channel_name(raw), idx, score, group="CCTV央视频道")
            for idx, (raw, score) in enumerate(
                [("CCTV-1 综合", 50), ("CCTV2", 10), ("CCTV1", 20), ("CCTV 1", 80)]
            )
        ]
        trimmed, _ = live.allocate_channel_quota(
            {"CCTV央视频道": lines}, max_live_total=100, max_per_ch=6
        )
        result = trimmed["CCTV央视频道"]
        self.assertEqual(channel_sequence(result), ["CCTV1", "CCTV2"])
        self.assertEqual([c["score"] for c in result[:3]], [20, 50, 80])
        self.assert_aggregated_best_first(result)

    def test_cctv_group_strict_number_order_with_regions_and_cgtn_tail(self):
        extras = ["CGTN英语", "央视台球", "CGTN法语", "CCTV4亚洲", "CGTN", "CCTV"]
        names = list(reversed(list(live.CCTV_CHANNEL_ORDER) + extras))
        lines = [make_line(name, i, score=100 - i, group="CCTV央视频道") for i, name in enumerate(names)]
        trimmed, _ = live.allocate_channel_quota(
            {"CCTV央视频道": lines}, max_live_total=200, max_per_ch=6
        )
        result = trimmed["CCTV央视频道"]
        expected = (
            list(live.CCTV_CHANNEL_ORDER)
            + ["CCTV", "CCTV4亚洲", "央视台球"]
            + ["CGTN", "CGTN法语", "CGTN英语"]
        )
        self.assertEqual(channel_sequence(result), expected)
        self.assert_aggregated_best_first(result)

    def test_cctv_channel_order_not_overridden_by_better_line_score(self):
        lines = [
            make_line("CCTV17", 0, 1, group="CCTV央视频道"),
            make_line("CCTV5+", 1, 2, group="CCTV央视频道"),
            make_line("CCTV4美洲", 2, 3, group="CCTV央视频道"),
            make_line("CCTV1", 3, 999, group="CCTV央视频道"),
        ]
        trimmed, _ = live.allocate_channel_quota(
            {"CCTV央视频道": lines}, max_live_total=100, max_per_ch=6
        )
        self.assertEqual(
            channel_sequence(trimmed["CCTV央视频道"]),
            ["CCTV1", "CCTV4美洲", "CCTV5+", "CCTV17"],
        )

    def test_satellite_group_hot_then_provincial_then_small(self):
        # 装饰性前缀仅影响排序匹配，不参与合源；小卫视即使测速更优也排末尾
        top = list(live.TOP_SATELLITE_CHANNEL_ORDER)
        top[4] = "BRTV 北京卫视"
        provincial = list(live.PROVINCIAL_SATELLITE_ORDER)
        provincial[provincial.index("陕西卫视")] = "💚陕西卫视"
        small = ["东南卫视", "星空卫视", "大湾区卫视", "东方卫视4K", "福建海峡卫视", "汉天卫视"]
        names = list(reversed(top + provincial + small))
        lines = [
            make_line(name, i, score=1 if name in small else 100 + i, group="地方卫视频道")
            for i, name in enumerate(names)
        ]
        trimmed, _ = live.allocate_channel_quota(
            {"地方卫视频道": lines}, max_live_total=200, max_per_ch=6
        )
        result = trimmed["地方卫视频道"]
        self.assertEqual(channel_sequence(result), top + provincial + sorted(small))
        self.assert_aggregated_best_first(result)

    def test_other_groups_core_channels_first_then_name(self):
        for group, core in live.NON_PRIORITY_GROUP_CHANNEL_ORDER.items():
            with self.subTest(group=group):
                extras = ("Z末尾台", "A开头台", "M中间台")
                names = list(reversed(list(core) + list(extras)))
                lines = [
                    make_line(name, i, score=1 if name in extras else 200 + i, group=group)
                    for i, name in enumerate(names)
                ]
                trimmed, _ = live.allocate_channel_quota(
                    {group: lines}, max_live_total=200, max_per_ch=6
                )
                result = trimmed[group]
                self.assertEqual(channel_sequence(result), list(core) + sorted(extras))
                self.assert_aggregated_best_first(result)

    def test_quota_limits_and_group_caps_preserved_under_tight_budget(self):
        groups = {
            "CCTV央视频道": [
                make_line("CCTV1", i, score=10 + i, group="CCTV央视频道") for i in range(12)
            ],
            "港澳台": [
                make_line(f"港澳台{i}", 0, score=20, group="港澳台") for i in range(120)
            ],
            "地方频道": [
                make_line(f"地方台{i}", 0, score=20, group="地方频道") for i in range(200)
            ],
        }
        trimmed, _ = live.allocate_channel_quota(
            groups,
            max_live_total=80,
            max_per_ch=6,
            non_priority_group_limits={"港澳台": 80, "地方频道": 120},
        )
        self.assertEqual(sum(len(v) for v in trimmed.values()), 80)
        self.assertEqual(len(trimmed["CCTV央视频道"]), live.PRIORITY_MAX_STREAMS_PER_CHANNEL)
        self.assertEqual(len(trimmed["港澳台"]), 72)
        self.assertNotIn("地方频道", trimmed)
        for group, items in trimmed.items():
            self.assert_aggregated_best_first(items)

    def test_build_artifact_writes_channels_in_specified_order(self):
        response = mock.MagicMock()
        response.status = 200
        response.headers = {"Content-Type": "video/mp2t"}
        response.read.return_value = b"\x47" + b"x" * 16383
        response.__enter__.return_value = response
        parsed = [
            make_line("CCTV17", 0, group="CCTV央视频道"),
            make_line("CCTV1", 0, group="CCTV央视频道"),
            make_line("CCTV4美洲", 0, group="CCTV央视频道"),
            make_line("黑龙江卫视", 0, group="地方卫视频道"),
            make_line("湖南卫视", 0, group="地方卫视频道"),
            make_line("浙江卫视", 0, group="地方卫视频道"),
        ]
        settings = {
            "thresholds": {"min_valid_live_channels": 1},
            "registry": {},
            "pinned_live_channels": [],
        }
        with tempfile.TemporaryDirectory(dir=".") as temp_dir:
            original_cwd = os.getcwd()
            os.chdir(temp_dir)
            try:
                with mock.patch.object(live, "fetch_url_text", return_value="playlist"), \
                        mock.patch.object(live, "parse_live_content", return_value=parsed), \
                        mock.patch.object(
                            live, "run_parallel",
                            side_effect=lambda fn, items, workers=20: [fn(item) for item in items],
                        ), \
                        mock.patch.object(live.urllib.request, "urlopen", return_value=response):
                    live.process_live_sources_and_build(
                        {"live_sources": []}, ["https://source.test/list.m3u"], "tag", settings
                    )
                groups = {}
                current = ""
                with open("tvbox_live.txt", encoding="utf-8") as stream:
                    for line in stream.read().splitlines():
                        if line.endswith(",#genre#"):
                            current = line.split(",", 1)[0]
                            groups[current] = []
                        elif "," in line and current:
                            name, url = line.rsplit(",", 1)
                            groups[current].append(
                                {"name": name, "url": url, "score": 999, "latency": 999}
                            )
                self.assertEqual(
                    channel_sequence(groups["CCTV央视频道"]),
                    ["CCTV1", "CCTV4美洲", "CCTV17"],
                )
                self.assertEqual(
                    channel_sequence(groups["地方卫视频道"]),
                    ["湖南卫视", "浙江卫视", "黑龙江卫视"],
                )
                for items in groups.values():
                    self.assert_aggregated_best_first(items)
            finally:
                os.chdir(original_cwd)


if __name__ == "__main__":
    unittest.main()
