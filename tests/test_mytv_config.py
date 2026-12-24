import json
import os
import tempfile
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

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.temp_dir.cleanup()

    def _write_inputs(self, count=25):
        registry = {"cms_apis": []}
        for index in range(count):
            registry["cms_apis"].append(
                {
                    "key": "cms{}".format(index),
                    "name": "CMS {}".format(index),
                    "api": "https://cms{}.example/api.php/provide/vod/?token=do-not-copy#fragment".format(index),
                    **({"ext": "https://rules.example/ext.json"} if index == 2 else {}),
                    "health_score": 90 - index,
                    "fail_streak": 0,
                    "latency": 100 + index,
                    "last_checked_at": (self.now - timedelta(hours=1)).isoformat(),
                    "last_result": "valid",
                }
            )
        with open("source_registry.json", "w", encoding="utf-8") as stream:
            json.dump(registry, stream)
        with open("tvbox.json", "w", encoding="utf-8") as stream:
            json.dump({"sites": []}, stream)

    def test_generates_clean_config_ranked_by_recent_success_then_average_latency(self):
        self._write_inputs()
        probe_latencies = {}

        def fake_probe(api, timeout):
            index = int(api.split("cms", 1)[1].split(".", 1)[0])
            latency = 500 if index == 0 else (10 if index == 1 else 100 + index)
            probe_latencies[api] = latency
            return api, True, latency

        registry_path = "source_registry.json"
        with open(registry_path, encoding="utf-8") as stream:
            registry = json.load(stream)
        registry["cms_apis"][0]["last_result"] = "unavailable"
        with open(registry_path, "w", encoding="utf-8") as stream:
            json.dump(registry, stream)

        with mock.patch.object(mytv, "_probe_api", side_effect=fake_probe):
            payload = mytv.generate_mytv_config(
                registry_path=registry_path,
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                now=self.now,
                workers=4,
            )

        self.assertEqual(set(payload), {"lives", "mytv_order", "sites"})
        self.assertEqual(payload["lives"], [mytv.LIVE_URL])
        self.assertEqual(len(payload["sites"]), 25)
        self.assertEqual(payload["sites"][0]["api"], "https://cms1.example/api.php/provide/vod")
        self.assertEqual(payload["sites"][-1]["api"], "https://cms0.example/api.php/provide/vod")
        self.assertEqual(payload["mytv_order"], [site["name"] for site in payload["sites"]])
        self.assertEqual(payload["sites"][1]["ext"], "https://rules.example/ext.json")
        self.assertNotIn("ext", payload["sites"][0])
        with open("mytv.json", encoding="utf-8") as stream:
            written_text = stream.read()
        self.assertNotIn("do-not-copy", written_text)
        with open("mytv.json", "rb") as stream:
            raw = stream.read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        mytv.validate_mytv_config(json.loads(raw.decode("utf-8")))
        self.assertEqual(len(probe_latencies), 25)

    def test_filters_ineligible_and_duplicate_sites_before_probing(self):
        self._write_inputs()
        with open("source_registry.json", encoding="utf-8") as stream:
            registry = json.load(stream)
        registry["cms_apis"].extend(
            [
                {"key": "dupe", "name": "Duplicate", "type": 1,
                 "api": "https://cms0.example/api.php/provide/vod/?x=1#other"},
                {"key": "cms1", "name": "Duplicate key", "type": 1,
                 "api": "https://cms-extra.example/api.php/provide/vod"},
                {"key": "hidden", "name": "Hidden", "type": 1,
                 "api": "https://hidden.example/api.php/provide/vod", "searchable": 0},
                {"key": "hidden-float", "name": "Hidden float", "type": 1,
                 "api": "https://hidden-float.example/api.php/provide/vod", "searchable": 0.0},
                {"key": "hide", "name": "Hide", "type": 1,
                 "api": "https://hide.example/api.php/provide/vod", "hide": "1"},
                {"key": "spider", "name": "Spider", "type": 3,
                 "api": "csp_spider"},
                {"key": "xml", "name": "XML", "type": 0,
                 "api": "https://xml.example/api.php/provide/vod"},
                {"key": "custom", "name": "Custom", "type": 4,
                 "api": "https://custom.example/api.php/provide/vod"},
                {"key": "js", "name": "JS", "type": 1,
                 "api": "https://rules.example/api.js"},
            ]
        )
        with open("source_registry.json", "w", encoding="utf-8") as stream:
            json.dump(registry, stream)

        probed = []

        def fake_probe(api, timeout):
            probed.append(api)
            return api, True, 50

        with mock.patch.object(mytv, "_probe_api", side_effect=fake_probe):
            payload = mytv.generate_mytv_config(
                registry_path="source_registry.json",
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                now=self.now,
            )

        self.assertEqual(len(payload["sites"]), 26)
        self.assertEqual(len(probed), 26)
        self.assertEqual(len({site["api"] for site in payload["sites"]}), 26)
        self.assertEqual(len({site["key"] for site in payload["sites"]}), 26)

    def test_fewer_than_twenty_successful_sources_preserves_existing_file(self):
        self._write_inputs(count=19)
        previous = b'{"previous":true}\n'
        with open("mytv.json", "wb") as stream:
            stream.write(previous)
        with mock.patch.object(
            mytv, "_probe_api", side_effect=lambda api, timeout: (api, True, 10)
        ):
            with self.assertRaisesRegex(ValueError, "20-40"):
                mytv.generate_mytv_config(
                    registry_path="source_registry.json",
                    tvbox_path="tvbox.json",
                    output_path="mytv.json",
                    now=self.now,
                )
        with open("mytv.json", "rb") as stream:
            self.assertEqual(stream.read(), previous)

    def test_replace_failure_preserves_existing_file(self):
        self._write_inputs()
        previous = b'{"previous":true}\n'
        with open("mytv.json", "wb") as stream:
            stream.write(previous)

        real_replace = os.replace

        def replace_failure_for_output(source, destination):
            if os.path.abspath(destination) == os.path.abspath("mytv.json"):
                raise OSError("replace failed")
            return real_replace(source, destination)

        with mock.patch.object(
            mytv, "_probe_api", side_effect=lambda api, timeout: (api, True, 10)
        ), mock.patch.object(
            mytv.os,
            "replace",
            side_effect=replace_failure_for_output,
        ):
            with self.assertRaisesRegex(OSError, "replace failed"):
                mytv.generate_mytv_config(
                    registry_path="source_registry.json",
                    tvbox_path="tvbox.json",
                    output_path="mytv.json",
                    now=self.now,
                )
        with open("mytv.json", "rb") as stream:
            self.assertEqual(stream.read(), previous)
        self.assertFalse(any(name.startswith(".mytv-") for name in os.listdir(".")))

    def test_probe_requires_http_200_and_nonempty_valid_list(self):
        class FakeResponse:
            def __init__(self, body, status=200):
                self.body = body
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return self.body

        api = "https://cms.example/api.php/provide/vod"
        with mock.patch.object(
            mytv.urllib.request, "urlopen",
            return_value=FakeResponse(b'{"list":[{"vod_id":"1","vod_name":"item"}]}'),
        ) as urlopen:
            result = mytv._probe_api(api)
        self.assertTrue(result[1])
        self.assertIn("ac=list&pg=1", urlopen.call_args.args[0].full_url)

        with mock.patch.object(
            mytv.urllib.request, "urlopen",
            return_value=FakeResponse(b'{"list":[]}'),
        ):
            self.assertFalse(mytv._probe_api(api)[1])

        with mock.patch.object(
            mytv.urllib.request, "urlopen",
            return_value=FakeResponse(b'{"list":[{"vod_id":"1","vod_name":"item"}]}', status=206),
        ):
            self.assertFalse(mytv._probe_api(api)[1])

    def test_identical_generation_does_not_replace_the_existing_file(self):
        self._write_inputs()
        with mock.patch.object(
            mytv, "_probe_api", side_effect=lambda api, timeout: (api, True, 10)
        ):
            first = mytv.generate_mytv_config(
                registry_path="source_registry.json",
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                now=self.now,
            )
            with open("mytv.json", "rb") as stream:
                previous = stream.read()
            with mock.patch.object(mytv.os, "replace", side_effect=AssertionError("not idempotent")):
                second = mytv.generate_mytv_config(
                    registry_path="source_registry.json",
                    tvbox_path="tvbox.json",
                    output_path="mytv.json",
                    now=self.now,
                )
        self.assertEqual(first, second)
        with open("mytv.json", "rb") as stream:
            self.assertEqual(stream.read(), previous)

    def test_normalization_and_order_self_check(self):
        self.assertEqual(
            mytv.normalize_api_url("HTTPS://CMS.EXAMPLE:443/api.php/provide/vod/?token=x#f"),
            "https://cms.example/api.php/provide/vod",
        )
        self.assertEqual(
            mytv.normalize_api_url("https://cms.example/api.json/"),
            "https://cms.example/api.json",
        )
        self.assertEqual(mytv.normalize_api_url("csp_example"), "")
        self.assertEqual(mytv.normalize_api_url("/relative/api.php/provide/vod"), "")
        self.assertEqual(mytv.normalize_api_url("https://cms.example/rule.py"), "")
        self.assertEqual(mytv.normalize_api_url("https://cms.example/rule.js/vod"), "")
        candidate = mytv._candidate_from_record(
            {
                "api": "https://cms.example/api.php",
                "ext": "https://rules.example/ext.json?api_key=do-not-copy",
            },
            self.now,
        )
        self.assertEqual(candidate["ext"], "")
        with self.assertRaisesRegex(ValueError, "mytv_order"):
            mytv.validate_ranked_order([(-0.5, 200, "b"), (-1.0, 100, "a")])

    def test_health_history_ranks_by_24_hour_success_rate_then_average_latency(self):
        self._write_inputs()
        with open("source_registry.json", encoding="utf-8") as stream:
            registry = json.load(stream)
        for record in registry["cms_apis"]:
            record["last_checked_at"] = (self.now - timedelta(hours=25)).isoformat()
        with open("source_registry.json", "w", encoding="utf-8") as stream:
            json.dump(registry, stream)

        cms0 = "https://cms0.example/api.php/provide/vod"
        cms1 = "https://cms1.example/api.php/provide/vod"
        history = {"observations": {
            cms0: [
                {"checked_at": (self.now - timedelta(hours=1)).isoformat(), "success": False, "latency_ms": 0},
                {"checked_at": (self.now - timedelta(hours=2)).isoformat(), "success": True, "latency_ms": 100},
            ],
            cms1: [
                {"checked_at": (self.now - timedelta(hours=1)).isoformat(), "success": True, "latency_ms": 20},
                {"checked_at": (self.now - timedelta(hours=2)).isoformat(), "success": True, "latency_ms": 30},
                {"checked_at": (self.now - timedelta(hours=25)).isoformat(), "success": False, "latency_ms": 0},
            ],
        }}
        with open("mytv_health.json", "w", encoding="utf-8") as stream:
            json.dump(history, stream)

        def fake_probe(api, timeout):
            return api, True, 500 if api == cms0 else (10 if api == cms1 else 100)

        with mock.patch.object(mytv, "_probe_api", side_effect=fake_probe):
            payload = mytv.generate_mytv_config(
                registry_path="source_registry.json",
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                health_path="mytv_health.json",
                now=self.now,
            )

        apis = [site["api"] for site in payload["sites"]]
        self.assertLess(apis.index(cms1), apis.index(cms0))
        self.assertLess(apis.index(cms1), apis.index("https://cms2.example/api.php/provide/vod"))
        with open("mytv_health.json", encoding="utf-8") as stream:
            saved = json.load(stream)
        self.assertNotIn(
            (self.now - timedelta(hours=25)).isoformat(),
            [entry["checked_at"] for entries in saved["observations"].values() for entry in entries],
        )

    def test_mytv_order_validation_and_duplicate_names(self):
        self._write_inputs()
        with open("source_registry.json", encoding="utf-8") as stream:
            registry = json.load(stream)
        registry["cms_apis"][1]["name"] = registry["cms_apis"][0]["name"]
        with open("source_registry.json", "w", encoding="utf-8") as stream:
            json.dump(registry, stream)
        with mock.patch.object(
            mytv, "_probe_api", side_effect=lambda api, timeout: (api, True, 10)
        ):
            payload = mytv.generate_mytv_config(
                registry_path="source_registry.json",
                tvbox_path="tvbox.json",
                output_path="mytv.json",
                now=self.now,
            )
        self.assertEqual(payload["mytv_order"], [site["name"] for site in payload["sites"]])
        invalid = dict(payload)
        invalid["mytv_order"] = list(reversed(payload["mytv_order"]))
        with self.assertRaisesRegex(ValueError, "mytv_order"):
            mytv.validate_mytv_config(invalid)

    def test_oversized_utf8_output_preserves_existing_file(self):
        self._write_inputs()
        with open("source_registry.json", encoding="utf-8") as stream:
            registry = json.load(stream)
        registry["cms_apis"][0]["ext"] = "x" * mytv.MAX_OUTPUT_BYTES
        with open("source_registry.json", "w", encoding="utf-8") as stream:
            json.dump(registry, stream)
        previous = b'{"previous":true}\n'
        with open("mytv.json", "wb") as stream:
            stream.write(previous)
        with mock.patch.object(
            mytv, "_probe_api", side_effect=lambda api, timeout: (api, True, 10)
        ):
            with self.assertRaisesRegex(ValueError, "maximum"):
                mytv.generate_mytv_config(
                    registry_path="source_registry.json",
                    tvbox_path="tvbox.json",
                    output_path="mytv.json",
                    now=self.now,
                )
        with open("mytv.json", "rb") as stream:
            self.assertEqual(stream.read(), previous)


if __name__ == "__main__":
    unittest.main()
