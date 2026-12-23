"""관전자만 남은 방의 ``--idle-timeout`` (F11) — 진짜 ``agent-cli web`` 프로세스가 끝난다.

uvicorn 은 열린 응답이 끝나기를 기다린다: 관전자는 방을 붙들지 않으므로(`EventHub.has_live_connections`) 스트림이 열린 채
종료가 시작되고, 방이 그 스트림을 닫지 않으면 포트만 닫힌 프로세스가 관전자가 나갈 때까지 남는다.
"""

from __future__ import annotations

import socket
import sys
import time
from pathlib import Path

import httpx
import pytest

from agent_cli.render.web import WebRenderer
from agent_cli.render.web_hub import WebConnection
from agent_cli.web.server import WebServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench" / "multiuser"))

import mock_model
import room as bench_room

VIEW = "view-token"


@pytest.fixture
def started():
    """관전을 켠 방 하나 — 유휴 1초면 끝난다. 모델은 목이다."""
    entry = {**mock_model.ENTRY, "context_window": 10_000_000}
    args = ["--view-token", VIEW, "--idle-timeout", "1"]
    with (
        mock_model.MockModel() as m,
        bench_room.Room(
            "serial",
            bench_room.mock_env(m.url),
            entry,
            dialect="json_fc",
            room_args=args,
        ) as r,
    ):
        yield r


def _files(r) -> set[str]:
    return {p.name for p in r._sessions.rglob("*.json")}


def _ended(r, within: float) -> int:
    code = r._proc.wait(within)
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", int(r._base.rsplit(":", 1)[1])), 2)
    assert not {"web.json", "status.json"} & _files(r)
    return code


def test_a_room_that_is_only_watched_ends(started):
    with httpx.stream(
        "GET", f"{started._base}/api/stream", params={"token": VIEW}, timeout=10
    ) as watch:
        assert "web.json" in _files(started)
        names = [x[7:] for x in watch.iter_lines() if x.startswith("event: ")]
    assert "snapshot_end" in names
    assert names[-1] == "room_ended"  # 스트림이 온전히 끝났다 — 끊긴 것이 아니다
    assert _ended(started, 20) == 0


def test_a_watcher_that_does_not_read_does_not_hold_it(started):
    host, port = started._base.removeprefix("http://").split(":")
    asleep = socket.socket()
    asleep.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    member = httpx.Client(
        base_url=started._base, params={"token": started._token}, timeout=10
    )
    with member, member.stream("GET", "/api/stream") as stream:
        lines = stream.iter_lines()
        member.post(
            "/api/input", json={"kind": "chat", "content": "x" * 8_000_000}
        ).raise_for_status()
        next(x for x in lines if x == "event: assistant_turn")
        asleep.connect((host, int(port)))
        asleep.sendall(
            f"GET /api/stream?token={VIEW} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode()
        )
        assert asleep.recv(15) == b"HTTP/1.1 200 OK"
        time.sleep(0.5)
    with asleep:
        assert _ended(started, 30) == 0


@pytest.mark.asyncio
async def test_who_comes_as_the_room_ends_is_let_go():
    """끝나는 순간에 붙은 스트림도 닫힌다 — 열린 채로 종료를 붙들지 않는다."""
    server = WebServer(WebRenderer(), token="t", view_token=VIEW)
    hub = server.renderer.hub

    async def names(conn):
        return [item["event"] async for item in server.stream_events(conn)]

    hub.shutdown_all()
    assert (await names(WebConnection(id="c-1")))[-1] == "snapshot_end"
    last = (await names(WebConnection(id="w-1", readonly=True)))[-2:]
    assert last == ["snapshot_end", "room_ended"]
    assert not hub.has_live_connections() and hub.viewer_count() == 0
