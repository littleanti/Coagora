"""창구 — 상자들과 장부를 조건변수 하나 아래 함께 바꾼다 (시안 §2·§5·§6).

모든 변경은 이름 있는 메서드 하나다: 그 안에서 배달과 줄 열기·닫기가 한 락 구간으로 일어나고(밖에서는 순서가
보이지 않는다) 기다리는 이를 깨운다 — **바뀐 것이 있을 때만**(아무것도 바꾸지 않은 호출이 깨우면 기다리는 이들이
서로를 깨우며 돈다). 저장·렌더·콜백은 하지 않는다 — 락 밖에서 호출자가 한다. 조건변수는 주어지면 그것을(입력 큐와 공유), 아니면 기본
`threading.Condition()`(재진입 락)을 쓴다.

요청자 부재·사람 주소 같은 판정은 호출자의 몫이다 — 여기서는 회신 없이 닫으라는 지시(빈 ``replies``)로
받는다.

턴(docs/parallel-turns/PORT_DESIGN.md F6·F7, D2·D2-b): 요청 봉투의 ``origin_turn`` 이 그 줄에 적히고(질문·확인 줄은 묻는
턴), 그 줄에 대한 회신·답은 배달될 때 같은 턴을 머리에 단다(`_with_origin_turn`) — 갚는 쪽이 턴을 몰라도 회신은 요청한 턴
앞으로 간다. 줄이 이미 사라진 회신은 턴이 없다(무소유).

열린 턴마다 소유자가 하나 있고 한 소유자의 열린 턴은 하나뿐이다. 상자의 봉투는 소유자(`_owner_of`)의 열린 턴에 간다: 턴이
적힌 봉투는 그 턴의 소유자 — 끝난 턴이면 그 소유자의 다음 턴(지금 열린 그의 턴, 없으면 그 봉투가 여는 턴), 아니면 만든 쪽이
머리에 적은 소유자(``turn_owner`` — 사람의 말), 둘 다 없으면(모니터·예약 발화·사망 통지·줄이 사라진 회신) 시스템(`SYSTEM`).
소유자는 같다/다르다로만 비교한다. 턴은 경계에서 자기에게 가는 것만 흡수하고(`absorb` 의 ``origin_turn``), 아무 열린 턴에도
가지 않는 깨우는 봉투가 그 소유자의 새 턴을 연다(`next_turn`). 턴을 고르지 않는 흡수(직렬)는 이 갈래를 지나지 않는다 — 전부
가져간다. 사람이 남의 열린 턴을 골라 보낸 말(``joins``, F13)은 그 턴이 열려 있는 동안 그 턴에 가고, 읽히지 않은 채 턴이
닫히면 보낸 사람의 말로 돌아간다. 턴이 꺼낸 봉투와 집은 줄에는 그 턴이 적히고(``held_by``), 턴의 런이 끝나면(`end_run` 의 ``origin_turn``) 그 턴이 든
것만 닫는다. 턴은 한 상자(main)만 연다.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from agent_cli.post.envelope import Envelope
from agent_cli.post.postbox import BoxError, Postbox
from agent_cli.post.request_book import (
    CLOSES,
    IN_RUN,
    ROW_KIND,
    RequestBook,
    Row,
    RowError,
)

Outcome = Literal["done", "stopped"]


class _Mark:
    """`next_run` 의 표지 — 이름만 든다(identity 로 비교한다)."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name


#: `next_run`·`next_turn` — 상자가 닫혔다(줄 선 것이 있어도 — 닫힘이 이긴다)
CLOSED = _Mark("CLOSED")

#: 무소유 봉투(예약 발화·사망 통지·줄이 사라진 회신·턴 없는 요청)의 소유자 — 그런 봉투는 이 소유자의 턴, 시스템 턴이
#: 받는다(D2-b). 턴이 띄운 작업·모니터의 보고는 무소유가 아니다 — 그 턴 소유자 앞으로 온다(``turn_owner``,
#: `constants.work_owner`).
SYSTEM = "system"


@dataclass(frozen=True)
class Turn:
    """열린 턴 하나 — id(``t-N``)와 소유자(그 턴을 연 봉투의 소유자 — 사람의 말이면 그 사람, 아니면 `SYSTEM`)."""

    id: str
    owner: str


class TurnError(ValueError):
    """턴 장부가 받지 않는 일 — 열린 턴이 아닌 턴의 흡수·닫기, 이미 아는 턴 id."""


class ConsistencyError(AssertionError):
    """불변식 위반 — 어긴 것의 목록을 든다."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class PostOffice:
    def __init__(self, cv: threading.Condition | None = None) -> None:
        self.cv = cv if cv is not None else threading.Condition()
        self._boxes: dict[str, Postbox] = {}
        self._book = RequestBook()
        #: 런을 열 것을 기다리는 주소(`next_run` 안) — 타임아웃에도 내리지 않고, 꺼낼 때 내린다
        self._idle: set[str] = set()
        #: `next_run` 이 봉투를 내준 뒤 다시 들어오지 않은 주소 — 그 봉투가 연 런(명령이면 그 라우팅)이 도는 중이다
        self._running: set[str] = set()
        self._closed: set[str] = set()
        #: 받아들여진 `wait` 로 기다리는 주소 — `mark_waiting`·`clear_waiting` (5a: 세우고 내리기만, 판정은 읽지 않는다)
        self._waiting: set[str] = set()
        #: 아는 턴 → 소유자 — 열린 턴과, 장부의 줄·줄 선 봉투가 아직 가리키는 끝난 턴(`close_turn` 이 나머지를 잊는다)
        self._owner_of_turn: dict[str, str] = {}
        #: 소유자 → 그의 열린 턴, 연 순서 — 소유자마다 하나
        self._open_turns: dict[str, str] = {}
        #: 이제까지 연 턴의 수 — 늘기만 한다(`turn_counts`)
        self._turns_opened = 0
        #: 다음 턴을 열 것을 기다리는 주소(`next_turn` 안) — 마지막 턴이 닫힐 때 한가해진다(`close_turn`)
        self._turn_waiting: set[str] = set()
        #: 런이 모두 턴인 상자(`use_turns`) — 그 상자의 사람의 말은 턴 없는 런이 받지 않는다(`words_for`)
        self._turn_boxes: set[str] = set()

    # ── 배달 ─────────────────────────────────────────

    def deliver(self, env: Envelope) -> None:
        """``env.dst`` 의 상자에 넣는다 — 닫는 법이 있는 봉투면 그 줄을 queued 로 연다. 열린 턴이 아닌 턴에 보낸
        말(``joins``)이면 `TurnError` 이고 넣지 않는다."""
        with self.cv:
            if env.joins and env.joins not in self._open_turns.values():
                raise TurnError(f"{env.joins}: not an open turn")
            env = self._with_origin_turn(env)
            self._ensure_new([env])
            self._deliver(env)
            self.cv.notify_all()

    # ── 런 ───────────────────────────────────────────

    def absorb(self, addr: str, *, origin_turn: str = "") -> tuple[Envelope, ...]:
        """턴 경계 — 줄 선 것 전부를 도착 순서로 지금 런으로. 그 줄은 picked.

        ``origin_turn`` 을 주면 그 턴에 가는 봉투만 가져간다(D2·D2-b): 그 소유자의 말, 그의 턴 앞으로 온 회신·답(끝난
        그의 턴 앞으로 온 것도), 시스템 턴이면 무소유 봉투. 나머지는 줄에 남아 제 턴이 흡수하거나 새 턴을 연다. 열린
        턴이 아니면 `TurnError`. 비면 전부 — 직렬 실행의 턴 경계다."""
        with self.cv:
            box = self._box(addr)
            envs = box.take_all(
                where=self._claimed_by(origin_turn), held_by=origin_turn
            )
            self._picked(envs, held_by=origin_turn)
            return envs

    def open_human(
        self,
        rid: str,
        src: str,
        dst: str,
        text: str,
        *,
        held_by: str = "",
    ) -> Row:
        """입력 큐를 지난 사람의 말(main 의 u-) — 봉투 없이 곧바로 picked 줄. 저장 대상이 아니다(main 앞 사람
        입력은 큐에만 있다 — 시안 §6). ``held_by`` 는 그것을 읽은 런의 턴."""
        with self.cv:
            row = self._book.open_human(rid, src, dst, text, held_by=held_by)
            self.cv.notify_all()
            return row

    def owe(
        self,
        rid: str,
        debtor: str,
        creditor: str,
        text: str,
        *,
        held_by: str = "",
    ) -> Row:
        """봉투 없이 곧바로 집힌 r 줄 — 빚이 상자를 지나지 않고 생겼다. 같은 id 의 줄이 이미 있으면 `RowError`
        (이미 집힌 봉투의 빚인지는 호출자가 `row` 로 먼저 본다). 장부의 r 줄은 저장 대상이 아니다. ``held_by`` 는 그 빚을
        진 런의 턴."""
        with self.cv:
            row = self._book.owe(rid, debtor, creditor, text, held_by=held_by)
            self.cv.notify_all()
            return row

    def take(self, addr: str) -> tuple[Envelope, ...]:
        """줄 선 것 전부를 꺼내고 잊는다 — 런이 들지 않는다(private 주소의 상자: 그 루프가 턴 경계마다 읽는다).
        줄이 있는 봉투가 섞여 있으면 아무것도 바꾸지 않고 `RowError` — 줄을 닫을 길이 없어지기 때문이다."""
        with self.cv:
            box = self._box(addr)
            with_rows = [e.id for e in box.queued() if e.closes_by is not None]
            if with_rows:
                raise RowError(f"take({addr}) would orphan rows: {with_rows}")
            envs = box.remove_all()
            if envs:
                self.cv.notify_all()
            return envs

    def pay(self, debtor: str, rid: str, reply_env: Envelope, *, run_id: str) -> None:
        """``debtor`` 가 요청 ``rid`` 를 ``reply_env`` 로 갚는다 — 줄을 닫고 회신을 배달한다(한 락 구간)."""
        with self.cv:
            row = self._book.get(rid)
            if row is None or row.kind != "r" or row.dst != debtor:
                raise RowError(f"{rid}: {debtor} owes no such reply")
            if reply_env.re != rid or reply_env.dst != row.src:
                raise RowError(f"{reply_env.id}: does not answer {rid} to {row.src}")
            reply_env = self._with_origin_turn(reply_env)
            self._ensure_new([reply_env])
            self._book.close(rid, "reply", in_run=run_id)
            self._deliver(reply_env)
            self.cv.notify_all()

    def pay_unsent(self, debtor: str, rid: str, *, run_id: str) -> None:
        """``debtor`` 가 요청 ``rid`` 를 갚았는데 회신이 가지 못했다(요청자가 사라졌다) — 줄을 갚음으로 닫아
        그 런 끝까지 남긴다("이미 회신했다" 거부 사유가 사실이어야 한다). 배달할 것은 없다."""
        with self.cv:
            row = self._book.get(rid)
            if row is None or row.kind != "r" or row.dst != debtor:
                raise RowError(f"{rid}: {debtor} owes no such reply")
            self._book.close(rid, "unsent", in_run=run_id)
            self.cv.notify_all()

    def end_run(
        self,
        addr: str,
        *,
        run_id: str,
        outcome: Outcome,
        replies: Mapping[str, Envelope] | None = None,
        origin_turn: str,
    ) -> None:
        """``addr`` 의 런이 끝났다(``done``·``stopped``). 규칙 하나: 집힌 r 줄마다 ``replies`` 에 그 rid 가 있으면 그
        회신을 배달하고 닫는다(``done`` → no_reply, ``stopped`` → stopped), 없으면 dropped. 집힌 u 줄은 run_ended.
        들고 있던 봉투를 비우고, 남겨 둔 닫힌 줄(명시 회신)을 버린다. ``origin_turn`` 은 끝난 런의 턴 — 그 턴이 든 줄과
        봉투만 닫고 비운다(다른 턴의 런은 그대로 간다).

        쓰이지 않을 회신은 받지 않는다: ``replies`` 의 rid 가 이번에 닫는 r 줄이 아니면 아무것도 바꾸지 않고
        `RowError`. (`wait` 는 런의 끝이 아니다 — 5c-1.)"""
        replies = replies or {}
        with self.cv:
            box = self._box(addr)
            owed = self._book.owed_by(addr, held_by=origin_turn)
            self._ensure_used(replies, {r.rid for r in owed})
            self._ensure_new(replies.values())
            changed = False
            how = "no_reply" if outcome == "done" else "stopped"
            for row in owed:
                changed = True
                env = replies.get(row.rid)
                if env is None:
                    self._book.close(row.rid, "dropped")
                    continue
                env = self._with_origin_turn(env)
                self._book.close(row.rid, how, in_run=run_id)
                self._deliver(env)
            for row in self._book.open_requests(addr, held_by=origin_turn):
                changed = True
                self._book.close(row.rid, "run_ended", in_run=run_id)
            changed = (
                bool(self._book.purge_closed(addr, held_by=origin_turn)) or changed
            )
            changed = bool(box.finish_run(origin_turn)) or changed
            if changed:
                self.cv.notify_all()

    # ── 정지·버림 ────────────────────────────────────

    def remove_queued(self, addr: str) -> None:
        """✕ — 줄 선 봉투를 모두 뺀다. 줄이 있는 봉투(요청·사람의 말)는 dropped, 줄 없는 봉투는 그냥 지운다. 요청자에게
        가는 회신은 부르는 쪽이 같은 락 구간에서 먼저 보낸다(`AgentRegistry._come_down` — 표지 ``removed by …``·``stopped by …``·
        ``ended``·``died``)."""
        with self.cv:
            gone = self._box(addr).remove_all()
            if not gone:
                return
            for env in gone:
                if env.closes_by is not None:
                    self._book.close(env.id, "dropped")
            self.cv.notify_all()

    def take_reply(self, addr: str, rid: str) -> Envelope | None:
        """``addr`` 앞의 요청 ``rid`` 에 대한 회신 하나를 꺼낸다(런이 들지 않는다)."""
        with self.cv:
            env = self._box(addr).take_reply(rid)
            if env is not None:
                self.cv.notify_all()
            return env

    # ── 사람의 말 (줄 없는 봉투 — `envelope.words`) ─────────────

    def withdraw(self, addr: str, env_id: str) -> Envelope | None:
        """줄 선 **줄 없는** 봉투 하나를 id 로 뺀다(취소·명령으로 꺼냄). 없으면 None, 줄이 있는 봉투면 아무것도
        바꾸지 않고 `RowError` — 줄을 닫을 길이 없어지기 때문이다."""
        with self.cv:
            box = self._box(addr)
            env = next((e for e in box.queued() if e.id == env_id), None)
            if env is None:
                return None
            self._ensure_rowless(env)
            box.remove(env_id)
            self.cv.notify_all()
            return env

    def wait_words(self, addr: str, timeout: float | None, *, origin_turn: str) -> bool:
        """``addr`` 앞에 ``origin_turn`` 의 런이 받을 사람의 말(`words_for`)이 줄 설 때까지 기다린다(꺼내지 않는다) —
        있거나 ``timeout`` 안에 오면 True, 닫혔으면 False."""
        with self.cv:
            self._box(addr)
            return (
                self.cv.wait_for(
                    lambda: (
                        addr in self._closed or bool(self._words_for(addr, origin_turn))
                    ),
                    timeout,
                )
                and addr not in self._closed
            )

    def next_run(self, addr: str, *, timeout: float | None):
        """``addr`` 의 다음 런을 열 봉투 — 줄 선 첫 **깨우는** 봉투 하나(사람의 말이든 메일이든 도착 순서), 닫혔으면
        `CLOSED`, ``timeout`` 이 지나면 None. main 과 에이전트가 같은 규칙이다. 나머지는 줄에 남아 그 런의 첫 턴
        경계(`absorb`)가 도착 순서로 읽는다. 기다리는 동안 ``addr`` 는 한가함(`idle`)이고, 열 것을 돌려줄 때 내린다 —
        판정과 내림이 한 락 구간이다. 꺼낸 봉투의 줄은 picked."""
        with self.cv:
            box = self._box(addr)
            self._running.discard(addr)
            self._idle.add(addr)
            self.cv.wait_for(
                lambda: (
                    addr in self._closed or box.count(waking_only=True, words=True) > 0
                ),
                timeout,
            )
            if addr in self._closed:
                return (
                    CLOSED  # 닫힘이 이긴다 — 줄 선 것으로 런을 열지 않는다(끄는 중이다)
                )
            env = box.take_next()
            if env is None:
                return None
            self._idle.discard(addr)
            self._running.add(addr)
            self._picked((env,))
            return env

    def close(self, addr: str) -> None:
        """``addr`` 의 상자를 닫는다 — 기다리는 이를 깨운다. 줄 선 것은 그대로다(런을 열지 않는다 — 꺼내는 쪽이
        `CLOSED` 를 받는다). 멱등."""
        with self.cv:
            self._closed.add(addr)
            self._waiting.discard(addr)
            self.cv.notify_all()

    def reopen(self, addr: str) -> None:
        """닫은 상자를 다시 연다 — 같은 주소에 새 주인이 선다(죽은 에이전트를 되살림). 멱등."""
        with self.cv:
            self._closed.discard(addr)

    def is_closed(self, addr: str) -> bool:
        """``addr`` 의 상자가 닫혔는가(`close` — `reopen` 전까지)."""
        with self.cv:
            return addr in self._closed

    def idle(self, addr: str) -> bool:
        """``addr`` 가 지금 런을 열 것을 기다리는 중인가(`next_run` 안, 턴을 여는 상자면 열린 턴 없이 `next_turn` 안)."""
        with self.cv:
            return addr in self._idle

    def would_wait(self, addr: str) -> bool:
        """지금 ``addr`` 앞에 넣는 말이 기다리게 되는가 — `next_run` 이 연 런이 돌고 있거나, 런을 열 봉투가 이미 줄 서
        있다. `idle` 의 반대가 아니다: 펌프가 처음 `next_run` 에 들어오기 전(부트)에는 한가하지도 않지만 기다릴 앞의 것도
        없다. 판정과 넣기를 한 구간으로 묶으려면 부르는 쪽이 ``cv`` 를 쥔다."""
        with self.cv:
            return addr in self._running or bool(
                self._box_or_empty(addr).arrivals(waking_only=True, words=True)
            )

    def idle_for(self, addr: str, env_id: str) -> bool:
        """``addr`` 가 줄 선 봉투 ``env_id`` 에 대해 한가한가 — 돌고 있는 런이 그것을 경계에서 흡수할 것이면 거짓. 열린
        턴이 있으면(병렬) 그 봉투를 받을 턴이 열려 있지 않은가(D2 — 열려 있으면 그 턴이 흡수한다), 없으면 `idle`. 줄에
        없으면 거짓."""
        with self.cv:
            env = next(
                (e for e in self._box_or_empty(addr).queued() if e.id == env_id), None
            )
            if env is None:
                return False
            if self._open_turns:
                return self._opens_a_turn(env)
            return addr in self._idle

    # ── 턴 (F7 — D2·D2-b) ───────────────────────────
    #
    # 턴을 여는 것은 `next_turn` 하나다 — 어느 열린 턴에도 가지 않는 깨우는 봉투가 그 소유자의 턴을 연다. id 는
    # 부르는 쪽이 짓는다(`turns.TurnRegistry` — 공유 카운터의 ``t-N``).

    def next_turn(
        self,
        addr: str,
        *,
        timeout: float | None,
        limit: int,
        new_id: Callable[[], str],
    ):
        """``addr`` 의 다음 턴 — 어느 열린 턴에도 가지 않는 첫 **깨우는** 봉투(도착 순서)를 꺼내 그 소유자의 턴을 연다:
        ``(Turn, 봉투)``. 열린 턴이 ``limit`` 개면 하나가 닫힐 때까지 기다린다(시스템 턴도 센다 — D2-b). 닫혔으면 `CLOSED`,
        ``timeout`` 이 지나면 None. id 는 ``new_id()`` — 이미 아는 턴이면 `TurnError`(아무것도 꺼내지 않는다). 꺼낸 봉투와
        그 줄은 그 턴이 든다(picked), 나머지는 줄에 남아 그 턴의 첫 경계(`absorb`)가 읽는다. 열린 턴 없이 기다리는 동안
        ``addr`` 는 한가함(`idle`)이고(기다리는 중에 마지막 턴이 닫혀도 — `close_turn`), 턴을 열 때 내린다."""
        with self.cv:
            box = self._box(addr)
            opens = self._opens_a_turn
            self._turn_waiting.add(addr)
            if not self._open_turns:
                self._idle.add(addr)
            try:
                ready = self.cv.wait_for(
                    lambda: (
                        addr in self._closed
                        or (
                            len(self._open_turns) < limit
                            and box.count(waking_only=True, words=True, where=opens) > 0
                        )
                    ),
                    timeout,
                )
            finally:
                self._turn_waiting.discard(addr)
            if addr in self._closed:
                return CLOSED
            if not ready:
                return None
            tid = new_id()
            if tid in self._owner_of_turn:
                raise TurnError(f"{tid}: already a turn")
            env = box.take_next(where=opens, held_by=tid)
            turn = Turn(tid, self._owner_of(env))
            self._owner_of_turn[tid] = turn.owner
            self._open_turns[turn.owner] = tid
            self._turns_opened += 1
            self._idle.discard(addr)
            self._picked((env,), held_by=tid)
            return turn, env

    def close_turn(self, turn_id: str) -> None:
        """열린 턴을 닫는다 — 그 소유자에게 가던 줄 선 봉투는 그의 다음 턴을 연다(`next_turn`). 남이 이 턴에 보냈으나 턴이
        읽지 못한 말(``joins``)은 같은 락 구간에서 보낸 사람의 말로 돌아간다 — 그의 열린 턴이 받거나 그의 턴을 연다. 장부의 줄·줄 선 봉투가 더
        가리키지 않는 끝난 턴은 잊는다(그 뒤 그 턴이 적힌 봉투는 무소유다). 열린 턴이 아니면 `TurnError`."""
        with self.cv:
            owner = self._owner_of_turn.get(turn_id)
            if owner is None or self._open_turns.get(owner) != turn_id:
                raise TurnError(f"{turn_id}: not an open turn")
            del self._open_turns[owner]
            for box in self._boxes.values():
                box.end_joining(turn_id)
            if not self._open_turns:
                self._idle.update(self._turn_waiting)
            kept = set(self._open_turns.values())
            kept.update(r.origin_turn for r in self._book.rows())
            kept.update(e.origin_turn for b in self._boxes.values() for e in b.queued())
            for tid in [t for t in self._owner_of_turn if t not in kept]:
                del self._owner_of_turn[tid]
            self.cv.notify_all()

    def turns(self) -> tuple[Turn, ...]:
        """열린 턴 — 연 순서."""
        with self.cv:
            return tuple(Turn(t, o) for o, t in self._open_turns.items())

    def joined_words(self, addr: str, turn_id: str) -> tuple[Envelope, ...]:
        """턴 ``turn_id`` 이 읽어 든 말 가운데 다른 사람이 그 턴에 보낸 것(``joins``, F13) — 읽은 순서."""
        with self.cv:
            return tuple(
                e
                for held_by, e in self._box_or_empty(addr).held()
                if held_by == turn_id and e.joins
            )

    def turn_owner(self, turn_id: str) -> str:
        """아는 턴(열린 턴, 장부의 줄·줄 선 봉투가 아직 가리키는 끝난 턴)의 소유자 — 모르면 ""."""
        with self.cv:
            return self._owner_of_turn.get(turn_id, "")

    def turn_counts(self, addr: str) -> tuple[int, int, int] | None:
        """``addr`` 의 턴 수 — ``(열린 턴, 열리기를 기다리는 턴, 이제까지 연 턴)`` 을 한 번에 뜬 것. 기다리는 턴은 턴을
        기다리는 소유자의 수다(`waiting_owners`). 이제까지 연 턴은 늘기만 한다 — 열린 턴 수가 같아도 새 턴이 열린 것을
        가른다. 런이 모두 턴인 상자(`use_turns`)가 아니면 None — 직렬에는 턴이 없다."""
        with self.cv:
            waiting = self._waiting_owners(addr)
            if waiting is None:
                return None
            return len(self._open_turns), len(waiting), self._turns_opened

    def waiting_owners(self, addr: str) -> tuple[str, ...] | None:
        """``addr`` 에서 턴을 기다리는 소유자 — 어느 열린 턴에도 가지 않는 깨우는 봉투의 소유자(소유자마다 턴 하나 —
        상한이 차서 기다리는 사람의 말·명령과 무소유 우편), 그 줄의 도착 순서. 런이 모두 턴인 상자가 아니면 None."""
        with self.cv:
            return self._waiting_owners(addr)

    def _waiting_owners(self, addr: str) -> tuple[str, ...] | None:
        """`waiting_owners` 의 몸 — ``cv`` 를 쥔 채로 부른다."""
        if addr not in self._turn_boxes:
            return None
        owners = dict.fromkeys(
            self._owner_of(e)
            for e in self._box_or_empty(addr).arrivals(
                waking_only=True, words=True, where=self._opens_a_turn
            )
        )
        return tuple(owners)

    # ── 기다림 표시 ─────────────────────────────────
    #
    # `wait` 의 받아들임 판정 앞에 세우고(`Mailbox.accept_wait` — 거절이면 내린다), 기다림이 끝날 때 내린다 — 제자리
    # 대기가 돌아올 때(5c-1 부터 `wait` 는 모두 제자리다), 상자가 닫힐 때(`close`), 주인이 사라질 때(`drop_mailbox`). 잠든 채무자 판정
    # (`wake._is_parked`)이 읽는다. 깨우지 않는다(기다리는 이가 이것을 조건으로 보지 않는다).

    def mark_waiting(self, addr: str) -> None:
        with self.cv:
            self._waiting.add(addr)

    def clear_waiting(self, addr: str) -> None:
        with self.cv:
            self._waiting.discard(addr)

    def waiting_addresses(self) -> frozenset[str]:
        """기다림 표시가 선 주소들의 사본 — `AgentRegistry.wake_facts` 가 같은 구간에서 함께 뜬다."""
        with self.cv:
            return frozenset(self._waiting)

    def is_waiting(self, addr: str) -> bool:
        with self.cv:
            return addr in self._waiting

    # ── 질문 ─────────────────────────────────────────

    def ask(
        self,
        qid: str,
        asker: str,
        target: str,
        text: str,
        *,
        meta: Any = None,
        origin_turn: str = "",
    ) -> Row:
        """사람에게 묻는다 — q 줄을 연다. 장부는 메모리 안이다 — 질문은 저장되지 않는다(v10.159.0). ``meta`` 는 부르는
        쪽의 것(물은 때·런)이다 — 해석하지 않고 `open_questions` 의 줄에 그대로 돌려준다. ``origin_turn`` 은 묻는 턴 — 답이
        그 턴 앞으로 간다(`answer`)."""
        with self.cv:
            row = self._book.open_question(
                qid, asker, target, text, meta=meta, origin_turn=origin_turn
            )
            self.cv.notify_all()
            return row

    def answer(
        self, qid: str, answer_env: Envelope, *, how: str = "user_answered"
    ) -> None:
        """사람의 답 — 질문 줄을 닫고 답 봉투를 묻는 쪽에게 배달한다(한 락 구간). ``how`` "user_closed" 는 사람이 답 없이
        닫았다(6b) — 봉투는 그 사실이다. 답은 물은 턴 앞으로 간다(`_with_origin_turn`)."""
        with self.cv:
            row = self._book.get(qid)
            if row is None or row.kind != "q":
                raise RowError(f"{qid}: no open question")
            if answer_env.dst != row.src:
                raise RowError(f"{answer_env.id}: the answer goes to {row.src}")
            answer_env = self._with_origin_turn(answer_env)
            self._ensure_new([answer_env])
            self._book.close(qid, how)
            self._deliver(answer_env)
            self.cv.notify_all()

    def forget_requests_of(
        self, requester: str, run_of: Callable[[str], str]
    ) -> tuple[Row, ...]:
        """요청한 쪽이 사라졌다 — 그가 기다리던 r 줄을 모두 닫는다. **빚으로 적힌 것**(picked)은 회신이 갈 곳이 없는
        갚음(``unsent`` — `pay_unsent` 와 같다)으로, 빚진 쪽의 지금 런(``run_of(빚진 쪽)``) 끝까지 남겨 그 뒤의 `reply` 가
        "가지 못했다" 로 듣게(빚진 쪽의 Open Items 에서는 사라진다). **줄 선 것**(아직 아무 런도 집지 않은 요청)은 빚진
        쪽 상자에서 봉투를 빼고 ``dropped`` — 빚진 쪽은 그것을 본 적이 없다. 집기(`next_run`·`absorb`)와 같은 락
        구간이라 한 요청은 둘 중 하나로만 닫힌다. 닫은 줄(닫기 전 값 — ``state`` 가 갈래)을 돌려준다."""
        with self.cv:
            gone = tuple(
                r for r in self._book.awaited_by(requester) if r.state != "closed"
            )
            for row in gone:
                if row.state == "picked":
                    self._book.close(row.rid, "unsent", in_run=run_of(row.dst))
                else:
                    self._box_or_empty(row.dst).remove(row.rid)
                    self._book.close(row.rid, "dropped")
            if gone:
                self.cv.notify_all()
            return gone

    def forget_questions_of(self, asker: str) -> tuple[str, ...]:
        """묻는 쪽이 사라졌다 — 그 질문 줄을 undeliverable 로 닫는다. 닫은 id 를 돌려준다."""
        with self.cv:
            gone = tuple(r.rid for r in self._book.open_questions() if r.src == asker)
            for qid in gone:
                self._book.close(qid, "undeliverable")
            if gone:
                self.cv.notify_all()
            return gone

    # ── 묻기 (락 안 사본) ────────────────────────────

    def queued(self, addr: str) -> tuple[Envelope, ...]:
        with self.cv:
            return self._box_or_empty(addr).queued()

    def taken(self, addr: str) -> tuple[Envelope, ...]:
        with self.cv:
            return self._box_or_empty(addr).taken()

    def words(self, addr: str) -> tuple[Envelope, ...]:
        with self.cv:
            return self._box_or_empty(addr).words()

    def words_for(self, addr: str, *, origin_turn: str) -> tuple[Envelope, ...]:
        """``addr`` 앞에 줄 선 사람의 말 가운데 ``origin_turn`` 의 런이 받을 것 — 도착 순서. 열린 턴이면 그 소유자의 말
        (`absorb` 와 같은 갈래 — 열린 턴이 아니면 `TurnError`). 턴 없는 런("")은 보통 전부지만, 런이 모두 턴인 상자
        (`use_turns`)에서는 아무것도 받지 않는다 — 그 상자의 말은 모두 어느 소유자의 턴이 받는다(없으면 연다)."""
        with self.cv:
            return self._words_for(addr, origin_turn)

    def use_turns(self, addr: str) -> None:
        """``addr`` 의 런은 모두 턴이다(`turns.TurnRegistry` 가 그 상자를 맡을 때 세운다) — 그 상자의 사람의 말은 턴 없는
        런(그 상자 밖의 런 — 에이전트의 스킬 대기 등)이 받지 않는다(`words_for`)."""
        with self.cv:
            self._turn_boxes.add(addr)

    def mail(self, addr: str) -> tuple[Envelope, ...]:
        with self.cv:
            return self._box_or_empty(addr).mail()

    def arrivals(
        self, addr: str, *, waking_only: bool, words: bool, origin_turn: str = ""
    ) -> tuple[Envelope, ...]:
        """``addr`` 앞에 이미 도착해 줄 선 봉투 — 도착 순서. 깨우는 것만 볼지·사람의 말을 볼지는 부르는 쪽이 정한다
        (`Postbox.arrivals`). 런이 꺼내 든 봉투는 들지 않는다. ``origin_turn`` 을 주면 그 턴이 흡수할 것만(`absorb` 와 같은
        갈래 — 열린 턴이 아니면 `TurnError`)."""
        with self.cv:
            return self._box_or_empty(addr).arrivals(
                waking_only=waking_only,
                words=words,
                where=self._claimed_by(origin_turn),
            )

    def arrived(
        self, addr: str, *, waking_only: bool, words: bool, origin_turn: str = ""
    ) -> int:
        """`arrivals` 의 수."""
        return len(
            self.arrivals(
                addr, waking_only=waking_only, words=words, origin_turn=origin_turn
            )
        )

    def queued_requests_from(self, addr: str, src: str) -> int:
        """``addr`` 앞에 줄 선(아직 시작 안 한) ``src`` 의 요청 수 — 회신·통지·남의 요청은 세지 않는다."""
        with self.cv:
            return sum(
                1
                for e in self._box_or_empty(addr).queued()
                if e.src == src and e.expects_reply
            )

    def owed_by(self, debtor: str, *, origin_turn: str) -> tuple[Row, ...]:
        """``debtor`` 의 ``origin_turn`` 턴이 진 빚(집힌 r 줄) — 연 순서."""
        with self.cv:
            return self._book.owed_by(debtor, held_by=origin_turn)

    def open_questions(self) -> tuple[Row, ...]:
        with self.cv:
            return self._book.open_questions()

    # ── 확인 (6d) ────────────────────────────────────

    def open_confirm(
        self,
        cid: str,
        asker: str,
        text: str,
        *,
        meta: Any = None,
        origin_turn: str,
    ) -> Row:
        """도구 호출 하나가 사람의 확인을 기다린다 — c 줄을 연다. 저장하지 않는다. ``meta`` 는 부르는 쪽의 것이다.
        ``origin_turn`` 은 묻는 턴 — 줄에 적힌다(카드가 어느 턴의 것인가)."""
        with self.cv:
            row = self._book.open_confirm(
                cid, asker, text, meta=meta, origin_turn=origin_turn
            )
            self.cv.notify_all()
            return row

    def close_confirm(self, cid: str, how: str) -> bool:
        """c 줄을 닫는다 — 닫았으면 참, 이미 닫혔거나 c 줄이 아니면 거짓(먼저 닫은 쪽이 이긴다)."""
        with self.cv:
            row = self._book.get(cid)
            if row is None or row.kind != "c":
                return False
            self._book.close(cid, how)
            self.cv.notify_all()
            return True

    def open_confirms(self) -> tuple[Row, ...]:
        with self.cv:
            return self._book.open_confirms()

    def row(self, rid: str) -> Row | None:
        with self.cv:
            return self._book.get(rid)

    def rows(self) -> tuple[Row, ...]:
        with self.cv:
            return self._book.rows()

    # ── 불변식 ───────────────────────────────────────

    def check_consistency(self) -> None:
        """불변식 I1~I7 — 어기면 `ConsistencyError`. 테스트가 부른다(제품 실행에서는 부르지 않는다)."""
        with self.cv:
            problems: list[str] = []
            where: dict[str, list[tuple[str, str, Envelope]]] = {}
            holder: dict[str, str] = {}
            for addr, box in self._boxes.items():
                for env in box.queued():
                    where.setdefault(env.id, []).append((addr, "queued", env))
                for turn, env in box.held():
                    where.setdefault(env.id, []).append((addr, "taken", env))
                    holder[env.id] = turn
            rows = {r.rid: r for r in self._book.rows()}
            for eid, spots in where.items():
                if len(spots) > 1:
                    problems.append(f"I4 {eid} is in {len(spots)} places")
                addr, place, env = spots[0]
                if env.dst != addr:
                    problems.append(
                        f"I4 {eid} sits in {addr}'s box but goes to {env.dst}"
                    )
                if env.closes_by is None:
                    continue
                row = rows.get(eid)
                if row is None:
                    problems.append(f"I1 {eid} ({place}) has no row")
                    continue
                if place == "taken" and row.state == "queued":
                    problems.append(f"I6 {eid} is taken but its row is still queued")
                if place == "taken" and row.held_by != holder[eid]:
                    problems.append(
                        f"I6 {eid} is held by turn {holder[eid]!r} but its row by {row.held_by!r}"
                    )
                if row.state == "closed" and (
                    place != "taken" or row.how not in IN_RUN
                ):
                    problems.append(
                        f"I1 {eid} ({place}) row closed by {row.how} — only a row closed inside "
                        "the run that holds it may outlive its close"
                    )
                if place == "queued" and row.state != "queued":
                    problems.append(f"I2 {eid} is queued but its row is {row.state}")
                if (row.src, row.dst) != (env.src, env.dst):
                    problems.append(f"I7 {eid} row and envelope disagree on src/dst")
            for rid, row in rows.items():
                spots = where.get(rid, [])
                if row.kind in ("q", "c") and spots:
                    problems.append(f"I3 {rid} ({row.kind}) has an envelope")
                if row.state == "queued" and not any(
                    p == "queued" and a == row.dst for a, p, _ in spots
                ):
                    problems.append(
                        f"I2 {rid} is queued but no envelope waits in {row.dst}"
                    )
                if row.state == "closed":
                    if row.how not in CLOSES.get((row.kind, "picked"), frozenset()) | (
                        CLOSES.get((row.kind, "queued"), frozenset())
                    ):
                        problems.append(f"I5 {rid} closed by {row.how}")
                    if row.how in IN_RUN and not row.closed_in_run:
                        problems.append(f"I5 {rid} closed by {row.how} outside a run")
            if problems:
                raise ConsistencyError(problems)

    # ── 안쪽 (cv 를 쥔 채로) ─────────────────────────

    def _box(self, addr: str) -> Postbox:
        box = self._boxes.get(addr)
        if box is None:
            box = self._boxes[addr] = Postbox()
        return box

    def _box_or_empty(self, addr: str) -> Postbox:
        return self._boxes.get(addr) or Postbox()

    @staticmethod
    def _ensure_rowless(env: Envelope) -> None:
        """줄 없는 봉투만 — 줄이 있는 봉투를 꺼내면 그 줄을 닫을 길이 없어진다."""
        if env.closes_by is not None:
            raise RowError(f"{env.id}: has a row — not a rowless envelope")

    @staticmethod
    def _ensure_used(replies: Mapping[str, Envelope], closing: set[str]) -> None:
        """회신마다 이번에 닫는 줄이 있어야 한다 — 쓰이지 않을 회신을 말없이 버리지 않는다."""
        unused = sorted(set(replies) - closing)
        if unused:
            raise RowError(f"replies for rows this call does not close: {unused}")

    def _ensure_new(self, envs: Iterable[Envelope]) -> None:
        """배달할 봉투들을 **바꾸기 전에** 검사한다 — 한 메서드는 전부 하거나 하나도 안 한다."""
        seen: set[str] = set()
        for env in envs:
            if env.id in seen or any(b.holds(env.id) for b in self._boxes.values()):
                raise BoxError(f"{env.id}: already in a box")
            seen.add(env.id)
            if env.closes_by is not None:
                if (env.kind, env.closes_by) not in ROW_KIND:
                    raise RowError(f"no row for a {env.kind}/{env.closes_by} envelope")
                if self._book.get(env.id) is not None:
                    raise RowError(f"{env.id}: a row with this id already exists")

    def _with_origin_turn(self, env: Envelope) -> Envelope:
        """회신·답은 그 요청·질문을 건 턴 앞으로 간다(F6) — 그 줄에 적힌 턴을 머리에 단다. 줄을 닫기 **전에** 부른다(닫힌
        줄은 지워질 수 있다). 회신이 아니거나, 턴이 이미 적혔거나, 줄에 턴이 없으면 그대로 돌려준다 — 줄이 사라진 회신은
        턴이 없다(무소유 — 시스템 턴이 받는다, D2-b)."""
        if env.kind != "reply" or not env.re or env.origin_turn:
            return env
        row = self._book.get(env.re)
        if row is None or not row.origin_turn:
            return env
        return replace(env, origin_turn=row.origin_turn)

    def _owner_of(self, env: Envelope) -> str:
        """봉투를 받을 턴의 소유자 — 사람이 고른 턴(``joins`` — 열려 있다)의 소유자, 아니면 적힌 턴의 소유자(그 턴이
        끝났어도 — 그의 다음 턴이 받는다), 아니면 머리의 ``turn_owner``, 다 없으면(잊은 턴 포함) `SYSTEM`."""
        if env.joins:
            return self._owner_of_turn[env.joins]
        if env.origin_turn:
            return self._owner_of_turn.get(env.origin_turn, SYSTEM)
        return env.turn_owner or SYSTEM

    def _opens_a_turn(self, env: Envelope) -> bool:
        """어느 열린 턴에도 가지 않는가 — 그 소유자에게 열린 턴이 없다."""
        return self._owner_of(env) not in self._open_turns

    def _claimed_by(self, origin_turn: str) -> Callable[[Envelope], bool] | None:
        """열린 턴 ``origin_turn`` 이 흡수할 봉투를 고르는 조건 — 그 소유자의 것. 비면 None(전부). 열린 턴이 아니면
        `TurnError`."""
        if not origin_turn:
            return None
        owner = self._owner_of_turn.get(origin_turn)
        if owner is None or self._open_turns.get(owner) != origin_turn:
            raise TurnError(f"{origin_turn}: not an open turn")
        return lambda env: self._owner_of(env) == owner

    def _words_for(self, addr: str, origin_turn: str) -> tuple[Envelope, ...]:
        """`words_for` 의 몸 — ``cv`` 를 쥔 채로 부른다."""
        words = self._box_or_empty(addr).words()
        if not origin_turn:
            return () if addr in self._turn_boxes else words
        claimed = self._claimed_by(origin_turn)
        return tuple(e for e in words if claimed(e))

    def _deliver(self, env: Envelope) -> None:
        """검사를 마친 봉투를 넣는다(`_ensure_new` 뒤) — 닫는 법이 있으면 줄을 연다."""
        if env.closes_by is not None:
            self._book.open(env)
        self._box(env.dst).put(env)

    def _picked(self, envs: tuple[Envelope, ...], *, held_by: str = "") -> None:
        """꺼낸 봉투들의 줄을 picked 로 — 꺼낸 것이 있을 때만 기다리는 이를 깨운다. 빈손의 꺼내기가 깨우면
        같은 조건변수를 기다리는 다른 한가한 워커가 깨어 다시 빈손으로 깨우고, 그렇게 서로를 영원히 깨운다
        (v10.145.0 1b' 부터 있던 바쁜 회전 — 한가한 에이전트 둘이면 CPU 한 코어)."""
        if not envs:
            return
        for env in envs:
            if env.closes_by is not None:
                self._book.pick(env.id, held_by=held_by)
        self.cv.notify_all()
