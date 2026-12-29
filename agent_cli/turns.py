"""턴 장부 — 한 상자(main)의 병렬 턴을 열고 닫고 보여 준다 (docs/parallel-turns/PORT_DESIGN.md F7, D1·D2·D2-b).

턴의 칸(열린 턴과 그 소유자, 봉투가 어느 턴에 가는가)은 창구(`PostOffice`)가 우편과 한 락 아래 든다 — 턴을 여는 판정과
봉투를 꺼내는 일이 한 구간이어야 한 봉투로 두 턴이 열리지 않고, 턴이 닫히는 순간 그 소유자에게 가던 봉투가 갈 곳을 잃지
않는다. 여기는 그 위에 id 와 상한을 얹는다: id 는 장부 항목과 같은 공유 카운터의 ``t-N``(D1 — `item_ids`), 동시에 열린
턴은 ``max_concurrent`` 까지(시스템 턴도 센다 — D2-b).

누가 턴을 여나: 어느 열린 턴에도 가지 않는 깨우는 봉투 하나(도착 순서) — 사람의 말이면 그 사람의 턴, 무소유 우편이면
시스템 턴(`SYSTEM`). 같은 사람의 다음 말과 그의 턴 앞으로 온 회신은 그 턴이 경계에서 흡수한다(D2 — 사람마다 열린 턴은
하나라 따로 게이트가 없다). 다른 사람이 그 턴에 보낸 말도 그렇다(F13 — ``Envelope.joins``). 소유자 판정은 `PostOffice` 머리말. 부르는 쪽이 `open_next` 로 턴과 그 봉투를 받아 런을 돌리고,
런이 끝나면 `close` 한다.

재개: 턴은 저장하지 않는다 — 새 파일이 없다. 턴 id 는 그 턴이 남긴 기록의 ``origin_turn`` 에만 남고, 재개가 거기서 공유
카운터를 잇는다(`item_ids.observe_records`). 기록을 남기지 않은 턴(런이 시작하지 못한 턴)의 번호는 어디에도 없으므로
재개 뒤 다시 나올 수 있다 — 그 번호를 가리키는 것도 남지 않았으니 겹쳐 보이는 곳이 없다(라우팅한 명령의 ``u-N`` 과 같은
규칙). 장부는 재개할 때 비어 있다 — 열린 턴이 없다.
"""

from __future__ import annotations

from agent_cli import item_ids
from agent_cli.post.office import SYSTEM, PostOffice, Turn

# 턴을 쓰는 쪽(펌프·웹 화면)은 턴과 시스템 턴의 소유자를 여기서 받는다 — 우편(`agent_cli.post`)을 직접 쓰지 않는다
__all__ = ["SYSTEM", "Turn", "TurnRegistry"]


class TurnRegistry:
    """``addr`` 상자의 턴 장부 — 열기(`open_next`)·닫기(`close`)·목록(`open_turns`). 만들면 그 상자의 런은 모두 턴이다
    (`PostOffice.use_turns`)."""

    def __init__(self, post: PostOffice, addr: str, *, max_concurrent: int) -> None:
        if max_concurrent < 1:
            raise ValueError(f"max_concurrent must be at least 1, got {max_concurrent}")
        self._post = post
        self._addr = addr
        self.max_concurrent = max_concurrent
        post.use_turns(addr)

    def open_next(self, *, timeout: float | None):
        """다음 턴을 연다 — ``(Turn, 봉투)``: 어느 열린 턴에도 가지 않는 첫 깨우는 봉투와 그 소유자에게 연 턴(id 는
        ``t-N``). 열린 턴이 상한이면 하나가 닫힐 때까지 기다린다. 상자가 닫혔으면 `CLOSED`, ``timeout`` 이 지나면 None
        (`PostOffice.next_turn`)."""
        return self._post.next_turn(
            self._addr,
            timeout=timeout,
            limit=self.max_concurrent,
            new_id=lambda: item_ids.next_id(item_ids.TURN),
        )

    def close(self, turn_id: str) -> None:
        """턴을 닫는다 — 런이 끝났다. 그 소유자에게 가던 줄 선 봉투는 그의 다음 턴을 연다(`PostOffice.close_turn`)."""
        self._post.close_turn(turn_id)

    def open_turns(self) -> tuple[Turn, ...]:
        """열린 턴 — 연 순서."""
        return self._post.turns()
