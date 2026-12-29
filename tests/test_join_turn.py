"""F13 — 남의 열린 턴에 말을 보낸다: ``POST /api/input`` 의 ``join`` (docs/parallel-turns/PORT_DESIGN.md F13).

고정하는 것:

- 받기: 열린 턴의 id 면 줄에 서고, 턴 id 가 아니거나 명령이면 400, 열린 턴이 아니거나 턴이 없는 방이면 409 — 거절한 말은
  줄에도 번호에도 남지 않는다. 보낸 사람 자신의 턴이면 보통 말이다.
- 가는 곳: 그 턴이 다음 경계에서 받는다(자리를 새로 쓰지 않는다). 읽히기 전에 턴이 닫히면 보낸 사람의 턴이 받는다 — 남의
  턴을 새로 열지 않는다. 보낸 접속이 거둔다.
- 누구의 말인가: 대화·대기열·장부·``concurrency.jsonl`` 에 보낸 사람 그대로다.
- ``## Your turn`` 은 남이 보낸 요청이 열려 있는 동안만 그것도 이 턴의 일이라고 적는다.
- ``/api/turns`` 의 ``joined`` 는 그 턴에 답을 기다리는 요청을 둔 다른 사람들이고, 그 턴의 정지는 그 요청도 멈춘다.

차례는 사건으로 묶는다 — 잠을 자며 기다리지 않는다.
"""

from __future__ import annotations

import json
import threading

import pytest

from agent_cli import concurrency_metrics, item_ids
from agent_cli.context.manager import ContextManager
from agent_cli.loop.ledger import Ledger
from agent_cli.main_input import MAIN, JoinRefused, MainInput, TurnEnded
from agent_cli.post import envelope
from agent_cli.post.office import SYSTEM, PostOffice, TurnError
from agent_cli.render import get_renderer, set_renderer
from agent_cli.render.web import WebRenderer
from agent_cli.render.web_hub import WebConnection
from agent_cli.speaker_name import turn_name
from agent_cli.turns import TurnRegistry
from agent_cli.web.server import SERIAL_HAS_NO_TURNS, WebServer
from tests.test_parallel_pump import _call, _complete_all, _record_of, _Room
from tests.test_request_timing import METRICS, _idle, _row, _rows, _steps
from tests.test_turn_scoping import _block_of, _spy
from tests.test_web_parallel_turns import (
    _BOUND,
    _boot,
    _held_until,
    _held_until_stopped,
    _until,
)
from tests.test_web_turn_control import TOKEN, _client, _open, _parallel

PARALLEL = ("--concurrency-contract", "parallel")


def _post(server: WebServer, content: str, **body):
    return _client(server).post(
        f"/api/input?token={TOKEN}", json={"kind": "chat", "content": content, **body}
    )


def _anns_turn(max_concurrent: int = 2):
    """ann 의 턴이 열린 방 — ``(server, turns, ann 의 턴)``. bob 과 cat 도 이름이 있다."""
    server, turns = _parallel(max_concurrent=max_concurrent)
    for conn, name in (("conn-a", "ann"), ("conn-b", "bob"), ("conn-c", "cat")):
        server.renderer.hub.set_nickname(conn, name)
    server.enqueue("conn-a", "ann asks")
    turn, _stop = _open(server, turns)
    return server, turns, turn


# ── 받기와 거절 ─────────────────────────────────────────────────


class TestAccepting:
    def test_the_message_is_queued_for_that_turn_as_its_senders(self):
        server, turns, a = _anns_turn()
        assert _post(server, "also this", conn_id="conn-b", join=a.id).json() == {
            "accepted": True
        }
        (item,) = server.queue_snapshot()
        assert (item["conn_id"], item["nickname"], item["joins"]) == (
            "conn-b",
            "bob",
            a.id,
        )
        # 턴을 열지도, 기다리는 사람으로 세지도 않는다 — ann 의 턴이 받는다
        assert turns.open_next(timeout=0) is None
        assert server.turns_view()["waiting"] == []
        (env,) = server.main_input.post.absorb(MAIN, origin_turn=a.id)
        assert (env.id, env.text) == (item["id"], "also this")

    @pytest.mark.parametrize(
        "join", ["", "u-3", "t-", "t-x", "t-0", "t-1 ", 5, True, ["t-1"], {}]
    )
    def test_a_value_that_is_no_turn_id(self, join):
        server, _turns, _a = _anns_turn()
        r = _post(server, "x", conn_id="conn-b", join=join)
        assert r.status_code == 400
        assert r.json()["detail"] == "join must be the id of a turn (t-N)"
        assert server.queue_snapshot() == []

    @pytest.mark.parametrize("closed", [False, True], ids=["unknown", "ended"])
    def test_a_turn_that_is_not_open_is_409_and_leaves_nothing(self, closed, tmp_path):
        server, turns, a = _anns_turn()
        if closed:
            turns.close(a.id)
        concurrency_metrics.enable(tmp_path)
        before = item_ids.number_of(item_ids.next_id(item_ids.USER))
        r = _post(server, "x", conn_id="conn-b", join=a.id if closed else "t-9999")
        assert r.status_code == 409
        assert r.json()["detail"].startswith("no such open turn")
        assert server.queue_snapshot() == []
        assert item_ids.number_of(item_ids.next_id(item_ids.USER)) == before + 1
        assert not (tmp_path / concurrency_metrics.FILE_NAME).exists()
        assert concurrency_metrics._requests == {}

    @pytest.mark.parametrize("command", ["/help", "/approve c-1", "/compact"])
    def test_a_command_does_not_join(self, command):
        server, _turns, a = _anns_turn()
        r = _post(server, command, conn_id="conn-b", join=a.id)
        assert r.status_code == 400
        assert r.json()["detail"].startswith("a slash command cannot join a turn")
        assert server.queue_snapshot() == []
        assert _post(server, command, conn_id="conn-b").status_code == 200

    def test_a_blank_message_does_not_join(self):
        server, _turns, a = _anns_turn()
        assert _post(server, "  ", conn_id="conn-b", join=a.id).status_code == 400
        assert server.queue_snapshot() == []

    @pytest.mark.parametrize("refuse", [False, True], ids=["serial", "reject"])
    def test_a_room_without_turns_says_so(self, refuse):
        server = WebServer(WebRenderer(), token=TOKEN, refuse_when_busy=refuse)
        for text in ("x", "/approve c-1"):
            r = _post(server, text, conn_id="conn-b", join="t-1")
            assert r.status_code == 409 and r.json()["detail"] == SERIAL_HAS_NO_TURNS
        assert server.queue_snapshot() == []

    @pytest.mark.parametrize(
        "who", [{"conn_id": "tab-1"}, {"conn_id": "tab-2", "viewer": "v1"}]
    )
    def test_joining_your_own_turn_is_an_ordinary_message(self, who):
        """같은 사람의 다른 탭도 그 사람이다."""
        server, turns = _parallel()
        server.enqueue("tab-1", "mine", viewer="v1")
        mine, _stop = _open(server, turns)
        for text, sender in (
            ("more", {"conn_id": "tab-1", "viewer": "v1"}),
            ("again", who),
        ):
            r = _post(server, text, join=mine.id, **{"viewer": "v1", **sender})
            assert r.status_code == 200
        assert [i.get("joins") for i in server.queue_snapshot()] == [None, None]
        assert len(server.main_input.post.absorb(MAIN, origin_turn=mine.id)) == 2

    def test_no_join_is_as_before(self):
        server, turns, _a = _anns_turn()
        assert _post(server, "x", conn_id="conn-b", join=None).status_code == 200
        (item,) = server.queue_snapshot()
        assert "joins" not in item
        assert turns.open_next(timeout=0)[0].owner == "conn-b"

    def test_the_door_and_the_office_refuse_by_themselves(self):
        """웹을 지나지 않는 부르는 쪽도 같다 — 창구는 닫힌 턴에 보낸 봉투를 넣지 않는다."""
        box = MainInput(PostOffice())
        TurnRegistry(box.post, MAIN, max_concurrent=2)
        with pytest.raises(JoinRefused):
            box.enqueue("b", "x", origin_turn="", join="main")
        with pytest.raises(TurnEnded):
            box.enqueue("b", "x", origin_turn="", join="t-1")
        env = envelope.words("u-1", "user:b", MAIN, "x", origin_turn="", joins="t-1")
        with pytest.raises(TurnError):
            box.post.deliver(env)
        assert box.post.queued(MAIN) == ()


# ── 가는 곳 ─────────────────────────────────────────────────────


class TestWhereItGoes:
    def test_the_sender_keeps_a_turn_of_their_own(self):
        """bob 의 턴도 열려 있다 — 보낸 말은 ann 의 턴에, 보통 말은 bob 의 턴에. 순서는 도착 순서다."""
        server, turns, a = _anns_turn()
        server.enqueue("conn-b", "bob's own")
        b, _stop = _open(server, turns)
        for conn, text, join in (
            ("conn-b", "one", a.id),
            ("conn-a", "two", None),
            ("conn-b", "three", None),
            ("conn-b", "four", a.id),
        ):
            server.enqueue(conn, text, join=join)
        post = server.main_input.post
        assert [e.text for e in post.words_for(MAIN, origin_turn=a.id)] == [
            "one",
            "two",
            "four",
        ]  # ann 의 제자리 대기(`wait`)도 이것에 깬다
        assert [e.text for e in post.absorb(MAIN, origin_turn=b.id)] == ["three"]
        assert [e.text for e in post.absorb(MAIN, origin_turn=a.id)] == [
            "one",
            "two",
            "four",
        ]
        post.check_consistency()

    def test_it_needs_no_free_turn(self):
        """상한이 차도 열린 턴에 들어간다 — 그 말의 사람은 턴을 기다리지 않는다."""
        server, _turns, a = _anns_turn(max_concurrent=1)
        server.enqueue("conn-b", "joins", join=a.id)
        server.enqueue("conn-c", "waits")
        assert [w["label"] for w in server.turns_view()["waiting"]] == ["cat"]

    def test_a_system_turn_can_be_joined(self):
        server, turns = _parallel()
        server.main_input.post.deliver(envelope.system("m-1", "job", MAIN, "done"))
        turn, _opened = server.main_input.wait_to_open_turn(turns, timeout=0)
        assert turn.owner == SYSTEM
        r = _post(server, "look at this too", conn_id="conn-b", join=turn.id)
        assert r.status_code == 200
        (env,) = server.main_input.post.absorb(MAIN, origin_turn=turn.id)
        assert env.turn_owner == "conn-b"


class TestTheTurnEndsFirst:
    """받았지만 그 턴이 읽지 못한 말 — 보낸 사람의 말로 돌아간다."""

    def test_it_opens_the_senders_own_turn(self, tmp_path):
        server, turns, a = _anns_turn()
        concurrency_metrics.enable(tmp_path)
        said = server.enqueue("conn-b", "too late", join=a.id)
        turns.close(a.id)
        assert ["joins" in i for i in server.queue_snapshot()] == [False]
        turn, opened = server.main_input.wait_to_open_turn(turns, timeout=0)
        assert turn.owner == "conn-b"
        assert opened["message"]["id"] == said["id"]
        assert "joins" not in opened["message"]
        assert turns.open_next(timeout=0) is None  # ann 의 턴이 새로 열리지 않는다
        rows = (tmp_path / concurrency_metrics.FILE_NAME).read_text("utf-8")
        row = json.loads(rows.splitlines()[-1])
        assert (row["phase"], row["turn"], row["joined"], row["conn"]) == (
            "dispatch",
            turn.id,
            False,
            "conn-b",
        )

    def test_it_goes_to_the_senders_open_turn(self):
        server, turns, a = _anns_turn()
        server.enqueue("conn-b", "bob's own")
        b, _stop = _open(server, turns)
        server.enqueue("conn-b", "too late", join=a.id)
        turns.close(a.id)
        assert turns.open_next(timeout=0) is None
        (env,) = server.main_input.post.absorb(MAIN, origin_turn=b.id)
        assert env.text == "too late" and env.joins == ""

    def test_the_words_keep_their_order(self):
        """돌아온 말은 도착한 자리 그대로다 — bob 이 1·2·3 을 이 차례로 말했다."""
        server, turns, a = _anns_turn()
        for conn, text, join in (
            ("conn-b", "1", a.id),
            ("conn-c", "cat's", None),
            ("conn-b", "2", None),
            ("conn-b", "3", a.id),
        ):
            server.enqueue(conn, text, join=join)
        before = [i["id"] for i in server.queue_snapshot()]
        turns.close(a.id)
        assert [i["id"] for i in server.queue_snapshot()] == before
        turn, opened = server.main_input.wait_to_open_turn(turns, timeout=0)
        rest = server.main_input.post.absorb(MAIN, origin_turn=turn.id)
        assert [opened["message"]["text"], *[e.text for e in rest]] == ["1", "2", "3"]

    def test_a_later_turn_of_the_same_person_does_not_take_it(self):
        """ann 의 다음 턴이 먼저 열려도 bob 의 말은 bob 의 것이다."""
        server, turns, a = _anns_turn()
        server.enqueue("conn-a", "/help")
        server.enqueue("conn-b", "too late", join=a.id)
        turns.close(a.id)
        again, _stop = _open(server, turns)
        assert again.owner == "conn-a"
        assert server.main_input.post.absorb(MAIN, origin_turn=again.id) == ()
        assert turns.open_next(timeout=0)[0].owner == "conn-b"

    def test_another_turn_closing_does_not_touch_it(self):
        server, turns, a = _anns_turn()
        server.enqueue("conn-b", "bob's own")
        b, _stop = _open(server, turns)
        server.enqueue("conn-b", "for ann's", join=a.id)
        turns.close(b.id)
        assert [i["joins"] for i in server.queue_snapshot()] == [a.id]
        assert turns.open_next(timeout=0) is None


class TestWithdrawing:
    def test_only_the_sending_connection_takes_it_back(self, tmp_path):
        server, turns, a = _anns_turn()
        concurrency_metrics.enable(tmp_path)
        said = server.enqueue("conn-b", "never mind", join=a.id)

        def cancel(conn: str) -> bool:
            body = {"conn_id": conn, "id": said["id"]}
            r = _client(server).post(f"/api/queue/cancel?token={TOKEN}", json=body)
            return r.json()["cancelled"]

        assert cancel("conn-a") is False  # 턴의 사람도 남의 말은 못 거둔다
        assert cancel("conn-b") is True
        assert server.main_input.post.absorb(MAIN, origin_turn=a.id) == ()
        turns.close(a.id)
        assert turns.open_next(timeout=0) is None
        rows = (tmp_path / concurrency_metrics.FILE_NAME).read_text("utf-8")
        row = json.loads(rows.splitlines()[-1])
        assert (row["phase"], row["reason"]) == ("ended", "withdrawn")


# ── 모델이 읽는 안내 ────────────────────────────────────────────


class TestTurnBlock:
    def _ledger(self) -> Ledger:
        ledger = Ledger()
        ledger.add_request("u-1", "ann", "fix the parser")
        return ledger

    def test_a_joined_request_is_this_turns_work_until_it_is_answered(self):
        ledger = self._ledger()
        before = ledger.turn_block("ann")
        ledger.add_request("u-2", "bob", "and add a test", joined=True)
        assert ledger.turn_block("ann") == (
            "## Your turn\n"
            "Several people share this conversation. This turn answers one person's "
            "request, quoted here:\n"
            "> [ann]: fix the parser\n"
            "Another person sent a request into this turn: every request in "
            "`## Open Items` is this turn's work, whoever wrote it. Act on all of "
            "them and answer each one.\n"
            "Requests from other people that are not listed there are handled by "
            "other turns: read them as context, and do not carry them out here."
        )
        assert '[u-2] (bob) "and add a test"' in ledger.block()
        ledger.settle({"u-2"})
        assert ledger.turn_block("ann") == before

    def test_the_same_persons_message_changes_nothing(self):
        ledger = self._ledger()
        before = ledger.turn_block("ann")
        ledger.add_request("u-2", "ann", "and add a test")
        assert ledger.turn_block("ann") == before

    def test_a_system_turn_reads_as_before(self):
        plain, joined = Ledger(), Ledger()
        plain.add_request("u-2", "bob", "look")
        joined.add_request("u-2", "bob", "look", joined=True)
        assert joined.turn_block(None) == plain.turn_block(None)

    def test_the_final_cards_requests_keep_their_shape(self):
        ledger = self._ledger()
        ledger.add_request("u-2", "bob", "x", joined=True)
        assert [sorted(r) for r in ledger.requests] == [["author", "id", "text"]] * 2


# ── 조립한 방 (대본 공급자) ─────────────────────────────────────


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = get_renderer()
    try:
        yield lambda scripts, **kw: _Room(tmp_path, scripts, **kw)
    finally:
        set_renderer(before)


def _join(r: _Room, conn: str, text: str, nickname: str) -> dict:
    """``nickname`` 이 ann 의 열린 턴에 말을 보낸다."""
    (a,) = [t.id for t in r.main_input.post.turns() if t.owner == "conn-a"]
    r.surface.names[conn] = nickname
    return r.main_input.enqueue(conn, text, nickname=nickname, origin_turn="", join=a)


class TestAssembled:
    def test_one_turn_answers_both_while_another_runs_beside_it(self, room):
        """ann 의 턴이 도는 동안 bob 이 그 턴에 보내고 cat 은 제 턴을 연다 — ann 의 턴 하나가 둘 다 답하고, cat 의 턴은 그
        사이에 끝난다."""
        box: dict = {}

        def bob_joins(messages, kw):
            r = box["r"]
            box["bob"] = _join(r, "conn-b", "TASK-B add a test", "bob")
            r.say("conn-c", "TASK-C what is this?", "cat")
            _until(lambda: "conn-c" in r.provider.turn_of, "cat's turn runs beside it")
            _until(lambda: len(r.surface.ended) == 1, "cat's turn ends")
            return _call("read_file", path="nope.txt")

        with room({"conn-a": [bob_joins, _complete_all("both done")]}) as r:
            box["r"] = r
            seen = _spy(r.provider, r.main_input.post)
            ann = r.say("conn-a", "TASK-A fix it", "ann")
            _until(lambda: len(r.surface.ended) == 2, "both turns end")
            _until(lambda: r.main_input.post.turns() == (), "the turns close")
            history = r.history()
        assert r.errors == [] and r.surface.failures == []
        turn_of, bob = r.provider.turn_of, box["bob"]
        assert "conn-b" not in turn_of  # bob 의 턴은 열리지 않았다
        ended = r.surface.turns_ended()
        assert ended[turn_of["conn-a"]].success
        assert ended[turn_of["conn-a"]].human_requests == (ann["id"], bob["id"])
        assert len(ended[turn_of["conn-c"]].human_requests) == 1
        # 대화에는 bob 의 말로, ann 의 턴의 기록으로 남는다
        record = _record_of(history, "TASK-B add a test")
        assert (record["author"], record["request_id"], record["origin_turn"]) == (
            "bob",
            bob["id"],
            turn_of["conn-a"],
        )
        # 대화를 나눠 쓰는 턴마다 누구의 일인지 읽는다 — 화면과 검색은 떼고 보인다
        assert record["content"] == "[bob, into ann's turn]: TASK-B add a test"
        assert (record["into"], record["text"]) == ("ann's turn", "TASK-B add a test")
        # 그 턴의 둘째 호출만 그것을 제 일로 듣는다 — cat 의 턴은 예전 글 그대로다
        first, second = [q for q in seen if q.owner == "conn-a"]
        assert "sent a request into this turn" not in first.block
        assert "sent a request into this turn" in second.block
        assert f'[{bob["id"]}] (bob) "TASK-B add a test"' in second.last
        (cats,) = [q for q in seen if q.owner == "conn-c"]
        assert "sent a request into this turn" not in _block_of(cats.last)

    def test_the_turn_answers_without_reading_it(self, room):
        """bob 의 말이 ann 의 마지막 모델 호출 중에 온다 — ann 의 턴은 그것을 읽을 경계 없이 끝난다. bob 의 턴이 받는다."""
        box: dict = {}

        def bob_joins_too_late(messages, kw):
            box["bob"] = _join(box["r"], "conn-b", "TASK-B add a test", "bob")
            return _complete_all("A done")(messages, kw)

        with room({"conn-a": [bob_joins_too_late]}) as r:
            box["r"] = r
            ann = r.say("conn-a", "TASK-A fix it", "ann")
            _until(lambda: len(r.surface.ended) == 2, "both turns end")
            history = r.history()
        assert r.errors == [] and r.surface.failures == []
        turn_of, ended = r.provider.turn_of, r.surface.turns_ended()
        assert set(turn_of) == {"conn-a", "conn-b"} and len(ended) == 2
        assert ended[turn_of["conn-a"]].human_requests == (ann["id"],)
        assert ended[turn_of["conn-b"]].human_requests == (box["bob"]["id"],)
        record = _record_of(history, "TASK-B add a test")
        assert record["origin_turn"] == turn_of["conn-b"]
        # 받지 못한 턴을 대지 않는다
        assert record["content"] == "[bob]: TASK-B add a test" and "into" not in record

    def test_every_turn_reads_whose_work_a_joined_message_is(self, room):
        """세 사람의 턴이 함께 돌고 bob 이 ann 의 턴에 하나, 제 턴에 하나를 보낸다. bob 의 턴도 앞의 것이 ann 의 턴에
        갔음을 그 줄에서 읽고, 제 것으로 세지 않는다."""
        box: dict = {}
        all_run, taken = threading.Barrier(3), threading.Event()
        look = _call("read_file", path="nope.txt")

        def ann(messages, kw):
            all_run.wait(_BOUND)
            box["joined"] = _join(box["r"], "conn-b", "FOR-ANN", "bob")["id"]
            box["own"] = box["r"].say("conn-b", "FOR-BOB", "bob")["id"]
            return look

        def ann_again(messages, kw):
            taken.set()
            return _complete_all("A done")(messages, kw)

        def other(messages, kw):
            all_run.wait(_BOUND)
            assert taken.wait(_BOUND)
            return look

        scripts = {"conn-a": [ann, ann_again], "conn-b": [other], "conn-c": [other]}
        with room(scripts, parallel=3) as r:
            box["r"] = r
            seen = _spy(r.provider, r.main_input.post)
            for conn, name in (("conn-a", "ann"), ("conn-b", "bob"), ("conn-c", "cat")):
                r.say(conn, f"FIRST-{name}", name)
            _until(lambda: len(r.surface.ended) == 3, "all three turns end")
            history = r.history()
        assert r.errors == [] and r.surface.failures == []
        for conn, mine in (
            ("conn-a", {"joined"}),
            ("conn-b", {"own"}),
            ("conn-c", set()),
        ):
            last = [q for q in seen if q.owner == conn][-1]
            said = "\n".join(str(m["content"]) for m in last.messages)
            talk, _, tail = said.partition("## Your turn")
            assert "[bob, into ann's turn]: FOR-ANN" in talk
            assert "[bob]: FOR-ANN" not in said
            items = tail.partition("## Open Items")[2]
            assert {k for k in ("joined", "own") if f"[{box[k]}]" in items} == mine
            assert all("into" not in m for m in last.messages)  # 기록에만 있다
        assert _record_of(history, "FOR-BOB")["content"] == "[bob]: FOR-BOB"
        assert "into" not in _record_of(history, "FOR-BOB")

    @pytest.mark.parametrize(
        ("person", "name"),
        [
            ("ann", "ann's turn"),
            ("", "another person's turn"),
            (None, "a turn nobody opened"),
        ],
    )
    def test_the_turn_is_named_honestly(self, person, name):
        assert turn_name(person) == name

    def test_a_resumed_room_shows_it_as_before(self, tmp_path):
        """재개한 대화는 말머리째 모델에게 가고, 화면의 말풍선과 답한 요청은 라이브처럼 이름뿐이다."""
        ctx = ContextManager(tmp_path / "s")
        said = {"role": "user", "author": "bob", "request_id": "u-2"}
        ctx.add({**said, "content": "[bob, into ann's turn]: hi", "into": "ann's turn"})
        resumed = ContextManager(tmp_path / "s", resume=True)
        assert "[bob, into ann's turn]: hi" in str(resumed.get_messages())
        shown = WebRenderer()
        conn = WebConnection(id="late")
        shown.hub.register(conn)
        shown.replay_from_history(resumed)
        event, data = conn.queue.get(timeout=_BOUND)
        assert event == "user_message"
        assert (data["content"], data["author"]) == ("[bob]: hi", "bob")
        assert shown._replay_requests["u-2"]["text"] == "hi"

    def test_an_answer_to_one_goes_out_and_the_turn_stays_for_the_other(self, room):
        box: dict = {}
        answered: list = []

        def bob_joins(messages, kw):
            box["bob"] = _join(box["r"], "conn-b", "TASK-B add a test", "bob")
            return _call("read_file", path="nope.txt")

        def answers_bob(messages, kw):
            return _call("complete", result="B done", answers=[box["bob"]["id"]])

        with room({"conn-a": [bob_joins, answers_bob, _complete_all("A done")]}) as r:
            box["r"] = r
            final = r.renderer.final
            r.renderer.final = lambda content, *a, **kw: (
                answered.append((content.split("\n")[0], len(r.surface.ended))),
                final(content, *a, **kw),
            )
            seen = _spy(r.provider, r.main_input.post)
            r.say("conn-a", "TASK-A fix it", "ann")
            _until(lambda: len(r.surface.ended) == 1, "the turn ends")
        assert answered == [("B done", 0), ("A done", 0)]
        # bob 의 것이 닫힌 뒤의 안내는 예전 글이다
        assert "sent a request into this turn" not in seen[-1].block
        assert "> [ann]: TASK-A fix it" in seen[-1].block


# ── 실제 web 부트 — API·/api/turns·계측·정지 ────────────────────


def _api(web, method: str, path: str, **body):
    params = {"token": web.server.token}
    return web.client().request(
        method, path, params=params, **({"json": body} if body else {})
    )


def _joined(web) -> list:
    """``/api/turns`` 의 턴마다 ``(주인의 이름, [보낸 사람들의 이름])``."""
    turns = _api(web, "GET", "/api/turns").json()["turns"]
    return [(t["label"], [p["label"] for p in t.get("joined", [])]) for t in turns]


class TestOverTheApi:
    def _boot(self, tmp_path, monkeypatch, second, then) -> dict:
        """ann 의 첫 호출이 도는 동안 bob 이 API 로 그 턴에 보내고 cat 이 제 턴을 연다. ann 의 둘째 호출은 ``second`` 이고,
        그것이 도는 동안(``seen["in"]``) ``then(web, seen)`` 을 부른다."""
        first, go = threading.Event(), threading.Event()
        cat_in, cat_go = threading.Event(), threading.Event()
        seen: dict = {"in": threading.Event(), "cat_go": cat_go}

        def looks_around(messages, kw):
            first.set()
            assert go.wait(_BOUND)
            return _call("shell", command="true")

        def scenario(web):
            _idle(web)
            seen["ann"] = web.say("conn-a", "TASK-A", "ann")["id"]
            assert first.wait(_BOUND)
            (seen["turn"],) = web.server.main_input.post.turns()
            web.renderer.hub.set_nickname("conn-b", "bob")
            r = _api(
                web,
                "POST",
                "/api/input",
                kind="chat",
                content="TASK-B",
                conn_id="conn-b",
                viewer="vb",
                join=seen["turn"].id,
            )
            assert r.status_code == 200, r.text
            (item,) = web.server.queue_snapshot()
            seen["bob"] = item["id"]
            web.say("conn-c", "TASK-C", "cat")
            assert cat_in.wait(_BOUND)  # ann 의 턴 옆에서 돈다
            seen["before"] = _joined(web)
            go.set()
            assert seen["in"].wait(_BOUND)
            _until(lambda: _joined(web) != seen["before"], "the list shows bob")
            seen["during"] = _joined(web)
            then(web, seen)
            cat_go.set()
            _idle(web)
            seen["rows"] = _rows(web)

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            METRICS,
            *PARALLEL,
            scripts={
                "conn-a": [looks_around, lambda m, kw: second(seen)(m, kw)],
                "conn-c": [_held_until(cat_go, cat_in)],
            },
        )
        # bob 은 이름 없이 viewer 로만 온 사람이다 — 화면에서는 someone. 읽히기 전에는 목록에 없다
        assert seen["before"] == [("ann", []), ("cat", [])]
        assert seen["during"] == [("ann", ["someone"]), ("cat", [])]
        return seen

    def test_one_turn_answers_both_and_the_rows_name_the_sender(
        self, tmp_path, monkeypatch
    ):
        release = threading.Event()
        seen = self._boot(
            tmp_path,
            monkeypatch,
            lambda seen: _held_until(release, seen["in"]),
            lambda web, seen: release.set(),
        )
        rows, turn = seen["rows"], seen["turn"].id
        for rid in (seen["ann"], seen["bob"]):
            assert _row(rows, rid, "complete")["turn"] == turn
        got = _row(rows, seen["bob"], "dispatch")
        assert (got["turn"], got["joined"]) == (turn, True)
        for phase in ("enqueue", "dispatch", "complete"):
            row = _row(rows, seen["bob"], phase)
            assert (row["conn"], row["person"]) == ("conn-b", "vb")

    def test_stopping_the_turn_stops_both(self, tmp_path, monkeypatch):
        def stop(web, seen):
            path = f"/api/turn/{seen['turn'].id}/stop"
            assert _api(web, "POST", path, conn_id="conn-c").status_code == 200
            _until(lambda: [n for n, _ in _joined(web)] == ["cat"], "ann's turn closes")

        seen = self._boot(
            tmp_path, monkeypatch, lambda seen: _held_until_stopped(seen["in"]), stop
        )
        for rid in (seen["ann"], seen["bob"]):
            end = _row(seen["rows"], rid, "ended")
            assert (end["reason"], end["turn"]) == ("stopped", seen["turn"].id)
            assert "complete" not in _steps(seen["rows"], rid)


class TestTheList:
    def test_it_names_who_still_waits_for_an_answer_in_the_turn(self):
        """읽은 것만, 답하지 않은 것만, 사람마다 한 번 — 그 턴의 사람 자신의 말과 다른 턴은 아니다."""
        server, turns, a = _anns_turn()
        server.enqueue("conn-b", "bob's own")
        b, _stop = _open(server, turns)
        mine = server.enqueue("conn-a", "more of mine")["id"]
        said = [
            server.enqueue(conn, text, join=a.id)["id"]
            for conn, text in (("conn-c", "1"), ("conn-b", "2"), ("conn-c", "3"))
        ]

        def shown(open_ids) -> list:
            items = [{"id": i, "source": "user", "who": ""} for i in open_ids]
            snapshot = {"items": items, "budget": {"left": 8, "total": 8}}
            server.renderer.open_items(snapshot, owner="main:conn-a")
            anns, bobs = server.turns_view()["turns"]
            assert "joined" not in bobs
            return anns.get("joined", "absent")

        assert shown(said) == "absent"  # 아직 줄에 있다
        post = server.main_input.post
        post.absorb(MAIN, origin_turn=a.id)
        assert shown([mine, *said]) == [
            {"owner": "conn-c", "label": "cat", "lane": 2},
            {"owner": "conn-b", "label": "bob", "lane": 1},
        ]
        assert [e.id for e in post.joined_words(MAIN, a.id)] == said
        assert post.joined_words(MAIN, b.id) == ()
        assert [p["owner"] for p in shown(said[1:2])] == ["conn-b"]
        assert shown([]) == "absent"

    def test_a_spectator_gets_no_ids(self):
        server, _turns, a = _anns_turn()
        server.view_token = "watch-only"
        said = server.enqueue("conn-b", "x", join=a.id)
        server.main_input.post.absorb(MAIN, origin_turn=a.id)
        items = [{"id": said["id"], "source": "user", "who": "bob"}]
        server.renderer.open_items(
            {"items": items, "budget": {"left": 8, "total": 8}}, owner="main:conn-a"
        )
        r = _client(server).get("/api/turns?token=watch-only")
        assert r.status_code == 200
        (row,) = r.json()["turns"]
        assert [(p["owner"], p["label"]) for p in row["joined"]] == [("", "bob")]
        assert "conn-b" not in r.text
