"""Comprehensive test suite for agy-skill-manager."""

from __future__ import annotations

import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = PROJECT_ROOT / "server"
UI_HTML_PATH = PROJECT_ROOT / "ui" / "app.html"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from skill_store import GLOBAL_WORKSPACE_ID, SkillStore, parse_frontmatter, validate_dir_path  # noqa: E402
from server import SkillManagerServer, UI_MIME_TYPE, UI_RESOURCE_URI  # noqa: E402


def _make_skill(parent: Path, dir_name: str, name: str | None = None, desc: str = "Test skill description") -> Path:
    sk_dir = parent / dir_name
    sk_dir.mkdir(parents=True, exist_ok=True)
    fm_name = name or dir_name
    (sk_dir / "SKILL.md").write_text(
        f"---\nname: {fm_name}\ndescription: {desc}\n---\n\n# {fm_name}\nBody instructions.\n",
        encoding="utf-8",
    )
    return sk_dir


class TestSecurity(unittest.TestCase):
    """Verify path safety, XSS safety, and privilege/visibility boundaries."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_sec_"))
        self.store = SkillStore(
            data_dir=self.tmp / "data",
            projects_dir=self.tmp / "projects",
            global_skills_dir=self.tmp / "global_skills",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rejects_traversal_and_bad_paths(self) -> None:
        bad_inputs = [
            "",
            "   ",
            "relative/path",
            str(self.tmp / ".." / "escape"),
            str(self.tmp) + "\x00evil",
        ]
        for bad in bad_inputs:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                validate_dir_path(bad)

        file_path = self.tmp / "not_a_dir.txt"
        file_path.write_text("hi", encoding="utf-8")
        with self.assertRaises(ValueError):
            validate_dir_path(str(file_path))

    def test_rejects_bad_dir_names_on_toggle(self) -> None:
        ws = self.tmp / "ws"
        ws.mkdir()
        root = self.tmp / "skills"
        root.mkdir()
        for bad_name in ("", ".", "..", "../evil", "a/b", r"a\b"):
            with self.assertRaises(ValueError):
                self.store.set_project_skill(str(ws), str(root), bad_name, True)

    def test_xss_payload_in_skill_frontmatter_is_inert_and_ui_has_no_unsafe_sinks(self) -> None:
        html = UI_HTML_PATH.read_text(encoding="utf-8")
        for forbidden in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
            "useAiSkillsBtn",
            "h:\\\\AI_project\\\\skills",
            "自动联动 nature-shared",
            "includeSharedCheckbox",
        ):
            self.assertNotIn(forbidden, html, f"Forbidden pattern found in UI: {forbidden}")

        self.assertIn("projectSelect", html)
        self.assertIn("projectModal", html)
        self.assertIn("autoLinkCheckbox", html)
        self.assertIn("自动联动", html)
        self.assertIn("__GLOBAL__", html)
        self.assertIn("原生全局", html)
        self.assertIn("~/.gemini/config/projects", html)
        self.assertNotIn("D:\\repo\\my-project", html)

        # Verify zero external script/stylesheet references (strict CSP compliance)
        self.assertIsNone(re.search(r"<script[^>]+src=", html, re.I))
        self.assertIsNone(re.search(r"<link[^>]+href=[\"']https?:", html, re.I))

        root = self.tmp / "skills"
        _make_skill(
            root,
            "xss-skill",
            name="<script>alert(1)</script>",
            desc='<img src=x onerror="alert(2)"> multiline',
        )
        self.store.update_roots(action="set_default", path=str(root))
        state = self.store.get_state()
        self.assertEqual(len(state["skills"]), 1)
        self.assertIn("<script>", state["skills"][0]["name"])

    def test_preserves_existing_user_inherits_and_unmanaged_entries(self) -> None:
        ws = self.tmp / "ws"
        agents_dir = ws / ".agents"
        agents_dir.mkdir(parents=True)
        existing_cfg = {
            "inherits": [{"path": "/shared/team/skills.json", "include_only": ["team-lint"]}],
            "entries": [{"path": "tools/custom", "exclude": ["beta-.*"]}],
        }
        (agents_dir / "skills.json").write_text(json.dumps(existing_cfg), encoding="utf-8")

        # User-authored unmanaged skill with a different name and one with the same name as a root skill
        user_own = _make_skill(agents_dir / "skills", "user-own", desc="User custom local skill")
        _make_skill(agents_dir / "skills", "beta", desc="User local beta")

        root = self.tmp / "skills"
        _make_skill(root, "alpha")
        _make_skill(root, "beta")
        self.store.update_roots(action="set_default", path=str(root))
        self.store.set_project_skill(str(ws), str(root), "alpha", True)

        # Enabling 'beta' must refuse to overwrite user's unmanaged local skill
        with self.assertRaises(ValueError):
            self.store.set_project_skill(str(ws), str(root), "beta", True)

        # Existing skills.json must remain 100% untouched
        saved = json.loads((agents_dir / "skills.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, existing_cfg)

        # Clearing removes only managed proxy skills, keeping user-authored skills & skills.json intact
        self.store.clear_project_skills(str(ws))
        self.assertFalse((agents_dir / "skills" / "alpha").exists())
        self.assertTrue((user_own / "SKILL.md").is_file())
        self.assertTrue((agents_dir / "skills" / "beta" / "SKILL.md").is_file())
        after_clear = json.loads((agents_dir / "skills.json").read_text(encoding="utf-8"))
        self.assertEqual(after_clear, existing_cfg)

    def test_app_only_tools_hidden_from_model(self) -> None:
        server = SkillManagerServer(self.store)
        tools_by_name = {t["name"]: t for t in server.tools}
        self.assertIn("open_skill_manager", tools_by_name)
        entrypoints = tools_by_name["open_skill_manager"]["_meta"]["com.google.antigravity/ui"]["entrypoints"]
        types = {e["type"] for e in entrypoints}
        self.assertEqual(types, {"aux_pane", "global"})

        for name, tool in tools_by_name.items():
            if name.startswith("sm_"):
                self.assertEqual(tool["_meta"]["ui"]["visibility"], ["app"], f"{name} must be app-only")


class TestUsability(unittest.TestCase):
    """Verify default root behavior, switching roots, real repo discovery, and per-project isolation."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_use_"))
        self.store = SkillStore(
            data_dir=self.tmp / "data",
            projects_dir=self.tmp / "projects",
            global_skills_dir=self.tmp / "global_skills",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_builtin_default_root_is_dot_gemini_config_skills(self) -> None:
        settings = self.store.load_settings()
        expected = str((Path.home() / ".gemini" / "config" / "skills").resolve(strict=False))
        self.assertEqual(settings["default_root"], expected)

    def test_switch_default_to_real_ai_project_skills_and_extra_roots(self) -> None:
        real_skills = Path(r"h:\AI_project\skills")
        if not (real_skills / "math-modeling" / "SKILL.md").is_file():
            self.skipTest("h:\\AI_project\\skills fixture not present")

        self.store.update_roots(action="set_default", path=str(real_skills))
        state = self.store.get_state()
        dir_names = [s["dir_name"] for s in state["skills"]]
        # Contains math-modeling + 24 nature-skills (no nested roles/tools SKILL.md leakage)
        base_count = len(state["skills"])
        self.assertGreaterEqual(base_count, 25, f"Unexpectedly few skills found: {dir_names}")
        self.assertIn("math-modeling", dir_names)
        self.assertIn("nature-writing", dir_names)
        self.assertNotIn("建模手", dir_names)
        self.assertNotIn("docx", dir_names)

        # Add extra root and remove it
        extra = self.tmp / "extra_skills"
        _make_skill(extra, "custom-extra")
        self.store.update_roots(action="add_extra", path=str(extra))
        state2 = self.store.get_state()
        self.assertEqual(len(state2["skills"]), base_count + 1)
        self.assertIn("custom-extra", [s["dir_name"] for s in state2["skills"]])

        self.store.update_roots(action="remove_extra", path=str(extra))
        state3 = self.store.get_state()
        self.assertEqual(len(state3["skills"]), base_count)

    def test_independent_per_project_toggles_and_shared_dep_and_cleanup(self) -> None:
        root = self.tmp / "skills"
        nature_dir = root / "nature-skills"
        _make_skill(nature_dir, "nature-writing", desc="See ../nature-shared/SKILL.md for style rules.")
        _make_skill(nature_dir, "nature-figure")
        _make_skill(nature_dir, "nature-shared")
        _make_skill(root, "math-modeling")

        self.store.update_roots(action="set_default", path=str(root))

        ws_a = self.tmp / "project_a"
        ws_b = self.tmp / "project_b"
        ws_a.mkdir()
        ws_b.mkdir()

        # Enable nature-writing on project A -> auto-enables nature-shared
        state_a = self.store.set_project_skill(str(ws_a), str(nature_dir), "nature-writing", True)
        enabled_a = {s["dir_name"] for s in state_a["skills"] if s["enabled"]}
        self.assertEqual(enabled_a, {"nature-writing", "nature-shared"})

        # Project B remains completely unaffected
        state_b = self.store.get_state(str(ws_b))
        enabled_b = {s["dir_name"] for s in state_b["skills"] if s["enabled"]}
        self.assertEqual(enabled_b, set())

        # Enable math-modeling on project B only
        state_b2 = self.store.set_project_skill(str(ws_b), str(root), "math-modeling", True)
        self.assertEqual({s["dir_name"] for s in state_b2["skills"] if s["enabled"]}, {"math-modeling"})

        # Clearing project A removes managed proxy folders and empty .agents dir
        self.store.clear_project_skills(str(ws_a))
        self.assertFalse((ws_a / ".agents" / "skills").exists())
        self.assertFalse((ws_a / ".agents").exists())
        # Project B stays intact with valid managed proxy SKILL.md
        proxy_b = ws_b / ".agents" / "skills" / "math-modeling" / "SKILL.md"
        self.assertTrue(proxy_b.is_file())
        self.assertIn("managed-by: agy-skill-manager", proxy_b.read_text(encoding="utf-8"))

    def test_build_skill_context_is_compact(self) -> None:
        root = self.tmp / "skills"
        sk = _make_skill(root, "big-skill")
        # Append a huge body to SKILL.md to confirm build_skill_context does not inline it
        with open(sk / "SKILL.md", "a", encoding="utf-8") as fh:
            fh.write("\n" + ("LARGE BODY LINE\n" * 5000))

        self.store.update_roots(action="set_default", path=str(root))
        state = self.store.get_state()
        sid = state["skills"][0]["id"]
        ctx = self.store.build_skill_context([sid])
        self.assertLess(len(ctx["context_text"]), 1000)
        self.assertIn("SKILL.md", ctx["context_text"])

    def test_generic_auto_link_transitive_cross_root_and_context(self) -> None:
        root_main = self.tmp / "main_skills"
        root_extra = self.tmp / "extra_skills"
        root_main.mkdir()
        root_extra.mkdir()

        # skill-c (in extra root) <- skill-b (block requires) <- skill-a (inline depends_on)
        _make_skill(root_extra, "skill-c", desc="Base skill C")
        (root_main / "skill-b").mkdir()
        (root_main / "skill-b" / "SKILL.md").write_text(
            "---\nname: skill-b\ndescription: Middle skill B\nrequires:\n  - skill-c\n---\nBody\n",
            encoding="utf-8",
        )
        (root_main / "skill-a").mkdir()
        (root_main / "skill-a" / "SKILL.md").write_text(
            "---\nname: skill-a\ndescription: Top skill A\ndepends_on: [skill-b]\n---\nBody\n",
            encoding="utf-8",
        )
        # Circular pair should never hang
        (root_main / "cyc-a").mkdir()
        (root_main / "cyc-a" / "SKILL.md").write_text(
            "---\nname: cyc-a\ndescription: Cycle A\nprerequisites: cyc-b\n---\n",
            encoding="utf-8",
        )
        (root_main / "cyc-b").mkdir()
        (root_main / "cyc-b" / "SKILL.md").write_text(
            "---\nname: cyc-b\ndescription: Cycle B\ndepends_on: cyc-a\n---\n",
            encoding="utf-8",
        )

        self.store.update_roots(action="set_default", path=str(root_main))
        self.store.update_roots(action="add_extra", path=str(root_extra))

        ws_auto = self.tmp / "ws_auto"
        ws_no_auto = self.tmp / "ws_no_auto"
        ws_auto.mkdir()
        ws_no_auto.mkdir()

        # Enable skill-a with auto_link=True -> enables skill-a, skill-b (same root), and skill-c (extra root)
        st = self.store.set_project_skill(str(ws_auto), str(root_main), "skill-a", True, auto_link=True)
        enabled_dirs = {s["dir_name"] for s in st["skills"] if s["enabled"]}
        self.assertEqual(enabled_dirs, {"skill-a", "skill-b", "skill-c"})
        self.assertEqual(set(st["auto_linked"]), {"skill-b", "skill-c"})

        # Enable skill-a with auto_link=False -> enables only skill-a
        st_off = self.store.set_project_skill(str(ws_no_auto), str(root_main), "skill-a", True, auto_link=False)
        self.assertEqual({s["dir_name"] for s in st_off["skills"] if s["enabled"]}, {"skill-a"})

        # Cycle resolves cleanly and toggles without recursion error
        st_cyc = self.store.set_project_skill(str(ws_no_auto), str(root_main), "cyc-a", True, auto_link=True)
        self.assertEqual({s["dir_name"] for s in st_cyc["skills"] if s["enabled"]}, {"skill-a", "cyc-a", "cyc-b"})

        # Context builder includes transitive deps when auto_link=True and excludes when False
        skill_a = next(s for s in st["skills"] if s["dir_name"] == "skill-a")
        ctx_linked = self.store.build_skill_context([skill_a["id"]], auto_link=True)
        self.assertEqual({s["dir_name"] for s in ctx_linked["skills"]}, {"skill-a", "skill-b", "skill-c"})
        ctx_single = self.store.build_skill_context([skill_a["id"]], auto_link=False)
        self.assertEqual({s["dir_name"] for s in ctx_single["skills"]}, {"skill-a"})

    def test_real_nature_skills_detect_shared_via_generic_refs(self) -> None:
        real_skills = Path(r"h:\AI_project\skills")
        has_fixture = any(
            p.is_file()
            for p in (
                real_skills / "nature-skills" / "nature-writing" / "SKILL.md",
                real_skills / "nature-skills" / "skills" / "nature-writing" / "SKILL.md",
            )
        )
        if not has_fixture:
            self.skipTest("h:\\AI_project\\skills\\nature-skills fixture not present")

        self.store.update_roots(action="set_default", path=str(real_skills))
        state = self.store.get_state()
        by_dir = {s["dir_name"]: s for s in state["skills"]}
        # nature-writing references ../nature-shared in SKILL.md
        self.assertIn("nature-shared", [d["dir_name"] for d in by_dir["nature-writing"]["dependencies"]])
        # nature-paper-card references ../nature-shared in manifest.yaml
        self.assertIn("nature-shared", [d["dir_name"] for d in by_dir["nature-paper-card"]["dependencies"]])
        # nature-literature-pipeline only has related_skills (not hard dependencies)
        self.assertEqual(by_dir["nature-literature-pipeline"]["dependencies"], [])


class TestGlobalMode(unittest.TestCase):
    """Verify Global mode proxy toggles, rescan exclusion, native protection, and cleanup safety."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_global_"))
        self.global_dir = self.tmp / "config" / "skills"
        self.global_dir.mkdir(parents=True)
        self.extra_root = self.tmp / "extra_skills"
        self.extra_root.mkdir(parents=True)
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir(parents=True)
        self.store = SkillStore(
            data_dir=self.tmp / "data",
            projects_dir=self.projects_dir,
            global_skills_dir=self.global_dir,
        )
        self.store.update_roots(action="set_default", path=str(self.global_dir))
        self.store.update_roots(action="add_extra", path=str(self.extra_root))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_global_toggle_on_off_skips_proxy_rescan_and_preserves_dirs(self) -> None:
        _make_skill(self.extra_root, "ext-skill", desc="Extra root skill")

        state = self.store.set_project_skill(
            GLOBAL_WORKSPACE_ID, str(self.extra_root), "ext-skill", True, auto_link=False
        )
        self.assertTrue(state["workspace"]["is_global"])
        self.assertTrue(state["workspace"]["valid"])
        self.assertEqual(state["workspace"]["path"], GLOBAL_WORKSPACE_ID)
        self.assertEqual(state["workspace"]["enabled_count"], 1)
        self.assertEqual(state["global_target"]["enabled_count"], 1)
        self.assertNotIn(GLOBAL_WORKSPACE_ID, state["recent_workspaces"])

        proxy_md = self.global_dir / "ext-skill" / "SKILL.md"
        self.assertTrue(proxy_md.is_file())
        self.assertIn("managed-by: agy-skill-manager", proxy_md.read_text(encoding="utf-8"))

        # Proxy written inside global_dir (which is also default_root) must NOT duplicate scanned skills
        refreshed = self.store.get_state(GLOBAL_WORKSPACE_ID, force_refresh=True)
        self.assertEqual(len(refreshed["skills"]), 1)
        self.assertEqual(refreshed["skills"][0]["dir_name"], "ext-skill")
        self.assertTrue(refreshed["skills"][0]["enabled"])
        self.assertFalse(refreshed["skills"][0]["native_global"])

        # Toggling off removes proxy but never deletes global_dir or its parent config directory
        off_state = self.store.set_project_skill(
            GLOBAL_WORKSPACE_ID, str(self.extra_root), "ext-skill", False, auto_link=False
        )
        self.assertFalse(proxy_md.exists())
        self.assertTrue(self.global_dir.is_dir())
        self.assertTrue(self.global_dir.parent.is_dir())
        self.assertEqual(off_state["workspace"]["enabled_count"], 0)

    def test_native_global_skill_readonly_and_clear_preserves_native_and_skills_json(self) -> None:
        _make_skill(self.global_dir, "native-sk", desc="Native global skill")
        _make_skill(self.extra_root, "ext-skill", desc="Extra skill")
        global_skills_json = self.global_dir.parent / "skills.json"
        global_skills_json_content = json.dumps({"entries": [{"path": str(self.extra_root)}]}, indent=2)
        global_skills_json.write_text(global_skills_json_content, encoding="utf-8")

        state = self.store.get_state(GLOBAL_WORKSPACE_ID)
        by_dir = {s["dir_name"]: s for s in state["skills"]}
        self.assertTrue(by_dir["native-sk"]["native_global"])
        self.assertTrue(by_dir["native-sk"]["enabled"])
        self.assertFalse(by_dir["ext-skill"]["native_global"])
        self.assertFalse(by_dir["ext-skill"]["enabled"])
        self.assertFalse(state["workspace"]["config_exists"])
        self.assertEqual(state["workspace"]["native_count"], 1)
        self.assertEqual(state["workspace"]["managed_count"], 0)
        self.assertEqual(state["workspace"]["enabled_count"], 1)

        with self.assertRaises(ValueError):
            self.store.set_project_skill(GLOBAL_WORKSPACE_ID, str(self.global_dir), "native-sk", False)
        with self.assertRaises(ValueError):
            self.store.set_project_skill(GLOBAL_WORKSPACE_ID, str(self.global_dir), "native-sk", True)
        self.assertTrue((self.global_dir / "native-sk" / "SKILL.md").is_file())

        on_state = self.store.set_project_skill(GLOBAL_WORKSPACE_ID, str(self.extra_root), "ext-skill", True)
        self.assertTrue(on_state["workspace"]["config_exists"])
        self.assertEqual(on_state["workspace"]["managed_count"], 1)
        self.assertEqual(on_state["workspace"]["enabled_count"], 2)

        cleared = self.store.clear_project_skills(GLOBAL_WORKSPACE_ID)
        self.assertFalse((self.global_dir / "ext-skill").exists())
        self.assertTrue((self.global_dir / "native-sk" / "SKILL.md").is_file())
        self.assertEqual(global_skills_json.read_text(encoding="utf-8"), global_skills_json_content)
        self.assertEqual(cleared["workspace"]["managed_count"], 0)
        self.assertEqual(cleared["workspace"]["native_count"], 1)

    def test_global_auto_link_skips_native_prerequisite_and_guards_name_collision(self) -> None:
        _make_skill(self.global_dir, "shared-dep", desc="Native shared prerequisite")
        main_dir = self.extra_root / "main-sk"
        main_dir.mkdir(parents=True)
        (main_dir / "SKILL.md").write_text(
            "---\nname: main-sk\ndescription: Depends on native global shared-dep\ndepends_on:\n  - shared-dep\n---\n",
            encoding="utf-8",
        )
        _make_skill(self.global_dir, "collide-sk", desc="Native colliding skill")
        _make_skill(self.extra_root, "collide-sk", desc="Extra colliding skill")

        # Enabling main-sk with auto_link=True must succeed without failing on native global shared-dep
        state = self.store.set_project_skill(
            GLOBAL_WORKSPACE_ID, str(self.extra_root), "main-sk", True, auto_link=True
        )
        self.assertTrue((self.global_dir / "main-sk" / "SKILL.md").is_file())
        self.assertNotIn("managed-by: agy-skill-manager", (self.global_dir / "shared-dep" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual(state["workspace"]["managed_count"], 1)

        # Colliding dir_name from extra_root must NOT overwrite unmanaged native global skill
        with self.assertRaises(ValueError):
            self.store.set_project_skill(
                GLOBAL_WORKSPACE_ID, str(self.extra_root), "collide-sk", True, auto_link=False
            )
        self.assertIn("Native colliding skill", (self.global_dir / "collide-sk" / "SKILL.md").read_text(encoding="utf-8"))


class TestStability(unittest.TestCase):
    """Verify concurrency safety, malformed file resilience, and clean uninstall."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_stab_"))
        self.store = SkillStore(
            data_dir=self.tmp / "data",
            projects_dir=self.tmp / "projects",
            global_skills_dir=self.tmp / "global_skills",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_concurrent_toggles_preserve_valid_json(self) -> None:
        root = self.tmp / "skills"
        for i in range(20):
            _make_skill(root, f"skill-{i:02d}")
        self.store.update_roots(action="set_default", path=str(root))

        ws = self.tmp / "ws"
        ws.mkdir()
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                self.store.set_project_skill(str(ws), str(root), f"skill-{idx:02d}", True)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        proxy_dirs = [p for p in (ws / ".agents" / "skills").iterdir() if p.is_dir()]
        self.assertEqual(len(proxy_dirs), 20)

    def test_proxy_skill_special_chars_yaml_roundtrip(self) -> None:
        root = self.tmp / "skills"
        _make_skill(
            root,
            "special-chars",
            name='colon: "quoted" skill',
            desc="Line1: with 'single' and \"double\" quotes & 中文描述",
        )
        self.store.update_roots(action="set_default", path=str(root))
        ws = self.tmp / "ws_special"
        ws.mkdir()

        self.store.set_project_skill(str(ws), str(root), "special-chars", True)
        proxy_md = ws / ".agents" / "skills" / "special-chars" / "SKILL.md"
        self.assertTrue(proxy_md.is_file())
        parsed_name, parsed_desc = parse_frontmatter(proxy_md)
        self.assertEqual(parsed_name, 'colon: "quoted" skill')
        self.assertIn("中文描述", parsed_desc)

    def test_handles_bad_utf8_and_corrupt_json_and_missing_dirs(self) -> None:
        root = self.tmp / "skills"
        bad_sk = root / "bad-utf8"
        bad_sk.mkdir(parents=True)
        (bad_sk / "SKILL.md").write_bytes(b"---\nname: bad-utf8\ndescription: >-\n  hello \xff\xfe world\n---\n")

        self.store.update_roots(action="set_default", path=str(root))
        ws = self.tmp / "ws"
        (ws / ".agents").mkdir(parents=True)
        (ws / ".agents" / "skills.json").write_text("{corrupt json", encoding="utf-8")

        state = self.store.get_state(str(ws))
        self.assertEqual(len(state["skills"]), 1)
        self.assertIn("hello", state["skills"][0]["description"])

        # Non-existent default root does not crash
        self.store.update_roots(action="set_default", path=str(self.tmp / "does-not-exist"))
        state2 = self.store.get_state(str(ws))
        self.assertEqual(state2["skills"], [])
        self.assertFalse(state2["roots"][0]["exists"])

    def test_parse_frontmatter_multiline_variants(self) -> None:
        sk = self.tmp / "multiline" / "SKILL.md"
        sk.parent.mkdir(parents=True)
        sk.write_text(
            "---\nname: 'quoted-skill'\ndescription: >-\n  First line\n  second line.\n---\nBody\n",
            encoding="utf-8",
        )
        name, desc = parse_frontmatter(sk)
        self.assertEqual(name, "quoted-skill")
        self.assertEqual(desc, "First line second line.")

    def test_install_and_uninstall_scripts_leave_zero_residue(self) -> None:
        sandbox = Path(tempfile.mkdtemp(prefix="sm_inst_"))
        plugin_dir = sandbox / "plugins" / "agy-skill-manager"
        data_dir = sandbox / "plugin_data" / "agy-skill-manager"
        try:
            install_res = subprocess.run(
                [
                    "powershell",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(PROJECT_ROOT / "scripts" / "install.ps1"),
                    "-TargetDir",
                    str(plugin_dir),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(install_res.returncode, 0, install_res.stderr)
            self.assertTrue((plugin_dir / "plugin.json").is_file())
            installed_mcp = plugin_dir / "mcp_config.json"
            self.assertTrue(installed_mcp.is_file())
            raw_mcp = installed_mcp.read_bytes()
            self.assertFalse(raw_mcp.startswith(b"\xef\xbb\xbf"), "mcp_config.json must not have UTF-8 BOM")
            mcp_cfg = json.loads(raw_mcp.decode("utf-8"))
            resolved_cmd = mcp_cfg["mcpServers"]["skill-manager"]["command"]
            self.assertTrue(isinstance(resolved_cmd, str) and bool(resolved_cmd.strip()))
            py_check = subprocess.run(
                [resolved_cmd, "-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(py_check.returncode, 0, f"Resolved command failed Python check: {resolved_cmd}")
            self.assertTrue((plugin_dir / "server" / "server.py").is_file())
            self.assertTrue((plugin_dir / "ui" / "app.html").is_file())

            # Simulate runtime plugin data file creation
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "settings.json").write_text('{"default_root": "C:/temp"}', encoding="utf-8")

            uninstall_res = subprocess.run(
                [
                    "powershell",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(PROJECT_ROOT / "scripts" / "uninstall.ps1"),
                    "-PluginDir",
                    str(plugin_dir),
                    "-DataDir",
                    str(data_dir),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(uninstall_res.returncode, 0, uninstall_res.stderr)
            self.assertFalse(plugin_dir.exists(), "Plugin directory must be completely removed")
            self.assertFalse(data_dir.exists(), "Plugin data directory must be completely removed")
        finally:
            shutil.rmtree(sandbox, ignore_errors=True)

    def test_posix_install_and_uninstall_scripts_are_valid(self) -> None:
        mcp_cfg = json.loads((PROJECT_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertEqual(mcp_cfg["mcpServers"]["skill-manager"]["command"], "python3")

        install_sh = PROJECT_ROOT / "scripts" / "install.sh"
        uninstall_sh = PROJECT_ROOT / "scripts" / "uninstall.sh"
        for script_path in (install_sh, uninstall_sh):
            self.assertTrue(script_path.is_file(), f"Missing script: {script_path}")
            raw = script_path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CRLF line endings found in {script_path}")
            text = raw.decode("utf-8")
            self.assertTrue(text.startswith("#!/usr/bin/env bash\n"), f"Missing bash shebang in {script_path}")

        install_text = install_sh.read_text(encoding="utf-8")
        self.assertIn("python3", install_text)
        self.assertIn("python", install_text)
        self.assertNotIn("write_text(", install_text, "install.sh must remain Python 3.9 compatible (no Path.write_text newline=)")
        install_ps1_text = (PROJECT_ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")
        self.assertNotIn("write_text(", install_ps1_text, "install.ps1 must remain Python 3.9 compatible (no Path.write_text newline=)")

    def test_uninstall_ps1_rejects_unsafe_paths(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows PowerShell test")
        for unsafe in (".", "C:\\", os.environ.get("USERPROFILE", "C:\\Users")):
            res = subprocess.run(
                [
                    "powershell",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(PROJECT_ROOT / "scripts" / "uninstall.ps1"),
                    "-PluginDir",
                    unsafe,
                    "-DataDir",
                    str(self.tmp / "nonexistent_data"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0, f"uninstall.ps1 should reject unsafe path: {unsafe}")

    def test_clear_project_preserves_corrupt_or_unchanged_skills_json(self) -> None:
        ws = self.tmp / "ws_corrupt_json"
        agents_dir = ws / ".agents"
        agents_dir.mkdir(parents=True)
        cfg = agents_dir / "skills.json"
        corrupt_text = "{ /* user comment */ not valid json"
        cfg.write_text(corrupt_text, encoding="utf-8")

        self.store.clear_project_skills(str(ws))
        self.assertTrue(cfg.is_file())
        self.assertEqual(cfg.read_text(encoding="utf-8"), corrupt_text)

        # Non-dict JSON and unchanged custom entries must also remain untouched
        cfg.write_text("[1, 2, 3]", encoding="utf-8")
        self.store.clear_project_skills(str(ws))
        self.assertEqual(cfg.read_text(encoding="utf-8"), "[1, 2, 3]")

    def test_batch_toggle_is_atomic_and_global_auto_link_skips_native_collision(self) -> None:
        global_dir = self.tmp / "global_atomic"
        extra_root = self.tmp / "extra_atomic"
        store = SkillStore(
            data_dir=self.tmp / "data_atomic",
            projects_dir=self.tmp / "proj_atomic",
            global_skills_dir=global_dir,
        )
        _make_skill(extra_root, "ok-skill", desc="Valid skill")
        _make_skill(extra_root, "clash-skill", desc="Colliding skill")
        store.update_roots(action="set_default", path=str(extra_root))

        ws = self.tmp / "ws_atomic"
        _make_skill(ws / ".agents" / "skills", "clash-skill", desc="User authored local skill")
        with self.assertRaises(ValueError):
            store.batch_set_project_skills(
                str(ws),
                [
                    {"parent_dir": str(extra_root), "dir_name": "ok-skill", "enabled": True},
                    {"parent_dir": str(extra_root), "dir_name": "clash-skill", "enabled": True},
                ],
                auto_link=False,
            )
        # Because batch failed pre-validation, ok-skill must NOT have been written
        self.assertFalse((ws / ".agents" / "skills" / "ok-skill").exists())

        # Global auto_link: dependency lives in extra_root, but native skill with same dir_name already exists in global_dir
        _make_skill(global_dir, "dep-native", desc="Native global dep")
        _make_skill(extra_root, "dep-native", desc="Extra root copy of dep")
        parent_dir = extra_root / "uses-dep"
        parent_dir.mkdir(parents=True)
        (parent_dir / "SKILL.md").write_text(
            "---\nname: uses-dep\ndescription: Uses ../dep-native\n---\nSee ../dep-native/SKILL.md\n",
            encoding="utf-8",
        )
        g_state = store.set_project_skill(GLOBAL_WORKSPACE_ID, str(extra_root), "uses-dep", True, auto_link=True)
        self.assertTrue((global_dir / "uses-dep" / "SKILL.md").is_file())
        self.assertIn("Native global dep", (global_dir / "dep-native" / "SKILL.md").read_text(encoding="utf-8"))
        # Native global skill must be visible & counted even though default_root != global_dir
        self.assertEqual(g_state["global_target"]["native_count"], 1)
        self.assertEqual(g_state["global_target"]["managed_count"], 1)
        by_dir = {s["dir_name"]: s for s in g_state["skills"] if s.get("native_global")}
        self.assertIn("dep-native", by_dir)
        self.assertTrue(by_dir["dep-native"]["enabled"])

    def test_scan_cache_detects_depth2_and_inplace_edits_and_is_mutation_safe(self) -> None:
        root = self.tmp / "cache_root"
        grp = root / "grp-a"
        sk_dir = _make_skill(grp, "sk-one", desc="Original desc")
        store = SkillStore(
            data_dir=self.tmp / "data_cache",
            projects_dir=self.tmp / "proj_cache",
            global_skills_dir=self.tmp / "glob_cache",
        )
        store.update_roots(action="set_default", path=str(root))
        first = store.scan_skills()
        self.assertEqual(len(first["skills"]), 1)
        # Mutating returned list/dict must not corrupt cache
        first["skills"][0]["name"] = "MUTATED"
        first["skills"].clear()
        second = store.scan_skills()
        self.assertTrue(second["cached"])
        self.assertEqual(len(second["skills"]), 1)
        self.assertEqual(second["skills"][0]["name"], "sk-one")

        # In-place SKILL.md edit (bump mtime explicitly to avoid filesystem timestamp granularity)
        md = sk_dir / "SKILL.md"
        md.write_text("---\nname: sk-one-updated\ndescription: New desc\n---\n", encoding="utf-8")
        st = md.stat()
        os.utime(md, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        third = store.scan_skills()
        self.assertFalse(third["cached"])
        self.assertEqual(third["skills"][0]["name"], "sk-one-updated")

        # Depth-2 new skill addition inside existing group folder
        _make_skill(grp, "sk-two", desc="Added at depth 2")
        fourth = store.scan_skills()
        self.assertFalse(fourth["cached"])
        self.assertEqual(len(fourth["skills"]), 2)

    def test_deleted_recent_workspace_filtered_and_jsonrpc_validation(self) -> None:
        ws = self.tmp / "ws_ephemeral"
        ws.mkdir()
        store = SkillStore(
            data_dir=self.tmp / "data_rpc",
            projects_dir=self.tmp / "proj_rpc",
            global_skills_dir=self.tmp / "glob_rpc",
        )
        store.record_workspace(str(ws))
        self.assertEqual(len(store.load_settings()["recent_workspaces"]), 1)
        shutil.rmtree(ws)
        # Even on _settings_cache hit, deleted workspace must be filtered out
        self.assertEqual(store.load_settings()["recent_workspaces"], [])

        srv = SkillManagerServer(store)
        # Non-dict params -> -32602
        bad_params = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []})
        self.assertIsNotNone(bad_params)
        self.assertEqual(bad_params["error"]["code"], -32602)
        # Request with id: null must still receive a response
        null_id = srv.handle_message({"jsonrpc": "2.0", "id": None, "method": "ping"})
        self.assertIsNotNone(null_id)
        self.assertEqual(null_id["result"], {})
        # Notification without id returns None
        self.assertIsNone(srv.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        # Bad argument types return tool error (isError: True), not -32603
        for bad_call in (
            {"name": "sm_get_state", "arguments": {"workspace_path": 123}},
            {"name": "sm_toggle_skill", "arguments": {"workspace_path": "__GLOBAL__", "parent_dir": str(self.tmp), "dir_name": "a", "enabled": "false"}},
            {"name": "sm_batch_toggle", "arguments": {"workspace_path": "__GLOBAL__", "items": 123}},
            {"name": "sm_build_context", "arguments": {"skill_ids": [[]]}},
        ):
            resp = srv.handle_message({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": bad_call})
            self.assertIn("result", resp, f"Expected tool error result, got: {resp}")
            self.assertTrue(resp["result"]["isError"])


class TestProjectDiscovery(unittest.TestCase):
    """Verify automatic project list discovery, sidecar filtering, and safety checks."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_proj_"))
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir()
        self.store = SkillStore(data_dir=self.tmp / "data", projects_dir=self.projects_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_discovers_antigravity_projects_filters_sidecars_and_bad_uris(self) -> None:
        ws_alpha = self.tmp / "alpha"
        ws_beta_one = self.tmp / "beta_one"
        ws_beta_two = self.tmp / "beta_two"
        ws_alpha.mkdir()
        ws_beta_one.mkdir()
        ws_beta_two.mkdir()

        # Normal single-resource project (with percent-encoded colon on Windows)
        (self.projects_dir / "p1.json").write_text(
            json.dumps({
                "id": "p1",
                "name": "Alpha",
                "projectResources": {"resources": [{"folderUri": ws_alpha.as_uri()}]},
            }),
            encoding="utf-8",
        )
        # Multi-resource project
        (self.projects_dir / "p2.json").write_text(
            json.dumps({
                "id": "p2",
                "name": "Beta",
                "projectResources": {
                    "resources": [
                        {"folderUri": ws_beta_one.as_uri()},
                        {"folderUri": ws_beta_two.as_uri()},
                    ]
                },
            }),
            encoding="utf-8",
        )
        # Virtual sidecar project must be ignored
        (self.projects_dir / "sidecar.json").write_text(
            json.dumps({
                "id": "sc1",
                "name": "obsidian-prism/daemon",
                "projectResources": {},
                "sidecar": {"sidecarId": "obsidian-prism/daemon"},
            }),
            encoding="utf-8",
        )
        # Traversal URI & corrupt JSON must be ignored without error
        (self.projects_dir / "evil.json").write_text(
            json.dumps({
                "id": "evil",
                "name": "Evil",
                "projectResources": {"resources": [{"folderUri": "file:///C:/foo/../bar"}]},
            }),
            encoding="utf-8",
        )
        (self.projects_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")

        projects = self.store.discover_projects()
        names = {p["name"] for p in projects}
        self.assertEqual(names, {"Alpha", "Beta (beta_one)", "Beta (beta_two)"})

        # Auto-selects first existing discovered project when workspace_path is omitted
        state = self.store.get_state()
        self.assertTrue(state["workspace"]["valid"])
        self.assertEqual(state["workspace"]["path"].lower(), str(ws_alpha.resolve()).lower())
        self.assertEqual(len(state["projects"]), 3)

    def test_discovers_real_local_projects_when_present(self) -> None:
        real_projects = Path.home() / ".gemini" / "config" / "projects"
        if not real_projects.is_dir():
            self.skipTest("~/.gemini/config/projects not present")
        real_store = SkillStore(data_dir=self.tmp / "real_data")
        projects = real_store.discover_projects()
        self.assertGreaterEqual(len(projects), 1)
        self.assertTrue(all(p["source"] in ("antigravity", "recent") for p in projects))


class TestPerformance(unittest.TestCase):
    """Benchmark cold scan, cached scan, and project toggle latency with 200 skills."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_perf_"))
        self.store = SkillStore(
            data_dir=self.tmp / "data",
            projects_dir=self.tmp / "projects",
            global_skills_dir=self.tmp / "global_skills",
        )
        self.root = self.tmp / "skills_200"
        for i in range(200):
            grp = self.root / f"group-{i // 25}"
            _make_skill(grp, f"skill-{i:03d}", desc=f"Benchmark skill number {i} for throughput check.")
        self.store.update_roots(action="set_default", path=str(self.root))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_200_skills_cold_and_cached_and_toggle_latency(self) -> None:
        t0 = time.perf_counter()
        cold = self.store.scan_skills(force_refresh=True)
        cold_ms = (time.perf_counter() - t0) * 1000
        self.assertEqual(len(cold["skills"]), 200)
        self.assertLess(cold_ms, 800.0, f"Cold scan too slow: {cold_ms:.1f}ms")

        t1 = time.perf_counter()
        cached = self.store.scan_skills(force_refresh=False)
        cached_ms = (time.perf_counter() - t1) * 1000
        self.assertTrue(cached["cached"])
        self.assertLess(cached_ms, 25.0, f"Cached scan too slow: {cached_ms:.1f}ms")

        ws = self.tmp / "ws_perf"
        ws.mkdir()
        t2 = time.perf_counter()
        for sk in cold["skills"][:50]:
            self.store.set_project_skill(str(ws), sk["parent_dir"], sk["dir_name"], True)
        toggle_50_ms = (time.perf_counter() - t2) * 1000
        # 50 sequential proxy creations + state reloads on Windows NTFS (< 160ms/toggle)
        self.assertLess(toggle_50_ms, 8000.0, f"50 toggles too slow: {toggle_50_ms:.1f}ms")

        # Batch toggle of 50 skills should remain fast
        t3 = time.perf_counter()
        self.store.batch_set_project_skills(
            str(ws),
            [{"parent_dir": sk["parent_dir"], "dir_name": sk["dir_name"], "enabled": False} for sk in cold["skills"][:50]],
        )
        batch_50_ms = (time.perf_counter() - t3) * 1000
        self.assertLess(batch_50_ms, 800.0, f"Batch toggle 50 too slow: {batch_50_ms:.1f}ms")

        print(
            f"\n[PERF] 200 skills -> cold: {cold_ms:.2f}ms, cached: {cached_ms:.2f}ms, "
            f"50 sequential toggles: {toggle_50_ms:.2f}ms ({toggle_50_ms/50:.2f}ms/toggle), batch 50: {batch_50_ms:.2f}ms"
        )


class TestMcpStdioE2E(unittest.TestCase):
    """End-to-end subprocess test over stdio JSON-RPC 2.0 MCP protocol."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_mcp_"))
        self.data_dir = self.tmp / "plugin_data"
        self.global_skills_dir = self.tmp / "global_skills"
        self.global_skills_dir.mkdir(parents=True)
        self.skills_root = self.tmp / "skills"
        _make_skill(self.skills_root, "demo-skill", desc="Demo E2E skill")
        self.ws = self.tmp / "ws"
        self.ws.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rpc(self, proc: subprocess.Popen[str], req_id: int, method: str, params: dict | None = None) -> dict:
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        self.assertTrue(line, f"Server EOF on {method}")
        return json.loads(line)

    def test_stdio_lifecycle_and_tool_roundtrip(self) -> None:
        t_start = time.perf_counter()
        proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(SERVER_DIR / "server.py"),
                "--data-dir",
                str(self.data_dir),
                "--global-skills-dir",
                str(self.global_skills_dir),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            init = self._rpc(proc, 1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
            startup_ms = (time.perf_counter() - t_start) * 1000
            self.assertEqual(init["result"]["serverInfo"]["name"], "agy-skill-manager")
            self.assertIn("resources", init["result"]["capabilities"])
            self.assertIn("tools", init["result"]["capabilities"])

            assert proc.stdin is not None
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.flush()

            pong = self._rpc(proc, 2, "ping")
            self.assertEqual(pong["result"], {})

            tools = self._rpc(proc, 3, "tools/list")["result"]["tools"]
            tool_names = {t["name"] for t in tools}
            self.assertIn("open_skill_manager", tool_names)
            self.assertIn("sm_toggle_skill", tool_names)

            resources = self._rpc(proc, 4, "resources/list")["result"]["resources"]
            self.assertEqual(resources[0]["uri"], UI_RESOURCE_URI)
            self.assertEqual(resources[0]["mimeType"], UI_MIME_TYPE)

            read_ui = self._rpc(proc, 5, "resources/read", {"uri": UI_RESOURCE_URI})["result"]["contents"][0]
            self.assertEqual(read_ui["mimeType"], UI_MIME_TYPE)
            self.assertGreater(len(read_ui["text"]), 1000)
            self.assertLess(len(read_ui["text"].encode("utf-8")), 10 * 1024 * 1024)

            self._rpc(
                proc,
                6,
                "tools/call",
                {"name": "sm_update_roots", "arguments": {"action": "set_default", "path": str(self.skills_root)}},
            )
            opened = self._rpc(
                proc,
                7,
                "tools/call",
                {"name": "open_skill_manager", "arguments": {"workspace_path": str(self.ws)}},
            )["result"]
            self.assertFalse(opened["isError"])
            self.assertEqual(len(opened["structuredContent"]["skills"]), 1)

            toggled = self._rpc(
                proc,
                8,
                "tools/call",
                {
                    "name": "sm_toggle_skill",
                    "arguments": {
                        "workspace_path": str(self.ws),
                        "parent_dir": str(self.skills_root),
                        "dir_name": "demo-skill",
                        "enabled": True,
                    },
                },
            )["result"]
            self.assertFalse(toggled["isError"])
            self.assertEqual(toggled["structuredContent"]["workspace"]["enabled_count"], 1)
            proxy_md = self.ws / ".agents" / "skills" / "demo-skill" / "SKILL.md"
            self.assertTrue(proxy_md.is_file())
            self.assertIn("managed-by: agy-skill-manager", proxy_md.read_text(encoding="utf-8"))

            # Global mode E2E: get_state, toggle on, clear_project
            g_state = self._rpc(
                proc,
                7,
                "tools/call",
                {"name": "sm_get_state", "arguments": {"workspace_path": GLOBAL_WORKSPACE_ID}},
            )["result"]
            self.assertFalse(g_state["isError"])
            self.assertTrue(g_state["structuredContent"]["workspace"]["is_global"])

            g_on = self._rpc(
                proc,
                8,
                "tools/call",
                {
                    "name": "sm_toggle_skill",
                    "arguments": {
                        "workspace_path": GLOBAL_WORKSPACE_ID,
                        "parent_dir": str(self.skills_root),
                        "dir_name": "demo-skill",
                        "enabled": True,
                    },
                },
            )["result"]
            self.assertFalse(g_on["isError"])
            g_proxy = self.global_skills_dir / "demo-skill" / "SKILL.md"
            self.assertTrue(g_proxy.is_file())
            self.assertIn("managed-by: agy-skill-manager", g_proxy.read_text(encoding="utf-8"))

            g_clear = self._rpc(
                proc,
                9,
                "tools/call",
                {"name": "sm_clear_project", "arguments": {"workspace_path": GLOBAL_WORKSPACE_ID}},
            )["result"]
            self.assertFalse(g_clear["isError"])
            self.assertFalse(g_proxy.exists())
            self.assertTrue(self.global_skills_dir.is_dir())

            print(f"\n[PERF] MCP stdio startup + initialize: {startup_ms:.2f}ms")
        finally:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if proc.stdout and not proc.stdout.closed:
                proc.stdout.close()
            proc.wait(timeout=5)
            stderr_out = proc.stderr.read() if proc.stderr else ""
            if proc.stderr and not proc.stderr.closed:
                proc.stderr.close()
            self.assertEqual(proc.returncode, 0, f"Unexpected exit {proc.returncode}: {stderr_out}")


class TestBugFixesAndGitExclude(unittest.TestCase):
    """Verify Python 3.9 lstat compat, TCC PermissionError resilience, proxy path rules, .git/info/exclude, and repo grouping."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_bugs_"))
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir()
        self.global_dir = self.tmp / "global_skills"
        self.global_dir.mkdir()
        self.store = SkillStore(
            data_dir=self.tmp / "data",
            projects_dir=self.projects_dir,
            global_skills_dir=self.global_dir,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_python39_stat_compat_and_global_dir_signature(self) -> None:
        for py_file in (SERVER_DIR / "skill_store.py", SERVER_DIR / "server.py"):
            src_text = py_file.read_text(encoding="utf-8")
            for idx, line in enumerate(src_text.splitlines(), start=1):
                if "follow_symlinks=" in line:
                    self.assertIn(
                        "entry.",
                        line,
                        f"Non-DirEntry follow_symlinks= found at {py_file.name}:{idx}: {line.strip()}",
                    )
        self.assertIn("sk_md.lstat()", (SERVER_DIR / "skill_store.py").read_text(encoding="utf-8"))

        _make_skill(self.global_dir, "native-global-sk", desc="Native global skill")
        self.store.update_roots(action="set_default", path=str(self.global_dir))
        orig_stat = Path.stat

        def py39_stat(path_self: Path, *args, **kwargs):
            frame = inspect.currentframe()
            caller_file = frame.f_back.f_code.co_filename if frame and frame.f_back else ""
            if "follow_symlinks" in kwargs and not caller_file.endswith("pathlib.py"):
                raise TypeError("Path.stat() got an unexpected keyword argument 'follow_symlinks'")
            return orig_stat(path_self, *args, **kwargs)

        with unittest.mock.patch.object(Path, "stat", py39_stat):
            sig = self.store._global_dir_signature()
            self.assertTrue(sig[1])
            self.assertEqual(sig[3], 1)
            state = self.store.get_state(GLOBAL_WORKSPACE_ID)
            self.assertEqual(len(state["skills"]), 1)
            self.assertEqual(state["skills"][0]["dir_name"], "native-global-sk")

    def test_tcc_permission_error_resilience(self) -> None:
        ws_ok = self.tmp / "ws_ok"
        ws_locked = self.tmp / "ws_locked"
        ws_recent_locked = self.tmp / "ws_recent_locked"
        ws_ok.mkdir()
        ws_locked.mkdir()
        ws_recent_locked.mkdir()

        self.store.record_workspace(str(ws_recent_locked))
        # Prime settings cache and then invalidate when testing miss
        self.assertEqual(len(self.store.load_settings()["recent_workspaces"]), 1)

        (self.projects_dir / "ok.json").write_text(
            json.dumps({"id": "ok", "name": "OkProj", "projectResources": {"resources": [{"folderUri": ws_ok.as_uri()}]}}),
            encoding="utf-8",
        )
        (self.projects_dir / "locked.json").write_text(
            json.dumps({"id": "lk", "name": "LockedProj", "projectResources": {"resources": [{"folderUri": ws_locked.as_uri()}]}}),
            encoding="utf-8",
        )

        root = self.tmp / "skills_perm"
        _make_skill(root, "ok-skill")
        locked_sub = _make_skill(root, "locked-sub")
        locked_proxy = _make_skill(ws_ok / ".agents" / "skills", "locked-proxy")
        self.store.update_roots(action="set_default", path=str(root))
        self.store.set_project_skill(str(ws_ok), str(root), "ok-skill", True)

        locked_norm_set = {
            os.path.normcase(os.path.normpath(str(ws_locked.resolve()))),
            os.path.normcase(os.path.normpath(str(ws_recent_locked.resolve()))),
            os.path.normcase(os.path.normpath(str((locked_sub / "SKILL.md").resolve()))),
            os.path.normcase(os.path.normpath(str((locked_proxy / "SKILL.md").resolve()))),
        }

        def is_locked(p: Path) -> bool:
            return os.path.normcase(os.path.normpath(str(p))) in locked_norm_set

        orig_exists = Path.exists
        orig_is_dir = Path.is_dir
        orig_is_file = Path.is_file

        def guarded_exists(p: Path) -> bool:
            if is_locked(p):
                raise PermissionError(1, "Operation not permitted", str(p))
            return orig_exists(p)

        def guarded_is_dir(p: Path) -> bool:
            if is_locked(p):
                raise PermissionError(1, "Operation not permitted", str(p))
            return orig_is_dir(p)

        def guarded_is_file(p: Path) -> bool:
            if is_locked(p):
                raise PermissionError(1, "Operation not permitted", str(p))
            return orig_is_file(p)

        with unittest.mock.patch.object(Path, "exists", guarded_exists), \
             unittest.mock.patch.object(Path, "is_dir", guarded_is_dir), \
             unittest.mock.patch.object(Path, "is_file", guarded_is_file):
            # validate_dir_path must not raise PermissionError when must_exist=False
            self.assertEqual(
                os.path.normcase(str(validate_dir_path(str(ws_locked), must_exist=False))),
                os.path.normcase(str(ws_locked.resolve())),
            )
            with self.assertRaises(ValueError) as ctx:
                validate_dir_path(str(ws_locked), must_exist=True)
            self.assertIn("not accessible", str(ctx.exception))

            # Cache hit & cache miss load_settings must skip inaccessible recent_workspaces while keeping accessible ones
            self.assertEqual(self.store.load_settings()["recent_workspaces"], [str(ws_ok.resolve())])
            self.store._settings_cache = None
            self.assertEqual(self.store.load_settings()["recent_workspaces"], [str(ws_ok.resolve())])

            # discover_projects marks locked project inaccessible without blocking OkProj
            projects = self.store.discover_projects()
            by_name = {p["name"]: p for p in projects}
            self.assertTrue(by_name["OkProj"]["exists"])
            self.assertFalse(by_name["OkProj"]["inaccessible"])
            self.assertFalse(by_name["LockedProj"]["exists"])
            self.assertTrue(by_name["LockedProj"]["inaccessible"])

            # scan_skills & get_project_enabled_map skip locked subdirectories cleanly
            scanned = self.store.scan_skills(force_refresh=True)
            self.assertEqual([s["dir_name"] for s in scanned["skills"]], ["ok-skill"])
            enabled_map = self.store.get_project_enabled_map(str(ws_ok))
            self.assertEqual(len(enabled_map["enabled_keys"]), 1)

    def test_proxy_path_rules_and_git_info_exclude(self) -> None:
        root = self.tmp / "repo_root"
        skills_container = root / "nature-skills" / "skills"
        shared_dir = _make_skill(skills_container, "nature-shared", desc="Shared base rules")
        fig_dir = skills_container / "nature-figure"
        (fig_dir / "scripts").mkdir(parents=True)
        (fig_dir / "references").mkdir(parents=True)
        (fig_dir / "static").mkdir(parents=True)
        (fig_dir / "scripts" / "plot.py").write_text("print('ok')\n", encoding="utf-8")
        (fig_dir / "references" / "guide.md").write_text("# guide\n", encoding="utf-8")
        (fig_dir / "static" / "rules.md").write_text("# rules\n", encoding="utf-8")
        (fig_dir / "manifest.yaml").write_text("version: 1\n", encoding="utf-8")
        (fig_dir / "SKILL.md").write_text(
            "---\nname: nature-figure\ndescription: Figure skill\n---\n\nSee ../nature-shared/SKILL.md and scripts/plot.py\n",
            encoding="utf-8",
        )

        self.store.update_roots(action="set_default", path=str(root))

        # 1. Standard git workspace
        ws = self.tmp / "git_ws"
        ws.mkdir()
        git_bin = shutil.which("git")
        if git_bin:
            subprocess.run([git_bin, "init"], cwd=str(ws), capture_output=True, check=True)
        else:
            (ws / ".git" / "info").mkdir(parents=True)
        exclude_file = ws / ".git" / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        exclude_file.write_text("# user header\n*.log\n", encoding="utf-8")

        self.store.set_project_skill(str(ws), str(skills_container), "nature-figure", True, auto_link=True)
        proxy_text = (ws / ".agents" / "skills" / "nature-figure" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Path Resolution Rules (MANDATORY)", proxy_text)
        self.assertIn(f"Real `<SKILL_ROOT>`: `{fig_dir.resolve()}`", proxy_text)
        self.assertIn(f"Real `<SKILL_PARENT>`: `{skills_container.resolve()}`", proxy_text)
        self.assertIn(".agents/skills/nature-figure", proxy_text)
        for token in ("scripts/", "references/", "static/", "manifest.yaml"):
            self.assertIn(token, proxy_text)
        self.assertIn(str(shared_dir.resolve()), proxy_text)

        excl_text = exclude_file.read_text(encoding="utf-8")
        self.assertIn("*.log", excl_text)
        self.assertIn("# managed-by: agy-skill-manager", excl_text)
        self.assertIn("/.agents/skills/", excl_text)

        # Idempotent on subsequent enable
        self.store.set_project_skill(str(ws), str(skills_container), "nature-shared", True, auto_link=False)
        self.assertEqual(exclude_file.read_text(encoding="utf-8").count("/.agents/skills/"), 1)

        if git_bin:
            status_res = subprocess.run(
                [git_bin, "status", "--porcelain"],
                cwd=str(ws),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(status_res.stdout.strip(), "", f"Git workspace polluted: {status_res.stdout}")

        # Clearing removes managed exclude block while keeping user rules
        self.store.clear_project_skills(str(ws))
        after_clear = exclude_file.read_text(encoding="utf-8")
        self.assertIn("*.log", after_clear)
        self.assertNotIn("/.agents/skills/", after_clear)
        self.assertNotIn("# managed-by: agy-skill-manager", after_clear)

        # 2. Nested sub-project + file-based worktree .git with commondir
        wt_root = self.tmp / "wt_repo"
        wt_sub = wt_root / "packages" / "app"
        wt_sub.mkdir(parents=True)
        common_git = self.tmp / "common_git_dir"
        worktree_git = common_git / "worktrees" / "wt1"
        (common_git / "info").mkdir(parents=True)
        worktree_git.mkdir(parents=True)
        (worktree_git / "commondir").write_text("../..\n", encoding="utf-8")
        (wt_root / ".git").write_text(f"gitdir: {worktree_git}\n", encoding="utf-8")

        self.store.set_project_skill(str(wt_sub), str(skills_container), "nature-shared", True, auto_link=False)
        wt_excl = (common_git / "info" / "exclude").read_text(encoding="utf-8")
        self.assertIn("/packages/app/.agents/skills/", wt_excl)
        # Multi-worktree repos intentionally preserve shared common_git_dir/info/exclude on disable/clear
        self.store.set_project_skill(str(wt_sub), str(skills_container), "nature-shared", False, auto_link=False)
        self.assertIn("/packages/app/.agents/skills/", (common_git / "info" / "exclude").read_text(encoding="utf-8"))

        # 3. Global mode never writes .git/info/exclude
        self.store.set_project_skill(GLOBAL_WORKSPACE_ID, str(skills_container), "nature-shared", True, auto_link=False)
        self.assertFalse((self.global_dir / ".git").exists())

    def test_repo_root_folder_grouping(self) -> None:
        root_main = self.tmp / "my_skills"
        _make_skill(root_main / "nature-skills" / "skills", "nature-figure")
        _make_skill(root_main / "nature-skills", "nature-writing")
        _make_skill(root_main, "math-modeling")
        _make_skill(root_main / "skills" / "awesome-pack", "demo-tool")

        extra_repo = self.tmp / "repo-pack"
        _make_skill(extra_repo / "skills", "pack-tool")

        self.store.update_roots(action="set_default", path=str(root_main))
        self.store.update_roots(action="add_extra", path=str(extra_repo))

        state = self.store.scan_skills(force_refresh=True)
        groups = {s["dir_name"]: s["group"] for s in state["skills"]}
        self.assertEqual(groups["nature-figure"], "nature-skills")
        self.assertEqual(groups["nature-writing"], "nature-skills")
        self.assertEqual(groups["math-modeling"], "my_skills")
        self.assertEqual(groups["demo-tool"], "awesome-pack")
        self.assertEqual(groups["pack-tool"], "repo-pack")


class TestAuditHardeningAndCaching(unittest.TestCase):
    """Regression suite for security hardening, layered caching, worktrees, frontmatter, and scripts."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sm_audit_"))
        self.projects_dir = self.tmp / "projects"
        self.global_dir = self.tmp / "global_skills"
        self.projects_dir.mkdir(parents=True)
        self.global_dir.mkdir(parents=True)
        self.store = SkillStore(
            data_dir=self.tmp / "data",
            projects_dir=self.projects_dir,
            global_skills_dir=self.global_dir,
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _create_dir_link(link_path: Path, target_path: Path) -> bool:
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            return res.returncode == 0
        try:
            os.symlink(str(target_path), str(link_path), target_is_directory=True)
            return True
        except OSError:
            return False

    def test_rejects_windows_drive_ads_reserved_and_control_dir_names(self) -> None:
        ws = self.tmp / "ws"
        ws.mkdir()
        root = self.tmp / "skills"
        _make_skill(root, "valid-sk")
        self.store.update_roots(action="set_default", path=str(root))

        bad_names = ["D:evil", "C:evil", "foo:bar", "foo\x00bar", "CON", "aux.txt", "NUL", "bad.", "foo\nbar"]
        for bad in bad_names:
            for enabled in (True, False):
                with self.assertRaises(ValueError, msg=f"Should reject {bad!r} (enabled={enabled})"):
                    self.store.set_project_skill(str(ws), str(root), bad, enabled)

    def test_refuses_symlink_and_junction_in_skills_dir(self) -> None:
        from skill_store import _render_proxy_skill_md

        ws = self.tmp / "ws_link"
        skills_dir = ws / ".agents" / "skills"
        skills_dir.mkdir(parents=True)
        root = self.tmp / "skills_src"
        _make_skill(root, "ext-link")
        self.store.update_roots(action="set_default", path=str(root))

        external_target = self.tmp / "external_sensitive"
        external_target.mkdir()
        keep_file = external_target / "keep.txt"
        keep_file.write_text("must not delete", encoding="utf-8")
        # Plant a managed proxy header inside external target so symlink/junction following would be catastrophic.
        (external_target / "SKILL.md").write_text(
            _render_proxy_skill_md("ext-link", "desc", root, "ext-link"),
            encoding="utf-8",
        )

        link_path = skills_dir / "ext-link"
        if not self._create_dir_link(link_path, external_target):
            self.skipTest("Directory symlink/junction creation not permitted in environment")

        with self.assertRaises(ValueError):
            self.store.set_project_skill(str(ws), str(root), "ext-link", True)

        # clear_project_skills must ignore the symlink/junction and preserve external target files
        self.store.clear_project_skills(str(ws))
        self.assertTrue(keep_file.is_file())
        self.assertEqual(keep_file.read_text(encoding="utf-8"), "must not delete")

        # Symlinked/junctioned skills_dir itself must be refused by both toggle and clear
        ws_linked_sd = self.tmp / "ws_linked_sd"
        (ws_linked_sd / ".agents").mkdir(parents=True)
        if self._create_dir_link(ws_linked_sd / ".agents" / "skills", external_target):
            with self.assertRaises(ValueError):
                self.store.set_project_skill(str(ws_linked_sd), str(root), "ext-link", True)
            with self.assertRaises(ValueError):
                self.store.clear_project_skills(str(ws_linked_sd))
            self.assertTrue(keep_file.is_file())

    def test_uninstall_scripts_guard_ancestors_and_reparse_points(self) -> None:
        if os.name == "nt":
            ancestor = str(Path(os.environ.get("USERPROFILE", str(Path.home()))).parent)
            res_anc = subprocess.run(
                [
                    "powershell",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(PROJECT_ROOT / "scripts" / "uninstall.ps1"),
                    "-PluginDir",
                    ancestor,
                    "-DataDir",
                    str(self.tmp / "unused_data"),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertNotEqual(res_anc.returncode, 0)

            res_rel = subprocess.run(
                [
                    "powershell",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(PROJECT_ROOT / "scripts" / "uninstall.ps1"),
                    "-PluginDir",
                    r"..\relative_target",
                    "-DataDir",
                    str(self.tmp / "unused_data2"),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertNotEqual(res_rel.returncode, 0)

            real_dir = self.tmp / "real_plugin_target"
            real_dir.mkdir()
            sentinel = real_dir / "sentinel.txt"
            sentinel.write_text("safe", encoding="utf-8")
            junc = self.tmp / "junc_plugin"
            if self._create_dir_link(junc, real_dir):
                res_junc = subprocess.run(
                    [
                        "powershell",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(PROJECT_ROOT / "scripts" / "uninstall.ps1"),
                        "-PluginDir",
                        str(junc),
                        "-DataDir",
                        str(self.tmp / "unused_data3"),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                self.assertNotEqual(res_junc.returncode, 0)
                self.assertTrue(sentinel.is_file())

        uninstall_sh_bytes = (PROJECT_ROOT / "scripts" / "uninstall.sh").read_bytes()
        self.assertNotIn(b"\r", uninstall_sh_bytes)
        uninstall_sh = uninstall_sh_bytes.decode("utf-8")
        self.assertIn("home_real=", uninstall_sh)
        self.assertIn("is_same_or_ancestor", uninstall_sh)
        self.assertIn('[[ -L "$normalized" ]]', uninstall_sh)

    def test_build_context_supports_native_global_skills_outside_roots(self) -> None:
        other_root = self.tmp / "other_root"
        _make_skill(other_root, "regular-sk")
        _make_skill(self.global_dir, "native-only", name="Native Only")
        self.store.update_roots(action="set_default", path=str(other_root))

        state = self.store.get_state(GLOBAL_WORKSPACE_ID)
        native_entries = [s for s in state["skills"] if s["dir_name"] == "native-only"]
        self.assertEqual(len(native_entries), 1)
        ctx = self.store.build_skill_context([native_entries[0]["id"]])
        self.assertEqual(len(ctx["skills"]), 1)
        self.assertIn("native-only", ctx["context_text"])
        self.assertIn("Native Only", ctx["context_text"])

    def test_layered_caching_symlink_invalidation_and_deep_clone(self) -> None:
        root = self.tmp / "skills_cache"
        _make_skill(root, "base-lib")
        app_dir = root / "app-skill"
        app_dir.mkdir(parents=True)
        (app_dir / "SKILL.md").write_text(
            "---\nname: app-skill\ndescription: v1\ndepends_on: [base-lib]\n---\n",
            encoding="utf-8",
        )
        self.store.update_roots(action="set_default", path=str(root))

        ws_a = self.tmp / "ws_a"
        ws_b = self.tmp / "ws_b"
        ws_a.mkdir()
        ws_b.mkdir()
        (self.projects_dir / "a.json").write_text(
            json.dumps({
                "id": "a",
                "name": "Proj A",
                "projectResources": {"resources": [{"folderUri": ws_a.resolve().as_uri()}]},
            }),
            encoding="utf-8",
        )
        (self.projects_dir / "b.json").write_text(
            json.dumps({
                "id": "b",
                "name": "Proj B",
                "projectResources": {"resources": [{"folderUri": ws_b.resolve().as_uri()}]},
            }),
            encoding="utf-8",
        )

        # discover_projects must NOT eagerly scan every project's skills dir (F-05)
        first_projects = self.store.discover_projects()
        self.assertEqual(len(first_projects), 2)
        self.assertTrue(all(p["enabled_count"] is None for p in first_projects))
        self.assertIsNotNone(self.store._projects_meta_cache)
        self.assertEqual(len(self.store._dir_map_cache), 0)

        # get_state computes enabled_count only for the active workspace and global target
        st_a = self.store.get_state(str(ws_a))
        self.assertEqual(len(self.store._dir_map_cache), 2)
        by_name = {p["name"]: p for p in st_a["projects"]}
        self.assertEqual(by_name["Proj A"]["enabled_count"], 0)
        self.assertIsNone(by_name["Proj B"]["enabled_count"])
        self.assertEqual(st_a["global_target"]["enabled_count"], 0)

        # Cached scan_skills must return deep-cloned dependency lists so mutation cannot pollute cache
        scan1 = self.store.scan_skills()
        scan2 = self.store.scan_skills()
        self.assertTrue(scan2["cached"])
        app_sk = [s for s in scan2["skills"] if s["dir_name"] == "app-skill"][0]
        app_sk["dependencies"].append({"id": "mutated", "name": "mutated"})
        app_sk["direct_dependencies"].append("mutated")
        scan3 = self.store.scan_skills()
        app_sk3 = [s for s in scan3["skills"] if s["dir_name"] == "app-skill"][0]
        self.assertEqual(len(app_sk3["dependencies"]), 1)
        self.assertEqual(app_sk3["direct_dependencies"], [s["id"] for s in scan3["skills"] if s["dir_name"] == "base-lib"])

        # Editing a symlinked SKILL.md target must invalidate scan cache
        sym_skill = root / "sym-skill"
        sym_skill.mkdir()
        target_md = self.tmp / "external_skill_target.md"
        target_md.write_text("---\nname: sym-skill\ndescription: before-target-edit\n---\n", encoding="utf-8")
        try:
            os.symlink(str(target_md), str(sym_skill / "SKILL.md"))
        except OSError:
            pass
        else:
            s_before = self.store.scan_skills(force_refresh=True)
            desc_before = [s for s in s_before["skills"] if s["dir_name"] == "sym-skill"][0]["description"]
            self.assertEqual(desc_before, "before-target-edit")
            time.sleep(0.03)
            target_md.write_text("---\nname: sym-skill\ndescription: after-target-edit\n---\n", encoding="utf-8")
            s_after = self.store.scan_skills(force_refresh=False)
            desc_after = [s for s in s_after["skills"] if s["dir_name"] == "sym-skill"][0]["description"]
            self.assertEqual(desc_after, "after-target-edit")

        # force_refresh clears layered caches
        self.store.get_state(str(ws_a), force_refresh=True)
        self.assertIsNotNone(self.store._projects_meta_cache)

    def test_proxy_handles_oversized_multiline_name_and_comment_breakout(self) -> None:
        from skill_store import MAX_NAME_LEN, _parse_managed_proxy, _parse_managed_proxy_text, _render_proxy_skill_md

        root = self.tmp / "skills--pack"
        long_name = "Header\n# Injected `cmd` " + ("X" * 5000)
        sk_dir = root / "odd--skill"
        sk_dir.mkdir(parents=True)
        (sk_dir / "SKILL.md").write_text(
            f"---\nname: |\n  First\n  {'Z' * 4500}\ndescription: safe desc\n---\n",
            encoding="utf-8",
        )
        ws = self.tmp / "ws_odd"
        ws.mkdir()
        self.store.update_roots(action="set_default", path=str(root))
        state = self.store.set_project_skill(str(ws), str(root), "odd--skill", True, auto_link=False)
        self.assertEqual(state["workspace"]["enabled_count"], 1)
        proxy_md = ws / ".agents" / "skills" / "odd--skill" / "SKILL.md"
        proxy_text = proxy_md.read_text(encoding="utf-8")
        self.assertLessEqual(len(proxy_text.splitlines()[1]), MAX_NAME_LEN + 20)
        self.assertNotIn("--", proxy_text.splitlines()[4].split(";", 1)[1].rsplit("-->", 1)[0])
        self.assertIsNotNone(_parse_managed_proxy(proxy_md))

        rendered = _render_proxy_skill_md(long_name, "d", Path("/tmp/foo} -->"), "bar")
        self.assertNotIn("\n# Injected", rendered)
        self.assertNotIn("`cmd`", rendered)
        self.assertIsNotNone(_parse_managed_proxy_text(rendered))

    def test_multi_worktree_preserves_shared_git_exclude(self) -> None:
        root = self.tmp / "wt_skills"
        _make_skill(root, "wt-sk")
        self.store.update_roots(action="set_default", path=str(root))

        # Main repo with active linked worktrees directory keeps shared exclude when clearing
        main_repo = self.tmp / "main_repo"
        (main_repo / ".git" / "info").mkdir(parents=True)
        (main_repo / ".git" / "worktrees" / "wt-1").mkdir(parents=True)
        self.store.set_project_skill(str(main_repo), str(root), "wt-sk", True, auto_link=False)
        excl_file = main_repo / ".git" / "info" / "exclude"
        self.assertIn("/.agents/skills/", excl_file.read_text(encoding="utf-8"))
        self.store.clear_project_skills(str(main_repo))
        self.assertFalse((main_repo / ".agents" / "skills" / "wt-sk").exists())
        self.assertIn("/.agents/skills/", excl_file.read_text(encoding="utf-8"))

        # Single-worktree repo still removes its exclude block on clear
        solo_repo = self.tmp / "solo_repo"
        (solo_repo / ".git" / "info").mkdir(parents=True)
        self.store.set_project_skill(str(solo_repo), str(root), "wt-sk", True, auto_link=False)
        self.assertIn("/.agents/skills/", (solo_repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))
        self.store.clear_project_skills(str(solo_repo))
        self.assertNotIn("/.agents/skills/", (solo_repo / ".git" / "info" / "exclude").read_text(encoding="utf-8"))

    def test_frontmatter_bom_zero_indent_deps_and_inline_comments(self) -> None:
        from skill_store import parse_skill_metadata

        sk_dir = self.tmp / "bom-skill"
        sk_dir.mkdir()
        content = (
            "\ufeff---\n"
            "name: BOM Skill\n"
            "description: Handles BOM and YAML lists\n"
            "depends_on:\n"
            "- dep-a # first dep\n"
            "- dep-b\n"
            "requires: dep-c # trailing comment\n"
            "---\n"
            "# Body\n"
        )
        (sk_dir / "SKILL.md").write_bytes(content.encode("utf-8"))
        meta = parse_skill_metadata(sk_dir)
        self.assertEqual(meta["name"], "BOM Skill")
        self.assertEqual(meta["description"], "Handles BOM and YAML lists")
        self.assertEqual(meta["declared_deps"], ["dep-a", "dep-b", "dep-c"])

    def test_server_batch_last_write_wins_and_rollback(self) -> None:
        from skill_store import _read_json_dict

        root = self.tmp / "srv_skills"
        _make_skill(root, "dep-x")
        app = root / "app-y"
        app.mkdir()
        (app / "SKILL.md").write_text("---\nname: app-y\ndepends_on: [dep-x]\n---\n", encoding="utf-8")
        self.store.update_roots(action="set_default", path=str(root))
        ws = self.tmp / "ws_srv"
        ws.mkdir()

        server = SkillManagerServer(self.store)
        # auto_link=None + include_shared=False must disable auto-linking
        resp = server.handle_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "sm_toggle_skill",
                "arguments": {
                    "workspace_path": str(ws),
                    "parent_dir": str(root),
                    "dir_name": "app-y",
                    "enabled": True,
                    "auto_link": None,
                    "include_shared": False,
                },
            },
        })
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        self.assertTrue((ws / ".agents" / "skills" / "app-y" / "SKILL.md").is_file())
        self.assertFalse((ws / ".agents" / "skills" / "dep-x").exists())

        # Batch last-write-wins: [enable dep-x, disable dep-x] -> dep-x stays disabled
        self.store.batch_set_project_skills(
            str(ws),
            [
                {"parent_dir": str(root), "dir_name": "dep-x", "enabled": True},
                {"parent_dir": str(root), "dir_name": "dep-x", "enabled": False},
            ],
            auto_link=False,
        )
        self.assertFalse((ws / ".agents" / "skills" / "dep-x").exists())

        # Explicitly enabling both parent and dep with auto_link=True must not report dep in auto_linked
        res_explicit_both = self.store.batch_set_project_skills(
            str(ws),
            [
                {"parent_dir": str(root), "dir_name": "app-y", "enabled": True},
                {"parent_dir": str(root), "dir_name": "dep-x", "enabled": True},
            ],
            auto_link=True,
        )
        self.assertEqual(res_explicit_both["auto_linked"], [])
        self.assertTrue((ws / ".agents" / "skills" / "dep-x" / "SKILL.md").is_file())
        self.store.set_project_skill(str(ws), str(root), "dep-x", False, auto_link=False)

        # Rollback restores overwritten proxy bytes if a mid-batch write fails
        import skill_store as ss_mod
        orig_atomic = ss_mod._atomic_write_text
        def fail_on_dep_x(target: Path, text: str) -> None:
            if target.parent.name == "dep-x":
                raise OSError("simulated disk error")
            return orig_atomic(target, text)

        proxy_app = ws / ".agents" / "skills" / "app-y" / "SKILL.md"
        original_bytes = proxy_app.read_bytes()
        with unittest.mock.patch("skill_store._atomic_write_text", side_effect=fail_on_dep_x):
            with self.assertRaises(OSError):
                self.store.batch_set_project_skills(
                    str(ws),
                    [
                        {"parent_dir": str(root), "dir_name": "app-y", "enabled": True},
                        {"parent_dir": str(root), "dir_name": "dep-x", "enabled": True},
                    ],
                    auto_link=False,
                )
        self.assertEqual(proxy_app.read_bytes(), original_bytes)
        self.assertFalse((ws / ".agents" / "skills" / "dep-x").exists())

        # Oversized JSON files return {} safely
        big_json = self.tmp / "too_big.json"
        big_json.write_bytes(b"{" + (b" " * (2 * 1024 * 1024 + 32)) + b"}")
        self.assertEqual(_read_json_dict(big_json), {})

        # run_stdio returns -32600 for non-dict JSON
        import io
        fake_in = io.StringIO("[1, 2, 3]\n")
        fake_out = io.StringIO()
        import server as srv_mod
        with unittest.mock.patch.object(sys, "stdin", fake_in), \
             unittest.mock.patch.object(sys, "stdout", fake_out):
            srv_mod.run_stdio(data_dir=str(self.tmp / "stdio_data"), global_skills_dir=str(self.global_dir))
        out_line = fake_out.getvalue().strip().splitlines()[0]
        self.assertEqual(json.loads(out_line)["error"]["code"], -32600)

    def test_ui_hardening_invariants_and_package_script(self) -> None:
        html = UI_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn("event.source !== window.parent", html)
        self.assertIn("Array.isArray(sc.roots)", html)
        self.assertIn("syncPickButtons", html)
        self.assertIn("state.pendingToggles.delete(sk.id);\n      if (!applyState", html)
        self.assertIn("auto_link: false", html)
        self.assertIn("} else {\n        renderAll();\n      }", html)
        self.assertIn('typeof proj.enabled_count === "number"', html)
        self.assertNotIn("innerHTML", html)

        out_dir = self.tmp / "dist_out"
        pkg_res = subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "scripts" / "package.py"), "--out-dir", str(out_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(pkg_res.returncode, 0, pkg_res.stderr)
        zips = list(out_dir.glob("*.zip"))
        self.assertEqual(len(zips), 1)
        import zipfile
        with zipfile.ZipFile(zips[0], "r") as zf:
            names = set(zf.namelist())
            self.assertIn("agy-skill-manager/server/skill_store.py", names)
            self.assertIn("agy-skill-manager/ui/app.html", names)
            sh_info = zf.getinfo("agy-skill-manager/scripts/install.sh")
            self.assertEqual((sh_info.external_attr >> 16) & 0o777, 0o755)

    def test_write_json_line_handles_surrogates_and_oserror(self) -> None:
        import io
        import server as srv_mod

        strict_buf = io.BytesIO()
        strict_stdout = io.TextIOWrapper(strict_buf, encoding="utf-8", errors="strict", newline="\n")
        payload = {"jsonrpc": "2.0", "id": 1, "result": {"path": "/tmp/bad-\udcff", "label": "技能名称"}}
        with unittest.mock.patch.object(sys, "stdout", strict_stdout):
            self.assertTrue(srv_mod._write_json_line(payload))
        strict_stdout.flush()
        raw_ascii = strict_buf.getvalue().decode("ascii")
        self.assertNotIn("技能名称", raw_ascii)
        decoded = json.loads(raw_ascii)
        self.assertEqual(decoded["result"]["label"], "技能名称")
        self.assertEqual(decoded["result"]["path"], "/tmp/bad-\udcff")

        class _FailingStdout:
            def write(self, _s: str) -> int:
                raise OSError(22, "Invalid argument")

            def flush(self) -> None:
                pass

        with unittest.mock.patch.object(sys, "stdout", _FailingStdout()):
            self.assertFalse(srv_mod._write_json_line({"ok": True}))

    def test_disable_and_clear_only_remove_skill_md_preserving_sibling_files(self) -> None:
        root = self.tmp / "skills_f02"
        _make_skill(root, "keep-extra")
        _make_skill(root, "clean-empty")
        self.store.update_roots(action="set_default", path=str(root))

        ws = self.tmp / "ws_f02"
        ws.mkdir()
        self.store.batch_set_project_skills(
            str(ws),
            [
                {"parent_dir": str(root), "dir_name": "keep-extra", "enabled": True},
                {"parent_dir": str(root), "dir_name": "clean-empty", "enabled": True},
            ],
            auto_link=False,
        )

        keep_dir = ws / ".agents" / "skills" / "keep-extra"
        note_file = keep_dir / "notes.txt"
        nested_dir = keep_dir / "extra_sub"
        nested_dir.mkdir()
        nested_file = nested_dir / "data.txt"
        note_file.write_text("user notes", encoding="utf-8")
        nested_file.write_text("nested data", encoding="utf-8")

        # Disable keep-extra: SKILL.md removed, sibling files & dir preserved
        off_state = self.store.set_project_skill(str(ws), str(root), "keep-extra", False, auto_link=False)
        self.assertFalse((keep_dir / "SKILL.md").exists())
        self.assertTrue(note_file.is_file())
        self.assertEqual(note_file.read_text(encoding="utf-8"), "user notes")
        self.assertTrue(nested_file.is_file())
        self.assertEqual(off_state["workspace"]["enabled_count"], 1)

        # Clear remaining clean-empty: empty dir & .agents/skills/clean-empty removed
        self.store.set_project_skill(str(ws), str(root), "clean-empty", False, auto_link=False)
        self.assertFalse((ws / ".agents" / "skills" / "clean-empty").exists())

        # Re-enable keep-extra after restoring clean-empty check is refused because dir has user files
        with self.assertRaises(ValueError):
            self.store.set_project_skill(str(ws), str(root), "keep-extra", True, auto_link=False)

        # Verify clear_project_skills also preserves sibling files inside another enabled proxy dir
        _make_skill(root, "clear-keep")
        self.store.scan_skills(force_refresh=True)
        self.store.set_project_skill(str(ws), str(root), "clear-keep", True, auto_link=False)
        clear_dir = ws / ".agents" / "skills" / "clear-keep"
        user_asset = clear_dir / "custom.txt"
        user_asset.write_text("keep me", encoding="utf-8")
        cleared = self.store.clear_project_skills(str(ws))
        self.assertEqual(cleared["workspace"]["enabled_count"], 0)
        self.assertFalse((clear_dir / "SKILL.md").exists())
        self.assertTrue(user_asset.is_file())
        self.assertEqual(user_asset.read_text(encoding="utf-8"), "keep me")

    def test_scan_skills_skips_symlink_and_junction_directories(self) -> None:
        root = self.tmp / "skills_sym"
        _make_skill(root, "real-skill")
        ext_target = self.tmp / "external_skill_dir"
        _make_skill(ext_target, "linked-skill")
        self.store.update_roots(action="set_default", path=str(root))

        linked_child = root / "linked-skill"
        if not self._create_dir_link(linked_child, ext_target / "linked-skill"):
            self.skipTest("Directory symlink/junction creation not permitted in environment")

        scan = self.store.scan_skills(force_refresh=True)
        dir_names = {sk["dir_name"] for sk in scan["skills"]}
        self.assertIn("real-skill", dir_names)
        self.assertNotIn("linked-skill", dir_names)


if __name__ == "__main__":
    unittest.main()
