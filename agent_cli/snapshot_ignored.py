"""gitignore 된 것의 크기 — 스냅샷에서 뺄 것과, 오래 걸린 스냅샷의 까닭 (docs/snapshot/DESIGN.md §10).

스냅샷은 `.gitignore` 를 무시하고 전부 담는다. 여기는 그중 무시된 것이 무엇이고 얼마나 큰지만 안다 —
세는 단위(*항목*)는 `.gitignore` 가 그 자체를 무시하는 **가장 바깥 폴더**, 그리고 그런 폴더 밖의 무시된
파일 하나다. 안의 것이 우연히 모두 무시됐을 뿐인 폴더(``out/`` 에 ``*.bin`` 만 있다)는 항목이 아니다 —
빼면 거기 새로 생긴 무시되지 않은 파일까지 스냅샷에서 빠진다.

항목 경로는 워크스페이스 기준, ``/`` 로 나누고 폴더도 끝에 ``/`` 를 붙이지 않는다. 무엇을 뺄지·언제 말할지는
`snapshot.py` 가 정한다(이 모듈은 아무것도 고치지 않는다)."""

from __future__ import annotations

import os
import stat
import subprocess
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import NamedTuple

MB = 1024 * 1024
#: 한 번에 세는 파일 수 — 이만큼마다 다른 항목으로 넘어가고 시각을 본다
_CHUNK = 500


class Size(NamedTuple):
    """항목 하나의 크기 — ``exact`` 가 거짓이면 다 세기 전에 멈췄다(적어도 ``bytes``)."""

    bytes: int
    exact: bool


#: ``IO_REPARSE_TAG_MOUNT_POINT`` — `stat` 모듈의 상수는 Windows 에만 있다
_JUNCTION_TAG = 0xA0000003


class LeftOut:
    """스냅샷에서 뺀 항목들 — "이 경로가 그 안인가" 를 묻는 한 자리. ``fold`` 면 대소문자를 가리지 않는다(그런 디스크에서
    ``Data`` 와 ``data`` 는 같은 폴더다). 항목이 수천 개여도 경로마다 윗 폴더 수만큼만 본다."""

    def __init__(self, entries: Iterable[str], fold: bool = False):
        self.entries = tuple(dict.fromkeys(entries))
        self._fold = fold
        self._by_key = {self._key(e): e for e in self.entries}

    def _key(self, path: str) -> str:
        return path.casefold() if self._fold else path

    def __bool__(self) -> bool:
        return bool(self.entries)

    def covering(self, path: str) -> str | None:
        """``path`` 를 담은(또는 바로 그) 항목 — 없으면 None."""
        key = self._key(path)
        while key:
            if key in self._by_key:
                return self._by_key[key]
            key = key.rpartition("/")[0]
        return None

    def below(self, path: str) -> tuple[str, ...]:
        """``path`` 폴더 안의 항목."""
        top = self._key(path) + "/"
        return tuple(e for e in self.entries if self._key(e).startswith(top))

    def within(self, path: str) -> LeftOut:
        """``path`` 폴더 안의 항목을 그 폴더 기준으로."""
        return LeftOut((e[len(path) + 1 :] for e in self.below(path)), self._fold)


def is_junction(p: Path | str) -> bool:
    """Windows 의 디렉터리 정션인가. git 은 링크로 보지 않고 그 너머를 지우고 쓰며, 파이썬도 링크라고 하지 않는다."""
    try:
        return getattr(os.lstat(p), "st_reparse_tag", 0) == _JUNCTION_TAG
    except OSError:
        return False


def _on_disk(p: Path) -> tuple[tuple[int, int], bool] | None:
    """디스크의 그것 — ``(신원, 폴더인가)``. 심볼릭 링크는 따라가지 않고(git 도 링크를 치우고 쓴다), 정션은 git 처럼
    가리키는 폴더로 본다. 없으면 None."""
    try:
        st = p.lstat()
    except OSError:
        return None
    if not stat.S_ISLNK(st.st_mode):
        try:
            st = p.stat()
        except OSError:
            pass  # 따라갈 수 없어도 거기 있는 것이다
    return (st.st_dev, st.st_ino), stat.S_ISDIR(st.st_mode)


def is_folder(p: Path) -> bool:
    """폴더인가 — 심볼릭 링크는 폴더를 가리켜도 아니다."""
    here = _on_disk(p)
    return here is not None and here[1]


def _same_name(a: str, b: str) -> bool:
    fa, fb = (unicodedata.normalize("NFC", s).casefold() for s in (a, b))
    return fa == fb


def destroyed_by(
    root: Path, files: list[str], entries: tuple[str, ...]
) -> tuple[str, str] | None:
    """``files`` 를 디스크에 쓰면 덮이거나 지워지는 항목(``entries`` 가운데) — ``(파일, 항목)``, 없으면 None.

    git 은 파일을 놓을 자리에 폴더가 있으면 그 폴더를 통째로 지운다. 이름이 아니라 **디스크의 같은 것인지**로 본다 —
    대소문자나 유니코드 꼴을 가리지 않는 파일 시스템에서는 다른 이름이 같은 폴더다. 디스크에 없는 항목은 잃을 것이
    없다. 파일 항목은 이름도 본다(하드 링크는 신원만 같다 — git 은 링크를 끊고 새로 쓴다). 따라갈 수 없는 정션이면 항목
    대신 그 정션 — 어디인지 모르고, git 도 거기에는 쓰지 못한다."""
    kept: dict[tuple[int, int], str] = {}
    above: dict[tuple[int, int], str] = {}
    for e in entries:
        here = _on_disk(root / e)
        if here is None:
            continue
        kept[here[0]] = e
        for up in Path(e).parents[:-1]:
            d = _on_disk(root / up)
            if d is not None:
                above[d[0]] = e
    seen: dict[str, tuple[tuple[int, int], bool] | None] = {}
    for f in files if kept else []:
        parts = f.split("/")
        for n in range(1, len(parts) + 1):
            p = "/".join(parts[:n])
            if p not in seen:
                seen[p] = _on_disk(root / p)
                if is_junction(root / p):  # 항목 **안의** 폴더를 가리킬 수도 있다
                    try:
                        target = Path(os.path.realpath(root / p))
                    except OSError:  # 가리키던 폴더가 파일이 됐다
                        return f, p
                    for up in target.parents:
                        d = _on_disk(up)
                        if d is not None and d[0] in kept:
                            return f, kept[d[0]]
            here = seen[p]
            if here is None:
                break  # 여기부터 디스크에 없다
            e = kept.get(here[0])
            if e is not None and (here[1] or _same_name(p, e)):
                return f, e
            if n == len(parts) and here[0] in above:
                return f, above[here[0]]
    return None


def ignored_entries(
    git: Callable[..., subprocess.CompletedProcess],
    exclude_dirs: tuple[str, ...],
    no_index: Path,
    *,
    timeout: float = 300,
) -> list[str]:
    """워크스페이스의 무시된 항목. ``git`` 은 스냅샷 저장소의 git 이라 `.git/info/exclude` 는 보지 않고, 전역 ignore 는
    ``core.excludesFile`` 로 끈다(전역 설정이 없어도 git 은 ``~/.config/git/ignore`` 를 읽는다). ``no_index`` 는 **없는**
    색인 파일의 경로다: 스냅샷 색인은 무시된 것까지 담아, 그대로 물으면 아무것도 "추적 안 됨" 이 아니다. 무시된 폴더 안은
    git 이 걷지 않는다. UTF-8 이 아닌 이름은 surrogateescape 로 든다(git 에 되돌려 주면 같은 바이트다)."""
    no_global = ("-c", "core.excludesFile=/dev/null")
    r = git(
        *no_global,
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--directory",
        "-z",
        env={"GIT_INDEX_FILE": str(no_index)},
        timeout=timeout,
        errors="surrogateescape",
    )
    found = [
        p.rstrip("/")
        for p in r.stdout.split("\0")
        if p and not any(part in exclude_dirs for part in p.rstrip("/").split("/"))
    ]
    if r.returncode != 0 or not found:
        return []
    # 폴더 항목 가운데 그 자체가 무시된 것만 — 나머지는 안의 것이 따로 나와 있다. 끝의 ``/`` 는 떼고 묻는다: 붙이면
    # ``data/*`` 가 ``data/`` 자신에게도 맞아, ``!data/*.md`` 로 되살린 파일까지 폴더째 빠진다. 앞의 ``./`` 는 ``:`` 로
    # 시작하는 이름이 magic 으로 읽히지 않게 한다
    r = git(
        *no_global,
        "check-ignore",
        "--no-index",
        "-z",
        "--stdin",
        input="".join(f"./{p}\0" for p in found),
        timeout=timeout,
        errors="surrogateescape",
    )
    return sorted(p[2:] for p in r.stdout.split("\0") if p)


def _bytes(top: Path, exclude_dirs: tuple[str, ...]) -> Iterator[int]:
    """``top`` 아래 스냅샷이 담는 파일의 크기를 조금씩 — 제외 폴더와 git 저장소 안은 세지 않는다(담지 않는다)."""
    if not top.is_dir() or top.is_symlink():
        yield _file_size(top)
        return
    stack, got, n = [str(top)], 0, 0
    while stack:
        cur = stack.pop()
        if os.path.lexists(os.path.join(cur, ".git")):
            continue
        try:
            with os.scandir(cur) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        if e.name not in exclude_dirs:
                            stack.append(e.path)
                    else:
                        got += _file_size(e)
                    n += 1
                    if n % _CHUNK == 0:
                        yield got
                        got = 0
        except OSError:
            continue  # 못 읽는 폴더 — 스냅샷도 담지 못한다
    yield got


def _file_size(f: os.DirEntry | Path) -> int:
    try:
        return f.stat(follow_symlinks=False).st_size
    except OSError:
        return 0


def measure(
    root: Path,
    entries: list[str],
    exclude_dirs: tuple[str, ...],
    *,
    stop_above: int | None = None,
    deadline: float | None = None,
) -> dict[str, Size]:
    """항목마다 크기. 항목들을 **번갈아** 센다 — ``deadline``(``time.monotonic``)에 멈춰도 첫 항목 하나에 시간을 다 쓰지
    않아 "가장 큰 것" 이 뜻을 지닌다. ``stop_above`` 를 넘은 항목은 더 세지 않는다."""
    total = dict.fromkeys(entries, 0)
    done: set[str] = set()
    turns = deque((e, _bytes(root / e, exclude_dirs)) for e in entries)
    while turns and (deadline is None or time.monotonic() < deadline):
        e, walk = turns.popleft()
        got = next(walk, None)
        if got is None:
            done.add(e)
            continue
        total[e] += got
        if stop_above is None or total[e] <= stop_above:
            turns.append((e, walk))
    return {e: Size(n, e in done) for e, n in total.items()}


def size_text(size: Size) -> str:
    n = size.bytes / MB
    text = f"{n / 1024:.1f} GB" if n >= 1024 else f"{n:.0f} MB"
    return text if size.exact else f"at least {text}"


def printable(entry: str) -> str:
    """화면·모델에게 보일 이름 — UTF-8 이 아닌 바이트는 ``?`` 로."""
    return entry.encode("utf-8", "replace").decode("utf-8")


def entry_names(entries: tuple[str, ...], limit: int = 3) -> str:
    """항목들의 이름 — ``limit`` 개까지, 나머지는 수로."""
    text = ", ".join(f"`{printable(e)}`" for e in entries[:limit])
    more = len(entries) - limit
    return f"{text} and {more} more" if more > 0 else text
