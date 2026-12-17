"""파일 저장 패턴의 단일 소유자 (C5 부산물, v4.47.0).

repo 전역에 제각각이던 저장 코드를 세 패턴과 이름 잡기 하나로 수렴한다:

1. **원자 교체** (:func:`atomic_write_text` / :func:`atomic_write_json`) —
   다른 프로세스/스레드/다음 실행이 *읽는* 상태 파일용
   (compaction.json, web.json, status.json, models.json, memory.jsonl
   rewrite, DIRECTIVE.md, 세션 meta 생성). **writer 마다 유니크한**
   같은-디렉토리 tmp 에 쓰고 ``os.replace`` 로 스왑 — 독자는
   all-or-nothing 만 본다. 고정 tmp 이름은 동시 writer 레이스로 실측
   크래시를 냈던 패턴이라 금지 (status.json, v4.27.1). 어느 단계가
   실패하든 그 ``OSError`` 를 그대로 낸다.

2. **가드 append** (:func:`append_line`) — JSONL 로그용 (history.jsonl,
   turns.jsonl). 부모 디렉토리가 외부 정리(`rm -rf` 등)로 사라져도
   FileNotFoundError 실패 경로에서만 mkdir+재시도 — 정상 경로는 open
   1회 (v4.39.0 B6 결정 보존). 핸들 유지는 의도적 비채택: unlink 된
   inode 에 계속 쓰는 소리 없는 유실이 가드 목적을 훼손한다.
   같은 파일로의 덧붙이기는 **프로세스 안에서** 차례로 한다
   (:func:`_append_lock` — 프로세스 사이는 아니다).

3. **도구 대상 쓰기** (:func:`write_target`) — 도구가 사용자 파일에 쓰는
   마지막 한 번 (write_file/edit_file 의 대상, fetch 의 ``download_to``·자동
   저장 — 자동 저장은 하니스 임시 자리라 늘 바로 쓴다). 그 밖의 산출물
   (over-cap 결과 저장, 스킬 result.md)은 이 모듈 없이 바로 쓴다. 기본은
   **그 경로에 바로 쓴다** — 도구의 의미론이 "그 경로에 그대로 쓴다"이고,
   교체는 inode 를 바꿔 하드링크·파일을 열어 둔 프로그램·감시자가 보는 것이
   달라진다. 부수효과 락이 켜졌을 때만(``replace=True`` — 그 판단은 ``tools/``
   의 호출자 몫이다, 이 모듈은 ``tools/`` 를 모른다) 1 과 같은 교체로 쓴다:
   symlink 는 실제 파일을 찾아 그 자리에서 바꾸고(링크는 링크로 남는다), 옛
   파일의 그룹과 권한 비트를 옮긴다(새 파일은 바로 쓸 때와 같은 그룹·권한).
   ACL·확장 속성은 옮기지 않는다.

   규칙은 "락을 끄면 성공하는 쓰기는 켜도 성공한다" 이다. 그래서 교체가 그
   파일의 뜻을 바꾸거나 교체를 할 수 없으면 **바로 쓴다**. 있는 파일에서:
   하드링크 이름이 여럿(``st_nlink > 1`` — 다른 이름이 옛 내용에 남는다), 보통
   파일이 아님(FIFO·장치 등), 다른 사용자의 파일(교체하면 소유자가 바뀐다 —
   ``geteuid`` 가 있는 곳만), 그룹이나 권한 비트를 tmp 에 옮길 수 없음(그룹은
   ``chown`` 이 있는 곳만 — 권한보다 먼저 옮긴다, ``chown`` 이 setuid/setgid 를
   지울 수 있어서). 있는 파일과 새 파일 둘 다에서: 같은 폴더에 tmp 를 만들 수
   없음(쓰기 권한, 이름이 tmp 의 덧붙임 14 바이트만큼 길어 ``ENAMETOOLONG``),
   교체가 거절됨(컨테이너의 파일 하나짜리 bind mount 는 ``EBUSY``, Windows 에서
   다른 프로그램이 연 파일은 ``PermissionError``). 거절이
   ``PermissionError`` 면 합쳐 0.1 초 안에서 몇 번 다시 해 본다 — Windows 에서
   파일을 잠깐 연 쪽(색인·백신)은 대개 그 사이에 놓으므로 통째 교체를 지킨다.
   반대로 바로 쓰면 실패할 파일(쓰기 권한 없음)은 교체로도 쓰지 않고 바로 쓸
   때와 같은 ``PermissionError`` 를 낸다. 바로 쓰기로 물러선 쓰기는 락이 꺼졌을
   때와 똑같다 — 쓰다가 실패하면 잘린 파일이 남을 수 있다. 교체가 더하는 실패는
   하나 — 데이터를 tmp 에 쓰지 못한 것(디스크 풀·I/O 오류)이다. 거기서 바로
   쓰기로 물러서면 깨끗한 실패가 잘린 파일이 된다. 그때 대상은 옛 내용 그대로다
   (새 파일이면 생기지 않는다).

4. **이름 잡기** (:func:`reserve_first_free`) — 하니스가 이름을 지어 새 파일을
   두는 자리(fetch 자동 저장, ``media.fresh_upload_path``). 후보를 차례로 배타
   생성해 처음 빈 이름을 빈 파일로 잡는다 — "없으면 그 이름" 을 따로 보고 나중에
   쓰면 같은 이름을 고른 두 호출이 서로를 덮는다. 배타 생성이 실패했는데 그
   자리에 무엇이든 있으면(디렉터리 — Windows 는 ``PermissionError`` 로 거절한다)
   잡힌 이름이라 다음 후보로 간다. 배타 생성이 성공해도 연 것이 보통 파일이
   아니면(Windows 의 ``nul``·``con`` 같은 장치 이름은 폴더 안 어디서나 장치로
   열린다) 잡힌 이름으로 보고 그대로 둔다 — 장치는 지우지 않는다. 이름 짓는
   규칙은 호출자가 후보 순서로 준다.

1 과 3 의 교체는 한 구현(:func:`_swap`)이다 — 텍스트와 바이트, 그리고 어느
단계가 실패했는지(물러설 수 있는가)도 그 안에서 갈린다. tmp 는 어느 실패
경로에서도 남지 않는다.
"""

from __future__ import annotations

import errno
import fnmatch
import json
import os
import secrets
import stat
import threading
import time
from collections.abc import Iterable
from pathlib import Path

#: 배타 생성 플래그 — tmp(유니크 이름의 근거)와 이름 잡기가 같이 쓴다. Windows 는 CRT 의
#: 줄바꿈 변환을 끈다(텍스트의 변환은 위의 ``io`` 층이 ``open(..., "w")`` 와 똑같이 한다).
_EXCL_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)

#: 도구 대상의 교체가 ``PermissionError`` 로 거절됐을 때 다시 하기 전의 쉼 — 합쳐 0.1 초.
_RETRY_PAUSES = (0.01, 0.02, 0.03, 0.04)

#: 교체의 tmp 이름 — 대상 옆 ``.<이름>-<16진 8자>.tmp``(대상 이름보다 14 바이트 길다). 형식의 주인은 이 모듈
#: 하나다: :func:`_swap` 이 이 조각으로 짓고, 작업공간을 훑는 쪽은 같은 조각에서 나온 둘로 거른다 — git 에 넘기는
#: 쪽(스냅샷 체크포인트·Changes 셈)은 :data:`SWAP_TEMP_GLOB`, 이름 하나를 보는 쪽(웹 파일 트리·zip)은 :func:`is_swap_temp`.
_SWAP_TOKEN_BYTES = 4
_SWAP_SUFFIX = ".tmp"
#: 교체 tmp 이름 하나(경로 조각 하나)의 glob — git pathspec ``:(glob)`` 의 꼴(``*`` 은 ``/`` 를 넘지 않는다).
#: 사용자의 파일이 우연히 같은 꼴이어도 맞는다.
SWAP_TEMP_GLOB = ".*-" + "[0-9a-f]" * (2 * _SWAP_TOKEN_BYTES) + _SWAP_SUFFIX


def is_swap_temp(name: str) -> bool:
    """파일 이름 하나가 교체 tmp 의 꼴인가 — :data:`SWAP_TEMP_GLOB` 와 같은 판정(우연히 같은 꼴인 사용자 파일도 참)."""
    return fnmatch.fnmatchcase(name, SWAP_TEMP_GLOB)


def _discard(tmp: Path) -> None:
    try:
        os.unlink(tmp)
    except OSError:
        pass


def _swap(
    path: Path,
    data: str | bytes,
    *,
    perm: int,
    keep: int | None,
    gid: int | None = None,
    may_refuse: bool = False,
) -> bool:
    """``data`` 를 ``path`` 옆 유니크 tmp 에 쓰고 ``os.replace`` 로 바꿔 끼운다 — 끼웠으면 ``True``.

    ``str`` 은 UTF-8 텍스트(``open(path, "w", encoding="utf-8")`` 와 같은 줄바꿈 규칙),
    ``bytes`` 는 그대로. tmp 는 ``perm`` 으로 만든다 — 커널이 umask 를 적용하므로
    ``0o666`` 이면 바로 쓸 때 새 파일이 받는 권한과 같다. 바꿔 끼우기 전에 ``gid`` 가
    있고 tmp 의 그룹과 다르면 tmp 를 그 그룹으로(``chmod`` 보다 먼저 — ``chown`` 이
    setuid/setgid 를 지울 수 있다), ``keep`` 이 있으면 그 권한으로 맞춘다.

    단계는 셋이다 — tmp 만들기, 데이터 쓰기, 그룹·권한 맞추기와 교체. ``may_refuse`` 면 첫째나
    셋째가 ``OSError`` 로 거절됐을 때 tmp 를 지우고 ``False`` 를 돌려준다(호출자가 바로 쓴다).
    셋째의 ``PermissionError`` 는 그 전에 ``_RETRY_PAUSES`` 만큼 다시 해 본다. 둘째의 실패와
    ``may_refuse`` 가 아닐 때의 모든 실패는 tmp 를 지우고 다시 던진다.
    """
    while True:
        token = secrets.token_hex(_SWAP_TOKEN_BYTES)
        tmp = path.parent / f".{path.name}-{token}{_SWAP_SUFFIX}"
        try:
            fd = os.open(tmp, _EXCL_FLAGS, perm)
            break
        except FileExistsError:
            continue  # 이름이 겹쳤다 — 다른 이름으로
        except OSError:
            if may_refuse:
                return False
            raise
    try:
        if isinstance(data, bytes):
            f = os.fdopen(fd, "wb")
        else:
            f = os.fdopen(fd, "w", encoding="utf-8")
        with f:
            f.write(data)
    except BaseException:
        _discard(tmp)
        raise
    pauses = list(_RETRY_PAUSES) if may_refuse else []
    try:
        if gid is not None and os.stat(tmp).st_gid != gid:
            os.chown(tmp, -1, gid)
        if keep is not None:
            os.chmod(tmp, keep)
        while True:
            try:
                os.replace(tmp, path)  # atomic swap — 독자는 all-or-nothing
                return True
            except PermissionError:
                if not pauses:
                    raise
                time.sleep(pauses.pop(0))
    except OSError:
        _discard(tmp)
        if may_refuse:
            return False
        raise
    except BaseException:
        _discard(tmp)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    """``text`` 를 ``path`` 에 원자적으로 저장 (유니크 tmp → replace, 권한 ``0o600``).

    부모 디렉토리 소실은 실패 경로에서만 mkdir+재시도 (가드 append 와
    동일한 규율 — 정상 경로 syscall 최소).
    """
    path = Path(path)
    try:
        _swap(path, text, perm=0o600, keep=None)
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        _swap(path, text, perm=0o600, keep=None)


def atomic_write_json(path: Path, obj, *, indent: int | None = None) -> None:
    """JSON 직렬화 + :func:`atomic_write_text`."""
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=indent))


def write_target(path: Path, data: str | bytes, *, replace: bool) -> None:
    """도구 대상 파일에 ``data`` 를 쓴다 — 패턴 3 (머리말).

    ``str`` 은 UTF-8 텍스트, ``bytes`` 는 그대로. ``replace`` 가 거짓이면(부수효과 락
    off) ``Path.write_text``/``write_bytes`` 그대로다. 참이면 실제 파일(symlink 를 따라간
    것)을 교체한다. 있는 파일이 하드링크 이름이 여럿이거나 보통 파일이 아니거나 다른
    사용자의 것이면, 그룹·권한을 옮길 수 없으면, 그리고 새 파일이든 있는 파일이든 tmp 를
    만들 수 없거나 교체가 거절되면 바로 쓴다. 쓰기 권한이 없는 파일은 바로 쓸 때처럼
    ``PermissionError``. 데이터를 tmp 에 쓰지 못하면 그 오류가 나가고 대상은 옛 내용
    그대로다(새 파일이면 생기지 않는다).
    """
    path = Path(path)
    if replace:
        real = Path(os.path.realpath(path))
        try:
            st = os.stat(real)
        except FileNotFoundError:
            st = None  # 새 파일 — 순환 링크(ELOOP) 같은 다른 실패는 그대로 나간다
        if st is None:
            # 새 파일도 같은 규칙 — tmp 를 못 만들거나(이름 한도) 교체가 거절되면 아래에서 바로 쓴다
            if _swap(real, data, perm=0o666, keep=None, may_refuse=True):
                return
        else:
            # 교체하면 소유자가 바뀐다 — 다른 사용자의 파일은 하드링크처럼 바로 쓴다
            own = not hasattr(os, "geteuid") or st.st_uid == os.geteuid()
            if st.st_nlink == 1 and stat.S_ISREG(st.st_mode) and own:
                if not os.access(real, os.W_OK):
                    # 바로 쓰기라면 여기서 실패한다 — 교체가 읽기 전용 파일을 덮지 않게
                    raise PermissionError(
                        errno.EACCES, os.strerror(errno.EACCES), str(path)
                    )
                keep = stat.S_IMODE(st.st_mode)
                gid = st.st_gid if hasattr(os, "chown") else None
                if _swap(real, data, perm=0o600, keep=keep, gid=gid, may_refuse=True):
                    return
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8")


def reserve_first_free(candidates: Iterable[Path]) -> Path:
    """``candidates`` 를 차례로 배타 생성해 처음 빈 이름을 빈 파일로 잡고 돌려준다 — 패턴 4.

    이미 있는 이름은 건너뛴다 — 배타 생성이 실패했는데 그 자리에 무엇이든(디렉터리 포함)
    있거나, 생성이 성공했는데 연 것이 보통 파일이 아니면(장치 이름) 잡힌 이름이다. 동시에 같은 이름을 고른 호출 중 하나만 그 이름을 갖고, 나머지는
    다음 후보로 간다. 부르는 쪽은 그 빈 파일에 쓰고, 쓰기 전에 실패하면 지운다. 그 자리에
    아무것도 없는 실패(폴더 없음·권한)는 그대로, 후보가 바닥나면 ``FileExistsError``.
    """
    for p in candidates:
        try:
            # 내장 open 이 아니다 — Windows 의 open 은 ``con`` 을 콘솔로 열려다 "x" 모드를 ValueError 로 거절한다
            fd = os.open(p, _EXCL_FLAGS, 0o666)
        except FileExistsError:
            continue
        except OSError:
            # 디렉터리 자리는 Windows 에서 PermissionError — 무엇이든 있으면 잡힌 이름이다
            if os.path.lexists(p):
                continue
            raise
        try:
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
        finally:
            os.close(fd)
        if regular:
            return Path(p)
        # Windows 의 nul·con 같은 장치 이름은 배타 생성도 열린다 — 잡힌 이름, 지우지 않는다
    raise FileExistsError(errno.EEXIST, "every candidate name is taken")


#: 덧붙이기 락의 수 — 경로는 해시로 이 중 하나에 걸린다(:func:`_append_lock`).
_APPEND_LOCK_STRIPES = 64
_APPEND_LOCKS: tuple[threading.Lock, ...] = tuple(
    threading.Lock() for _ in range(_APPEND_LOCK_STRIPES)
)


def _append_lock(path: Path) -> threading.Lock:
    """``path`` 로의 덧붙이기를 맡는 락 — 같은 파일이면 같은 락이다.

    왜: ``O_APPEND`` 의 한 번 쓰기가 원자적이지 않은 파일 시스템이 있다. 락 없이 16 스레드가 2000 줄씩(120B–9KB)
    한 파일에 덧붙인 실측에서 ext4 는 32000 줄이 다 온전했지만 WSL 의 ``/mnt/<드라이브>``(drvfs) 는 7667 줄만 온전히
    남고 5925 줄이 깨졌고, 네이티브 Windows 는 24955 줄이 남고 4269 줄이 깨졌다(락을 두면 셋 다 32000 줄). 깨진 줄은
    ``store.load_records`` 가 소리 없이 건너뛰므로 기록이 원인 표시 없이 사라진다. 여는 것부터 닫는 것까지를 락 안에
    둔다 — 락 밖에서 연 핸들은 drvfs 에서 남이 막 쓴 파일 끝을 모르고 그 자리를 덮었다(같은 실측에서 열기를
    락 밖에 두고 쓰기만 잠갔을 때 31939 줄이 남고 16 줄이 깨졌다).

    키는 ``os.path.abspath(path).casefold()`` — 파일 시스템을 건드리지 않는 문자열 정규화라 상대·절대 표기,
    ``.``·``..``, 대소문자만 다른 철자(대소문자를 가리지 않는 drvfs·NTFS 에서는 같은 파일)가 한 락으로 모인다.
    대소문자를 가리는 곳에서 이름만 대소문자로 다른 두 파일은 한 락을 같이 쓸 뿐이다(차례가 늘 뿐 틀리지 않는다).
    symlink·하드링크로 같은 파일을 가리키는 다른 경로는 다른 키가 된다 — 접으려면 덧붙일 때마다 경로 마디마다
    ``lstat`` 이 든다(drvfs 에서는 마디마다 왕복). 세션 파일은 그런 별칭이 생기지 않는다: 파일마다 쓰는 주인이 하나이고
    경로를 한 세션 폴더에서 짓는다(history.jsonl·turns.jsonl·failures.jsonl 은 그 ctx 의 ``session_dir``,
    concurrency.jsonl·verbose.jsonl 은 모듈의 경로 하나, scopes.jsonl 은 렌더러의 경로 하나).

    락이 64 개로 고정인 까닭: 경로마다 락을 두면 세션이 길수록 쌓인다(스킬·에이전트 폴더마다 history.jsonl). 다른
    파일 둘이 한 락에 걸리면 잠깐 줄을 설 뿐이다. 프로세스 안만 덮는다 — 세션 하나는 프로세스 하나다. 락 안에서는
    열기·쓰기·닫기(와 실패 때 ``mkdir``)뿐이라 이 락은 늘 가장 안쪽이다 — 다른 락을 잡지 않는다.
    """
    key = os.path.abspath(path).casefold()
    return _APPEND_LOCKS[hash(key) % _APPEND_LOCK_STRIPES]


def append_line(path: Path, line: str) -> None:
    """``line``(개행 미포함) 을 JSONL 로그에 append — 같은 파일로의 덧붙이기는 차례로(:func:`_append_lock`).

    mkdir 는 실패 시에만 — history.jsonl 의 외부-정리 복구 가드를
    일반화한 것 (원 위치: context.manager v4.39.0). 다시 여는 길도 락 안이다.
    """
    path = Path(path)
    data = line + "\n"
    with _append_lock(path):
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(data)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(data)
