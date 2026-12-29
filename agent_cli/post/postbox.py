"""상자 — 주소 하나 앞의 봉투 (시안 §3).

``queued`` 는 도착 순서로 줄 선 봉투, ``taken`` 은 런이 꺼내 들고 있는 봉투(런이 끝나면 빈다). 든 봉투마다 그것을
든 턴이 적힌다(빈 값 = 턴 없는 런) — 한 상자의 런이 여럿(병렬 턴)이어도 런 하나의 끝은 자기가 든 것만 비운다. 락도
조건변수도 없다 — `PostOffice` 의 조건변수 아래서만 불린다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from agent_cli.post.envelope import Envelope, is_human_words


class BoxError(ValueError):
    """위치 전이표에 없는 칸 — 같은 id 의 봉투가 이미 있다 등."""


class Postbox:
    def __init__(self) -> None:
        self._queued: list[Envelope] = []
        #: (든 턴, 봉투) — 꺼낸 순서
        self._taken: list[tuple[str, Envelope]] = []

    # ── 넣기·꺼내기 ─────────────────────────────────

    def put(self, env: Envelope) -> None:
        """줄 끝에 넣는다."""
        if self.holds(env.id):
            raise BoxError(f"{env.id}: already in this box")
        self._queued.append(env)

    def take_next(
        self, *, where: Callable[[Envelope], bool] | None = None, held_by: str = ""
    ) -> Envelope | None:
        """런 하나를 열 봉투 — 첫 **깨우는** 봉투 하나(``where`` 를 주면 그것이 고르는 것 가운데). 나머지는(깨우지 않는
        것도) 줄에 남는다 — 그 런의 첫 흡수가 도착 순서로 읽는다. 없으면 None. 줄 없는 사람의 말(main 앞의 말)은 상자에서
        빼기만 한다(런이 들지 않는다) — 런 끝에 닫을 줄이 없고, 명령이면 런도 열리지 않는다. ``held_by`` 는 그 봉투를 드는
        턴(빈 값 = 턴 없는 런)."""
        first = next(
            (
                i
                for i, e in enumerate(self._queued)
                if e.wakes and (where is None or where(e))
            ),
            None,
        )
        if first is None:
            return None
        env = self._queued[first]
        if is_human_words(env) and env.closes_by is None:
            return self._queued.pop(first)
        return self._move([first], held_by)[0]

    def take_all(
        self, *, where: Callable[[Envelope], bool] | None = None, held_by: str = ""
    ) -> tuple[Envelope, ...]:
        """줄 선 것 전부 — 깨우지 않는 것도, 도착 순서로(턴 경계의 흡수). ``where`` 를 주면 그것이 고르는 것만.
        ``held_by`` 는 그것들을 드는 턴."""
        return self._move(
            (i for i, e in enumerate(self._queued) if where is None or where(e)),
            held_by,
        )

    def remove(self, env_id: str) -> Envelope | None:
        """줄 선 봉투 하나를 id 로 뺀다. 없으면 None."""
        for i, e in enumerate(self._queued):
            if e.id == env_id:
                return self._queued.pop(i)
        return None

    def end_joining(self, turn_id: str) -> None:
        """턴 ``turn_id`` 이 닫혔다 — 그 턴에 보냈으나 아직 줄 선 말은 보낸 사람의 보통 말이 된다(자리는 그대로)."""
        self._queued = [
            replace(e, joins="") if e.joins == turn_id else e for e in self._queued
        ]

    def take_reply(self, rid: str) -> Envelope | None:
        """요청 ``rid`` 에 대한 회신 하나를 상자에서 꺼낸다(런이 들지 않는다 — `@agent` 명령의 답)."""
        for i, e in enumerate(self._queued):
            if e.re == rid:
                return self._queued.pop(i)
        return None

    def remove_all(self) -> tuple[Envelope, ...]:
        """줄 선 것을 모두 상자에서 빼 돌려준다 — 런이 들지 않는다(taken 에 두지 않음)."""
        out, self._queued = tuple(self._queued), []
        return out

    def finish_run(self, held_by: str = "") -> tuple[Envelope, ...]:
        """``held_by`` 턴의 런이 끝났다 — 그 런이 들고 있던 봉투를 비우고 돌려준다(다른 턴이 든 것은 그대로)."""
        out = tuple(e for t, e in self._taken if t == held_by)
        self._taken = [(t, e) for t, e in self._taken if t != held_by]
        return out

    # ── 묻기 ────────────────────────────────────────

    def queued(self) -> tuple[Envelope, ...]:
        return tuple(self._queued)

    def taken(self) -> tuple[Envelope, ...]:
        return tuple(e for _, e in self._taken)

    def held(self) -> tuple[tuple[str, Envelope], ...]:
        """든 봉투와 그것을 든 턴 ``(턴, 봉투)`` — 꺼낸 순서."""
        return tuple(self._taken)

    def holds(self, env_id: str) -> bool:
        return any(e.id == env_id for e in self._queued) or any(
            e.id == env_id for _, e in self._taken
        )

    def arrivals(
        self,
        *,
        waking_only: bool,
        words: bool,
        where: Callable[[Envelope], bool] | None = None,
    ) -> tuple[Envelope, ...]:
        """줄 선 봉투 — 도착 순서. ``waking_only`` 면 깨우는 것만, ``words`` 가 거짓이면 사람의 말은 뺀다, ``where`` 를
        주면 그것이 고르는 것만."""
        return tuple(
            e
            for e in self._queued
            if (e.wakes or not waking_only)
            and (words or not is_human_words(e))
            and (where is None or where(e))
        )

    def count(
        self,
        *,
        waking_only: bool,
        words: bool,
        where: Callable[[Envelope], bool] | None = None,
    ) -> int:
        """`arrivals` 의 수."""
        return len(self.arrivals(waking_only=waking_only, words=words, where=where))

    def words(self) -> tuple[Envelope, ...]:
        """줄 선 사람의 말 — 도착 순서."""
        return tuple(e for e in self._queued if is_human_words(e))

    def mail(self) -> tuple[Envelope, ...]:
        """줄 선 것 가운데 사람의 말이 아닌 것 — 도착 순서."""
        return tuple(e for e in self._queued if not is_human_words(e))

    # ── 안쪽 ────────────────────────────────────────

    def _move(self, indexes, held_by: str) -> tuple[Envelope, ...]:
        idx = list(indexes)
        moved = tuple(self._queued[i] for i in idx)
        for i in sorted(idx, reverse=True):
            del self._queued[i]
        self._taken.extend((held_by, e) for e in moved)
        return moved
