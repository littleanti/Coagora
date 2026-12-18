"""ContextManager 를 여러 스레드가 함께 쓸 때 — 쓰는 스레드(루프, 병렬 턴이면 여럿)와 읽는 스레드가 겹쳐도.

고정하는 계약:
  1. :meth:`ContextManager.commit_atomic` — 레코드 묶음 사이에 다른 스레드의 레코드가 끼지 못한다.
  2. 행동과 그 관찰은 한 번의 ``commit_atomic`` 으로 붙는다(``dispatch._append_observation`` 의 배선).
  3. 읽기(``get_messages``·``fork_context_to``)는 한 시점의 것만 본다 — 쓰던 줄의 반쪽, 짝 없는 행동을 보지 않는다.
  4. 락 순서: 부수효과 관문을 쥔 채, 렌더러 락을 쥔 채 ctx 락을 잡지 않는다.
  5. 직렬 경로의 history.jsonl 은 ``add`` 를 차례로 부른 것과 바이트까지 같다.

불변식과 락 순서의 설명: docs/ARCHITECTURE.md §5.4 "동시성".
"""

from __future__ import annotations

import json
import threading
from unittest.mock import MagicMock

import pytest

from agent_cli.context import manager as manager_mod
from agent_cli.context import store
from agent_cli.context.manager import ContextManager
from agent_cli.loop.dispatch import _append_observation
from agent_cli.providers.base import LLMResponse
from agent_cli.providers.capabilities import ModelCapabilities
from agent_cli.render import get_renderer, set_renderer
from agent_cli.render.web import WebRenderer
from agent_cli.tools import effect_lock
from tests.loop_ports import TEST_PORTS
from tests.loopkit import run_loop
from tests.test_agents_live import make_registry, wait_until
from tests.test_effect_lock import _until
from tests.test_fsio import GatedAppend


@pytest.fixture
def ctx(tmp_path):
    return ContextManager(tmp_path / "sess")


def _records(ctx):
    with open(ctx.history_path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


class _Dialect:
    """``_append_observation`` 이 쓰는 방언 한 조각 — 저장된 행동 레코드를 그대로 다음 턴의 prior 로."""

    def render_assistant_from_history(self, record):
        return {"role": "assistant", "content": record["content"]}


def _step(ctx, tag: str) -> None:
    """루프의 한 걸음 — 행동 ``a-<tag>`` 과 그 관찰 ``o-<tag>`` 을 저장하는 프로덕션 자리 그대로."""
    _append_observation(
        [],
        ctx,
        _Dialect(),
        {"role": "assistant", "content": f"a-{tag}"},
        f"o-{tag}",
        tool_name="shell",
        success=True,
        render=False,
    )


class _CtxLockSpy:
    """ctx 락(``ContextManager._lock``) 대역 — 재진입 락을 감싼다. 잡으려 한 스레드를 (잡기 전에) 적고
    (``attempts``), 바깥 잡기마다 번호를 하나씩 올리며(``holds`` — 안쪽 재진입은 세지 않는다), 잡을 때마다
    ``check`` 를 부른다."""

    def __init__(self, check=None):
        self.real = threading.RLock()
        self.attempts: list[str] = []
        self.holds = 0
        self.check = check
        self._depth = threading.local()

    def __enter__(self):
        self.attempts.append(threading.current_thread().name)
        if self.check is not None:
            self.check()
        self.real.acquire()
        depth = getattr(self._depth, "n", 0)
        if depth == 0:
            self.holds += 1
        self._depth.n = depth + 1
        return self

    def __exit__(self, *exc):
        self._depth.n -= 1
        self.real.release()


class _OwnedLock:
    """렌더러 락 대역 — 진짜 락을 감싸 누가 쥐고 있는지 안다."""

    def __init__(self, real):
        self.real = real
        self.owner: int | None = None

    def acquire(self, *a, **kw):
        ok = self.real.acquire(*a, **kw)
        if ok:
            self.owner = threading.get_ident()
        return ok

    def release(self):
        self.owner = None
        self.real.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()

    def locked(self) -> bool:
        return self.real.locked()

    def held_here(self) -> bool:
        return self.owner == threading.get_ident()


def _blocking_first_append(monkeypatch):
    """``store.append_record`` 대역 — 첫 레코드를 쓰기 직전에 ``release`` 까지 멈춘다(ctx 락 안이다)."""
    first_in, release = threading.Event(), threading.Event()
    real = store.append_record

    def append(path, record):
        if not first_in.is_set():
            first_in.set()
            assert release.wait(10)
        real(path, record)

    monkeypatch.setattr(store, "append_record", append)
    return first_in, release


#: ctx 락 안에서 도는 메서드와 그것을 부르는 인자 — 상태를 바꾸거나 여럿을 함께 읽는 것 전부(`manager._locked`).
#: 압축의 입구 셋(``ensure_within``·``compact_now``·``force_fit``)은 여기 없다 — 요약 호출 동안 락을 놓으려고 단계마다
#: 잡는다(tests/test_context_compaction_barrier.py).
_LOCKED_CALLS = {
    "add": lambda c, d: c.add({"role": "user", "content": "x"}),
    "commit_atomic": lambda c, d: c.commit_atomic(
        [{"role": "user", "content": "x"}, {"role": "user", "content": "y"}]
    ),
    "get_messages": lambda c, d: c.get_messages(),
    "messages_with_tokens": lambda c, d: c.messages_with_tokens(),
    "get_raw_messages": lambda c, d: c.get_raw_messages(),
    "records_since": lambda c, d: c.records_since(0),
    "cache_ordinals": lambda c, d: c.cache_ordinals(),
    "card_ordinal": lambda c, d: c.card_ordinal(),
    "record_on_media": lambda c, d: c.record_on_media("description", {}),
    "reconcile_actual_tokens": lambda c, d: c.reconcile_actual_tokens(100),
    "fold_resolved_interventions": lambda c, d: c.fold_resolved_interventions(),
    "context_view": lambda c, d: c.context_view(),
    "evicted_records": lambda c, d: c.evicted_records(),
    "fork_context_to": lambda c, d: c.fork_context_to(d / "child"),
    "_mark_bulk_mutation": lambda c, d: c._mark_bulk_mutation(),
}


@pytest.mark.parametrize("name", sorted(_LOCKED_CALLS))
def test_every_state_method_takes_the_ctx_lock(ctx, tmp_path, name):
    """읽기든 쓰기든 상태를 만지는 메서드는 ctx 락을 잡는다 — 하나라도 빠지면 그 메서드는 다른 스레드의 쓰기 한가운데를
    본다(반쯤 붙은 묶음·찢어진 렌더 미러·반 줄 복사)."""
    ctx.add({"role": "user", "content": "q"})
    spy = _CtxLockSpy()
    ctx._lock = spy
    _LOCKED_CALLS[name](ctx, tmp_path)
    assert spy.holds == 1, name


def test_the_list_is_exactly_the_locked_methods():
    """위 목록 = ``_locked`` 를 단 메서드 전부. 락 없이 새로 넣은 상태 메서드를 목록에 적으면, 또는 락을 달고 목록에
    빠뜨리면 여기서 드러난다(목록에 없는 메서드는 위 검사가 부르지 않는다). ``_locked`` 가 감싼 함수는 모두 같은 코드
    객체를 공유한다 — 그것으로 가린다."""
    wrapper = manager_mod._locked(lambda self: None).__code__
    decorated = {
        name
        for name, f in vars(ContextManager).items()
        if getattr(f, "__code__", None) is wrapper
    }
    assert decorated == set(_LOCKED_CALLS)


def test_a_locked_method_may_call_another_on_the_same_thread(ctx):
    """락은 재진입이다 — ``commit_atomic`` 은 쥔 채로 ``add`` 를 부른다. 재진입이
    아닌 락이면 같은 스레드가 자기를 기다려 멈춘다 — 그 모양을 멈춘 채 두지 않고 시한 안에 실패로 드러낸다."""
    t = threading.Thread(
        target=ctx.commit_atomic,
        args=([{"role": "user", "content": "a"}, {"role": "user", "content": "b"}],),
        daemon=True,
    )
    t.start()
    t.join(10)
    assert not t.is_alive(), "commit_atomic blocked on its own lock"
    assert [m["content"] for m in ctx.get_raw_messages()] == ["a", "b"]


class TestCommitAtomic:
    def test_group_is_not_split_by_concurrent_commits(self, ctx):
        """행동과 그 관찰들 사이에 다른 턴의 레코드가 끼지 않는다 — 끼면 다음 요청의 문맥이 소리 없이 어긋난다."""
        group_size, writers, rounds = 4, 6, 5
        barrier = threading.Barrier(writers)

        def w(i):
            barrier.wait()
            for r in range(rounds):
                ctx.commit_atomic(
                    [
                        {"role": "assistant", "content": f"w{i}r{r}#{k}"}
                        for k in range(group_size)
                    ]
                )

        ts = [threading.Thread(target=w, args=(i,)) for i in range(writers)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)

        recs = _records(ctx)
        assert len(recs) == writers * rounds * group_size
        for off in range(0, len(recs), group_size):
            chunk = [r["content"] for r in recs[off : off + group_size]]
            prefix = chunk[0].rsplit("#", 1)[0]
            assert chunk == [f"{prefix}#{k}" for k in range(group_size)], chunk
        assert [m["content"] for m in ctx.get_raw_messages()] == [
            r["content"] for r in recs
        ]
        assert ctx.cache_ordinals() == list(range(len(recs)))

    def test_cache_order_matches_history(self, ctx):
        stored = ctx.commit_atomic(
            [
                {"role": "assistant", "content": "a"},
                {"role": "user", "tool": "shell", "success": True, "content": "b"},
            ]
        )
        assert [m["content"] for m in stored] == ["a", "b"]
        assert [m["content"] for m in ctx.get_raw_messages()] == ["a", "b"]
        assert [r["content"] for r in _records(ctx)] == ["a", "b"]

    def test_empty_is_noop(self, ctx):
        assert ctx.commit_atomic([]) == []
        assert ctx.get_raw_messages() == []
        assert not ctx.history_path.exists()

    def test_bytes_equal_sequential_add(self, tmp_path, monkeypatch):
        """직렬 경로는 그대로 — ``commit_atomic`` 의 history.jsonl 은 ``add`` 를 차례로 부른 것과 바이트까지 같다."""
        monkeypatch.setattr(
            manager_mod, "_now_iso", lambda: "2026-01-01T00:00:00+00:00"
        )
        msgs = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "tool": "shell", "success": True, "content": "o"},
        ]
        one = ContextManager(tmp_path / "s1")
        for m in msgs:
            one.add(dict(m))
        two = ContextManager(tmp_path / "s2")
        two.commit_atomic([dict(m) for m in msgs])
        assert two.history_path.read_bytes() == one.history_path.read_bytes()
        assert two.get_messages() == one.get_messages()
        assert two.get_estimated_tokens() == one.get_estimated_tokens()

    def test_another_thread_lands_after_the_whole_group(self, ctx, monkeypatch):
        """묶음의 첫 레코드를 쓰다 멈춘 동안 다른 스레드의 ``add`` 는 락 앞에서 기다리고, 묶음 전체 뒤에 붙는다."""
        spy = _CtxLockSpy()
        ctx._lock = spy
        first_in, release = _blocking_first_append(monkeypatch)
        group = [
            {"role": "assistant", "content": "a"},
            {"role": "user", "tool": "shell", "success": True, "content": "o"},
        ]
        a = threading.Thread(target=ctx.commit_atomic, args=(group,), name="a")
        a.start()
        assert first_in.wait(10)
        b = threading.Thread(
            target=ctx.add, args=({"role": "user", "content": "noise"},), name="b"
        )
        b.start()
        assert _until(lambda: "b" in spy.attempts)  # b 가 락 앞에 섰다
        assert ctx.history_path.exists() is False  # 아직 아무 줄도 없다
        release.set()
        a.join(10)
        b.join(10)
        assert [r["content"] for r in _records(ctx)] == ["a", "o", "noise"]


class TestSnapshot:
    def test_returned_list_is_immune_to_later_mutation(self, ctx):
        ctx.add({"role": "user", "content": "first"})
        snap = ctx.get_messages()
        n = len(snap)
        ctx.add({"role": "user", "content": "second"})
        assert len(snap) == n
        assert len(ctx.get_messages()) == n + 1

    def test_reads_are_consistent_under_concurrent_writes(self, ctx):
        """쓰는 동안 읽어도 찢어진 뷰(None 렌더·빠진 본문)가 나오지 않는다."""
        done = threading.Event()
        barrier = threading.Barrier(5)
        errors: list[BaseException] = []

        def writer():
            barrier.wait()
            for i in range(500):
                ctx.add({"role": "user", "content": f"m{i}"})
            done.set()

        def reader():
            try:
                barrier.wait()
                while not done.is_set():
                    msgs = ctx.get_messages()
                    assert all(isinstance(m, dict) for m in msgs)
                    assert all("content" in m for m in msgs)
            except BaseException as e:
                errors.append(e)

        wt = threading.Thread(target=writer)
        rts = [threading.Thread(target=reader) for _ in range(4)]
        for t in [wt, *rts]:
            t.start()
        for t in [wt, *rts]:
            t.join(30)
        assert not errors
        assert len(ctx.get_messages()) == 500


class TestAppendObservationBlockAtomicity:
    """``_append_observation`` 이 행동 레코드와 그 관찰을 한 덩어리로 저장한다 — 배선이 ``add`` 두 번이면 그 사이에
    다른 스레드의 레코드가 낄 수 있다."""

    def test_pair_is_one_commit(self, ctx, monkeypatch):
        """행동과 관찰이 ctx 락을 한 번 잡은 동안 함께 쓰인다 — ``add`` 두 번으로 배선하면 실패한다(각자 따로 잡는다)."""
        spy = _CtxLockSpy()
        ctx._lock = spy
        written: list[tuple[int, str]] = []
        real = store.append_record

        def append(path, record):
            written.append((spy.holds, record["role"]))
            real(path, record)

        monkeypatch.setattr(store, "append_record", append)
        _step(ctx, "1")
        assert [role for _, role in written] == ["assistant", "user"]
        assert written[0][0] == written[1][0]

    def test_a_concurrent_add_never_lands_inside_a_pair(self, ctx, monkeypatch):
        """행동을 쓰다 멈춘 동안 다른 스레드의 ``add`` 는 기다리고, 관찰 뒤에 붙는다."""
        spy = _CtxLockSpy()
        ctx._lock = spy
        first_in, release = _blocking_first_append(monkeypatch)
        a = threading.Thread(target=_step, args=(ctx, "1"), name="a")
        a.start()
        assert first_in.wait(10)
        b = threading.Thread(
            target=ctx.add, args=({"role": "user", "content": "noise"},), name="b"
        )
        b.start()
        assert _until(lambda: "b" in spy.attempts)
        release.set()
        a.join(10)
        b.join(10)
        assert [r["content"] for r in _records(ctx)] == ["a-1", "o-1", "noise"]

    def test_pair_never_split_by_concurrent_adds(self, ctx):
        writers, rounds = 4, 20
        barrier = threading.Barrier(writers + 1)
        stop = threading.Event()

        def stepper(i):
            barrier.wait()
            for r in range(rounds):
                _step(ctx, f"{i}-{r}")

        def adder():
            barrier.wait()
            k = 0
            while not stop.is_set():
                ctx.add({"role": "user", "content": f"noise {k}"})
                k += 1

        ts = [threading.Thread(target=stepper, args=(i,)) for i in range(writers)]
        noise = threading.Thread(target=adder)
        for t in ts:
            t.start()
        noise.start()
        for t in ts:
            t.join(30)
        stop.set()
        noise.join(10)

        recs = _records(ctx)
        pairs = 0
        for idx, r in enumerate(recs):
            if r["role"] == "assistant":
                tag = r["content"][2:]
                assert recs[idx + 1]["content"] == f"o-{tag}", recs[idx + 1]
                pairs += 1
        assert pairs == writers * rounds


class TestReaders:
    def test_a_prompt_built_while_the_loop_writes_never_has_an_action_alone(self, ctx):
        """다른 스레드가 요청(``get_messages``)을 짓는 동안 루프가 걸음을 저장한다: 예외가 없고, 본 뷰마다 행동 바로
        뒤에 그 관찰이 있고, 뷰는 늘 마지막 뷰의 앞부분이다(순서가 그대로). 마지막 메시지에는 꼬리 안내가 붙으므로
        머리만 맞춘다."""
        steps = 200
        done = threading.Event()
        seen: list[list[str]] = []
        errors: list[BaseException] = []

        def loop():
            for i in range(steps):
                _step(ctx, str(i))
            done.set()

        def reader():
            try:
                while not done.is_set():
                    seen.append([m["content"] for m in ctx.get_messages()])
            except BaseException as e:
                errors.append(e)

        rt = threading.Thread(target=reader)
        lt = threading.Thread(target=loop)
        rt.start()
        lt.start()
        lt.join(30)
        rt.join(30)
        assert not errors
        final = [m["content"] for m in ctx.get_messages()]
        assert len(final) == 2 * steps
        assert seen
        for view in filter(None, seen):
            assert len(view) % 2 == 0  # 짝 없는 행동이 없다
            assert view[:-1] == final[: len(view) - 1]
            assert view[-1].startswith(final[len(view) - 1])
            for k in range(0, len(view), 2):
                tag = view[k][2:]
                assert view[k] == f"a-{tag}"
                assert view[k + 1].startswith(f"[shell]\no-{tag}")

    def test_fork_waits_for_a_line_being_written(self, ctx, tmp_path, monkeypatch):
        """자식 에이전트의 워커 스레드가 fork 하는 동안 부모 루프가 덧붙이던 줄이 반만 쓰였다면 — fork 는 그 줄이 다
        쓰일 때까지 기다린다. 락이 없으면 반 줄이 복사되고, 자식의 첫 덧붙이기가 그 위에 이어 붙어 두 줄이 함께
        깨진다(``load_records`` 가 소리 없이 버린다)."""
        ctx.add({"role": "user", "content": "q"})
        spy = _CtxLockSpy()
        ctx._lock = spy
        gate = GatedAppend(monkeypatch)
        a = threading.Thread(
            target=ctx.add, args=({"role": "assistant", "content": "x" * 64},), name="a"
        )
        a.start()
        assert gate.first_in.wait(10)
        child = tmp_path / "child"
        b = threading.Thread(target=ctx.fork_context_to, args=(child,), name="b")
        b.start()
        assert _until(lambda: "b" in spy.attempts)  # fork 가 락 앞에 섰다
        assert not (child / "history.jsonl").exists()
        gate.release.set()
        a.join(10)
        b.join(10)
        copied = (child / "history.jsonl").read_bytes()
        assert copied == ctx.history_path.read_bytes()
        assert [r["content"] for r in store.load_records(child / "history.jsonl")] == [
            "q",
            "x" * 64,
        ]


class TestLockOrder:
    """부수효과 관문 → ctx → 렌더러 → fsio. 앞의 락을 쥔 채 뒤의 락을 잡을 수는 있어도 거꾸로는 없다."""

    def test_a_tool_turn_takes_the_ctx_lock_outside_the_gate_and_the_renderer_lock(
        self, tmp_path, monkeypatch
    ):
        """관문을 지나는 도구 하나와 그 관찰을 기록하는 턴 — ctx 락을 잡는 어느 순간에도 이 스레드는 관문도 렌더러
        락도 쥐고 있지 않다."""
        monkeypatch.chdir(tmp_path)
        effect_lock.set_scope("workspace")
        (tmp_path / "note.txt").write_text("payload-xyz", encoding="utf-8")
        prev = get_renderer()
        renderer = WebRenderer()
        renderer._lock = _OwnedLock(renderer._lock)
        set_renderer(renderer)
        gated: list[bool] = []
        violations: list[str] = []

        def check():
            if getattr(effect_lock._local, "held", None) is not None:
                violations.append("gate")
            if renderer._lock.held_here():
                violations.append("renderer")

        ctx = ContextManager(tmp_path / "sess")
        ctx._lock = _CtxLockSpy(check)
        real_hold = effect_lock.hold

        def noting_hold(*a, **kw):
            gated.append(True)
            return real_hold(*a, **kw)

        monkeypatch.setattr(effect_lock, "hold", noting_hold)
        provider = MagicMock()
        provider.call.side_effect = [
            LLMResponse(
                content="<tool_call>\n<function=read_file>\n"
                "<parameter=path>note.txt</parameter>\n</function>\n</tool_call>"
            ),
            LLMResponse(
                content="<tool_call>\n<function=complete>\n"
                "<parameter=result>done</parameter>\n</function>\n</tool_call>"
            ),
        ]
        try:
            result = run_loop(
                ports=TEST_PORTS,
                query="read note.txt",
                provider=provider,
                capabilities=ModelCapabilities(
                    context_window=32768,
                    max_output_tokens=4096,
                    supports_thinking=False,
                ),
                model="m",
                ctx=ctx,
                dialect="xml_fc",
            )
        finally:
            set_renderer(prev)
        assert result.success
        assert gated  # 도구가 관문을 지났다
        assert ctx._lock.holds > 0
        assert violations == []
        assert any("payload-xyz" in str(m.get("content")) for m in _records(ctx))

    def test_the_registry_never_takes_an_agent_ctx_lock_inside_its_cv(self, tmp_path):
        """ctx 락 → 레지스트리 ``_cv`` 의 짝(압축 핀의 열린 요청 조회가 ctx 락 안에서 ``_cv`` 를 잡는다): 레지스트리는
        ``_cv`` 를 쥔 채 에이전트 ctx 의 잠긴 메서드를 부르지 않는다 — 값 하나(토큰 추정·걸음 서수·시각)만 락 없이 읽는다.
        에이전트를 띄워 런 하나를 돌리고 명단과 ``wait`` 체크인 줄을 뜨는 동안, ctx 락을 잡는 순간마다 ``_cv`` 를 쥐고
        있지 않은지 본다."""
        reg = make_registry(tmp_path)
        key, _ = reg.spawn(name="ui")
        assert wait_until(lambda: reg.get(key).state == "idle")
        tm = reg.get(key)
        inside_cv: list[str] = []
        spy = _CtxLockSpy(
            lambda: (
                inside_cv.append(threading.current_thread().name)
                if reg._cv._is_owned()
                else None
            )
        )
        tm.ctx._lock = spy
        tm.ctx.add({"role": "user", "content": "a step"})
        reg.request(key, "job")
        assert wait_until(lambda: reg.get(key).handled == 1)
        reg.roster_snapshot()
        reg.checkin_agent_lines("main", {f"agent:{key}": 0})
        reg.shutdown_all()
        assert spy.holds >= 2  # 런 끝 정리가 그 런의 기록을 읽었다(`records_since`)
        assert inside_cv == []

    def test_replay_reads_the_context_without_the_renderer_lock(self, ctx):
        ctx.add({"role": "user", "content": "q"})
        renderer = WebRenderer()
        renderer._lock = _OwnedLock(renderer._lock)
        violations: list[str] = []
        ctx._lock = _CtxLockSpy(
            lambda: (
                violations.append("renderer") if renderer._lock.held_here() else None
            )
        )
        renderer.replay_from_history(ctx)
        assert ctx._lock.holds > 0
        assert violations == []
