import json
import os
import ssl
import tempfile
import unittest
from unittest import mock

from core import artifacts, builder, live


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

        with mock.patch.object(live, "fetch_url_text", return_value="playlist") as fetch, \
                mock.patch.object(live, "parse_live_content", return_value=channels), \
                mock.patch.object(live, "run_parallel", side_effect=lambda fn, items, workers=20: [fn(item) for item in items]), \
                mock.patch.object(live.urllib.request, "urlopen", return_value=response) as urlopen:
            live.process_live_sources_and_build(
                {"live_sources": []}, ["https://source.test/list.m3u"], "tag", settings
            )

        self.assertEqual(fetch.call_args.kwargs["timeout"], 2.5)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 2.75)
        self.assertTrue(os.path.exists("tvbox_live.txt"))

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
