# 自动化源探测与分发系统 - AI 维护规范

## 1. 架构分层与增量修改红线
- **模块化职责隔离**：配置归 `config/`（`settings.json`、`seeds.json`、`rules.json`），核心逻辑归 `core/`（`builder.py`、`live.py`、`vod.py`、`utils.py`、`gen_mytv_config.py`、`artifacts.py`），离线测试归 `tests/`，分析/优化/变更说明归 `docs/optimization/`；严禁破坏现有划分或跨模块随意耦合。
- **独立管线隔离**：`core/gen_mytv_config.py` 为独立脚本（直接 `python core/gen_mytv_config.py` 运行，不 import core 包），修改时严禁影响主聚合 `update_sources.py`、现有 TVBox 配置文件或 `jars/` 缓存目录。
- **最小化变更与授权例外**：日常仅修改需求指定的函数或配置项，保留原有中文注释；经用户明确授权的深度优化/重构不受此限，但须配套回归测试与执行报告（归档至 `docs/optimization/`）。

## 2. 配置文件与数据格式铁律
- **严禁截断配置与 URL**：编辑 `config/*.json` 或任何 JSON/TXT 列表时，**必须完整输出所有条目**，严禁 `// 其余保持不变`、`...` 等占位符省略链接；修改后须通过 `python -m json.tool` 校验。
- **客户端格式兼容性**：
  - 主线产物（`dc.json`、`tvbox*.json`）必须严格保持现有 TVBox 字段结构，严禁臆造客户端不识别的私有字段。
  - `mytv.json` 顶层仅允许包含 `lives` 与 `sites`（站点顺序即优先级，不加排序提示字段），编码必须为 `UTF-8` 无 BOM 且体积严格控制在 `40 KiB` 以内；未满足发布门禁（如有效站 `< 8` 个）时必须保留旧文件，严禁覆盖写入空配置。
- **统一时区规范**：所有产物与注册表内嵌时间戳（`updated_at`、`last_ok_at`、缓存版本标签等）统一采用 **北京时间（`UTC+8`）**；禁止 `time.gmtime()` / `strftime(...Z)` 序列化输出，统一调用 `core/utils.py` 的 `cst_now_str()` / `to_beijing_str()`；内部 epoch/UTC 时间比较允许。
- **原子写入与向后兼容**：所有产物须经原子写 + 结构校验，失败保留旧文件；注册表新增字段用 `.get()` 兜底，历史 `Z` 与新 `+08:00` 时间戳均须可解析。
- **直播源视频轨门禁**：`core/live.py` 的 HLS 探测必须拒绝纯音频流（TS PAT/PMT 无视频 stream_type）、显式音频-only master、以及 `#EXT-X-PROGRAM-DATE-TIME` 超过 1 天的冻结/回放流，避免「有声无画」或播几十秒就停的线路进入 `tvbox_live.txt`；纯广播/电台频道（不含「电视台」字样）豁免视频轨要求；已确认纯音频的 URL 须加入 `LIVE_AUDIO_ONLY_BLOCKLIST` 在解析与历史兜底阶段直接剔除，门禁算法须配离线单测。
- **直播频道分类与合源**：`categorize_channel` 按频道名优先，禁止用 `"央视"/"中央"` 裸子串匹配上游混合组或境外「中央台」；`normalize_channel_name` 须把 `CCTV1 / CCTV-1 / CCTV-1 综合 / CCTV1新闻综合` 等变体归一到标准号合源，同时保留 CCTV4 美洲/欧洲等地区版、东方卫视4K 等独立超高清频道、不误并 `CCTV+ 1` 等非标准写法，CGTN 语言标签中英统一；重点卫视人工核验保底线路通过 `PINNED_LIVE_CHANNELS` 注入，仍须完整经过测速与视频轨门禁，不得放宽质量条件。
- **频道身份与线路池质量**：中国电信 ITV `/tsfile/live/<4位频道号>_N.m3u8` 须按 `ITV_CHANNEL_CODE_MAP` 校验频道号与标注名一致性，错标 URL 进 `LIVE_MISLABELED_BLOCKLIST` 并在解析、继承与历史兜底阶段剔除；同 URL 多名称冲突按明显多数裁决；TS/PES 起始码异常密度超过 `TS_PES_CORRUPT_RATIO_LIMIT` 的线路必须拒绝；构建时继承上一轮已通过门禁的同名线路并复测，避免重跑洗掉合格线路；直播产物排除 `LIVE_EXCLUDED_GROUP_KEYWORDS`（广播、动漫、上游时间戳伪分组），把总量配额让给央视/卫视直播频道。
- **直播分组白名单（fail-closed）**：产物只允许 `LIVE_GENRE_ORDER` 六个分组（`CCTV央视频道`、`地方卫视频道`、`港澳台`、`体育频道`、`儿童频道`、`地方频道`），未知/点播/轮播/测试分组一律丢弃；上游模糊分组按 `LIVE_GROUP_ALIASES` 归一、省市台分组（`^[\u4e00-\u9fa5]{2,4}频道$`）并入地方频道；仅淘汰分组（`LIVE_FALLBACK_GROUPS`）允许按频道名做一次二次归类，无明确电视归属即丢弃；轮播与春晚类内容直接丢弃。
- **频道防串台与弱流降权**：`normalize_channel_name` 必须以完整 1~2 位 CCTV 台号收敛，禁止把 `CCTV13新闻` 截成 `CCTV1`，无「卫视」字样的省名前缀频道（`湖南都市`/`湖南经视`）不得并入省级卫视；`is_channel_url_mismatch` 在 `is_valid_channel_entry` 中校验 URL path/query 的 `cctvN`、`000N_1` ITV 码与省级卫视拼音，命中他台特征即判串台剔除（仅查路径不查 host，路径同时命中目标时保守放行）；`live_weak_stream_penalty` 对低分片吞吐（<300KB/s）与高延迟抖动（>250ms）加权扣分，与高带宽加成一并计入 score，保证高带宽低延迟直连源优先排在同频道线路 1、2 位，不放宽任何质量门禁。
- **分组内频道排序**：`sort_group_channels` 保证同归一化频道名的线路紧挨、线路内按测速评分/延迟从优到劣（本项目 score 越小越优）；频道间按固定规范顺序——央视组 `CCTV1~17` 严格升序（`CCTV4欧洲`/`CCTV4美洲` 紧随 `CCTV4`、`CCTV5+` 紧随 `CCTV5`，其余央视专业频道随后，CGTN 系列置末按名称排序），地方卫视组一线热门卫视置顶、其余省级卫视按固定规范顺序、非主流小卫视按名称排末尾，港澳台/体育/儿童/地方频道主推核心频道靠前、其余按名称稳定排序；仅调整输出排序，不改变 `allocate_channel_quota` 的配额上限与分组限额。
- **直播协议白名单**：`ALLOWED_LIVE_SCHEMES` 仅允许 `http/https`，公网家庭宽带不可播的组播 `rtp/udp` 与 `rtmp/rtsp/mms/p2p/mitv` 一律拒绝（含上一轮继承与历史兜底），不得再放行未测速线路占用每频道配额。
- **点播切片与违规源拦截**：频道名含「第X集/第X期/第X话/正片/完结/全N集/精选X首」或数字编号前缀的伪直播条目，以及 `config/rules.json` `live_blocked_domains` 中的点播切片/违规域名，必须在解析、上一轮继承与历史兜底三处统一拦截（`is_valid_channel_entry`）；黑名单变更须同步离线单测。

## 3. 并发安全与 GitHub Actions 维护规范
- **防崩溃与阈值收敛**：所有外部单仓、CMS 接口、M3U8/TS 分片及代理测速请求必须严格限制异步并发数与超时时间，并包裹完整异常捕获，确保单个源超时或非标 JSON 异常时静默跳过，绝不中断全局任务；超时、并发与默认延迟阈值统一来自 `config/settings.json` 或 `core/utils.py` 常量（如 `SRC_LATENCY_DEFAULT_MS`），禁止散落魔法数。
- **并行写入 key 边界**：`process_live_sources_and_build` 只写 `registry["live_sources"]`，`collect_vod_and_update_registry` 只写 `vod_sources`/`dynamic_vod_groups`，`save_source_registry` 串行在两者之后；新增并行任务前必须核对 registry 写入 key 不相交。
- **治理状态机保护**：严禁破坏 `source_registry.json` 的生命周期统计（自动发现源连败 3 次淘汰、种子源连败 `≥ 15` 次且满 15 天物理清除写入 `purged_seeds`）以及 `mytv_health.json` 的 14 天连续不可用门禁逻辑。
- **工作流安全校验**：修改 `.github/workflows/*.yml` 时必须严格校验 YAML 空格缩进；保留 `daily_update.yml` 中 `.git` 体积超 `35MB` 压缩历史、每月 1 号常规清理与显式产物清单逻辑，禁止 `git add -A`；并发推送须 rebase 重试。

## 4. 文档归档规范
- **统一目录**：仓库根目录仅保留 `README.md` 与 `AGENTS.md`；所有分析、优化、重构执行说明及变更记录类 Markdown 文档，一律新建并维护在 `docs/optimization/` 下，禁止直接放在根目录。
- **自动归档兜底**：若因任何途径将说明类 MD 推入根目录，`.github/workflows/archive-docs.yml` 会自动将其 `git mv` 至 `docs/optimization/` 并推送回主分支（同名文件自动追加 UTC 时间戳后缀，不覆盖历史文档）。

## 5. 验收闭环（改动后必做）
- 任何代码改动后必须执行 `python -m py_compile update_sources.py core/*.py` 与 `python -m unittest discover -s tests`（纯离线、全量用例）；新增核心算法、并发或清理逻辑须配套离线单元测试。
- 禁止通过放宽质量门禁、跳过或删除测试来让 CI 变绿；`tests/test_agents_conventions.py` 对本规范的可机检红线做自动把关。

## 6. 规范自我进化
- 每次深度优化或架构变更后，须同步把新发现的结构性约束回写本文件，保证规范与代码共同进化；本文件只写约束与验收，特性与产物说明归 `README.md`，避免互相复制。
