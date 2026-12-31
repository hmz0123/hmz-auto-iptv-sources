# -*- coding: utf-8 -*-
"""重点频道分层配额与合格线告警离线单测（纯离线、不触网）"""
import unittest
from collections import Counter

from core.live import (
    OTHER_GROUP_LIMIT,
    PRIORITY_LIVE_CHANNELS,
    PRIORITY_MAX_STREAMS_PER_CHANNEL,
    PRIORITY_MIN_QUALIFIED_PER_CHANNEL,
    PRIORITY_SOFT_TARGET_PER_CHANNEL,
    _probe_attempts,
    allocate_channel_quota,
    is_priority_live_channel,
)


def make_channel(name, idx, score=100, group="CCTV央视频道"):
    return {
        "name": name,
        "url": f"https://a.test/{name}/{idx}.m3u8",
        "group": group,
        "score": score,
        "latency": score,
    }


class PriorityChannelTests(unittest.TestCase):
    """重点频道名单与探测重试次数"""

    def test_whitelist_covers_cctv_and_31_provincial_satellites(self):
        self.assertEqual(len(PRIORITY_LIVE_CHANNELS), 49)  # CCTV1~17 + CCTV5+ + 31 省级卫视
        for name in ("CCTV1", "CCTV17", "CCTV5+", "东方卫视", "新疆卫视"):
            with self.subTest(name=name):
                self.assertIn(name, PRIORITY_LIVE_CHANNELS)

    def test_name_variants_are_normalized_before_matching(self):
        for name in ("CCTV-1 综合", "CCTV1新闻综合", "CCTV5+体育赛事", "湖南卫视高清", "东方卫视"):
            with self.subTest(name=name):
                self.assertTrue(is_priority_live_channel(name))

    def test_non_priority_channels_not_matched(self):
        for name in ("CCTV-4 美洲", "CCTV-4 中文国际欧洲", "CCTV+ 1", "Red CCTV", "东方卫视4K", "深圳卫视", "CGTN", "凤凰卫视中文台"):
            with self.subTest(name=name):
                self.assertFalse(is_priority_live_channel(name))

    def test_region_variant_without_separator_follows_existing_normalization(self):
        # 既有归一化把无分隔符的地区写法并入主号，重点判定沿用同一规则，不在此另做修正
        self.assertTrue(is_priority_live_channel("CCTV4美洲"))

    def test_probe_attempts_pinned_priority_and_normal(self):
        pinned = {"https://a.test/pinned.m3u8"}
        self.assertEqual(_probe_attempts("CCTV1", "https://a.test/pinned.m3u8", pinned), 4)
        self.assertEqual(_probe_attempts("CCTV1", "https://a.test/1.m3u8", pinned), 3)
        self.assertEqual(_probe_attempts("某地方台", "https://a.test/2.m3u8", pinned), 2)


class AllocateChannelQuotaTests(unittest.TestCase):
    """分层配额：重点频道上限更高、优先凑满软目标、泛分组限额、合格线只告警"""

    def test_priority_channel_uses_higher_per_channel_cap(self):
        groups = {"CCTV央视频道": [make_channel("CCTV1", i, score=100 + i) for i in range(12)]}
        trimmed, _ = allocate_channel_quota(groups, max_live_total=1100, max_per_ch=6)
        self.assertEqual(len(trimmed["CCTV央视频道"]), PRIORITY_MAX_STREAMS_PER_CHANNEL)

    def test_normal_channel_keeps_max_streams_per_channel(self):
        groups = {
            "精选地方与轮播": [
                make_channel(f"地方台{i}", j, group="精选地方与轮播")
                for i in range(3)
                for j in range(9)
            ]
        }
        trimmed, _ = allocate_channel_quota(groups, max_live_total=1100, max_per_ch=6)
        counts = Counter(c["name"] for c in trimmed["精选地方与轮播"])
        self.assertTrue(counts)
        self.assertTrue(all(v <= 6 for v in counts.values()))

    def test_priority_soft_target_filled_before_long_tail_groups(self):
        # 普通分组排在字典前面、总配额紧张时，重点频道仍须先凑满软目标
        groups = {
            "海外剧": [make_channel(f"海外台{i}", 0, score=10, group="海外剧") for i in range(40)],
            "CCTV央视频道": [make_channel("CCTV1", i, score=500 + i) for i in range(8)],
        }
        trimmed, _ = allocate_channel_quota(
            groups, max_live_total=PRIORITY_SOFT_TARGET_PER_CHANNEL, max_per_ch=6
        )
        self.assertEqual(len(trimmed.get("CCTV央视频道", [])), PRIORITY_SOFT_TARGET_PER_CHANNEL)
        self.assertEqual(len(trimmed.get("海外剧", [])), 0)

    def test_non_priority_group_limits_applied(self):
        groups = {
            "港澳台": [make_channel(f"港澳台{i}", 0, group="港澳台") for i in range(120)],
            "地方频道": [make_channel(f"地方台{i}", 0, group="地方频道") for i in range(200)],
            "海外剧": [make_channel(f"海外台{i}", 0, group="海外剧") for i in range(90)],
        }
        trimmed, _ = allocate_channel_quota(groups, max_live_total=1100, max_per_ch=6)
        self.assertEqual(len(trimmed["港澳台"]), 80)
        self.assertEqual(len(trimmed["地方频道"]), 120)
        self.assertEqual(len(trimmed["海外剧"]), OTHER_GROUP_LIMIT)

    def test_group_limit_can_be_overridden_by_settings(self):
        groups = {
            "精选地方与轮播": [
                make_channel(f"地方台{i}", 0, group="精选地方与轮播") for i in range(30)
            ]
        }
        trimmed, _ = allocate_channel_quota(
            groups,
            max_live_total=1100,
            max_per_ch=6,
            non_priority_group_limits={"精选地方与轮播": 5},
        )
        self.assertEqual(len(trimmed["精选地方与轮播"]), 5)

    def test_total_quota_never_exceeded(self):
        groups = {
            "CCTV央视频道": [make_channel("CCTV1", i, score=100 + i) for i in range(20)],
            "地方卫视频道": [make_channel("江苏卫视", i, score=200 + i, group="地方卫视频道") for i in range(20)],
        }
        trimmed, _ = allocate_channel_quota(groups, max_live_total=10, max_per_ch=6)
        self.assertEqual(sum(len(v) for v in trimmed.values()), 10)

    def test_under_qualified_priority_channel_only_warns(self):
        groups = {"地方卫视频道": [make_channel("西藏卫视", i, group="地方卫视频道") for i in range(2)]}
        trimmed, shortfalls = allocate_channel_quota(groups, max_live_total=1100, max_per_ch=6)
        # 不足合格线仍保留其线路（不阻断发布），仅进入告警清单
        self.assertEqual(len(trimmed["地方卫视频道"]), 2)
        shortfall = dict(shortfalls)
        # 缺失的重点频道以 0 条计入告警清单，同样只告警、不阻断发布
        self.assertEqual(shortfall.get("西藏卫视"), 2)
        self.assertEqual(shortfall.get("江苏卫视"), 0)

    def test_qualified_priority_channel_absent_from_shortfalls(self):
        groups = {
            "CCTV央视频道": [
                make_channel("CCTV1", i, score=100 + i)
                for i in range(PRIORITY_MIN_QUALIFIED_PER_CHANNEL)
            ]
        }
        _, shortfalls = allocate_channel_quota(groups, max_live_total=1100, max_per_ch=6)
        self.assertNotIn("CCTV1", dict(shortfalls))

    def test_duplicate_name_url_pairs_counted_once(self):
        dup = make_channel("CCTV1", 0)
        groups = {"CCTV央视频道": [dup, dict(dup), make_channel("CCTV1", 1)]}
        trimmed, _ = allocate_channel_quota(groups, max_live_total=1100, max_per_ch=6)
        self.assertEqual(len(trimmed["CCTV央视频道"]), 2)


if __name__ == "__main__":
    unittest.main()
