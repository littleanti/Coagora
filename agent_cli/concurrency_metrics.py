"""동시성 계측 — ``--concurrency-metrics`` 가 켜면 ``<session>/concurrency.jsonl`` 에 사건 한 줄씩 (기본 off).

락 대기와 점유를 숫자로 보려는 기록이다(``--lock-scope`` 의 기본값을 정할 자료). 지금 쓰는 사건은 둘이다 — 부수효과
락의 ``lock``(요청 하나가 끝나면 한 줄, :mod:`agent_cli.tools.effect_lock`)과 ``stale_write``(남이 바꾼 파일 위의
``write_file`` 을 거절할 때 한 줄 — ``owner``·``tool``·``reason``, :mod:`agent_cli.tools.write_file`). ``turns.jsonl``(``TurnRecorder``)과
``agent-cli stats`` 와는 다른 파일이다 — 그 기록의 계약을 건드리지 않는다. 모델 호출마다의 토큰(캐시 적중 포함)은
이미 ``turns.jsonl`` 의 줄마다 있으므로 여기에 다시 쓰지 않는다.

프로세스 전역이다 — 기록하는 자리(도구 스레드의 관문)가 세션 객체를 모른다. 프로세스 하나 = 세션 하나라서 부수효과 락의
범위와 같은 이유다. 꺼져 있으면 :func:`emit` 은 한 번 보고 돌아가고 파일을 만들지 않는다.

줄마다 ``event``·``timestamp``(ISO-8601 UTC — 다른 기록과 맞춰 볼 때)·``mono_ms``(:func:`now_ms` — 구간 계산용,
같은 프로세스의 스레드끼리 비교할 수 있다)가 붙는다. 프롬프트·응답 본문·도구 인자·경로는 싣지 않는다 — 구조 필드만.
덧붙이기는 모듈 락 하나로 차례로 한다 — ``O_APPEND`` 의 한 번 쓰기가 원자적이지 않은 파일시스템(WSL 의
``/mnt/<드라이브>``, Windows)에서 여러 스레드의 줄이 섞이거나 사라지지 않게. 줄을 만드는 일은 락 밖이고, 꺼져 있으면
락을 잡지 않는다. 기록 실패(쓰기 오류, 직렬화·인코딩할 수 없는 필드)는 삼킨다: 계측은 관측이지 참여가 아니다 —
계측 때문에 런이 죽으면 안 된다.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from agent_cli.fsio import append_line

#: 세션 폴더 안의 파일 이름
FILE_NAME = "concurrency.jsonl"

_path: Path | None = None
#: 덧붙이기를 차례로 — ``append_line`` 호출 하나만 감싼다
_append_lock = threading.Lock()


def enable(session_dir: Path | str) -> None:
    """``<session_dir>/concurrency.jsonl`` 에 기록을 시작한다 — CLI 가 세션 폴더를 안 뒤에 한 번 부른다."""
    global _path
    _path = Path(session_dir) / FILE_NAME


def disable() -> None:
    """기록을 멈춘다 — 테스트 격리용."""
    global _path
    _path = None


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
        line = json.dumps(row, ensure_ascii=False)
        with _append_lock:
            append_line(path, line)
    except (OSError, TypeError, ValueError):
        pass
