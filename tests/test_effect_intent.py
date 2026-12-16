"""도구 부수효과 인텐트 분류 (docs/parallel-turns/PORT_DESIGN.md F1).

락이 아니라 **분류가 맞는지**만 고정한다 — 이 값을 읽는 부수효과 락의 규칙은
``tests/test_effect_lock.py`` 가 본다.
모든 내장 도구가 인텐트를 선언했는지 보는 가드가 있어서, upstream 병합으로
새 도구가 들어오면 분류하기 전까지 이 파일이 실패한다.
"""

from __future__ import annotations

import dataclasses
import json
from typing import ClassVar
from unittest.mock import MagicMock

import pytest

from agent_cli.mcp.adapter import McpTool
from agent_cli.tools.base import Tool
from agent_cli.tools.effect import EffectIntent, EffectKind
from agent_cli.tools.registry import _ALL_TOOLS
from agent_cli.tools.result import ToolResult

BUILTIN = {t.name: t for t in _ALL_TOOLS}
NON_WS = EffectKind.NON_WORKSPACE_OR_COMPOSITE
UNKNOWN = EffectKind.UNKNOWN_WORKSPACE_EFFECT
WS_READ = EffectKind.WORKSPACE_READ


class _PluginThatForgotIntent(Tool):
    name = "forgotten"
    description = "test"
    parameters: ClassVar[dict] = {"type": "object", "properties": {}}

    def _run(self, args, *, ctx=None):
        return ToolResult(True, output="ok")


def _declares(tool: Tool) -> bool:
    """도구가 인텐트를 스스로 밝혔는가 — override 했거나 비작업공간을 명시했다."""
    return (
        type(tool).effect_intent is not Tool.effect_intent
        or tool.non_workspace_or_composite
    )


class TestEveryToolDeclares:
    """새 도구는 분류해야 들어온다 — 빠뜨리면 기본값(배타)으로 조용히 넘어가지 않고
    여기서 실패한다."""

    #: 내장 도구 전부의 분류(인자에 ``path`` 하나만 줬을 때).
    EXPECTED: ClassVar[dict[str, EffectKind]] = {
        "read_file": EffectKind.FILE_READ,
        "edit_file": EffectKind.FILE_WRITE,
        "write_file": EffectKind.FILE_WRITE,
        "code_index": WS_READ,
        "view_image": EffectKind.FILE_READ,
        "view_video": EffectKind.FILE_READ,
        "shell": EffectKind.SHELL,
        "fetch": NON_WS,
        "browser": UNKNOWN,
        "monitor": NON_WS,
        "schedule": NON_WS,
        "snapshot": UNKNOWN,
        "history": NON_WS,
        "memory": NON_WS,
        "ask": NON_WS,
        "message": NON_WS,
        "reply": NON_WS,
        "agent": NON_WS,
        "run_skill": NON_WS,
        "wait": NON_WS,
        "tool_help": NON_WS,
        "complete": NON_WS,
    }

    def test_every_builtin_declares_its_effect(self):
        undeclared = [t.name for t in _ALL_TOOLS if not _declares(t)]
        assert undeclared == [], (
            f"{undeclared}: override Tool.effect_intent or set "
            "non_workspace_or_composite = True (see agent_cli/tools/effect.py)"
        )

    def test_the_guard_catches_an_undeclared_tool(self):
        assert not _declares(_PluginThatForgotIntent())

    def test_classification_of_every_builtin(self):
        got = {n: t.effect_intent({"path": "a.py"}).kind for n, t in BUILTIN.items()}
        assert got == self.EXPECTED

    def test_declaring_has_no_side_effect(self, tmp_path, monkeypatch):
        """선언은 읽기만 한다 — 어떤 입력에도 던지지 않고 아무것도 만들지 않는다."""
        monkeypatch.chdir(tmp_path)
        for tool in _ALL_TOOLS:
            for args in ({}, {"path": "x.py", "download_to": "d.bin", "mode": "x"}):
                assert isinstance(tool.effect_intent(args), EffectIntent), tool.name
        assert list(tmp_path.iterdir()) == []


class TestDefaultIsExclusive:
    """분류를 빠뜨린 도구는 배타, 의도적인 비작업공간 효과는 명시한다."""

    def test_omitted_plugin_intent_is_exclusive(self):
        intent = _PluginThatForgotIntent().effect_intent({"path": "a.py"})
        assert intent.kind is UNKNOWN
        assert intent.is_exclusive

    def test_mcp_tool_defaults_to_exclusive(self):
        tool = McpTool(MagicMock(), "github", "search", "Search", {})
        assert type(tool).effect_intent is Tool.effect_intent
        intent = tool.effect_intent({"query": "x"})
        assert intent.kind is UNKNOWN
        assert intent.is_exclusive

    def test_non_workspace_tools_are_not_exclusive(self):
        for name, kind in TestEveryToolDeclares.EXPECTED.items():
            if kind is NON_WS:
                assert not BUILTIN[name].effect_intent({}).is_exclusive, name

    @pytest.mark.parametrize("name", ["snapshot", "browser"])
    def test_explicitly_exclusive_tools(self, name):
        intent = BUILTIN[name].effect_intent({"mode": "restore", "path": "a.py"})
        assert intent == EffectIntent(UNKNOWN)
        assert intent.is_exclusive

    def test_wait_is_non_workspace(self):
        assert BUILTIN["wait"].effect_intent({}) == EffectIntent(NON_WS)


class TestWorkspaceRead:
    """``code_index`` 는 작업공간을 통째로 읽는다 — 경로가 없고 배타도 아니다(F2.1)."""

    @pytest.mark.parametrize(
        "args", [{}, {"mode": "lookup", "name": "f"}, {"mode": "list", "path": "a.py"}]
    )
    def test_code_index_reads_the_workspace_whatever_the_mode(self, args):
        intent = BUILTIN["code_index"].effect_intent(args)
        assert intent == EffectIntent(WS_READ)
        assert not intent.is_exclusive

    def test_only_code_index_declares_it(self):
        got = [n for n, k in TestEveryToolDeclares.EXPECTED.items() if k is WS_READ]
        assert got == ["code_index"]


class TestFileTools:
    def test_read_file_is_scoped_read(self):
        intent = BUILTIN["read_file"].effect_intent({"path": "src/a.py"})
        assert intent == EffectIntent(EffectKind.FILE_READ, "src/a.py")
        assert not intent.is_exclusive

    @pytest.mark.parametrize("name", ["view_image", "view_video"])
    def test_view_media_is_scoped_read(self, name):
        intent = BUILTIN[name].effect_intent({"path": "shot.png"})
        assert intent == EffectIntent(EffectKind.FILE_READ, "shot.png")
        assert not intent.is_exclusive

    def test_write_file_is_scoped_write(self):
        intent = BUILTIN["write_file"].effect_intent(
            {"path": "src/a.py", "content": "x"}
        )
        assert intent == EffectIntent(EffectKind.FILE_WRITE, "src/a.py")
        assert not intent.is_exclusive

    def test_edit_file_is_scoped_write(self):
        intent = BUILTIN["edit_file"].effect_intent(
            {"path": "src/a.py", "op": "replace", "pos": "1#ab"}
        )
        assert intent == EffectIntent(EffectKind.FILE_WRITE, "src/a.py")

    def test_edit_file_line_delete_is_still_a_write(self):
        """``op="delete"`` 는 경로가 아니라 줄을 지운다 — FILE_DELETE 가 아니다."""
        intent = BUILTIN["edit_file"].effect_intent(
            {"path": "src/a.py", "op": "delete", "pos": "1#ab"}
        )
        assert intent.kind is EffectKind.FILE_WRITE
        assert not intent.is_exclusive

    def test_fetch_download_to_is_a_scoped_write(self):
        intent = BUILTIN["fetch"].effect_intent(
            {"url": "https://x", "download_to": "data/a.pdf"}
        )
        assert intent == EffectIntent(EffectKind.FILE_WRITE, "data/a.pdf")
        assert not intent.is_exclusive

    def test_fetch_without_download_to_is_non_workspace(self):
        assert BUILTIN["fetch"].effect_intent({"url": "https://x"}) == EffectIntent(
            NON_WS
        )

    def test_wire_prefixed_keys_are_stripped(self):
        """``touched_paths`` 와 같은 규율 — override 는 표준 키를 읽는다."""
        intent = BUILTIN["write_file"].effect_intent({"write_file_path": "src/a.py"})
        assert intent.path == "src/a.py"

    def test_missing_path_falls_back_to_exclusive(self):
        """빈 경로는 락 키로 믿을 수 없다."""
        for name in ("read_file", "write_file", "edit_file", "view_image"):
            intent = BUILTIN[name].effect_intent({})
            assert intent.path == ""
            assert intent.is_exclusive, name

    @pytest.mark.parametrize(
        ("name", "args"),
        [
            ("write_file", {"path": 42}),
            ("read_file", {"path": None}),
            ("fetch", {"download_to": 7}),
        ],
    )
    def test_non_string_path_does_not_crash(self, name, args):
        intent = BUILTIN[name].effect_intent(args)
        assert intent.path == ""
        assert intent.is_exclusive


class TestShell:
    def test_shell_is_always_exclusive(self):
        intent = BUILTIN["shell"].effect_intent({"command": "cat a.py"})
        assert intent == EffectIntent(EffectKind.SHELL)
        assert intent.is_exclusive

    def test_shell_never_carries_a_path(self):
        """경로를 추측해 좁히지 않는다 — 파이프·변수 전개·하위 셸."""
        assert BUILTIN["shell"].effect_intent({"command": "rm -r $DIR"}).path == ""


class TestCompatibilityMatrix:
    """``tools/effect.py`` 머리말의 ``is_exclusive`` 표를 술어 수준에서 고정한다."""

    def test_path_effects_are_not_exclusive(self):
        a = EffectIntent(EffectKind.FILE_WRITE, "a.py")
        b = EffectIntent(EffectKind.FILE_READ, "b.py")
        assert not a.is_exclusive and not b.is_exclusive

    def test_delete_and_package_are_exclusive(self):
        assert EffectIntent(EffectKind.FILE_DELETE, "src/").is_exclusive
        assert EffectIntent(EffectKind.PACKAGE).is_exclusive

    def test_whitespace_only_path_is_exclusive(self):
        assert EffectIntent(EffectKind.FILE_WRITE, "   ").is_exclusive

    def test_non_workspace_is_never_exclusive(self):
        assert not EffectIntent(NON_WS).is_exclusive

    def test_every_kind_is_classified(self):
        """머리말 표 전부 — 종류를 더하면 여기서 배타 여부를 정해야 한다."""
        exclusive = {k: EffectIntent(k, "a.py").is_exclusive for k in EffectKind}
        assert exclusive == {
            EffectKind.FILE_READ: False,
            EffectKind.FILE_WRITE: False,
            EffectKind.WORKSPACE_READ: False,
            EffectKind.FILE_DELETE: True,
            EffectKind.SHELL: True,
            EffectKind.PACKAGE: True,
            EffectKind.UNKNOWN_WORKSPACE_EFFECT: True,
            EffectKind.NON_WORKSPACE_OR_COMPOSITE: False,
        }

    def test_intent_is_frozen(self):
        intent = EffectIntent(EffectKind.SHELL)
        with pytest.raises(dataclasses.FrozenInstanceError):
            intent.kind = EffectKind.FILE_READ

    def test_kind_serializes_as_its_name(self):
        """``str`` 혼합 enum — 로그·JSON 에 값 그대로 나간다."""
        assert json.dumps(EffectKind.FILE_WRITE) == '"FILE_WRITE"'
