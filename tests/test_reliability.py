from datetime import datetime, timedelta, timezone
import json
import os
import ssl
import tempfile
import unittest
import urllib.parse
from unittest import mock

from core import artifacts, builder, live, utils, vod
import update_sources


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(dir=".")
        self.original_cwd = os.getcwd()
        os.chdir(self.temp_dir.name)

    def tearDown(self):
        os.chdir(self.original_cwd)
        self.temp_dir.cleanup()

    def test_artifact_validation_preserves_existing_file(self):
        with open("tvbox.json", "w", encoding="utf-8") as stream:
            stream.write('{"previous": true}')

        with self.assertRaises(ValueError):
            artifacts.atomic_write_json("tvbox.json", {"sites": []}, "tvbox")

        with open("tvbox.json", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), '{"previous": true}')

    def test_token_template_is_validated_and_written_as_a_batch_artifact(self):
        template = builder.write_pan_token_template(defer_write=True)
        self.assertFalse(os.path.exists("token_template.json"))
        for client in ("OK影视", "NEWBOX", "TVBox", "影视仓"):
            self.assertIn(client, template["_说明"][0])

        with self.assertRaises(ValueError):
            artifacts.atomic_write_batch([("token_template.json", {"ali_token": "x"}, "token_template")])
        self.assertFalse(os.path.exists("token_template.json"))

        artifacts.atomic_write_batch([("token_template.json", template, "token_template")])
        with open("token_template.json", encoding="utf-8") as stream:
            written = json.load(stream)
        self.assertEqual(written["ali_token"], template["ali_token"])
        self.assertIn("_说明", written)

    def test_importing_utils_does_not_disable_default_tls_verification(self):
        self.assertIs(ssl._create_default_https_context, ssl.create_default_context)

    def test_live_fetch_and_stream_timeouts_keep_configured_float(self):
        response = mock.MagicMock()
        response.status = 200
        response.headers = {"Content-Type": "video/mp2t"}
        response.read.return_value = b"\x47" + b"x" * 16383
        response.__enter__.return_value = response
        channel = {"name": "CCTV1", "group": "CCTV央视频道", "url": "https://stream.test/live"}
        channels = [
            {**channel, "url": "https://stream.test/live{}".format(index)}
            for index in range(5)
        ]
        settings = {
            "thresholds": {
                "live_timeout": 2.5,
                "stream_timeout": 2.75,
                "min_valid_live_channels": 1,
                "drop_slow_live_streams": False,
            },
            "registry": {},
            "pinned_live_channels": [],
        }
        registry = {"live_sources": []}

        with mock.patch.object(live, "fetch_url_text", return_value="playlist") as fetch, \
                mock.patch.object(live, "parse_live_content", return_value=channels), \
                mock.patch.object(live, "run_parallel", side_effect=lambda fn, items, workers=20: [fn(item) for item in items]), \
                mock.patch.object(live.urllib.request, "urlopen", return_value=response) as urlopen:
            total = live.process_live_sources_and_build(
                registry, ["https://source.test/list.m3u"], "tag", settings
            )

        self.assertEqual(fetch.call_args.kwargs["timeout"], 2.5)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 2.75)
        self.assertEqual(total, 5)
        self.assertEqual(registry["live_sources"][0]["valid_items"], 5)
        self.assertEqual(registry["live_sources"][0]["fail_streak"], 0)
        self.assertEqual(registry["live_sources"][0]["lifecycle_state"], "active")
        self.assertEqual(registry["live_sources"][0]["check_count"], 1)
        self.assertTrue(os.path.exists("tvbox_live.txt"))

    def test_source_lifecycle_transitions_and_error_categories(self):
        source = {
            "url": "https://gitlab.com/group/list.m3u",
            "origin": "discovered",
            **utils.source_tracking_metadata(
                "https://gitlab.com/group/list.m3u", "2026-12-12T00:00:00Z"
            ),
        }

        utils.record_source_check(source, "2026-12-12T01:00:00Z", "valid", valid_items=12)
        self.assertEqual(source["lifecycle_state"], "active")
        self.assertEqual(source["success_streak"], 1)
        self.assertEqual(source["last_ok_at"], "2026-12-12T01:00:00Z")

        utils.record_source_check(
            source, "2026-12-12T02:00:00Z", "unavailable", "timeout", valid_items=0
        )
        self.assertEqual(source["lifecycle_state"], "degraded")
        self.assertEqual(source["last_error_category"], "timeout")
        self.assertEqual(source["last_ok_at"], "2026-12-12T01:00:00Z")
        self.assertEqual(utils.classify_source_error("CERTIFICATE_VERIFY_FAILED"), "tls_certificate")

    def test_provider_health_snapshots_alert_on_sustained_source_drop(self):
        sources = [
            {
                "url": "https://gitlab.com/group/{}.m3u".format(index),
                "origin": "discovered",
                "discovery_provider": "gitlab.com",
                "lifecycle_state": "active",
                "last_ok_at": "2026-12-12T00:00:00Z",
                "fail_streak": 0,
            }
            for index in range(5)
        ]
        registry = {
            "live_sources": sources,
            "vod_sources": [],
            "cms_apis": [],
            "retired_sources": [],
        }
        settings = {"registry": {"provider_health_history_limit": 2}}

        self.assertEqual(
            utils.record_provider_health_snapshot(registry, "first", settings), []
        )
        for source in sources[1:]:
            source.update({"lifecycle_state": "degraded", "fail_streak": 1})
        alerts = utils.record_provider_health_snapshot(registry, "second", settings)

        self.assertEqual(len(registry["provider_health_history"]), 2)
        self.assertEqual(
            alerts,
            [
                "GitLab 有效来源从 5 个降至 1 个。",
                "GitLab 有效率仅 20%（1/5）。",
            ],
        )
        stats = utils.summarize_provider_health(registry)["GitLab"]
        self.assertEqual(stats["registered"], 5)
        self.assertEqual(stats["active"], 1)
        self.assertEqual(stats["degraded"], 4)
        utils.record_provider_health_snapshot(registry, "third", settings)
        self.assertEqual(len(registry["provider_health_history"]), 2)

    def test_actions_summary_shows_provider_health_and_chinese_failure_reason(self):
        registry = {
            "live_sources": [
                {
                    "url": "https://gitlab.com/group/list.m3u",
                    "origin": "discovered",
                    "discovery_provider": "gitlab.com",
                    "lifecycle_state": "degraded",
                    "last_error_category": "timeout",
                    "last_ok_at": "2026-12-11T00:00:00Z",
                    "fail_streak": 1,
                }
            ],
            "vod_sources": [],
            "cms_apis": [],
            "retired_sources": [],
            "provider_health_history": [
                {"timestamp": "first", "providers": {"GitLab": {"active": 2}}},
                {"timestamp": "second", "providers": {"GitLab": {"active": 1}}},
            ],
        }

        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": "summary.md"}):
            builder.write_actions_summary(
                "tag", 0, 0, 0, 0, 0, 0, (0, 0, 0), [], [], [], registry, []
            )

        with open("summary.md", encoding="utf-8") as stream:
            summary = stream.read()
        self.assertIn("来源平台健康度", summary)
        self.assertIn("GitLab", summary)
        self.assertIn("请求超时", summary)

    def test_registry_prunes_failed_discovery_into_bounded_retirement_history(self):
        source = {
            "url": "https://gitlab.com/group/dead.json",
            "origin": "discovered",
            "discovery_provider": "gitlab.com",
            "fail_streak": 3,
            "last_ok_at": "",
            "last_error_category": "not_found",
            "lifecycle_state": "candidate",
        }
        registry = {
            "live_sources": [source],
            "vod_sources": [],
            "cms_apis": [],
            "purged_seeds": [],
            "retired_sources": [
                {"source_type": "live_sources", "url": "https://old.test/one"},
                {"source_type": "vod_sources", "url": "https://old.test/two"},
            ],
            "provider_health_history": [],
        }

        alerts = vod.save_source_registry(
            registry,
            "2026-12-12 20:00 北京时间",
            {
                "registry": {
                    "file": "source_registry.json",
                    "max_discovered_fail_streak": 3,
                    "max_retired_sources": 1,
                }
            },
        )

        self.assertEqual(alerts, [])
        self.assertEqual(registry["live_sources"], [])
        self.assertEqual(len(registry["retired_sources"]), 1)
        retired = registry["retired_sources"][0]
        self.assertEqual(retired["url"], "https://gitlab.com/group/dead.json")
        self.assertEqual(retired["lifecycle_state"], "retired")
        self.assertEqual(retired["retirement_reason"], "repeated_failures")
        self.assertEqual(retired["last_error_category"], "not_found")

    def test_registry_updated_at_uses_utc_snapshot_time(self):
        snapshot_at = "2026-12-24T11:00:00Z"
        registry = {"live_sources": [], "vod_sources": [], "cms_apis": []}
        vod.save_source_registry(
            registry,
            "20261224",
            {"registry": {"file": "source_registry.json"}},
            snapshot_at=snapshot_at,
        )
        self.assertEqual(registry["updated_at"], snapshot_at)

    def test_unknown_site_latency_sorts_after_measured_latency(self):
        # 未知延迟返回 None，不参与数值排序；已测量延迟返回具体毫秒值
        self.assertIsNone(
            update_sources._extract_site_latency_ms({"name": "Unmeasured"})
        )
        self.assertEqual(
            update_sources._extract_site_latency_ms({"name": "Measured (900ms)"}),
            900,
        )

    def test_gitlab_discovery_selects_recent_projects_and_manifest_files(self):
        now = datetime.now(timezone.utc)
        fresh_project = {
            "path_with_namespace": "group/open-tv",
            "default_branch": "main",
            "last_activity_at": now.isoformat(),
            "star_count": 8,
        }
        stale_project = {
            **fresh_project,
            "path_with_namespace": "group/old-tv",
            "last_activity_at": (now - timedelta(days=90)).isoformat(),
        }
        archived_project = {**fresh_project, "path_with_namespace": "group/archived", "archived": True}
        forked_project = {**fresh_project, "path_with_namespace": "group/fork", "forked_from_project": {"id": 1}}

        def fake_api(url, timeout=8):
            if "/repository/tree?" in url:
                return [
                    {"type": "blob", "path": "playlists/channels.m3u"},
                    {"type": "blob", "path": "config/tvbox.json"},
                    {"type": "blob", "path": "README.md"},
                    {"type": "blob", "path": "package/config.json"},
                ]
            return [fresh_project, stale_project, archived_project, forked_project]

        with mock.patch.object(vod, "_gitlab_api_get_json", side_effect=fake_api):
            pages, live_urls, vod_urls, cursor = vod._discover_gitlab_active_repos(
                set(), set(), set(), set()
            )

        self.assertEqual(cursor, 0)
        self.assertEqual(pages, ["https://gitlab.com/group/open-tv"])
        self.assertEqual(
            live_urls,
            ["https://gitlab.com/group/open-tv/-/raw/main/playlists/channels.m3u"],
        )
        self.assertEqual(
            vod_urls,
            ["https://gitlab.com/group/open-tv/-/raw/main/config/tvbox.json"],
        )

    def test_gitlab_tree_scans_rotate_across_active_projects(self):
        now = datetime.now(timezone.utc).isoformat()
        projects = [
            {
                "path_with_namespace": "group/project-{}".format(index),
                "default_branch": "main",
                "last_activity_at": now,
            }
            for index in range(4)
        ]

        def fake_api(url, timeout=8):
            if "/repository/tree?" in url:
                project_path = url.split("/projects/", 1)[1].split("/repository/tree", 1)[0]
                project_name = project_path.replace("%2F", "/")
                return [{"type": "blob", "path": "live/{}.m3u".format(project_name.rsplit("/", 1)[-1])}]
            return projects

        with mock.patch.object(vod, "_gitlab_api_get_json", side_effect=fake_api):
            _, first_batch, _, cursor = vod._discover_gitlab_active_repos(
                set(), set(), set(), set(), project_cursor=0
            )
            _, second_batch, _, next_cursor = vod._discover_gitlab_active_repos(
                set(), set(), set(), set(first_batch), project_cursor=cursor
            )

        self.assertEqual(len(first_batch), 3)
        self.assertIn("project-3.m3u", second_batch[0])
        self.assertEqual(next_cursor, 2)

    def test_gitlab_api_does_not_receive_github_token(self):
        response = mock.MagicMock()
        response.read.return_value = b"[]"
        response.__enter__.return_value = response
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "test-token"}), \
                mock.patch.object(vod.urllib.request, "urlopen", return_value=response) as urlopen:
            self.assertEqual(vod._gitlab_api_get_json("https://gitlab.com/api/v4/projects"), [])
        self.assertIsNone(urlopen.call_args.args[0].get_header("Authorization"))

    def test_discovered_vod_config_requires_three_valid_unique_sites(self):
        good_url = "https://gitlab.com/group/project/-/raw/main/config/tvbox.json"
        bad_url = "https://gitlab.com/group/project/-/raw/main/config/bad.json"
        good_sites = [
            {"key": "site{}".format(index), "name": "Site {}".format(index), "type": 3, "api": "csp_{}".format(index)}
            for index in range(3)
        ]
        malformed = {
            "sites": good_sites[:2] + [
                {"key": "missing-api", "name": "Missing API", "type": 3}
            ]
        }
        responses = {
            good_url: json.dumps({"sites": good_sites, "parses": []}),
            bad_url: json.dumps(malformed),
        }
        registry = {"vod_sources": [], "cms_apis": [], "dynamic_vod_groups": {}}
        settings = {"cache_dir": "cache", "registry": {}, "pinned": {}}
        seeds = {"tvbox_vod_groups": [], "extra_vod_urls": []}
        rules = {"junk_keywords": [], "pan_keywords": []}

        with mock.patch.object(vod, "fetch_url_text", side_effect=lambda url, **kwargs: responses[url]):
            vod.collect_vod_and_update_registry(
                registry, [good_url, bad_url], [], settings, seeds, rules
            )

        sources = {source["url"]: source for source in registry["vod_sources"]}
        self.assertEqual(sources[good_url]["valid_items"], 3)
        self.assertEqual(sources[good_url]["fail_streak"], 0)
        self.assertEqual(sources[good_url]["discovery_provider"], "gitlab.com")
        self.assertEqual(sources[good_url]["lifecycle_state"], "active")
        self.assertEqual(sources[good_url]["check_count"], 1)
        self.assertEqual(sources[bad_url]["valid_items"], 0)
        self.assertEqual(sources[bad_url]["fail_streak"], 1)
        self.assertEqual(sources[bad_url]["last_error_category"], "invalid_config")

    def test_cms_probe_records_transient_timeout_without_marking_valid(self):
        cms_map = {
            "https://cms.test/api.php/provide/vod": {
                "api": "https://cms.test/api.php/provide/vod/",
                "origin": "discovered",
                "fail_streak": 0,
                "health_score": 60,
            }
        }
        with mock.patch.object(vod, "fetch_url_text", side_effect=TimeoutError("timed out")):
            results = vod.test_and_dedup_cms(
                cms_map, {"thresholds": {"timeout": 1, "cms_workers": 1}}
            )

        self.assertEqual(results, [])
        source = cms_map["https://cms.test/api.php/provide/vod"]
        self.assertEqual(source["lifecycle_state"], "candidate")
        self.assertEqual(source["last_error_category"], "timeout")
        self.assertEqual(source["check_count"], 1)

    def test_second_screen_cms_requires_nonempty_category_results(self):
        api = "https://cms.test/api.php?token=keep&ac=detail&pg=8&t=99"
        site = {"api": api, "type": 1}
        first_page = {
            "class": [
                {"type_id": "1", "type_name": "电影"},
                {"type_id": "2", "type_name": "电视剧"},
            ],
            "list": [
                {"vod_name": f"电影{i}", "vod_pic": f"https://img.test/{i}.jpg"}
                for i in range(6)
            ],
        }
        responses = {
            "https://cms.test/api.php?token=keep&ac=list&pg=1": json.dumps(first_page),
            "https://cms.test/api.php?token=keep&ac=list&pg=1&t=1": json.dumps({"list": []}),
            "https://cms.test/api.php?token=keep&ac=list&pg=1&t=2": json.dumps({"list": []}),
        }
        requested = []

        def fetch(url, **kwargs):
            requested.append(url)
            return responses[url]

        with mock.patch.object(builder, "fetch_url_text", side_effect=fetch):
            result = builder._probe_cms_first_screen_and_categories(site, timeout=3.0)

        self.assertEqual(result[:2], (False, 6))
        self.assertEqual(len(requested), 3)
        self.assertEqual(
            urllib.parse.parse_qs(urllib.parse.urlsplit(requested[1]).query),
            {"token": ["keep"], "ac": ["list"], "pg": ["1"], "t": ["1"]},
        )

    def test_second_screen_cms_rejects_sparse_category_items(self):
        api = "https://cms.test/api.php/provide/vod/"
        site = {
            "api": api,
            "type": 1,
            "_raw_classes": [
                {"type_id": "1", "type_name": "电影"},
                {"type_id": "2", "type_name": "电视剧"},
                {"type_id": "3", "type_name": "动漫"},
            ],
        }
        first_page = {
            "list": [
                {"vod_name": f"电影{i}", "vod_pic": f"https://img.test/{i}.jpg"}
                for i in range(6)
            ]
        }
        responses = {
            f"{api}?ac=list&pg=1": json.dumps(first_page),
            f"{api}?ac=list&pg=1&t=1": json.dumps(
                {"list": [{"vod_id": "41", "vod_name": "有效电影"}]}
            ),
            f"{api}?ac=list&pg=1&t=2": json.dumps(
                {
                    "list": [
                        {"vod_id": str(i), "vod_name": f"有效剧集{i}"}
                        for i in range(3)
                    ]
                }
            ),
            f"{api}?ac=list&pg=1&t=3": json.dumps(
                {"list": [{"vod_id": "43", "vod_name": "有效动漫"}]}
            ),
        }
        requested = []

        def fetch(url, **kwargs):
            requested.append(url)
            return responses[url]

        with mock.patch.object(builder, "fetch_url_text", side_effect=fetch):
            selected = builder._select_second_screen_cms([site], [], [])

        self.assertIsNone(selected)
        self.assertEqual(len(requested), 4)
        self.assertIn("各有至少 3 部有效影片", site["_second_screen_probe"]["reason"])

    def test_second_screen_cms_requires_three_valid_items_in_two_categories(self):
        api = "https://cms.test/api.php/provide/vod/"
        site = {
            "api": api,
            "type": 1,
            "_raw_classes": [
                {"type_id": "1", "type_name": "电影"},
                {"type_id": "2", "type_name": "电视剧"},
                {"type_id": "3", "type_name": "动漫"},
            ],
        }
        first_page = {
            "list": [
                {"vod_name": f"电影{i}", "vod_pic": f"https://img.test/{i}.jpg"}
                for i in range(6)
            ]
        }
        three_items = {
            "list": [
                {"vod_id": str(i), "vod_name": f"有效影片{i}"}
                for i in range(3)
            ]
        }
        responses = {
            f"{api}?ac=list&pg=1": json.dumps(first_page),
            f"{api}?ac=list&pg=1&t=1": json.dumps(three_items),
            f"{api}?ac=list&pg=1&t=2": json.dumps(three_items),
            f"{api}?ac=list&pg=1&t=3": json.dumps({"list": []}),
        }

        with mock.patch.object(
            builder, "fetch_url_text", side_effect=lambda url, **kwargs: responses[url]
        ):
            selected = builder._select_second_screen_cms([site], [], [])

        self.assertIsNotNone(selected)

    def test_second_screen_cms_rejects_one_of_three_categories(self):
        api = "https://cms.test/api.php"
        site = {"api": api, "type": 1, "name": "测试片库"}
        first_page = {
            "class": [
                {"type_id": "1", "type_name": "电影"},
                {"type_id": "2", "type_name": "电视剧"},
                {"type_id": "3", "type_name": "动漫"},
            ],
            "list": [
                {"vod_name": f"电影{i}", "vod_pic": f"https://img.test/{i}.jpg"}
                for i in range(6)
            ],
        }
        responses = {
            f"{api}?ac=list&pg=1": json.dumps(first_page),
            f"{api}?ac=list&pg=1&t=1": json.dumps(
                {
                    "list": [
                        {"vod_id": str(i), "vod_name": f"有效电影{i}"}
                        for i in range(3)
                    ]
                }
            ),
            f"{api}?ac=list&pg=1&t=2": json.dumps({"list": []}),
            f"{api}?ac=list&pg=1&t=3": json.dumps({"list": []}),
        }
        requested = []

        def fetch(url, **kwargs):
            requested.append(url)
            return responses[url]

        with mock.patch.object(builder, "fetch_url_text", side_effect=fetch):
            selected = builder._select_second_screen_cms([site], [], [])

        self.assertIsNone(selected)
        self.assertEqual(len(requested), 4)
        self.assertIn("仅 1 个各有至少 3 部有效影片", site["_second_screen_probe"]["reason"])

    def test_second_screen_cms_accepts_two_of_three_categories(self):
        api = "https://cms.test/api.php"
        site = {"api": api, "type": 1, "name": "测试片库"}
        first_page = {
            "class": [
                {"type_id": "1", "type_name": "电影"},
                {"type_id": "2", "type_name": "电视剧"},
                {"type_id": "3", "type_name": "动漫"},
            ],
            "list": [
                {"vod_name": f"电影{i}", "vod_pic": f"https://img.test/{i}.jpg"}
                for i in range(6)
            ],
        }
        valid_items = {
            "list": [
                {"vod_id": str(i), "vod_name": f"有效影片{i}"}
                for i in range(3)
            ]
        }
        responses = {
            f"{api}?ac=list&pg=1": json.dumps(first_page),
            f"{api}?ac=list&pg=1&t=1": json.dumps(valid_items),
            f"{api}?ac=list&pg=1&t=2": json.dumps(valid_items),
            f"{api}?ac=list&pg=1&t=3": json.dumps({"list": []}),
        }
        requested = []

        def fetch(url, **kwargs):
            requested.append(url)
            return responses[url]

        with mock.patch.object(builder, "fetch_url_text", side_effect=fetch):
            selected = builder._select_second_screen_cms([site], [], [])

        self.assertIsNotNone(selected)
        self.assertTrue(selected["name"].startswith("🔍片库精选·"))
        self.assertEqual(len(requested), 4)

    def test_second_screen_cms_rejects_fewer_than_two_category_samples(self):
        api = "https://cms.test/api.php"
        site = {"api": api, "type": 1, "name": "测试片库"}
        first_page = {
            "class": [{"type_id": "1", "type_name": "电影"}],
            "list": [
                {"vod_name": f"电影{i}", "vod_pic": f"https://img.test/{i}.jpg"}
                for i in range(6)
            ],
        }
        requested = []

        def fetch(url, **kwargs):
            requested.append(url)
            return json.dumps(first_page)

        with mock.patch.object(builder, "fetch_url_text", side_effect=fetch):
            selected = builder._select_second_screen_cms([site], [], [])

        self.assertIsNone(selected)
        self.assertEqual(requested, [f"{api}?ac=list&pg=1"])
        self.assertIn("至少需要 2 个分类样本", site["_second_screen_probe"]["reason"])

    def test_second_screen_cms_does_not_force_first_candidate_when_all_fail(self):
        candidates = [
            {"api": f"https://cms{index}.test/api.php", "type": 1, "name": f"站点{index}"}
            for index in range(2)
        ]
        with mock.patch.object(
            builder, "_probe_cms_first_screen_and_categories", return_value=(False, 0, 9999)
        ):
            selected = builder._select_second_screen_cms(candidates, [], [])

        self.assertIsNone(selected)
        self.assertTrue(all(not site["name"].startswith("🔍片库精选·") for site in candidates))

    def test_full_lite_and_pan_editions_share_second_screen_qualification(self):
        settings = {"pinned": {}, "editions": {}}
        rules = {"junk_keywords": [], "pan_keywords": []}
        site = {
            "api": "https://cms.test/api.php",
            "type": 1,
            "key": "cms",
            "name": "测试片库(100ms)",
            "categories": ["电影"],
        }
        source = {"sites": [site], "parses": [], "lives": []}
        first_page = {
            "class": [
                {"type_id": "1", "type_name": "电影"},
                {"type_id": "2", "type_name": "电视剧"},
                {"type_id": "3", "type_name": "动漫"},
            ],
            "list": [
                {"vod_name": f"电影{i}", "vod_pic": f"https://img.test/{i}.jpg"}
                for i in range(6)
            ],
        }
        responses = {
            "https://cms.test/api.php?ac=list&pg=1": json.dumps(first_page),
            "https://cms.test/api.php?ac=list&pg=1&t=1": json.dumps(
                {
                    "list": [
                        {"vod_id": str(i), "vod_name": f"有效电影{i}"}
                        for i in range(3)
                    ]
                }
            ),
            "https://cms.test/api.php?ac=list&pg=1&t=2": json.dumps(
                {
                    "list": [
                        {"vod_id": str(i), "vod_name": f"有效剧集{i}"}
                        for i in range(3)
                    ]
                }
            ),
            "https://cms.test/api.php?ac=list&pg=1&t=3": json.dumps({"list": []}),
        }
        requested = []

        def fetch(url, **kwargs):
            requested.append(url)
            return responses[url]

        with (
            mock.patch.object(builder, "fetch_url_text", side_effect=fetch),
            mock.patch.object(builder, "speedtest_cms_segments", side_effect=lambda sites, **kwargs: sites),
        ):
            full = builder.arrange_sites_smart_order([site], settings, rules)
            lite = builder.build_lite_config(source, "today", settings, rules)
            pan = builder.build_pan_only_config(
                source, "today", settings, rules, defer_token_template=True
            )

        self.assertEqual(len(requested), 4)
        for config in (full, lite, pan):
            sites = config.get("sites", []) if isinstance(config, dict) else config
            selected = [
                item
                for item in sites
                if str(item.get("name", "")).startswith(("🔍片库精选·", "🔍网盘片库·"))
            ]
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0].get("filterable"), 1)
            self.assertTrue(selected[0].get("categories"))

    def test_legacy_registry_gets_tracking_defaults_without_fake_discovery_time(self):
        with open("source_registry.json", "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "live_sources": [{
                        "url": "https://gitlab.com/group/list.m3u",
                        "origin": "discovered",
                        "fail_streak": 0,
                        "last_ok_at": "2026-12-11T00:00:00Z",
                    }],
                    "vod_sources": [],
                    "cms_apis": [],
                },
                stream,
            )
        seeds = {"discovery_pages": [], "tvbox_vod_groups": [], "live_source_urls": [], "cms_api_list": []}

        registry = vod.load_or_init_source_registry(
            {"registry": {"file": "source_registry.json"}}, seeds, ()
        )
        source = registry["live_sources"][0]

        self.assertEqual(source["discovery_provider"], "gitlab.com")
        self.assertEqual(source["lifecycle_state"], "active")
        self.assertEqual(source["check_count"], 1)
        self.assertNotIn("discovered_at", source)

    def test_tracking_migration_and_health_snapshot_ignore_malformed_counters(self):
        source = {"url": "https://gitlab.com/group/list.json", "fail_streak": "invalid"}
        utils.ensure_source_tracking(source, "vod_sources")
        self.assertEqual(source["fail_streak"], 0)
        registry = {
            "live_sources": [],
            "vod_sources": [],
            "cms_apis": [],
            "provider_health_history": [
                {"timestamp": "older", "providers": {"GitLab": {"active": "invalid"}}}
            ],
        }
        self.assertEqual(
            utils.record_provider_health_snapshot(
                registry, "newer", {"registry": {}}
            ),
            [],
        )

    def test_cached_vod_fallback_is_stale_not_a_new_live_success(self):
        os.makedirs(os.path.join("cache"), exist_ok=True)
        url = "https://source.test/config.json"
        sites = [
            {"key": "site{}".format(i), "name": "Site {}".format(i), "type": 3, "api": "csp_{}".format(i)}
            for i in range(3)
        ]
        with open(os.path.join("cache", "seed.json"), "w", encoding="utf-8") as stream:
            json.dump({"used_url": url, "data": {"sites": sites, "parses": []}}, stream)
        source = {
            "url": url,
            "origin": "seed",
            "fail_streak": 0,
            "last_ok_at": "2026-12-10T00:00:00Z",
        }
        registry = {"vod_sources": [source], "cms_apis": [], "dynamic_vod_groups": {}}
        seeds = {
            "tvbox_vod_groups": [{"id": "seed", "name": "Seed", "urls": [url]}],
            "extra_vod_urls": [],
        }

        with mock.patch.object(vod, "fetch_url_text", side_effect=TimeoutError("timed out")):
            vod.collect_vod_and_update_registry(
                registry,
                [],
                [],
                {"cache_dir": "cache", "registry": {}, "pinned": {}},
                seeds,
                {"junk_keywords": [], "pan_keywords": []},
            )

        self.assertEqual(source["last_result"], "cached")
        self.assertEqual(source["lifecycle_state"], "stale")
        self.assertEqual(source["last_error_category"], "timeout")
        self.assertEqual(source["last_ok_at"], "2026-12-10T00:00:00Z")

    def test_discovery_pages_rotate_and_extra_pass_does_not_refetch_them(self):
        pages = ["https://source.test/one", "https://source.test/two", "https://source.test/three"]
        registry = {
            "purged_seeds": [],
            "live_sources": [],
            "vod_sources": [],
            "cms_apis": [],
            "discovery_pages": pages[:],
            "discovery_page_cursor": 2,
        }
        settings = {"registry": {"max_discovery_pages": 3, "max_discovery_pages_per_run": 2}}
        seeds = {"discovery_pages": pages[:], "multi_repo_urls": [], "tvbox_vod_groups": []}
        rules = {"dead_proxy_hosts": []}
        fetched = []

        def fetch_page(url, **kwargs):
            fetched.append(url)
            return "no candidate links"

        with mock.patch.object(vod, "_discover_github_active_repos", return_value=([], [])), \
                mock.patch.object(vod, "_discover_gitlab_active_repos", return_value=([], [], [], 0)), \
                mock.patch.object(vod, "_discover_cms_apis_from_github_code", return_value=[]), \
                mock.patch.object(vod, "_extract_multi_repo_entries", return_value=[]), \
                mock.patch.object(vod, "fetch_url_text", side_effect=fetch_page), \
                mock.patch.object(vod, "run_parallel", side_effect=lambda fn, items, workers=10: [fn(item) for item in items]):
            vod.discover_new_upstream_sources(registry, seeds, settings, ())
            self.assertEqual(fetched, [pages[2], pages[0]])
            self.assertEqual(registry["discovery_page_cursor"], 1)

            vod.discover_new_upstream_sources(registry, seeds, settings, (), extra_texts=[])
            self.assertEqual(fetched, [pages[2], pages[0]])

    def test_proxy_pools_rank_verified_health_before_discovery_order(self):
        probes = []
        for marker, prefix, latency, speed, ok, streak in (
            (1, "https://first.test/", 300, 200.0, True, 0),
            (2, "https://second.test/", 100, 90.0, True, 0),
            (3, "https://failed.test/", 999, 0.0, False, 1),
        ):
            base = "https://raw.githubusercontent.com/example/repo/main/"
            probes.append({
                "discovery_order": marker,
                "prefix": prefix,
                "url": prefix + base + "tvbox.json",
                "lite_url": prefix + base + "tvbox_lite.json",
                "pan_url": prefix + base + "tvbox_pan.json",
                "latency": latency,
                "speed_kbs": speed,
                "ok": ok,
                "fail_streak": streak,
                "degraded": False,
                "last_ok_at": "",
            })
        settings = {
            "proxy": {
                "list_file": "active_proxies.json",
                "lite_file": "active_proxies_lite.json",
                "target_count": 3,
                "lite_count": 3,
            },
            "urls": {"cf_domains": []},
            "repo_owner_path": "example/repo",
            "repo_branch": "main",
        }

        with mock.patch.object(builder, "_discover_external_gh_proxies", return_value=[]), \
                mock.patch.object(builder, "run_parallel", return_value=probes):
            full, lite = builder.build_and_save_proxy_pools(
                [], settings, {"proxy_candidates": [item["prefix"] for item in probes]}
            )

        self.assertEqual([item["prefix"] for item in full], [
            "https://second.test/", "https://first.test/", "https://failed.test/"
        ])
        self.assertTrue(all(item["verified"] for item in lite))
        self.assertEqual(len(lite), 2)
        with open("active_proxies_lite.json", encoding="utf-8") as stream:
            self.assertTrue(all(item["verified"] for item in json.load(stream)))

    def test_home_feed_can_be_built_without_overwriting_until_gate_passes(self):
        with open("home.json", "w", encoding="utf-8") as stream:
            stream.write('{"previous": true}')
        payload = builder.generate_static_home_feed([], {}, output_path="home.json", defer_write=True)
        self.assertIsInstance(payload, dict)
        self.assertIn("list", payload)
        with open("home.json", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), '{"previous": true}')

    def test_home_feed_does_not_invent_entries_without_real_or_historical_data(self):
        payload = builder.generate_static_home_feed(
            [], {}, output_path="home.json", defer_write=True
        )

        artifacts.validate_artifact("home", payload)
        self.assertEqual(payload["list"], [])
        self.assertEqual(payload["total"], 0)
        self.assertFalse(os.path.exists("home.json"))

    def test_local_jar_cleanup_can_be_deferred_until_new_configs_are_published(self):
        os.makedirs("jars")
        for filename in ("old.jar", "current.jar"):
            with open(os.path.join("jars", filename), "wb") as stream:
                stream.write(b"jar")
        settings = {"jars_dir": "jars", "cache_dir": "cache"}
        sites = [{"jar": "./jars/current.jar;md5;abc"}]

        with mock.patch.object(utils, "run_parallel", return_value=[]):
            _, stats = utils.verify_and_mirror_assets(
                sites, settings, [], defer_cleanup=True
            )

        self.assertTrue(os.path.exists(os.path.join("jars", "old.jar")))
        self.assertEqual(stats[2], 2)

        removed, remaining = utils.cleanup_unused_local_jars(sites, settings)
        self.assertEqual(removed, 1)
        self.assertEqual(remaining, 1)
        self.assertTrue(os.path.exists(os.path.join("jars", "current.jar")))
        self.assertFalse(os.path.exists(os.path.join("jars", "old.jar")))

    def test_batch_write_rolls_back_when_a_replace_fails(self):
        for path, content in (("one.json", "old-one"), ("two.json", "old-two")):
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(content)
        original_replace = os.replace
        calls = []

        def fail_second_replace(source, destination):
            calls.append(destination)
            if len(calls) == 2:
                raise OSError("simulated replace failure")
            return original_replace(source, destination)

        with mock.patch.object(artifacts.os, "replace", side_effect=fail_second_replace):
            with self.assertRaises(OSError):
                artifacts.atomic_write_batch([
                    ("one.json", {"urls": []}, "dc"),
                    ("two.json", {"urls": []}, "dc"),
                ])

        with open("one.json", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "old-one")
        with open("two.json", encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "old-two")


if __name__ == "__main__":
    unittest.main()
