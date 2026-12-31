"""AGENTS.md 可机检红线的静态把关测试（纯离线、不触网）。

将规范中「禁止 gmtime / 禁止魔法数 / 禁止 git add -A / 产物无 BOM / 根目录 MD 白名单」
等可静态判定的条款转化为 CI 自动检查，让 AGENTS.md 从文字规范升级为可执行护栏。
"""
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PY_FILES = [ROOT / "update_sources.py"] + sorted((ROOT / "core").glob("*.py"))
WORKFLOW_FILES = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
ARTIFACT_JSON = (
    "mytv.json",
    "tvbox.json",
    "tvbox_lite.json",
    "tvbox_pan.json",
    "dc.json",
    "home.json",
    "source_registry.json",
)


class AgentsConventionsTests(unittest.TestCase):
    """静态校验 AGENTS.md 中可机检的工程红线。"""

    def test_no_gmtime_serialization(self):
        # 统一时区规范：禁止 time.gmtime() 序列化输出
        for path in PY_FILES:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("gmtime", text, f"{path.name} 禁止使用 gmtime 序列化时间")

    def test_no_hardcoded_src_latency_500(self):
        # 阈值收敛：源默认延迟统一引用 SRC_LATENCY_DEFAULT_MS
        pattern = re.compile(r"_src_latency.{0,30}\b500\b")
        for path in PY_FILES:
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1
            ):
                self.assertIsNone(
                    pattern.search(line),
                    f"{path.name}:{lineno} 禁止硬编码 _src_latency 500",
                )

    def test_unified_time_and_latency_helpers_exist(self):
        # 统一工具必须存在，否则规范无法落地
        utils = (ROOT / "core" / "utils.py").read_text(encoding="utf-8")
        for symbol in (
            "SRC_LATENCY_DEFAULT_MS",
            "def beijing_now",
            "def cst_now_str",
            "def to_beijing_str",
            "def site_latency_ms",
        ):
            self.assertIn(symbol, utils, f"core/utils.py 缺少统一工具 {symbol}")

    def test_no_git_add_all_in_workflows(self):
        # 工作流安全校验：必须显式暂存产物，禁止 git add -A
        pattern = re.compile(r"git\s+add\s+-A")
        for path in WORKFLOW_FILES:
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1
            ):
                if line.lstrip().startswith("#"):
                    continue  # 说明性注释允许提及旧写法
                self.assertIsNone(
                    pattern.search(line),
                    f"{path.name}:{lineno} 禁止使用 git add -A",
                )

    def test_daily_update_explicit_staging(self):
        wf = (ROOT / ".github" / "workflows" / "daily_update.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("git add", wf, "daily_update.yml 须显式暂存产物")
        self.assertIn("tvbox.json", wf, "显式产物清单应包含主线产物")

    def test_archive_docs_workflow_exists(self):
        archive = ROOT / ".github" / "workflows" / "archive-docs.yml"
        self.assertTrue(archive.exists(), "缺少文档自动归档工作流")
        self.assertIn("docs/optimization", archive.read_text(encoding="utf-8"))

    def test_root_md_whitelist(self):
        # 文档归档规范：根目录仅留 README.md 与 AGENTS.md
        root_mds = sorted(p.name for p in ROOT.glob("*.md"))
        self.assertEqual(root_mds, ["AGENTS.md", "README.md"])

    def test_artifacts_utf8_without_bom(self):
        # 客户端格式兼容性：产物必须 UTF-8 无 BOM
        for name in ARTIFACT_JSON:
            path = ROOT / name
            if not path.exists():
                continue
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{name} 不得含 BOM")
            raw.decode("utf-8")

    def test_agents_spec_sections_present(self):
        # 规范自我进化：核心章节不得被误删
        spec = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        for section in (
            "## 1.",
            "## 2.",
            "## 3.",
            "## 4. 文档归档规范",
            "## 5. 验收闭环",
            "## 6. 规范自我进化",
            "registry[\"live_sources\"]",
            "SRC_LATENCY_DEFAULT_MS",
            "test_agents_conventions.py",
        ):
            self.assertIn(section, spec, f"AGENTS.md 缺少条款 {section}")


if __name__ == "__main__":
    unittest.main()
