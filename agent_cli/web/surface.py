"""``agent-cli web`` 의 펌프 표면 (``pump.PumpSurface``, docs/pump/DESIGN.md).

run 과 다른 것만 여기 있다: 전송 버튼 상태(``worker_idle/busy``), 말풍선 에코, Stop 버튼의 중단 핸들(``server.set_stop_handle``), 웹 전용 슬래시
명령(``/help``·``/sh``·``/compact``)이 공용 디스패치보다 먼저, 런 예외는
화면에 알리고 계속(워커가 죽으면 큐만 쌓인다), 결과 파일은 없다(화면이 결과). 병렬 턴은 턴마다 렌더러 스코프 하나
(``kind="turn"`` — 그 턴의 말풍선·런이 카드 하나에 든다)이고, 턴의 시작에 그 턴을 서버의 턴 목록과 턴 하나의 정지에
건다(``server.add_turn`` — ``/api/turns``·``/api/turn/{id}/stop``, F8).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from agent_cli.constants import work_owner
from agent_cli.providers.capabilities import binding_sees_kind
from agent_cli.turns import SYSTEM, Turn

#: 매체 딸린 메시지가 그 종류를 못 보는 모델에 갈 때의 알림 — 종류마다 (그림 v10.60.0, 영상 5단계). run 은
#: 부트 검사로 즉시 끝내지만 웹은 런을 열어야 다음 메시지를 받는다.
NOT_SEEN_NOTICES = {
    "image": (
        "this model cannot view images — the attachment reaches it as a "
        "placeholder line only"
    ),
    "video": (
        "this model takes no video input — the attachment reaches it as a "
        "placeholder line only"
    ),
}


class WebSurface:
    graceful_interrupt = True  # Stop 버튼 = 턴 경계의 우아한 중단

    def __init__(self, *, renderer, server, ctx, binding, dispatch: Callable):
        self._renderer = renderer
        self._server = server
        self._ctx = ctx
        self._binding = binding  # 런 시작 알림의 능력 조회 (세션의 ModelBinding)
        self._dispatch = dispatch  # (text, stop_event, item, origin_turn) -> bool
        # Stop 버튼이 세울 중단 핸들 — 직렬이면 그 런의 것, 병렬 턴이면 방의 것(모든 턴이 본다). 종전엔
        # 반복마다 클로저가 잡았다(``noqa: B023``).
        self._stop: threading.Event | None = None
        #: 열린 턴 id → 그 턴을 시작한 시각(monotonic) — 턴 카드의 끝에 걸린 시간을 적는다
        self._turn_started: dict[str, float] = {}

    def idle(self) -> None:
        # 프런트에 "다음 메시지 대기" — ``_latest_worker_state`` 로 가서
        # 새로 연 클라이언트도 스냅샷 재생으로 같은 전송 버튼 상태에 선다.
        self._renderer.worker_idle()

    def busy(self) -> None:
        # 다음 dequeue 까지 바쁨 — 그 사이의 확인 대화 대기도 포함.
        self._renderer.worker_busy()

    def echo(self, item: dict) -> None:
        # 메일이 연 런은 부르지 않는다 (v10.51.0) — 그 런의 관찰 줄이 메일이고, 바빴다면 메일은 입력창 위
        # 대기열에 서 있다가 주입됐다.
        # 말풍선이 레코드보다 먼저다 — 병렬 턴이면 그 턴의 다음 레코드가 묶는다(`ContextManager.card_ordinal`)
        hidx = self._ctx.card_ordinal() if self._ctx is not None else None
        text = item.get("text") or ""
        nickname = item.get("nickname") or ""
        self._renderer.push_user_message(
            f"[{nickname}]: {text}",
            author=nickname,
            hidx=hidx,
            media=item.get("media") or None,  # v10.60.0 말풍선 아래 썸네일
        )

    def turn_began(self, turn: Turn, opened: dict, stop: threading.Event) -> None:
        # 그 턴을 턴 목록과 턴 하나의 정지에 건다 — 스코프를 열기 앞에(화면이 그 턴 id 를 알게 되는 것이 스코프다).
        # 그 턴의 스레드의 출력을 카드 하나에 — 제목은 "main · <턴> · <소유자>: <말의 첫 줄>"(우편이 연 턴은 "mail").
        # 확인 트레이도 이 이름표로 그 턴을 부른다(`WebRenderer.open_confirms`).
        item = opened.get("message")
        text = str((item or {}).get("text") or "").strip()
        self._server.add_turn(
            turn, opened_by=str(item.get("id") or "") if item else "mail", stop=stop
        )
        self._turn_started[turn.id] = time.monotonic()
        self._renderer.begin_scope(
            task_id=turn.id,
            kind="turn",
            label=text.splitlines()[0][:80] if text else "mail",
            agent=f"main · {turn.id} · {self._person_label(turn.owner, item)}",
            lane=self._renderer.lane_of(turn.owner),
        )

    def turn_ended(self, turn: Turn) -> None:
        # 턴 목록·턴 하나의 정지에서 먼저 뺀다 — 스코프의 끝(화면이 턴이 닫힌 것을 아는 것)보다 앞에
        stopped_by = self._server.remove_turn(turn.id)
        started = self._turn_started.pop(turn.id, None)
        self._renderer.end_scope(
            task_id=turn.id,
            kind="turn",
            duration_s=time.monotonic() - started if started is not None else 0.0,
            stopped_by=stopped_by,
        )
        # 닫힌 턴의 장부에서 그 런이 닫은 것이 📋 띠에서 빠진다 — 띠의 주인은 그 턴 런의 일 주인(사람)이고, 회신
        # 기다림은 남는다(`WebRenderer.close_open_items`). 그 턴의 🔁·⏳ 띠도 거둔다.
        self._renderer.close_open_items(work_owner(turn.id, turn.owner))
        self._renderer.turn_closed(turn.id)

    def person_name(self, owner: str) -> str:
        # 화면의 이름표(`person_label`)가 아니라 대화에 적히는 별명 — 이름 없이 id 로만 아는 사람은 이름이 없다
        name = self._renderer.hub.person_name(owner)
        return "" if name == "?" else name

    def _person_label(self, owner: str, item: dict | None) -> str:
        """턴 소유자의 이름표 — 시스템 턴은 ``⚙ system``(이름이 "system" 인 사람과 가른다), 사람이면 그 이름
        (`WebRenderer.person_label` — 뷰어면 그 브라우저의 이름: 말을 보낸 탭이 아니라 사람의 것). 그 사람을 더는
        모르면(끊긴 옛 접속) 그 말에 적힌 별명."""
        if owner == SYSTEM:
            return "⚙ system"
        label = self._renderer.person_label(owner)
        if label == "?":
            label = str((item or {}).get("nickname") or "") or label
        return label

    def bind_stop(self, event: threading.Event | None) -> None:
        self._stop = event
        self._server.set_stop_handle(event)

    def bound_stop(self) -> threading.Event | None:
        """지금 건 중단 핸들(없으면 None) — 읽기만 한다."""
        return self._stop

    def route(
        self,
        text: str,
        *,
        item: dict | None = None,
        stop: threading.Event | None,
        origin_turn: str,
    ) -> bool:
        from agent_cli.command_table import IMAGES_NOT_TAKEN, command_takes_images
        from agent_cli.web.slash import WebDispatchOutput, handle_slash_command

        handled = handle_slash_command(
            text, self._renderer, ctx=self._ctx
        ) or self._dispatch(text, stop, item, origin_turn)
        if handled and (item or {}).get("media") and not command_takes_images(text):
            WebDispatchOutput(self._renderer).agent_dispatch_result(
                IMAGES_NOT_TAKEN, False
            )
        return handled

    def run_starting(self, start) -> None:
        # 못 보는 모델에 매체가 왔다: 런은 연다(자리표시 줄로 가고 공급자가 사유를 적는다) — 다만 화면에
        # 종류마다 한 줄 알린다. 그림 프로브 결과는 기억되므로 다음 `/api/media/support` 부터 그림 첨부가 막힌다.
        kinds = dict.fromkeys(
            str(r.get("mime", "")).split("/", 1)[0] for r in start.media or []
        )
        for kind in kinds:
            if kind in NOT_SEEN_NOTICES and not binding_sees_kind(self._binding, kind):
                self._renderer.status("error", NOT_SEEN_NOTICES[kind])

    def run_ended(self, result) -> None:
        # 화면이 결과다 — 병렬 턴이면 정지로 끊겼는지만 턴의 카드에 적는다
        self._renderer.turn_work_ended(cut=result.stopped)

    def run_failed(self, exc: Exception) -> bool:
        # 프런트가 보게 밀어 넣고 워커는 다음 메시지를 계속 받는다.
        self._renderer.error(f"Worker error: {exc}", 0)
        return True
