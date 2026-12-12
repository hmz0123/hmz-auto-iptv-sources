from datetime import datetime, timedelta, timezone
import json
import os
import ssl
import tempfile
import unittest
from unittest import mock

from core import artifacts, builder, live, vod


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
        channel = {"name": "CCTV1", "group": "News", "url": "https://stream.test/live"}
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
        self.assertTrue(os.path.exists("tvbox_live.txt"))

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
        self.assertEqual(sources[bad_url]["valid_items"], 0)
        self.assertEqual(sources[bad_url]["fail_streak"], 1)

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
