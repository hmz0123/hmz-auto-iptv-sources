import hashlib
import http.client
import json
import os
import re
import socket
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone


CST_TZ = timezone(timedelta(hours=8))
OUTPUT_PATH = "mytv.json"
REPORT_PATH = "mytv_report.json"
HEALTH_PATH = "mytv_health.json"
SUMMARY_PATH = "mytv_summary.json"
REGISTRY_PATH = "source_registry.json"
TVBOX_PATH = "tvbox.json"
LIVE_URL = "https://tv.hmz0123.eu.cc/tvbox_live.txt"
# 直播源 GitHub raw 地址（供加速代理镜像拼接），与 LIVE_URL 互为灾备
LIVE_GITHUB_RAW = "https://raw.githubusercontent.com/hmz0123/hmz-auto-iptv-sources/main/tvbox_live.txt"
ACTIVE_PROXIES_PATH = "active_proxies.json"
RULES_PATH = "config/rules.json"
MIN_SITES = 8
MAX_SITES = 60
MAX_CANDIDATES = 90
MAX_AVG_LATENCY_MS = 6000
MAX_OUTPUT_BYTES = 40 * 1024
CONNECT_TIMEOUT = 5
READ_TIMEOUT = 10
MAX_WORKERS = 6
SCHEDULER_BUDGET_SECONDS = 15
# 与消费端 mytv-android 搜索调度对齐：首轮 40 站 / 15s，补搜尾部波最多 25 站 / 8s 独立预算
SCHEDULER_FIRST_ROUND_SITES = 40
SCHEDULER_TAIL_MAX_SITES = 25
SCHEDULER_TAIL_BUDGET_SECONDS = 8
POSITIVE_KEYWORDS = (
    ("庆余年", ("庆余年",)),
    ("流浪地球", ("流浪地球",)),
    ("霸王别姬", ("霸王别姬",)),
    ("matrix", ("matrix", "黑客帝国")),
    ("007", ("007", "邦德", "詹姆斯邦德")),
    ("狂飙", ("狂飙",)),
)
NEGATIVE_KEYWORD = "zzz不存在片名9987"
# 站名门禁词：复用 config/rules.json 里精简版成人词表，并补齐源数据中已被脱敏或未收录的
# 成人系品牌词（如「大X子资源站」「番号资源站」）；只判定站点身份，不改写内容双证据判定。
ADULT_BRAND_EXTRA_KEYWORDS = ("番号", "大x子", "naizi")
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 11; Android TV) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
UNSUPPORTED_RE = re.compile(r"暂不支持|not\s+support|不支持搜索", re.IGNORECASE)
ADULT_RE = re.compile(
    r"伦理片|成人电影|成人影片|成人视频|情色|无码|性交|自慰|三级|"
    r"\b(?:av|porn|xxx)\b|18\+",
    re.IGNORECASE,
)
SECRET_EXT_RE = re.compile(
    r"""(?:token|cookie|password|secret|auth(?:orization)?|"""
    r"""access[_-]?key|api[_-]?key|private[_-]?key)\s*["']?\s*[:=]""",
    re.IGNORECASE,
)
QUALITY_TAG_RE = re.compile(
    r"\[[^\]]*(?:\d+\s*(?:kb/s|mb/s|ms)|稳|高清|极速|高速|低延迟|秒开)[^\]]*\]"
    r"|【[^】]*(?:\d+\s*(?:kb/s|mb/s|ms)|稳|高清|极速|高速|低延迟|秒开)[^】]*】"
    r"|[（(]\s*\d{1,4}\s*ms\s*[）)]",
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
    try:
        parts = urllib.parse.urlsplit(str(value or "").strip())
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
    path_segments = path.lower().split("/")
    if (
        "csp_" in str(value).lower()
        or any(segment.endswith((".js", ".py")) for segment in path_segments)
        or "drpy" in path.lower()
    ):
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
    if value is None or not str(value).strip():
        return False
    if isinstance(value, bool):
        return value
    try:
        return float(str(value).strip()) != 0
    except (TypeError, ValueError):
        return True


def _site_latency_ms(record):
    for field in ("_seg_ttfb_ms", "_latency", "_src_latency", "latency"):
        value = record.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if 0 < value < 9000:
                return float(value)
    match = re.search(r"\((\d{1,4})\s*ms\)", str(record.get("name", "")))
    return float(match.group(1)) if match else None


def _build_live_urls(active_proxies_path=ACTIVE_PROXIES_PATH):
    # 直播源多镜像数组：主 CF 域名 + 若干「已探活」加速代理镜像的 GitHub raw 线路。
    # 消费端（mytv-android）支持多线路自动切换，多写一条即多一整条灾备链路，几乎零成本。
    urls = [LIVE_URL]
    try:
        with open(active_proxies_path, "r", encoding="utf-8") as stream:
            proxies = json.load(stream)
    except (FileNotFoundError, ValueError):
        return urls
    if not isinstance(proxies, list):
        return urls
    seen = {LIVE_URL}
    # 优先取 verified 且未降级的代理，最多补充两条镜像
    for entry in proxies:
        if not isinstance(entry, dict):
            continue
        if entry.get("verified") is not True or entry.get("degraded"):
            continue
        prefix = str(entry.get("prefix") or "").strip()
        if not prefix.startswith(("http://", "https://")):
            continue
        mirror = prefix.rstrip("/") + "/" + LIVE_GITHUB_RAW
        if mirror in seen:
            continue
        seen.add(mirror)
        urls.append(mirror)
        if len(urls) >= 3:
            break
    return urls


def _clean_site_name(value):
    # 站名清洗：先剥离测速/画质标签，再去掉 emoji、装饰分隔符与广告词，
    # 保证电视端 4K UI 下不渲染成豆腐块、站名纯净可读（如「非凡┃影视」→「非凡影视」）。
    name = QUALITY_TAG_RE.sub("", str(value or ""))
    # 去除常见 emoji（区域指示符、爱心、动物、符号等）
    name = re.sub(
        r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]|"
        r"[\u2764\uD83D\uDC49\uD83D\uDC4A\uD83D\uDC80]",
        "",
        name,
    )
    # 竖线类分隔符直接去除（站名里只起装饰作用，删掉比替换成空格更干净）
    name = re.sub(r"[|丨┃┊│┆║]", "", name)
    # 压缩连续空白并去除首尾残留的分隔/装饰字符
    name = re.sub(r"\s+", " ", name).strip(" \t|丨┃⚡🎥❤💥🐯-·—")
    return name or "CMS"


def _candidate_from_record(record, now, source_index):
    if not isinstance(record, dict):
        return None, "hard_failure"
    site_type = record.get("type")
    if site_type is not None and (
        isinstance(site_type, bool) or str(site_type).strip() not in ("1", "1.0")
    ):
        return None, "hard_failure"
    if "spider" in record or "jar" in record:
        return None, "hard_failure"
    if _is_zero(record.get("searchable")) or _is_nonzero(record.get("hide")):
        return None, "hard_failure"
    api = normalize_api_url(record.get("api"))
    if not api:
        return None, "hard_failure"

    last_checked = _parse_timestamp(record.get("last_checked_at"))
    previous_success = bool(
        last_checked
        and timedelta(days=14) >= now - last_checked >= timedelta(0)
        and record.get("last_result") == "valid"
    )
    try:
        health_score = float(record.get("health_score", 0) or 0)
    except (TypeError, ValueError):
        health_score = 0.0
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
        "name": _clean_site_name(record.get("name")),
        "ext": ext,
        "fingerprint": str(record.get("fingerprint") or "").strip().lower(),
        "health_score": health_score,
        "latency_ms": _site_latency_ms(record),
        "previous_success": previous_success,
        "source_index": source_index,
    }, ""


def _host_group_key(api):
    parts = urllib.parse.urlsplit(api)
    host = (parts.hostname or "").lower().strip(".")
    host = re.sub(r"^(?:www|m|api|cj|caiji|collect|cms|vod|vip|json|xml|v\d+)[.-]+", "", host)
    labels = host.split(".")
    compound_suffixes = {"com.cn", "net.cn", "org.cn", "co.uk", "com.au", "co.jp"}
    suffix = ".".join(labels[-2:])
    if suffix in compound_suffixes and len(labels) >= 3:
        host = labels[-3]
    elif len(labels) >= 2 and not re.fullmatch(r"\d+", labels[-1]):
        host = labels[-2]
    if any(alias in host for alias in ("zuidazy", "zuida", "wsyzy")):
        return "known-library:zuidazy"
    return f"host:{host}"


def _candidate_preference(candidate):
    return (
        candidate["api"].startswith("https://") is False,
        candidate["latency_ms"] is None,
        candidate["latency_ms"] if candidate["latency_ms"] is not None else float("inf"),
        -candidate["health_score"],
        candidate["source_index"],
    )


def _adult_brand_keywords():
    """复用配置文件里的成人关键词表；文件缺失时退化为内置补充词，保证脚本可独立运行。"""
    keywords = [word.lower() for word in ADULT_BRAND_EXTRA_KEYWORDS]
    try:
        with open(RULES_PATH, "r", encoding="utf-8") as stream:
            raw = json.load(stream).get("lite_only_adult_keywords")
        if isinstance(raw, list):
            keywords.extend(
                str(item).strip().lower() for item in raw if str(item).strip()
            )
    except (OSError, ValueError):
        pass
    return tuple(dict.fromkeys(keywords))


def _is_adult_brand(candidate, keywords):
    blob = f"{candidate['name']} {candidate['key']} {candidate['api']}".lower()
    return any(word in blob for word in keywords)


def collect_candidates(registry, tvbox, now):
    records = []
    if isinstance(registry, dict) and isinstance(registry.get("cms_apis"), list):
        records.extend(registry["cms_apis"])
    if isinstance(tvbox, dict) and isinstance(tvbox.get("sites"), list):
        records.extend(tvbox["sites"])

    adult_keywords = _adult_brand_keywords()
    candidates, excluded = [], []
    seen_apis = set()
    seen_adult_apis = set()
    for index, record in enumerate(records):
        candidate, reason = _candidate_from_record(record, now, index)
        if candidate is None:
            excluded.append({"api": "", "reason": reason})
            continue
        # 成人系品牌站按站点身份单列剔除，与内容双证据的 adult_content 互不影响
        if _is_adult_brand(candidate, adult_keywords):
            if candidate["api"] in seen_adult_apis:
                continue
            seen_adult_apis.add(candidate["api"])
            excluded.append(
                {
                    "api": candidate["api"],
                    "name": candidate["name"],
                    "reason": "adult_brand_name",
                }
            )
            continue
        if candidate["api"] in seen_apis:
            # 仅记录级重复：同一 API 同时出现在注册表与 tvbox 配置中，不是独立片库被误杀
            excluded.append({"api": candidate["api"], "reason": "duplicate_record"})
            continue
        seen_apis.add(candidate["api"])
        candidates.append(candidate)

    parent = list(range(len(candidates)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(first, second):
        root_first, root_second = find(first), find(second)
        if root_first != root_second:
            parent[root_second] = root_first

    group_owner = {}
    for index, candidate in enumerate(candidates):
        keys = [_host_group_key(candidate["api"])]
        if candidate["fingerprint"]:
            keys.append(f"fingerprint:{candidate['fingerprint']}")
        for key in keys:
            if key in group_owner:
                union(index, group_owner[key])
            else:
                group_owner[key] = index

    groups = {}
    for index, candidate in enumerate(candidates):
        groups.setdefault(find(index), []).append(candidate)

    deduped = []
    for group in groups.values():
        winner = min(group, key=_candidate_preference)
        deduped.append(winner)
        for duplicate in group:
            if duplicate is not winner:
                excluded.append(
                    {
                        "api": duplicate["api"],
                        "reason": "duplicate_library",
                        "duplicate_of": winner["api"],
                    }
                )
    deduped.sort(
        key=lambda item: (
            not item["previous_success"],
            item["latency_ms"] is None,
            item["latency_ms"] if item["latency_ms"] is not None else float("inf"),
            -item["health_score"],
            item["source_index"],
        )
    )
    for item in deduped[MAX_CANDIDATES:]:
        excluded.append({"api": item["api"], "reason": "candidate_limit"})
    return deduped[:MAX_CANDIDATES], excluded


def _fetch_json(url):
    # 使用 http.client 直连，不经本机代理（等价 proxies={"http": None, "https": None}）
    current_url = url
    for redirect_count in range(4):
        parts = urllib.parse.urlsplit(current_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("search endpoint redirected to an invalid URL")
        connection_type = (
            http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_type(parts.hostname, parts.port, timeout=CONNECT_TIMEOUT)
        target = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
        try:
            connection.connect()
            if connection.sock:
                connection.sock.settimeout(READ_TIMEOUT)
            connection.request(
                "GET",
                target,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json,text/plain,*/*"},
            )
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                if redirect_count == 3:
                    raise ValueError("too many search endpoint redirects")
                current_url = urllib.parse.urljoin(current_url, response.getheader("Location"))
                continue
            body = response.read(2 * 1024 * 1024 + 1)
            if len(body) > 2 * 1024 * 1024:
                raise ValueError("search response exceeded 2 MiB")
            return response.status, body
        finally:
            connection.close()
    raise ValueError("too many search endpoint redirects")


def _build_search_url(api, keyword, action="videolist"):
    separator = "&" if "?" in api else "?"
    return f"{api}{separator}{urllib.parse.urlencode({'ac': action, 'wd': keyword, 'pg': 1})}"


def _normalize_title(value):
    return re.sub(r"[\W_]+", "", str(value or "").lower(), flags=re.UNICODE)


def _request_search(api, keyword, action="videolist"):
    started = time.monotonic()
    try:
        status, body = _fetch_json(_build_search_url(api, keyword, action))
        elapsed_ms = max(1, round((time.monotonic() - started) * 1000))
        text = body.decode("utf-8-sig", errors="replace")
        if UNSUPPORTED_RE.search(text):
            return {"ok": False, "unsupported": True, "latency_ms": elapsed_ms}
        if status != 200:
            return {"ok": False, "error": f"http_{status}", "latency_ms": elapsed_ms}
        payload = json.loads(text)
        items = payload.get("list") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return {"ok": False, "error": "invalid_response", "latency_ms": elapsed_ms}
        return {"ok": True, "items": items, "latency_ms": elapsed_ms}
    except (
        OSError,
        socket.timeout,
        http.client.HTTPException,
        ValueError,
        UnicodeDecodeError,
    ) as exc:
        return {"ok": False, "error": type(exc).__name__, "latency_ms": max(1, round((time.monotonic() - started) * 1000))}


def _item_matches(item, alternatives):
    title = _normalize_title(item.get("vod_name", ""))
    return bool(title) and any(_normalize_title(word) in title for word in alternatives)


def _item_text(item):
    return " ".join(
        str(item.get(field) or "")
        for field in ("vod_name", "vod_remarks", "vod_content", "vod_actor")
    )


def _probe_candidate(candidate, timeout=None):
    results = []
    latencies = []
    unsupported = False
    for keyword, alternatives in POSITIVE_KEYWORDS:
        result = _request_search(candidate["api"], keyword)
        results.append((keyword, alternatives, result))
        latencies.append(result["latency_ms"])
        if result.get("unsupported"):
            unsupported = True
            break
    negative = None
    if not unsupported:
        negative = _request_search(candidate["api"], NEGATIVE_KEYWORD)
        latencies.append(negative["latency_ms"])

    positive_responses = [
        (keyword, alternatives, result)
        for keyword, alternatives, result in results
        if result.get("ok")
    ]
    nonempty = [
        (keyword, alternatives, result)
        for keyword, alternatives, result in positive_responses
        if result["items"]
    ]
    matched_terms = []
    matched_items = []
    adult_only_terms = 0
    positive_items = []
    for keyword, alternatives, result in positive_responses:
        items = [item for item in result["items"] if isinstance(item, dict)]
        positive_items.extend(items)
        valid_matches = [
            item for item in items
            if _item_matches(item, alternatives) and not ADULT_RE.search(_item_text(item))
        ]
        if valid_matches:
            matched_terms.append(keyword)
            matched_items.extend(valid_matches)
        if items and all(ADULT_RE.search(_item_text(item)) for item in items) and not valid_matches:
            adult_only_terms += 1

    adult_marked = sum(bool(ADULT_RE.search(_item_text(item))) for item in positive_items)
    adult_prevalence = adult_marked / len(positive_items) if positive_items else 0.0
    adult_evidence_a = bool(positive_items) and adult_prevalence >= 0.7
    adult_evidence_b = adult_only_terms >= 2
    hits = len(matched_terms)
    search_success_rate = len(nonempty) / len(POSITIVE_KEYWORDS)
    keyword_hit_rate = hits / len(POSITIVE_KEYWORDS)
    all_positive_empty = len(results) == len(POSITIVE_KEYWORDS) and all(
        result.get("ok") and not result["items"] for _, _, result in results
    )
    search_disabled = unsupported or all_positive_empty
    negative_items = (
        [item for item in negative.get("items", []) if isinstance(item, dict)]
        if negative and negative.get("ok")
        else []
    )
    ignores_keyword = len(negative_items) >= 5
    all_probe_errors = not positive_responses
    average_latency = (
        sum(latencies) / len(latencies)
        if latencies
        else None
    )
    if ignores_keyword:
        reason = "ignores_keyword"
    elif search_disabled:
        reason = "search_disabled"
    elif adult_evidence_a and adult_evidence_b:
        reason = "adult_content"
    elif hits == 0 or all_probe_errors:
        reason = "hard_failure"
    else:
        reason = ""
    return {
        "reason": reason,
        "search_success_rate": search_success_rate,
        "keyword_hit_rate": keyword_hit_rate,
        "matched_keywords": matched_terms,
        "positive_nonempty": len(nonempty),
        "positive_total": len(POSITIVE_KEYWORDS),
        "negative_result_count": len(negative_items),
        "unsupported_message": unsupported,
        "adult_evidence": {
            "marked_item_ratio": round(adult_prevalence, 4),
            "adult_only_keyword_count": adult_only_terms,
            "dual_evidence": adult_evidence_a and adult_evidence_b,
        },
        "latency_ms": round(average_latency) if average_latency is not None else None,
        "request_latency_ms": latencies,
        "error_count": sum(not result.get("ok") for _, _, result in results),
        "hit_count": len(matched_items),
    }


def _worst_case_started(site_count, concurrency=6, request_timeout=3, budget=15):
    # 最坏情况：每个接口都吃满单接口超时，worker 流式领取，按开始时刻是否仍在预算内计发起数
    return min(
        site_count,
        sum(
            1
            for index in range(site_count)
            if (index // concurrency) * request_timeout < budget
        ),
    )


def simulate_client_dispatch(
    site_count,
    concurrency=6,
    request_timeout=3,
    budget=SCHEDULER_BUDGET_SECONDS,
    first_round_sites=SCHEDULER_FIRST_ROUND_SITES,
    tail_max_sites=SCHEDULER_TAIL_MAX_SITES,
    tail_budget=SCHEDULER_TAIL_BUDGET_SECONDS,
):
    # 客户端两阶段调度最坏模型：首轮最多 40 站 / 15 秒预算，超出部分进入尾部覆盖波，
    # 最多再补 25 站 / 8 秒预算；两段均 6 并发、单接口 3 秒超时，仅作分段预算校验与报告展示。
    first_total = min(site_count, first_round_sites)
    tail_total = min(max(site_count - first_total, 0), tail_max_sites)
    first_started = _worst_case_started(first_total, concurrency, request_timeout, budget)
    tail_started = _worst_case_started(tail_total, concurrency, request_timeout, tail_budget)
    return {
        "total": site_count,
        "started": first_started + tail_started,
        "first_round": {"total": first_total, "started": first_started, "budget": budget},
        "tail": {"total": tail_total, "started": tail_started, "budget": tail_budget},
    }


def _estimate_pool_started(items, concurrency=6, request_timeout_ms=3000, budget_ms=15000):
    # 单阶段实测延迟估算：6 个 worker 流式领取，实测延迟向上取整到 0.5s 并封顶单接口预算
    costs = [
        min(request_timeout_ms, max(200, int(((item.get("latency_ms") or request_timeout_ms) + 499) // 500) * 500))
        for item in items
    ]
    workers = [0] * concurrency
    started = 0
    for cost in costs:
        worker = workers.index(min(workers))
        finish_at = workers[worker] + cost
        if finish_at > budget_ms:
            break
        workers[worker] = finish_at
        started += 1
    return started


def estimate_dispatchable(
    items,
    concurrency=6,
    request_timeout_ms=3000,
    budget_ms=15000,
    first_round_sites=SCHEDULER_FIRST_ROUND_SITES,
    tail_max_sites=SCHEDULER_TAIL_MAX_SITES,
    tail_budget_ms=SCHEDULER_TAIL_BUDGET_SECONDS * 1000,
):
    # 基于「实测延迟」的两阶段调度估算：首轮取前 40 站按 15 秒预算估算，
    # 尾部覆盖波仅对超出首轮的后续最多 25 站按独立 8 秒预算估算。
    first_items = items[:first_round_sites]
    tail_items = items[first_round_sites:first_round_sites + tail_max_sites]
    first_started = _estimate_pool_started(
        first_items, concurrency, request_timeout_ms, budget_ms
    )
    tail_started = _estimate_pool_started(
        tail_items, concurrency, request_timeout_ms, tail_budget_ms
    )
    return first_started + tail_started


def validate_ranked_order(ranked):
    for item in ranked:
        if (
            not isinstance(item.get("score"), (int, float))
            or not isinstance(item.get("latency_ms"), (int, float))
            or not isinstance(item.get("source_index"), int)
        ):
            raise ValueError("ranked interface is missing measured score data")
    keys = [(-item["score"], item["source_index"]) for item in ranked]
    if keys != sorted(keys):
        raise ValueError("ranked interfaces are not ordered by measured search score")


def _observation_history(value):
    if not isinstance(value, dict):
        return {"observations": {}, "streak_days": {}}
    observations = value.get("observations", {})
    if not isinstance(observations, dict):
        raise ValueError("mytv health observations must be an object")
    return {"observations": observations, "streak_days": value.get("streak_days", {})}


def validate_health(value):
    history = _observation_history(value)
    if not isinstance(history["streak_days"], dict):
        raise ValueError("mytv health streak_days must be an object")
    for api, entries in history["observations"].items():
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
    if any(
        not isinstance(streak, int) or isinstance(streak, bool) or streak < 0
        for streak in history["streak_days"].values()
    ):
        raise ValueError("mytv health contains an invalid unavailable streak")


def _cst_iso(value):
    """按仓库统一时区规范，将时间戳序列化为北京时间（UTC+8）。"""
    return value.astimezone(CST_TZ).isoformat()


def _append_observation(history, api, checked_at, success, latency_ms):
    entry = {
        "checked_at": _cst_iso(checked_at),
        "success": bool(success),
        "latency_ms": int(latency_ms) if success else 0,
    }
    entries = history["observations"].setdefault(api, [])
    if entry not in entries:
        entries.append(entry)


def _prune_and_materialize_health(history, now):
    cutoff = now - timedelta(days=14)
    observations = {}
    streak_days = {}
    for api, entries in history["observations"].items():
        kept = []
        daily = {}
        for entry in entries:
            checked_at = _parse_timestamp(entry.get("checked_at"))
            if checked_at is None or checked_at < cutoff or checked_at > now:
                continue
            kept.append(dict(entry, checked_at=_cst_iso(checked_at)))
            day = checked_at.date()
            daily.setdefault(day, []).append(entry)
        if not kept:
            continue
        observations[api] = sorted(kept, key=lambda entry: entry["checked_at"])
        streak = 0
        day = now.date()
        while day >= cutoff.date():
            day_entries = daily.get(day)
            if not day_entries or any(entry["success"] for entry in day_entries):
                break
            streak += 1
            day -= timedelta(days=1)
        streak_days[api] = streak
    return {"observations": observations, "streak_days": streak_days}


def validate_mytv_config(payload):
    if not isinstance(payload, dict) or set(payload) != {"lives", "sites"}:
        raise ValueError("mytv.json must contain only lives and sites")
    lives = payload["lives"]
    if (
        not isinstance(lives, list)
        or not lives
        or lives[0] != LIVE_URL
        or not all(isinstance(u, str) and normalize_api_url(u) == u for u in lives)
    ):
        raise ValueError("mytv.json lives must be a non-empty list starting with the configured live playlist URL")
    sites = payload["sites"]
    if not isinstance(sites, list) or not MIN_SITES <= len(sites) <= MAX_SITES:
        raise ValueError(f"mytv.json must contain {MIN_SITES}-{MAX_SITES} sites")
    seen_apis = set()
    for site in sites:
        if not isinstance(site, dict) or not set(site).issubset(
            {"key", "name", "type", "api", "searchable", "ext",
             "latency", "health_score", "unavailable_days"}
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
        if "latency" in site and (
            isinstance(site["latency"], bool)
            or not isinstance(site["latency"], int)
            or site["latency"] < 0
        ):
            raise ValueError("mytv.json site latency must be a non-negative integer")
        if "health_score" in site and (
            isinstance(site["health_score"], bool)
            or not isinstance(site["health_score"], (int, float))
        ):
            raise ValueError("mytv.json site health_score must be a number")
        if "unavailable_days" in site and (
            isinstance(site["unavailable_days"], bool)
            or not isinstance(site["unavailable_days"], int)
            or site["unavailable_days"] < 0
        ):
            raise ValueError("mytv.json site unavailable_days must be a non-negative integer")
        api = normalize_api_url(site["api"])
        if not api or api != site["api"] or api in seen_apis:
            raise ValueError("mytv.json contains an invalid, unnormalized, or duplicate API")
        seen_apis.add(api)


def validate_report(report):
    if (
        not isinstance(report, dict)
        or not isinstance(report.get("sites"), list)
        or not isinstance(report.get("exclusion_counts"), dict)
        or not isinstance(report.get("summary"), dict)
    ):
        raise ValueError("mytv report has an invalid shape")


def validate_summary(summary):
    if (
        not isinstance(summary, dict)
        or not isinstance(summary.get("updated_at"), str)
        or not isinstance(summary.get("site_count"), int)
        or isinstance(summary.get("site_count"), bool)
        or not isinstance(summary.get("live_url_count"), int)
        or isinstance(summary.get("live_url_count"), bool)
        or not isinstance(summary.get("sites"), list)
    ):
        raise ValueError("mytv summary has an invalid shape")
    for site in summary["sites"]:
        if not isinstance(site, dict) or not isinstance(site.get("name"), str) or not isinstance(site.get("api"), str):
            raise ValueError("mytv summary contains an invalid site entry")


def _build_summary(payload, health, keyword_hit_rate, now):
    # 极简健康摘要：面向「消费端 / 维护者」的可读性速览，只有几百字节，
    # 供 App 未来在设置页展示源健康度，或用于判断是否需要刷新缓存。
    sites = []
    for site in payload["sites"]:
        api = site["api"]
        sites.append(
            {
                "name": site["name"],
                "api": api,
                # 连续不可用天数：0 表示最近可用，>=3 说明已被剔除（此处仅对入选站保留 0）
                "unavailable_streak_days": health.get("streak_days", {}).get(api, 0),
            }
        )
    return {
        "updated_at": _cst_iso(now),
        "site_count": len(sites),
        "live_url_count": len(payload["lives"]),
        "keyword_hit_rate": round(keyword_hit_rate, 4),
        "sites": sites,
    }


def _render_json(payload, validator, max_bytes=None):
    validator(payload)
    rendered = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if max_bytes is not None and len(rendered) > max_bytes:
        raise ValueError(f"JSON output is {len(rendered)} bytes; maximum is {max_bytes}")
    return rendered


def _atomic_write_outputs(entries):
    staged = []
    backups = {}
    replaced = []
    try:
        for path, rendered, validator in entries:
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(prefix=".mytv-", dir=parent)
            staged.append((path, temp_path))
            with os.fdopen(fd, "wb") as stream:
                stream.write(rendered)
                stream.flush()
                os.fsync(stream.fileno())
            with open(temp_path, "rb") as stream:
                parsed = json.loads(stream.read().decode("utf-8"))
            validator(parsed)
            if os.path.exists(path):
                with open(path, "rb") as stream:
                    backups[path] = stream.read()
            else:
                backups[path] = None

        for path, temp_path in staged:
            with open(temp_path, "rb") as stream:
                staged_contents = stream.read()
            if os.path.exists(path):
                with open(path, "rb") as stream:
                    if stream.read() == staged_contents:
                        continue
            os.replace(temp_path, path)
            replaced.append(path)
    except Exception:
        for path in reversed(replaced):
            previous = backups[path]
            if previous is None:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            else:
                restore_fd, restore_path = tempfile.mkstemp(prefix=".mytv-restore-", dir=os.path.dirname(os.path.abspath(path)))
                with os.fdopen(restore_fd, "wb") as stream:
                    stream.write(previous)
                os.replace(restore_path, path)
        raise
    finally:
        for _, temp_path in staged:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass


def _make_site(candidate, streak=0):
    key = candidate["key"]
    if not key or key.lower().startswith("csp_"):
        key = re.sub(r"[^A-Za-z0-9_-]+", "_", urllib.parse.urlsplit(candidate["api"]).netloc).strip("_")
    site = {
        "key": key,
        "name": candidate["name"],
        "type": 1,
        "api": candidate["api"],
        "searchable": 1,
    }
    if candidate["ext"]:
        site["ext"] = candidate["ext"]
    # 富数据下发：消费端据此做初始排序与初始健康分，避免每次从零测速踩坑。
    # latency 仅在实测值存在时下发；health_score 始终下发；unavailable_days 仅在非 0 时下发
    latency_ms = candidate.get("latency_ms")
    if latency_ms is not None:
        site["latency"] = int(latency_ms)
    site["health_score"] = round(float(candidate.get("health_score") or 0), 2)
    if streak:
        site["unavailable_days"] = int(streak)
    return site


def _report_entry(candidate, decision, reason, probe=None, score=None, streak=0):
    return {
        "api": candidate["api"],
        "name": candidate["name"],
        "fingerprint": candidate["fingerprint"],
        "decision": decision,
        "exclusion_reason": reason,
        "score": round(score, 6) if score is not None else None,
        "search": probe,
        "unavailable_streak_days": streak,
    }


def generate_mytv_config(
    registry_path=REGISTRY_PATH,
    tvbox_path=TVBOX_PATH,
    output_path=OUTPUT_PATH,
    report_path=REPORT_PATH,
    health_path=HEALTH_PATH,
    summary_path=SUMMARY_PATH,
    now=None,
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
    candidates, excluded = collect_candidates(registry, tvbox, now)
    if not candidates:
        raise ValueError("no eligible HTTP(S) CMS JSON APIs were found")

    if os.path.exists(health_path):
        with open(health_path, "r", encoding="utf-8") as stream:
            history = _observation_history(json.load(stream))
    else:
        history = _observation_history({})

    def probe(candidate):
        try:
            result = _probe_candidate(candidate)
        except Exception as exc:
            result = {
                "reason": "hard_failure",
                "search_success_rate": 0.0,
                "keyword_hit_rate": 0.0,
                "matched_keywords": [],
                "positive_nonempty": 0,
                "positive_total": len(POSITIVE_KEYWORDS),
                "negative_result_count": 0,
                "unsupported_message": False,
                "adult_evidence": {"dual_evidence": False},
                "latency_ms": None,
                "request_latency_ms": [],
                "error_count": len(POSITIVE_KEYWORDS) + 1,
                "error": type(exc).__name__,
            }
        return candidate, result

    with ThreadPoolExecutor(max_workers=max(1, min(int(workers), MAX_WORKERS))) as executor:
        probed = list(executor.map(probe, candidates))

    ranked = []
    report_sites = [
        {
            "api": item.get("api", ""),
            "name": item.get("name", ""),
            "fingerprint": "",
            "decision": "excluded",
            "exclusion_reason": item["reason"],
            "duplicate_of": item.get("duplicate_of", ""),
            "score": None,
            "search": None,
            "unavailable_streak_days": 0,
        }
        for item in excluded
    ]
    for candidate, result in probed:
        success = not result["reason"]
        _append_observation(
            history,
            candidate["api"],
            now,
            success,
            result["latency_ms"] or 0,
        )
        entry = _report_entry(
            candidate,
            "excluded" if result["reason"] else "pending",
            result["reason"],
            result,
        )
        report_sites.append(entry)
        if result["reason"] or result["latency_ms"] is None:
            continue
        # 客户端单接口只有 5 秒预算，均值延迟超门槛的接口必然先超时再空耗并发，单列一类排除
        if result["latency_ms"] > MAX_AVG_LATENCY_MS:
            entry["decision"] = "excluded"
            entry["exclusion_reason"] = "high_latency"
            excluded.append({"api": candidate["api"], "reason": "high_latency"})
            continue
        # 排序权重理由：成功率(0.50)决定能不能出结果，命中数占比(0.30)决定一次搜索能拼出几条线路，
        # 延迟得分(0.20)仅影响抢占 15 秒预算的快慢；无探测数据的接口一律排最后，禁止按字母兜底排序。
        score = (
            0.50 * result["search_success_rate"]
            + 0.30 * result["keyword_hit_rate"]
            + 0.20 * (1 - min(result["latency_ms"], 3000) / 3000)
        )
        ranked.append(
            {
                "score": score,
                "latency_ms": result["latency_ms"],
                "source_index": candidate["source_index"],
                "candidate": candidate,
                "probe": result,
            }
        )
    ranked.sort(key=lambda item: (-item["score"], item["source_index"]))
    validate_ranked_order(ranked)

    health = _prune_and_materialize_health(history, now)
    for report_item in report_sites:
        streak = health["streak_days"].get(report_item["api"], 0)
        report_item["unavailable_streak_days"] = streak
        if report_item["decision"] == "pending" and streak >= 3:
            report_item["decision"] = "excluded"
            report_item["exclusion_reason"] = "hard_failure"
    # 连续 3 天不可用的接口直接剔除，不进入候选队列；后续探测恢复后可自动回归
    qualified = []
    for item in ranked:
        streak = health["streak_days"].get(item["candidate"]["api"], 0)
        if streak >= 3:
            excluded.append({"api": item["candidate"]["api"], "reason": "hard_failure"})
            continue
        qualified.append(item)

    # 站点数确定：用「实测延迟」按客户端两阶段模型（首轮 40 站/15s + 尾部 25 站/8s）估算
    # 可发起的接口数；最坏情况仅作分段预算校验与报告展示，不再反向裁剪站点数。
    schedule_count = min(len(qualified), MAX_SITES, estimate_dispatchable(qualified))
    selected = qualified[:schedule_count]
    report_by_api = {
        item["api"]: item
        for item in report_sites
        if item.get("api")
    }
    for item in selected:
        report_item = report_by_api[item["candidate"]["api"]]
        report_item.update(
            {
                "decision": "retained",
                "exclusion_reason": "",
                "score": round(item["score"], 6),
                "search": item["probe"],
                "unavailable_streak_days": health["streak_days"].get(item["candidate"]["api"], 0),
            }
        )
    for item in qualified[schedule_count:]:
        report_item = report_by_api[item["candidate"]["api"]]
        report_item.update(
            {
                "decision": "excluded",
                "exclusion_reason": "client_budget",
                "score": round(item["score"], 6),
                "search": item["probe"],
            }
        )
        excluded.append({"api": item["candidate"]["api"], "reason": "client_budget"})
    for candidate, result in probed:
        if result["reason"]:
            excluded.append({"api": candidate["api"], "reason": result["reason"]})
    if len(selected) < MIN_SITES:
        raise ValueError(
            f"only {len(selected)} distinct searchable libraries passed; at least {MIN_SITES} required"
        )
    sites = [
        _make_site(
            item["candidate"],
            streak=health["streak_days"].get(item["candidate"]["api"], 0),
        )
        for item in selected
    ]
    used_keys = set()
    for index, site in enumerate(sites, 1):
        if site["key"] in used_keys:
            site["key"] = f"{site['key']}_{hashlib.sha1(site['api'].encode('utf-8')).hexdigest()[:8]}"
            if site["key"] in used_keys:
                site["key"] = f"{site['key']}_{index}"
        used_keys.add(site["key"])

    payload = {"lives": _build_live_urls(), "sites": sites}
    rendered_config = _render_json(payload, validate_mytv_config, MAX_OUTPUT_BYTES)
    counts = {
        reason: sum(item["reason"] == reason for item in excluded)
        for reason in (
            "hard_failure",
            "search_disabled",
            "ignores_keyword",
            "adult_content",
            "adult_brand_name",
            "high_latency",
            "duplicate_record",
            "duplicate_library",
            "client_budget",
            "candidate_limit",
        )
    }
    report = {
        "generated_at": _cst_iso(now),
        "summary": {
            "eligible_after_dedup": len(candidates),
            "probed": len(probed),
            "retained": len(sites),
            "client_schedule": simulate_client_dispatch(len(sites)),
            "keyword_hit_rate": round(
                sum(item["probe"]["keyword_hit_rate"] for item in selected) / len(selected), 4
            ),
            "pinyin_initials": {
                "measured": False,
                "prior_observation": "0/40 (user-provided)",
                "used_as_filter": False,
            },
        },
        "exclusion_counts": counts,
        "sites": report_sites,
    }
    rendered_report = _render_json(report, validate_report)
    summary = _build_summary(
        payload,
        health,
        round(
            sum(item["probe"]["keyword_hit_rate"] for item in selected) / len(selected), 4
        ),
        now,
    )
    rendered_summary = _render_json(summary, validate_summary)
    _atomic_write_outputs(
        [
            (output_path, rendered_config, validate_mytv_config),
            (report_path, rendered_report, validate_report),
            (health_path, _render_json(health, validate_health), validate_health),
            (summary_path, rendered_summary, validate_summary),
        ]
    )
    print(f"Generated {output_path}: {len(sites)} keyword-verified libraries")
    print(f"Generated {report_path}: {len(report_sites)} probed or excluded records")
    print(f"Generated {summary_path}: {summary['site_count']} sites health summary")
    write_mytv_actions_summary(payload, report, output_path)
    return payload, report


def write_mytv_actions_summary(payload, report, output_path=OUTPUT_PATH):
    """把本轮 mytv.json 实时指标追加到 Actions Summary（与主简报同页，无时序滞后）。"""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    marker = "#### 📱 mytv-android 配置 (`mytv.json`)"
    try:
        with open(summary_path, "r", encoding="utf-8") as stream:
            existing = stream.read()
    except OSError:
        existing = ""
    try:
        sites = payload.get("sites", [])
        lives = payload.get("lives", [])
        report_summary = report.get("summary", {})
        counts = report.get("exclusion_counts", {})
        by_api = {
            item.get("api"): item
            for item in report.get("sites", [])
            if item.get("decision") == "retained"
        }
        schedule = report_summary.get("client_schedule", {})
        first_round = schedule.get("first_round") if isinstance(schedule.get("first_round"), dict) else {}
        tail = schedule.get("tail") if isinstance(schedule.get("tail"), dict) else {}
        first_total = first_round.get(
            "total", min(len(sites), SCHEDULER_FIRST_ROUND_SITES)
        )
        tail_total = tail.get(
            "total",
            max(
                min(len(sites), SCHEDULER_FIRST_ROUND_SITES + SCHEDULER_TAIL_MAX_SITES)
                - SCHEDULER_FIRST_ROUND_SITES,
                0,
            ),
        )
        try:
            size_bytes = os.path.getsize(output_path)
        except OSError:
            size_bytes = 0
        lines = [
            "",
            "#### 📱 mytv-android 配置 (`mytv.json`)",
            "",
            "| 指标 | 数值 |",
            "| :--- | :--- |",
            f"| 保留站点 | **{len(sites)}** 个（8~{MAX_SITES} 门禁，{size_bytes} B / {MAX_OUTPUT_BYTES} B） |",
            f"| 直播镜像 | **{len(lives)}** 条（自有域名 + GitHub raw 灾备） |",
            f"| 关键词命中率 | **{report_summary.get('keyword_hit_rate', 0):.2%}**（保留站均值） |",
            f"| 客户端调度模拟 | 首轮 {first_total} 站/{SCHEDULER_BUDGET_SECONDS}s + 尾部 {tail_total} 站/{SCHEDULER_TAIL_BUDGET_SECONDS}s（6 并发 / 3s 单接口），最坏发起 **{schedule.get('started', 0)}/{schedule.get('total', len(sites))}** |",
            f"| 候选池 | 去重后 {report_summary.get('eligible_after_dedup', 0)} → 探测 {report_summary.get('probed', 0)} → 保留 {report_summary.get('retained', len(sites))} |",
            "",
            "| 优先级 | 站点 | 平均延迟 | 关键词命中 | 评分 | 连续不可用 |",
            "| ---: | :--- | ---: | ---: | ---: | ---: |",
        ]
        for index, site in enumerate(sites, 1):
            info = by_api.get(site.get("api"), {})
            search = info.get("search", {})
            latency = search.get("latency_ms")
            hit_rate = search.get("keyword_hit_rate")
            score = info.get("score")
            streak = info.get("unavailable_streak_days", 0)
            latency_text = f"{latency} ms" if latency is not None else "-"
            hit_text = f"{hit_rate:.0%}" if hit_rate is not None else "-"
            score_text = f"{score:.3f}" if score is not None else "-"
            lines.append(
                f"| {index} | {site.get('name', '')} | {latency_text} | {hit_text} | {score_text} | {streak} 天 |"
            )
        reason_labels = (
            ("hard_failure", "硬失败"),
            ("search_disabled", "不支持搜索"),
            ("ignores_keyword", "无视关键词"),
            ("adult_content", "成人内容"),
            ("adult_brand_name", "成人站名"),
            ("high_latency", "高延迟"),
            ("duplicate_record", "重复记录"),
            ("duplicate_library", "重复片库"),
            ("client_budget", "客户端预算"),
            ("candidate_limit", "候选上限"),
        )
        excluded_text = "、".join(
            f"{label} {counts[key]}" for key, label in reason_labels if counts.get(key)
        )
        lines += ["", "#### 🚫 mytv 排除统计", excluded_text or "无", ""]
        section = "\n".join(lines)
        # 幂等保护：同标题段落已存在时用本轮实时数据替换，避免重复追加或旧数据占先
        if marker in existing:
            start = existing.index(marker)
            end = len(existing)
            for heading in ("\n## ", "\n### "):
                pos = existing.find(heading, start + len(marker))
                if pos != -1 and pos < end:
                    end = pos
            with open(summary_path, "w", encoding="utf-8") as stream:
                stream.write(existing[:start] + section + existing[end:])
        else:
            with open(summary_path, "a", encoding="utf-8") as stream:
                stream.write(section)
    except Exception as exc:
        print(f"写入 mytv Actions Summary 失败: {exc}")


def main():
    try:
        generate_mytv_config()
    except Exception as exc:
        print(f"mytv generation failed; previous mytv.json and mytv_report.json were preserved: {exc}")
        raise


if __name__ == "__main__":
    main()
