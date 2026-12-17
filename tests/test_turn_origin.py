"""F6 — 턴 출처(``origin_turn``)와 회신 라우팅의 기반 (docs/parallel-turns/PORT_DESIGN.md F6, D1·D2-b).

레코드는 가짜 턴 id 로, 우편은 창구가 연 턴(`PostOffice.next_turn`)으로 기반을 고정한다(턴의 열기·라우팅 규칙 전부는
``tests/test_turns.py``):

- 레코드: 턴에 속한 런의 레코드(캐시·history)에만 ``origin_turn`` 이 붙는다(스레드별). 턴 없는 기록은 키가 없다.
- 턴 id: ``t-N`` 은 요청·배달과 같은 번호 공간이고(D1), 재개하면 기록에서 번호를 이어받아 겹치지 않는다.
- 재개: 기록의 ``origin_turn`` 은 다시 열어도 남고 모델에게 가는 메시지에는 실리지 않는다.
- 우편: 요청의 턴이 그 줄에 적히고, 회신은 갚는 길(명시 회신·답 없음·지워진 요청)과 무관하게 그 턴 앞으로 간다.
  턴을 고른 흡수는 자기 턴에 가는 것만 가져간다 — 다른 턴의 것과 무소유 우편은 줄에 남는다(무소유는 시스템 턴의 것, D2-b).

연구 분기 ``tests/test_reply_attribution.py`` 의 ``TestSerialPathUnchanged``·``TestParallelAttribution`` 을 main 의
API 로 옮긴 것이 앞의 두 클래스다(연구 분기의 ``id``/``reply_to`` 는 main 의 ``request_id`` 가 맡으므로 귀속 대상은
``origin_turn`` 이다). 동시성은 Barrier·Event 로만 겹치게 하고 모든 기다림에 시한이 있다.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from agent_cli import item_ids
from agent_cli.context.manager import ContextManager, origin_turn_scope
from agent_cli.post import envelope
from agent_cli.post.office import PostOffice, Turn

#: 모든 기다림의 시한(초) — 넘으면 테스트가 실패한다(매달리지 않는다)
_BOUND = 10


def _records(session_dir: Path) -> list[dict]:
    path = session_dir / "history.jsonl"
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


# ── 레코드 ──────────────────────────────────────────────────────


class TestSerialPathUnchanged:
    """턴 없는 기록은 HEAD 와 같다 — 키 자체가 없다. 턴의 표시는 레코드에 붙고 모델에게 가는 메시지에는 실리지 않는다."""

    def test_records_outside_a_turn_carry_no_origin_turn_key(self, tmp_path):
        ctx = ContextManager(tmp_path / "s")
        ctx.add({"role": "user", "content": "hello"})
        ctx.add({"role": "assistant", "content": "hi"})
        assert all("origin_turn" not in r for r in _records(tmp_path / "s"))

    def test_empty_turn_writes_no_key(self, tmp_path):
        ctx = ContextManager(tmp_path / "s")
        with ctx.turn_scope(""):
            ctx.add({"role": "user", "content": "hello"})
        assert "origin_turn" not in _records(tmp_path / "s")[0]

    def test_the_cache_carries_the_turn_and_llm_messages_do_not(self, tmp_path):
        """레코드(캐시)는 턴을 든다 — 재개한 캐시가 history 에서 읽어 드는 것과 같다(여러 턴이 쓰는 컨텍스트에서 자기
        턴의 것을 가르는 표지). 모델에게 가는 메시지에는 실리지 않는다."""
        ctx = ContextManager(tmp_path / "s")
        user = {"role": "user", "content": "hello"}
        with ctx.turn_scope("t-1"):
            returned = ctx.add(user)
            ctx.add({"role": "assistant", "content": "hi"})
        assert returned is user and user["origin_turn"] == "t-1"
        assert [m["origin_turn"] for m in ctx.get_raw_messages()] == ["t-1", "t-1"]
        assert "origin_turn" not in json.dumps(ctx.get_messages())
        assert [r["origin_turn"] for r in _records(tmp_path / "s")] == ["t-1", "t-1"]
        resumed = ContextManager(tmp_path / "s", resume=True)
        assert [m["origin_turn"] for m in resumed.get_raw_messages()] == ["t-1", "t-1"]

    def test_no_turn_leaves_the_ctx_alone(self):
        """턴 없는 런은 ctx 를 건드리지 않는다 — ``turn_scope`` 가 없는 ctx(테스트 더미·헤드리스)도 그대로 돈다."""

        class NoScope:
            def turn_scope(self, origin_turn):  # pragma: no cover - 불리면 실패
                raise AssertionError("a run without a turn opened a turn scope")

        with origin_turn_scope(NoScope(), ""):
            pass
        with origin_turn_scope(None, "t-1"):
            pass


class TestParallelAttribution:
    """턴 하나 = 스레드 하나 — 턴 표시는 스레드별이어야 한다(한 자리면 동시 턴의 레코드가 마지막 턴을 가리킨다)."""

    def test_concurrent_turns_keep_their_own_origin_turn(self, tmp_path):
        ctx = ContextManager(tmp_path / "s")
        n = 6
        start = threading.Barrier(n)
        mid = threading.Barrier(n)
        errors: list[BaseException] = []

        def turn(i: int) -> None:
            try:
                with ctx.turn_scope(f"t-{i}"):
                    start.wait(timeout=_BOUND)
                    ctx.add({"role": "user", "content": f"q{i}", "author": f"u{i}"})
                    # 모두 질의를 넣은 뒤에 답한다 — 한 자리였다면 여기서 모두 마지막 턴을 가리킨다
                    mid.wait(timeout=_BOUND)
                    ctx.add({"role": "assistant", "content": f"answer-{i}"})
            except BaseException as e:  # pragma: no cover - 실패 보고용
                errors.append(e)

        threads = [threading.Thread(target=turn, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=_BOUND)
        assert not errors and not any(t.is_alive() for t in threads)
        recs = _records(tmp_path / "s")
        assert len(recs) == 2 * n
        for r in recs:
            i = r["content"].removeprefix("answer-").removeprefix("q")
            assert r["origin_turn"] == f"t-{i}", r
        assert len({r["origin_turn"] for r in recs}) == n

    def test_thread_outside_any_turn_writes_no_origin_turn(self, tmp_path):
        """턴 밖의 스레드(웹 요청·배달)는 다른 스레드가 턴 안에 있어도 키를 쓰지 않는다 — 전역 대체값이 없다."""
        ctx = ContextManager(tmp_path / "s")
        inside = threading.Event()
        done = threading.Event()

        def turn() -> None:
            with ctx.turn_scope("t-1"):
                ctx.add({"role": "user", "content": "in turn"})
                inside.set()
                assert done.wait(timeout=_BOUND)

        t = threading.Thread(target=turn)
        t.start()
        assert inside.wait(timeout=_BOUND)
        ctx.add({"role": "user", "content": "outside"})
        done.set()
        t.join(timeout=_BOUND)
        assert not t.is_alive()
        by_text = {r["content"]: r for r in _records(tmp_path / "s")}
        assert by_text["in turn"]["origin_turn"] == "t-1"
        assert "origin_turn" not in by_text["outside"]

    def test_nested_scope_restores_the_outer_turn(self, tmp_path):
        """같은 ctx 를 쓰는 안쪽 런(스킬)이 끝나면 바깥 턴으로 돌아간다."""
        ctx = ContextManager(tmp_path / "s")
        with ctx.turn_scope("t-1"):
            with ctx.turn_scope("t-1"):
                ctx.add({"role": "user", "content": "inner"})
            ctx.add({"role": "user", "content": "outer"})
        ctx.add({"role": "user", "content": "after"})
        assert [r.get("origin_turn") for r in _records(tmp_path / "s")] == [
            "t-1",
            "t-1",
            None,
        ]


# ── 턴 id (D1) ──────────────────────────────────────────────────


class TestTurnIds:
    def test_turn_ids_share_the_request_counter(self, monkeypatch):
        monkeypatch.setattr(item_ids, "_last", 0)
        assert item_ids.next_id(item_ids.USER) == "u-1"
        assert item_ids.next_id(item_ids.TURN) == "t-2"
        assert item_ids.next_id(item_ids.REPLY) == "r-3"
        assert item_ids.prefix_of("t-2") == item_ids.TURN
        assert item_ids.closer_of("t-2") == ""  # 턴은 장부 항목이 아니다

    def test_resume_reseeds_past_recorded_turn_ids(self, tmp_path, monkeypatch):
        """지난 생의 턴 id 는 ``origin_turn`` 에만 남는다 — 재시작한 할당기가 그 번호를 다시 주지 않는다."""
        session = tmp_path / "sess"
        ctx = ContextManager(session)
        with ctx.turn_scope("t-41"):
            ctx.add({"role": "user", "content": "work"})
        monkeypatch.setattr(item_ids, "_last", 0)  # 새 프로세스
        item_ids.observe_records(session)
        assert item_ids.next_id(item_ids.TURN) == "t-42"

    def test_serial_resume_ignores_t_numbers_in_text(self, tmp_path, monkeypatch):
        """턴 없는 기록의 글 속 ``t-<숫자>`` 는 번호를 올리지 않는다 — 직렬 재개의 다음 id 가 턴 이전(HEAD)과 같다."""
        session = tmp_path / "sess"
        ctx = ContextManager(session)
        ctx.add({"role": "user", "content": "see x[t-500] and r-3"})
        ctx.add({"role": "user", "content": "a\t-2024 b"})  # JSON 에서 ``a\\t-2024``
        assert "\\t-2024" in (session / "history.jsonl").read_text(encoding="utf-8")
        monkeypatch.setattr(item_ids, "_last", 0)
        item_ids.observe_records(session)
        assert item_ids.next_id(item_ids.REPLY) == "r-4"
        assert item_ids.next_id(item_ids.TURN) == "t-5"

    def test_only_the_top_level_origin_turn_key_counts(self, tmp_path, monkeypatch):
        session = tmp_path / "sess"
        session.mkdir()
        nested = {"role": "assistant", "ops": [{"action": "x", "origin_turn": "t-900"}]}
        (session / "history.jsonl").write_text(
            json.dumps(nested) + "\n" + '{"origin_turn": "t-7"\n', encoding="utf-8"
        )  # 둘째 줄은 깨진 줄 — 건너뛴다
        monkeypatch.setattr(item_ids, "_last", 0)
        item_ids.observe_records(session)
        assert item_ids.next_id(item_ids.TURN) == "t-1"

    def test_turn_ids_in_a_skill_subfolder_are_seen(self, tmp_path, monkeypatch):
        sub = tmp_path / "sess" / "skill_plan_x"
        ctx = ContextManager(sub)
        with ctx.turn_scope("t-7"):
            ctx.add({"role": "user", "content": "w"})
        monkeypatch.setattr(item_ids, "_last", 0)
        item_ids.observe_records(tmp_path / "sess")
        assert item_ids.number_of(item_ids.next_id(item_ids.TURN)) == 8


# ── 재개 ────────────────────────────────────────────────────────


class TestScopeRestoresOnExceptions:
    def test_interrupted_inner_scope_restores_the_outer_turn(self, tmp_path):
        ctx = ContextManager(tmp_path / "s")
        with ctx.turn_scope("t-1"):
            with pytest.raises(KeyboardInterrupt), ctx.turn_scope("t-2"):
                raise KeyboardInterrupt
            ctx.add({"role": "user", "content": "outer again"})
        ctx.add({"role": "user", "content": "outside"})
        records = _records(tmp_path / "s")
        assert records[0]["origin_turn"] == "t-1"
        assert "origin_turn" not in records[1]


class TestResumeRestores:
    def test_origin_turn_survives_resume_and_stays_off_the_prompt(self, tmp_path):
        session = tmp_path / "s"
        ctx = ContextManager(session)
        with ctx.turn_scope("t-5"):
            ctx.add({"role": "user", "content": "from a turn"})
        ctx.add({"role": "user", "content": "no turn"})

        resumed = ContextManager(session, resume=True)
        raw = resumed.get_raw_messages()
        assert [m.get("origin_turn") for m in raw] == ["t-5", None]
        assert "t-5" not in json.dumps(resumed.get_messages())
        # 재개 뒤 턴 밖의 새 기록은 키가 없다 — 지난 생의 턴이 스레드에 남지 않는다
        resumed.add({"role": "user", "content": "after resume"})
        assert "origin_turn" not in _records(session)[-1]


# ── 엔진 ────────────────────────────────────────────────────────


def _scripted_run(tmp_path, *, origin_turn: str):
    from unittest.mock import MagicMock

    from agent_cli.providers.base import LLMResponse
    from agent_cli.providers.capabilities import ModelCapabilities
    from tests.loop_ports import make_ports
    from tests.loopkit import run_loop

    caps = ModelCapabilities(
        context_window=32768, max_output_tokens=4096, supports_thinking=False
    )
    provider = MagicMock()
    provider.call = MagicMock(
        return_value=LLMResponse(
            content=json.dumps({"action": "complete", "result": "done"})
        )
    )
    session = tmp_path / ("turn" if origin_turn else "serial")
    ctx = ContextManager(session)
    result = run_loop(
        query="do it",
        provider=provider,
        capabilities=caps,
        model="m",
        ctx=ctx,
        ports=make_ports(),
        max_turns=3,
        origin_turn=origin_turn,
    )
    assert result.success, result.error
    return _records(session)


class TestEngineStampsItsRun:
    def test_run_in_a_turn_stamps_every_record(self, tmp_path):
        recs = _scripted_run(tmp_path, origin_turn="t-3")
        assert len(recs) >= 2
        assert {r["origin_turn"] for r in recs} == {"t-3"}

    def test_run_without_a_turn_writes_no_key(self, tmp_path):
        recs = _scripted_run(tmp_path, origin_turn="")
        assert recs and all("origin_turn" not in r for r in recs)

    def test_serial_records_have_the_head_shape(self, tmp_path):
        """같은 각본을 턴 안과 밖에서 돌리면 기록은 시각과 턴의 키만 다르다 — 턴이 기록의 다른 칸을 바꾸지 않는다
        (HEAD 와의 바이트 비교는 대조 스크립트가 한다)."""

        def rest(r: dict) -> dict:
            return {k: v for k, v in r.items() if k not in ("ts", "origin_turn")}

        serial = _scripted_run(tmp_path, origin_turn="")
        turned = _scripted_run(tmp_path, origin_turn="t-9")
        assert [rest(r) for r in serial] == [rest(r) for r in turned]


# ── 우편 (D2-b) ─────────────────────────────────────────────────

AGENT = "agent:a"


def _requested(po: PostOffice, rid: str, turn: str, dst: str = AGENT) -> None:
    po.deliver(
        replace(envelope.request(rid, "main", dst, f"job {rid}"), origin_turn=turn)
    )


def _answer(rid: str, src: str = AGENT) -> envelope.Envelope:
    return envelope.reply(f"n-{rid}", src, "main", f"answer {rid}", re=rid)


def _open(po: PostOffice, tid: str, owner: str) -> None:
    """``owner`` 의 말 하나로 턴 ``tid`` 를 연다(창구의 `next_turn` — id 는 부르는 쪽이 준다)."""
    po.deliver(
        envelope.words(
            f"u-{tid}", owner, "main", "hi", turn_owner=owner, origin_turn=""
        )
    )
    turn, env = po.next_turn("main", timeout=0, limit=8, new_id=lambda: tid)
    assert (turn, env.id) == (Turn(tid, owner), f"u-{tid}")


class TestPostOfficeRouting:
    def test_the_request_turn_is_written_on_its_row(self):
        po = PostOffice()
        _requested(po, "r-1", "t-1")
        assert po.row("r-1").origin_turn == "t-1"

    def test_explicit_reply_goes_to_the_requesting_turn(self):
        po = PostOffice()
        _requested(po, "r-1", "t-1")
        assert po.next_run(AGENT, timeout=0).id == "r-1"
        po.pay(AGENT, "r-1", _answer("r-1"), run_id="r-1")
        assert [e.origin_turn for e in po.queued("main")] == ["t-1"]
        po.check_consistency()

    def test_run_end_reply_goes_to_the_requesting_turn(self):
        po = PostOffice()
        _requested(po, "r-1", "t-1")
        po.next_run(AGENT, timeout=0)
        po.end_run(
            AGENT,
            run_id="r-1",
            outcome="stopped",
            replies={"r-1": _answer("r-1")},
            origin_turn="",
        )
        assert [e.origin_turn for e in po.queued("main")] == ["t-1"]
        po.check_consistency()

    def test_reply_to_a_request_that_was_never_picked_goes_to_its_turn(self):
        """지워지는 요청에 먼저 보내는 회신(`_come_down` 의 "removed by …")도 그 턴으로 — 줄이 아직 있다."""
        po = PostOffice()
        _requested(po, "r-1", "t-1")
        po.deliver(_answer("r-1"))
        po.remove_queued(AGENT)
        assert [e.origin_turn for e in po.queued("main")] == ["t-1"]
        po.check_consistency()

    def test_serial_reply_has_no_turn(self):
        po = PostOffice()
        _requested(po, "r-1", "")
        po.next_run(AGENT, timeout=0)
        po.pay(AGENT, "r-1", _answer("r-1"), run_id="r-1")
        assert [e.origin_turn for e in po.queued("main")] == [""]

    def test_scoped_absorb_takes_only_its_own_turn(self):
        po = PostOffice()
        _open(po, "t-1", "user:a")
        _open(po, "t-2", "user:b")
        po.deliver(replace(_answer("r-1"), origin_turn="t-1"))
        po.deliver(envelope.system("n-9", "monitor", "main", "fired"))  # 무소유
        po.deliver(replace(_answer("r-2"), origin_turn="t-2"))
        assert [e.id for e in po.absorb("main", origin_turn="t-1")] == ["n-r-1"]
        assert [e.id for e in po.absorb("main", origin_turn="t-2")] == ["n-r-2"]
        # 무소유 우편은 남의 일을 하는 턴이 가져가지 않는다(D2-b) — 시스템 턴이나 턴을 고르지 않는 흡수(직렬)가 받는다
        assert [e.id for e in po.queued("main")] == ["n-9"]
        assert [e.id for e in po.absorb("main")] == ["n-9"]

    def test_unscoped_absorb_takes_everything_in_arrival_order(self):
        po = PostOffice()
        po.deliver(replace(_answer("r-1"), origin_turn="t-1"))
        po.deliver(envelope.system("n-9", "monitor", "main", "fired"))
        assert [e.id for e in po.absorb("main")] == ["n-r-1", "n-9"]


class TestTwoTurnsNeverMix:
    """완료 기준(F6): 두 턴의 회신이 섞이지 않는다 — 회신이 엇갈려 도착하고 두 턴이 동시에 흡수해도."""

    def test_interleaved_replies_reach_only_their_turn(self):
        po = PostOffice()
        _open(po, "t-1", "user:a")
        _open(po, "t-2", "user:b")
        turns = {"t-1": ["r-11", "r-12"], "t-2": ["r-21", "r-22"]}
        issued = threading.Barrier(3, timeout=_BOUND)
        all_replied = threading.Barrier(3, timeout=_BOUND)
        got: dict[str, list[str]] = {}
        errors: list[BaseException] = []

        def turn(tid: str) -> None:
            try:
                for rid in turns[tid]:
                    _requested(po, rid, tid, dst=f"agent:{rid}")
                issued.wait()
                all_replied.wait()
                got[tid] = [e.re for e in po.absorb("main", origin_turn=tid)]
            except BaseException as e:  # pragma: no cover - 실패 보고용
                errors.append(e)

        threads = [threading.Thread(target=turn, args=(t,)) for t in turns]
        try:
            for t in threads:
                t.start()
            issued.wait()
            # 엇갈린 순서로 갚는다 — t-2, t-1, t-2, t-1
            for rid in ("r-21", "r-11", "r-22", "r-12"):
                dst = f"agent:{rid}"
                assert po.next_run(dst, timeout=0).id == rid
                po.pay(dst, rid, _answer(rid, src=dst), run_id=rid)
            all_replied.wait()
        except BaseException:
            for b in (issued, all_replied):
                b.abort()  # 턴 스레드가 시한까지 매달리지 않게
            raise
        finally:
            for t in threads:
                t.join(timeout=_BOUND)
        assert not errors and not any(t.is_alive() for t in threads)
        assert got == {"t-1": ["r-11", "r-12"], "t-2": ["r-21", "r-22"]}
        assert po.queued("main") == ()
        po.check_consistency()


@pytest.mark.parametrize("turn", ["", "t-4"])
def test_item_turn_becomes_the_envelope_turn(turn):
    """에이전트 받은편지함 항목의 ``origin_turn`` 이 봉투의 ``origin_turn`` 이 된다 — 없으면 빈 값(직렬 봉투는 그대로)."""
    from agent_cli.subagent.agent_mail import envelope_of_item

    item = {"id": "r-1", "text": "job", "author": "main", "expects_reply": True}
    if turn:
        item["origin_turn"] = turn
    assert envelope_of_item(item, AGENT).origin_turn == turn
