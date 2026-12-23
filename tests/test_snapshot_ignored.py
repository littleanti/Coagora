"""큰 무시된 폴더를 스냅샷에서 뺀다 (docs/snapshot/DESIGN.md §10) — 실제 git 으로.

고정하는 계약: 기본은 전부 담는다(되돌리기가 무시된 파일도 되돌린다) · 상한을 넘는 것만 빠진다 · 뺀 것은 "모른다" 다 —
되돌리기가 지우지도 덮어쓰지도 되돌렸다고 하지도 않고, Changes 가 지워졌다·생겼다고 세지 않는다. 세션마다 노브가 달라도
같다 · 뺀 것이 있으면 경로는 글자 그대로다(패턴이 뺀 것에 닿지 않는다) · 오래 걸린 스냅샷은 사람에게 한 줄, 까닭을 찾는 시간은 묶인다.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_cli import snapshot as snapshot_mod
from agent_cli import snapshot_ignored
from agent_cli.constants import snapshot_knobs
from agent_cli.snapshot import (
    GitSnapshot,
    get_snapshot,
    git_available,
    reset_snapshot,
)
from agent_cli.snapshot_ignored import (
    MB,
    LeftOut,
    Size,
    destroyed_by,
    entry_names,
    is_folder,
    measure,
    printable,
    size_text,
)
from agent_cli.tools.snapshot_tool import SnapshotTool

pytestmark = pytest.mark.skipif(not git_available()[0], reason="git not installed")

LIMIT = 1000  # 바이트 — 시험의 "큰" 것은 이보다 크다
BIG = b"b" * 700
NEWER = b"n" * 1500


@pytest.fixture
def ws(tmp_path):
    w = tmp_path / "ws"
    for d in ("data/deep", "cache", "src/build"):
        (w / d).mkdir(parents=True)
    (w / ".gitignore").write_text("data/\ncache/\nbuild/\n*.bin\n")
    (w / "data" / "a").write_bytes(BIG)
    (w / "data" / "deep" / "b").write_bytes(BIG)
    (w / "cache" / "c").write_text("small")
    (w / "src" / "a.py").write_text("print(1)\n")
    (w / "src" / "build" / "o").write_bytes(BIG * 2)
    return w


@pytest.fixture(autouse=True)
def _reset():
    reset_snapshot()
    yield
    reset_snapshot()


def _store(ws, limit=LIMIT, sid=None) -> GitSnapshot:
    s = GitSnapshot(ws, min_interval_s=0, ignored_max_bytes=limit)
    assert s.init(sid), s.reason
    return s


def _tree(store, rev="HEAD") -> set[str]:
    return set(store._git("ls-tree", "-r", "--name-only", rev).stdout.split())


def _everything(ws) -> dict[str, bytes | None]:
    """워크스페이스 전체(스냅샷 저장소만 빼고) — 폴더는 None."""
    return {
        p.relative_to(ws).as_posix(): p.read_bytes() if p.is_file() else None
        for p in ws.rglob("*")
        if ".agent-cli" not in p.parts
    }


def _hook(monkeypatch, renderer):
    from agent_cli.hooks.loader import BUILTIN_HOOKS_DIR, _load_module

    hook = _load_module(BUILTIN_HOOKS_DIR / "10_snapshot.py")
    monkeypatch.setattr(hook, "get_renderer", lambda: renderer)
    return hook


def _paths(report) -> list[str]:
    return [f["path"] for f in report.files]


class TestWhatIsLeftOut:
    def test_everything_is_kept_by_default(self, ws):
        s = _store(ws, limit=-1)
        assert s.left_out == ()
        assert {"data/a", "data/deep/b", "cache/c", "src/build/o"} <= _tree(s)
        assert s._git("log", "-1", "--format=%B").stdout.strip() == "session start"
        (ws / "data" / "a").unlink()
        ok, msg = s.restore("data/a")
        assert ok and (ws / "data" / "a").read_bytes() == BIG
        assert "left out" not in msg + s.notice()

    def test_only_ignored_entries_over_the_limit(self, ws):
        (ws / "big.txt").write_bytes(BIG * 3)  # 크지만 무시되지 않는다
        (ws / "one.bin").write_bytes(BIG * 3)  # 무시된 파일 하나
        s = _store(ws)
        assert s.left_out == ("data", "one.bin", "src/build")
        assert _tree(s) == {".gitignore", "big.txt", "cache/c", "src/a.py"}

    def test_the_limit_itself_is_kept(self, ws):
        assert _store(ws, limit=2 * len(BIG)).left_out == ()
        assert _store(ws, limit=2 * len(BIG) - 1).left_out == ("data", "src/build")

    def test_zero_leaves_every_ignored_folder_out(self, ws):
        assert _store(ws, limit=0).left_out == ("cache", "data", "src/build")

    def test_a_folder_that_only_happens_to_hold_ignored_files_is_kept(self, ws):
        """``out/`` 자체는 무시되지 않는다 — 빼면 거기 새로 생긴 소스가 스냅샷에서 빠진다."""
        (ws / "out").mkdir()
        (ws / "out" / "x.bin").write_bytes(BIG * 3)
        s = _store(ws)
        assert "out" not in s.left_out and "out/x.bin" in s.left_out
        (ws / "out" / "new.txt").write_text("mine")
        assert s.checkpoint("c") and "out/new.txt" in _tree(s)

    def test_what_a_snapshot_never_takes_does_not_count(self, ws):
        """제외 폴더와 하위 git 저장소의 파일은 담지 않으므로 크기에 들지 않는다."""
        (ws / "cache" / "node_modules").mkdir()
        (ws / "cache" / "node_modules" / "x").write_bytes(BIG * 3)
        (ws / "cache" / "repo" / ".git").mkdir(parents=True)
        (ws / "cache" / "repo" / "y").write_bytes(BIG * 3)
        assert "cache" not in _store(ws).left_out

    def test_a_rule_for_the_contents_is_not_a_rule_for_the_folder(self, ws):
        """``data/*`` 는 ``data`` 자신을 무시하지 않는다 — 되살린 파일과 나중에 생긴 파일은 스냅샷에 있어야 한다."""
        (ws / ".gitignore").write_text("data/*\n!data/*.md\n")
        (ws / "data" / "deep" / "b").write_bytes(BIG * 3)
        s = _store(ws)
        assert s.left_out == ("data/deep",)  # data/a 는 상한 아래 — 저마다 하나로 센다
        (ws / "data" / "notes.md").write_text("mine")
        assert s.checkpoint("c")
        (ws / "data" / "notes.md").write_text("damaged")
        assert s.restore("data/notes.md")[0]
        assert (ws / "data" / "notes.md").read_text() == "mine"

    def test_names_are_not_patterns(self, ws):
        (ws / ".gitignore").write_text("st[*]r/\n[:]odd/\n")
        for d in ("st*r", "star", ":odd"):
            (ws / d).mkdir()
            (ws / d / "f").write_bytes(BIG * 3)
        (ws / "star" / "bar").write_text("`st*r` 를 패턴으로 읽으면 이것도 맞는다")
        s = _store(ws)
        assert s.left_out == (":odd", "st*r")
        assert {"star/f", "star/bar"} <= _tree(s) and not _tree(s) & {
            ":odd/f",
            "st*r/f",
        }

    def test_the_persons_own_ignore_file_does_not_count(
        self, ws, tmp_path, monkeypatch
    ):
        (tmp_path / "xdg" / "git").mkdir(parents=True)
        (tmp_path / "xdg" / "git" / "ignore").write_text("src/\n")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        assert _store(ws, limit=0).left_out == ("cache", "data", "src/build")
        # `data/*` 는 data 자신을 무시하지 않는다 — 전역 설정이 무시해도
        (tmp_path / "xdg" / "git" / "ignore").write_text("data/\n")
        (ws / ".gitignore").write_text("data/*\n!data/*.md\n")
        (ws / "data" / "a").write_bytes(BIG * 3)
        assert _store(ws).left_out == ("data/a",)

    def test_thousands_of_entries(self, ws, monkeypatch):
        """명령줄 하나에 다 들어가지 않는 수 — 스냅샷은 켜져 있고, 기록은 전부, 말은 몇 개만."""
        longest, run = [0], subprocess.run

        def measured(args, **kw):
            longest.append(sum(map(len, args)))
            return run(args, **kw)

        monkeypatch.setattr(subprocess, "run", measured)
        names = [f"src/{i:05d}-{'x' * 180}.bin" for i in range(1500)]
        for n in names:
            (ws / n).write_bytes(b"1")
        first = _store(ws, limit=-1, sid="s").head()
        for n in names[:2]:
            (ws / n).write_bytes(b"2")
        s = _store(ws, limit=0, sid="s")
        assert len(s.left_out) == 1503 and s._left_out_of("HEAD") == s.left_out
        assert _tree(s) == {".gitignore", "src/a.py"}
        assert " and 1493 more (ignored by" in s.notice() and len(s.notice()) < 5000
        (ws / "src" / "a.py").unlink()
        assert _paths(s.recount()) == ["src/a.py"]
        assert s.log(path="src")
        ok, msg = s.restore("src", at=first)
        assert ok and "and 1498 more — left out" in msg
        assert (ws / "src" / "a.py").exists() and (ws / names[0]).read_bytes() == b"2"
        assert s.clear() and s.recount().files == []
        assert max(longest) < 5000

    def test_new_files_there_stay_out_during_the_session(self, ws):
        s = _store(ws)
        (ws / "data" / "new").write_text("n")
        (ws / "src" / "a.py").write_text("print(2)\n")
        assert s.checkpoint("c")
        assert not any(p.startswith("data/") for p in _tree(s))

    def test_the_walks_skip_it(self, ws):
        """하위 저장소를 찾는 걸음과 파일 수 상한도 뺀 폴더에 들어가지 않는다."""
        (ws / "data" / "repo").mkdir()
        subprocess.run(["git", "init", "-q", str(ws / "data" / "repo")], check=True)
        s = GitSnapshot(ws, ignored_max_bytes=LIMIT, file_count_max=3)
        assert s.init()
        assert s.nested == [] and s.per_turn is True  # .gitignore·cache/c·src/a.py
        assert [n.path for n in _store(ws, limit=-1).nested] == [str(Path("data/repo"))]

    def test_an_unreadable_listing_leaves_nothing_out(self, ws):
        fail = subprocess.CompletedProcess([], 1, stdout="", stderr="x")
        s = GitSnapshot(ws, ignored_max_bytes=0)
        with patch.object(s, "_git", return_value=fail):
            assert s._find_left_out() == ()


class TestRestoreNeverTouchesIt:
    def test_a_file_there_is_refused_and_untouched(self, ws):
        s = _store(ws)
        (ws / "data" / "a").write_text("damaged")
        for path in ("data/a", "data", str(ws / "data" / "a"), "data/never"):
            for at in (None, s.head()):
                ok, msg = s.restore(path, at=at)
                assert not ok and "is not in the snapshots" in msg, path
                assert "AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB" in msg
        assert (ws / "data" / "a").read_text() == "damaged"

    def test_a_copy_from_a_session_without_the_limit_is_not_used(self, ws):
        """앞 세션이 담아 둔 옛 판이 있다 — 지금 판을 담아 두지 않았으므로 덮어쓰지 않고, 새 스냅샷에도 옛 판이 없다."""
        old = _store(ws, limit=-1).head()
        (ws / "data" / "a").write_bytes(NEWER)
        s = _store(ws)
        assert not any(p.startswith("data/") for p in _tree(s))
        assert not s.restore("data/a")[0] and not s.restore("data/a", at=old)[0]
        assert (ws / "data" / "a").read_bytes() == NEWER

    def test_a_parent_folder_comes_back_without_it(self, ws):
        old = _store(ws, limit=-1).head()
        (ws / "src" / "build" / "o").write_bytes(NEWER)
        s = _store(ws)
        (ws / "src" / "a.py").unlink()
        ok, msg = s.restore("src")
        assert ok and (ws / "src" / "a.py").read_text() == "print(1)\n"
        assert msg.endswith("Not restored: `src/build` — left out of the snapshots.")
        (ws / "src" / "a.py").unlink()
        index = s._git("ls-files", "--stage").stdout
        ok, msg = s.restore("src", at=old)  # 그 스냅샷에는 옛 build 가 있다
        assert (
            s._git("ls-files", "--stage").stdout == index
        )  # 옛 build 가 색인에 오지 않는다
        assert ok and (ws / "src" / "a.py").exists() and "`src/build`" in msg
        assert (ws / "src" / "build" / "o").read_bytes() == NEWER

    def test_a_file_that_would_replace_the_folder_is_refused(self, ws):
        """폴더 자리에 파일이던 스냅샷 — git 은 폴더를 통째로 지우고 파일을 놓는다."""
        shutil.move(ws / "src", ws / "aside")
        (ws / "src").write_text("I was a file")
        old = _store(ws, limit=-1).head()
        (ws / "src").unlink()
        shutil.move(ws / "aside", ws / "src")
        s = _store(ws)
        ok, msg = s.restore("src", at=old)
        assert not ok and "would delete or overwrite `src/build`" in msg
        assert (ws / "src" / "build" / "o").read_bytes() == BIG * 2

    def test_a_file_at_its_own_place_does_not_come_back(self, ws):
        shutil.move(ws / "src" / "build", ws / "aside")
        (ws / "src" / "build").write_text("I was a file")
        old = _store(ws, limit=-1).head()
        (ws / "src" / "build").unlink()
        shutil.move(ws / "aside", ws / "src" / "build")
        ok, msg = _store(ws).restore("src", at=old)
        assert ok and "Not restored: `src/build`" in msg
        assert (ws / "src" / "build" / "o").read_bytes() == BIG * 2

    def test_the_automatic_pick_is_guarded_too(self, ws):
        s = _store(ws)
        with (
            patch.object(s, "_disk_blob", return_value=None),
            patch.object(s, "_checkout", return_value="no") as checkout,
        ):
            assert s.restore("src") == (False, "no")
        checkout.assert_called_once()

    def test_intact_is_said_only_of_a_snapshot_that_holds_it(self, ws):
        """뺀 세션 동안 지워졌다 — 다음 세션의 시작 스냅샷에는 그 파일이 없다."""
        first = _store(ws, limit=-1, sid="s0").head()
        _store(ws, sid="s1")
        (ws / "data" / "a").unlink()
        ok, msg = _store(ws, limit=-1, sid="s2").restore("data/a")
        assert ok and msg == (
            f'restored data/a from {first[:8]} — intact at "session start (s0)", '
            "changed after that snapshot."
        )

    @pytest.mark.parametrize("link", [False, True])
    def test_every_left_out_folder_in_the_way_counts(self, ws, link):
        """폴더 자리에 파일이나 링크이던 스냅샷 — 뺀 것이 여럿이어도, 앞의 것이 비켜 있어도 막는다."""
        shutil.move(ws / "src", ws / "aside")
        if link:
            (ws / "src").symlink_to("cache")
        else:
            (ws / "src").write_text("I was a file")
        old = _store(ws, limit=-1).head()
        (ws / "src").unlink()
        shutil.move(ws / "aside", ws / "src")
        s = _store(ws)
        assert s.left_out == ("data", "src/build")
        ok, msg = s.restore("src", at=old)
        assert not ok and "would delete or overwrite `src/build`" in msg
        assert (ws / "src" / "build" / "o").read_bytes() == BIG * 2

    def test_a_snapshot_that_holds_only_what_is_left_out(self, ws):
        (ws / "src" / "a.py").unlink()
        old = _store(ws, limit=-1).head()
        ok, msg = _store(ws).restore("src", at=old)
        assert not ok and "all that snapshot holds of 'src' is left out" in msg

    def test_files_that_did_not_change_are_not_written_again(self, ws):
        old = _store(ws).head()
        (ws / "src" / "b.py").write_text("one\ntwo\n")
        s = _store(ws)
        s.checkpoint("c")
        (ws / "src" / "b.py").write_text("one\nTWO\n")  # 같은 크기, 같은 초
        kept = (ws / "src" / "a.py").stat()
        assert s.restore("src", at=s.head())[0] and old
        assert (ws / "src" / "b.py").read_text() == "one\ntwo\n"
        assert (ws / "src" / "a.py").stat().st_mtime_ns == kept.st_mtime_ns
        assert (ws / "src" / "a.py").stat().st_ino == kept.st_ino
        assert not list(s.git_dir.glob("index.*"))

    def test_a_file_that_is_in_no_snapshot_as_it_is_now(self, ws):
        """디스크도 색인도 그 스냅샷과 다르다 — 되돌리기의 보통 경우다."""
        s = _store(ws)
        first = s.head()
        (ws / "src" / "a.py").write_text("second version")
        assert s.checkpoint("c")
        for path, at in (("src/a.py", first), ("src", first), ("src/a.py", None)):
            (ws / "src" / "a.py").write_text("a third version, never on record")
            ok, msg = s.restore(path, at=at)
            assert ok, msg
            want = "print(1)\n" if at else "second version"
            assert (ws / "src" / "a.py").read_text() == want

    @pytest.mark.parametrize("step", ["read-tree", "checkout-index"])
    def test_a_write_that_fails_is_an_error(self, ws, step):
        """`read-tree` 가 안 됐는데 이어 가면 지금 판을 쓰고 되돌렸다고 말한다."""
        s = _store(ws)
        real = s._git

        def git(*args, **kw):
            if args[0] == step:
                return subprocess.CompletedProcess([], 1, "", "error: disk full\n")
            return real(*args, **kw)

        with patch.object(s, "_git", side_effect=git):
            ok, msg = s.restore("src/a.py", at=s.head())
        assert not ok and "disk full" in msg

    def test_a_failing_checkout_is_an_error(self, ws):
        s = _store(ws)
        ok, msg = s.restore("src/a.py", at="0" * 40)
        assert not ok and msg

    def test_a_later_session_without_the_limit_tells_the_truth(self, ws):
        """뺀 세션의 스냅샷은 그 파일을 지운 것도, 거기까지 멀쩡했다는 증거도 아니다."""
        a = ws / "data" / "a"
        s0 = _store(ws, limit=-1, sid="s0")
        first = s0.head()
        a.write_bytes(NEWER)
        _store(ws, sid="s1")
        s2 = _store(ws, limit=-1, sid="s2")
        assert [label for _, label in s2.log(path="data/a")] == [
            "session start (s2) [`data`, `src/build` taken in again]",
            "session start (s0)",
        ]
        ok, msg = s2.restore("data/a")
        assert ok and a.read_bytes() == BIG
        assert msg == (
            f'restored data/a from {first[:8]} — intact at "session start (s0)", '
            'changed by "session start (s2)".'
        )
        ok, msg = s2.restore("src", at=s2._rev("HEAD^"))
        assert ok and "Not restored: `src/build`" in msg

    def test_the_tool_lists_no_snapshot_of_it(self, ws, monkeypatch):
        monkeypatch.chdir(ws)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB", "0")
        store = get_snapshot(ws, create=True)
        assert store.left_out == ("cache", "data", "src/build")
        res = SnapshotTool()._run({"mode": "list", "path": "data/a"})
        assert res.success and "is not in the snapshots" in res.output
        assert "session start" in SnapshotTool()._run({"mode": "list"}).output
        res = SnapshotTool()._run({"mode": "restore", "path": "data/a"})
        assert not res.success and "Nothing can be compared or restored" in res.error


#: git 이 패턴으로 읽는 경로들 — 뺀 것이 있을 때 글자 그대로 넘기지 않으면 뺀 것을 덮거나 지운다
PATTERNS = [
    "*",
    "?",
    "[d]",
    "d*",
    ":",
    "d/*",
    "d/b*",
    "*.csv",
    "**/*.csv",
    "*/x.csv",
    "?ata/x.csv",
    ":/",
    ":/data",
    ":(top)data",
    ":(glob)**",
    ":(icase)DATA",
    ":!keep.csv",
    ":(exclude)keep.csv",
]


class TestAPatternCannotReachIt:
    """git 은 우리가 고른 파일의 이름만 받는다 — 첫 겹은 뺀 것 안의 파일을 고르지 않는 것, 둘째 겹은 고른 파일이 디스크의
    뺀 것을 덮거나 지우지 않는지 보는 것."""

    @pytest.fixture
    def old(self, tmp_path):
        """앞 세션의 스냅샷: ``data/x.csv`` 옛 판, 파일이던 ``d``. 지금: 새 판과, 뺀 ``d/big`` 이 든 폴더 ``d``."""
        w = tmp_path / "ws"
        (w / "data").mkdir(parents=True)
        (w / ".gitignore").write_text("data/\nbig/\n")
        (w / "data" / "x.csv").write_bytes(BIG)
        (w / "d").write_text("I was a file")
        (w / "keep.csv").write_text("1")
        first = _store(w, limit=-1).head()
        (w / "data" / "x.csv").write_bytes(NEWER)
        (w / "keep.csv").write_text("2")
        (w / "d").unlink()
        (w / "d" / "big").mkdir(parents=True)
        (w / "d" / "big" / "p").write_bytes(NEWER)
        s = _store(w)
        assert s.left_out == ("d/big", "data")
        return w, s, first

    def test_an_old_copy_does_not_come_back(self, old):
        w, s, first = old
        ok, msg = s.restore("*.csv", at=first)
        assert not ok and (w / "data" / "x.csv").read_bytes() == NEWER
        assert msg == (
            "nothing named '*.csv' is in that snapshot, so nothing was changed. `path` is "
            "taken literally, not as a pattern, while something is left out of the "
            "snapshots (`d/big`, `data`)."
        )

    def test_the_folder_is_not_replaced_by_a_file(self, old):
        w, s, first = old
        ok, msg = s.restore("*", at=first)
        assert not ok and "nothing named '*'" in msg
        ok, msg = s.restore("d", at=first)
        assert not ok and msg == (
            "restoring 'd' from that snapshot would delete or overwrite `d/big`, which is "
            "left out of the snapshots. Nothing was changed."
        )
        assert (w / "d" / "big" / "p").read_bytes() == NEWER

    @pytest.mark.parametrize("path", [*PATTERNS, "d", "data", "data/x.csv"])
    @pytest.mark.parametrize("lines", ["both", "first alone", "second alone"])
    def test_nothing_changes(self, old, path, lines, monkeypatch):
        w, s, first = old
        if lines == "first alone" and path != "d":  # `d` 는 둘째 겹의 몫이다
            monkeypatch.setattr(snapshot_mod, "destroyed_by", lambda *a: None)
        if lines == "second alone":
            monkeypatch.setattr(LeftOut, "covering", lambda self, path: None)
        before = _everything(w)
        for at in (first, None):
            ok, msg = s.restore(path, at=at)
            assert not ok and msg, at
        assert _everything(w) == before

    def test_without_an_id_it_says_so_too(self, old):
        _, s, _ = old
        ok, msg = s.restore("*.csv")
        assert not ok and msg.startswith("no snapshot contains '*.csv' (paths are ")
        assert "directory). `path` is taken literally, not as a pattern" in msg

    def test_a_name_with_such_characters_is_found(self, old):
        w, s, _ = old
        (w / "a[1]*.txt").write_text("mine")
        assert s.checkpoint("c")
        (w / "a[1]*.txt").unlink()
        assert s.restore("a[1]*.txt")[0]
        assert (w / "a[1]*.txt").read_text() == "mine"

    def test_what_only_that_snapshot_left_out_counts(self, old):
        w, s, _ = old
        without = s.head()
        now = _store(w, limit=-1)
        before = _everything(w)
        ok, msg = now.restore("*.csv", at=without)
        assert not ok and "taken literally" in msg
        ok, msg = now.restore("data", at=without)
        assert not ok and "'data' is not in the snapshots" in msg
        assert _everything(w) == before

    @pytest.mark.parametrize("at", ["--ours", "-f", ":/session", "nope"])
    def test_an_id_that_is_no_snapshot_is_refused(self, old, at):
        """git 은 이것을 옵션이나 검색으로 읽는다 — 무엇을 뺀 스냅샷인지 알 수 없다."""
        w, s, _ = old
        before = _everything(w)
        for store in (s, _store(w, limit=-1)):
            assert store.restore("keep.csv", at=at) == (
                False,
                f"{at!r} is not a snapshot id",
            )
        assert _everything(w) == before

    def test_an_unreadable_snapshot_changes_nothing(self, old):
        _, s, first = old
        real = s._git

        def git(*args, **kw):
            if "ls-tree" in args:
                return subprocess.CompletedProcess([], 128, "", "fatal: broken\n")
            return real(*args, **kw)

        with patch.object(s, "_git", side_effect=git) as calls:
            ok, msg = s.restore("keep.csv", at=first)
        assert not ok and "broken" in msg
        assert not any("checkout" in str(c.args) for c in calls.call_args_list)

    def test_patterns_still_work_when_nothing_is_left_out(self, ws):
        """+pt.26 과 같은 호출 — 뺀 것이 없으면 경로를 고쳐 쓰지 않는다."""
        s = _store(ws, limit=-1)
        first = s.head()
        (ws / "src" / "a.py").write_text("print(2)\n")
        (ws / "data" / "a").write_bytes(NEWER)
        with patch.object(s, "_git", wraps=s._git) as git:
            ok, msg = s.restore("*a*", at=first)
        assert ok and msg == f'restored *a* from {first[:8]} ("session start")'
        assert (ws / "src" / "a.py").read_text() == "print(1)\n"
        assert (ws / "data" / "a").read_bytes() == BIG
        calls = [c.args for c in git.call_args_list]
        assert ("checkout", first, "--", "*a*") in calls
        assert not [c for c in calls if c[0] in ("diff", "config", "checkout-index")]
        assert s.log(path="*.py") == [(first[: len(s.log()[0][0])], "session start")]
        assert s.restore("*.py", at=":/session")[0]  # git 이 푸는 이름도 그대로
        assert s.restore("nope") == (
            False,
            "no snapshot contains 'nope' (paths are relative to the working directory)",
        )

    def test_a_folder_that_was_a_repository_comes_back(self, ws):
        """그 스냅샷의 하위 저장소 자리(gitlink)에 git 은 아무것도 쓰지 않는다 — 막을 까닭이 없다."""
        repo = ws / "src" / "repo"
        (repo / "build").mkdir(parents=True)
        (repo / "f").write_text("1")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        for args in (["init", "-q"], ["add", "f"], ["commit", "-qm", "x"]):
            subprocess.run([*git, *args], check=True)
        first = _store(ws, limit=-1).head()
        shutil.rmtree(repo / ".git")
        (repo / "build" / "o").write_bytes(NEWER)
        (ws / "src" / "a.py").unlink()
        s = _store(ws)
        assert "src/repo/build" in s.left_out
        ok, msg = s.restore("src", at=first)
        assert ok and "`src/repo/build`" in msg and (ws / "src" / "a.py").exists()
        assert (repo / "build" / "o").read_bytes() == NEWER
        assert (repo / "f").read_text() == "1"

    def test_the_tool_says_why_a_pattern_finds_nothing(self, ws, monkeypatch):
        monkeypatch.chdir(ws)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB", "0")
        get_snapshot(ws, create=True)
        res = SnapshotTool()._run({"mode": "list", "path": "*.py"})
        assert res.success and res.output.startswith("No snapshot contains '*.py'. `pa")
        assert "session start" in (
            SnapshotTool()._run({"mode": "list", "path": "src/a.py"}).output
        )

    def test_the_tool_answers_as_before_when_nothing_is_left_out(self, ws, monkeypatch):
        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB", raising=False)
        get_snapshot(ws, create=True)
        res = SnapshotTool()._run({"mode": "list", "path": "nope"})
        assert res.output == "No snapshot contains 'nope'."
        res = SnapshotTool()._run({"mode": "list", "path": "*.py"})
        assert res.output.count("\n- ") == 1


def test_only_a_real_folder_is_a_folder(tmp_path):
    (tmp_path / "file").write_text("1")
    (tmp_path / "link").symlink_to(tmp_path)
    assert is_folder(tmp_path)
    assert not any(is_folder(tmp_path / p) for p in ("file", "link", "nothing"))


def test_what_cannot_be_followed_is_still_there(tmp_path, monkeypatch):
    """`lstat` 은 되고 `stat` 은 안 되는 것도 지킨다 — 없는 것으로 보면 덮어쓴다."""
    (tmp_path / "data").mkdir()

    def stat(self, *, follow_symlinks=True):
        if follow_symlinks:
            raise PermissionError(self)
        return os.stat(self, follow_symlinks=False)

    monkeypatch.setattr(Path, "stat", stat)
    assert destroyed_by(tmp_path, ["data"], ("data",)) == ("data", "data")


@pytest.mark.skipif(os.name != "nt", reason="directory junctions exist on Windows only")
class TestJunctions:
    """git 은 정션(``mklink /J``)을 링크로 보지 않는다 — 그 자리에 파일을 놓으면 가리키는 폴더의 내용을 지우고, 그 아래에
    쓰면 가리키는 폴더에 쓴다."""

    @staticmethod
    def _junction(link: Path, target: Path) -> None:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))

    def _refused(self, ws, path, at):
        s = _store(ws)
        assert "data" in s.left_out
        before = _everything(ws)
        ok, msg = s.restore(path, at=at)
        assert not ok and "`data`, which is left out of the snapshots" in msg
        s.restore(path)
        assert _everything(ws) == before

    @pytest.mark.parametrize("path", ["p/j", "p"])
    def test_a_file_where_the_junction_is(self, ws, path):
        (ws / "p").mkdir()
        (ws / "p" / "j").write_text("file")
        first = _store(ws).head()
        (ws / "p" / "j").unlink()
        self._junction(ws / "p" / "j", ws / "data")
        self._refused(ws, path, first)

    @pytest.mark.parametrize("path", ["j/a", "j"])
    @pytest.mark.parametrize("inner", ["", "in", "in/deeper"])
    def test_a_file_behind_the_junction(self, ws, path, inner):
        target = ws / "data" / inner
        target.mkdir(parents=True, exist_ok=True)
        (target / "a").write_bytes(NEWER)
        (ws / "j").mkdir()
        (ws / "j" / "a").write_text("old")
        first = _store(ws).head()
        shutil.rmtree(ws / "j")
        self._junction(ws / "j", target)
        self._refused(ws, path, first)

    @pytest.mark.parametrize("name", ["a", "new"])
    def test_the_place_of_a_repository_behind_the_junction(self, ws, tmp_path, name):
        """git 은 저장소 자리의 파일(`data/a`)을 지우고 빈 폴더를, 아무것도 없으면(`data/new`) 빈 폴더를 만든다."""
        repo = ws / "j" / name
        repo.mkdir(parents=True)
        (repo / "f").write_text("1")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        for args in (["init", "-q"], ["add", "f"], ["commit", "-qm", "x"]):
            subprocess.run([*git, *args], check=True)
        first = _store(ws).head()
        (ws / "j").rename(tmp_path / "away")
        self._junction(ws / "j", ws / "data")
        for path in (f"j/{name}", "j"):
            self._refused(ws, path, first)

    @pytest.mark.parametrize("target", ["other", "data/sub"])
    @pytest.mark.parametrize("path", ["p/j", "p/j/x"])
    def test_a_junction_that_cannot_be_followed(self, ws, path, target):
        """가리키던 폴더가 파일이 됐다 — git 도 그 정션을 치우지도, 너머에 쓰지도 못한다."""
        (ws / path).parent.mkdir(parents=True)
        (ws / path).write_text("old")
        (ws / "p" / "k").write_text("old")
        first = _store(ws).head()
        shutil.rmtree(ws / "p")
        (ws / "p").mkdir()
        (ws / target).mkdir()
        self._junction(ws / "p" / "j", ws / target)
        (ws / target).rmdir()
        (ws / target).write_text("a file now")
        s = _store(ws)
        for asked in (path, "p"):
            ok, msg = s.restore(asked, at=first)
            assert not ok and "the directory junction `p/j` cannot be followed" in msg
            assert "Nothing was changed. Move `p/j` away first" in msg
        assert not (ws / "p" / "k").exists()
        assert (ws / target).read_text() == "a file now"
        (ws / "p" / "j").rename(ws / "away")  # 그 말대로 하면 된다
        assert s.restore(path, at=first)[0]
        assert (ws / path).read_text() == "old"
        assert (ws / target).read_text() == "a file now"

    def test_a_junction_elsewhere_is_no_reason(self, ws):
        (ws / "j").mkdir()
        (ws / "j" / "a").write_text("old")
        first = _store(ws).head()
        shutil.rmtree(ws / "j")
        (ws / "other").mkdir()
        self._junction(ws / "j", ws / "other")
        assert _store(ws).restore("j/a", at=first)[0]
        assert (ws / "other" / "a").read_text() == "old"


class TestNamesTheDiskTreatsAsOne:
    """대소문자를 가리지 않는 파일 시스템 — 그런 git 설정으로 흉내 낸다(시험은 가리는 디스크에서 돈다)."""

    @pytest.fixture
    def folded(self, ws):
        shutil.move(ws / "src" / "build", ws / "src" / "Build")
        first = _store(ws, limit=-1)
        old = first.head()
        first._git("config", "core.ignorecase", "true")
        shutil.move(ws / "src" / "Build", ws / "src" / "build")
        (ws / "src" / "build" / "o").write_bytes(NEWER)
        s = _store(ws)
        assert s.left_out == ("data", "src/build")
        return s, old

    def test_a_new_spelling_in_mid_session_is_still_left_out(self, ws, folded):
        s, _ = folded
        shutil.move(ws / "src" / "build", ws / "src" / "BUILD")
        (ws / "src" / "a.py").write_text("print(2)\n")
        assert s.checkpoint("c")
        assert not [p for p in _tree(s) if p.lower().startswith("src/build")]

    def test_restore_and_diff_know_the_other_spelling(self, ws, folded):
        s, first = folded
        before = _everything(ws)
        for path in ("src/BUILD", "src/Build/o", "DATA/a"):
            ok, msg = s.restore(path, at=first)
            assert not ok and "is not in the snapshots" in msg
            assert "is not in the snapshots" in s.change_diff(path)[1]
        ok, msg = s.restore("src", at=first)
        assert ok and "Not restored: `src/build`" in msg
        assert _everything(ws) == before  # 옛 이름의 폴더도 생기지 않는다

    def test_the_old_spelling_leaves_the_index(self, ws):
        """그런 디스크에서는 `add` 가 옛 이름을 지워진 것으로 보지 않는다 — 색인 맞춤이 직접 빼야 한다."""
        shutil.move(ws / "src" / "build", ws / "src" / "Build")
        _store(ws, limit=-1)._git("config", "core.ignorecase", "true")
        s = GitSnapshot(ws)
        assert "src/Build/o" in s._git("ls-files").stdout.split()
        s.left_out = ("src/build",)
        s._align_index_with_repos()
        left = s._git("ls-files").stdout.split()
        assert "src/Build/o" not in left and "src/a.py" in left

    def test_a_disk_that_tells_them_apart(self, ws):
        s = _store(ws)
        (ws / "DATA").mkdir()
        (ws / "DATA" / "n").write_text("n")
        assert s.checkpoint("c") and "DATA/n" in _tree(s)
        (ws / "DATA" / "n").unlink()
        assert s.restore("DATA/n")[0]


class TestDestroyedBy:
    @pytest.fixture
    def root(self, tmp_path):
        (tmp_path / "a" / "b" / "big").mkdir(parents=True)
        (tmp_path / "a" / "one.bin").write_text("x")
        return tmp_path

    @pytest.mark.parametrize("path", ["a", "a/b", "a/b/big", "a/b/big/x/y"])
    def test_a_file_in_the_way(self, root, path):
        assert destroyed_by(root, ["z", path], ("a/b/big",)) == (path, "a/b/big")

    @pytest.mark.parametrize("path", ["a/b/bigger", "a/b/x", "a/one.bin", "z/big"])
    def test_a_file_beside_it(self, root, path):
        assert destroyed_by(root, [path], ("a/b/big",)) is None

    def test_a_file_that_is_left_out(self, root):
        for path in ("a/one.bin", "a/one.bin/x"):
            assert destroyed_by(root, [path], ("a/one.bin",)) == (path, "a/one.bin")
        assert destroyed_by(root, ["a/b/x"], ("a/one.bin",)) is None

    def test_the_same_folder_under_another_name(self, root):
        """이름이 아니라 디스크의 같은 것인지로 본다(대소문자·유니코드 꼴)."""
        (root / "other").symlink_to(root / "a", target_is_directory=True)
        assert destroyed_by(root, ["other/b/big/x"], ("a/b/big",)) == (
            "other/b/big/x",
            "a/b/big",
        )
        assert destroyed_by(root, ["other"], ("a/b/big",)) is None  # 링크만 바뀐다

    def test_a_hard_link_is_another_file(self, root):
        for name in ("two.bin", "ONE.bin"):
            os.link(root / "a" / "one.bin", root / "a" / name)
        assert destroyed_by(root, ["a/two.bin"], ("a/one.bin",)) is None
        assert destroyed_by(root, ["a/ONE.bin"], ("a/one.bin",)) is not None

    def test_what_is_gone_from_the_disk_cannot_be_lost(self, root):
        shutil.rmtree(root / "a" / "b" / "big")
        assert destroyed_by(root, ["a", "a/b/big"], ("a/b/big",)) is None


class TestNamesThatAreNotUtf8:
    NAME = "caf\udce9"  # b"caf\xe9" — 파일 이름은 바이트다

    def test_such_a_folder_is_left_out(self, ws):
        with (ws / ".gitignore").open("ab") as f:
            f.write(b"caf*/\n")
        (ws / self.NAME).mkdir()
        (ws / self.NAME / "f").write_bytes(BIG * 3)
        s = _store(ws)
        assert self.NAME in s.left_out and s._left_out_of("HEAD") == s.left_out
        assert _tree(s) == {".gitignore", "cache/c", "src/a.py"}
        said = s.notice() + s.left_out_text(self.NAME) + s.restore(self.NAME)[1]
        said.encode("utf-8")
        assert "`caf?`" in said

    def test_a_slow_start_names_it(self, ws):
        with (ws / ".gitignore").open("ab") as f:
            f.write(b"caf*/\n")
        (ws / self.NAME).mkdir()
        (ws / self.NAME / "f").write_bytes(BIG * 3)
        line = _store(ws, limit=-1).slow_line(12)
        assert "in it is `caf?`" in line and line.encode("utf-8")

    def test_a_folder_with_such_a_file_comes_back(self, ws):
        s = _store(ws)
        (ws / "src" / self.NAME).write_text("1")
        first = s.checkpoint("c")
        (ws / "src" / self.NAME).unlink()
        assert s.restore("src", at=first)[0]
        assert (ws / "src" / self.NAME).read_text() == "1"

    @pytest.mark.parametrize("mark", ["\u2028", "\x85", "\x1c", "\n"])
    def test_a_name_that_ends_a_line(self, ws, mark):
        """목록은 본문 한 줄이다 — 줄로 읽히는 글자가 이름에 있어도 다음 세션까지 읽힌다."""
        name = f"od{mark}d"
        with (ws / ".gitignore").open("a", encoding="utf-8") as f:
            f.write("od*/\n")
        (ws / name).mkdir()
        (ws / name / "f").write_bytes(BIG * 3)
        s = _store(ws, sid="s")
        assert name in s._left_out_of("HEAD")
        (ws / "src" / "a.py").write_text("print(2)\n")
        for store in (s, _store(ws, limit=-1, sid="s")):
            assert _paths(store.recount()) == ["src/a.py"]
            assert store.change_diff("src/a.py")[0] and store.log(path="src/a.py")
            ok, msg = store.restore("src/a.py", at=s.baseline()[0])
            assert ok, msg
            (ws / "src" / "a.py").write_text("print(2)\n")


class TestARepositoryBesideIt:
    def test_a_file_never_replaces_a_repository(self, ws):
        """뺀 것이 있을 때의 되돌리기도 저장소를 지우지 않는다."""
        (ws / "d").write_text("file")
        first = _store(ws).head()
        (ws / "d").unlink()
        (ws / "d" / "sub").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(ws / "d" / "sub")], check=True)
        (ws / "d" / "sub" / "work").write_text("mine")
        s = _store(ws)
        for path in ("d", "d/"):
            ok, msg = s.restore(path, at=first)
            assert not ok and "would delete the git repository `d/sub`" in msg
        assert (ws / "d" / "sub" / "work").read_text() == "mine"


class TestHistoryNamesTheBoundary:
    def test_leaving_out_and_taking_in_again(self, ws):
        """폴더나 패턴으로 물으면 뺀 것이 빠진 스냅샷도 "바뀐" 것으로 나온다 — 그 까닭을 라벨에."""
        for sid, limit in (("s0", -1), ("s1", LIMIT), ("s2", LIMIT), ("s3", -1)):
            s = _store(ws, limit=limit, sid=sid)
        assert [label for _, label in s.log(path="src")] == [
            "session start (s3) [`data`, `src/build` taken in again]",
            "session start (s1) [from here on without `data`, `src/build`]",
            "session start (s0)",
        ]
        assert [label for _, label in s.log(path="*.py")] == ["session start (s0)"]

    def test_the_session_that_leaves_out_says_it_too(self, ws):
        _store(ws, limit=-1, sid="s0")
        s = _store(ws, sid="s1")
        assert [label for _, label in s.log(path="src")] == [
            "session start (s1) [from here on without `data`, `src/build`]",
            "session start (s0)",
        ]
        assert [label for _, label in s.log(path="src/a.py")] == ["session start (s0)"]


class TestChangesNeverClaimsIt:
    def test_changes_there_are_not_listed_and_it_says_so(self, ws):
        s = _store(ws, sid="s")
        (ws / "data" / "a").unlink()
        (ws / "src" / "a.py").write_text("print(2)\n")
        r = s.recount()
        assert _paths(r) == ["src/a.py"]
        assert [(n["cause"], n["dismissable"]) for n in r.notices] == [
            ("left_out", False)
        ]
        assert "Not compared: `data`, `src/build`" in r.notices[0]["text"]
        text, err = s.change_diff("data/a")
        assert text is None and "is not in the snapshots" in err
        assert s.change_diff("src/a.py")[0]

    @pytest.mark.parametrize("path", PATTERNS)
    def test_a_pattern_shows_nothing_of_it(self, ws, path):
        _store(ws, limit=-1, sid="s")
        (ws / "data" / "a").write_bytes(NEWER)
        (ws / "src" / "a.py").write_text("print(2)\n")
        text, err = _store(ws, sid="s").change_diff(path)
        assert text is None and err.startswith("nothing is named ")
        assert "taken literally, not as a pattern" in err

    def test_a_folder_shows_only_the_rest(self, ws):
        _store(ws, limit=-1, sid="s")
        (ws / "src" / "a.py").write_text("print(2)\n")
        (ws / "src" / "new.py").write_text("n\n")
        s = _store(ws, sid="s")
        text, _ = s.change_diff("src")
        assert "+print(2)" in text and "new.py" in text and "build" not in text
        (ws / "src" / "a.py").unlink()  # 지금 없는 것도 기준에는 있다
        assert "-print(1)" in s.change_diff("src/a.py")[0]
        assert "+n" in s.change_diff("src/new.py")[0]  # 기준에 없는 것도 지금은 있다

    def test_trees_that_cannot_be_cleaned_are_not_compared(self, ws):
        """기준에만 든 것을 못 뺐으면 지워졌다고 하지 않고, 모른다고 한다."""
        _store(ws, limit=-1, sid="s")
        (ws / "src" / "a.py").write_text("print(2)\n")
        s = _store(ws, sid="s")
        with patch.object(s._nested, "_tree", return_value=None):
            assert s.recount() is None
            assert s.change_diff("src/a.py") == (None, "nothing to compare")
        assert _paths(s.recount()) == ["src/a.py"]

    def test_a_name_that_looks_like_a_pattern_is_that_file(self, ws):
        for name in ("a[1].py", "a1.py"):
            (ws / "src" / name).write_text("1\n")
        _store(ws, sid="s")
        for name in ("a[1].py", "a1.py"):
            (ws / "src" / name).write_text("2\n")
        text, _ = _store(ws, sid="s").change_diff("src/a[1].py")
        assert text.count("+++ ") == 1 and "+++ b/src/a[1].py" in text

    def test_patterns_still_work_there_when_nothing_is_left_out(self, ws):
        s = _store(ws, limit=-1, sid="s")
        (ws / "src" / "a.py").write_text("print(2)\n")
        assert "+print(2)" in s.change_diff("*.py")[0]
        assert s.change_diff("nope") == ("", "")

    def test_a_folder_that_was_a_repository(self, ws):
        """일반 폴더 기록은 뺀 것을 담고 있을 수 있다 — 목록에도 diff 에도 지워졌다고 나오지 않는다."""
        repo = ws / "repo"
        (repo / "sub" / "build").mkdir(parents=True)
        (repo / "sub" / "build" / "o").write_bytes(BIG * 2)
        (repo / "sub" / "f").write_text("1\n")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        for args in (["init", "-q"], ["add", "sub/f"], ["commit", "-qm", "x"]):
            subprocess.run([*git, *args], check=True)
        first = _store(ws, limit=-1, sid="s")
        shutil.rmtree(repo / ".git")
        first.recount()
        (repo / "sub" / "f").write_text("2\n")
        assert "+2" in first.change_diff("repo/*")[0]  # 뺀 것이 없으면 패턴도 그대로
        s = _store(ws, sid="s")
        assert "repo/sub/build" in s.left_out
        assert _paths(s.recount()) == ["repo/sub/f"]
        text, _ = s.change_diff("repo/sub")
        assert "+2" in text and "build" not in text
        assert s.change_diff("repo/*") == ("", "")

    def test_nothing_is_said_of_a_former_repository_there(self, ws):
        """ "이제 나머지와 함께 추적한다" 는 뺀 폴더 안에서는 거짓이다."""
        repo = ws / "data" / "repo"
        repo.mkdir()
        (repo / "f").write_text("1")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        for args in (["init", "-q"], ["add", "f"], ["commit", "-qm", "x"]):
            subprocess.run([*git, *args], check=True)
        _store(ws, limit=-1, sid="s")
        shutil.rmtree(repo / ".git")
        notices = _store(ws, limit=-1, sid="s").recount().notices
        assert [n["repo"] for n in notices] == ["data/repo"]
        assert [n["cause"] for n in _store(ws, sid="s").recount().notices] == [
            "left_out"
        ]

    def test_a_nested_repository_beside_it(self, ws):
        repo = ws / "repo"
        repo.mkdir()
        (repo / "f").write_text("1\n")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        for args in (["init", "-q"], ["add", "f"], ["commit", "-qm", "x"]):
            subprocess.run([*git, *args], check=True)
        s = _store(ws, sid="s")
        (repo / "f").write_text("2\n")
        assert _paths(s.recount()) == ["repo/f"]
        assert "+2" in s.change_diff("repo/f")[0]

    def test_no_notice_by_default(self, ws):
        r = _store(ws, limit=-1, sid="s").recount()
        assert r.files == [] and r.notices == []

    @pytest.mark.parametrize("first, then", [(-1, LIMIT), (LIMIT, -1)])
    def test_a_resume_with_the_other_setting(self, ws, first, then):
        """기준 스냅샷에는 있고 지금은 뺐거나, 그 반대 — 통째로 지워졌거나 생긴 것이 아니다."""
        _store(ws, limit=first, sid="s")
        s = _store(ws, limit=then, sid="s")
        r = s.recount()
        assert r.files == []
        assert [n["cause"] for n in r.notices] == ["left_out"]
        text, err = s.change_diff("data/a")
        assert text is None and "is not in the snapshots" in err

    def test_clear_keeps_the_record_of_what_was_left_out(self, ws):
        base, _, report = _store(ws, sid="s").clear()
        assert report.files == []
        s = _store(ws, limit=-1, sid="s")
        assert s.baseline()[0] == base[0] and s.label(base[0]) == "baseline (cleared)"
        assert s.recount().files == []
        assert s.undo_clear()

    def test_a_nested_repository_there_is_not_shown(self, ws):
        repo = ws / "data" / "repo"
        repo.mkdir()
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        (repo / "f").write_text("1")
        for args in (["init", "-q"], ["add", "f"], ["commit", "-qm", "x"]):
            subprocess.run([*git, *args], check=True)
        _store(ws, limit=-1, sid="s")
        (repo / "f").write_text("2")
        assert "data/repo/f" in _paths(_store(ws, limit=-1, sid="s").recount())
        r = _store(ws, sid="s").recount()
        assert r.files == [] and r.repos == []


class TestWhatIsSaid:
    def test_the_model_is_told_what_is_missing(self, ws):
        s = GitSnapshot(ws, ignored_max_bytes=0)
        assert s.init()
        assert "Not in the snapshots: `cache`, `data`, `src/build` (" in s.notice()
        assert "larger than 0 MB" in s.notice()

    def test_the_ready_line_names_it(self, ws, monkeypatch):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB", "0")
        renderer = MagicMock()
        with patch("agent_cli.render.get_renderer", return_value=renderer):
            assert build_snapshot_store() is not None
        (line,) = [c.args[1] for c in renderer.status.call_args_list]
        assert line.endswith("nested repos), left out: `cache`, `data`, `src/build`")

    def test_a_slow_start_says_one_line(self, ws, monkeypatch):
        from agent_cli.runtime import build_snapshot_store

        monkeypatch.chdir(ws)
        monkeypatch.delenv("AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB", raising=False)
        monkeypatch.setattr(snapshot_mod, "SLOW_SNAPSHOT_S", -1.0)
        renderer = MagicMock()
        with patch("agent_cli.render.get_renderer", return_value=renderer):
            store = build_snapshot_store()
        # 부트스트랩에서는 말하지 않는다 — web 에는 아직 연결한 사람이 없다
        (ready,) = [c.args[1] for c in renderer.status.call_args_list]
        assert ready.endswith("nested repos)")
        hook = _hook(monkeypatch, renderer)
        for _ in range(2):  # 루프마다 불린다
            hook.on_session_start(MagicMock())
        _, slow = [c.args[1] for c in renderer.status.call_args_list]
        assert "the largest ignored folder in it is `data` (0 MB)" in slow
        assert "AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB=<MB>" in slow
        assert store.slow_line(100) == ""  # 세션에 한 번

    @pytest.mark.parametrize("event", ["pre_tool_use", "pre_wait", "on_session_end"])
    def test_a_slow_checkpoint_says_it_once(self, ws, monkeypatch, event):
        monkeypatch.chdir(ws)
        store = get_snapshot(ws, create=True)
        # 변경 도구 직전만 최소 간격을 지킨다 — 나머지는 간격 안이어도 찍는다
        store.min_interval_s = 0 if event == "pre_tool_use" else 1000
        renderer = MagicMock()
        hook = _hook(monkeypatch, renderer)
        ctx = MagicMock(tool_name="shell", tool_input={"command": "x"}, turn=3)
        real = store.checkpoint
        took = [0.0]

        def slow(label, **kw):
            took[0] += 7.0
            return real(label, **kw)

        clock = time.monotonic
        monkeypatch.setattr(store, "checkpoint", slow)
        monkeypatch.setattr(hook.time, "monotonic", lambda: clock() + took[0])
        (ws / "src" / "a.py").write_text("print(3)\n")
        getattr(hook, event)(ctx)
        getattr(hook, event)(ctx)
        (call,) = renderer.status.call_args_list
        assert call.args[0] == "running"
        assert call.args[1].startswith("📸 Snapshot took 7 s — the largest ignored")
        assert "(turn 3)" in store.log(1)[0][1]

    def test_five_seconds_is_not_slow(self, ws):
        s = _store(ws, limit=-1)
        assert s.slow_line(5.0) == ""
        assert s.slow_line(5.1).startswith("📸 Snapshot took 5 s")

    def test_nothing_ignored_gives_the_bare_fact(self, ws):
        (ws / ".gitignore").write_text("")
        assert _store(ws, limit=-1).slow_line(12) == "📸 Snapshot took 12 s."

    def test_what_is_already_left_out_is_not_named(self, ws):
        (ws / "one.bin").write_bytes(b"1" * (LIMIT - 1))
        line = _store(ws).slow_line(12)
        assert "largest ignored file in it is `one.bin`" in line

    def test_a_stuck_lookup_gives_up(self, ws):
        s = _store(ws, limit=-1)
        stuck = subprocess.TimeoutExpired("git", 1)
        with patch.object(s, "_git", side_effect=stuck) as git:
            line = s.slow_line(12)
        assert line.startswith("📸 Snapshot took 12 s. AGENT_CLI_SNAPSHOT_IGNORED")
        assert git.call_args.kwargs["timeout"] == snapshot_mod.SLOW_LOOKUP_STEP_S

    def test_the_lookup_is_bounded(self, ws, monkeypatch):
        """다 세지 못하면 센 만큼만 말한다 — 시각은 파일 500개마다 본다."""
        now = [0.0]
        for i in range(1200):
            (ws / "cache" / str(i)).write_bytes(b"12345")
        s = _store(ws, limit=-1)

        def tick():
            now[0] += 0.4
            return now[0]

        monkeypatch.setattr(snapshot_ignored.time, "monotonic", tick)
        name, size = s._largest_ignored()  # 1초 = 두 번 센다
        assert (name, size) == ("cache", Size(500 * 5, False))
        assert now[0] < 3


class TestMeasure:
    def test_folders_take_turns(self, tmp_path):
        """시간이 다하기 전에 모든 항목을 조금씩은 센다 — 첫 항목이 시간을 다 쓰지 않는다."""
        for d, n in (("a", 1500), ("b", 600)):
            (tmp_path / d).mkdir()
            for i in range(n):
                (tmp_path / d / str(i)).write_bytes(b"x")
        clock = iter(range(100))
        with patch.object(snapshot_ignored.time, "monotonic", lambda: next(clock)):
            sizes = measure(tmp_path, ["a", "b"], (), deadline=2)
        assert sizes == {"a": Size(500, False), "b": Size(500, False)}
        assert measure(tmp_path, ["a", "b"], ()) == {
            "a": Size(1500, True),
            "b": Size(600, True),
        }

    def test_stops_once_over_the_limit(self, tmp_path):
        (tmp_path / "a").mkdir()
        for i in range(1100):
            (tmp_path / "a" / str(i)).write_bytes(b"x")
        assert measure(tmp_path, ["a"], (), stop_above=499)["a"] == Size(500, False)
        assert measure(tmp_path, ["a"], (), stop_above=500)["a"].bytes == 1000

    def test_links_are_not_followed_and_missing_things_are_zero(self, tmp_path):
        (tmp_path / "real").mkdir()
        (tmp_path / "real" / "f").write_bytes(b"x" * 5000)
        (tmp_path / "d").mkdir()
        (tmp_path / "d" / "link").symlink_to(tmp_path / "real")
        (tmp_path / "l").symlink_to(tmp_path / "real")
        sizes = measure(tmp_path, ["d", "l", "gone"], ())
        assert all(s.bytes < 1000 and s.exact for s in sizes.values())
        assert sizes["gone"].bytes == 0

    def test_an_unreadable_folder_is_skipped(self, tmp_path):
        (tmp_path / "d").mkdir()
        with patch.object(snapshot_ignored.os, "scandir", side_effect=PermissionError):
            assert measure(tmp_path, ["d"], ())["d"] == Size(0, True)

    def test_words(self):
        out = LeftOut(["a/b", "c", "a/b"])
        assert out.entries == ("a/b", "c") and out and not LeftOut([])
        assert [out.covering(p) for p in ("a/b/c/d", "a/b", "c")] == ["a/b", "a/b", "c"]
        assert not any(out.covering(p) for p in ("a", "a/bc", "b", "A/B/c", "x/c"))
        assert out.below("a") == ("a/b",) and out.below("a/b") == out.below("") == ()
        assert out.within("a").entries == ("b",)
        folded = LeftOut(["a/B"], fold=True)
        assert folded.covering("A/b/c") == "a/B" and folded.below("A") == ("a/B",)
        assert folded.within("A").covering("b") == "B"
        assert printable("caf\udce9") == "caf?"
        assert size_text(Size(5 * MB, True)) == "5 MB"
        assert size_text(Size(3 * 1024 * MB // 2, False)) == "at least 1.5 GB"
        assert entry_names(("a", "b", "c", "d", "e")) == "`a`, `b`, `c` and 2 more"


def test_the_knob(monkeypatch):
    monkeypatch.delenv("AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB", raising=False)
    assert snapshot_knobs()["ignored_max_mb"] == -1
    for raw, want in (("200", 200), ("-7", -1), ("2GB", -1), ("0", 0)):
        monkeypatch.setenv("AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB", raw)
        assert snapshot_knobs()["ignored_max_mb"] == want


def test_the_knob_is_in_megabytes(ws, monkeypatch):
    monkeypatch.setenv("AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB", "1")
    (ws / "data" / "a").write_bytes(b"x" * (MB + 1))
    assert get_snapshot(ws, create=True).left_out == ("data",)
