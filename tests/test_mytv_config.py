import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from core import gen_mytv_config as mytv


class MyTvConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(dir=".")
        self.old_cwd = os.getcwd()
        os.chdir(self.temp_dir.name)
        self.now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
        # 隔离 Actions 的 GITHUB_STEP_SUMMARY：单测调用生成流程时不得污染真实简报
        self._summary_env = mock.patch.dict(os.environ)
        self._summary_env.start()
        os.environ.pop("GITHUB_STEP_SUMMARY", None)

    def tearDown(self):
        self._summary_env.stop()
        os.chdir(self.old_cwd)
        self.temp_dir.cleanup()

    @staticmethod
    def _read_bytes(path):
        with open(path, "rb") as stream:
            return stream.read()

    def _write_inputs(self, count=12):
        records = []
        for index in range(count):
            records.append(
                {
                    "key": f"cms{index}",
                    "name": f"[{200 + index}ms|稳] [高清] CMS {index} [极速]",
                    "api": f"https://cms{index}.example/api.php/provide/vod/?token=do-not-copy#fragment",
                    "fingerprint": f"library-{index}",
                    "latency": 200 + index,
                    "last_checked_at": (self.now - timedelta(days=1)).isoformat(),
                    "last_result": "valid",
                }
            )
        with open("source_registry.json", "w", encoding="utf-8") as stream:
            json.dump({"updated_at": self.now.isoformat(), "cms_apis": records}, stream)
        with open("tvbox.json", "w", encoding="utf-8") as stream:
            json.dump({"sites": []}, stream)

    @staticmethod
    def _successful_probe(candidate):
        return {
            "reason": "",
            "search_success_rate": 1.0,
            "keyword_hit_rate": 1.0,
            "matched_keywords": [keyword for keyword, _ in mytv.POSITIVE_KEYWORDS],
            "positive_nonempty": len(mytv.POSITIVE_KEYWORDS),
            "positive_total": len(mytv.POSITIVE_KEYWORDS),
            "negative_result_count": 0,
            "unsupported_message": False,
            "adult_evidence": {"dual_evidence": False},
            "latency_ms": 100 + candidate["source_index"],
            "request_latency_ms": [50] * 6,
            "error_count": 0,
            "hit_count": 5,
        }

    def test_builds_keyword_verified_config_and_report_without_client_hints(self):
        self._write_inputs()
        with mock.patch.object(mytv, "_probe_candidate", side_effect=self._successful_probe):
            payload, report = mytv.generate_mytv_config(
                registry_path="source_registry.json",
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                report_path="mytv_report.json",
                health_path="mytv_health.json",
                now=self.now,
            )

        self.assertEqual(set(payload), {"lives", "sites"})
        self.assertEqual(payload["lives"], [mytv.LIVE_URL])
        self.assertEqual(len(payload["sites"]), 12)
        self.assertTrue(all("[高清]" not in site["name"] and "极速" not in site["name"] for site in payload["sites"]))
        # 富数据下发：site 携带实测延迟与健康分（消费端据此做初始排序，避免从零测速）
        self.assertTrue(all(isinstance(site.get("latency"), int) and site["latency"] >= 0 for site in payload["sites"]))
        self.assertTrue(all(isinstance(site.get("health_score"), (int, float)) for site in payload["sites"]))
        self.assertEqual(report["summary"]["client_schedule"]["total"], 12)
        self.assertEqual(report["summary"]["client_schedule"]["started"], 12)
        self.assertIn("duplicate_library", report["exclusion_counts"])
        for path in ("mytv.json", "mytv_report.json"):
            raw = self._read_bytes(path)
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(raw.lstrip().startswith(b"{"))
            self.assertLessEqual(len(raw), mytv.MAX_OUTPUT_BYTES if path == "mytv.json" else 200_000)
        with open("mytv.json", encoding="utf-8") as stream:
            saved = json.load(stream)
        self.assertNotIn("mytv_order", saved)
        self.assertNotIn("do-not-copy", json.dumps(saved))

    def test_probe_uses_client_search_shape_and_real_keyword_match(self):
        candidate = {
            "api": "https://cms.example/api.php/provide/vod",
            "source_index": 0,
        }
        requested = []

        def fake_request(api, keyword, action="videolist"):
            requested.append((api, keyword, action))
            if keyword == mytv.NEGATIVE_KEYWORD:
                return {"ok": True, "items": [], "latency_ms": 20}
            match = keyword in ("庆余年", "流浪地球", "matrix")
            return {
                "ok": True,
                "items": [{"vod_id": "1", "vod_name": keyword if match else "其他内容"}],
                "latency_ms": 30,
            }

        with mock.patch.object(mytv, "_request_search", side_effect=fake_request):
            result = mytv._probe_candidate(candidate)

        self.assertEqual([item[1] for item in requested], [term for term, _ in mytv.POSITIVE_KEYWORDS] + [mytv.NEGATIVE_KEYWORD])
        self.assertTrue(all(item[2] == "videolist" for item in requested))
        self.assertEqual(result["matched_keywords"], ["庆余年", "流浪地球", "matrix"])
        self.assertEqual(result["keyword_hit_rate"], 0.5)
        self.assertIn("狂飙", [term for term, _ in mytv.POSITIVE_KEYWORDS])
        self.assertEqual(mytv._build_search_url(candidate["api"], "流浪地球"), candidate["api"] + "?ac=videolist&wd=%E6%B5%81%E6%B5%AA%E5%9C%B0%E7%90%83&pg=1")

    def test_unsupported_search_message_is_detected_even_on_error_status(self):
        with mock.patch.object(
            mytv, "_fetch_json", return_value=(404, b"not support search")
        ):
            result = mytv._request_search("https://cms.example/api", "matrix")
        self.assertTrue(result["unsupported"])

    def test_deduplicates_by_fingerprint_host_and_scheme_preference(self):
        records = [
            {"type": 1, "key": "old", "name": "Old", "api": "http://one.example/api", "fingerprint": "same", "latency": 50},
            {"type": 1, "key": "secure", "name": "Secure", "api": "https://mirror.invalid/provide", "fingerprint": "same", "latency": 900},
            {"type": 1, "key": "path", "name": "Path duplicate", "api": "https://one.example/other", "latency": 10},
            {"type": 1, "key": "spider", "name": "Spider", "api": "https://spider.example/api", "spider": "x"},
            {"type": 1, "key": "jar", "name": "Jar", "api": "https://jar.example/api", "jar": ""},
        ]
        candidates, excluded = mytv.collect_candidates(
            {"cms_apis": records}, {}, self.now
        )
        self.assertEqual({candidate["api"] for candidate in candidates}, {"https://one.example/other"})
        self.assertEqual(sum(item["reason"] == "duplicate_library" for item in excluded), 2)
        self.assertEqual(sum(item["reason"] == "hard_failure" for item in excluded), 2)

    def test_filters_hidden_invalid_and_script_candidates(self):
        records = [
            {"type": 0, "api": "https://xml.example/api"},
            {"type": 3, "api": "https://spider.example/api"},
            {"type": 4, "api": "https://custom.example/api"},
            {"type": 1, "api": "https://hidden.example/api", "searchable": 0},
            {"type": 1, "api": "https://hide.example/api", "hide": "1"},
            {"type": 1, "api": "https://script.example/rule.js"},
            {"type": 1, "api": "/relative/api"},
        ]
        candidates, excluded = mytv.collect_candidates({"cms_apis": records}, {}, self.now)
        self.assertEqual(candidates, [])
        self.assertEqual(len(excluded), len(records))

    def test_search_disabled_ignore_keyword_and_adult_need_their_required_evidence(self):
        candidate = {"api": "https://cms.example/api"}

        def empty(_api, keyword, action="videolist"):
            if keyword == mytv.NEGATIVE_KEYWORD:
                return {"ok": True, "items": [], "latency_ms": 10}
            return {"ok": True, "items": [], "latency_ms": 10}

        with mock.patch.object(mytv, "_request_search", side_effect=empty):
            self.assertEqual(mytv._probe_candidate(candidate)["reason"], "search_disabled")

        def ignores(_api, keyword, action="videolist"):
            return {"ok": True, "items": [{"vod_name": "unrelated"}] * 5, "latency_ms": 10}

        with mock.patch.object(mytv, "_request_search", side_effect=ignores):
            self.assertEqual(mytv._probe_candidate(candidate)["reason"], "ignores_keyword")

        def adult(_api, keyword, action="videolist"):
            if keyword in ("庆余年", "流浪地球"):
                return {
                    "ok": True,
                    "items": [{"vod_name": "成人无码影片", "vod_remarks": "成人内容"}] * 5,
                    "latency_ms": 10,
                }
            return {"ok": True, "items": [], "latency_ms": 10}

        with mock.patch.object(mytv, "_request_search", side_effect=adult):
            result = mytv._probe_candidate(candidate)
        self.assertEqual(result["reason"], "adult_content")
        self.assertTrue(result["adult_evidence"]["dual_evidence"])

    def test_adult_category_alone_does_not_exclude_a_real_title_match(self):
        candidate = {"api": "https://cms.example/api"}

        def real_match(_api, keyword, action="videolist"):
            if keyword == mytv.NEGATIVE_KEYWORD:
                return {"ok": True, "items": [], "latency_ms": 10}
            return {
                "ok": True,
                "items": [{"vod_name": keyword, "vod_remarks": "剧情"}],
                "latency_ms": 10,
            }

        with mock.patch.object(mytv, "_request_search", side_effect=real_match):
            result = mytv._probe_candidate(candidate)
        self.assertEqual(result["reason"], "")

    def test_dispatch_simulation_matches_two_phase_client_budgets(self):
        # 消费端：首轮最多 40 站 / 15s、尾部最多 25 站 / 8s；6 并发、单接口 3s 最坏模型
        self.assertEqual(mytv.simulate_client_dispatch(30)["started"], 30)
        schedule40 = mytv.simulate_client_dispatch(40)
        self.assertEqual(schedule40["total"], 40)
        self.assertEqual(schedule40["first_round"], {"total": 40, "started": 30, "budget": 15})
        self.assertEqual(schedule40["tail"], {"total": 0, "started": 0, "budget": 8})
        self.assertEqual(schedule40["started"], 30)
        schedule60 = mytv.simulate_client_dispatch(60)
        self.assertEqual(schedule60["total"], 60)
        self.assertEqual(schedule60["first_round"], {"total": 40, "started": 30, "budget": 15})
        self.assertEqual(schedule60["tail"], {"total": 20, "started": 18, "budget": 8})
        self.assertEqual(schedule60["started"], 48)
        schedule90 = mytv.simulate_client_dispatch(90)
        self.assertEqual(schedule90["tail"]["total"], 25)
        self.assertEqual(schedule90["started"], 48)

    def test_estimate_dispatchable_covers_first_round_and_tail_wave(self):
        fast = [{"latency_ms": 500} for _ in range(60)]
        self.assertEqual(mytv.estimate_dispatchable(fast), 60)
        slow = [{"latency_ms": 3000} for _ in range(60)]
        # 首轮 30 个 + 尾部 8s 内最多跑完 12 个（3000ms × 2 轮 × 6 并发）
        self.assertEqual(mytv.estimate_dispatchable(slow), 42)
        # 只比 40 多 10 个时，尾部只覆盖超出的 10 个
        self.assertEqual(mytv.estimate_dispatchable([{"latency_ms": 3000}] * 50), 40)

    def test_duplicate_record_is_split_from_duplicate_library(self):
        records = [
            {"type": 1, "key": "a", "name": "A", "api": "https://a.example/api"},
            {"type": 1, "key": "mirror1", "name": "M1", "api": "https://m1.example/api", "fingerprint": "same"},
        ]
        tvbox_sites = [
            {"type": 1, "key": "a2", "name": "A2", "api": "https://a.example/api"},
            {"type": 1, "key": "mirror2", "name": "M2", "api": "https://m2.example/api", "fingerprint": "same"},
        ]
        candidates, excluded = mytv.collect_candidates(
            {"cms_apis": records}, {"sites": tvbox_sites}, self.now
        )
        self.assertEqual(len(candidates), 2)
        reasons = [item["reason"] for item in excluded]
        self.assertEqual(reasons.count("duplicate_record"), 1)
        self.assertEqual(reasons.count("duplicate_library"), 1)
        library_dup = next(item for item in excluded if item["reason"] == "duplicate_library")
        self.assertTrue(library_dup["duplicate_of"])

    def test_candidate_pool_keeps_up_to_ninety_libraries(self):
        records = [
            {
                "type": 1,
                "key": f"cms{index}",
                "name": f"S{index}",
                "api": f"https://site{index}.example{index}.com/api.php/provide/vod",
                "fingerprint": f"fp-{index}",
                "latency": index,
            }
            for index in range(95)
        ]
        candidates, excluded = mytv.collect_candidates({"cms_apis": records}, {}, self.now)
        self.assertEqual(len(candidates), 90)
        self.assertEqual(sum(item["reason"] == "candidate_limit" for item in excluded), 5)

    def test_validate_mytv_config_allows_up_to_sixty_sites(self):
        def build(count):
            return {
                "lives": [mytv.LIVE_URL],
                "sites": [
                    {
                        "key": f"k{index}",
                        "name": f"S{index}",
                        "type": 1,
                        "api": f"https://cms{index}.example/api",
                        "searchable": 1,
                    }
                    for index in range(count)
                ],
            }

        mytv.validate_mytv_config(build(60))
        with self.assertRaisesRegex(ValueError, "8-60"):
            mytv.validate_mytv_config(build(61))

    def test_generation_retains_all_sixty_qualified_sites(self):
        self._write_inputs(count=60)
        with mock.patch.object(mytv, "_probe_candidate", side_effect=self._successful_probe):
            payload, report = mytv.generate_mytv_config(
                registry_path="source_registry.json",
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                report_path="mytv_report.json",
                health_path="mytv_health.json",
                now=self.now,
            )
        self.assertEqual(len(payload["sites"]), 60)
        schedule = report["summary"]["client_schedule"]
        self.assertEqual(schedule["total"], 60)
        self.assertEqual(schedule["first_round"]["total"], 40)
        self.assertEqual(schedule["tail"]["total"], 20)
        self.assertEqual(report["exclusion_counts"]["client_budget"], 0)

    def test_probe_worker_count_is_capped_at_six(self):
        self._write_inputs()
        active = 0
        maximum_active = 0
        lock = threading.Lock()

        def tracked_probe(candidate):
            nonlocal active, maximum_active
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
            time.sleep(0.005)
            result = self._successful_probe(candidate)
            with lock:
                active -= 1
            return result

        with mock.patch.object(mytv, "_probe_candidate", side_effect=tracked_probe):
            mytv.generate_mytv_config(
                registry_path="source_registry.json",
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                report_path="mytv_report.json",
                health_path="mytv_health.json",
                now=self.now,
                workers=99,
            )
        self.assertLessEqual(maximum_active, 6)

    def test_health_keeps_fourteen_days_and_materializes_daily_unavailable_streak(self):
        history = {"observations": {"https://cms.example/api": []}}
        api_entries = history["observations"]["https://cms.example/api"]
        for days_ago in (0, 1, 2):
            api_entries.append(
                {
                    "checked_at": (self.now - timedelta(days=days_ago)).isoformat(),
                    "success": False,
                    "latency_ms": 0,
                }
            )
        api_entries.append(
            {
                "checked_at": (self.now - timedelta(days=16)).isoformat(),
                "success": True,
                "latency_ms": 100,
            }
        )
        saved = mytv._prune_and_materialize_health(history, self.now)
        self.assertEqual(saved["streak_days"]["https://cms.example/api"], 3)
        self.assertEqual(len(saved["observations"]["https://cms.example/api"]), 3)
        api_entries.append(
            {
                "checked_at": (self.now - timedelta(days=1)).isoformat(),
                "success": True,
                "latency_ms": 90,
            }
        )
        recovered = mytv._prune_and_materialize_health(history, self.now)
        self.assertEqual(recovered["streak_days"]["https://cms.example/api"], 1)

    def test_rank_validator_rejects_unsorted_and_missing_measurements(self):
        with self.assertRaisesRegex(ValueError, "ordered"):
            mytv.validate_ranked_order(
                [
                    {"score": 0.5, "latency_ms": 100, "source_index": 0},
                    {"score": 0.9, "latency_ms": 100, "source_index": 1},
                ]
            )
        with self.assertRaisesRegex(ValueError, "missing measured"):
            mytv.validate_ranked_order([{"score": 0.5}])

    def test_generation_failure_preserves_config_and_report(self):
        self._write_inputs(count=7)
        old_config = b'{"previous":"config"}\n'
        old_report = b'{"previous":"report"}\n'
        with open("mytv.json", "wb") as stream:
            stream.write(old_config)
        with open("mytv_report.json", "wb") as stream:
            stream.write(old_report)
        with mock.patch.object(mytv, "_probe_candidate", side_effect=self._successful_probe):
            with self.assertRaisesRegex(ValueError, "at least 8"):
                mytv.generate_mytv_config(
                    registry_path="source_registry.json",
                    tvbox_path="tvbox.json",
                    output_path="mytv.json",
                    report_path="mytv_report.json",
                    health_path="mytv_health.json",
                    now=self.now,
                )
        self.assertEqual(self._read_bytes("mytv.json"), old_config)
        self.assertEqual(self._read_bytes("mytv_report.json"), old_report)

    def test_output_pair_rolls_back_if_report_replace_fails(self):
        original_config = b'{"old":"config"}\n'
        original_report = b'{"old":"report"}\n'
        with open("mytv.json", "wb") as stream:
            stream.write(original_config)
        with open("mytv_report.json", "wb") as stream:
            stream.write(original_report)
        real_replace = os.replace

        def replace(source, destination):
            if os.path.abspath(destination) == os.path.abspath("mytv_report.json"):
                raise OSError("report replace failed")
            return real_replace(source, destination)

        config = {"lives": [mytv.LIVE_URL], "sites": [
            {"key": str(index), "name": "same", "type": 1, "api": f"https://cms{index}.example/api", "searchable": 1}
            for index in range(mytv.MIN_SITES)
        ]}
        report = {"summary": {}, "exclusion_counts": {}, "sites": []}
        with mock.patch.object(mytv.os, "replace", side_effect=replace):
            with self.assertRaisesRegex(OSError, "report replace failed"):
                mytv._atomic_write_outputs(
                    [
                        ("mytv.json", mytv._render_json(config, mytv.validate_mytv_config), mytv.validate_mytv_config),
                        ("mytv_report.json", mytv._render_json(report, mytv.validate_report), mytv.validate_report),
                    ]
                )
        with open("mytv.json", "rb") as stream:
            self.assertEqual(stream.read(), original_config)
        with open("mytv_report.json", "rb") as stream:
            self.assertEqual(stream.read(), original_report)


    def test_write_actions_summary_includes_mytv_metrics(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_file = os.path.join(temp_dir, "summary.md")
            with open(summary_file, "w", encoding="utf-8") as stream:
                stream.write("### 📺 TVBox 自动更新健康简报\n")
            payload = {
                "lives": [mytv.LIVE_URL],
                "sites": [
                    {"name": "测试资源", "api": "https://cms.example/api", "type": 1}
                ],
            }
            report = {
                "summary": {
                    "eligible_after_dedup": 20,
                    "probed": 20,
                    "retained": 1,
                    "client_schedule": {"total": 1, "started": 1},
                    "keyword_hit_rate": 0.8,
                },
                "exclusion_counts": {"duplicate_library": 5, "hard_failure": 3},
                "sites": [
                    {
                        "name": "测试资源",
                        "api": "https://cms.example/api",
                        "decision": "retained",
                        "score": 0.75,
                        "unavailable_streak_days": 0,
                        "search": {"latency_ms": 320, "keyword_hit_rate": 0.8},
                    }
                ],
            }
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary_file}):
                mytv.write_mytv_actions_summary(payload, report, "nonexistent-mytv.json")
                # 同一 job 内重复调用时幂等替换，避免 Summary 出现两份相同段落
                mytv.write_mytv_actions_summary(payload, report, "nonexistent-mytv.json")
            with open(summary_file, "r", encoding="utf-8") as stream:
                content = stream.read()
            self.assertIn("TVBox 自动更新健康简报", content)
            self.assertIn("mytv.json", content)
            self.assertIn("保留站点 | **1**", content)
            self.assertIn("直播镜像 | **1**", content)
            self.assertIn("80.00%", content)
            self.assertIn("测试资源", content)
            self.assertIn("重复片库 5", content)
            self.assertEqual(content.count("#### 📱 mytv-android 配置 (`mytv.json`)"), 1)

    def test_generate_config_does_not_leak_into_actions_summary(self):
        """单测生成假数据时不得暴露真实 GITHUB_STEP_SUMMARY（否则 Summary 混入 12 个 CMS 测试站）。"""
        self.assertNotIn("GITHUB_STEP_SUMMARY", os.environ)
        self._write_inputs()
        with mock.patch.object(mytv, "_probe_candidate", side_effect=self._successful_probe):
            mytv.generate_mytv_config(
                registry_path="source_registry.json",
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                report_path="mytv_report.json",
                health_path="mytv_health.json",
                now=self.now,
            )
        self.assertNotIn("GITHUB_STEP_SUMMARY", os.environ)

    def test_write_actions_summary_replaces_stale_section(self):
        """旧的/残留的 mytv 段落应被本轮实时数据替换，而非让假数据占先。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            summary_file = os.path.join(temp_dir, "summary.md")
            with open(summary_file, "w", encoding="utf-8") as stream:
                stream.write(
                    "### 📺 TVBox 自动更新健康简报\n\n"
                    "#### 📱 mytv-android 配置 (`mytv.json`)\n\n"
                    "| 保留站点 | **12** 个 |\n\n"
                    "#### 🚫 mytv 排除统计\n无\n"
                )
            payload = {
                "lives": [mytv.LIVE_URL],
                "sites": [{"name": "真实资源", "api": "https://real.example/api", "type": 1}],
            }
            report = {
                "summary": {"keyword_hit_rate": 0.9, "client_schedule": {"total": 1, "started": 1}},
                "exclusion_counts": {},
                "sites": [],
            }
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary_file}):
                mytv.write_mytv_actions_summary(payload, report, "nonexistent-mytv.json")
            with open(summary_file, "r", encoding="utf-8") as stream:
                content = stream.read()
            self.assertEqual(content.count("#### 📱 mytv-android 配置 (`mytv.json`)"), 1)
            self.assertIn("保留站点 | **1**", content)
            self.assertIn("真实资源", content)
            self.assertNotIn("**12** 个", content)
            self.assertIn("### 📺 TVBox 自动更新健康简报", content)


if __name__ == "__main__":
    unittest.main()
