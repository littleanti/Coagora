"""먼저 한 답 (`web --early-answers`, docs/parallel-turns/PORT_DESIGN.md F14) — 켜고 끄는 자리.

켜져 있으면(기본) 사람의 요청이 둘 이상 열린 런에서 답이 선 요청에 먼저 답한다: 꼬리의 ``## Open Items`` 와 `complete` 의
설명이 그렇게 말하고(`loop.ledger`·`tools.virtual`), 그 답은 끝내려던 것으로 세지 않는다(`loop.dispatch`). 끄면 세 곳 모두
이 기능이 없던 때와 같다 — 둘을 견주는 측정을 위한 것이다.

프로세스 전역이다 — 도구의 설명은 모든 루프(main·에이전트·스킬)가 나눠 쓰고, 프로세스 하나 = 방 하나다(부수효과 락의
범위와 같은 이유). 시작할 때 한 번 정한다."""

from __future__ import annotations

_on = True


def set_enabled(on: bool) -> None:
    global _on
    _on = on


def enabled() -> bool:
    return _on
