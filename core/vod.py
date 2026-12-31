from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
import random
import re
import time
import urllib.parse
import urllib.request
from core.utils import (
    HEADERS,
    archive_source_record,
    canonical_cache_id,
    classify_source_error,
    ensure_source_tracking,
    fetch_url_text,
    is_invalid_site_url,
    is_junk_or_ad_site,
    is_pan_site,
    normalize_site_display_name,
    parse_json_lenient,
    record_provider_health_snapshot,
    record_source_check,
    resolve_relative_url,
    run_parallel,
    sanitize_discovered_url,
    source_tracking_metadata,
    cst_now_str,
)
from core.artifacts import atomic_write_json

# 苹果 CMS 采集接口常见路径：/api.php/provide/vod、/api/provide/vod、/provide/vod
# （含 /from/xxx/at/xml 等变体），发现阶段统一按此识别，候选仍须过探活与健康度门禁
CMS_API_URL_PATTERN = re.compile(r"/(?:api\.php|api)?/?provide/vod", re.IGNORECASE)
# 发现页/仓库树中可识别的 TXT 直播列表关键词（与 GitHub Trees / GitLab 扫描口径一致）
LIVE_TXT_URL_KEYWORDS = ("iptv", "live", "tv", "channel", "zhibo", "直播")


def _github_api_get_json(api_url, timeout=10, extra_accept=None):
    """请求 GitHub REST API（自动携带 GITHUB_TOKEN 以提高搜索速率限制）"""
    hdrs = dict(HEADERS)
    hdrs["Accept"] = extra_accept or "application/vnd.github+json"
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(api_url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
        return parse_json_lenient(raw)


def _gitlab_api_get_json(api_url, timeout=8):
    """读取 GitLab 公开 API，且不转发 GitHub 访问令牌。"""
    hdrs = dict(HEADERS)
    hdrs["Accept"] = "application/json"
    req = urllib.request.Request(api_url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return parse_json_lenient(resp.read().decode("utf-8", errors="ignore"))


def _initial_cms_health_score(name, api, cms_keywords, origin="discovered"):
    """命中主力关键词（索尼/非凡/量子/暴风等）的新域名给予高初始健康分以快速接管漂移"""
    base = 82.0 if origin == "seed" else 60.0
    combined = f"{name} {api}".lower()
    if any(str(k).strip().lower() in combined for k in (cms_keywords or []) if str(k).strip()):
        return max(base, 78.0)
    return base


def _cleanup_alias_cache_files(cache_dir, canonical_ids):
    """清理历史重复别名缓存文件，仅保留规范 canonical_id 快照与 dead_assets.json"""
    if not os.path.isdir(cache_dir):
        return
    keep_names = {f"{canonical_cache_id(k)}.json" for k in canonical_ids} | {
        "ziyuanzu_cms.json",
        "dead_assets.json",
    }
    try:
        for fn in os.listdir(cache_dir):
            if fn.endswith(".json") and fn not in keep_names:
                full = os.path.join(cache_dir, fn)
                if os.path.isfile(full):
                    os.remove(full)
    except Exception:
        pass


def load_or_init_source_registry(settings, seeds, dead_hosts):
    reg_file = settings.get("registry", {}).get("file", "source_registry.json")
    cms_kws = settings.get("pinned", {}).get("cms_keywords", [])
    purged_existing = []
    registry = {
        "updated_at": "",
        "purged_seeds": [],
        "live_sources": [],
        "vod_sources": [],
        "cms_apis": [],
        "discovery_pages": list(seeds.get("discovery_pages", [])),
        "discovery_page_cursor": 0,
        "dynamic_vod_groups": {},
        "retired_sources": [],
        "provider_health_history": [],
    }
    if os.path.exists(reg_file):
        try:
            with open(reg_file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    purged_existing = [
                        str(x).strip()
                        for x in (loaded.get("purged_seeds") or [])
                        if isinstance(x, str) and x.strip()
                    ]
                    registry.update(loaded)
        except Exception as e:
            print(f"读取 {reg_file} 失败，将重新初始化: {e}")

    purged_set = set(purged_existing)
    registry["purged_seeds"] = sorted(purged_set)
    if not isinstance(registry.get("dynamic_vod_groups"), dict):
        registry["dynamic_vod_groups"] = {}
    if not isinstance(registry.get("retired_sources"), list):
        registry["retired_sources"] = []
    else:
        registry["retired_sources"] = [
            item for item in registry["retired_sources"] if isinstance(item, dict)
        ]
    if not isinstance(registry.get("provider_health_history"), list):
        registry["provider_health_history"] = []
    else:
        registry["provider_health_history"] = [
            item
            for item in registry["provider_health_history"]
            if isinstance(item, dict) and isinstance(item.get("providers"), dict)
        ]

    for grp in seeds.get("tvbox_vod_groups", []):
        gid = canonical_cache_id(grp.get("id") or grp.get("name") or "")
        dyn_urls = registry["dynamic_vod_groups"].get(gid, [])
        if isinstance(dyn_urls, list) and dyn_urls:
            merged_u = []
            for u in dyn_urls + grp.get("urls", []):
                cu = sanitize_discovered_url(u, dead_hosts)
                if cu and cu not in purged_set and cu not in merged_u:
                    merged_u.append(cu)
            if merged_u:
                grp["urls"] = merged_u[:8]

    live_map = {}
    for item in registry.get("live_sources", []):
        clean_u = sanitize_discovered_url(item.get("url", ""), dead_hosts)
        if clean_u and clean_u not in purged_set and clean_u not in live_map:
            live_map[clean_u] = {**item, "url": clean_u}
    for u in seeds.get("live_source_urls", []):
        clean_u = sanitize_discovered_url(u, dead_hosts)
        if clean_u and clean_u not in purged_set:
            live_map.setdefault(
                clean_u,
                {
                    "url": clean_u,
                    "origin": "seed",
                    "fail_streak": 0,
                    "latency": 999,
                    "valid_items": 0,
                    "last_ok_at": "",
                },
            )["origin"] = "seed"

    vod_map = {}
    for item in registry.get("vod_sources", []):
        clean_u = sanitize_discovered_url(item.get("url", ""), dead_hosts)
        if clean_u and clean_u not in purged_set and clean_u not in vod_map:
            vod_map[clean_u] = {"yield_rate": 1.0, **item, "url": clean_u}
    seed_vods = [
        g["urls"][0]
        for g in seeds.get("tvbox_vod_groups", [])
        if g.get("urls")
    ] + list(seeds.get("extra_vod_urls", []))
    for u in dict.fromkeys(seed_vods):
        clean_u = sanitize_discovered_url(u, dead_hosts)
        if clean_u and clean_u not in purged_set:
            vod_map.setdefault(
                clean_u,
                {
                    "url": clean_u,
                    "origin": "seed",
                    "fail_streak": 0,
                    "latency": 999,
                    "valid_items": 0,
                    "yield_rate": 1.0,
                    "last_ok_at": "",
                },
            )["origin"] = "seed"

    cms_map = {}
    for it in registry.get("cms_apis", []):
        raw_api = str(it.get("api", "")).strip()
        clean_api = sanitize_discovered_url(raw_api, dead_hosts)
        if clean_api:
            norm = clean_api.rstrip("/")
            if norm not in purged_set and clean_api not in purged_set:
                init_score = _initial_cms_health_score(
                    it.get("name", ""), clean_api, cms_kws, it.get("origin", "discovered")
                )
                cms_map[norm] = {
                    "health_score": init_score,
                    **it,
                    "api": clean_api,
                }
    for c in seeds.get("cms_api_list", []):
        clean_api = sanitize_discovered_url(c.get("api", ""), dead_hosts)
        if clean_api:
            norm = clean_api.rstrip("/")
            if norm not in purged_set and clean_api not in purged_set:
                cms_map.setdefault(
                    norm,
                    {
                        "key": c["key"],
                        "name": c["name"],
                        "api": clean_api,
                        "origin": "seed",
                        "fail_streak": 0,
                        "latency": 999,
                        "health_score": 85.0,
                        "last_ok_at": "",
                    },
                )["origin"] = "seed"

    registry["live_sources"] = list(live_map.values())
    registry["vod_sources"] = list(vod_map.values())
    registry["cms_apis"] = list(cms_map.values())
    for source in registry["live_sources"]:
        ensure_source_tracking(source, "live_sources")
    for source in registry["vod_sources"]:
        ensure_source_tracking(source, "vod_sources")
    for source in registry["cms_apis"]:
        ensure_source_tracking(source, "cms_apis")
    registry["discovery_pages"] = list(
        dict.fromkeys(
            [
                sanitize_discovered_url(p, dead_hosts)
                for p in (registry.get("discovery_pages", []) + seeds.get("discovery_pages", []))
                if sanitize_discovered_url(p, dead_hosts)
            ]
        )
    )
    return registry


def save_source_registry(registry, tag, settings, snapshot_at=None):
    reg_cfg = settings.get("registry", {})
    reg_file = reg_cfg.get("file", "source_registry.json")
    max_disc_fail = int(reg_cfg.get("max_discovered_fail_streak", 3))
    max_seed_suspend = int(reg_cfg.get("max_seed_suspend_streak", 6))
    max_live_cap = int(reg_cfg.get("max_live_sources_cap", 60))
    max_vod_cap = int(reg_cfg.get("max_vod_sources_cap", 80))
    max_cms_cap = int(reg_cfg.get("max_cms_apis_cap", 180))
    max_history = int(reg_cfg.get("max_retired_sources", 300))
    purged_set = set(registry.get("purged_seeds", []))
    # 统一采用北京时间（UTC+8），修正此前 fallback 使用 UTC 导致 updated_at 早于 last_ok_at 的时区异常
    cst_tz = timezone(timedelta(hours=8))
    recorded_at = snapshot_at or datetime.now(cst_tz).strftime("%Y-%m-%dT%H:%M:%S+08:00")

    def archive(source_type, source, reason):
        if source.get("origin") == "discovered":
            archive_source_record(
                registry, source_type, source, recorded_at, reason, max_entries=max_history
            )

    def prune_urls(items, cap, source_type, check_yield=False):
        kept = []
        for it in items:
            ensure_source_tracking(it, source_type)
            u = str(it.get("url") or it.get("api") or "").strip()
            if not u or " " in u or u in purged_set:
                continue
            origin, streak = it.get("origin", "discovered"), int(it.get("fail_streak", 0))
            if origin == "discovered":
                if streak >= max_disc_fail:
                    archive(source_type, it, "repeated_failures")
                    continue
                if (
                    check_yield
                    and float(it.get("yield_rate", 1.0)) < 0.15
                    and int(it.get("valid_items", 0)) > 15
                ):
                    archive(source_type, it, "low_yield")
                    continue
            kept.append(it)
        kept.sort(
            key=lambda x: (
                x.get("origin") != "seed",
                int(x.get("fail_streak", 0)) >= max_seed_suspend,
                int(x.get("fail_streak", 0)),
                -float(x.get("yield_rate", 1.0)),
                int(x.get("latency", 999)),
                -int(x.get("valid_items", 0)),
            )
        )
        for it in kept[cap:]:
            archive(source_type, it, "capacity_limit")
        return kept[:cap]

    def prune_cms(items, cap):
        kept = []
        for it in items:
            ensure_source_tracking(it, "cms_apis")
            api = str(it.get("api", "")).strip()
            if not api or " " in api or api in purged_set or api.rstrip("/") in purged_set:
                continue
            origin, streak = it.get("origin", "discovered"), int(it.get("fail_streak", 0))
            if origin == "discovered" and streak >= max_disc_fail:
                archive("cms_apis", it, "repeated_failures")
                continue
            # 保留对下游 mytv 管线有用的测速/健康度字段，其余 _ 开头临时字段清理掉。
            # 此前一刀切去掉所有 _ 字段，导致 mytv 无法复用主流程的分片测速结果而重复探测。
            cleaned_it = {
                k: v
                for k, v in it.items()
                if not k.startswith("_") or k in (
                    "_seg_speed_kbs",
                    "_seg_ttfb_ms",
                    "_health_score",
                    "_src_latency",
                )
            }
            kept.append(cleaned_it)
        kept.sort(
            key=lambda x: (
                x.get("origin") != "seed",
                int(x.get("fail_streak", 0)),
                -float(x.get("health_score", 60.0)),
                int(x.get("latency", 999)),
            )
        )
        for it in kept[cap:]:
            archive("cms_apis", it, "capacity_limit")
        return kept[:cap]

    registry["updated_at"] = recorded_at
    registry["purged_seeds"] = sorted(purged_set)
    registry["live_sources"] = prune_urls(
        registry.get("live_sources", []), max_live_cap, "live_sources"
    )
    registry["vod_sources"] = prune_urls(
        registry.get("vod_sources", []), max_vod_cap, "vod_sources", check_yield=True
    )
    registry["cms_apis"] = prune_cms(registry.get("cms_apis", []), max_cms_cap)
    health_alerts = record_provider_health_snapshot(registry, recorded_at, settings)

    atomic_write_json(reg_file, registry, "registry")
    print(
        f"已更新源仓 {reg_file}：直播源 {len(registry['live_sources'])} / "
        f"点播源 {len(registry['vod_sources'])} / CMS {len(registry['cms_apis'])}"
    )
    return health_alerts


def _extract_multi_repo_entries(multi_urls, dead_hosts):
    corpus_blocks = []
    for multi_url in multi_urls:
        try:
            data = parse_json_lenient(
                fetch_url_text(multi_url, timeout=8, prefer_okhttp=True)
            )
            entries = (
                (data.get("urls") or data.get("订阅") or [])
                if isinstance(data, dict)
                else []
            )
            for item in entries:
                if isinstance(item, dict):
                    clean_u = sanitize_discovered_url(item.get("url", ""), dead_hosts)
                    if item.get("name") and clean_u and not is_invalid_site_url(clean_u):
                        corpus_blocks.append((str(item["name"]).lower(), clean_u))
        except Exception:
            pass
    return corpus_blocks


def sync_famous_vod_urls_from_nav(seeds, dead_hosts):
    corpus_blocks = []
    for nav_url in seeds.get("famous_nav_pages", []):
        try:
            raw_html = html.unescape(fetch_url_text(nav_url, timeout=8))
            for blk in re.split(
                r"(?:</tr>|</li>|</div>|</p>|<br\s*/?>|\r?\n)", raw_html, flags=re.IGNORECASE
            ):
                plain = re.sub(r"<[^>]+>", " ", blk).lower()
                for u in re.findall(r"https?://[^\s\"'<>()（）【】]+", blk):
                    clean_u = sanitize_discovered_url(u, dead_hosts)
                    if (
                        clean_u
                        and not is_invalid_site_url(clean_u)
                        and "clbug.com" not in clean_u.lower()
                        and not clean_u.lower().endswith(
                            (".png", ".jpg", ".css", ".js", ".ico")
                        )
                    ):
                        corpus_blocks.append((plain, clean_u))
        except Exception as e:
            print(f"知名导航页读取跳过: {nav_url} -> {e}")

    corpus_blocks.extend(_extract_multi_repo_entries(seeds.get("multi_repo_urls", []), dead_hosts))

    if not corpus_blocks:
        return
    added_summary = []
    for grp in seeds.get("tvbox_vod_groups", []):
        kws = [k.lower() for k in grp.get("keywords", [grp["name"]])]
        existing_set = set(grp.get("urls", []))
        fresh = [
            u
            for lbl, u in corpus_blocks
            if any(k in lbl for k in kws) and u not in existing_set
        ]
        fresh = list(dict.fromkeys(fresh))
        if fresh:
            grp["urls"] = fresh[:3] + grp.get("urls", [])
            added_summary.append(f"{grp['name']}(+{len(fresh[:3])}条)")
    if added_summary:
        print(f"定向动态寻址完成：已为 {', '.join(added_summary)} 补充最新候选")


def _extract_repo_live_tree_urls(full_name, default_branch, purged_set, existing_live, dead_hosts):
    """通过 GitHub Trees API 深度扫描活跃 IPTV 仓库子目录中的 .m3u / .txt 直播列表文件"""
    found_live = []
    try:
        tree_api = (
            f"https://api.github.com/repos/{full_name}/git/trees/"
            f"{urllib.parse.quote(default_branch)}?recursive=1"
        )
        data = _github_api_get_json(tree_api, timeout=8)
        tree = data.get("tree", []) if isinstance(data, dict) else []
        for node in tree:
            if not isinstance(node, dict) or node.get("type") != "blob":
                continue
            path = str(node.get("path", "")).strip()
            low_p = path.lower()
            if not low_p.endswith((".m3u", ".m3u8", ".txt")):
                continue
            if any(skip in low_p for skip in ("readme", "license", "changelog", "notice", "requirements")):
                continue
            if not (
                low_p.endswith((".m3u", ".m3u8"))
                or any(k in low_p for k in ("iptv", "live", "tv", "channel", "zhibo", "直播"))
            ):
                continue
            raw_u = sanitize_discovered_url(
                f"https://raw.githubusercontent.com/{full_name}/{default_branch}/{path}",
                dead_hosts,
            )
            if raw_u and raw_u not in purged_set and raw_u not in existing_live:
                found_live.append(raw_u)
                if len(found_live) >= 2:
                    break
    except Exception:
        pass
    return found_live


def _discover_github_active_repos(purged_set, existing_pages, existing_live, dead_hosts):
    """利用 GitHub Search API 自动发现近 30 天活跃仓库主页，并深度提取 IPTV 仓库子目录直播源"""
    since_date = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    queries = [
        ("vod", f"tvbox pushed:>{since_date} stars:>=5"),
        ("live", f"iptv m3u pushed:>{since_date} stars:>=10"),
    ]
    found_pages, deep_live_urls = [], []
    for q_kind, q in queries:
        try:
            api_url = (
                "https://api.github.com/search/repositories?q="
                + urllib.parse.quote(q)
                + "&sort=updated&order=desc&per_page=8"
            )
            data = _github_api_get_json(api_url, timeout=8)
            items = data.get("items", []) if isinstance(data, dict) else []
            for repo in items:
                if not isinstance(repo, dict) or repo.get("archived") or repo.get("disabled"):
                    continue
                full_name = str(repo.get("full_name", "")).strip()
                if not full_name or "hmz0123/" in full_name.lower():
                    continue
                repo_url = f"https://github.com/{full_name}"
                if repo_url not in purged_set and repo_url not in existing_pages:
                    found_pages.append(repo_url)
                if q_kind == "live" and len(deep_live_urls) < 6:
                    branch = str(repo.get("default_branch") or "main").strip()
                    sub_lives = _extract_repo_live_tree_urls(
                        full_name, branch, purged_set, existing_live, dead_hosts
                    )
                    for lu in sub_lives:
                        if lu not in deep_live_urls:
                            deep_live_urls.append(lu)
        except Exception:
            pass
    return list(dict.fromkeys(found_pages))[:3], deep_live_urls[:6]


def _discover_gitlab_active_repos(
    purged_set, existing_pages, existing_live, existing_vod, project_cursor=0
):
    """发现近期活跃的公开 GitLab IPTV/TVBox 项目，并限量提取配置候选。"""
    now = datetime.now(timezone.utc)
    projects = {}
    found_pages, found_live, found_vod = [], [], []

    for term in ("iptv", "tvbox"):
        params = urllib.parse.urlencode({
            "search": term,
            "order_by": "last_activity_at",
            "sort": "desc",
            "simple": "true",
            "per_page": 10,
        })
        try:
            results = _gitlab_api_get_json(
                f"https://gitlab.com/api/v4/projects?{params}", timeout=8
            )
        except Exception as exc:
            print(f"GitLab {term} 项目发现跳过: {exc}")
            continue
        if not isinstance(results, list):
            continue

        for project in results:
            if not isinstance(project, dict) or project.get("archived") or project.get("forked_from_project"):
                continue
            full_name = str(project.get("path_with_namespace", "")).strip("/")
            branch = str(project.get("default_branch") or "").strip()
            parts = full_name.split("/")
            if not full_name or not branch or any(part in ("", ".", "..") for part in parts):
                continue
            try:
                updated_at = datetime.fromisoformat(
                    str(project.get("last_activity_at", "")).replace("Z", "+00:00")
                )
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=timezone.utc)
                age = now - updated_at.astimezone(timezone.utc)
                if age < timedelta(0) or age > timedelta(days=45):
                    continue
            except (TypeError, ValueError):
                continue
            projects[full_name] = {
                "path": full_name,
                "branch": branch,
                "updated_at": updated_at,
                "stars": int(project.get("star_count", 0) or 0),
            }

    ordered_projects = sorted(
        projects.values(), key=lambda item: (item["updated_at"], item["stars"]), reverse=True
    )
    for project in ordered_projects:
        project_path = urllib.parse.quote(project["path"], safe="/")
        page_url = f"https://gitlab.com/{project_path}"
        if page_url not in purged_set and page_url not in existing_pages and page_url not in found_pages:
            found_pages.append(page_url)

    if ordered_projects:
        cursor = int(project_cursor or 0) % len(ordered_projects)
        scan_count = min(3, len(ordered_projects))
        scan_projects = (
            ordered_projects[cursor:] + ordered_projects[:cursor]
        )[:scan_count]
        next_cursor = (cursor + scan_count) % len(ordered_projects)
    else:
        scan_projects, next_cursor = [], 0

    for project in scan_projects:
        project_path = urllib.parse.quote(project["path"], safe="/")
        encoded_project = urllib.parse.quote(project["path"], safe="")
        tree_url = (
            f"https://gitlab.com/api/v4/projects/{encoded_project}/repository/tree?"
            + urllib.parse.urlencode({
                "ref": project["branch"],
                "recursive": "true",
                "per_page": 100,
                "page": 1,
            })
        )
        try:
            tree = _gitlab_api_get_json(tree_url, timeout=8)
        except Exception as exc:
            print(f"GitLab 仓库目录读取跳过: {project['path']} -> {exc}")
            continue
        if not isinstance(tree, list):
            continue

        encoded_branch = urllib.parse.quote(project["branch"], safe="")
        repo_live, repo_vod = [], []
        for node in tree:
            if not isinstance(node, dict) or node.get("type") != "blob":
                continue
            path = str(node.get("path", "")).strip()
            lower_path = path.lower()
            if not path or any(
                marker in lower_path
                for marker in ("readme", "license", "changelog", "notice", "requirements", "/test", "/sample", "/demo")
            ):
                continue

            is_live_file = lower_path.endswith((".m3u", ".m3u8")) or (
                lower_path.endswith(".txt")
                and any(marker in lower_path for marker in ("iptv", "live", "channel", "zhibo"))
            )
            is_vod_file = lower_path.endswith(".json") and any(
                marker in lower_path for marker in ("tvbox", "config", "source", "api")
            ) and not any(marker in lower_path for marker in ("package", "token", "proxy", "dc.json"))
            if not is_live_file and not is_vod_file:
                continue

            encoded_path = urllib.parse.quote(path, safe="/")
            raw_url = (
                f"https://gitlab.com/{project_path}/-/raw/{encoded_branch}/{encoded_path}"
            )
            clean_url = sanitize_discovered_url(raw_url)
            if not clean_url or clean_url in purged_set:
                continue
            if is_live_file and clean_url not in existing_live and clean_url not in found_live:
                repo_live.append(clean_url)
            elif is_vod_file and clean_url not in existing_vod and clean_url not in found_vod:
                repo_vod.append(clean_url)

        found_live.extend(repo_live[:2])
        found_vod.extend(repo_vod[:2])
        if len(found_live) >= 6 and len(found_vod) >= 6:
            break

    return found_pages[:6], found_live[:6], found_vod[:6], next_cursor


def _discover_cms_apis_from_github_code(purged_set, existing_cms, dead_hosts):
    """全网代码搜索最新提交中的苹果 CMS (/api.php/provide/vod) 采集接口地址"""
    if not os.environ.get("GITHUB_TOKEN", "").strip():
        return []
    found_apis = []
    try:
        q = '"api.php/provide/vod" extension:json'
        api_url = (
            "https://api.github.com/search/code?q="
            + urllib.parse.quote(q)
            + "&sort=indexed&order=desc&per_page=10"
        )
        data = _github_api_get_json(
            api_url,
            timeout=9,
            extra_accept="application/vnd.github.text-match+json",
        )
        items = data.get("items", []) if isinstance(data, dict) else []
        url_re = re.compile(r"https?://[A-Za-z0-9.-]+(?::\d+)?/[A-Za-z0-9._~/-]*provide/vod/?")
        for it in items:
            if not isinstance(it, dict):
                continue
            repo_name = str((it.get("repository") or {}).get("full_name", "")).lower()
            if "hmz0123/" in repo_name:
                continue
            fragments = [
                str(tm.get("fragment", ""))
                for tm in (it.get("text_matches") or [])
                if isinstance(tm, dict)
            ]
            for raw_u in url_re.findall("\n".join(fragments)):
                clean_u = sanitize_discovered_url(raw_u, dead_hosts)
                if not clean_u or is_invalid_site_url(clean_u):
                    continue
                norm_api = clean_u.split("?")[0].rstrip("/") + "/"
                if (
                    norm_api.rstrip("/") not in purged_set
                    and norm_api.rstrip("/") not in existing_cms
                    and norm_api not in found_apis
                ):
                    found_apis.append(norm_api)
                    if len(found_apis) >= 12:
                        return found_apis
    except Exception:
        pass
    return found_apis


def _valid_vod_source_sites(data):
    if not isinstance(data, dict) or not isinstance(data.get("sites"), list):
        return []
    valid, seen = [], set()
    for site in data["sites"]:
        if not isinstance(site, dict):
            continue
        key = str(site.get("key", "")).strip()
        name = str(site.get("name", "")).strip()
        api = str(site.get("api", "")).strip()
        if not key or not name or not api or "type" not in site:
            continue
        ext = site.get("ext", "")
        if is_invalid_site_url(api) or is_invalid_site_url(ext):
            continue
        signature = (key.lower(), api.rstrip("/").lower(), str(ext).strip().lower())
        if signature in seen:
            continue
        seen.add(signature)
        valid.append(site)
    return valid


def discover_new_upstream_sources(registry, seeds, settings, dead_hosts, extra_texts=None):
    registry_cfg = settings.get("registry", {})
    max_disc = int(registry_cfg.get("max_new_discoveries_per_run", 15))
    max_pages = max(
        len(set(seeds.get("discovery_pages", []))),
        int(registry_cfg.get("max_discovery_pages", 60)),
    )
    max_pages_per_run = max(1, int(registry_cfg.get("max_discovery_pages_per_run", 24)))
    purged_set = set(registry.get("purged_seeds", []))
    existing_live = {x["url"] for x in registry.get("live_sources", [])}
    existing_vod = {x["url"] for x in registry.get("vod_sources", [])}
    existing_cms = {x["api"].rstrip("/") for x in registry.get("cms_apis", [])}

    new_live, new_vod, new_cms, discovered_multi = [], [], [], []
    pages = list(dict.fromkeys(registry.get("discovery_pages", [])))

    if extra_texts is None:
        gh_new, deep_lives = _discover_github_active_repos(
            purged_set, set(pages), existing_live, dead_hosts
        )
        available_slots = max(0, max_pages - len(pages))
        accepted_gh_pages = [page for page in gh_new if page not in pages][:available_slots]
        if accepted_gh_pages:
            pages.extend(accepted_gh_pages)
            print(f"GitHub 活跃仓库自动巡检新增 {len(accepted_gh_pages)} 个发现源")
        for lu in deep_lives:
            if lu not in existing_live and lu not in purged_set:
                existing_live.add(lu)
                new_live.append(lu)
        if deep_lives:
            print(f"GitHub 仓库树深度扫描新增 {len(deep_lives)} 条直播源候选")

        gitlab_pages, gitlab_live, gitlab_vod, gitlab_cursor = _discover_gitlab_active_repos(
            purged_set,
            set(pages),
            existing_live,
            existing_vod,
            registry.get("gitlab_project_cursor", 0),
        )
        registry["gitlab_project_cursor"] = gitlab_cursor
        available_slots = max(0, max_pages - len(pages))
        accepted_gitlab_pages = [
            page for page in gitlab_pages if page not in pages
        ][:available_slots]
        if accepted_gitlab_pages:
            pages.extend(accepted_gitlab_pages)
            print(f"GitLab 活跃仓库自动巡检新增 {len(accepted_gitlab_pages)} 个发现源")
        for source_url in gitlab_live:
            if source_url not in existing_live and source_url not in purged_set:
                existing_live.add(source_url)
                new_live.append(source_url)
        for source_url in gitlab_vod:
            if source_url not in existing_vod and source_url not in purged_set:
                existing_vod.add(source_url)
                new_vod.append(source_url)

        seed_pages = list(dict.fromkeys(
            page for page in seeds.get("discovery_pages", []) if page not in purged_set
        ))
        registry["discovery_pages"] = list(dict.fromkeys(
            seed_pages
            + [
                page for page in pages
                if page not in seed_pages and page not in purged_set
            ]
        ))[:max_pages]
        pages = registry["discovery_pages"]
        code_cms = _discover_cms_apis_from_github_code(purged_set, existing_cms, dead_hosts)
        for cu in code_cms:
            if cu.rstrip("/") not in existing_cms and cu.rstrip("/") not in purged_set:
                existing_cms.add(cu.rstrip("/"))
                new_cms.append(cu)
        if code_cms:
            print(f"全网代码搜寻新增 {len(code_cms)} 个 CMS 采集接口候选")

    def _safe_fetch_discovery_page(page_u):
        try:
            return fetch_url_text(page_u, timeout=7)
        except Exception as e:
            print(f"发现页抓取跳过: {page_u} -> {e}")
            return ""

    fetched_pages = []
    if extra_texts is None and pages:
        cursor = int(registry.get("discovery_page_cursor", 0) or 0) % len(pages)
        scan_count = min(max_pages_per_run, len(pages))
        scan_pages = (pages[cursor:] + pages[:cursor])[:scan_count]
        registry["discovery_page_cursor"] = (cursor + scan_count) % len(pages)
        fetched_pages = run_parallel(_safe_fetch_discovery_page, scan_pages, workers=10)
    corpus_texts = list(extra_texts or []) + [txt for txt in fetched_pages if txt]

    url_pattern = re.compile(
        r"https?://[A-Za-z0-9.-]+/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=-]+"
    )

    for text in corpus_texts:
        for raw_u in url_pattern.findall(text):
            u = sanitize_discovered_url(raw_u, dead_hosts)
            if (
                not u
                or u in purged_set
                or u.rstrip("/") in purged_set
                or is_invalid_site_url(u)
                or "hmz0123/hmz-auto-iptv-sources" in u
            ):
                continue
            lower_u = u.lower()
            if any(k in lower_u for k in ("dc.json", "dc.txt", "duocang", "多仓")):
                discovered_multi.append(u)
            elif lower_u.endswith((".m3u", ".m3u8")) and u not in existing_live:
                existing_live.add(u)
                new_live.append(u)
            elif (
                lower_u.endswith(".txt")
                and any(k in lower_u for k in LIVE_TXT_URL_KEYWORDS)
                and u not in existing_live
            ):
                # 发现页中的 TXT 直播列表（口径同仓库树扫描），候选仍须过抓取与频道门禁
                existing_live.add(u)
                new_live.append(u)
            elif (
                lower_u.endswith(".json")
                and any(
                h in lower_u
                for h in ("raw.githubusercontent.com", "gitlab.com", "gitee.com", "kstore.", "jihulab.com", "gitea.com")
                )
                and u not in existing_vod
            ):
                existing_vod.add(u)
                new_vod.append(u)
            elif CMS_API_URL_PATTERN.search(lower_u):
                clean_api = u.split("?")[0].rstrip("/") + "/"
                if clean_api.rstrip("/") not in existing_cms and clean_api.rstrip("/") not in purged_set:
                    existing_cms.add(clean_api.rstrip("/"))
                    new_cms.append(clean_api)

    if extra_texts is None:
        pool = list(seeds.get("multi_repo_urls", [])) + (
            random.sample(discovered_multi, min(3, len(discovered_multi)))
            if discovered_multi
            else []
        )
        multi_entries = _extract_multi_repo_entries(list(dict.fromkeys(pool)), dead_hosts)
        for lbl, sub_u in multi_entries:
            if sub_u in purged_set or "xhztv.top/xhz" in sub_u:
                continue
            for grp in seeds.get("tvbox_vod_groups", []):
                kws = [k.lower() for k in grp.get("keywords", [grp["name"]])]
                if any(k in lbl for k in kws) and sub_u not in grp.get("urls", []):
                    grp["urls"] = [sub_u] + grp.get("urls", [])
            if sub_u not in existing_vod:
                existing_vod.add(sub_u)
                new_vod.append(sub_u)

    return new_live[:max_disc], new_vod[:max_disc], new_cms[:max_disc]


def fetch_ziyuanzu_cms_candidates(settings):
    """拉取资源组高可用苹果CMS接口（支持本地快照容灾，全量版不做成人限制）"""
    cache_dir = settings.get("cache_dir", "cache")
    cache_file = os.path.join(cache_dir, "ziyuanzu_cms.json")
    cms_kws = settings.get("pinned", {}).get("cms_keywords", [])
    raw_data, from_cache = None, False
    try:
        txt = fetch_url_text(settings.get("urls", {}).get("ziyuanzu_cms", ""), timeout=10)
        parsed = parse_json_lenient(txt)
        if parsed:
            raw_data = parsed
            os.makedirs(cache_dir, exist_ok=True)
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(parsed, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"资源组 CMS 接口拉取失败，读取本地缓存快照: {e}")

    if raw_data is None and os.path.exists(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                raw_data, from_cache = json.load(f), True
        except Exception:
            pass

    if not raw_data:
        return []
    entries = (
        raw_data
        if isinstance(raw_data, list)
        else (
            raw_data.get("interfaces")
            or raw_data.get("data")
            or raw_data.get("list")
            or raw_data.get("sites")
            or []
        )
    )
    candidates, seen_apis = [], set()
    for idx, item in enumerate(entries):
        if not isinstance(item, dict) or str(item.get("apiType", "json")).strip().lower() not in (
            "",
            "json",
        ):
            continue
        raw_api = str(item.get("api", "")).strip()
        if not raw_api.startswith(("http://", "https://")) or is_invalid_site_url(raw_api):
            continue
        clean_api = raw_api.split("?")[0].rstrip("/") + "/"
        if clean_api.rstrip("/") in seen_apis:
            continue
        total_res = int(item.get("totalResources", 0) or 0)
        if 0 < total_res < 500:
            continue
        seen_apis.add(clean_api.rstrip("/"))
        host_prefix = re.sub(
            r"[^a-zA-Z0-9]", "", urllib.parse.urlsplit(clean_api).netloc
        )[:14]
        cats = item.get("categories") or []
        site_name = str(item.get("name", "")).strip() or f"资源组_{idx + 1}"
        candidates.append(
            {
                "key": f"zyz_{host_prefix or idx}",
                "name": site_name,
                "api": clean_api,
                "categories": cats if isinstance(cats, list) else [str(cats)],
                "origin": "discovered",
                "fail_streak": 0,
                "latency": 999,
                "health_score": max(65.0, _initial_cms_health_score(site_name, clean_api, cms_kws)),
                "last_ok_at": "",
                **source_tracking_metadata(
                    clean_api,
                    cst_now_str(),
                    provider="CMS API 域名",
                ),
            }
        )
    print(
        f"资源组 CMS 接口加载完成（{'本地缓存快照' if from_cache else '在线实时'}）："
        f"有效候选 {len(candidates)} 个"
    )
    return candidates


def collect_vod_and_update_registry(
    registry, new_vod_urls, new_cms_apis, settings, seeds, rules
):
    now_str = cst_now_str()
    cache_dir = settings.get("cache_dir", "cache")
    reg_cfg = settings.get("registry", {})
    max_seed_suspend = int(reg_cfg.get("max_seed_suspend_streak", 6))
    max_disc_fail = int(reg_cfg.get("max_discovered_fail_streak", 3))
    purged_set = set(registry.get("purged_seeds", []))
    junk_kws = rules.get("junk_keywords", [])
    pan_kws = rules.get("pan_keywords", [])
    cms_kws = settings.get("pinned", {}).get("cms_keywords", [])

    vod_items = registry.get("vod_sources", [])
    existing_vod = {x["url"] for x in vod_items}
    for u in new_vod_urls:
        if u not in existing_vod and u not in purged_set:
            vod_items.append(
                {
                    "url": u,
                    "origin": "discovered",
                    "fail_streak": 0,
                    "latency": 999,
                    "valid_items": 0,
                    "yield_rate": 1.0,
                    "last_ok_at": "",
                    **source_tracking_metadata(u, now_str),
                }
            )
            existing_vod.add(u)

    cms_map = {
        x["api"].rstrip("/"): dict(x)
        for x in registry.get("cms_apis", [])
        if x.get("api")
    }
    for api_u in new_cms_apis:
        norm = api_u.rstrip("/")
        if norm not in purged_set and api_u not in purged_set:
            cms_map.setdefault(
                norm,
                {
                    "key": f"disc_{len(cms_map)}",
                    "name": f"发现站_{len(cms_map)}",
                    "api": api_u,
                    "origin": "discovered",
                    "fail_streak": 0,
                    "latency": 999,
                    "health_score": _initial_cms_health_score("", api_u, cms_kws),
                    "last_ok_at": "",
                    **source_tracking_metadata(api_u, now_str, provider="CMS API 域名"),
                },
            )

    backup_map = {}
    canonical_ids = []
    for g in seeds.get("tvbox_vod_groups", []):
        g_urls = [u for u in g.get("urls", []) if u and u not in purged_set]
        if not g_urls:
            continue
        cid = canonical_cache_id(g.get("id") or g.get("name") or "src")
        canonical_ids.append(cid)
        entry_tuple = (cid, g.get("name", cid), g_urls)
        for gu in g_urls:
            backup_map[gu] = entry_tuple
        if not any(gu in existing_vod for gu in g_urls):
            primary_u = g_urls[0]
            vod_items.append(
                {
                    "url": primary_u,
                    "origin": "seed",
                    "fail_streak": 0,
                    "latency": 999,
                    "valid_items": 0,
                    "yield_rate": 1.0,
                    "last_ok_at": "",
                    **source_tracking_metadata(primary_u, now_str),
                }
            )
            existing_vod.add(primary_u)

    _cleanup_alias_cache_files(cache_dir, canonical_ids)

    tvbox_base, extra_sites, all_parses, raw_texts, source_stats = {}, [], [], [], []
    seen_repo_fps = []
    processed_groups = set()
    dyn_groups = registry.get("dynamic_vod_groups")
    if not isinstance(dyn_groups, dict):
        dyn_groups = {}

    vod_sorted = sorted(
        vod_items,
        key=lambda x: (x["url"] not in backup_map, x.get("origin") != "seed"),
    )
    for idx, src in enumerate(vod_sorted):
        url = src["url"]
        is_prio = url in backup_map
        if is_prio:
            sid, sname, candidates = backup_map[url]
            if sid in processed_groups:
                continue
            processed_groups.add(sid)
        else:
            if (
                src.get("origin") == "seed"
                and int(src.get("fail_streak", 0)) >= max_seed_suspend
                and idx % 2 == 1
            ):
                continue
            sid = (
                re.sub(
                    r"[^a-zA-Z0-9]", "", urllib.parse.urlsplit(url).netloc
                )[:12]
                or "src"
            )
            sname, candidates = url.split("/")[-1], [url]

        fetched = None
        last_failure_category = "invalid_config"
        for c_idx, cand_u in enumerate(candidates):
            t0 = time.time()
            try:
                raw_txt = fetch_url_text(
                    cand_u,
                    timeout=9,
                    prefer_okhttp=("raw.githubusercontent.com" not in cand_u),
                )
                last_failure_category = "invalid_config"
                lat = round((time.time() - t0) * 1000)
                data = parse_json_lenient(raw_txt)
                valid_sites = _valid_vod_source_sites(data)
                if len(valid_sites) >= 3:
                    data["sites"] = valid_sites
                    if is_prio:
                        os.makedirs(cache_dir, exist_ok=True)
                        with open(
                            os.path.join(cache_dir, f"{sid}.json"), "w", encoding="utf-8"
                        ) as f:
                            json.dump(
                                {"used_url": cand_u, "data": data},
                                f,
                                ensure_ascii=False,
                                indent=2,
                            )
                        prev_dyn = dyn_groups.get(sid, [])
                        merged_dyn = [cand_u] + [
                            u for u in (prev_dyn + candidates) if u != cand_u and u not in purged_set
                        ]
                        dyn_groups[sid] = merged_dyn[:6]
                    fetched = (cand_u, lat, raw_txt, data, False)
                    break
            except Exception as exc:
                last_failure_category = classify_source_error(exc)
                if c_idx < len(candidates) - 1:
                    time.sleep(0.25)

        if fetched is None and is_prio:
            snap_path = os.path.join(cache_dir, f"{sid}.json")
            if os.path.exists(snap_path):
                try:
                    with open(snap_path, "r", encoding="utf-8") as f:
                        snap = json.load(f)
                        snap_data = snap.get("data", {})
                        valid_sites = _valid_vod_source_sites(snap_data)
                        if len(valid_sites) >= 3:
                            snap_data["sites"] = valid_sites
                            fetched = (snap.get("used_url", url), 650, "", snap_data, True)
                except Exception:
                    pass

        if fetched is None:
            src["fail_streak"] = int(src.get("fail_streak", 0)) + 1
            record_source_check(
                src, now_str, "invalid", last_failure_category, valid_items=0
            )
            if is_prio:
                source_stats.append(
                    {
                        "id": sid,
                        "name": sname,
                        "ok": False,
                        "cached": False,
                        "fail_streak": src["fail_streak"],
                        "latency": 999,
                        "total": 0,
                        "pan": 0,
                        "priority": True,
                    }
                )
            continue

        used_url, lat, raw_text, data, from_cache = fetched
        sites = data.get("sites", [])
        cur_sigs = {
            f"{str(s.get('api', '')).strip().rstrip('/')}|"
            f"{str(s.get('ext', '')).strip().rstrip('/')[:64]}"
            for s in sites
            if isinstance(s, dict) and s.get("api")
        }
        if not is_prio and src.get("origin") != "seed" and cur_sigs:
            if any(
                len(cur_sigs & prev) / max(1, len(cur_sigs)) > 0.85 for prev in seen_repo_fps
            ):
                src["fail_streak"] = max_disc_fail
                record_source_check(
                    src, now_str, "invalid", "duplicate_config", valid_items=len(sites)
                )
                continue
        if cur_sigs:
            seen_repo_fps.append(cur_sigs)

        if from_cache:
            src.update(
                {
                    "fail_streak": int(src.get("fail_streak", 0)) + 1,
                    "latency": lat,
                    "valid_items": len(sites),
                }
            )
            record_source_check(
                src,
                now_str,
                "cached",
                last_failure_category,
                valid_items=len(sites),
            )
        else:
            src.update(
                {"fail_streak": 0, "latency": lat, "valid_items": len(sites)}
            )
            record_source_check(src, now_str, "valid", valid_items=len(sites))
        if raw_text:
            raw_texts.append(raw_text)
        if not tvbox_base and data.get("wallpaper"):
            tvbox_base = data

        up_spider = resolve_relative_url(used_url, data.get("spider", ""))
        extracted_cnt, pan_cnt = 0, 0
        for s in sites:
            if not isinstance(s, dict) or is_junk_or_ad_site(s, junk_kws):
                continue
            sc = dict(s)
            sc["name"] = normalize_site_display_name(sc.get("name", "TVBox站"))
            if is_junk_or_ad_site(sc, junk_kws):
                continue
            api = str(sc.get("api", "")).strip()
            ext = sc.get("ext", "")
            if is_invalid_site_url(api) or is_invalid_site_url(ext):
                continue
            s_jar = resolve_relative_url(used_url, sc.get("jar", "")) or (
                up_spider if api.startswith("csp_") else ""
            )
            if s_jar:
                sc["jar"] = s_jar
            if isinstance(ext, str):
                sc["ext"] = resolve_relative_url(used_url, ext)
            sc.update(
                {
                    "_src_url": url,
                    "_src_id": sid,
                    "_src_latency": lat,
                    "_is_priority": is_prio,
                }
            )

            norm_api = api.rstrip("/")
            if (
                sc.get("type") in (0, 1)
                and api.startswith("http")
                and norm_api not in cms_map
                and norm_api not in purged_set
            ):
                cms_map[norm_api] = {
                    "key": sc.get("key") or f"t_{len(cms_map)}",
                    "name": sc["name"],
                    "api": api,
                    "origin": "discovered",
                    "fail_streak": 0,
                    "latency": 999,
                    "health_score": _initial_cms_health_score(sc["name"], api, cms_kws),
                    "last_ok_at": "",
                    **source_tracking_metadata(
                        api,
                        now_str,
                        provider=src.get("discovery_provider")
                        or source_tracking_metadata(used_url).get("discovery_provider"),
                    ),
                }
                extracted_cnt += 1
            elif not api.startswith(".") and "./" not in str(sc.get("ext", "")):
                extra_sites.append(sc)
                extracted_cnt += 1
                if is_pan_site(sc, pan_kws, junk_kws):
                    pan_cnt += 1

        src["yield_rate"] = round(extracted_cnt / max(1, len(sites)), 2)
        all_parses.extend(data.get("parses", []))
        if is_prio:
            source_stats.append(
                {
                    "id": sid,
                    "name": sname,
                    "ok": True,
                    "cached": from_cache,
                    "fail_streak": src["fail_streak"],
                    "latency": lat,
                    "total": extracted_cnt,
                    "pan": pan_cnt,
                    "priority": True,
                }
            )

    registry["dynamic_vod_groups"] = dyn_groups
    registry["vod_sources"] = vod_sorted
    return cms_map, tvbox_base, extra_sites, all_parses, raw_texts, source_stats


def _is_recently_healthy_cms(item, now_ts):
    """判断是否属于近 6 小时内已验证通过且高健康度（>=85）的稳定接口"""
    if int(item.get("fail_streak", 0)) > 0:
        return False
    if float(item.get("health_score", 0) or 0) < 85.0:
        return False
    if not item.get("fingerprint"):
        return False
    last_ok = str(item.get("last_ok_at", "")).strip()
    if not last_ok:
        return False
    try:
        dt = datetime.fromisoformat(last_ok.replace("Z", "+00:00"))
        return (now_ts - dt.timestamp()) < 21600
    except Exception:
        return False


def test_and_dedup_cms(cms_map, settings):
    """
    并发测速 CMS 接口 + 历史健康度（EMA）自适应加权 + 增量快速探活 + 指纹合并镜像站
    （探活缓存首页分类与质量标记；第二屏精选资格由 builder 验证真实分类列表内容）
    """
    th = settings.get("thresholds", {})
    timeout = int(th.get("timeout", 5))
    workers = int(th.get("cms_workers", th.get("max_workers", 24)))
    now_dt = datetime.now(timezone.utc)
    now_str = cst_now_str()
    now_ts = now_dt.timestamp()
    for item in cms_map.values():
        ensure_source_tracking(item, "cms_apis")

    def check_cms(site):
        sep = "&" if "?" in site["api"] else "?"
        test_url = f"{site['api']}{sep}ac=list&pg=1"
        is_fast_probe = _is_recently_healthy_cms(site, now_ts)
        probe_timeout = min(timeout, 3.5) if is_fast_probe else timeout
        attempts = 1 if is_fast_probe else 2
        error_category = "invalid_response"

        for attempt in range(attempts):
            t0 = time.time()
            try:
                text = fetch_url_text(test_url, timeout=probe_timeout)
                error_category = "invalid_response"
                lat = round((time.time() - t0) * 1000)
                stripped = text.strip()
                if stripped.startswith("{"):
                    data = parse_json_lenient(stripped)
                    if isinstance(data, dict) and (data.get("list") or data.get("class")):
                        classes = data.get("class") or []
                        vod_items_list = data.get("list") or []
                        valid_raw_classes = [
                            {
                                "type_id": str(c.get("type_id", "")).strip(),
                                "type_name": str(c.get("type_name", "")).strip(),
                            }
                            for c in classes
                            if isinstance(c, dict)
                            and str(c.get("type_id", "")).strip()
                            and str(c.get("type_name", "")).strip()
                        ]
                        live_cats = [c["type_name"] for c in valid_raw_classes]
                        if live_cats:
                            site["categories"] = list(
                                dict.fromkeys(list(site.get("categories") or []) + live_cats)
                            )
                        site["_raw_classes"] = valid_raw_classes

                        cls_names_blob = " ".join(c["type_name"] for c in valid_raw_classes)
                        site["_has_valid_hub_content"] = (
                            isinstance(vod_items_list, list)
                            and len(vod_items_list) >= 10
                            and len(valid_raw_classes) >= 4
                            and any(kw in cls_names_blob for kw in ("电影", "剧", "动漫", "综艺"))
                        )

                        cls_sig = ",".join(
                            f"{c['type_id']}:{c['type_name']}"
                            for c in valid_raw_classes[:15]
                        )
                        titles = "|".join(
                            str(x.get("vod_name", ""))[:16]
                            for x in vod_items_list[:5]
                            if isinstance(x, dict)
                        )
                        site["latency"] = lat
                        site["fingerprint"] = hashlib.md5(
                            f"json|{cls_sig}|{titles}".encode("utf-8")
                        ).hexdigest()[:16]
                        return site, "valid", ""
                elif "<rss" in stripped and "<list" in stripped:
                    site["latency"] = lat
                    site["_has_valid_hub_content"] = False
                    site["fingerprint"] = hashlib.md5(
                        stripped[:2048].encode("utf-8")
                    ).hexdigest()[:16]
                    return site, "valid", ""
            except Exception as exc:
                error_category = classify_source_error(exc)
                if attempt < attempts - 1:
                    time.sleep(0.1)
                continue
        return site, "unavailable", error_category

    check_results = run_parallel(check_cms, [dict(x) for x in cms_map.values()], workers)
    checks_by_api = {}
    val_list = []
    for checked_site, result, error_category in check_results:
        norm_api = checked_site["api"].rstrip("/")
        checks_by_api[norm_api] = (result, error_category)
        if result == "valid":
            val_list.append(checked_site)
    valid_map = {x["api"].rstrip("/"): x for x in val_list}

    for norm_api, item in cms_map.items():
        prev_score = float(item.get("health_score", 75.0 if item.get("origin") == "seed" else 60.0))
        if norm_api in valid_map:
            cur_lat = int(valid_map[norm_api]["latency"])
            inst_score = max(55.0, min(100.0, 100.0 - (cur_lat / 35.0)))
            new_score = round(prev_score * 0.75 + inst_score * 0.25, 1)
            item.update(
                {
                    "fail_streak": 0,
                    "latency": cur_lat,
                    "health_score": new_score,
                    "fingerprint": valid_map[norm_api].get("fingerprint", item.get("fingerprint", "")),
                    "last_ok_at": now_str,
                }
            )
            record_source_check(item, now_str, "valid")
            valid_map[norm_api]["_health_score"] = new_score
            if valid_map[norm_api].get("categories"):
                item["categories"] = valid_map[norm_api]["categories"]
        else:
            new_score = round(max(0.0, prev_score * 0.80 - 8.0), 1)
            item["fail_streak"] = int(item.get("fail_streak", 0)) + 1
            item["health_score"] = new_score
            result, error_category = checks_by_api.get(
                norm_api, ("unavailable", "request_error")
            )
            record_source_check(
                item,
                now_str,
                "invalid" if error_category == "invalid_response" else "unavailable",
                error_category,
            )

    best_by_fp, passthrough = {}, []
    for s in val_list:
        fp = s.get("fingerprint")
        eff_score = s.get("latency", 888) - (s.get("_health_score", 60.0) - 60.0) * 3.0
        s["_eff_rank"] = eff_score
        if not fp:
            passthrough.append(s)
        elif fp not in best_by_fp or eff_score < best_by_fp[fp]["_eff_rank"]:
            best_by_fp[fp] = s

    deduped = sorted(
        list(best_by_fp.values()) + passthrough,
        key=lambda x: x.get("_eff_rank", x.get("latency", 888)),
    )
    print(
        f"CMS 测速与指纹去重完成：有效 {len(val_list)} 个 -> "
        f"合并镜像后保留 {len(deduped)} 个"
    )
    return deduped
