import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

# 全库统一时区：所有产物内嵌时间戳一律使用北京时间（UTC+8），消除 UTC/CST 混用
CST_TZ = timezone(timedelta(hours=8))

# 源延迟字段的默认占位值（毫秒）。严禁用假延迟参与排序，未知时应返回 None 而非默认值
SRC_LATENCY_DEFAULT_MS = 500

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
}
OKHTTP_HEADERS = {"User-Agent": "okhttp/4.12.0", "Accept": "application/json,text/plain,*/*"}

CACHE_ALIAS_MAP = {
    "feimao": "fm",
    "laoliubei": "llb",
    "moyu": "my",
    "wangerxiao": "wex",
    "xiaoma": "xm",
}

DEFAULT_DEAD_OR_JUNK_WORDS = (
    "购物", "演示", "测试站", "公告", "免责", "说明", "使用须知", "公众号",
    "防失联", "备用网址", "推送", "本地", "请勿相信", "验证码", "口令",
    "验证", "解锁", "扫码", "广告", "赌博", "博彩", "澳门", "威尼斯", "彩票", "棋牌",
    "接口失效", "已失效", "失效", "维护中", "暂停服务", "已停用", "下线",
)

PRIVATE_IP_PORT_RE = re.compile(
    r"^https?://(?:\d{1,3}\.){3}\d{1,3}:\d{2,5}(?:/|$)",
    re.IGNORECASE,
)

WOGG_LIKE_KEYWORDS = ("玩偶", "wogg", "mogg", "木偶")

SOURCE_ERROR_LABELS = {
    "access_denied": "访问被拒绝",
    "duplicate_config": "与已有配置重复",
    "invalid_config": "配置结构无效",
    "invalid_playlist": "播放列表无效",
    "invalid_response": "响应结构无效",
    "not_found": "资源不存在",
    "rate_limited": "触发访问限流",
    "request_error": "网络请求异常",
    "server_error": "上游服务器错误",
    "timeout": "请求超时",
    "tls_certificate": "TLS 证书校验失败",
}


def beijing_now() -> datetime:
    """返回当前北京时间（UTC+8）的 aware datetime 对象。全库统一时间基准。"""
    return datetime.now(CST_TZ)


def cst_now_str() -> str:
    """返回当前北京时间的 ISO 字符串，形如 2026-12-27T10:40:21+08:00。"""
    return beijing_now().strftime("%Y-%m-%dT%H:%M:%S+08:00")


def to_beijing_str(value) -> str:
    """把任意时间值（datetime / ISO 字符串）规范化为北京时间 ISO 字符串。"""
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST_TZ)
        return dt.astimezone(CST_TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    if not value:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST_TZ)
        return dt.astimezone(CST_TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    except (TypeError, ValueError):
        return ""


def site_latency_ms(record) -> float | None:
    """统一从来源记录中提取延迟（毫秒）。

    依次尝试 _seg_ttfb_ms / _latency / _src_latency / latency 字段，
    再从名称中的 `(1234ms)` 标记正则提取。未知时返回 None（严禁赋予默认值参与排序）。
    """
    for field in ("_seg_ttfb_ms", "_latency", "_src_latency", "latency"):
        value = record.get(field) if isinstance(record, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if 0 < value < 9000:
                return float(value)
    match = re.search(r"\((\d{1,4})\s*ms\)", str(record.get("name", "")))
    return float(match.group(1)) if match else None


def canonical_cache_id(sid: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(sid or "").strip()).lower()
    return CACHE_ALIAS_MAP.get(clean, clean or "src")


def source_host(url):
    """提取来源地址的主机名，去掉协议、端口和路径。"""
    raw = str(url or "").strip()
    if "://" not in raw:
        raw = "//" + raw
    try:
        return (urllib.parse.urlsplit(raw).hostname or "").lower()
    except ValueError:
        return ""


def source_provider(value):
    """根据主机名或来源地址返回稳定的平台标签。"""
    raw = str(value or "").strip()
    host = source_host(raw)
    aliases = {
        "github": "GitHub",
        "github.com": "GitHub",
        "raw.githubusercontent.com": "GitHub",
        "gitlab": "GitLab",
        "gitlab.com": "GitLab",
        "gitee": "Gitee",
        "gitee.com": "Gitee",
        "gitea": "Gitea",
        "gitea.com": "Gitea",
        "jihulab": "JiHuLab",
        "jihulab.com": "JiHuLab",
        "cms api 域名": "CMS API 域名",
    }
    return aliases.get(host, aliases.get(raw.lower(), host or raw or "未知来源"))


def source_tracking_metadata(url, discovered_at="", provider=""):
    """为新来源建立可持续更新的生命周期字段。"""
    return {
        "discovery_provider": provider or source_host(url),
        "discovered_at": discovered_at,
        "last_checked_at": "",
        "last_result": "unverified",
        "last_error_category": "",
        "lifecycle_state": "candidate",
        "check_count": 0,
        "success_streak": 0,
    }


def ensure_source_tracking(source, source_type=""):
    """为旧注册表记录补充生命周期默认值，不伪造其历史发现时间。"""
    url = source.get("url") or source.get("api") or ""
    if source.get("origin") == "discovered" and not source.get("discovery_provider"):
        source["discovery_provider"] = (
            "CMS API 域名" if source_type == "cms_apis" else source_host(url)
        )
    last_ok = str(source.get("last_ok_at") or "")
    try:
        failures = max(0, int(source.get("fail_streak", 0) or 0))
    except (TypeError, ValueError):
        failures = 0
    source["fail_streak"] = failures
    if not source.get("last_checked_at"):
        source["last_checked_at"] = last_ok
    try:
        source["check_count"] = max(0, int(source.get("check_count", 1 if last_ok else 0) or 0))
        source["success_streak"] = max(
            0, int(source.get("success_streak", 1 if last_ok and failures == 0 else 0) or 0)
        )
    except (TypeError, ValueError):
        source["check_count"] = 1 if last_ok else 0
        source["success_streak"] = 1 if last_ok and failures == 0 else 0
    if source.get("last_result") not in ("valid", "cached", "invalid", "unavailable", "unverified"):
        source["last_result"] = (
            "valid" if last_ok and failures == 0 else ("unavailable" if failures else "unverified")
        )
    if source.get("lifecycle_state") not in ("active", "degraded", "stale", "candidate", "retired"):
        source["lifecycle_state"] = (
            "active" if last_ok and failures == 0 else ("degraded" if last_ok else "candidate")
        )
    if not isinstance(source.get("last_error_category"), str):
        source["last_error_category"] = ""
    return source


def classify_source_error(error):
    """把网络异常归类为稳定代码，避免将原始异常内容写入注册表。"""
    code = getattr(error, "code", None)
    if code in (401, 403):
        return "access_denied"
    if code == 404 or code == 410:
        return "not_found"
    if code == 429:
        return "rate_limited"
    if isinstance(code, int) and code >= 500:
        return "server_error"
    message = str(error or "").lower()
    if "certificate_verify_failed" in message or "certificate" in message and "verify" in message:
        return "tls_certificate"
    if "timed out" in message or "timeout" in message:
        return "timeout"
    if "429" in message or "too many requests" in message:
        return "rate_limited"
    if "404" in message or "410" in message:
        return "not_found"
    return "request_error"


def record_source_check(source, checked_at, result, error_category="", valid_items=None):
    """更新来源检查计数、最近结果及生命周期状态。"""
    ensure_source_tracking(source)
    source["check_count"] = int(source.get("check_count", 0) or 0) + 1
    source["last_checked_at"] = checked_at
    source["last_result"] = result
    if valid_items is not None:
        source["valid_items"] = int(valid_items)

    if result == "valid":
        source["last_ok_at"] = checked_at
        source["success_streak"] = int(source.get("success_streak", 0) or 0) + 1
        source["last_error_category"] = ""
        source["lifecycle_state"] = "active"
    elif result == "cached":
        source["success_streak"] = 0
        source["last_error_category"] = error_category or source.get("last_error_category", "")
        source["lifecycle_state"] = "stale" if source.get("last_ok_at") else "candidate"
    else:
        source["success_streak"] = 0
        source["last_error_category"] = error_category
        source["lifecycle_state"] = "degraded" if source.get("last_ok_at") else "candidate"
    return source


def archive_source_record(registry, source_type, source, retired_at, reason, max_entries=300):
    """将退役来源写入有上限的审计历史，并避免重复记录同一来源。"""
    history = registry.get("retired_sources")
    if not isinstance(history, list):
        history = []
    history = [item for item in history if isinstance(item, dict)]
    identity = str(source.get("url") or source.get("api") or "").rstrip("/")
    if not identity:
        return
    history = [
        item
        for item in history
        if not (
            item.get("source_type") == source_type
            and str(item.get("url") or item.get("api") or "").rstrip("/") == identity
        )
    ]
    archived = dict(source)
    archived.update(
        {
            "source_type": source_type,
            "lifecycle_state": "retired",
            "retired_at": retired_at,
            "retirement_reason": reason,
        }
    )
    limit = max(0, int(max_entries))
    registry["retired_sources"] = (history + [archived])[-limit:] if limit else []


def summarize_provider_health(registry):
    """汇总当前及近期退役的自动发现来源健康度。"""
    stats = {}

    def get_stats(provider):
        return stats.setdefault(
            provider,
            {
                "registered": 0,
                "active": 0,
                "degraded": 0,
                "stale": 0,
                "candidate": 0,
                "retired": 0,
                "live": 0,
                "vod": 0,
                "cms": 0,
                "errors": {},
            },
        )

    buckets = (
        ("live_sources", "live"),
        ("vod_sources", "vod"),
        ("cms_apis", "cms"),
    )
    for bucket, kind in buckets:
        for source in registry.get(bucket, []):
            if not isinstance(source, dict):
                continue
            if source.get("origin") != "discovered":
                continue
            ensure_source_tracking(source, bucket)
            provider = source_provider(source.get("discovery_provider") or source.get("url") or source.get("api"))
            item = get_stats(provider)
            item["registered"] += 1
            item[kind] += 1
            state = source.get("lifecycle_state")
            if state not in ("active", "degraded", "stale", "candidate"):
                ensure_source_tracking(source)
                state = source["lifecycle_state"]
            item[state] += 1
            error = source.get("last_error_category")
            if error:
                item["errors"][error] = item["errors"].get(error, 0) + 1

    for source in registry.get("retired_sources", []):
        if not isinstance(source, dict):
            continue
        if source.get("origin") != "discovered":
            continue
        provider = source_provider(source.get("discovery_provider") or source.get("url") or source.get("api"))
        get_stats(provider)["retired"] += 1

    for item in stats.values():
        item["seen"] = item["registered"] + item["retired"]
        item["active_rate"] = (
            round(item["active"] / item["registered"], 3) if item["registered"] else 0
        )
    return stats


def record_provider_health_snapshot(registry, timestamp, settings):
    """保存限长的平台健康快照，并在有效来源明显下降时返回告警。"""
    reg_settings = settings.get("registry", {})
    history = registry.get("provider_health_history")
    if not isinstance(history, list):
        history = []
    history = [
        item
        for item in history
        if isinstance(item, dict) and isinstance(item.get("providers"), dict)
    ]
    current = summarize_provider_health(registry)
    previous = history[-1].get("providers", {}) if history else {}
    alerts = []
    min_drop_count = max(1, int(reg_settings.get("provider_active_drop_alert_min", 3)))
    drop_ratio = min(1.0, max(0.0, float(reg_settings.get("provider_active_drop_threshold", 0.5))))
    min_sources = max(1, int(reg_settings.get("provider_health_min_sources_for_alert", 5)))
    min_rate = min(1.0, max(0.0, float(reg_settings.get("provider_health_min_active_rate", 0.25))))

    for provider in sorted(set(previous) | set(current)):
        old_stats = previous.get(provider, {})
        if not isinstance(old_stats, dict):
            old_stats = {}
        try:
            old_active = max(0, int(old_stats.get("active", 0) or 0))
        except (TypeError, ValueError):
            old_active = 0
        item = current.get(provider, {})
        active = int(item.get("active", 0))
        registered = int(item.get("registered", 0))
        if old_active >= min_drop_count and active <= old_active * drop_ratio:
            alerts.append(f"{provider} 有效来源从 {old_active} 个降至 {active} 个。")
        if registered >= min_sources and item.get("active_rate", 0) < min_rate:
            alerts.append(
                f"{provider} 有效率仅 {item['active_rate']:.0%}（{active}/{registered}）。"
            )

    limit = max(1, int(reg_settings.get("provider_health_history_limit", 30)))
    history.append({"timestamp": timestamp, "providers": current})

    # 按天去重：同一天内的多次快照只保留最新一条（一天内多轮巡检的 provider 健康度
    # 变化不大，冗余高）。这样 limit 条快照能覆盖约 limit 天而非 limit/巡检次数 天，
    # 在不丢趋势信息的前提下显著控制 source_registry.json 体积。
    deduped = []
    last_day = None
    for item in history:
        day = str(item.get("timestamp", ""))[:10]
        if day == last_day:
            deduped[-1] = item  # 同一天，用最新状态覆盖
        else:
            deduped.append(item)
            last_day = day
    registry["provider_health_history"] = deduped[-limit:]
    return alerts


def load_configs():
    """加载 config/settings.json、seeds.json 与 rules.json，并支持环境变量覆写"""
    with open("config/settings.json", "r", encoding="utf-8") as f:
        settings = json.load(f)
    with open("config/seeds.json", "r", encoding="utf-8") as f:
        seeds = json.load(f)
    with open("config/rules.json", "r", encoding="utf-8") as f:
        rules = json.load(f)

    settings.setdefault("thresholds", {})
    settings.setdefault("editions", {})
    settings.setdefault("pinned", {})
    settings.setdefault("registry", {})
    settings.setdefault("proxy", {})
    settings.setdefault("urls", {})

    if os.environ.get("LITE_MAX_CMS_SITES"):
        settings["editions"]["lite_max_cms_sites"] = int(os.environ["LITE_MAX_CMS_SITES"])
    if os.environ.get("MAX_WORKERS"):
        settings["thresholds"]["max_workers"] = int(os.environ["MAX_WORKERS"])
    return settings, seeds, rules


def append_cache_buster(url: str, version_tag: str) -> str:
    if not url or not version_tag:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}v={version_tag}"


def get_local_spider_md5():
    if not os.path.exists("custom_spider.jar"):
        return ""
    try:
        with open("custom_spider.jar", "rb") as f:
            return hashlib.md5(f.read()).hexdigest()
    except Exception:
        return ""


def sync_spider_jar(upstream_url: str):
    """同步最新 custom_spider.jar 并返回 32 位 MD5"""
    try:
        req = urllib.request.Request(upstream_url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read()
            if len(data) > 100 * 1024 and data[:4] == b"PK\x03\x04":
                with open("custom_spider.jar", "wb") as f:
                    f.write(data)
                md5_hex = hashlib.md5(data).hexdigest()
                print(f"成功同步 custom_spider.jar ({len(data) // 1024} KB, md5={md5_hex[:8]})")
                return md5_hex
    except Exception as e:
        print(f"同步 custom_spider.jar 失败（将沿用仓库已有文件）: {e}")
    return get_local_spider_md5()


def idn_encode(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        if not host:
            return url
        encoded_host = host.encode("idna").decode("ascii")
        netloc = f"{encoded_host}:{parsed.port}" if parsed.port else encoded_host
        return urllib.parse.urlunsplit(
            (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
        )
    except Exception:
        return url


def fetch_url_text(url, timeout=10, prefer_okhttp=False):
    target = idn_encode(url)
    header_chain = [OKHTTP_HEADERS, HEADERS] if prefer_okhttp else [HEADERS, OKHTTP_HEADERS]
    last_err = None
    for idx, hdr in enumerate(header_chain):
        try:
            req = urllib.request.Request(target, headers=hdr)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                if raw.strip():
                    return raw
        except Exception as e:
            last_err = e
            if idx == 0:
                time.sleep(0.15)
    raise last_err if last_err else RuntimeError("空响应")


def clean_json_text(raw_text):
    text = str(raw_text or "").lstrip("\ufeff").strip()
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("//")]
    text = "\n".join(lines)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    text = re.sub(r",\s*([}\]])", r"\1", text)
    return text.strip()


def parse_json_lenient(raw_text):
    cleaned = clean_json_text(raw_text)
    if not cleaned or cleaned[0] not in ("{", "["):
        raise ValueError("非 JSON 响应或空内容")
    try:
        return json.loads(cleaned, strict=False)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder(strict=False)
        obj, _ = decoder.raw_decode(cleaned)
        return obj


def resolve_relative_url(base_url, maybe_rel):
    val = str(maybe_rel or "").strip()
    if not val or val.startswith(("http://", "https://")):
        return val
    parts = val.split(";", 1)
    rel_path = parts[0]
    suffix = f";{parts[1]}" if len(parts) > 1 else ""
    if rel_path.startswith("./") or rel_path.startswith("../") or "/" in rel_path:
        return urllib.parse.urljoin(idn_encode(base_url), rel_path) + suffix
    return val


def run_parallel(func, items, workers=20):
    results = []
    if not items:
        return results

    def _guarded(item):
        try:
            return func(item)
        except Exception as e:
            print(f"并发子任务异常已跳过: {e}")
            return None

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as executor:
        for res in executor.map(_guarded, items):
            if res is not None:
                results.append(res)
    return results


def is_invalid_site_url(val):
    s = str(val or "").strip().lower()
    return any(bad in s for bad in ("127.0.0.1", "localhost", "0.0.0.0", "example.com", "your-domain"))


def sanitize_discovered_url(raw_url: str, dead_proxy_hosts=()) -> str:
    s = str(raw_url or "").strip()
    if not s or any(ch in s for ch in (" ", "](", "[", "]")):
        return ""
    if re.search(r"https?://.+https?://", s, flags=re.IGNORECASE):
        return ""
    if re.search(
        r"[?&](?:url|vurl|src|target|link)=(?:https?://|https?%3a)",
        s,
        flags=re.IGNORECASE,
    ):
        return ""

    u = s.rstrip(").,;\"'`<>")
    if not u.startswith(("http://", "https://")):
        return ""

    m = re.search(
        r"(?:raw\.githubusercontent\.com|gist\.githubusercontent\.com)/(.+)$",
        u,
        flags=re.IGNORECASE,
    )
    if m:
        host_part = (
            "raw.githubusercontent.com"
            if "raw.githubusercontent.com" in u.lower()
            else "gist.githubusercontent.com"
        )
        clean_path = m.group(1).replace("refs/heads/", "")
        u = f"https://{host_part}/{clean_path}"

    if any(h in u.lower() for h in (dead_proxy_hosts or ())):
        return ""
    return u


def is_pan_site(site, pan_keywords, invalid_keywords=DEFAULT_DEAD_OR_JUNK_WORDS):
    if not isinstance(site, dict):
        return False
    name = str(site.get("name", "")).strip().lower()
    if invalid_keywords and any(str(w).strip().lower() in name for w in invalid_keywords if str(w).strip()):
        return False
    text = (
        str(site.get("name", "")) + str(site.get("api", "")) + str(site.get("key", ""))
    ).lower()
    return any(k in text for k in pan_keywords)


def is_adult_or_sensitive_site(site, adult_keywords):
    """仅用于精简版过滤成人/敏感站点，全量版不调用"""
    if not isinstance(site, dict):
        return False
    name = str(site.get("name", "")).strip()
    key = str(site.get("key", "")).strip()
    api = str(site.get("api", "")).strip()
    cats = site.get("_categories") or site.get("categories") or []
    cat_str = " ".join(str(c) for c in cats) if isinstance(cats, list) else str(cats)
    combined = f"{name} {key} {api} {cat_str}".lower()
    return any(k in combined for k in adult_keywords)


def is_junk_or_ad_site(site, junk_keywords):
    """过滤广告/赌博/公告/失效/占位垃圾站（放行自建与常规豆瓣推荐站）"""
    if not isinstance(site, dict):
        return True
    key_low = str(site.get("key", "")).strip().lower()
    api_low = str(site.get("api", "")).strip().lower()
    if key_low in ("hmz_home_hub", "hmz_douban_filter", "douban_rank", "douban", "豆瓣") or api_low == "csp_douban":
        return False
    if site.get("searchable") == 0 and site.get("quickSearch") == 0:
        return True
    name = str(site.get("name", "")).strip()
    ext = (
        str(site.get("ext", "")).strip()
        if isinstance(site.get("ext"), str)
        else json.dumps(site.get("ext", ""), ensure_ascii=False)
    )
    combined = f"{name} {key_low} {api_low}".lower()
    if any(k in combined for k in junk_keywords):
        return True
    if "alist" in combined and any(p in ext.lower() for p in ("alist.example", "127.0.0.1", "你的", "填写")):
        return True
    return False


def sanitize_sites_unified(sites, rules, mode="full"):
    """统一站点准入安检门：集中处理黑名单域名、垃圾广告词、精简版 IP:Port 与玩偶系限流"""
    if not isinstance(sites, list):
        return []
    dead_hosts = {str(h).strip().lower() for h in rules.get("dead_proxy_hosts", []) if str(h).strip()}
    junk_kws = tuple(str(k).strip().lower() for k in rules.get("junk_keywords", []) if str(k).strip()) + DEFAULT_DEAD_OR_JUNK_WORDS
    adult_kws = [str(k).strip().lower() for k in rules.get("lite_only_adult_keywords", []) if str(k).strip()]

    cleaned = []
    wogg_kept = 0
    for s in sites:
        if not isinstance(s, dict):
            continue
        key_str = str(s.get("key", "")).strip().lower()
        name_str = str(s.get("name", "")).strip()
        if key_str in ("hmz_home_hub", "hmz_douban_filter") or name_str.startswith("🔍片库筛选·"):
            cleaned.append(s)
            continue

        if is_junk_or_ad_site(s, junk_kws):
            continue
        if mode == "lite" and is_adult_or_sensitive_site(s, adult_kws):
            continue

        matched_dead = False
        for field in ("api", "ext", "jar", "url"):
            val = str(s.get(field, "")).strip()
            if not val:
                continue
            if is_invalid_site_url(val):
                matched_dead = True
                break
            try:
                host = (urllib.parse.urlparse(val).hostname or "").lower()
            except Exception:
                host = ""
            if host and any(host == dh or host.endswith("." + dh) for dh in dead_hosts):
                matched_dead = True
                break
            if any(dh in val.lower() for dh in dead_hosts):
                matched_dead = True
                break
        if matched_dead:
            continue

        if mode == "lite":
            api_u = str(s.get("api", "")).strip()
            ext_u = str(s.get("ext", "")).strip()
            if PRIVATE_IP_PORT_RE.match(api_u) or PRIVATE_IP_PORT_RE.match(ext_u):
                continue
            if any(w in key_str or w in name_str.lower() for w in WOGG_LIKE_KEYWORDS):
                if wogg_kept >= 2:
                    continue
                wogg_kept += 1

        cleaned.append(s)
    return cleaned


def rewrite_github_raw_with_proxy(val, proxy_prefix, repo_owner_path="", repo_branch="main"):
    """将 GitHub Raw 链接规范化为指定加速代理前缀（自动剥离旧代理前缀避免双重叠加）"""
    if not isinstance(val, str):
        return val
    s = val.strip()
    if not s or not s.startswith("http"):
        return val

    # 统一将 github.com/owner/repo/raw/branch/... 转为 raw.githubusercontent.com
    gh_raw_web = re.search(
        r"https?://github\.com/([^/]+/[^/]+)/raw/(?:refs/heads/)?(.+)$",
        s,
        flags=re.IGNORECASE,
    )
    if gh_raw_web:
        s = f"https://raw.githubusercontent.com/{gh_raw_web.group(1)}/{gh_raw_web.group(2)}"

    idx = s.find("raw.githubusercontent.com/")
    if idx != -1:
        raw_path = s[idx:].replace("refs/heads/", "")
        if repo_owner_path:
            prefix_marker = f"raw.githubusercontent.com/{repo_owner_path}/"
            branch_marker = f"raw.githubusercontent.com/{repo_owner_path}/{repo_branch}/"
            if prefix_marker in raw_path and branch_marker not in raw_path:
                raw_path = raw_path.replace(prefix_marker, branch_marker, 1)
        clean_raw_url = f"https://{raw_path}"
        if not proxy_prefix:
            return clean_raw_url
        norm_prefix = proxy_prefix if proxy_prefix.endswith("/") else f"{proxy_prefix}/"
        return f"{norm_prefix}{clean_raw_url}"
    return s


def normalize_site_display_name(raw_name):
    name = str(raw_name or "").strip()
    if not name:
        return "精选片源"
    lat_match = re.search(r"(\(\d+ms\))$", name)
    lat_suffix = lat_match.group(1) if lat_match else ""
    core = name[: -len(lat_suffix)].strip() if lat_suffix else name
    core = re.sub(r"[┃|｜]\s*(?:秒播|无广|高清|超清|专线|备用|测试|推荐|自用)\d*", "", core)
    core = re.sub(r"[\[\(（【](?:秒播|无广|专线|备用|采集|切片|官采)[\]\)）】]", "", core)
    core = re.sub(r"\s+", " ", core).strip()
    return f"{core}{lat_suffix}" if core else name


def _load_dead_assets_cache(cache_dir, ttl_seconds=604800):
    path = os.path.join(cache_dir, "dead_assets.json")
    now_ts = time.time()
    valid_map = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
                if isinstance(raw, dict):
                    for u, ts in raw.items():
                        if isinstance(ts, (int, float)) and (now_ts - ts) < ttl_seconds:
                            valid_map[u] = float(ts)
        except Exception:
            pass
    return path, valid_map


def _save_dead_assets_cache(path, dead_map):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        trimmed = dict(sorted(dead_map.items(), key=lambda x: x[1], reverse=True)[:800])
        with open(path, "w", encoding="utf-8") as f:
            json.dump(trimmed, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def cleanup_unused_local_jars(sites, settings):
    jars_dir = settings.get("jars_dir", "jars")
    if not os.path.isdir(jars_dir):
        return 0, 0

    active_names = set()
    prefix = f"./{jars_dir}/"
    for site in sites or []:
        if not isinstance(site, dict):
            continue
        jar_ref = str(site.get("jar", "")).split(";", 1)[0].strip()
        if jar_ref.startswith(prefix):
            active_names.add(jar_ref[len(prefix):])

    existing = {
        fn: os.path.join(jars_dir, fn)
        for fn in os.listdir(jars_dir)
        if fn.endswith(".jar") and os.path.isfile(os.path.join(jars_dir, fn))
    }
    removed = 0
    for fn, full_path in existing.items():
        if fn in active_names:
            continue
        try:
            os.remove(full_path)
            removed += 1
        except OSError as exc:
            print(f"清理未引用 JAR 失败: {full_path} -> {exc}")

    remaining = sum(os.path.isfile(path) for path in existing.values())
    return removed, remaining


def verify_and_mirror_assets(sites, settings, pan_keywords, defer_cleanup=False):
    """本地镜像 JAR 并预检外部依赖；可将孤儿清理延后到产物门禁后。"""
    cache_dir = settings.get("cache_dir", "cache")
    jars_dir = settings.get("jars_dir", "jars")
    max_bytes = int(settings.get("max_mirror_jar_bytes", 2621440))
    max_kept_jars = int(settings.get("max_mirrored_jars", 15))
    os.makedirs(jars_dir, exist_ok=True)

    dead_cache_path, dead_assets_map = _load_dead_assets_cache(cache_dir)
    cached_dead_urls = set(dead_assets_map.keys())

    existing_local_jars = {
        fn: os.path.join(jars_dir, fn)
        for fn in os.listdir(jars_dir)
        if fn.endswith(".jar") and os.path.isfile(os.path.join(jars_dir, fn))
    }

    priority_jar_urls, all_jar_urls, ext_rule_urls = set(), set(), set()
    for s in sites:
        raw_jar = str(s.get("jar", "")).strip()
        if raw_jar and not raw_jar.startswith("./"):
            clean_jar = raw_jar.split(";", 1)[0].strip()
            if clean_jar.startswith(("http://", "https://")) and clean_jar not in cached_dead_urls:
                all_jar_urls.add(clean_jar)
                if is_pan_site(s, pan_keywords) or s.get("_is_priority") or s.get("quickSearch") == 1:
                    priority_jar_urls.add(clean_jar)
        ext_val = s.get("ext")
        if isinstance(ext_val, str):
            clean_ext = ext_val.split("?", 1)[0].strip()
            full_ext = ext_val.strip()
            if (
                clean_ext.startswith(("http://", "https://"))
                and clean_ext.lower().endswith((".js", ".json"))
                and full_ext not in cached_dead_urls
            ):
                ext_rule_urls.add(full_ext)

    mirrored_map = {}

    def download_mirror_jar(jar_url):
        try:
            req = urllib.request.Request(idn_encode(jar_url), headers=OKHTTP_HEADERS)
            with urllib.request.urlopen(req, timeout=7) as resp:
                if resp.status not in (200, 206):
                    return None
                content_len = resp.headers.get("Content-Length")
                if content_len and content_len.isdigit() and int(content_len) > max_bytes:
                    return None
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes or len(data) < 20 * 1024 or data[:4] != b"PK\x03\x04":
                    return None
                md5_hex = hashlib.md5(data).hexdigest()
                short_id = md5_hex[:12]
                rel_file = f"{jars_dir}/{short_id}.jar"
                with open(rel_file, "wb") as f:
                    f.write(data)
                existing_local_jars[f"{short_id}.jar"] = rel_file
                return (jar_url, f"./{rel_file};md5;{md5_hex}")
        except Exception:
            return None

    if priority_jar_urls:
        for item in run_parallel(download_mirror_jar, list(priority_jar_urls)[:max_kept_jars], workers=10):
            if item:
                mirrored_map[item[0]] = item[1]

    remaining_jars = [u for u in all_jar_urls if u not in mirrored_map]

    def check_asset(item):
        asset_type, u = item
        target = idn_encode(u)
        need_get = False
        try:
            req = urllib.request.Request(target, headers=OKHTTP_HEADERS, method="HEAD")
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                if resp.status in (200, 206, 301, 302):
                    return (asset_type, u, True)
        except urllib.error.HTTPError as e:
            if e.code in (403, 405):
                need_get = True
            else:
                return (asset_type, u, False)
        except Exception:
            return (asset_type, u, False)

        if need_get:
            try:
                req = urllib.request.Request(target, headers=OKHTTP_HEADERS, method="GET")
                with urllib.request.urlopen(req, timeout=3.5) as resp:
                    if resp.status in (200, 206, 301, 302):
                        chunk = resp.read(32)
                        if chunk and not chunk.lstrip().lower().startswith((b"<!doctype", b"<html")):
                            return (asset_type, u, True)
            except Exception:
                pass
        return (asset_type, u, False)

    tasks = [("jar", u) for u in remaining_jars[:30]] + [("rule", u) for u in list(ext_rule_urls)[:40]]
    alive_extra_jars, dead_jars, dead_rules = set(), set(), set()
    if tasks:
        results = run_parallel(check_asset, tasks, workers=20)
        alive_extra_jars = {u for t, u, ok in results if t == "jar" and ok}
        dead_jars = {u for t, u, ok in results if t == "jar" and not ok}
        dead_rules = {u for t, u, ok in results if t == "rule" and not ok}

    now_ts = time.time()
    for u in dead_jars | dead_rules:
        dead_assets_map[u] = now_ts
    _save_dead_assets_cache(dead_cache_path, dead_assets_map)

    all_dead_jars = dead_jars | cached_dead_urls
    all_dead_rules = dead_rules | cached_dead_urls

    filtered, dropped_sites, rewritten_cnt = [], 0, 0
    for s in sites:
        item = dict(s)
        raw_jar = str(item.get("jar", "")).strip()
        if raw_jar and not raw_jar.startswith("./"):
            clean_jar = raw_jar.split(";", 1)[0].strip()
            if clean_jar in mirrored_map:
                item["jar"] = mirrored_map[clean_jar]
                rewritten_cnt += 1
            elif clean_jar in all_dead_jars:
                dropped_sites += 1
                continue
        ext_val = item.get("ext")
        if isinstance(ext_val, str) and ext_val.strip() in all_dead_rules:
            dropped_sites += 1
            continue
        filtered.append(item)

    removed_unused = 0
    remaining_local_jars = len(existing_local_jars)
    if not defer_cleanup:
        removed_unused, remaining_local_jars = cleanup_unused_local_jars(filtered, settings)

    print(
        f"外部依赖镜像与预检完成：本地镜像 JAR {len(mirrored_map)} 个（重写 {rewritten_cnt} 处，清理未引用 {removed_unused} 个），"
        f"外部存活 JAR {len(alive_extra_jars)} 个，剔除死链 {dropped_sites} 站（死链缓存 {len(dead_assets_map)} 条）"
    )
    return filtered, (len(mirrored_map) + len(alive_extra_jars), dropped_sites, remaining_local_jars)
