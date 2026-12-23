"""이벤트 스트림의 이어받기 (F10) — 끊겼다 다시 붙은 클라이언트는 놓친 것만 받는다: 잃는 것도 겹치는 것도 없다.

번호(``seq``)는 허브가 락 안에서 준다 — 보낸 순서가 번호의 순서다. SSE ``id`` 는 ``<stream_epoch>:<seq>`` 이고, 브라우저가
마지막 것을 ``Last-Event-ID`` 로 돌려준다. 화면 쪽은 `tests/browser/test_stream_resume.py`.
"""

from __future__ import annotations

import asyncio
import json
import random
import threading
from queue import Empty

import pytest
from fastapi.testclient import TestClient

import agent_cli.render.web_hub as hub_mod
from agent_cli.render.web import WebRenderer
from agent_cli.render.web_hub import WebConnection
from agent_cli.web.server import WebServer, create_app


def _texts(events) -> list[str]:
    return [d["content"] for e, d in events if e == "user_message"]


def _names(events) -> list[str]:
    return [e for e, _ in events]


def _queued(conn: WebConnection) -> list[tuple[str, dict]]:
    out = []
    while not conn.queue.empty():
        out.append(conn.queue.get())
    return out


def _seq(data) -> int | None:
    return getattr(data, "seq", None)


class TestSeqCursor:
    def test_persistent_events_are_numbered_without_a_gap(self):
        r = WebRenderer()
        for i in range(4):
            r.push_user_message(f"m{i}")
        assert [d.seq for _, d in r.hub.events] == [1, 2, 3, 4]

    def test_progress_ticks_and_sticky_values_carry_no_number(self):
        """다음 값이 덮는 것들 — 클라이언트의 커서는 이어받을 수 있는 마지막 이벤트에 머문다."""
        r = WebRenderer()
        conn = WebConnection(id="c1")
        r.hub.register(conn)
        r.stream_chunk("tok")
        r.thinking_chunk("hm")
        r.tool_call_chunk("{")
        r.worker_busy()
        got = _queued(conn)
        assert _names(got) == [
            "stream_tick",
            "thinking_tick",
            "tool_tick",
            "worker_state",
        ]
        assert [_seq(d) for _, d in got] == [None] * 4
        r.push_user_message("m0")
        assert _seq(_queued(conn)[0][1]) == 1

    def test_live_delivery_carries_the_same_number_as_the_buffer(self):
        r = WebRenderer()
        conn = WebConnection(id="c1")
        r.hub.register(conn)
        r.push_user_message("hello")
        ((_, live),) = _queued(conn)
        assert live.seq == r.hub.events[-1][1].seq == 1

    def test_the_number_is_not_in_the_body(self):
        """바깥 프로그램이 읽는 필드는 그대로다."""
        r = WebRenderer()
        r.push_user_message("hello")
        data = r.hub.events[-1][1]
        assert set(data) == set(json.loads(data.json_str)) == {"content", "ts"}

    def test_a_cursor_brings_only_newer_events(self):
        r = WebRenderer()
        for i in range(5):
            r.push_user_message(f"m{i}")
        snap = r.hub.register(WebConnection(id="c1"), after=2)
        assert _texts(snap) == ["m2", "m3", "m4"]
        assert snap[0] == ("identity", {"conn_id": "c1", "resumed": True})
        assert not {"replay_reset", "transcript_truncated"} & set(_names(snap))

    def test_sticky_state_comes_on_every_path(self):
        r = WebRenderer()
        r.push_user_message("m0")
        r.worker_busy()
        r.queue_state([{"id": "1", "nickname": "n", "conn_id": "x", "text": "t"}])
        snap = r.hub.register(WebConnection(id="c1"), after=1)
        assert _names(snap) == [
            "identity",
            "worker_state",
            "queue",
            "viewers",
            "snapshot_end",
        ]

    def test_a_cursor_before_the_first_event_brings_everything(self):
        r = WebRenderer()
        for i in range(3):
            r.push_user_message(f"m{i}")
        snap = r.hub.register(WebConnection(id="c1"), after=0)
        assert _texts(snap) == ["m0", "m1", "m2"]
        assert "replay_reset" not in _names(snap)

    def test_a_replayed_event_keeps_the_fields_the_page_routes_on(self):
        r = WebRenderer()
        r.push_user_message("m0")
        r.begin_scope(task_id="t7", kind="run", label="code-analyst")
        r.final("from the sub-agent", turn=3)
        r.end_scope(task_id="t7", kind="run")
        snap = r.hub.register(WebConnection(id="c1"), after=2)
        card = next(d for e, d in snap if e == "assistant_turn")
        assert (card["task_id"], card["turn"]) == ("t7", 3)

    def test_a_first_connect_is_as_before(self):
        r = WebRenderer()
        r.push_user_message("m0")
        r.status("info", "a passing line")
        snap = r.hub.register(WebConnection(id="c1"))
        assert _names(snap) == ["identity", "user_message", "viewers", "snapshot_end"]
        assert snap[0][1] == {"conn_id": "c1"}

    @pytest.mark.parametrize(
        ("after", "served"), [(1, False), (2, False), (3, True), (6, True), (7, False)]
    )
    def test_a_cursor_past_which_something_is_gone_starts_over(
        self, monkeypatch, after, served
    ):
        """1..6 가운데 4..6 만 남았다 — 3 까지 받은 사람에게는 이어 줄 수 있고, 2 까지면 3 을 줄 수 없다. 7 은 준 적이
        없다."""
        monkeypatch.setattr(hub_mod, "_EVENT_BUFFER_MAX", 3)
        r = WebRenderer()
        for i in range(1, 7):
            r.push_user_message(f"m{i}")
        snap = r.hub.register(WebConnection(id="c1"), after=after)
        if served:
            assert snap[0][1] == {"conn_id": "c1", "resumed": True}
            assert _texts(snap) == [f"m{i}" for i in range(after + 1, 7)]
            assert not {"replay_reset", "transcript_truncated"} & set(_names(snap))
        else:
            assert snap[:3] == [
                ("identity", {"conn_id": "c1"}),
                ("replay_reset", {"reason": "cursor unavailable"}),
                ("transcript_truncated", {"omitted": 3}),
            ]
            assert _texts(snap) == ["m4", "m5", "m6"]

    def test_the_end_of_the_snapshot_says_how_far_the_room_is(self):
        """제 번호가 아니라 방의 마지막 번호다 — 지나간 이벤트도 센다. 번호는 늘지 않는다."""
        r = WebRenderer()
        assert r.hub.register(WebConnection(id="c1"))[-1][1].seq == 0  # 빈 방
        r.push_user_message("m0")
        r.status("info", "a passing line")
        for conn, after in (("c2", None), ("c3", 1), ("c4", 9)):
            snap = r.hub.register(WebConnection(id=conn), after=after)
            assert snap[-1][0] == "snapshot_end"
            assert snap[-1][1].seq == r.hub._seq == 2

    def test_someone_cut_off_in_an_empty_room_misses_nothing(self):
        """받은 이벤트가 하나도 없어도 커서가 있다 — 그 사이의 지나간 줄은 새로 온 사람으로 받으면 없는 것이다."""
        r = WebRenderer()
        cursor = r.hub.register(WebConnection(id="c1"))[-1][1].seq
        r.compaction(phase="start", old_tokens=9000)
        r.status("info", "while away")
        r.push_user_message("m0")
        snap = r.hub.register(WebConnection(id="c2"), after=cursor)
        assert snap[0][1]["resumed"] is True
        assert [e for e, d in snap[:-1] if _seq(d) is not None] == [
            "compaction",
            "status",
            "user_message",
        ]

    def test_a_late_joiner_is_not_told_what_passed_before(self):
        r = WebRenderer()
        r.push_user_message("m0")
        r.status("info", "before they came")
        cursor = r.hub.register(WebConnection(id="c1"))[-1][1].seq
        r.status("info", "while away")
        snap = r.hub.register(WebConnection(id="c2"), after=cursor)
        assert [d["message"] for e, d in snap if e == "status"] == ["while away"]

    def test_a_foreign_cursor_starts_over_even_with_nothing_to_replay(self):
        """다시 뜬 빈 방 — 재생할 것이 없어도 그 화면에는 옛 세션이 있다."""
        r = WebRenderer()
        snap = r.hub.register(WebConnection(id="c1"), after=-1)
        assert _names(snap)[:2] == ["identity", "replay_reset"]
        assert "resumed" not in snap[0][1]


class TestPassingEvents:
    """버퍼에 남지 않는 이벤트 — 새로 온 사람은 받지 않지만, 이어받는 사람은 받는다(끊기지 않은 화면은 그렸다)."""

    def test_a_resumed_client_gets_them_in_order(self):
        r = WebRenderer()
        r.push_user_message("m1")
        r.compaction(phase="start", old_tokens=9)
        r.push_user_message("m2")
        r.compaction(phase="done", old_tokens=9, new_tokens=3)
        r.stream_chunk("tok")
        r.push_user_message("m3")
        snap = r.hub.register(WebConnection(id="c1"), after=1)
        numbered = [(e, d) for e, d in snap[:-1] if _seq(d)]
        assert _names(numbered) == [
            "compaction",
            "user_message",
            "compaction",
            "user_message",
        ]
        assert [d.seq for _, d in numbered] == [2, 3, 4, 5]

    def test_the_log_is_bounded_and_what_fell_off_is_not_skipped_in_silence(
        self, monkeypatch
    ):
        monkeypatch.setattr(hub_mod, "_CATCH_UP_MAX", 2)
        r = WebRenderer()
        r.push_user_message("m1")
        for i in range(2, 6):
            r.status("info", f"line {i}")  # 2..5 — 4, 5 만 남는다
        assert len(r.hub._catch_up) == 2
        assert "replay_reset" in _names(r.hub.register(WebConnection(id="a"), after=2))
        snap = r.hub.register(WebConnection(id="b"), after=3)
        assert [d["message"] for e, d in snap if e == "status"] == ["line 4", "line 5"]

    def test_the_oldest_gap_of_the_two_logs_counts(self, monkeypatch):
        """한 기록에서 늦은 것이 밀려난 뒤 다른 기록에서 이른 것이 밀려나도 — 늦은 쪽이 기준이다."""
        monkeypatch.setattr(hub_mod, "_CATCH_UP_MAX", 1)
        monkeypatch.setattr(hub_mod, "_EVENT_BUFFER_MAX", 1)
        r = WebRenderer()
        r.push_user_message("m1")
        r.status("info", "2")
        r.status("info", "3")  # 2 가 밀린다
        r.push_user_message("m4")  # 1 이 밀린다
        assert "replay_reset" in _names(r.hub.register(WebConnection(id="a"), after=1))
        assert "replay_reset" not in _names(
            r.hub.register(WebConnection(id="b"), after=2)
        )

    def test_a_kill_missed_while_away_still_clears_the_window(self):
        """에이전트의 창을 비운 것(``agent_cleared``)을 놓치면 되살릴 때의 재생이 옛 줄 밑에 겹쳐 선다."""
        r = WebRenderer()
        r.agent_message(key="a1", direction="in", author="user", text="old")
        away = r.hub._seq
        r.clear_agent_conversation("a1")
        r.agent_message(key="a1", direction="in", author="user", text="old")
        snap = r.hub.register(WebConnection(id="c1"), after=away)
        assert [e for e, d in snap[:-1] if _seq(d)] == [
            "agent_cleared",
            "agent_msg",
        ]
        # 새로 온 사람에게는 전과 같다
        fresh = r.hub.register(WebConnection(id="c2"))
        assert [e for e, d in fresh[:-1] if _seq(d)] == ["agent_msg"]

    def test_a_band_that_went_down_while_away_goes_down(self):
        r = WebRenderer()
        r.wait_in_place(True, [{"id": "r-9", "from": "agent:a"}])
        r.stale_loop({"turns_without_new": 4})
        r.stream_stall(kind="wait", elapsed_s=30, limit_s=60)
        away = r.hub._seq
        r.wait_in_place(False, [])
        r.stale_loop({"turns_without_new": 0})
        r.stream_stall(kind="clear")
        r.wait_in_place(True, [{"id": "r-10", "from": "agent:b"}])
        snap = r.hub.register(WebConnection(id="c1"), after=away)
        assert _names(snap) == [
            "identity",
            "waiting_in_place",
            "stuck",
            "stream_stall",
            "waiting_in_place",  # 다시 선 것 — 스티키는 뒤에 온다
            "viewers",
            "snapshot_end",
        ]
        assert [d["waiting"] for e, d in snap if e == "waiting_in_place"] == [
            False,
            True,
        ]


class TestParseCursor:
    def test_none_and_blank_mean_no_cursor(self):
        hub = WebRenderer().hub
        assert [hub.parse_cursor(raw) for raw in (None, "", "   ")] == [None] * 3

    def test_its_own_ids_and_bare_numbers_are_positions(self):
        hub = WebRenderer().hub
        assert hub.parse_cursor(f"{hub.stream_epoch}:12") == 12
        assert hub.parse_cursor("7") == 7

    def test_another_process_is_refused(self):
        hub, other = WebRenderer().hub, WebRenderer().hub
        assert hub.stream_epoch != other.stream_epoch
        assert hub.parse_cursor(f"{other.stream_epoch}:12") == -1

    @pytest.mark.parametrize("raw", ["not-a-number", ":3", "-3", "9" * 5000, "1.5"])
    def test_garbage_is_refused(self, raw):
        hub = WebRenderer().hub
        assert hub.parse_cursor(raw) == -1
        assert hub.parse_cursor(f"{hub.stream_epoch}:{raw}") == -1


class TestTakingANameBack:
    """끊겼다 붙은 페이지가 뽑아 받았던 이름을 되찾는다 — 열려 있는 다른 사람이 쓰고 있으면 아니다."""

    @staticmethod
    def _room() -> tuple:
        """``c`` 가 끊긴 사이 새로 온 사람이 그 이름을 받았고, ``c`` 가 새 접속 ``c2`` 로 돌아왔다."""
        hub = WebRenderer().hub
        old = WebConnection(id="c1")
        hub.register(old)
        name = hub.nickname_for("c1")
        return hub, old, name

    def test_a_free_name_comes_back(self):
        hub, old, name = self._room()
        hub.unregister(old)
        hub.register(WebConnection(id="c2"))
        assert hub.set_nickname("c2", name, back_from=["c1"]) is True
        assert hub.nickname_for("c2") == name

    def test_a_name_a_newcomer_holds_stays_theirs(self):
        hub, old, name = self._room()
        hub.unregister(old)
        hub.register(WebConnection(id="new"))
        hub.set_nickname("new", name)
        hub.register(WebConnection(id="c2"))
        given = hub.nickname_for("c2")
        assert hub.set_nickname("c2", name, back_from=["c1"]) is False
        assert (hub.nickname_for("c2"), hub.nickname_for("new")) == (given, name)

    def test_my_own_connection_that_has_not_closed_yet_is_not_someone_else(self):
        """서버는 끊긴 줄을 늦게 안다 — 그동안 옛 접속이 이름을 단 채 명단에 있다."""
        hub, _old, name = self._room()
        hub.register(WebConnection(id="c2"))
        assert hub.set_nickname("c2", name, back_from=[]) is False
        assert hub.set_nickname("c2", name, back_from=["c1"]) is True

    def test_a_connection_that_is_gone_takes_nothing(self):
        """되찾는 말이 가는 동안 다시 끊겼다 — 없는 접속의 이름으로 남아 다음 접속을 막지 않는다."""
        hub, old, name = self._room()
        hub.unregister(old)
        assert hub.set_nickname("c2", name, back_from=["c1"]) is False
        assert hub.nickname_for("c2") == "?"

    def test_a_chosen_name_is_theirs_even_if_it_is_taken(self):
        hub, _old, name = self._room()
        hub.register(WebConnection(id="c2"))
        assert hub.set_nickname("c2", name) is True

    def test_the_route_hands_it_on(self):
        renderer = WebRenderer()
        client = TestClient(
            create_app(WebServer(renderer, token="t")), base_url="http://127.0.0.1"
        )
        for conn in ("c1", "c2"):
            renderer.hub.register(WebConnection(id=conn))
        name = renderer.hub.nickname_for("c1")

        def ask(**more) -> bool:
            body = {"conn_id": "c2", "name": name, **more}
            return client.post("/api/nickname?token=t", json=body).json()["ok"]

        assert ask(back_from=[]) is ask(back_from=["zz", 7, None]) is False
        assert ask(back_from=["c1"]) is True
        assert ask() is ask(back_from=7) is True  # 목록이 아니면 고른 이름이다


class _Page:
    """끊겼다 붙기를 되풀이하는 브라우저 — 받은 번호의 마지막 것을 커서로 돌려준다."""

    def __init__(self, hub):
        self.hub = hub
        self.got: list[tuple[int, str]] = []
        self.cursor: int | None = None
        self.joined = 0  # 새로 온 사람으로 받은 마지막 번호
        self.resets = 0

    def visit(self, take: int) -> None:
        """붙어서 ``take`` 개까지 받고 끊긴다 — 스냅샷의 도중일 수도 있다. 못 받은 것은 버려진다. 더 오지 않으면 거기서
        끊긴다."""
        conn = WebConnection(id=f"p{random.random()}")
        newcomer = self.cursor is None
        snapshot = self.hub.register(conn, after=self.cursor)
        self.resets += "replay_reset" in _names(snapshot)
        for _ in range(take):
            try:
                event, data = (
                    snapshot.pop(0) if snapshot else conn.queue.get(timeout=0.05)
                )
            except Empty:
                break
            if _seq(data) is not None:
                self.cursor = data.seq
                if event != "snapshot_end":  # 제 번호가 없다 — 방의 마지막 번호다
                    self.got.append((data.seq, event))
        if newcomer:
            self.joined = self.cursor or 0
        self.hub.unregister(conn)


class TestSeqAllocationOrderUnderConcurrency:
    """번호는 팬아웃과 같은 락 안에서 준다 — 함께 도는 턴이 동시에 내도 번호·버퍼·보낸 순서가 하나다."""

    @staticmethod
    def _hammer(r: WebRenderer, *, threads: int = 8, per: int = 60) -> list:
        gate = threading.Barrier(threads)

        def worker(k: int) -> None:
            gate.wait()
            for i in range(per):
                r.push_user_message(f"w{k}-{i}")
                if i % 3 == 0:
                    r.status("info", f"w{k}-{i}")
                if i % 5 == 0:
                    r.stream_chunk("x")
                if i % 7 == 0:
                    r.worker_busy()

        ts = [threading.Thread(target=worker, args=(k,)) for k in range(threads)]
        for t in ts:
            t.start()
        return ts

    def test_buffer_live_and_number_orders_are_one(self):
        r = WebRenderer()
        a, b = WebConnection(id="a"), WebConnection(id="b")
        r.hub.register(a)
        r.hub.register(b)
        for t in self._hammer(r):
            t.join()
        seen = [
            [(d.seq, e) for e, d in _queued(conn) if _seq(d) is not None]
            for conn in (a, b)
        ]
        assert seen[0] == seen[1]
        assert [s for s, _ in seen[0]] == list(range(1, r.hub._seq + 1))
        kept = [d.seq for _, d in r.hub.events]
        assert kept == [s for s, e in seen[0] if e == "user_message"]

    @pytest.mark.parametrize("seed", range(5))
    def test_a_page_that_keeps_falling_off_misses_and_doubles_nothing(self, seed):
        """여덟 스레드가 내는 동안 끊겼다 붙기를 되풀이한다 — 끝에 받은 것은 끊긴 적 없는 화면이 받은 것 그대로다."""
        r = WebRenderer()
        steady = WebConnection(id="steady")
        r.hub.register(steady)
        page, rng = _Page(r.hub), random.Random(seed)
        ts = self._hammer(r)
        while any(t.is_alive() for t in ts):
            page.visit(rng.randrange(0, 40))
        while page.cursor != r.hub._seq:
            page.visit(rng.randrange(1, 40))
        assert page.resets == 0
        sent = [(d.seq, e) for e, d in _queued(steady) if _seq(d) is not None]
        assert len(sent) == r.hub._seq == 8 * (60 + 20)
        assert len(page.got) == len(set(page.got))
        # 새로 온 사람으로 받은 데까지는 지나간 이벤트가 없다 — 그 뒤로는 하나도 빠지지 않는다
        assert page.got == [
            (n, e) for n, e in sent if n > page.joined or (n, e) in page.got
        ]
        assert {e for n, e in sent if (n, e) not in page.got} <= {"status"}


async def _snapshot(gen) -> list[dict]:
    """제너레이터가 라이브 대기에 들기 전까지 준 것 — 첫 재생."""
    out = []
    while not out or out[-1]["event"] != "snapshot_end":
        out.append(await asyncio.wait_for(gen.__anext__(), timeout=5))
    return out


def _said(items: list[dict]) -> list[str]:
    return [
        json.loads(i["data"])["content"] for i in items if i["event"] == "user_message"
    ]


@pytest.mark.asyncio
class TestStreamCursor:
    async def test_numbered_events_carry_an_sse_id(self):
        renderer = WebRenderer()
        server = WebServer(renderer, token="t")
        renderer.push_user_message("hello")
        renderer.worker_busy()
        gen = server.stream_events(WebConnection(id="c1"))
        try:
            snap = await _snapshot(gen)
            at = f"{renderer.hub.stream_epoch}:1"
            assert [(i["event"], i["id"]) for i in snap if "id" in i] == [
                ("user_message", at),
                ("snapshot_end", at),
            ]
            assert json.loads(snap[-1]["data"]) == {"events": len(snap) - 1}
            renderer.stream_chunk("tok")
            renderer.status("info", "passing")
            renderer.final("bye", 1)
            live = [await asyncio.wait_for(gen.__anext__(), 5) for _ in range(3)]
        finally:
            await gen.aclose()
        epoch = renderer.hub.stream_epoch
        assert [(i["event"], i.get("id")) for i in live] == [
            ("stream_tick", None),
            ("status", f"{epoch}:2"),
            ("assistant_turn", f"{epoch}:3"),
        ]

    async def test_reconnect_replays_only_the_tail(self):
        renderer = WebRenderer()
        server = WebServer(renderer, token="t")
        renderer.push_user_message("before-1")
        renderer.push_user_message("before-2")
        gen = server.stream_events(WebConnection(id="c1"))
        snap = await _snapshot(gen)
        await gen.aclose()
        cursor = [i for i in snap if i["event"] == "user_message"][-1]["id"]
        renderer.push_user_message("while-away")
        gen = server.stream_events(WebConnection(id="c2"), cursor=cursor)
        try:
            again = await _snapshot(gen)
        finally:
            await gen.aclose()
        assert _said(again) == ["while-away"]
        assert json.loads(again[0]["data"])["resumed"] is True

    async def test_a_cursor_from_another_process_starts_over(self):
        renderer = WebRenderer()
        server = WebServer(renderer, token="t")
        renderer.push_user_message("m0")
        renderer.push_user_message("m1")
        gen = server.stream_events(WebConnection(id="c1"), cursor="deadbeef:1")
        try:
            snap = await _snapshot(gen)
        finally:
            await gen.aclose()
        assert [i["event"] for i in snap[:2]] == ["identity", "replay_reset"]
        assert _said(snap) == ["m0", "m1"]


class TestStreamCursorWiring:
    """``GET /api/stream`` 은 커서를 ``Last-Event-ID`` 에서, 없으면 ``?after=`` 에서 읽는다."""

    @pytest.fixture
    def asked(self, monkeypatch):
        server = WebServer(WebRenderer(), token="t")
        seen = []

        async def fake_stream(conn, *, cursor=None):
            seen.append(cursor)
            return
            yield

        monkeypatch.setattr(server, "stream_events", fake_stream)
        client = TestClient(create_app(server), base_url="http://127.0.0.1")

        def ask(query: str, **headers) -> list:
            r = client.get(f"/api/stream?token=t{query}", headers=headers)
            assert r.status_code == 200
            return seen[-1]

        return ask

    def test_header_then_query_then_none(self, asked):
        assert asked("", **{"Last-Event-ID": "ep:5"}) == "ep:5"
        assert asked("&after=9") == "9"
        assert asked("&after=9", **{"Last-Event-ID": "ep:5"}) == "ep:5"
        assert not asked("")

    def test_the_stream_still_needs_the_token(self):
        client = TestClient(
            create_app(WebServer(WebRenderer(), token="t")),
            base_url="http://127.0.0.1",
        )
        r = client.get("/api/stream?token=wrong&after=1")
        assert r.status_code == 401
