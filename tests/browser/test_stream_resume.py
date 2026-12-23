"""끊겼다 다시 붙은 화면 — 잃은 것도 겹친 것도 없다 (F10, 실브라우저).

재는 법은 하나다: 같은 방을 두 화면이 본다. 하나(``steady``)는 끊긴 적이 없고, 하나(``away``)는 끊긴 사이 일이 벌어진다.
다시 붙은 뒤 두 화면의 대화가 글자 그대로 같아야 한다. 세 가지 방(직렬·병렬·거절)이 같은 시나리오를 지난다.
서버 쪽 계약은 `tests/test_web_stream_resume.py`.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager

import pytest

import agent_cli.render.web_hub as hub_mod
from agent_cli.render.web_hub import _CLOSE_SENTINEL, WebConnection
from agent_cli.web.server import WebServer
from agent_cli.web.surface import WebSurface
from tests.browser.conftest import ParallelStack, WebStack

pytestmark = pytest.mark.browser


class _SerialRun:
    """직렬 방의 런 하나 — 펌프의 걸음 그대로 연다. 병렬 방의 `LiveTurn` 과 같은 얼굴."""

    def __init__(self, room):
        self._room = room
        opened = room.server.main_input.wait_to_open(timeout=0)
        room.renderer.worker_busy()
        room.surface.echo(opened["message"])

    def do(self, fn):
        fn(self._room.renderer)

    def close(self):
        assert self._room.server.main_input.wait_to_open(timeout=0) is None
        self._room.renderer.worker_idle()


class _Room:
    """계약이 다른 방들의 한 얼굴."""

    def __init__(self, kind: str):
        self.kind = kind
        if kind == "parallel":
            self.stack = ParallelStack()
        else:
            self.stack = WebStack(refuse_when_busy=kind == "reject")
            self.stack.surface = WebSurface(
                renderer=self.stack.renderer,
                server=self.stack.server,
                ctx=self.stack.ctx,
                binding=self.stack.binding,
                dispatch=lambda *a: False,
            )
        self.renderer = self.stack.renderer
        self.hub = self.renderer.hub
        self._speakers = 0

    def run(self, text: str):
        """새 사람의 말로 런(병렬 방이면 그 사람의 턴)을 연다."""
        self._speakers += 1
        self.stack.server.enqueue(f"api-{self._speakers}", text)
        if self.kind == "parallel":
            return self.stack.open_turn()
        return _SerialRun(self.stack)

    def close(self, run) -> None:
        if self.kind == "parallel":
            self.stack.close_turn(run)
        else:
            run.close()

    def restarted(self) -> _Room:
        """같은 주소에 다시 뜬 서버 — 새 프로세스처럼 허브가 새것이다."""
        port = int(self.stack.base.rsplit(":", 1)[1])
        for conn in list(self.hub._connections):
            conn.queue.put(_CLOSE_SENTINEL)
        self.stack.stop()
        after = _Room(self.kind)
        after.stack._config.port = port
        after.stack.start()
        return after


@pytest.fixture(params=["serial", "parallel", "reject"])
def room(request):
    r = _Room(request.param)
    r.stack.start()
    r.stack.emit_ready()
    yield r
    r.stack.stop()


@pytest.fixture
def open_page(browser):
    contexts = []

    def go(room, name: str = "", context=None):
        ctx = context
        if ctx is None:
            ctx = browser.new_context(viewport={"width": 1100, "height": 750})
            contexts.append(ctx)
            if name:
                ctx.add_init_script(
                    f"localStorage.setItem('agentcli_nickname', {name!r});"
                )
        page = ctx.new_page()
        page.errors = []
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        page.goto(room.stack.url)
        page.wait_for_selector("body:not(.loading)")
        page.evaluate("window.samePage = true")
        return page

    yield go
    for ctx in contexts:
        ctx.close()


@pytest.fixture
def pages(room, open_page):
    """``(steady, away)`` — 서로 다른 사람 둘."""
    return open_page(room, "steady"), open_page(room, "away")


def _until(page, cond, what: str, timeout: float = 10.0) -> None:
    """``cond()`` 가 참이 될 때까지 — 그동안 Playwright 를 돌린다."""
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"never happened: {what}"
        page.wait_for_timeout(20)


def _conn(page) -> str:
    return page.evaluate("window.AGENTCLI_CONN_ID")


def _roster(page) -> list[str]:
    """이 화면의 명단에 선 이름들."""
    return page.locator("#viewers bdi").all_inner_texts()


def _name_of(page) -> str:
    """이 화면이 "(you)" 로 보이는 이름."""
    mine = "() => (document.getElementById('viewers').textContent.match(/([^,·]+) [(]you[)]/) || [])[1]"
    return page.wait_for_function(mine).json_value().strip()


def _bare(server, event, data, *_conn):
    """번호 없는 SSE 조각 — ``id:`` 줄을 떼는 것이 사이에 있다."""
    return {"event": event, "data": json.dumps(data, ensure_ascii=False)}


def _ask(page, text: str) -> None:
    """입력창으로 말해 대기열에 세운다."""
    page.fill("#input", text)
    page.press("#input", "Enter")
    page.locator("#queue-list .queue-item", has_text=text).wait_for()


def _attached(page, was: str) -> None:
    _until(
        page,
        lambda: (
            _conn(page) not in (None, was)
            and page.locator("body:not(.loading) #conn-status.up").count() == 1
        ),
        "the page is attached again",
    )


@contextmanager
def _cut(room, page, *, reopens: bool = False):
    """``page`` 의 스트림만 끊는다 — 블록 안이 끊긴 사이이고, 나오면 EventSource 가 스스로 다시 붙어 있다
    (``reopens`` 면 페이지가 새로 열려 있다)."""
    was = _conn(page)
    page.context.set_offline(True)
    for conn in list(room.hub._connections):
        if conn.id == was:
            conn.queue.put(_CLOSE_SENTINEL)
    page.locator("#conn-status.down").wait_for()
    yield
    page.context.set_offline(False)
    if reopens:
        page.wait_for_function("() => !window.samePage")
        page.wait_for_selector("body:not(.loading)")
    else:
        _attached(page, was)


def _drawn(page) -> list[str]:
    """대화에 선 것 전부, 위에서 아래로 — 화면마다 다른 시각, 흐르는 초, 따로 가져오는 모델 시점의 틀은 뺀다."""
    return page.evaluate(
        """() => [...document.querySelectorAll('#messages > *')].map((card) => {
          const c = card.cloneNode(true);
          c.querySelectorAll('.card-time, .gen, .ctx-top, .ctx-tail').forEach((t) => t.remove());
          return c.textContent.replace(/\\d+(\\.\\d+)?s\\b/g, '').replace(/\\s+/g, ' ').trim();
        }).filter(Boolean)"""
    )


def _same(steady, away) -> list[str]:
    """두 화면의 대화가 같아졌다 — 그 대화를 준다. 새로 연 페이지가 아니라 이어 그린 페이지다."""
    deadline = time.monotonic() + 10
    while _drawn(away) != _drawn(steady) and time.monotonic() < deadline:
        away.wait_for_timeout(20)
    away.wait_for_timeout(200)  # 뒤늦게 겹쳐 오는 것이 없다
    seen = _drawn(away)
    assert seen == _drawn(steady)
    assert away.evaluate("window.samePage") is True
    assert steady.errors == away.errors == []
    return seen


class TestNothingLostNothingDoubled:
    def test_a_cut_in_the_middle_of_an_answer(self, room, pages):
        steady, away = pages
        run = room.run("the question")
        run.do(lambda r: r.stream_chunk("the first half "))
        away.locator(".gen").wait_for()
        with _cut(room, away):
            run.do(lambda r: r.stream_chunk("and the second"))
            run.do(lambda r: r.stream_end())
            run.do(lambda r: r.final("the whole answer", 1))
        away.get_by_text("the whole answer").first.wait_for()
        seen = " ".join(_same(steady, away))
        assert seen.count("the whole answer") == 1
        assert away.locator(".gen").count() == 0
        assert away.locator("#messages .bubble").count() == 1
        run.do(lambda r: r.final("and one more", 2))
        away.get_by_text("and one more").first.wait_for()
        room.close(run)
        _same(steady, away)

    def test_a_cut_during_a_tool_card(self, room, pages):
        steady, away = pages
        run = room.run("the question")
        run.do(lambda r: r.thought("first I look", 1))
        run.do(lambda r: r.action("shell", '{"command": "ls one"}', 1))
        away.get_by_text("ls one").first.wait_for(state="attached")
        with _cut(room, away):
            run.do(lambda r: r.observation("listing one", 1, tool_name="shell"))
            run.do(lambda r: r.thought("then I look again", 2))
            run.do(lambda r: r.action("shell", '{"command": "ls two"}', 2))
        run.do(lambda r: r.observation("listing two", 2, tool_name="shell"))
        away.get_by_text("listing two").first.wait_for(state="attached")
        seen = " ".join(_same(steady, away))
        for thought in ("first I look", "then I look again"):
            assert seen.count(f"Thinking{thought}") == 1
        assert away.locator("#messages .card-assistant").count() == 2
        assert "listing one" in seen and "listing two" in seen
        room.close(run)
        _same(steady, away)

    def test_a_confirmation_stays_open_over_a_cut(self, room, pages):
        steady, away = pages
        results: list = []
        run = room.run("the question")
        room.stack.start_confirm(results, "May I do it?")
        away.locator(".ask-confirm .confirm-btn").first.wait_for()
        away.fill(".ask-confirm .ask-answer", "half a no")
        with _cut(room, away):
            run.do(lambda r: r.status("info", "meanwhile"))
        assert away.locator(".ask-confirm").count() == 1
        assert away.input_value(".ask-confirm .ask-answer") == "half a no"
        assert results == []
        _same(steady, away)
        away.locator(".ask-confirm .confirm-btn").first.click()
        _until(away, lambda: bool(results), "the answer arrives")
        assert results == [("approve", "half a no")]
        for page in (steady, away):
            page.locator(".ask-confirm").wait_for(state="detached")
        room.close(run)
        _same(steady, away)

    def test_a_confirmation_answered_while_away_is_gone(self, room, pages):
        steady, away = pages
        results: list = []
        run = room.run("the question")
        room.stack.start_confirm(results, "May I do it?")
        away.locator(".ask-confirm .confirm-btn").first.wait_for()
        with _cut(room, away):
            steady.locator(".ask-confirm .confirm-btn").first.click()
            _until(steady, lambda: bool(results), "the answer arrives")
            run.do(lambda r: r.final("done as allowed", 1))
        away.locator(".ask-confirm").wait_for(state="detached")
        assert " ".join(_same(steady, away)).count("done as allowed") == 1
        room.close(run)

    def test_lines_that_are_not_kept_for_newcomers(self, room, pages, open_page):
        """상태 줄·압축 줄은 새로 온 사람에게 재생하지 않는다 — 그래도 끊겼다 붙은 화면은 놓치지 않는다."""
        steady, away = pages
        run = room.run("the question")
        run.do(lambda r: r.compaction(phase="start", old_tokens=9000))
        with _cut(room, away):
            run.do(
                lambda r: r.compaction(phase="done", old_tokens=9000, new_tokens=3000)
            )
            run.do(lambda r: r.final("the answer", 1))
        away.get_by_text("the answer").first.wait_for()
        seen = _same(steady, away)
        fresh = open_page(room, "late")
        fresh.get_by_text("the answer").first.wait_for()
        assert len(_drawn(fresh)) <= len(seen)
        assert " ".join(_drawn(fresh)).count("the answer") == 1
        room.close(run)

    def test_many_cuts_in_a_row(self, room, pages):
        """끊긴 채 쌓인 것 위에 다시 끊긴다 — 커서는 그때마다 받은 데까지다."""
        steady, away = pages
        run = room.run("the question")
        for n in range(4):
            run.do(lambda r, n=n: r.final(f"seen {n}.", n * 2 + 1))
            with _cut(room, away):
                run.do(lambda r, n=n: r.final(f"missed {n}.", n * 2 + 2))
        away.get_by_text("missed 3.").first.wait_for()
        seen = " ".join(_same(steady, away))
        for n in range(4):
            assert seen.count(f"seen {n}.") == seen.count(f"missed {n}.") == 1
        room.close(run)

    def test_a_cut_before_anything_was_said(self, room, pages):
        """번호 있는 이벤트를 하나도 받지 못한 페이지 — 그래도 끊긴 사이의 압축 줄을 놓치지 않고, 새로 열리지도 않는다."""
        steady, away = pages
        with _cut(room, away):
            room.renderer.compaction(phase="start", old_tokens=9000)
            room.renderer.compaction(phase="done", old_tokens=9000, new_tokens=3000)
            run = room.run("the question")
            run.do(lambda r: r.final("the answer", 1))
        away.get_by_text("the answer").first.wait_for()
        assert len(_same(steady, away)) >= 2
        assert away.locator("#messages").inner_text().count("9.0K") == 1
        room.close(run)

    def test_a_late_joiner_is_not_told_what_passed_before(self, room, pages, open_page):
        """압축 줄이 지나간 뒤에 온 사람 — 끊겼다 붙어도 그 줄이 뒤늦게 서지 않는다."""
        run = room.run("the question")
        run.do(lambda r: r.final("the answer", 1))
        room.renderer.compaction(phase="done", old_tokens=9000, new_tokens=3000)
        late = open_page(room, "late")
        late.get_by_text("the answer").first.wait_for()
        before = _drawn(late)
        with _cut(room, late):
            pass
        late.wait_for_timeout(300)
        assert _drawn(late) == before
        assert late.evaluate("window.samePage") is True
        room.close(run)

    def test_someone_who_joins_late_and_is_cut(self, room, pages, open_page):
        steady, away = pages
        run = room.run("the question")
        run.do(lambda r: r.final("before anyone came", 1))
        late = open_page(room, "late")
        late.get_by_text("before anyone came").first.wait_for()
        with _cut(room, late):
            run.do(lambda r: r.final("while late was away", 2))
        late.get_by_text("while late was away").first.wait_for()
        room.close(run)
        _same(steady, late)
        _same(steady, away)

    def test_an_agent_killed_and_brought_back_while_away(self, room, pages):
        """죽을 때 창을 비우고 되살릴 때 옛 대화를 다시 싣는다 — 비운 것을 놓치면 같은 줄이 두 번 선다."""
        steady, away = pages
        r = room.renderer
        agent = {"key": "agt-1", "id": "agt-1", "state": "idle", "waiting": 0}
        r.agent_roster([{**agent, "profile": "p", "ctx_dir": "agents/agt-1"}])

        def talk():
            for n in (1, 2):
                r.agent_message(
                    key="agt-1",
                    direction="in",
                    author="main",
                    text=f"request {n}.",
                    item=f"r-{n}",
                    to="agt-1",
                    ts=1797557133.0 + n,
                )

        talk()
        for page in pages:
            page.locator('.ov-ch[data-key="agt-1"]').click()
            page.locator("#messages > .card-queued", has_text="request 2.").wait_for()
        once = _drawn(away)
        assert " ".join(once).count("request 1.") == 1
        with _cut(room, away):
            r.clear_agent_conversation("agt-1")
            talk()
        _until(away, lambda: _drawn(away) == once, "the window is as it was")
        away.wait_for_timeout(200)
        assert _drawn(away) == once == _drawn(steady)


class TestStartingOver:
    """이어 줄 수 없으면 겹쳐 그리지 않고 페이지를 새로 연다."""

    def test_after_a_server_restart(self, room, pages, monkeypatch):
        _steady, away = pages
        run = room.run("before the restart")
        run.do(lambda r: r.final("the old answer", 1))
        away.get_by_text("the old answer").first.wait_for()
        room.close(run)
        away.fill("#input", "half a tho")
        after = room.restarted()
        try:
            after.stack.emit_ready()
            again = after.run("after the restart")
            again.do(lambda r: r.final("the new answer", 1))
            away.wait_for_function("() => !window.samePage")
            away.get_by_text("the new answer").first.wait_for()
            seen = " ".join(_drawn(away))
            assert seen.count("the new answer") == 1
            assert "the old answer" not in seen
            assert away.input_value("#input") == "half a tho"
            after.close(again)
        finally:
            after.stack.stop()

    def test_when_the_missed_part_is_no_longer_kept(self, room, pages):
        steady, away = pages
        run = room.run("the question")
        run.do(lambda r: r.final("drawn before", 1))
        away.get_by_text("drawn before").first.wait_for()
        with _cut(room, away, reopens=True):
            hub = room.hub
            run.do(lambda r: r.final("missed", 2))
            hub._event_buffer.popleft()  # 앞의 것이 밀려났다 — 커서가 그보다 앞이다
            hub._gone = hub._seq
            run.do(lambda r: r.final("still kept", 3))
        away.get_by_text("still kept").first.wait_for()
        assert away.locator(".card-sys", has_text="⋯").count() == 1
        seen = " ".join(_drawn(away))
        assert [seen.count(t) for t in ("drawn before", "missed", "still kept")] == [
            1,
            1,
            1,
        ]
        assert steady.evaluate("window.samePage") is True
        room.close(run)

    def test_when_something_in_between_drops_the_numbers(
        self, room, pages, monkeypatch
    ):
        """``id:`` 줄이 오지 않는다 — 페이지는 제가 이어받지 못했음을 번호 없이도 안다."""
        monkeypatch.setattr(WebServer, "_sse_item", _bare)
        _steady, away = pages
        for page in pages:  # 번호를 받은 적 없는 페이지로 다시 시작한다
            page.reload()
            page.wait_for_selector("body:not(.loading)")
            page.evaluate("window.samePage = true")
        run = room.run("the question")
        run.do(lambda r: r.final("drawn before", 1))
        away.get_by_text("drawn before").first.wait_for()
        with _cut(room, away, reopens=True):
            run.do(lambda r: r.final("while away", 2))
        away.get_by_text("while away").first.wait_for()
        seen = " ".join(_drawn(away))
        assert seen.count("drawn before") == seen.count("while away") == 1
        room.close(run)


def test_a_page_that_is_cut_again_and_again_does_not_spin(open_page, monkeypatch):
    """붙을 때마다 곧 끊기고 번호도 오지 않는다 — 열린 지 10 초가 되어야 새로 연다. 기다리는 동안 친 글도 남는다."""
    monkeypatch.setattr(WebServer, "_sse_item", _bare)
    room = _Room("serial")
    room.stack.start()
    try:
        room.stack.emit_ready()
        start = time.monotonic()
        page = open_page(room, "ann")
        opened = []
        page.on("framenavigated", lambda _f: opened.append(time.monotonic()))
        end = start + 15
        while time.monotonic() < end:
            for conn in list(room.hub._connections):
                conn.queue.put(_CLOSE_SENTINEL)
            page.wait_for_timeout(200)
            if not opened:
                page.fill("#input", "typed while waiting")
                # 나이와 상태를 한 번에 읽는다 — 그 사이에 새로 열리면 새 페이지의 것을 보게 된다
                age, down = page.evaluate(
                    "[performance.now(), !!document.querySelector('#conn-status.down')]"
                )
                assert down or age < 7000  # 다시 붙었지만 이어받지 못해 기다린다
        assert len(opened) == 1 and opened[0] - start >= 10
        page.wait_for_selector("body:not(.loading)")
        assert page.input_value("#input") == "typed while waiting"
    finally:
        room.stack.stop()


def test_a_page_waits_for_a_server_that_is_down(open_page):
    """새로 열 때(열린 지 10초)가 되었는데 서버가 내려가 있다 — 페이지는 그대로 서 있다가, 서버가 답하면 새로 연다.
    페이지가 열린 지 1초에 서버가 다시 뜨고, 7초부터 14초까지 내려가 있다."""
    room = _Room("serial")
    room.stack.start()
    now = room  # 지금 떠 있는 서버
    try:
        page = open_page(room, "ann")

        def until(age: int) -> None:
            left = age - page.evaluate("performance.now()")
            assert left > 0, "too slow for the sequence"
            page.wait_for_timeout(left)

        page.fill("#input", "half a thought")
        until(1000)
        with page.expect_response(lambda r: "api/stream" in r.url and r.ok):
            now = room.restarted()  # 이어 주지 못한다 — 페이지는 스트림을 닫고 기다린다
        _until(page, lambda: not now.hub._connections, "the page let go of the stream")
        until(7000)
        now.stack.stop()
        until(14_000)
        assert page.evaluate("window.samePage") is True
        assert page.locator("#conn-status.down").count() == 1
        assert page.input_value("#input") == "half a thought"
        now = now.restarted()
        now.stack.emit_ready()
        page.wait_for_function("() => !window.samePage")
        page.wait_for_selector("body:not(.loading)")
        page.locator("#conn-status.up").wait_for()
        assert page.input_value("#input") == "half a thought"
    finally:
        now.stack.stop()


class TestWhoIAm:
    def test_my_name_comes_back(self, room, open_page):
        """직렬 방은 접속마다 이름을 새로 준다 — 끊겼다 붙어도 남들에게 쓰던 이름이다. 저장해 두지 않은 이름도."""
        ann = open_page(room, "ann")
        bob = open_page(room)  # 기본 이름을 그대로 둔 사람
        ann.wait_for_function(
            "() => document.getElementById('viewers').textContent.includes('ann (you)')"
        )
        bobs = bob.evaluate(
            "document.getElementById('viewers').textContent.match(/([^,·]+) [(]you[)]/)[1].trim()"
        )
        for page, name in ((ann, "ann"), (bob, bobs)):
            with _cut(room, page):
                pass
            for viewer in (ann, bob):
                viewer.wait_for_function(
                    "(name) => document.getElementById('viewers').textContent.split(name).length === 2",
                    arg=name,
                )

    def test_a_drawn_name_a_newcomer_got_meanwhile_is_theirs(
        self, room, open_page, monkeypatch
    ):
        """고른 적 없는 이름은 되찾을 때 남이 쓰고 있으면 그 사람 것이다 — 모델은 그 이름을 말한 사람으로 읽는다."""
        ann, cat = open_page(room, "ann"), open_page(room)
        name = _name_of(cat)
        with _cut(room, cat):
            _until(ann, lambda: name not in _roster(ann), "the server saw cat leave")
            monkeypatch.setattr(hub_mod, "_NICKNAMES", [name])
            new = open_page(room)
            assert _name_of(new) == name
        cat.wait_for_timeout(500)
        for viewer in (ann, cat, new):
            names = _roster(viewer)
            assert len(names) == len(set(names)) == 3, names
        now = _name_of(cat)
        assert _name_of(new) == name != now
        # 옛 이름은 놓았다 — 그 이름이 비어도, 다시 끊겨도 지금 이름 그대로다
        new.context.close()
        _until(ann, lambda: name not in _roster(ann), "the newcomer left")
        with _cut(room, cat):
            pass
        _until(ann, lambda: set(_roster(ann)) == {"ann", now}, "cat kept the name")

    def test_a_newcomer_who_gets_the_name_while_i_ask_keeps_it(
        self, room, open_page, monkeypatch
    ):
        """명단을 받을 때는 비어 있던 이름 — 되찾는 말이 가는 사이에 온 사람이 받았다. 가리는 것은 서버다."""
        ann, cat = open_page(room, "ann"), open_page(room)
        name = _name_of(cat)

        def newcomer_first(route):
            monkeypatch.setattr(hub_mod, "_NICKNAMES", [name])
            room.hub.register(WebConnection(id="new"))
            route.continue_()

        cat.route("**/api/nickname", newcomer_first)
        others = [n for n in hub_mod._NICKNAMES if n != name]
        monkeypatch.setattr(hub_mod, "_NICKNAMES", others)
        with _cut(room, cat):
            pass
        if room.kind == "parallel":  # 서버가 사람의 이름을 돌려주었다 — 물을 것이 없다
            assert _name_of(cat) == name
            return
        _until(ann, lambda: len(_roster(ann)) == 3, "the newcomer is here")
        ann.wait_for_timeout(300)
        names = _roster(ann)
        assert names.count(name) == 1 and len(set(names)) == 3
        assert room.hub.nickname_for("new") == name != _name_of(cat)

    def test_a_chosen_name_comes_back_even_if_someone_else_has_it(
        self, room, open_page
    ):
        """이 규칙은 이름을 접속마다 주는 방의 것이다 — 병렬 방의 서버는 남이 쓰는 이름을 돌려주지 않는다."""
        ann, bob = open_page(room, "ann"), open_page(room, "bob")
        assert _name_of(ann) == "ann"
        with _cut(room, ann):
            conn = _conn(bob)
            _until(bob, lambda: "ann" not in _roster(bob), "the server saw ann leave")
            assert room.hub.set_nickname(conn, "ann")
        called = 1 if room.kind == "parallel" else 2
        _until(bob, lambda: len(_roster(bob)) == 2, "ann is back")
        _until(bob, lambda: _roster(bob).count("ann") == called, "ann's name")

    def test_my_old_connection_still_open_does_not_keep_my_name(
        self, room, open_page, monkeypatch
    ):
        """서버는 끊긴 줄을 늦게 안다 — 거듭 끊겨 옛 접속이 여럿 남아 있어도 다 나다."""
        cat = open_page(room)
        name = _name_of(cat)
        monkeypatch.setattr(room.hub, "unregister", lambda conn: None)
        for n in (2, 3):
            with _cut(room, cat):
                pass
            _until(cat, lambda n=n: _roster(cat) == [name] * n, "all of them are me")

    @pytest.mark.parametrize("answer", ["none", "gone"])
    def test_cut_again_before_the_name_came_back(
        self, room, open_page, monkeypatch, answer
    ):
        """되찾는 말이 가다가 끊겼다(답이 없거나, 서버가 그 접속을 이미 보냈다) — 다음에 붙어서 다시 묻는다. 그 사이 받은
        이름이 내 이름이 되지 않는다."""
        cat = open_page(room)
        name = _name_of(cat)
        others = [n for n in hub_mod._NICKNAMES if n != name]
        monkeypatch.setattr(hub_mod, "_NICKNAMES", others)  # 우연히 다시 뽑히지 않게
        cat.route(
            "**/api/nickname",
            lambda route: (
                route.abort() if answer == "none" else route.fulfill(json={"ok": False})
            ),
        )
        with _cut(room, cat):
            pass
        cat.wait_for_timeout(300)
        cat.unroute("**/api/nickname")
        with _cut(room, cat):
            pass
        _until(cat, lambda: _roster(cat) == [name], "the name is back")

    @pytest.mark.parametrize("given", ["another name", "the same name"])
    def test_a_name_chosen_after_a_cut_is_the_one_that_stays(
        self, room, open_page, monkeypatch, given
    ):
        """다시 붙은 뒤에 이름을 바꿨다 — 옛 이름으로 되돌아가지 않고, 또 끊겨도 바꾼 이름이다. 다시 붙을 때 서버가 다른
        이름을 뽑아 주었어도(되찾는다), 같은 이름을 뽑아 주었어도(되찾을 것이 없다)."""
        monkeypatch.setattr(hub_mod, "_NICKNAMES", ["tulip"])
        ann, cat = open_page(room, "ann"), open_page(room)
        if given == "another name":
            monkeypatch.setattr(hub_mod, "_NICKNAMES", ["poppy"])
        with _cut(room, cat):
            pass
        _until(ann, lambda: len(_roster(ann)) == 2, "cat is back")
        cat.click("#rename-btn")
        cat.fill("#nb-input", "zoe")
        cat.press("#nb-input", "Enter")
        _until(ann, lambda: _roster(ann) == ["ann", "zoe"], "cat is called zoe")
        ann.reload()  # 명단이 다시 온다
        _until(cat, lambda: sorted(_roster(cat)) == ["ann", "zoe"], "ann is back")
        cat.wait_for_timeout(300)
        assert _name_of(cat) == "zoe"
        with _cut(room, cat):
            pass
        _until(cat, lambda: sorted(_roster(cat)) == ["ann", "zoe"], "still zoe")
        # 한 번 더 바꾼다 — 처음 고른 이름으로도 돌아가지 않는다
        cat.click("#rename-btn")
        cat.fill("#nb-input", "eve")
        cat.press("#nb-input", "Enter")
        _until(ann, lambda: sorted(_roster(ann)) == ["ann", "eve"], "cat is called eve")
        with _cut(room, cat):
            pass
        _until(cat, lambda: sorted(_roster(cat)) == ["ann", "eve"], "still eve")
        cat.wait_for_timeout(300)
        assert _name_of(cat) == "eve"

    def test_my_waiting_line_can_still_be_cancelled(self, room, pages):
        """두 번 끊겼다 붙어도 끊기기 전에 보낸 말의 ✕ 는 남는다 — 남의 줄에는 없다."""
        if room.kind == "reject":
            pytest.skip("this room queues nothing")
        steady, away = pages
        if room.kind == "serial":
            room.run("the first question")
        for page, first, text in (
            (away, "what is this", "never mind"),
            (steady, "how is that", "keep this"),
        ):
            if room.kind == "parallel":  # 제 턴이 돌고 있어야 그 사람의 말이 줄을 선다
                _ask(page, first)
                room.stack.open_turn()
            _ask(page, text)
        for _ in range(2):
            with _cut(room, away):
                pass
        mine = away.locator(".queue-item", has_text="never mind")
        assert away.locator(".queue-cancel").count() == 1
        mine.locator(".queue-cancel").click()
        away.locator(".queue-item.q-cancelled", has_text="never mind").wait_for()
        _until(
            steady,
            lambda: not steady.locator(".queue-item", has_text="never mind").count(),
            "it left the queue",
        )
        assert steady.locator(".queue-item", has_text="keep this").count() == 1

    def test_words_taken_up_while_away_do_not_read_cancelled(self, room, pages):
        steady, away = pages
        run = None
        if room.kind == "serial":
            run = room.run("the first question")
        if room.kind == "reject":
            pytest.skip("this room queues nothing")
        if room.kind == "parallel":
            run = room.run("the first question")
            other = room.run("the second question")
        away.fill("#input", "and then this")
        away.press("#input", "Enter")
        line = away.locator("#queue-list .queue-item", has_text="and then this")
        line.wait_for()
        with _cut(room, away):
            if room.kind == "parallel":
                room.close(other)
                other = room.stack.open_turn()
            else:
                room.stack.surface.echo(
                    room.stack.server.main_input.wait_to_open(timeout=0)["message"]
                )
        # 끊기기 전의 접속으로 보낸 말도 이 페이지의 말이다
        away.locator("#queue-list", has_text="My request applied").wait_for()
        away.wait_for_timeout(1600)  # 매칭이 없으면 1.4 초 뒤에 "취소됨" 이 된다
        assert "ancelled" not in away.locator("#queue-list").inner_text()
        assert " ".join(_same(steady, away)).count("and then this") >= 1
        if room.kind == "parallel":
            room.close(other)
        room.close(run)


def test_the_workspace_chip_copies_once(browser):
    """`ready` 는 붙을 때마다 온다 — 칩의 처리기가 겹쳐 걸리지 않는다."""
    room = _Room("serial")
    room.stack.start()
    room.stack.emit_ready()
    ctx = browser.new_context()
    try:
        ctx.add_init_script(
            "window.copied = [];"
            "Object.defineProperty(navigator, 'clipboard',"
            " {value: {writeText: (t) => { window.copied.push(t); return Promise.resolve(); }}});"
        )
        page = ctx.new_page()
        page.goto(room.stack.url)
        page.wait_for_selector("body:not(.loading)")
        with _cut(room, page):
            pass
        page.locator("#chip-ws").click()
        page.wait_for_function("() => window.copied.length > 0")
        assert page.evaluate("window.copied") == [room.renderer._workspace]
    finally:
        ctx.close()
        room.stack.stop()


class TestSeveralTurnsAtOnce:
    """함께 도는 두 턴이 쉬지 않고 내는 동안 한 화면이 거듭 끊긴다."""

    @pytest.fixture
    def room(self):
        r = _Room("parallel")
        r.stack.start()
        r.stack.emit_ready()
        yield r
        r.stack.stop()

    def test_the_page_that_kept_falling_off_shows_the_same(self, room, pages):
        steady, away = pages
        tab = away.context.new_page()  # 같은 사람의 다른 탭
        tab.errors = []
        tab.goto(room.stack.url)
        tab.wait_for_selector("body:not(.loading)")
        tab.evaluate("window.samePage = true")
        turns = [room.run(f"question {k}") for k in range(2)]
        going = threading.Event()
        going.set()
        counts = [0, 0]

        def talk(k: int) -> None:
            while going.is_set():
                n = counts[k] = counts[k] + 1

                def step(r, n=n):
                    r.thought(f"thinking {k}.{n}.", n)
                    r.action("shell", f'{{"command": "run {k}.{n}."}}', n)
                    r.stream_chunk("tick")
                    r.observation(f"result {k}.{n}.", n, tool_name="shell")

                turns[k].do(step)
                time.sleep(0.15)

        threads = [threading.Thread(target=talk, args=(k,)) for k in range(2)]
        for t in threads:
            t.start()
        try:
            for _ in range(4):
                with _cut(room, away):  # 두 탭이 함께 오프라인이 된다
                    away.wait_for_timeout(150)
        finally:
            going.clear()
            for t in threads:
                t.join()
        for turn in turns:
            room.close(turn)
        seen = " ".join(_same(steady, away))
        for k in range(2):
            assert counts[k] > 5
            for n in range(1, counts[k] + 1):
                assert seen.count(f"Thinkingthinking {k}.{n}.") == 1
        _same(steady, tab)
