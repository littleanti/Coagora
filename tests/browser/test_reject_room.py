"""바쁜 동안 말을 받지 않는 방(``--concurrency-contract reject``)의 화면 — 실브라우저.

직렬 방의 입력창은 "네 말은 줄을 선다" 고 말하는데 이 방에서는 거짓이다. 바쁜 동안은 받지 않는다고 말하고, 그래도 보낸
말이 거절되면 사유가 서고 쓴 글이 남는다 — 방이 한가해지면 같은 글을 그대로 다시 보낸다.
"""

from __future__ import annotations

import pytest

from agent_cli.constants import ROOM_IS_BUSY
from tests.browser import test_image_attach as _ia
from tests.browser.conftest import WebStack

_wait = _ia._wait
pytestmark = pytest.mark.browser


@pytest.fixture
def reject_room():
    s = WebStack(refuse_when_busy=True)
    s.start()
    yield s
    s.stop()


def _hint(page) -> str:
    return page.get_attribute("#input", "placeholder") or ""


def test_a_refused_message_stays_typed_and_goes_when_the_room_is_free(
    reject_room, page
):
    main_input = reject_room.server.main_input
    reject_room.emit_ready()
    reject_room.renderer.worker_idle()
    page.goto(reject_room.url)
    page.wait_for_selector("#input", timeout=8000)
    assert _wait(lambda: _hint(page).startswith("Type a message"))

    # 다른 사람의 말이 런을 열었다 — 펌프의 걸음 그대로
    reject_room.server.enqueue("conn-other", "TASK-A")
    assert main_input.wait_to_open(timeout=0)["message"]["text"] == "TASK-A"
    reject_room.renderer.worker_busy()
    assert _wait(lambda: "does not queue messages" in _hint(page))

    page.fill("#input", "my question")
    page.press("#input", "Enter")
    page.wait_for_selector("#attach-strip .attach-msg", timeout=8000)
    assert page.inner_text("#attach-strip .attach-msg") == f"Not sent — {ROOM_IS_BUSY}"
    assert page.input_value("#input") == "my question"
    assert main_input.pending_count() == 0

    assert main_input.wait_to_open(timeout=0) is None  # 런이 끝나 펌프가 다시 기다린다
    reject_room.renderer.worker_idle()
    assert _wait(lambda: _hint(page).startswith("Type a message"))
    page.press("#input", "Enter")
    assert _wait(lambda: page.input_value("#input") == "")
    assert [i["text"] for i in main_input.snapshot()] == ["my question"]


def test_a_serial_room_still_says_it_queues(stack, page):
    stack.emit_ready()
    stack.renderer.worker_busy()
    page.goto(stack.url)
    page.wait_for_selector("#input", timeout=8000)
    assert _wait(lambda: "your message will be queued" in _hint(page))
