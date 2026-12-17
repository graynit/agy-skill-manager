"""Stdlib-only MCP JSON-RPC 2.0 stdio server for agy-skill-manager."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

# Support both `python server/server.py` and `python -m server.server`.
_SERVER_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SERVER_DIR.parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

from skill_store import SkillStore  # noqa: E402

SERVER_INFO = {"name": "agy-skill-manager", "version": "1.0.0"}
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
UI_RESOURCE_URI = "ui://agy-skill-manager/app.html"
UI_MIME_TYPE = "text/html;profile=mcp-app"


def _load_ui_html() -> str:
    """Load the single-file MCP App HTML document."""
    override = os.environ.get("AGY_SKILL_MANAGER_HTML", "").strip()
    html_path = Path(override).expanduser() if override else (_PLUGIN_ROOT / "ui" / "app.html")
    return html_path.read_text(encoding="utf-8")


def _tool_definitions() -> list[dict[str, Any]]:
    """Return MCP tool schemas with Antigravity UI entrypoints and visibility."""
    return [
        {
            "name": "open_skill_manager",
            "title": "Skill Manager",
            "description": (
                "Open the interactive Skill Manager panel to toggle local skills per project, "
                "configure skill directories, or attach skills to the conversation."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_path": {
                        "type": "string",
                        "description": "Optional workspace folder path (or '__GLOBAL__' for global skills) to inspect and configure.",
                    }
                },
                "additionalProperties": False,
            },
            "_meta": {
                "ui": {"resourceUri": UI_RESOURCE_URI},
                "com.google.antigravity/ui": {
                    "entrypoints": [
                        {"type": "aux_pane", "title": "Skill Manager"},
                        {"type": "global", "title": "Skill Manager"},
                    ]
                },
            },
        },
        {
            "name": "sm_get_state",
            "title": "Get Skill Manager State",
            "description": "App-only: list configured skill roots, discovered skills, and project or global ('__GLOBAL__') toggles.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_path": {"type": "string"},
                    "force_refresh": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "sm_toggle_skill",
            "title": "Toggle Project Skill",
            "description": "App-only: enable or disable a skill proxy in a workspace's .agents/skills/ or global ('__GLOBAL__') directory.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_path": {"type": "string"},
                    "parent_dir": {"type": "string"},
                    "dir_name": {"type": "string"},
                    "enabled": {"type": "boolean"},
                    "auto_link": {"type": "boolean"},
                    "include_shared": {"type": "boolean"},
                },
                "required": ["workspace_path", "parent_dir", "dir_name", "enabled"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "sm_batch_toggle",
            "title": "Batch Toggle Project Skills",
            "description": "App-only: atomically update multiple skill toggles for a workspace or global ('__GLOBAL__').",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_path": {"type": "string"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "parent_dir": {"type": "string"},
                                "dir_name": {"type": "string"},
                                "enabled": {"type": "boolean"},
                            },
                            "required": ["parent_dir", "dir_name", "enabled"],
                        },
                    },
                    "auto_link": {"type": "boolean"},
                    "include_shared": {"type": "boolean"},
                },
                "required": ["workspace_path", "items"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "sm_update_roots",
            "title": "Update Skill Roots",
            "description": "App-only: modify the default skill folder or add/remove extra local directories.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["set_default", "reset_default", "add_extra", "remove_extra"],
                    },
                    "path": {"type": "string"},
                    "workspace_path": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "sm_clear_project",
            "title": "Clear Project Skills",
            "description": "App-only: remove all managed proxy skill entries from a workspace or global ('__GLOBAL__') directory.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "workspace_path": {"type": "string"},
                },
                "required": ["workspace_path"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
        {
            "name": "sm_build_context",
            "title": "Build Skill Context",
            "description": "App-only: generate concise instruction context for selected skills.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "skill_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "auto_link": {"type": "boolean"},
                },
                "required": ["skill_ids"],
                "additionalProperties": False,
            },
            "_meta": {"ui": {"visibility": ["app"]}},
        },
    ]


class SkillManagerServer:
    """Handles MCP JSON-RPC requests against a SkillStore instance."""

    def __init__(self, store: SkillStore) -> None:
        self.store = store
        self.tools = _tool_definitions()

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Dispatch a JSON-RPC message; return None for notifications."""
        # Notifications omit the "id" member entirely; requests with "id": null expect a response.
        if "id" not in msg:
            return None

        msg_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str):
            return self._error(msg_id, -32600, "Invalid Request: missing method")

        raw_params = msg.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            return self._error(msg_id, -32602, "Invalid params: expected JSON object")

        try:
            if method == "initialize":
                req_ver = params.get("protocolVersion")
                proto = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
                return self._result(
                    msg_id,
                    {
                        "protocolVersion": proto,
                        "capabilities": {
                            "tools": {"listChanged": False},
                            "resources": {"listChanged": False, "subscribe": False},
                        },
                        "serverInfo": SERVER_INFO,
                    },
                )
            if method == "ping":
                return self._result(msg_id, {})
            if method == "tools/list":
                return self._result(msg_id, {"tools": self.tools})
            if method == "resources/list":
                return self._result(
                    msg_id,
                    {
                        "resources": [
                            {
                                "uri": UI_RESOURCE_URI,
                                "name": "Skill Manager App",
                                "description": "Interactive Skill Manager panel",
                                "mimeType": UI_MIME_TYPE,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )
            if method == "resources/read":
                uri = params.get("uri")
                if uri != UI_RESOURCE_URI:
                    return self._error(msg_id, -32002, f"Resource not found: {uri}")
                html = _load_ui_html()
                return self._result(
                    msg_id,
                    {
                        "contents": [
                            {
                                "uri": UI_RESOURCE_URI,
                                "mimeType": UI_MIME_TYPE,
                                "text": html,
                                "_meta": {"ui": {"prefersBorder": False}},
                            }
                        ]
                    },
                )
            if method == "tools/call":
                return self._result(msg_id, self._call_tool(params))

            return self._error(msg_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            return self._error(msg_id, -32603, f"Internal error: {exc}")

    @staticmethod
    def _opt_str(args: dict[str, Any], key: str) -> str | None:
        val = args.get(key)
        if val is None:
            return None
        if not isinstance(val, str):
            raise ValueError(f"Invalid argument '{key}': expected string.")
        return val

    @staticmethod
    def _req_str(args: dict[str, Any], key: str) -> str:
        if key not in args:
            raise ValueError(f"Missing required argument '{key}'.")
        val = args[key]
        if not isinstance(val, str):
            raise ValueError(f"Invalid argument '{key}': expected string.")
        return val

    @staticmethod
    def _req_bool(args: dict[str, Any], key: str) -> bool:
        if key not in args:
            raise ValueError(f"Missing required argument '{key}'.")
        val = args[key]
        if not isinstance(val, bool):
            raise ValueError(f"Invalid argument '{key}': expected boolean.")
        return val

    @staticmethod
    def _opt_bool(args: dict[str, Any], key: str, default: bool) -> bool:
        if key not in args or args[key] is None:
            return default
        val = args[key]
        if not isinstance(val, bool):
            raise ValueError(f"Invalid argument '{key}': expected boolean.")
        return val

    @classmethod
    def _resolve_auto_link(cls, args: dict[str, Any]) -> bool:
        if args.get("auto_link") is not None:
            return cls._opt_bool(args, "auto_link", True)
        if args.get("include_shared") is not None:
            return cls._opt_bool(args, "include_shared", True)
        return True

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        raw_args = params.get("arguments")
        if raw_args is None:
            args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            return self._tool_error("Invalid tool arguments: expected object.")

        try:
            if name == "open_skill_manager":
                state = self.store.get_state(self._opt_str(args, "workspace_path"))
                ws = state["workspace"]["path"] or "(none selected)"
                summary = (
                    f"Skill Manager opened. Default root: {state['default_root']}; "
                    f"discovered {len(state['skills'])} skills; workspace: {ws} "
                    f"({state['workspace']['enabled_count']} enabled)."
                )
                return self._tool_ok(summary, state)

            if name == "sm_get_state":
                state = self.store.get_state(
                    self._opt_str(args, "workspace_path"),
                    force_refresh=self._opt_bool(args, "force_refresh", False),
                )
                return self._tool_ok(f"Loaded {len(state['skills'])} skills.", state)

            if name == "sm_toggle_skill":
                auto_link_val = self._resolve_auto_link(args)
                state = self.store.set_project_skill(
                    self._req_str(args, "workspace_path"),
                    self._req_str(args, "parent_dir"),
                    self._req_str(args, "dir_name"),
                    self._req_bool(args, "enabled"),
                    auto_link=auto_link_val,
                )
                return self._tool_ok("Updated project skill toggle.", state)

            if name == "sm_batch_toggle":
                auto_link_val = self._resolve_auto_link(args)
                raw_items = args.get("items")
                if not isinstance(raw_items, list):
                    raise ValueError("Invalid argument 'items': expected array.")
                validated_items: list[dict[str, Any]] = []
                for idx, item in enumerate(raw_items):
                    if not isinstance(item, dict):
                        raise ValueError(f"Invalid item at index {idx}: expected object.")
                    validated_items.append({
                        "parent_dir": self._req_str(item, "parent_dir"),
                        "dir_name": self._req_str(item, "dir_name"),
                        "enabled": self._req_bool(item, "enabled"),
                    })
                state = self.store.batch_set_project_skills(
                    self._req_str(args, "workspace_path"),
                    validated_items,
                    auto_link=auto_link_val,
                )
                return self._tool_ok("Batch updated project skill toggles.", state)

            if name == "sm_update_roots":
                self.store.update_roots(
                    action=self._req_str(args, "action"),
                    path=self._opt_str(args, "path"),
                )
                state = self.store.get_state(self._opt_str(args, "workspace_path"), force_refresh=True)
                return self._tool_ok("Updated skill directories.", state)

            if name == "sm_clear_project":
                state = self.store.clear_project_skills(self._req_str(args, "workspace_path"))
                return self._tool_ok("Cleared managed project skill entries.", state)

            if name == "sm_build_context":
                raw_ids = args.get("skill_ids")
                if not isinstance(raw_ids, list) or any(not isinstance(x, str) for x in raw_ids):
                    raise ValueError("Invalid argument 'skill_ids': expected array of strings.")
                ctx = self.store.build_skill_context(
                    raw_ids,
                    auto_link=self._opt_bool(args, "auto_link", True),
                )
                return self._tool_ok(ctx["context_text"], ctx)

            return self._tool_error(f"Unknown tool: {name}")
        except (KeyError, ValueError, TypeError, OSError, RuntimeError) as exc:
            return self._tool_error(str(exc))

    @staticmethod
    def _tool_ok(text: str, structured: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": text}],
            "structuredContent": structured,
            "isError": False,
        }

    @staticmethod
    def _tool_error(message: str) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": message}],
            "structuredContent": {"error": message},
            "isError": True,
        }

    @staticmethod
    def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _write_json_line(payload: dict[str, Any]) -> bool:
    """Write one newline-delimited pure-ASCII JSON-RPC message to stdout; return False on pipe/write OSError."""
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
        sys.stdout.flush()
        return True
    except OSError:
        return False


def run_stdio(data_dir: str | None = None, global_skills_dir: str | None = None) -> None:
    """Run newline-delimited JSON-RPC over stdin/stdout."""
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")

    store = SkillStore(data_dir=data_dir, global_skills_dir=global_skills_dir)
    server = SkillManagerServer(store)

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            if not _write_json_line({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}):
                return
            continue

        if not isinstance(msg, dict):
            if not _write_json_line({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object."}}):
                return
            continue

        resp = server.handle_message(msg)
        if resp is not None:
            if not _write_json_line(resp):
                return


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity Skill Manager MCP Server")
    parser.add_argument("--data-dir", dest="data_dir", default=None, help="Persistent plugin data directory")
    parser.add_argument(
        "--global-skills-dir",
        dest="global_skills_dir",
        default=None,
        help="Optional override for global skills target directory (defaults to ~/.gemini/config/skills)",
    )
    args = parser.parse_args()
    run_stdio(data_dir=args.data_dir, global_skills_dir=args.global_skills_dir)


if __name__ == "__main__":
    main()
