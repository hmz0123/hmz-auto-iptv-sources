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
    append_cache_buster,
    fetch_url_text,
    idn_encode,
    is_invalid_site_url,
    is_pan_site,
    parse_json_lenient,
    resolve_relative_url,
    rewrite_github_raw_with_proxy,
    run_parallel,
    sanitize_sites_unified,
)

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


def _probe_cms_first_screen_posters(site, timeout=4.0):
    """
    实测 CMS 接口在首屏默认调用 ac=list&pg=1 时是否直接返回带 vod_pic 海报的条目，
    过滤掉仅在 ac=detail 才返回海报、导致电视端首屏丢弃数据变为空白的接口。
    返回: (has_valid_posters: bool, poster_count: int, latency_ms: int)
    """
    api = str(site.get("api", "")).strip()
    if not api.startswith(("http://", "https://")) or site.get("type") != 1:
        return (False, 0, 9999)
    base_api = re.sub(r"[?&]ac=list.*", "", api.rstrip("/"))
    sep = "&" if "?" in base_api else "?"
    t0 = time.time()
    try:
        txt = fetch_url_text(f"{base_api}{sep}ac=list&pg=1", timeout=timeout)
        lat = round((time.time() - t0) * 1000)
        parsed = parse_json_lenient(txt)
        if not isinstance(parsed, dict):
            return (False, 0, lat)
        items = parsed.get("list")
        if not isinstance(items, list) or not items:
            return (False, 0, lat)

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

        return (valid_pic_cnt >= 6, valid_pic_cnt, lat)
    except Exception:
        return (False, 0, 9999)


def _select_second_screen_cms(cms_candidates, home_kws, cms_kws, prefix="🔍片库精选·"):
    """
    从前排高速 CMS 候选中挑选首屏（ac=list&pg=1）实测带海报、加载最快且无丢包的站点作为第二屏主片库
    """
    if not cms_candidates:
        return None

    probe_pool = cms_candidates[:16]

    def _check(idx_site):
        idx, s = idx_site
        ok, pic_cnt, lat = _probe_cms_first_screen_posters(s, timeout=3.0)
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
        fallback_hits = [
            (lat, -pic_cnt, idx, probe_pool[idx])
            for idx, ok, pic_cnt, lat in results
            if ok
        ]
        if fallback_hits:
            fallback_hits.sort()
            chosen = dict(fallback_hits[0][3])
        else:
            chosen = dict(probe_pool[0])
    else:
        valid_hits.sort()
        chosen = dict(valid_hits[0][6])

    raw_name = re.sub(r"^[⚡🔍🎬👑💎]+", "", str(chosen.get("name", ""))).strip()
    raw_name = re.sub(r"\(.*?\)", "", raw_name).strip()
    chosen["name"] = f"{prefix}{raw_name}"
    chosen["searchable"] = 1
    chosen["quickSearch"] = 1
    chosen["filterable"] = 0
    return chosen


def generate_static_home_feed(ordered_sites, settings, output_path="home.json"):
    """
    严格从已排定且 quickSearch == 1 的前排直连 CMS 站聚合热门片单，确保首页海报点击即秒搜
    """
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
                    return len(existing["list"])
        except Exception:
            pass

    if not interleaved:
        interleaved = [
            {
                "vod_id": "hmz_default_1",
                "type_id": 1,
                "type_name": "热门电影",
                "vod_name": "庆余年",
                "vod_pic": "https://img1.doubanio.com/view/photo/s_ratio_poster/public/p2907693868.jpg",
                "vod_remarks": "[热播剧集] 点击片名全网搜源",
                "vod_year": "2024",
                "vod_area": "大陆",
                "vod_content": "自动聚合全网4K网盘与极速直连线路。",
                "vod_play_from": "",
                "vod_play_url": "",
            }
        ]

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
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(home_payload, f, ensure_ascii=False, indent=2)
        print(f"自建纯净聚搜首页生成完成：{output_path} 共 {len(home_payload['list'])} 部精选影视（已绑定前排聚搜源）")
    except Exception as e:
        print(f"写入 {output_path} 失败: {e}")

    return len(home_payload["list"])


def write_pan_token_template(filepath="token_template.json"):
    template = {
        "_说明": [
            "1. 适用播放器：OK影视PRO、影视仓、NEWBOX、TVBox（FongMi/Takagen99 版）。",
            "2. 使用方法（二选一）：",
            "   方法A（推荐）：在 OK影视PRO / 影视仓 设置 -> 网盘配置 中直接扫码登录阿里/夸克/UC，播放器会自动全局注入。",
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
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(template, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"写入网盘 Token 模板失败: {e}")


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


def speedtest_cms_segments(cms_sites, top_n=24, workers=16):
    if not cms_sites or top_n <= 0:
        return cms_sites
    effective_top = min(int(top_n), 28)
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
    """
    统一电视端黄金前排与梯队编排：
    - T1-第1位：自建纯海报聚搜首页
    - T1-第2位：实测 ac=list&pg=1 带完整海报的高速直连 CMS 站点（保留原生完整分类，永不空屏）
    - T2~T5：置顶网盘 -> 高速直连 -> 综合爬虫 -> 其余网盘 -> 其余直连 -> 垂直专项
    """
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
        m = re.search(r"\((\d+)ms\)", str(s.get("name", "")))
        api_lat = int(m.group(1)) if m else 999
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
        src_lat = int(s.get("_src_latency", 500) or 500)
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
        print(f"第二屏已锁定首屏带海报高速站：{second_screen_cms.get('name')}")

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
            int(x.get("_src_latency", 500) or 500),
        ),
    )
    fast_pan = (
        [s for s in pan_list if int(s.get("_src_latency", 500) or 500) <= max_src_lat][:max_pan]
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
            int(x.get("_src_latency", 500) or 500),
        ),
    )
    fast_other = [
        s for s in other_list if int(s.get("_src_latency", 500) or 500) <= max_src_lat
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

    has_second_screen = (
        len(ordered_sites) >= 2
        and str(ordered_sites[1].get("name", "")).startswith("🔍片库精选·")
    )
    if not has_second_screen:
        fallback_pool = cms_list or [
            s for s in (full_tv_with_meta.get("sites") or [])
            if isinstance(s, dict) and s.get("type") == 1 and not is_douban_home_site(s)
        ]
        fallback_second = _select_second_screen_cms(
            fallback_pool, home_kws, cms_kws, prefix="🔍片库精选·"
        )
        if fallback_second:
            ordered_sites.insert(1, fallback_second)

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


def build_pan_only_config(full_tv_with_meta, tag, settings, rules, spider_md5="", version_tag=""):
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
            int(x.get("_src_latency", 500) or 500),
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
    base_tv, tag, abs_base_prefix, settings, spider_md5="", version_tag=""
):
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
    return ensure_standard_refs(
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

    now_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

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
            x["degraded"],
            not x["ok"],
            x["discovery_order"],
            x["latency"],
            -x["speed_kbs"],
        ),
    )
    selected = (
        [x for x in ranked if x["ok"] and not x["degraded"]]
        + [x for x in ranked if x["ok"] and x["degraded"]]
    )[:target_count]
    if len(selected) < target_count:
        used = {x["prefix"] for x in selected}
        selected.extend(
            [x for x in ranked if x["prefix"] not in used and not x["degraded"]][
                : target_count - len(selected)
            ]
        )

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

    lite_records = (
        sorted(
            [r for r in full_records if r["verified"]],
            key=lambda x: (int(x.get("fail_streak", 0)) * 120 + x["latency"], -x["speed_kbs"]),
        )
        or full_records
    )[:lite_count]
    with open(list_file, "w", encoding="utf-8") as f:
        json.dump(full_records, f, ensure_ascii=False, indent=2)
    with open(lite_file, "w", encoding="utf-8") as f:
        json.dump(lite_records, f, ensure_ascii=False, indent=2)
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
        alert_md = (
            "\n".join(f"- ⚠️ {a}" for a in alerts)
            if alerts
            else "- ✅ 全线健康运行，无异常告警。"
        )
        md = (
            f"### 📺 TVBox 自动更新健康简报 ({tag})\n\n"
            f"| 指标 | 数值 |\n| :--- | :--- |\n"
            f"| 统一聚搜首页 (`home.json`) | **{home_cnt}** 部精选影视（已绑定前排聚搜源，六大分类混排） |\n"
            f"| 全量版 (`tvbox.json`) | **{full_cnt}** 站{_fmt_delta(full_cnt, prev.get('full'))}（含网盘 **{pan_cnt}** 站{_fmt_delta(pan_cnt, prev.get('pan_in_full'))}） |\n"
            f"| 精简版 (`tvbox_lite.json`) | **{lite_cnt}** 站{_fmt_delta(lite_cnt, prev.get('lite'))}（统一首页 + 首屏带海报高速片库 + 真分片测速） |\n"
            f"| 网盘专版 (`tvbox_pan.json`) | **{pan_only_cnt}** 站{_fmt_delta(pan_only_cnt, prev.get('pan_only'))}（统一首页 + 并发网盘） |\n"
            f"| 精选直播 (`tvbox_live.txt`) | **{live_cnt}** 条{_fmt_delta(live_cnt, prev.get('live'))} |\n"
            f"| JAR 本地镜像 | **{jar_stats[2]}** 个（总存活 {jar_stats[0]}，剔除死链 {jar_stats[1]}） |\n"
            f"| 多仓入口 (`dc.json`) | **{dc_cnt}** 条 |\n"
            f"| 源仓规模 (`source_registry.json`) | 直播 **{len(registry['live_sources'])}**{_fmt_delta(len(registry['live_sources']), prev.get('reg_live'))} / "
            f"点播 **{len(registry['vod_sources'])}**{_fmt_delta(len(registry['vod_sources']), prev.get('reg_vod'))} / "
            f"CMS **{len(registry['cms_apis'])}**{_fmt_delta(len(registry['cms_apis']), prev.get('reg_cms'))} |\n\n"
            f"#### 📦 主力单仓贡献\n{contrib}\n\n"
            f"#### ⚡ 精简代理节点\n{top_proxies}\n\n"
            f"#### 🚨 状态自检\n{alert_md}\n"
        )
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(md)
    except Exception as e:
        print(f"写入 Summary 失败: {e}")
```[cite: 1]

---

### 2. `update_sources.py` 完整代码

```python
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
    write_actions_summary,
)
from core.live import process_live_sources_and_build
from core.utils import (
    DEFAULT_DEAD_OR_JUNK_WORDS,
    HEADERS,
    append_cache_buster,
    idn_encode,
    is_pan_site,
    load_configs,
    normalize_site_display_name,
    rewrite_github_raw_with_proxy,
    run_parallel,
    sanitize_sites_unified,
    sync_spider_jar,
    verify_and_mirror_assets,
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
    for k in ("_seg_ttfb_ms", "_latency", "_src_latency", "latency"):
        v = site.get(k)
        if isinstance(v, (int, float)) and 0 < v < 9000:
            return int(v)
    m = re.search(r"\((\d{1,4})\s*ms\)", str(site.get("name", "")))
    return int(m.group(1)) if m else 600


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
        health = float(s.get("_health_score") or s.get("health_score") or 60.0)
        score = (spd <= 0, -spd, lat, -health, idx)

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


def main():
    settings, seeds, rules = load_configs()
    th = settings.get("thresholds", {})
    dead_hosts = tuple(rules.get("dead_proxy_hosts", []))
    pan_kws = rules.get("pan_keywords", [])
    cms_kws = settings.get("pinned", {}).get("cms_keywords", [])
    invalid_kws = tuple(rules.get("junk_keywords", [])) + DEFAULT_DEAD_OR_JUNK_WORDS
    prev_counts = _snapshot_prev_counts(settings, pan_kws, invalid_kws)

    repo_owner_path = settings.get("repo_owner_path", "hmz0123/hmz-auto-iptv-sources").strip("/")
    repo_branch = settings.get("repo_branch", "main").strip("/")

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
    live_cnt = process_live_sources_and_build(registry, new_live, tag, settings)

    (
        cms_map,
        tv_base,
        ex_sites,
        ex_parses,
        vod_texts,
        source_stats,
    ) = collect_vod_and_update_registry(
        registry, new_vod, new_cms, settings, seeds, rules
    )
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
                },
            )
    for zyz_item in fetch_ziyuanzu_cms_candidates(settings):
        if zyz_item["api"].rstrip("/") not in purged_set and zyz_item["api"] not in purged_set:
            cms_map.setdefault(zyz_item["api"].rstrip("/"), zyz_item)

    val_cms = test_and_dedup_cms(cms_map, settings)
    max_cms_sites = int(th.get("max_cms_sites", 90))
    if max_cms_sites > 0 and len(val_cms) > max_cms_sites:
        val_cms = val_cms[:max_cms_sites]

    registry["cms_apis"] = list(cms_map.values())
    purged_now = _purge_dead_seeds_and_update_tracker(registry, settings, now_iso)
    if purged_now:
        alerts.append(f"已自动彻底清除长期失效死链 {len(purged_now)} 条（连续失败≥15次且满15天）。")
    save_source_registry(registry, tag, settings)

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

        ex_alive, jar_stats = verify_and_mirror_assets(ex_sites, settings, pan_kws)
        ex_alive.sort(
            key=lambda x: (
                not x.get("_is_priority", False),
                not str(x.get("jar", "")).startswith("./jars/"),
                int(x.get("_src_latency", 500) or 500),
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

        home_cnt = generate_static_home_feed(merged, settings, output_path="home.json")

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

    if not quality_gate_triggered or not os.path.exists("tvbox_pan.json"):
        pan_tv = build_pan_only_config(
            final_tv_meta, tag, settings, rules, spider_md5, version_tag=version_tag
        )
    else:
        with open("tvbox_pan.json", "r", encoding="utf-8") as f:
            pan_tv = json.load(f)

    def check_cf(domain):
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

    cf_sorted = sorted(
        run_parallel(check_cf, settings.get("urls", {}).get("cf_domains", []), workers=4),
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

    for px_list in (full_px, lite_px):
        for p in px_list:
            for k in ("url", "lite_url", "pan_url"):
                if p.get(k):
                    p[k] = rewrite_github_raw_with_proxy(p[k], "", repo_owner_path, repo_branch)

    preferred_gh_proxy = _resolve_preferred_gh_proxy_prefix(full_px, lite_px)
    for cfg_obj in (final_tv, lite_tv, pan_tv):
        apply_preferred_github_proxy(cfg_obj, preferred_gh_proxy, repo_owner_path, repo_branch)

    if not quality_gate_triggered:
        with open("tvbox.json", "w", encoding="utf-8") as f:
            json.dump(final_tv, f, ensure_ascii=False, indent=2)
        with open("tvbox_lite.json", "w", encoding="utf-8") as f:
            json.dump(lite_tv, f, ensure_ascii=False, indent=2)
        with open("tvbox_pan.json", "w", encoding="utf-8") as f:
            json.dump(pan_tv, f, ensure_ascii=False, indent=2)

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
        with open("tvbox_cf_abs.json", "w", encoding="utf-8") as f:
            json.dump(
                build_absolute_fallback_config(
                    lite_tv, tag, fastest_cf["base"], settings, spider_md5, version_tag
                ),
                f,
                ensure_ascii=False,
                indent=2,
            )
        fallback_entries.append(
            {
                "url": append_cache_buster(f"{fastest_cf['base']}/tvbox_cf_abs.json", version_tag),
                "name": f"🛡️CF应急线路 ({fastest_cf['lat']}ms)",
            }
        )

    dc_urls = (
        cf_primary_entries
        + proxy_top_entries
        + fallback_entries
        + cf_backup_entries
        + proxy_rest_entries
        + cf_failed_entries[:1]
    )

    if dc_urls:
        with open("dc.json", "w", encoding="utf-8") as f:
            json.dump({"urls": dc_urls}, f, ensure_ascii=False, indent=2)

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
    print(
        f"完成！首页 {home_cnt} 部 / 全量 {len(final_tv['sites'])} 站 / "
        f"精简 {len(lite_tv['sites'])} 站 / 网盘 {len(pan_tv['sites'])} 站 / 直播 {live_cnt} 条"
    )


if __name__ == "__main__":
    main()

### 提交与测试建议
1. 将上方 `core/builder.py` 完整代码覆盖写入仓库的 `core/builder.py`（`update_sources.py` 可直接保持不变或同步覆盖）。
2. 提交到 `main` 分支后，前往 [Actions](https://github.com/hmz0123/hmz-auto-iptv-sources/actions) 手动运行一次 **Daily IPTV Source Update & Speedtest**。
3. 完成后分别检查 `tvbox.json`、`tvbox_lite.json` 和 [tvbox_pan.json](https://github.com/hmz0123/hmz-auto-iptv-sources/tree/main) 的 `sites[1]`，确认三个版本第二屏均已正常生成。
