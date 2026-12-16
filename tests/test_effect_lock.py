"""부수효과 락 (`tools/effect_lock.py`, ``--lock-scope``) — docs/parallel-turns/PORT_DESIGN.md F2·F2.2(훅 명령).

규칙: X(배타)·W(P)(경로 쓰기)·R(P)(경로 읽기). 충돌은 X–X·X–W·W(P)–W(P)·W(P)–R(P) 이고 X–R 은 충돌이 아니다.
입장은 충돌 순서(먼저 온 충돌 요청을 앞지르지 못한다) — 읽기는 같은 경로의 쓰기가 실행 중이거나 다음 차례일
때만 기다린다.

겹침은 sleep 이 아니라 Event 로 만든다. "막혔다" 는 대기열에 섰다(`queued_count`)로, "안 막혔다" 는 앞의 것이
쥔 채로 들어왔다(Event)로 판정한다 — 시간으로 짐작하지 않는다.
"""

from __future__ import annotations

import io
import json
import os
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from rich.console import Console

import agent_cli.hooks as hooks_pkg
import agent_cli.render as render_mod
from agent_cli import confirm, session_slots
from agent_cli.hooks import shell as hooks_shell
from agent_cli.hooks.context import HookContext
from agent_cli.hooks.shell import HookEntry, HookMatcher, HookResult
from agent_cli.loop.state import LoopState
from agent_cli.loop.tool_bridge import ToolBridge
from agent_cli.mcp.adapter import McpTool
from agent_cli.render.minimal import MinimalRenderer
from agent_cli.tools import TOOLS, _confine, effect_lock, shell
from agent_cli.tools.code_index import CodeIndexTool
from agent_cli.tools.effect import EffectIntent, EffectKind
from agent_cli.tools.read_file import compute_line_hash
from agent_cli.tools.result import ToolResult
from agent_cli.tools.shell import ShellTool
from agent_cli.tools.write_file import WriteFileTool
from tests.loopkit import make_config

W = EffectIntent(EffectKind.FILE_WRITE, "a.py")
W2 = EffectIntent(EffectKind.FILE_WRITE, "b.py")
R = EffectIntent(EffectKind.FILE_READ, "a.py")
R2 = EffectIntent(EffectKind.FILE_READ, "b.py")
SH = EffectIntent(EffectKind.SHELL)
UNK = EffectIntent(EffectKind.UNKNOWN_WORKSPACE_EFFECT)
WSR = EffectIntent(EffectKind.WORKSPACE_READ)
NON_WS = EffectIntent(EffectKind.NON_WORKSPACE_OR_COMPOSITE)


@pytest.fixture(autouse=True)
def _conflict(tmp_path, monkeypatch):
    """작업공간 = tmp_path, 범위 conflict (끝나면 conftest 가 off 로 되돌린다)."""
    monkeypatch.chdir(tmp_path)
    effect_lock.set_scope("conflict")


def _until(pred, limit: float = 10.0) -> bool:
    """상태가 서기를 기다린다(순서를 짐작하는 sleep 이 아니다)."""
    end = time.monotonic() + limit
    while not pred():
        if time.monotonic() > end:
            return False
        time.sleep(0.005)
    return True


class _Holder:
    """다른 스레드에서 ``hold`` 를 쥐고 ``finish`` 까지 놓지 않는다."""

    def __init__(self, intent, *, stopped=None, tool="", owner=""):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()
        self.error: BaseException | None = None
        self.handle = None
        self.t = threading.Thread(
            target=self._run, args=(intent, stopped, tool, owner), daemon=True
        )
        self.t.start()

    def _run(self, intent, stopped, tool, owner):
        try:
            with effect_lock.hold(intent, stopped=stopped, tool=tool, owner=owner) as h:
                self.handle = h
                self.entered.set()
                self.release.wait(10)
        except BaseException as e:  # 정지·예외는 테스트가 본다
            self.error = e
        finally:
            self.done.set()

    def finish(self):
        self.release.set()
        assert self.done.wait(10)


def _holding(intent, **kw) -> _Holder:
    h = _Holder(intent, **kw)
    assert h.entered.wait(5), "should have entered at once"
    return h


def _queued(intent, n: int, **kw) -> _Holder:
    """``intent`` 가 n 번째 대기자로 섰다 — 펌프는 놓기·서기에만 돌므로 앞이 놓기 전엔 들어오지 않는다."""
    h = _Holder(intent, **kw)
    assert _until(lambda: effect_lock.queued_count() == n), "should have queued"
    assert not h.entered.is_set()
    return h


def _blocks(first, second):
    a = _holding(first)
    b = _queued(second, 1)
    a.finish()
    assert b.entered.wait(5), "should enter once the first released"
    b.finish()


def _passes(first, second):
    a = _holding(first)
    b = _holding(second)
    b.finish()
    a.finish()


def _clean() -> bool:
    return effect_lock.running_count() == 0 and effect_lock.queued_count() == 0


class _Meet:
    """두 일꾼의 읽고-고쳐-쓰기에서 쓰기 직전의 만남. 쓰기는 상대가 (a) 쓰기 직전까지 왔거나 (b) 락 줄에
    섰거나 (c) 이미 썼을 때까지 기다린다 — 락이 없으면 둘 다 옛 내용을 읽은 뒤에 쓰므로 유실이 반드시 나고,
    락이 있으면 상대는 줄에 설 수밖에 없어 유실이 없다."""

    def __init__(self):
        self.cv = threading.Condition()
        self.arrived = 0
        self.departed = 0

    def _near(self) -> bool:
        return self.arrived >= 2 or self.departed > 0 or effect_lock.queued_count() > 0

    @contextmanager
    def write(self):
        with self.cv:
            self.arrived += 1
            self.cv.notify_all()
            end = time.monotonic() + 10
            while not self._near() and time.monotonic() < end:
                self.cv.wait(0.005)
        try:
            yield
        finally:
            with self.cv:
                self.departed += 1
                self.cv.notify_all()


def _bridge(**kw) -> ToolBridge:
    return ToolBridge(
        make_config(tools_list=list(TOOLS.keys()), **kw),
        LoopState(),
        ctx=None,
        provider=None,
    )


# ── 행렬 ───────────────────────────────────────────────


class TestCompatibilityMatrix:
    def test_different_paths_run_in_parallel(self):
        _passes(W, W2)

    def test_same_path_writes_serialise(self):
        _blocks(W, W)

    def test_read_and_write_on_one_path_serialise_both_ways(self):
        _blocks(W, R)
        _blocks(R, W)

    def test_reads_of_one_path_are_parallel(self):
        _passes(R, R)

    def test_read_and_write_on_different_paths_are_parallel(self):
        _passes(W, R2)

    def test_shell_takes_the_workspace_from_writes(self):
        _blocks(SH, W2)
        _blocks(W2, SH)
        _blocks(SH, SH)

    def test_a_read_never_waits_for_shell(self):
        _passes(SH, R)
        _passes(R, SH)

    def test_a_workspace_read_conflicts_with_nothing(self):
        """키 없는 읽기 — 어떤 쓰기·배타 효과·읽기와도 서로 기다리지 않는다."""
        for other in (W, R, SH, UNK, WSR):
            _passes(other, WSR)
            _passes(WSR, other)

    def test_delete_package_and_unknown_are_exclusive(self):
        for intent in (
            EffectIntent(EffectKind.FILE_DELETE, "src"),
            EffectIntent(EffectKind.PACKAGE),
            UNK,
        ):
            _blocks(intent, W2)

    def test_empty_path_falls_back_to_exclusive(self):
        _blocks(EffectIntent(EffectKind.FILE_WRITE, " "), W2)

    def test_relative_and_absolute_names_share_a_key(self, tmp_path):
        _blocks(
            EffectIntent(EffectKind.FILE_WRITE, "x.py"),
            EffectIntent(EffectKind.FILE_WRITE, str(tmp_path / "sub" / ".." / "x.py")),
        )

    def test_symlink_aliases_share_a_key(self, tmp_path):
        target = tmp_path / "target.txt"
        target.write_text("x", encoding="utf-8")
        (tmp_path / "alias.txt").symlink_to(target)
        _blocks(
            EffectIntent(EffectKind.FILE_WRITE, str(target)),
            EffectIntent(EffectKind.FILE_WRITE, "alias.txt"),
        )

    def test_new_paths_through_a_symlinked_parent_share_a_key(self, tmp_path):
        (tmp_path / "real").mkdir()
        (tmp_path / "alias").symlink_to(tmp_path / "real", target_is_directory=True)
        assert effect_lock.lock_key("real/new.txt") == effect_lock.lock_key(
            "alias/new.txt"
        )

    def test_a_hard_linked_write_takes_the_workspace(self, tmp_path):
        target = tmp_path / "target.txt"
        target.write_text("x", encoding="utf-8")
        os.link(target, tmp_path / "hard.txt")
        hard = EffectIntent(EffectKind.FILE_WRITE, "hard.txt")
        _blocks(hard, W2)  # 다른 경로의 쓰기도 막는다
        _passes(hard, EffectIntent(EffectKind.FILE_READ, "target.txt"))

    def test_cyclic_symlink_fails_closed(self, tmp_path):
        (tmp_path / "first").symlink_to(tmp_path / "second")
        (tmp_path / "second").symlink_to(tmp_path / "first")
        assert effect_lock.lock_key("first") == ""
        _blocks(EffectIntent(EffectKind.FILE_WRITE, "first"), W2)

    def test_rename_after_key_construction_is_a_toctou_boundary(self, tmp_path):
        """키는 파일시스템 트랜잭션이 아니다 — 키를 만든 뒤 이름이 바뀌면 다른 키다."""
        old, new = tmp_path / "old.txt", tmp_path / "new.txt"
        old.write_text("x", encoding="utf-8")
        before = effect_lock.lock_key(str(old))
        old.rename(new)
        assert before != effect_lock.lock_key(str(new))


class TestLockKey:
    def test_case_only_names_are_one_key(self):
        assert effect_lock.lock_key("Notes/NEW.md") == effect_lock.lock_key(
            "notes/new.md"
        )

    def test_nfc_and_nfd_names_are_one_key(self):
        nfc = unicodedata.normalize("NFC", "café.md")
        nfd = unicodedata.normalize("NFD", "café.md")
        assert nfc != nfd
        assert effect_lock.lock_key(nfc) == effect_lock.lock_key(nfd)

    def test_such_names_of_files_that_do_not_exist_yet_block_each_other(self, tmp_path):
        name = unicodedata.normalize("NFD", "Résumé.md")
        assert not (tmp_path / name).exists()
        _blocks(
            EffectIntent(EffectKind.FILE_WRITE, name),
            EffectIntent(
                EffectKind.FILE_WRITE, unicodedata.normalize("NFC", "rÉsumÉ.MD")
            ),
        )

    def test_the_key_is_the_path_the_tools_open(self, tmp_path, monkeypatch):
        """도구는 ``Path(path)`` 그대로 연다 — cwd 기준, ``~`` 를 펼치지 않는다. 키도 그렇다."""
        monkeypatch.setenv("AGENT_CLI_WORKSPACE_ROOT", str(tmp_path / "elsewhere"))
        assert effect_lock.lock_key("x.py") == effect_lock.lock_key(
            str(tmp_path / "x.py")
        )
        assert effect_lock.lock_key("~/x.py") == effect_lock.lock_key(
            str(tmp_path / "~" / "x.py")
        )

    def test_unresolvable_path_has_no_key(self):
        assert effect_lock.lock_key("a\0b") == ""


# ── 입장 ───────────────────────────────────────────────


class TestAdmission:
    def test_an_unrelated_write_passes_a_blocked_one(self):
        a = _holding(W)
        b = _queued(W, 1)
        c = _holding(W2)  # W(P) 가 실행 중이고 W(P) 가 기다려도 W(Q) 는 바로
        c.finish()
        a.finish()
        assert b.entered.wait(5)
        b.finish()

    def test_a_later_write_cannot_pass_a_waiting_shell(self):
        order: list[str] = []
        a = _holding(W)
        x = _queued(SH, 1)
        c = _queued(W2, 2)  # X 가 기다리면 뒤에 온 W 는 앞지르지 못한다
        a.finish()
        assert x.entered.wait(5)
        order.append("shell")
        assert not c.entered.is_set()
        x.finish()
        assert c.entered.wait(5)
        order.append("other-file")
        c.finish()
        assert order == ["shell", "other-file"]

    def test_a_stream_of_reads_cannot_starve_a_write(self):
        r1 = _holding(R)
        w = _queued(W, 1)
        r2 = _queued(R, 2)  # 읽기만 기다리는 쓰기(다음 차례) 뒤에 선다
        r1.finish()
        assert w.entered.wait(5)
        assert not r2.entered.is_set()
        w.finish()
        assert r2.entered.wait(5)
        r2.finish()

    def test_a_read_passes_a_write_held_up_by_shell(self):
        """X 가 돌고 W(P) 가 그 뒤에 섰을 때 R(P) 는 바로 들어간다 — 읽기는 셸을 기다리지 않는다."""
        x = _holding(SH, tool="shell", owner="main")
        w = _queued(W, 1)
        r = _holding(R)
        x.finish()
        # X 가 끝나도 W(P) 는 돌고 있는 읽기가 끝나야 들어간다. 그 사이 온 R(P) 는 W(P) 뒤에 선다.
        assert not w.entered.is_set()
        r2 = _queued(R, 2)
        r.finish()
        assert r.handle.overlap == "`shell` (main)"
        assert w.entered.wait(5)
        assert not r2.entered.is_set()
        w.finish()
        assert r2.entered.wait(5)
        r2.finish()
        assert r2.handle.overlap == ""

    def test_a_read_waits_for_a_running_write_and_for_the_next_one(self):
        w1 = _holding(W)
        w2 = _queued(W, 1)
        r = _queued(R, 2)
        w1.finish()
        assert w2.entered.wait(5)  # 도착 순서 — 쓰기가 먼저
        assert not r.entered.is_set()
        w2.finish()
        assert r.entered.wait(5)
        r.finish()

    def test_a_read_passes_a_write_queued_behind_a_waiting_shell(self):
        q = _holding(W2)
        x = _queued(SH, 1)
        w = _queued(W, 2)
        r = _holding(R)  # 도는 X 가 없다 — 표시도 없다
        r.finish()
        assert r.handle.overlap == ""
        q.finish()
        assert x.entered.wait(5)
        x.finish()
        assert w.entered.wait(5)
        w.finish()
        assert _clean()


class TestWorkspaceReadAdmission:
    def test_it_passes_writes_queued_on_a_path(self):
        w = _holding(W)
        q = _queued(W, 1)
        r = _holding(WSR)  # 막힌 쓰기도, 돌고 있는 쓰기도 기다리지 않는다
        r.finish()
        w.finish()
        assert q.entered.wait(5)
        q.finish()

    def test_it_passes_a_waiting_shell(self):
        w = _holding(W)
        x = _queued(SH, 1)
        r = _holding(WSR)
        r.finish()
        w.finish()
        assert x.entered.wait(5)
        x.finish()
        assert _clean()


class TestReadOverlap:
    def test_a_shell_admitted_during_a_read_marks_that_read(self):
        r = _holding(R)
        x = _holding(SH, tool="shell", owner="agent:k1")
        x.finish()
        r.finish()
        assert r.handle.overlap == "`shell` (agent:k1)"

    def test_the_first_overlap_wins(self):
        x1 = _holding(SH, tool="shell", owner="first")
        r = _holding(R)
        x1.finish()
        x2 = _holding(SH, tool="shell", owner="second")
        x2.finish()
        r.finish()
        assert r.handle.overlap == "`shell` (first)"

    def test_a_workspace_read_is_marked_like_a_path_read(self):
        x = _holding(SH, tool="shell", owner="main")
        r = _holding(WSR)
        r.finish()
        x.finish()
        assert r.handle.overlap == "`shell` (main)"
        r2 = _holding(WSR)
        x2 = _holding(SH, tool="shell", owner="agent:k1")
        x2.finish()
        r2.finish()
        assert r2.handle.overlap == "`shell` (agent:k1)"

    def test_a_workspace_read_beside_a_path_write_has_no_overlap(self):
        w = _holding(W)
        r = _holding(WSR)
        r.finish()
        w.finish()
        assert r.handle.overlap == ""

    def test_a_read_alone_has_no_overlap(self):
        with effect_lock.hold(R) as h:
            pass
        assert h.overlap == ""

    def test_the_note_is_one_line(self):
        note = effect_lock.overlap_note("`shell` (main)")
        assert note == (
            "[Read while `shell` (main) was running — the file may have been "
            "changing; read it again if that matters.]"
        )

    def test_a_workspace_read_has_its_own_wording(self):
        assert effect_lock.overlap_note("`shell` (main)", files=True) == (
            "[Read while `shell` (main) was running — files may have been "
            "changing; run it again if that matters.]"
        )
        x = _holding(SH, tool="shell", owner="main")
        path_read, ws_read = _holding(R), _holding(WSR)
        path_read.finish()
        ws_read.finish()
        x.finish()
        assert path_read.handle.note == effect_lock.overlap_note("`shell` (main)")
        assert ws_read.handle.note == effect_lock.overlap_note(
            "`shell` (main)", files=True
        )

    def test_no_overlap_no_note(self):
        with effect_lock.hold(WSR) as h:
            pass
        assert h.note == ""


# ── 범위 ───────────────────────────────────────────────


class TestScopes:
    def test_scopes_and_unknown_value(self):
        assert effect_lock.SCOPES == ("off", "conflict", "workspace")
        with pytest.raises(ValueError, match="unknown lock scope 'bogus'"):
            effect_lock.set_scope("bogus")
        assert effect_lock.get_scope() == "conflict"

    def test_off_does_not_lock_and_creates_nothing(self):
        effect_lock.set_scope("off")
        with effect_lock.released():
            pass
        with effect_lock.hold(W) as h:
            assert h is None
            with effect_lock.hold(W) as inner:  # 겹쳐도 아무 일 없다
                assert inner is None
                assert _clean()

    def test_workspace_serialises_every_gated_effect(self):
        effect_lock.set_scope("workspace")
        _blocks(W, W2)
        _blocks(R, R2)
        _blocks(SH, R)
        _blocks(WSR, W2)
        _blocks(W2, WSR)

    def test_unknown_workspace_effect_fails_closed(self):
        _blocks(UNK, UNK)

    def test_explicit_non_workspace_effect_does_not_lock(self):
        x = _holding(SH)
        with effect_lock.hold(NON_WS) as h:
            assert h is None
        x.finish()


# ── 정지·정리 ──────────────────────────────────────────


class TestStopWhileWaiting:
    def test_a_stopped_waiter_leaves_and_a_later_one_proceeds(self):
        stop = threading.Event()
        a = _holding(W)
        x = _queued(SH, 1, stopped=stop.is_set)
        c = _queued(W2, 2)  # 기다리는 X 뒤
        stop.set()
        assert x.done.wait(5)
        assert isinstance(x.error, effect_lock.WaitStopped) and not x.entered.is_set()
        assert c.entered.wait(
            5
        )  # X 가 빠지자 펌프가 W(Q) 를 들였다 — W(P) 는 아직 돈다
        c.finish()
        a.finish()
        assert _clean()

    def test_a_stop_seen_right_after_admission_withdraws_from_running(self):
        a = _holding(W)

        def stopped():
            # 참이 되는 것은 a 가 놓고 b 가 들어간(대기열 0·실행 1) 뒤뿐 — 들어간 직후의 판정이 본다
            return (
                a.release.is_set()
                and effect_lock.queued_count() == 0
                and effect_lock.running_count() == 1
            )

        b = _queued(W, 1, stopped=stopped)
        a.finish()
        assert b.done.wait(5)
        assert isinstance(b.error, effect_lock.WaitStopped) and not b.entered.is_set()
        assert _clean()
        _passes(W, W2)

    def test_a_stop_before_the_holder_releases_never_runs_the_call(self):
        """정지가 서고 나서 앞의 것이 놓아도(들어가는 폴링 구간과 겹쳐도) 그 호출은 실행되지 않는다."""
        bridge = _bridge()
        a = _holding(SH)
        t, out = _in_thread(
            bridge._dispatch_tool_with_hooks,
            "write_file",
            {"path": "late.txt", "content": "x"},
        )
        assert _until(lambda: effect_lock.queued_count() == 1)
        bridge.state.stop_event.set()
        a.finish()
        t.join(5)
        assert out[0].stopped and not out[0].success
        assert not Path("late.txt").exists()
        assert _clean()

    def test_released_does_not_requeue_a_stopped_run(self):
        """확인을 기다리는 사이 런이 멈췄으면 다시 줄을 서지 않는다 — 줄 서기 전에 정지를 본다."""
        stop = threading.Event()
        seen: list[int] = []

        def stopped():
            seen.append(effect_lock.queued_count())
            return stop.is_set()

        with (
            pytest.raises(effect_lock.WaitStopped),
            effect_lock.hold(W, stopped=stopped),
            effect_lock.released(),
        ):
            other = _holding(W)  # 다시 서면 이 뒤에서 기다려야 할 자리
            stop.set()
        assert seen == [0, 0, 0]  # 줄 서기 전·들어간 직후(hold), 줄 서기 전(released)
        assert not other.done.is_set()
        other.finish()
        assert _clean()

    def test_an_exception_while_waiting_leaves_no_waiter(self):
        calls = []

        def stopped():
            calls.append(1)
            if len(calls) > 1:  # 줄 서기 전 판정은 지나고, 기다리는 중에 난다
                raise KeyboardInterrupt
            return False

        a = _holding(W)
        b = _Holder(W, stopped=stopped)
        assert b.done.wait(5)
        assert isinstance(b.error, KeyboardInterrupt)
        assert effect_lock.queued_count() == 0
        c = _queued(W, 1)
        a.finish()
        assert c.entered.wait(5)
        c.finish()
        assert _clean()


class TestReleaseAndCleanup:
    def test_an_exception_in_the_block_still_releases(self):
        with pytest.raises(RuntimeError, match="boom"), effect_lock.hold(W):
            raise RuntimeError("boom")
        assert _clean()
        _passes(W, W2)

    def test_state_is_observable_and_cleaned_up(self):
        with effect_lock.hold(W):
            assert effect_lock.running_count() == 1
        assert _clean()

    def test_a_nested_hold_in_one_thread_raises(self):
        with effect_lock.hold(W):
            with (
                pytest.raises(RuntimeError, match="already holds"),
                effect_lock.hold(W2),
            ):
                pass  # pragma: no cover
            assert effect_lock.running_count() == 1
        assert _clean()

    def test_released_without_a_hold_does_nothing(self):
        with effect_lock.released():
            assert _clean()

    def test_released_lets_others_in_and_requeues(self):
        with effect_lock.hold(W):
            with effect_lock.released():
                other = _holding(W)  # 같은 경로의 쓰기가 들어온다
                # 블록이 끝나면 큐 끝에 다시 선다 — 선 것을 본 뒤에 other 를 놓는다
                waiter = threading.Thread(
                    target=lambda: (
                        _until(lambda: effect_lock.queued_count() == 1)
                        and other.finish()
                    )
                )
                waiter.start()
            assert other.done.is_set() and effect_lock.running_count() == 1
        waiter.join(5)
        assert _clean()

    def test_an_exception_in_released_does_not_requeue(self):
        with (
            pytest.raises(RuntimeError, match="boom"),
            effect_lock.hold(W),
            effect_lock.released(),
        ):
            raise RuntimeError("boom")
        assert _clean()


class TestAblationLostUpdate:
    """두 일꾼의 읽고-고쳐-쓰기. 락이 없으면 하나가 사라지고(대조군), conflict 에서는 0 건."""

    def _run(self, tmp_path, scope) -> int:
        effect_lock.set_scope(scope)
        target = tmp_path / "counter.txt"
        target.write_text("0", encoding="utf-8")
        intent = EffectIntent(EffectKind.FILE_WRITE, str(target))
        meet = _Meet()

        def bump():
            with effect_lock.hold(intent):
                n = int(target.read_text(encoding="utf-8"))
                with meet.write():
                    target.write_text(str(n + 1), encoding="utf-8")

        ts = [threading.Thread(target=bump) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(15)
        return int(target.read_text(encoding="utf-8"))

    def test_conflict_scope_loses_nothing(self, tmp_path):
        assert self._run(tmp_path, "conflict") == 2

    def test_off_scope_loses_an_update(self, tmp_path):
        assert self._run(tmp_path, "off") == 1

    def test_many_writers_never_overlap(self, tmp_path):
        target = tmp_path / "n.txt"
        target.write_text("0", encoding="utf-8")
        intent = EffectIntent(EffectKind.FILE_WRITE, "n.txt")
        live = peak = 0
        guard = threading.Lock()

        def bump():
            nonlocal live, peak
            for _ in range(10):
                with effect_lock.hold(intent):
                    with guard:
                        live += 1
                        peak = max(peak, live)
                    n = int(target.read_text(encoding="utf-8"))
                    target.write_text(str(n + 1), encoding="utf-8")
                    with guard:
                        live -= 1

        ts = [threading.Thread(target=bump) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(15)
        assert peak == 1 and target.read_text(encoding="utf-8") == "60"


class TestNoDeadlockWithNestedTools:
    """합성 도구가 락을 잡으면 자식 잎 호출(다른 스레드)과 교착한다 — 합성 도구는 관문을 지나지 않는다."""

    def test_composite_tools_declare_no_orderable_effect(self):
        for name in ("agent", "run_skill", "ask", "complete", "message", "wait"):
            intent = TOOLS[name].effect_intent({})
            assert intent.kind is EffectKind.NON_WORKSPACE_OR_COMPOSITE, name

    def test_a_child_leaf_call_proceeds_under_a_composite_parent(self):
        parent = TOOLS["agent"].effect_intent({"mode": "run", "task": "x"})
        with effect_lock.hold(parent) as h:
            assert h is None
            child = _holding(SH)
            child.finish()


class TestCooperativeProcessBoundary:
    def test_detached_work_outlives_the_shell_gate(self):
        """관문은 전경 호출을 덮을 뿐, 그 호출이 떼어 낸 일(백그라운드 프로세스)은 덮지 않는다."""
        go = threading.Event()
        done = threading.Event()
        with effect_lock.hold(SH):
            t = threading.Thread(target=lambda: go.wait(5) and done.set())
            t.start()
        assert _clean()
        go.set()
        t.join(5)
        assert done.is_set()


# ── 브리지 배선 ─────────────────────────────────────────


class _BlockingShell:
    """``ShellTool._run`` 대역 — 들어왔다고 알리고 풀어 줄 때까지 돈다."""

    def __init__(self, monkeypatch):
        self.entered = threading.Event()
        self.release = threading.Event()

        def run(tool, args, *, ctx=None):
            self.entered.set()
            self.release.wait(10)
            return ToolResult(True, output="shell done")

        monkeypatch.setattr(ShellTool, "_run", run)


def _in_thread(fn, *args):
    out: list = []
    t = threading.Thread(target=lambda: out.append(fn(*args)), daemon=True)
    t.start()
    return t, out


class TestLoopIntegration:
    def test_write_file_takes_a_scoped_write(self, tmp_path, monkeypatch):
        seen = []
        real = effect_lock.hold

        def spy(intent, **kw):
            seen.append((intent, f"`{kw['tool']}` ({kw['owner']})"))
            return real(intent, **kw)

        monkeypatch.setattr(effect_lock, "hold", spy)
        res = _bridge()._invoke_regular(
            "write_file", {"path": "out.txt", "content": "hi"}
        )
        assert res.success, res.error
        assert seen == [
            (EffectIntent(EffectKind.FILE_WRITE, "out.txt"), "`write_file` (main)")
        ]
        assert _clean()

    def test_off_computes_no_intent_and_creates_no_state(self, monkeypatch):
        effect_lock.set_scope("off")
        calls = []
        monkeypatch.setattr(
            WriteFileTool, "effect_intent", lambda self, a: calls.append(a)
        )
        monkeypatch.setattr(effect_lock, "hold", lambda *a, **k: calls.append(a))
        res = _bridge()._dispatch_tool_with_hooks(
            "write_file", {"path": "out.txt", "content": "hi"}
        )
        assert res.success and calls == [] and _clean()
        assert Path("out.txt").read_text(encoding="utf-8") == "hi"

    def test_composite_tool_bypasses_the_gated_path(self, monkeypatch):
        bridge = _bridge()
        routed = []
        monkeypatch.setattr(
            bridge,
            "_invoke_agent",
            lambda ti: routed.append("agent") or ToolResult(True, output="ok"),
        )
        monkeypatch.setattr(
            bridge,
            "_invoke_regular",
            lambda name, ti: routed.append(name) or ToolResult(True, output=""),
        )
        bridge._dispatch_tool_with_hooks("agent", {"mode": "run", "task": "x"})
        bridge._dispatch_tool_with_hooks("shell", {"command": "true"})
        assert routed == ["agent", "shell"]

    def test_an_mcp_call_is_exclusive(self, monkeypatch):
        manager = MagicMock()
        manager.call_tool.return_value = None
        tool = McpTool(manager, "github", "search", "Search", {})
        monkeypatch.setitem(TOOLS, tool.name, tool)
        a = _holding(W2)  # 다른 경로의 쓰기가 돌고 있다
        t, out = _in_thread(_bridge()._invoke_regular, tool.name, {"query": "x"})
        assert _until(lambda: effect_lock.queued_count() == 1)
        manager.call_tool.assert_not_called()
        a.finish()
        t.join(5)
        assert out[0].success and out[0].output == "(no output)"
        manager.call_tool.assert_called_once()

    def test_a_read_during_shell_ends_at_once_with_the_note(self, monkeypatch):
        Path("a.txt").write_text("one\n", encoding="utf-8")
        sh = _BlockingShell(monkeypatch)
        t, out = _in_thread(
            _bridge()._dispatch_tool_with_hooks, "shell", {"command": "make"}
        )
        assert sh.entered.wait(5)
        res = _bridge()._dispatch_tool_with_hooks("read_file", {"path": "a.txt"})
        assert res.success
        assert res.output.endswith("\n" + effect_lock.overlap_note("`shell` (main)"))
        sh.release.set()
        t.join(5)
        assert out[0].output == "shell done"  # 셸 결과에는 표시가 없다

    def _stub_index(self, monkeypatch) -> list:
        ran: list = []

        def run(tool, args, *, ctx=None):
            ran.append(args)
            return ToolResult(True, output="index result")

        monkeypatch.setattr(CodeIndexTool, "_run", run)
        return ran

    def test_code_index_enters_beside_a_running_path_write(self, monkeypatch):
        ran = self._stub_index(monkeypatch)
        w = _holding(EffectIntent(EffectKind.FILE_WRITE, "a.py"))
        res = _bridge()._dispatch_tool_with_hooks(
            "code_index", {"mode": "list", "path": "a.py"}
        )
        assert res.success and res.output == "index result"  # 표시 없음
        assert len(ran) == 1 and effect_lock.running_count() == 1
        w.finish()
        assert _clean()

    def test_code_index_does_not_wait_for_shell_and_carries_the_note(self, monkeypatch):
        self._stub_index(monkeypatch)
        sh = _BlockingShell(monkeypatch)
        t, out = _in_thread(
            _bridge()._dispatch_tool_with_hooks, "shell", {"command": "make"}
        )
        assert sh.entered.wait(5)
        res = _bridge()._dispatch_tool_with_hooks(
            "code_index", {"mode": "lookup", "name": "f"}
        )
        assert res.success
        assert res.output == (
            "index result\n" + effect_lock.overlap_note("`shell` (main)", files=True)
        )
        assert "files may have been changing; run it again" in res.output
        sh.release.set()
        t.join(5)
        assert out[0].output == "shell done"

    def test_code_index_is_exclusive_under_workspace(self, monkeypatch):
        effect_lock.set_scope("workspace")
        ran = self._stub_index(monkeypatch)
        w = _holding(EffectIntent(EffectKind.FILE_WRITE, "b.py"))
        t, out = _in_thread(
            _bridge()._dispatch_tool_with_hooks,
            "code_index",
            {"mode": "lookup", "name": "f"},
        )
        assert _until(lambda: effect_lock.queued_count() == 1)
        assert ran == []
        w.finish()
        t.join(5)
        assert out[0].success and out[0].output == "index result"
        assert len(ran) == 1 and _clean()

    def test_a_read_alone_carries_no_note(self):
        Path("a.txt").write_text("one\n", encoding="utf-8")
        res = _bridge()._dispatch_tool_with_hooks("read_file", {"path": "a.txt"})
        assert res.success and "[Read while" not in res.output

    def test_a_failed_read_carries_the_note_in_its_error(self, monkeypatch):
        sh = _BlockingShell(monkeypatch)
        t, _ = _in_thread(
            _bridge()._dispatch_tool_with_hooks, "shell", {"command": "x"}
        )
        assert sh.entered.wait(5)
        res = _bridge()._dispatch_tool_with_hooks("read_file", {"path": "missing.txt"})
        sh.release.set()
        t.join(5)
        assert not res.success
        assert res.error.endswith(effect_lock.overlap_note("`shell` (main)"))

    def test_a_read_during_a_same_path_write_sees_the_written_content(self):
        Path("a.txt").write_text("before\n", encoding="utf-8")
        w = _holding(EffectIntent(EffectKind.FILE_WRITE, "a.txt"))
        t, out = _in_thread(
            _bridge()._dispatch_tool_with_hooks, "read_file", {"path": "a.txt"}
        )
        assert _until(lambda: effect_lock.queued_count() == 1)
        Path("a.txt").write_text("after\n", encoding="utf-8")
        w.finish()
        t.join(5)
        assert "after" in out[0].output and "before" not in out[0].output
        assert "[Read while" not in out[0].output

    def test_a_waiting_call_stopped_does_not_run(self):
        bridge = _bridge()
        a = _holding(SH)
        t, out = _in_thread(
            bridge._dispatch_tool_with_hooks,
            "write_file",
            {"path": "never.txt", "content": "x"},
        )
        assert _until(lambda: effect_lock.queued_count() == 1)
        bridge.state.stop_event.set()
        t.join(5)
        res = out[0]
        assert (res.success, res.stopped, res.error) == (
            False,
            True,
            (
                "This run was stopped while this call was waiting for the workspace "
                "lock — it did not run."
            ),
        )
        assert not Path("never.txt").exists()
        # `PRE_HOOK_STOPPED` 와 같은 계약 — 실행되지 않은 호출은 기록하지 않는다
        assert bridge.recent_tool_history == [] and bridge.turn_calls == []
        a.finish()
        assert _clean()


def _ref(n: int, line: str) -> str:
    return f"{n}#{compute_line_hash(n, line)}"


class TestEditBatchPath:
    """같은 파일 묶음은 ``_invoke_regular`` 를 지나지 않는다 — 물리 적용 한 번을 따로 감싼다."""

    LINES = ("a", "b", "c", "d")

    def _edits(self):
        return [
            {"op": "replace", "pos": _ref(2, "b"), "lines": ["B"]},
            {"op": "replace", "pos": _ref(4, "d"), "lines": ["D"]},
        ]

    def _file(self):
        p = Path("batch.txt")
        p.write_text("\n".join(self.LINES) + "\n", encoding="utf-8")
        return p

    def test_the_batch_takes_the_single_edits_write(self, monkeypatch):
        p = self._file()
        seen = []
        real = effect_lock.hold

        def spy(intent, **kw):
            seen.append((intent, f"`{kw['tool']}` ({kw['owner']})"))
            return real(intent, **kw)

        monkeypatch.setattr(effect_lock, "hold", spy)
        result, _ = _bridge().dispatch_edit_batch(str(p), self._edits())
        assert result.success, result.error
        single = TOOLS["edit_file"].effect_intent({"path": str(p)})
        assert seen == [(single, "`edit_file` (main)")]

    def test_a_batch_waits_for_a_single_edit_on_the_same_file(self):
        p = self._file()
        a = _holding(TOOLS["edit_file"].effect_intent({"path": "batch.txt"}))
        t, out = _in_thread(
            _bridge().dispatch_edit_batch, str(p.resolve()), self._edits()
        )
        assert _until(lambda: effect_lock.queued_count() == 1)
        a.finish()
        t.join(5)
        assert out[0][0].success
        assert p.read_text(encoding="utf-8").splitlines() == ["a", "B", "c", "D"]

    def test_a_stopped_batch_applies_nothing_and_records_nothing(self):
        p = self._file()
        bridge = _bridge()
        a = _holding(SH)
        t, out = _in_thread(bridge.dispatch_edit_batch, str(p), self._edits())
        assert _until(lambda: effect_lock.queued_count() == 1)
        bridge.state.stop_event.set()
        t.join(5)
        result, parts = out[0]
        assert result.stopped and result.error == effect_lock.STOPPED_WHILE_WAITING
        assert (
            parts == [{"success": False, "content": result.error, "stopped": True}] * 2
        )
        assert p.read_text(encoding="utf-8").splitlines() == list(self.LINES)
        # 블록된 묶음과 같은 계약 — 실행 기록·이력 없음
        assert bridge.recent_tool_history == [] and bridge.turn_calls == []
        a.finish()


# ── 훅 명령 (F2.2) ─────────────────────────────────────


class _HookCommand:
    """``hooks.shell._execute_hook_command`` 대역 — 실제 프로세스 없이 돈 명령의 입력을 적는다. ``block`` 이면
    들어왔다고 알리고 풀어 줄 때까지 선다(쥔 것을 쥔 채로). ``held`` 는 돌 때마다 본 실행 중인 보유 수다."""

    def __init__(self, monkeypatch, *, block=False, result=None):
        self.ran: list[dict] = []
        self.held: list[int] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        if not block:
            self.release.set()

        def run(hook, stdin_data, stopped=None):
            self.ran.append(json.loads(stdin_data))
            self.held.append(effect_lock.running_count())
            self.entered.set()
            self.release.wait(10)
            return result or HookResult(allowed=True)

        monkeypatch.setattr(hooks_shell, "_execute_hook_command", run)

    def events(self) -> list[str]:
        return [r["hook_event_name"] for r in self.ran]


class _Runner:
    """Python 훅 층 대역 — 사건을 적고 PostToolUse 가 받은 결과를 쥔다. ``hold_post`` 면 PostToolUse 에서(도구가
    락을 놓은 뒤, 훅 명령보다 앞) 풀어 줄 때까지 선다."""

    def __init__(self, *, hold_post=False):
        self.events: list[str] = []
        self.post_result = None
        self.at_post = threading.Event()
        self.go = threading.Event()
        if not hold_post:
            self.go.set()

    def fire(self, event, **kw):
        self.events.append(event)
        if event == "PostToolUse":
            self.post_result = kw.get("tool_result")
            self.at_post.set()
            self.go.wait(10)
        return HookContext(event=event, tool_name=kw.get("tool_name"))


def _hooks(*events: str, matcher: str = "") -> dict:
    """사건마다 명령 하나(``fmt``)를 건 설정 — ``matcher`` 는 도구 이름 정규식."""
    return {e: [HookMatcher(matcher, [HookEntry("fmt")])] for e in events}


def _spy_holds(monkeypatch) -> list:
    """``effect_lock.hold`` 를 부른 차례대로 ``(인텐트, 이름표)``."""
    seen: list = []
    real = effect_lock.hold

    def spy(intent, **kw):
        seen.append((intent, f"`{kw['tool']}` ({kw['owner']})"))
        return real(intent, **kw)

    monkeypatch.setattr(effect_lock, "hold", spy)
    return seen


def _stop_while_queued(bridge, fn, *args):
    """``fn`` 을 다른 스레드에서 — 셸이 쥔 관문 뒤에 선 뒤 런을 멈추고 결과를 돌려준다."""
    sh = _holding(SH)
    t, out = _in_thread(fn, *args)
    assert _until(lambda: effect_lock.queued_count() == 1)
    bridge.state.stop_event.set()
    t.join(5)
    sh.finish()
    assert _clean()
    return out[0]


class TestHookCommands:
    """설정 파일의 훅 명령은 락을 켜면 맞는 명령이 있을 때만 셸과 같은 배타로 돈다 — 도구의 보유와 겹치지 않는다."""

    @staticmethod
    def _write() -> dict:
        return {"path": "a.txt", "content": "A"}

    @pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
    def test_a_write_waits_for_a_running_hook_command(self, monkeypatch, event):
        hook = _HookCommand(monkeypatch, block=True)
        bridge = _bridge(hooks_config=_hooks(event, matcher="write_file"))
        t, out = _in_thread(
            bridge._dispatch_tool_with_hooks, "write_file", self._write()
        )
        assert hook.entered.wait(5)
        # Pre 는 도구 앞, Post 는 도구가 놓은 뒤 — 지금 쥔 것은 훅 명령의 보유 하나다
        assert Path("a.txt").exists() == (event == "PostToolUse")
        assert effect_lock.running_count() == 1
        t2, out2 = _in_thread(
            _bridge()._dispatch_tool_with_hooks,
            "write_file",
            {"path": "b.txt", "content": "B"},
        )
        assert _until(lambda: effect_lock.queued_count() == 1)
        assert not Path("b.txt").exists()
        hook.release.set()
        t.join(5)
        t2.join(5)
        assert out[0].success and out2[0].success
        assert Path("a.txt").read_text(encoding="utf-8") == "A"
        assert Path("b.txt").read_text(encoding="utf-8") == "B"
        assert hook.events() == [event] and _clean()

    @pytest.mark.parametrize(
        ("tool", "args", "own"),
        [
            (
                "write_file",
                {"path": "out.txt", "content": "x"},
                EffectIntent(EffectKind.FILE_WRITE, "out.txt"),
            ),
            ("shell", {"command": "make"}, SH),
        ],
    )
    def test_no_command_to_run_never_enters_the_gate(
        self, monkeypatch, tool, args, own
    ):
        hook = _HookCommand(monkeypatch)
        monkeypatch.setattr(
            ShellTool, "_run", lambda t, a, *, ctx=None: ToolResult(True, output="ok")
        )
        seen = _spy_holds(monkeypatch)
        config = {
            # 다른 도구의 명령, 그리고 맞지만 명령이 없는 matcher — 돌 명령이 없다
            "PreToolUse": [HookMatcher("^other$", [HookEntry("x")]), HookMatcher("")],
            "PostToolUse": [HookMatcher("^other$", [HookEntry("x")])],
        }
        res = _bridge(hooks_config=config)._dispatch_tool_with_hooks(tool, args)
        assert res.success, res.error
        assert hook.ran == []
        assert seen == [(own, f"`{tool}` (main)")]  # 도구 자기의 보유뿐
        assert _clean()

    def test_off_neither_holds_nor_asks_whether_a_command_matches(self, monkeypatch):
        effect_lock.set_scope("off")
        hook = _HookCommand(monkeypatch)
        calls: list = []
        monkeypatch.setattr(effect_lock, "hold", lambda *a, **k: calls.append(a))
        monkeypatch.setattr(
            hooks_pkg, "matching_hooks", lambda *a: calls.append(a) or iter(())
        )
        bridge = _bridge(
            hooks_config=_hooks("PreToolUse", "PostToolUse", matcher="write_file")
        )
        res = bridge._dispatch_tool_with_hooks("write_file", self._write())
        assert res.success and calls == [] and _clean()
        assert hook.events() == ["PreToolUse", "PostToolUse"]  # 훅은 예전대로 돈다
        assert hook.held == [0, 0]

    def test_pre_and_post_commands_do_not_nest_with_the_call(self, monkeypatch):
        """겹쳐 잡으면 관문이 ``RuntimeError`` 다 — 셋이 차례로 따로 잡고 놓는다."""
        hook = _HookCommand(monkeypatch)
        seen = _spy_holds(monkeypatch)
        bridge = _bridge(
            hooks_config=_hooks("PreToolUse", "PostToolUse", matcher="write_file")
        )
        res = bridge._dispatch_tool_with_hooks("write_file", self._write())
        assert res.success, res.error
        assert seen == [
            (SH, "`PreToolUse hook` (main)"),
            (EffectIntent(EffectKind.FILE_WRITE, "a.txt"), "`write_file` (main)"),
            (SH, "`PostToolUse hook` (main)"),
        ]
        assert hook.held == [1, 1]  # 훅 명령은 제 보유 하나만 쥐고 돌았다
        assert _clean()

    def test_a_blocking_pre_command_holds_nothing_after_it(self, monkeypatch):
        _HookCommand(monkeypatch, result=HookResult(allowed=False, stderr="no"))
        seen = _spy_holds(monkeypatch)
        bridge = _bridge(
            hooks_config=_hooks("PreToolUse", "PostToolUse", matcher="write_file")
        )
        res = bridge._dispatch_tool_with_hooks("write_file", self._write())
        assert res.error == "Blocked by PreToolUse hook: no"
        assert [h for _, h in seen] == ["`PreToolUse hook` (main)"]
        assert not Path("a.txt").exists() and _clean()

    def test_a_pre_command_that_rewrites_the_input(self, monkeypatch):
        moved = {"path": "b.txt", "content": "B"}
        _HookCommand(monkeypatch, result=HookResult(allowed=True, updated_input=moved))
        seen = _spy_holds(monkeypatch)
        bridge = _bridge(hooks_config=_hooks("PreToolUse", matcher="write_file"))
        res = bridge._dispatch_tool_with_hooks("write_file", self._write())
        assert res.success, res.error
        assert seen == [
            (SH, "`PreToolUse hook` (main)"),
            (EffectIntent(EffectKind.FILE_WRITE, "b.txt"), "`write_file` (main)"),
        ]
        assert Path("b.txt").read_text(encoding="utf-8") == "B"
        assert not Path("a.txt").exists() and _clean()

    def test_a_failed_call_runs_its_failure_command_in_the_gate(self, monkeypatch):
        hook = _HookCommand(monkeypatch)
        seen = _spy_holds(monkeypatch)
        bridge = _bridge(hooks_config=_hooks("PostToolUseFailure", matcher="read_file"))
        res = bridge._dispatch_tool_with_hooks("read_file", {"path": "missing.txt"})
        assert not res.success
        assert seen == [
            (EffectIntent(EffectKind.FILE_READ, "missing.txt"), "`read_file` (main)"),
            (SH, "`PostToolUseFailure hook` (main)"),
        ]
        assert hook.events() == ["PostToolUseFailure"]

    def test_a_read_during_a_hook_command_names_the_hook(self, monkeypatch):
        Path("a.txt").write_text("one\n", encoding="utf-8")
        hook = _HookCommand(monkeypatch, block=True)
        writer = _bridge(
            owner="agent:k1", hooks_config=_hooks("PostToolUse", matcher="write_file")
        )
        t, out = _in_thread(
            writer._dispatch_tool_with_hooks,
            "write_file",
            {"path": "b.txt", "content": "B"},
        )
        assert hook.entered.wait(5)
        res = _bridge()._dispatch_tool_with_hooks("read_file", {"path": "a.txt"})
        assert res.success
        assert res.output.endswith(
            "\n" + effect_lock.overlap_note("`PostToolUse hook` (agent:k1)")
        )
        hook.release.set()
        t.join(5)
        assert out[0].success and "[Read while" not in out[0].output

    def test_stopped_waiting_for_a_pre_command_runs_neither_hook_nor_tool(
        self, monkeypatch
    ):
        hook = _HookCommand(monkeypatch)
        runner = _Runner()
        bridge = _bridge(
            hooks_config=_hooks("PreToolUse", "PostToolUse", matcher="write_file"),
            hook_runner=runner,
        )
        res = _stop_while_queued(
            bridge, bridge._dispatch_tool_with_hooks, "write_file", self._write()
        )
        assert (res.success, res.stopped, res.error) == (
            False,
            True,
            effect_lock.STOPPED_WHILE_WAITING,
        )
        assert hook.ran == [] and not Path("a.txt").exists()
        # `PRE_HOOK_STOPPED` 와 같은 계약 — 앞선 Python Pre 훅뿐, 실행 기록·Post 훅·이력이 없다
        assert runner.events == ["PreToolUse"]
        assert bridge.recent_tool_history == [] and bridge.turn_calls == []

    def test_stopped_waiting_for_a_pre_command_runs_no_tool_outside_the_gate(
        self, monkeypatch
    ):
        """관문을 지나지 않는 도구(``tool_help`` — 작업공간 밖)도 돌지 않는다. 그 도구는 자기 관문이 정지를 다시 잡아
        주지 않으므로, 훅 명령의 대기 정지에서 호출을 끝내는 것은 ``_run_pre_hooks`` 의 막힌 반환뿐이다."""
        from agent_cli.loop import tool_bridge

        hook = _HookCommand(monkeypatch)
        invoked: list = []

        def body(name, *a, **kw):
            invoked.append(name)
            return ToolResult(True, output="ran")

        monkeypatch.setattr(tool_bridge, "_execute_tool", body)
        intent = TOOLS["tool_help"].effect_intent({"tool": "shell"})
        assert intent.kind is EffectKind.NON_WORKSPACE_OR_COMPOSITE
        bridge = _bridge(hooks_config=_hooks("PreToolUse", matcher="tool_help"))
        res = _stop_while_queued(
            bridge, bridge._dispatch_tool_with_hooks, "tool_help", {"tool": "shell"}
        )
        assert (res.success, res.stopped, res.error) == (
            False,
            True,
            effect_lock.STOPPED_WHILE_WAITING,
        )
        assert hook.ran == [] and invoked == []
        assert bridge.recent_tool_history == [] and bridge.turn_calls == []

    def test_stopped_waiting_for_a_post_command_skips_only_the_hook(self, monkeypatch):
        hook = _HookCommand(monkeypatch)
        runner = _Runner(hold_post=True)
        bridge = _bridge(
            hooks_config=_hooks("PostToolUse", matcher="write_file"), hook_runner=runner
        )
        t, out = _in_thread(
            bridge._dispatch_tool_with_hooks, "write_file", self._write()
        )
        assert runner.at_post.wait(5)  # 도구는 돌고 놓았다 — 훅 명령 바로 앞
        assert Path("a.txt").read_text(encoding="utf-8") == "A" and _clean()
        sh = _holding(SH)
        runner.go.set()
        assert _until(lambda: effect_lock.queued_count() == 1)
        bridge.state.stop_event.set()
        t.join(5)
        sh.finish()
        res = out[0]
        assert res is runner.post_result and res.success and not res.stopped
        assert hook.ran == []
        # 뒤의 일은 그대로 — 실행 기록과 이력
        assert [c[:2] for c in bridge.turn_calls] == [["write_file", True]]
        assert [r["tool"] for r in bridge.recent_tool_history] == ["write_file"]
        assert _clean()


class TestHookCommandsInEditBatch:
    """같은 파일 묶음도 같다 — Pre 는 편집마다, Post 는 한 번, 적용의 보유와 겹치지 않는다."""

    LINES = ("a", "b", "c", "d")
    EDITED = ("a", "B", "c", "D")

    def _file(self) -> Path:
        p = Path("batch.txt")
        p.write_text("\n".join(self.LINES) + "\n", encoding="utf-8")
        return p

    def _edits(self):
        return [
            {"op": "replace", "pos": _ref(2, "b"), "lines": ["B"]},
            {"op": "replace", "pos": _ref(4, "d"), "lines": ["D"]},
        ]

    @pytest.mark.parametrize("event", ["PreToolUse", "PostToolUse"])
    def test_a_write_waits_for_a_running_hook_command(self, monkeypatch, event):
        p = self._file()
        hook = _HookCommand(monkeypatch, block=True)
        bridge = _bridge(hooks_config=_hooks(event, matcher="edit_file"))
        t, out = _in_thread(bridge.dispatch_edit_batch, str(p), self._edits())
        assert hook.entered.wait(5)
        lines = p.read_text(encoding="utf-8").splitlines()
        assert (lines == list(self.EDITED)) == (event == "PostToolUse")
        assert effect_lock.running_count() == 1
        t2, out2 = _in_thread(
            _bridge()._dispatch_tool_with_hooks,
            "write_file",
            {"path": "other.txt", "content": "x"},
        )
        assert _until(lambda: effect_lock.queued_count() == 1)
        assert not Path("other.txt").exists()
        hook.release.set()
        t.join(5)
        t2.join(5)
        assert out[0][0].success and out2[0].success
        assert p.read_text(encoding="utf-8").splitlines() == list(self.EDITED)
        assert Path("other.txt").exists()
        assert len(hook.ran) == (2 if event == "PreToolUse" else 1)
        assert _clean()

    def test_hook_commands_do_not_nest_with_the_apply(self, monkeypatch):
        p = self._file()
        hook = _HookCommand(monkeypatch)
        seen = _spy_holds(monkeypatch)
        bridge = _bridge(
            hooks_config=_hooks("PreToolUse", "PostToolUse", matcher="edit_file")
        )
        result, _ = bridge.dispatch_edit_batch(str(p), self._edits())
        assert result.success, result.error
        assert [h for _, h in seen] == [
            "`PreToolUse hook` (main)",
            "`PreToolUse hook` (main)",
            "`edit_file` (main)",
            "`PostToolUse hook` (main)",
        ]
        assert hook.held == [1, 1, 1] and _clean()

    def test_stopped_waiting_for_a_pre_command_applies_nothing(self, monkeypatch):
        p = self._file()
        hook = _HookCommand(monkeypatch)
        runner = _Runner()
        bridge = _bridge(
            hooks_config=_hooks("PreToolUse", "PostToolUse", matcher="edit_file"),
            hook_runner=runner,
        )
        result, parts = _stop_while_queued(
            bridge, bridge.dispatch_edit_batch, str(p), self._edits()
        )
        error = (
            f"{effect_lock.STOPPED_WHILE_WAITING} "
            "(batch of 2 same-file edits — none applied)"
        )
        assert (result.success, result.stopped, result.error) == (False, True, error)
        # 정지로 막힌 묶음(`PRE_HOOK_STOPPED` 와 같다) — 조각마다 정지 표시, 디스패처가 관찰을 정지로 적는다
        assert parts == [{"success": False, "content": error, "stopped": True}] * 2
        assert hook.ran == []
        assert p.read_text(encoding="utf-8").splitlines() == list(self.LINES)
        assert runner.events == ["PreToolUse"]  # 첫 편집의 Python 훅뿐
        assert bridge.recent_tool_history == [] and bridge.turn_calls == []

    def test_stopped_waiting_for_a_post_command_keeps_result_and_history(
        self, monkeypatch
    ):
        p = self._file()
        hook = _HookCommand(monkeypatch)
        runner = _Runner(hold_post=True)
        bridge = _bridge(
            hooks_config=_hooks("PostToolUse", matcher="edit_file"), hook_runner=runner
        )
        t, out = _in_thread(bridge.dispatch_edit_batch, str(p), self._edits())
        assert runner.at_post.wait(5)
        assert p.read_text(encoding="utf-8").splitlines() == list(self.EDITED)
        sh = _holding(SH)
        runner.go.set()
        assert _until(lambda: effect_lock.queued_count() == 1)
        bridge.state.stop_event.set()
        t.join(5)
        sh.finish()
        result, parts = out[0]
        assert result is runner.post_result and result.success
        assert [part["success"] for part in parts] == [True, True]
        assert hook.ran == []
        assert [c[:2] for c in bridge.turn_calls] == [["edit_file", True]]
        assert len(bridge.recent_tool_history) == 2
        assert _clean()


# ── 사람의 확인을 기다리는 동안 (D6) ──────────────────────


class _Surface(MinimalRenderer):
    def __init__(self):
        super().__init__(Console(file=io.StringIO(), width=200))
        self.opened = threading.Event()

    def can_prompt(self) -> bool:
        return True

    def open_confirms(self, confirms):
        if confirms:
            self.opened.set()


class TestConfirmReleasesTheLock:
    CMD = "rm -f nothing.txt && echo ran > marker.txt"

    @pytest.fixture(autouse=True)
    def _room(self, tmp_path, monkeypatch):
        from tests.test_agents_live import make_registry

        surface = _Surface()
        monkeypatch.setattr(render_mod, "get_renderer", lambda: surface)
        monkeypatch.setattr(_confine, "temp_targets_only", lambda c, k: False)
        monkeypatch.setattr(shell, "_session_allowlist", set())
        reg = make_registry(tmp_path / "s")
        session_slots.set_agent_registry(reg)
        self.surface, self.reg = surface, reg
        yield
        session_slots.set_agent_registry(None)
        reg.shutdown_all()

    def _ask(self):
        """위험 셸을 다른 스레드에서 — 확인이 열려 그 자리에서 기다릴 때까지."""
        bridge = _bridge()
        t, out = _in_thread(
            bridge._dispatch_tool_with_hooks, "shell", {"command": self.CMD}
        )
        assert self.surface.opened.wait(5)
        assert _clean(), "the shell call holds nothing while the person is asked"
        # 확인이 열려 있는 동안 다른 경로의 쓰기가 막히지 않는다
        res = _bridge()._dispatch_tool_with_hooks(
            "write_file", {"path": "other.txt", "content": "x"}
        )
        assert res.success
        (c,) = self.reg.open_human_confirms()
        return bridge, t, out, c

    def test_the_call_requeues_after_the_answer_and_then_runs(self):
        _, t, out, c = self._ask()
        w = _holding(EffectIntent(EffectKind.FILE_WRITE, "other.txt"))
        self.reg.answer_confirm(c.id, confirm.APPROVE, "", by="user")
        assert _until(lambda: effect_lock.queued_count() == 1)  # 다시 줄에 섰다
        assert not Path("marker.txt").exists()
        w.finish()
        t.join(10)
        assert out[0].success, out[0].error
        assert Path("marker.txt").exists()
        assert _clean()

    def test_stopped_while_requeued_the_command_does_not_run(self):
        bridge, t, out, c = self._ask()
        w = _holding(EffectIntent(EffectKind.FILE_WRITE, "other.txt"))
        self.reg.answer_confirm(c.id, confirm.APPROVE, "", by="user")
        assert _until(lambda: effect_lock.queued_count() == 1)
        bridge.state.stop_event.set()
        t.join(10)
        res = out[0]
        assert (res.success, res.stopped, res.error) == (
            False,
            True,
            confirm.stopped_while_waiting(c.id),
        )
        assert not Path("marker.txt").exists()
        assert effect_lock.queued_count() == 0
        w.finish()
        assert _clean()


# ── 실제 상주 에이전트 둘 ─────────────────────────────────


class _TwoEditors:
    """에이전트마다(첫 사용자 글의 태그로) 첫 호출은 ``edit_file`` 하나, 그 뒤는 ``complete``."""

    def __init__(self, path: Path, edits: dict[str, dict]):
        self.path, self.edits = path, edits
        self.lock = threading.Lock()
        self.done: set[str] = set()

    def call(self, messages, system, model, capabilities, **kw):
        from agent_cli.providers.base import LLMResponse

        first = next(str(m.get("content")) for m in messages if m["role"] == "user")
        tag = next(t for t in self.edits if t in first)
        with self.lock:
            fresh = tag not in self.done
            self.done.add(tag)
        if fresh:
            step = {"action": "edit_file", "path": str(self.path), **self.edits[tag]}
        else:
            step = {"action": "complete", "result": "edited", "answers": []}
        return LLMResponse(content=json.dumps(step))


class _AfterFormatterRead(_TwoEditors):
    """``_TwoEditors`` 에 차례 하나 — EDIT-FOUR 의 답은 포매터가 파일을 읽은 뒤에 낸다."""

    def __init__(self, path: Path, edits: dict[str, dict], read: threading.Event):
        super().__init__(path, edits)
        self.read = read

    def call(self, messages, system, model, capabilities, **kw):
        first = next(str(m.get("content")) for m in messages if m["role"] == "user")
        if "EDIT-FOUR" in first:
            self.read.wait(10)
        return super().call(messages, system, model, capabilities, **kw)


class TestResidentAgents:
    """상주 에이전트 둘(실제 `AgentRegistry` 스레드·실제 루프)이 같은 파일의 다른 줄을 고친다."""

    @pytest.mark.parametrize(("scope", "survivors"), [("conflict", 2), ("off", 1)])
    def test_two_resident_agents_editing_one_file(
        self, tmp_path, monkeypatch, scope, survivors
    ):
        from agent_cli.context.manager import ContextManager
        from agent_cli.providers.capabilities import ModelCapabilities
        from agent_cli.subagent.agents_live import AgentRegistry
        from agent_cli.tools import edit_file
        from tests.binding_support import make_binding

        effect_lock.set_scope(scope)
        target = tmp_path / "shared.txt"
        target.write_text("a\nb\nc\nd\n", encoding="utf-8")
        meet = _Meet()

        real_write = edit_file.write_target

        def meeting_write(path, data, **kw):
            # 쓰기 직전의 만남 — 락 off 는 바로 쓰기, conflict 는 교체지만 둘 다 이 한 자리를 지난다
            if Path(path) != target:
                return real_write(path, data, **kw)
            with meet.write():
                return real_write(path, data, **kw)

        monkeypatch.setattr(edit_file, "write_target", meeting_write)
        provider = _TwoEditors(
            target,
            {
                "EDIT-TWO": {"op": "replace", "pos": _ref(2, "b"), "lines": ["B"]},
                "EDIT-FOUR": {"op": "replace", "pos": _ref(4, "d"), "lines": ["D"]},
            },
        )
        caps = ModelCapabilities(
            context_window=32768, max_output_tokens=4096, supports_thinking=False
        )
        binding = make_binding(provider=provider, capabilities=caps)
        reg = AgentRegistry(
            tmp_path / "s", runtime={"binding": binding, "max_turns": 4}
        )
        parent = ContextManager(tmp_path / "s", binding=binding)
        try:
            for tag in provider.edits:
                key, err = reg.spawn(parent_ctx=parent)
                assert not err
                assert reg.request(key, f"{tag}: edit shared.txt") == ""
            assert _until(lambda: meet.departed == 2, 20)
            lines = target.read_text(encoding="utf-8").splitlines()
            kept = (lines[1] == "B") + (lines[3] == "D")
            assert kept == survivors, lines
        finally:
            reg.shutdown_all()

    @pytest.mark.parametrize(
        ("scope", "final"),
        [
            ("conflict", ["a", "B", "c", "D", "# formatted"]),
            ("off", ["a", "B", "c", "d", "# formatted"]),
        ],
    )
    def test_a_formatter_hook_beside_a_second_agent_on_one_file(
        self, tmp_path, monkeypatch, scope, final
    ):
        """에이전트 A 의 편집 뒤 PostToolUse 포매터(훅 명령 대역)가 파일을 읽고-고쳐-쓰는 사이에 B 가 같은 파일을
        고친다(B 의 모델은 포매터가 읽은 뒤에 답한다). conflict 는 포매터가 셸처럼 작업공간을 잡아 B 가 줄을 서고 셋 다
        남는다. off 는 포매터가 B 가 쓰기를 기다렸다가 옛 내용으로 덮는다 — 유실의 대조군."""
        from agent_cli.context.manager import ContextManager
        from agent_cli.providers.capabilities import ModelCapabilities
        from agent_cli.subagent.agents_live import AgentRegistry
        from agent_cli.tools import edit_file
        from tests.binding_support import make_binding

        effect_lock.set_scope(scope)
        target = tmp_path / "shared.txt"
        target.write_text("a\nb\nc\nd\n", encoding="utf-8")
        read, b_wrote, formatted = (threading.Event() for _ in range(3))
        post_calls: list = []
        met: list = []  # 포매터가 나아간 까닭 — (기다림이 섰는가, 그때 B 가 이미 썼는가)

        real_write = edit_file.write_target

        def noting_write(path, data, **kw):
            real_write(path, data, **kw)
            if Path(path) == target and "D" in data.splitlines():
                b_wrote.set()

        monkeypatch.setattr(edit_file, "write_target", noting_write)

        def formatter(hook, stdin_data, stopped=None):
            lines = json.loads(stdin_data)["tool_input"].get("lines")
            post_calls.append(lines)
            if lines == ["B"]:  # A 의 편집에만 일한다
                text = target.read_text(encoding="utf-8")
                read.set()
                # B 가 썼거나(락 없음) 락 줄에 섰을 때까지 — 락이 없으면 B 의 쓰기가 반드시 이 읽기와 쓰기 사이에 든다
                waited = _until(
                    lambda: b_wrote.is_set() or effect_lock.queued_count() > 0
                )
                met.append((waited, b_wrote.is_set()))
                target.write_text(text + "# formatted\n", encoding="utf-8")
                formatted.set()
            return HookResult(allowed=True)

        monkeypatch.setattr(hooks_shell, "_execute_hook_command", formatter)
        provider = _AfterFormatterRead(
            target,
            {
                "EDIT-TWO": {"op": "replace", "pos": _ref(2, "b"), "lines": ["B"]},
                "EDIT-FOUR": {"op": "replace", "pos": _ref(4, "d"), "lines": ["D"]},
            },
            read,
        )
        caps = ModelCapabilities(
            context_window=32768, max_output_tokens=4096, supports_thinking=False
        )
        binding = make_binding(provider=provider, capabilities=caps)
        reg = AgentRegistry(
            tmp_path / "s",
            runtime={
                "binding": binding,
                "max_turns": 4,
                "hooks_config": _hooks("PostToolUse", matcher="edit_file"),
            },
        )
        parent = ContextManager(tmp_path / "s", binding=binding)
        try:
            for tag in provider.edits:
                key, err = reg.spawn(parent_ctx=parent)
                assert not err
                assert reg.request(key, f"{tag}: edit shared.txt") == ""
            # 포매터가 썼고 B 의 Post 훅까지 돌았다(B 의 쓰기 뒤) — 파일은 더 바뀌지 않는다
            assert _until(lambda: formatted.is_set() and len(post_calls) == 2, 20)
            # 시한에 걸려 그냥 나아간 것이 아니다 — conflict 는 B 가 줄에 서 있었고(아직 쓰지 않았다), off 는 B 가 이미 썼다
            assert met == [(True, scope == "off")]
            assert target.read_text(encoding="utf-8").splitlines() == final
        finally:
            reg.shutdown_all()
