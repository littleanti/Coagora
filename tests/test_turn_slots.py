"""병렬 턴의 전제 (docs/parallel-turns/PORT_DESIGN.md F7 첫 커밋) — 한 컨텍스트·한 대화를 여러 턴이 함께 쓸 때 서로
덮으면 안 되는 상태가 턴마다 따로다. 턴을 여는 쪽은 아직 없다 — 가짜 턴 id(``turn_scope``·``origin_turn``)로 고정한다.

- 칸(`_TurnSlot`): LLM 턴 번호·세션 상태 꼬리·자기 마지막 서수·압축 콜백(요약기·설명·기록기)·미답 요청 핀이 턴 구간
  마다 따로다. 핀은 열린 칸 모두의 합이다. 턴 밖(직렬)은 컨텍스트의 칸 하나라 종전과 같다.
- 기록: 개입 접기와 ``records_since`` 는 부른 턴의 레코드만 본다 — live 와 재개가 같은 규칙이다.
- 루프: 턴에 속한 루프는 그 턴 구간 안에서 ctx 에 붙는다.
- 본 판본(`effect_lock.Seen`): 턴마다 갈라 쓰고 끝나면 합친다 — 같은 대화의 동시 턴도 서로 "남" 이다.
- 장부의 열린 요청 id 는 다른 스레드가 읽어도 반쯤 바뀐 목록을 훑지 않는다.

동시성은 Barrier·Event 로만 겹치게 하고 모든 기다림에 시한이 있다. 스냅샷 복원의 락(R15)은 git 이 있어야 하므로
``tests/test_snapshot.py`` 에 있다.
"""

from __future__ import annotations

import io
import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from agent_cli import media
from agent_cli.context.manager import ContextManager
from agent_cli.loop.ledger import Ledger
from agent_cli.loop.state import LoopState
from agent_cli.loop.tool_bridge import ToolBridge
from agent_cli.session.records import fold_resolved_intervention_indices
from agent_cli.tools import effect_lock
from agent_cli.tools.effect import EffectIntent, EffectKind
from tests.loopkit import make_config
from tests.test_media_describe import png

#: 모든 기다림의 시한(초) — 넘으면 테스트가 실패한다(매달리지 않는다)
_BOUND = 10


def _records(session_dir: Path) -> list[dict]:
    path = session_dir / "history.jsonl"
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


class _Turn:
    """턴 하나 = 스레드 하나 — 턴 구간을 열고 받은 일을 차례로 한다. ``do`` 는 그 스레드에서 돌린 결과를 돌려준다."""

    def __init__(self, ctx: ContextManager, origin: str) -> None:
        self._ctx = ctx
        self._origin = origin
        self._jobs: list = []
        self._ready = threading.Event()
        self._cv = threading.Condition()
        self._thread = threading.Thread(target=self._main, daemon=True)
        self._thread.start()
        assert self._ready.wait(_BOUND)

    def _main(self) -> None:
        with self._ctx.turn_scope(self._origin):
            self._ready.set()
            while True:
                with self._cv:
                    assert self._cv.wait_for(lambda: self._jobs, timeout=_BOUND)
                    fn, out, done = self._jobs.pop(0)
                if fn is None:
                    done.set()
                    return
                try:
                    out.append(("ok", fn()))
                except BaseException as e:  # 부른 쪽에서 다시 던진다
                    out.append(("err", e))
                done.set()

    def _submit(self, fn):
        out: list = []
        done = threading.Event()
        with self._cv:
            self._jobs.append((fn, out, done))
            self._cv.notify()
        assert done.wait(_BOUND)
        return out

    def do(self, fn):
        ((status, value),) = self._submit(fn)
        if status == "err":
            raise value
        return value

    def close(self) -> None:
        self._submit(None)
        self._thread.join(_BOUND)
        assert not self._thread.is_alive()


@pytest.fixture
def ctx(tmp_path) -> ContextManager:
    return ContextManager(tmp_path / "s")


# ── 칸 ──────────────────────────────────────────────────────────


class TestTurnNumberAndSessionState:
    def test_concurrent_turns_stamp_and_feed_their_own(self, ctx, tmp_path):
        """턴마다 번호와 꼬리를 적은 뒤 모두가 기록·조립한다 — 한 자리면 마지막에 적은 턴의 것이 모두에게 간다."""
        n = 4
        written = threading.Barrier(n)
        tails: dict[int, str] = {}
        errors: list[BaseException] = []

        def turn(i: int) -> None:
            try:
                with ctx.turn_scope(f"t-{i}"):
                    ctx.set_turn(10 + i)
                    ctx.set_session_state(f"state of t-{i}")
                    written.wait(timeout=_BOUND)
                    ctx.add({"role": "user", "content": f"q{i}"})
                    tails[i] = ctx.get_messages()[-1]["content"]
            except BaseException as e:
                errors.append(e)

        threads = [threading.Thread(target=turn, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(_BOUND)
        assert not errors and not any(t.is_alive() for t in threads)
        recs = _records(tmp_path / "s")
        assert sorted((r["origin_turn"], r["turn"]) for r in recs) == [
            (f"t-{i}", 10 + i) for i in range(n)
        ]
        for i, tail in tails.items():
            states = [f"state of t-{j}" for j in range(n) if f"state of t-{j}" in tail]
            assert states == [f"state of t-{i}"], tail

    def test_outside_a_turn_is_the_context_slot(self, ctx, tmp_path):
        """직렬: 턴 밖의 번호·꼬리는 컨텍스트의 칸 — 턴 구간은 새 칸(번호 0, 꼬리 없음)에서 시작하고 닫히면 거둔다."""
        ctx.set_turn(7)
        ctx.set_session_state("serial state")
        ctx.add({"role": "user", "content": "before"})
        with ctx.turn_scope("t-1"):
            assert "serial state" not in ctx.get_messages()[-1]["content"]
            ctx.add({"role": "user", "content": "inside"})
        assert ctx._turn_slots == {}
        ctx.add({"role": "user", "content": "after"})
        assert ctx.get_messages()[-1]["content"].endswith("serial state")
        assert [r["turn"] for r in _records(tmp_path / "s")] == [7, 0, 7]


class TestSlotLifetime:
    def test_one_slot_per_turn_until_its_last_scope_closes(self, ctx):
        """같은 턴의 구간이 두 스레드에서 열리면 칸 하나를 같이 쓰고, 마지막 구간이 닫힐 때 거둔다. 같은 턴을 겹쳐
        연 안쪽 구간은 바깥의 칸을 그대로 쓴다."""
        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-1")
        a.do(lambda: ctx.set_turn(3))
        assert b.do(lambda: ctx._turn_slot().turn) == 3
        assert ctx._turn_slots["t-1"].holders == 2

        def nested():
            with ctx.turn_scope("t-1"):
                ctx.set_turn(4)
            return ctx._turn_slots["t-1"].holders

        assert a.do(nested) == 2
        a.close()
        assert b.do(lambda: ctx._turn_slot().turn) == 4  # 남은 구간이 칸을 든다
        b.close()
        assert ctx._turn_slots == {}

    def test_a_scope_that_raises_still_releases_its_slot(self, ctx):
        with pytest.raises(RuntimeError), ctx.turn_scope("t-1"):
            raise RuntimeError("run failed")
        assert ctx._turn_slots == {}


class TestCompactionHooks:
    """한 턴의 압축은 그 턴 루프의 요약기·설명·기록기를 쓴다 — 한 자리면 나중에 붙은 루프의 것(그 루프의 호출별 상태와
    정지)을 빌린다."""

    def test_each_turn_compacts_with_its_own_loop(self, ctx, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        used: list[tuple[str, str]] = []

        class Rec:
            def __init__(self, who: str) -> None:
                self.who = who

            def record_compaction(self, **_kw) -> None:
                used.append(("record", self.who))

        def attach(who: str) -> None:
            ctx.set_compactor(lambda msgs: used.append(("summary", who)) or "S")
            ctx.set_describer(lambda refs: used.append(("describe", who)) or {})
            ctx.set_recorder(Rec(who))

        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-2")
        a.do(lambda: attach("a"))
        b.do(lambda: attach("b"))
        img = media.make_ref(png(tmp_path / "a.png")).to_dict()
        ctx.add({"role": "user", "content": "look", "media": [img]})
        for i in range(12):
            ctx.add({"role": "user", "content": f"filler-{i} " + "x" * 400})
        assert ctx.compact_now().disabled  # 턴 밖(컨텍스트의 칸)에는 요약기가 없다
        assert a.do(ctx.compact_now).compacted
        assert used == [("describe", "a"), ("summary", "a"), ("record", "a")]
        a.close()
        b.close()


class TestWiringOutlivesItsTurn:
    """루프가 없는 일(턴을 연 `/compact`)은 직렬처럼 마지막으로 끝난 루프의 배선을 쓴다 — 돌고 있는 다른 턴의 것은
    빌리지 않는다(F7 `+pt.13`)."""

    def test_a_new_turn_inherits_the_last_finished_loops_wiring(self, ctx):
        def attach(who: str):
            summary = lambda msgs, **_kw: who
            ctx.set_compactor(summary, boundary_room=lambda: 1)
            ctx.set_describer(lambda refs: {})
            ctx.set_recorder(who)
            return summary

        command = _Turn(ctx, "t-1")  # 끝난 루프가 아직 없다 — 물려받을 것이 없다
        assert command.do(lambda: ctx._turn_slot().compactor) is None
        a = _Turn(ctx, "t-2")
        mine = a.do(lambda: attach("a"))
        assert ctx._slot.compactor is None  # 돌고 있는 턴의 배선은 컨텍스트의 칸에 없다
        a.close()
        assert ctx._slot.compactor is mine and ctx._slot.recorder == "a"
        later = _Turn(ctx, "t-3")
        assert later.do(lambda: ctx._turn_slot().compactor) is mine
        assert later.do(lambda: ctx._turn_slot().boundary_room()) == 1
        # 물려받기만 한 칸은 거둘 때 배선을 남기지 않는다 — 그보다 나중에 끝난 루프의 것을 덮지 않는다
        b = _Turn(ctx, "t-4")
        theirs = b.do(lambda: attach("b"))
        b.close()
        command.close()
        later.close()
        assert ctx._slot.compactor is theirs and ctx._slot.recorder == "b"

    def test_pins_are_not_inherited(self, ctx):
        ctx.set_open_requests(lambda: ["u-0"])
        t = _Turn(ctx, "t-1")
        assert t.do(lambda: ctx._turn_slot().open_requests) is None
        t.close()


class TestReconcileWhileOthersWrite:
    """호출하는 동안 다른 턴이 캐시를 바꿨다 — 서버의 수는 요청을 지을 때의 캐시를 센 것이니 그 뒤의 변화를 얹는다."""

    def test_records_added_during_the_call_stay_counted(self, ctx):
        ctx.add({"role": "user", "content": "q " * 50})
        _messages, at_request = ctx.messages_with_tokens()
        ctx.add({"role": "user", "content": "another turn " * 40})  # 호출 도중
        added = ctx.get_estimated_tokens() - at_request
        assert added > 0
        ctx.reconcile_actual_tokens(
            5000, outside_bytes=400, cache_tokens_at_request=at_request
        )
        assert (
            ctx.get_estimated_tokens() == 5000 - 100 + added
        )  # 비율이 없으면 바깥은 바이트 / 4

    def test_without_a_mark_the_server_number_stands(self, ctx):
        ctx.add({"role": "user", "content": "q " * 50})
        ctx.reconcile_actual_tokens(5000, outside_bytes=400)
        assert ctx.get_estimated_tokens() == 4900

    def test_the_loop_marks_the_cache_it_sent(self, ctx):
        """루프는 요청 메시지와 함께 읽은 캐시 토큰을 실측 맞춤에 넘긴다 — 호출 도중 다른 턴이 쓴 기록은 그 뒤의 변화다."""
        from agent_cli.providers.base import (
            LLMResponse,
            ModelCapabilities,
            TokenUsage,
        )
        from tests.loopkit import run_loop
        from tests.test_loop import TEST_PORTS, _complete

        seen: dict = {}
        real = ctx.reconcile_actual_tokens

        def reconcile(actual, **kw):
            seen["mark"] = kw.get("cache_tokens_at_request")
            return real(actual, **kw)

        def call(*_a, **_kw):
            seen["sent"] = ctx.get_estimated_tokens()
            ctx.add({"role": "user", "content": "another turn " * 40})  # 호출 도중
            return LLMResponse(
                content=_complete("done"),
                usage=TokenUsage(input_tokens=5000, output_tokens=10),
            )

        ctx.reconcile_actual_tokens = reconcile
        result = run_loop(
            ports=TEST_PORTS,
            query="q",
            provider=type("P", (), {"call": staticmethod(call)})(),
            capabilities=ModelCapabilities(
                context_window=32768, max_output_tokens=4096, supports_thinking=False
            ),
            model="m",
            ctx=ctx,
        )
        assert result.output == "done"
        assert seen["mark"] == seen["sent"]
        assert ctx.get_estimated_tokens() > seen["sent"]


class TestPins:
    def test_a_turns_compaction_keeps_every_open_turns_requests(self, ctx):
        """캐시는 함께 쓴다 — 한 턴의 압축이 다른 턴의 미답 요청 원문을 자르면 안 된다."""
        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-2")
        a.do(lambda: ctx.set_open_requests(lambda: ["u-1"]))
        b.do(lambda: ctx.set_open_requests(lambda: ["u-2"]))
        ctx.set_open_requests(lambda: ["u-0"])  # 턴 밖(직렬) 루프의 것도
        for rid in ("u-0", "u-1", "u-2", "u-3"):
            ctx.add({"role": "user", "content": rid, "request_id": rid})

        def pinned() -> list[str]:
            return sorted(ctx._cache[i]["request_id"] for i in ctx._pinned_indices())

        assert a.do(pinned) == ["u-0", "u-1", "u-2"]
        b.close()  # 닫힌 턴의 칸은 거뒀다 — 그 요청은 더 핀하지 않는다
        assert a.do(pinned) == ["u-0", "u-1"]
        a.close()

    def test_no_callbacks_no_pins(self, ctx):
        ctx.add({"role": "user", "content": "q", "request_id": "u-1"})
        assert ctx._pinned_indices() == set()


# ── 서수 ────────────────────────────────────────────────────────


class TestOwnLastOrdinal:
    def test_a_card_after_its_record_points_at_its_own_turns_record(self, ctx):
        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-2")
        a.do(lambda: ctx.add({"role": "user", "content": "a"}))  # 서수 0
        b.do(lambda: ctx.add({"role": "user", "content": "b"}))  # 서수 1
        assert ctx.last_ordinal == 1
        assert a.do(lambda: ctx.own_last_ordinal) == 0
        assert b.do(lambda: ctx.own_last_ordinal) == 1
        assert ctx.own_last_ordinal is None  # 턴 밖에서는 아직 아무것도 붙이지 않았다
        a.close()
        b.close()

    def test_serial_equals_last_ordinal_and_survives_resume(self, tmp_path):
        ctx = ContextManager(tmp_path / "s")
        assert ctx.own_last_ordinal is None
        ctx.add({"role": "user", "content": "a"})
        ctx.add({"role": "assistant", "content": "b"})
        assert ctx.own_last_ordinal == ctx.last_ordinal == 1
        resumed = ContextManager(tmp_path / "s", resume=True)
        assert resumed.own_last_ordinal == resumed.last_ordinal == 1

    def test_the_observation_card_points_at_its_record(self, ctx):
        """관찰을 붙인 바로 뒤 다른 턴이 레코드를 붙여도 관찰 카드는 자기 레코드를 가리킨다 — 그 틈을 결정적으로
        만든다: 커밋이 끝나자마자 다른 턴이 붙인다."""
        from rich.console import Console

        from agent_cli.dialects import get as get_dialect
        from agent_cli.loop.dispatch import _append_observation
        from agent_cli.render import get_renderer, set_renderer
        from agent_cli.render.minimal import MinimalRenderer

        b = _Turn(ctx, "t-2")
        commit = ctx.commit_atomic

        def commit_then_other_turn(records):
            stored = commit(records)
            b.do(lambda: ctx.add({"role": "user", "content": "b"}))
            return stored

        ctx.commit_atomic = commit_then_other_turn
        noted: list[int] = []

        class Cards(MinimalRenderer):
            def note_record(self, hidx: int) -> None:
                noted.append(hidx)

        old = get_renderer()
        set_renderer(Cards(Console(file=io.StringIO(), width=200)))
        try:
            dialect = get_dialect("json_fc")
            a = _Turn(ctx, "t-1")
            a.do(
                lambda: _append_observation(
                    [],
                    ctx,
                    dialect,
                    dialect.serialize_assistant_for_history("llm"),
                    "Observation: ok",
                    tool_name="read_file",
                    success=True,
                )
            )
        finally:
            set_renderer(old)
        assert ctx.last_ordinal == 2  # 행동 0, 관찰 1, 다른 턴 2
        assert noted == [1]
        a.close()
        b.close()

    @pytest.mark.parametrize(
        "path",
        [
            pytest.param(lambda loop: loop._on_interrupt(), id="interrupt"),
            pytest.param(
                lambda loop: loop._add_user_message("hi", "alice", request_id="u-1"),
                id="ledger-row",
            ),
            pytest.param(
                lambda loop: loop._inject_mail(
                    {
                        "kind": "harness",
                        "job": "audit",
                        "output": "found",
                        "success": True,
                        "ledger": "none",
                    }
                ),
                id="mail",
            ),
            pytest.param(
                lambda loop: loop._inject_item(
                    {
                        "record": {
                            "role": "user",
                            "tool": "monitor",
                            "content": "tick",
                            "success": True,
                        }
                    }
                ),
                id="item",
            ),
        ],
    )
    def test_a_loops_card_points_at_its_record(self, tmp_path, path):
        """루프가 레코드를 붙이고 그리는 카드(중단 기록·장부 행·받은 우편·받은편지함 항목)는 그 레코드를 가리킨다 —
        붙인 바로 뒤 다른 턴이 레코드를 붙이는 틈을 결정적으로 만든다."""
        from rich.console import Console

        from agent_cli.render import get_renderer, set_renderer
        from agent_cli.render.minimal import MinimalRenderer
        from tests.loop_ports import make_ports

        loop, ctx = _scripted_loop(
            tmp_path,
            origin_turn="t-1",
            during=[],
            ports=make_ports(inbox=list),  # main 화면의 주인 — 장부 행을 그린다
        )
        b = _Turn(ctx, "t-2")
        add = ctx.add
        mine: list[int] = []

        def add_then_other_turn(message):
            stored = add(message)
            mine.append(ctx.last_ordinal)
            b.do(lambda: add({"role": "user", "content": "b"}))
            return stored

        ctx.add = add_then_other_turn
        noted: list[int] = []

        class Cards(MinimalRenderer):
            def note_record(self, hidx: int) -> None:
                noted.append(hidx)

            def note_request(self, request_id: str, hidx: int) -> None:
                noted.append(hidx)

        old = get_renderer()
        set_renderer(Cards(Console(file=io.StringIO(), width=200)))
        a = _Turn(ctx, "t-1")
        try:
            a.do(lambda: path(loop))
        finally:
            set_renderer(old)
        assert len(mine) == 1 and ctx.last_ordinal == mine[0] + 1
        assert noted == mine
        a.close()
        b.close()


class TestRecordsSince:
    def test_a_turn_reads_only_its_own_records(self, ctx):
        """StaleGuard 는 턴 끝에 그 턴의 레코드를 읽는다 — 사이에 낀 다른 턴의 레코드는 그 턴의 것이 아니다."""
        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-2")
        start = a.do(lambda: ctx.next_ordinal)
        a.do(lambda: ctx.add({"role": "user", "content": "a1"}))
        b.do(lambda: ctx.add({"role": "user", "content": "b1"}))
        a.do(lambda: ctx.add({"role": "user", "content": "a2"}))
        ctx.add({"role": "user", "content": "serial"})
        mine = a.do(lambda: ctx.records_since(start))
        assert [m["content"] for m in mine] == ["a1", "a2"]
        assert [m["content"] for m in b.do(lambda: ctx.records_since(start))] == ["b1"]
        assert [m["content"] for m in ctx.records_since(start)] == ["serial"]
        a.close()
        b.close()


# ── 개입 접기 ───────────────────────────────────────────────────


def _broken(text: str) -> dict:
    return {"role": "assistant", "content": text}


def _nudge(text: str) -> dict:
    return {
        "role": "user",
        "tool": "",
        "success": False,
        "recovery": "format",
        "content": text,
    }


def _ok(text: str) -> dict:
    return {
        "role": "assistant",
        "thought": text,
        "ops": [{"action": "shell", "action_input": {"command": "ls"}}],
    }


class TestFoldIsPerTurn:
    """개입은 그것을 남긴 턴의 것이다 — 다른 턴의 성공은 아직 열린 턴의 교정(그 모델이 다음 호출에서 읽는다)을 지우지
    않는다. 끝난 턴의 남은 개입은 누구의 성공이든 접는다(직렬에서 다음 런이 앞 런의 남은 개입을 접는 것과 같다)."""

    @staticmethod
    def _texts(ctx: ContextManager) -> list[str]:
        return [m.get("content") or m.get("thought") for m in ctx.get_raw_messages()]

    def test_live_fold_leaves_an_open_turns_pair_until_it_ends(self, ctx, tmp_path):
        """실패 emission 과 그 개입은 한 덩어리로 붙는다(`commit_atomic`). 두 턴의 덩어리가 섞여 있을 때 b 의 파싱 성공은
        b 의 쌍만 접는다 — a 가 끝난 뒤의 접기는 a 가 남긴 쌍도 접는다. 재개는 그 뷰로 수렴한다(열린 턴이 없다)."""
        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-2")
        a.do(lambda: ctx.commit_atomic([_broken("a broken"), _nudge("a nudge")]))
        b.do(lambda: ctx.commit_atomic([_broken("b broken"), _nudge("b nudge")]))

        def fold() -> int:
            return ctx.fold_resolved_interventions(assume_tail_resolved=True)

        assert b.do(fold) == 2
        b.do(lambda: ctx.add(_ok("b ok")))
        assert self._texts(ctx) == ["a broken", "a nudge", "b ok"]
        a.close()
        assert b.do(fold) == 2
        assert self._texts(ctx) == ["b ok"]
        resumed = ContextManager(tmp_path / "s", resume=True)
        assert self._texts(resumed) == ["b ok"]
        b.close()

    def test_resume_matches_live_once_the_next_fold_runs(self, ctx, tmp_path):
        """a 가 실패 쌍을 남긴 채 열려 있는 동안 b 가 성공하고, a 가 성공 없이 끝난다 — 재개는 그 쌍을 이미 접지만
        live 는 다음 접기(어느 턴의 성공 직후든 새 개입 직전이든)까지 들고 있다. 그 뒤로는 같다."""
        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-2")
        a.do(lambda: ctx.commit_atomic([_broken("a broken"), _nudge("a nudge")]))

        def fold() -> int:
            return ctx.fold_resolved_interventions(assume_tail_resolved=True)

        assert b.do(fold) == 0  # a 의 교정 — a 가 아직 읽는다
        b.do(lambda: ctx.add(_ok("b ok")))
        a.close()
        assert self._texts(ctx) == ["a broken", "a nudge", "b ok"]
        resumed = ContextManager(tmp_path / "s", resume=True)
        assert self._texts(resumed) == ["b ok"]
        assert b.do(fold) == 2
        assert self._texts(ctx) == self._texts(resumed) == ["b ok"]
        b.close()

    def test_a_nudge_never_folds_another_turns_assistant(self, ctx, tmp_path):
        """emission 을 저장하지 않는 개입은 홀로 붙는다 — 바로 앞 assistant 레코드가 다른 턴의 것이면 그것은 이 개입의
        실패 emission 이 아니다(접으면 다른 턴의 행동이 컨텍스트에서 사라진다). 재개도 같다."""
        a, b = _Turn(ctx, "t-1"), _Turn(ctx, "t-2")
        b.do(lambda: ctx.add(_ok("b ok")))
        a.do(lambda: ctx.add(_nudge("a nudge")))
        folded = a.do(
            lambda: ctx.fold_resolved_interventions(assume_tail_resolved=True)
        )
        assert folded == 1
        assert self._texts(ctx) == ["b ok"]
        a.do(lambda: ctx.add(_ok("a ok")))
        resumed = ContextManager(tmp_path / "s", resume=True)
        assert self._texts(resumed) == ["b ok", "a ok"]
        a.close()
        b.close()

    def test_resume_takes_every_turns_resolved_interventions(self):
        """재개 때는 열린 턴이 없다 — 뒤에 어느 턴의 성공이든 있으면 접는다. 함께 접는 emission 은 같은 턴의 것만."""
        records = [
            {**_broken("a broken"), "origin_turn": "t-1"},
            {**_nudge("a nudge"), "origin_turn": "t-1"},
            {**_ok("b ok"), "origin_turn": "t-2"},
        ]
        assert fold_resolved_intervention_indices(records) == [1, 0]
        records = [
            {**_ok("b ok"), "origin_turn": "t-2"},
            {**_nudge("a nudge"), "origin_turn": "t-1"},
            {**_ok("a ok"), "origin_turn": "t-1"},
        ]
        assert fold_resolved_intervention_indices(records) == [1]

    def test_turnless_records_keep_the_serial_rule(self):
        records = [_broken("x"), _nudge("n"), _ok("y")]
        assert fold_resolved_intervention_indices(records) == [1, 0]


# ── 루프 ────────────────────────────────────────────────────────


def _scripted_loop(tmp_path, *, origin_turn: str, during: list, script=(), ports=None):
    """``script`` 의 행동 뒤 complete 하는 루프 — 모델 호출 때(런 도중) ``during`` 에 ctx 의 칸 상태를 남긴다."""
    from unittest.mock import MagicMock

    from agent_cli.providers.base import LLMResponse
    from agent_cli.providers.capabilities import ModelCapabilities
    from tests.loop_ports import make_ports
    from tests.loopkit import make_loop

    caps = ModelCapabilities(
        context_window=32768, max_output_tokens=4096, supports_thinking=False
    )
    ctx = ContextManager(tmp_path / ("turn" if origin_turn else "serial"))
    steps = [json.dumps(s) for s in script]

    def call(*_a, **_kw):
        during.append(
            {
                "context_slot": ctx._slot.compactor is not None,
                "turn_slot": ctx._turn_slot().compactor is not None,
                "turns": sorted(ctx._turn_slots),
            }
        )
        done = json.dumps({"action": "complete", "result": "done"})
        return LLMResponse(content=steps.pop(0) if steps else done)

    provider = MagicMock()
    provider.call = MagicMock(side_effect=call)
    loop = make_loop(
        query="do it",
        provider=provider,
        capabilities=caps,
        model="m",
        ctx=ctx,
        ports=ports or make_ports(),
        max_turns=3,
        origin_turn=origin_turn,
        active_tools=["read_file", "write_file"],
    )
    return loop, ctx


class TestLoopAttachesInItsTurn:
    def test_a_turns_loop_attaches_to_its_turn_slot_for_the_run(self, tmp_path):
        during: list = []
        loop, ctx = _scripted_loop(tmp_path, origin_turn="t-3", during=during)
        assert ctx._slot.compactor is None  # 세운 것만으로는 붙지 않는다
        assert loop.run().success
        assert during and all(
            d == {"context_slot": False, "turn_slot": True, "turns": ["t-3"]}
            for d in during
        )
        # 턴이 끝나면 그 배선이 컨텍스트의 칸에 남는다 — 루프 없는 다음 일(`/compact`)이 쓰는 "마지막으로 끝난 루프의 것"
        assert ctx._turn_slots == {}
        assert ctx._slot.compactor == loop._llm_compact_summarize

    def test_a_turnless_loop_attaches_at_construction(self, tmp_path):
        during: list = []
        loop, ctx = _scripted_loop(tmp_path, origin_turn="", during=during)
        assert ctx._slot.compactor is not None and ctx._slot.open_requests is not None
        assert loop.run().success
        assert during and all(
            d == {"context_slot": True, "turn_slot": True, "turns": []} for d in during
        )


# ── 본 판본 ─────────────────────────────────────────────────────


@pytest.fixture
def conflict(tmp_path, monkeypatch):
    """작업공간 = tmp_path, 범위 conflict (끝나면 conftest 가 off 로 되돌린다)."""
    monkeypatch.chdir(tmp_path)
    effect_lock.set_scope("conflict")


def _bridge(kind_cfg, origin_turn: str = "") -> ToolBridge:
    return ToolBridge(
        replace(kind_cfg, origin_turn=origin_turn), LoopState(), ctx=None, provider=None
    )


class TestSeenPerTurn:
    def test_fork_is_another_loop_that_knows_what_the_conversation_knew(self, conflict):
        parent = effect_lock.Seen()
        parent.files["k"] = "v1"
        child = parent.fork()
        assert child.loop != parent.loop and child.since == parent.since
        assert child.files == {"k": "v1"}
        child.files["k2"] = "v2"
        assert "k2" not in parent.files  # 따로 쓴다
        parent.join(child)
        assert parent.files == {"k": "v1", "k2": "v2"}

    def test_a_sibling_turns_write_is_someone_elses(self, conflict, tmp_path):
        """같은 대화의 두 턴: A 가 읽은 판본 위에 B 가 쓰면, A 의 덮어쓰기는 낡은 것이다 — 기록이 하나면 B 의 쓰기가
        A 의 기록을 옮겨 A 의 낡은 덮어쓰기가 통과한다."""
        f = tmp_path / "f.txt"
        f.write_text("one\n", encoding="utf-8")
        cfg = make_config()
        a, b = _bridge(cfg, "t-1"), _bridge(cfg, "t-2")
        sa, sb = a._run_ctx().seen, b._run_ctx().seen
        assert sa is not sb and cfg.kind.seen not in (sa, sb)
        effect_lock.saw(sa, str(f))  # A 가 읽었다
        f.write_text("one\nB\n", encoding="utf-8")
        effect_lock.saw(sb, str(f))  # B 가 썼다
        assert effect_lock.stale(sa, str(f)) == "changed"
        # 턴이 끝나면 그 턴이 본 판본이 대화의 기록이 된다 — 다음 턴은 그것을 안다
        b.turn_ended()
        assert effect_lock.knows(cfg.kind.seen, str(f))
        assert effect_lock.knows(_bridge(cfg, "t-3")._run_ctx().seen, str(f))

    def test_a_turns_run_hands_what_it_saw_to_the_conversation(
        self, conflict, tmp_path
    ):
        """`AgentLoop.run` 이 끝나며 합친다 — 다음 턴(또는 턴 없는 런)은 앞 턴이 읽은 판본으로 쓸 수 있다."""
        f = tmp_path / "f.txt"
        f.write_text("one\n", encoding="utf-8")
        read = {"action": "read_file", "path": str(f)}
        loop, _ = _scripted_loop(tmp_path, origin_turn="t-1", during=[], script=[read])
        assert loop.run().success
        kind_seen = loop._config.kind.seen
        assert loop._tools._seen is not kind_seen
        assert effect_lock.knows(kind_seen, str(f))

    def test_after_a_finished_turn_its_writes_pass_and_its_shell_blinds(
        self, conflict, tmp_path
    ):
        """앞서 끝난 턴이 쓴 경로는 그 판본이 합쳐져 다음 턴에서 통과한다. 그 턴의 셸(X) 뒤, 다음 턴이 판본을 모르는
        기존 파일의 첫 덮어쓰기는 거절된다 — 직렬(같은 루프의 X)은 통과한다."""
        wrote, unread = tmp_path / "wrote.txt", tmp_path / "unread.txt"
        wrote.write_text("old\n", encoding="utf-8")
        unread.write_text("x\n", encoding="utf-8")
        cfg = make_config()
        first = _bridge(cfg, "t-1")
        seen = first._run_ctx().seen
        with effect_lock.hold(
            EffectIntent(EffectKind.FILE_WRITE, str(wrote)), seen=seen
        ):
            wrote.write_text("new\n", encoding="utf-8")
            effect_lock.saw(seen, str(wrote))
        with effect_lock.hold(EffectIntent(EffectKind.SHELL), seen=seen):
            pass
        first.turn_ended()
        nxt = _bridge(cfg, "t-2")._run_ctx().seen
        assert effect_lock.stale(nxt, str(wrote)) == ""
        assert effect_lock.stale(nxt, str(unread)) == "blind"
        serial = _bridge(make_config())._run_ctx().seen
        with effect_lock.hold(EffectIntent(EffectKind.SHELL), seen=serial):
            pass
        assert effect_lock.stale(serial, str(unread)) == ""

    def test_a_turnless_run_uses_the_conversations_record(self, conflict):
        cfg = make_config()
        bridge = _bridge(cfg)
        assert bridge._run_ctx().seen is cfg.kind.seen
        bridge.turn_ended()  # 할 일이 없다
        assert cfg.kind.seen.files == {}

    def test_lock_off_has_no_record_to_fork(self):
        cfg = make_config()
        bridge = _bridge(cfg, "t-1")
        assert bridge._run_ctx().seen is None
        bridge.turn_ended()
        assert "seen" not in vars(cfg.kind)


# ── 장부 ────────────────────────────────────────────────────────


class TestLedgerReadAcrossThreads:
    def test_reading_ids_during_a_settle_sees_one_list(self):
        """다른 턴의 압축이 핀을 읽는 도중 이 루프가 정산한다 — 그 순간을 결정적으로 재현한다: 첫 항목의 id 를 읽을 때
        정산이 끼어든다. 목록을 그 자리에서 훑으면 정산이 당긴 자리 때문에 아직 열린 항목을 건너뛴다."""
        ledger = Ledger()
        for rid in ("u-1", "u-2", "u-3"):
            ledger.add_request(rid, "", rid)

        class SettlesOnRead(dict):
            def get(self, key, default=None):
                if key == "id" and not settled:
                    settled.append(True)
                    ledger.settle({"u-1"})
                return super().get(key, default)

        settled: list = []
        ledger.requests[0] = SettlesOnRead(ledger.requests[0])
        assert ledger.request_ids() == ["u-1", "u-2", "u-3"]  # 읽기 시작한 때의 목록
        assert ledger.request_ids() == ["u-2", "u-3"]
