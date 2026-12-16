"""부수효과 락 — 충돌하는 도구 효과만 직렬화하는 프로세스 전역 관문 (`--lock-scope`).

같은 작업공간을 여러 루프가 동시에 만진다 — main 과 상주 에이전트 스레드(`agent-{key}`), 에이전트끼리.
도구가 선언한 :class:`~agent_cli.tools.effect.EffectIntent` 로 요청 하나를 셋 중 하나로 나누고, 충돌하는 것만
서로 기다리게 한다. 상태는 프로세스에 하나다(프로세스 하나 = 작업공간 하나). 도구 말고 지나는 것은 설정 파일의 훅 명령
하나다 — 브리지가 돌 명령이 있는 ``run_hooks`` 호출을 ``SHELL`` 인텐트로 감싼다(``ToolBridge._run_config_hooks``).

요청의 세 모드(범위 ``conflict``):

- **X(배타)**: ``is_exclusive`` 인 인텐트(``SHELL``·``FILE_DELETE``·``PACKAGE``·``UNKNOWN_WORKSPACE_EFFECT``·빈 경로),
  하드링크 이름이 여럿인 파일(``st_nlink > 1``)에 쓰기, 락 키를 구하지 못한 경로.
- **W(P)**: 키를 구한 경로 P 에 ``FILE_WRITE``. **R(P)**: 키를 구한 경로 P 의 ``FILE_READ``.
- **R(키 없음)**: ``WORKSPACE_READ`` — 작업공간을 통째로 읽는 요청(``code_index``). 키가 빈 문자열이라 어떤 W(P) 의
  키와도 같지 않다 — 아무것도 기다리지 않고 아무것도 이것을 기다리지 않는다. 읽기이므로 X 와 겹치면 표시를 받는다.
- ``NON_WORKSPACE_OR_COMPOSITE`` 는 관문을 지나지 않는다 — 합성 도구(``agent``·``run_skill``)의 자식 잎 호출이
  스스로 관문을 지나므로 부모가 잡으면 교착이다.

범위 ``workspace`` 는 관문을 지나는 모든 요청(읽기 포함)을 X 로 만든다. 범위 ``off``(기본)는 아무것도 하지 않고
상태도 만들지 않는다 — 브리지는 그때 인텐트조차 계산하지 않는다.

충돌(대칭): X–X, X–W, W(P)–W(P), W(P)–R(P). 충돌 아님: W(P)–W(Q), W(P)–R(Q), R–R, **X–R**(키 없는 R 은 그래서 어떤
요청과도 충돌하지 않는다).

입장(충돌 순서 — 엄격 FIFO 가 아니다): 펌프마다 대기열을 도착 순서로 훑어, 실행 중인 것과도 아직 막혀 있는 앞선
대기자와도 충돌하지 않는 요청을 들인다(같은 훑기에서 먼저 들어간 것은 뒤의 것에게 실행 중이다). 먼저 온 충돌
요청은 앞지르지 못하므로 굶는 요청이 없다. 예외 하나: 읽기는 같은 경로의 쓰기가 **실행 중이거나 다음 차례일
때만** 기다린다. 앞선 W(P) 가 읽기가 아닌 이유로 막혀 있으면(실행 중인 X·W 와 충돌하거나, 더 앞의 막힌 대기자
뒤에 있으면 — "단단히" 막힘) R(P) 는 그 쓰기를 지나간다. 실행 중인 읽기만 기다리는 W(P) 는 다음 차례라서 뒤에 온
R(P) 가 그 뒤에 선다 — 읽기가 쓰기를 굶기지 못한다. 단단함은 펌프마다 새로 따지고 저장하지 않는다.

읽기는 X 를 기다리지 않는다. 그래서 X 가 도는 중에 들어간 읽기, 또는 읽기가 도는 중에 들어간 X 가 있으면 그
읽기에 X 의 이름표를 남긴다(첫 것). 브리지가 그 읽기의 결과 끝에 ``Hold.note`` 한 줄을 붙인다 — 경로 읽기는 "그
파일", 키 없는 읽기는 "파일들 … 다시 실행" 문구다(:func:`overlap_note`).

락 키(:func:`lock_key`): 도구가 여는 경로 그대로(프로세스 cwd 기준, ``~`` 를 펼치지 않는다 — 파일 도구들이
``Path(path)``·``open(path)`` 로 연다) → ``resolve(strict=False)`` → NFC → ``casefold``. 늘 접는다 — 대소문자를 구분하지 않는 파일시스템에서 아직 없는 파일의 ``NEW.md``·``new.md`` 가 같은
파일이 되고, 구분하는 파일시스템에서는 그런 두 파일이 차례로 돌 뿐이다(안전한 쪽으로 틀린다). 키 계산과 도구
실행 사이의 이름 바꾸기·링크 교체는 막지 못한다 — 협조하는 도구 호출의 진입만 정한다.

기다림은 런의 정지를 본다(``stopped``) — 줄 서기 전에 한 번, 기다리는 동안
:data:`~agent_cli.confirm.STOP_POLL_S` 마다, 들어간 직후 한 번 더(실행 직전의 같은 판정). 정지되면 자기를 대기열(또는
막 들어간 실행 목록)에서 빼고 펌프한 뒤 :class:`WaitStopped` 를 던진다. 기다리다 난 어떤 예외도 대기자를
남기지 않는다. 사람의 확인을 기다리는 동안은 :func:`released` 로 쥔 것을 내려놓았다가 큐 끝에 다시 선다.

락 순서: 이 관문은 도구 안의 어떤 락보다 바깥이다. 관문을 쥔 스레드는 다시 관문을 요구하지 않는다 — 요구하면
:func:`hold` 가 ``RuntimeError`` 로 실패한다(잎 도구는 다른 관문 도구를 부르지 않는다는 불변식).
"""

from __future__ import annotations

import os
import threading
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from agent_cli.confirm import STOP_POLL_S
from agent_cli.tools.effect import EffectIntent, EffectKind

#: 락 범위 — CLI ``--lock-scope`` 가 시작할 때 한 번 고른다
SCOPES = ("off", "conflict", "workspace")

#: 락을 기다리던 호출이 런의 정지로 떠났다 — 그 도구 호출의 결과(모델이 읽는다)
STOPPED_WHILE_WAITING = (
    "This run was stopped while this call was waiting for the workspace lock "
    "— it did not run."
)

#: 배타 효과와 겹친 읽기의 결과 끝 한 줄 — ``holder`` 는 브리지가 넘긴 이름표(`` `shell` (main) ``·`` `PostToolUse hook` (main) ``)
OVERLAP_NOTE = (
    "[Read while {holder} was running — the file may have been changing; "
    "read it again if that matters.]"
)
#: 같은 한 줄의 작업공간 전체 읽기(키 없는 R — ``code_index``) 판 — 파일 하나가 아니라 질의 하나다
OVERLAP_NOTE_FILES = (
    "[Read while {holder} was running — files may have been changing; "
    "run it again if that matters.]"
)

_NESTED = (
    "effect lock: this thread already holds the workspace lock — a gated tool "
    "must not run another gated tool"
)

_X, _W, _R = "X", "W", "R"

_scope = "off"
_lock = threading.Lock()
_running: list[Hold] = []
_queue: list[Hold] = []
#: 이 스레드가 지금 쥔 것 — 겹쳐 잡기 검사와 :func:`released`
_local = threading.local()


class WaitStopped(Exception):
    """락을 기다리던 중 런이 멈췄다 — 그 호출은 실행되지 않았다."""


@dataclass(eq=False)
class Hold:
    """요청 하나. :func:`hold` 가 내주는 손잡이이기도 하다 — ``overlap`` 은 겹친 X 의 이름표(없으면 ``""``)이고
    블록을 나온 뒤에는 바뀌지 않는다. 비교는 정체성으로(``eq=False``)."""

    mode: str
    key: str
    holder: str
    stopped: Callable[[], bool] | None
    overlap: str = ""
    admitted: threading.Event = field(default_factory=threading.Event)

    @property
    def note(self) -> str:
        """결과 끝에 붙일 한 줄 — 겹친 X 가 없으면 ``""``. 문구는 :func:`overlap_note` 가 고른다."""
        if not self.overlap:
            return ""
        return overlap_note(self.overlap, files=self.mode == _R and not self.key)


def set_scope(scope: str) -> None:
    """범위를 정한다. 모르는 값은 ``ValueError`` — 조용히 다른 범위로 떨어지지 않는다."""
    global _scope
    if scope not in SCOPES:
        raise ValueError(
            f"unknown lock scope {scope!r} (expected: {' | '.join(SCOPES)})"
        )
    _scope = scope


def get_scope() -> str:
    return _scope


def lock_key(path: str) -> str:
    """경로의 락 키 — 해석에 실패하면 빈 문자열(키 없음 → X)."""
    resolved = _resolve(path)
    return "" if resolved is None else _fold(resolved)


def overlap_note(holder: str, *, files: bool = False) -> str:
    """겹침 표시 한 줄 — ``files`` 면 작업공간 전체 읽기의 문구(파일 여럿, 다시 실행)."""
    return (OVERLAP_NOTE_FILES if files else OVERLAP_NOTE).format(holder=holder)


@contextmanager
def hold(
    intent: EffectIntent,
    *,
    stopped: Callable[[], bool] | None = None,
    holder: str = "",
) -> Iterator[Hold | None]:
    """``intent`` 의 효과를 충돌하는 것과 겹치지 않게 블록을 실행한다.

    범위가 ``off`` 이거나 ``NON_WORKSPACE_OR_COMPOSITE`` 면 아무것도 만들지 않고 ``None`` 을 내준다. 그 밖에는 들어갈
    차례를 기다린 뒤 :class:`Hold` 를 내준다 — 기다리다 정지되면 :class:`WaitStopped`. 블록이 어떻게 끝나든 놓고
    다음 대기자를 진행시킨다. 이 스레드가 이미 쥐고 있으면 ``RuntimeError``.
    """
    if _scope == "off" or intent.kind is EffectKind.NON_WORKSPACE_OR_COMPOSITE:
        yield None
        return
    if getattr(_local, "held", None) is not None:
        raise RuntimeError(_NESTED)
    mode, key = _mode_of(intent)
    req = Hold(mode, key, holder, stopped)
    try:
        _acquire(req)
        _local.held = req
        yield req
    finally:
        _local.held = None
        _release(req)


@contextmanager
def released() -> Iterator[None]:
    """이 스레드가 쥔 것을 블록 동안 내려놓는다 — 사람을 기다리는 자리(확인)가 쓴다.

    범위가 ``off`` 이거나 쥔 것이 없으면 아무것도 하지 않는다. 블록이 정상으로 끝나면 같은 모드·키·이름표·정지로 큐 끝에 다시 서서
    기다린다 — 그 사이 정지되면 :class:`WaitStopped` 이고 이 스레드는 아무것도 쥐지 않는다(바깥 :func:`hold` 는
    놓을 것이 없다). 블록이 예외로 끝나면 다시 서지 않고 그 예외가 그대로 나간다.
    """
    if _scope == "off":
        yield
        return
    req = getattr(_local, "held", None)
    if req is None:
        yield
        return
    _local.held = None
    _release(req)
    yield
    _acquire(req)
    _local.held = req


# ── 테스트·진단 ──────────────────────────────────────────


def running_count() -> int:
    with _lock:
        return len(_running)


def queued_count() -> int:
    with _lock:
        return len(_queue)


def reset() -> None:
    """범위를 ``off`` 로, 상태를 비운다 — 테스트 격리용."""
    global _scope, _local
    with _lock:
        _running.clear()
        _queue.clear()
    _local = threading.local()
    _scope = "off"


# ── 안쪽 ────────────────────────────────────────────────


def _resolve(path: str) -> Path | None:
    try:
        return Path(path).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        # 순환 링크·사라진 cwd·NUL 이 든 경로 — 믿을 만한 좁은 키가 없다(배타로)
        return None


def _mode_of(intent: EffectIntent) -> tuple[str, str]:
    if _scope == "workspace" or intent.is_exclusive:
        return _X, ""
    if intent.kind is EffectKind.WORKSPACE_READ:
        # 키 없는 읽기 — W 의 키는 늘 비어 있지 않으니 어떤 쓰기와도 맞물리지 않는다
        return _R, ""
    resolved = _resolve(intent.path)
    if resolved is None:
        return _X, ""
    if intent.kind is EffectKind.FILE_WRITE:
        try:
            aliased = os.stat(resolved).st_nlink > 1
        except OSError:
            aliased = False  # 아직 없는 파일
        if aliased:
            return _X, ""  # 하드링크는 경로로 합칠 수 없다
        mode = _W
    else:
        mode = _R
    return mode, _fold(resolved)


def _fold(resolved: Path) -> str:
    return unicodedata.normalize("NFC", str(resolved)).casefold()


def _conflicts(a: Hold, b: Hold) -> bool:
    if a.mode == _R and b.mode == _R:
        return False
    if _X in (a.mode, b.mode):
        return _R not in (a.mode, b.mode)
    return a.key == b.key


def _admit_locked(req: Hold) -> None:
    for other in _running:
        if req.mode == _R and other.mode == _X and not req.overlap:
            req.overlap = other.holder
        elif req.mode == _X and other.mode == _R and not other.overlap:
            other.overlap = req.holder
    _running.append(req)
    req.admitted.set()


def _pump_locked() -> None:
    """대기열을 도착 순서로 훑어 들일 수 있는 것을 들인다 (``_lock`` 아래).

    막힌 대기자마다 이번 훑기의 ``hard`` 를 둔다 — 실행 중인 읽기가 아닌 것과 충돌하거나 앞선 막힌 대기자에게
    막혔으면 참. 읽기는 단단히 막힌 같은 경로의 쓰기만 지나갈 수 있다(머리말의 입장 규칙)."""
    blocked: list[tuple[Hold, bool]] = []
    for q in _queue:
        by_running = [r for r in _running if _conflicts(q, r)]
        by_waiter = any(
            _conflicts(q, o) and not (q.mode == _R and o.mode == _W and hard)
            for o, hard in blocked
        )
        if by_running or by_waiter:
            hard = by_waiter or any(r.mode != _R for r in by_running)
            blocked.append((q, hard))
        else:
            _admit_locked(q)
    _queue[:] = [q for q, _ in blocked]


def _acquire(req: Hold) -> None:
    if req.stopped is not None and req.stopped():
        raise WaitStopped  # 이미 멈춘 런은 줄을 서지 않는다
    req.admitted.clear()
    try:
        with _lock:
            _queue.append(req)
            _pump_locked()
        if req.stopped is None:
            req.admitted.wait()
            return
        while not req.admitted.wait(STOP_POLL_S):
            if req.stopped():
                raise WaitStopped
        # 들어간 바로 그 폴링 구간에 선 정지 — 실행 직전에 한 번 더 본다(`PRE_HOOK_STOPPED` 와 같은 판정)
        if req.stopped():
            raise WaitStopped
    except BaseException:
        _withdraw(req)
        raise


def _withdraw(req: Hold) -> None:
    """기다리다 떠나는 요청을 어디에 있든(대기열, 또는 막 들어간 실행 목록) 빼고 펌프한다."""
    with _lock:
        if req in _queue:
            _queue.remove(req)
        elif req in _running:
            _running.remove(req)
        _pump_locked()


def _release(req: Hold) -> None:
    with _lock:
        if req in _running:
            _running.remove(req)
            _pump_locked()
