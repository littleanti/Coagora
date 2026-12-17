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

계측(``--concurrency-metrics``, :mod:`agent_cli.concurrency_metrics`): 켜져 있으면 대기열에 섰던 요청 하나가 끝날 때
``lock`` 기록 한 줄을 쓴다 — :func:`hold` 를 나가며, 놓은 **뒤에**(기록하는 동안 다른 요청이 들어갈 수 있다). 대기·보유·
내려놓은 시간은 단계가 바뀔 때 시각 하나씩 적어 모은다(:class:`_Times` — 들임은 ``_lock`` 아래에서 시각만 적는다).
대기열에 서기 전에 정지로 떠난 요청은 기록하지 않는다. 꺼져 있으면 요청에 계측 칸이 없고(``times`` 가 ``None``)
시각을 재지 않는다.

남이 바꾼 파일 위의 덮어쓰기(``write_file`` 의 거절): 루프마다 본 판본의 기록 :class:`Seen`(락 키 → 지문)을 들고
(루프의 종류에 하나 — ``LoopKind.seen``, 도구에는 ``RunContext.seen`` 으로), 관문은 W·X 가 **끝날 때**(:func:`hold` 를
나가며 — 확인 때문에 잠시 내려놓는 것은 끝이 아니다) 일련번호 하나와 그 루프를 적는다. 경로마다(W) 그리고 배타
효과 전체(X)에 **서로 다른 루프의 최근 것 둘**만 둔다 — "이 루프가 시작한 뒤 다른 루프가 끝냈는가" 에 그것으로 답이
된다(:func:`stale`). 경로 수는 :data:`WRITES_KEPT` 를 넘지 않는다 — 넘치면 가장 오래 갱신되지 않은 경로를 버리고
버린 번호를 바닥으로 올린다. 바닥보다 먼저 시작한 루프는 기록에 없는 경로를 남이 썼다고 본다(안전한 쪽). 쓰기
요청은 실제로 바꿨든 아니든(실패·거절 포함) 쓰기로 센다. 계측 줄에는 경로를 싣지 않는다.
"""

from __future__ import annotations

import hashlib
import itertools
import os
import threading
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from agent_cli import concurrency_metrics
from agent_cli.confirm import STOP_POLL_S
from agent_cli.constants import is_turn_owner
from agent_cli.tools.effect import EffectIntent, EffectKind

#: 락 범위 — CLI ``--lock-scope`` 가 시작할 때 한 번 고른다
SCOPES = ("off", "conflict", "workspace")

#: 락을 기다리던 호출이 런의 정지로 떠났다 — 그 도구 호출의 결과(모델이 읽는다)
STOPPED_WHILE_WAITING = (
    "This run was stopped while this call was waiting for the workspace lock "
    "— it did not run."
)

#: 배타 효과와 겹친 읽기의 결과 끝 한 줄 — ``holder`` 는 겹친 요청의 이름표 :meth:`Hold.label_for`(`` `shell` (main) ``·`` `PostToolUse hook` (main) ``)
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

#: 끝난 쓰기를 기억하는 경로 수의 상한 — 경로 하나에 ``(번호, 루프)`` 둘
WRITES_KEPT = 4096

_scope = "off"
_lock = threading.Lock()
_running: list[Hold] = []
_queue: list[Hold] = []
#: 이 스레드가 지금 쥔 것 — 겹쳐 잡기 검사와 :func:`released`
_local = threading.local()
#: 끝난 W·X 의 일련번호(마지막 것) — :class:`Seen` 의 시작점이 이것이다
_seq = 0
_loop_ids = itertools.count(1)
#: 락 키 → 그 경로에 쓰기를 끝낸 서로 다른 루프의 최근 ``(번호, 루프)`` 둘(최근 것부터). 갱신 순서로 늘어선다
_writes: dict[str, tuple[tuple[int, int], ...]] = {}
#: 배타 효과의 같은 둘
_exclusive: tuple[tuple[int, int], ...] = ()
#: ``_writes`` 에서 넘쳐 버린 가장 큰 번호
_floor = 0


class WaitStopped(Exception):
    """락을 기다리던 중 런이 멈췄다 — 그 호출은 실행되지 않았다."""


@dataclass
class _Times:
    """요청 하나의 계측 — 계측이 켜졌을 때만 만든다. 단계(``wait``·``held``·``released``)가 바뀔 때마다 지금 단계를
    닫아 그 합에 더한다. 시각은 :func:`agent_cli.concurrency_metrics.now_ms`."""

    #: 처음 줄을 설 때 앞에 서 있던 대기자 수 — ``None`` 이면 한 번도 줄을 서지 않았다(쓰지 않는다)
    queued_on_arrival: int | None = None
    #: 처음 줄을 설 때 막은 요청 ``(종류, "running"|"queued")`` — 바로 들어갔으면 빈 목록
    blocked_by: list[tuple[EffectKind, str]] = field(default_factory=list)
    outcome: str = "ran"
    phase: str = ""
    since: float = 0.0
    spent: dict[str, float] = field(
        default_factory=lambda: {"wait": 0.0, "held": 0.0, "released": 0.0}
    )

    def turn(self, phase: str) -> None:
        """지금 단계를 이 시각에 닫고 ``phase`` 를 연다(``""`` 는 닫기만)."""
        now = concurrency_metrics.now_ms()
        if self.phase:
            self.spent[self.phase] += now - self.since
        self.phase, self.since = phase, now

    def leave(self, outcome: str) -> None:
        """기다리던 요청이 떠났다 — 단계를 닫고 결과를 적는다."""
        self.turn("")
        self.outcome = outcome


@dataclass(eq=False)
class Hold:
    """요청 하나. :func:`hold` 가 내주는 손잡이이기도 하다 — ``overlap`` 은 겹친 X 의 이름표(없으면 ``""``)이고
    블록을 나온 뒤에는 바뀌지 않는다. ``tool``·``owner`` 는 브리지가 넘긴 도구 이름(훅 명령은 사건 —
    ``PostToolUse hook``)과 그 런의 소유자(`RunContext.owner` — main 의 병렬 턴이면 그 턴 id)다. 비교는 정체성으로
    (``eq=False``)."""

    mode: str
    key: str
    tool: str
    owner: str
    kind: EffectKind
    stopped: Callable[[], bool] | None
    overlap: str = ""
    admitted: threading.Event = field(default_factory=threading.Event)
    times: _Times | None = None
    #: 요청한 루프(:attr:`Seen.loop`) — 0 은 모름(누구에게나 남이다)
    loop: int = 0

    def label_for(self, reader: str) -> str:
        """겹친 읽기의 표시에 나가는 이 요청의 이름표 — `` `shell` (main) ``. 표시는 모델이 읽으므로 턴 id 를 쓰지 않는다:
        main 의 병렬 턴이 쥔 것은 ``main`` 이고, 읽는 쪽(``reader`` — 그 런의 소유자)이 main 의 다른 턴이면
        ``another turn of main`` 이다."""
        who = self.owner
        if is_turn_owner(who):
            who = (
                "another turn of main"
                if is_turn_owner(reader) and reader != who
                else "main"
            )
        return f"`{self.tool}` ({who})"

    @property
    def note(self) -> str:
        """결과 끝에 붙일 한 줄 — 겹친 X 가 없으면 ``""``. 문구는 :func:`overlap_note` 가 고른다."""
        if not self.overlap:
            return ""
        return overlap_note(self.overlap, files=self.mode == _R and not self.key)


class Seen:
    """루프 하나가 본(또는 만든) 파일 판본 — 락 키 → 지문(내용 바이트의 sha256). 락이 켜졌을 때만 만든다.

    ``loop`` 은 관문의 기록에서 이 루프를 가르는 번호, ``since`` 는 만들 때의 관문 번호다 — 그 뒤에 끝난 W·X 만
    "이 루프가 시작한 뒤" 다. 그 루프의 스레드만 고친다 — 다른 스레드는 ``_lock`` 안에서 갈라 내고(:meth:`fork`)
    합칠(:meth:`join`) 뿐이다."""

    def __init__(self) -> None:
        with _lock:
            self.loop = next(_loop_ids)
            self.since = _seq
        self.files: dict[str, str] = {}

    def fork(self) -> Seen:
        """한 대화의 병렬 턴 하나가 쓸 기록 — 이 기록(대화의 것)이 아는 판본과 ``since`` 를 이어받은 **다른 루프**다.

        다른 루프라서 같은 대화의 동시 턴끼리도 서로의 쓰기·배타 효과가 "남의 것" 이 된다(한 기록을 같이 쓰면 한 턴이
        옮긴 판본으로 다른 턴의 낡은 덮어쓰기가 통과한다). 판본을 이어받아 앞서 끝난 턴들이 본 파일은 그대로 알고,
        ``since`` 를 이어받아 대화가 시작한 뒤 남이 쓴 것은 지금처럼 거절한다. 앞서 끝난 턴이 ``write_file`` 등으로 쓴
        경로는 그 판본이 합쳐져(:meth:`join`) 그대로 통과한다. 한 번 거절되는 것은 앞서 끝난 턴이 배타 효과(X — 셸)를
        낸 뒤, 이 기록에 판본이 없는(이어받지도 이 턴이 읽지도 않은) 기존 파일의 첫 덮어쓰기다 — 그 X 는 이 턴에게 남의
        것이다(직렬에서는 같은 루프의 X 라 통과한다. 안전한 쪽)."""
        child = Seen()
        with _lock:
            child.since = self.since
            child.files = dict(self.files)
        return child

    def join(self, child: Seen) -> None:
        """턴이 끝났다 — 그 턴(:meth:`fork` 로 갈라 낸 기록)이 기록한 판본을 대화의 기록에 합친다. 같은 경로는 나중에
        합친 것이 이긴다: 그 판본이 지금 디스크와 다르면 다음 턴의 덮어쓰기가 한 번 거절될 뿐이다(안전한 쪽)."""
        with _lock:
            self.files.update(child.files)


def fingerprint(path: str, data: bytes | None = None) -> str | None:
    """``data``(없으면 지금 디스크의 ``path``)의 지문 — 읽을 수 없으면(없는 파일 포함) ``None``."""
    if data is None:
        try:
            data = Path(path).read_bytes()
        except OSError:
            return None
    return hashlib.sha256(data).hexdigest()


def saw(seen: Seen | None, path: str, data: bytes | None = None) -> None:
    """이 루프가 ``path`` 의 이 판본(``data``, 없으면 지금 디스크의 것)을 만들었거나 받았다 — 바로 기록한다. 쓴 쪽
    (``write_file``·``edit_file``·``fetch`` 의 ``download_to``)과 ``write_file`` 의 거절이 부른다. 거절은 관찰이 잘려도
    기록한다 — 안 하면 큰 파일은 다시 쓸 길이 없다. 읽기는 :func:`shown` 으로. 락이 꺼졌거나 루프가 없으면 아무것도
    하지 않는다."""
    if seen is None or _scope == "off":
        return
    digest = fingerprint(path, data)
    key = lock_key(path)
    if digest is not None and key:
        seen.files[key] = digest


def shown(seen: Seen | None, path: str, data: bytes) -> tuple[tuple[str, str], ...]:
    """읽기가 파일 전체로 보여 준 판본(``data`` — 보여 준 바로 그 바이트)을 ``ToolResult.versions`` 로 — 아직 기록하지
    않는다. 관찰이 잘리지 않았을 때 브리지가 :func:`keep` 한다. 락이 꺼졌거나 루프가 없으면 ``()``."""
    if seen is None or _scope == "off":
        return ()
    key, digest = lock_key(path), fingerprint(path, data)
    return ((key, digest),) if key and digest else ()


def keep(seen: Seen | None, versions: tuple[tuple[str, str], ...]) -> None:
    """모델이 통째로 받은 결과의 판본들(:func:`shown`)을 루프의 기록으로."""
    if seen is not None and _scope != "off":
        seen.files.update(versions)


def knows(seen: Seen | None, path: str) -> bool:
    """이 루프가 기록한 ``path`` 의 판본이 지금 디스크의 것인가 — 기록이 없으면 거짓."""
    if seen is None or _scope == "off":
        return False
    had = seen.files.get(lock_key(path))
    return had is not None and had == fingerprint(path)


def stale(seen: Seen | None, path: str) -> str:
    """``write_file`` 이 있는 ``path`` 를 덮어써도 되는가 — 되면 ``""``, 아니면 까닭.

    ``"changed"``: 이 루프가 본 판본과 지금 디스크가 다르다. ``"blind"``: 이 루프는 본 적이 없고, 이 루프가 시작한 뒤
    다른 루프가 이 경로에 쓰기를 끝냈거나 배타 효과를 끝냈다. 없는 파일(새로 만든다)·락 off·루프 없음은 ``""``.
    그 경로의 W 를 쥔 채로 부른다 — 같은 프로세스의 다른 효과는 그 사이에 이 파일을 바꾸지 못한다."""
    if seen is None or _scope == "off":
        return ""
    now = fingerprint(path)
    if now is None:
        return ""
    key = lock_key(path)
    had = seen.files.get(key)
    if had is not None:
        return "" if had == now else "changed"
    with _lock:
        if key not in _writes and seen.since < _floor:
            return "blind"  # 넘쳐 버린 기록 — 모르면 남이 썼다고 본다
        marks = (*_writes.get(key, ()), *_exclusive)
    others = any(n > seen.since and lp != seen.loop for n, lp in marks)
    return "blind" if others else ""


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
    tool: str = "",
    owner: str = "",
    seen: Seen | None = None,
) -> Iterator[Hold | None]:
    """``intent`` 의 효과를 충돌하는 것과 겹치지 않게 블록을 실행한다.

    범위가 ``off`` 이거나 ``NON_WORKSPACE_OR_COMPOSITE`` 면 아무것도 만들지 않고 ``None`` 을 내준다. 그 밖에는 들어갈
    차례를 기다린 뒤 :class:`Hold` 를 내준다 — 기다리다 정지되면 :class:`WaitStopped`. 블록이 어떻게 끝나든 놓고
    다음 대기자를 진행시킨다. 이 스레드가 이미 쥐고 있으면 ``RuntimeError``. ``tool``·``owner`` 는 이름표와 계측 줄에
    나간다. 계측이 켜져 있고 대기열에 섰던 요청이면 놓은 뒤에 ``lock`` 기록 한 줄을 쓴다. ``seen`` 은 요청한 루프 —
    들어갔던 W·X 는 놓을 때 그 루프의 것으로 적힌다(:func:`stale`).
    """
    if _scope == "off" or intent.kind is EffectKind.NON_WORKSPACE_OR_COMPOSITE:
        yield None
        return
    if getattr(_local, "held", None) is not None:
        raise RuntimeError(_NESTED)
    mode, key = _mode_of(intent)
    req = Hold(mode, key, tool, owner, intent.kind, stopped)
    if seen is not None:
        req.loop = seen.loop
    if concurrency_metrics.is_enabled():
        req.times = _Times()
    try:
        _acquire(req)
        _local.held = req
        yield req
    finally:
        _local.held = None
        times = req.times
        if times is not None:
            times.turn("")
        _release(req, finished=True)
        if times is not None and times.queued_on_arrival is not None:
            _record(req, times)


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
    if req.times is not None:
        req.times.turn("released")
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


def written_count() -> int:
    """끝난 쓰기를 기억하는 경로 수."""
    with _lock:
        return len(_writes)


def reset() -> None:
    """범위를 ``off`` 로, 상태를 비운다 — 테스트 격리용."""
    global _scope, _local, _seq, _exclusive, _floor
    with _lock:
        _running.clear()
        _queue.clear()
        _writes.clear()
        _seq, _exclusive, _floor = 0, (), 0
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
            req.overlap = other.label_for(req.owner)
        elif req.mode == _X and other.mode == _R and not other.overlap:
            other.overlap = req.label_for(other.owner)
    _running.append(req)
    if req.times is not None:
        req.times.turn("held")
    req.admitted.set()


def _behind(q: Hold, o: Hold, hard: bool) -> bool:
    """막힌 앞선 대기자 ``o``(이번 훑기의 단단함 ``hard``)가 ``q`` 를 막는가 — 읽기는 단단히 막힌 같은 경로의 쓰기를 지나간다."""
    return _conflicts(q, o) and not (q.mode == _R and o.mode == _W and hard)


def _pump_locked(arriving: Hold | None = None) -> None:
    """대기열을 도착 순서로 훑어 들일 수 있는 것을 들인다 (``_lock`` 아래).

    막힌 대기자마다 이번 훑기의 ``hard`` 를 둔다 — 실행 중인 읽기가 아닌 것과 충돌하거나 앞선 막힌 대기자에게
    막혔으면 참. 읽기는 단단히 막힌 같은 경로의 쓰기만 지나갈 수 있다(머리말의 입장 규칙). ``arriving`` 은 계측이
    처음 줄을 선 그 요청을 막은 것을 적으라고 넘긴 요청이다(:class:`_Times`)."""
    blocked: list[tuple[Hold, bool]] = []
    for q in _queue:
        by_running = [r for r in _running if _conflicts(q, r)]
        by_waiter = any(_behind(q, o, hard) for o, hard in blocked)
        if by_running or by_waiter:
            if q is arriving and q.times is not None:
                q.times.blocked_by = [(r.kind, "running") for r in by_running] + [
                    (o.kind, "queued") for o, hard in blocked if _behind(q, o, hard)
                ]
            hard = by_waiter or any(r.mode != _R for r in by_running)
            blocked.append((q, hard))
        else:
            _admit_locked(q)
    _queue[:] = [q for q, _ in blocked]


def _acquire(req: Hold) -> None:
    times = req.times
    if req.stopped is not None and req.stopped():
        if times is not None:
            times.leave("stopped")
        raise WaitStopped  # 이미 멈춘 런은 줄을 서지 않는다
    if times is not None:
        times.turn("wait")
    req.admitted.clear()
    try:
        with _lock:
            arriving = None
            if times is not None and times.queued_on_arrival is None:
                times.queued_on_arrival = len(_queue)
                arriving = req
            _queue.append(req)
            _pump_locked(arriving)
        if req.stopped is None:
            req.admitted.wait()
            return
        while not req.admitted.wait(STOP_POLL_S):
            if req.stopped():
                raise WaitStopped
        # 들어간 바로 그 폴링 구간에 선 정지 — 실행 직전에 한 번 더 본다(`PRE_HOOK_STOPPED` 와 같은 판정)
        if req.stopped():
            raise WaitStopped
    except BaseException as e:
        _withdraw(req)
        if times is not None:
            times.leave("stopped" if isinstance(e, WaitStopped) else "error")
        raise


def _withdraw(req: Hold) -> None:
    """기다리다 떠나는 요청을 어디에 있든(대기열, 또는 막 들어간 실행 목록) 빼고 펌프한다."""
    with _lock:
        if req in _queue:
            _queue.remove(req)
        elif req in _running:
            _running.remove(req)
        _pump_locked()


def _release(req: Hold, *, finished: bool = False) -> None:
    """``req`` 를 실행 목록에서 빼고 펌프한다. ``finished`` 는 :func:`hold` 를 나가는 것 — 들어가 있던 W·X 면 그 끝을
    적는다(:func:`released` 의 내려놓기는 끝이 아니다)."""
    with _lock:
        if req in _running:
            _running.remove(req)
            if finished and req.mode != _R:
                _note_locked(req)
            _pump_locked()


def _latest_two(marks: tuple, mark: tuple[int, int]) -> tuple:
    """``mark`` 를 맨 앞에, 그 루프가 아닌 것 중 가장 최근 하나를 뒤에 — 서로 다른 루프의 최근 둘."""
    return (mark, *[m for m in marks if m[1] != mark[1]][:1])


def _note_locked(req: Hold) -> None:
    """끝난 W·X 하나를 적는다 (``_lock`` 아래). 경로 수가 :data:`WRITES_KEPT` 를 넘으면 가장 오래 갱신되지 않은
    경로를 버리고 바닥을 올린다."""
    global _seq, _exclusive, _floor
    _seq += 1
    mark = (_seq, req.loop)
    if req.mode == _X:
        _exclusive = _latest_two(_exclusive, mark)
        return
    marks = _writes.pop(req.key, None)
    if marks is None and _floor:
        # 넘쳐 버렸을 수 있는 경로 — 바닥까지는 누가 썼는지 모른다: 남(루프 0)이 바닥에 쓴 것으로 시작한다
        marks = ((_floor, 0),)
    _writes[req.key] = _latest_two(marks or (), mark)
    while len(_writes) > WRITES_KEPT:
        dropped = _writes.pop(next(iter(_writes)))
        _floor = max(_floor, dropped[0][0])


def _record(req: Hold, times: _Times) -> None:
    """끝난 요청 하나의 ``lock`` 줄 — 놓은 뒤에 부른다(``_lock`` 밖). 경로(락 키)는 싣지 않는다."""
    concurrency_metrics.emit(
        "lock",
        owner=req.owner,
        tool=req.tool,
        kind=req.kind.value,
        mode=req.mode,
        scope=_scope,
        wait_ms=round(times.spent["wait"], 3),
        held_ms=round(times.spent["held"], 3),
        released_ms=round(times.spent["released"], 3),
        queued_on_arrival=times.queued_on_arrival,
        blocked_by=[[kind.value, state] for kind, state in times.blocked_by],
        overlap=bool(req.overlap),
        outcome=times.outcome,
    )
