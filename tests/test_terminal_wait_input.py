"""`run` 의 제자리 대기를 깨울 사람 입력(`runtime.wait_for_human_words` 에 ``read_line=main.read_terminal_line`` —
+pt.14 부터 조립이 그 둘을 잇는다) — main 앞에 줄 선 말도, 터미널에서 친 줄도
같은 판정(들어올 때 `MainInput` 이 한 번 — 5b-3)으로: 명령이면 그 자리에서 라우팅하고 깨우지 않는다, 아니면 깨운다.

줄 선 말은 예약 발화·StaleGuard 의 Hint 처럼 터미널을 거치지 않고 온 것이다. 순서는 테스트가 쥔다 — 넣고 나서
대기 함수를 ``timeout=0`` 으로 부른다(표준입력은 대역)."""

from __future__ import annotations

import io

import pytest

import agent_cli.main as M
from agent_cli.main_input import MainInput
from agent_cli.runtime import wait_for_human_words


class _Tty(io.StringIO):
    def isatty(self):
        return True


def _default_door(text: str) -> bool:
    return text.startswith(("/", "@")) and not text.startswith("/tmp")


def _setup(monkeypatch, *, tty: bool, typed: str = "", door=_default_door):
    # 명령인가는 들어올 때 판정한다(5b-3) — 이 대역의 명령 표(``door``)
    q = MainInput(is_command=door)
    routed: list[str] = []

    class _Surface:
        def echo(self, item):  # run 의 표면은 말풍선이 없다
            pass

    def route(text, item, origin_turn):
        routed.append(text)
        return True

    stdin = _Tty(typed) if tty else io.StringIO(typed)
    monkeypatch.setattr(M.sys, "stdin", stdin)
    import select

    monkeypatch.setattr(
        select, "select", lambda r, w, x, t: (r if typed else [], [], [])
    )
    wait = wait_for_human_words(
        q, _Surface(), route, read_line=lambda t: M.read_terminal_line(q, t)
    )
    return q, routed, lambda timeout: wait(timeout, origin_turn="")


@pytest.mark.parametrize("tty", [False, True])
def test_a_queued_command_is_routed_in_place_and_does_not_wake(monkeypatch, tty):
    q, routed, wait = _setup(monkeypatch, tty=tty)
    q.enqueue(None, "/stop agt-5", nickname="⏰ nightly", origin_turn="")
    assert wait(0) is False
    assert routed == ["/stop agt-5"] and q.pending_count() == 0


@pytest.mark.parametrize("tty", [False, True])
def test_queued_words_wake_and_stay_queued(monkeypatch, tty):
    q, routed, wait = _setup(monkeypatch, tty=tty)
    q.enqueue(None, "/tmp/notes.txt — read this", nickname="⏰ nightly", origin_turn="")
    assert wait(0) is True and routed == [] and q.pending_count() == 1


def test_a_typed_command_is_routed_in_place(monkeypatch):
    q, routed, wait = _setup(monkeypatch, tty=True, typed="@agents\n")
    assert wait(0) is False and routed == ["@agents"] and q.pending_count() == 0


def test_a_typed_line_is_judged_at_the_door_like_a_queued_one(monkeypatch):
    """친 줄도 main 앞 문을 지난다(5b-3) — 그 상자의 판정이 명령이라 하면 명령이다(따로 판정하지 않는다)."""
    q, routed, wait = _setup(
        monkeypatch, tty=True, typed="!rerun\n", door=lambda t: t.startswith("!")
    )
    assert wait(0) is False and routed == ["!rerun"] and q.pending_count() == 0


def test_typed_words_are_queued_and_wake(monkeypatch):
    q, routed, wait = _setup(monkeypatch, tty=True, typed="skip the tests\n")
    assert wait(0) is True and routed == []
    assert [i["text"] for i in q.snapshot()] == ["skip the tests"]


def test_nothing_typed_and_nothing_queued_keeps_waiting(monkeypatch):
    q, routed, wait = _setup(monkeypatch, tty=True)
    assert wait(0) is False and routed == [] and q.pending_count() == 0


def test_queued_words_wake_before_a_typed_line_is_read(monkeypatch):
    """+pt.14: 줄 선 말이 있으면 터미널을 읽기 전에 깨운다 — 친 줄은 표준입력에 남아 다음 읽기가 받는다."""
    q, routed, wait = _setup(monkeypatch, tty=True, typed="skip the tests\n")
    q.enqueue(None, "/tmp/notes.txt — read this", origin_turn="")
    assert wait(0) is True and routed == []
    assert [i["text"] for i in q.snapshot()] == ["/tmp/notes.txt — read this"]
    assert M.sys.stdin.read() == "skip the tests\n"


def test_end_of_input_does_not_wake(monkeypatch):
    """+pt.14: 표준입력이 끝났다(Ctrl+D) — 고르면 읽을 것이 있다지만 빈 줄이다: 넣지 않고 깨우지 않는다."""
    import select

    q, routed, wait = _setup(monkeypatch, tty=True)
    monkeypatch.setattr(select, "select", lambda r, w, x, t: (r, [], []))
    assert wait(0) is False and routed == [] and q.pending_count() == 0


def test_a_background_run_waits_on_queued_words_only(monkeypatch):
    """+pt.14: 터미널의 전경이 아닌 `run` 은 친 줄을 읽지 않는다 — 줄 선 말만 깨운다."""
    q, routed, wait = _setup(monkeypatch, tty=True, typed="skip the tests\n")
    monkeypatch.setattr(M, "in_terminal_foreground", lambda: False)
    assert wait(0) is False and q.pending_count() == 0
    q.enqueue(None, "/tmp/notes.txt — read this", origin_turn="")
    assert wait(0) is True and routed == []
    assert M.sys.stdin.read() == "skip the tests\n"


def test_a_typed_confirm_answer_is_answered_where_it_is_read(monkeypatch):
    """+pt.14: 대기 중 친 확인 명령(`/approve`)은 읽는 자리에서 답이 된다 — main 앞에 서지 않고 깨우지 않는다."""
    q, routed, wait = _setup(monkeypatch, tty=True, typed="/approve c-1 go\n")
    answered: list = []
    printed: list = []

    def answer(text, registry, by):
        answered.append((text, by))
        return "approved c-1", True

    monkeypatch.setattr(M, "answer_confirm_command", answer)
    monkeypatch.setattr(
        M._ConsoleDispatchOutput,
        "agent_dispatch_result",
        lambda self, text, ok: printed.append(text),
    )
    assert wait(0) is False and routed == [] and q.pending_count() == 0
    assert answered == [("/approve c-1 go", "user")] and printed == ["approved c-1"]


def test_a_typed_bang_line_is_words_for_main(monkeypatch):
    """+pt.14: `run` 의 문(`run_input_is_command`)에서 ``!`` 줄은 명령이 아니다 — main 의 말로 서고 깨운다."""
    from agent_cli.command_table import run_input_is_command

    q, routed, wait = _setup(
        monkeypatch, tty=True, typed="!ls -la\n", door=run_input_is_command
    )
    assert wait(0) is True and routed == []
    assert [(i["text"], i["command"]) for i in q.snapshot()] == [("!ls -la", False)]


def test_the_terminal_read_waits_for_the_waits_timeout():
    """+pt.14: 제자리 대기는 터미널 읽기에 자기 시한을 그대로 준다 — 그동안 터미널에서 막혀 기다린다(0 을 주면 기다리지
    않고 헛돈다)."""
    seen: list = []
    wait = wait_for_human_words(
        MainInput(),
        object(),
        lambda text, item, origin_turn: True,
        read_line=lambda t: seen.append(t) or False,
    )
    assert wait(0.3, origin_turn="") is False
    assert seen == [0.3]
