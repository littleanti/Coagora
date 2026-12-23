"""워크스페이스 스냅샷 — git 그림자 저장소 (docs/snapshot/DESIGN.md, v10.36.0).

"손대기 전에 백업하라" 는 지시는 로컬 35B 급이 무시한다(0/5). 그래서 **구조**로
푼다: 하니스가 런 시작과 변경 도구 호출 직전마다 작업 디렉터리를 커밋해 두고,
모델에겐 "망쳤으면 `snapshot` 도구(mode restore)" 만 알린다(어댑터 흉내 실험:
db-wal 0/5 → 2/3, 세 trial 모두 안내대로 복구). 복구는 네이티브 도구
(``tools/snapshot_tool.py``)다 — 쉘로 우리 CLI 를 치게 하는 안은 PATH 에 기대고
도구와 중복이라 출시 전에 뺐다.

**그림자 저장소**: 저장소(`GIT_DIR`)는 `.agent-cli/snapshot.git`(bare), 작업 트리
(`GIT_WORK_TREE`)는 워크스페이스. 워크스페이스에 `.git` 이 생기지 않고, 이미
저장소여도 그 index·HEAD·히스토리를 건드리지 않는다.

git 의 두 가지 성질이 설계를 정한다(실측):
- ``add --force`` 는 ``info/exclude`` 까지 무시한다 — 워크스페이스의 ``.gitignore``
  를 무시하려고 ``--force`` 를 쓰므로, 우리 제외 목록은 **pathspec** ``:(exclude)``
  로 건다.
- 작업 트리 안의 다른 git 저장소는 gitlink(커밋 sha 하나)로만 기록되고 그 안의
  파일은 ``add`` 가 거부한다(``Pathspec … is in submodule``). 하위 저장소는
  HEAD·dirty 목록만 기록하고, 복구 안내에서 "그 저장소의 git 으로" 라고 가른다.

모든 git 호출은 사용자 설정을 보지 않는다(``GIT_CONFIG_GLOBAL=/dev/null``,
``GIT_CONFIG_NOSYSTEM=1``) — gpgsign·hooksPath·autocrlf·safe.directory 가
한꺼번에 무력화되고, 작성자는 고정(하니스 내부 커밋이다).

**v10.80.0 수리 (docs/snapshot/DESIGN.md §6, 벤치 716 trial 실측)**: 모델은 과제문의
절대 경로(``/app/main.db-wal``)를 그대로 넣는데 ``<commit>:<path>`` 문법은 트리 기준
상대 경로만 받아 후보가 전부 걸러졌다(restore 실패 59건 중 52건). 경로는 ``_relative``
가 워크스페이스 기준으로 정규화한다. 저장소는 세션을 넘어 이어지므로(의도된 성질 —
사용자 결정) 세션 시작 커밋은 비어도 찍어 경계로 삼고 라벨에 세션 id 를 둔다. 복구
결과에는 "어느 스냅샷까지 멀쩡했고 어느 스냅샷에서 달라졌나" 를 붙여, 같은 명령을
다시 돌려 다시 망치는 반복(financial 33회 호출)을 끊는다.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import NamedTuple

from agent_cli.snapshot_ignored import (
    MB,
    LeftOut,
    Size,
    destroyed_by,
    entry_names,
    ignored_entries,
    is_folder,
    is_junction,
    measure,
    printable,
    size_text,
)
from agent_cli.snapshot_nested import (
    Manifest,
    NestedRepos,
    Notice,
    Verdict,
    entries,
    exclude_pathspec,
    index_paths_to_untrack,
    notice_text,
    parse_index,
    parse_ls_tree,
    parse_numstat,
    parse_raw,
    repository_replaced_by,
)

#: 제외 디렉터리 — 어느 깊이든. ``.git`` 은 git 이 알아서 안 담는다(하위 저장소는 gitlink).
EXCLUDE_DIRS: tuple[str, ...] = (".agent-cli", "node_modules", "__pycache__", ".venv")
SNAPSHOT_DIR_NAME = "snapshot.git"
_AUTHOR = ("agent-cli snapshot", "snapshot@agent-cli")
#: 직전에 체크포인트를 찍는 도구 — 내장 훅(``hooks/builtin/10_snapshot.py``)이 보고,
#: 모델에게 가는 문구(시스템 섹션·도구 설명)도 여기서 나온다(한 곳).
MUTATING_TOOLS: tuple[str, ...] = ("shell", "edit_file", "write_file")
MUTATING_TOOLS_PHRASE = " / ".join(f"`{t}`" for t in MUTATING_TOOLS)
#: 체크포인트 라벨에 붙는 호출 요약의 상한(문자) — "before shell (turn 7): sqlite3 main.db"
LABEL_SUMMARY_CHARS = 60
#: 웹 Changes 패널의 기준점(v10.137.0, docs/snapshot/DESIGN.md §7). 사람이 Clear 를 누르면
#: 그때의 디스크를 커밋으로 찍어 이 ref 로 가리킨다 — HEAD 는 옮기지 않는다(모델의
#: `snapshot` `list` 는 HEAD 로그라 사람의 커밋이 섞이지 않는다). ``-prev`` 는 Undo 한 단계.
BASELINE_REF = "refs/agent-cli/baseline"
BASELINE_PREV_REF = "refs/agent-cli/baseline-prev"
BASELINE_LABEL = "baseline (cleared)"
#: 하위 git 저장소의 기록(docs/snapshot/DESIGN.md §8) — 기준점마다 하나, 기준점 ref 와 짝으로
#: 움직인다: 세션 시작 기준은 ``start/<sid>``(그 세션의 첫 시작에만 남긴다), Clear 기준은
#: ``baseline``(Undo 한 단계 ``baseline-prev``). HEAD 로그에 섞이지 않는 부모 없는 커밋이다.
NESTED_REFS = "refs/agent-cli/nested/"
NESTED_START_PREFIX = NESTED_REFS + "start/"
NESTED_BASELINE_REF = NESTED_REFS + "baseline"
NESTED_BASELINE_PREV_REF = NESTED_REFS + "baseline-prev"
#: 패널의 파일 diff 상한(줄). 사람이 읽는 화면이라 모델 관찰(`tools/_diff.py` 100줄)보다
#: 넉넉하다. 그 모듈의 상수는 못 쓴다 — `tools` 패키지는 import 하면 도구 레지스트리를
#: 통째로 싣고, 이 모듈은 0층이다.
CHANGE_DIFF_MAX_LINES = 1000
#: ``add`` 가 커밋 없는 하위 저장소를 거부하는 줄(``LC_ALL=C`` 로 띄워 언어와 무관) — 경로는
#: 워크스페이스 기준. 한 번에 하나씩 거부하므로 그 경로를 빼고 다시 하되 이만큼까지만.
_UNBORN_ADD_RE = re.compile(
    r"^error: '(.+)/' does not have a commit checked out$", re.MULTILINE
)
ADD_RETRY_MAX = 32
#: 패널 안내 줄에 싣는 git 오류의 상한(문자)
FAILURE_REASON_CHARS = 120
#: 체크포인트가 실패하고 있을 때의 패널 안내 줄 원인(``/api/changes`` ``notices[].cause``)
SNAPSHOT_FAILING = "snapshot_failing"
#: 큰 무시된 폴더를 스냅샷에서 뺐을 때의 패널 안내 줄 원인(docs/snapshot/DESIGN.md §10)
LEFT_OUT = "left_out"
LEFT_OUT_KNOB = "AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB"
#: 뺀 항목을 적는 커밋 본문 한 줄의 머리 — 뒤에 JSON 목록. 라벨(제목)은 그대로다
_LEFT_OUT_TRAILER = "Left-out: "
#: 모델 안내에 이름을 적는 뺀 항목 수 — 나머지는 수로(수천 개면 시스템 프롬프트를 채운다)
LEFT_OUT_NAMED = 10
#: 경로 하나를 글자 그대로 제외하는 pathspec magic
EXCLUDE_ONE = "exclude,literal"
#: 스냅샷이 이보다 오래(초) 걸리면 사람에게 한 줄 — 까닭을 찾는 데는 단계마다 이만큼(초)까지만
SLOW_SNAPSHOT_S = 5.0
SLOW_LOOKUP_STEP_S = 1.0


def _ref_key(session_id: str) -> str:
    """세션 id 를 ref 이름 한 칸으로 — 안전한 글자만이면 그대로, 아니면 그 해시."""
    if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", session_id) and not (
        session_id.endswith(".lock") or ".." in session_id
    ):
        return session_id
    return hashlib.sha1(session_id.encode("utf-8")).hexdigest()


def checkpoint_label(tool: str, turn: int, summary: str = "") -> str:
    """변경 도구 직전 체크포인트의 라벨. ``summary`` 는 그 호출의 요약(명령·경로)이며
    한 줄·상한 안으로 접는다 — 모델이 `list` 만 보고 "망치기 직전" 을 고를 수 있게."""
    head = f"before {tool} (turn {turn})"
    text = " ".join(summary.split())
    if not text:
        return head
    if len(text) > LABEL_SUMMARY_CHARS:
        text = text[: LABEL_SUMMARY_CHARS - 1] + "…"
    return f"{head}: {text}"


@dataclass
class NestedRepo:
    path: str  # 워크스페이스 기준 상대 경로
    head: str
    dirty: list[str] = field(default_factory=list)  # 수정·untracked (상대 경로)


@dataclass
class ChangeReport:
    """Changes 패널 한 번의 셈 — ``files`` 는 바뀐 파일 항목(하위
    저장소 안의 것은 ``repo``, 요약 줄은 ``summary`` 가 더 붙는다), ``repos`` 는 하위 저장소
    그룹의 머리, ``notices`` 는 안내 줄."""

    files: list[dict]
    repos: list[dict] = field(default_factory=list)
    notices: list[dict] = field(default_factory=list)


@dataclass
class SnapshotStats:
    seconds: float = 0.0
    #: 체크포인트가 실패하고 있으면 첫 실패 시각(epoch 초)과 마지막 이유 — 성공하면 지운다
    failing_since: int = 0
    failure: str = ""


class DiskTree(NamedTuple):
    """지금 디스크의 트리(:meth:`GitSnapshot._disk_tree`) — ``unborn`` 은 커밋이 없어 뺀 하위
    저장소, ``error`` 는 트리를 못 만든 이유(그때 ``tree`` 는 None)."""

    tree: str | None
    unborn: list[str]
    error: str


def git_error_line(what: str, r: subprocess.CompletedProcess) -> str:
    """git 실패의 짧은 이유 — ``"git add: <첫 오류 줄>"``(``error:``·``fatal:`` 머리는 뗀다)."""
    for ln in r.stderr.splitlines():
        ln = ln.strip()
        if ln:
            for head in ("error: ", "fatal: "):
                if ln.startswith(head):
                    ln = ln[len(head) :]
                    break
            if len(ln) > FAILURE_REASON_CHARS:
                ln = ln[: FAILURE_REASON_CHARS - 1] + "…"
            return f"{what}: {ln}"
    return f"{what}: exit {r.returncode}"


def _left_out_in(body: str) -> tuple[str, ...]:
    """커밋 본문이 적은, 그 스냅샷이 뺀 항목(:meth:`GitSnapshot._message` 가 적는다) — 없으면 빈 튜플."""
    for ln in body.split("\n"):
        if ln.startswith(_LEFT_OUT_TRAILER):
            return tuple(json.loads(ln[len(_LEFT_OUT_TRAILER) :]))
    return ()


def failing_notice_text(since: int, why: str) -> str:
    """체크포인트가 실패하고 있을 때의 패널 안내 줄(사용자 표면 — 영어)."""
    at = time.strftime("%H:%M", time.localtime(since))
    return (
        f"Snapshots have been failing since {at} ({why}). Files changed after that "
        "may be missing from this list and cannot be restored."
    )


#: 저장소가 서지 못한 까닭 — 닫힌 어휘(v10.144.2). 발생 지점이 정하고, 사람에게 보일
#: 문장은 웹 서버의 표 한 곳이 정한다(원문 문자열로 가르지 않는다).
#: ``disabled`` 노브로 끔 · ``git_missing`` git 실행 파일 없음 · ``git_broken`` git 이
#: 돌지 않음 · ``init_failed`` 저장소를 못 만듦 · ``unreadable`` 저장소는 있으나 셀 수 없음.
OFF_CAUSES: tuple[str, ...] = (
    "disabled",
    "git_missing",
    "git_broken",
    "init_failed",
    "unreadable",
)


def _probe_git() -> tuple[str | None, str]:
    """``(cause, 문장)`` — 쓸 수 있으면 cause 가 None 이고 문장은 ``git --version``."""
    exe = shutil.which("git")
    if not exe:
        return "git_missing", "git not found"
    try:
        out = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, timeout=10, check=False
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return "git_broken", f"git --version failed: {exc}"
    return None, out


def git_available() -> tuple[bool, str]:
    cause, why = _probe_git()
    return cause is None, why


class GitSnapshot:
    """세션당 하나 — 모든 루프(main·상주·스킬·일회성)의 훅이 같은 인스턴스를 부른다."""

    def __init__(
        self,
        workspace: Path,
        *,
        git_dir: Path | None = None,
        min_interval_s: float = 10.0,
        file_max_bytes: int = -1,
        file_count_max: int = -1,
        ignored_max_bytes: int = -1,
        exclude_dirs: tuple[str, ...] = EXCLUDE_DIRS,
    ):
        self.workspace = Path(workspace).resolve()
        self.git_dir = (
            Path(git_dir).resolve()
            if git_dir
            else self.workspace / ".agent-cli" / SNAPSHOT_DIR_NAME
        )
        self.min_interval_s = min_interval_s
        self.file_max_bytes = file_max_bytes
        self.file_count_max = file_count_max
        self.ignored_max_bytes = ignored_max_bytes
        #: 이 세션의 스냅샷이 담지 않는 큰 무시된 폴더·파일(워크스페이스 기준 경로) — ``init`` 이 한 번 정한다
        self.left_out: tuple[str, ...] = ()
        self.exclude_dirs = tuple(exclude_dirs)
        self.enabled = False
        self.reason = "not initialised"
        self.off_cause: str | None = (
            None  # init 실패의 까닭(``OFF_CAUSES``) — 성공이면 None
        )
        self.nested: list[NestedRepo] = []
        self.stats = SnapshotStats()
        self.per_turn = True  # 파일 수 상한을 넘으면 시작 스냅샷만
        self._lock = threading.Lock()
        self._last_checkpoint = 0.0
        self._big_files: list[str] = []
        self._slow_said = False
        self.session_id: str | None = None  # 기준점(세션 시작 커밋)을 찾는 열쇠
        self._nested = NestedRepos(
            self.workspace,
            ours=self._git,
            base_env=self._env,
            tmp_dir=self.git_dir,
            exclude_dirs=self.exclude_dirs,
            file_max_bytes=file_max_bytes,
        )

    # ── git plumbing ─────────────────────────────────────────

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.update(
            {
                "GIT_DIR": str(self.git_dir),
                "GIT_WORK_TREE": str(self.workspace),
                # 사용자 전역/시스템 설정 차단 — 어느 머신에서나 같은 동작
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": _AUTHOR[0],
                "GIT_AUTHOR_EMAIL": _AUTHOR[1],
                "GIT_COMMITTER_NAME": _AUTHOR[0],
                "GIT_COMMITTER_EMAIL": _AUTHOR[1],
                "GIT_TERMINAL_PROMPT": "0",
                # 하위 저장소의 색인을 쓰지 않는다 — gitlink 를 담는 `add` 는 그 저장소에
                # `status` 를 띄우고, 그 status 는 stat 이 바뀐 파일을 보면 그쪽 색인을 고쳐
                # 쓴다(실측, docs/snapshot/DESIGN.md §8). 우리 저장소의 필수 잠금은 그대로다
                "GIT_OPTIONAL_LOCKS": "0",
            }
        )
        return env

    def _git(
        self,
        *args: str,
        timeout: float = 300,
        env: dict[str, str] | None = None,
        input: str | None = None,
        errors: str | None = None,
    ) -> subprocess.CompletedProcess:
        """``env`` 는 덧붙일 변수(임시 색인 ``GIT_INDEX_FILE`` 등), ``input`` 은 표준 입력, ``errors`` 는 UTF-8 이
        아닌 이름을 읽는 법."""
        return subprocess.run(
            ["git", "-c", "safe.directory=*", "-c", "core.hooksPath=/dev/null", *args],
            cwd=str(self.workspace),
            env={**self._env(), **(env or {})},
            input=input,
            capture_output=True,
            text=True,
            errors=errors,
            timeout=timeout,
            check=False,
        )

    def _pathspec(self) -> list[str]:
        """체크포인트와 Changes 셈의 ``add`` 범위 — 하위 저장소와 같은 제외(``exclude_pathspec``)에 큰 파일, 뺀 항목."""
        spec = exclude_pathspec(self.exclude_dirs)
        for f in self._big_files:
            spec.append(f":(exclude){f}")
        magic = "exclude,icase,literal" if self._folds(self.left_out) else EXCLUDE_ONE
        return spec + [f":({magic}){e}" for e in self.left_out]

    # ── 큰 무시된 폴더 빼기 (docs/snapshot/DESIGN.md §10) ──
    # 뺀 것은 "없다" 가 아니라 "모른다" 다. 그래서 스냅샷마다 무엇을 뺐는지 본문에 적고, 되돌리기와 비교는 지금 뺀 것과
    # 그 스냅샷이 뺀 것을 모두 건너뛴다 — 되돌렸다고도 지워졌다고도 새로 생겼다고도 말하지 않는다.

    @cached_property
    def _ignores_case(self) -> bool:
        """작업 디렉터리의 파일 시스템이 대소문자를 가리지 않는가 — ``git init`` 이 재어 둔 값."""
        r = self._git("config", "--type=bool", "core.ignorecase")
        return r.stdout.strip() == "true"

    def _folds(self, entries: tuple[str, ...]) -> bool:
        return bool(entries) and self._ignores_case

    @staticmethod
    def _spec(path: str, gone: LeftOut) -> list[str]:
        """모델·사람이 준 경로를 git 에 넘기는 꼴. git 은 경로를 **패턴**으로 읽는다(``*.csv``·``:/``) — 뺀 것(``gone``)이
        있으면 글자 그대로 넘긴다: 우리가 검사한 경로와 git 이 보는 경로가 같아야 한다. 없으면 종전 그대로(패턴도 된다)."""
        return ["--", f":(literal){path}" if gone else path]

    def literal_note(self, gone: LeftOut | None = None) -> str:
        """찾은 것이 없을 때 붙일 말 — 뺀 것(없이 부르면 이 세션의)이 있어 경로를 패턴으로 읽지 않는다. 없으면 ""."""
        gone = self._gone(None) if gone is None else gone
        if not gone:
            return ""
        return (
            " `path` is taken literally, not as a pattern, while something is left out "
            f"of the snapshots ({entry_names(gone.entries)})."
        )

    def _find_left_out(self) -> tuple[str, ...]:
        """상한을 넘는 무시된 항목(`snapshot_ignored`). 상한이 없으면(기본) 걷지 않는다."""
        if self.ignored_max_bytes < 0:
            return ()
        sizes = measure(
            self.workspace,
            self._ignored(),
            self.exclude_dirs,
            stop_above=self.ignored_max_bytes,
        )
        return tuple(e for e, s in sizes.items() if s.bytes > self.ignored_max_bytes)

    def _ignored(self, **kw) -> list[str]:
        return ignored_entries(
            self._git, self.exclude_dirs, self.git_dir / "index.none", **kw
        )

    def _left_out_of(self, commit: str) -> tuple[str, ...]:
        """그 스냅샷이 뺀 항목. ``commit`` 은 우리가 푼 커밋이다(모델이 준 글을 그대로 넣지 않는다 — 옵션으로 읽힌다)."""
        return _left_out_in(self._git("log", "-1", "--format=%b", commit).stdout)

    def _gone(self, commit: str | None) -> LeftOut:
        """지금이나 그 스냅샷(None 이면 지금만)이 뺀 항목 모두."""
        entries = (*self.left_out, *(self._left_out_of(commit) if commit else ()))
        return LeftOut(entries, self._folds(entries))

    def _message(self, label: str) -> tuple[list[str], str | None]:
        """커밋 메시지의 ``(인자, 표준 입력)`` — 뺀 것이 있으면 본문에 적는다(수천 개면 인자 하나의 길이를 넘는다)."""
        if not self.left_out:
            return ["-m", label], None
        body = _LEFT_OUT_TRAILER + json.dumps(self.left_out)
        return ["-F", "-"], f"{label}\n\n{body}\n"

    def left_out_text(self, path: str, base: str | None = None) -> str:
        """``path``(워크스페이스 기준)가 지금(또는 ``base`` 스냅샷이) 뺀 것이면 그 사실 한 문장, 아니면 ""."""
        hit = self._gone(base).covering(Path(path).as_posix())
        if hit is None:
            return ""
        return (
            f"{path!r} is not in the snapshots: `{printable(hit)}` is ignored by .gitignore and "
            f"was over the size limit ({LEFT_OUT_KNOB}), so it is left out. Nothing "
            "can be compared or restored there."
        )

    def _kept_dirs(self, root: str, dirs: list[str]) -> list[str]:
        """워크스페이스를 걷는 셈이 들어갈 폴더 — 제외 폴더와 뺀 항목이 아닌 것."""
        out = [d for d in dirs if d not in self.exclude_dirs]
        if self.left_out:
            here = Path(root).relative_to(self.workspace)
            left = set(self.left_out)
            out = [d for d in out if (here / d).as_posix() not in left]
        return out

    def slow_line(self, seconds: float) -> str:
        """스냅샷이 ``seconds`` 걸렸다 — 오래면 사람에게 보일 한 줄(가장 큰 무시된 폴더와 노브), 아니면 "". 세션에
        한 번만 말한다. 폴더를 찾는 시간은 묶여 있다(``SLOW_LOOKUP_STEP_S`` 씩 세 단계) — 다 세지 못하면 "at least"."""
        if seconds <= SLOW_SNAPSHOT_S:
            return ""
        with self._lock:
            if self._slow_said:
                return ""
            self._slow_said = True
        head = f"📸 Snapshot took {seconds:.0f} s"
        try:
            biggest = self._largest_ignored()
        except (OSError, subprocess.SubprocessError):  # 1초 안에 못 찾았다
            return (
                f"{head}. {LEFT_OUT_KNOB}=<MB> leaves ignored folders and files "
                "larger than that out, from the next session on."
            )
        if biggest is None:
            return f"{head}."
        name, size = biggest
        kind = "folder" if (self.workspace / name).is_dir() else "file"
        return (
            f"{head} — the largest ignored {kind} in it is `{printable(name)}` "
            f"({size_text(size)}). {LEFT_OUT_KNOB}=<MB> leaves ignored folders and "
            "files larger than that out, from the next session on."
        )

    def _largest_ignored(self) -> tuple[str, Size] | None:
        """스냅샷에 담기는 가장 큰 무시된 항목 — 없으면 None. 목록을 시간 안에 못 얻으면 git 의 예외가 그대로 난다."""
        found = self._ignored(timeout=SLOW_LOOKUP_STEP_S)
        sizes = measure(
            self.workspace,
            [e for e in found if e not in self.left_out],
            self.exclude_dirs,
            deadline=time.monotonic() + SLOW_LOOKUP_STEP_S,
        )
        name = max(sizes, key=lambda e: sizes[e].bytes, default=None)
        return (name, sizes[name]) if name and sizes[name].bytes else None

    def _align_index_with_repos(self, env: dict[str, str] | None = None) -> None:
        """스냅샷 색인(``env`` 의 ``GIT_INDEX_FILE`` — 없으면 실제 색인)의 저장소 경계를 디스크와
        맞춘다(docs/snapshot/DESIGN.md §9): ``.git`` 이 사라진 gitlink 를 빼고(그러면 ``add`` 가
        안 파일을 담는다), 일반 파일로 담던 폴더가 커밋 있는 저장소가 됐으면 그 아래 항목을
        뺀다(그러면 ``add`` 가 gitlink 로 담는다 — 디스크·그 저장소는 그대로). 스냅샷에서 빼기로 한 항목(``left_out``)도
        뺀다 — 앞 세션이 담아 둔 옛 판이 색인에 남으면 새 스냅샷이 그것을 지금 내용이라고 담는다. 색인만 고친다 —
        HEAD·히스토리 불변. 실제 색인이면 부르는 쪽이 ``_lock`` 을 쥔다."""
        r = self._git("ls-files", "--stage", "-z", env=env)
        if r.returncode != 0:
            return
        index = parse_index(r.stdout)
        drop = index_paths_to_untrack(
            index,
            self._nested.is_repo,
            lambda rel: self._nested.head(rel) is not None,
        )
        if self.left_out:
            gone = self._gone(None)
            drop += [p for p, _ in index if gone.covering(p) is not None]
        if drop:
            self._git(
                "update-index",
                "--force-remove",
                "-z",
                "--stdin",
                env=env,
                input="".join(p + "\0" for p in drop),
            )

    def _stage_workspace(
        self, env: dict[str, str] | None = None
    ) -> tuple[str, list[str]]:
        """``add -A --force`` — 커밋 없는 하위 저장소(``'<p>/' does not have a commit checked
        out``)는 **그 호출에서만** pathspec 에서 빼고 다시 한다. 실패 메시지가 곧 목록이라 미리
        걷지 않는다(평소 비용 0). 반환 ``(실패 이유 또는 "", 뺀 경로)``."""
        unborn: list[str] = []
        for _ in range(ADD_RETRY_MAX + 1):
            spec = [*self._pathspec(), *(f":({EXCLUDE_ONE}){p}" for p in unborn)]
            how, names = ["--", *spec], None
            if self.left_out:  # 수천 개면 명령줄이 넘친다 — 표준 입력으로(git 2.25+)
                how = ["--pathspec-from-file=-", "--pathspec-file-nul"]
                names = "\0".join(spec) + "\0"
            r = self._git(
                "add",
                "-A",
                "--force",
                *how,
                env={**(env or {}), "LC_ALL": "C"},
                input=names,
                errors="surrogateescape",
            )
            if r.returncode == 0:
                return "", unborn
            new = [p for p in _UNBORN_ADD_RE.findall(r.stderr) if p not in unborn]
            if not new:
                break
            unborn += new
        return git_error_line("git add", r), unborn

    def _note_checkpoint(self, failure: str) -> None:
        """체크포인트 결과를 ``stats`` 에 — 실패면 이유와 첫 실패 시각, 성공(변경 없음 포함)이면 지운다."""
        if failure:
            self.stats.failure = failure
            if not self.stats.failing_since:
                self.stats.failing_since = int(time.time())
        else:
            self.stats.failure, self.stats.failing_since = "", 0

    # ── lifecycle ────────────────────────────────────────────

    def init(self, session_id: str | None = None) -> bool:
        """저장소 준비 + 하위 저장소 스캔 + 시작 커밋. 실패는 ``reason`` 에.

        시작 커밋은 변경이 없어도(빈 워크스페이스여도) 찍는다 — 저장소가 세션을 넘어
        이어지므로 `list` 에서 세션의 경계가 되고, 라벨이 세션 id 를 말한다."""
        self.session_id = session_id
        cause, why = _probe_git()
        if cause is not None:
            self.enabled, self.reason, self.off_cause = False, why, cause
            return False
        t0 = time.monotonic()
        try:
            if not (self.git_dir / "HEAD").exists():
                self.git_dir.parent.mkdir(parents=True, exist_ok=True)
                # init 은 GIT_DIR/GIT_WORK_TREE 없이 — 둘이 env 에 있으면 git 이
                # "GIT_WORK_TREE not allowed without GIT_DIR" 로 거부한다(실측).
                env = {
                    k: v
                    for k, v in self._env().items()
                    if k not in ("GIT_DIR", "GIT_WORK_TREE")
                }
                r = subprocess.run(
                    ["git", "init", "--bare", "-q", str(self.git_dir)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                if r.returncode != 0:
                    self.enabled, self.reason, self.off_cause = (
                        False,
                        f"git init failed: {r.stderr.strip()}",
                        "init_failed",
                    )
                    return False
            self.left_out = self._find_left_out()
            self.nested = self._scan_nested()
            self.enabled = True
            self._apply_caps()
            label = "session start" + (f" ({session_id})" if session_id else "")
            start = self.checkpoint(label, force=True, allow_empty=True)
            self._record_session_start(start)
            self.stats.seconds = time.monotonic() - t0
            self.reason = "ok"
            return True
        except (OSError, subprocess.SubprocessError) as exc:
            self.enabled, self.reason = False, f"{type(exc).__name__}: {exc}"
            self.off_cause = "init_failed"
            return False

    def _apply_caps(self) -> None:
        """상한 장치 — 기본 무제한. 파일 수를 넘으면 턴 단위 체크포인트를 끄고,
        크기를 넘는 파일은 pathspec 으로 뺀다(한 번 걷는 비용은 상한이 켜졌을 때만)."""
        if self.file_max_bytes < 0 and self.file_count_max < 0:
            return
        count, big = 0, []
        for root, dirs, files in os.walk(self.workspace):
            dirs[:] = [d for d in self._kept_dirs(root, dirs) if d != ".git"]
            for name in files:
                count += 1
                if self.file_max_bytes >= 0:
                    p = Path(root) / name
                    try:
                        if p.stat().st_size > self.file_max_bytes:
                            big.append(str(p.relative_to(self.workspace)))
                    except OSError:
                        pass
        self._big_files = big
        if self.file_count_max >= 0 and count > self.file_count_max:
            self.per_turn = False

    def _scan_nested(self) -> list[NestedRepo]:
        found: list[NestedRepo] = []
        for root, dirs, files in os.walk(self.workspace):
            dirs[:] = self._kept_dirs(root, dirs)
            if Path(root) != self.workspace and (".git" in dirs or ".git" in files):
                rel = str(Path(root).relative_to(self.workspace))
                found.append(self._describe_nested(root, rel))
                dirs[:] = []  # 저장소 안은 더 안 들어간다
                continue
            if ".git" in dirs:
                dirs.remove(".git")
        return found

    def _describe_nested(self, abs_dir: str, rel: str) -> NestedRepo:
        """하위 git 으로 읽기만(``snapshot_nested`` — 잠금 없는 읽기)."""
        head = self._nested.head(rel) or "(no commits)"
        return NestedRepo(path=rel, head=head, dirty=self._nested.dirty(rel))

    def checkpoint(
        self, label: str, *, force: bool = False, allow_empty: bool = False
    ) -> str | None:
        """변경 도구 직전 커밋. 변경이 없으면 None(커밋 없음) — ``allow_empty`` 면 변경이
        없어도 찍는다(세션 시작 경계). 최소 간격 안이면 건너뜀. 실패도 None 이지만 "변경
        없음" 과 달리 ``stats.failing_since``·``failure`` 에 남는다(성공하면 지운다)."""
        if not self.enabled:
            return None
        if not force and not self.per_turn:
            return None
        with self._lock:
            now = time.monotonic()
            if not force and now - self._last_checkpoint < self.min_interval_s:
                return None
            self._last_checkpoint = now
            self._align_index_with_repos()
            failure, _ = self._stage_workspace()
            if failure:
                self._note_checkpoint(failure)
                return None
            if not allow_empty:
                if self.head() is None:
                    staged = self._git("ls-files", "--cached").stdout.strip()
                    if not staged:
                        self._note_checkpoint("")
                        return None
                else:
                    q = self._git("diff", "--cached", "--quiet")
                    if q.returncode == 0:
                        self._note_checkpoint("")
                        return None  # 변화 없음
            args, body = self._message(label)
            c = self._git("commit", "-q", "--allow-empty", *args, input=body)
            if c.returncode != 0:
                self._note_checkpoint(git_error_line("git commit", c))
                return None
            self._note_checkpoint("")
            return self.head()

    # ── queries ──────────────────────────────────────────────

    def head(self) -> str | None:
        r = self._git("rev-parse", "--verify", "-q", "HEAD")
        return r.stdout.strip() or None

    def log(self, limit: int = 20, path: str | None = None) -> list[tuple[str, str]]:
        """최근 스냅샷 (짧은 sha, 라벨). ``path`` 를 주면 그 경로가 바뀐 스냅샷만 —
        모델은 `list` 에 `path` 를 넣어 "이 파일의 판들" 을 기대한다(벤치 18회)."""
        if path:
            return [(sha[1], label) for sha, label in self._touching(path)[:limit]]
        r = self._git("log", f"-{limit}", "--format=%h%x09%s")
        return [
            tuple(ln.split("\t", 1))  # type: ignore[misc]
            for ln in r.stdout.splitlines()
            if "\t" in ln
        ]

    def label(self, commit: str) -> str:
        return self._git("log", "-1", "--format=%s", commit).stdout.strip()

    def relative(self, path: str) -> tuple[str | None, str]:
        """모델이 준 경로를 워크스페이스 기준 상대 경로로 — git 의 ``<commit>:<path>``
        는 트리 기준 상대 경로만 받는다. 절대 경로는 워크스페이스 안이면 받고 밖이면
        분명한 오류, ``./``·``..`` 은 접는다. 반환 ``(경로, 오류)`` 중 하나만 채워진다."""
        raw = path.strip().rstrip("/")
        if not raw:
            return None, "`path` is empty"
        p = Path(raw)
        if p.is_absolute():
            try:
                rel = p.resolve().relative_to(self.workspace)
            except ValueError:
                return (
                    None,
                    f"{raw!r} is outside the working directory {self.workspace}",
                )
            raw = str(rel)
        norm = os.path.normpath(raw)
        if norm == "." or norm == "" or norm.startswith(".."):
            return None, f"{path.strip()!r} is not a path inside the working directory"
        return norm, ""

    def _touching(self, path: str) -> list[tuple[tuple[str, str], str]]:
        """그 경로가 바뀐 스냅샷 ``((sha, 짧은 sha), 라벨)``, 최근 것부터 — 그 경로를 **뺀** 스냅샷은 들지 않는다(거기
        없는 것은 바뀌거나 지워져서가 아니다). 앞 스냅샷과 뺀 것이 다르면 라벨에 그 사실을 붙인다 — 위 폴더나 패턴으로
        물으면 빠지거나 돌아온 것이 바뀐 것처럼 보인다."""
        spec = self._spec(path, self._gone(None))
        r = self._git("log", "--format=%H%x00%h%x00%P%x00%s", *spec)
        left = self._left_out_by_commit()
        posix = Path(path).as_posix()
        out = []
        for rec in r.stdout.split("\n"):
            if "\0" not in rec:
                continue
            sha, short, parent, label = rec.split("\0")
            now, before = left.get(sha, ()), left.get(parent, ())
            if LeftOut(now, self._folds(now)).covering(posix) is not None:
                continue
            gone = tuple(e for e in now if e not in before)
            back = tuple(e for e in before if e not in now)
            if gone:
                label += f" [from here on without {entry_names(gone)}]"
            if back:
                label += f" [{entry_names(back)} taken in again]"
            out.append(((sha, short), label))
        return out

    def _left_out_by_commit(self) -> dict[str, tuple[str, ...]]:
        """무언가를 뺀 스냅샷마다 그 항목 — 한 번에 묻는다."""
        r = self._git("log", "--format=%H%x00%b%x1e", f"--grep=^{_LEFT_OUT_TRAILER}")
        recs = [x.lstrip("\n").split("\0") for x in r.stdout.split("\x1e") if "\0" in x]
        return {sha: _left_out_in(body) for sha, body in recs}

    def commits_touching(self, path: str) -> list[str]:
        return [sha[0] for sha, _ in self._touching(path)]

    def _checkout(self, at: str, rel: str) -> str:
        """그 스냅샷의 ``rel`` 을 디스크로. 반환은 오류(없으면 ""). 지금이나 그 스냅샷이 뺀 것이 있으면
        :meth:`_write_listed` 로만 쓴다."""
        commit = self._rev(at)
        if commit is None and (self.left_out or self._left_out_by_commit()):
            return f"{at!r} is not a snapshot id"  # 무엇을 뺀 스냅샷인지 모른다
        gone = self._gone(commit)
        if commit is not None and gone:
            return self._write_listed(commit, Path(rel).as_posix(), gone)
        files, err = self._would_write(at, rel)
        err = err or self._repository_in_the_way(files)
        if err:
            return err
        r = self._git("checkout", at, "--", rel)
        if r.returncode != 0:
            return r.stderr.strip() or "checkout failed"
        return ""

    def _would_write(self, at: str, rel: str) -> tuple[list[str], str]:
        """``checkout <at> -- <rel>`` 이 쓸 파일과 링크 ``(목록, 오류)`` — ``rel`` 은 git 이 읽는 그대로라 패턴도 된다.

        색인 사본에 ``at`` 을 읽고 같은 경로로 묻는다. ``at`` 이 아무 커밋도 아니면(``--ours``) 사본을 그대로 둔다:
        checkout 도 그때는 색인에서 쓰거나, 스스로 거절한다."""
        with self._index_copy("would-write") as env:
            # `A...B`(두 커밋의 갈림점)는 마지막 줄에 `^` 를 달고 나온다
            found = self._git("rev-parse", "--revs-only", at).stdout.split()
            rev = f"{found[-1].lstrip('^')}^{{tree}}" if found else ""
            if rev and self._git("rev-parse", "--verify", "-q", rev).returncode == 0:
                r = self._git("read-tree", rev, env=env)
                if r.returncode != 0:
                    return [], git_error_line("git read-tree", r)
            r = self._git(
                "ls-files",
                "--stage",
                "-z",
                "--",
                rel,
                env=env,
                errors="surrogateescape",
            )
        if r.returncode != 0:
            return [], r.stderr.strip() or "checkout failed"
        # 하위 저장소의 자리(gitlink)에 폴더가 있으면 git 은 그대로 둔다
        return [p for p, mode in parse_index(r.stdout) if mode != "160000"], ""

    def _repository_in_the_way(self, files: list[str]) -> str:
        """``files`` 를 쓰면 git 저장소나 정션 너머가 통째로 지워지는가 — 거절하는 말, 아니면 "". 볼 수 없는 폴더가 있어도
        거절한다: git 은 그 옆의 것을 지우다가 거기서 멈춘다."""
        try:
            hit = repository_replaced_by(self.workspace, files)
        except OSError as e:
            where = Path(e.filename).relative_to(self.workspace).as_posix()
            return (
                f"`{printable(where)}` cannot be looked at ({e.strerror}), so it is not "
                "known whether this would delete a git repository. Nothing was changed. "
                "Fix the permissions first if you want the file back."
            )
        if hit is None:
            return ""
        if is_junction(self.workspace / hit[1]):
            return (
                f"restoring {printable(hit[0])!r} from that snapshot would delete "
                f"everything behind the directory junction `{printable(hit[1])}`. "
                f"Nothing was changed. Move `{printable(hit[0])}` away first if you "
                "want the file back."
            )
        return (
            f"restoring {printable(hit[0])!r} from that snapshot would delete the git "
            f"repository `{printable(hit[1])}`, with everything in it that is not "
            "committed and pushed. Nothing was changed. Move that folder away first if "
            "you want the file back."
        )

    def _write_listed(self, commit: str, rel: str, gone: LeftOut) -> str:
        """``commit`` 의 ``rel`` 가운데 뺀 것(``gone``)이 아닌 파일만 디스크로 — 반환은 오류(없으면 "").

        뺀 것을 지키는 **한 자리**다. ① 그 스냅샷이 쓸 파일의 목록을 얻어 ② 뺀 것 안의 파일을 빼고, 남은 것 하나라도 뺀 것을
        덮거나 지우면(폴더 자리의 파일·링크) 아무것도 하지 않고 ③ 남은 목록만 이름 그대로 쓴다. ``checkout-index`` 는 이름만
        받는다 — 패턴이 없고, 파일 수에 비례한다(``checkout --pathspec-from-file`` 은 2만 개에 5초). 색인 사본에서 하므로
        내용이 같은 파일은 다시 쓰지 않는다."""
        r = self._git(
            "--literal-pathspecs",
            "ls-tree",
            "-r",
            "-z",
            commit,
            "--",
            rel,
            errors="surrogateescape",
        )
        if r.returncode != 0:
            return git_error_line("git ls-tree", r)
        found = parse_ls_tree(r.stdout)
        if not found:
            return (
                f"nothing named {rel!r} is in that snapshot, so nothing was changed."
                + self.literal_note(gone)
            )
        files = [p for p in found if gone.covering(p) is None]
        if not files:
            return (
                f"all that snapshot holds of {rel!r} is left out of the snapshots now "
                f"({entry_names(gone.entries)}). Nothing was changed."
            )
        # 하위 저장소의 자리(gitlink)에 폴더가 있으면 git 은 그대로 둔다 — 파일이 있으면 지우고, 없으면 빈 폴더를 만든다
        solid = [
            p
            for p in files
            if found[p][0] != "160000" or not is_folder(self.workspace / p)
        ]
        hit = destroyed_by(self.workspace, solid, gone.entries)
        if hit is not None and hit[1] not in gone.entries:
            return (
                f"the directory junction `{printable(hit[1])}` cannot be followed, so "
                f"{printable(hit[0])!r} cannot be restored. Nothing was changed. Move "
                f"`{printable(hit[1])}` away first if you want the file back."
            )
        if hit is not None:
            return (
                f"restoring {printable(hit[0])!r} from that snapshot would delete or "
                f"overwrite `{printable(hit[1])}`, which is left out of the snapshots. "
                "Nothing was changed."
            )
        err = self._repository_in_the_way(solid)
        if err:
            return err
        with self._index_copy("restore") as env:
            # -i: 작업 트리와 견주지 않는다 — 되돌릴 파일은 색인과 다르기 마련이다
            r = self._git("read-tree", "-i", "-m", commit, env=env)
            if r.returncode == 0:
                r = self._git(
                    "checkout-index",
                    "-f",
                    "-z",
                    "--stdin",
                    env=env,
                    input="\0".join(files) + "\0",
                    errors="surrogateescape",
                )
        return "" if r.returncode == 0 else git_error_line("git restore", r)

    def _not_restored(self, at: str, rel: str) -> str:
        """``rel`` 을 되돌린 결과에 붙일 말 — 그 아래에서 지금 또는 그 스냅샷이 뺀 것. 없으면 ""."""
        inside = tuple(sorted(self._gone(self._rev(at)).below(Path(rel).as_posix())))
        if not inside:
            return ""
        return f" Not restored: {entry_names(inside)} — left out of the snapshots."

    def _has(self, commit: str, path: str) -> bool:
        return self._git("cat-file", "-e", f"{commit}:{path}").returncode == 0

    def _blob(self, commit: str, path: str) -> str | None:
        r = self._git("rev-parse", "--verify", "-q", f"{commit}:{path}")
        return r.stdout.strip() or None

    def _disk_blob(self, path: str) -> str | None:
        p = self.workspace / path
        if not p.is_file():
            return None
        r = self._git("hash-object", str(p))
        return r.stdout.strip() or None

    def restore(self, path: str, *, at: str | None = None) -> tuple[bool, str]:
        """``path`` 를 되돌린다 (``snapshot`` 도구가 부른다). ``at`` 이 없으면 **지금
        디스크와 다른 가장 최근 스냅샷**(파일이 없으면 가장 최근에 있던 스냅샷) —
        망가진 상태가 다음 체크포인트에서 HEAD 로 커밋돼 있어도 그 전 판을 고른다.

        결과 문장에 원인의 자리를 붙인다: 그 경로가 아직 멀쩡했던 마지막 스냅샷의
        라벨("before shell (turn 7): sqlite3 main.db")과 달라진 채 찍힌 첫 스냅샷의
        라벨. 라벨이 호출 요약을 담으므로(``checkpoint_label``) 모델은 history 를 열지
        않고도 어느 명령이 망쳤는지 안다 — 복구 뒤 같은 명령을 또 돌려 또 망치는 반복을
        끊는 재료.

        실제 색인을 쓰므로(``checkout <커밋> -- <경로>``) 체크포인트와 같은 ``_lock`` 안에서 돈다 — 두 턴이 함께 돌면 한
        턴의 체크포인트(``add``·``commit``)와 다른 턴의 복원이 한 색인을 동시에 고쳐 서로의 ``index.lock`` 에 막히거나
        반쯤 고친 색인을 커밋한다. 고르는 것(어느 스냅샷)도 그 안이라 고른 뒤 복원 전에 새 체크포인트가 끼지 않는다."""
        if not self.enabled:
            return False, self.reason
        rel, err = self.relative(path)
        if rel is None:
            return False, err
        gone = self.left_out_text(rel, self._rev(at) if at else None)
        if gone:
            return False, gone
        with self._lock:
            if at is not None:
                err = self._checkout(at, rel)
                if err:
                    return False, err
                return True, (
                    f'restored {rel} from {at[:8]} ("{self.label(at)}")'
                    + self._not_restored(at, rel)
                )
            candidates = self.commits_touching(rel)
            if not candidates:
                note = self.literal_note()
                return False, (
                    f"no snapshot contains {rel!r} (paths are relative to the working "
                    "directory)" + (note and "." + note)
                )
            current = self._disk_blob(rel)
            pick = -1
            for i, c in enumerate(candidates):
                if not self._has(c, rel):
                    continue
                if current is not None and self._blob(c, rel) == current:
                    continue  # 지금과 같은 내용 — 더 전으로
                pick = i
                break
            if pick < 0:
                return False, (
                    f"every snapshot of {rel!r} matches what is on disk now — nothing to "
                    "restore"
                )
            at = candidates[pick]
            err = self._checkout(at, rel)
            if err:
                return False, err
            note = self._not_restored(at, rel)
            if pick == 0:
                # 달라진 상태가 아직 어느 스냅샷에도 없다 — 가장 최근 스냅샷까지는 멀쩡했다.
                head = self.head() or at
                if not self._has(head, rel):
                    head = at  # 뺀 동안 지워졌다 — 가장 최근 스냅샷에는 그것이 없다
                return True, (
                    f'restored {rel} from {at[:8]} — intact at "{self.label(head)}", '
                    "changed after that snapshot." + note
                )
            first_bad = candidates[pick - 1]
            last_good = self._git("rev-parse", f"{first_bad}^").stdout.strip() or at
            if not self._has(last_good, rel):
                last_good = at  # 그 사이 스냅샷은 이 경로를 뺐다 — 멀쩡했는지 모른다
            return True, (
                f'restored {rel} from {at[:8]} — intact at "{self.label(last_good)}", '
                f'changed by "{self.label(first_bad)}".{note}'
            )

    # ── 기준점 ↔ 디스크 (웹 Changes 패널, docs/snapshot/DESIGN.md §7) ──────
    # 사람이 보는 목록이다 — 모델에게 가는 것은 하나도 바뀌지 않는다. 지금 디스크는
    # 커밋을 만들지 않고 **임시 색인**으로 트리를 만든다: 실제 색인·HEAD·체크포인트
    # 간격(``_last_checkpoint``)을 건드리지 않으므로 런 도중 불러도 체크포인트와 엉키지
    # 않고, 그래서 ``_lock`` 도 잡지 않는다(git 객체 쓰기는 동시에 안전하다).

    def _rev(self, rev: str) -> str | None:
        r = self._git("rev-parse", "--verify", "-q", f"{rev}^{{commit}}")
        return r.stdout.strip() or None

    def _commit_time(self, commit: str) -> int:
        out = self._git("log", "-1", "--format=%ct", commit).stdout.strip()
        return int(out) if out.isdigit() else 0

    def _session_start(self) -> tuple[str, int] | None:
        """이 세션 id 로 찍힌 **가장 이른** 시작 커밋 ``(sha, 시각)`` — resume 은 프로세스마다
        시작 커밋을 새로 찍으므로 가장 최근이 아니다."""
        if not self.session_id:
            return None
        label = f"session start ({self.session_id})"
        r = self._git(
            "log", "--format=%H%x09%ct%x09%s", "--fixed-strings", f"--grep={label}"
        )
        hits = [
            ln.split("\t", 2)
            for ln in r.stdout.splitlines()
            if ln.count("\t") >= 2 and ln.split("\t", 2)[2] == label
        ]
        if not hits:
            return None
        sha, ct, _ = hits[-1]  # log 는 최근 것부터 — 끝이 가장 이른 것
        return sha, int(ct) if ct.isdigit() else 0

    def baseline(self) -> tuple[str, str, int] | None:
        """``(commit, kind, when)`` — 목록의 기준점. Clear 한 적이 있으면 그 커밋(kind
        ``"cleared"``), 없으면 **이 세션 id 로 찍힌 가장 이른** 시작 커밋(``"session"``),
        그것도 없으면 HEAD(``"head"``). ``when`` 은 커밋 시각(epoch 초). 커밋이 없으면 None."""
        if not self.enabled:
            return None
        c = self._rev(BASELINE_REF)
        if c:
            return c, "cleared", self._commit_time(c)
        start = self._session_start()
        if start:
            return start[0], "session", start[1]
        head = self.head()
        if head:
            return head, "head", self._commit_time(head)
        return None

    # ── 하위 저장소 기록 (docs/snapshot/DESIGN.md §8) ──
    # 기록은 기준점과 짝이다: 세션 시작 기준이면 ``start/<sid>``, Clear 기준이면 ``baseline``.
    # 짝이 없는 기준(HEAD 기준·기록 이전의 옛 세션·옛 Clear)이면 기록 없이 지금 동작 —
    # 하위 저장소는 gitlink 한 줄. 기록을 고치는 셈(기준 잃음·새 저장소·안내 닫기)은 잠금
    # 대신 ``update-ref <ref> <new> <old>`` 로 겨룬다 — 지면 다시 읽고 다시 센다.

    def _record_ref(self, base: tuple[str, str, int] | None) -> str | None:
        if base is None:
            return None
        if base[1] == "cleared":
            return NESTED_BASELINE_REF
        if base[1] == "session" and self.session_id:
            return NESTED_START_PREFIX + _ref_key(self.session_id)
        return None

    def _active_record(
        self, base: tuple[str, str, int] | None
    ) -> tuple[str | None, str | None, Manifest | None]:
        """(기록 ref, 그 커밋, 기록) — 짝이 없으면 셋 다 None 일 수 있다."""
        ref = self._record_ref(base)
        if ref is None:
            return None, None, None
        c = self._rev(ref)
        return ref, c, self._nested.load(c)

    def _record_session_start(self, start: str | None) -> None:
        """세션의 첫 시작에만 기록을 남긴다 — 방금 찍은 시작 커밋이 이 세션의 가장 이른
        시작이고 기록이 아직 없을 때. resume(같은 세션 id)은 덮어쓰지 않고, 기록 없이 시작
        커밋만 있는 옛 세션의 resume 도 남기지 않는다(그 기준점과 짝이 아니게 된다)."""
        if not start or not self.session_id:
            return
        ref = NESTED_START_PREFIX + _ref_key(self.session_id)
        if self._rev(ref):
            return
        first = self._session_start()
        if not first or first[0] != start:
            return
        m = self._nested.snapshot([(n.path, n.dirty) for n in self.nested], first[1])
        c = self._nested.save(m)
        if c:
            self._git("update-ref", ref, c, "")  # 빈 old — 없을 때만

    def _update_refs(self, ops: list[tuple[str, str | None]]) -> bool:
        """ref 여럿을 한 트랜잭션으로 — ``(ref, 새 커밋)``, 새 커밋 None 은 지운다(없으면 건너뜀)."""
        lines = []
        for ref, new in ops:
            if new:
                lines.append(f"update {ref} {new}")
            elif self._rev(ref):
                lines.append(f"delete {ref}")
        if not lines:
            return True
        r = self._git("update-ref", "--stdin", input="\n".join(lines) + "\n")
        return r.returncode == 0

    def _disk_tree(self) -> DiskTree:
        """지금 디스크의 트리 — 체크포인트와 같은 길(저장소 경계 맞춤 + ``add``)로, 임시 색인에서.
        실제 색인을 복사해 시작한다(stat 캐시라 바뀌지 않은 파일은 다시 해시하지 않는다;
        git 은 색인을 lock 파일 + rename 으로 쓰므로 복사는 늘 온전한 판을 읽는다).
        복사는 **mtime 까지**(``copy2``) — git 은 색인보다 늦지 않은 mtime 의 항목만 내용을
        다시 보므로(racy-git), 새 mtime 의 복사본은 같은 초·같은 크기로 바뀐 파일을
        "그대로" 로 믿는다(실측: `one\ntwo` → `one\nTWO` 가 목록에서 빠졌다).

        저장소 경계 맞춤(:meth:`_align_index_with_repos`)과 커밋 없는 저장소 빼기
        (:meth:`_stage_workspace`)는 임시 색인에만 — 실제 색인은 건드리지 않는다."""
        with self._index_copy("changes") as env:
            self._align_index_with_repos(env)
            failure, unborn = self._stage_workspace(env)
            if failure:
                return DiskTree(None, unborn, failure)
            tree = self._git("write-tree", env=env).stdout.strip() or None
            return DiskTree(tree, unborn, "" if tree else "git write-tree failed")

    @contextlib.contextmanager
    def _index_copy(self, name: str) -> Iterator[dict[str, str]]:
        """실제 색인의 임시 사본을 쓰게 하는 환경 — 끝나면 지운다."""
        tmp = self.git_dir / f"index.{name}-{os.getpid()}-{threading.get_ident()}"
        try:
            real = self.git_dir / "index"
            if real.is_file():
                shutil.copy2(real, tmp)
            yield {"GIT_INDEX_FILE": str(tmp)}
        finally:
            for p in (tmp, tmp.with_name(tmp.name + ".lock")):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass

    def _workspace_diff(
        self, base: str, tree: str, record: Manifest | None
    ) -> tuple[dict, dict] | None:
        """기준 커밋 ↔ 지금 트리 — 기록이 있는 하위 저장소 경로는 빼고(그쪽이 센다), 지금이나 기준 커밋이 뺀 항목도
        뺀다(한쪽에만 있어 통째로 지워졌거나 생긴 것으로 보인다)."""
        base, tree = self._without_left_out(base, tree, self._gone(base))
        if not base or not tree:
            return None
        spec = ["--", "."]
        if record is not None:
            spec += [f":(exclude,literal){r.path}" for r in record.repos]
        common = ("diff", "--no-renames", "-z")
        st = self._git(*common, "--raw", base, tree, *spec)
        ns = self._git(*common, "--numstat", base, tree, *spec)
        if st.returncode != 0 or ns.returncode != 0:
            return None
        return parse_raw(st.stdout), parse_numstat(ns.stdout)

    def _without_left_out(
        self, base: str, tree: str, gone: LeftOut
    ) -> tuple[str | None, str | None]:
        """비교할 두 트리에서 뺀 것을 뺀다(:meth:`NestedRepos.without`) — 뺀 것이 없으면 그대로."""
        if not gone:
            return base, tree
        return self._nested.without(base, gone), self._nested.without(tree, gone)

    def sync_nested_records(self, disk: DiskTree) -> bool:
        """하위 저장소 기록을 ``disk``(지금 디스크의 트리)와 맞춘다 — 기준을 잃은 저장소(rebase+gc·다시 clone)는 그
        저장소만 지금으로 다시 기록하고 안내를 단다, ``.git`` 이 지워진 폴더는 일반 폴더
        기록으로, 기록에 없는 새 저장소(지금 트리의 새 gitlink)는 그 순간으로 기록한다
        (:meth:`NestedRepos.reconcile`). **기록 ref 를 쓰는 셈은 이것뿐** — :meth:`report`·
        :meth:`change_diff` 는 읽기만 한다. :meth:`recount` 가 세기 전에
        이것을 부른다("발견한 순간" 이 곧 패널을 센 순간). 기록이 바뀌었으면 True."""
        base = self.baseline()
        for _ in range(3):
            ref, rc, record = self._active_record(base)
            if ref is None or record is None:
                return False
            verdicts = {r.path: self._nested.observe(r, r.path) for r in record.repos}
            tree = disk.tree
            ws = self._workspace_diff(base[0], tree, record) if tree else None
            if tree is None or ws is None:
                return False
            found = sorted(
                p
                for p, (_, mode) in ws[0].items()
                if mode == "160000" and not record.find(p)
            )
            now = int(time.time())
            new, changed = self._nested.reconcile(
                record, tree, found, now, verdicts, base[0]
            )
            if not changed:
                return False
            c = self._nested.save(new)
            if c and self._git("update-ref", ref, c, rc or "").returncode == 0:
                return True
            base = (
                self.baseline() or base
            )  # 그 사이 다른 셈·Clear 가 기록을 옮겼다 — 다시
        return False

    def recount(self, disk: DiskTree | None = None) -> ChangeReport | None:
        """Changes 패널 한 번의 셈 — 디스크 트리 하나로(``disk`` 를 주면 그것, 없으면 지금
        만든다) 하위 저장소 기록을 맞추고(:meth:`sync_nested_records`) 센다(:meth:`report`).
        목록을 돌려주는 경로는 모두 이것을 거친다."""
        if disk is None:
            disk = self._disk_tree()
        self.sync_nested_records(disk)
        return self.report(disk)

    def report(self, disk: DiskTree) -> ChangeReport | None:
        """기준점 ↔ 지금 디스크 — 워크스페이스 파일 + 기록이 있는 하위 저장소 안의 파일,
        하위 저장소 그룹 머리와 안내 줄. 읽기만 한다(기록·ref·실제 색인 불변) — 기록을
        지금과 맞추는 것은 :meth:`sync_nested_records`. 비교할 수 없으면 None.

        안내 줄은 기록에 남은 것(기준 잃음 — ✕ 로 닫는다) 앞에 셀 때마다 정하는 것
        (``dismissable: False`` — 닫을 수 없다): 체크포인트가 실패하고 있음
        (``snapshot_failing``), 커밋 없는 하위 저장소.
        지금 디스크(``disk``)를 못 읽었으면(``add`` 실패) 마지막 스냅샷(HEAD)까지의 목록 +
        실패 안내."""
        base = self.baseline()
        if not base:
            return None
        _, _, record = self._active_record(base)
        tree = disk.tree or self.head()
        ws = self._workspace_diff(base[0], tree, record) if tree else None
        if tree is None or ws is None:
            return None
        gone = self._gone(base[0])
        live = self._live_notices(disk, gone)
        files = entries(*ws)
        if record is None:
            return ChangeReport(files, notices=live)
        unborn = set(disk.unborn)
        shown = [
            r
            for r in record.repos
            if r.path not in unborn and gone.covering(r.path) is None
        ]
        for r in shown:
            files += [
                f
                for f in self._nested.listing(r, tree)
                if gone.covering(f["path"]) is None
            ]
        return ChangeReport(
            files=sorted(files, key=lambda f: f["path"]),
            repos=[self._nested.group(r) for r in shown if r.kind == "repo"],
            notices=live
            + [
                {
                    "repo": n.repo,
                    "cause": n.cause,
                    "text": notice_text(n),
                    "when": n.when,
                }
                for n in record.notices
                if gone.covering(n.repo) is None
            ],
        )

    def _live_notices(self, disk: DiskTree, gone: LeftOut) -> list[dict]:
        """셀 때마다 정하는 안내 줄 — 체크포인트(또는 이번 셈의 ``add``)가 실패하고 있음, 스냅샷에서 뺀 것(``gone``)이라
        세지 않음, 커밋 없는 하위 저장소. 기록에 남지 않으므로 닫을 수 없다(``dismissable`` False)."""
        out = []
        since, why = self.stats.failing_since, self.stats.failure
        if not since and disk.error:
            since, why = int(time.time()), disk.error
        if since:
            out.append(
                {
                    "repo": None,
                    "cause": SNAPSHOT_FAILING,
                    "text": failing_notice_text(since, why),
                    "when": since,
                    "dismissable": False,
                }
            )
        now = int(time.time())
        if gone:
            out.append(
                {
                    "repo": None,
                    "cause": LEFT_OUT,
                    "text": f"Not compared: {entry_names(gone.entries)} — ignored by .gitignore and "
                    f"over the size limit ({LEFT_OUT_KNOB}). Changes there are not "
                    "listed and cannot be restored.",
                    "when": now,
                    "dismissable": False,
                }
            )
        for p in disk.unborn:
            n = Notice(p, Verdict.UNBORN.value, now)
            out.append(
                {
                    "repo": p,
                    "cause": n.cause,
                    "text": notice_text(n),
                    "when": now,
                    "dismissable": False,
                }
            )
        return out

    def change_diff(
        self, path: str, *, max_lines: int = CHANGE_DIFF_MAX_LINES
    ) -> tuple[str | None, str]:
        """기준점 ↔ 지금 디스크의 그 경로 unified diff. 반환 ``(diff, 오류)`` 중 하나만
        채워진다 — 경로는 ``relative`` 로 검사한다(워크스페이스 밖은 거절). 하위 저장소
        안이면 그 저장소의 기록과(같은 git unified 형식, 경로는 워크스페이스 기준), 요약
        줄이면 요약 문장. ``max_lines`` 를 넘으면 앞부분과 ``… truncated, N more lines``."""
        rel, err = self.relative(path)
        if rel is None:
            return None, err
        base = self.baseline()
        if not base:
            return None, self.reason if not self.enabled else "nothing to compare"
        why = self.left_out_text(rel, base[0])
        if why:
            return None, why
        gone = self._gone(base[0])
        _, _, record = self._active_record(base)
        hit = record.find(rel) if record else None
        inner = rel[len(hit.path) + 1 :] if hit is not None else ""
        if hit is not None and hit.kind == "repo":
            text, err = self._nested.diff(hit, rel, None, self._spec(inner, gone))
        else:
            tree = self._disk_tree().tree
            if not tree:
                return None, "nothing to compare"
            old, now = self._without_left_out(base[0], tree, gone)
            if not old or not now:
                return None, "nothing to compare"
            if hit is not None:
                if gone and hit.tree:
                    was = self._nested.without(hit.tree, gone.within(hit.path))
                    hit = replace(hit, tree=was)
                text, err = self._nested.diff(hit, rel, now, self._spec(inner, gone))
            elif gone and not (self._has(old, rel) or self._has(now, rel)):
                return None, f"nothing is named {rel!r}." + self.literal_note(gone)
            else:
                spec = self._spec(rel, gone)
                r = self._git("diff", "--no-renames", old, now, *spec)
                text, err = (r.stdout, "") if r.returncode == 0 else (None, r.stderr)
        if text is None:
            return None, err.strip() or "git diff failed"
        lines = text.rstrip("\n").split("\n") if text else []
        if len(lines) > max_lines:
            more = len(lines) - max_lines
            lines = lines[:max_lines] + [f"… truncated, {more} more lines"]
        return "\n".join(lines), ""

    def clear(
        self,
    ) -> tuple[tuple[str, str, int], int | None, ChangeReport | None] | None:
        """지금 디스크를 새 기준점으로 — 그 트리를 커밋(부모 HEAD, 라벨
        ``BASELINE_LABEL``)하고 ``BASELINE_REF`` 를 옮긴다. 옮기기 전 기준점 커밋은
        ``BASELINE_PREV_REF`` 에(Undo 한 단계). 하위 저장소도 지금 상태로 다시 기록해
        ``NESTED_BASELINE_REF`` 로(이전 기록은 ``NESTED_BASELINE_PREV_REF``) — ref 넷을 한
        트랜잭션으로. HEAD·색인·파일은 건드리지 않는다. ``(새 기준점, 비운 항목 수, 새 목록)``
        을 돌려준다(실패 None) — 수는 이전 기준점 ↔ 새 기준점으로 찍는 **같은 트리**로 센다
        (:meth:`report` 의 항목 수, v10.144.2): 화면의 낡은 목록이 아니고 셈과 기준 잡기
        사이에 디스크가 바뀌는 틈도 없다. 셀 수 없으면(``report`` 가 None) 수는 None.
        새 목록도 그 트리로 다시 센 것(:meth:`recount`)이라 워크스페이스 항목이 0 이다."""
        if not self.enabled:
            return None
        with self._lock:  # Clear·Undo 끼리의 순서 — ref 들을 함께 옮긴다
            prev = self.baseline()
            # .git 이 지워진 폴더는 새 기준점 트리에 일반 파일로 담긴다(_disk_tree 의 경계 맞춤)
            # — 일반 폴더 기록이 따로 필요 없다
            disk = self._disk_tree()
            tree = disk.tree
            if not tree:
                return None
            before = self.report(disk)
            cleared = len(before.files) if before is not None else None
            head = self.head()
            message, body = self._message(BASELINE_LABEL)
            args = ["commit-tree", tree, *message]
            if head:
                args += ["-p", head]
            new = self._git(*args, input=body).stdout.strip()
            if not new:
                return None
            when = self._commit_time(new)
            m = self._nested.snapshot(
                [(n.path, n.dirty) for n in self._scan_nested()], when
            )
            rec = self._nested.save(m)
            keep_prev = prev is not None and prev[1] == "cleared"
            ops = [
                (BASELINE_REF, new),
                (BASELINE_PREV_REF, prev[0] if prev else None),
                (NESTED_BASELINE_REF, rec),
                (
                    NESTED_BASELINE_PREV_REF,
                    self._rev(NESTED_BASELINE_REF) if keep_prev else None,
                ),
            ]
            if not self._update_refs(ops):
                return None
            return (new, "cleared", when), cleared, self.recount(disk)

    def undo_clear(self) -> bool:
        """마지막 Clear 를 되돌린다 — 한 단계만(두 번째는 무동작, False). 이전 기준점이
        Clear 커밋이면 그리로(하위 저장소 기록도 이전 것으로), 세션 시작(또는 HEAD)이었으면
        ``BASELINE_REF``·``NESTED_BASELINE_REF`` 를 지워 다시 그것을 기준으로 삼는다."""
        if not self.enabled:
            return False
        with self._lock:
            prev = self._rev(BASELINE_PREV_REF)
            if not prev:
                return False
            if self.label(prev) == BASELINE_LABEL:
                ops = [
                    (BASELINE_REF, prev),
                    (NESTED_BASELINE_REF, self._rev(NESTED_BASELINE_PREV_REF)),
                ]
            else:
                ops = [(BASELINE_REF, None), (NESTED_BASELINE_REF, None)]
            ops += [(BASELINE_PREV_REF, None), (NESTED_BASELINE_PREV_REF, None)]
            return self._update_refs(ops)

    def dismiss_notice(self, repo: str) -> bool:
        """안내 줄을 닫는다(사람의 ✕) — 지금 기록에서 그 저장소의 안내를 뺀다. 없으면 False."""
        if not self.enabled:
            return False
        for _ in range(3):
            ref, rc, record = self._active_record(self.baseline())
            if record is None or not any(n.repo == repo for n in record.notices):
                return False
            new = Manifest(
                when=record.when,
                repos=record.repos,
                notices=[n for n in record.notices if n.repo != repo],
            )
            c = self._nested.save(new)
            if c and self._git("update-ref", ref, c, rc or "").returncode == 0:
                return True
        return False

    # ── model-facing ─────────────────────────────────────────

    def notice(self) -> str:
        """시스템 섹션 본문(영어 — 모델에게 가는 문구). 시작 커밋 성공 뒤에만 쓴다."""
        intro = (
            "The harness keeps git snapshots of this working directory in "
            "`.agent-cli/snapshot.git` (a bare repository; this directory is its work "
            "tree — nothing is added to the directory itself). A snapshot was taken "
            "when this session started and one is taken again before a "
            f"{MUTATING_TOOLS_PHRASE} call, at most once every "
            f"{self.min_interval_s:g} seconds — so a change made in the last few "
            "seconds before a command may not be on record."
        )
        howto = (
            "If an input file gets damaged or disappears, call the `snapshot` tool "
            '`mode` "restore" and the file\'s `path` — it brings back the most '
            "recent snapshot whose content differs from what is on disk now and "
            "tells you which call changed it. "
            '`mode` "list" shows the snapshots (with `path`, only those that '
            "changed that file); `at` picks a specific one."
        )
        lines = [intro, howto]
        if self.nested:
            names = ", ".join(f"`{n.path}`" for n in self.nested)
            lines.append(
                f"Nested git repositories ({names}) are recorded as references only: "
                f"restore their tracked files with `git -C <repo> checkout -- <path>`; "
                f"uncommitted changes inside them are NOT snapshotted."
            )
        if self.left_out:
            lines.append(
                f"Not in the snapshots: {entry_names(self.left_out, LEFT_OUT_NAMED)} "
                f"(ignored by .gitignore and larger than "
                f"{self.ignored_max_bytes // MB} MB). The `snapshot` tool cannot bring "
                "anything back there — copy a file before you change or delete it."
            )
        return "\n".join(lines)


# ── 세션 싱글턴 (훅과 CLI 가 같은 인스턴스를 본다) ──────────────

_STORE: GitSnapshot | None = None
_STORE_LOCK = threading.Lock()
#: 저장소가 없는 까닭 ``(cause, detail)`` — ``reset_snapshot(off=…)`` 만 쓴다. 웹 Changes
#: 입구가 "왜 꺼졌나" 를 읽는 자리(runtime 은 실패한 저장소를 남기지 않는다).
_OFF: tuple[str, str] | None = None


def get_snapshot(
    workspace: Path | None = None,
    *,
    create: bool = False,
    session_id: str | None = None,
) -> GitSnapshot | None:
    """워크스페이스당 하나. ``create`` 면 없을 때 만들어 ``init`` 까지 한다(시작 커밋
    라벨에 ``session_id``)."""
    global _STORE
    ws = Path(workspace or Path.cwd()).resolve()
    with _STORE_LOCK:
        if _STORE is not None and _STORE.workspace == ws:
            return _STORE
        if not create:
            return None
        from agent_cli.constants import snapshot_knobs

        k = snapshot_knobs()
        store = GitSnapshot(
            ws,
            min_interval_s=k["min_interval_s"],
            file_max_bytes=k["file_max_bytes"],
            file_count_max=k["file_count_max"],
            ignored_max_bytes=k["ignored_max_mb"] * MB,
        )
        store.init(session_id)
        _STORE = store
        return store


def reset_snapshot(off: tuple[str, str] | None = None) -> None:
    """세션 저장소를 내리고, 저장소가 없는 까닭을 ``off`` 로 **바꿔 둔다** —
    ``(cause, detail)``(cause 는 ``OFF_CAUSES``) 또는 None(까닭 없음: 새로 세울 참이거나
    테스트 정리). 까닭을 쓰는 곳은 이 함수 하나다."""
    global _STORE, _OFF
    if off is not None and off[0] not in OFF_CAUSES:
        raise ValueError(f"unknown snapshot off cause: {off[0]!r}")
    with _STORE_LOCK:
        _STORE = None
        _OFF = off


def snapshot_off() -> tuple[str, str] | None:
    """마지막 ``reset_snapshot(off=…)`` 이 남긴 ``(cause, detail)`` — 없으면 None."""
    with _STORE_LOCK:
        return _OFF
