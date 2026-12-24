import hashlib
import http.client
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone


OUTPUT_PATH = "mytv.json"
HEALTH_PATH = "mytv_health.json"
REGISTRY_PATH = "source_registry.json"
TVBOX_PATH = "tvbox.json"
LIVE_URL = "https://tv.hmz0123.eu.cc/tvbox_live.txt"
MIN_SITES = 20
MAX_SITES = 40
MAX_OUTPUT_BYTES = 40 * 1024
REQUEST_TIMEOUT = 5
MAX_WORKERS = 20
SECRET_EXT_RE = re.compile(
    r"""(?:token|cookie|password|secret|auth(?:orization)?|"""
    r"""access[_-]?key|api[_-]?key|private[_-]?key)\s*["']?\s*[:=]""",
    re.IGNORECASE,
)


def _parse_timestamp(value):
    if not value:
        return None
    try:
        timestamp = str(value).strip()
        if timestamp.endswith("Z"):
            timestamp = timestamp[:-1] + "+00:00"
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def normalize_api_url(value):
    raw = str(value or "").strip()
    try:
        parts = urllib.parse.urlsplit(raw)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return ""
        if parts.username is not None or parts.password is not None:
            return ""
        port = parts.port
    except ValueError:
        return ""

    try:
        host = parts.hostname.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""
    if ":" in host:
        host = f"[{host}]"
    if port and not (
        (parts.scheme.lower() == "http" and port == 80)
        or (parts.scheme.lower() == "https" and port == 443)
    ):
        host = f"{host}:{port}"

    path = (parts.path or "/").rstrip("/") or "/"
    lower_path = path.lower()
    path_segments = lower_path.split("/")
    if "csp_" in raw.lower() or any(
        segment.endswith((".js", ".py")) for segment in path_segments
    ) or "drpy" in lower_path:
        return ""
    return urllib.parse.urlunsplit((parts.scheme.lower(), host, path, "", ""))


def _is_zero(value):
    if value is None:
        return False
    if isinstance(value, bool):
        return not value
    try:
        return float(str(value).strip()) == 0
    except (TypeError, ValueError):
        return False


def _is_nonzero(value):
    if value is None:
        return False
    if not str(value).strip():
        return False
    if isinstance(value, bool):
        return value
    try:
        return float(str(value).strip()) != 0
    except (TypeError, ValueError):
        return True


def _candidate_from_record(record, now):
    if not isinstance(record, dict):
        return None
    site_type = record.get("type")
    if site_type is not None and (
        isinstance(site_type, bool) or str(site_type).strip() not in ("1", "1.0")
    ):
        return None
    if _is_zero(record.get("searchable")) or _is_nonzero(record.get("hide")):
        return None

    api = normalize_api_url(record.get("api"))
    if not api:
        return None

    last_checked = _parse_timestamp(record.get("last_checked_at"))
    if last_checked is None:
        last_checked = _parse_timestamp(record.get("last_ok_at"))
    checked_recently = bool(
        last_checked
        and timedelta(0) <= now - last_checked <= timedelta(hours=24)
    )
    last_result = record.get("last_result")
    if not last_result and record.get("last_ok_at"):
        last_result = "valid"
    previous_success = bool(checked_recently and last_result == "valid")
    try:
        previous_latency = max(0, int(float(record.get("latency", 0) or 0)))
    except (TypeError, ValueError):
        previous_latency = 0

    try:
        health_score = float(record.get("health_score", 0) or 0)
    except (TypeError, ValueError):
        health_score = 0.0
    try:
        fail_streak = max(0, int(record.get("fail_streak", 0) or 0))
    except (TypeError, ValueError):
        fail_streak = 0

    raw_ext = record.get("ext")
    ext = (
        raw_ext.strip()
        if isinstance(raw_ext, str)
        and raw_ext.strip()
        and not SECRET_EXT_RE.search(raw_ext)
        else ""
    )

    return {
        "api": api,
        "key": str(record.get("key") or "").strip(),
        "name": str(record.get("name") or "").strip(),
        "ext": ext,
        "health_score": health_score,
        "fail_streak": fail_streak,
        "checked_recently": checked_recently,
        "previous_success": previous_success,
        "previous_latency": previous_latency if previous_success else 0,
        "last_checked": last_checked,
    }


def _candidate_health_rank(candidate):
    return (
        not candidate["checked_recently"],
        not candidate["previous_success"],
        -candidate["health_score"],
        candidate["fail_streak"],
        candidate["previous_latency"] or 10**9,
        -(candidate["last_checked"].timestamp() if candidate["last_checked"] else 0),
        candidate["api"],
    )


def collect_candidates(registry, tvbox, now):
    records = []
    if isinstance(registry, dict) and isinstance(registry.get("cms_apis"), list):
        records.extend(registry["cms_apis"])
    if isinstance(tvbox, dict) and isinstance(tvbox.get("sites"), list):
        records.extend(tvbox["sites"])

    best_by_api = {}
    for record in records:
        candidate = _candidate_from_record(record, now)
        if not candidate:
            continue
        previous = best_by_api.get(candidate["api"])
        if previous is None or _candidate_health_rank(candidate) < _candidate_health_rank(previous):
            best_by_api[candidate["api"]] = candidate
    return list(best_by_api.values())


def _probe_api(api, timeout=REQUEST_TIMEOUT):
    separator = "&" if "?" in api else "?"
    probe_url = f"{api}{separator}ac=list&pg=1"
    started = time.monotonic()
    try:
        request = urllib.request.Request(
            probe_url,
            headers={"User-Agent": "okhttp/4.12.0", "Accept": "application/json,text/plain,*/*"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return api, False, 0
            payload = json.loads(response.read().decode("utf-8-sig"))
        items = payload.get("list") if isinstance(payload, dict) else None
        has_real_item = isinstance(items, list) and any(
            isinstance(item, dict)
            and str(item.get("vod_id", "")).strip()
            and str(item.get("vod_name", "")).strip()
            for item in items
        )
        elapsed_ms = max(1, round((time.monotonic() - started) * 1000))
        return api, bool(has_real_item), elapsed_ms if has_real_item else 0
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        ValueError,
        UnicodeDecodeError,
        OSError,
    ):
        return api, False, 0


def _make_site(candidate):
    api = candidate["api"]
    key = candidate["key"]
    if not key or key.lower().startswith("csp_"):
        key = re.sub(r"[^A-Za-z0-9_-]+", "_", urllib.parse.urlsplit(api).netloc).strip("_")
    site = {
        "key": key,
        "name": candidate["name"] or urllib.parse.urlsplit(api).hostname or key,
        "type": 1,
        "api": api,
        "searchable": 1,
    }
    if candidate["ext"]:
        site["ext"] = candidate["ext"]
    return site


def validate_mytv_config(payload):
    if not isinstance(payload, dict) or set(payload) != {"lives", "mytv_order", "sites"}:
        raise ValueError("mytv.json must contain only lives, mytv_order, and sites")
    if payload["lives"] != [LIVE_URL]:
        raise ValueError("mytv.json lives must contain the configured live playlist URL")
    sites = payload["sites"]
    if not isinstance(sites, list) or not MIN_SITES <= len(sites) <= MAX_SITES:
        raise ValueError(f"mytv.json must contain {MIN_SITES}-{MAX_SITES} sites")
    order = payload["mytv_order"]
    if (
        not isinstance(order, list)
        or len(order) != len(sites)
        or order != [site.get("name") for site in sites if isinstance(site, dict)]
        or not all(isinstance(name, str) for name in order)
    ):
        raise ValueError("mytv_order must exactly match the ordered site names")

    seen_apis, seen_keys = set(), set()
    for site in sites:
        if not isinstance(site, dict) or not set(site).issubset(
            {"key", "name", "type", "api", "searchable", "ext"}
        ):
            raise ValueError("mytv.json site has unsupported fields")
        if not {"key", "name", "type", "api", "searchable"}.issubset(site):
            raise ValueError("mytv.json site is missing required fields")
        if (
            not isinstance(site["type"], int)
            or isinstance(site["type"], bool)
            or site["type"] != 1
            or not isinstance(site["searchable"], int)
            or isinstance(site["searchable"], bool)
            or site["searchable"] != 1
        ):
            raise ValueError("mytv.json site has an unsupported type or search setting")
        if not isinstance(site["key"], str) or not isinstance(site["name"], str):
            raise ValueError("mytv.json site key and name must be strings")
        if "ext" in site and (
            not isinstance(site["ext"], str)
            or not site["ext"].strip()
            or SECRET_EXT_RE.search(site["ext"])
        ):
            raise ValueError("mytv.json ext must be a non-empty credential-free string")
        api = normalize_api_url(site["api"])
        if not api or api != site["api"] or api in seen_apis:
            raise ValueError("mytv.json contains an invalid, unnormalized, or duplicate API")
        if not site["key"] or site["key"] in seen_keys:
            raise ValueError("mytv.json contains an empty or duplicate site key")
        seen_apis.add(api)
        seen_keys.add(site["key"])


def _render_json(payload):
    validate_mytv_config(payload)
    rendered = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(rendered) > MAX_OUTPUT_BYTES:
        raise ValueError(f"mytv.json is {len(rendered)} bytes; maximum is {MAX_OUTPUT_BYTES}")
    return rendered


def validate_probe_history(value):
    if not isinstance(value, dict) or set(value) != {"observations"}:
        raise ValueError("mytv health history has an invalid shape")
    observations = value["observations"]
    if not isinstance(observations, dict):
        raise ValueError("mytv health observations must be an object")
    for api, entries in observations.items():
        if normalize_api_url(api) != api or not isinstance(entries, list):
            raise ValueError("mytv health history contains an invalid API")
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or set(entry) != {"checked_at", "success", "latency_ms"}
                or _parse_timestamp(entry.get("checked_at")) is None
                or not isinstance(entry.get("success"), bool)
                or not isinstance(entry.get("latency_ms"), int)
                or isinstance(entry.get("latency_ms"), bool)
                or entry["latency_ms"] < 0
            ):
                raise ValueError("mytv health history contains an invalid observation")


def validate_ranked_order(ranked):
    keys = [(item[0], item[1], item[2]) for item in ranked]
    if keys != sorted(keys):
        raise ValueError("mytv_order is not sorted by 24-hour success rate and average latency")


def _atomic_replace_json(path, rendered, validator, temp_prefix):
    if os.path.exists(path):
        with open(path, "rb") as stream:
            if stream.read() == rendered:
                return False

    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=temp_prefix, dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(rendered)
            stream.flush()
            os.fsync(stream.fileno())
        with open(temp_path, "rb") as stream:
            staged = json.loads(stream.read().decode("utf-8"))
        validator(staged)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    return True


def _atomic_write(path, payload):
    return _atomic_replace_json(path, _render_json(payload), validate_mytv_config, ".mytv-")


def _append_observation(history, api, checked_at, success, latency_ms):
    timestamp = checked_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    entry = {
        "checked_at": timestamp,
        "success": bool(success),
        "latency_ms": int(latency_ms) if success else 0,
    }
    entries = history.setdefault(api, [])
    if entry not in entries:
        entries.append(entry)


def _load_probe_history(path):
    if not os.path.exists(path):
        return {"observations": {}}
    with open(path, "r", encoding="utf-8") as stream:
        history = json.load(stream)
    validate_probe_history(history)
    return history


def _save_probe_history(path, history, now):
    cutoff = now - timedelta(hours=24)
    recent = {}
    for api, entries in history["observations"].items():
        kept = [
            entry
            for entry in entries
            if (checked_at := _parse_timestamp(entry["checked_at"]))
            and cutoff <= checked_at <= now
        ]
        if kept:
            recent[api] = sorted(
                kept,
                key=lambda entry: (entry["checked_at"], entry["success"], entry["latency_ms"]),
            )
    payload = {"observations": recent}
    validate_probe_history(payload)
    rendered = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_replace_json(path, rendered, validate_probe_history, ".mytv-health-")
    return recent


def generate_mytv_config(
    registry_path=REGISTRY_PATH,
    tvbox_path=TVBOX_PATH,
    output_path=OUTPUT_PATH,
    health_path=HEALTH_PATH,
    now=None,
    timeout=REQUEST_TIMEOUT,
    workers=MAX_WORKERS,
):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    with open(registry_path, "r", encoding="utf-8") as stream:
        registry = json.load(stream)
    try:
        with open(tvbox_path, "r", encoding="utf-8") as stream:
            tvbox = json.load(stream)
    except FileNotFoundError:
        tvbox = {}

    candidates = collect_candidates(registry, tvbox, now)
    if not candidates:
        raise ValueError("no eligible HTTP(S) CMS JSON APIs were found")

    history = _load_probe_history(health_path)
    observations = history["observations"]
    for candidate in candidates:
        if candidate["checked_recently"] and candidate["last_checked"]:
            _append_observation(
                observations,
                candidate["api"],
                candidate["last_checked"],
                candidate["previous_success"],
                candidate["previous_latency"],
            )

    def probe(candidate):
        _, ok, latency = _probe_api(candidate["api"], timeout=timeout)
        return candidate, ok, latency

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as executor:
        results = list(executor.map(probe, candidates))

    for candidate, latest_ok, latest_latency in results:
        _append_observation(
            observations,
            candidate["api"],
            now,
            latest_ok,
            latest_latency,
        )
    observations = _save_probe_history(health_path, history, now)

    ranked = []
    for candidate, latest_ok, latest_latency in results:
        if not latest_ok:
            continue
        recent_observations = observations.get(candidate["api"], [])
        success_rate = sum(1 for item in recent_observations if item["success"]) / len(
            recent_observations
        )
        successful_latencies = [
            item["latency_ms"]
            for item in recent_observations
            if item["success"] and item["latency_ms"] > 0
        ]
        average_latency = sum(successful_latencies) / len(successful_latencies)
        ranked.append(
            (
                -success_rate,
                average_latency,
                candidate["api"],
                candidate,
            )
        )

    ranked.sort(key=lambda item: item[:3])
    validate_ranked_order(ranked)
    selected = [_make_site(item[3]) for item in ranked[:MAX_SITES]]
    if not MIN_SITES <= len(selected) <= MAX_SITES:
        raise ValueError(
            f"only {len(selected)} APIs passed the latest HTTP 200/list probe "
            f"({len(candidates)} eligible candidates; need {MIN_SITES}-{MAX_SITES})"
        )
    used_keys = set()
    for index, site in enumerate(selected, 1):
        original_key = site["key"]
        if original_key in used_keys:
            suffix = hashlib.sha1(site["api"].encode("utf-8")).hexdigest()[:8]
            site["key"] = f"{original_key}_{suffix}"
            if site["key"] in used_keys:
                site["key"] = f"{site['key']}_{index}"
        used_keys.add(site["key"])

    payload = {
        "lives": [LIVE_URL],
        "mytv_order": [site["name"] for site in selected],
        "sites": selected,
    }
    validate_mytv_config(payload)
    _atomic_write(output_path, payload)
    print(f"Generated {output_path}: {len(selected)} recently verified CMS APIs")
    return payload


def main():
    try:
        generate_mytv_config()
    except Exception as exc:
        print(f"mytv.json generation failed; previous file was left unchanged: {exc}")
        raise


if __name__ == "__main__":
    main()
