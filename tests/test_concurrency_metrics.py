"""동시성 계측 ``--concurrency-metrics`` — `concurrency_metrics` 모듈과 부수효과 락의 ``lock`` 줄.

락 요청 하나가 끝나면 한 줄, 놓은 **뒤에** 쓴다(docs/parallel-turns/PORT_DESIGN.md F3). 시간 필드는 계측
시계(`concurrency_metrics.now_ms`)를 바꿔 끼워 본다 — 실제 시간에 기대는 단언은 없고, 겹치기는 Event 로 만든다.
관문 도우미는 `tests/test_effect_lock.py` 의 것을 쓴다.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

import agent_cli.main as M
import agent_cli.session.store as session_mod
from agent_cli import concurrency_metrics, item_ids
from agent_cli.loop import dispatch as dispatch_mod
from agent_cli.loop import llm as llm_mod
from agent_cli.loop import tool_bridge as bridge_mod
from agent_cli.providers.base import LLMResponse, TokenUsage
from agent_cli.providers.capabilities import DEFAULT_CAPABILITIES
from agent_cli.recovery import observability
from agent_cli.tools import effect_lock
from tests.binding_support import make_binding
from tests.test_effect_lock import (
    NON_WS,
    SH,
    W2,
    WSR,
    R,
    W,
    _bridge,
    _clean,
    _Holder,
    _holding,
    _HookCommand,
    _hooks,
    _queued,
    _ref,
    _until,
)
from tests.test_web_command import _option_help


def _rows(folder: Path) -> list[dict]:
    path = Path(folder) / concurrency_metrics.FILE_NAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _by_tool(folder: Path) -> dict[str, dict]:
    return {row["tool"]: row for row in _rows(folder)}


class _Clock:
    """계측 시계 대역 — 테스트가 ``now`` 로 시각(밀리초)을 정한다."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        monkeypatch.setattr(concurrency_metrics, "now_ms", lambda: self.now)


class _SpyLock:
    """덧붙이기 락 대역 — 잡으려 한 차례를 적고(잡기 전에) 진짜 락을 잡는다."""

    def __init__(self):
        self.real = threading.Lock()
        self.attempts: list[str] = []

    def __enter__(self):
        self.attempts.append(threading.current_thread().name)
        self.real.acquire()
        return self

    def __exit__(self, *exc):
        self.real.release()

    def locked(self) -> bool:
        return self.real.locked()


@pytest.fixture
def sess(tmp_path, monkeypatch):
    """작업공간 = tmp_path, 범위 conflict, 계측은 ``tmp_path/sess`` 에 (끝나면 conftest 가 둘 다 끈다)."""
    monkeypatch.chdir(tmp_path)
    effect_lock.set_scope("conflict")
    folder = tmp_path / "sess"
    concurrency_metrics.enable(folder)
    return folder


# ── 모듈 계약 ────────────────────────────────────────────


class TestModuleContract:
    def test_off_by_default_emit_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert not concurrency_metrics.is_enabled()
        concurrency_metrics.emit("lock", owner="main")
        assert list(tmp_path.iterdir()) == []

    def test_enable_then_emit_appends_one_row(self, tmp_path, monkeypatch):
        clock = _Clock(monkeypatch)
        clock.now = 1234.56789
        concurrency_metrics.enable(tmp_path / "s")  # 폴더가 아직 없어도 만든다
        assert concurrency_metrics.is_enabled()
        concurrency_metrics.emit("lock", owner="main", wait_ms=1.5)
        (row,) = _rows(tmp_path / "s")
        assert list(row) == ["event", "timestamp", "mono_ms", "owner", "wait_ms"]
        assert (row["event"], row["mono_ms"], row["owner"], row["wait_ms"]) == (
            "lock",
            1234.568,
            "main",
            1.5,
        )
        assert datetime.fromisoformat(row["timestamp"]).utcoffset().total_seconds() == 0

    def test_disable_stops_recording(self, tmp_path):
        concurrency_metrics.enable(tmp_path)
        concurrency_metrics.emit("lock")
        concurrency_metrics.disable()
        concurrency_metrics.emit("lock")
        assert not concurrency_metrics.is_enabled()
        assert len(_rows(tmp_path)) == 1

    def test_a_write_failure_is_swallowed(self, tmp_path, monkeypatch):
        def full(path, line):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(concurrency_metrics, "append_line", full)
        concurrency_metrics.enable(tmp_path)
        concurrency_metrics.emit("lock")  # 던지지 않는다
        assert _rows(tmp_path) == []

    def test_the_clock_is_monotonic_milliseconds(self, monkeypatch):
        monkeypatch.setattr(
            concurrency_metrics, "time", SimpleNamespace(monotonic=lambda: 2.5)
        )
        assert concurrency_metrics.now_ms() == 2500.0

    def test_appends_take_turns(self, tmp_path, monkeypatch):
        """한 스레드가 덧붙이는 동안 다른 스레드의 덧붙이기는 들어가지 않는다 — ``O_APPEND`` 한 번 쓰기가 원자적이지
        않은 곳(WSL 의 ``/mnt/<드라이브>``, Windows)에서 줄이 섞이거나 사라지지 않게."""
        lock = _SpyLock()
        monkeypatch.setattr(concurrency_metrics, "_append_lock", lock)
        first_in, release = threading.Event(), threading.Event()
        entered: list[tuple[str, bool]] = []

        def stub(path, line):
            entered.append((json.loads(line)["owner"], lock.locked()))
            if not first_in.is_set():
                first_in.set()
                release.wait(10)

        monkeypatch.setattr(concurrency_metrics, "append_line", stub)
        concurrency_metrics.enable(tmp_path)
        a = threading.Thread(
            target=concurrency_metrics.emit, args=("lock",), kwargs={"owner": "a"}
        )
        a.start()
        assert first_in.wait(5)
        b = threading.Thread(
            target=concurrency_metrics.emit, args=("lock",), kwargs={"owner": "b"}
        )
        b.start()
        assert _until(lambda: len(lock.attempts) == 2)  # b 가 락 앞에 섰다
        assert entered == [("a", True)]  # a 가 덧붙이는 동안 b 는 들어가지 않았다
        release.set()
        a.join(5)
        b.join(5)
        assert entered == [("a", True), ("b", True)]

    def test_metrics_off_never_takes_the_append_lock(self, tmp_path, monkeypatch):
        lock = _SpyLock()
        monkeypatch.setattr(concurrency_metrics, "_append_lock", lock)
        concurrency_metrics.emit("lock", owner="main")
        assert lock.attempts == []

    @pytest.mark.parametrize(
        "bad",
        [object(), "\ud800"],
        ids=["not-json-serialisable", "lone-surrogate"],
    )
    def test_a_field_that_cannot_be_written_is_swallowed(self, tmp_path, bad):
        concurrency_metrics.enable(tmp_path)
        concurrency_metrics.emit(
            "lock", owner=bad
        )  # TypeError·UnicodeEncodeError 를 던지지 않는다
        concurrency_metrics.emit(
            "lock", owner="main"
        )  # 다음 줄은 그대로 — 락도 풀려 있다
        assert [row["owner"] for row in _rows(tmp_path)] == ["main"]

    def test_a_circular_field_is_swallowed(self, tmp_path):
        loop: dict = {}
        loop["self"] = loop
        concurrency_metrics.enable(tmp_path)
        concurrency_metrics.emit("lock", owner=loop)  # ValueError 를 던지지 않는다
        assert _rows(tmp_path) == []


# ── 꺼져 있으면 아무것도 ─────────────────────────────────


class TestNothingWhenOff:
    def test_metrics_off_keeps_no_times_and_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        effect_lock.set_scope("conflict")
        with effect_lock.hold(W, tool="write_file", owner="main") as h:
            assert h.times is None
        res = _bridge()._invoke_regular("write_file", {"path": "o.txt", "content": "x"})
        assert res.success, res.error
        assert sorted(p.name for p in tmp_path.iterdir()) == ["o.txt"]

    def test_scope_off_has_no_gate_and_no_row(self, sess):
        effect_lock.set_scope("off")
        with effect_lock.hold(W) as h:
            assert h is None
        res = _bridge()._invoke_regular("write_file", {"path": "o.txt", "content": "x"})
        assert res.success, res.error
        assert not sess.exists()

    def test_a_non_workspace_effect_writes_no_row(self, sess):
        with effect_lock.hold(NON_WS) as h:
            assert h is None
        assert not sess.exists()


# ── 한 줄의 필드 ─────────────────────────────────────────


class TestLockRow:
    def test_an_uncontended_hold_is_one_row_written_after_release(
        self, sess, monkeypatch
    ):
        clock = _Clock(monkeypatch)
        clock.now = 100.0
        with effect_lock.hold(W, tool="write_file", owner="main"):
            clock.now = 104.5
            assert _rows(sess) == []  # 쥔 동안에는 쓰지 않는다
        (row,) = _rows(sess)
        assert row == {
            "event": "lock",
            "timestamp": row["timestamp"],
            "mono_ms": 104.5,
            "owner": "main",
            "tool": "write_file",
            "kind": "FILE_WRITE",
            "mode": "W",
            "scope": "conflict",
            "wait_ms": 0.0,
            "held_ms": 4.5,
            "released_ms": 0.0,
            "queued_on_arrival": 0,
            "blocked_by": [],
            "overlap": False,
            "outcome": "ran",
        }

    @pytest.mark.parametrize(
        ("scope", "intent", "mode"),
        [
            ("conflict", W, "W"),
            ("conflict", R, "R"),
            ("conflict", WSR, "R"),
            ("conflict", SH, "X"),
            ("workspace", R, "X"),
        ],
    )
    def test_kind_mode_and_scope(self, sess, scope, intent, mode):
        effect_lock.set_scope(scope)
        with effect_lock.hold(intent, tool="t", owner="main"):
            pass
        (row,) = _rows(sess)
        assert (row["kind"], row["mode"], row["scope"]) == (
            intent.kind.value,
            mode,
            scope,
        )

    def test_recording_does_not_extend_the_hold(self, sess, monkeypatch):
        """A 가 놓은 뒤 줄을 쓰다 멈춘 동안 A 뒤에 서 있던 B 가 들어간다 — 기록은 보유 밖이다."""
        writing, proceed = threading.Event(), threading.Event()
        real = concurrency_metrics.append_line

        def slow(path, line):
            if not writing.is_set():
                writing.set()
                proceed.wait(10)
            real(path, line)

        monkeypatch.setattr(concurrency_metrics, "append_line", slow)
        a = _holding(W, tool="a", owner="main")
        b = _queued(W, 1, tool="b", owner="agent:k1")
        a.release.set()
        assert writing.wait(5)
        assert b.entered.wait(5)
        assert effect_lock.running_count() == 1
        assert not a.done.is_set()  # A 는 아직 줄을 쓰고 있다
        proceed.set()
        assert a.done.wait(5)
        b.finish()
        assert [row["tool"] for row in _rows(sess)] == ["a", "b"]
        assert _clean()

    def test_wait_held_and_released_across_a_confirmation(self, sess, monkeypatch):
        clock = _Clock(monkeypatch)
        in_hold, in_released, back_in = (threading.Event() for _ in range(3))
        steps = [threading.Event() for _ in range(3)]

        def worker():
            with effect_lock.hold(W, tool="edit_file", owner="main"):
                in_hold.set()
                steps[0].wait(10)
                with effect_lock.released():
                    in_released.set()
                    steps[1].wait(10)
                back_in.set()
                steps[2].wait(10)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        assert in_hold.wait(5)  # 0 에 와서 바로 들어갔다
        clock.now = 5.0
        steps[0].set()
        assert in_released.wait(5)  # 5 에 내려놓았다
        other = _holding(W, tool="write_file", owner="agent:k1")  # 5 에 들어온다
        clock.now = 12.0
        steps[1].set()
        assert _until(lambda: effect_lock.queued_count() == 1)  # 12 에 다시 섰다
        clock.now = 15.0
        other.finish()  # 15 에 놓는다 — 그 펌프가 main 을 들인다
        assert back_in.wait(5)
        clock.now = 20.0
        steps[2].set()
        t.join(5)
        rows = _by_tool(sess)
        pick = ("wait_ms", "held_ms", "released_ms", "queued_on_arrival", "outcome")
        assert [rows["edit_file"][k] for k in pick] == [3.0, 10.0, 7.0, 0, "ran"]
        assert [rows["write_file"][k] for k in pick] == [0.0, 10.0, 0.0, 0, "ran"]
        assert _clean()

    def test_queued_on_arrival_and_what_blocked_it(self, sess):
        x = _holding(SH, tool="shell", owner="main")
        w1 = _queued(W, 1, tool="w1", owner="main")  # 실행 중인 셸에 막힌다
        w2 = _queued(W, 2, tool="w2", owner="main")  # 셸과 앞선 w1 에 막힌다
        r = _holding(
            R, tool="r", owner="main"
        )  # 셸 뒤에 막힌 같은 경로 쓰기를 지나간다
        wb = _queued(W2, 3, tool="wb", owner="main")  # 다른 경로 — 셸에만 막힌다
        r.finish()
        x.finish()
        assert w1.entered.wait(5) and wb.entered.wait(5)
        w1.finish()
        assert w2.entered.wait(5)
        w2.finish()
        wb.finish()
        rows = _by_tool(sess)
        got = {t: (rows[t]["queued_on_arrival"], rows[t]["blocked_by"]) for t in rows}
        assert got == {
            "shell": (0, []),
            "w1": (0, [["SHELL", "running"]]),
            "w2": (1, [["SHELL", "running"], ["FILE_WRITE", "queued"]]),
            "r": (2, []),
            "wb": (2, [["SHELL", "running"]]),
        }
        assert _clean()

    def test_a_write_blocked_by_a_running_read(self, sess):
        r = _holding(R, tool="r", owner="main")
        w = _queued(W, 1, tool="w", owner="main")
        r.finish()
        assert w.entered.wait(5)
        w.finish()
        assert _by_tool(sess)["w"]["blocked_by"] == [["FILE_READ", "running"]]

    def test_overlap_in_both_orders(self, sess):
        x1 = _holding(SH, tool="x1", owner="main")
        r1 = _holding(R, tool="r1", owner="main")  # 셸이 도는 중에 들어간 읽기
        r1.finish()
        x1.finish()
        r2 = _holding(R, tool="r2", owner="main")
        x2 = _holding(SH, tool="x2", owner="main")  # 읽기가 도는 중에 들어간 셸
        x2.finish()
        r2.finish()
        r3 = _holding(R, tool="r3", owner="main")  # 혼자 돈 읽기
        r3.finish()
        got = {t: row["overlap"] for t, row in _by_tool(sess).items()}
        assert got == {"x1": False, "r1": True, "r2": True, "x2": False, "r3": False}

    def test_a_waiter_stopped_before_admission(self, sess, monkeypatch):
        clock = _Clock(monkeypatch)
        stop = threading.Event()
        x = _holding(SH, tool="shell", owner="main")
        clock.now = 2.0
        w = _queued(W, 1, tool="write_file", owner="agent:k1", stopped=stop.is_set)
        clock.now = 9.0
        stop.set()
        assert w.done.wait(5)
        assert isinstance(w.error, effect_lock.WaitStopped)
        x.finish()
        row = _by_tool(sess)["write_file"]
        assert [row[k] for k in ("outcome", "wait_ms", "held_ms", "blocked_by")] == [
            "stopped",
            7.0,
            0.0,
            [["SHELL", "running"]],
        ]
        assert _clean()

    def test_a_request_stopped_before_queueing_writes_no_row(self, sess):
        with (
            pytest.raises(effect_lock.WaitStopped),
            effect_lock.hold(W, tool="write_file", owner="main", stopped=lambda: True),
        ):
            pass
        assert _rows(sess) == []
        assert _clean()

    def test_stopped_while_requeued_after_a_confirmation(self, sess, monkeypatch):
        clock = _Clock(monkeypatch)
        stop = threading.Event()
        in_hold, in_released, ended = (threading.Event() for _ in range(3))
        steps = [threading.Event() for _ in range(2)]

        def worker():
            with effect_lock.hold(W, tool="shell", owner="main", stopped=stop.is_set):
                in_hold.set()
                steps[0].wait(10)
                # 확인 자리(`ask_confirm`)처럼 다시 서다 멈춘 것을 받고 블록 끝까지 간다
                with (
                    contextlib.suppress(effect_lock.WaitStopped),
                    effect_lock.released(),
                ):
                    in_released.set()
                    steps[1].wait(10)
            ended.set()

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        assert in_hold.wait(5)
        clock.now = 3.0
        steps[0].set()
        assert in_released.wait(5)
        other = _holding(W, tool="write_file", owner="agent:k1")
        clock.now = 8.0
        steps[1].set()
        assert _until(lambda: effect_lock.queued_count() == 1)
        clock.now = 11.0
        stop.set()
        assert ended.wait(5)
        other.finish()
        row = _by_tool(sess)["shell"]
        pick = ("outcome", "wait_ms", "held_ms", "released_ms")
        assert [row[k] for k in pick] == ["stopped", 3.0, 3.0, 5.0]
        assert _clean()

    def test_stopped_during_a_confirmation_ends_stopped(self, sess, monkeypatch):
        """사람의 확인을 기다리는 동안 런이 멈췄다 — 다시 줄을 서지 않고(줄 서기 전 판정) 결과는 ``stopped``."""
        clock = _Clock(monkeypatch)
        stop = threading.Event()
        with effect_lock.hold(W, tool="shell", owner="main", stopped=stop.is_set):
            clock.now = 4.0
            with (
                contextlib.suppress(effect_lock.WaitStopped),
                effect_lock.released(),
            ):
                clock.now = 10.0
                stop.set()
            clock.now = 13.0
        row = _by_tool(sess)["shell"]
        pick = ("outcome", "wait_ms", "held_ms", "released_ms")
        assert [row[k] for k in pick] == ["stopped", 0.0, 4.0, 6.0]
        assert _clean()

    def test_a_wait_ended_by_another_exception(self, sess):
        calls = []

        def stopped():
            calls.append(1)
            if len(calls) > 1:  # 줄 서기 전 판정은 지나고, 기다리는 중에 난다
                raise RuntimeError("boom")
            return False

        a = _holding(W, tool="a", owner="main")
        b = _Holder(W, stopped=stopped, tool="b", owner="main")
        assert b.done.wait(5)
        assert isinstance(b.error, RuntimeError)
        a.finish()
        assert _by_tool(sess)["b"]["outcome"] == "error"
        assert _clean()


# ── 관문을 지나는 세 자리 ─────────────────────────────────


class TestCallers:
    def test_a_regular_tool_call(self, sess):
        res = _bridge()._invoke_regular("write_file", {"path": "o.txt", "content": "x"})
        assert res.success, res.error
        (row,) = _rows(sess)
        assert (row["owner"], row["tool"], row["kind"], row["mode"]) == (
            "main",
            "write_file",
            "FILE_WRITE",
            "W",
        )

    def test_an_edit_batch_is_one_row(self, sess):
        p = Path("batch.txt")
        p.write_text("a\nb\nc\nd\n", encoding="utf-8")
        edits = [
            {"op": "replace", "pos": _ref(2, "b"), "lines": ["B"]},
            {"op": "replace", "pos": _ref(4, "d"), "lines": ["D"]},
        ]
        result, _ = _bridge().dispatch_edit_batch(str(p), edits)
        assert result.success, result.error
        (row,) = _rows(sess)
        assert (row["owner"], row["tool"], row["kind"], row["mode"]) == (
            "main",
            "edit_file",
            "FILE_WRITE",
            "W",
        )

    def test_a_hook_command_row_names_the_hook(self, sess, monkeypatch):
        hook = _HookCommand(monkeypatch)
        bridge = _bridge(hooks_config=_hooks("PostToolUse", matcher="write_file"))
        res = bridge._dispatch_tool_with_hooks(
            "write_file", {"path": "o.txt", "content": "x"}
        )
        assert res.success, res.error
        assert hook.events() == ["PostToolUse"]
        got = [(r["owner"], r["tool"], r["kind"], r["mode"]) for r in _rows(sess)]
        assert got == [
            ("main", "write_file", "FILE_WRITE", "W"),
            ("main", "PostToolUse hook", "SHELL", "X"),
        ]

    def test_a_failing_metrics_write_does_not_fail_the_call(self, sess, monkeypatch):
        def full(path, line):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(concurrency_metrics, "append_line", full)
        res = _bridge()._invoke_regular("write_file", {"path": "o.txt", "content": "x"})
        assert res.success, res.error
        assert Path("o.txt").read_text(encoding="utf-8") == "x"
        assert _rows(sess) == []
        assert _clean()


# ── 주인은 루프가 넘긴 것 ─────────────────────────────────


class _WritesOnce:
    """첫 호출은 ``write_file`` 하나, 그 뒤는 ``complete`` — 호출마다 캐시 적중 토큰이 다르다(11, 22, …)."""

    def __init__(self, path: str):
        self.path = path
        self.calls = 0
        self.lock = threading.Lock()

    def call(self, messages, system, model, capabilities, **kw):
        with self.lock:
            self.calls += 1
            first = self.calls == 1
            n = self.calls
        if first:
            step = {"action": "write_file", "path": self.path, "content": "A"}
        else:
            step = {"action": "complete", "result": "written", "answers": []}
        usage = TokenUsage(
            input_tokens=100,
            output_tokens=7,
            cache_read_input_tokens=11 * n,
            cache_creation_input_tokens=3,
        )
        return LLMResponse(content=json.dumps(step), usage=usage)


@contextlib.contextmanager
def _one_agent(folder: Path):
    """실제 `AgentRegistry` 에 상주 에이전트 하나(``_WritesOnce("agent.txt")``) — ``(레지스트리, 키)``."""
    from agent_cli.context.manager import ContextManager
    from agent_cli.providers.capabilities import ModelCapabilities
    from agent_cli.subagent.agents_live import AgentRegistry

    caps = ModelCapabilities(
        context_window=32768, max_output_tokens=4096, supports_thinking=False
    )
    binding = make_binding(provider=_WritesOnce("agent.txt"), capabilities=caps)
    reg = AgentRegistry(folder, runtime={"binding": binding, "max_turns": 4})
    parent = ContextManager(folder, binding=binding)
    try:
        key, err = reg.spawn(parent_ctx=parent)
        assert not err
        assert reg.request(key, "write agent.txt") == ""
        yield reg, key
    finally:
        reg.shutdown_all()


class TestOwner:
    def test_main_and_a_resident_agent_are_told_apart_by_owner(self, sess, tmp_path):
        """실제 `AgentRegistry` 스레드의 호출과 main 의 호출 — main 의 것은 에이전트 스레드와 같은 이름의 스레드에서 돌린다."""
        out: list = []
        with _one_agent(tmp_path / "s") as (_, key):
            assert _until(lambda: len(_rows(sess)) == 1, 20)
            t = threading.Thread(
                target=lambda: out.append(
                    _bridge()._invoke_regular(
                        "write_file", {"path": "main.txt", "content": "m"}
                    )
                ),
                name=f"agent-{key}",
            )
            t.start()
            t.join(10)
        assert out[0].success, out[0].error
        assert [(r["owner"], r["tool"]) for r in _rows(sess)] == [
            (f"agent:{key}", "write_file"),
            ("main", "write_file"),
        ]

    def test_a_resident_agents_calls_keep_cache_reads_in_its_turns_jsonl(
        self, sess, tmp_path
    ):
        """REFERENCE 의 "에이전트는 ``agents/<key>/turns.jsonl``" — 호출마다 캐시 적중 토큰이 그 줄에 있다."""
        from agent_cli.session.store import AGENTS_DIR

        with _one_agent(tmp_path / "s") as (_, key):
            turns = tmp_path / "s" / AGENTS_DIR / key / "turns.jsonl"

            def rows() -> list[dict]:
                if not turns.exists():
                    return []
                text = turns.read_text(encoding="utf-8")
                return [json.loads(line) for line in text.splitlines()]

            assert _until(lambda: len(rows()) >= 2, 20)
        got = [r["cache_read_input_tokens"] for r in rows()]
        # 호출마다 한 줄, 그 호출의 값
        assert got == [11 * n for n in range(1, len(got) + 1)]
        assert not (
            tmp_path / "s" / "turns.jsonl"
        ).exists()  # main 의 기록에 섞이지 않는다


# ── CLI ────────────────────────────────────────────────


class _Script:
    """``write_file`` 한 번 뒤 ``complete`` — 호출마다 캐시 적중 토큰이 다르다(11, 22)."""

    def __init__(self):
        self.n = 0

    def call(self, messages, system, model, capabilities, **kw):
        self.n += 1
        if self.n == 1:
            step = {"action": "write_file", "path": "out.txt", "content": "x"}
        else:
            step = {"action": "complete", "result": "done", "answers": ["u-1"]}
        usage = TokenUsage(
            input_tokens=100,
            output_tokens=7,
            cache_read_input_tokens=11 * self.n,
            cache_creation_input_tokens=3,
        )
        return LLMResponse(content=json.dumps(step), usage=usage)


class _FrozenTime:
    """``time`` 모듈 대역 — ``monotonic`` 만 멈춘다(턴 기록의 ms 가 두 런에서 같게)."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def monotonic() -> float:
        return 1000.0


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 17, tzinfo=timezone.utc)


def _sessions() -> set[Path]:
    root = Path(session_mod._SESSIONS_DIR)
    return {p for p in root.iterdir() if p.is_dir()} if root.is_dir() else set()


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """세션이 cwd 에 생기므로 임시 디렉터리에서, HOME 도 임시로. 턴 기록의 시각·ms 를 멈춘다."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    for mod in (llm_mod, dispatch_mod, bridge_mod):
        monkeypatch.setattr(mod, "time", _FrozenTime())
    monkeypatch.setattr(observability, "datetime", _FrozenDatetime)
    return tmp_path


def _run(monkeypatch, *args: str) -> Path:
    """가짜 provider 로 ``run`` 한 번(락 conflict) — 새 세션 폴더. 런마다 같은 조건: 배달 id 는 1 부터(질의가 ``u-1``),
    대상 파일은 없는 채로."""
    monkeypatch.setattr(item_ids, "_last", 0)
    Path("out.txt").unlink(missing_ok=True)
    script = _Script()
    binding = make_binding(provider=script, capabilities=DEFAULT_CAPABILITIES)
    before = _sessions()
    with (
        patch("agent_cli.main._bootstrap_provider", return_value=binding),
        patch("agent_cli.main._setup_mcp", return_value=(None, {})),
    ):
        r = CliRunner().invoke(M.app, ["run", "hi", "--lock-scope", "conflict", *args])
    assert r.exit_code == 0, r.output
    assert script.n == 2  # 쓰기 한 번, 답 한 번
    assert Path("out.txt").read_text(encoding="utf-8") == "x"
    (new,) = _sessions() - before
    return new


class TestCli:
    def test_off_writes_no_file_and_on_leaves_turns_byte_identical(
        self, cli, monkeypatch
    ):
        off = _run(monkeypatch)
        assert not (off / concurrency_metrics.FILE_NAME).exists()
        on = _run(monkeypatch, "--concurrency-metrics")
        assert (on / "turns.jsonl").read_bytes() == (off / "turns.jsonl").read_bytes()
        got = [(r["event"], r["owner"], r["tool"]) for r in _rows(on)]
        assert got == [("lock", "main", "write_file")]

    def test_no_record_turns_still_means_no_turns_file(self, cli, monkeypatch):
        s = _run(monkeypatch, "--concurrency-metrics", "--no-record-turns")
        assert not (s / "turns.jsonl").exists()
        assert [r["tool"] for r in _rows(s)] == ["write_file"]

    def test_cache_read_tokens_per_call_stay_in_turns_jsonl(self, cli, monkeypatch):
        """모델 호출마다의 캐시 적중은 이미 turns.jsonl 의 줄마다 있다 — 계측은 ``llm`` 줄을 다시 쓰지 않는다."""
        s = _run(monkeypatch, "--concurrency-metrics")
        turns = [
            json.loads(line)
            for line in (s / "turns.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        fields = (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
        assert [[t[f] for f in fields] for t in turns] == [
            [100, 7, 11, 3],
            [100, 7, 22, 3],
        ]
        assert {r["event"] for r in _rows(s)} == {"lock"}

    def test_web_enables_it_in_the_session_folder(self, cli, monkeypatch):
        import agent_cli.render.web as web_render
        import agent_cli.web.server as web_server

        binding = make_binding(provider=_Script(), capabilities=DEFAULT_CAPABILITIES)

        def stop_before_serving(*a, **k):
            raise typer.Exit(7)

        monkeypatch.setattr(M, "_pick_recent_session", lambda fn: None)
        monkeypatch.setattr(M, "_bootstrap_provider", lambda *a, **k: binding)
        monkeypatch.setattr(M, "_setup_mcp", lambda *a, **k: (None, {}))
        monkeypatch.setattr(web_server, "bind_listener", lambda host, port: object())
        monkeypatch.setattr(web_render, "WebRenderer", stop_before_serving)
        r = CliRunner().invoke(
            M.app, ["web", "--no-browser", "--port", "0", "--concurrency-metrics"]
        )
        assert r.exit_code == 7, r.output
        concurrency_metrics.emit("probe")
        (session,) = _sessions()
        assert [row["event"] for row in _rows(session)] == ["probe"]


class TestOption:
    def _invoke(self, tmp_path, monkeypatch, *args):
        def boot_stops_here(*a, **k):
            raise typer.Exit(7)

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(M, "_bootstrap_provider", boot_stops_here)
        return CliRunner().invoke(M.app, list(args))

    def test_run_and_web_share_the_help(self):
        text = _option_help("run", "--concurrency-metrics")
        assert text == _option_help("web", "--concurrency-metrics")
        assert "concurrency.jsonl" in text

    @pytest.mark.parametrize("command", [["run", "hi"], ["web", "--no-browser"]])
    def test_parsed_on_run_and_web_and_off_until_a_session(
        self, tmp_path, monkeypatch, command
    ):
        for extra in ([], ["--concurrency-metrics"]):
            r = self._invoke(tmp_path, monkeypatch, *command, *extra)
            assert r.exit_code == 7, r.output  # 받아들였고 부트에서 멈췄다
            assert (
                not concurrency_metrics.is_enabled()
            )  # 세션 폴더를 알기 전에는 켜지 않는다

    @pytest.mark.parametrize("command", [["run", "hi"], ["web", "--no-browser"]])
    @pytest.mark.parametrize("misuse", ["--{}=yes", "--no-{}"])
    def test_misuse_behaves_like_other_boolean_flags(
        self, tmp_path, monkeypatch, command, misuse
    ):
        ours = self._invoke(
            tmp_path, monkeypatch, *command, misuse.format("concurrency-metrics")
        )
        theirs = self._invoke(tmp_path, monkeypatch, *command, misuse.format("verbose"))
        assert ours.exit_code == theirs.exit_code == 2
        assert not concurrency_metrics.is_enabled()
