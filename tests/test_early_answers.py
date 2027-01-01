"""먼저 한 답 (`web --early-answers`, docs/parallel-turns/PORT_DESIGN.md F14) — 여러 사람의 요청을 든 런은 답이 선 요청에
먼저 답하고 나머지로 이어진다.

방은 실제 조립이다(`_Room` — 대본대로 답하는 공급자). 두 길을 함께 본다: 직렬 방에서 도는 런에 합류한 말, 병렬 방에서 남의
열린 턴에 보낸 말(F13).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cli import early_answers
from agent_cli.loop.ledger import NAG_BUDGET, Ledger
from agent_cli.tools import TOOLS
from tests.test_join_turn import _join
from tests.test_ledger_policy import _REPLY, _complete, _loop, _req, finals
from tests.test_parallel_pump import _call, _complete_all
from tests.test_turn_scoping import _spy, room
from tests.test_web_parallel_turns import _until

__all__ = ["finals", "room"]  # 픽스처

SEND_NOW = "you already have the answer to one of these? Send it now"
LAST_STEP = "`complete` is always the last step"
NOTE = "is delivered and closed — do not repeat it in a later answer."
QUESTION = "in which file is Parser defined?"
LOOK = _call("read_file", path="nope.txt")


@pytest.fixture
def off(monkeypatch):
    monkeypatch.setattr(early_answers, "_on", False)


@pytest.fixture
def plain(monkeypatch):
    monkeypatch.setattr(early_answers, "_advice", False)


def _items(text: str) -> str:
    """꼬리의 ``## Open Items`` 부터 끝까지."""
    return text[text.index("## Open Items —") :]


# ── 글 ──────────────────────────────────────────────────────────


def _ledger(*ids: str) -> Ledger:
    ledger = Ledger()
    for rid in ids:
        ledger.add_request(rid, "ann", f"words of {rid}")
    return ledger


#: +pt.35 의 글 — 끈 방은 언제나 이것이다
OLD = """\
## Open Items — close them in this order; `complete` is always the last step
  2. by `complete` (last)
     [u-1] (ann) "words of u-1"
     [u-2] (ann) "words of u-2"
     → then `complete`, listing in `answers` the ids it covers ("u-1", "u-2")
     `result` is your whole answer: the answer first; when it rests on work you did, end with a `Checked:` line and a `Not checked:` line
  The run stays open until every item is closed."""
NEW = """\
## Open Items — close each one when it is ready; the run goes on with the rest
  2. by `complete` (one call per answer)
     [u-1] (ann) "words of u-1"
     [u-2] (ann) "words of u-2"
     → you already have the answer to one of these? Send it now, before any other call: `complete` with only its id in `answers` ("u-1", "u-2"). It is delivered at once and the run goes on with the rest; do not keep a finished answer for the end
     `result` is your whole answer: the answer first; when it rests on work you did, end with a `Checked:` line and a `Not checked:` line
  The run stays open until every item is closed."""

#: NEW 에서 언제 답하라는 말만 뺀 것
PLAIN = """\
## Open Items — close each one; the run goes on with the rest
  2. by `complete` (one call per answer)
     [u-1] (ann) "words of u-1"
     [u-2] (ann) "words of u-2"
     → to answer one of these: `complete` with only its id in `answers` ("u-1", "u-2"). It is delivered at once and the run goes on with the rest
     `result` is your whole answer: the answer first; when it rests on work you did, end with a `Checked:` line and a `Not checked:` line
  The run stays open until every item is closed."""
PLAIN_ONE = """\
## Open Items — close each one
  2. by `complete`
     [u-1] (ann) "words of u-1"
     → `complete`, listing in `answers` the ids it covers ("u-1")
     `result` is your whole answer: the answer first; when it rests on work you did, end with a `Checked:` line and a `Not checked:` line
  The run stays open until every item is closed."""
#: 언제 답하라는 말 — `plain` 의 글에는 하나도 없다
TIMING = re.compile(
    r"\blast\b|as soon as|\bnow\b|before any|when it is ready|for the end|\bthen\b"
    r"|in th(is|at) order|task is done|ends the turn"
)


def _governed(tmp_path) -> dict[str, str]:
    """스위치가 정하는 글 전부를 네 자리에서 — 요청 하나, 둘, 먼저 한 답 뒤, 되돌림. ``finals`` 아래에서 부른다."""
    lp = _loop(tmp_path, requests=[_req(1, "A"), _req(2, "B", "bob")], debts=[_REPLY])
    ledger = lp._state.ledger
    out = {"tool": TOOLS["complete"].description}
    out["one"] = _ledger("u-1").block(can_wait=True)
    out["two"] = ledger.block(can_wait=True)
    out["reminder_two"] = _complete(lp, result="hm", answers=[])[1]
    out["early_answer"] = _complete(lp, result="B done", answers=["u-2"])[1]
    out["after_early_answer"] = ledger.block(can_wait=True)
    out["reminder_one"] = _complete(lp, result="hm", answers=[])[1]
    return out


class TestPrompts:
    #: 215be1f7(`plain` 이 생기기 전)에서 `_governed` 가 낸 글
    BEFORE = json.loads(
        (
            Path(__file__).parent / "fixtures" / "early_answers_before_plain.json"
        ).read_text(encoding="utf-8")
    )

    @pytest.mark.parametrize("mode", ["on", "off"])
    def test_on_and_off_read_as_before_plain(self, tmp_path, finals, monkeypatch, mode):
        monkeypatch.setattr(early_answers, "_on", mode == "on")
        assert _governed(tmp_path) == self.BEFORE[mode]

    def test_plain_never_says_when(self, tmp_path, finals, plain):
        for name, text in _governed(tmp_path).items():
            head = text.partition("`result` is your final")[
                0
            ]  # 도구 설명의 공통 부분은 뺀다
            assert not TIMING.search(head), (name, TIMING.search(head))
        before = self.BEFORE["on"]
        assert all(TIMING.search(t) for n, t in before.items() if n != "early_answer")


class TestText:
    def test_plain(self, plain):
        assert _ledger("u-1", "u-2").block() == PLAIN
        assert _ledger("u-1").block() == PLAIN_ONE

    def test_plain_without_a_request_of_a_person_reads_as_before(self, monkeypatch):
        on = _ledger("n-1", "n-2").block(can_wait=True)
        monkeypatch.setattr(early_answers, "_advice", False)
        assert _ledger("n-1", "n-2").block(can_wait=True) == on and LAST_STEP in on

    def test_two_requests(self):
        assert _ledger("u-1", "u-2").block() == NEW

    def test_two_requests_with_the_option_off(self, off):
        assert _ledger("u-1", "u-2").block() == OLD

    @pytest.mark.parametrize("ids", [("u-1",), ("u-1", "n-2"), ("n-1", "n-2")])
    def test_one_request_of_a_person_reads_as_before(self, ids, monkeypatch):
        """메일(``n-``)은 요청으로 세지 않는다."""
        on = _ledger(*ids).block(can_wait=True)
        assert SEND_NOW not in on and LAST_STEP in on and "`complete` (last)" in on
        monkeypatch.setattr(early_answers, "_on", False)
        assert _ledger(*ids).block(can_wait=True) == on

    def test_it_goes_when_one_is_left(self):
        ledger = _ledger("u-1", "u-2")
        ledger.settle({"u-2"})
        assert ledger.block() == _ledger("u-1").block()

    def test_the_tool_says_the_same_in_both_states(self, monkeypatch):
        """설명은 런 내내 하나다(캐시) — 요청이 하나일 때도 여럿일 때도 참이다."""
        on = TOOLS["complete"].description
        assert on.startswith("Call this tool when the task is done — the last call. ")
        assert "The one exception: while `## Open Items` lists several user" in on
        monkeypatch.setattr(early_answers, "_on", False)
        off = TOOLS["complete"].description
        before = "Call this tool when the task is done — always the last call. "
        assert off.startswith(before + "`result` is your final answer")
        assert on.partition("`result` is")[2] == off.partition("`result` is")[2] != ""

    def test_the_tool_in_a_plain_room(self, monkeypatch):
        on = TOOLS["complete"].description
        monkeypatch.setattr(early_answers, "_advice", False)
        said, _, rest = TOOLS["complete"].description.partition("`result` is")
        assert said == (
            "Call this tool to answer. While `## Open Items` lists several user requests "
            "(`u-…`), answer each with its own `complete`; the run goes on with the rest. "
        )
        assert rest == on.partition("`result` is")[2]


# ── 한 번의 `complete` ─────────────────────────────────────────


class TestOneComplete:
    def test_an_early_answer_spends_no_reminder(self, tmp_path, finals):
        lp = _loop(tmp_path, requests=[_req(1, "A"), _req(2, "B", "bob")], ctx=True)
        out, obs = _complete(lp, result="B done", answers=["u-2"])
        assert out is None and finals == ["B done"]
        assert obs == (
            f"Observation: your answer to [u-2] {NOTE} Still open: [u-1]. Go on with "
            "what is left."
        )
        ledger = lp._state.ledger
        assert (ledger.budget, ledger.request_ids()) == (NAG_BUDGET, ["u-1"])
        answer, note = lp.ctx.get_raw_messages()[-2:]  # 답은 한 번만 적힌다
        assert answer["ops"][0]["action_input"]["answers"] == ["u-2"]
        assert answer["open_requests"] == ["u-1"]
        assert (note["tool"], note["success"]) == ("complete", True)

    def test_it_goes_on_when_no_reminder_is_left(self, tmp_path, finals):
        lp = _loop(tmp_path, requests=[_req(1, "A"), _req(2, "B")])
        lp._state.ledger.budget = 0
        out, obs = _complete(lp, result="B done", answers=["u-2"])
        assert out is None and NOTE in obs and lp._state.ledger.budget == 0

    def test_the_same_answer_again_is_a_reminder(self, tmp_path, finals):
        """닫은 것이 없으면 먼저 한 답이 아니다 — 이 길로는 끝없이 돌 수 없다."""
        lp = _loop(tmp_path, requests=[_req(1, "A"), _req(2, "B")])
        _complete(lp, result="B done", answers=["u-2"])
        out, obs = _complete(lp, result="B done", answers=["u-2"])
        assert out is None and "1 item is still open" in obs
        assert f"({NAG_BUDGET - 1} more reminders" in obs

    @pytest.mark.parametrize("answers", [None, [], ["u-9"]])
    def test_an_answer_that_closes_nothing_is_a_reminder(
        self, tmp_path, finals, answers
    ):
        lp = _loop(tmp_path, requests=[_req(1, "A"), _req(2, "B")])
        given = {} if answers is None else {"answers": answers}
        out, obs = _complete(lp, result="hm", **given)
        assert out is None and NOTE not in obs
        assert lp._state.ledger.budget == NAG_BUDGET - 1
        # 되돌림도 같은 말을 한다 — 순서대로 닫으라던 줄은 없다
        assert SEND_NOW in obs and "Close each one when it is ready" in obs
        assert "(last)" not in obs and "in that order" not in obs

    def test_the_last_request_with_a_debt_left_is_a_reminder(self, tmp_path, finals):
        """사람의 요청이 남지 않았으면 끝내려던 것이다 — 갚을 회신은 예전처럼 되돌린다."""
        lp = _loop(tmp_path, requests=[_req(1, "A"), _req(2, "B")], debts=[_REPLY])
        out, obs = _complete(lp, result="B done", answers=["u-2"])
        assert out is None and "Still open: [u-1], [r-4]." in obs
        assert lp._state.ledger.budget == NAG_BUDGET
        out, obs = _complete(lp, result="A done", answers=["u-1"])
        assert out is None and "1 item is still open" in obs
        assert lp._state.ledger.budget == NAG_BUDGET - 1

    def test_mail_left_open_is_a_reminder(self, tmp_path, finals):
        lp = _loop(tmp_path, requests=[_req(1, "A")])
        lp._state.ledger.add_request("n-2", "mail", "job #1 finished")
        _out, obs = _complete(lp, result="A done", answers=["u-1"])
        assert "1 item is still open" in obs and "in that order" in obs

    def test_plain_works_as_on(self, tmp_path, finals, plain):
        lp = _loop(tmp_path, requests=[_req(1, "A"), _req(2, "B")])
        out, obs = _complete(lp, result="B done", answers=["u-2"])
        assert out is None and finals == ["B done"] and NOTE in obs
        assert lp._state.ledger.budget == NAG_BUDGET
        _out, obs = _complete(lp, result="hm", answers=[])
        assert "Close each one: `complete` again with `answers`" in obs
        assert f"({NAG_BUDGET - 1} more reminders" in obs

    def test_off_reminds_as_before(self, tmp_path, finals, off):
        lp = _loop(tmp_path, requests=[_req(1, "A"), _req(2, "B")])
        out, obs = _complete(lp, result="B done", answers=["u-2"])
        assert out is None and NOTE not in obs
        assert "your result is recorded, but 1 item is still open" in obs
        assert f"({NAG_BUDGET - 1} more reminders" in obs


# ── 방 ──────────────────────────────────────────────────────────


def _two(room, how: str, *steps) -> SimpleNamespace:
    """ann 의 런이 도는 동안 bob 의 질문이 그 런에 든다 — 직렬 방에서는 그냥 보낸 말이, 병렬 방에서는 ann 의 턴에 보낸 말이.
    그 뒤 모델은 ``steps`` 를 차례로 답한다(함수면 ``bob 의 번호`` 를 받는다). ``seen`` 은 모델이 받은 입력들, ``finals`` 는
    나간 답 ``(글, 닫은 번호들)``."""
    got = SimpleNamespace(finals=[], ann="", bob="")
    box: dict = {}

    def bob_asks(messages, kw):
        r = box["r"]
        ask = _join if how == "joined" else type(r).say
        got.bob = ask(r, "conn-b", QUESTION, "bob")["id"]
        return LOOK

    def step(s):
        return lambda messages, kw: s(got.bob)

    owner = "conn-a" if how == "joined" else ""  # 직렬에는 턴의 소유자가 없다
    script = [bob_asks, *(step(s) if s in _ANSWERS else s for s in steps)]
    with room({owner: script}, parallel=2 if how == "joined" else 0) as r:
        box["r"] = r
        final = r.renderer.final

        def drawn(content, turn, requests=None, **kw):
            got.finals.append((content, [x["id"] for x in requests or ()]))
            return final(content, turn, requests=requests, **kw)

        r.renderer.final = drawn
        got.seen = _spy(r.provider, r.main_input.post)
        got.ann = r.say("conn-a", "add the feature", "ann")["id"]
        _until(lambda: len(r.surface.ended) == 1, "the run ends")
        got.history = r.history()
    assert r.errors == [] and r.surface.failures == []
    ((_, got.result),) = r.surface.ended
    return got


def _bobs_answer(bob: str) -> str:
    return _call("complete", result="in x.py", answers=[bob])


def _bobs_answer_then_a_look(bob: str) -> str:
    return _ops(_bobs_answer(bob), LOOK)


def _a_look_bobs_answer_and_another_look(bob: str) -> str:
    listed = _call("shell", command="echo first")
    return _ops(listed, _bobs_answer(bob), _call("shell", command="echo second"))


#: bob 의 번호를 알아야 쓰는 걸음들
_ANSWERS = (
    _bobs_answer,
    _bobs_answer_then_a_look,
    _a_look_bobs_answer_and_another_look,
)


def _ops(*calls: str) -> str:
    """한 응답에 여러 호출."""
    return json.dumps([json.loads(c) for c in calls])


both = pytest.mark.parametrize("how", ["serial", "joined"])


class TestInARoom:
    @both
    def test_the_answer_goes_out_and_the_run_goes_on(self, room, how):
        got = _two(room, how, _bobs_answer, LOOK, _complete_all("A done"))
        assert got.finals == [("in x.py", [got.bob]), ("A done", [got.ann])]
        assert got.result.success and got.result.output == "A done"
        assert got.result.human_requests == (got.ann, got.bob)
        alone, two, after, again = [q.last for q in got.seen]
        # 요청이 둘인 호출에만, 한 번만 — 그 호출에 마지막에 답하라는 말은 없다
        assert [t.count(SEND_NOW) for t in (alone, two, after, again)] == [0, 1, 0, 0]
        assert f'`answers` ("{got.ann}", "{got.bob}")' in two
        assert LAST_STEP not in two and "`complete` (last)" not in two
        assert all(LAST_STEP in t for t in (alone, after, again))
        # 다음 입력은 무엇에 답했고 무엇이 남았는지 말한다 — 되돌림이 아니다
        assert f"your answer to [{got.bob}] {NOTE} Still open: [{got.ann}]." in after
        assert "reminder" not in after and "[u-" in _items(after)
        assert f"[{got.bob}]" not in _items(after)

    @both
    def test_it_spent_no_reminder(self, room, how):
        """먼저 한 답 뒤에 아무것도 닫지 않는 `complete` — 되돌림은 처음부터 센다."""
        empty = _call("complete", result="hm", answers=[])
        got = _two(room, how, _bobs_answer, empty, _complete_all("A done"))
        assert f"({NAG_BUDGET - 1} more reminders" in got.seen[-1].last
        assert [c for c, _ in got.finals] == ["in x.py", "hm", "A done"]

    @both
    def test_plain_goes_on_and_says_no_time(self, room, how, plain):
        got = _two(room, how, _bobs_answer_then_a_look, LOOK, _complete_all("A done"))
        assert got.finals == [("in x.py", [got.bob]), ("A done", [got.ann])]
        _alone, two, after, _again = [q.last for q in got.seen]
        assert f'with only its id in `answers` ("{got.ann}", "{got.bob}")' in two
        assert f"your answer to [{got.bob}] {NOTE} Still open: [{got.ann}]." in str(
            got.history
        )
        assert "reminder" not in after
        for q in got.seen:
            assert SEND_NOW not in q.text() and LAST_STEP not in q.text()
            items = _items(q.last).partition("until every item is closed.")[0]
            assert not TIMING.search(items)

    @both
    def test_off_is_the_old_room(self, room, how, off):
        got = _two(room, how, _bobs_answer, LOOK, _complete_all("A done"))
        assert got.finals == [("in x.py", [got.bob]), ("A done", [got.ann])]
        _alone, two, after, _again = [q.last for q in got.seen]
        assert LAST_STEP in two and "`complete` (last)" in two
        assert f'the ids it covers ("{got.ann}", "{got.bob}")' in two
        assert f"({NAG_BUDGET - 1} more reminders" in after
        assert all(SEND_NOW not in q.text() for q in got.seen)
        assert all(NOTE not in q.text() for q in got.seen)

    @both
    def test_the_calls_after_it_run(self, room, how):
        """한 응답의 뒤의 호출 — 답의 관찰 다음에, 저마다 자기 기록으로."""
        got = _two(room, how, _bobs_answer_then_a_look, _complete_all("A done"))
        assert got.finals == [("in x.py", [got.bob]), ("A done", [got.ann])]
        assert len(got.seen) == 3
        assert "Not executed" not in got.seen[-1].text()
        assert _shape(got.history)[-5:] == [
            ["complete"],
            "complete",
            ["read_file"],
            "read_file",
            ["complete"],
        ]

    @both
    def test_the_calls_around_it_keep_their_order(self, room, how):
        got = _two(
            room, how, _a_look_bobs_answer_and_another_look, _complete_all("A done")
        )
        assert [c for c, _ in got.finals] == ["in x.py", "A done"]
        assert _shape(got.history)[-7:] == [
            ["shell"],
            "shell",
            ["complete"],
            "complete",
            ["shell"],
            "shell",
            ["complete"],
        ]
        said = [r["content"] for r in got.history if r.get("tool") == "shell"]
        assert "first" in said[0] and "second" in said[1]

    @both
    def test_off_does_not_run_them(self, room, how, off):
        got = _two(room, how, _bobs_answer_then_a_look, _complete_all("A done"))
        assert "Not executed — `complete` ends the turn" in got.seen[-1].text()

    def test_two_answers_in_one_response_end_the_run(self, room):
        def both_answers(messages, kw):
            ann, bob = sorted(_ids(messages), key=lambda i: int(i[2:]))
            return _ops(
                _bobs_answer(bob), _call("complete", result="A done", answers=[ann])
            )

        got = _two(room, "joined", both_answers)
        assert got.finals == [("in x.py", [got.bob]), ("A done", [got.ann])]
        assert got.result.output == "A done" and len(got.seen) == 2

    def test_one_answer_to_all_still_ends_the_run(self, room):
        def all_at_once(messages, kw):
            done = _call("complete", result="all done", answers=_ids(messages))
            return _ops(done, LOOK)

        got = _two(room, "joined", all_at_once)
        assert got.finals == [("all done", [got.ann, got.bob])]
        assert len(got.seen) == 2  # 런은 그 답으로 끝난다 — 뒤의 호출은 돌지 않았다
        assert "Not executed — `complete` ends the turn" in str(got.history)

    def test_after_a_failed_call_it_waits(self, room):
        """앞의 호출이 실패한 응답의 답은 먼저 한 답도 미룬다 — 뒤의 호출도 돌지 않는다."""

        def fails_first(messages, kw):
            bob = max(_ids(messages), key=lambda i: int(i[2:]))
            return _ops(LOOK, _bobs_answer(bob), _call("shell", command="echo late"))

        got = _two(room, "joined", fails_first, _complete_all("all done"))
        assert got.finals == [("all done", [got.ann, got.bob])]
        assert "`complete` came after a call that failed" in got.seen[-1].text()
        assert "late" not in [r.get("tool") for r in got.history]
        assert not [r for r in got.history if r.get("tool") == "shell"]


def _ids(messages) -> list[str]:
    """꼬리의 열린 요청 번호."""
    items = _items(str(messages[-1]["content"]))
    return [w[1:-1] for w in items.split() if w.startswith("[u-")]


def _shape(history: list[dict]) -> list:
    """기록의 모양 — assistant 는 그 호출들, 관찰은 그 도구."""
    return [
        [o["action"] for o in r["ops"]] if r["role"] == "assistant" else r["tool"]
        for r in history
        if r["role"] == "assistant" or r.get("tool")
    ]
