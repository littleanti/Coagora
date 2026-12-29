"""병렬 방의 턴 화면 — 실브라우저 (F8, docs/parallel-turns/PORT_DESIGN.md).

두 사람의 턴이 함께 도는 방을 두 브라우저로 본다: 각 턴의 말·진행·답은 자기 카드에, ⏳/🔁 띠와 무진전 줄도 자기
카드에 서고, 칩과 목록은 누가 돌고 누가 기다리는지를 모두에게 보인다. 누구나 아무 턴을 멈추고, 누른 사람의 이름이 멈춘
턴의 카드에 남는다. 입력창 옆 Stop 은 자기 턴만, 방 전체의 정지는 "Stop everything" 하나이고 누가 눌렀는지 대화에
남는다. 스트림이 끊겼다 붙어도, 새로 열어도, 그 사이 턴이 닫혀도 같은 화면이다. 직렬 방에는 이 화면이 없다.

턴의 순서는 테스트가 쥔다(`conftest.LiveTurn` — 턴마다 자기 스레드). 기다림은 전부 화면·서버의 상태를 본다.
"""

from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from functools import partial
from typing import ClassVar

import pytest
import uvicorn

from agent_cli.main_input import person_id_refusal
from agent_cli.post import envelope
from agent_cli.render.web_hub import _CLOSE_SENTINEL
from tests.test_parallel_pump import _call
from tests.test_web_parallel_turns import _boot

MAIN = "main"
VIEWER = "localStorage.getItem('agentcli_viewer')"


def _until(page, cond, what: str, timeout: float = 10.0) -> None:
    """``cond()`` 가 참이 될 때까지 — 그동안 Playwright 를 돌린다. 읽기만 한다."""
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"never happened: {what}"
        page.wait_for_timeout(20)


@pytest.fixture
def people(browser, room):
    """``people(이름)`` — 그 이름을 기억하는 브라우저(사람) 하나가 연 페이지. 이름은 이미 서버에도 닿았다."""
    contexts = []

    def join(name: str, *, width: int = 1100, init: str = ""):
        ctx = browser.new_context(viewport={"width": width, "height": 750})
        contexts.append(ctx)
        ctx.add_init_script(
            f"try {{ localStorage.setItem('agentcli_nickname', {name!r}); }} catch (e) {{}}"
            + init
        )
        page = ctx.new_page()
        page.errors = []
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        page.goto(room.url)
        page.wait_for_selector("body:not(.loading)")
        _until(page, lambda: f"{name} (you)" in _text(page, "#viewers"), "named")
        return page

    yield join
    for ctx in contexts:
        ctx.close()


def _text(page, selector: str) -> str:
    return page.evaluate("(s) => document.querySelector(s).textContent", selector)


def _say(page, text: str) -> None:
    """입력창으로 말한다 — 서버가 받을 때까지(입력창이 빈다)."""
    page.fill("#input", text)
    page.press("#input", "Enter")
    page.wait_for_function("() => document.getElementById('input').value === ''")


def _card(page, turn):
    return page.locator(f'.card-task-group[data-kind="turn"][data-task-id="{turn.id}"]')


def _rename(page, name: str) -> None:
    page.evaluate(
        """(name) => fetch('api/nickname', {method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({conn_id: window.AGENTCLI_CONN_ID, name: name})})""",
        name,
    )


CARD_STOP = "> .task-header .turn-stop"
COPY = "> .card-copy"


def _row(page, turn):
    return page.locator(f'#turn-list .turn-row[data-turn="{turn.id}"]')


@pytest.fixture
def two(room, people):
    """ann 과 bob 의 턴이 함께 열린 방 — ``(room, ann 의 페이지, bob 의 페이지, ann 의 턴, bob 의 턴)``. 둘 다 화면에
    자기 턴을 안다(Stop 이 섰다)."""
    ann, bob = people("ann"), people("bob")
    _say(ann, "ann asks")
    a = room.open_turn()
    _say(bob, "bob asks")
    b = room.open_turn()
    for page, turn in ((ann, a), (bob, b)):
        _row(page, turn).locator(".turn-stop").wait_for()
    return room, ann, bob, a, b


def _screen(page) -> dict:
    """턴 화면의 모양 — 카드(접힘·끝남·말풍선·답·발치), 방의 띠, 칩, 목록."""
    return page.evaluate(
        """() => {
      const text = (n) => (n ? n.textContent : null);
      const shown = (n) => !!n && !n.hidden;
      return {
        cards: [...document.querySelectorAll('.card-task-group[data-kind="turn"]')].map((c) => ({
          id: c.dataset.taskId, title: text(c.querySelector('.task-title')), lane: c.dataset.lane,
          done: c.classList.contains('task-ok'),
          bubbles: [...c.querySelectorAll('.bubble')].map(text),
          finals: [...c.querySelectorAll('.final')].map(text),
          stalls: c.querySelectorAll('.stall-line').length,
          foot: shown(c.querySelector('.turn-foot')) ? text(c.querySelector('.turn-foot')) : '',
        })),
        loose: document.querySelectorAll('#messages > .card-user, #messages > .card-assistant').length,
        roomBands: [shown(document.getElementById('open-items')), shown(document.getElementById('stuck-band'))],
        chip: shown(document.getElementById('turn-chip')) ? text(document.getElementById('turn-chip')) : '',
        cardStops: [...document.querySelectorAll('.card-task-group[data-kind="turn"] > .task-header .turn-stop')]
          .filter(shown).map(text),
        rows: [...document.querySelectorAll('#turn-list .turn-row')].map((r) => [
          text(r.querySelector('.turn-id')), text(r.querySelector('.turn-who')),
          text(r.querySelector('.turn-note')), text(r.querySelector('.turn-stop')), r.dataset.lane]),
      };
    }"""
    )


def _attached_again(page, was: str) -> None:
    """스트림이 새 접속으로 다시 붙고 스냅샷이 끝났다 — ``was`` 는 앞 접속의 id."""
    _until(
        page,
        lambda: (
            page.evaluate("window.AGENTCLI_CONN_ID") not in (None, was)
            and page.locator("body:not(.loading) #conn-status.up").count() == 1
        ),
        "the page is attached again",
    )


def _drop_streams(room) -> None:
    """서버가 지금의 스트림을 모두 끊는다 — 페이지는 그대로이고 EventSource 가 스스로 다시 붙는다."""
    for conn in list(room.renderer.hub._connections):
        conn.queue.put(_CLOSE_SENTINEL)


class TestTwoTurnsAtOnce:
    def test_each_turns_words_progress_and_answer_stay_in_its_own_card(self, two):
        _room, ann, bob, a, b = two
        a.do(lambda r: r.stream_chunk("a" * 400))
        b.do(lambda r: r.stream_chunk("b" * 8000))
        for page in (ann, bob):
            _card(page, a).locator(".gen-tok", has_text="~100 tokens").wait_for()
            _card(page, b).locator(".gen-tok", has_text="~2.0K tokens").wait_for()
            assert page.locator(".gen").count() == 2
        # ann 의 답 — bob 의 진행 줄은 그대로
        a.do(lambda r: r.final("answer for ann", 1))
        for page in (ann, bob):
            _card(page, a).locator(".final", has_text="answer for ann").wait_for()
            assert _card(page, a).locator(".gen").count() == 0
            assert _card(page, b).locator(".gen").count() == 1
        b.do(lambda r: r.final("answer for bob", 1))
        for page in (ann, bob):
            _card(page, b).locator(".final", has_text="answer for bob").wait_for()
            cards = {c["id"]: c for c in _screen(page)["cards"]}
            assert [cards[a.id]["finals"], cards[b.id]["finals"]] == [
                ["answer for ann"],
                ["answer for bob"],
            ]
            assert "ann asks" in cards[a.id]["bubbles"][0]
            assert "bob asks" in cards[b.id]["bubbles"][0]
            assert _screen(page)["loose"] == 0  # 카드 밖으로 샌 말·답이 없다
            assert cards[a.id]["lane"] != cards[b.id]["lane"] != ""
            assert page.errors == []

    def test_the_chip_and_list_show_whose_turns_are_open(self, two):
        _room, ann, bob, a, b = two
        lane = {c["id"]: c["lane"] for c in _screen(ann)["cards"]}
        for page, names in (
            (ann, ("ann (you)", "bob")),
            (bob, ("ann", "bob (you)")),
        ):
            _until(page, lambda p=page: _screen(p)["chip"] == "▶ 2 turns", "the chip")
            rows = _screen(page)["rows"]
            assert [r[:2] for r in rows] == [[a.id, names[0]], [b.id, names[1]]]
            assert [r[4] for r in rows] == [lane[a.id], lane[b.id]]  # 카드와 같은 색

    def test_a_scope_opened_in_a_turn_nests_in_its_card(self, two):
        _room, ann, _bob, a, b = two
        a.do(lambda r: r.begin_scope(task_id="sk-1", kind="skill", label="orchestrate"))
        a.do(lambda r: r.stream_chunk("s" * 400))  # 스킬의 진행도 그 턴의 줄이다
        _card(ann, a).locator('.card-task-group[data-task-id="sk-1"]').wait_for()
        _card(ann, a).locator(".gen-tok", has_text="~100 tokens").wait_for()
        assert _card(ann, b).locator(".gen").count() == 0
        a.do(lambda r: r.end_scope(task_id="sk-1", kind="skill"))

    def test_the_page_follows_new_turns_and_shows_an_opened_cards_beginning(
        self, room, people
    ):
        """새 턴의 카드는 펼친 채로 서서 Head·Tail 이 늦게 그려진다 — 바닥을 보던 화면은 바닥이다. 턴 안의 카드를 펼치면 그
        카드의 앞부분이 보이고, 어느 턴에든 새 내용이 오면 다시 바닥이다."""
        ann, bob = people("ann"), people("bob")

        def dist():
            return ann.evaluate(
                "() => { const m = document.getElementById('messages');"
                " return m.scrollHeight - m.scrollTop - m.clientHeight; }"
            )

        def drawn(scope):
            ann.wait_for_function(
                """(id) => [...document.querySelectorAll(
                    `[data-task-id="${id}"] > .ctx-top, [data-task-id="${id}"] > .ctx-tail`)]
                  .every((n) => n.offsetParent && !n.textContent.includes('…'))""",
                arg=scope,
            )
            ann.evaluate(
                "() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))"
            )

        def skill(r):
            r.begin_scope(task_id="sk-1", kind="skill", label="orchestrate")
            for i in range(30):
                r.observation(f"step {i} " + "word " * 20, 1, "shell")
            r.end_scope(task_id="sk-1", kind="skill")

        _say(ann, "ann asks")
        a = room.open_turn()
        a.do(lambda r: [r.final("word " * 200, turn=i) for i in range(6)])
        _say(bob, "bob asks")
        b = room.open_turn()
        _card(ann, b).wait_for()
        drawn(b.id)
        assert ann.evaluate(
            "() => { const m = document.getElementById('messages'); return m.scrollHeight > 2 * m.clientHeight; }"
        )
        _until(ann, lambda: dist() < 2, "the new turn's card is in view, to its end")

        b.do(skill)
        head = ann.locator('.card-task-group[data-task-id="sk-1"] > .task-header')
        head.wait_for()
        _until(ann, lambda: dist() < 2, "the closed card is in view")
        head.click()
        drawn("sk-1")
        top = ann.locator("#messages").bounding_box()["y"]
        assert 0 <= head.bounding_box()["y"] - top < 80 and dist() > 200
        for turn in (b, a):
            turn.do(lambda r: r.final("one more answer", turn=9))
            _until(ann, lambda: dist() < 2, "new content is followed")


class TestBandsStayInTheirOwnCard:
    WAIT: ClassVar = [{"id": "r-9", "from": "agent:agt-1"}]

    def test_wait_and_loop_bands(self, two):
        _room, ann, bob, a, b = two
        a.do(lambda r: r.wait_in_place(True, self.WAIT, ["job #1"]))
        b.do(lambda r: r.stale_loop({"turns_without_new": 4, "since_turn": 2}))
        waiting = "⏳ main is waiting for agt-1, job #1"
        steer = " — type to steer it or give new work"
        loop = "🔁 No new results for 4 turns — the model may be going in circles."
        # 이끌 수 있다는 말은 그 턴의 사람에게만
        feet = {ann: [waiting + steer, loop], bob: [waiting, loop]}
        for page, want in feet.items():
            _until(
                page,
                lambda p=page, w=want: [c["foot"] for c in _screen(p)["cards"]] == w,
                "each band stands in its own card",
            )
            assert _screen(page)["roomBands"] == [False, False]
            notes = [r[2] for r in _screen(page)["rows"]]
            assert notes == ["⏳ waiting for agt-1, job #1", "🔁 no new results"]
        b.do(lambda r: r.stale_loop({"turns_without_new": 0}))  # 한 턴의 거두기
        for page, want in ((ann, waiting + steer), (bob, waiting)):
            _until(
                page,
                lambda p=page, w=want: (
                    [c["foot"] for c in _screen(p)["cards"]] == [w, ""]
                ),
                "the other turn's band is left alone",
            )

    def test_a_collapsed_card_still_shows_its_band(self, two):
        _room, ann, _bob, a, _b = two
        a.do(lambda r: r.wait_in_place(True, self.WAIT))
        _card(ann, a).locator(".turn-wait").wait_for()
        _card(ann, a).locator(".task-title").click()
        assert _card(ann, a).locator(".task-body").is_hidden()
        assert _card(ann, a).locator(".turn-wait").is_visible()

    def test_a_paused_loop_says_where_to_answer(self, two):
        _room, ann, _bob, a, _b = two
        a.do(lambda r: r.stale_loop({"turns_without_new": 6, "asking": True}))
        band = _card(ann, a).locator(".turn-stuck")
        band.wait_for()
        assert "The run is paused — answer below." in band.inner_text()
        assert "🔁 paused — answer above" in _row(ann, a).inner_text()

    def test_stalled_streams_have_a_line_each(self, two):
        room, ann, _bob, a, b = two
        for turn, sec in ((a, 90), (b, 120)):
            turn.do(
                lambda r, s=sec: r.stream_stall(kind="wait", elapsed_s=s, limit_s=600)
            )
        _card(ann, a).locator(".stall-line", has_text="1:30").wait_for()
        _card(ann, b).locator(".stall-line", has_text="2:00").wait_for()
        a.do(lambda r: r.stream_stall(kind="clear"))
        _card(ann, a).locator(".stall-line").wait_for(state="detached")
        assert _card(ann, b).locator(".stall-line").count() == 1
        room.close_turn(b)  # 거두지 못하고 닫힌 턴의 줄도 남지 않는다
        _card(ann, b).locator(".stall-line").wait_for(state="detached")


class TestStoppingATurn:
    def test_my_stop_stops_only_that_turn(self, two):
        room, ann, bob, a, b = two
        stop = _row(ann, a).locator(".turn-stop")
        assert stop.get_attribute("aria-label") == f"Stop your turn {a.id}"
        stop.click()
        _until(ann, a.stop.is_set, "the server stops ann's turn")
        assert not b.stop.is_set() and not room.room_stop.is_set()
        assert stop.is_disabled() and stop.inner_text() == "Stopping…"
        assert _text(ann, "#chat-stop") == "Stopping…"  # 입력창 옆 Stop 도 같은 정지다
        room.server.broadcast_queue()  # 수만 온 갱신은 풀지 않는다
        assert _text(ann, "#chat-stop") == "Stopping…"
        room.close_turn(a)
        ann.locator("#chat-stop").wait_for(state="hidden")
        _until(ann, lambda: len(_screen(ann)["rows"]) == 1, "ann's turn is gone")
        assert _row(ann, b).locator(".turn-stop").inner_text() == "Stop"
        assert _screen(bob)["cards"][1]["done"] is False

    def test_anyone_stops_any_turn_and_its_card_keeps_who(self, two, people):
        """남의 턴도 멈춘다 — 멈추는 동안 목록이, 멈춘 뒤엔 카드가 누가 눌렀는지 말한다. 새로 연 화면·끊겼다 붙은
        화면에도 그대로다."""
        room, ann, bob, a, b = two
        b.do(lambda r: r.begin_scope(task_id="sk-1", kind="skill", label="done"))
        b.do(lambda r: r.end_scope(task_id="sk-1", kind="skill"))
        stop = _row(ann, b).locator(".turn-stop")
        assert stop.get_attribute("aria-label") == f"Stop bob's turn {b.id}"
        stop.click()
        for page in (ann, bob):  # 멈춤을 당하는 사람도 안다
            _row(page, b).locator(".turn-note", has_text="ann pressed Stop").wait_for()
            assert _row(page, b).locator(".turn-stop").inner_text() == "Stopping…"
        assert b.stop.is_set() and not a.stop.is_set()
        assert _text(ann, "#chat-stop") == "Stop"  # 내 턴의 것은 그대로
        _until(bob, lambda: _text(bob, "#chat-stop") == "Stopping…", "bob's own Stop")
        room.close_turn(b)
        room.close_turn(a)
        mark = re.compile(r"^■ stopped by ann \(\d")
        for page in (ann, bob, people("cat")):
            _card(page, b).locator(".task-meta", has_text=mark).wait_for()
            _card(page, a).locator(".task-meta", has_text=re.compile("^✓")).wait_for()
            finished, stopped, inside = (
                card.locator("> .task-header > .task-meta").evaluate(
                    "e => getComputedStyle(e).color"
                )
                for card in (
                    _card(page, a),
                    _card(page, b),
                    _card(page, b).locator('[data-task-id="sk-1"]'),
                )
            )
            # 정지는 성공의 초록이 아니다 — 그 턴 안에서 끝난 스킬은 그대로 초록이다
            assert stopped != finished == inside
        was = bob.evaluate("window.AGENTCLI_CONN_ID")
        _drop_streams(room)
        _attached_again(bob, was)
        assert mark.search(
            _card(bob, b).locator("> .task-header > .task-meta").inner_text()
        )

    def test_a_turn_that_finished_first_was_not_stopped(self, two):
        room, ann, _bob, _a, b = two
        _row(ann, b).locator(".turn-stop").click()
        _until(ann, b.stop.is_set, "the press arrives")
        room.close_turn(b, finished=True)
        meta = _card(ann, b).locator(".task-meta", has_text=re.compile("^✓"))
        meta.wait_for()
        assert "stopped" not in meta.inner_text()

    def test_the_main_stop_button_is_my_turn_only(self, two):
        room, ann, _bob, a, b = two
        ann.click("#chat-stop")
        _until(ann, a.stop.is_set, "my turn stops")
        assert not b.stop.is_set() and not room.room_stop.is_set()
        assert _text(ann, "#chat-stop") == "Stopping…"
        # 내 턴이 닫히면 내 정지는 끝났다 — 남의 턴이 아직 돌아도 방 전체의 정지는 다시 누를 수 있다
        room.close_turn(a)
        ann.locator("#chat-stop").wait_for(state="hidden")
        ann.locator("#chat-stop-more").wait_for()

    def test_a_stop_that_did_not_arrive_can_be_pressed_again(self, two):
        _room, ann, _bob, a, _b = two
        ann.route("**/api/turn/*/stop", lambda route: route.abort())
        stop = _row(ann, a).locator(".turn-stop")
        stop.click()
        ann.locator(".attach-msg", has_text="Not stopped — ").wait_for()
        assert stop.is_enabled() and stop.inner_text() == "Stop"
        ann.unroute("**/api/turn/*/stop")
        stop.click()
        _until(ann, a.stop.is_set, "the second press arrives")

    def test_a_stop_that_came_too_late_is_no_failure(self, two):
        """누르는 사이 턴이 스스로 닫혔다(404) — 알릴 실패가 아니다."""
        _room, ann, _bob, a, _b = two
        ann.route(
            "**/api/turn/*/stop",
            lambda route: route.fulfill(
                status=404, json={"detail": "no such open turn"}
            ),
        )
        stop = _row(ann, a).locator(".turn-stop")
        with ann.expect_response("**/api/turn/*/stop"):
            stop.click()
        ann.evaluate("() => new Promise((done) => setTimeout(done))")
        assert ann.locator(".attach-msg", has_text="Not stopped").count() == 0
        assert stop.inner_text() == "Stopping…"

    def test_every_open_turns_card_has_its_own_stop(self, two):
        """카드 머리의 Stop — 누구의 턴이든, 접힌 카드에서도. 누르는 것은 카드를 접거나 펴지 않는다."""
        room, ann, _bob, a, b = two
        mine, theirs = (_card(ann, t).locator(CARD_STOP) for t in (a, b))
        assert mine.get_attribute("aria-label") == f"Stop your turn {a.id}"
        assert theirs.get_attribute("aria-label") == f"Stop bob's turn {b.id}"
        # 카드의 ⧉ 는 Stop 옆에 선다 — 조금이라도 겹치면 그 자리의 누름을 가로챈다
        stop, copy = (n.bounding_box() for n in (theirs, _card(ann, b).locator(COPY)))
        assert stop["x"] + stop["width"] <= copy["x"]
        body = _card(ann, b).locator("> .task-body")
        _card(ann, b).locator(".task-title").click()
        assert body.is_hidden() and theirs.is_visible()
        theirs.click()
        _until(ann, b.stop.is_set, "bob's turn stops")
        assert not a.stop.is_set() and not room.room_stop.is_set()
        assert theirs.inner_text() == "Stopping…" and theirs.is_disabled()
        assert mine.inner_text() == "Stop" and _text(ann, "#chat-stop") == "Stop"
        assert body.is_hidden()
        md = ann.evaluate("window.__timelineMarkdown()")
        assert "bob asks" in md and "Stop" not in md  # 단추는 대화 복사에 들지 않는다
        room.close_turn(b)
        _card(ann, b).locator(".task-meta", has_text="stopped by ann").wait_for()
        assert theirs.count() == 0  # 닫힌 턴에는 단추가 없다

    def test_stop_everything_is_for_anyone_and_says_who(self, two, people):
        """내 턴이 없는 사람도 방 전체는 멈출 수 있다(자리를 떠난 사람의 폭주하는 턴) — 방은 누가 눌렀는지 본다."""
        room, ann, _bob, a, b = two
        cat = people("cat")
        assert cat.locator("#chat-stop").is_hidden()  # 멈출 내 턴이 없다
        cat.click("#chat-stop-more")
        items = cat.locator("#stop-menu button:visible")
        assert items.count() == 1
        assert items.locator("small").inner_text() == (
            "Everyone's turns and all agents' current runs. "
            "Resident agents stay alive; background jobs keep running."
        )
        items.click()
        _until(cat, room.room_stop.is_set, "the room stops")
        line = (
            "\u2068cat\u2069 pressed Stop everything — stopping everyone's turns and all agents' "
            "current runs"
        )
        for page in (ann, cat):
            page.locator(".card-sys", has_text=line).wait_for()
        assert a.stop.is_set() and b.stop.is_set()
        _until(ann, lambda: _text(ann, "#chat-stop") == "Stopping…", "ann's turn too")
        # 멎는 중 — 다시 누를 것이 없다
        assert cat.locator("#chat-stop-more").is_hidden()
        room.close_turn(a)
        room.close_turn(b)
        _until(cat, lambda: _screen(cat)["chip"] == "", "the room is idle")
        for turn in (a, b):
            assert "stopped by cat" in _card(ann, turn).inner_text()

    def test_the_menu_offers_my_turn_when_i_have_one(self, two):
        _room, ann, _bob, a, b = two
        ann.click("#chat-stop-more")
        names = ann.locator("#stop-menu button:visible").all_inner_texts()
        assert [n.split("\n")[0] for n in names] == ["Stop my turn", "Stop everything"]
        ann.locator('#stop-menu [data-scope="main"]').click()
        _until(ann, a.stop.is_set, "my turn stops")
        assert not b.stop.is_set()

    def test_a_turn_opened_by_mail_is_nobodys(self, room, people):
        """시스템 턴 — 카드와 줄은 있되 사람인 척하지 않는다."""
        ann = people("ann")
        room.server.main_input.post.deliver(
            envelope.system("m-1", "schedule", MAIN, "tick")
        )
        turn = room.open_turn()
        stop = _row(ann, turn).locator(".turn-stop")
        stop.wait_for()
        ((tid, who, note, _button, lane),) = _screen(ann)["rows"]
        assert (tid, who, note, lane) == (turn.id, "⚙ system", "opened by mail", "")
        assert _card(ann, turn).get_attribute("data-lane") == ""
        assert stop.get_attribute("aria-label") == f"Stop the system turn {turn.id}"
        assert ann.locator("#chat-stop").is_hidden()  # 내 턴은 아니다
        stop.click()
        _until(ann, turn.stop.is_set, "anyone may stop it")


class TestJoiningATurn:
    """남의 턴에 보내기(F13) — Join 을 누르면 다음 말 하나가 그 턴으로 간다."""

    @staticmethod
    def _bar(page) -> str:
        """입력창 위의 띠 — 서 있지 않으면 ""."""
        bar = page.locator("#join-bar")
        return bar.locator("span").inner_text() if bar.is_visible() else ""

    @staticmethod
    def _notice(page, text: str) -> None:
        page.locator(".attach-msg", has_text=text).wait_for()

    @staticmethod
    def _names(page, turn) -> str:
        return _row(page, turn).locator(".turn-who").inner_text()

    def _queued(self, room) -> list:
        return [
            (i["text"], i["nickname"], i.get("joins"))
            for i in room.server.queue_snapshot()
        ]

    def _absorb(self, room, turn, open_ids=None) -> None:
        """그 턴이 경계에서 줄의 말을 받고 장부를 알린다 — ``open_ids`` 면 그 요청만 아직 열려 있다."""
        got = room.server.main_input.post.absorb(MAIN, origin_turn=turn.id)
        room.server.broadcast_queue()
        (owner,) = [
            t.owner for t in room.server.main_input.post.turns() if t.id == turn.id
        ]
        ids = [e.id for e in got] if open_ids is None else open_ids
        items = [{"id": i, "source": "user", "who": "", "text": "x"} for i in ids]
        snapshot = {"items": items, "budget": {"left": 8, "total": 8}}
        turn.do(lambda r: r.open_items(snapshot, owner=f"main:{owner}"))

    def test_the_next_message_goes_into_that_turn_and_the_one_after_does_not(self, two):
        room, ann, bob, a, _b = two
        plain = bob.get_attribute("#input", "placeholder")
        assert self._bar(bob) == ""
        join = _row(bob, a).locator(".turn-join")
        assert join.get_attribute("aria-label") == f"Join ann's turn {a.id}"
        join.click()
        assert self._bar(bob) == "Your next message joins ann's turn"
        assert join.get_attribute("aria-pressed") == "true"
        assert bob.get_attribute("#input", "placeholder").startswith("To ann's turn")
        assert bob.evaluate("document.activeElement.id") == "input"
        _say(bob, "for ann's turn")
        _until(bob, lambda: self._bar(bob) == "", "back to an own turn")
        assert bob.get_attribute("#input", "placeholder") == plain
        _say(bob, "for my own")
        assert self._queued(room) == [
            ("for ann's turn", "bob", a.id),
            ("for my own", "bob", None),
        ]
        # 줄 선 동안 누구에게나 어느 턴으로 가는지 보인다
        for page in (ann, bob):
            notes = page.locator("#queue-list .queue-joins")
            notes.first.wait_for()
            assert notes.all_inner_texts() == [f"joins {a.id}"]
        assert bob.errors == ann.errors == []

    def test_the_list_and_the_stops_name_whose_requests_a_turn_holds(self, two):
        room, ann, bob, a, b = two
        _row(bob, a).locator(".turn-join").click()
        _say(bob, "for ann's turn")
        assert "bob" not in self._names(ann, a)  # 아직 줄에 있다
        self._absorb(room, a)
        _until(ann, lambda: self._names(ann, a) == "ann (you) + bob", "bob is named")
        _until(bob, lambda: self._names(bob, a) == "ann + bob (you)", "and to bob")
        assert self._names(bob, b) == "bob (you)"
        title = _row(ann, a).locator(".turn-stop").get_attribute("title")
        assert title == f"Stop your turn {a.id} — also stops requests from bob"
        assert "also stops requests from bob" in ann.get_attribute(
            "#chat-stop", "title"
        )
        for stop in (
            _row(bob, a).locator(".turn-stop"),
            _card(bob, a).locator(CARD_STOP),
        ):
            assert "also stops requests from you" in stop.get_attribute("title")
        self._absorb(room, a, open_ids=[])  # 답을 받았다
        _until(ann, lambda: self._names(ann, a) == "ann (you)", "bob's is answered")
        assert "also stops" not in ann.get_attribute("#chat-stop", "title")

    def test_the_keyboard_joins_and_takes_it_back(self, two):
        room, _ann, bob, a, _b = two
        join = _row(bob, a).locator(".turn-join")
        join.focus()
        a.do(lambda r: r.stale_loop({"turns_without_new": 3}))
        _row(bob, a).locator(".turn-note", has_text="no new results").wait_for()
        focused = bob.evaluate("document.activeElement.getAttribute('aria-label')")
        assert focused == f"Join ann's turn {a.id}"  # 다시 그려도 초점이 남는다
        bob.keyboard.press("Enter")
        assert self._bar(bob) != ""
        off = bob.locator("#join-off")
        assert off.get_attribute("aria-label") == "Send to your own turn instead"
        off.focus()
        bob.keyboard.press("Enter")
        assert self._bar(bob) == ""
        assert bob.evaluate("document.activeElement.id") == "input"
        # 다시 눌러도 물러난다
        join.click()
        join.click()
        assert self._bar(bob) == ""
        assert join.get_attribute("aria-pressed") == "false"
        _say(bob, "mine after all")
        assert self._queued(room) == [("mine after all", "bob", None)]

    def test_every_other_persons_card_has_it_too(self, two):
        room, _ann, bob, a, b = two
        theirs = _card(bob, a).locator("> .task-header .turn-join")
        assert theirs.get_attribute("aria-label") == f"Join ann's turn {a.id}"
        # 내 턴에는 없다 — 카드에도 목록에도
        assert _card(bob, b).locator("> .task-header .turn-join").is_hidden()
        assert _row(bob, b).locator(".turn-join").is_hidden()
        body = _card(bob, a).locator("> .task-body")
        was = body.is_hidden()
        theirs.click()
        assert self._bar(bob) != "" and body.is_hidden() == was
        assert theirs.get_attribute("aria-pressed") == "true"
        assert "Join" not in bob.evaluate("window.__timelineMarkdown()")
        room.close_turn(a)
        _card(bob, a).locator(".task-meta", has_text="s").first.wait_for()
        _until(bob, lambda: theirs.count() == 0, "a closed turn has no Join")

    def test_a_system_turn_has_none(self, room, people):
        ann = people("ann")
        room.server.main_input.post.deliver(envelope.system("m-1", "job", MAIN, "done"))
        s = room.open_turn()
        _row(ann, s).locator(".turn-stop").wait_for()
        assert _row(ann, s).locator(".turn-join").is_hidden()
        assert _card(ann, s).locator("> .task-header .turn-join").is_hidden()

    @pytest.mark.parametrize("own", [True, False], ids=["open", "none"])
    def test_when_that_turn_ends_the_message_is_my_own_again(self, two, own):
        room, _ann, bob, a, b = two
        _row(bob, a).locator(".turn-join").click()
        bob.fill("#input", "half written")
        if not own:
            room.close_turn(b)
            _until(bob, lambda: _row(bob, b).count() == 0, "bob has no turn")
            assert self._bar(bob) != ""  # 다른 턴이 닫힌 것은 상관없다
        room.close_turn(a)
        verb = "go to" if own else "open"
        self._notice(bob, f"ann's turn has ended — your message will {verb} your own")
        assert self._bar(bob) == ""
        assert bob.input_value("#input") == "half written"
        _say(bob, "sent now")
        assert self._queued(room) == [("sent now", "bob", None)]

    def test_a_turn_that_ended_while_sending_keeps_the_words(self, two):
        """화면이 그 끝을 듣기 전에 보냈다 — 409 는 글을 남기고, 다시 보내면 내 턴이다."""
        room, _ann, bob, a, _b = two
        asked = []
        bob.on(
            "request",
            lambda r: (
                r.url.split("?")[0].endswith("/api/input")
                and asked.append(r.post_data_json.get("join"))
            ),
        )
        bob.route("**/api/turns", lambda route: route.abort())  # 끝을 듣지 못한다
        _row(bob, a).locator(".turn-join").click()
        room.close_turn(a)
        bob.fill("#input", "just too late")
        bob.press("#input", "Enter")
        self._notice(bob, "Not sent — ann's turn has ended. Send again")
        assert self._bar(bob) == ""
        assert bob.input_value("#input") == "just too late"
        assert room.server.queue_snapshot() == []
        bob.press("#input", "Enter")
        bob.wait_for_function("() => document.getElementById('input').value === ''")
        assert self._queued(room) == [("just too late", "bob", None)]
        assert asked == [a.id, None]

    def test_a_refused_command_leaves_the_choice(self, two):
        room, _ann, bob, a, _b = two
        _row(bob, a).locator(".turn-join").click()
        bob.fill("#input", "/help")
        bob.press("#input", "Enter")
        self._notice(bob, "a slash command cannot join a turn")
        assert self._bar(bob) != "" and bob.input_value("#input") == "/help"
        assert room.server.queue_snapshot() == []

    def test_pressed_in_an_agents_window_it_goes_to_main(self, two):
        room, _ann, bob, a, _b = two
        agent = {"key": "agt-1", "id": "agt-1", "state": "idle", "waiting": 0}
        room.renderer.agent_roster(
            [{**agent, "profile": "p", "ctx_dir": "agents/agt-1"}]
        )
        bob.locator('.ov-ch[data-key="agt-1"]').click()
        _row(bob, a).locator(".turn-join").click()
        assert self._bar(bob) != ""
        # 에이전트에게 쓰는 동안에는 서지 않고, 돌아오면 그대로다
        bob.locator('.ov-ch[data-key="agt-1"]').click()
        assert self._bar(bob) == ""
        bob.locator('.ov-ch[data-key="main"]').click()
        assert self._bar(bob) != ""
        _say(bob, "for ann's turn")
        assert self._queued(room) == [("for ann's turn", "bob", a.id)]

    def test_words_to_an_agent_leave_the_choice(self, two):
        """에이전트 창에서 보낸 말은 그 턴으로 가지 않고, 고른 것도 쓰지 않는다 — main 의 다음 말이 간다."""
        room, _ann, bob, a, _b = two
        agent = {"key": "agt-1", "id": "agt-1", "state": "idle", "waiting": 0}
        room.renderer.agent_roster(
            [{**agent, "profile": "p", "ctx_dir": "agents/agt-1"}]
        )
        bodies = []

        def taken(route):
            bodies.append(route.request.post_data_json)
            route.fulfill(json={"accepted": True})

        bob.route("**/api/agent/agt-1/input", taken)
        _row(bob, a).locator(".turn-join").click()
        bob.locator('.ov-ch[data-key="agt-1"]').click()
        _say(bob, "for the agent")
        assert [b["content"] for b in bodies] == ["for the agent"]
        assert "join" not in bodies[0]
        bob.locator('.ov-ch[data-key="main"]').click()
        assert self._bar(bob) == "Your next message joins ann's turn"
        _say(bob, "for ann's turn")
        assert self._queued(room) == [("for ann's turn", "bob", a.id)]

    def test_the_bar_follows_a_rename(self, two):
        _room, ann, bob, a, _b = two
        _row(bob, a).locator(".turn-join").click()
        _rename(ann, "anna")
        _until(bob, lambda: "anna's turn" in self._bar(bob), "the new name")

    def test_a_cancelled_joined_message_is_gone(self, two):
        room, ann, bob, a, _b = two
        _row(bob, a).locator(".turn-join").click()
        _say(bob, "never mind")
        ann.locator("#queue-list .queue-joins").wait_for()
        assert ann.locator("#queue-list .queue-cancel").count() == 0
        bob.locator("#queue-list .queue-cancel").click()
        _until(bob, lambda: room.server.queue_snapshot() == [], "taken back")


class TestWaitingForATurn:
    def test_waiting_people_are_listed_and_cancel_only_their_own_words(
        self, two, people
    ):
        _room, ann, _bob, _a, _b = two
        cat = people("cat")
        _say(cat, "cat asks")
        for page, name in ((ann, "cat"), (cat, "cat (you)")):
            _until(
                page,
                lambda p=page, n=name: (
                    [r[1:3] for r in _screen(p)["rows"]][2:]
                    == [[n, "waiting for a free turn"]]
                ),
                "cat waits for a turn",
            )
            assert _screen(page)["chip"] == "▶ 2 turns · 1 waiting"
        assert ann.locator("#queue-list .queue-cancel").count() == 0
        cat.locator("#queue-list .queue-cancel").click()
        for page in (ann, cat):
            _until(
                page,
                lambda p=page: (
                    len(_screen(p)["rows"]) == 2 and _screen(p)["chip"] == "▶ 2 turns"
                ),
                "the cancelled words no longer wait",
            )

    def test_stopping_mine_ends_when_my_turn_closes_not_when_another_opens(
        self, two, people
    ):
        room, ann, _bob, a, _b = two
        cat = people("cat")
        _say(cat, "cat asks")
        _row(ann, a).locator(".turn-stop").click()
        room.close_turn(a)
        # 열린 턴의 수는 2 → 1 → 2 — ann 의 "Stopping…" 은 새 턴의 것이 아니다
        c = room.open_turn()
        _row(ann, c).wait_for()
        ann.locator("#chat-stop").wait_for(state="hidden")
        for page in (ann, cat):
            assert _row(page, c).locator(".turn-stop").inner_text() == "Stop"


def _come_back_to_a_new_page(room, page, turn) -> None:
    """끊긴 사이의 것이 버퍼에서 밀려났다 — 이어 붙일 수 없어 페이지가 스스로 새로 열린다."""
    page.context.set_offline(True)
    _drop_streams(room)
    page.locator("#conn-status.down").wait_for()
    hub = room.renderer.hub
    turn.do(lambda r: r.final("lost while away", 1))
    hub._event_buffer.clear()
    hub._gone = hub._seq
    turn.do(lambda r: r.final("said while away", 1))
    with page.expect_navigation():
        page.context.set_offline(False)


class TestReconnect:
    """끊겼다 붙은 스트림·새로 연 페이지 — 턴 카드·띠·칩·목록이 같은 모양으로 돌아온다."""

    def _busy_room(self, two):
        room, ann, _bob, a, b = two
        a.do(lambda r: r.wait_in_place(True, [{"id": "r-9", "from": "agent:agt-1"}]))
        a.do(lambda r: r.stream_stall(kind="wait", elapsed_s=90, limit_s=600))
        b.do(lambda r: r.stale_loop({"turns_without_new": 4}))
        _until(
            ann,
            lambda: (
                all(c["foot"] for c in _screen(ann)["cards"])
                and _screen(ann)["cards"][0]["stalls"] == 1
            ),
            "bands are up",
        )
        return room, ann, a, b

    @pytest.mark.parametrize("how", ["stream", "reload"])
    def test_two_running_turns_come_back_the_same(self, two, how):
        room, ann, a, _b = self._busy_room(two)
        before, was = _screen(ann), ann.evaluate("window.AGENTCLI_CONN_ID")
        ann.evaluate("window.__same_page = true")
        if how == "stream":
            _drop_streams(room)
        else:
            ann.reload()
        _attached_again(ann, was)
        _until(ann, lambda: _screen(ann) == before, "the same screen")
        assert ann.evaluate("!!window.__same_page") == (how == "stream")
        a.do(lambda r: r.final("still here", 1))  # 이어서 산다
        _card(ann, a).locator(".final", has_text="still here").wait_for()
        # 스냅샷이 다 지나갔다 — 겹쳐 선 것이 없다
        after = _screen(ann)
        after["cards"][0]["finals"].remove("still here")
        assert after == before

    def test_the_cut_line_stands_once(self, room, people):
        """ "앞부분이 잘렸다" 는 줄 — 다시 붙은 페이지는 그 앞부분을 이미 그렸다."""
        room.renderer.hub._persistent_count += 7  # 앞의 7 개가 버퍼에서 밀려났다
        ann = people("ann")
        cut = ann.locator(".card-sys", has_text="⋯")
        cut.wait_for()
        _say(ann, "ann asks")
        turn = room.open_turn()
        _card(ann, turn).wait_for()
        was = ann.evaluate("window.AGENTCLI_CONN_ID")
        _drop_streams(room)
        _attached_again(ann, was)
        turn.do(lambda r: r.final("still here", 1))
        _card(ann, turn).locator(".final", has_text="still here").wait_for()
        assert cut.count() == 1

    def test_what_ended_while_the_page_was_away(self, two):
        """끊긴 사이 닫힌 턴도, 남은 턴에서 걷힌 띠도 — 걷힌 것은 스냅샷이 말해 주지 않는다."""
        room, ann, a, b = self._busy_room(two)
        was = ann.evaluate("window.AGENTCLI_CONN_ID")
        n = len(room.renderer.hub._connections)
        ann.context.set_offline(True)
        _drop_streams(room)
        _until(
            ann,
            lambda: (
                len(room.renderer.hub._connections) < n
                and ann.locator("#conn-status.down").count() == 1
            ),
            "ann is away",
        )
        b.do(lambda r: r.stale_loop({"turns_without_new": 0}))
        a.do(lambda r: r.final("said while away", 1))
        room.close_turn(a)
        ann.context.set_offline(False)
        _attached_again(ann, was)
        _until(ann, lambda: len(_screen(ann)["rows"]) == 1, "ann's turn left the list")
        first, second = _screen(ann)["cards"]
        assert first["done"] and first["foot"] == "" and first["stalls"] == 0
        assert first["finals"] == ["said while away"] and len(first["bubbles"]) == 1
        assert not second["done"] and second["foot"] == ""
        assert _screen(ann)["chip"] == "▶ 1 turn"
        assert ann.locator("#chat-stop").is_hidden()

    def test_someone_who_joins_mid_turn_sees_the_open_turns(self, two, people):
        _room, _ann, _bob, a, b = two
        cat = people("cat")
        _until(cat, lambda: len(_screen(cat)["rows"]) == 2, "both turns are listed")
        screen = _screen(cat)
        assert [r[1] for r in screen["rows"]] == ["ann", "bob"]
        assert [c["id"] for c in screen["cards"]] == [a.id, b.id]
        assert [r[3] for r in screen["rows"]] == ["Stop", "Stop"]
        assert screen["cardStops"] == ["Stop", "Stop"]
        assert cat.locator("#chat-stop-more").is_visible()  # Stop everything 도 있다
        # 남의 턴이 돌아도 cat 의 말은 기다리지 않는다 — 입력창이 그렇게 말한다
        assert cat.get_attribute("#input", "placeholder").startswith("Type a message")

    def test_words_being_typed_survive_the_pages_own_reload(self, two):
        """이어 붙일 수 없어(버퍼가 다 밀려났다) 페이지가 스스로 새로 열려도 쓰던 글은 남는다 — 한 번만."""
        room, ann, _bob, a, _b = two
        was = ann.evaluate("window.AGENTCLI_CONN_ID")
        ann.fill("#input", "half a tho")
        # 새로 여는 사이에도 친다: 옛 페이지가 글을 건넨 뒤에, 그리고 새 페이지의 모듈이 돌기 전에
        ann.evaluate(
            "document.addEventListener('agentcli:reopen',"
            " () => { document.getElementById('input').value += 'ught'; })"
        )
        ann.add_init_script(
            "document.addEventListener('readystatechange', () => {"
            " if (document.readyState === 'interactive' && sessionStorage.getItem('agentcli_draft'))"
            " document.getElementById('input').value = ' and more'; })"
        )
        _come_back_to_a_new_page(room, ann, a)
        _attached_again(ann, was)
        assert ann.input_value("#input") == "half a thought and more"
        ann.keyboard.type("!")  # 이어 친다 — 초점도 글의 끝에 있다
        assert ann.input_value("#input") == "half a thought and more!"
        ann.fill("#input", "")
        ann.reload()
        assert ann.input_value("#input") == ""

    def test_words_meant_for_an_agent_come_back_in_its_window(self, two):
        """새 페이지는 main 창에서 열린다 — 에이전트에게 쓰던 글이 main 에게 가지 않는다."""
        room, ann, _bob, a, _b = two
        agent = {"key": "agt-1", "id": "agt-1", "state": "idle", "waiting": 0}
        room.renderer.agent_roster(
            [{**agent, "profile": "p", "ctx_dir": "agents/agt-1"}]
        )
        ann.locator('.ov-ch[data-key="agt-1"]').click()
        to_agent = ann.get_attribute("#input", "placeholder")
        assert to_agent.startswith("To ")
        was = ann.evaluate("window.AGENTCLI_CONN_ID")
        ann.fill("#input", "for the agent")
        _come_back_to_a_new_page(room, ann, a)
        _attached_again(ann, was)
        assert ann.input_value("#input") == "for the agent"
        assert ann.get_attribute("#input", "placeholder") == to_agent
        # 그 창은 한 번 되돌린다 — main 으로 옮긴 뒤 다시 붙어도 끌고 가지 않는다
        ann.locator('.ov-ch[data-key="main"]').click()
        to_main = ann.get_attribute("#input", "placeholder")
        was = ann.evaluate("window.AGENTCLI_CONN_ID")
        _drop_streams(room)
        _attached_again(ann, was)
        assert ann.get_attribute("#input", "placeholder") == to_main != to_agent

    def test_a_page_that_had_drawn_nothing_stays(self, room, people):
        """빈 방에서 끊긴 사이 말이 오갔다 — 이을 앞이 없으니 겹칠 것도 없다: 페이지도 쓰던 글도 그대로다."""
        ann, bob = people("ann"), people("bob")
        was = ann.evaluate("window.AGENTCLI_CONN_ID")
        ann.evaluate("window.samePage = true")
        ann.fill("#input", "half a tho")
        ann.context.set_offline(True)
        for conn in list(room.renderer.hub._connections):
            if conn.id == was:
                conn.queue.put(_CLOSE_SENTINEL)
        ann.locator("#conn-status.down").wait_for()
        _say(bob, "said while away")
        turn = room.open_turn()
        ann.context.set_offline(False)
        _attached_again(ann, was)
        assert "said while away" in _card(ann, turn).inner_text()
        assert ann.evaluate("window.samePage") is True
        assert ann.input_value("#input") == "half a tho"

    def test_the_progress_line_of_a_turn_that_ended_while_away_goes(self, two):
        """답을 맺지 못하고 멈춘 턴 — 줄을 거두는 `stream_end` 는 재생되지 않는다. 턴의 끝이 거둔다."""
        room, ann, _bob, a, _b = two
        a.do(lambda r: r.stream_chunk("some words"))
        _card(ann, a).locator(".gen").wait_for()
        was = ann.evaluate("window.AGENTCLI_CONN_ID")
        ann.context.set_offline(True)
        _drop_streams(room)
        ann.locator("#conn-status.down").wait_for()
        a.stop.set()
        room.close_turn(a)
        ann.context.set_offline(False)
        _attached_again(ann, was)
        assert _card(ann, a).locator(".gen").count() == 0

    def test_a_pressed_stop_survives_a_reload(self, two):
        _room, ann, _bob, a, b = two
        for turn in (a, b):
            _row(ann, turn).locator(".turn-stop").click()
            _until(ann, turn.stop.is_set, "the press arrives")
        ann.reload()
        _until(
            ann,
            lambda: [r[3] for r in _screen(ann)["rows"]] == ["Stopping…"] * 2,
            "both still say they are stopping",
        )
        assert _text(ann, "#chat-stop") == "Stopping…"


#: ``_boot`` 은 이것의 자리에서 시나리오를 돌린다
_SERVE = uvicorn.Server.run


@contextmanager
def _served(web, port: int = 0):
    """부팅한 ``web`` 의 앱을 실제 포트에 연다 — 그 포트를 준다."""
    server = uvicorn.Server(
        uvicorn.Config(web.app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=_SERVE, args=(server,), daemon=True)
    thread.start()
    while not server.started:
        assert thread.is_alive(), "uvicorn did not start"
        time.sleep(0.01)
    try:
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = server.force_exit = True
        thread.join(10)


def _conversation(page) -> list:
    """main 의 대화 — 위에서 아래로. 턴 카드는 ``[제목, 레인, 끝, [안의 것들]]``, 그 밖은 글. 시각은 뺀다 —
    답한 요청의 꼬리표도(재생은 보고의 것을 모른다)."""
    return page.evaluate(
        """() => {
          const text = (n) => {
            const c = n.cloneNode(true);
            c.querySelectorAll('.card-time, .row-time, .card-copy, .final-answers, button').forEach((t) => t.remove());
            return c.textContent.replace(/\\s+/g, ' ').trim();
          };
          return [...document.getElementById('messages').children].map((c) => c.dataset.kind !== 'turn' ? text(c) : [
            text(c.querySelector('.task-title')), c.dataset.lane, text(c.querySelector('.task-meta')),
            [...c.querySelector('.task-body').children].map(text),
          ]);
        }"""
    )


@pytest.fixture
def join(browser):
    """``join(이름, 포트)`` — ``_served`` 의 방에 그 이름의 사람이 연 페이지."""
    contexts = []

    def open_page(name: str, port: int):
        ctx = browser.new_context()
        contexts.append(ctx)
        ctx.add_init_script(
            f"localStorage.setItem('agentcli_nickname', '{name}');"
            f"localStorage.setItem('agentcli_viewer', '{_viewer(name)}');"
        )
        page = ctx.new_page()
        page.goto(f"http://127.0.0.1:{port}/?token=restart")
        page.wait_for_selector("body:not(.loading)")
        _until(page, lambda: f"{name} (you)" in _text(page, "#viewers"), "named")
        return page

    yield open_page
    for ctx in contexts:
        ctx.close()


class TestAfterARestart:
    ROOM = ("--concurrency-contract", "parallel", "--token", "restart")

    def test_the_conversation_and_the_words_being_typed_are_as_before(
        self, join, tmp_path, monkeypatch
    ):
        """부팅한 방 그대로 — 겹쳐 돈 두 턴, 도는 턴에 합류한 말, 보고가 연 턴. ``--resume`` 한 방의 화면이 살아 있을 때와
        같다: 열어 둔 페이지(스스로 새로 열리며 쓰던 글을 지킨다)도, 새로 온 페이지도."""
        release, started = threading.Event(), threading.Event()
        seen: dict = {}

        def held(messages, kw):
            started.set()
            assert release.wait(20)
            return _call(
                "shell", command="true"
            )  # 런이 이어진다 — 줄 선 말은 다음 걸음에 합류한다

        def live(web):
            with _served(web) as port:
                ann, bob = join("ann", port), join("bob", port)
                _say(ann, "ann asks")
                assert started.wait(20)
                _say(bob, "bob asks")
                _until(bob, lambda: _done(bob) == 1, "bob's turn ended inside ann's")
                _say(ann, "ann adds")
                release.set()
                _until(ann, lambda: _done(ann) == 2, "ann's turn ended")
                web.server.agent_registry.deliver(
                    f"main:{_viewer('bob')}",
                    mail={"kind": "job", "output": "job #9 finished", "success": True},
                    text="job #9 finished",
                    author="job",
                )
                _until(ann, lambda: _done(ann) == 3, "the report's turn ended")
                seen["live"] = _conversation(ann)
                ann.fill("#input", "half a tho")
                ann.evaluate("window.samePage = true")
                seen.update(ann=ann, port=port, session=web.server.ctx.session_dir.name)

        def resumed(web):
            ann = seen["ann"]
            with _served(web, seen["port"]) as port:
                ann.wait_for_function("() => !window.samePage")
                _until(ann, lambda: _done(ann) == 3, "the page came back")
                ann.wait_for_selector("body:not(.loading)")
                seen["reopened"] = _conversation(ann)
                seen["draft"] = ann.input_value("#input")
                seen["joined"] = _conversation(join("cat", port))

        scripts = {_viewer("ann"): [held]}
        try:
            _boot(tmp_path, monkeypatch, live, *self.ROOM, scripts=scripts)
        finally:
            release.set()
        seen["ann"].locator("#conn-status.down").wait_for()
        back = ("--resume", seen["session"])
        _boot(tmp_path, monkeypatch, resumed, *self.ROOM, *back)
        first, second, report = seen["live"]
        assert [first[1], second[1], report[1]] == ["0", "1", "1"]
        assert [w for w in first[3] if w.startswith("ann")] == [
            "annann asks",
            "annann adds",
        ]
        for page in ("reopened", "joined"):
            *turns, restarted = seen[page]
            assert turns == seen["live"]
            assert "The session restarted" in restarted
        assert seen["draft"] == "half a tho"

    def test_a_page_left_open_over_several_restarts(self, join, tmp_path, monkeypatch):
        """이미 재개한 방이 또 다시 뜬다 — 앞 프로세스들의 턴은 글자 그대로 재생되어, 이벤트만 보면 끊겼다 붙은 것과 같다.
        열어 둔 페이지는 그때마다 새로 열린다: 턴마다 카드 하나, 새로 온 페이지와 같은 대화, 자기 이름, 쓰던 글."""
        seen: dict = {"port": 0}

        def room(web, n: int):
            with _served(web, seen["port"]) as port:
                if n:
                    ann = seen["ann"]
                    ann.wait_for_function("() => !window.samePage")
                    _until(
                        ann, lambda: "ann (you)" in _text(ann, "#viewers"), "her name"
                    )
                    assert ann.input_value("#input") == f"typed before restart {n}"
                else:
                    ann = join("ann", port)
                _say(ann, f"ann asks {n}")
                _until(ann, lambda: _done(ann) >= n + 1, "her turn ended")
                mine = _conversation(ann)
                titles = [c[0].split(" · ")[2] for c in mine if isinstance(c, list)]
                assert titles == [f"ann: ann asks {i}" for i in range(n + 1)]
                assert mine == _conversation(join(f"guest {n}", port))
                ann.evaluate("window.samePage = true")
                ann.fill("#input", f"typed before restart {n + 1}")
                # 같은 프로세스에 다시 붙은 것은 재시작이 아니다
                was = ann.evaluate("window.AGENTCLI_CONN_ID")
                _drop_streams(web)
                _attached_again(ann, was)
                assert ann.evaluate("window.samePage") is True
                assert _conversation(ann) == mine
                seen.update(ann=ann, port=port, session=web.server.ctx.session_dir.name)

        _boot(tmp_path, monkeypatch, lambda web: room(web, 0), *self.ROOM)
        back = ("--resume", seen["session"])
        for n in (1, 2, 3):
            seen["ann"].locator("#conn-status.down").wait_for()
            _boot(tmp_path, monkeypatch, partial(room, n=n), *self.ROOM, *back)


def _viewer(name: str) -> str:
    return "v" + name.encode().hex().ljust(32, "0")


def _done(page) -> int:
    return page.locator('.card-task-group[data-kind="turn"].task-ok').count()


class TestOnePersonOneBrowser:
    def test_two_tabs_are_one_person(self, room, people):
        ann = people("ann")
        tab = ann.context.new_page()
        tab.goto(room.url)
        _until(tab, lambda: _text(tab, "#viewers") == "👁 2 · ann, ann (you)", "both")
        assert tab.evaluate(VIEWER) == ann.evaluate(VIEWER)
        assert person_id_refusal(ann.evaluate(VIEWER)) == ""
        with ann.expect_request("**/api/input") as sent:
            _say(ann, "ann asks")
        # 말도 사람을 댄다 — 스트림이 말보다 먼저 닫혀도(새로 고침 경합) 같은 사람이다
        assert sent.value.post_data_json["viewer"] == ann.evaluate(VIEWER)
        turn = room.open_turn()
        _row(tab, turn).locator(".turn-stop").click()  # 다른 탭도 내 턴이다
        _until(tab, turn.stop.is_set, "stopped from the other tab")

    def test_a_rename_in_one_tab_is_the_other_tabs_name_too(self, room, browser):
        """이름 줄이 옛 기본 이름을 채워 둔 채 열려 있던 탭도 — 그대로 눌러도 되돌리지 않는다."""
        ctx = browser.new_context()
        try:
            one, two = ctx.new_page(), ctx.new_page()
            for page in (one, two):
                page.goto(room.url)
                page.wait_for_selector("#name-bar:not([hidden])")
            one.fill("#nb-input", "kim")
            one.click("#nb-set")
            for page in (one, two):
                _until(
                    page,
                    lambda p=page: _text(p, "#viewers").count("kim") == 2,
                    "one name",
                )
            assert two.input_value("#nb-input") == "kim"
            two.click("#nb-set")
            assert two.evaluate("localStorage.getItem('agentcli_nickname')") == "kim"
        finally:
            ctx.close()

    @pytest.mark.parametrize(
        "stored", ["system", "t-3", "has space", "", "v" + "0" * 31, "V" + "0" * 32]
    )
    def test_a_stored_id_that_is_not_ours_is_replaced(self, room, people, stored):
        ann = people(
            "ann",
            init=(
                "if (!sessionStorage.getItem('seeded')) {"
                " sessionStorage.setItem('seeded', '1');"
                f" localStorage.setItem('agentcli_viewer', {stored!r}); }}"
            ),
        )
        now = ann.evaluate(VIEWER)
        assert re.fullmatch(r"v[0-9a-f]{32}", now) and now != stored
        ann.reload()
        ann.wait_for_selector("#conn-status.up")
        assert ann.evaluate(VIEWER) == now  # 새로고침해도 그 사람이다

    def test_the_page_works_without_local_storage(self, room, browser):
        ctx = browser.new_context()
        try:
            ctx.add_init_script(
                "Object.defineProperty(window, 'localStorage',"
                " { get() { throw new DOMException('blocked', 'SecurityError'); } });"
            )
            page = ctx.new_page()
            page.goto(room.url)
            page.wait_for_selector("#conn-status.up")
            page.wait_for_selector("#name-bar:not([hidden])")
            page.fill("#nb-input", "kim")
            page.click("#nb-set")
            _until(page, lambda: "kim (you)" in _text(page, "#viewers"), "named")
            _say(page, "hello")
            turn = room.open_turn()
            _row(page, turn).locator(".turn-stop").click()
            _until(page, turn.stop.is_set, "it is still the same person")
        finally:
            ctx.close()


class TestWhatPeopleWriteIsText:
    def test_markup_in_a_name_is_shown_not_run(self, room, people):
        """별명·이름표·잡의 주인은 사람이 쓴 글이다 — 어디서도 HTML 이 되지 않는다."""
        name = "<img src=x id=pwn>"
        ann = people(name)
        _say(ann, "hi")
        turn = room.open_turn()
        owner = ann.evaluate(VIEWER)
        turn.do(lambda r: r.stale_loop({"turns_without_new": 3}))
        room.renderer.jobs_changed(
            {
                "count": 2,
                "list": [
                    {
                        "id": i,
                        "pid": 40 + i,
                        "owner": who,
                        "command": "sleep 60",
                        "started_at": time.time(),
                        "stopping": False,
                    }
                    for i, who in ((1, f"main:{owner}"), (2, "agt-1"))
                ],
            }
        )
        _row(ann, turn).locator(".turn-stop").wait_for()
        chips = ann.locator("#job-chips .job-owner")
        chips.first.wait_for()
        assert chips.all_inner_texts() == [name, "agt-1"]
        assert _screen(ann)["rows"][0][1] == f"{name} (you)"
        assert name in _card(ann, turn).locator(".task-title").inner_text()
        # 멈춘 사람의 이름도 글이다
        _row(ann, turn).locator(".turn-stop").click()
        note = _row(ann, turn).locator(".turn-note", has_text="pressed Stop")
        note.wait_for()
        assert note.inner_text().startswith(f"{name} pressed Stop")
        room.close_turn(turn)
        mark = _card(ann, turn).locator(".task-meta", has_text="stopped by")
        mark.wait_for()
        assert f"stopped by {name}" in mark.inner_text()
        assert ann.locator("#pwn").count() == 0

    def test_a_right_to_left_name_turns_no_other_words_around(self, room, people):
        """이름의 글 방향은 이름 안에서 끝난다 — 뒤의 말은 이름의 오른쪽에 그대로 있다."""
        name = "a · שלום"
        ann = people(name)
        _say(ann, "1 hi")  # 오른쪽부터 쓰는 글에 이어진 숫자는 그 왼쪽으로 끌려간다
        turn = room.open_turn()
        _row(ann, turn).locator(".turn-stop").click()
        _row(ann, turn).locator(".turn-note", has_text="pressed Stop").wait_for()
        assert name in _text(ann, ".task-title")  # 제목의 구분자가 든 이름도 온전하다
        _say(ann, "2 more")
        waiting = ".queue-item:not(.q-injected) .queue-text"
        ann.locator(waiting).wait_for()
        places = ["#viewers", ".turn-who", ".turn-note", ".task-title", waiting]
        for place in places:
            _after_the_name(ann, place)
        room.renderer.jobs_changed(
            {
                "count": 1,
                "list": [
                    {
                        "id": 1,
                        "pid": 41,
                        "owner": f"main:{ann.evaluate(VIEWER)}",
                        "command": "sleep 60",
                        "started_at": time.time(),
                        "stopping": False,
                    }
                ],
            }
        )
        _after_the_name(ann, "#job-chips", ".job-owner", ".job-elapsed")
        room.close_turn(turn)
        _card(ann, turn).locator(".task-meta", has_text="stopped by").wait_for()
        _after_the_name(ann, ".task-meta")
        room.open_turn()  # 기다리던 말이 턴이 됐다 — 대기 줄은 잠시 ✓ 로 남는다
        _after_the_name(ann, ".q-injected .queue-text")


def _after_the_name(page, box: str, name: str = "bdi", after: str = "") -> None:
    """``box`` 안에서 ``name`` 뒤의 글(``after`` — 없으면 바로 다음 글)이 이름의 오른쪽에 왼쪽에서 오른쪽으로 설 때까지."""
    page.wait_for_function(
        """([box, name, after]) => {
          const who = document.querySelector(box + ' ' + name);
          const next = who && (after ? document.querySelector(box + ' ' + after).firstChild : who.nextSibling);
          if (!next) return false;
          const at = (i) => { const r = document.createRange(); r.setStart(next, i); r.setEnd(next, i + 1);
            return r.getBoundingClientRect().left; };
          return at(next.length - 1) > at(0) && at(0) >= who.getBoundingClientRect().right - 1;
        }""",
        arg=[box, name, after],
        timeout=5000,
    )


class TestAColourPerPerson:
    """레인의 색은 이름이 아니라 사람의 것이다 — 카드와 목록이 같다."""

    def _lanes(self, page) -> tuple[list, list]:
        screen = _screen(page)
        return [c["lane"] for c in screen["cards"]], [r[4] for r in screen["rows"]]

    def test_one_name_two_people_and_a_person_named_system(self, room, people):
        for name in ("kim", "kim"):
            _say(people(name), "hi")
            second = room.open_turn()
        page = people("system")
        _say(page, "hi")
        _until(page, lambda: len(_screen(page)["rows"]) == 3, "everyone is listed")
        assert self._lanes(page) == (["0", "1"], ["0", "1", "2"])
        room.close_turn(second)
        mine = room.open_turn()
        _row(page, mine).wait_for()
        assert self._lanes(page) == (["0", "1", "2"], ["0", "2"])

    def test_a_rename_keeps_the_colour(self, two):
        room, ann, bob, _a, b = two
        _rename(bob, "robert")
        _row(ann, b).locator(".turn-who", has_text="robert").wait_for()
        room.close_turn(b)
        _say(bob, "bob again")
        again = room.open_turn()
        _row(ann, again).wait_for()
        assert self._lanes(ann) == (["0", "1", "1"], ["0", "1"])


class TestNarrowScreen:
    def test_the_list_and_cards_fit_a_phone(self, room, people):
        ann = people("ann", width=375)
        bob = people("bob-with-a-long-nickname")
        _say(ann, "ann asks " + "very " * 60)
        a = room.open_turn()
        _say(bob, "bob asks")
        b = room.open_turn()
        b.do(lambda r: r.wait_in_place(True, [], [f"job #{i}" for i in range(20)]))
        a.do(lambda r: r.stale_loop({"turns_without_new": 9, "asking": True}))
        _card(ann, a).locator(".turn-stuck").wait_for()
        _card(ann, a).locator(CARD_STOP).wait_for()
        _until(ann, lambda: "⏳" in _screen(ann)["rows"][1][2], "bob waits in place")
        # 긴 이름이 멈춘 카드의 머리 — 이름은 줄고 제목은 남는다
        c = _card(ann, a)
        _row(bob, a).locator(".turn-stop").click()
        _until(bob, a.stop.is_set, "bob stops ann's turn")
        room.close_turn(a)
        c.locator(".task-meta", has_text="stopped by bob-with-a-").wait_for()
        head = c.locator("> .task-header").bounding_box()
        meta, title = (
            c.locator(s).first.bounding_box() for s in (".task-meta", ".task-title")
        )
        assert meta["x"] + meta["width"] <= head["x"] + head["width"]
        assert title["width"] > 40
        fits = ann.evaluate(
            """() => [...document.querySelectorAll('header, #turn-list, .turn-row, .turn-stop, .turn-foot, .turn-stuck, .card-task-group')]
          .filter((n) => n.offsetParent !== null)
          .filter((n) => { const r = n.getBoundingClientRect(); return r.left < 0 || r.right > innerWidth + 0.5 || r.width === 0; })
          .map((n) => n.className || n.id)"""
        )
        assert fits == []
        assert ann.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
        )

    @pytest.mark.parametrize(("width", "lines"), [(360, 2), (1200, 1)])
    def test_words_just_taken_stay_readable(self, room, people, width, lines):
        """대기 줄에서 막 넘어간 남의 말 — 상태 글이 말의 자리를 빼앗지 않는다: 좁으면 다음 줄로 내려간다."""
        ann, bob = people("ann", width=width), people("bob")
        _say(bob, "please look into the report " * 3)
        room.open_turn()
        row = ann.wait_for_function(
            """() => {
              const row = document.querySelector('.q-injected');
              if (!row) return null;
              const [r, text, state] = [row, row.querySelector('.queue-text'), row.querySelector('.queue-state')]
                .map((n) => n.getBoundingClientRect());
              return { share: text.width / r.width, below: state.top >= text.bottom, inside: state.right <= r.right };
            }""",
            timeout=5000,
        ).json_value()
        assert row["share"] > 0.6 and row["inside"]
        assert row["below"] == (lines == 2)

    @pytest.mark.parametrize("width", [360, 600, 1200])
    @pytest.mark.parametrize("name", ["bob", "Maximiliana Featherstone"])
    def test_who_stopped_a_turn_comes_before_the_request(
        self, room, people, name, width
    ):
        """긴 요청이 자리를 내준다 — "stopped by" 와 짧은 이름은 언제나 온전하고, 긴 이름은 전화에서만 줄며 전부는 title 에
        있다. 카드의 다른 단추는 그대로 눌린다."""
        ann, other = people("ann", width=width), people(name)
        _say(ann, "please look into the report " * 3)
        a = room.open_turn()
        _say(other, "hi")
        b = room.open_turn()
        _row(other, a).locator(".turn-stop").click()
        _until(other, a.stop.is_set, "ann's turn is stopped")
        room.close_turn(a)
        card = _card(ann, a)
        meta = card.locator("> .task-header > .task-meta", has_text="stopped by")
        meta.wait_for()
        label_whole, name_whole = meta.evaluate(
            """(n) => {
              const cut = n.scrollWidth > n.clientWidth ? 12 : 0; // 줄임표의 자리
              const end = n.getBoundingClientRect().right - cut + 0.5;
              const label = document.createRange();
              label.selectNode(n.firstChild);
              return [label, n.querySelector('bdi')].map((x) => x.getBoundingClientRect().right <= end);
            }"""
        )
        assert label_whole
        assert name_whole or (width == 360 and name != "bob")
        assert meta.get_attribute("title") == meta.text_content()
        assert f"stopped by {name} (" in meta.text_content()
        head, title = (
            card.locator(s).first.bounding_box()
            for s in (".task-header", ".task-title")
        )
        box = meta.bounding_box()
        assert box["x"] + box["width"] <= head["x"] + head["width"]
        assert title["width"] > 40
        card.locator(COPY).click(trial=True)
        _card(ann, b).locator(CARD_STOP).click(trial=True)
        card.locator("> .task-header > .task-chevron").click()
        assert card.locator("> .task-body").is_hidden()


class TestTheListIsNeverOld:
    def test_a_rename_is_in_the_list(self, two):
        _room, ann, bob, _a, b = two
        _rename(bob, "robert")
        _row(ann, b).locator(".turn-who", has_text="robert").wait_for()

    def test_a_redraw_keeps_the_keyboard_focus(self, two):
        _room, ann, _bob, a, b = two
        _row(ann, b).locator(".turn-stop").focus()
        a.do(lambda r: r.stale_loop({"turns_without_new": 3}))
        _row(ann, a).locator(".turn-note", has_text="no new results").wait_for()
        focused = ann.evaluate("document.activeElement.getAttribute('aria-label')")
        assert focused == f"Stop bob's turn {b.id}"

    def test_a_change_during_a_fetch_is_fetched_too(self, two):
        """가져오는 사이 또 바뀌면 끝난 뒤 한 번 더 — 늦은 옛 답이 목록으로 남지 않는다."""
        room, ann, _bob, a, b = two
        _until(ann, lambda: len(_screen(ann)["rows"]) == 2, "both turns are listed")
        held = []
        ann.route(
            "**/api/turns",
            lambda route: held.append((route, route.fetch())),
            times=1,
        )
        room.close_turn(b)
        _until(ann, lambda: held, "an answer is on its way")
        route, old = held[0]
        assert a.id in [t["id"] for t in old.json()["turns"]]
        room.close_turn(a)
        _until(ann, lambda: _screen(ann)["cards"][0]["done"], "ann's turn closed")
        route.fulfill(response=old)
        _until(ann, lambda: _screen(ann)["rows"] == [], "nobody's turn is listed")


class TestChangedFilesLine:
    def test_it_stands_under_the_latest_answer_inside_its_turn_card(self, two):
        """main 의 마지막 답 아래 서는 Δ 줄 — 병렬 방의 답은 턴 카드 안에 있다."""
        room, ann, _bob, a, b = two
        changed = {
            "enabled": True,
            "files": [{"path": "a.py", "status": "M"}],
            "baseline": {"kind": "session", "when": "2026-01-01T00:00:00Z"},
        }
        ann.route("**/api/changes", lambda route: route.fulfill(json=changed))
        for turn, words in ((a, "first answer"), (b, "second answer")):
            turn.do(lambda r, w=words: r.final(w, 1))
            _card(ann, turn).locator(".final", has_text=words).wait_for()
            room.close_turn(turn)
            _card(ann, turn).locator(".card-assistant .final-changes").wait_for()
            assert ann.locator(".final-changes").count() == 1


class TestJumpToAnOpenItem:
    def test_a_jump_opens_the_collapsed_turn_card(self, two):
        _room, ann, _bob, a, _b = two
        bubble = _card(ann, a).locator(".card-user")
        bubble.evaluate("(n) => { n.dataset.hidx = '41'; }")
        _card(ann, a).locator(".task-title").click()
        assert bubble.is_hidden()
        ann.evaluate(
            "document.dispatchEvent(new CustomEvent('agentcli:jump', { detail: { hidx: 41 } }))"
        )
        bubble.wait_for(state="visible")
        assert "tv-nav-hl" in bubble.get_attribute("class")


class TestACardBeforeItsTurnIsKnown:
    def test_no_stop_until_the_list_has_the_turn(self, two):
        """카드가 목록보다 먼저 온다 — 이름 없는 빈 Stop 이 서지 않는다."""
        room, ann, bob, _a, b = two
        room.close_turn(b)
        _until(ann, lambda: len(_screen(ann)["rows"]) == 1, "only ann's turn is listed")
        held, known = [], []

        def answer(route):
            route.continue_() if known else held.append(route)

        ann.route("**/api/turns", answer)
        _say(bob, "bob again")
        turn = room.open_turn()
        stop = _card(ann, turn).locator(CARD_STOP)
        stop.wait_for(state="attached")
        _until(ann, lambda: held, "the list is on its way")
        assert stop.is_hidden()
        turn.do(lambda r: r.stale_loop({"turns_without_new": 3}))
        _card(ann, turn).locator(".turn-stuck").wait_for()  # 띠가 카드를 다시 그렸다
        assert stop.is_hidden()
        known.append(True)
        for route in held:
            route.continue_()
        stop.wait_for()


class TestAPictureInATurn:
    def test_left_out_is_about_its_own_turn(self, two):
        """같은 그림이 두 턴에 있다 — "빠짐" 은 그것을 뺀 턴의 것에만 선다."""
        _room, ann, _bob, a, b = two
        picture = {"path": "p.png", "mime": "image/png", "sha256": "0" * 64}
        picture |= {"width": 4, "height": 4, "bytes": 9}
        for turn in (a, b):
            turn.do(
                lambda r: r.push_user_message("look", author="ann", media=[picture])
            )
        a.do(lambda r: r.media_view({"0" * 64: "image"}))
        _card(ann, a).locator(".media-mark").wait_for()
        assert _card(ann, b).locator(".media-item").count() == 1
        assert _card(ann, b).locator(".media-mark").count() == 0


class TestSerialRoomsHaveNoTurnScreen:
    def test_nothing_new_is_drawn_or_asked(self, stack, page):
        asked = []
        page.on("request", lambda r: asked.append(r.url))
        stack.emit_ready()
        page.goto(stack.url)
        stack.wait_connected()
        stack.renderer.worker_busy()
        page.wait_for_selector("#chat-stop:not([hidden])")
        assert page.locator("#turn-chip").is_hidden()
        assert page.locator("#turn-list").is_hidden()
        assert page.get_attribute("#chat-stop", "title") == "Stop main's current run"
        assert page.locator("#chat-stop-more").is_hidden()
        assert not [u for u in asked if "/api/turn" in u]
        (stream,) = [u for u in asked if "/api/stream" in u]
        assert re.search(r"\?viewer=v[0-9a-f]{32}$", stream)
        with page.expect_request("**/api/input") as sent:
            _say(page, "hello")
        assert stream.endswith("=" + sent.value.post_data_json["viewer"])
        stack.renderer.wait_in_place(True, [{"id": "r-1", "from": "agent:agt-1"}])
        page.locator("#open-items .oi-wait", has_text="type to steer it").wait_for()
        stack.renderer.stale_loop({"turns_without_new": 3})
        page.locator("#stuck-band:not([hidden])").wait_for()
