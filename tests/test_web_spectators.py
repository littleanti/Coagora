"""관전자 — ``web --spectators``·``--view-token`` (F11). 보기 토큰은 방을 읽기만 한다.

지키는 것:

- 보기 토큰으로 되는 요청은 표(`_READS`) 둘뿐이다. 앱에 등록된 길을 **앱에서** 세어 하나씩 보기 토큰으로 두드린다 — 새
  길은 표에 넣지 않는 한 저절로 403 이다. 거절은 엔드포인트가 돌기 전이다.
- 쿠키도 같다: 보기 링크는 전권 토큰을 담지 않고, 참가자의 쿠키를 밀어내지 않는다.
- 스트림은 방의 것 그대로이되 사람·접속의 id 가 없다. 관전자는 남의 id 를 대도 그 사람이 되지 않는다.
- 켜지 않으면 아무것도 달라지지 않는다.

화면은 `tests/browser/test_spectators.py`, ``--trust-local`` 과의 만남은 `tests/test_web_trust_local.py`.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import threading
import time

import anyio
import pytest
from fastapi.testclient import TestClient

from agent_cli.render.web import WebRenderer
from agent_cli.render.web_hub import _CLOSE_SENTINEL, WebConnection
from agent_cli.web import server as server_mod
from agent_cli.web.server import WebServer, create_app
from tests.browser.conftest import ParallelStack
from tests.test_web_parallel_turns import _boot
from tests.web_static import js_text

FULL = "full-token"
VIEW = "view-token"
ANN, BOB = "v" + "a" * 32, "v" + "b" * 32

#: 보기 토큰으로 열리는 것 — 이 둘뿐이다.
_READS = {("GET", "/api/stream"), ("GET", "/api/turns")}
#: 토큰 없이 열리는 것 — 관전과 상관없이 원래 그랬다.
_PUBLIC = {
    ("GET", "/"),
    ("GET", "/api/health"),
    ("GET", "/docs"),
    ("GET", "/docs/oauth2-redirect"),
    ("GET", "/openapi.json"),
    ("GET", "/redoc"),
}


def _client(server) -> TestClient:
    """스트림은 열리자마자 끝난다 — `TestClient` 는 끝나지 않는 응답을 받지 못한다(실 스트림은 아래 ``room``)."""

    async def ends_at_once(conn, *, cursor=None):
        yield {"event": "opened", "data": "{}"}

    server.stream_events = ends_at_once
    return TestClient(create_app(server), base_url="http://localhost")


def _room():
    server = WebServer(WebRenderer(), token=FULL, view_token=VIEW)
    return server, _client(server)


def _routes() -> list[tuple[str, str]]:
    """앱에 등록된 (메서드, 길) 전부 — 길의 빈칸은 값으로 채운다."""
    server, _ = _room()
    out = set()
    for route in create_app(server).routes:
        for method in getattr(route, "methods", None) or ():
            if method != "HEAD":
                out.add((method, re.sub(r"\{\w+\}", "x-1", route.path)))
    return sorted(out)


_GATED = [r for r in _routes() if r not in _PUBLIC]
_REFUSED = [r for r in _GATED if r not in _READS]


def test_the_table_covers_what_the_page_can_do():
    """앱에서 센 길이 빈 표가 아니다 — 방을 바꾸거나 더 보여 주는 것들이 그 안에 있다."""
    assert set(_GATED) >= _READS
    assert {
        ("POST", "/api/input"),
        ("POST", "/api/stop"),
        ("POST", "/api/turn/x-1/stop"),
        ("POST", "/api/confirms/x-1/x-1"),
        ("POST", "/api/questions/x-1/x-1"),
        ("POST", "/api/queue/cancel"),
        ("POST", "/api/nickname"),
        ("POST", "/api/jobs/stop"),
        ("POST", "/api/agent/x-1/input"),
        ("POST", "/api/agent/x-1/kill"),
        ("POST", "/api/knobs/x-1"),
        ("POST", "/api/directives"),
        ("POST", "/api/schedules"),
        ("DELETE", "/api/schedules/x-1"),
        ("POST", "/api/media/upload"),
        ("POST", "/api/workspace/upload"),
        ("POST", "/api/workspace/download"),
        ("POST", "/api/workspace/delete"),
        ("GET", "/api/workspace/file"),
        ("GET", "/api/workspace/tree"),
        ("GET", "/api/changes/diff"),
        ("GET", "/api/debug/prompt"),
        ("GET", "/api/share-url"),
    } <= set(_REFUSED)
    assert all(path.startswith("/api/") for _m, path in _GATED)


# ── 거절 ────────────────────────────────────────────────────────


def _by_query(client, method, path, token):
    return client.request(method, path, params={"token": token}, json={})


def _by_cookie(client, method, path, token):
    return client.request(method, path, headers={"Cookie": f"act={token}"}, json={})


@pytest.mark.parametrize("ask", [_by_query, _by_cookie])
@pytest.mark.parametrize(("method", "path"), _REFUSED, ids=lambda v: v)
def test_a_view_token_is_refused_before_the_endpoint_runs(
    monkeypatch, method, path, ask
):
    reached = []

    class _Spy(server_mod._AuthMiddleware):
        def __init__(self, app, **kw):
            async def inner(scope, receive, send):
                reached.append(scope.get("path"))
                await app(scope, receive, send)

            super().__init__(inner, **kw)

    monkeypatch.setattr(server_mod, "_AuthMiddleware", _Spy)
    _server, client = _room()
    r = ask(client, method, path, VIEW)
    assert r.status_code == 403, r.text
    assert r.json() == {"detail": "this link can only watch the room"}
    assert "set-cookie" not in r.headers
    assert reached == []
    # 모르는 토큰은 401 — 거절의 두 뜻이 갈린다
    assert ask(client, method, path, "nonsense").status_code == 401
    assert reached == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        *[(m, p) for _g, p in sorted(_READS) for m in ("HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")],
        ("GET", "/api/stream/"),
        ("GET", "/api/turns/"),
        ("GET", "/api/turns/../debug/prompt"),
        ("GET", "/api/turns/%2e%2e/debug/prompt"),
        ("GET", "/api/stream%2f..%2fshare-url"),
        ("GET", "/api"),
        ("GET", "/api/"),
        ("GET", "/api/added-tomorrow"),
        ("POST", "/api//input"),
    ],
)  # fmt: skip
def test_no_other_shape_of_a_request_gets_through(method, path):
    _server, client = _room()
    r = client.request(
        method, path + "?token=" + VIEW, headers={"X-HTTP-Method-Override": "POST"}
    )
    assert r.status_code == 403, (r.status_code, r.text)


@pytest.mark.parametrize("path", ["//api/input", "/API/input", "/%2fapi/input"])
def test_a_path_outside_the_api_reaches_nothing(path):
    server, client = _room()
    body = {"kind": "chat", "content": "hello"}
    r = client.post("http://localhost" + path + "?token=" + VIEW, json=body)
    assert r.status_code in (403, 404, 405), r.text
    assert server.main_input.snapshot() == []


def test_the_two_reads_open():
    _server, client = _room()
    r = client.get("/api/stream", params={"token": VIEW})
    assert r.status_code == 200 and "event: opened" in r.text
    # 409 = 직렬 방에는 턴이 없다 — 거절이 아니다
    assert client.get("/api/turns", params={"token": VIEW}).status_code == 409


def test_nothing_in_the_room_moves():
    """본문까지 맞는 요청들 — 같은 요청이 참가자의 것이면 방이 움직인다."""
    server, client = _room()
    hub = server.renderer.hub
    hub.register(WebConnection(id="annconn"))
    hub.set_nickname("annconn", "ann")
    stop = threading.Event()
    server.set_stop_handle(stop)
    queued = server.enqueue("annconn", "ann's words")["id"]

    def attack(token):
        def post(path, body):
            return client.post(path, params={"token": token}, json=body).status_code

        client.cookies.clear()
        return [
            post("/api/input", {"kind": "chat", "content": "hi", "conn_id": "annconn"}),
            post("/api/nickname", {"conn_id": "annconn", "name": "mallory"}),
            post("/api/queue/cancel", {"conn_id": "annconn", "id": queued}),
            post("/api/stop", {}),
        ]

    assert attack(VIEW) == [403] * 4
    assert [e["text"] for e in server.main_input.snapshot()] == ["ann's words"]
    assert hub.nickname_for("annconn") == "ann"
    assert not stop.is_set()

    assert attack(FULL) == [200] * 4
    assert [e["text"] for e in server.main_input.snapshot()] == ["hi"]
    assert hub.nickname_for("annconn") == "mallory"


def test_where_a_request_comes_from_is_judged_first():
    """v10.189.0 의 ``Host``·``Origin`` 검사가 토큰보다 앞이다 — 읽는 길도 낯선 이름으로는 닿지 못한다."""
    _server, client = _room()
    r = client.get(
        "/api/stream", params={"token": VIEW}, headers={"Host": "evil.example"}
    )
    assert r.status_code == 403 and "evil.example" in r.json()["detail"]
    assert "set-cookie" not in r.headers


# ── 토큰의 판정 ─────────────────────────────────────────────────


def test_what_a_token_grants():
    server, _ = _room()
    assert server.token_role(FULL) == "full"
    assert server.token_role(VIEW) == "view"
    for other in (None, "", "x", VIEW[:-1], VIEW + " ", FULL.upper(), "토큰", "\udc80"):
        assert server.token_role(other) is None, other


def test_both_tokens_are_always_compared_in_constant_time(monkeypatch):
    """맞는 토큰이든 아니든 상수 시간 비교 둘 — 걸린 시간이 어느 쪽이 맞았는지도 말하지 않는다."""
    server, _ = _room()
    compared = []
    real = server_mod.secrets.compare_digest

    def spy(a, b):
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(server_mod.secrets, "compare_digest", spy)
    for given in (FULL, VIEW, "neither"):
        compared.clear()
        server.token_role(given)
        assert compared == [
            (given.encode(), FULL.encode()),
            (given.encode(), VIEW.encode()),
        ]


def test_a_token_that_is_not_ascii_is_a_401():
    _server, client = _room()
    assert client.get("/api/turns?token=%ED%86%A0").status_code == 401


def test_the_same_string_for_both_is_full():
    """그래서 CLI 가 같은 값을 막는다(`TestTheOptions`)."""
    server = WebServer(WebRenderer(), token="same", view_token="same")
    assert server.token_role("same") == "full"


# ── 쿠키 ────────────────────────────────────────────────────────


def _cookie(r) -> str:
    return r.headers.get("set-cookie", "")


def test_a_watch_link_installs_its_own_cookie():
    _server, client = _room()
    r = client.get("/", params={"token": VIEW})
    assert _cookie(r).startswith(f"act={VIEW};")
    assert "HttpOnly" in _cookie(r) and "SameSite=Strict" in _cookie(r)
    assert FULL not in _cookie(r) + r.text
    # 그 뒤로는 쿠키로 본다 — 새로 심지 않는다
    again = client.get("/")
    assert '<body class="watching">' in again.text and _cookie(again) == ""
    assert client.get("/api/turns").status_code == 409  # 직렬 방 — 거절이 아니다
    assert client.post("/api/stop").status_code == 403


def test_a_watch_link_does_not_push_out_a_members_cookie():
    _server, client = _room()
    client.get("/", params={"token": FULL})
    r = client.get("/", params={"token": VIEW})
    assert _cookie(r) == "" and "watching" not in r.text.split("<header>")[0]
    assert client.get("/api/share-url").status_code == 200


def test_a_members_link_replaces_a_watchers_cookie():
    _server, client = _room()
    client.get("/", params={"token": VIEW})
    r = client.get("/", params={"token": FULL})
    assert _cookie(r).startswith(f"act={FULL};")
    assert "watching" not in r.text.split("<header>")[0]
    assert client.get("/api/share-url").status_code == 200


def test_a_stale_cookie_is_replaced_by_either_link():
    for token in (VIEW, FULL):
        _server, client = _room()
        r = client.get("/", params={"token": token}, headers={"Cookie": "act=old"})
        assert _cookie(r).startswith(f"act={token};")


@pytest.mark.parametrize("long", [f"{VIEW};x", f'"{VIEW}"', f"{VIEW} ", f" {VIEW}"])
def test_a_token_a_cookie_cuts_short_does_not_become_the_other(long):
    """쿠키는 ``;`` 에서 끊기고 따옴표와 바깥 빈칸을 뗀다 — 전권 토큰이 보기 토큰으로 줄어 심기지 않는다."""
    server = WebServer(WebRenderer(), token=long, view_token=VIEW)
    r = _client(server).get("/", params={"token": long})
    assert r.status_code == 200 and _cookie(r) == ""


def test_a_token_that_does_not_fit_a_header_sets_no_cookie():
    server = WebServer(WebRenderer(), token="방", view_token=VIEW)
    r = _client(server).get("/", params={"token": "방"})
    assert r.status_code == 200 and _cookie(r) == ""


def test_without_a_view_token_the_cookie_is_as_it_was():
    client = _client(WebServer(WebRenderer(), token=f"{VIEW};x"))
    r = client.get("/", params={"token": f"{VIEW};x"})
    assert _cookie(r) == f"act={VIEW};x; Path=/; HttpOnly; SameSite=Strict"


# ── 새지 않는다 ─────────────────────────────────────────────────


@pytest.mark.parametrize("view_token", [VIEW, None])
def test_the_health_answer_names_no_ids(view_token):
    """토큰 없이 열리는 답 — 보기 토큰이 있는 방에서는 작업의 주인을 이름표로만 말한다. 없는 방에서는 종전 그대로다."""
    server = WebServer(WebRenderer(), token=FULL, view_token=view_token, parallel=True)
    jobs = [
        {"id": "j-1", "pid": 1, "owner": "main:" + ANN, "command": "a", "started_at": 1},
        {"id": "j-2", "pid": 2, "owner": "main", "command": "b", "started_at": 1},
        {"id": "j-3", "pid": 3, "owner": "agt-1", "command": "c", "started_at": 1},
    ]  # fmt: skip
    server.renderer.hub.note_viewer(ANN)  # 이름 없이 id 로만 아는 사람
    server.renderer.jobs_changed({"count": 3, "list": jobs})
    r = _client(server).get("/api/health")
    full = server.renderer.jobs_summary()
    assert full["list"][0]["owner"] == "main:" + ANN  # status.json 의 것
    if view_token is None:
        assert r.json()["jobs"] == full
        return
    assert ANN not in r.text
    first = {**full["list"][0], "owner": "main"}
    assert first["owner_label"] == "someone"
    assert r.json()["jobs"] == {"count": 3, "list": [first, *full["list"][1:]]}
    server.renderer.jobs_changed({"count": 0, "list": []})
    assert _client(server).get("/api/health").json()["jobs"] is None


@pytest.mark.parametrize(("view_token", "shown"), [(VIEW, "someone"), (None, ANN)])
def test_who_stopped_a_turn_is_a_name(view_token, shown):
    """이름 없는 API 호출자의 id 는 방에 남는 줄(``stopped_by``)로도 관전자에게 가지 않는다."""
    server = WebServer(WebRenderer(), token=FULL, view_token=view_token, parallel=True)
    assert server.presser({"viewer": ANN}) == (ANN, shown)
    assert server.presser({}, required=False) == ("", "someone")


def test_neither_token_is_where_a_watcher_can_read_it(caplog):
    """페이지·상태·거절의 글과 로그 — 어느 토큰도 없다."""
    caplog.set_level("DEBUG")
    server, client = _room()
    server.renderer.header("openai", "m", max_turns=0)
    client.get("/", params={"token": VIEW})
    caplog.clear()  # httpx 가 자기 요청의 주소를 적은 줄 — 우리 것이 아니다
    said = [client.get(p).text for p in ("/", "/api/health", "/openapi.json", "/docs")]
    said += [client.request(m, p, json={}).text for m, p in _REFUSED]
    said += [
        json.dumps(server.renderer.hub.register(WebConnection(id="w", readonly=True)))
    ]
    said += [r.getMessage() for r in caplog.records]
    for text in said:
        assert FULL not in text and VIEW not in text


def test_a_members_share_link_is_still_the_members():
    _server, client = _room()
    assert client.get("/api/share-url", params={"token": FULL}).json() == {
        "token": FULL
    }


# ── 스트림 ──────────────────────────────────────────────────────


@pytest.fixture
def room():
    s = ParallelStack()
    s.server.token, s.server.view_token = FULL, VIEW
    s.start()
    s.emit_ready()
    yield s
    s.stop()


class _Stream:
    """실 서버의 ``/api/stream`` 하나를 읽는다 — ``events`` 에 (이름, 자료), ``ids`` 에 SSE id."""

    def __init__(self, room, token: str, *, viewer: str = "", after: str = ""):
        import httpx

        self.events: list[tuple[str, dict]] = []
        self.ids: list[str] = []
        self.raw = ""
        params = {"token": token, "viewer": viewer}
        if after:
            params["after"] = after
        self._client = httpx.Client(base_url=room.base, params=params, timeout=None)

        def read():
            event = ""
            with self._client.stream("GET", "/api/stream") as r:
                for line in r.iter_lines():
                    self.raw += line + "\n"
                    field, _, value = line.partition(": ")
                    if field == "event":
                        event = value
                    elif field == "id":
                        self.ids.append(value)
                    elif field == "data":
                        self.events.append((event, json.loads(value)))

        self._thread = threading.Thread(target=read, daemon=True)
        self._thread.start()
        self.until(lambda: self.named("snapshot_end"), "the snapshot")

    def named(self, name: str) -> list[dict]:
        return [d for e, d in list(self.events) if e == name]

    def until(self, cond, what: str) -> None:
        deadline = time.monotonic() + 10
        while not cond():
            assert time.monotonic() < deadline, f"never happened: {what}"
            time.sleep(0.01)

    @property
    def conn(self) -> str:
        return self.named("identity")[0]["conn_id"]


def _close_streams(room, streams) -> None:
    for conn in list(room.renderer.hub._connections):
        conn.queue.put(_CLOSE_SENTINEL)
    for s in streams:
        s._thread.join(timeout=5)
        s._client.close()


def test_a_watcher_reads_the_room_without_anyones_id(room):
    ann = _Stream(room, FULL, viewer=ANN)
    room.renderer.hub.set_nickname(ann.conn, "ann")
    early = _Stream(room, VIEW)
    # 관전자 하나도 참가자의 명단에 선다
    ann.until(lambda: ann.named("viewers")[-1]["count"] == 2, "one is watching")
    assert ann.named("viewers")[-1]["viewers"][-1] == {
        "id": early.conn, "name": "spectator", "readonly": True,
    }  # fmt: skip
    room.server.enqueue(ann.conn, "first words", viewer=ANN)
    live = room.open_turn()
    room.server.enqueue(ann.conn, "more words", viewer=ANN)
    room.server.enqueue("bobconn", "bob waits", viewer=BOB)
    room.renderer.jobs_changed(
        {
            "count": 3,
            "list": [
                {"id": "j-1", "pid": 1, "owner": "main:" + ANN, "command": "sleep 9"},
                {"id": "j-2", "pid": 2, "owner": "main", "command": "sleep 8"},
                {"id": "j-3", "pid": 3, "owner": "main:" + BOB, "command": "sleep 7"},
            ],
        }
    )
    live.do(lambda r: r.final("the answer", 1))
    room.renderer.push_user_message("the last thing", author="ann")
    late = _Stream(room, VIEW)  # 스냅샷으로 받는 관전자도 같다
    streams = [ann, early, late]
    for s in streams:
        s.until(
            lambda s=s: any(
                "the last thing" in d["content"] for d in s.named("user_message")
            ),
            "the last event",
        )

    ids = [ANN, BOB, ann.conn, "bobconn", FULL, VIEW]
    assert all(
        i in ann.raw for i in ids[:4]
    )  # 참가자의 것에는 있다 — 가린 것이 헛일이 아니다
    for s in (early, late):
        assert [i for i in ids if i in s.raw] == []
        assert s.named("queue")[-1]["pending"] == [
            {"id": i["id"], "nickname": i["nickname"], "text": i["text"], "media": [], "command": False}
            for i in ann.named("queue")[-1]["pending"]
        ]  # fmt: skip
        owners = [j["owner"] for j in s.named("jobs")[-1]["list"]]
        assert owners == ["ann", "main", "someone"]
        other = late if s is early else early
        assert other.conn not in s.raw  # 다른 관전자의 것도 없다
    # 그 밖은 글자 그대로 같다
    kept = (
        "user_message",
        "scope_start",
        "assistant_final",
        "final",
        "worker_state",
        "ready",
    )
    assert [(e, d) for e, d in early.events if e in kept] == [
        (e, d) for e, d in ann.events if e in kept
    ]
    assert len([e for e, _ in early.events if e in kept]) >= 5

    import httpx

    asked = {
        t: httpx.get(f"{room.base}/api/turns", params={"token": t})
        for t in (FULL, VIEW)
    }
    full, view = asked[FULL].json(), asked[VIEW].json()
    assert [t["owner"] for t in full["turns"]] == [ANN]
    assert full["waiting"] == [{"owner": BOB, "label": "someone", "lane": 1}]
    assert view["turns"] == [{**full["turns"][0], "owner": ""}]
    assert view["waiting"] == [{"owner": "", "label": "someone", "lane": 1}]
    _close_streams(room, streams)


#: 화면이 듣는 이벤트마다의 판정. 새 이벤트를 더하면 여기서 고른다: 관전자의 화면이 그대로 보여 주는 것인가.
_AS_IS = {
    "agent_cleared", "agent_msg", "agent_roster", "assistant_turn", "card_hidx", "compaction", "directives_changed",
    "identity", "media_mark", "media_view", "memory_changed", "observation", "open_confirms", "open_items",
    "open_questions", "prompt_snapshot", "ready", "replay_reset", "retry_tick", "schedules_changed", "scope_end",
    "scope_start", "scope_status", "snapshot_end", "status", "stream_end", "stream_stall", "stream_tick", "stuck",
    "thinking_tick", "token_usage", "tool_tick", "transcript_truncated", "turn_error", "turn_stopping", "user_message",
    "waiting_in_place", "worker_state",
}  # fmt: skip
_OWN = {"room_ended"}  # 관전자의 스트림에만 있는 것
_CUT = {"viewers", "queue", "jobs", "ctx_view"}  # 사람·접속의 id, 압축 요약을 뺀다
_WITHHELD = {"knob"}  # 설정 — 관전자의 화면에 없다


def test_every_event_is_judged():
    from agent_cli.web.server import _for_spectator

    heard = set(re.findall(r'\bes\.addEventListener\(\s*"([a-z_]+)"', js_text()))
    # `replay_reset` 은 페이지 밖의 클라이언트에게 하는 말이다
    assert heard | {"replay_reset"} == _AS_IS | _CUT | _WITHHELD | _OWN
    for event in _AS_IS:
        data = {"summary": 1, "pending": 2, "list": 3}
        assert _for_spectator(event, data, "w") is data, event


def test_settings_and_the_models_summary_are_not_sent(room):
    room.server.broadcast_knobs()
    room.renderer.context_view(
        {"gone": {"hidx": 3}, "summary": {"text": "older turns, shortened"}}
    )
    member, watcher = _Stream(room, FULL), _Stream(room, VIEW)
    assert member.named("knob") and "older turns, shortened" in member.raw
    assert watcher.named("knob") == [] and "older turns" not in watcher.raw
    # 대화에서 빠진 앞부분을 흐리는 경계는 화면이 보인다
    assert watcher.named("ctx_view") == [{"gone": {"hidx": 3}, "summary": None}]
    # 실시간으로도
    room.server.broadcast_knobs()
    room.renderer.push_user_message("after the settings", author="ann")
    watcher.until(lambda: watcher.named("user_message"), "the words after")
    assert watcher.named("knob") == []
    _close_streams(room, [member, watcher])


def test_the_system_turn_is_still_known_as_such(room, monkeypatch):
    row = {"id": "t-9", "owner": "system", "label": "system", "opened_by": "m-1"}
    monkeypatch.setattr(
        room.server, "turns_view", lambda: {"turns": [dict(row)], "waiting": []}
    )
    import httpx

    r = httpx.get(f"{room.base}/api/turns", params={"token": VIEW})
    assert r.json() == {"turns": [row], "waiting": []}


def test_a_watcher_is_not_the_person_it_names(room):
    """``?viewer=`` 에 남의 id 를 대도 그 사람의 접속이 되지 않는다 — 이름도 자리도 얻지 못한다."""
    ann = _Stream(room, FULL, viewer=ANN)
    hub = room.renderer.hub
    hub.set_nickname(ann.conn, "ann")
    watcher = _Stream(room, VIEW, viewer=ANN)
    rows = watcher.named("viewers")[-1]["viewers"]
    assert rows == [
        {"id": "", "name": "ann"},
        {"id": watcher.conn, "name": "spectator", "readonly": True},
    ]
    assert hub.person_of(watcher.conn) != ANN
    _close_streams(room, [ann, watcher])


def test_a_watcher_resumes_like_anyone(room):
    """F10 — 놓친 것만, 한 번씩. 남의 id 는 그때도 없다."""
    first = _Stream(room, VIEW)
    room.renderer.push_user_message("before", author="ann")
    first.until(lambda: first.named("user_message"), "the words before")
    _close_streams(room, [first])
    room.renderer.push_user_message("missed", author="ann")
    room.server.enqueue("annconn", "in line", viewer=ANN)
    again = _Stream(room, VIEW, after=first.ids[-1])
    assert again.named("identity")[0]["resumed"] is True
    assert [d["content"] for d in again.named("user_message")] == ["missed"]
    assert ANN not in again.raw and "annconn" not in again.raw
    _close_streams(room, [again])


@pytest.mark.asyncio
async def test_many_watchers_do_not_hold_up_the_room():
    """기다리는 스트림마다 스레드 하나다 — 관전자가 기본 풀을 다 쓰면 참가자의 스트림과 정지가 그만큼 밀린다."""
    server = WebServer(WebRenderer(), token=FULL, view_token=VIEW)
    loop = asyncio.get_running_loop()

    async def read(conn):
        async for _ in server.stream_events(conn):
            pass

    conns = [WebConnection(id=f"w-{i}", readonly=True) for i in range(48)]
    tasks = [asyncio.create_task(read(c)) for c in conns]
    try:
        with anyio.fail_after(10):
            while server.renderer.hub.viewer_count() < len(conns):
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        t0 = time.perf_counter()
        await asyncio.wait_for(loop.run_in_executor(None, lambda: None), timeout=5)
        assert time.perf_counter() - t0 < 5
    finally:
        server.renderer.hub.shutdown_all()
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_more_watchers_than_threads_keep_up(monkeypatch):
    """스레드는 다음 것을 기다릴 때만 쓴다 — 풀보다 많은 관전자도 밀린 것을 바로 받는다(기다림 하나는 15초다)."""
    monkeypatch.setattr(server_mod, "_SPECTATOR_THREADS", 2)
    server = WebServer(WebRenderer(), token=FULL, view_token=VIEW)
    hub = server.renderer.hub
    got: dict[str, int] = {}

    async def read(conn):
        async for item in server.stream_events(conn):
            got[conn.id] = got.get(conn.id, 0) + (item.get("event") == "user_message")

    conns = [WebConnection(id=f"w-{i}", readonly=True) for i in range(12)]
    tasks = [asyncio.create_task(read(c)) for c in conns]
    try:
        with anyio.fail_after(10):
            while hub.viewer_count() < len(conns):
                await asyncio.sleep(0.01)
            for i in range(30):
                server.renderer.push_user_message(f"m{i}", author="ann")
            while [got.get(c.id) for c in conns] != [30] * len(conns):
                await asyncio.sleep(0.01)
    finally:
        hub.shutdown_all()
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_a_watcher_with_a_long_queue_lets_the_room_take_turns():
    """밀린 것을 스레드 없이 꺼내도 하나마다 차례를 내준다 — 아니면 관전자 200명이 한꺼번에 붙을 때 방이 몇 초 멈춘다."""
    server = WebServer(WebRenderer(), token=FULL, view_token=VIEW)
    conn, got = WebConnection(id="w-1", readonly=True), 0

    async def read():
        nonlocal got
        async for item in server.stream_events(conn):
            got += item.get("event") == "user_message"

    task, at_each_turn = asyncio.create_task(read()), [0]
    try:
        with anyio.fail_after(10):
            while server.renderer.hub.viewer_count() < 1:
                await asyncio.sleep(0.01)
            for i in range(50):
                server.renderer.push_user_message(f"m{i}", author="ann")
            while got < 50:
                await asyncio.sleep(0)
                at_each_turn.append(got)
    finally:
        server.renderer.hub.shutdown_all()
        await task
    assert max(b - a for a, b in itertools.pairwise(at_each_turn)) <= 2


@pytest.mark.asyncio
async def test_only_watchers_wait_in_the_watchers_threads(monkeypatch):
    real, waits = server_mod._queue_get_with_timeout, {}

    def seen(q, timeout):
        waits[id(q)] = threading.current_thread().name
        return real(q, timeout)

    monkeypatch.setattr(server_mod, "_queue_get_with_timeout", seen)
    server = WebServer(WebRenderer(), token=FULL, view_token=VIEW)

    async def read(conn):
        async for _ in server.stream_events(conn):
            pass

    member, watcher = WebConnection(id="c-1"), WebConnection(id="w-1", readonly=True)
    tasks = [asyncio.create_task(read(c)) for c in (member, watcher)]
    try:
        with anyio.fail_after(10):
            while len(waits) < 2:
                await asyncio.sleep(0.01)
    finally:
        server.renderer.hub.shutdown_all()
        await asyncio.gather(*tasks)
    assert waits[id(watcher.queue)].startswith("spectator")
    assert not waits[id(member.queue)].startswith("spectator")


# ── 명단과 유휴 ─────────────────────────────────────────────────


def test_a_watcher_counts_as_a_viewer_but_does_not_keep_the_room_open():
    server, client = _room()
    hub = server.renderer.hub
    hub.register(WebConnection(id="w-1", readonly=True))
    assert hub.viewer_count() == 1
    assert client.get("/api/health").json()["viewers"] == 1
    assert hub.has_live_connections() is False
    hub.register(WebConnection(id="c-1"))
    assert hub.has_live_connections() is True


def test_watchers_use_up_no_names(monkeypatch):
    """이름 풀은 참가자의 것이다."""
    from agent_cli.render import web_hub

    server, _ = _room()
    hub = server.renderer.hub
    drawn = []
    real = web_hub.random.choice
    monkeypatch.setattr(
        web_hub.random, "choice", lambda pool: drawn.append(1) or real(pool)
    )
    for i in range(3):
        hub.register(WebConnection(id=f"w-{i}", readonly=True))
    assert drawn == []
    hub.register(WebConnection(id="c-1"))
    assert drawn


# ── 켜지 않으면 ─────────────────────────────────────────────────


def test_off_by_default_nothing_is_different():
    """보기 토큰이 없으면 403 이 없고, 페이지와 스트림이 관전을 켠 방의 참가자 것과 글자 그대로 같다."""
    off = WebServer(WebRenderer(), token=FULL)
    assert off.view_token is None
    client = _client(off)
    for method, path in _GATED:
        r = client.request(method, path, params={"token": VIEW}, json={})
        assert r.status_code == 401, path
    _on, member = _room()
    page = client.get("/", params={"token": FULL})
    assert page.text == member.get("/", params={"token": FULL}).text
    assert "<body>" in page.text
    snap = off.renderer.hub.register(WebConnection(id="c-1"))
    (roster,) = [d for e, d in snap if e == "viewers"]
    assert [set(v) for v in roster["viewers"]] == [{"id", "name"}]


@pytest.mark.parametrize("empty", ["", None])
def test_an_empty_view_token_is_no_token(empty):
    server = WebServer(WebRenderer(), token=FULL, view_token=empty)
    client = _client(server)
    assert server.token_role("") is None
    assert client.get("/api/stream?token=").status_code == 401
    assert client.get("/api/stream", headers={"Cookie": "act="}).status_code == 401


# ── 옵션 ────────────────────────────────────────────────────────


class TestTheOptions:
    def _invoke(self, tmp_path, monkeypatch, *args):
        import typer
        from typer.testing import CliRunner

        import agent_cli.main as m

        def boot_stops_here(*a, **k):
            raise typer.Exit(7)

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(m, "_bootstrap_provider", boot_stops_here)
        return CliRunner().invoke(m.app, ["web", "--no-browser", *args])

    def test_a_view_token_equal_to_the_token_exits_2_before_anything(
        self, tmp_path, monkeypatch
    ):
        r = self._invoke(
            tmp_path, monkeypatch, "--token", "s3cret", "--view-token", "s3cret"
        )
        assert r.exit_code == 2, r.output
        assert "--view-token must differ from --token" in " ".join(r.output.split())
        assert "s3cret" not in r.output
        assert not (tmp_path / ".agent-cli" / "sessions").exists()

    @pytest.mark.parametrize(
        "view", ["room;view", '"room"', "room ", " room", "보기", "a&b", "a+b", "%62", "a#b", "a\tb", "room\n"]
    )  # fmt: skip
    def test_a_view_token_that_a_link_or_a_cookie_changes_exits_2(
        self, tmp_path, monkeypatch, view
    ):
        r = self._invoke(tmp_path, monkeypatch, "--token", "room", "--view-token", view)
        assert r.exit_code == 2, r.output
        said = " ".join(r.output.split())
        assert "--view-token may contain only letters, digits and . _ ~ -" in said
        assert view.strip() not in said
        assert not (tmp_path / ".agent-cli" / "sessions").exists()

    def test_every_view_token_that_may_be_given_survives_a_cookie(self):
        import string

        from agent_cli.main import _spectators_token

        every = string.ascii_letters + string.digits + "._~-"
        assert _spectators_token(False, every, "t") == every
        server = WebServer(WebRenderer(), token=FULL, view_token=every)
        client = _client(server)
        assert _cookie(client.get("/", params={"token": every}))
        assert client.get("/api/turns").status_code == 409  # 쿠키로 보기 토큰이다
        assert client.get("/api/share-url").status_code == 403

    def test_what_the_options_make(self):
        from agent_cli.main import _spectators_token

        assert _spectators_token(False, None, None) is None
        assert _spectators_token(False, "", None) is None  # 빈 값은 안 준 것이다
        assert _spectators_token(False, "v", "t") == "v"  # --spectators 를 겸한다
        assert _spectators_token(True, "v", None) == "v"
        made = {_spectators_token(True, None, "t"), _spectators_token(True, "", "t")}
        assert len(made) == 2 and all(len(t) >= 43 for t in made)

    def _seen(self, tmp_path, monkeypatch, *args) -> dict:
        from agent_cli.main import console

        seen: dict = {}

        def scenario(web):
            seen["server"] = web.server
            seen["files"] = "".join(
                p.read_text(encoding="utf-8")
                for p in tmp_path.rglob("*.json")
                if p.name in ("web.json", "status.json", "meta.json")
            )

        with console.capture() as cap:
            _boot(tmp_path, monkeypatch, scenario, *args)
        seen["out"] = cap.get()
        return seen

    def test_the_watch_link_is_printed_and_only_there(self, tmp_path, monkeypatch):
        seen = self._seen(tmp_path, monkeypatch, "--spectators")
        token = seen["server"].view_token
        assert token and token != seen["server"].token
        (line,) = [x for x in seen["out"].splitlines() if "Watch:" in x]
        assert re.fullmatch(
            rf"  Watch:   http://127\.0\.0\.1:\d+/\?token={re.escape(token)}", line
        )
        assert seen["out"].count(token) == 1
        # 보드가 읽는 파일은 참가자의 토큰뿐이다
        assert seen["server"].token in seen["files"] and token not in seen["files"]
        assert "--trust-local" not in seen["out"]

    def test_with_trust_local_it_says_who_takes_part(self, tmp_path, monkeypatch):
        seen = self._seen(tmp_path, monkeypatch, "--view-token", "v-1", "--trust-local")
        assert seen["server"].view_token == "v-1"
        said = " ".join(seen["out"].split())
        assert "With --trust-local the watch link limits nobody who arrives" in said
        assert "(gateway, proxy, tunnel): they can take part." in said

    def test_without_them_there_is_no_watch_link(self, tmp_path, monkeypatch):
        seen = self._seen(tmp_path, monkeypatch)
        assert seen["server"].view_token is None
        assert "Watch" not in seen["out"]
