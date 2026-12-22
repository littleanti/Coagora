"""동시성 계측 — ``--concurrency-metrics`` 가 켜면 ``<session>/concurrency.jsonl`` 에 사건 한 줄씩 (기본 off).

락 대기와 점유, 요청 하나가 기다린 시간을 숫자로 보려는 기록이다. 쓰는 사건 — 부수효과
락의 ``lock``(요청 하나가 끝나면 한 줄, :mod:`agent_cli.tools.effect_lock`), ``stale_write``(남이 바꾼 파일 위의
``write_file`` 을 거절할 때 한 줄 — ``owner``·``tool``·``reason``, :mod:`agent_cli.tools.write_file`), ``room``(세션 배선이
끝나면 한 줄 — 그 방의 계약·락 범위·모델 능력), ``turn``(main 앞 사람의 말 하나가 지나는 단계마다 한 줄 — 아래). ``turns.jsonl``(``TurnRecorder``)과
``agent-cli stats`` 와는 다른 파일이다 — 그 기록의 계약을 건드리지 않는다. 모델 호출마다의 토큰(캐시 적중 포함)은
이미 ``turns.jsonl`` 의 줄마다 있으므로 여기에 다시 쓰지 않는다.

프로세스 전역이다 — 기록하는 자리(도구 스레드의 관문)가 세션 객체를 모른다. 프로세스 하나 = 세션 하나라서 부수효과 락의
범위와 같은 이유다. 꺼져 있으면 :func:`emit` 은 한 번 보고 돌아가고 파일을 만들지 않는다.

줄마다 ``event``·``timestamp``(ISO-8601 UTC — 다른 기록과 맞춰 볼 때)·``mono_ms``(:func:`now_ms` — 구간 계산용,
같은 프로세스의 스레드끼리 비교할 수 있다)가 붙는다. 프롬프트·응답 본문·도구 인자·경로는 싣지 않는다 — 구조 필드만.
여러 스레드의 줄이 섞이거나 사라지지 않는 것은 :func:`agent_cli.fsio.append_line` 이 지킨다(같은 파일로의 덧붙이기를
프로세스 안에서 차례로 — ``O_APPEND`` 의 한 번 쓰기가 원자적이지 않은 WSL 의 ``/mnt/<드라이브>``·Windows 때문에). 줄을
만드는 일은 그 밖이고, 꺼져 있으면 덧붙이기를 부르지 않는다. 기록 실패(쓰기 오류, 직렬화·인코딩할 수 없는 필드)는
삼킨다: 계측은 관측이지 참여가 아니다 — 계측 때문에 런이 죽으면 안 된다.

``turn`` 줄: ``phase`` 와 그 말의 번호 ``request``(``u-N``), 병렬 턴이면 ``turn``(``t-N``), 보낸 접속·사람의 id ``conn``·
``person``(있을 때만 — 별명은 싣지 않는다). 단계는 이렇다.

- ``enqueue`` — main 상자에 넣는 때. 명령이면 ``command: true``.
- ``dispatch`` — 런이 상자에서 꺼낸 때. ``joined`` 는 도는 런의 턴 경계가 흡수했는가(거짓이면 그 말이 런·턴을 열었다).
  명령은 여기까지다.
- ``first_token`` — 그 말이 입력에 든 첫 모델 호출이 만든 첫 토큰(``kind``: ``text``·``thinking``·``tool_call``). 합류한
  말의 것은 합류한 **뒤**의 첫 호출의 것이다 — 합류하기 전의 호출은 그 말을 보지 못했다.
- ``complete`` — 그 말의 번호를 ``answers`` 에 든 `complete` 의 답이 나간 때. 여러 말을 한 답이 갚으면 저마다 한 줄이다.
- ``ended`` — 답이 나가지 않고 끝났다: ``reason`` 은 ``stopped``·``failed``·``session_end``·``unanswered``(런은 성공으로
  끝났는데 그 번호를 든 답이 없다)·``crashed``·``withdrawn``(줄에서 취소). 끝난 것이 답은 아니므로 ``complete`` 로 적지 않는다.
- ``reject`` — 거절 계약의 방이 바빠 받지 않은 때. 번호가 없다(말이 되지 않았다).

``mono_ms`` 는 그 단계의 때다 — 줄은 그 뒤에, 락 밖에서 쓰므로 파일의 줄 순서는 단계의 순서와 다를 수 있다. 말마다의
칸(:data:`_requests`)은 켜졌을 때만 있고 그 말이 끝나면(``complete``·``ended``·명령의 ``dispatch``) 지운다. 때와 번호는 한
프로세스 안에서만 견준다: 재개한 방은 같은 파일에 잇고 ``room`` 줄로 시작한다 — 기록을 남기지 않은 턴·말의 번호는 다시 나올 수
있다(`turns` 머리말).
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agent_cli.fsio import append_line

#: 세션 폴더 안의 파일 이름
FILE_NAME = "concurrency.jsonl"

_path: Path | None = None


@dataclass
class _Request:
    """main 앞 사람의 말 하나 — 뒤 단계의 줄이 함께 싣는 것(보낸 접속·사람)과 첫 토큰을 이미 적었는가."""

    who: dict[str, str]
    first_token: bool = False


#: 아직 끝나지 않은 main 앞의 말(``u-N``) — 여기 없는 번호(에이전트 창에 친 말 등)는 단계를 적지 않는다. 한 말은 한 번에 한 스레드(넣는 쪽 → 그것을 든 런)만 만진다
_requests: dict[str, _Request] = {}


def enable(session_dir: Path | str) -> None:
    """``<session_dir>/concurrency.jsonl`` 에 기록을 시작한다 — CLI 가 세션 폴더를 안 뒤에 한 번 부른다."""
    global _path
    _path = Path(session_dir) / FILE_NAME


def disable() -> None:
    """기록을 멈춘다 — 테스트 격리용."""
    global _path
    _path = None
    _requests.clear()


def is_enabled() -> bool:
    return _path is not None


def now_ms() -> float:
    """계측의 시계 — 단조 밀리초. 구간을 재는 쪽(부수효과 락)도 이것을 부른다(테스트가 바꿔 끼우는 자리 하나)."""
    return time.monotonic() * 1000.0


def emit(event: str, **fields) -> None:
    """사건 한 줄을 덧붙인다. 꺼져 있으면 아무것도 하지 않는다. 기록 실패는 삼킨다 — 쓰기 오류(``OSError``),
    JSON 으로 만들 수 없는 필드(``TypeError``·``ValueError``), 파일 인코딩으로 쓸 수 없는 글자(``UnicodeEncodeError``)."""
    path = _path
    if path is None:
        return
    row = {
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mono_ms": round(now_ms(), 3),
        **fields,
    }
    try:
        append_line(path, json.dumps(row, ensure_ascii=False))
    except (OSError, TypeError, ValueError):
        pass


# ── ``turn`` 줄 — main 앞 사람의 말의 단계 (머리말) ─────────────────


def _who(conn: str | None, person: str) -> dict[str, str]:
    return {k: v for k, v in (("conn", conn), ("person", person)) if v}


def _turn_row(
    phase: str, rid: str, who: dict[str, str], turn: str, at: float, **more
) -> None:
    emit(
        "turn",
        mono_ms=round(at, 3),
        phase=phase,
        request=rid,
        **({"turn": turn} if turn else {}),
        **who,
        **more,
    )


def request_arriving(rid: str, *, conn: str | None, person: str) -> float | None:
    """말 하나를 상자에 넣기 직전 — 칸을 만들고 그때를 돌려준다(꺼져 있으면 ``None``). 칸이 먼저 있어야 넣자마자 꺼내는
    펌프가 그것을 본다. 줄은 넣은 뒤 :func:`request_queued` 가 쓴다."""
    if _path is None:
        return None
    _requests[rid] = _Request(_who(conn, person))
    return now_ms()


def request_queued(
    rid: str, at: float, *, conn: str | None, person: str, command: bool
) -> None:
    """``enqueue`` — ``at`` 은 :func:`request_arriving` 이 돌려준 때."""
    more = {"command": True} if command else {}
    _turn_row("enqueue", rid, _who(conn, person), "", at, **more)


def request_refused(*, conn: str | None, person: str) -> None:
    """``reject`` — 바쁜 방이 말을 받지 않았다."""
    if _path is None:
        return
    emit("turn", phase="reject", **_who(conn, person))


def request_dispatched(rid: str, *, turn: str, joined: bool, command: bool) -> None:
    """``dispatch`` — 런이 그 말을 꺼냈다. 명령은 모델의 일이 아니라 여기서 끝난다."""
    if _path is None:
        return
    at = now_ms()
    req = _requests.pop(rid, None) if command else _requests.get(rid)
    if req is not None:
        _turn_row("dispatch", rid, req.who, turn, at, joined=joined)


def awaiting_first_token(rids: Iterable[str]) -> tuple[str, ...]:
    """``rids`` 가운데 첫 토큰을 아직 적지 않은 말 — 모델 호출마다 한 번 묻는다. 꺼져 있으면 비었다."""
    if _path is None:
        return ()
    return tuple(r for r in rids if r in _requests and not _requests[r].first_token)


def first_token(rids: Iterable[str], *, turn: str, kind: str) -> None:
    """``first_token`` — ``rids`` 가 입력에 든 호출의 첫 토큰이 왔다."""
    at = now_ms()
    for rid in rids:
        req = _requests.get(rid)
        if req is not None:
            req.first_token = True
            _turn_row("first_token", rid, req.who, turn, at, kind=kind)


def requests_completed(rids: Iterable[str], *, turn: str) -> None:
    """``complete`` — ``rids`` 를 든 답이 나갔다."""
    _close(rids, "complete", turn)


def requests_ended(rids: Iterable[str], *, turn: str, reason: str) -> None:
    """``ended`` — 이미 ``complete`` 로 끝난 말은 칸이 없어 적지 않는다."""
    _close(rids, "ended", turn, reason=reason)


def _close(rids: Iterable[str], phase: str, turn: str, **more) -> None:
    if _path is None:
        return
    at = now_ms()
    for rid in rids:
        req = _requests.pop(rid, None)
        if req is not None:
            _turn_row(phase, rid, req.who, turn, at, **more)
