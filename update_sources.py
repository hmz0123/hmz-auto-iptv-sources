from datetime import datetime, timedelta, timezone
import json
import os
import re
import time
import urllib.error
from urllib.parse import urlparse
import urllib.request

from core.builder import (
    GH_RAW,
    apply_preferred_github_proxy,
    arrange_sites_smart_order,
    build_absolute_fallback_config,
    build_and_save_proxy_pools,
    build_douban_site,
    build_lite_config,
    build_pan_only_config,
    ensure_standard_refs,
    filter_and_sort_parses,
    generate_static_home_feed,
    is_douban_home_site,
    rank_pan_spider_sites,
    speedtest_cms_segments,
    strip_internal_meta,
    write_pan_token_template,
    write_actions_summary,
)
from core.live import process_live_sources_and_build
from core.artifacts import atomic_write_batch
from core.utils import (
    DEFAULT_DEAD_OR_JUNK_WORDS,
    HEADERS,
    SRC_LATENCY_DEFAULT_MS,
    archive_source_record,
    append_cache_buster,
    cleanup_unused_local_jars,
    idn_encode,
    is_pan_site,
    load_configs,
    normalize_site_display_name,
    rewrite_github_raw_with_proxy,
    run_parallel,
    sanitize_sites_unified,
    sync_spider_jar,
    verify_and_mirror_assets,
    source_tracking_metadata,
)
from core.vod import (
    _initial_cms_health_score,
    collect_vod_and_update_registry,
    discover_new_upstream_sources,
    fetch_ziyuanzu_cms_candidates,
    load_or_init_source_registry,
    save_source_registry,
    sync_famous_vod_urls_from_nav,
    test_and_dedup_cms,
)

CST_TZ = timezone(timedelta(hours=8))


def _parse_iso_ts(ts_str):
    if not ts_str:
        return None
    try:
        s = str(ts_str).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST_TZ)
        return dt.timestamp()
    except Exception:
        return None


def _extract_site_latency_ms(site):
    # 返回已知延迟（毫秒），未知时返回 None；严禁赋予默认数值参与排序
    for k in ("_seg_ttfb_ms", "_latency", "_src_latency", "latency"):
        v = site.get(k)
        if isinstance(v, (int, float)) and 0 < v < 9000:
            return int(v)
    m = re.search(r"\((\d{1,4})\s*ms\)", str(site.get("name", "")))
    return int(m.group(1)) if m else None


def _normalize_cms_domain(api_url):
    raw = str(api_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower().strip(".")
        path = (parsed.path or "").lower()
    except Exception:
        return raw.lower()

    if not host:
        return raw.lower()

    host = re.sub(r"^(?:www|m|api|cj|caiji|collect|cms|vod|vip|json|xml|v\d+)[.-]+", "", host)
    host = re.sub(r"(?:zyapi|api|caiji|采集|资源|影视|vod)\.(?:com|net|org|tv|cc|me|xyz|top|live|vip|cn)$", "", host)
    host = re.sub(r"\.(?:com\.cn|net\.cn|org\.cn|com|net|org|tv|cc|me|xyz|top|live|vip|cn|io|gg|sh|la|pro)$", "", host)
    path_tag = "xml" if ("xml" in path or "at/xml" in path) else "json"
    return f"{host or parsed.hostname}::{path_tag}"


def _dedup_cms_sites_normalized(sites, strict_host_only=False):
    if not isinstance(sites, list) or not sites:
        return sites

    best_by_norm = {}
    for idx, s in enumerate(sites):
        if not isinstance(s, dict) or s.get("type") != 1 or is_douban_home_site(s):
            continue
        norm_key = _normalize_cms_domain(s.get("api", ""))
        if strict_host_only and "::" in norm_key:
            norm_key = norm_key.split("::", 1)[0]
        if not norm_key:
            continue

        spd = float(s.get("_seg_speed_kbs", 0) or 0)
        lat = _extract_site_latency_ms(s)
        # 延迟未知（None）时排序排最后：用布尔标记 + 大数占位，不赋予假延迟值
        lat_unknown = lat is None
        lat_sort = 10**9 if lat_unknown else lat
        health = float(s.get("_health_score") or s.get("health_score") or 60.0)
        score = (spd <= 0, -spd, lat_unknown, lat_sort, -health, idx)

        prev = best_by_norm.get(norm_key)
        if prev is None or score < prev[0]:
            best_by_norm[norm_key] = (score, idx, s)

    kept_cms = {item[1]: item[2] for item in best_by_norm.values()}
    return [
        kept_cms[idx] if (isinstance(s, dict) and s.get("type") == 1 and not is_douban_home_site(s) and idx in kept_cms) else s
        for idx, s in enumerate(sites)
        if not (isinstance(s, dict) and s.get("type") == 1 and not is_douban_home_site(s) and idx not in kept_cms)
    ]


def _resolve_preferred_gh_proxy_prefix(full_px, lite_px):
    for pool in (lite_px, full_px):
        if isinstance(pool, list) and pool and isinstance(pool[0], dict):
            pref = str(pool[0].get("prefix") or "").strip()
            if pref.startswith("http"):
                return pref if pref.endswith("/") else f"{pref}/"
    return "https://ghfast.top/"


def _prune_dead_discovery_pages(registry, settings):
    pages = registry.get("discovery_pages", [])
    if not isinstance(pages, list) or not pages:
        return []

    max_fail = int(settings.get("registry", {}).get("max_discovered_fail_streak", 3))
    purged_set = set(registry.get("purged_seeds", []))
    fail_counts = registry.get("discovery_fail_counts")
    if not isinstance(fail_counts, dict):
        fail_counts = {}

    def _probe_page(page_u):
        u = str(page_u or "").strip()
        if not u or " " in u or u in purged_set or u.rstrip("/") in purged_set:
            return (u, "purged")
        target = idn_encode(u)
        need_get = False
        try:
            req = urllib.request.Request(target, headers=HEADERS, method="HEAD")
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status < 400:
                    return (u, "ok")
                return (u, "gone" if resp.status in (404, 410) else "fail")
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return (u, "gone")
            need_get = e.code in (403, 405)
        except Exception:
            return (u, "fail")

        if need_get:
            try:
                req = urllib.request.Request(target, headers=HEADERS, method="GET")
                with urllib.request.urlopen(req, timeout=6) as resp:
                    if resp.status < 400:
                        return (u, "ok")
                    if resp.status in (404, 410):
                        return (u, "gone")
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    return (u, "gone")
            except Exception:
                pass
        return (u, "fail")

    kept, removed_logs = [], []
    for u, status in run_parallel(_probe_page, pages, workers=12):
        if not u or status == "purged":
            continue
        if status == "ok":
            fail_counts.pop(u, None)
            kept.append(u)
        elif status == "gone":
            fail_counts.pop(u, None)
            purged_set.update((u, u.rstrip("/")))
            removed_logs.append(f"discovery_pages: {u} (HTTP 404/410 已拉黑)")
        else:
            cnt = int(fail_counts.get(u, 0) or 0) + 1
            if cnt >= max_fail:
                fail_counts.pop(u, None)
                purged_set.update((u, u.rstrip("/")))
                removed_logs.append(f"discovery_pages: {u} (连续失败{cnt}次已拉黑)")
            else:
                fail_counts[u] = cnt
                kept.append(u)

    active_set = set(kept)
    registry["discovery_fail_counts"] = {k: v for k, v in fail_counts.items() if k in active_set}
    registry["discovery_pages"] = kept
    registry["purged_seeds"] = sorted(purged_set)
    if removed_logs:
        print(f"自动清理失效发现页 {len(removed_logs)} 条")
    return removed_logs


def _purge_dead_seeds_and_update_tracker(registry, settings, now_iso):
    reg_cfg = settings.get("registry", {})
    max_streak = int(reg_cfg.get("purge_seed_fail_streak", 15))
    max_days = float(reg_cfg.get("purge_seed_fail_days", 15))
    max_history = int(reg_cfg.get("max_retired_sources", 300))
    now_ts = time.time()
    purged_set = set(registry.get("purged_seeds", []))
    purged_items = []

    for bucket in ("live_sources", "vod_sources", "cms_apis"):
        items = registry.get(bucket, [])
        if not isinstance(items, list):
            continue
        kept = []
        for it in items:
            if not isinstance(it, dict):
                continue
            u = str(it.get("url") or it.get("api") or "").strip()
            if not u or " " in u or u in purged_set or u.rstrip("/") in purged_set:
                continue
            streak = int(it.get("fail_streak", 0) or 0)
            if streak <= 0:
                it.pop("first_fail_at", None)
                kept.append(it)
                continue

            if not it.get("first_fail_at"):
                it["first_fail_at"] = now_iso
            first_ts = _parse_iso_ts(it.get("first_fail_at")) or now_ts
            fail_days = (now_ts - first_ts) / 86400.0

            if streak >= max_streak and fail_days >= max_days:
                purged_set.update((u, u.rstrip("/")))
                purged_items.append(f"{bucket}: {u} (连续失败{streak}次/{fail_days:.1f}天)")
                archive_source_record(
                    registry,
                    bucket,
                    it,
                    now_iso,
                    "long_term_failure",
                    max_entries=max_history,
                )
                continue
            kept.append(it)
        registry[bucket] = kept

    registry["purged_seeds"] = sorted(purged_set)
    if purged_items:
        print(f"自动物理清除长期失效源 {len(purged_items)} 条")
    return purged_items


def _filter_purged_seeds(seeds, registry):
    purged = set(registry.get("purged_seeds", []))
    cleaned = dict(seeds)
    for list_key in ("discovery_pages", "live_source_urls", "extra_vod_urls"):
        if isinstance(cleaned.get(list_key), list):
            cleaned[list_key] = [
                u.strip()
                for u in cleaned[list_key]
                if isinstance(u, str)
                and u.strip()
                and " " not in u.strip()
                and u.strip() not in purged
                and u.strip().rstrip("/") not in purged
            ]
    if isinstance(cleaned.get("tvbox_vod_groups"), list):
        new_groups = []
        for g in cleaned["tvbox_vod_groups"]:
            gc = dict(g)
            gc["urls"] = [
                u.strip()
                for u in gc.get("urls", [])
                if isinstance(u, str)
                and u.strip()
                and " " not in u.strip()
                and u.strip() not in purged
                and u.strip().rstrip("/") not in purged
            ]
            if gc["urls"]:
                new_groups.append(gc)
        cleaned["tvbox_vod_groups"] = new_groups
    return cleaned


def _snapshot_prev_counts(settings, pan_keywords, invalid_keywords):
    prev = {}
    try:
        if os.path.exists("tvbox.json"):
            with open("tvbox.json", "r", encoding="utf-8") as f:
                sites = json.load(f).get("sites", [])
                if isinstance(sites, list):
                    prev["full"] = len(sites)
                    prev["pan_in_full"] = sum(
                        1 for s in sites if is_pan_site(s, pan_keywords, invalid_keywords)
                    )
    except Exception:
        pass

    for key, fname in (("lite", "tvbox_lite.json"), ("pan_only", "tvbox_pan.json")):
        try:
            if os.path.exists(fname):
                with open(fname, "r", encoding="utf-8") as f:
                    sites = json.load(f).get("sites", [])
                    if isinstance(sites, list):
                        prev[key] = len(sites)
        except Exception:
            pass

    try:
        if os.path.exists("tvbox_live.txt"):
            with open("tvbox_live.txt", "r", encoding="utf-8") as f:
                prev["live"] = sum(
                    1 for ln in f if "," in ln and not ln.strip().endswith("#genre#") and "://" in ln
                )
    except Exception:
        pass

    reg_file = settings.get("registry", {}).get("file", "source_registry.json")
    try:
        if os.path.exists(reg_file):
            with open(reg_file, "r", encoding="utf-8") as f:
                reg = json.load(f)
                prev["reg_live"] = len(reg.get("live_sources", []))
                prev["reg_vod"] = len(reg.get("vod_sources", []))
                prev["reg_cms"] = len(reg.get("cms_apis", []))
    except Exception:
        pass
    return prev


def _check_cf_domain(domain):
    """探测单个 CF 域名的 tvbox.json 可达性，返回结构化结果（供 run_parallel 使用）。"""
    d = domain.rstrip("/")
    host = d.replace("https://", "").replace("http://", "")
    t0 = time.time()
    try:
        with urllib.request.urlopen(
            urllib.request.Request(f"{d}/tvbox.json", headers=HEADERS), timeout=6
        ) as r:
            if r.status == 200 and b'"spider"' in r.read(512):
                return {"base": d, "host": host, "lat": round((time.time() - t0) * 1000), "ok": True}
    except Exception:
        pass
    return {"base": d, "host": host, "lat": 999, "ok": False}


def main():
    t_start = time.time()
    settings, seeds, rules = load_configs()
    th = settings.get("thresholds", {})
    dead_hosts = tuple(rules.get("dead_proxy_hosts", []))
    pan_kws = rules.get("pan_keywords", [])
    cms_kws = settings.get("pinned", {}).get("cms_keywords", [])
    invalid_kws = tuple(rules.get("junk_keywords", [])) + DEFAULT_DEAD_OR_JUNK_WORDS
    prev_counts = _snapshot_prev_counts(settings, pan_kws, invalid_kws)

    repo_owner_path = settings.get("repo_owner_path", "hmz0123/hmz-auto-iptv-sources").strip("/")
    repo_branch = settings.get("repo_branch", "main").strip("/")
    raw_repo_base = f"{GH_RAW}/{repo_owner_path}/{repo_branch}"

    now_cst = datetime.now(CST_TZ)
    tag = now_cst.strftime("%Y-%m-%d %H:%M:%S 北京时间")
    now_iso = now_cst.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    version_tag = now_cst.strftime("%Y%m%d")
    alerts = []

    spider_md5 = sync_spider_jar(settings.get("urls", {}).get("upstream_spider", ""))
    sync_famous_vod_urls_from_nav(seeds, dead_hosts)

    registry = load_or_init_source_registry(settings, seeds, dead_hosts)
    _purge_dead_seeds_and_update_tracker(registry, settings, now_iso)
    _prune_dead_discovery_pages(registry, settings)
    seeds = _filter_purged_seeds(seeds, registry)

    new_live, new_vod, new_cms = discover_new_upstream_sources(
        registry, seeds, settings, dead_hosts
    )

    # 直播处理与 VOD/CMS 收集相互独立（各自只写 registry 的不同 key：
    # live_sources vs vod_sources/dynamic_vod_groups），此处并行执行以缩短总耗时。
    # 二者均只依赖上一行 discover 的结果，无交叉依赖；registry 共享只读的 purged_seeds。
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=2) as executor:
        live_future = executor.submit(
            process_live_sources_and_build, registry, new_live, tag, settings
        )
        vod_future = executor.submit(
            collect_vod_and_update_registry,
            registry, new_vod, new_cms, settings, seeds, rules,
        )

        live_cnt = live_future.result()
        (
            cms_map,
            tv_base,
            ex_sites,
            ex_parses,
            vod_texts,
            source_stats,
        ) = vod_future.result()

    _, _, more_cms = discover_new_upstream_sources(
        registry, seeds, settings, dead_hosts, extra_texts=vod_texts
    )
    purged_set = set(registry.get("purged_seeds", []))
    for api_u in more_cms:
        if api_u.rstrip("/") not in purged_set and api_u not in purged_set:
            cms_map.setdefault(
                api_u.rstrip("/"),
                {
                    "key": f"disc_{len(cms_map)}",
                    "name": f"发现站_{len(cms_map)}",
                    "api": api_u,
                    "origin": "discovered",
                    "fail_streak": 0,
                    "latency": 999,
                    "health_score": _initial_cms_health_score("", api_u, cms_kws),
                    "last_ok_at": "",
                    **source_tracking_metadata(api_u, now_iso, provider="CMS API 域名"),
                },
            )
    for zyz_item in fetch_ziyuanzu_cms_candidates(settings):
        if zyz_item["api"].rstrip("/") not in purged_set and zyz_item["api"] not in purged_set:
            cms_map.setdefault(zyz_item["api"].rstrip("/"), zyz_item)

    val_cms = test_and_dedup_cms(cms_map, settings)
    max_cms_sites = int(th.get("max_cms_sites", 90))
    if max_cms_sites > 0 and len(val_cms) > max_cms_sites:
        val_cms = val_cms[:max_cms_sites]

    registry["cms_apis"] = list(val_cms)
    purged_now = _purge_dead_seeds_and_update_tracker(registry, settings, now_iso)
    if purged_now:
        alerts.append(f"已自动彻底清除长期失效死链 {len(purged_now)} 条（连续失败≥15次且满15天）。")
    alerts.extend(save_source_registry(registry, tag, settings, snapshot_at=now_iso))

    min_valid_cms = int(th.get("min_valid_cms_sites", 5))
    min_full_sites = int(th.get("min_quality_gate_full_sites", 30))
    min_pan_sites = int(th.get("min_quality_gate_pan_sites", 3))
    max_extra_spider_full = int(th.get("max_full_extra_spider_sites", 250))

    jar_stats, quality_gate_triggered, home_cnt = (0, 0, 0), False, 0
    if len(val_cms) < min_valid_cms and os.path.exists("tvbox.json"):
        quality_gate_triggered = True
        alerts.append(f"有效 CMS 接口仅 {len(val_cms)} 个，触发熔断保留上一版 tvbox.json。")
        with open("tvbox.json", "r", encoding="utf-8") as f:
            final_tv_meta = ensure_standard_refs(
                json.load(f), settings, spider_md5=spider_md5, version_tag=version_tag
            )
        final_tv = dict(final_tv_meta)
    else:
        douban = build_douban_site(settings=settings, version_tag=version_tag)
        cms_sites = [
            {
                "key": i["key"],
                "name": f"⚡{normalize_site_display_name(i['name'])}({i.get('latency', 888)}ms)",
                "type": 1,
                "api": i["api"],
                "searchable": 1,
                "quickSearch": 1,
                "filterable": 0,
                "categories": i.get("categories", []),
                "_latency": i.get("latency", 888),
                "_health_score": i.get("health_score", 60),
                "_raw_classes": i.get("_raw_classes", []),
                "_has_valid_hub_content": bool(i.get("_has_valid_hub_content", False)),
            }
            for i in val_cms
        ]

        cms_sites = speedtest_cms_segments(
            cms_sites,
            top_n=int(th.get("cms_segment_speedtest_top_n", 24)),
            workers=16,
        )

        seen_keys, seen_sigs, base_sites = set(), set(), []

        def reg_site(s, allow_rename=True):
            if is_douban_home_site(s) and s.get("key") != "hmz_home_hub":
                return False
            k = str(s.get("key", "")).strip()
            ext_sig = re.sub(r"^https?://", "", str(s.get("ext", "")).strip().lower()).rstrip("/")
            sig = (s.get("type"), str(s.get("api", "")).strip().rstrip("/"), ext_sig)
            if not k or sig in seen_sigs:
                return False
            if k in seen_keys:
                if not allow_rename:
                    return False
                k = f"{s.get('_src_id', 'dup')}_{k}"
                if k in seen_keys:
                    return False
            s["key"] = k
            seen_keys.add(k)
            seen_sigs.add(sig)
            return True

        if reg_site(douban, allow_rename=False):
            base_sites.append(douban)
        for s in cms_sites + rank_pan_spider_sites(seeds.get("pan_spider_sites", []), verify_ext_top_n=25):
            if reg_site(s, allow_rename=True):
                base_sites.append(s)

        ex_alive, jar_stats = verify_and_mirror_assets(
            ex_sites, settings, pan_kws, defer_cleanup=True
        )
        ex_alive.sort(
            key=lambda x: (
                not x.get("_is_priority", False),
                not str(x.get("jar", "")).startswith("./jars/"),
                int(x.get("_src_latency", SRC_LATENCY_DEFAULT_MS) or SRC_LATENCY_DEFAULT_MS),
            )
        )
        dedup_ex = [s for s in ex_alive if reg_site(s, allow_rename=True)]
        if max_extra_spider_full > 0 and len(dedup_ex) > max_extra_spider_full:
            dedup_ex = dedup_ex[:max_extra_spider_full]

        merged_raw = (
            base_sites
            + [s for s in dedup_ex if not is_pan_site(s, pan_kws, invalid_kws)]
            + [s for s in dedup_ex if is_pan_site(s, pan_kws, invalid_kws)]
        )
        merged_raw = sanitize_sites_unified(merged_raw, rules, mode="full")
        merged_raw = _dedup_cms_sites_normalized(merged_raw, strict_host_only=False)
        merged = arrange_sites_smart_order(
            merged_raw, settings, rules, version_tag=version_tag, spider_md5=spider_md5
        )

        # 绑定已排定 quickSearch == 1 的前排高速站点生成聚搜首页

        pan_cnt = sum(1 for s in merged if is_pan_site(s, pan_kws, invalid_kws))
        if (len(merged) < min_full_sites or pan_cnt < min_pan_sites) and os.path.exists("tvbox.json"):
            quality_gate_triggered = True
            alerts.append(f"黄金门禁触发（全量 {len(merged)} / 网盘 {pan_cnt}），保留上一版配置。")
            with open("tvbox.json", "r", encoding="utf-8") as f:
                final_tv_meta = ensure_standard_refs(
                    json.load(f), settings, spider_md5=spider_md5, version_tag=version_tag
                )
            final_tv = dict(final_tv_meta)
        else:
            final_tv_meta = ensure_standard_refs(
                {
                    "updated_at": tag,
                    "spider": "./custom_spider.jar",
                    "wallpaper": "https://eees.cc",
                    "lives": [],
                    "sites": merged,
                    "parses": filter_and_sort_parses(ex_parses or tv_base.get("parses", [])),
                    "flags": tv_base.get("flags", []),
                    "ijk": tv_base.get("ijk", []),
                    "ads": tv_base.get("ads", []),
                },
                settings,
                spider_md5=spider_md5,
                version_tag=version_tag,
            )
            final_tv = {**final_tv_meta, "sites": strip_internal_meta(merged)}

    if not quality_gate_triggered or not os.path.exists("tvbox_lite.json"):
        lite_input_meta = {
            **final_tv_meta,
            "sites": _dedup_cms_sites_normalized(final_tv_meta.get("sites", []), strict_host_only=True),
        }
        lite_tv = build_lite_config(
            lite_input_meta, tag, settings, rules, spider_md5, version_tag=version_tag
        )
        if isinstance(lite_tv.get("sites"), list):
            lite_tv["sites"] = strip_internal_meta(lite_tv["sites"])
    else:
        with open("tvbox_lite.json", "r", encoding="utf-8") as f:
            lite_tv = json.load(f)

    token_template = None
    if not quality_gate_triggered or not os.path.exists("tvbox_pan.json"):
        pan_tv = build_pan_only_config(
            final_tv_meta,
            tag,
            settings,
            rules,
            spider_md5,
            version_tag=version_tag,
            defer_token_template=True,
        )
        token_template = write_pan_token_template(defer_write=True)
    else:
        with open("tvbox_pan.json", "r", encoding="utf-8") as f:
            pan_tv = json.load(f)

    cf_sorted = sorted(
        run_parallel(_check_cf_domain, settings.get("urls", {}).get("cf_domains", []), workers=4),
        key=lambda x: (not x["ok"], x["lat"]),
    )

    cf_primary_entries, cf_backup_entries, cf_failed_entries = [], [], []
    healthy_idx = 0
    for c in cf_sorted:
        if c["ok"]:
            healthy_idx += 1
            trio = [
                {"url": append_cache_buster(f"{c['base']}/tvbox_lite.json", version_tag), "name": f"⚡CF精简{healthy_idx} ({c['lat']}ms)"},
                {"url": append_cache_buster(f"{c['base']}/tvbox.json", version_tag), "name": f"👑CF全量{healthy_idx} ({c['lat']}ms)"},
                {"url": append_cache_buster(f"{c['base']}/tvbox_pan.json", version_tag), "name": f"💎CF网盘{healthy_idx} ({c['lat']}ms)"},
            ]
            if healthy_idx == 1:
                cf_primary_entries.extend(trio)
            elif healthy_idx == 2:
                cf_backup_entries.extend(trio)
        else:
            cf_failed_entries.append(
                {"url": append_cache_buster(f"{c['base']}/tvbox_pan.json", version_tag), "name": f"💎CF网盘冷备 [{c['host']}]"}
            )

    full_px, lite_px = build_and_save_proxy_pools(
        registry.get("discovery_pages", []), settings, seeds, dead_hosts=dead_hosts
    )

    preferred_gh_proxy = _resolve_preferred_gh_proxy_prefix(full_px, lite_px)
    for cfg_obj in (final_tv, lite_tv, pan_tv):
        apply_preferred_github_proxy(cfg_obj, preferred_gh_proxy, repo_owner_path, repo_branch)

    artifact_outputs = []
    if not quality_gate_triggered:
        artifact_outputs.extend([
            ("tvbox.json", final_tv, "tvbox"),
            ("tvbox_lite.json", lite_tv, "tvbox"),
            ("tvbox_pan.json", pan_tv, "tvbox"),
            ("token_template.json", token_template, "token_template"),
        ])

    # 构建双代理绝对路径应急单仓（tvbox_proxy_abs.json 与 tvbox_proxy_abs2.json）
    proxy_candidates_for_abs = []
    seen_abs_px = set()
    for p in list(lite_px or []) + list(full_px or []):
        pref = str(p.get("prefix") or "").strip()
        if pref.startswith("http"):
            norm_pref = pref if pref.endswith("/") else f"{pref}/"
            if norm_pref not in seen_abs_px:
                seen_abs_px.add(norm_pref)
                proxy_candidates_for_abs.append((norm_pref, p))
        if len(proxy_candidates_for_abs) >= 2:
            break

    if not proxy_candidates_for_abs:
        fallback_pref = preferred_gh_proxy if preferred_gh_proxy.endswith("/") else f"{preferred_gh_proxy}/"
        proxy_candidates_for_abs.append((fallback_pref, {"latency": SRC_LATENCY_DEFAULT_MS}))
    if len(proxy_candidates_for_abs) == 1:
        proxy_candidates_for_abs.append(proxy_candidates_for_abs[0])

    proxy_abs_entries = []
    abs_filenames = ("tvbox_proxy_abs.json", "tvbox_proxy_abs2.json")
    for idx_abs, (px_pref, px_meta) in enumerate(proxy_candidates_for_abs[:2]):
        fname = abs_filenames[idx_abs]
        abs_base = f"{px_pref}{raw_repo_base}"
        abs_cfg = build_absolute_fallback_config(
            lite_tv,
            tag,
            abs_base,
            settings,
            spider_md5=spider_md5,
            version_tag=version_tag,
            proxy_prefix=px_pref,
        )
        if not quality_gate_triggered:
            artifact_outputs.append((fname, abs_cfg, "tvbox"))
        lat_val = px_meta.get("latency", SRC_LATENCY_DEFAULT_MS)
        proxy_abs_entries.append(
            {
                "url": append_cache_buster(f"{abs_base}/{fname}", version_tag),
                "name": f"🚀代理应急{idx_abs + 1} ({lat_val}ms)",
            }
        )

    proxy_top_entries, proxy_rest_entries = [], []
    if lite_px:
        top1 = lite_px[0]
        if top1.get("lite_url"):
            proxy_top_entries.append({"url": append_cache_buster(top1["lite_url"], version_tag), "name": top1["lite_name"]})
        if top1.get("url"):
            proxy_top_entries.append({"url": append_cache_buster(top1["url"], version_tag), "name": top1["name"]})
        if top1.get("pan_url"):
            proxy_top_entries.append({"url": append_cache_buster(top1["pan_url"], version_tag), "name": top1["pan_name"]})

    top_seen_urls = {x["url"] for x in proxy_top_entries}
    for item in (
        [{"url": append_cache_buster(p["lite_url"], version_tag), "name": p["lite_name"]} for p in lite_px[:2] if p.get("lite_url")]
        + [{"url": append_cache_buster(p["url"], version_tag), "name": p["name"]} for p in full_px[:2] if p.get("url")]
        + [{"url": append_cache_buster(p["pan_url"], version_tag), "name": p["pan_name"]} for p in lite_px[:2] if p.get("pan_url")]
    ):
        if item["url"] not in top_seen_urls:
            top_seen_urls.add(item["url"])
            proxy_rest_entries.append(item)

    fallback_entries = []
    if cf_sorted and cf_sorted[0]["ok"]:
        fastest_cf = cf_sorted[0]
        if not quality_gate_triggered:
            artifact_outputs.append((
                "tvbox_cf_abs.json",
                build_absolute_fallback_config(
                    lite_tv, tag, fastest_cf["base"], settings, spider_md5, version_tag
                ),
                "tvbox",
            ))
        fallback_entries.append(
            {
                "url": append_cache_buster(f"{fastest_cf['base']}/tvbox_cf_abs.json", version_tag),
                "name": f"🛡️CF应急线路 ({fastest_cf['lat']}ms)",
            }
        )
    fallback_entries.extend(proxy_abs_entries)

    dc_urls = (
        cf_primary_entries
        + proxy_top_entries
        + fallback_entries
        + cf_backup_entries
        + proxy_rest_entries
        + cf_failed_entries[:1]
    )

    if not quality_gate_triggered:
        home_payload = generate_static_home_feed(
            merged, settings, output_path="home.json", defer_write=True
        )
        if isinstance(home_payload, dict):
            home_cnt = len(home_payload.get("list", []))
            artifact_outputs.append(("home.json", home_payload, "home"))
        if dc_urls:
            artifact_outputs.append(("dc.json", {"urls": dc_urls}, "dc"))
        atomic_write_batch(artifact_outputs)
        _, local_jar_count = cleanup_unused_local_jars(merged, settings)
        jar_stats = (jar_stats[0], jar_stats[1], local_jar_count)

    pan_total = sum(1 for s in final_tv.get("sites", []) if is_pan_site(s, pan_kws, invalid_kws))
    write_actions_summary(
        tag,
        len(final_tv["sites"]),
        len(lite_tv["sites"]),
        len(pan_tv["sites"]),
        pan_total,
        live_cnt,
        len(dc_urls),
        jar_stats,
        source_stats,
        full_px,
        lite_px,
        registry,
        alerts,
        prev_counts=prev_counts,
        home_cnt=home_cnt,
    )
    elapsed_sec = round(time.time() - t_start, 1)
    print(
        f"完成（耗时 {elapsed_sec}s）！首页 {home_cnt} 部 / 全量 {len(final_tv['sites'])} 站 / "
        f"精简 {len(lite_tv['sites'])} 站 / 网盘 {len(pan_tv['sites'])} 站 / 直播 {live_cnt} 条"
    )


if __name__ == "__main__":
    main()
