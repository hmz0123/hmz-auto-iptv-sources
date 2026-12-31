import datetime
from collections import Counter, defaultdict
import html
import json
import os
import re
import time
import urllib.parse
import urllib.request
from core.utils import (
    classify_source_error,
    ensure_source_tracking,
    fetch_url_text,
    idn_encode,
    record_source_check,
    run_parallel,
    source_tracking_metadata,
    cst_now_str,
)
from core.artifacts import atomic_write_text

LIVE_JUNK_CHANNEL_EXACT = {"支持作者", "公众号", "关注公众号"}
LIVE_JUNK_CHANNEL_SUBSTRINGS = ("Kunnamkulam",)
# 已实测为纯音频的 HLS 线路黑名单：在解析与历史兜底阶段直接剔除，
# 避免门禁上线前的旧产物通过「保留历史 tvbox_live.txt」把有声无画线路复活
LIVE_AUDIO_ONLY_BLOCKLIST = {
    "http://satellitepull.cnr.cn/live/wx32jsws/playlist.m3u8",
}
# 已实测频道错标的 URL 黑名单：中国电信 ITV 0130 实为安徽卫视，却被部分上游标成东方卫视
LIVE_MISLABELED_BLOCKLIST = {
    "http://218.104.239.114:9901/tsfile/live/0130_1.m3u8",
}
# 已多源交叉确认的中国电信 ITV 频道号↔频道名映射；仅对高置信条目做一致性拒绝，避免误杀
ITV_CHANNEL_CODE_MAP = {
    "0124": "东方卫视",
    "0127": "江苏卫视",
    "0130": "安徽卫视",
}
# 「东方卫视4K」（看东方4K）为东方卫视4K超高清独立频道，不并入传统东方卫视高清版
UHD_CHANNEL_KEEP_NAMES = {
    "东方卫视4K", "看东方4K", "东方卫视4K超高清", "看东方4K超高清",
}
# 直播场景不需要的分组：纯广播/电台、动漫动画，以及上游时间戳伪分组（如「更新时间,#genre#」）
LIVE_EXCLUDED_GROUP_KEYWORDS = ("广播", "动漫", "动画", "更新时间")

# 人工核验保底频道：公开源波动或纯音频污染时保证重点频道仍有合规视频线路；
# 仍然完整经过下方测速与 TS/PAT/PMT 视频轨门禁，不放宽任何质量条件
PINNED_LIVE_CHANNELS = [
    {"name": "江苏卫视", "url": "http://59.172.112.202:8000/hls/20/index.m3u8"},
    {"name": "江苏卫视", "url": "https://shangyan-livod-cdn.cmsrict.com/gitv_live/G_JIANGSU-HQ/G_JIANGSU-HQ.m3u8"},
    {"name": "CCTV1", "url": "http://shangyan-livod-cdn.cmsrict.com/gitv_live/G_CCTV-1-HQ/G_CCTV-1-HQ.m3u8"},
    {"name": "东方卫视", "url": "http://bp-resource-dfl.bestv.cn/155/3/video.m3u8"},
    {"name": "东方卫视4K", "url": "https://bp-resource-dfl.bestv.cn/148/3/video.m3u8"},
]
# 公网家庭宽带仅可播 http/https 单播源：组播 rtp/udp 与 rtmp/rtsp/mms/p2p/mitv 一律拒绝，
# 避免不可播线路白占每频道配额（净化前 rtp+rtmp 共 120 条、涉及 113 个频道）
ALLOWED_LIVE_SCHEMES = ("http", "https")

# CGTN 语言标签中英统一，避免 CGTNFRENCH / CGTN法语 等同频道拆成多项
CGTN_LANGUAGE_ALIASES = {
    "ENGLISH": "英语",
    "FRENCH": "法语",
    "SPANISH": "西语",
    "ARABIC": "阿语",
    "RUSSIAN": "俄语",
    "DOCUMENTARY": "纪录",
    "记录": "纪录",
    "GLOBALBIZ": "环球商务",
}
CCTV_REGION_ALIASES = {
    "AMERICA": "美洲", "美洲": "美洲",
    "EUROPE": "欧洲", "欧洲": "欧洲",
    "ASIA": "亚洲", "亚洲": "亚洲",
}
# 频道名精准防误并：CCTV 台号必须为完整 1~2 位数字（后不接数字），
# 防止 CCTV13新闻 被按前缀截成 CCTV1；无「卫视」字样的省名前缀频道（湖南都市/湖南经视）
# 保持原名，绝不并入「湖南卫视」
CCTV_NUMBERED_CHANNEL_PATTERN = re.compile(
    r"^CCTV[\s\-]*(\d{1,2}\+?)(?!\d)(?=$|[\s]|[\u4e00-\u9fff])", re.IGNORECASE
)
# URL 路径交叉防串台特征：CCTV 编号 / 电信 ITV 000N 频道号 / 省级卫视拼音
URL_CCTV_NUMBER_PATTERN = re.compile(r"cctv[\s_\-]*(\d{1,2}\+?)(?!\d)", re.IGNORECASE)
URL_ITV_CCTV_CODE_PATTERN = re.compile(r"(?<![0-9])(00\d{2})_\d+\.m3u8", re.IGNORECASE)
PROVINCIAL_SATELLITE_PINYIN = {
    "北京卫视": ("beijing",),
    "天津卫视": ("tianjin",),
    "河北卫视": ("hebei",),
    "山西卫视": ("shanxi",),
    "内蒙古卫视": ("neimenggu",),
    "辽宁卫视": ("liaoning",),
    "吉林卫视": ("jilin",),
    "黑龙江卫视": ("heilongjiang",),
    "东方卫视": ("shanghai", "dongfang"),
    "江苏卫视": ("jiangsu",),
    "浙江卫视": ("zhejiang",),
    "安徽卫视": ("anhui",),
    "福建卫视": ("fujian",),
    "江西卫视": ("jiangxi",),
    "山东卫视": ("shandong",),
    "河南卫视": ("henan",),
    "湖北卫视": ("hubei",),
    "湖南卫视": ("hunan",),
    "广东卫视": ("guangdong",),
    "广西卫视": ("guangxi",),
    "海南卫视": ("hainan",),
    "深圳卫视": ("shenzhen",),
    "重庆卫视": ("chongqing",),
    "四川卫视": ("sichuan",),
    "贵州卫视": ("guizhou",),
    "云南卫视": ("yunnan",),
    "西藏卫视": ("xizang", "tibet"),
    # 部分上游把陕西拼作 shanxi，与山西共用该拼写，避免误杀陕西卫视
    "陕西卫视": ("shaanxi", "shanxi"),
    "甘肃卫视": ("gansu",),
    "青海卫视": ("qinghai",),
    "宁夏卫视": ("ningxia",),
    "新疆卫视": ("xinjiang",),
}
# 省份拼音 -> 可归属的频道集合（同一拼音可兼容山西/陕西等易混拼写）
PROVINCIAL_PINYIN_OWNERS = defaultdict(set)
for _satellite, _tokens in PROVINCIAL_SATELLITE_PINYIN.items():
    for _token in _tokens:
        PROVINCIAL_PINYIN_OWNERS[_token].add(_satellite)
PROVINCIAL_PINYIN_OWNERS = {k: frozenset(v) for k, v in PROVINCIAL_PINYIN_OWNERS.items()}

# 弱流/高延迟抖动降权权重：低分片吞吐与高延迟均加权扣分，
# 让高带宽、低延迟的稳定直连源优先排在同频道线路 1、2 位
STABLE_STREAM_MIN_KBPS = 300.0
STABLE_STREAM_MAX_LATENCY_MS = 250.0
WEAK_STREAM_KBPS_PENALTY = 0.9
WEAK_STREAM_LATENCY_PENALTY = 1.6
WEAK_STREAM_MAX_PENALTY = 500.0
SPEED_BONUS_CAP = 300
SPEED_BONUS_DIVISOR = 4.0

# 产物分组白名单（fail-closed）：只保留真正的电视直播分组，其余点播/轮播/测试分组
# （港台综艺、海外剧、数字、历年春晚、精选地方与轮播等）一律丢弃
LIVE_GENRE_ORDER = [
    "CCTV央视频道",
    "地方卫视频道",
    "港澳台",
    "体育频道",
    "儿童频道",
    "地方频道",
]

# 上游模糊/别名分组归一（键统一按小写匹配）
LIVE_GROUP_ALIASES = {
    "央视频道": "CCTV央视频道",
    "央视": "CCTV央视频道",
    "cctv": "CCTV央视频道",
    "卫视": "地方卫视频道",
    "卫视频道": "地方卫视频道",
    "体育": "体育频道",
    "体育赛事": "体育频道",
    "hongkong": "港澳台",
    "香港": "港澳台",
    "新聞": "港澳台",
    "新闻": "港澳台",
    "綜合": "港澳台",
    "综合": "港澳台",
    "地方频道": "地方频道",
}
# 省市地方台分组：分组名形如「四川频道」「江苏频道」，统一归入地方频道
LIVE_PROVINCIAL_GROUP_PATTERN = re.compile(r"^[\u4e00-\u9fa5]{2,4}频道$")
# 原本会落入淘汰分组的组名（含空组名）：仅这些分组允许按频道名做二次归类，
# 其余未知分组（数字、国际台、港台综艺、海外剧等）直接丢弃
LIVE_FALLBACK_GROUPS = frozenset(
    {"", "未分组", "其他", "4k", "4k频道", "央视卫视", "精选地方与轮播"}
)
# 轮播/晚会类内容不属于电视直播频道，命中即丢弃（频道名或上游组名任一命中）
LIVE_REJECT_NAME_KEYWORDS = ("春晚", "轮播")
# 二次归类用的频道名特征：儿童频道 / 地方频道；境外与中央台类名称不归入地方频道
LIVE_KIDS_NAME_KEYWORDS = ("少儿", "儿童", "卡通", "幼教", "亲子")
LIVE_LOCAL_NAME_KEYWORDS = ("频道", "教育", "公共", "都市", "生活", "科教")
LIVE_FOREIGN_NAME_KEYWORDS = (
    "韩国", "朝鲜", "日本", "美国", "俄罗斯", "英国", "法国", "德国", "印度", "越南",
    "泰国", "新加坡", "马来西亚", "菲律宾", "印尼", "澳大利亚", "加拿大", "欧洲",
    "美洲", "非洲", "中央台",
)
# 伪直播（点播切片）频道名：分集特征优先判定，其余特征对真频道名豁免
PSEUDO_LIVE_EPISODE_PATTERN = re.compile(r"第[0-9一二三四五六七八九十百千零两]+[集期话]")
PSEUDO_LIVE_NAME_PATTERN = re.compile(r"正片|完结|全\d+集|精选.{0,6}首|^\d{2,5}[.\s、_-]")
PSEUDO_LIVE_EXEMPT_KEYWORDS = ("频道", "台", "卫视", "CCTV", "CGTN")
# 点播切片/违规干扰域名兜底黑名单（config/rules.json 的 live_blocked_domains 读取失败时生效）
LIVE_BLOCKED_DOMAINS_FALLBACK = (
    "taopianplay1.com", "bfikuncdn.com", "siauliairsavlt.pw", "cdn2020.com", "redtvbig",
    "v.fengbao14.com", "vd3.bdstatic.com", "lunbo.ottiptv.cc", "vodcdn.video.taobao.com",
    "play.modujx17.com", "bizcommon.alicdn.com",
)

# 重点频道（CCTV1~17、CCTV5+ 与 31 个省级卫视）：优先凑满软目标线路数、单频道上限更高，
# 优先保障电视端换台与断网切源的多线冗余；单频道 3 条为达标合格线，
# 个别冷门卫视临时不足时只输出告警，不触发整轮回滚（保留旧产物）
PRIORITY_LIVE_CHANNELS = frozenset(
    [f"CCTV{i}" for i in range(1, 18)]
    + ["CCTV5+"]
    + [
        "北京卫视", "天津卫视", "河北卫视", "山西卫视", "内蒙古卫视", "辽宁卫视",
        "吉林卫视", "黑龙江卫视", "东方卫视", "江苏卫视", "浙江卫视", "安徽卫视",
        "福建卫视", "江西卫视", "山东卫视", "河南卫视", "湖北卫视", "湖南卫视",
        "广东卫视", "广西卫视", "海南卫视", "重庆卫视", "四川卫视", "贵州卫视",
        "云南卫视", "西藏卫视", "陕西卫视", "甘肃卫视", "青海卫视", "宁夏卫视",
        "新疆卫视",
    ]
)
# 重点频道分层配额默认值（可由 config/settings.json thresholds 覆盖）
PRIORITY_MAX_STREAMS_PER_CHANNEL = 8
PRIORITY_SOFT_TARGET_PER_CHANNEL = 6
PRIORITY_MIN_QUALIFIED_PER_CHANNEL = 3
# 非优先分组限额默认值：避免港澳台/体育/儿童/地方频道吃掉总配额，把空间留给央视/卫视
NON_PRIORITY_GROUP_LIMITS = {
    "港澳台": 80,
    "体育频道": 60,
    "儿童频道": 40,
    "地方频道": 120,
}
OTHER_GROUP_LIMIT = 40

# 分组内频道固定顺序：同频道线路紧挨，线路按测速评分/延迟从优到劣，频道按下列规范顺序
# 央视组：主号 1~17 严格升序，CCTV4 地区版紧随 CCTV4、CCTV5+ 紧随 CCTV5；
# 其余央视专业频道按名称排在其后，CGTN 系列按名称置末
CCTV_CHANNEL_ORDER = (
    "CCTV1", "CCTV2", "CCTV3", "CCTV4", "CCTV4欧洲", "CCTV4美洲", "CCTV5", "CCTV5+",
) + tuple(f"CCTV{i}" for i in range(6, 18))
# 地方卫视组：一线热门卫视置顶（严格按指定顺序）
TOP_SATELLITE_CHANNEL_ORDER = (
    "湖南卫视", "浙江卫视", "东方卫视", "江苏卫视", "北京卫视", "深圳卫视", "广东卫视",
    "山东卫视", "安徽卫视", "湖北卫视", "四川卫视", "重庆卫视", "天津卫视", "辽宁卫视",
    "黑龙江卫视",
)
# 其余省级卫视固定规范顺序（行政区划惯用次序），非主流小卫视排末尾按名称稳定排序
PROVINCIAL_SATELLITE_ORDER = (
    "河北卫视", "山西卫视", "内蒙古卫视", "吉林卫视", "福建卫视", "江西卫视",
    "河南卫视", "广西卫视", "海南卫视", "贵州卫视", "云南卫视", "西藏卫视",
    "陕西卫视", "甘肃卫视", "青海卫视", "宁夏卫视", "新疆卫视",
)
# 其余分组主推核心频道：核心频道按列表靠前，其余按名称稳定排序
NON_PRIORITY_GROUP_CHANNEL_ORDER = {
    "港澳台": (
        "TVB翡翠台", "香港翡翠", "凤凰中文", "凤凰资讯", "无线新闻", "TVB无线新闻",
        "明珠台", "TVBPlus", "TVBS新闻台", "东森新闻台", "民视", "台视", "华视",
        "中视", "澳视澳门", "澳门莲花",
    ),
    "体育频道": (
        "广东体育", "纬来体育", "足球频道", "NBA TV", "The NBA Channel", "UFC",
        "F1 Channel", "DAZN体育1", "DAZN体育2", "Sky Sports F1", "精品体育", "体育休闲",
    ),
    "儿童频道": (
        "金鹰卡通", "嘉佳卡通", "卡酷少儿", "浙江少儿", "龙华卡通", "央视少儿",
    ),
    "地方频道": (
        "广东珠江", "齐鲁频道", "山东教育", "都市频道", "新闻频道", "公共频道",
        "生活频道", "教育频道", "法治频道", "电视剧频道",
    ),
}
_SATELLITE_DECOR_PREFIX_PATTERN = re.compile(r"^[^A-Za-z0-9\u4e00-\u9fff]+")
_SATELLITE_BRTV_PREFIX_PATTERN = re.compile(r"^BRTV\s*", re.IGNORECASE)


def normalize_channel_name(raw_name):
    name = str(raw_name or "").strip().strip("\"'")
    if name in UHD_CHANNEL_KEEP_NAMES:
        return "东方卫视4K"
    name = re.sub(r"[\[\(（【][^\]\)）】]*[\]\)）】]", "", name).strip()
    name = re.sub(
        r"[-_\s]*(?:4k|2160p?|1080p?|720p?|uhd|fhd|hd|sd|超清|高清|标清|蓝光|高码|ipv6|ipv4|备用\d*)$",
        "",
        name,
        flags=re.IGNORECASE,
    ).strip()
    upper = name.upper()
    # 地区版先于主号归一：CCTV-4 America / CCTV-4 中文国际美洲 -> CCTV4美洲，不与 CCTV4 混淆
    m_region = re.match(
        r"^CCTV[\s\-]*(\d{1,2}\+?)(?!\d)(?:[\s\-]+(AMERICA|EUROPE|ASIA|美洲|欧洲|亚洲)|[\s]*中文国际(美洲|欧洲|亚洲))",
        upper,
    )
    if m_region:
        region = m_region.group(2) or m_region.group(3)
        return f"CCTV{m_region.group(1)}{CCTV_REGION_ALIASES.get(region.upper(), region)}"
    # CCTV 主号归一：仅完整 1~2 位台号可跟栏目名收敛到 CCTV{num}；
    # (?!\d) 防止 CCTV13新闻 被截成 CCTV1，CCTV+ 1/2、Red CCTV 等非标准写法不误并
    m_cctv = CCTV_NUMBERED_CHANNEL_PATTERN.match(upper)
    if m_cctv:
        return f"CCTV{m_cctv.group(1)}"
    if upper.startswith("CGTN"):
        suffix = name[4:].lstrip("-_ \t")
        alias = CGTN_LANGUAGE_ALIASES.get(suffix.upper()) or CGTN_LANGUAGE_ALIASES.get(suffix)
        if alias:
            return f"CGTN{alias}"
        return "CGTN" + re.sub(r"[-\s]+", "", suffix)
    if "卫视" in name:
        name = re.sub(r"(?:高清|频道)$", "", name).strip()
    return name or str(raw_name).strip()


def is_priority_live_channel(name):
    """判断频道是否属于重点频道（CCTV1~17、CCTV5+、31 个省级卫视），用于分层配额与额外重试"""
    return normalize_channel_name(name) in PRIORITY_LIVE_CHANNELS


_LIVE_BLOCKED_DOMAINS_CACHE = None


def load_live_blocked_domains():
    """读取 config/rules.json 的 live_blocked_domains（进程内缓存，读取失败用内置兜底）"""
    global _LIVE_BLOCKED_DOMAINS_CACHE
    if _LIVE_BLOCKED_DOMAINS_CACHE is None:
        domains = {d.lower() for d in LIVE_BLOCKED_DOMAINS_FALLBACK}
        try:
            rules_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "config",
                "rules.json",
            )
            with open(rules_path, "r", encoding="utf-8") as stream:
                data = json.load(stream)
            for item in data.get("live_blocked_domains", []) or []:
                text = str(item).strip().lower()
                if text:
                    domains.add(text)
        except Exception:
            pass
        _LIVE_BLOCKED_DOMAINS_CACHE = frozenset(domains)
    return _LIVE_BLOCKED_DOMAINS_CACHE


def is_blocked_live_url(url):
    """点播切片/违规干扰域名黑名单：URL 小写包含匹配，覆盖子域、端口与品牌词"""
    lower = str(url or "").lower()
    if not lower:
        return False
    return any(domain in lower for domain in load_live_blocked_domains())


def is_abnormal_group_name(group):
    """上游把 URL 当分组名的脏数据（http 开头或含 githubusercontent）"""
    text = str(group or "").strip().lower()
    return text.startswith("http") or "githubusercontent" in text


def is_pseudo_live_name(name):
    """拦截点播切片伪直播条目：第X集/第X期/正片/完结/精选X首/数字编号前缀。

    含分集特征的一律拦截；其余特征对重点频道与含「频道/台/卫视/CCTV/CGTN」的真频道名豁免。
    """
    text = str(name or "").strip()
    if not text:
        return False
    if PSEUDO_LIVE_EPISODE_PATTERN.search(text):
        return True
    if is_priority_live_channel(text):
        return False
    if any(k in text for k in PSEUDO_LIVE_EXEMPT_KEYWORDS):
        return False
    return bool(PSEUDO_LIVE_NAME_PATTERN.search(text))


def _reclassify_by_name(name):
    """对淘汰分组条目按频道名二次归类：儿童频道 / 地方频道，无法归属返回 None"""
    text = str(name or "").strip()
    if not text:
        return None
    if any(k in text for k in LIVE_KIDS_NAME_KEYWORDS):
        return "儿童频道"
    if any(k in text for k in LIVE_FOREIGN_NAME_KEYWORDS):
        return None
    if any(k in text for k in LIVE_LOCAL_NAME_KEYWORDS) or text.endswith("台"):
        return "地方频道"
    return None


def _probe_attempts(name, url, pinned_urls):
    """探测尝试次数：人工保底频道 4 次、重点频道额外 1 次（3 次）、普通线路 2 次。

    仅增加瞬时网络或单片抖动的重试机会，不放宽任何测速/视频轨/PES 门禁阈值。
    """
    if url in (pinned_urls or ()):
        return 4
    return 3 if is_priority_live_channel(name) else 2


def live_weak_stream_penalty(channel):
    """弱流/高延迟抖动惩罚分：分片吞吐低于 300KB/s 或延迟高于 250ms 均加权扣分，稳定直连为 0"""
    def _num(value, default=0.0):
        try:
            return float(value) if value is not None else default
        except (TypeError, ValueError):
            return default

    slice_kbs = _num(channel.get("slice_kbs"), 0.0)
    latency = _num(channel.get("latency"), 999.0)
    penalty = 0.0
    if 0 <= slice_kbs < STABLE_STREAM_MIN_KBPS:
        penalty += (STABLE_STREAM_MIN_KBPS - slice_kbs) * WEAK_STREAM_KBPS_PENALTY
    if latency > STABLE_STREAM_MAX_LATENCY_MS:
        penalty += (latency - STABLE_STREAM_MAX_LATENCY_MS) * WEAK_STREAM_LATENCY_PENALTY
    return round(min(WEAK_STREAM_MAX_PENALTY, penalty), 1)


def _line_quality_key(item):
    """同频道线路质量排序键：score + 未计入 score 的弱流惩罚，数值越小越优。

    实测条目在 test_channel 中已把 weak_penalty 计入 score；离线夹具若只有
    slice_kbs/latency，则在此补齐惩罚，保证高带宽低延迟直连源排在线路 1、2 位。
    """
    def _num(value, default=999.0):
        try:
            return float(value) if value is not None else default
        except (TypeError, ValueError):
            return default

    weak_penalty = (
        _num(item["weak_penalty"], 0.0)
        if "weak_penalty" in item
        else live_weak_stream_penalty(item)
    )
    return (
        _num(item.get("score", 999)) + weak_penalty,
        _num(item.get("latency", 999)),
        str(item.get("url", "")),
    )


def _satellite_order_name(name):
    """卫视排序名：仅剥离装饰表情/台标前缀用于顺序匹配，不改变归一化合源口径"""
    text = _SATELLITE_DECOR_PREFIX_PATTERN.sub("", str(name or "").strip())
    return _SATELLITE_BRTV_PREFIX_PATTERN.sub("", text)


def _channel_group_order_key(group, name):
    """频道在分组内的顺序键：(层级, 层级内序号, 频道名)；层级越小越靠前"""
    if group == "CCTV央视频道":
        if name in CCTV_CHANNEL_ORDER:
            return (0, CCTV_CHANNEL_ORDER.index(name), name)
        upper = name.upper()
        if upper.startswith("CGTN"):
            return (2, 0, name)
        if upper.startswith("CCTV") or "央视" in name or "中央" in name:
            return (1, 0, name)
        return (3, 0, name)
    if group == "地方卫视频道":
        clean = _satellite_order_name(name)
        if clean in TOP_SATELLITE_CHANNEL_ORDER:
            return (0, TOP_SATELLITE_CHANNEL_ORDER.index(clean), name)
        if clean in PROVINCIAL_SATELLITE_ORDER:
            return (1, PROVINCIAL_SATELLITE_ORDER.index(clean), name)
        return (2, 0, name)
    core = NON_PRIORITY_GROUP_CHANNEL_ORDER.get(group, ())
    if name in core:
        return (0, core.index(name), name)
    return (1, 0, name)


def sort_group_channels(group, items):
    """分组内频道排序：同归一化频道名的线路紧挨，线路按评分/延迟从优到劣，频道按组规范顺序。

    入参 name 已由 parse_live_content 统一归一化，此处直接按 name 聚合（避免二次归一
    把 CCTV4美洲/CCTV4欧洲 等地区版重新并回 CCTV4）；再固定频道顺序，频道内部按
    (score + 弱流惩罚, latency, url) 升序（即测速质量从优到劣，高带宽低延迟优先），
    未列入规范表者按名称稳定排序。
    """
    by_name = defaultdict(list)
    for item in items:
        by_name[str(item.get("name", ""))].append(item)
    ordered = []
    for name in sorted(by_name, key=lambda n: _channel_group_order_key(group, n)):
        ordered.extend(sorted(by_name[name], key=_line_quality_key))
    return ordered


def allocate_channel_quota(
    groups,
    max_live_total,
    max_per_ch,
    priority_max_per_ch=PRIORITY_MAX_STREAMS_PER_CHANNEL,
    priority_soft_target=PRIORITY_SOFT_TARGET_PER_CHANNEL,
    priority_min_qualified=PRIORITY_MIN_QUALIFIED_PER_CHANNEL,
    non_priority_group_limits=None,
    other_group_limit=OTHER_GROUP_LIMIT,
):
    """直播线路分层配额分配：重点频道先凑满软目标，再按分数顺序补齐到各自上限。

    - 重点频道单频道上限 priority_max_per_ch，并优先凑满 priority_soft_target 条；
      普通频道仍受 max_per_ch 约束。
    - 非优先分组限额把总量配额让给央视/卫视等直播主频道。
    - 单频道不足 priority_min_qualified 条的重点频道只返回告警清单，不阻断发布。

    返回 (分组 -> 线路列表, 未达合格线的 [(频道名, 已分配条数)])。
    """
    limits = dict(NON_PRIORITY_GROUP_LIMITS)
    limits.update(non_priority_group_limits or {})
    per_name, group_count, taken = defaultdict(int), defaultdict(int), set()
    kept = {g: [] for g in groups}
    total = 0

    def try_take(group, item, ceiling):
        nonlocal total
        key = (item["name"], item["url"])
        if total >= max_live_total or key in taken or per_name[item["name"]] >= ceiling:
            return
        cap = limits.get(group)
        if cap is None and group not in LIVE_GENRE_ORDER:
            cap = other_group_limit
        if cap is not None and group_count[group] >= int(cap):
            return
        taken.add(key)
        per_name[item["name"]] += 1
        group_count[group] += 1
        kept[group].append(item)
        total += 1

    # 第一轮：重点频道优先凑满软目标，避免被长尾频道挤掉配额
    for group, items in groups.items():
        for item in items:
            if is_priority_live_channel(item["name"]):
                try_take(group, item, priority_soft_target)
    # 第二轮：按原有分组与分数顺序补齐到各自上限
    for group, items in groups.items():
        for item in items:
            ceiling = (
                priority_max_per_ch
                if is_priority_live_channel(item["name"])
                else max_per_ch
            )
            try_take(group, item, ceiling)

    trimmed = {}
    for group, items in kept.items():
        if not items:
            continue
        trimmed[group] = sort_group_channels(group, items)
    shortfalls = [
        (name, per_name.get(name, 0))
        for name in sorted(PRIORITY_LIVE_CHANNELS)
        if per_name.get(name, 0) < priority_min_qualified
    ]
    return trimmed, shortfalls


def sanitize_live_stream_url(raw_url):
    if not raw_url:
        return ""
    url = html.unescape(str(raw_url).strip())
    url = re.sub(r"&quot;?", "", url, flags=re.IGNORECASE)
    url = url.replace("\\r", "").replace("\\n", "").replace("\\t", "")
    url = url.strip("\"'`,; \t\r\n\x00-\x1f\x7f")
    if not url:
        return ""

    for part in (p.strip("\"'`,; \t\r\n\x00-\x1f\x7f") for p in url.split("#") if p.strip()):
        part = re.sub(r"\?%E5%85%B3%E6%B3%A8%E5%BE%AE.*$", "", part)
        part = re.sub(r"[?&]zzhed\??$", "", part, flags=re.IGNORECASE).rstrip("?")
        if any(ch in part for ch in ('"', "'", "<", ">", "\r", "\n")):
            continue
        try:
            parsed = urllib.parse.urlparse(part)
            if parsed.scheme.lower() in ALLOWED_LIVE_SCHEMES and parsed.netloc:
                return part
        except Exception:
            continue
    return ""


def itv_channel_code_mismatch(name, url):
    """中国电信 ITV 频道号与标注频道名一致性检查：已知频道号且名称不符时返回 True"""
    m = re.search(r"/tsfile/live/(\d{4})_\d+\.m3u8", str(url or ""))
    if not m:
        return False
    expected = ITV_CHANNEL_CODE_MAP.get(m.group(1))
    return bool(expected and normalize_channel_name(name) != expected)


def is_channel_url_mismatch(name, url):
    """URL 路径与频道名交叉防串台：路径/参数指向另一编号央视或省份卫视时返回 True。

    - 仅检查 path/query，不检查 host，避免 CDN 域名含地名误杀正常线路；
    - CCTV 台号（cctv5 / G_CCTV-13-HQ）与电信 ITV 000N 码（0008_1）均映射为台号；
    - 省级卫视拼音（jiangsu / zhejiang / guangdong 等）按省份归属校验；
    - 路径同时命中目标频道与其它频道时不拦截，避免误伤聚合/多频道复用地址。
    """
    norm = normalize_channel_name(name)
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
        target_path = f"{parsed.path}?{parsed.query}".lower()
    except Exception:
        return False
    if not target_path or target_path == "?":
        return False

    m_target = CCTV_NUMBERED_CHANNEL_PATTERN.match(norm.upper())
    target_cctv = m_target.group(1) if m_target else None
    if not target_cctv and norm not in PROVINCIAL_SATELLITE_PINYIN:
        return False

    implied_cctv = {m.group(1) for m in URL_CCTV_NUMBER_PATTERN.finditer(target_path)}
    for m in URL_ITV_CCTV_CODE_PATTERN.finditer(target_path):
        num = int(m.group(1)[2:])
        if 1 <= num <= 17:
            implied_cctv.add(str(num))
    if implied_cctv:
        if target_cctv is None:
            return True
        # CCTV5+ 与 cctv5 属同频道家族，允许相互匹配
        if target_cctv not in implied_cctv and target_cctv.rstrip("+") not in implied_cctv:
            return True

    for token, owners in PROVINCIAL_PINYIN_OWNERS.items():
        if token in target_path and norm not in owners:
            return True
    return False


def is_valid_channel_entry(name, url):
    """单条直播线路准入：黑名单、ITV 一致性、URL 交叉防串台、协议白名单与伪直播名拦截。

    该函数在解析、上一轮继承与历史兜底三处调用，保证全链路口径一致。
    """
    if (
        not name or not url
        or url in LIVE_AUDIO_ONLY_BLOCKLIST
        or url in LIVE_MISLABELED_BLOCKLIST
        or itv_channel_code_mismatch(name, url)
        or is_channel_url_mismatch(name, url)
    ):
        return False
    # 协议白名单：公网家庭宽带仅可播 http/https，组播 rtp/udp 与 rtmp/rtsp 一律拒绝
    if not str(url).lower().startswith(("http://", "https://")):
        return False
    # 点播切片/违规干扰域名黑名单（config/rules.json 的 live_blocked_domains）
    if is_blocked_live_url(url):
        return False
    # 伪直播（点播切片）频道名：第X集/第X期/正片/完结/精选X首/数字编号前缀
    if is_pseudo_live_name(name):
        return False
    if name in LIVE_JUNK_CHANNEL_EXACT or any(sub in name for sub in LIVE_JUNK_CHANNEL_SUBSTRINGS):
        return False
    if re.search(r"[\u4e00-\u9fff]", name):
        return True
    upper = name.upper()
    return any(tag in upper for tag in ("CCTV", "CGTN", "TVB", "NBA", "UFC", "F1", "4K"))


def categorize_channel(name, raw_group=""):
    """按频道名优先归入白名单直播分组；无法归属时返回 None（fail-closed，由调用方丢弃）。

    产物只保留 LIVE_GENRE_ORDER 六个分组；淘汰分组仅允许按频道名做一次二次归类。
    """
    text = str(name or "").strip()
    upper = text.upper()
    rg = str(raw_group or "").strip()
    if is_abnormal_group_name(rg):
        return None
    # 轮播/晚会类内容（历年春晚、轮播剧场等）不属于电视直播频道，直接丢弃；
    # 组名含「春晚」的整体丢弃，含「轮播」的淘汰分组仍允许按频道名二次归类
    if any(k in text for k in LIVE_REJECT_NAME_KEYWORDS) or "春晚" in rg:
        return None
    # 1) 频道名优先（沿用既有判定，避免上游混合组名污染分类）
    # 「中央」不能裸子串匹配：韩国中央台、朝鲜中央台等境外频道不是央视
    if (
        "CCTV" in upper
        or "CGTN" in upper
        or "央视" in text
        or "中央电视台" in text
        or "中央广播电视总台" in text
        or re.match(r"^中央\d+套", text)
    ):
        return "CCTV央视频道"
    if "卫视" in text:
        return "地方卫视频道"
    if any(
        k in upper
        for k in ("凤凰", "翡翠", "明珠", "无线", "TVB", "香港", "澳门", "台湾", "东森", "中天", "民视", "年代")
    ):
        return "港澳台"
    if "体育" in text or any(k in upper for k in ("NBA", "UFC", "F1", "CBA", "英超", "欧冠")):
        return "体育频道"
    if any(k in text for k in LIVE_KIDS_NAME_KEYWORDS):
        return "儿童频道"
    # 2) 上游分组归一：白名单分组、别名分组与省市地方台分组
    if rg in LIVE_GENRE_ORDER:
        return rg
    alias = LIVE_GROUP_ALIASES.get(rg.lower())
    if alias:
        return alias
    if LIVE_PROVINCIAL_GROUP_PATTERN.match(rg):
        return "地方频道"
    # 3) 仅原本会落入淘汰分组的条目允许二次归类，其余未知分组直接丢弃
    if rg.lower() in LIVE_FALLBACK_GROUPS:
        return _reclassify_by_name(text)
    return None


def is_excluded_live_group(group):
    """直播产物排除广播、动漫与上游时间戳伪分组，把配额让给央视/卫视直播频道"""
    return any(k in str(group or "") for k in LIVE_EXCLUDED_GROUP_KEYWORDS)


def parse_live_content(content):
    parsed, current_info, current_genre = [], {}, ""
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        if "#genre#" in line:
            current_genre = line.split(",", 1)[0].strip()
            current_info = None
            continue
        if line.startswith("#EXTINF:"):
            name_match = re.search(r",([^,]+)$", line)
            norm_name = normalize_channel_name(name_match.group(1).strip() if name_match else "未知频道")
            group_match = re.search(r'group-title="([^"]+)"', line)
            raw_group = group_match.group(1).strip() if group_match else ""
            group = categorize_channel(norm_name, raw_group)
            # 分组白名单 fail-closed：无法归属（None）、异常组名与排除分组一律丢弃
            current_info = None if (
                group is None
                or is_excluded_live_group(group)
                or is_excluded_live_group(raw_group)
            ) else {"name": norm_name, "group": group}
        elif "://" in line and not line.startswith("#") and current_info:
            clean_u = sanitize_live_stream_url(line)
            if is_valid_channel_entry(current_info["name"], clean_u):
                current_info["url"] = clean_u
                parsed.append(current_info)
            current_info = {}
        elif "," in line and "://" in line and not line.startswith("#"):
            ch_name, raw_u = line.split(",", 1)
            norm_name = normalize_channel_name(ch_name)
            group = categorize_channel(norm_name, current_genre)
            clean_u = sanitize_live_stream_url(raw_u)
            if (
                group is not None
                and not is_excluded_live_group(group)
                and not is_excluded_live_group(current_genre)
                and is_valid_channel_entry(norm_name, clean_u)
            ):
                parsed.append({"name": norm_name, "group": group, "url": clean_u})
    return parsed


def _is_valid_stream_chunk(chunk, content_type=""):
    if not chunk or "text/html" in content_type.lower():
        return False
    head_str = chunk[:256].lstrip().lower()
    if head_str.startswith(b"<!doctype") or head_str.startswith(b"<html"):
        return False
    if b"#extm3u" in head_str or chunk[0:1] == b"\x47" or chunk[:3] == b"FLV" or b"ftyp" in chunk[:32]:
        return True
    return any(t in content_type.lower() for t in ("video/", "audio/", "mpegurl", "octet-stream"))


def _live_quality_bonus(channel):
    text = f"{channel.get('name', '')} {channel.get('url', '')}".lower()
    bonus = 0
    if any(k in text for k in ("4k", "2160", "uhd")):
        bonus += 180
    elif any(k in text for k in ("1080", "fhd", "蓝光", "高码", "超清")):
        bonus += 120
    elif any(k in text for k in ("720", "hd", "高清")):
        bonus += 60
    if re.search(r"https?://\[[0-9a-f:]+\]", text):
        bonus += 50
    return bonus


# MPEG-TS PMT 中常见视频 stream_type（H.264=0x1B、H.265=0x24 等）
TS_VIDEO_STREAM_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24, 0x25, 0x26, 0x27}


def _is_radio_channel_name(name: str) -> bool:
    """纯广播/电台频道允许无视频轨；「XX广播电视台」属电视频道，不放行"""
    s = (name or "").strip().lower()
    if "广播电视台" in s or "电视台" in s:
        return False
    return any(k in s for k in ("广播", "电台", "之声", "fm"))


def _hls_is_stale_or_audio_only(m3u8_text: str) -> bool:
    """拒绝冻结/回放流（PROGRAM-DATE-TIME 超过 1 天）与显式纯音频 HLS master"""
    lines = [ln.strip() for ln in m3u8_text.splitlines() if ln.strip()]
    for ln in lines:
        if ln.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            raw = ln.split(":", 1)[1].strip()
            try:
                dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
                now = datetime.datetime.now(datetime.timezone.utc)
                if abs((now - dt).total_seconds()) > 86400:
                    return True
            except Exception:
                pass
    variants = [ln for ln in lines if ln.startswith("#EXT-X-STREAM-INF:")]
    if variants and not any("RESOLUTION=" in v for v in variants):
        codecs = " ".join(variants)
        if "CODECS=" in codecs and not re.search(
            r'CODECS="[^"]*(avc|hvc|hev1|h265|h264|mp4v|av01)', codecs, re.I
        ):
            return True
    return False


def _ts_has_video_stream(chunk: bytes):
    """从 TS 首分片的 PAT/PMT 判断是否存在视频轨：有 True / 无 False / 无法解析 None（不误杀）"""
    if len(chunk) < 188 * 4 or chunk[0] != 0x47:
        return None
    pmt_pids, stream_types = set(), set()
    for off in range(0, len(chunk) - 187, 188):
        if chunk[off] != 0x47:
            continue
        pid = ((chunk[off + 1] & 0x1F) << 8) | chunk[off + 2]
        pusi = bool(chunk[off + 1] & 0x40)
        afc = (chunk[off + 3] >> 4) & 0x03
        start = off + 4
        if afc == 2:
            continue
        if afc == 3:
            start = off + 5 + chunk[off + 4]
        if start >= off + 188:
            continue
        payload = chunk[start:off + 188]
        if not payload:
            continue
        # PSI 包在 payload_unit_start_indicator=1 时首字节为 pointer_field，需先跳过
        psi = payload[1 + payload[0]:] if pusi else payload
        if not psi:
            continue
        if pid == 0 and pusi and psi[0] == 0x00:
            sec_len = ((psi[1] & 0x0F) << 8) | psi[2]
            # PAT 前 8 字节是 table/section 头，program 循环从偏移 8 开始，末尾 4 字节为 CRC
            end = min(3 + sec_len - 4, len(psi))
            for i in range(8, end - 3, 4):
                program = (psi[i] << 8) | psi[i + 1]
                pmt_pid = ((psi[i + 2] & 0x1F) << 8) | psi[i + 3]
                if program and pmt_pid:
                    pmt_pids.add(pmt_pid)
        elif pusi and pid in pmt_pids and psi[0] == 0x02:
            sec_len = ((psi[1] & 0x0F) << 8) | psi[2]
            # PMT: 8-9 为 PCR_PID，10-11 为 program_info_length，ES 循环从 12 开始
            info_len = ((psi[10] & 0x0F) << 8) | psi[11]
            pos = 12 + info_len
            end = min(3 + sec_len - 4, len(psi))
            while pos + 5 <= end:
                stype = psi[pos]
                es_pid = ((psi[pos + 1] & 0x1F) << 8) | psi[pos + 2]
                es_len = ((psi[pos + 3] & 0x0F) << 8) | psi[pos + 4]
                if es_pid:
                    stream_types.add(stype)
                pos += 5 + es_len
    if not stream_types:
        return None
    return any(t in TS_VIDEO_STREAM_TYPES for t in stream_types)


TS_PES_CORRUPT_RATIO_LIMIT = 0.5  # 实测正常流 0.03~0.08，纯音频异常流 0.32，留足安全裕度


def _ts_pes_corrupt_ratio(chunk):
    """TS/PES 起始码异常密度：正常每 TS 包最多约 0.5 个 00 00 01，PES 损坏流会显著升高"""
    if len(chunk) < 188 * 4 or chunk[0] != 0x47:
        return 0.0
    pkts = len(chunk) // 188
    starts = sum(chunk[off + 4:off + 188].count(b"\x00\x00\x01") for off in range(0, pkts * 188, 188))
    return starts / max(1, pkts)


def _probe_m3u8_slice_speed(
    m3u8_text: str, m3u8_url: str, timeout: float = 3, return_chunk: bool = False
):
    lines = [ln.strip() for ln in m3u8_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        return -1.0
    sample_uri = urllib.parse.urljoin(idn_encode(m3u8_url), lines[-1])
    if ".m3u8" in sample_uri.lower():
        try:
            sub_txt = fetch_url_text(sample_uri, timeout=timeout, prefer_okhttp=True)
            sub_lines = [ln.strip() for ln in sub_txt.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            if not sub_lines:
                return -1.0
            sample_uri = urllib.parse.urljoin(idn_encode(sample_uri), sub_lines[-1])
        except Exception:
            return -1.0

    t0 = time.time()
    try:
        req = urllib.request.Request(sample_uri, headers={"User-Agent": "okhttp/3.15"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status not in (200, 206):
                return -1.0
            chunk = resp.read(262144)
            elapsed = max(0.02, time.time() - t0)
            speed = round((len(chunk) / 1024.0) / elapsed, 1) if len(chunk) >= 4096 else -1.0
            return (speed, chunk) if return_chunk else speed
    except Exception:
        return (-1.0, b"") if return_chunk else -1.0


def process_live_sources_and_build(registry, new_live_urls, tag, settings):
    """并发抓取、真实切片测速直播源并一步生成标准 tvbox_live.txt"""
    th = settings.get("thresholds", {})
    live_timeout = float(th.get("live_timeout", th.get("timeout", 6)))
    req_timeout = float(th.get("stream_timeout", live_timeout))
    min_slice_kbs = float(th.get("min_live_slice_speed_kbs", 220))
    drop_slow = bool(th.get("drop_slow_live_streams", True))
    min_valid_ch = int(th.get("min_valid_live_channels", 20))
    max_per_ch = int(th.get("max_streams_per_channel", 5))
    priority_max_per_ch = int(
        th.get("priority_max_streams_per_channel", PRIORITY_MAX_STREAMS_PER_CHANNEL)
    )
    priority_soft_target = int(
        th.get("priority_soft_target_per_channel", PRIORITY_SOFT_TARGET_PER_CHANNEL)
    )
    priority_min_qualified = int(
        th.get("priority_min_qualified_per_channel", PRIORITY_MIN_QUALIFIED_PER_CHANNEL)
    )
    non_priority_group_limits = th.get("non_priority_group_limits") or {}
    other_group_limit = int(th.get("other_group_limit", OTHER_GROUP_LIMIT))
    max_live_total = int(th.get("max_live_channels", 1000))
    max_workers = int(th.get("max_workers", 20))
    max_suspend = int(settings.get("registry", {}).get("max_seed_suspend_streak", 4))
    purged_set = set(registry.get("purged_seeds", []))
    now_str = cst_now_str()

    live_items = [
        x for x in registry.get("live_sources", [])
        if str(x.get("url", "")).strip() and " " not in str(x.get("url", "")).strip() and str(x.get("url", "")).strip() not in purged_set
    ]
    existing_urls = {x["url"] for x in live_items}
    for u in new_live_urls:
        clean_u = str(u or "").strip()
        if clean_u and " " not in clean_u and clean_u not in purged_set and clean_u not in existing_urls:
            live_items.append({
                "url": clean_u,
                "origin": "discovered",
                "fail_streak": 0,
                "latency": 999,
                "valid_items": 0,
                "last_ok_at": "",
                **source_tracking_metadata(clean_u, now_str),
            })
    for source in live_items:
        ensure_source_tracking(source, "live_sources")

    candidates_to_fetch = [
        (idx, src)
        for idx, src in enumerate(live_items)
        if not (src.get("origin") == "seed" and int(src.get("fail_streak", 0)) >= max_suspend and idx % 2 == 1)
    ]

    def fetch_one_live_source(idx_src):
        _, src = idx_src
        u = src["url"]
        t0 = time.time()
        try:
            txt = fetch_url_text(u, timeout=live_timeout)
            lat = round((time.time() - t0) * 1000)
            items = parse_live_content(txt)
            return (u, True, lat, items, "")
        except Exception as e:
            return (u, False, 999, [], str(e))

    result_by_url = {
        res[0]: res
        for res in run_parallel(fetch_one_live_source, candidates_to_fetch, workers=min(12, max_workers))
    }

    raw_ch = []
    for _, src in candidates_to_fetch:
        res = result_by_url.get(src["url"])
        if not res:
            continue
        u, ok, lat, items, err = res
        if ok and len(items) >= 5:
            src.update({"fail_streak": 0, "latency": lat, "valid_items": len(items), "last_ok_at": now_str})
            record_source_check(src, now_str, "valid", valid_items=len(items))
            raw_ch.extend(items)
            print(f"直播源有效: {u.split('/')[-1]} -> {len(items)} 条 ({lat}ms)")
        else:
            src["fail_streak"] = int(src.get("fail_streak", 0)) + 1
            error_category = classify_source_error(err) if not ok else "invalid_playlist"
            record_source_check(
                src,
                now_str,
                "unavailable" if not ok else "invalid",
                error_category,
                valid_items=len(items),
            )
            if not ok:
                print(f"直播源失败: {u} -> {err}")

    # 注入人工核验的保底频道（仍走完全相同的测速与视频轨门禁）
    pinned_channels = settings.get("pinned_live_channels", PINNED_LIVE_CHANNELS)
    for item in pinned_channels:
        norm_name = normalize_channel_name(item["name"])
        group = categorize_channel(norm_name)
        if group is None or is_excluded_live_group(group):
            continue
        raw_ch.append({"name": norm_name, "url": item["url"], "group": group})

    # 继承上一轮产物中已通过门禁的同名线路作为候选（仍走下方完整测速/视频轨复测），
    # 避免每次自动更新把上一轮合格但本轮上游临时波动的线路全部洗掉
    if os.path.exists("tvbox_live.txt"):
        with open("tvbox_live.txt", "r", encoding="utf-8") as f:
            current_group = ""
            for line in f.read().splitlines():
                line = line.strip()
                if not line:
                    continue
                if line.endswith(",#genre#"):
                    current_group = line.split(",", 1)[0].strip()
                    continue
                if line.startswith("更新时间") or "," not in line:
                    continue
                ch_name, ch_url = line.rsplit(",", 1)
                ch_url = sanitize_live_stream_url(ch_url)
                if not is_valid_channel_entry(ch_name, ch_url):
                    continue
                norm_name = normalize_channel_name(ch_name)
                group = categorize_channel(norm_name, current_group)
                if group is None or is_excluded_live_group(group):
                    continue
                raw_ch.append({"name": norm_name, "url": ch_url, "group": group})

    registry["live_sources"] = live_items

    # 保底频道额外重试：仍执行完全相同的测速/视频轨/PES 门禁，
    # 仅对瞬时网络或单片抖动多试几次，不放宽任何质量阈值
    pinned_urls = {item["url"] for item in pinned_channels}

    def test_channel(channel):
        url = channel["url"]
        # 协议白名单后不应再出现非 http/https 线路，兜底直接拒绝，不再放行占配额
        if not url.startswith(("http://", "https://")):
            return None
        is_hd = any(k in f"{channel.get('name', '')} {url}".lower() for k in ("4k", "2160", "1080", "fhd", "蓝光", "高码", "超清"))
        is_priority = is_priority_live_channel(channel.get("name", ""))
        max_attempts = _probe_attempts(channel.get("name", ""), url, pinned_urls)

        def reject_or_retry(attempt):
            if (url in pinned_urls or is_priority) and attempt < max_attempts - 1:
                time.sleep(0.5)
                return True
            return False

        for attempt in range(max_attempts):
            t0 = time.time()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "okhttp/3.15"})
                with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                    chunk = resp.read(16384)
                    if resp.status in (200, 206) and _is_valid_stream_chunk(chunk, resp.headers.get("Content-Type", "")):
                        lat = round((time.time() - t0) * 1000)
                        penalty, slice_kbs = 0, -1.0
                        if b"#extm3u" in chunk.lower():
                            m3u8_text = chunk.decode("utf-8", errors="ignore")
                            # 拒绝冻结/回放与显式纯音频 HLS（如 CNR 纯音频流、24 秒停更的旧 CZTV 流）
                            if _hls_is_stale_or_audio_only(m3u8_text):
                                if reject_or_retry(attempt):
                                    continue
                                return None
                            slice_kbs, ts_chunk = _probe_m3u8_slice_speed(
                                m3u8_text, url, timeout=req_timeout, return_chunk=True
                            )
                            if slice_kbs <= 0:
                                if reject_or_retry(attempt):
                                    continue
                                return None
                            required_spd = min_slice_kbs if is_hd else max(120.0, min_slice_kbs * 0.65)
                            if slice_kbs < required_spd:
                                if drop_slow:
                                    if reject_or_retry(attempt):
                                        continue
                                    return None
                                penalty += 320
                            # 拒绝 PES 起始码异常的损坏分片（真机 Unexpected start code prefix 对应场景）
                            if _ts_pes_corrupt_ratio(ts_chunk) > TS_PES_CORRUPT_RATIO_LIMIT:
                                if reject_or_retry(attempt):
                                    continue
                                return None
                            # 电视频道要求 TS 含视频轨，拒绝纯音频 HLS（纯广播电台豁免）
                            if not _is_radio_channel_name(channel.get("name", "")):
                                if _ts_has_video_stream(ts_chunk) is False:
                                    if reject_or_retry(attempt):
                                        continue
                                    return None
                        else:
                            direct_kbs = round((len(chunk) / 1024.0) / max(0.02, time.time() - t0), 1)
                            slice_kbs = direct_kbs
                            if drop_slow and direct_kbs < 100.0:
                                if reject_or_retry(attempt):
                                    continue
                                return None

                        # 高带宽加成上限 140 -> 300，并叠加低吞吐/高延迟抖动惩罚，
                        # 使稳定直连源在同频道线路排序与配额挑选时均占优
                        speed_bonus = (
                            min(SPEED_BONUS_CAP, int(slice_kbs / SPEED_BONUS_DIVISOR))
                            if slice_kbs > 0 else 0
                        )
                        channel["latency"] = lat
                        channel["slice_kbs"] = slice_kbs
                        weak_penalty = live_weak_stream_penalty(channel)
                        channel["weak_penalty"] = weak_penalty
                        channel["score"] = max(
                            1,
                            lat - _live_quality_bonus(channel) - speed_bonus + penalty + weak_penalty,
                        )
                        return channel
            except Exception:
                if attempt < max_attempts - 1:
                    time.sleep(0.5 if (url in pinned_urls or is_priority) else 0.05)
        return None

    # 同 URL 多名称冲突裁决：仅当某一频道名明显领先（>=2 票）时保留该标注，
    # 平票或接近票差则整体丢弃，避免单条错标（如 0130 安徽卫视标成东方卫视）污染线路池
    url_name_votes = defaultdict(Counter)
    for c in raw_ch:
        url_name_votes[c["url"]][c["name"]] += 1
    arbitrated = []
    for c in raw_ch:
        votes = url_name_votes[c["url"]]
        if len(votes) == 1:
            arbitrated.append(c)
            continue
        top = votes.most_common(2)
        if top[0][1] >= top[1][1] + 2 and c["name"] == top[0][0]:
            arbitrated.append(c)
    uniq_ch = list({(c["name"], c["url"]): c for c in arbitrated}.values())
    val_ch = sorted(run_parallel(test_channel, uniq_ch, max_workers), key=lambda x: (x.get("score", 999), x.get("latency", 999)))

    if len(val_ch) < min_valid_ch and os.path.exists("tvbox_live.txt"):
        with open("tvbox_live.txt", "r", encoding="utf-8") as f:
            existing_lines = [
                ln.strip() for ln in f.read().splitlines()
                if ln.strip() and "," in ln and not ln.strip().endswith(",#genre#")
                and is_valid_channel_entry(*ln.rsplit(",", 1))
            ]
        if existing_lines:
            print(f"有效直播流仅 {len(val_ch)} 条，保留历史 tvbox_live.txt（{len(existing_lines)} 条）兜底。")
            return len(existing_lines)

    # 分组白名单 fail-closed：只保留 LIVE_GENRE_ORDER 内的分组，其余一律丢弃
    groups = {g: [] for g in LIVE_GENRE_ORDER}
    for c in val_ch:
        group = c.get("group")
        if group not in groups or is_excluded_live_group(group):
            continue
        groups[group].append(c)

    # 分层配额分配：重点频道优先凑满软目标、单频道上限更高，非优先分组限额把总量
    # 配额让给央视/卫视等直播主频道；个别重点频道未达合格线只告警，不阻断发布
    trimmed_groups, priority_shortfalls = allocate_channel_quota(
        groups,
        max_live_total=max_live_total,
        max_per_ch=max_per_ch,
        priority_max_per_ch=priority_max_per_ch,
        priority_soft_target=priority_soft_target,
        priority_min_qualified=priority_min_qualified,
        non_priority_group_limits=non_priority_group_limits,
        other_group_limit=other_group_limit,
    )
    total_channels = sum(len(cl) for cl in trimmed_groups.values())
    if priority_shortfalls:
        detail = "、".join(f"{name}({cnt})" for name, cnt in priority_shortfalls)
        print(
            f"重点频道未达合格线 {priority_min_qualified} 条（仅告警，不阻断发布）：{detail}"
        )

    live_text = (
        f"更新时间: {tag},#genre#\n\n"
        + "".join(f"{g},#genre#\n" + "".join(f"{c['name']},{c['url']}\n" for c in cl) + "\n" for g, cl in trimmed_groups.items())
    )
    atomic_write_text("tvbox_live.txt", live_text, "live")
    return total_channels
