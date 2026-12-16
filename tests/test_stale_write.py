"""남이 바꾼 파일 위의 ``write_file`` 거절 — 부수효과 락을 켰을 때만 (docs/ARCHITECTURE.md 부수효과 락).

루프마다 본 판본의 기록(``LoopKind.seen`` → ``RunContext.seen``)과 관문의 끝난 쓰기·배타 효과 기록으로 가른다.
순서는 호출 차례(같은 스레드)나 Event 로 정한다 — sleep 으로 짐작하지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import agent_cli.render as render_mod
from agent_cli import concurrency_metrics, confirm, session_slots
from agent_cli.hooks import shell as hooks_shell
from agent_cli.hooks.shell import HookResult
from agent_cli.loop.kind import LoopKind
from agent_cli.tools import _confine, effect_lock
from agent_cli.tools.effect import EffectIntent, EffectKind
from agent_cli.tools.fetch import tool_fetch
from tests.loopkit import make_config
from tests.test_effect_lock import _bridge, _hooks, _in_thread, _ref, _Surface
from tests.test_fetch import _resp


@pytest.fixture(autouse=True)
def _conflict(tmp_path, monkeypatch):
    """작업공간 = tmp_path, 범위 conflict (끝나면 conftest 가 off 로 되돌린다)."""
    monkeypatch.chdir(tmp_path)
    effect_lock.set_scope("conflict")


@pytest.fixture
def f(tmp_path) -> Path:
    p = tmp_path / "f.txt"
    p.write_text("one\n", encoding="utf-8")
    return p


def _do(bridge, tool: str, **args):
    """디스패처의 한 op 와 같은 길 — 호출(훅·락 포함)한 뒤 관찰을 만든다(읽기의 판본은 관찰에서 기록된다)."""
    res = bridge._dispatch_tool_with_hooks(tool, args)
    bridge.observe(tool, res, args)
    return res


def _write(bridge, path, content: str):
    return _do(bridge, "write_file", path=str(path), content=content)


def _rejected(res, why: str) -> bool:
    """거절 문구의 첫 줄이 그 까닭인가."""
    head = "" if res.success else res.error.partition("\n")[0]
    return head.startswith("write_file rejected: ") and why in head


CHANGED = "has changed since you last read or wrote it"
BLIND = "already exists, you have not read it"


# ── 다른 루프의 쓰기 ─────────────────────────────────────


class TestAcrossLoops:
    def test_a_stale_overwrite_is_rejected_with_the_current_content(self, f):
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(a, "read_file", path=str(f)).success
        assert _write(b, f, "one\nB\n").success
        res = _write(a, f, "one\nA\n")  # A 가 읽은 옛 내용 위의 변경
        assert _rejected(res, CHANGED), res.error
        assert "Nothing was written." in res.error
        # edit_file 의 해시 불일치와 같은 꼴, 파일 전체 — 새 ref 로 B 의 줄이 보인다
        assert res.error.endswith(
            "Current lines 1–3 (fresh refs — retry from these, no re-read needed):\n"
            f"{_ref(1, 'one')}:one\n{_ref(2, 'B')}:B\n{_ref(3, '')}:"
        )
        assert f.read_text(encoding="utf-8") == "one\nB\n"  # B 의 변경이 남았다
        # 보여 준 판본이 A 의 기록이 됐다 — 그 위에 다시 쓴 것은 통과한다(모델 호출 한 번)
        assert _write(a, f, "one\nB\nA\n").success
        assert f.read_text(encoding="utf-8") == "one\nB\nA\n"

    def test_off_loses_the_update_and_records_nothing(self, f):
        """대조군 — 락 off 는 종전 그대로: 기록도 검사도 없고 B 의 변경이 사라진다."""
        effect_lock.set_scope("off")
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(a, "read_file", path=str(f)).success
        assert _write(b, f, "one\nB\n").success
        assert _write(a, f, "one\nA\n").success
        assert f.read_text(encoding="utf-8") == "one\nA\n"
        assert a._run_ctx().seen is None
        assert "seen" not in vars(a.cfg.kind)  # 종류에 기록이 생기지 않았다

    def test_the_record_lives_with_the_kind_across_runs(self, f):
        """런마다 브리지는 새로 서지만 종류는 같다 — 앞 런에서 읽은 판본으로 다음 런에서 쓰는 것도 잡는다."""
        kind_cfg = make_config()
        first = _bridge(kind=kind_cfg.kind)
        assert _do(first, "read_file", path=str(f)).success
        assert _write(_bridge(owner="agent:b"), f, "one\nB\n").success
        second = _bridge(kind=kind_cfg.kind)  # 같은 대화의 다음 런
        assert second._run_ctx().seen is first._run_ctx().seen
        assert _rejected(_write(second, f, "one\nA\n"), CHANGED)

    def test_an_edit_on_someone_elses_version_does_not_advance_the_record(self, f):
        """B 가 다른 줄을 바꾼 판본 위의 A 의 편집은 ref 가 맞아 들어가지만, A 는 B 의 줄을 본 적이 없다 —
        뒤의 덮어쓰기가 그 변경을 지우지 않게 기록을 옮기지 않는다."""
        f.write_text("one\ntwo\n", encoding="utf-8")
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(a, "read_file", path=str(f)).success
        assert _write(b, f, "one\ntwo\nB\n").success
        edit = {"path": str(f), "op": "replace", "pos": _ref(1, "one"), "lines": ["1"]}
        assert _do(a, "edit_file", **edit).success
        assert _rejected(_write(a, f, "1\ntwo\n"), CHANGED)
        assert f.read_text(encoding="utf-8") == "1\ntwo\nB\n"


# ── 같은 루프 ────────────────────────────────────────────


class TestSameLoop:
    def test_read_then_write(self, f):
        a = _bridge()
        assert _do(a, "read_file", path=str(f)).success
        assert _write(a, f, "two\n").success

    def test_write_then_write(self, tmp_path):
        a = _bridge()
        assert _write(a, tmp_path / "n.txt", "1\n").success
        assert _write(a, tmp_path / "n.txt", "2\n").success

    def test_read_edit_write(self, f):
        a = _bridge()
        assert _do(a, "read_file", path=str(f)).success
        edit = {"path": str(f), "op": "replace", "pos": _ref(1, "one"), "lines": ["1"]}
        assert _do(a, "edit_file", **edit).success
        assert _write(a, f, "1\n2\n").success

    def test_an_edit_batch_advances_the_record(self, f):
        f.write_text("one\ntwo\n", encoding="utf-8")
        a = _bridge()
        assert _do(a, "read_file", path=str(f)).success
        res, _ = a.dispatch_edit_batch(
            str(f),
            [
                {
                    "path": str(f),
                    "op": "replace",
                    "pos": _ref(1, "one"),
                    "lines": ["1"],
                },
                {
                    "path": str(f),
                    "op": "replace",
                    "pos": _ref(2, "two"),
                    "lines": ["2"],
                },
            ],
        )
        assert res.success, res.error
        assert _write(a, f, "1\n2\n3\n").success

    def test_own_shell_change_is_rejected_once(self, f):
        a = _bridge()
        assert _do(a, "read_file", path=str(f)).success
        assert _do(a, "shell", command="echo shell >> f.txt").success
        res = _write(a, f, "one\nA\n")
        assert _rejected(res, CHANGED)
        assert f"{_ref(2, 'shell')}:shell" in res.error
        assert _write(a, f, "one\nshell\nA\n").success

    def test_own_shell_does_not_make_a_blind_overwrite_stale(self, f):
        a = _bridge()
        assert _do(a, "shell", command="echo x > other.txt").success
        assert _write(a, f, "two\n").success


# ── 본 적 없는 파일의 덮어쓰기 ────────────────────────────


class TestBlindOverwrite:
    def test_passes_when_no_other_loop_did_anything(self, f):
        assert _write(_bridge(), f, "two\n").success

    def test_rejected_after_another_loop_wrote_that_path(self, f):
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _write(b, f, "B\n").success
        res = _write(a, f, "A\n")
        assert _rejected(res, BLIND), res.error
        assert f"{_ref(1, 'B')}:B" in res.error
        assert _write(a, f, "A\n").success  # 한 번이다

    def test_rejected_after_another_loops_exclusive_effect(self, f):
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(b, "shell", command="echo x > other.txt").success
        assert _rejected(_write(a, f, "A\n"), BLIND)

    def test_passes_after_another_loop_wrote_a_different_path(self, f, tmp_path):
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _write(b, tmp_path / "g.txt", "B\n").success
        assert _write(a, f, "A\n").success

    def test_passes_when_the_other_write_came_before_this_loop_started(self, f):
        assert _write(_bridge(owner="agent:b"), f, "B\n").success
        assert _write(_bridge(), f, "A\n").success

    def test_the_loop_starts_with_the_run_not_its_first_call(self, f):
        a = _bridge()  # 런이 섰다 — 아직 도구 호출은 없다
        assert _write(_bridge(owner="agent:b"), f, "B\n").success
        assert _rejected(_write(a, f, "A\n"), BLIND)

    @pytest.mark.parametrize("own_write", ["failed edit", "edit after a ranged read"])
    def test_an_evicted_path_keeps_the_floor_after_the_loops_own_write(
        self, f, tmp_path, monkeypatch, own_write
    ):
        """B 가 쓴 경로가 기록에서 넘쳐 버려진 뒤 A 자신이 그 경로에 지문 없는 쓰기를 해도 B 의 쓰기를 잊지 않는다."""
        monkeypatch.setattr(effect_lock, "WRITES_KEPT", 3)
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _write(b, f, "one\nB\n").success
        for i in range(4):
            assert _write(b, tmp_path / f"o{i}.txt", "x\n").success
        if own_write == "failed edit":
            wrong = "1#ZZ" if _ref(1, "one") != "1#ZZ" else "1#PP"
            edit = {"path": str(f), "op": "replace", "pos": wrong, "lines": ["1"]}
            assert not _do(a, "edit_file", **edit).success
        else:
            assert _do(a, "read_file", path=str(f), line_start=1, line_end=1).success
            edit = {
                "path": str(f),
                "op": "replace",
                "pos": _ref(1, "one"),
                "lines": ["1"],
            }
            assert _do(a, "edit_file", **edit).success
        assert _rejected(_write(a, f, "A\n"), BLIND)
        assert "B" in f.read_text(encoding="utf-8")

    def test_never_for_a_new_file(self, tmp_path):
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(b, "shell", command="echo x > other.txt").success
        assert _write(b, tmp_path / "elsewhere.txt", "B\n").success
        assert _write(a, tmp_path / "new.txt", "A\n").success

    def test_a_binary_file_is_rejected_without_its_content(self, tmp_path):
        p = tmp_path / "b.bin"
        p.write_bytes(b"\xff\xfe\x00")
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(b, "shell", command="true").success
        res = _write(a, p, "text\n")
        assert _rejected(res, BLIND)
        assert res.error.endswith(
            "It is not a UTF-8 text file, so its content is not shown."
        )
        assert p.read_bytes() == b"\xff\xfe\x00"
        assert _write(a, p, "text\n").success


# ── 일부만 보여 주는 읽기 ────────────────────────────────


class TestPartialReads:
    @pytest.mark.parametrize(
        "mode",
        [
            {"line_start": 1, "line_end": 1},
            {"line_end": 5},
            {"search": "one"},
            {"stat": True},
        ],
    )
    def test_a_partial_read_records_nothing(self, f, mode):
        """범위·검색·stat 은 일부라 판본을 적지 않는다 — 본 적 없는 파일의 규칙(blind)으로 간다."""
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(a, "read_file", path=str(f), **mode).success
        assert a._run_ctx().seen.files == {}
        assert _write(b, f, "one\nB\n").success
        assert _rejected(_write(a, f, "one\nA\n"), BLIND)

    def test_a_partial_read_does_not_hide_a_change_outside_it(self, f):
        """앞서 전체를 읽은 판본은 뒤의 일부 읽기로 바뀌지 않는다 — B 가 바꾼 곳이 그 일부 밖이어도 잡는다."""
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(a, "read_file", path=str(f)).success
        assert _write(b, f, "one\nB\n").success
        assert _do(a, "read_file", path=str(f), line_start=1, line_end=1).success
        assert _rejected(_write(a, f, "one\nA\n"), CHANGED)

    def test_a_full_read_of_the_new_version_lets_the_write_through(self, f):
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(a, "read_file", path=str(f)).success
        assert _write(b, f, "one\nB\n").success
        assert _do(a, "read_file", path=str(f)).success
        assert _write(a, f, "one\nB\nA\n").success

    def test_an_empty_file_is_seen_whole(self, tmp_path):
        p = tmp_path / "e.txt"
        p.write_text("", encoding="utf-8")
        a = _bridge()
        assert _do(a, "read_file", path=str(p), line_start=3).success
        assert len(a._run_ctx().seen.files) == 1

    def test_the_record_is_the_version_of_the_bytes_shown(self, f, monkeypatch):
        """기록되는 지문은 모델에게 보여 준 바로 그 바이트의 것이다 — 읽은 뒤 디스크를 다시 읽어 잡지 않는다.
        바이트를 가져간 직후(글로 푸는 자리) 파일을 바꿔 두면, 디스크를 다시 읽는 구현은 바뀐 판본을 기록한다."""
        from agent_cli.tools import read_file as read_file_mod

        real = read_file_mod.decode_text
        shown_bytes = f.read_bytes()

        def decode_then_change(data: bytes) -> str:
            text = real(data)
            f.write_text(
                "one\nlater\n", encoding="utf-8"
            )  # 이 뒤의 어떤 읽기도 다른 내용을 본다
            return text

        monkeypatch.setattr(read_file_mod, "decode_text", decode_then_change)
        a = _bridge()
        res = _do(a, "read_file", path=str(f))
        assert "later" not in res.output
        assert a._run_ctx().seen.files == {
            effect_lock.lock_key(str(f)): hashlib.sha256(shown_bytes).hexdigest()
        }
        # 디스크는 보여 준 판본과 다르다 — 보여 준 내용 위의 덮어쓰기는 거절된다
        assert _rejected(_write(a, f, "one\nA\n"), CHANGED)
        assert f.read_text(encoding="utf-8") == "one\nlater\n"

    def test_a_crlf_file_reads_as_before_and_is_seen(self, tmp_path):
        """바이트로 읽어 지문을 잡고 글은 ``read_text`` 와 같게 푼다(줄끝을 ``\\n`` 으로)."""
        p = tmp_path / "w.txt"
        p.write_bytes(b"a\r\nb\rc\n")
        a = _bridge()
        res = _do(a, "read_file", path=str(p))
        assert res.output == (
            f"[read] {p}: all 4 lines\n"
            f"{_ref(1, 'a')}:a\n{_ref(2, 'b')}:b\n{_ref(3, 'c')}:c\n{_ref(4, '')}:"
        )
        assert _write(a, p, "a\nb\n").success  # 본 판본 그대로 — 통과


class TestCutReads:
    """모델이 결과를 통째로 받지 못한 전체 읽기는 판본을 남기지 않는다 — 잘림은 관찰에서 정해진다."""

    @pytest.fixture
    def big(self, tmp_path) -> Path:
        p = tmp_path / "big.txt"
        p.write_text("".join(f"line {i}\n" for i in range(3000)), encoding="utf-8")
        return p

    def _b_edits_line_900(self, big):
        b = _bridge(owner="agent:b")
        line = "line 899"
        edit = {
            "path": str(big),
            "op": "replace",
            "pos": _ref(900, line),
            "lines": ["B"],
        }
        assert _do(b, "edit_file", **edit).success

    def test_an_over_cap_full_read_records_nothing(self, big):
        a = _bridge()
        assert _do(a, "read_file", path=str(big), line_start=1, line_end=5).success
        self._b_edits_line_900(big)
        res = _do(a, "read_file", path=str(big))
        assert (
            res.success and res.versions
        )  # 도구는 전체를 냈다 — 관찰이 발췌로 바뀌었다
        obs, _ = a.observe("read_file", res, {"path": str(big)})
        assert "Not added to context" in obs and "\n900#" not in obs
        assert a._run_ctx().seen.files == {}
        # A 는 B 의 줄을 본 적이 없다 — 옛 지식으로 덮어쓰면 거절(본 적 없는 파일의 규칙)
        assert _rejected(_write(a, big, "line 0\n"), BLIND)
        assert "B\n" in big.read_text(encoding="utf-8")

    def test_an_over_budget_full_read_records_nothing(self, f):
        a, b = _bridge(), _bridge(owner="agent:b")
        args = {"path": str(f)}
        res = a._dispatch_tool_with_hooks("read_file", args)
        acc = [{"tokens": a._turn_obs_budget}]  # 이 턴의 앞 op 들이 예산을 다 썼다
        a.accumulate_observation(acc, "read_file", res, args)
        assert "per-turn budget" in acc[-1]["observation"]
        assert a._run_ctx().seen.files == {}
        assert _write(b, f, "one\nB\n").success
        assert _rejected(_write(a, f, "one\nA\n"), BLIND)

    def test_a_full_read_received_whole_records_its_version(self, f):
        a = _bridge()
        args = {"path": str(f)}
        res = a._dispatch_tool_with_hooks("read_file", args)
        assert a._run_ctx().seen.files == {}  # 관찰 전에는 아직 기록이 아니다
        acc: list = []
        a.accumulate_observation(acc, "read_file", res, args)
        assert a._run_ctx().seen.files == dict(res.versions)
        assert _write(_bridge(owner="agent:b"), f, "one\nB\n").success
        assert _rejected(_write(a, f, "one\nA\n"), CHANGED)

    def test_a_large_rejection_still_records_and_says_the_call_failed(self, big):
        """거절은 관찰이 잘려도 기록한다 — 안 하면 캡보다 큰 파일은 다시 쓸 길이 없다. 과대 출력 머리줄은 실패라고 말한다."""
        a = _bridge()
        self._b_edits_line_900(big)
        res = _write(a, big, "x\n")
        assert _rejected(res, BLIND)
        obs, _ = a.observe("write_file", res, {"path": str(big), "content": "x\n"})
        assert "Not added to context; the call failed." in obs
        assert "succeeded" not in obs
        assert _write(a, big, "x\n").success


class TestHookCommands:
    def test_a_hook_commands_exclusive_effect_belongs_to_the_loop_that_ran_it(
        self, f, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            hooks_shell,
            "_execute_hook_command",
            lambda hook, stdin_data, stopped=None: HookResult(allowed=True),
        )
        config = _hooks("PostToolUse", matcher="write_file")
        a = _bridge(hooks_config=config)
        b = _bridge(owner="agent:b", hooks_config=config)
        # A 의 쓰기 뒤 훅 명령(배타) — A 자신의 효과라 A 의 본 적 없는 덮어쓰기를 막지 않는다
        assert _write(a, tmp_path / "g.txt", "g\n").success
        assert _write(a, f, "A\n").success
        # B 의 훅 명령은 A 에게 남의 배타 효과다
        h = tmp_path / "h.txt"
        h.write_text("h\n", encoding="utf-8")
        assert _write(b, tmp_path / "g2.txt", "g\n").success
        assert _rejected(_write(a, h, "A\n"), BLIND)


# ── 사람의 확인 동안의 다른 루프 ─────────────────────────


class TestConfirmInWriteFile:
    """경로 게이트의 확인은 락을 내려놓는다 — 그동안 다른 루프가 쓴 것을 다시 줄을 선 뒤에 본다."""

    @pytest.fixture(autouse=True)
    def _room(self, tmp_path, monkeypatch):
        from tests.test_agents_live import make_registry

        surface = _Surface()
        monkeypatch.setattr(render_mod, "get_renderer", lambda: surface)
        monkeypatch.setattr(_confine, "_temp_pass", lambda resolved: False)
        reg = make_registry(tmp_path / "s")
        session_slots.set_agent_registry(reg)
        self.surface, self.reg = surface, reg
        # 대상(tmp_path/f.txt)은 작업공간 밖 — 확인이 열린다
        monkeypatch.setenv("AGENT_CLI_WORKSPACE_CONFINE", "1")
        monkeypatch.setenv("AGENT_CLI_WORKSPACE_ROOT", str(tmp_path / "work"))
        yield
        session_slots.set_agent_registry(None)
        reg.shutdown_all()

    def _other_loop_writes_during_the_confirm(self, f, *, read_first: bool):
        a = _bridge()
        if read_first:
            assert _do(a, "read_file", path=str(f)).success
        t, out = _in_thread(_write, a, f, "one\nA\n")
        assert self.surface.opened.wait(5)
        # 확인이 열려 있는 동안 A 는 아무것도 쥐지 않는다 — B 의 쓰기가 줄을 서지 않고 바로 들어간다
        b_seen = effect_lock.Seen()
        with effect_lock.hold(
            EffectIntent(EffectKind.FILE_WRITE, str(f)), owner="agent:b", seen=b_seen
        ) as h:
            assert h is not None
            f.write_text("one\nB\n", encoding="utf-8")
        (c,) = self.reg.open_human_confirms()
        self.reg.answer_confirm(c.id, confirm.APPROVE, "", by="user")
        t.join(10)
        return out[0]

    def test_a_write_during_the_confirm_is_caught(self, f):
        res = self._other_loop_writes_during_the_confirm(f, read_first=True)
        assert _rejected(res, CHANGED), res.error
        assert f.read_text(encoding="utf-8") == "one\nB\n"

    def test_a_blind_overwrite_is_caught_too(self, f):
        res = self._other_loop_writes_during_the_confirm(f, read_first=False)
        assert _rejected(res, BLIND), res.error
        assert f.read_text(encoding="utf-8") == "one\nB\n"


# ── 하위 루프 ────────────────────────────────────────────


class TestSubLoops:
    def test_a_sub_loop_with_the_same_owner_is_another_loop(self, f):
        """스킬은 부른 루프의 주인(``owner``)을 쓰지만 종류가 따로라 기록도 따로다 — 부른 루프는 스킬이 바꾼 것을
        본 적이 없다. 관문도 주인이 아니라 기록으로 루프를 가른다."""
        parent = _bridge()
        skill = _bridge(kind=_kind("main"))
        assert parent._run_ctx().seen is not skill._run_ctx().seen
        assert _do(parent, "read_file", path=str(f)).success
        assert _write(skill, f, "one\nS\n").success
        assert _rejected(_write(parent, f, "one\nP\n"), CHANGED)

    def test_a_sub_loops_write_makes_the_callers_blind_overwrite_stale(self, f):
        parent = _bridge()
        assert _write(_bridge(kind=_kind("main")), f, "S\n").success
        assert _rejected(_write(parent, f, "P\n"), BLIND)

    def test_each_kind_has_one_record(self):
        k = _kind("main")
        assert k.seen is k.seen
        assert _kind("main").seen is not k.seen


def _kind(owner: str) -> LoopKind:
    return make_config(owner=owner).kind


# ── 관문의 기록 ──────────────────────────────────────────


def _finish(intent: EffectIntent, seen) -> None:
    with effect_lock.hold(intent, owner="x", seen=seen):
        pass


class TestGateBookkeeping:
    def test_paths_are_bounded_and_the_floor_is_conservative(self, monkeypatch):
        monkeypatch.setattr(effect_lock, "WRITES_KEPT", 3)
        early = effect_lock.Seen()
        other = effect_lock.Seen()
        for name in ("p0", "p1", "p2", "p3", "p4"):
            Path(name).write_text("x", encoding="utf-8")
            _finish(EffectIntent(EffectKind.FILE_WRITE, name), other)
        assert effect_lock.written_count() == 3
        late = effect_lock.Seen()
        # p0 은 넘쳐 버렸다 — 그 전에 시작한 루프는 모르므로 남이 썼다고 본다, 그 뒤에 시작한 루프는 아니다
        assert effect_lock.stale(early, "p0") == "blind"
        assert effect_lock.stale(late, "p0") == ""
        assert effect_lock.stale(early, "p4") == "blind"
        # 바닥이 선 뒤 새로 적힌 경로도 바닥부터 — 버려졌던 경로인지 가릴 수 없어서, 바닥 전에 시작한 루프에게는 남의 것
        assert effect_lock.stale(other, "p4") == "blind"
        assert effect_lock.stale(late, "p4") == ""
        # 버려진 경로에 묻는 루프 자신이 다시 써도 바닥은 남는다
        _finish(EffectIntent(EffectKind.FILE_WRITE, "p0"), early)
        assert effect_lock.stale(early, "p0") == "blind"
        assert effect_lock.stale(effect_lock.Seen(), "p0") == ""
        assert effect_lock.written_count() == 3

    def test_another_loop_stays_visible_behind_the_asking_loops_own_mark(self):
        """경로마다·배타 효과에 서로 다른 루프의 최근 둘 — 마지막이 묻는 루프 자신이어도 그 앞의 다른 루프가 보인다."""
        loops = [effect_lock.Seen() for _ in range(5)]
        for name in ("p", "q"):
            Path(name).write_text("x", encoding="utf-8")
        for s in loops:
            _finish(EffectIntent(EffectKind.FILE_WRITE, "p"), s)
        assert effect_lock.stale(loops[4], "p") == "blind"
        assert effect_lock.stale(loops[4], "q") == ""  # 다른 경로의 쓰기
        for s in loops:
            _finish(EffectIntent(EffectKind.SHELL), s)
        assert effect_lock.stale(loops[4], "q") == "blind"
        fresh = effect_lock.Seen()
        for _ in range(2):
            _finish(EffectIntent(EffectKind.FILE_WRITE, "p"), fresh)
            _finish(EffectIntent(EffectKind.SHELL), fresh)
        assert effect_lock.stale(fresh, "p") == ""  # 시작한 뒤의 것은 다 자기 것

    def test_a_reads_end_and_a_confirm_release_are_not_effects(self):
        s, other = effect_lock.Seen(), effect_lock.Seen()
        Path("p").write_text("x", encoding="utf-8")
        _finish(EffectIntent(EffectKind.FILE_READ, "p"), s)
        assert effect_lock.stale(other, "p") == ""
        with (
            effect_lock.hold(EffectIntent(EffectKind.SHELL), seen=s),
            effect_lock.released(),
        ):
            assert effect_lock.stale(other, "p") == ""  # 내려놓기는 끝이 아니다
        assert effect_lock.stale(other, "p") == "blind"
        assert effect_lock.written_count() == 0

    def test_a_request_stopped_while_waiting_is_not_an_effect(self):
        s, other = effect_lock.Seen(), effect_lock.Seen()
        Path("p").write_text("x", encoding="utf-8")
        with (
            pytest.raises(effect_lock.WaitStopped),
            effect_lock.hold(
                EffectIntent(EffectKind.SHELL), stopped=lambda: True, seen=s
            ),
        ):
            pass
        assert effect_lock.stale(other, "p") == ""

    def test_off_creates_nothing(self, f):
        other = effect_lock.Seen()
        effect_lock.set_scope("off")
        s = effect_lock.Seen()
        effect_lock.saw(s, str(f))
        effect_lock.keep(s, (("k", "d"),))
        assert s.files == {}
        assert effect_lock.shown(s, str(f), b"one\n") == ()
        assert effect_lock.stale(s, str(f)) == ""
        assert not effect_lock.knows(s, str(f))
        with effect_lock.hold(EffectIntent(EffectKind.SHELL), seen=s):
            pass
        effect_lock.set_scope("conflict")
        assert effect_lock.stale(other, str(f)) == ""
        assert effect_lock.written_count() == 0


# ── fetch 의 download_to ─────────────────────────────────


class TestDownload:
    def test_download_to_records_the_version_it_wrote(self, tmp_path):
        s = effect_lock.Seen()
        with patch(
            "agent_cli.tools.fetch.requests.get",
            return_value=_resp("text/plain", "got\n"),
        ):
            res = tool_fetch(
                {"url": "https://example.com/a", "download_to": "d.txt"}, seen=s
            )
        assert res.success
        assert effect_lock.knows(s, "d.txt")


# ── 계측 ─────────────────────────────────────────────────


class TestMetrics:
    def test_a_rejection_is_one_row_without_the_path(self, f, tmp_path):
        concurrency_metrics.enable(tmp_path / "sess")
        a, b = _bridge(), _bridge(owner="agent:b")
        assert _do(a, "read_file", path=str(f)).success
        assert _write(b, f, "B\n").success
        assert not _write(a, f, "A\n").success
        rows = [
            json.loads(line)
            for line in (tmp_path / "sess" / concurrency_metrics.FILE_NAME)
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        (row,) = [r for r in rows if r["event"] == "stale_write"]
        assert {k: row[k] for k in ("owner", "tool", "reason")} == {
            "owner": "main",
            "tool": "write_file",
            "reason": "changed",
        }
        assert "f.txt" not in json.dumps(row)


# ── 실제 상주 에이전트 둘 ─────────────────────────────────


class _ReadThenStaleWrite:
    """A: 읽기 → (B 가 쓴 뒤) 옛 읽기 위의 ``write_file`` → 거절되면 지금 내용 위에 다시 → ``complete``.
    B: (A 가 읽은 뒤) ``write_file`` → ``complete``. 순서는 Event 로만 맞춘다."""

    def __init__(self, path: Path):
        self.path = str(path)
        self.a_read, self.b_done, self.a_done = (threading.Event() for _ in range(3))
        self.lock = threading.Lock()
        self.steps = {"A": 0, "B": 0}
        self.rejections: list[str] = []

    def call(self, messages, system, model, capabilities, **kw):
        from agent_cli.providers.base import LLMResponse

        first = next(str(m.get("content")) for m in messages if m["role"] == "user")
        who = "A" if "AGENT-A" in first else "B"
        with self.lock:
            n = self.steps[who]
            self.steps[who] += 1
        done = {"action": "complete", "result": "done", "answers": []}
        if who == "B":
            if n == 0:
                self.a_read.wait(10)
                step = {
                    "action": "write_file",
                    "path": self.path,
                    "content": "one\nB\n",
                }
            else:
                self.b_done.set()
                step = done
        elif n == 0:
            step = {"action": "read_file", "path": self.path}
        elif n == 1:
            self.a_read.set()
            self.b_done.wait(10)
            step = {"action": "write_file", "path": self.path, "content": "one\nA\n"}
        else:
            last = str(messages[-1].get("content"))
            if n == 2 and "write_file rejected" in last:
                self.rejections.append(last)
                body = "one\nB\nA\n"  # 돌려받은 지금 내용 위에 다시
                step = {"action": "write_file", "path": self.path, "content": body}
            else:
                self.a_done.set()
                step = done
        return LLMResponse(content=json.dumps(step))


class TestResidentAgents:
    @pytest.mark.parametrize(
        ("scope", "final", "rejected"),
        [("conflict", "one\nB\nA\n", 1), ("off", "one\nA\n", 0)],
    )
    def test_a_stale_write_between_two_resident_agents(
        self, tmp_path, scope, final, rejected
    ):
        """A 가 읽고, B 가 쓰고, A 가 읽어 둔 옛 내용으로 덮는다. conflict 는 A 가 거절과 지금 내용을 받고 그 위에
        다시 써서 B 의 줄이 남는다. off 는 B 의 변경이 오류 없이 사라진다 — 유실의 대조군."""
        from agent_cli.context.manager import ContextManager
        from agent_cli.providers.capabilities import ModelCapabilities
        from agent_cli.subagent.agents_live import AgentRegistry
        from tests.binding_support import make_binding

        effect_lock.set_scope(scope)
        target = tmp_path / "shared.txt"
        target.write_text("one\n", encoding="utf-8")
        provider = _ReadThenStaleWrite(target)
        caps = ModelCapabilities(
            context_window=32768, max_output_tokens=4096, supports_thinking=False
        )
        binding = make_binding(provider=provider, capabilities=caps)
        reg = AgentRegistry(
            tmp_path / "s", runtime={"binding": binding, "max_turns": 6}
        )
        parent = ContextManager(tmp_path / "s", binding=binding)
        try:
            for tag in ("AGENT-A", "AGENT-B"):
                key, err = reg.spawn(parent_ctx=parent)
                assert not err
                assert reg.request(key, f"{tag}: work on shared.txt") == ""
            assert provider.a_done.wait(20)
            assert target.read_text(encoding="utf-8") == final
            assert len(provider.rejections) == rejected
            if rejected:
                (msg,) = provider.rejections
                assert CHANGED in msg and f"{_ref(2, 'B')}:B" in msg
        finally:
            reg.shutdown_all()
