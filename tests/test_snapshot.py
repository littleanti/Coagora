"""워크스페이스 git 스냅샷 (v10.36.0, docs/snapshot/DESIGN.md) — 실제 git 으로.

고정하는 계약: 워크스페이스에 흔적 없음 · `.gitignore` 무시 · 우리 제외 목록은 pathspec
(`--force` 가 info/exclude 를 무시하는 git 의 성질) · 변경 없으면 커밋 없음(시작 커밋만
예외 — 세션 경계) · 삭제·훼손 뒤 복원(`restore` 는 "지금과 다른 가장 최근 판") · 하위
저장소는 gitlink + 기록 · 사용자 전역 설정 차단 · git 없음 처리 · 노브 · 내장 훅의
안내는 성공 시에만.

v10.80.0 (docs/snapshot/DESIGN.md §6): 절대 경로·`./`·`..` 정규화(`relative`) · 복구
결과의 원인 줄(멀쩡했던 마지막 스냅샷 / 달라진 첫 스냅샷) · `log(path)` · 라벨에 호출
요약(`checkpoint_label`) · 시작 커밋은 비어도 찍고 세션 id 를 단다.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_cli import fsio
from agent_cli.snapshot import (
    LABEL_SUMMARY_CHARS,
    MUTATING_TOOLS,
    GitSnapshot,
    checkpoint_label,
    get_snapshot,
    git_available,
    reset_snapshot,
)

pytestmark = pytest.mark.skipif(not git_available()[0], reason="git not installed")


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "ws"
    w.mkdir()
    (w / "main.db").write_bytes(b"base")
    (w / "main.db-wal").write_bytes(b"wal-bytes")
    (w / "src").mkdir()
    (w / "src" / "a.py").write_text("print(1)\n")
    return w


@pytest.fixture(autouse=True)
def _reset():
    reset_snapshot()
    yield
    reset_snapshot()


def _store(ws, **kw) -> GitSnapshot:
    s = GitSnapshot(ws, min_interval_s=0, **kw)
    assert s.init(), s.reason
    return s


def _files(ws: Path) -> set[str]:
    return {
        str(p.relative_to(ws))
        for p in ws.rglob("*")
        if p.is_file() and ".agent-cli" not in p.parts
    }


def _n_snapshots(store) -> int:
    """저장소의 스냅샷 수 — `snapshot` 도구의 `list` 가 읽는 git 기록."""
    return len(store.log(limit=1000))


class TestShadowRepo:
    def test_leaves_no_trace_in_the_workspace(self, ws):
        before = _files(ws)
        s = _store(ws)
        assert s.head() is not None
        assert not (ws / ".git").exists()
        assert _files(ws) == before
        assert (ws / ".agent-cli" / "snapshot.git" / "HEAD").exists()

    def test_gitignore_in_the_workspace_is_ignored(self, ws):
        """보호해야 할 `*.db` 가 `.gitignore` 에 적혀 있기 일쑤다."""
        (ws / ".gitignore").write_text("*.db\n*.db-wal\nsrc/\n")
        s = _store(ws)
        listed = s._git("ls-tree", "-r", "--name-only", "HEAD").stdout.split()
        assert "main.db" in listed and "main.db-wal" in listed and "src/a.py" in listed

    def test_our_excludes_hold_even_with_force(self, ws):
        """`add --force` 는 info/exclude 까지 무시한다 — 제외는 pathspec 으로."""
        (ws / "node_modules" / "x").mkdir(parents=True)
        (ws / "node_modules" / "x" / "big.js").write_text("x")
        (ws / "src" / "__pycache__").mkdir()
        (ws / "src" / "__pycache__" / "a.pyc").write_bytes(b"\x00")
        s = _store(ws)
        listed = s._git("ls-tree", "-r", "--name-only", "HEAD").stdout.split()
        assert not any(p.startswith(".agent-cli") for p in listed), listed
        assert not any("node_modules" in p for p in listed), listed
        assert not any("__pycache__" in p for p in listed), listed
        assert "src/a.py" in listed

    def test_a_swap_temp_present_during_a_checkpoint_is_not_captured(
        self, ws, monkeypatch
    ):
        """락을 켠 파일 도구의 쓰기는 같은 폴더의 임시 파일을 바꿔 끼운다(`fsio.write_target`). 체크포인트는 락 밖에서
        돌아 그 임시 파일이 있는 순간에 찍힐 수 있다 — 바꿔 끼우기 바로 앞에서 찍는다. 담기면 되돌리기가 떠돌이
        임시 파일을 다시 만든다."""
        s = _store(ws)
        real_replace = os.replace
        temps: list[str] = []

        def checkpoint_then_replace(src, dst):
            temps.append(str(Path(src).relative_to(ws)).replace(os.sep, "/"))
            assert s.checkpoint("during the swap", force=True) is not None
            return real_replace(src, dst)

        (ws / "notes.txt").write_text("n")  # 찍을 변경이 있다 — 다른 루프의 변경
        with monkeypatch.context() as m:
            m.setattr(fsio.os, "replace", checkpoint_then_replace)
            fsio.write_target(ws / "src" / "a.py", "print(2)\n", replace=True)
        (temp,) = temps
        assert fsio.is_swap_temp(Path(temp).name)
        listed = s._git("ls-tree", "-r", "--name-only", "HEAD").stdout.split()
        assert temp not in listed, listed
        assert "src/a.py" in listed and "notes.txt" in listed
        assert (ws / "src" / "a.py").read_text() == "print(2)\n"
        # 그 체크포인트로 폴더를 되돌려도 떠돌이 tmp 는 생기지 않는다
        ok, msg = s.restore("src", at=s.head())
        assert ok, msg
        assert sorted(p.name for p in (ws / "src").iterdir()) == ["a.py"]

    def test_no_commit_when_nothing_changed(self, ws):
        s = _store(ws)
        h = s.head()
        assert s.checkpoint("again") is None
        assert s.head() == h
        (ws / "src" / "a.py").write_text("print(2)\n")
        assert s.checkpoint("changed") not in (None, h)

    def test_min_interval_gates_turn_checkpoints_but_not_forced_ones(self, ws):
        s = GitSnapshot(ws, min_interval_s=3600)
        assert s.init()
        (ws / "new.txt").write_text("n")
        assert s.checkpoint("too soon") is None
        assert s.checkpoint("forced", force=True) is not None

    def test_user_global_git_config_is_blocked(self, ws, tmp_path, monkeypatch):
        """gpgsign 이 켜진 전역 설정이 있어도 커밋된다 — 하니스 내부 커밋은 사용자
        설정을 보지 않는다."""
        cfg = tmp_path / "gitconfig"
        cfg.write_text("[commit]\n\tgpgsign = true\n[user]\n\tname = nobody\n")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
        monkeypatch.setenv("HOME", str(tmp_path))
        s = _store(ws)
        author = s._git("log", "-1", "--format=%an <%ae>").stdout.strip()
        assert author == "agent-cli snapshot <snapshot@agent-cli>"


class TestRestore:
    def test_deleted_file_comes_back(self, ws):
        s = _store(ws)
        (ws / "main.db-wal").unlink()
        s.checkpoint("after damage", force=True)  # 망가진 상태가 HEAD 가 돼도
        ok, msg = s.restore("main.db-wal")
        assert ok, msg
        assert (ws / "main.db-wal").read_bytes() == b"wal-bytes"
        assert msg.endswith(
            '— intact at "session start", changed by "after damage".'
        ), msg

    def test_damaged_in_place_file_gets_the_previous_version(self, ws):
        """HEAD 가 망가진 판이면 그 전 판 — "지금 디스크와 다른 가장 최근 스냅샷"."""
        s = _store(ws)
        (ws / "main.db-wal").write_bytes(b"corrupted")
        s.checkpoint("after damage", force=True)
        ok, _ = s.restore("main.db-wal")
        assert ok
        assert (ws / "main.db-wal").read_bytes() == b"wal-bytes"

    def test_explicit_commit(self, ws):
        s = _store(ws)
        first = s.head()
        (ws / "src" / "a.py").write_text("v2\n")
        s.checkpoint("v2", force=True)
        (ws / "src" / "a.py").write_text("v3\n")
        s.checkpoint("v3", force=True)
        ok, _ = s.restore("src/a.py", at=first)
        assert ok and (ws / "src" / "a.py").read_text() == "print(1)\n"

    def test_unknown_path_is_a_clean_failure(self, ws):
        s = _store(ws)
        ok, msg = s.restore("never-existed.txt")
        assert not ok and msg.startswith("no snapshot contains 'never-existed.txt'")
        ok, msg = s.restore("main.db")
        assert not ok and msg.startswith("every snapshot of 'main.db' matches")

    def test_absolute_and_dotted_paths_are_normalised(self, ws):
        """벤치 restore 실패 59건 중 52건은 과제문의 절대 경로(`/app/main.db-wal`)였다 —
        `cat-file -e <commit>:<path>` 가 트리 기준 상대 경로만 받아 후보가 전부 걸러졌다.
        `at` 을 준 호출(`checkout at -- <abs>`)만 통해 모델이 list→at 로 2~4턴을 우회했다."""
        s = _store(ws)
        assert s.relative(str(ws.resolve() / "src" / "a.py")) == ("src/a.py", "")
        assert s.relative("./src/../src/a.py") == ("src/a.py", "")
        assert s.relative("src/a.py/") == ("src/a.py", "")
        rel, err = s.relative("/etc/passwd")
        assert rel is None and "outside the working directory" in err
        rel, err = s.relative("../x")
        assert rel is None and "not a path inside the working directory" in err
        rel, err = s.relative("  ")
        assert rel is None and err == "`path` is empty"
        (ws / "main.db-wal").unlink()
        ok, msg = s.restore(str(ws.resolve() / "main.db-wal"))
        assert ok, msg
        assert msg.startswith("restored main.db-wal from ")
        assert (ws / "main.db-wal").read_bytes() == b"wal-bytes"

    def test_restore_names_where_the_file_was_last_intact(self, ws):
        """원인의 자리: 멀쩡했던 마지막 스냅샷의 라벨(호출 요약 포함)과 달라진 채 찍힌
        첫 스냅샷 — 모델이 같은 명령을 또 돌려 또 망치는 반복(financial 33회)을 끊는 재료."""
        s = _store(ws)
        (ws / "src" / "a.py").write_text("v2\n")  # 다른 파일만 바뀜 — wal 은 안 건드림
        s.checkpoint("before shell (turn 5): ls", force=True)
        s.checkpoint("before shell (turn 7): sqlite3 main.db", force=True)  # 변화 없음
        (ws / "src" / "a.py").write_text("v3\n")
        s.checkpoint("before shell (turn 7): sqlite3 main.db", force=True)
        (ws / "main.db-wal").unlink()  # turn 7 의 sqlite3 가 지웠다
        s.checkpoint("before shell (turn 9): ls -la", force=True)
        ok, msg = s.restore("main.db-wal")
        assert ok
        assert msg.endswith(
            '— intact at "before shell (turn 7): sqlite3 main.db", '
            'changed by "before shell (turn 9): ls -la".'
        ), msg
        # 달라진 상태가 아직 어느 스냅샷에도 없을 때 — 가장 최근 스냅샷까지 멀쩡했다
        s.checkpoint(
            "before shell (turn 11): cat main.db-wal", force=True
        )  # 복구본 기록
        (ws / "main.db-wal").write_bytes(b"corrupted")
        ok, msg = s.restore("main.db-wal")
        assert ok
        assert msg.endswith(
            '— intact at "before shell (turn 11): cat main.db-wal", '
            "changed after that snapshot."
        ), msg
        # `at` 을 주면 그 라벨만
        ok, msg = s.restore("main.db-wal", at=s.head())
        assert ok and msg.endswith('("before shell (turn 11): cat main.db-wal")')

    def test_changed_files_and_log(self, ws):
        s = _store(ws)
        (ws / "src" / "a.py").write_text("v2\n")
        (ws / "gone.txt").write_text("x")
        s.checkpoint("edit", force=True)
        (ws / "gone.txt").unlink()
        s.checkpoint("delete", force=True)
        assert [m for _, m in s.log()][:2] == ["delete", "edit"]
        assert [m for _, m in s.log(path="gone.txt")] == ["delete", "edit"]
        assert [m for _, m in s.log(path="src/a.py")] == ["edit", "session start"]
        assert s.log(path="never.txt") == []
        assert s.label(s.head()) == "delete"


def _repository(p: Path) -> None:
    """커밋 하나와 커밋 안 된 변경이 있는 저장소."""
    p.mkdir(parents=True)
    (p / "f").write_text("committed")
    git = ["git", "-C", str(p), "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q"], ["add", "f"], ["commit", "-qm", "x"]):
        subprocess.run([*git, *args], check=True)
    (p / "f").write_text("not committed")


class TestRestoreNeverDeletesARepository:
    """파일이던 자리가 git 저장소인(또는 저장소를 담은) 폴더가 됐다. git 은 파일을 되돌리며 그 폴더를 통째로 지운다."""

    @pytest.fixture
    def was(self, ws):
        (ws / "a").write_text("a file that comes before it in every list")
        (ws / "d").write_text("file")
        first = _store(ws).head()
        (ws / "d").unlink()
        return first

    def _refused(self, ws, repo, path, at):
        inside = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
        s = _store(ws)
        index = s._git("ls-files", "--stage").stdout
        ok, msg = s.restore(path, at=at)
        name = repo.relative_to(ws).as_posix()
        assert not ok and f"would delete the git repository `{name}`" in msg
        assert "Nothing was changed." in msg
        assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == inside
        assert s._git("ls-files", "--stage").stdout == index
        return s

    @pytest.mark.parametrize("inner", ["", "a/b", "node_modules/r"])
    def test_at_any_depth(self, ws, was, inner):
        repo = ws / "d" / inner if inner else ws / "d"
        _repository(repo)
        s = self._refused(ws, repo, "d", was)
        shutil.move(ws / "d", ws / "elsewhere")  # 그 말대로 하면 된다
        assert s.restore("d", at=was)[0] and (ws / "d").read_text() == "file"

    def test_without_an_id(self, ws, was):
        _repository(ws / "d")
        self._refused(ws, ws / "d", "d", None)

    @pytest.mark.parametrize("path", ["*", "[d]", ":/d", ":(icase)D", ":!main.db"])
    def test_by_a_pattern(self, ws, was, path):
        (ws / "main.db").write_text("now")
        _repository(ws / "d")
        self._refused(ws, ws / "d", path, was)
        assert (ws / "main.db").read_text() == "now"

    def test_by_an_attribute(self, ws, was):
        (ws / ".gitattributes").write_text("d x\n")
        _repository(ws / "d")
        self._refused(ws, ws / "d", ":(attr:x)*", was)

    @pytest.mark.parametrize("at", [":/session", "{0}...HEAD", "{0}^{{tree}}", "{0}^0"])
    def test_by_another_way_to_name_the_snapshot(self, ws, was, at):
        s = _store(ws)
        _repository(ws / "d")
        if at == ":/session":  # 가장 최근의 "session start" 가 파일이던 때다
            (ws / "d").rename(ws / "away")
            (ws / "d").write_text("file")
            s = _store(ws)
            (ws / "d").unlink()
            (ws / "away").rename(ws / "d")
        ok, msg = s.restore("d", at=at.format(was))
        assert not ok and "would delete the git repository `d`" in msg
        assert (ws / "d" / "f").read_text() == "not committed"

    def test_from_the_index(self, ws):
        """``at`` 이 스냅샷이 아니라 checkout 의 옵션으로 읽히면 색인에서 쓴다."""
        (ws / "d").write_text("file")
        s = _store(ws)
        (ws / "d").unlink()
        _repository(ws / "d")
        ok, msg = s.restore("d", at="--ours")
        assert not ok and "would delete the git repository `d`" in msg
        assert (ws / "d" / ".git").is_dir()

    def test_a_link_in_the_snapshot(self, ws):
        (ws / "d").symlink_to("main.db")
        first = _store(ws).head()
        (ws / "d").unlink()
        _repository(ws / "d")
        self._refused(ws, ws / "d", "d", first)

    def test_a_linked_worktree(self, ws, was):
        """그 안의 ``.git`` 은 파일이다."""
        _repository(ws / "main")
        git = ["git", "-C", str(ws / "main"), "worktree", "add", "-q", "-b", "z"]
        subprocess.run([*git, str(ws / "d" / "wt")], check=True)
        self._refused(ws, ws / "d" / "wt", "d", was)

    def test_the_rest_is_as_before(self, ws, was):
        """저장소가 없는 폴더는 그대로 바뀌고, 저장소가 있는 폴더도 지우지 않는 되돌리기는 된다."""
        (ws / "d").mkdir()
        (ws / "d" / "x").write_text("1")
        _repository(ws / "lib")
        (ws / "main.db").write_text("now")
        s = _store(ws)
        assert s.restore("d", at=was)[0] and (ws / "d").read_text() == "file"
        assert s.restore("[m]*", at=was)[0] and (ws / "main.db").read_text() == "base"
        assert (ws / "lib" / "f").read_text() == "not committed"

    def test_every_folder_in_the_way_is_looked_at(self, ws):
        """앞의 폴더에는 저장소가 없고 뒤의 것에 있다 — 앞의 것도 바꾸지 않는다."""
        for name in ("p", "q", "r"):
            (ws / name).write_text("file")
        first = _store(ws).head()
        for name in ("p", "q", "r"):
            (ws / name).unlink()
        for name in ("p", "r"):
            (ws / name).mkdir()
            (ws / name / "x").write_text("1")
        _repository(ws / "q")
        self._refused(ws, ws / "q", "[pqr]", first)
        assert (ws / "p" / "x").exists() and (ws / "r" / "x").exists()

    def test_a_link_inside_the_folder(self, ws, was, tmp_path):
        """그 안의 심볼릭 링크는 링크만 지워진다 — 저장소를 가리켜도."""
        _repository(tmp_path / "out")
        (ws / "d").mkdir()
        (ws / "d" / "link").symlink_to(tmp_path / "out", target_is_directory=True)
        assert _store(ws).restore("d", at=was)[0]
        assert (ws / "d").read_text() == "file"
        assert (tmp_path / "out" / "f").read_text() == "not committed"

    def test_a_repository_in_the_snapshot_too(self, ws):
        _repository(ws / "d")
        first = _store(ws).head()
        (ws / "main.db").write_text("now")
        assert _store(ws).restore("*", at=first)[0]
        assert (ws / "main.db").read_text() == "base"
        assert (ws / "d" / "f").read_text() == "not committed"

    def test_beyond_a_link(self, ws, tmp_path):
        """git 은 링크를 치우고 새 폴더를 만든다 — 링크가 가리키던 저장소는 그대로다."""
        (ws / "p").mkdir()
        (ws / "p" / "d").write_text("file")
        first = _store(ws).head()
        shutil.rmtree(ws / "p")
        _repository(tmp_path / "out" / "d")
        (ws / "p").symlink_to(tmp_path / "out")
        assert _store(ws).restore("p/d", at=first)[0]
        assert (ws / "p" / "d").read_text() == "file" and not (ws / "p").is_symlink()
        assert (tmp_path / "out" / "d" / "f").read_text() == "not committed"
        (ws / "p" / "d").unlink()
        (ws / "p" / "d").symlink_to(tmp_path / "out")  # 저장소는 그 너머 더 안에 있다
        assert _store(ws).restore("p/d", at=first)[0]
        assert (tmp_path / "out" / "d" / "f").read_text() == "not committed"

    @pytest.mark.parametrize(
        "at, path, said",
        [
            ("zzz", "d", "invalid reference: zzz"),
            # git 의 판에 따라 말이 다르다
            ("HEAD:main.db", "d", "reference is not a tree|unable to read tree"),
            ("HEAD", "nope", "did not match any file"),
            ("HEAD", ":(nope)d", "nvalid pathspec magic"),
        ],
    )
    def test_what_git_refuses_it_says_itself(self, ws, was, at, path, said):
        _repository(ws / "d")
        ok, msg = _store(ws).restore(path, at=at)
        assert not ok and re.search(said, msg)

    @pytest.mark.parametrize("step", ["read-tree", "ls-files"])
    def test_a_list_that_cannot_be_made_is_a_refusal(self, ws, was, step):
        _repository(ws / "d")
        s = _store(ws)
        git = s._git

        def failing(*args, **kw):
            if args[0] == step:
                return subprocess.CompletedProcess(args, 128, "", "fatal: no space")
            return git(*args, **kw)

        with patch.object(s, "_git", failing):
            ok, msg = s.restore("d", at=was)
        assert not ok and "no space" in msg
        assert (ws / "d" / "f").read_text() == "not committed"

    @pytest.mark.parametrize("now", ["file", "loop"])
    def test_no_folder_where_the_folder_was(self, ws, now):
        """윗 폴더 자리가 파일이나 제 꼬리를 문 링크면 지워질 폴더가 없다 — 그대로 되돌린다."""
        (ws / "p").mkdir()
        (ws / "p" / "d").write_text("file")
        first = _store(ws).head()
        shutil.rmtree(ws / "p")
        if now == "file":
            (ws / "p").write_text("a file now")
        else:
            (ws / "p").symlink_to("p")
        ok, msg = _store(ws).restore("p/d", at=first)
        assert ok, msg
        assert (ws / "p" / "d").read_text() == "file"

    @pytest.mark.skipif(
        os.name == "nt" or os.geteuid() == 0,
        reason="needs folders that this user cannot look into",
    )
    @pytest.mark.parametrize(
        "path, closed, mode, seen",
        [
            ("p/d", "p", 0, "p/d"),
            ("d", "d", 0, "d/.git"),
            ("d", "d", 0o300, "d"),
            ("d", "d/s", 0, "d/s/.git"),
            ("d", "d/s", 0o444, "d/s/.git"),
            ("d", "d/s", 0o300, "d/s"),
        ],
    )
    def test_a_folder_that_cannot_be_looked_into(self, ws, path, closed, mode, seen):
        """저장소가 있는지 모르면 하지 않는다 — git 은 옆의 `b` 를 지우고 나서 멈춘다."""
        d = ws / path
        d.parent.mkdir(exist_ok=True)
        d.write_text("file")
        s = _store(ws)
        first = s.head()
        d.unlink()
        for name in ("b", "s"):
            (d / name).mkdir(parents=True)
            (d / name / "f").write_text("not in any snapshot")
        (d / "s" / ".git").write_text("gitdir: elsewhere")  # 연결된 worktree 처럼
        if mode == 0o300:  # 들어갈 수는 있다 — 저장소는 더 안에 있다
            (d / "s" / ".git").rename(d / "s" / "git")
        (ws / closed).chmod(mode)
        try:
            ok, msg = s.restore(path, at=first)
        finally:
            (ws / closed).chmod(0o755)
        assert not ok and f"`{seen}` cannot be looked at (Permission denied)" in msg
        assert "Nothing was changed. Fix the permissions first" in msg
        for name in ("b", "s"):
            assert (d / name / "f").read_text() == "not in any snapshot"

    @pytest.mark.skipif(
        os.name == "nt" or os.geteuid() == 0,
        reason="needs folders that this user cannot look into",
    )
    @pytest.mark.parametrize("path", ["p", "p/a/d"])
    def test_a_closed_folder_beyond_a_link(self, ws, tmp_path, path):
        """윗 폴더 자리가 닫힌 폴더를 가리키는 링크면 git 은 링크만 치운다 — 막을 까닭이 없다."""
        (ws / "p" / "a").mkdir(parents=True)
        (ws / "p" / "a" / "d").write_text("file")
        first = _store(ws).head()
        shutil.rmtree(ws / "p")
        out = tmp_path / "out"
        _repository(out)
        (ws / "p").symlink_to(out)
        s = _store(ws)
        out.chmod(0)
        try:
            ok, msg = s.restore(path, at=first)
        finally:
            out.chmod(0o755)
        assert ok, msg
        assert (ws / "p" / "a" / "d").read_text() == "file"
        assert not (ws / "p").is_symlink()
        assert (out / "f").read_text() == "not committed"

    def test_one_such_place_stops_the_whole_restore(self, ws):
        """폴더째 되돌리면 아무것도 바꾸지 않고, 걸리지 않는 경로는 따로 된다."""
        (ws / "p").mkdir()
        for name in ("a", "z"):
            (ws / "p" / name).write_text("file")
        first = _store(ws).head()
        (ws / "p" / "a").write_text("newer")
        (ws / "p" / "z").unlink()
        _repository(ws / "p" / "z")
        self._refused(ws, ws / "p" / "z", "p", first)
        assert (ws / "p" / "a").read_text() == "newer"
        assert _store(ws).restore("p/a", at=first)[0]
        assert (ws / "p" / "a").read_text() == "file"


@pytest.mark.skipif(os.name != "nt", reason="directory junctions exist on Windows only")
class TestRestoreNeverDeletesBehindAJunction:
    """git 은 정션(``mklink /J``)을 링크로 보지 않는다 — 그 자리에 파일을 놓으면 가리키는 폴더의 내용을 지운다."""

    @pytest.fixture
    def there(self, tmp_path):
        out = tmp_path / "out"
        (out / "sub").mkdir(parents=True)
        (out / "sub" / "f").write_text("not in any snapshot")
        return out

    @staticmethod
    def _junction(link: Path, target: Path) -> None:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))

    @pytest.mark.parametrize("path", ["p/j", "p", "p/*"])
    @pytest.mark.parametrize("inner", ["", "in", "node_modules/x"])
    def test_a_file_never_replaces_one(self, ws, there, path, inner):
        (ws / "p").mkdir()
        (ws / "p" / "j").write_text("file")
        first = _store(ws).head()
        (ws / "p" / "j").unlink()
        link = ws / "p" / "j" / inner if inner else ws / "p" / "j"
        link.parent.mkdir(parents=True, exist_ok=True)
        self._junction(link, there)
        name = link.relative_to(ws).as_posix()
        s = _store(ws)
        ok, msg = s.restore(path, at=first)
        assert not ok and f"behind the directory junction `{name}`" in msg
        assert "Nothing was changed. Move `p/j` away first" in msg
        assert (there / "sub" / "f").read_text() == "not in any snapshot"
        (ws / "p" / "j").rename(ws / "away")  # 그 말대로 하면 된다
        assert s.restore("p/j", at=first)[0]
        assert (ws / "p" / "j").read_text() == "file"
        assert (there / "sub" / "f").read_text() == "not in any snapshot"

    def test_a_junction_to_a_repository(self, ws, tmp_path):
        """너머가 저장소여도 말하는 것은 정션이다 — 옮길 것이 그것이다."""
        (ws / "j").write_text("file")
        first = _store(ws).head()
        (ws / "j").unlink()
        _repository(tmp_path / "repo")
        self._junction(ws / "j", tmp_path / "repo")
        ok, msg = _store(ws).restore("j", at=first)
        assert not ok and "behind the directory junction `j`" in msg
        assert (tmp_path / "repo" / "f").read_text() == "not committed"


class TestRestoreHoldsTheIndexLock:
    """복원은 실제 색인을 쓴다(``checkout <커밋> -- <경로>``) — 체크포인트와 같은 락 안에서 (R15, 병렬 턴의 전제). 락
    밖이면 한 턴의 체크포인트(``add``·``commit``)와 다른 턴의 복원이 한 색인을 동시에 고친다.

    이 테스트가 락을 쥔 동안 다른 스레드의 복원은 ``checkout`` 에 닿지 못한다 — 락을 기다리기 시작한 것(또는 락 없이
    끝난 것)을 Event 로 알고 나서 놓는다. 기다림마다 시한이 있다."""

    _BOUND = 10

    @pytest.mark.parametrize("explicit", [False, True])
    def test_checkout_waits_for_a_running_checkpoint(self, ws, explicit):
        s = _store(ws)
        first = s.head()
        (ws / "main.db-wal").write_bytes(b"corrupted")
        s.checkpoint("after damage", force=True)
        progressed = threading.Event()  # 복원이 락을 기다리기 시작했거나 끝났다
        held = threading.Event()  # 이 테스트가 락을 쥐고 있다

        class Watched:
            def __init__(self, real) -> None:
                self.real = real

            def __enter__(self):
                progressed.set()
                return self.real.__enter__()

            def __exit__(self, *exc):
                return self.real.__exit__(*exc)

        real_lock = s._lock
        s._lock = Watched(real_lock)
        checkouts: list[bool] = []
        git = s._git

        def watched_git(*args, **kw):
            if args[:1] == ("checkout",):
                checkouts.append(held.is_set())
            return git(*args, **kw)

        s._git = watched_git
        out: list = []

        def restore() -> None:
            out.append(s.restore("main.db-wal", at=first if explicit else None))
            progressed.set()

        with real_lock:
            held.set()
            t = threading.Thread(target=restore)
            t.start()
            assert progressed.wait(self._BOUND)
            held.clear()
        t.join(self._BOUND)
        assert not t.is_alive()
        assert checkouts == [False]  # 락을 쥔 동안에는 색인을 고치지 않았다
        assert out[0][0] is True, out
        assert (ws / "main.db-wal").read_bytes() == b"wal-bytes"


class TestSessionBoundary:
    """저장소는 세션을 넘어 이어진다(사용자 결정, 2026-10-30) — 시작 커밋이 경계다."""

    def test_session_start_is_committed_even_without_changes(self, ws):
        s = GitSnapshot(ws, min_interval_s=0)
        assert s.init("sess-1")
        first = s.head()
        assert s.label(first) == "session start (sess-1)"
        reset_snapshot()
        again = GitSnapshot(ws, min_interval_s=0)
        assert again.init("sess-2")  # 워크스페이스는 그대로 — 그래도 경계 커밋
        assert again.head() != first
        assert [m for _, m in again.log()][:2] == [
            "session start (sess-2)",
            "session start (sess-1)",
        ]

    def test_empty_workspace_still_gets_a_start_commit(self, tmp_path):
        empty = tmp_path / "empty"
        empty.mkdir()
        s = GitSnapshot(empty, min_interval_s=0)
        assert s.init()
        assert s.head() is not None and s.label(s.head()) == "session start"

    def test_turn_checkpoints_still_skip_when_nothing_changed(self, ws):
        s = _store(ws)
        assert s.checkpoint("before shell (turn 2)") is None


class TestLabel:
    def test_label_folds_the_call_summary_to_one_line(self):
        assert checkpoint_label("shell", 7, "sqlite3 main.db") == (
            "before shell (turn 7): sqlite3 main.db"
        )
        assert checkpoint_label("shell", 7, "") == "before shell (turn 7)"
        assert checkpoint_label("shell", 3, "ls\n\nwc  -l") == (
            "before shell (turn 3): ls wc -l"
        )
        long = "x" * 200
        lab = checkpoint_label("shell", 1, long)
        assert lab == "before shell (turn 1): " + "x" * (LABEL_SUMMARY_CHARS - 1) + "…"


class TestNestedRepos:
    def test_nested_repo_is_recorded_not_stored(self, ws):
        sub = ws / "lib"
        sub.mkdir()
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
        subprocess.run(["git", "init", "-q"], cwd=sub, env=env, check=True)
        (sub / "tracked.txt").write_text("t")
        subprocess.run(["git", "add", "."], cwd=sub, env=env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "i"], cwd=sub, env=env, check=True)
        (sub / "tracked.txt").write_text("dirty")
        (sub / "untracked.txt").write_text("u")
        s = _store(ws)
        assert [n.path for n in s.nested] == ["lib"]
        assert set(s.nested[0].dirty) == {"tracked.txt", "untracked.txt"}
        assert s.nested[0].head != "(no commits)"
        modes = s._git("ls-tree", "HEAD").stdout
        assert "160000" in modes and "lib" in modes  # gitlink
        assert "nested" in s.notice().lower() and "`lib`" in s.notice()


class TestAvailability:
    def test_git_missing_disables_with_a_reason(self, ws, monkeypatch):
        monkeypatch.setattr("agent_cli.snapshot.shutil.which", lambda _n: None)
        s = GitSnapshot(ws)
        assert not s.init()
        assert not s.enabled and "git not found" in s.reason
        assert s.checkpoint("x") is None
        assert not (ws / ".agent-cli").exists()

    def test_session_singleton_per_workspace(self, ws, tmp_path):
        a = get_snapshot(ws, create=True)
        assert a is get_snapshot(ws)
        assert get_snapshot(tmp_path / "other") is None


class TestCaps:
    def test_file_size_cap_excludes_only_the_big_file(self, ws):
        (ws / "huge.bin").write_bytes(b"x" * 2048)
        s = _store(ws, file_max_bytes=1024)
        listed = s._git("ls-tree", "-r", "--name-only", "HEAD").stdout.split()
        assert "huge.bin" not in listed and "main.db" in listed

    def test_file_count_cap_turns_off_per_turn_checkpoints(self, ws):
        s = _store(ws, file_count_max=1)
        assert s.head() is not None  # 시작 스냅샷은 찍는다
        assert s.per_turn is False
        (ws / "n.txt").write_text("n")
        assert s.checkpoint("turn") is None
        assert s.checkpoint("end", force=True) is not None


class TestKnobs:
    def test_defaults_and_env(self, monkeypatch):
        from agent_cli.constants import snapshot_knobs

        for k in (
            "AGENT_CLI_SNAPSHOT",
            "AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S",
            "AGENT_CLI_SNAPSHOT_FILE_MAX_BYTES",
            "AGENT_CLI_SNAPSHOT_FILE_COUNT_MAX",
            "AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB",
        ):
            monkeypatch.delenv(k, raising=False)
        k = snapshot_knobs()
        assert k == {
            "enabled": True,
            "min_interval_s": 10.0,
            "file_max_bytes": -1,
            "file_count_max": -1,
            "ignored_max_mb": -1,
        }
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT", "0")
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_FILE_MAX_BYTES", "1024")
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S", "oops")
        k = snapshot_knobs()
        assert k["enabled"] is False and k["file_max_bytes"] == 1024
        assert k["min_interval_s"] == 10.0  # 오타는 기본값


class TestBuiltinHook:
    """저장소는 `runtime.build_snapshot_store` 가 세우고, 훅은 안내·체크포인트만."""

    def _hook(self):
        from agent_cli.hooks.loader import BUILTIN_HOOKS_DIR, _load_module

        mod = _load_module(BUILTIN_HOOKS_DIR / "10_snapshot.py")
        assert mod is not None
        return mod

    def test_notice_only_when_the_bootstrap_built_a_store(self, ws, monkeypatch):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        hook = self._hook()
        ctx = MagicMock()
        hook.on_session_start(ctx)  # 부트스트랩 전 — 저장소 없음
        ctx.inject_system_section.assert_not_called()
        assert build_snapshot_store() is not None
        hook.on_session_start(ctx)
        ctx.inject_system_section.assert_called_once()
        title, body = ctx.inject_system_section.call_args.args
        assert title == "Workspace snapshot" and "`snapshot` tool" in body
        assert get_snapshot(ws).head() is not None

    def test_disabled_by_knob_means_no_store_no_notice(self, ws, monkeypatch):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT", "0")
        assert build_snapshot_store() is None
        ctx = MagicMock()
        self._hook().on_session_start(ctx)
        ctx.inject_system_section.assert_not_called()
        assert not (ws / ".agent-cli").exists()

    def test_git_missing_means_no_store_and_a_human_line(self, ws, monkeypatch):
        from unittest.mock import patch

        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setattr("agent_cli.snapshot.shutil.which", lambda _n: None)
        renderer = MagicMock()
        with patch("agent_cli.render.get_renderer", return_value=renderer):
            assert build_snapshot_store() is None
        assert "Snapshots off" in renderer.status.call_args.args[1]
        ctx = MagicMock()
        self._hook().on_session_start(ctx)
        ctx.inject_system_section.assert_not_called()

    def test_pre_tool_use_checkpoints_mutating_tools_only(self, ws, monkeypatch):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S", "0")
        store = build_snapshot_store()
        hook = self._hook()
        h0 = store.head()
        (ws / "src" / "a.py").write_text("v2\n")
        hook.pre_tool_use(MagicMock(tool_name="read_file", turn=3, tool_input={}))
        assert store.head() == h0, "읽기 도구는 체크포인트를 안 찍는다"
        hook.pre_tool_use(MagicMock(tool_name="shell", turn=3, tool_input={}))
        assert store.head() != h0
        (ws / "src" / "a.py").write_text("v3\n")
        hook.on_session_end(MagicMock(turn=9))
        assert next(m for _, m in store.log()).startswith("session end")

    @pytest.mark.parametrize("tool", ["edit_file", "write_file", "shell"])
    def test_each_mutating_tool_checkpoints(self, ws, monkeypatch, tool):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S", "0")
        store = build_snapshot_store()
        h0 = store.head()
        (ws / "src" / "a.py").write_text("changed\n")
        self._hook().pre_tool_use(MagicMock(tool_name=tool, turn=2, tool_input={}))
        assert store.head() != h0, f"{tool} 직전에 체크포인트가 없다"
        assert next(m for _, m in store.log()) == f"before {tool} (turn 2)"

    def test_mutating_tools_come_from_the_store_module(self):
        """훅과 모델 문구가 같은 상수를 본다(S3)."""
        assert self._hook().MUTATING_TOOLS is MUTATING_TOOLS
        assert MUTATING_TOOLS == ("shell", "edit_file", "write_file")

    @pytest.mark.parametrize(
        ("tool", "tool_input", "want"),
        [
            (
                "shell",
                {"command": "sqlite3 main.db  'PRAGMA x'"},
                "sqlite3 main.db 'PRAGMA x'",
            ),
            ("edit_file", {"path": "src/a.py", "edits": []}, "src/a.py"),
            ("write_file", {"path": "out.txt", "content": "zzz"}, "out.txt"),
        ],
    )
    def test_label_carries_the_call_summary(
        self, ws, monkeypatch, tool, tool_input, want
    ):
        """라벨만으로 "망치기 직전" 을 고를 수 있게 — 종전 "before shell (turn 18)" 은
        history 를 열어야 어느 명령인지 알았다(S4)."""
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S", "0")
        store = build_snapshot_store("s1")
        (ws / "src" / "a.py").write_text("changed\n")
        self._hook().pre_tool_use(
            MagicMock(tool_name=tool, turn=6, tool_input=tool_input)
        )
        assert next(m for _, m in store.log()) == f"before {tool} (turn 6): {want}"
        assert [m for _, m in store.log()][-1] == "session start (s1)"

    def test_label_survives_a_non_dict_input(self, ws, monkeypatch):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S", "0")
        store = build_snapshot_store()
        (ws / "src" / "a.py").write_text("changed\n")
        self._hook().pre_tool_use(
            MagicMock(tool_name="shell", turn=6, tool_input="raw")
        )
        assert next(m for _, m in store.log()) == "before shell (turn 6)"

    @pytest.mark.parametrize(
        "tool", ["read_file", "code_index", "monitor", "agent", "fetch"]
    )
    def test_non_mutating_tools_do_not(self, ws, monkeypatch, tool):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S", "0")
        store = build_snapshot_store()
        h0 = store.head()
        (ws / "src" / "a.py").write_text("changed\n")
        self._hook().pre_tool_use(MagicMock(tool_name=tool, turn=2, tool_input={}))
        assert store.head() == h0

    def test_a_batch_of_three_ops_within_the_interval_commits_once(
        self, ws, monkeypatch
    ):
        """한 턴의 shell·edit·write 배치 — 훅은 op 마다 불리지만 최소 간격 안이라 첫
        op 앞의 체크포인트 하나만 남는다(배치 직전 상태)."""
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S", "3600")
        store = build_snapshot_store()
        # 시작 커밋 뒤 간격이 지났다고 친다 — monotonic 은 부팅 기준이라 0.0 으로
        # 두면 갓 켜진 CI 러너(uptime < 3600s)에서 "아직 간격 안" 이 된다.
        store._last_checkpoint = time.monotonic() - 3601
        n0 = _n_snapshots(store)
        hook = self._hook()
        for tool in ("shell", "edit_file", "write_file"):
            (ws / "src" / "a.py").write_text(f"by {tool}\n")
            hook.pre_tool_use(MagicMock(tool_name=tool, turn=4, tool_input={}))
        assert _n_snapshots(store) == n0 + 1
        assert next(m for _, m in store.log()) == "before shell (turn 4)"

    def test_an_op_after_the_interval_commits_again(self, ws, monkeypatch):
        """간격이 지나면(긴 shell 뒤의 edit) 중간 상태도 남는다 — 간격은 비용 제한이지
        "턴당 하나" 가 아니다."""
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_MIN_INTERVAL_S", "3600")
        store = build_snapshot_store()
        # 간격이 지난 것은 시계를 기다리지 않고 마지막 체크포인트 시각을 물려서 만든다 — 짧은 간격과
        # `sleep` 에 기대면 느린 러너에서 첫 커밋이 간격보다 오래 걸려 둘째 op 도 커밋된다(CI 실패).
        store._last_checkpoint = time.monotonic() - 3601  # 시작 커밋 뒤 간격이 지났다
        n0 = _n_snapshots(store)
        hook = self._hook()
        (ws / "src" / "a.py").write_text("v2\n")
        hook.pre_tool_use(MagicMock(tool_name="shell", turn=4, tool_input={}))
        (ws / "src" / "a.py").write_text("v3\n")
        hook.pre_tool_use(
            MagicMock(tool_name="edit_file", turn=4, tool_input={})
        )  # 간격 안 — 건너뜀
        assert _n_snapshots(store) == n0 + 1
        store._last_checkpoint = time.monotonic() - 3601  # 간격이 지났다
        hook.pre_tool_use(
            MagicMock(tool_name="write_file", turn=4, tool_input={})
        )  # 간격 지남
        assert _n_snapshots(store) == n0 + 2
        assert [m for _, m in store.log()][:2] == [
            "before write_file (turn 4)",
            "before shell (turn 4)",
        ]

    def test_second_loop_reuses_the_store(self, ws, monkeypatch):
        """서브에이전트 루프의 OnSessionStart 가 또 와도 저장소는 하나, init 도 한 번."""
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        store = build_snapshot_store()
        n = _n_snapshots(store)
        hook = self._hook()
        hook.on_session_start(MagicMock())
        hook.on_session_start(MagicMock())
        assert get_snapshot(ws) is store and _n_snapshots(store) == n


class TestToolAdvertising:
    """`snapshot` 도구는 저장소가 섰을 때만 tools_list 에 남는다 (requires_handler)."""

    def _tools(self):
        from unittest.mock import MagicMock

        from agent_cli.providers.capabilities import ModelCapabilities
        from tests.loop_ports import split_ports
        from tests.loopkit import make_loop

        caps = ModelCapabilities(
            context_window=4096, max_output_tokens=2048, supports_thinking=False
        )
        loop = make_loop(
            query="q",
            provider=MagicMock(),
            capabilities=caps,
            model="m",
            **split_ports({}),
        )
        return list(loop._config.tools_list)

    def test_absent_without_a_store(self, ws, monkeypatch):
        monkeypatch.chdir(ws)
        assert "snapshot" not in self._tools()

    def test_present_with_a_store(self, ws, monkeypatch):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        assert build_snapshot_store() is not None
        tools = self._tools()
        assert "snapshot" in tools
        assert tools.index("snapshot") == tools.index("schedule") + 1

    def test_both_bootstraps_build_the_store(self):
        import ast
        from pathlib import Path

        src = Path(__import__("agent_cli.main", fromlist=["x"]).__file__).read_text()
        calls = [
            n
            for n in ast.walk(ast.parse(src))
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "build_snapshot_store"
        ]
        assert calls == [], "호스트가 직접 부른다 — 조립이 두 벌로 돌아갔다"
        # v10.131.0: 자리는 run·web 공용 조립 `runtime.build_session_stores` 하나이고,
        # 두 호스트가 그것을 부른다 — 한쪽만 고치면 run 과 web 이 갈리던 자리.
        rt = Path(__import__("agent_cli.runtime", fromlist=["x"]).__file__).read_text()
        tree = ast.parse(rt)
        (stores,) = [
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "build_session_stores"
        ]
        inside = [
            n
            for n in ast.walk(stores)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "build_snapshot_store"
        ]
        everywhere = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "build_snapshot_store"
        ]
        assert len(inside) == len(everywhere) == 1
        for host in ("run", "web"):
            (fn,) = [
                n
                for n in ast.parse(src).body
                if isinstance(n, ast.FunctionDef) and n.name == host
            ]
            assert "build_session_stores(" in ast.get_source_segment(src, fn), host


def test_scan_cost_is_bounded_when_unchanged(ws):
    """변화 없는 체크포인트는 git 의 index(size·mtime) 비교만 — 수백 파일에 수십 ms."""
    for i in range(300):
        (ws / "src" / f"f{i}.py").write_text(f"# {i}\n")
    s = _store(ws)
    t0 = time.monotonic()
    for _ in range(3):
        assert s.checkpoint("idle", force=True) is None
    assert (time.monotonic() - t0) / 3 < 1.0


class TestOffCause:
    """저장소가 서지 못한 까닭 (v10.144.2) — 발생 지점이 닫힌 어휘로 정하고, runtime 이
    ``reset_snapshot(off=…)`` 로 남기고, ``snapshot_off()`` 가 읽는다."""

    def _build(self, ws, monkeypatch):
        from unittest.mock import patch

        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        with patch("agent_cli.render.get_renderer", return_value=MagicMock()):
            return build_snapshot_store("sess-off")

    def test_knob_off(self, ws, monkeypatch):
        from agent_cli.snapshot import snapshot_off

        monkeypatch.setenv("AGENT_CLI_SNAPSHOT", "0")
        assert self._build(ws, monkeypatch) is None
        assert snapshot_off() == ("disabled", "")

    def test_git_missing(self, ws, monkeypatch):
        from agent_cli.snapshot import snapshot_off

        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setattr("agent_cli.snapshot.shutil.which", lambda _n: None)
        assert self._build(ws, monkeypatch) is None
        assert snapshot_off() == ("git_missing", "git not found")
        assert get_snapshot(ws) is None  # 실패한 저장소는 남지 않는다

    def test_git_broken(self, ws, monkeypatch):
        from agent_cli.snapshot import snapshot_off

        def broken(*_a, **_k):
            raise OSError(8, "Exec format error")

        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        monkeypatch.setattr("agent_cli.snapshot.shutil.which", lambda _n: "/x/git")
        monkeypatch.setattr("agent_cli.snapshot.subprocess.run", broken)
        assert self._build(ws, monkeypatch) is None
        cause, detail = snapshot_off()
        assert cause == "git_broken" and detail.startswith("git --version failed: ")

    def test_init_failed(self, ws, monkeypatch):
        from agent_cli.snapshot import snapshot_off

        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        (ws / ".agent-cli").write_text("a file where the folder should be")
        assert self._build(ws, monkeypatch) is None
        cause, detail = snapshot_off()
        assert cause == "init_failed" and detail.startswith("FileExistsError: ")

    def test_success_clears_the_cause(self, ws, monkeypatch):
        from agent_cli.snapshot import snapshot_off

        reset_snapshot(off=("disabled", ""))
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT", raising=False)
        assert self._build(ws, monkeypatch) is not None
        assert snapshot_off() is None

    def test_reset_sets_exactly_what_it_is_given(self):
        from agent_cli.snapshot import OFF_CAUSES, snapshot_off

        for cause in OFF_CAUSES:
            reset_snapshot(off=(cause, "d"))
            assert snapshot_off() == (cause, "d")
        reset_snapshot()
        assert snapshot_off() is None
        with pytest.raises(ValueError):
            reset_snapshot(off=("bogus", "d"))
        assert snapshot_off() is None  # 거절된 호출은 아무것도 바꾸지 않는다

    def test_init_failure_names_its_cause(self, ws, monkeypatch):
        monkeypatch.setattr("agent_cli.snapshot.shutil.which", lambda _n: None)
        s = GitSnapshot(ws)
        assert s.init("x") is False
        assert (s.off_cause, s.reason) == ("git_missing", "git not found")
        ok = GitSnapshot(ws / "src")
        monkeypatch.undo()
        assert ok.init("y") is True and ok.off_cause is None
