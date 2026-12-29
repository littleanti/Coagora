"""보기 링크로 연 페이지 (F11, 실브라우저) — 방이 그대로 보이고, 조작이 없고, 거절될 요청을 내지 않는다.

방 하나에 화면의 모든 조작이 서는 장면(`_scene`)을 만들고 참가자의 페이지와 관전자의 페이지를 나란히 본다. 관전자의
페이지에 남아도 되는 조작은 표(`_KEPT`)로 적는다 — 새 조작이 생기면 표에 없어 실패한다.
서버의 거절은 `tests/test_web_spectators.py` 가 길마다 본다.
"""

from __future__ import annotations

import time

import pytest

from agent_cli.web.surface import WebSurface
from tests.browser.conftest import ParallelStack, WebStack

pytestmark = pytest.mark.browser

WATCH = "watch-token"
AGT = "agt-reviewer"
GONE = "agt-gone"

#: 관전자의 화면에서 누를 수 있는 것 — 보는 방식만 바꾸고 아무 데도 묻지 않는다.
_KEPT = [
    "#chip-ws",  # 작업 폴더 경로 복사
    "#theme-btn",
    "#copy-all-btn",
    ".card-copy",
    ".code-copy",
    ".row",  # 카드의 줄 접기
    ".ov-ch, .ov-ch-lb",  # 채널 고르기 — 그 안의 정지·다시 부르기는 아니다
    ".oi-more",  # 장부 더 보기
    ".md-img-link",  # 바깥 그림의 주소
]

#: 보이는 조작 — 글을 쓰거나 누르는 것. ``kept`` 에 드는 것은 뺀다.
_CONTROLS = """(kept) => [...document.querySelectorAll(
    'button, input, textarea, select, a[href], summary, video, [role=button], [role=menuitem], [contenteditable]')]
  .filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0
                 && getComputedStyle(e).visibility !== 'hidden'; })
  .filter(e => !kept.some(k => e.matches(k)))
  .map(e => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + (e.className ? '.' + [...e.classList].join('.') : ''))"""


def _until(page, cond, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"never happened: {what}"
        page.wait_for_timeout(20)


def _scene(stack) -> None:
    """화면의 조작이 모두 서는 방 — 답, 그림, 에이전트 둘, 질문, 확인, 줄 선 말, 작업, 제자리 고리, 장부, 모델 시점."""
    r = stack.renderer
    stack.emit_ready()
    r.push_user_message(
        "[ann]: look at this",
        author="ann",
        media=[
            {
                "path": "shots/a.png",
                "mime": "image/png",
                "sha256": "a" * 64,
                "width": 4,
                "height": 3,
                "bytes": 99,
            },
            {
                "path": "shots/b.mp4",
                "mime": "video/mp4",
                "sha256": "b" * 64,
                "bytes": 4096,
            },
        ],
    )
    r.note_system_prompt([("Role", "secret-role-text")], 1, tail=[("State", "x")])
    r.thought("thinking about it", 1)
    r.action("shell", '{"command": "ls"}', 1)
    r.observation("listing", 1, tool_name="shell", success=True)
    r.final(
        "the answer\n\n![plan](docs/plan.png)\n\n```\ncode\n```\n"
        "![far](https://example.invalid/x.png)",
        1,
    )
    r.context_view(
        {"gone": {"hidx": 1}, "summary": "shortened before", "compactions": 1}
    )
    r.agent_roster(
        [
            {"key": AGT, "name": AGT, "profile": "rev", "state": "busy"},
            {"key": GONE, "name": GONE, "profile": "rev", "state": "dead"},
        ]
    )
    r.agent_message(key=AGT, direction="in", author="main", text="please review")
    r.open_questions([{"id": "q-1", "asker": AGT, "text": "which file?", "ts": 0}])
    r.open_confirms(
        [
            {
                "id": "c-1",
                "asker": "main",
                "label": "main",
                "title": "Dangerous command",
                "detail": "",
                "command": "rm -rf build",
                "danger_spans": [],
                "choices": [{"action": "allow_once", "label": "Allow once"}],
            }
        ]
    )
    r.jobs_changed(
        {
            "count": 1,
            "list": [
                {
                    "id": "j-1",
                    "pid": 1,
                    "owner": "main",
                    "command": "sleep 60",
                    "started_at": time.time(),
                    "stopping": False,
                }
            ],
        }
    )
    r.stale_loop({"turns_without_new": 4, "asking": True})
    r.wait_in_place(True, [{"id": "r-1", "from": AGT}])
    r.open_items(
        {
            "items": [
                {
                    "id": f"r-{i}",
                    "source": "user",
                    "who": "ann",
                    "head": f"open thing {i}",
                    "closer": "complete",
                    "turns": 1,
                    "hidx": None,
                }
                for i in range(8)
            ],
            "budget": {"left": 6, "total": 6},
        }
    )


def _stack(kind: str):
    if kind == "parallel":
        s = ParallelStack(max_concurrent=1)
    else:
        s = WebStack()
        s.surface = WebSurface(
            renderer=s.renderer,
            server=s.server,
            ctx=s.ctx,
            binding=s.binding,
            dispatch=lambda *a: False,
        )
    s.kind = kind
    s.server.view_token = WATCH
    return s


@pytest.fixture(params=["serial", "parallel"])
def stack(request):
    s = _stack(request.param)
    s.start()
    yield s
    s.stop()


@pytest.fixture
def open_page(browser):
    contexts = []

    def go(stack, token: str, *, storage: str = ""):
        ctx = browser.new_context(viewport={"width": 1100, "height": 900})
        contexts.append(ctx)
        if storage:
            ctx.add_init_script(storage)
        page = ctx.new_page()
        page.errors, page.asked = [], []
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        page.on(
            "request",
            lambda q: page.asked.append((q.method, q.url[len(stack.base) :])),
        )
        page.goto(f"{stack.base}/?token={token}")
        page.wait_for_selector("body:not(.loading)")
        return page

    yield go
    for ctx in contexts:
        ctx.close()


def _asked_api(page) -> set[tuple[str, str]]:
    return {(m, u.split("?")[0]) for m, u in page.asked if u.startswith("/api/")}


def test_the_room_is_there_and_no_control_is(stack, open_page):
    """참가자와 같은 대화가 보이고, 표에 적은 것 말고는 누를 것이 없다."""
    _scene(stack)
    if stack.kind == "parallel":
        stack.server.enqueue("api-1", "running words")
        stack.open_turn()
    stack.server.enqueue("api-2", "words in line")
    member = open_page(stack, stack.token)
    watcher = open_page(stack, WATCH)
    for page in (member, watcher):
        page.wait_for_selector("#queue-list .queue-item")
        page.wait_for_selector("#ask-tray .ask-confirm")
        page.wait_for_selector("#job-chips .job-chip")
        page.wait_for_selector("#stuck-band:not([hidden])")
    if stack.kind == "parallel":
        watcher.wait_for_selector("#turn-list .turn-row")

    # 장면이 조작을 다 세웠는가 — 참가자의 화면에서 센다
    member.wait_for_function("() => document.querySelector('#knobs').children.length")
    offered = " ".join(member.evaluate(_CONTROLS, _KEPT))
    for want in (
        "#input", "#send", "#attach", "#directive-btn", "#schedule-btn", "#websrc-btn", "#files-btn", "#share-btn",
        ".ask-answer", ".ask-send", ".ask-close", ".confirm-btn", ".job-stop", ".stuck-stop", ".ctx-bar", ".md-img-wrap",
    ):  # fmt: skip
        assert want in offered, (want, offered)
    assert (".turn-join" in offered) == (stack.kind == "parallel")

    assert watcher.evaluate(_CONTROLS, _KEPT) == []
    note = watcher.locator("#watching-note")
    assert note.is_visible() and "Watching" in note.inner_text()
    assert member.locator("#watching-note").is_hidden()
    # 물음과 확인은 읽을 수 있다
    tray = watcher.locator("#ask-tray").inner_text()
    assert "which file?" in tray and "rm -rf build" in tray
    said = [p.locator("#messages .final").inner_text() for p in (member, watcher)]
    assert said[1].startswith("the answer") and "code" in said[1]
    assert said[0].split()[:2] == said[1].split()[:2]
    assert watcher.errors == []


def test_no_text_asks_the_watcher_to_act(stack, open_page):
    _scene(stack)
    member, watcher = open_page(stack, stack.token), open_page(stack, WATCH)
    said = []
    for page in (member, watcher):
        page.wait_for_selector(".oi-wait")
        page.wait_for_selector("#stuck-band:not([hidden])")
        said.append(
            page.locator(".oi-wait").inner_text()
            + "|"
            + page.locator(".stuck-asking").inner_text()
        )
    waits = f"main is waiting for {AGT}"
    assert said == [
        f"{waits} — type to steer it or give new work|The run is paused — answer above.",
        f"{waits}|The run is paused.",
    ]


def test_an_agents_channel_offers_nothing_either(stack, open_page):
    _scene(stack)
    member, watcher = open_page(stack, stack.token), open_page(stack, WATCH)
    for page in (member, watcher):
        page.locator(f'.ov-ch[data-key="{AGT}"] .ov-ch-lb').click()
        page.wait_for_selector("#ov-chhead:not([hidden])")
    assert member.locator(".chh-btn:visible").count() == 2
    assert member.locator(".ov-ch-ctl:visible").count() == 1
    assert watcher.evaluate(_CONTROLS, _KEPT) == []
    assert "please review" in watcher.locator("#messages").inner_text()


def test_the_page_asks_only_what_it_may(stack, open_page):
    """스트림과 턴 목록 — 그 밖의 요청(파일·설정·이름)은 내지도 않는다. 저장된 별명이 있어도."""
    _scene(stack)
    page = open_page(
        stack, WATCH, storage="localStorage.setItem('agentcli_nickname', 'zed');"
    )
    page.wait_for_selector("#ask-tray .ask-confirm")
    if stack.kind == "parallel":
        _until(page, lambda: ("GET", "/api/turns") in _asked_api(page), "the turn list")
    page.wait_for_timeout(300)
    assert _asked_api(page) <= {("GET", "/api/stream"), ("GET", "/api/turns")}
    assert page.locator("#name-bar").is_hidden()
    assert [
        v["name"] for v in stack.renderer.hub._viewers_payload_locked()["viewers"]
    ] == ["spectator"]
    assert page.errors == []


def test_pictures_and_videos_stand_as_names(stack, open_page):
    """말풍선, 답, 도구의 결과, 대기열 — 참가자의 화면이 그림을 가져오는 자리마다."""
    _scene(stack)
    picture = {"path": "shots/c.png", "mime": "image/png", "sha256": "c" * 64}
    stack.renderer.observation(
        "seen", 2, tool_name="view_image", success=True, media=[dict(picture)]
    )
    stack.server.enqueue("api-1", "with a picture", media=[dict(picture)])
    member = open_page(stack, stack.token)
    member.wait_for_selector("#queue-list .queue-item img", state="attached")
    assert member.locator("#messages img").count() >= 3
    page = open_page(stack, WATCH)
    page.wait_for_selector("#messages .final")
    page.wait_for_selector("#queue-list .queue-item")
    assert page.locator("#queue-list img, #queue-list video").count() == 0
    assert not [
        u
        for _, u in page.asked
        if "/api/" in u and "stream" not in u and "turns" not in u
    ]
    shown = page.locator("#messages").inner_text()
    assert "shots/a.png (4×3)" in shown and "shots/b.mp4 (4.0 KB)" in shown
    assert "🖼 plan" in shown
    assert page.locator("#messages img, #messages video").count() == 0


def test_neither_token_is_in_the_page(stack, open_page):
    _scene(stack)
    page = open_page(stack, WATCH)
    page.wait_for_selector("#ask-tray .ask-confirm")
    seen = page.evaluate(
        "() => [document.documentElement.outerHTML, document.title, location.href, document.cookie,"
        " JSON.stringify(localStorage), JSON.stringify(sessionStorage)].join('\\n')"
    )
    assert stack.token not in seen and WATCH not in seen


def test_the_watcher_follows_live_and_after_a_break(stack, open_page):
    """실시간으로 따라가고, 끊겼다 다시 붙으면 놓친 것을 한 번씩 받는다(F10)."""
    from agent_cli.render.web_hub import _CLOSE_SENTINEL

    stack.emit_ready()
    page = open_page(stack, WATCH)
    page.evaluate("window.samePage = true")
    stack.renderer.push_user_message("[ann]: live words", author="ann")
    page.wait_for_selector("text=live words")
    page.context.set_offline(True)
    for conn in list(stack.renderer.hub._connections):
        conn.queue.put(_CLOSE_SENTINEL)
    _until(page, lambda: not stack.renderer.hub._connections, "the watcher is gone")
    stack.renderer.push_user_message("[ann]: missed words", author="ann")
    page.context.set_offline(False)
    page.wait_for_selector("text=missed words", timeout=15000)
    text = page.locator("#messages").inner_text()
    assert text.count("live words") == 1 and text.count("missed words") == 1
    assert page.evaluate("window.samePage") is True
    assert page.locator("#input-area").is_hidden()


@pytest.mark.parametrize("why", ["the room restarted", "the rest is gone"])
def test_the_watchers_page_comes_back_by_itself(stack, open_page, why):
    """이어받을 수 없다 — 방이 다시 떴거나, 떠 있는 방에 이어 줄 것이 없다. 참가자의 페이지처럼 스스로 새로 열리고(열린 지
    10초 뒤, 서버가 답할 때 — F10) 새 줄이 선다."""
    from agent_cli.render.web_hub import _CLOSE_SENTINEL

    stack.emit_ready()
    page = open_page(stack, WATCH)
    page.evaluate("window.samePage = true")
    stack.renderer.push_user_message("[ann]: before the break", author="ann")
    page.wait_for_selector("text=before the break")
    now, hub = stack, stack.renderer.hub
    if why == "the rest is gone":
        hub.stream_epoch = "another"  # 페이지가 돌려줄 번호를 이 방은 준 적이 없다
    for conn in list(hub._connections):
        conn.queue.put(_CLOSE_SENTINEL)
    if why == "the room restarted":
        stack.stop()
        now = _stack(stack.kind)
        now._config.port = int(stack.base.rsplit(":", 1)[1])
        now.start()
        now.emit_ready()
    try:
        page.wait_for_function("() => !window.samePage", timeout=20_000)
        page.wait_for_selector("body.watching:not(.loading)")
        page.locator("#conn-status.up").wait_for()
        now.renderer.push_user_message("[ann]: after the break", author="ann")
        page.wait_for_selector("text=after the break")
        seen = page.locator("#messages").inner_text()
        assert seen.count("after the break") == 1
        assert seen.count("before the break") == (now is stack)
        assert ("GET", "/api/health") in _asked_api(page)
        assert _asked_api(page) <= {
            ("GET", "/api/stream"),
            ("GET", "/api/turns"),
            ("GET", "/api/health"),
        }
        assert page.errors == []
    finally:
        if now is not stack:
            now.stop()


def test_the_watchers_page_says_that_the_room_ended(stack, open_page):
    """방이 스스로 끝나면(`--idle-timeout`) 다시 붙으려 하지 않고 그렇게 말한다."""
    stack.emit_ready()
    page = open_page(stack, WATCH)
    asked = len(page.asked)
    stack.renderer.hub.shutdown_all()
    page.wait_for_selector("#watching-note:has-text('The room has ended')")
    assert page.locator("#conn-status.down").count() == 1
    page.wait_for_timeout(4000)  # EventSource 는 3초 안에 다시 묻는다
    assert page.asked[asked:] == [] and page.errors == []


def test_the_others_see_how_many_watch(stack, open_page):
    stack.emit_ready()
    member = open_page(
        stack, stack.token, storage="localStorage.setItem('agentcli_nickname', 'ann');"
    )
    roster = member.locator("#viewers")
    _until(member, lambda: roster.inner_text() == "👁 1 · ann (you)", "ann alone")
    one = open_page(stack, WATCH)
    _until(
        member,
        lambda: roster.inner_text() == "👁 2 · ann (you) · 1 watching",
        "one watching",
    )
    two = open_page(stack, WATCH)
    want = "👁 3 · ann (you) · 2 watching"
    _until(member, lambda: roster.inner_text() == want, "two watching")
    for page in (one, two):
        _until(
            page,
            lambda p=page: (
                p.locator("#viewers").inner_text() == "👁 3 · ann · 2 watching"
            ),
            "the watcher's list",
        )
        assert page.locator("#rename-btn").is_hidden()


def test_a_members_link_takes_part_again(stack, open_page):
    """같은 브라우저가 나중에 참가자의 링크를 열면 참가자다 — 그 뒤 보기 링크를 열어도 참가자로 남는다."""
    stack.emit_ready()
    page = open_page(stack, WATCH)
    assert page.locator("#input-area").is_hidden()
    for token in (stack.token, WATCH):
        page.goto(f"{stack.base}/?token={token}")
        page.wait_for_selector("body:not(.loading)")
        assert page.locator("#input-area").is_visible(), token
        assert page.locator("#watching-note").is_hidden(), token
