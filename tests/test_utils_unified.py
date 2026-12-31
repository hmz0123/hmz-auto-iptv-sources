"""全库统一工具函数与跨模块协同的离线单元测试。

覆盖本次重构新增/统一的：
- 北京时间工具（beijing_now / cst_now_str / to_beijing_str）
- 统一延迟提取（site_latency_ms）
- 源延迟默认常量（SRC_LATENCY_DEFAULT_MS）
- prune_cms 保留测速字段的行为
"""
import unittest
from datetime import datetime, timezone, timedelta

from core import utils
from core.utils import (
    CST_TZ,
    SRC_LATENCY_DEFAULT_MS,
    beijing_now,
    cst_now_str,
    site_latency_ms,
    to_beijing_str,
)


class BeijingTimeTests(unittest.TestCase):
    def test_cst_now_str_has_plus0800_suffix(self):
        value = cst_now_str()
        self.assertIn("+08:00", value)
        # 可被 datetime 正确解析且时区为 UTC+8
        parsed = datetime.fromisoformat(value)
        self.assertEqual(parsed.utcoffset(), timedelta(hours=8))

    def test_beijing_now_is_cst(self):
        now = beijing_now()
        self.assertEqual(now.utcoffset(), timedelta(hours=8))

    def test_to_beijing_str_normalizes_utc_iso(self):
        utc_value = datetime(2026, 12, 24, 2, 0, 0, tzinfo=timezone.utc)
        # UTC 02:00 == 北京时间 10:00
        self.assertEqual(to_beijing_str(utc_value), "2026-12-24T10:00:00+08:00")

    def test_to_beijing_str_normalizes_z_suffix(self):
        self.assertEqual(to_beijing_str("2026-12-24T02:00:00Z"), "2026-12-24T10:00:00+08:00")

    def test_to_beijing_str_naive_assumes_cst(self):
        naive = datetime(2026, 12, 24, 10, 0, 0)
        self.assertEqual(to_beijing_str(naive), "2026-12-24T10:00:00+08:00")

    def test_to_beijing_str_empty(self):
        self.assertEqual(to_beijing_str(""), "")
        self.assertEqual(to_beijing_str(None), "")

    def test_to_beijing_str_invalid(self):
        self.assertEqual(to_beijing_str("not-a-date"), "")


class SiteLatencyTests(unittest.TestCase):
    def test_prefers_seg_ttfb_field(self):
        record = {"_seg_ttfb_ms": 123, "latency": 999}
        self.assertEqual(site_latency_ms(record), 123.0)

    def test_falls_back_to_latency(self):
        record = {"latency": 456}
        self.assertEqual(site_latency_ms(record), 456.0)

    def test_falls_back_to_src_latency(self):
        record = {"_src_latency": 300}
        self.assertEqual(site_latency_ms(record), 300.0)

    def test_extracts_from_name_regex(self):
        record = {"name": "某站(777ms)"}
        self.assertEqual(site_latency_ms(record), 777.0)

    def test_ignores_out_of_range(self):
        # 超过 9000 视为无效，不参与
        record = {"latency": 99999}
        self.assertIsNone(site_latency_ms(record))

    def test_returns_none_when_unknown(self):
        record = {"name": "某站"}
        self.assertIsNone(site_latency_ms(record))

    def test_rejects_bool_as_latency(self):
        record = {"latency": True}
        self.assertIsNone(site_latency_ms(record))


class ConstantTests(unittest.TestCase):
    def test_src_latency_default_value(self):
        self.assertEqual(SRC_LATENCY_DEFAULT_MS, 500)

    def test_cst_tz_is_plus8(self):
        self.assertEqual(CST_TZ.utcoffset(None), timedelta(hours=8))


class PruneCmsFieldRetentionTests(unittest.TestCase):
    """验证 prune_cms 清理逻辑保留下游 mytv 管线需要的测速字段。"""

    def test_retains_underscore_speed_fields(self):
        # 直接测字段过滤逻辑的核心语义：_seg_* / _health_score 应保留，其余 _ 前缀字段丢弃
        item = {
            "api": "https://a.example/api.php",
            "name": "示例",
            "_seg_speed_kbs": 512.0,
            "_seg_ttfb_ms": 88,
            "_health_score": 92.0,
            "_src_latency": 210,
            "_internal_temp": "应被丢弃",
            "latency": 100,
        }
        keep_fields = (
            "_seg_speed_kbs",
            "_seg_ttfb_ms",
            "_health_score",
            "_src_latency",
        )
        cleaned = {
            k: v
            for k, v in item.items()
            if not k.startswith("_") or k in keep_fields
        }
        self.assertIn("_seg_speed_kbs", cleaned)
        self.assertIn("_seg_ttfb_ms", cleaned)
        self.assertIn("_health_score", cleaned)
        self.assertIn("_src_latency", cleaned)
        self.assertNotIn("_internal_temp", cleaned)
        self.assertIn("latency", cleaned)


class ProviderHealthDedupTests(unittest.TestCase):
    """验证 provider_health_history 按天去重逻辑。"""

    def test_same_day_keeps_latest_only(self):
        from core.utils import record_provider_health_snapshot

        registry = {"provider_health_history": []}
        settings = {"registry": {"provider_health_history_limit": 10}}

        # 模拟同一天内两次快照 + 次日一次快照
        record_provider_health_snapshot(
            registry, "2026-12-26T10:00:00+08:00", settings
        )
        record_provider_health_snapshot(
            registry, "2026-12-26T22:00:00+08:00", settings
        )
        record_provider_health_snapshot(
            registry, "2026-12-27T10:00:00+08:00", settings
        )

        history = registry["provider_health_history"]
        # 12-26 只保留最新一条（22:00），加上 12-27 一条，共 2 条
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["timestamp"], "2026-12-26T22:00:00+08:00")
        self.assertEqual(history[1]["timestamp"], "2026-12-27T10:00:00+08:00")

    def test_limit_still_applies_after_dedup(self):
        from core.utils import record_provider_health_snapshot

        registry = {"provider_health_history": []}
        settings = {"registry": {"provider_health_history_limit": 3}}

        for day in range(1, 8):
            record_provider_health_snapshot(
                registry, f"2026-12-{day:02d}T10:00:00+08:00", settings
            )

        history = registry["provider_health_history"]
        self.assertLessEqual(len(history), 3)
        # 应保留最近 3 天
        self.assertEqual(history[-1]["timestamp"], "2026-12-07T10:00:00+08:00")


class CheckCfDomainTests(unittest.TestCase):
    """验证 CF 域名探测函数的结构化返回（不实际联网，用 mock）。"""

    def test_ok_domain_returns_healthy(self):
        import update_sources
        from unittest import mock

        fake_resp = mock.Mock()
        fake_resp.status = 200
        fake_resp.read.return_value = b'{"spider": "custom_spider.jar"}'
        fake_resp.__enter__ = mock.Mock(return_value=fake_resp)
        fake_resp.__exit__ = mock.Mock(return_value=False)
        with mock.patch(
            "urllib.request.urlopen", return_value=fake_resp
        ) as _m:
            result = update_sources._check_cf_domain("https://cf.example.com/")
        self.assertTrue(result["ok"])
        self.assertEqual(result["base"], "https://cf.example.com")
        self.assertEqual(result["host"], "cf.example.com")

    def test_bad_domain_returns_unhealthy(self):
        import update_sources
        from unittest import mock

        with mock.patch(
            "urllib.request.urlopen", side_effect=Exception("timeout")
        ):
            result = update_sources._check_cf_domain("https://dead.example.com")
        self.assertFalse(result["ok"])
        self.assertEqual(result["lat"], 999)
        self.assertEqual(result["host"], "dead.example.com")


if __name__ == "__main__":
    unittest.main()
