"""F12 `+pt.19` — 거절 계약 ``web --concurrency-contract reject`` (docs/parallel-turns/PORT_DESIGN.md F12).

측정의 비교 기준이다: main 이 바쁜 동안 온 말을 줄 세우지 않고 409 로 돌려보낸다. 고정하는 것:

- 기다리게 될 말만 거절한다 — 도는 런이 있거나, 런을 열 봉투(사람의 말·메일)가 이미 줄 서 있을 때. 한가하면 직렬과 같다.
- 거절은 아무것도 남기지 않는다: 줄·말풍선·기록·번호(``u-N``) 모두. 판정과 넣기가 한 구간이라 함께 온 둘 중 하나만 든다.
- 줄에 설 것만 거절한다: 명령도 줄에 서므로 거절하고, 이 문이 바로 답하는 확인 명령과 방의 다른 문(정지·업로드)은 그대로다.
- 직렬·병렬은 그대로다 — 줄을 세우고, ``worker_state`` 의 모양도 같다.
"""

from __future__ import annotations

import threading
import time

import pytest

from agent_cli import concurrency_metrics, item_ids
from agent_cli.constants import ROOM_IS_BUSY
from agent_cli.main_input import MAIN, MainInput, RoomBusy
from agent_cli.post.envelope import Envelope
from agent_cli.pump import MainActor
from tests.test_web_parallel_turns import (
    _BOUND,
    _boot,
    _held_until,
    _held_until_stopped,
    _until,
)

REJECT = ("--concurrency-contract", "reject")


def _post(web, conn: str, text: str, **more):
    return web.client().post(
        "/api/input",
        params={"token": web.server.token},
        json={"kind": "chat", "content": text, "conn_id": conn, **more},
    )


def _free(web) -> None:
    _until(web.server.main_input.idle, "main waits for the next message")


def _bubbles(web) -> list[str]:
    return [e.get("content", "") for e in web.events("user_message")]


class TestRejectContract:
    def test_a_message_while_main_works_gets_409_and_leaves_nothing(
        self, tmp_path, monkeypatch
    ):
        started, release = threading.Event(), threading.Event()
        seen: dict = {}

        def scenario(web):
            seen["pump"] = type(web.pump)
            _free(web)
            assert _post(web, "conn-a", "TASK-A").status_code == 200
            assert started.wait(_BOUND)
            r = _post(web, "conn-b", "TASK-B")
            seen["refusal"] = (r.status_code, r.json()["detail"])
            seen["queued"] = web.server.main_input.snapshot()
            seen["state"] = web.renderer.hub.sticky_payload("worker_state")
            release.set()
            _free(web)
            seen["bubbles"] = _bubbles(web)
            seen["history"] = web.server.ctx.history_path.read_text("utf-8")
            # 거절은 번호를 쓰지 않았다 — A 가 u-1 이면 받아들인 다음 말이 u-2 다
            seen["retry"] = _post(web, "conn-b", "TASK-B again").status_code
            _until(lambda: len(web.provider.calls) == 2, "the retry's model call")
            _free(web)
            seen["later"] = web.server.ctx.history_path.read_text("utf-8")

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            *REJECT,
            scripts={"": [_held_until(release, started)]},
        )
        assert seen["pump"] is MainActor
        assert seen["refusal"] == (409, ROOM_IS_BUSY)
        assert "reject" in ROOM_IS_BUSY
        assert seen["queued"] == []
        assert seen["state"] == {"busy": True, "refuses": True}
        assert len(seen["bubbles"]) == 1 and "TASK-A" in seen["bubbles"][0]
        assert "TASK-B" not in seen["history"]
        assert seen["retry"] == 200
        assert '"u-2"' in seen["later"] and '"u-3"' not in seen["later"]

    def test_an_idle_room_takes_the_first_message_before_the_pump_waits(self):
        """펌프가 처음 기다리기 전(부트)에는 한가하지도 않지만 앞에 선 것도 없다 — 받는다. 그 말이 선 뒤에는 바쁘다."""
        box = MainInput()
        assert not box.idle()
        box.enqueue("a", "one", origin_turn="", only_if_free=True)
        with pytest.raises(RoomBusy):
            box.enqueue("b", "two", origin_turn="", only_if_free=True)
        assert [i["text"] for i in box.snapshot()] == ["one"]
        assert box.wait_to_open(timeout=0)["message"]["text"] == "one"
        with pytest.raises(RoomBusy):  # 줄은 비었지만 그 런이 돈다
            box.enqueue("b", "two", origin_turn="", only_if_free=True)
        assert box.wait_to_open(timeout=0) is None  # 런이 끝나 펌프가 돌아왔다
        assert box.enqueue("b", "two", origin_turn="", only_if_free=True)

    def test_mail_that_will_open_a_run_makes_the_room_busy(self):
        box = MainInput()
        box.post.deliver(
            Envelope(
                id="n-900",
                kind="notice",
                src="agent:x",
                dst=MAIN,
                text="done",
                wakes=True,
                payload={},
            )
        )
        with pytest.raises(RoomBusy):
            box.enqueue("a", "one", origin_turn="", only_if_free=True)

    def test_mail_that_opens_no_run_does_not(self):
        box = MainInput()
        box.post.deliver(
            Envelope(
                id="n-901",
                kind="notice",
                src="agent:x",
                dst=MAIN,
                text="fyi",
                wakes=False,
                payload={},
            )
        )
        assert box.enqueue("a", "one", origin_turn="", only_if_free=True)

    def test_of_two_messages_at_once_exactly_one_gets_in(self, monkeypatch):
        """판정 뒤에 틈을 둔다 — 판정과 넣기가 한 락 구간이 아니면 둘 다 "비었다" 를 보고 둘 다 든다."""
        for _ in range(3):
            box = MainInput()
            would_wait = box.post.would_wait

            def slow(addr, would_wait=would_wait):
                busy = would_wait(addr)
                time.sleep(0.1)
                return busy

            monkeypatch.setattr(box.post, "would_wait", slow)
            gate = threading.Barrier(2)
            got: list[str] = []

            def say(name, box=box, gate=gate, got=got):
                gate.wait(_BOUND)
                try:
                    box.enqueue(name, name, origin_turn="", only_if_free=True)
                    got.append("in")
                except RoomBusy:
                    got.append("refused")

            both = [threading.Thread(target=say, args=(n,)) for n in ("a", "b")]
            for t in both:
                t.start()
            for t in both:
                t.join(_BOUND)
            assert sorted(got) == ["in", "refused"]
            assert box.pending_count() == 1

    def test_a_slash_command_waits_in_the_same_queue_so_it_is_refused(
        self, tmp_path, monkeypatch
    ):
        started, release = threading.Event(), threading.Event()
        seen: dict = {}

        def scenario(web):
            _free(web)
            _post(web, "conn-a", "TASK-A")
            assert started.wait(_BOUND)
            seen["command"] = _post(web, "conn-b", "/compact").status_code
            # 확인 명령은 줄에 서지 않는다 — 이 문이 바로 답한다(그런 확인이 없다는 답이어도)
            seen["confirm"] = _post(web, "conn-b", "/approve c-9").status_code
            # 빈 말은 바쁨보다 먼저 거절된다 — 다시 보내도 받지 않을 말이다
            seen["empty"] = _post(web, "conn-b", "  ").status_code
            seen["queued"] = web.server.main_input.snapshot()
            release.set()
            _free(web)
            seen["idle_command"] = _post(web, "conn-b", "/help").status_code

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            *REJECT,
            scripts={"": [_held_until(release, started)]},
        )
        assert seen["command"] == 409
        assert seen["confirm"] == 200
        assert seen["empty"] == 400
        assert seen["queued"] == []
        assert seen["idle_command"] == 200

    def test_stop_works_in_a_busy_room_and_frees_it(self, tmp_path, monkeypatch):
        started = threading.Event()
        seen: dict = {}

        def scenario(web):
            _free(web)
            _post(web, "conn-a", "TASK-A")
            assert started.wait(_BOUND)
            assert _post(web, "conn-b", "TASK-B").status_code == 409
            r = web.client().post(
                "/api/stop", params={"token": web.server.token}, json={}
            )
            assert r.status_code == 200
            _free(web)
            seen["after"] = _post(web, "conn-b", "TASK-B").status_code
            _until(lambda: len(web.provider.calls) == 2, "B's model call")

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            *REJECT,
            scripts={"": [_held_until_stopped(started)]},
        )
        assert seen["after"] == 200

    @pytest.mark.parametrize("contract", ["serial", "parallel"])
    def test_the_other_contracts_still_queue(self, tmp_path, monkeypatch, contract):
        started, release = threading.Event(), threading.Event()
        seen: dict = {}

        def scenario(web):
            _post(web, "conn-a", "first")
            assert started.wait(_BOUND)
            seen["status"] = _post(web, "conn-a", "second").status_code
            seen["queued"] = [i["text"] for i in web.server.main_input.snapshot()]
            seen["state"] = web.renderer.hub.sticky_payload("worker_state")
            release.set()
            _until(lambda: web.server.main_input.idle(), "main is free")

        hold = _held_until(release, started)
        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            contract,
            scripts={"": [hold], "conn-a": [hold]},
        )
        assert seen["status"] == 200
        assert seen["queued"] == ["second"]
        assert "refuses" not in seen["state"]

    def test_a_refusal_is_one_row_with_ids_only(self, tmp_path):
        concurrency_metrics.enable(tmp_path)
        before = item_ids.number_of(item_ids.next_id(item_ids.USER))
        box = MainInput()
        box.enqueue("conn-a", "secret one", nickname="ann", origin_turn="")
        with pytest.raises(RoomBusy):
            box.enqueue(
                "conn-b",
                "secret two",
                nickname="bob",
                person="viewer-b",
                origin_turn="",
                only_if_free=True,
            )
        text = (tmp_path / concurrency_metrics.FILE_NAME).read_text("utf-8")
        import json

        rows = [json.loads(line) for line in text.splitlines()]
        assert [r["phase"] for r in rows] == ["enqueue", "reject"]
        assert {
            k: v for k, v in rows[1].items() if k not in ("timestamp", "mono_ms")
        } == {
            "event": "turn",
            "phase": "reject",
            "conn": "conn-b",
            "person": "viewer-b",
        }
        assert rows[0]["request"] == f"u-{before + 1}"
        assert not any(s in text for s in ("secret", "ann", "bob"))
        after = item_ids.number_of(item_ids.next_id(item_ids.USER))
        assert after == before + 2  # 거절은 번호를 쓰지 않았다
