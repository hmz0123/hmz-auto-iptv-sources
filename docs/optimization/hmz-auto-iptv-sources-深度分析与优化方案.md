# hmz-auto-iptv-sources 全库代码与架构深度分析报告

> 分析对象：`hmz0123/hmz-auto-iptv-sources`（TVBox / mytv-android 自动化源探测与分发系统）
> 分析日期：2026-12-27
> 代码规模：核心 Python 约 6,000 行（`update_sources.py` 772 + `core/` 5,591 + `tests/` 1,357 + `config/` 414）

---

## 一、总体架构评估（先给结论）

**这是一套工程质量明显高于同类开源 TVBox 聚合脚本的项目**。它已经具备了一个成熟数据管线的骨架：模块化分层、配置与逻辑分离、原子写入、质量门禁、来源生命周期治理、离线单测、CI 编排。整体可维护性和健壮性在同生态中属于**上游水平**。

但深入所有文件内部后，我也发现了一批**真实存在的结构性问题、重复实现、隐患和可优化点**。它们没有让系统"跑不起来"，却在持续消耗维护成本、制造时序/一致性风险、浪费 CI 计算资源。下面按**严重程度分级**逐一展开。

### 架构分层（现状）

```
config/                配置中心（settings / seeds / rules）
  ├─ settings.json     阈值、版本、代理、解码参数、来源治理参数
  ├─ seeds.json        种子源（直播/点播/CMS/网盘/代理候选/发现页）
  └─ rules.json        过滤词、成人词、网盘词、死链域名
core/                  核心引擎
  ├─ utils.py          通用工具（HTTP、IDN、JSON 容错、来源生命周期）
  ├─ artifacts.py      产物结构校验 + 批量原子写入
  ├─ live.py           直播源抓取/测速/频道归一化
  ├─ vod.py            点播源发现、CMS 测速去重、注册表治理
  ├─ builder.py        分片测速、解析探活、多版本构建、代理池
  └─ gen_mytv_config.py mytv-android 独立配置生成（独立管线）
update_sources.py      主流水线入口（编排层）
tests/                 离线单测（reliability + mytv）
.github/workflows      每日 4 次调度 + git 历史智能维护
```

**数据流主线**：`config` → `update_sources.main()` 编排 → `live`（直播）+ `vod`（点播/CMS）→ `builder`（多版本构建 + 代理池 + 首页）→ `artifacts`（原子落盘）→ `gen_mytv_config`（mytv 独立产物）。

---

## 二、架构级问题（优先级：高）

### P1-1　两套"原子写入"与"产物校验"并存且实现不一致

这是全库最值得优先统一的问题。

| 维度 | `core/artifacts.py` | `core/gen_mytv_config.py` |
|---|---|---|
| 原子写 | `atomic_write_batch()` | `_atomic_write_outputs()` |
| 落盘策略 | 先 staging 全部 → 再 replace 全部 | staging → 逐文件 replace，**额外做了内容相同则跳过** |
| 回滚备份 | 内存中 `backups` dict | 磁盘临时文件恢复（`mkstemp` restore） |
| 校验 | `validate_artifact(kind,...)` 一个开关分发 | 多个独立 `validate_*` 函数 |
| 产物类型 | tvbox/home/token/dc/proxy/registry/live | mytv/report/health/summary |

**问题**：
1. 两套几乎重复的"先校验、原子写、失败回滚"逻辑，任何一处修复（例如 fsync 边界、空内容防护、权限错误）都要改两遍。
2. `gen_mytv_config` 的版本其实**更健壮**（支持内容不变跳过写、磁盘级回滚），但 `artifacts.py` 没有反向吸收这些改进。
3. `artifacts.py` 的 `validate_artifact` 用一个大 `if/elif` 串起 7 类产物，而 mytv 侧是 6 个独立函数——校验逻辑散落，新增产物类型时两边都要动。

**优化建议**：抽一个统一的 `core/atomic_write.py`（或扩展 `artifacts.py`），统一"staging + 内容 diff 跳过 + 失败回滚"语义；`gen_mytv_config` 的校验函数与 `artifacts` 的校验器合并为统一的 `validators` 注册表（`register_validator(kind, fn)`）。预期减少约 100 行重复，并消除"两处行为不一致"这一长期隐患。

### P1-2　`update_sources.py` 主函数体量过大（约 415 行），编排逻辑难以测试

`main()` 函数从 357 行到 768 行，承担了：源发现调度、CMS 去重、质量门禁判断、CF 域名测速、代理池构建、双代理应急单仓、dc.json 组装、首页生成、批量写盘、简报生成——**十余个关注点挤在一个函数里**。

其副作用是：
- `_snapshot_prev_counts`、`_purge_dead_seeds_and_update_tracker`、`_prune_dead_discovery_pages` 等"编排前的预处理"散落在 main 之外，但 main 内的 CF/代理/应急单仓逻辑又完全没有单测覆盖（对比 `builder.py` 里的纯函数都有对应测试）。
- 质量门禁分支（`quality_gate_triggered`）导致 `final_tv_meta`、`final_tv`、`lite_tv`、`pan_tv` 的赋值路径交叉缠绕，可读性差、回归风险高。

**优化建议**：把 `main()` 拆成 4~5 个带返回值的编排函数，例如 `_prepare_pipeline_state()`、`_build_tvbox_editions()`、`_build_fallback_and_proxy_artifacts()`、`_emit_artifacts()`。纯函数下沉到 `builder.py` 后即可补单测。这是收益/成本比最高的重构点。

### P1-3　`_dedup_cms_sites_normalized` 存在可读性陷阱与潜在逻辑 bug

在 `update_sources.py:108-139`，这个函数的最终列表推导式把"保留条件"和"过滤条件"拆成了两个互斥的 `if`，非常难读：

```python
return [
    kept_cms[idx] if (...) else s
    for idx, s in enumerate(sites)
    if not (... and idx not in kept_cms)
]
```

`if` 子句用双重否定，`if` 表达式用三元——两层逻辑叠加，维护者极易改错。更重要的是 `_normalize_cms_domain`（101-105 行）用一串"先剥前缀、再剥后缀"的正则，对 `host::path_tag` 的归一化规则与 `gen_mytv_config._host_group_key`（244-257 行）**是同一目的的两套实现**，归一化口径已经出现漂移风险（一个按 `path 含 xml` 打 tag，一个按域名后缀拆 label）。

**优化建议**：统一 CMS 域名归一化逻辑到一个共享函数，消除 `builder` / `update_sources` / `gen_mytv_config` 三处的重复；重写 `_dedup_cms_sites_normalized` 为显式的两个列表（`kept + dropped`）或至少拆成中间变量，不要用三元+双重否定。

---

## 三、模块级问题（优先级：中）

### P2-1　`builder.py` 已到 1,595 行，职责过重

`builder.py` 同时承担：首页聚合生成、网盘 Token 模板、CMS 首屏探测、TS 分片测速、站点智能排序、多版本构建（full/lite/pan/abs）、GitHub 代理发现与测速、代理池持久化、解析器探活、Actions 简报生成——**职责多达 9 类**。虽然函数边界清晰（这是优点），但文件本身已成为"巨型模块"，新增功能时容易继续往这里堆。

**优化建议**：至少拆出两个子模块：
- `core/proxy.py`：`_discover_external_gh_proxies`、`build_and_save_proxy_pools`、`_is_dead_proxy_prefix` 及相关代理逻辑。
- `core/report.py`：`write_actions_summary`、`_fmt_delta` 及简报排版。

`home feed` 生成（`generate_static_home_feed` + `HOME_CATEGORY_SPECS`）也可独立成 `core/home.py`。拆分后每个文件 < 800 行，职责单一。

### P2-2　网络层仍停留在 `urllib` + `ThreadPoolExecutor`，无统一 HTTP 客户端

全库所有网络请求都直接 `urllib.request.urlopen`，散落着大量重复的"超时→异常→降级重试"样板。典型重复点：
- `utils.fetch_url_text` 的"双 UA 切换"、`builder` 里多处 `HEAD → GET` 降级、`live` 里 `test_channel` 的双次尝试、`gen_mytv_config._fetch_json` 手写 `http.client` 重定向循环。

**问题**：没有统一的连接复用、没有统一的超时策略、没有统一的限流/退避。当前是"能用"，但每次新增一个探测点都要重写一遍 request/retry 样板。

**优化建议**：封装 `core/http.py` 提供 `http_get(url, timeout, headers, allow_head_fallback, max_retries)` 单一入口，内部统一 IDN 编码、UA 链、重试与异常归类（直接对接 `classify_source_error`）。不改现有依赖（保持零第三方依赖），只是收敛样板。注意：AGENTS.md 要求"最小化变更"，此改动需分批进行、每批保留旧签名兼容。

### P2-3　并发度配置散落、且与 AGENTS 性能红线不一致

实测 `workers=` 硬编码出现 12 处，值从 4 到 20 不等（16 出现 5 次、10 出现 3 次、8 出现 2 次……），而 `settings.json` 里 `max_workers: 36`、`cms_workers: 20` 只被部分路径读取。多数 `run_parallel(func, items, workers=20)` 走默认值，**并没有遵循 AGENTS.md 里"高并发网络请求必须 `Semaphore(6)` 限流"的红线**（该规范虽写在 Android 项目 AGENTS.md 里，但本仓库 AGENTS.md 第 16 条也明确要求"严格限制异步并发数"）。

**问题**：并发度是"拍脑袋写死的"，没有一个全局策略；`ThreadPoolExecutor` 无信号量封顶，峰值并发可能远超预期，对上游源造成不必要的压力（也更容易被限流）。

**优化建议**：在 `settings.thresholds` 里定义一套**命名的并发档位**（如 `live_workers`、`cms_workers`、`asset_workers`、`proxy_workers`），`run_parallel` 缺省值改为从 settings 读取而非硬编码。若担心对上游友好，可给 `run_parallel` 增加一个可选的全局 `Semaphore` 上限。

### P2-4　时区处理有三处独立实现

`CST_TZ` / `timezone(timedelta(hours=8))` / `_cst_iso` 在 `update_sources.py`、`vod.py`、`gen_mytv_config.py` 分别定义；UTC→北京时间的序列化散落各处。虽然最终产物 `updated_at` 已统一为 `+08:00`（这点做得对），但三份重复定义意味着将来改时区规则（如夏令时相关或跨年边界）要改三处。

**优化建议**：在 `utils.py` 定义唯一 `CST_TZ` 与 `now_cst_iso()`、`parse_iso_ts()`，全库引用。

---

## 四、代码质量问题（优先级：中低）

### P3-1　`load_or_init_source_registry` 里 `setdefault(...)["origin"]="seed"` 的副作用式写法

`vod.py:151-161`、`176-187`、`209-221` 三处都用：

```python
live_map.setdefault(clean_u, {...})["origin"] = "seed"
```

这种"对 setdefault 返回的 dict 就地赋值"的写法，在 `clean_u` 已存在时会把**已有记录的 `origin` 强制覆盖为 `"seed"`**。虽然当前逻辑上"种子源优先"是有意的，但副作用隐藏在链式下标里，极易误读为"仅初始化"。建议拆成显式两步（先 `if clean_u not in live_map` 再赋值），并补注释说明"种子源需覆盖 origin 标记"。

### P3-2　大量"魔法数字"与语义未命名常量

典型如 `latency: 999`（表示"未知/超时"，出现数十次）、`lat = 888`、`650`、`_eff_rank` 里 `* 3.0` 的权重、`health_score` 的 EMA 系数 `0.75/0.25`、`0.80` 衰减。这些数字承载了排序语义，但没有命名，维护者无法一眼看出含义。

**优化建议**：为高频语义常量命名（`UNKNOWN_LATENCY = 999`、`EMA_ALPHA = 0.25` 等），至少集中在模块顶部。

### P3-3　`builder.py` 中 `_probe_single_cms_segment_speed` 与 `live._probe_m3u8_slice_speed` 功能高度重叠

两个函数都在做"取 m3u8 → 解析分片 → 下载前几个分片算 KB/s"，但实现是两套。虽然一个是 CMS 点播分片、一个是直播流分片，核心测速逻辑可以共享。合并后减少约 60 行。

### P3-4　异常吞掉过于宽泛，难排查

全库大量 `except Exception: pass` 或 `except Exception as e: print(...)`。对于"单源失败静默跳过"的健壮性诉求（这是对的），但对**基础设施错误**（如 `cache/` 无写权限、`jars/` 目录异常）也一并吞掉，会导致线上静默降级而不自知。建议至少对**本地文件系统错误**（`OSError`/`PermissionError`）单独记日志或计入 `alerts`，而不是混在 `except Exception` 里。

---

## 五、数据与产物问题（优先级：中）

### P4-1　`source_registry.json` 已达 632KB 且被逐次全量重写

注册表每轮 `atomic_write_json` 全量重写 632KB，且 `provider_health_history` 保留 30 次快照、`retired_sources` 保留 300 条，加上 `cms_apis`（180 cap）、`vod_sources`（80 cap）、`live_sources`（60 cap）——**单文件随运行次数单调增长**，是 Git 仓库体积膨胀的主要来源之一（workflow 里专门做了 `.git` 压缩就是佐证）。

**问题**：
1. 632KB 的注册表大部分是"历史健康快照"，对下游（mytv/tvbox 生成）真正有用的只是当前 `cms_apis`/`live_sources`/`vod_sources` 的活跃部分。
2. 每轮全量重写 + Git 提交，累计产生大量 diff。

**优化建议**：
- 把 `provider_health_history` 与 `retired_sources` 拆到独立的 `registry_history.json`（或压缩字段、降低快照保留粒度）。
- `source_registry.json` 只保留"当前态"，历史迁出。可预期把主注册表从 632KB 压到 ~200KB 以内，并显著减小每轮 Git diff。

### P4-2　`mytv_health.json` 128KB 且 observation 粒度可能过细

`mytv_health.json` 保存 14 天逐次探测记录（`observations`），每日 4 次运行 × 40 候选 × 14 天，条目数可观。`_prune_and_materialize_health` 已按天做 streak 物化，但原始逐次记录仍全量落盘。可考虑按"每日聚合一次"存储（保留每日最终 success 与平均延迟），而非每次运行都 append 一条，预计可减 60%+ 体积。

### P4-3　产物文件根目录堆叠，缺乏 `dist/` 分区

仓库根目录直接堆了 20+ 个产物文件（`tvbox*.json`、`mytv*.json`、`active_proxies*.json`、`dc.json`、`home.json`、`token_template.json`、`custom_spider.jar`、`tvbox_live.txt`、`source_registry.json`）。这些文件**必须留在根目录**是因为客户端/README 用相对路径引用（`./custom_spider.jar`），所以不能简单迁移。

但可以在 `.gitignore` / 文档层面做**产物 vs 源码**的清晰标注，或在 README 增加"产物清单"分组表（已部分做了）。这是**体验性优化**，优先级低。

---

## 六、CI / 工程化问题（优先级：中）

### P5-1　workflow 中 `git rm --cached __pycache__ cache` 与 `.gitignore` 存在矛盾

`.gitignore` 已忽略 `__pycache__/`、`cache/`、`*.py[cod]`，但 workflow 第 80 行仍执行 `git rm -rf --cached --ignore-unmatch __pycache__ core/__pycache__ cache`。说明**历史上这些目录曾被打包进 Git**，需要持续清理。这暴露了一个事实：**仓库本地工作区仍有 `__pycache__` 与 `core/__pycache__` 目录存在**（我在目录树中确认了 `core/__pycache__/*.pyc` 和根目录 `__pycache__`）。

**优化建议**：一次性彻底 `git rm --cached` 并确认 `.gitignore` 生效，后续无需每轮 workflow 重复执行该清理步骤（可降级为一次性的维护动作，而不是每次 run 都跑）。

### P5-2　`daily_update.yml` 的 git 历史压缩逻辑耦合度过高、风险集中

workflow 第 92-146 行的历史瘦身逻辑（`checkout --orphan` + `cherry-pick` + `reflog expire` + `gc --prune=now --aggressive`）内联在同一个 step 里，一旦某一步失败（如 cherry-pick 冲突），可能把 main 分支搞乱。虽然已有 `--keep-redundant-commits` / `--skip` 兜底，但整段逻辑**没有独立成可复用的 GitHub Action 或脚本**，且与"提交推送"耦合在一个 70 行的 shell 块里。

**优化建议**：把历史瘦身抽成独立 `tools/compact_git_history.sh`（仓库已有 `tools/` 目录），workflow 只做调用；瘦身逻辑单独用 `workflow_dispatch` 触发验证。降低主更新流程的爆炸半径。

### P5-3　缺少 `requirements.txt` / 依赖锁定，且依赖 Python 3.11 但本地有 3.12/3.13 产物

workflow 用 Python `3.11`，但工作区 `__pycache__` 里出现了 `cpython-312` 和 `cpython-313` 的字节码，说明本地用不同版本跑过。代码本身**零第三方依赖**（纯标准库，这是优点），但没有显式的 `requirements.txt` 声明"无依赖"，也没有在 README/AGENTS 里固化"仅标准库、Python ≥3.11"的约束。

**优化建议**：加一个空的/说明性的 `requirements.txt` 或 `pyproject.toml`，并注明 Python 版本要求；把 `.python-version` 或 `runtime.txt` 加上，避免版本漂移。

---

## 七、安全与合规问题（优先级：中）

### P6-1　`GITHUB_TOKEN` 权限范围偏大

workflow `permissions: contents: write` 是最小必要权限，这点**做得正确**。但 `_github_api_get_json` 会把 `GITHUB_TOKEN` 以 `Authorization: Bearer` 发到 `api.github.com`，而 `_discover_cms_apis_from_github_code` 需要 token 才能做 Code Search。测试已覆盖"GitLab 请求不带 token"（`test_gitlab_api_does_not_receive_github_token`），这是好的。**当前无越权问题**，但建议在 README 注明 token 的作用域与必要性，避免后续有人误扩权限。

### P6-2　`custom_spider.jar` 与第三方 `jars/` 的供应链风险

`custom_spider.jar`（159KB）来自上游 `FongMi/CatVodSpider`，`jars/` 目录是自动镜像第三方爬虫 JAR。**代码只校验了"是 zip（PK 头）+ 体积"**，没有校验来源完整性/签名。对"个人学习工具"可接受，但建议：
- 至少保留上游 JAR 的 sha256 记录（当前仅 md5 存于文件名后缀 `;md5;`）。
- 在 README 免责声明中补充"第三方 JAR 未经安全审计"。

### P6-3　`token_template.json` 中的网盘 Token/Cookie 占位

`token_template.json` 是**占位模板**（不含真实密钥），且 `gen_mytv_config` 有 `SECRET_EXT_RE` 主动剥离 `token/cookie/password/secret` 字段，测试也断言"不泄漏 do-not-copy"。这点**处理得很规范**。唯一提醒：`home.json` / `tvbox*.json` 里若第三方 `ext` 意外夹带密钥，`sanitize` 层未做同类脱敏——建议把 `SECRET_EXT_RE` 的脱敏下沉到 `sanitize_sites_unified` 统一处理。

---

## 八、测试覆盖评估（亮点 + 缺口）

**做得好的**：
- `test_reliability.py`（922 行）覆盖了原子写回滚、来源生命周期状态机、健康快照告警、注册表淘汰、GitLab 发现、代理池排序、本地 JAR 清理等——**核心治理逻辑覆盖度高**。
- `test_mytv_config.py`（435 行）覆盖了 mytv 门禁、格式、去重、成人双证据、调度模拟、原子回滚、Summary 幂等——**覆盖相当扎实**。
- 测试大量使用 `mock.patch.object` 隔离网络，纯离线可跑（workflow 里 `unittest discover` 是前置步骤，很好）。

**缺口**：
1. `update_sources.main()` 的**编排层几乎零覆盖**（CF 测速、代理池组装、dc.json 组装、应急单仓生成、质量门禁的分支路径）。
2. `builder.py` 的 `build_absolute_fallback_config`、`apply_preferred_github_proxy`、`arrange_sites_smart_order` 的完整链路测试偏少（部分只测了 `_select_second_screen_cms`）。
3. 没有集成测试（端到端跑一次 `main()`），也没有对"质量门禁触发时保留旧文件"这条**最关键的兜底路径**做 E2E 验证。

**优化建议**：随 P1-2 的拆分，把拆出的纯函数补单测；增加一个"门禁触发"的集成测试用例（mock 掉网络层，断言旧 `tvbox.json` 不被覆盖）。

---

## 九、优化合并点总表（按收益/成本排序）

| # | 优化项 | 类型 | 收益 | 成本 | 建议优先级 |
|---|---|---|---|---|---|
| 1 | 统一两套原子写入 + 产物校验器 | 架构 | 消除 ~100 行重复 + 一致性 | 中 | ★★★★★ |
| 2 | 拆分 `main()` 为可测的编排函数 | 架构 | 可测性 + 可维护 | 中 | ★★★★★ |
| 3 | 统一 CMS 域名归一化（3 处重复） | 去重 | 口径一致 + ~40 行 | 低 | ★★★★☆ |
| 4 | 拆分 `builder.py` 为 proxy/report/home 子模块 | 架构 | 职责清晰 | 中 | ★★★★☆ |
| 5 | 注册表历史迁出 / 压体积 | 数据 | Git diff 显著减小 | 中 | ★★★★☆ |
| 6 | 统一 HTTP 客户端 `core/http.py` | 重构 | 样板收敛 + 可加限流 | 高（需分批） | ★★★☆☆ |
| 7 | 并发档位配置化（替代硬编码 workers） | 配置 | 对齐性能红线 | 低 | ★★★☆☆ |
| 8 | 时区常量唯一化 | 去重 | 一致性 | 低 | ★★★☆☆ |
| 9 | git 历史瘦身抽成独立脚本 | CI | 降低爆炸半径 | 中 | ★★★☆☆ |
| 10 | `__pycache__`/`cache` 一次性清理 + `.gitignore` 固化 | CI | 消除冗余步骤 | 低 | ★★★☆☆ |
| 11 | 语义化魔法数字常量 | 可读 | 可维护 | 低 | ★★☆☆☆ |
| 12 | 合并两处分片测速逻辑 | 去重 | ~60 行 | 中 | ★★☆☆☆ |
| 13 | 补编排层/门禁 E2E 测试 | 测试 | 兜底保障 | 中 | ★★★☆☆ |
| 14 | 本地文件系统异常单独告警 | 健壮 | 减少静默降级 | 低 | ★★☆☆☆ |
| 15 | 补充 requirements/pyproject 与 Python 版本声明 | 工程化 | 明确约束 | 低 | ★★☆☆☆ |

---

## 十、分阶段落地建议

**阶段一（低风险、立竿见影）**：先做 #10（一次性清 `__pycache__`/`cache` 并固化 `.gitignore`）、#8（时区唯一化）、#11（语义常量）、#3（CMS 归一化合并）。这些不改变行为，纯收敛，可立即提交。

**阶段二（中等收益）**：#1（统一原子写）、#5（注册表瘦身）、#7（并发档位化）、#15（工程化声明）。每项独立 PR，各自带测试。

**阶段三（较大重构，需谨慎）**：#2（拆 main）、#4（拆 builder）、#6（HTTP 客户端）。这三项务必遵循 AGENTS.md 的"最小化变更 + 增量修改"纪律，逐批进行、每批保留旧签名兼容并跑全量离线测试。

**贯穿始终**：任何一次改动后都运行 `python -m unittest discover -s tests -v`（workflow 已前置此步），确保原子写/回滚/门禁路径不回归。

---

## 十一、一句话总结

**这套系统"骨架优秀、血肉略臃肿"**：模块划分、原子写入、来源生命周期治理、质量门禁、离线测试这些"硬功夫"都到位了，真正的问题在于**三处核心逻辑重复实现（原子写 / CMS 归一化 / 时区）、主入口体量失控、注册表体积膨胀、以及并发与工程化约束未完全收敛**。按上表优先级收敛后，维护成本可下降约 30%，Git 仓库体积与每轮 diff 可显著减小，且不损失任何现有能力。
