"""루프의 공유 상태 `LoopConfig`·`LoopState` (docs/ARCHITECTURE.md §5.1)."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from agent_cli.constants import run_owner
from agent_cli.loop.ledger import Ledger

if TYPE_CHECKING:
    from agent_cli.loop.kind import LoopKind

# Loop-control sentinels: distinct from None (failure) and str (answer).
# 모듈 상수 (C1 PR-3) — AgentLoop._execute_turn 과 TurnDispatcher 가 공유.
_CONTINUE = object()  # keep looping
_NOT_HANDLED = object()  # dispatch 헬퍼: 이 분기가 처리 안 함 → 폴스루
_RETRY = object()  # overflow retry


@dataclass(frozen=True)
class LoopConfig:
    """AgentLoop 이 런 시작 때 **계산한 것**의 자리 (v10.133.0) — 종류(`LoopKind`)가 든 값은
    여기 복사하지 않는다. 읽는 쪽은 종류에서 직접 읽는다: 설정은 ``cfg.kind.depth``, 포트는
    ``cfg.kind.ports.hook_runner`` 처럼 **종전과 같은 출처**에서.

    남은 셋은 런 시작 때의 환경(깊이·스냅샷·브라우저·스킬·모델의 비전 능력)으로 한 번 계산한
    결과다. 종류는 세션 수명(main)이라 거기 둘 수 없고, 읽을 때마다 다시 계산하면 한 턴 안에서
    프롬프트·함수 스키마(`llm.py`)와 "없는 도구" 판정(`dispatch.py`)이 다른 목록을 볼 수 있다.
    frozen 이므로 협력자/스레드 간 공유 안전(컨테이너의 내용 불변은 관례 — ``__init__`` 확정 후
    아무도 mutate 하지 않는다).

    C1(Option 3, PR-1)의 협력 객체(SystemPromptSvc/ToolBridge/LLMCaller/TurnDispatcher)가 이
    객체를 읽기 전용으로 주입받는다.
    """

    #: 이 루프의 종류 (`loop.kind.LoopKind`, v10.88.0) — 정체·설정·포트를 든다. 엔진이 묻는
    #: 것(`wait` 정책, 턴 경계 흡수, 프롬프트 윤곽, 꼬리 로스터, 렌더 여부)도 여기에.
    kind: LoopKind
    #: 게이트(깊이·자원·짝 탑재·지연)를 거친 도구 목록 — 프롬프트·스키마·디스패치가 같은 것을 본다.
    tools_list: list
    #: 들어온 스택 + 자기 이름 (재귀 방지).
    skill_stack: list
    agent_stack: list
    #: 이 런이 속한 턴(``t-N``, docs/parallel-turns/PORT_DESIGN.md F6 — `Start.origin_turn` 에서). 비면 턴 없이 돈다(직렬):
    #: 레코드에 ``origin_turn`` 키를 쓰지 않고, 보내는 요청에도 싣지 않는다. 있으면 이 런의 기록(`ContextManager.turn_scope`)과
    #: 이 런이 보내는 요청(`Caller.origin_turn` → 회신이 이 턴 앞으로)과 이 런이 여는 스킬 런이 이 턴을 든다.
    origin_turn: str = ""
    #: 그 턴의 사람의 이름(모르면 "") — None 은 사람이 없는 턴(시스템 턴)이거나 턴 없는 런 (`Start.turn_person`)
    turn_person: str | None = None

    @property
    def run_owner(self) -> str:
        """이 런의 소유자(`constants.run_owner`) — 이 런이 띄운 작업·모니터, 이 런이 여는 확인, 계측 줄, `wait` 의
        깨울 것이 이 이름으로 묶인다. main 의 턴에 속한 런(스킬 런도 — 포트의 주인이 호출자다)은 그 턴, 그 밖은 포트의
        주인(``kind.ports.owner``)."""
        return run_owner(self.kind.ports.owner, self.origin_turn)

    @property
    def work_owner(self) -> str:
        """이 런이 띄우는 하니스 일(잡·모니터)의 주인(`constants.work_owner`) — 턴보다 오래 사는 일이라 main 의 턴이면 그
        턴의 소유자(사람)의 것, 그 밖은 `run_owner` 와 같다. 이 런의 꼬리의 잡·StaleGuard 의 "도는 일" 도 이 주인의 것을
        본다. 턴은 런이 도는 동안 열려 있어 창구가 안다(`Mailbox.work_owner`). 메일함의 주소가 아니라 이 런의 소유자에서
        구한다 — 스킬 런의 메일함은 그 스킬의 주소지만 일은 호출자의 것이다."""
        return self.kind.ports.mailbox.work_owner(self.run_owner)

    # ── 바인딩을 읽는 속성 — 저장하지 않는다 ──
    # 세션의 모델 바인딩(v10.43.0, providers/binding)은 종류의 것이다. 값을 복사해 두지 않으므로
    # `binding.switch()` 가 바꾼 모델은 다음 LLM 호출부터 실린다.
    @property
    def target(self):
        """지금 쓰는 `ModelTarget` — LLM 호출은 이것을 한 번 읽어 서버·모델·능력을 함께 쓴다."""
        b = self.kind.binding
        return b.target if b is not None else None

    @property
    def model(self) -> str:
        b = self.kind.binding
        return b.model if b is not None else ""

    @property
    def capabilities(self):
        b = self.kind.binding
        return b.capabilities if b is not None else None

    @property
    def dialect(self):
        b = self.kind.binding
        return b.dialect if b is not None else None

    @property
    def provider_name(self) -> str:
        b = self.kind.binding
        return b.provider_name if b is not None else "openai"


@dataclass
class LoopState:
    """AgentLoop 의 per-run 가변 공유 상태 — 실측상 여러 클러스터가 함께
    읽고 쓰는 필드는 정확히 이 6종(+query 정체성 2종)뿐이다.

    C1(Option 3, PR-1): 협력 객체들이 이 단일 인스턴스를 참조 공유한다 —
    "무엇이 진짜 공유 상태인가"를 타입으로 못박아, 이후 추가되는 상태가
    아무 데나 ``self.X`` 로 스며드는 것을 막는다. 여기 없는 가변 필드는
    한 클러스터의 전유물이며 그 소유 객체(PR-2/3)로 이동한다.
    """

    query: str = ""
    query_author: str | None = None
    messages: list = field(default_factory=list)
    turn: int = 0
    #: 지금 구간(깨어 있는 토막)이 시작한 턴 — 런이 시작할 때 0, 제자리 `wait` 에서 깰 때마다 그때의 ``turn``
    #: (`TurnDispatcher._begin_segment`, 5c-1). 턴 상한·꼬리의 턴 줄은 ``turn - segment_turn0`` 을 센다.
    segment_turn0: int = 0
    task_log: list = field(default_factory=list)
    #: 이 런의 열린 항목 장부 — 사용자 요청·되묻기·독촉·빚 카운터 (P1, v10.54.0,
    #: `loop/ledger.py`). 종전엔 필드 넷(`run_requests`·`answers_prompted`·
    #: `requests_nagged`·`debt_nags`)이 여기 흩어져 있었다.
    ledger: Ledger = field(default_factory=Ledger)
    interrupted: bool = False
    stop_event: threading.Event = field(default_factory=threading.Event)
    #: 런을 멈춘 사람의 결정에 붙는 사실 한 줄 (v10.120.0) — 디스패처(StaleGuard 의 Stop)가
    #: 쓰고 엔진의 `_on_interrupt` 가 결과와 화면에 싣는다. 보통 Stop 은 빈 값.
    stop_note: str = ""
