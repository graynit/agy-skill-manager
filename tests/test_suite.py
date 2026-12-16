"""Comprehensive test suite for agy-skill-manager."""

from __future__ import annotations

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
        self.store = SkillStore(data_dir=self.tmp / "data")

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
        self.store = SkillStore(data_dir=self.tmp / "data")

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
        if not (real_skills / "nature-skills" / "nature-writing" / "SKILL.md").is_file():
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
        self.store = SkillStore(data_dir=self.tmp / "data")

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
        self.store = SkillStore(data_dir=self.tmp / "data")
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


if __name__ == "__main__":
    unittest.main()
