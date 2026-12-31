import json
import os
import random
import re
import time
import urllib.parse
import urllib.request
from core.utils import (
    DEFAULT_DEAD_OR_JUNK_WORDS,
    HEADERS,
    OKHTTP_HEADERS,
    SRC_LATENCY_DEFAULT_MS,
    SOURCE_ERROR_LABELS,
    append_cache_buster,
    cst_now_str,
    fetch_url_text,
    idn_encode,
    is_invalid_site_url,
    is_pan_site,
    parse_json_lenient,
    resolve_relative_url,
    rewrite_github_raw_with_proxy,
    run_parallel,
    sanitize_sites_unified,
    site_latency_ms,
    summarize_provider_health,
)
from core.artifacts import atomic_write_batch, atomic_write_json

GH_RAW = "https://raw.githubusercontent.com"

BUILTIN_PROXY_RADAR_URLS = [
    "https://ghproxy.link/",
    "https://ghfast.top/",
]

DEFAULT_CLOUD_DRIVE_PATH = "tvfan/Cloud-drive.txt"

SPECIAL_SITE_KEYWORDS = (
    "动漫", "番剧", "短剧", "爽剧", "体育", "球赛",
    "听书", "相声", "小品", "戏曲", "少儿", "纪录", "演唱会", "磁力",
)

HOME_CATEGORY_SPECS = [
    ("1", "热门电影", ("电影", "动作片", "喜剧片", "科幻片", "爱情片", "剧情片", "悬疑片", "战争片")),
    ("2", "热播剧集", ("电视剧", "国产剧", "连续剧", "欧美剧", "日韩剧", "韩剧", "港剧", "台剧")),
    ("3", "4K蓝光", ("4K", "4k", "蓝光", "杜比", "臻彩")),
    ("4", "高分动漫", ("动漫", "国产动漫", "日韩动漫", "欧美动漫", "动画")),
    ("5", "王牌综艺", ("综艺", "大陆综艺", "港台综艺", "日韩综艺", "欧美综艺")),
    ("6", "精品纪录片", ("纪录片", "记录片", "探索", "自然", "历史")),
]

PREFERRED_CMS_CATEGORIES = [
    "电影", "电视剧", "4K电影", "4K剧集", "4K蓝光",
    "国产剧", "欧美剧", "日韩剧", "港台剧",
    "动作片", "科幻片", "悬疑片", "喜剧片", "爱情片", "剧情片",
    "动漫", "国产动漫", "日韩动漫", "欧美动漫",
    "综艺", "大陆综艺", "日韩综艺", "港台综艺",
    "纪录片", "记录片",
]

CMS_CATEGORY_PROBE_LIMIT = 3
CMS_CATEGORY_PROBE_TIMEOUT = 2.0
CMS_CATEGORY_MIN_ITEMS = 3

HOME_BLOCKED_KEYWORDS = (
    "短剧", "爽剧", "微短剧", "短片", "解说", "预告", "花絮",
    "伦理", "福利", "写真", "里番", "理论", "午夜", "擦边",
    "重生之", "离婚后", "霸总", "战神", "龙王", "医圣", "神豪", "闪婚", "娇宠", "白眼狼",
)

CLEAN_TITLE_NOISE_RE = re.compile(
    r"[\[\(（【](?:4k|2160p?|1080p?|720p?|hd|bd|tc|ts|抢先版?|枪版|国语|粤语|中字|双字|完结|更新至\d+集?|全\d+集?)[\]\)）】]",
    flags=re.IGNORECASE,
)


def _clean_vod_title_for_search(raw_title):
    title = str(raw_title or "").strip()
    title = CLEAN_TITLE_NOISE_RE.sub("", title).strip()
    title = re.sub(
        r"\s+(?:4k|2160p?|1080p?|720p?|hd|tc|ts|国语中字|双语字幕|高清版)$",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip()
    return title


def _is_blocked_home_vod(vod_name, type_name="", remarks=""):
    blob = f"{vod_name} {type_name} {remarks}".lower()
    if any(k.lower() in blob for k in HOME_BLOCKED_KEYWORDS):
        return True
    m = re.search(r"全(\d+)集", str(remarks))
    if m and int(m.group(1)) >= 65 and "动漫" not in blob and "动画" not in blob:
        return True
    return False


def _filter_cms_site_categories(site, preserve_native=False):
    sc = dict(site)
    if sc.get("type") != 1 or preserve_native:
        return sc
    raw_cats = sc.get("categories")
    if isinstance(raw_cats, list) and raw_cats:
        filtered = [
            c for c in raw_cats
            if isinstance(c, str) and not any(bk in c for bk in ("短剧", "短片", "伦理", "福利", "理论", "解说", "里番", "写真"))
        ]
        ordered = [c for c in PREFERRED_CMS_CATEGORIES if c in filtered]
        rest = [c for c in filtered if c not in ordered]
        merged = ordered + rest
        if merged:
            sc["categories"] = merged[:18]
    else:
        sc["categories"] = list(PREFERRED_CMS_CATEGORIES[:15])
    return sc


def _probe_cms_first_screen_and_categories(site, timeout=4.0):
    api = str(site.get("api", "")).strip()
    if not api.startswith(("http://", "https://")) or site.get("type") != 1:
        return (False, 0, 9999)
    cached = site.get("_second_screen_probe")
    if isinstance(cached, dict):
        cached_latency = cached.get("latency")
        return (
            bool(cached.get("ok")),
            int(cached.get("pic_count", 0) or 0),
            int(cached_latency if cached_latency is not None else 9999),
        )

    def _remember(result, reason=""):
        site["_second_screen_probe"] = {
            "ok": result[0],
            "pic_count": result[1],
            "latency": result[2],
            "reason": reason,
        }
        return result

    def _list_url(type_id=None):
        parts = urllib.parse.urlsplit(api)
        query = [
            (key, value)
            for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if key.lower() not in ("ac", "pg", "t")
        ]
        query.extend((("ac", "list"), ("pg", "1")))
        if type_id is not None:
            query.append(("t", str(type_id)))
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(query), parts.fragment)
        )

    def _valid_classes(payload):
        classes = []
        seen_ids = set()
        for source in (payload.get("class"), site.get("_raw_classes")):
            if not isinstance(source, list):
                continue
            for item in source:
                if not isinstance(item, dict):
                    continue
                type_id = str(item.get("type_id", "")).strip()
                type_name = str(item.get("type_name", "")).strip()
                if (
                    not type_id
                    or type_id == "0"
                    or not type_name
                    or type_id in seen_ids
                    or any(word in type_name for word in HOME_BLOCKED_KEYWORDS)
                    or any(word in type_name for word in ("全部", "最新", "热门", "推荐", "首页"))
                ):
                    continue
                seen_ids.add(type_id)
                classes.append((type_id, type_name))
        return classes[:CMS_CATEGORY_PROBE_LIMIT]

    def _category_item_count(payload):
        items = payload.get("list")
        if not isinstance(items, list):
            return 0
        return sum(
            1
            for item in items
            if isinstance(item, dict)
            and str(item.get("vod_id", "")).strip()
            and str(item.get("vod_name", "")).strip()
        )

    t0 = time.time()
    try:
        txt = fetch_url_text(_list_url(), timeout=timeout)
        lat = round((time.time() - t0) * 1000)
        parsed = parse_json_lenient(txt)
        if not isinstance(parsed, dict):
            return _remember((False, 0, lat))
        items = parsed.get("list")
        if not isinstance(items, list) or not items:
            return _remember((False, 0, lat))

        valid_pic_cnt = 0
        for it in items[:20]:
            if not isinstance(it, dict):
                continue
            vname = str(it.get("vod_name", "")).strip()
            vpic = str(it.get("vod_pic", "")).strip()
            if (
                vname
                and vpic.startswith(("http://", "https://"))
                and not any(bad in vpic.lower() for bad in ("nopic", "default", "404", "error", "blank"))
            ):
                valid_pic_cnt += 1

        if valid_pic_cnt < 6:
            return _remember((False, valid_pic_cnt, lat))

        classes = _valid_classes(parsed)
        if len(classes) < 2:
            return _remember(
                (False, valid_pic_cnt, lat),
                f"仅有 {len(classes)} 个可抽测的有效分类，至少需要 2 个分类样本",
            )

        category_timeout = min(float(timeout), CMS_CATEGORY_PROBE_TIMEOUT)
        # 分类探测改为并发，避免「站点级并发、分类级串行」的二次瓶颈
        # （最坏 16 站 × 3 分类 = 48 次串行请求可缩短为并发一批完成）

        def _probe_one_category(type_id):
            category_t0 = time.time()
            try:
                category_txt = fetch_url_text(
                    _list_url(type_id),
                    timeout=category_timeout,
                )
                category_lat = round((time.time() - category_t0) * 1000)
                category_data = parse_json_lenient(category_txt)
                item_count = (
                    _category_item_count(category_data)
                    if isinstance(category_data, dict)
                    else 0
                )
                return category_lat, item_count >= CMS_CATEGORY_MIN_ITEMS
            except Exception:
                return round((time.time() - category_t0) * 1000), False

        category_results = run_parallel(
            _probe_one_category,
            [type_id for type_id, _ in classes],
            workers=min(8, len(classes) or 1),
        )
        category_latencies = [lat for lat, _ in category_results]
        valid_category_count = sum(1 for _, ok in category_results if ok)

        observed_lat = max([lat] + category_latencies)
        required_category_count = max(2, (2 * len(classes) + 2) // 3)
        if valid_category_count < required_category_count:
            return _remember(
                (False, valid_pic_cnt, observed_lat),
                f"抽测 {len(classes)} 个分类，仅 {valid_category_count} 个各有至少 "
                f"{CMS_CATEGORY_MIN_ITEMS} 部有效影片，"
                f"至少需要 {required_category_count} 个",
            )
        return _remember((True, valid_pic_cnt, observed_lat))
    except Exception:
        return _remember((False, 0, 9999))


def _select_second_screen_cms(cms_candidates, home_kws, cms_kws, prefix="🔍片库精选·"):
    if not cms_candidates:
        return None

    probe_pool = cms_candidates[:16]

    def _check(idx_site):
        idx, s = idx_site
        ok, pic_cnt, lat = _probe_cms_first_screen_and_categories(s, timeout=3.0)
        return (idx, ok, pic_cnt, lat)

    results = run_parallel(_check, list(enumerate(probe_pool)), workers=8)
    valid_hits = []
    for idx, ok, pic_cnt, lat in results:
        if ok and lat < 3500:
            s = probe_pool[idx]
            spd = float(s.get("_seg_speed_kbs", 0) or 0)
            is_kw = _match_keywords(s, home_kws) or _match_keywords(s, cms_kws)
            api_str = str(s.get("api", "")).lower()
            is_preferred_domain = any(p in api_str for p in ("lzizy", "guangsu", "hongniu", "jszy"))

            valid_hits.append((
                not is_preferred_domain,
                not is_kw,
                spd <= 0,
                lat,
                -pic_cnt,
                idx,
                s,
            ))

    if not valid_hits:
        probe_reasons = [
            str(probe_pool[idx].get("_second_screen_probe", {}).get("reason", "")).strip()
            for idx, ok, _, _ in results
            if not ok and isinstance(probe_pool[idx].get("_second_screen_probe"), dict)
        ]
        reason = next((item for item in probe_reasons if item), "")
        if reason:
            print(f"第二屏精选未添加：{reason}；没有候选同时通过首页海报和响应速度验证。")
        else:
            print("第二屏精选未添加：候选未同时通过首页海报、真实分类内容和响应速度验证。")
        return None

    valid_hits.sort()
    chosen = dict(valid_hits[0][6])

    raw_name = re.sub(r"^[⚡🔍🎬👑💎]+", "", str(chosen.get("name", ""))).strip()
    raw_name = re.sub(r"\(.*?\)", "", raw_name).strip()
    chosen["name"] = f"{prefix}{raw_name}"
    chosen["searchable"] = 1
    chosen["quickSearch"] = 1
    chosen["filterable"] = 1
    return chosen


def generate_static_home_feed(ordered_sites, settings, output_path="home.json", defer_write=False):
    repo_owner_path = settings.get("repo_owner_path", "hmz0123/hmz-auto-iptv-sources").strip("/")
    repo_branch = settings.get("repo_branch", "main").strip("/")
    candidates = [
        s for s in (ordered_sites or [])
        if isinstance(s, dict)
        and s.get("type") == 1
        and int(s.get("quickSearch", 0) or 0) == 1
        and str(s.get("api", "")).startswith(("http://", "https://"))
    ][:12]

    per_bucket_cap = 8
    buckets = {cid: [] for cid, _, _ in HOME_CATEGORY_SPECS}
    seen_titles = set()

    for site in candidates:
        if all(len(buckets[cid]) >= per_bucket_cap for cid in buckets):
            break
        base_api = re.sub(r"[?&]ac=list.*", "", str(site.get("api", "")).rstrip("/"))
        sep = "&" if "?" in base_api else "?"
        raw_classes = site.get("_raw_classes") or []
        cat_id_map = {}
        for item in raw_classes:
            if not isinstance(item, dict):
                continue
            t_id = str(item.get("type_id", "")).strip()
            t_name = str(item.get("type_name", "")).strip()
            if not t_id or not t_name or any(bk in t_name for bk in HOME_BLOCKED_KEYWORDS):
                continue
            for cid, _, aliases in HOME_CATEGORY_SPECS:
                if cid not in cat_id_map and any(a == t_name or a in t_name for a in aliases):
                    cat_id_map[cid] = t_id
                    break

        fetch_targets = list(cat_id_map.items()) if cat_id_map else [("1", "")]
        for cid, remote_tid in fetch_targets:
            if len(buckets[cid]) >= per_bucket_cap:
                continue
            q_url = f"{base_api}{sep}ac=detail&pg=1" + (f"&t={urllib.parse.quote(remote_tid)}" if remote_tid else "")
            try:
                txt = fetch_url_text(q_url, timeout=4.5)
                parsed = parse_json_lenient(txt)
                items = parsed.get("list") if isinstance(parsed, dict) else []
                if not isinstance(items, list):
                    continue
                for v in items:
                    if not isinstance(v, dict):
                        continue
                    raw_vname = str(v.get("vod_name", "")).strip()
                    type_lbl = str(v.get("type_name", "")).strip()
                    remark = str(v.get("vod_remarks", "")).strip()

                    if _is_blocked_home_vod(raw_vname, type_lbl, remark):
                        continue

                    clean_name = _clean_vod_title_for_search(raw_vname)
                    pic = str(v.get("vod_pic", "")).strip()
                    if not clean_name or len(clean_name) < 2 or not pic.startswith(("http://", "https://")):
                        continue
                    if clean_name in seen_titles:
                        continue

                    target_cid = cid
                    if not cat_id_map:
                        matched = False
                        for c_id, _, aliases in HOME_CATEGORY_SPECS:
                            if any(a in type_lbl for a in aliases):
                                target_cid = c_id
                                matched = True
                                break
                        if not matched:
                            continue

                    if len(buckets[target_cid]) >= per_bucket_cap:
                        continue

                    seen_titles.add(clean_name)
                    cat_name = next((cname for c_id, cname, _ in HOME_CATEGORY_SPECS if c_id == target_cid), "热门推荐")
                    year = str(v.get("vod_year", "")).strip()
                    area = str(v.get("vod_area", "")).strip()
                    blurb = re.sub(r"<[^>]+>", "", str(v.get("vod_content", "") or v.get("vod_blurb", ""))).strip()[:120]

                    buckets[target_cid].append({
                        "vod_id": f"hmz_{len(seen_titles)}",
                        "type_id": 1,
                        "type_name": cat_name,
                        "vod_name": clean_name,
                        "vod_pic": pic,
                        "vod_remarks": f"[{cat_name}] {remark}" if remark else f"[{cat_name}] 点击全网搜源",
                        "vod_year": year,
                        "vod_area": area,
                        "vod_content": blurb or f"《{clean_name}》精选推荐，点击立即全网搜索4K网盘与极速直连线路。",
                        "vod_play_from": "",
                        "vod_play_url": "",
                    })
            except Exception:
                continue

    interleaved = []
    max_bucket_len = max((len(v) for v in buckets.values()), default=0)
    for idx in range(max_bucket_len):
        for cid, _, _ in HOME_CATEGORY_SPECS:
            if idx < len(buckets[cid]):
                interleaved.append(buckets[cid][idx])

    if not interleaved and os.path.exists(output_path):
        try:
            with open(output_path, "r", encoding="utf-8") as f:
                existing = json.load(f)
                if isinstance(existing, dict) and existing.get("list"):
                    print(f"首页聚合未拉到新数据，沿用历史 {output_path}（{len(existing['list'])} 条）")
                    return existing if defer_write else len(existing["list"])
        except Exception:
            pass

    home_payload = {
        "code": 1,
        "msg": "数据列表",
        "page": 1,
        "pagecount": 1,
        "limit": len(interleaved),
        "total": len(interleaved),
        "home_source_url": f"{GH_RAW}/{repo_owner_path}/{repo_branch}/{output_path}",
        "list": interleaved[:48],
    }

    try:
        if not defer_write:
            atomic_write_json(output_path, home_payload, "home")
        if home_payload["list"]:
            print(f"自建纯净聚搜首页生成完成：{output_path} 共 {len(home_payload['list'])} 部精选影视（已绑定前排聚搜源）")
        else:
            print(f"首页聚合暂无通过验证的真实候选：{output_path} 输出空列表")
    except Exception as e:
        print(f"写入 {output_path} 失败: {e}")

    return home_payload if defer_write else len(home_payload["list"])


def write_pan_token_template(filepath="token_template.json", defer_write=False):
    template = {
        "_说明": [
            "1. 目标播放器：OK影视、NEWBOX、TVBox、影视仓（使用兼容配置格式的版本）。",
            "2. 使用方法（二选一）：",
            "   方法A（推荐）：若客户端支持，在 OK影视 / 影视仓 设置 -> 网盘配置 中扫码登录阿里/夸克/UC。",
            "   方法B（通用文件）：将本文件填写对应 Token/Cookie 后，重命名为 Cloud-drive.txt 并放入电视本地目录 /sdcard/TVBox/tvfan/Cloud-drive.txt（或 /sdcard/tvfan/Cloud-drive.txt）。",
            "3. 下面字段已覆盖饭太硬系、PG系、OK系、王二小系等主流网盘爬虫 JAR 的读取键名。"
        ],
        "ali_token": "在此填入阿里云盘32位refresh_token",
        "quark_cookie": "在此填入夸克网盘网页版Cookie",
        "uc_cookie": "在此填入UC网盘网页版Cookie",
        "115_cookie": "在此填入115网盘Cookie（可选）",
        "tianyi_cookie": "在此填入天翼云盘Cookie（可选）",
        "baidu_cookie": "在此填入百度网盘BDUSS等Cookie（可选）",
        "thread": 6,
        "chunk_size": 512,
        "danmu": True
    }
    if not defer_write:
        atomic_write_json(filepath, template, "token_template")
    return template


def _normalize_pan_site_ext(site):
    sc = dict(site)
    ext = sc.get("ext")
    if isinstance(ext, dict):
        new_ext = dict(ext)
        new_ext.setdefault("Cloud-drive", DEFAULT_CLOUD_DRIVE_PATH)
        sc["ext"] = json.dumps(new_ext, ensure_ascii=False)
    elif isinstance(ext, str):
        stripped = ext.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = parse_json_lenient(stripped)
                if isinstance(parsed, dict):
                    parsed.setdefault("Cloud-drive", DEFAULT_CLOUD_DRIVE_PATH)
                    sc["ext"] = json.dumps(parsed, ensure_ascii=False)
            except Exception:
                pass
    return sc


def is_douban_home_site(site):
    if not isinstance(site, dict):
        return False
    k = str(site.get("key", "")).strip().lower()
    name = str(site.get("name", "")).strip()
    api = str(site.get("api", "")).strip().lower()
    return (
        k in ("hmz_home_hub", "hmz_douban_filter", "douban_rank", "douban", "豆瓣")
        or api == "csp_douban"
        or api.endswith("/home.json")
        or "祝您观影愉快" in name
        or "点击全网搜源" in name
    )


def build_douban_site(settings=None, abs_base_prefix=None, version_tag=""):
    cfg = settings or {}
    repo_owner_path = cfg.get("repo_owner_path", "hmz0123/hmz-auto-iptv-sources").strip("/")
    repo_branch = cfg.get("repo_branch", "main").strip("/")
    if abs_base_prefix:
        home_api = f"{abs_base_prefix.rstrip('/')}/home.json"
    else:
        home_api = f"{GH_RAW}/{repo_owner_path}/{repo_branch}/home.json"
    if version_tag:
        home_api = append_cache_buster(home_api, version_tag)

    return {
        "key": "hmz_home_hub",
        "name": "🎬今日热播·点击全网搜源",
        "type": 1,
        "api": home_api,
        "searchable": 0,
        "quickSearch": 0,
        "filterable": 0,
        "changeable": 0,
    }


def _extract_m3u8_urls(detail_text):
    if not detail_text:
        return []
    found = re.findall(r"(https?://[^\s\"'<>#\\$]+?\.m3u8[^\s\"'<>]*)", detail_text)
    if not found:
        for m in re.findall(r"(https?://[^\s\"'<>#\\$]+)", detail_text):
            if ".m3u8" in m.lower():
                found.append(m)
    return list(dict.fromkeys(found))


def _extract_ts_segments(media_text, media_url):
    segs = []
    lines = media_text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip().startswith("#EXTINF") and idx + 1 < len(lines):
            nxt = lines[idx + 1].strip()
            if nxt and not nxt.startswith("#"):
                segs.append(resolve_relative_url(media_url, nxt))
    return segs


def _probe_single_cms_segment_speed(site):
    try:
        api = str(site.get("api", "")).strip()
        if not api.startswith(("http://", "https://")):
            return 0, 9999
        base_api = re.sub(r"[?&]ac=list.*", "", api.rstrip("/"))
        sep = "&" if "?" in base_api else "?"

        try:
            list_txt = fetch_url_text(f"{base_api}{sep}ac=list&pg=1", timeout=3.5)
        except Exception:
            return 0, 9999
        if not list_txt or len(list_txt) < 40:
            return 0, 9999

        vod_ids = []
        if str(site.get("type", 1)) == "0":
            vod_ids = re.findall(r"<id>(\d+)</id>", list_txt)[:2]
        else:
            try:
                parsed_list = parse_json_lenient(list_txt)
            except Exception:
                return 0, 9999
            if isinstance(parsed_list, dict) and isinstance(parsed_list.get("list"), list):
                vod_ids = [
                    str(item["vod_id"])
                    for item in parsed_list["list"][:2]
                    if isinstance(item, dict) and item.get("vod_id") is not None
                ]
        if not vod_ids:
            return 0, 9999

        m3u8_candidates = []
        for vid in vod_ids:
            try:
                detail_txt = fetch_url_text(
                    f"{base_api}{sep}ac=detail&ids={urllib.parse.quote(vid)}", timeout=3.5
                )
                m3u8_candidates = _extract_m3u8_urls(detail_txt)[:2]
                if m3u8_candidates:
                    break
            except Exception:
                continue
        if not m3u8_candidates:
            return 0, 9999

        for play_url in m3u8_candidates:
            t0 = time.time()
            try:
                master_txt = fetch_url_text(play_url, timeout=3.5, prefer_okhttp=True)
                ttfb_ms = round((time.time() - t0) * 1000)
            except Exception:
                continue
            if not master_txt:
                continue

            media_url = ""
            if "#EXT-X-STREAM-INF" in master_txt:
                lines = master_txt.splitlines()
                for idx, line in enumerate(lines):
                    if "STREAM-INF" in line and idx + 1 < len(lines):
                        sub = lines[idx + 1].strip()
                        if sub and not sub.startswith("#"):
                            media_url = resolve_relative_url(play_url, sub)
                            break
            elif "#EXTINF" in master_txt:
                media_url = play_url
            if not media_url:
                continue

            try:
                media_txt = fetch_url_text(media_url, timeout=3.5, prefer_okhttp=True)
            except Exception:
                continue
            segs = _extract_ts_segments(media_txt, media_url)
            if not segs:
                continue

            total_bytes, total_sec, ok_cnt = 0, 0.0, 0
            for seg_url in segs[:3]:
                if ok_cnt >= 2:
                    break
                ts_start = time.time()
                try:
                    req = urllib.request.Request(seg_url, headers=OKHTTP_HEADERS)
                    with urllib.request.urlopen(req, timeout=2.8) as resp:
                        if 200 <= resp.status < 300:
                            chunk = resp.read(131072)
                            elapsed = max(0.02, time.time() - ts_start)
                            if len(chunk) >= 1024:
                                total_bytes += len(chunk)
                                total_sec += elapsed
                                ok_cnt += 1
                except Exception:
                    continue

            if ok_cnt >= 2 and total_sec > 0:
                speed_kbs = round((total_bytes / 1024.0) / total_sec, 1)
                return speed_kbs, ttfb_ms

        return 0, 9999
    except Exception:
        return 0, 9999


# 分片真测速抽测上限：top_n 超过该值时按此封顶（可由调用方覆盖）
CMS_SEGMENT_SPEEDTEST_CAP = 32


def speedtest_cms_segments(
    cms_sites, top_n=24, workers=16, cap=CMS_SEGMENT_SPEEDTEST_CAP
):
    """对前 top_n 个 CMS 站点执行真实 M3U8/TS 分片测速，抽测数量受 cap 封顶。

    测速失败的站点仅标记 _seg_speed_kbs=0 交由后续筛选淘汰，不放宽任何质量阈值。
    """
    if not cms_sites or top_n <= 0:
        return cms_sites
    effective_top = min(int(top_n), int(cap))
    head = [dict(s) for s in cms_sites[:effective_top]]
    tail = [dict(s) for s in cms_sites[effective_top:]]

    def run_one(site):
        spd, ttfb = _probe_single_cms_segment_speed(site)
        sc = dict(site)
        sc["_seg_speed_kbs"] = spd
        sc["_seg_ttfb_ms"] = ttfb
        if spd > 0:
            clean_name = re.sub(r"\(\d+ms\)$", "", str(sc.get("name", "")))
            clean_name = re.sub(r"·\d+KB/s$", "", clean_name)
            sc["name"] = f"{clean_name}·{int(spd)}KB/s({ttfb}ms)"
        return sc

    probed_head = run_parallel(run_one, head, workers=workers)
    probed_head.sort(
        key=lambda x: (
            x.get("_seg_speed_kbs", 0) <= 0,
            -float(x.get("_seg_speed_kbs", 0)),
            int(x.get("_seg_ttfb_ms", 9999)),
        )
    )
    ok_n = sum(1 for x in probed_head if x.get("_seg_speed_kbs", 0) > 0)
    print(f"CMS 分片真测速完成：抽测 {len(probed_head)} 个 -> 分片通畅 {ok_n} 个")
    return probed_head + tail


def _match_keywords(site, keywords):
    if not keywords:
        return False
    blob = f"{site.get('key', '')} {site.get('name', '')} {site.get('api', '')} {site.get('ext', '')}".lower()
    return any(str(k).strip().lower() in blob for k in keywords if str(k).strip())


def arrange_sites_smart_order(sites, settings, rules, version_tag="", spider_md5=""):
    pinned_cfg = settings.get("pinned", {})
    home_kws = pinned_cfg.get("home_prefer_cms_keywords", [])
    cms_kws = pinned_cfg.get("cms_keywords", [])
    pan_kws = pinned_cfg.get("pan_keywords", rules.get("pan_keywords", []))
    invalid_kws = tuple(rules.get("junk_keywords", [])) + DEFAULT_DEAD_OR_JUNK_WORDS
    qs_top_n = int(pinned_cfg.get("quick_search_top_n", 22))

    others = [s for s in sites if not is_douban_home_site(s)]

    raw_cms_list = [
        s for s in others
        if s.get("type") in (0, 1) and not is_pan_site(s, pan_kws, invalid_kws)
    ]
    pan_candidates = [
        _normalize_pan_site_ext(s) for s in others if is_pan_site(s, pan_kws, invalid_kws)
    ]
    spider_other = [
        s
        for s in others
        if s.get("type") not in (0, 1) and not is_pan_site(s, pan_kws, invalid_kws)
    ]

    def cms_rank_tuple(s):
        spd = float(s.get("_seg_speed_kbs", 0) or 0)
        is_home_kw = _match_keywords(s, home_kws)
        is_cms_kw = _match_keywords(s, cms_kws)
        health = float(s.get("_health_score", 60.0) or 60.0)
        api_lat = site_latency_ms(s)
        api_lat = int(api_lat) if api_lat is not None else 999
        return (
            not (spd > 0 and is_home_kw),
            not (spd > 0 and is_cms_kw),
            spd <= 0,
            -spd,
            not is_cms_kw,
            -round(health / 10),
            api_lat,
        )

    def pan_rank_tuple(s):
        is_pinned = _match_keywords(s, pan_kws)
        has_local_jar = str(s.get("jar", "")).startswith("./jars/")
        is_prio = bool(s.get("_is_priority", False))
        src_lat = int(s.get("_src_latency", SRC_LATENCY_DEFAULT_MS) or SRC_LATENCY_DEFAULT_MS)
        return (not is_pinned, not has_local_jar, not is_prio, src_lat)

    raw_cms_sorted = sorted(raw_cms_list, key=cms_rank_tuple)
    pan_sorted = sorted(pan_candidates, key=pan_rank_tuple)

    second_screen_cms = _select_second_screen_cms(raw_cms_sorted, home_kws, cms_kws, prefix="🔍片库精选·")
    second_screen_api = str(second_screen_cms.get("api", "")).rstrip("/") if second_screen_cms else ""

    cms_sorted = [
        _filter_cms_site_categories(s, preserve_native=False)
        for s in raw_cms_sorted
        if not second_screen_api or str(s.get("api", "")).rstrip("/") != second_screen_api
    ]

    top_hubs = [build_douban_site(settings=settings, version_tag=version_tag)]
    if second_screen_cms:
        top_hubs.append(second_screen_cms)
        print("第二屏精选站已通过首页海报与真实分类内容验证。")

    for s in cms_sorted:
        if s.get("type") == 1:
            s["filterable"] = 0

    top_pan = pan_sorted[:6]
    rem_pan = pan_sorted[6:]
    top_cms = cms_sorted[:8]
    tail_cms = cms_sorted[8:]

    general_spiders = [
        s for s in spider_other if not any(kw in str(s.get("name", "")) for kw in SPECIAL_SITE_KEYWORDS)
    ]
    special_spiders = [
        s for s in spider_other if any(kw in str(s.get("name", "")) for kw in SPECIAL_SITE_KEYWORDS)
    ]

    ordered = (
        top_hubs
        + top_pan
        + top_cms
        + general_spiders
        + rem_pan
        + tail_cms
        + special_spiders
    )

    final_ordered = []
    for idx, item in enumerate(ordered):
        sc = dict(item)
        if not is_douban_home_site(sc):
            sc["quickSearch"] = 1 if idx <= (qs_top_n + 1) else 0
        final_ordered.append(sc)
    return final_ordered


def ensure_standard_refs(
    tv_obj, settings, spider_md5="", abs_base_prefix=None, version_tag=""
):
    if not isinstance(tv_obj, dict):
        return tv_obj
    urls_cfg = settings.get("urls", {})
    md5_suffix = f";md5;{spider_md5}" if spider_md5 else ""
    if abs_base_prefix:
        base = abs_base_prefix.rstrip("/")
        spider_ref, live_ref = (
            f"{base}/custom_spider.jar{md5_suffix}",
            append_cache_buster(f"{base}/tvbox_live.txt", version_tag),
        )
    else:
        spider_ref, live_ref = (
            f"./custom_spider.jar{md5_suffix}",
            append_cache_buster("./tvbox_live.txt", version_tag),
        )

    tv_obj["spider"] = spider_ref
    tv_obj["lives"] = [
        {
            "name": "自动测速精选直播",
            "type": 0,
            "url": live_ref,
            "playerType": int(settings.get("default_live_player_type", 2)),
            "ua": "okhttp/3.15",
            "epg": urls_cfg.get("live_epg", "https://epg.112114.xyz/"),
            "logo": urls_cfg.get("live_logo", "https://epg.112114.xyz/logo/{name}.png"),
        }
    ]
    tv_obj["flags"] = list(settings.get("default_player_flags", []))
    tv_obj["ijk"] = list(settings.get("default_ijk_config", []))
    return tv_obj


def apply_preferred_github_proxy(config_obj, proxy_prefix, repo_owner_path="", repo_branch="main"):
    """统一重写配置中的 GitHub Raw 资源外链为最优代理"""
    if not isinstance(config_obj, dict) or not proxy_prefix:
        return config_obj
    target_fields = ("jar", "ext", "api", "url")

    def _walk(node):
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if k in target_fields and isinstance(v, str):
                    node[k] = rewrite_github_raw_with_proxy(v, proxy_prefix, repo_owner_path, repo_branch)
                elif isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    for section in ("sites", "parses"):
        if isinstance(config_obj.get(section), list):
            _walk(config_obj[section])
    return config_obj


def strip_internal_meta(site_list):
    return [{k: v for k, v in s.items() if not k.startswith("_")} for s in site_list]


def _probe_pan_ext_page(ext_url, timeout=3.5):
    bad_markers = ("域名出售", "正在维护", "系统维护", "网站维护", "404 not found", "access denied", "error 1020")
    good_markers = ("搜索", "电影", "电视剧", "vod", "网盘", "资源", "片单")
    try:
        txt = fetch_url_text(ext_url, timeout=timeout, prefer_okhttp=True)
        if not txt or len(txt.strip()) < 60:
            return False
        plain = re.sub(r"<[^>]+>", " ", txt).lower()
        if any(b.lower() in plain for b in bad_markers):
            return False
        return any(g.lower() in plain for g in good_markers) or "<title" in txt.lower()
    except Exception:
        return False


def rank_pan_spider_sites(pan_sites, verify_ext_top_n=25):
    def check_pan(idx_site):
        idx, site = idx_site
        s = dict(site)
        ext = str(s.get("ext", "")).strip()
        if not ext.startswith(("http://", "https://")):
            return (1, 500, idx, s, True)
        t0 = time.time()
        try:
            req = urllib.request.Request(idn_encode(ext), headers=OKHTTP_HEADERS)
            with urllib.request.urlopen(req, timeout=4) as resp:
                if resp.status < 500:
                    lat = round((time.time() - t0) * 1000)
                    clean_name = re.sub(r"\(\d+ms\)$", "", s.get("name", ""))
                    s["name"] = f"{clean_name}({lat}ms)"
                    return (0, lat, idx, s, True)
        except Exception:
            pass
        return (2, 9999, idx, s, False)

    checked = run_parallel(check_pan, list(enumerate(pan_sites)), workers=10)
    checked.sort(key=lambda x: (x[0], x[1], x[2]))

    probe_targets = [
        (rank_i, item[3])
        for rank_i, item in enumerate(checked)
        if item[0] == 0 and str(item[3].get("ext", "")).strip().startswith(("http://", "https://"))
    ][: max(0, int(verify_ext_top_n))]

    if probe_targets:
        page_res = dict(
            run_parallel(
                lambda pair: (pair[0], _probe_pan_ext_page(str(pair[1].get("ext", "")).strip(), timeout=3.5)),
                probe_targets,
                workers=8,
            )
        )
        kept = []
        dropped_fake = 0
        for rank_i, item in enumerate(checked):
            if rank_i in page_res and not page_res[rank_i]:
                dropped_fake += 1
                continue
            kept.append(item[3])
        if dropped_fake:
            print(f"网盘 ext 首页内容探活：过滤疑似伪活网盘 {dropped_fake} 个")
        return kept

    return [x[3] for x in checked]


def _normalize_parse_entry(p):
    out = dict(p)
    raw_t = out.get("type", 0)
    try:
        out["type"] = int(float(str(raw_t).strip())) if not isinstance(raw_t, bool) else 0
    except Exception:
        out["type"] = 0

    if "playerType" in out:
        raw_pt = out.get("playerType")
        try:
            if isinstance(raw_pt, bool):
                del out["playerType"]
            else:
                out["playerType"] = int(float(str(raw_pt).strip()))
        except Exception:
            del out["playerType"]

    def clean_flags(flist):
        res, seen_f = [], set()
        for item in flist:
            val = re.sub(r"\\[nrt]|[\x00-\x1f\x7f]", "", str(item)).strip()
            if val and val not in seen_f:
                seen_f.add(val)
                res.append(val)
        return res

    if isinstance(out.get("ext"), dict) and isinstance(out["ext"].get("flag"), list):
        new_ext = dict(out["ext"])
        new_ext["flag"] = clean_flags(new_ext["flag"])
        out["ext"] = new_ext
    if isinstance(out.get("flag"), list):
        out["flag"] = clean_flags(out["flag"])
    return out


def _is_real_parse_response(p_type, body_text):
    if not body_text:
        return False
    txt = body_text.strip()
    bad_play_markers = ("404.mp4", "error.m3u8", "err.mp4", "invalid", "expired", "解析失败", "请联系", "授权过期", "澳门", "博彩")
    if p_type == 1:
        try:
            data = parse_json_lenient(txt)
            if isinstance(data, dict):
                code_val = data.get("code")
                if code_val is not None and str(code_val).strip() not in ("200", "0", "1", "true", "True"):
                    return False
                play_u = str(data.get("url") or data.get("play_url") or "").strip()
                if (
                    play_u.startswith(("http://", "https://"))
                    and not is_invalid_site_url(play_u)
                    and not any(bm in play_u.lower() for bm in bad_play_markers)
                ):
                    return True
        except Exception:
            pass
        return False

    lower_txt = txt.lower()
    if len(txt) < 80:
        return False
    bad_markers = ("404 not found", "502 bad gateway", "access denied", "error 1020", "防火墙", "域名出售", "已过期")
    if any(b in lower_txt for b in bad_markers):
        return False
    return "<html" in lower_txt or "<script" in lower_txt or "player" in lower_txt


def filter_and_sort_parses(parses):
    if not parses:
        return []
    seen, unique = set(), []
    for p in parses:
        if not isinstance(p, dict):
            continue
        u = str(p.get("url", "")).strip()
        if not u or u in seen:
            continue
        norm_p = _normalize_parse_entry(p)
        is_pseudo = norm_p.get("type") == 3 and u in ("Demo", "Web")
        if not is_pseudo and is_invalid_site_url(u):
            continue
        seen.add(u)
        unique.append(norm_p)

    def check_parse(idx_p):
        idx, p = idx_p
        u = str(p.get("url", "")).strip()
        if not u.startswith(("http://", "https://")):
            return (2, 500, idx, p)
        p_type = int(p.get("type", 0) or 0)
        t0 = time.time()
        try:
            test_target = u + ("https://v.qq.com/x/cover/mzc00200mp8jaac.html" if u.endswith(("=", "?")) else "")
            req = urllib.request.Request(test_target, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                if resp.status in (200, 301, 302):
                    lat = round((time.time() - t0) * 1000)
                    body = resp.read(4096).decode("utf-8", errors="ignore")
                    if _is_real_parse_response(p_type, body):
                        type_prio = 0 if p_type == 1 else 1
                        return (type_prio, lat, idx, p)
        except Exception:
            pass
        return None

    valid = run_parallel(check_parse, list(enumerate(unique[:40])), workers=16)
    valid.sort(key=lambda x: (x[0], x[1], x[2]))
    selected = [x[3] for x in valid][:10] if valid else unique[:10]
    http_ok = sum(1 for x in valid if x[0] in (0, 1))
    print(f"官采解析器（parses）探活完成：有效 {http_ok} 个 -> 精选留存 {len(selected)} 个")
    return selected


def build_lite_config(full_tv_with_meta, tag, settings, rules, spider_md5="", version_tag=""):
    ed = settings.get("editions", {})
    pinned_cfg = settings.get("pinned", {})
    home_kws = pinned_cfg.get("home_prefer_cms_keywords", [])
    cms_kws = pinned_cfg.get("cms_keywords", [])
    pan_kws = pinned_cfg.get("pan_keywords", rules.get("pan_keywords", []))
    invalid_kws = tuple(rules.get("junk_keywords", [])) + DEFAULT_DEAD_OR_JUNK_WORDS

    sanitized_pool = sanitize_sites_unified(full_tv_with_meta.get("sites", []), rules, mode="lite")
    sites = [s for s in sanitized_pool if not is_douban_home_site(s)]

    max_src_lat = int(ed.get("lite_max_source_latency", 1200))
    max_pan = int(ed.get("lite_max_pan_sites", 18))
    max_extra = int(ed.get("lite_max_extra_spider_sites", 16))
    max_cms_lat = int(ed.get("lite_max_cms_latency", 650))
    max_cms = int(ed.get("lite_max_cms_sites", 16))

    pan_list = sorted(
        [_normalize_pan_site_ext(s) for s in sites if is_pan_site(s, pan_kws, invalid_kws)],
        key=lambda x: (
            0 if "_src_id" not in x else 1,
            not str(x.get("jar", "")).startswith("./jars/"),
            not x.get("_is_priority", False),
            int(x.get("_src_latency", SRC_LATENCY_DEFAULT_MS) or SRC_LATENCY_DEFAULT_MS),
        ),
    )
    fast_pan = (
        [s for s in pan_list if int(s.get("_src_latency", SRC_LATENCY_DEFAULT_MS) or SRC_LATENCY_DEFAULT_MS) <= max_src_lat][:max_pan]
        or pan_list[:max_pan]
    )

    other_list = sorted(
        [
            s for s in sites
            if s.get("type") not in (0, 1) and not is_pan_site(s, pan_kws, invalid_kws)
        ],
        key=lambda x: (
            not str(x.get("jar", "")).startswith("./jars/"),
            not x.get("_is_priority", False),
            int(x.get("_src_latency", SRC_LATENCY_DEFAULT_MS) or SRC_LATENCY_DEFAULT_MS),
        ),
    )
    fast_other = [
        s for s in other_list if int(s.get("_src_latency", SRC_LATENCY_DEFAULT_MS) or SRC_LATENCY_DEFAULT_MS) <= max_src_lat
    ][:max_extra]

    cms_list = [
        s for s in sites
        if s.get("type") in (0, 1) and not is_pan_site(s, pan_kws, invalid_kws)
    ]
    fast_cms = []
    for s in cms_list:
        m = re.search(r"\((\d+)ms\)", str(s.get("name", "")))
        lat_val = int(m.group(1)) if m else 999
        is_qualified_hub = bool(s.get("_has_valid_hub_content")) and _match_keywords(s, home_kws)
        allowed_lat = max(max_cms_lat, 950) if is_qualified_hub else max_cms_lat
        if lat_val <= allowed_lat:
            fast_cms.append(s)
        if len(fast_cms) >= max_cms:
            break
    fast_cms = fast_cms or cms_list[: min(12, len(cms_list))]

    need_probe = [s for s in fast_cms if "_seg_speed_kbs" not in s]
    already_probed = [s for s in fast_cms if "_seg_speed_kbs" in s]
    if need_probe:
        newly_probed = speedtest_cms_segments(
            need_probe,
            top_n=int(ed.get("lite_cms_speedtest_top_n", 14)),
            workers=16,
        )
        probed_cms = already_probed + newly_probed
    else:
        probed_cms = already_probed

    min_spd = float(ed.get("lite_min_seg_speed_kbs", 180))
    speed_passed_cms = [
        s for s in probed_cms
        if float(s.get("_seg_speed_kbs", 0) or 0) >= min_spd or s.get("_has_valid_hub_content")
    ]
    final_cms = speed_passed_cms if len(speed_passed_cms) >= 5 else probed_cms

    ordered_sites = arrange_sites_smart_order(
        fast_other + final_cms + fast_pan,
        settings,
        rules,
        version_tag=version_tag,
        spider_md5=spider_md5,
    )

    return ensure_standard_refs(
        {
            "updated_at": tag,
            "spider": "./custom_spider.jar",
            "wallpaper": full_tv_with_meta.get("wallpaper", "https://eees.cc"),
            "lives": full_tv_with_meta.get("lives", []),
            "sites": ordered_sites,
            "parses": full_tv_with_meta.get("parses", [])[:8],
            "flags": full_tv_with_meta.get("flags", []),
            "ijk": full_tv_with_meta.get("ijk", []),
            "ads": full_tv_with_meta.get("ads", []),
        },
        settings,
        spider_md5=spider_md5,
        version_tag=version_tag,
    )


def build_pan_only_config(
    full_tv_with_meta, tag, settings, rules, spider_md5="", version_tag="", defer_token_template=False
):
    if not defer_token_template:
        write_pan_token_template("token_template.json")
    ed = settings.get("editions", {})
    pinned_cfg = settings.get("pinned", {})
    home_kws = pinned_cfg.get("home_prefer_cms_keywords", [])
    cms_kws = pinned_cfg.get("cms_keywords", [])
    pan_kws = pinned_cfg.get("pan_keywords", rules.get("pan_keywords", []))
    invalid_kws = tuple(rules.get("junk_keywords", [])) + DEFAULT_DEAD_OR_JUNK_WORDS
    pan_qs_top = int(ed.get("pan_quick_search_top_n", 20))
    pan_max = int(ed.get("pan_edition_max_sites", 60))
    sites = sanitize_sites_unified(full_tv_with_meta.get("sites", []), rules, mode="full")
    pan_list = sorted(
        [
            _normalize_pan_site_ext(s)
            for s in sites
            if not is_douban_home_site(s) and is_pan_site(s, pan_kws, invalid_kws)
        ],
        key=lambda x: (
            0 if "_src_id" not in x else 1,
            not str(x.get("jar", "")).startswith("./jars/"),
            not x.get("_is_priority", False),
            int(x.get("_src_latency", SRC_LATENCY_DEFAULT_MS) or SRC_LATENCY_DEFAULT_MS),
        ),
    )

    cms_pool = [
        s for s in sites
        if isinstance(s, dict)
        and s.get("type") == 1
        and not is_douban_home_site(s)
        and not is_pan_site(s, pan_kws, invalid_kws)
    ]
    second_screen_pan = None
    if cms_pool:
        second_screen_pan = _select_second_screen_cms(
            cms_pool, home_kws, cms_kws, prefix="🔍网盘片库·"
        )
    elif pan_list:
        first_pan = dict(pan_list[0])
        raw_name = re.sub(r"^[⚡🔍🎬👑💎]+", "", str(first_pan.get("name", ""))).strip()
        first_pan["name"] = f"🔍网盘精选·{raw_name}"
        second_screen_pan = first_pan
        pan_list = pan_list[1:]

    merged_pan_sites = (
        [build_douban_site(settings=settings, version_tag=version_tag)]
        + ([second_screen_pan] if second_screen_pan else [])
        + pan_list[:pan_max]
    )
    graded = [
        {**s, "quickSearch": 1 if idx == 0 or idx <= pan_qs_top else 0}
        for idx, s in enumerate(merged_pan_sites)
    ]

    return ensure_standard_refs(
        {
            "updated_at": tag,
            "spider": "./custom_spider.jar",
            "wallpaper": full_tv_with_meta.get("wallpaper", "https://eees.cc"),
            "lives": full_tv_with_meta.get("lives", []),
            "sites": strip_internal_meta(graded),
            "parses": full_tv_with_meta.get("parses", [])[:8],
            "flags": full_tv_with_meta.get("flags", []),
            "ijk": full_tv_with_meta.get("ijk", []),
            "ads": full_tv_with_meta.get("ads", []),
        },
        settings,
        spider_md5=spider_md5,
        version_tag=version_tag,
    )


def build_absolute_fallback_config(
    base_tv, tag, abs_base_prefix, settings, spider_md5="", version_tag="", proxy_prefix=""
):
    """构建全绝对路径应急配置（适用于 CF 域名或代理前置加速节点）"""
    clean_base = abs_base_prefix.rstrip("/")
    abs_sites = []
    for s in base_tv.get("sites", []):
        item = dict(s)
        if item.get("key") == "hmz_home_hub":
            item = build_douban_site(
                settings=settings,
                abs_base_prefix=clean_base,
                version_tag=version_tag,
            )
        elif str(item.get("jar", "")).startswith("./"):
            item["jar"] = f"{clean_base}/{item['jar'][2:]}"
        abs_sites.append(item)
    cfg = ensure_standard_refs(
        {
            "updated_at": tag,
            "spider": "",
            "wallpaper": base_tv.get("wallpaper", "https://eees.cc"),
            "lives": [],
            "sites": abs_sites,
            "parses": [dict(p) for p in base_tv.get("parses", [])],
            "flags": list(base_tv.get("flags", [])),
            "ijk": list(base_tv.get("ijk", [])),
            "ads": list(base_tv.get("ads", [])),
        },
        settings,
        spider_md5=spider_md5,
        abs_base_prefix=abs_base_prefix,
        version_tag=version_tag,
    )
    if proxy_prefix:
        repo_owner_path = settings.get("repo_owner_path", "hmz0123/hmz-auto-iptv-sources").strip("/")
        repo_branch = settings.get("repo_branch", "main").strip("/")
        apply_preferred_github_proxy(cfg, proxy_prefix, repo_owner_path, repo_branch)
    return cfg


def _is_dead_proxy_prefix(prefix, dead_hosts):
    if not prefix:
        return True
    low = str(prefix).strip().lower()
    if any(h and str(h).strip().lower() in low for h in (dead_hosts or ())):
        return True
    host = urllib.parse.urlsplit(low).netloc
    return any(h and str(h).strip().lower() == host for h in (dead_hosts or ()))


def _discover_external_gh_proxies(discovery_pages, cf_domains, dead_hosts=()):
    excluded_hosts = {
        "github.com",
        "raw.githubusercontent.com",
        "gist.githubusercontent.com",
        "api.github.com",
    }
    for d in cf_domains or []:
        h = urllib.parse.urlsplit(str(d)).netloc.lower()
        if h:
            excluded_hosts.add(h)
    for dh in dead_hosts or ():
        h = urllib.parse.urlsplit(str(dh) if "://" in str(dh) else f"https://{dh}").netloc.lower()
        if h:
            excluded_hosts.add(h)

    scan_urls = list(dict.fromkeys(list(BUILTIN_PROXY_RADAR_URLS) + list(discovery_pages or [])[:8]))
    found_prefixes = []
    seen_hosts = set()
    wrapped_pat = re.compile(
        r"(https?://[A-Za-z0-9.-]+(?::\d+)?)/https?://(?:raw\.githubusercontent\.com|github\.com)",
        flags=re.IGNORECASE,
    )
    domain_pat = re.compile(
        r"https?://[A-Za-z0-9.-]*(?:ghproxy|gh-proxy|gitmirror|ghfast)[A-Za-z0-9.-]*/?",
        flags=re.IGNORECASE,
    )

    for page_u in scan_urls:
        try:
            txt = fetch_url_text(page_u, timeout=5)
            for m in wrapped_pat.findall(txt):
                host = urllib.parse.urlsplit(m).netloc.lower()
                if host and host not in excluded_hosts and host not in seen_hosts:
                    seen_hosts.add(host)
                    found_prefixes.append(m.rstrip("/") + "/")
            for m in domain_pat.findall(txt):
                norm = m.rstrip("/") + "/"
                host = urllib.parse.urlsplit(norm).netloc.lower()
                if host and host not in excluded_hosts and host not in seen_hosts:
                    seen_hosts.add(host)
                    found_prefixes.append(norm)
        except Exception:
            continue
    return found_prefixes[:12]


def build_and_save_proxy_pools(discovery_pages, settings, seeds, dead_hosts=()):
    px_cfg = settings.get("proxy", {})
    list_file = px_cfg.get("list_file", "active_proxies.json")
    lite_file = px_cfg.get("lite_file", "active_proxies_lite.json")
    target_count = int(px_cfg.get("target_count", 10))
    lite_count = int(px_cfg.get("lite_count", 3))
    max_fail_streak = int(px_cfg.get("max_fail_streak", 3))
    min_speed_kbs = float(px_cfg.get("min_speed_kbs", 50.0))

    repo_owner_path = settings.get("repo_owner_path", "hmz0123/hmz-auto-iptv-sources").strip("/")
    repo_branch = settings.get("repo_branch", "main").strip("/")
    raw_base = f"{GH_RAW}/{repo_owner_path}/{repo_branch}/"

    memory = {}
    if os.path.exists(list_file):
        try:
            with open(list_file, "r", encoding="utf-8") as f:
                for it in json.load(f):
                    if isinstance(it, dict) and it.get("prefix") and not _is_dead_proxy_prefix(it["prefix"], dead_hosts):
                        memory[it["prefix"]] = it
        except Exception:
            pass

    ordered, seen = [], set()
    for rec in sorted(
        [r for r in memory.values() if int(r.get("fail_streak", 0)) < max_fail_streak],
        key=lambda x: x.get("discovery_order", 999),
    ):
        if rec["prefix"] not in seen and not _is_dead_proxy_prefix(rec["prefix"], dead_hosts):
            seen.add(rec["prefix"])
            ordered.append(rec["prefix"])
    for p in seeds.get("proxy_candidates", []):
        p_norm = p if p.endswith("/") else p + "/"
        if p_norm not in seen and not _is_dead_proxy_prefix(p_norm, dead_hosts):
            seen.add(p_norm)
            ordered.append(p_norm)

    hunted = _discover_external_gh_proxies(
        discovery_pages, settings.get("urls", {}).get("cf_domains", []), dead_hosts=dead_hosts
    )
    hunted_added = 0
    for hp in hunted:
        if hp not in seen and not _is_dead_proxy_prefix(hp, dead_hosts):
            seen.add(hp)
            ordered.append(hp)
            hunted_added += 1
    if hunted_added:
        print(f"外部代理猎手：新捕获 {hunted_added} 个候选加速节点纳入测速")

    degraded_prev = [
        r for r in memory.values() if int(r.get("fail_streak", 0)) >= max_fail_streak and not _is_dead_proxy_prefix(r.get("prefix", ""), dead_hosts)
    ]
    for rec in random.sample(degraded_prev, min(3, len(degraded_prev))):
        if rec["prefix"] not in seen:
            seen.add(rec["prefix"])
            ordered.append(rec["prefix"])

    now_str = cst_now_str()

    def check_proxy(idx_p):
        marker, prefix = idx_p
        json_u, jar_u = (
            f"{prefix}{raw_base}tvbox.json",
            f"{prefix}{raw_base}custom_spider.jar",
        )
        t0, ok, lat, spd = time.time(), False, 999, 0.0
        try:
            with urllib.request.urlopen(
                urllib.request.Request(json_u, headers=HEADERS), timeout=5
            ) as r1:
                if r1.status == 200 and b'"spider"' in r1.read(512):
                    t_jar = time.time()
                    with urllib.request.urlopen(
                        urllib.request.Request(jar_u, headers=HEADERS), timeout=6
                    ) as r2:
                        jb = r2.read(524288)
                        if r2.status == 200 and len(jb) > 50 * 1024 and jb[:4] == b"PK\x03\x04":
                            spd = round(
                                (len(jb) / 1024.0) / max(0.01, time.time() - t_jar), 1
                            )
                            lat = round((time.time() - t0) * 1000)
                            ok = spd >= min_speed_kbs
        except Exception:
            pass
        prev = memory.get(prefix, {})
        streak = 0 if ok else int(prev.get("fail_streak", 0)) + 1
        return {
            "discovery_order": marker,
            "prefix": prefix,
            "url": json_u,
            "lite_url": f"{prefix}{raw_base}tvbox_lite.json",
            "pan_url": f"{prefix}{raw_base}tvbox_pan.json",
            "latency": lat if ok else 999,
            "speed_kbs": spd,
            "ok": ok,
            "fail_streak": streak,
            "degraded": streak >= max_fail_streak,
            "last_ok_at": now_str if ok else prev.get("last_ok_at", ""),
        }

    ranked = sorted(
        run_parallel(check_proxy, list(enumerate(ordered, 1)), workers=16),
        key=lambda x: (
            not x["ok"],
            x["degraded"],
            x["latency"],
            -x["speed_kbs"],
            x["discovery_order"],
        ),
    )
    selected = ranked[:target_count]

    full_records = []
    for idx, it in enumerate(selected, 1):
        st = "✅" if it["ok"] else ("⚠️降权" if it["degraded"] else "⏳")
        spd_txt = f"·{int(it['speed_kbs'])}KB/s" if it["speed_kbs"] > 0 else ""
        full_records.append(
            {
                "order": idx,
                "discovery_order": it["discovery_order"],
                "name": f"🚀代理全量{idx} {st}{it['latency']}ms{spd_txt}",
                "lite_name": f"⚡代理精简{idx} {st}{it['latency']}ms{spd_txt}",
                "pan_name": f"💎代理网盘{idx} {st}{it['latency']}ms{spd_txt}",
                "prefix": it["prefix"],
                "url": it["url"],
                "lite_url": it["lite_url"],
                "pan_url": it["pan_url"],
                "latency": it["latency"],
                "speed_kbs": it["speed_kbs"],
                "verified": it["ok"],
                "fail_streak": it["fail_streak"],
                "degraded": it["degraded"],
                "last_ok_at": it["last_ok_at"],
            }
        )

    lite_records = sorted(
        [r for r in full_records if r["verified"]],
        key=lambda x: (x["latency"], -x["speed_kbs"], x["discovery_order"]),
    )[:lite_count]
    atomic_write_batch([
        (list_file, full_records, "proxy"),
        (lite_file, lite_records, "proxy"),
    ])
    return full_records, lite_records


def _fmt_delta(cur, prev):
    if prev is None:
        return "（首次统计）"
    diff = cur - prev
    if diff > 0:
        return f"（较上期 **+{diff}** 📈）"
    if diff < 0:
        return f"（较上期 **{diff}** 📉）"
    return "（较上期 **持平** ➖）"


def write_actions_summary(
    tag,
    full_cnt,
    lite_cnt,
    pan_only_cnt,
    pan_cnt,
    live_cnt,
    dc_cnt,
    jar_stats,
    source_stats,
    full_proxies,
    lite_proxies,
    registry,
    alerts,
    prev_counts=None,
    home_cnt=0,
):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    prev = prev_counts or {}
    try:
        top_proxies = "\n".join(
            f"- `{p['prefix']}` — **{p['latency']}ms** · `{int(p.get('speed_kbs', 0))}KB/s`"
            for p in lite_proxies
        )
        contrib = "\n".join(
            f"- {'📦' if s.get('cached') else ('✅' if s['ok'] else '❌')} "
            f"**{s['name']}**：提取 **{s['total']}** 站（网盘 **{s['pan']}**）"
            for s in source_stats
            if s.get("priority")
        )
        provider_stats = summarize_provider_health(registry)
        health_history = registry.get("provider_health_history", [])
        previous_providers = (
            health_history[-2].get("providers", {})
            if isinstance(health_history, list) and len(health_history) > 1
            else {}
        )
        provider_rows = []
        ordered_providers = sorted(
            provider_stats.items(),
            key=lambda entry: (entry[1]["registered"] + entry[1]["retired"], entry[1]["active"]),
            reverse=True,
        )
        for provider, stats in ordered_providers[:8]:
            previous_active = previous_providers.get(provider, {}).get("active")
            active_change = (
                f"（有效数{_fmt_delta(stats['active'], previous_active)}）"
                if previous_active is not None
                else ""
            )
            failures = sorted(stats["errors"].items(), key=lambda entry: entry[1], reverse=True)[:2]
            failure_text = "、".join(
                f"{SOURCE_ERROR_LABELS.get(code, code)} {count}次"
                for code, count in failures
            ) or "无"
            provider_rows.append(
                f"| {provider} | {stats['registered']} | {stats['active']} {active_change} | "
                f"{stats['active_rate']:.0%} | "
                f"{stats['degraded'] + stats['stale']} | {stats['candidate']} | "
                f"{stats['retired']} | {failure_text} |"
            )
        if len(ordered_providers) > 8:
            rest = [stats for _, stats in ordered_providers[8:]]
            rest_registered = sum(x["registered"] for x in rest)
            rest_active = sum(x["active"] for x in rest)
            rest_rate = rest_active / rest_registered if rest_registered else 0
            provider_rows.append(
                f"| 其他 {len(rest)} 个来源 | "
                f"{rest_registered} | {rest_active} | {rest_rate:.0%} | "
                f"{sum(x['degraded'] + x['stale'] for x in rest)} | "
                f"{sum(x['candidate'] for x in rest)} | {sum(x['retired'] for x in rest)} | - |"
            )
        provider_md = (
            "| 来源平台/域名 | 当前登记 | 有效 | 当前有效率 | 降级/缓存 | 待验证 | 退役留档 | 最近失败类别 |\n"
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |\n"
            + "\n".join(provider_rows)
            if provider_rows
            else "暂无自动发现来源记录。"
        )
        alert_md = (
            "\n".join(f"- ⚠️ {a}" for a in alerts)
            if alerts
            else "- ✅ 全线健康运行，无异常告警。"
        )
        home_status = (
            "已绑定前排聚搜源，六大分类混排"
            if home_cnt
            else "暂无真实候选，不生成占位内容"
        )
        md = (
            f"### 📺 TVBox 自动更新健康简报 ({tag})\n\n"
            f"| 指标 | 数值 |\n| :--- | :--- |\n"
            f"| 统一聚搜首页 (`home.json`) | **{home_cnt}** 部精选影视（{home_status}） |\n"
            f"| 全量版 (`tvbox.json`) | **{full_cnt}** 站{_fmt_delta(full_cnt, prev.get('full'))}（含网盘 **{pan_cnt}** 站{_fmt_delta(pan_cnt, prev.get('pan_in_full'))}） |\n"
            f"| 精简版 (`tvbox_lite.json`) | **{lite_cnt}** 站{_fmt_delta(lite_cnt, prev.get('lite'))}（统一首页 + 首屏带海报高速片库 + 真分片测速） |\n"
            f"| 网盘专版 (`tvbox_pan.json`) | **{pan_only_cnt}** 站{_fmt_delta(pan_only_cnt, prev.get('pan_only'))}（统一首页 + 并发网盘） |\n"
            f"| 精选直播 (`tvbox_live.txt`) | **{live_cnt}** 条{_fmt_delta(live_cnt, prev.get('live'))} |\n"
            f"| JAR 本地镜像 | **{jar_stats[2]}** 个（总存活 {jar_stats[0]}，剔除死链 {jar_stats[1]}） |\n"
            f"| 多仓入口 (`dc.json`) | **{dc_cnt}** 条 |\n"
            f"| 源仓规模 (`source_registry.json`) | 直播 **{len(registry['live_sources'])}**{_fmt_delta(len(registry['live_sources']), prev.get('reg_live'))} / "
            f"点播 **{len(registry['vod_sources'])}**{_fmt_delta(len(registry['vod_sources']), prev.get('reg_vod'))} / "
            f"CMS **{len(registry['cms_apis'])}**{_fmt_delta(len(registry['cms_apis']), prev.get('reg_cms'))} |\n\n"
            f"#### 🌐 来源平台健康度\n{provider_md}\n\n"
            f"#### 📦 主力单仓贡献\n{contrib}\n\n"
            f"#### ⚡ 精简代理节点\n{top_proxies}\n\n"
            f"#### 🚨 状态自检\n{alert_md}\n"
        )
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(md)
    except Exception as e:
        print(f"写入 Summary 失败: {e}")
