"""fsio — 파일 저장 패턴의 단일 소유자 (C5 부산물, v4.47.0).

원자 교체(유니크 tmp + replace)와 가드 append 의 규율을 고정한다.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import threading
import time
from pathlib import Path

import pytest

from agent_cli import fsio
from agent_cli.fsio import (
    append_line,
    atomic_write_json,
    atomic_write_text,
    reserve_first_free,
    write_target,
)
from tests.test_effect_lock import _until


class TestAtomicWrite:
    def test_roundtrip(self, tmp_path):
        p = tmp_path / "state.json"
        atomic_write_json(p, {"a": 1, "한글": "값"})
        assert json.loads(p.read_text()) == {"a": 1, "한글": "값"}

    def test_no_tmp_leftover(self, tmp_path):
        p = tmp_path / "s.txt"
        atomic_write_text(p, "v1")
        atomic_write_text(p, "v2")
        assert p.read_text() == "v2"
        # tmp 잔재 0 (성공 경로에서 replace 로 소비)
        assert [f.name for f in tmp_path.iterdir()] == ["s.txt"]

    def test_unique_tmp_concurrent_writers_no_crash(self, tmp_path):
        # v4.27.1 실측 교훈의 회귀 가드: 고정 tmp 였으면 replace 경합으로
        # FileNotFoundError 크래시. 유니크 tmp 는 writer 독립 — last wins.
        p = tmp_path / "status.json"
        errors: list[BaseException] = []

        def w(i):
            try:
                for _ in range(50):
                    atomic_write_json(p, {"writer": i})
            except BaseException as e:
                errors.append(e)

        ts = [threading.Thread(target=w, args=(i,)) for i in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert not errors
        assert json.loads(p.read_text())["writer"] in range(4)

    def test_parent_dir_wiped_recovers(self, tmp_path):
        d = tmp_path / "sub"
        d.mkdir()
        p = d / "s.txt"
        atomic_write_text(p, "v1")
        shutil.rmtree(d)  # 외부 정리 시뮬레이션
        atomic_write_text(p, "v2")  # 실패 경로 mkdir+재시도
        assert p.read_text() == "v2"


def _names(d) -> list[str]:
    return sorted(f.name for f in d.iterdir())


def _mode(p) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


_ST_MODE, _ST_GID = 0, 5  # os.stat_result 의 순서 필드 자리


def _pretend(monkeypatch, p, field: int, value) -> None:
    """``p`` 의 ``os.stat`` 결과에서 순서 필드 하나만 ``value`` 로 보이게 한다 — 나머지 경로는 그대로."""
    real_stat, target = os.stat, os.path.realpath(p)

    def fake(path, *a, **kw):
        st = real_stat(path, *a, **kw)
        if isinstance(path, int) or os.fspath(path) != target:
            return st
        fields = list(st)
        fields[field] = value
        return os.stat_result(fields)

    monkeypatch.setattr(fsio.os, "stat", fake)


class TestWriteTarget:
    """패턴 3 — 도구 대상 쓰기. ``replace=False`` 는 바로 쓰기(락 off), ``True`` 는 교체(락 on)."""

    def test_direct_write_keeps_the_inode(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("old", encoding="utf-8")
        ino = os.stat(p).st_ino
        write_target(p, "new", replace=False)
        assert p.read_text(encoding="utf-8") == "new"
        assert os.stat(p).st_ino == ino

    def test_replace_swaps_in_a_new_inode(self, tmp_path):
        p = tmp_path / "a.txt"
        p.write_text("old", encoding="utf-8")
        ino = os.stat(p).st_ino
        write_target(p, "new", replace=True)
        assert p.read_text(encoding="utf-8") == "new"
        assert os.stat(p).st_ino != ino
        assert _names(tmp_path) == ["a.txt"]  # tmp 잔재 없음

    @pytest.mark.parametrize("replace", [False, True])
    def test_text_and_bytes_land_the_same_bytes_either_way(self, tmp_path, replace):
        p, q = tmp_path / "t.txt", tmp_path / "b.bin"
        write_target(p, "줄\n둘\n", replace=replace)
        write_target(q, b"\x00\xff\n", replace=replace)
        ref = tmp_path / "ref.txt"
        ref.write_text("줄\n둘\n", encoding="utf-8")  # 바로 쓰기와 같은 바이트
        assert p.read_bytes() == ref.read_bytes()
        assert q.read_bytes() == b"\x00\xff\n"

    def test_replace_keeps_the_permission_bits(self, tmp_path):
        p = tmp_path / "run.sh"
        p.write_text("old", encoding="utf-8")
        p.chmod(0o751)
        write_target(p, "new", replace=True)
        assert _mode(p) == 0o751

    def test_a_new_file_gets_the_mode_a_direct_write_gives(self, tmp_path):
        direct, swapped = tmp_path / "direct.txt", tmp_path / "swapped.txt"
        write_target(direct, "x", replace=False)
        write_target(swapped, "x", replace=True)
        assert _mode(swapped) == _mode(direct)

    def test_a_symlink_stays_a_link_and_its_target_is_replaced(self, tmp_path):
        real = tmp_path / "real.txt"
        real.write_text("old", encoding="utf-8")
        link = tmp_path / "link.txt"
        link.symlink_to(real)
        ino = os.stat(real).st_ino
        write_target(link, "new", replace=True)
        assert link.is_symlink() and os.readlink(link) == str(real)
        assert real.read_text(encoding="utf-8") == "new"
        assert os.stat(real).st_ino != ino
        assert _names(tmp_path) == ["link.txt", "real.txt"]

    def test_a_non_regular_file_is_written_in_place(self, tmp_path, monkeypatch):
        """FIFO·장치 — 교체하면 그 자리가 보통 파일이 된다. FIFO 는 stat 결과로 흉내 낸다."""
        p = tmp_path / "pipe"
        p.write_text("old", encoding="utf-8")
        ino = os.stat(p).st_ino
        _pretend(monkeypatch, p, _ST_MODE, stat.S_IFIFO | 0o644)
        write_target(p, "new", replace=True)
        assert os.stat(p).st_ino == ino and p.read_text(encoding="utf-8") == "new"
        assert _names(tmp_path) == ["pipe"]

    def test_a_name_too_long_for_a_sibling_tmp_is_written_in_place(self, tmp_path):
        """tmp 이름은 대상보다 14 바이트 길다 — 250 바이트 이름은 tmp 를 못 만든다(``ENAMETOOLONG``).
        새 파일도 있는 파일도 바로 쓴다."""
        p = tmp_path / ("a" * 246 + ".txt")
        write_target(p, "one", replace=True)
        assert p.read_text(encoding="utf-8") == "one"
        ino = os.stat(p).st_ino
        write_target(p, "two", replace=True)
        assert p.read_text(encoding="utf-8") == "two"
        assert os.stat(p).st_ino == ino
        assert _names(tmp_path) == [p.name]

    def test_a_hard_linked_file_is_written_in_place(self, tmp_path):
        a = tmp_path / "a.txt"
        a.write_text("old", encoding="utf-8")
        b = tmp_path / "b.txt"
        os.link(a, b)
        ino = os.stat(a).st_ino
        write_target(a, "new", replace=True)
        assert os.stat(a).st_ino == ino == os.stat(b).st_ino
        assert b.read_text(encoding="utf-8") == "new"

    def test_a_read_only_file_is_refused_like_a_direct_write(self, tmp_path):
        p = tmp_path / "ro.txt"
        p.write_text("old", encoding="utf-8")
        p.chmod(0o444)
        if os.access(p, os.W_OK):  # root 는 바로 쓰기도 성공한다 — 교체도 같다
            write_target(p, "new", replace=True)
            assert p.read_text(encoding="utf-8") == "new"
            return
        with pytest.raises(PermissionError):
            write_target(p, "new", replace=True)
        assert p.read_text(encoding="utf-8") == "old"
        assert _names(tmp_path) == ["ro.txt"]

    def test_a_directory_is_not_swapped_away(self, tmp_path):
        d = tmp_path / "d"
        d.mkdir()
        with pytest.raises(IsADirectoryError):
            write_target(d, "x", replace=True)
        assert d.is_dir() and _names(tmp_path) == ["d"]

    def test_a_cyclic_symlink_fails_like_a_direct_write(self, tmp_path):
        (tmp_path / "first").symlink_to(tmp_path / "second")
        (tmp_path / "second").symlink_to(tmp_path / "first")
        with pytest.raises(OSError):
            write_target(tmp_path / "first", "x", replace=True)
        assert (tmp_path / "first").is_symlink()
        assert _names(tmp_path) == ["first", "second"]

    def test_a_failed_tmp_write_raises_and_leaves_the_old_file(self, tmp_path):
        """데이터를 tmp 에 쓰지 못한 것만은 실패다 — 바로 쓰기로 물러서면 잘린 파일이 된다."""
        p = tmp_path / "a.txt"
        p.write_text("old", encoding="utf-8")
        with pytest.raises(UnicodeEncodeError):
            write_target(
                p, "\ud800", replace=True
            )  # 짝 없는 surrogate — 쓰는 중에 실패
        assert p.read_text(encoding="utf-8") == "old"
        assert _names(tmp_path) == ["a.txt"]

    def test_a_tmp_name_clash_takes_another_name(self, tmp_path, monkeypatch):
        p = tmp_path / "a.txt"
        (tmp_path / ".a.txt-taken.tmp").write_text("someone else's", encoding="utf-8")
        tokens = iter(["taken", "fresh"])
        monkeypatch.setattr(fsio.secrets, "token_hex", lambda n: next(tokens))
        write_target(p, "new", replace=True)
        assert p.read_text(encoding="utf-8") == "new"
        assert _names(tmp_path) == [".a.txt-taken.tmp", "a.txt"]

    def test_state_files_keep_their_private_mode(self, tmp_path):
        p = tmp_path / "state.json"
        atomic_write_json(p, {"a": 1})
        assert _mode(p) == 0o600

    def test_another_users_file_is_written_in_place(self, tmp_path, monkeypatch):
        """교체하면 소유자가 바뀐다 — 하드링크처럼 바로 쓴다."""
        p = tmp_path / "theirs.txt"
        p.write_text("old", encoding="utf-8")
        ino = os.stat(p).st_ino
        monkeypatch.setattr(fsio.os, "geteuid", lambda: os.stat(p).st_uid + 1)
        write_target(p, "new", replace=True)
        assert os.stat(p).st_ino == ino and p.read_text(encoding="utf-8") == "new"


class _Refusing:
    """``fsio.os`` 의 한 호출을 정한 횟수만큼 거절하는 대역 — 부른 횟수를 센다.

    ``most`` 번을 넘겨 불리면 그 자리에서 시험을 실패시킨다 — 끝없는 재시도가 멈춤으로만
    드러나지 않게."""

    def __init__(self, real, error: OSError, times: int | None, most: int):
        self.real, self.error, self.left, self.most = real, error, times, most
        self.calls = 0

    def __call__(self, *a, **kw):
        self.calls += 1
        if self.calls > self.most:
            raise AssertionError(f"called {self.calls} times, at most {self.most}")
        if self.left is None or self.left > 0:
            if self.left is not None:
                self.left -= 1
            raise self.error
        return self.real(*a, **kw)


class TestRefusedReplace:
    """ "락을 끄면 되는 쓰기는 켜도 된다" — 교체를 못 하면 바로 쓰고, 데이터 쓰기 실패만 실패다."""

    @pytest.fixture(autouse=True)
    def _file(self, tmp_path, monkeypatch):
        self.dir = tmp_path
        self.p = tmp_path / "a.txt"
        self.p.write_text("old", encoding="utf-8")
        self.ino = os.stat(self.p).st_ino
        self.pauses: list[float] = []
        monkeypatch.setattr(fsio.time, "sleep", self.pauses.append)
        self.monkeypatch = monkeypatch

    def _refuse(self, name: str, error: OSError, times: int | None) -> _Refusing:
        fake = _Refusing(getattr(os, name), error, times, len(fsio._RETRY_PAUSES) + 1)
        self.monkeypatch.setattr(fsio.os, name, fake)
        return fake

    def _in_place(self):
        assert self.p.read_text(encoding="utf-8") == "new"
        assert os.stat(self.p).st_ino == self.ino
        assert _names(self.dir) == ["a.txt"]

    def test_a_brief_permission_refusal_is_retried_and_still_replaces(self):
        busy = self._refuse("replace", PermissionError(13, "Access is denied"), 2)
        write_target(self.p, "new", replace=True)
        assert busy.calls == 3 and self.pauses == [0.01, 0.02]
        assert self.p.read_text(encoding="utf-8") == "new"
        assert os.stat(self.p).st_ino != self.ino
        assert _names(self.dir) == ["a.txt"]

    def test_a_lasting_permission_refusal_writes_in_place_after_bounded_retries(self):
        busy = self._refuse("replace", PermissionError(13, "Access is denied"), None)
        write_target(self.p, "new", replace=True)
        assert busy.calls == len(fsio._RETRY_PAUSES) + 1
        assert sum(self.pauses) == pytest.approx(0.1)
        self._in_place()

    def test_ebusy_writes_in_place_without_retrying(self):
        """컨테이너의 파일 하나짜리 bind mount — ``os.replace`` 가 ``EBUSY``."""
        busy = self._refuse(
            "replace", OSError(errno.EBUSY, "Device or resource busy"), None
        )
        write_target(self.p, "new", replace=True)
        assert busy.calls == 1 and self.pauses == []
        self._in_place()

    def test_no_room_for_a_sibling_tmp_writes_in_place(self):
        real_open = os.open

        def no_sibling(path, flags, mode=0o777, **kw):
            if str(path).endswith(".tmp"):
                raise PermissionError(13, "Permission denied", str(path))
            return real_open(path, flags, mode, **kw)

        self.monkeypatch.setattr(fsio.os, "open", no_sibling)
        write_target(self.p, "new", replace=True)
        self._in_place()

    def test_permission_bits_that_cannot_be_carried_write_in_place(self):
        self._refuse("chmod", PermissionError(1, "Operation not permitted"), None)
        write_target(self.p, "new", replace=True)
        self._in_place()

    def test_an_interrupt_while_retrying_leaves_the_old_file_and_no_tmp(self):
        self._refuse("replace", PermissionError(13, "Access is denied"), None)

        def interrupted(_pause):
            raise KeyboardInterrupt

        self.monkeypatch.setattr(fsio.time, "sleep", interrupted)
        with pytest.raises(KeyboardInterrupt):
            write_target(self.p, "new", replace=True)
        assert self.p.read_text(encoding="utf-8") == "old"
        assert _names(self.dir) == ["a.txt"]

    def test_a_new_file_follows_the_same_rule(self):
        """새 파일도 교체가 거절되면 바로 쓴다."""
        self._refuse("replace", OSError(errno.EBUSY, "busy"), None)
        write_target(self.dir / "new.txt", "x", replace=True)
        assert (self.dir / "new.txt").read_text(encoding="utf-8") == "x"
        assert _names(self.dir) == ["a.txt", "new.txt"]

    def test_a_new_file_whose_data_cannot_be_written_is_not_created(self):
        with pytest.raises(UnicodeEncodeError):
            write_target(self.dir / "new.txt", "\ud800", replace=True)
        assert _names(self.dir) == ["a.txt"]

    def test_state_files_still_raise_without_retrying(self):
        busy = self._refuse("replace", PermissionError(13, "Access is denied"), None)
        with pytest.raises(PermissionError):
            atomic_write_text(self.p, "new")
        assert busy.calls == 1 and self.pauses == []
        assert self.p.read_text(encoding="utf-8") == "old"
        assert _names(self.dir) == ["a.txt"]


class TestGroup:
    """교체는 옛 파일의 그룹을 옮긴다 — 권한 비트처럼. 못 옮기면 바로 쓴다.

    시험하는 사용자의 그룹 소속에 기대지 않도록 대상의 그룹을 stat 결과로 다르게 보이게 하고
    ``chown`` 은 대역으로 기록하거나 거절한다."""

    @pytest.fixture(autouse=True)
    def _file(self, tmp_path, monkeypatch):
        self.dir = tmp_path
        self.p = tmp_path / "a.txt"
        self.p.write_text("old", encoding="utf-8")
        self.ino = os.stat(self.p).st_ino
        self.gid = os.stat(self.p).st_gid
        self.calls: list[tuple] = []
        real_chmod = os.chmod

        def chmod(path, mode, *a, **kw):
            self.calls.append(("chmod", mode))
            real_chmod(path, mode, *a, **kw)

        monkeypatch.setattr(fsio.os, "chmod", chmod)
        self.monkeypatch = monkeypatch

    def _chown(self, refuse: bool) -> None:
        def chown(path, uid, gid):
            self.calls.append(("chown", uid, gid))
            if refuse:
                raise PermissionError(1, "Operation not permitted", str(path))

        self.monkeypatch.setattr(fsio.os, "chown", chown, raising=False)

    def test_another_group_is_carried_before_the_permission_bits(self):
        """``chown`` 이 setuid/setgid 를 지울 수 있으니 그룹을 먼저, 권한을 나중에."""
        self._chown(refuse=False)
        _pretend(self.monkeypatch, self.p, _ST_GID, self.gid + 1)
        write_target(self.p, "new", replace=True)
        assert self.calls == [("chown", -1, self.gid + 1), ("chmod", _mode(self.p))]
        assert os.stat(self.p).st_ino != self.ino
        assert self.p.read_text(encoding="utf-8") == "new"
        assert _names(self.dir) == ["a.txt"]

    def test_the_same_group_is_left_alone(self):
        self._chown(refuse=False)
        write_target(self.p, "new", replace=True)
        assert [c[0] for c in self.calls] == ["chmod"]
        assert os.stat(self.p).st_ino != self.ino

    def test_a_group_that_cannot_be_carried_writes_in_place(self):
        self._chown(refuse=True)
        _pretend(self.monkeypatch, self.p, _ST_GID, self.gid + 1)
        write_target(self.p, "new", replace=True)
        assert self.calls == [("chown", -1, self.gid + 1)]
        assert os.stat(self.p).st_ino == self.ino
        assert self.p.read_text(encoding="utf-8") == "new"
        assert _names(self.dir) == ["a.txt"]

    def test_no_chown_is_tried_where_there_is_none(self):
        """Windows 에는 ``os.chown`` 이 없다 — 그룹은 건드리지 않고 교체한다."""
        self.monkeypatch.delattr(fsio.os, "chown", raising=False)
        _pretend(self.monkeypatch, self.p, _ST_GID, self.gid + 1)
        write_target(self.p, "new", replace=True)
        assert os.stat(self.p).st_ino != self.ino
        assert self.p.read_text(encoding="utf-8") == "new"


class TestReserveFirstFree:
    def test_takes_the_first_free_name_as_an_empty_file(self, tmp_path):
        (tmp_path / "a").write_text("taken", encoding="utf-8")
        got = reserve_first_free(tmp_path / n for n in ("a", "b", "c"))
        assert got == tmp_path / "b" and got.read_bytes() == b""
        assert (tmp_path / "a").read_text(encoding="utf-8") == "taken"

    def test_runs_out_of_candidates(self, tmp_path):
        (tmp_path / "a").write_text("taken", encoding="utf-8")
        with pytest.raises(FileExistsError):
            reserve_first_free([tmp_path / "a"])

    def test_a_missing_folder_is_an_error(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            reserve_first_free([tmp_path / "nope" / "a"])

    def test_a_directory_in_the_way_is_a_taken_name(self, tmp_path):
        (tmp_path / "a").mkdir()
        got = reserve_first_free([tmp_path / "a", tmp_path / "b"])
        assert got == tmp_path / "b" and (tmp_path / "a").is_dir()

    def test_a_refused_create_where_something_is_moves_on(self, tmp_path, monkeypatch):
        """Windows 는 디렉터리 자리의 배타 생성을 ``PermissionError`` 로 거절한다."""
        (tmp_path / "a").mkdir()
        real_open = os.open

        def windows_open(path, flags, mode=0o777, **kw):
            if os.fspath(path) == os.fspath(tmp_path / "a"):
                raise PermissionError(
                    errno.EACCES, "Permission denied", os.fspath(path)
                )
            return real_open(path, flags, mode, **kw)

        monkeypatch.setattr(fsio.os, "open", windows_open)
        assert reserve_first_free([tmp_path / "a", tmp_path / "b"]) == tmp_path / "b"

    def test_a_refused_create_where_nothing_is_raises(self, tmp_path, monkeypatch):
        def refused(path, flags, mode=0o777, **kw):
            raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))

        monkeypatch.setattr(fsio.os, "open", refused)
        with pytest.raises(PermissionError):
            reserve_first_free([tmp_path / "a", tmp_path / "b"])
        assert _names(tmp_path) == []

    def test_a_device_name_is_a_taken_name_and_is_left_alone(
        self, tmp_path, monkeypatch
    ):
        """Windows 의 ``nul``·``con`` 같은 장치 이름은 배타 생성도 열린다 — 연 것이 보통 파일이
        아니면 잡힌 이름이다. 장치는 지우지 않는다. 연 핸들의 stat 결과로 장치를 흉내 낸다."""
        device = tmp_path / "nul"
        real_fstat = os.fstat

        def fstat(fd):
            st = real_fstat(fd)
            if not os.path.samestat(st, os.stat(device)):
                return st
            fields = list(st)
            fields[_ST_MODE] = stat.S_IFCHR | 0o666
            return os.stat_result(fields)

        monkeypatch.setattr(fsio.os, "fstat", fstat)
        got = reserve_first_free([device, tmp_path / "nul-1"])
        assert got == tmp_path / "nul-1" and got.read_bytes() == b""
        assert device.exists()  # 장치 자리는 그대로 — 지우지 않았다

    def test_a_taken_name_that_looks_free_is_still_skipped(self, tmp_path, monkeypatch):
        """ "없으면 그 이름" 이 틀리는 순간 — 확인은 비었다고 하는데 그 자리에 이미 파일이 있다.
        잡기는 다음 이름으로 가고 있던 파일의 내용은 그대로다."""
        taken = tmp_path / "a"
        taken.write_text("someone's", encoding="utf-8")
        where = os.fspath(taken)

        def missing(real):
            def call(path, *a, **kw):
                if not isinstance(path, int) and os.fspath(path) == where:
                    raise FileNotFoundError(errno.ENOENT, "No such file", where)
                return real(path, *a, **kw)

            return call

        def false(real):
            return lambda path: False if os.fspath(path) == where else real(path)

        for name in ("stat", "lstat"):
            # Python 3.10 의 Path 는 불러올 때의 os.stat 을 쥐고 있다 — os 만 바꾸면 Path.exists 는 속지 않는다
            for of in (os, Path):
                monkeypatch.setattr(of, name, missing(getattr(of, name)))
        for name in ("exists", "lexists", "isfile"):
            monkeypatch.setattr(os.path, name, false(getattr(os.path, name)))
        assert not taken.exists() and not taken.is_file()
        assert not os.path.lexists(taken)
        got = reserve_first_free([taken, tmp_path / "b"])
        monkeypatch.undo()
        assert got == tmp_path / "b" and got.read_bytes() == b""
        assert taken.read_text(encoding="utf-8") == "someone's"

    def test_two_callers_racing_for_one_name_get_two(self, tmp_path):
        """두 스레드가 같은 첫 후보를 같이 들고 들어온다 — 하나는 다음 이름으로 간다."""
        meet = threading.Barrier(2, timeout=5)

        def names():
            meet.wait()  # 둘 다 아직 아무 이름도 잡지 않았다
            yield tmp_path / "x"
            yield tmp_path / "x-1"

        got: list = []
        ts = [
            threading.Thread(target=lambda: got.append(reserve_first_free(names())))
            for _ in range(2)
        ]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        assert sorted(p.name for p in got) == ["x", "x-1"]


class TestAppendLine:
    def test_appends_lines(self, tmp_path):
        p = tmp_path / "log.jsonl"
        append_line(p, '{"a":1}')
        append_line(p, '{"a":2}')
        assert p.read_text().splitlines() == ['{"a":1}', '{"a":2}']

    def test_parent_dir_wiped_recovers(self, tmp_path):
        d = tmp_path / "sess"
        d.mkdir()
        p = d / "h.jsonl"
        append_line(p, "one")
        shutil.rmtree(d)
        # 가드 append — mkdir 는 실패 시에만(다시 여는 길도 덧붙이기 락 안)
        append_line(p, "two")
        assert p.read_text().strip() == "two"


class SpyLock:
    """덧붙이기 락 대역 — 잡으려 한 스레드 이름을 (잡기 전에) 적고 진짜 락을 잡는다. 지금 쥔 스레드를 안다."""

    def __init__(self):
        self.real = threading.Lock()
        self.attempts: list[str] = []
        self.owner: int | None = None

    def __enter__(self):
        self.attempts.append(threading.current_thread().name)
        self.real.acquire()
        self.owner = threading.get_ident()
        return self

    def __exit__(self, *exc):
        self.owner = None
        self.real.release()

    def held_here(self) -> bool:
        return self.owner == threading.get_ident()


def spy_append_locks(monkeypatch) -> tuple[SpyLock, ...]:
    """`fsio._APPEND_LOCKS` 를 같은 수의 `SpyLock` 으로 바꾼다 — 경로 → 줄은 그대로(`fsio._append_lock`)."""
    spies = tuple(SpyLock() for _ in fsio._APPEND_LOCKS)
    monkeypatch.setattr(fsio, "_APPEND_LOCKS", spies)
    return spies


class GatedAppend:
    """fsio 의 ``open`` 대역 — 덧붙이기 모드로 연 파일의 첫 ``write`` 하나를 반만 쓰고 ``release`` 까지 멈춘다.

    멈춘 동안 다른 스레드가 같은 파일에 쓰면 줄이 섞인다 — ``O_APPEND`` 한 번 쓰기가 원자적이지 않은 파일
    시스템(drvfs·Windows)의 모양을 결정적으로 만든다. 쓰기에 들어간 스레드를 차례로 적는다(``entered``)."""

    def __init__(self, monkeypatch):
        self.first_in = threading.Event()
        self.release = threading.Event()
        self.entered: list[str] = []
        self._gated = False
        real_open = open
        gate = self

        class _File:
            def __init__(self, f):
                self._f = f

            def write(self, data):
                gate.entered.append(threading.current_thread().name)
                if gate._gated:
                    return self._f.write(data)
                gate._gated = True
                self._f.write(data[: len(data) // 2])
                self._f.flush()
                gate.first_in.set()
                assert gate.release.wait(10)
                return self._f.write(data[len(data) // 2 :])

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._f.__exit__(*exc)

        def gated_open(file, mode="r", *a, **kw):
            f = real_open(file, mode, *a, **kw)
            return _File(f) if "a" in mode else f

        monkeypatch.setattr(fsio, "open", gated_open, raising=False)


def _other_stripe(path, folder):
    """``path`` 와 다른 덧붙이기 락에 걸리는 ``folder`` 아래 파일 — 이름을 바꿔 가며 찾는다(경로 해시는 실행마다 다르다)."""
    for i in range(1000):
        q = folder / f"other-{i}.jsonl"
        if fsio._append_lock(q) is not fsio._append_lock(path):
            return q
    raise AssertionError("every name fell on one stripe")


class TestAppendLineConcurrency:
    """같은 파일로의 덧붙이기는 프로세스 안에서 차례로 — 병렬 턴과 여러 루프 스레드가 같은 세션 파일에 쓰는 전제.

    깨진 줄은 ``store.load_records`` 가 소리 없이 건너뛰어 기록이 원인 표시 없이 사라진다. 실측 근거는
    `fsio._append_lock` 의 문서."""

    PAYLOAD = 4096

    def _run(self, path, writers, per_writer):
        errors: list[BaseException] = []
        barrier = threading.Barrier(writers)  # 함께 출발 — 정말 겹치게

        def w(i):
            try:
                barrier.wait()
                for j in range(per_writer):
                    rec = {"writer": i, "seq": j, "body": "가" * self.PAYLOAD}
                    append_line(path, json.dumps(rec, ensure_ascii=False))
            except BaseException as e:  # 스레드의 실패를 본문으로
                errors.append(e)

        ts = [threading.Thread(target=w, args=(i,)) for i in range(writers)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        assert not errors
        return path.read_text(encoding="utf-8").splitlines()

    def test_non_atomic_writes_never_interleave(self, tmp_path, monkeypatch):
        """쓰기 하나가 두 조각으로 나뉘는 파일 시스템에서도 줄이 섞이지 않는다 — 조각 사이에 다른 스레드에게 차례를
        넘긴다(양보일 뿐 순서를 정하지 않는다). 쓰기 안에 동시에 든 스레드는 늘 하나다. 락을 빼면 실패한다."""
        real_open = open
        inside = [0, 0]  # 지금 쓰기 안에 든 수, 그 최댓값
        count = threading.Lock()

        class _Split:
            def __init__(self, f):
                self._f = f

            def write(self, data):
                with count:
                    inside[0] += 1
                    inside[1] = max(inside)
                mid = max(1, len(data) // 2)
                self._f.write(data[:mid])
                self._f.flush()
                time.sleep(0)  # 차례를 넘긴다 — 락이 없으면 여기서 남의 줄이 끼어든다
                self._f.write(data[mid:])
                with count:
                    inside[0] -= 1

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._f.__exit__(*exc)

        def split_open(file, mode="r", *a, **kw):
            f = real_open(file, mode, *a, **kw)
            return _Split(f) if "a" in mode else f

        monkeypatch.setattr(fsio, "open", split_open, raising=False)
        p = tmp_path / "history.jsonl"
        writers, per_writer = 6, 4
        lines = self._run(p, writers, per_writer)

        assert inside[1] == 1
        assert len(lines) == writers * per_writer  # 사라지지도 쪼개지지도 않았다
        recs = [json.loads(line) for line in lines]  # 줄마다 온전한 JSON
        assert all(len(r["body"]) == self.PAYLOAD for r in recs)
        assert {(r["writer"], r["seq"]) for r in recs} == {
            (i, j) for i in range(writers) for j in range(per_writer)
        }

    def test_same_writer_keeps_its_order(self, tmp_path):
        lines = self._run(tmp_path / "history.jsonl", writers=4, per_writer=8)
        recs = [json.loads(line) for line in lines]
        for i in range(4):
            seqs = [r["seq"] for r in recs if r["writer"] == i]
            assert seqs == sorted(seqs)

    def test_one_file_spelled_differently_shares_one_lock(self, tmp_path, monkeypatch):
        """상대·절대 표기, ``..`` 를 낀 표기, 대소문자만 다른 표기가 한 락으로 모인다 — 다르면 차례가 소리 없이 깨진다."""
        monkeypatch.chdir(tmp_path)
        lock = fsio._append_lock(tmp_path / "s" / "h.jsonl")
        assert fsio._append_lock(Path("s/h.jsonl")) is lock
        assert fsio._append_lock(Path("s/../s/./h.jsonl")) is lock
        assert fsio._append_lock(tmp_path / "S" / "H.jsonl") is lock

    def test_every_open_happens_inside_the_files_lock(self, tmp_path, monkeypatch):
        """여는 것은 늘 그 파일의 덧붙이기 락 안이다 — mkdir 뒤 다시 여는 길까지. 락 밖에서 연 핸들은 drvfs 에서 남이 막
        쓴 파일 끝을 모르고 그 자리를 덮는다(쓰기만 잠가도 락이 없을 때만큼 깨진다). 첫 열기를 ``FileNotFoundError`` 로
        실패시켜 다시 여는 길을 지나게 한다."""
        spy_append_locks(monkeypatch)
        real_open = open
        opens: list[bool] = []

        def checking_open(file, mode="r", *a, **kw):
            if "a" in mode:
                opens.append(fsio._append_lock(file).held_here())
                if len(opens) == 1:
                    raise FileNotFoundError(errno.ENOENT, "gone", str(file))
            return real_open(file, mode, *a, **kw)

        monkeypatch.setattr(fsio, "open", checking_open, raising=False)
        p = tmp_path / "h.jsonl"
        append_line(p, "one")  # 실패 → mkdir → 다시 연다
        append_line(p, "two")
        assert opens == [True, True, True]
        assert p.read_text().splitlines() == ["one", "two"]

    def test_a_second_appender_waits_outside_the_write(self, tmp_path, monkeypatch):
        """첫 덧붙이기가 쓰기 한가운데서 멈춘 동안: 같은 파일의 둘째는 락 앞에 서고 쓰기에 들지 않는다, 다른 락에
        걸리는 파일은 막히지 않는다. 풀리면 둘째가 첫 줄 뒤에 온전히 붙는다."""
        spies = spy_append_locks(monkeypatch)
        gate = GatedAppend(monkeypatch)
        p = tmp_path / "history.jsonl"
        q = _other_stripe(p, tmp_path)
        stripe = spies[fsio._APPEND_LOCKS.index(fsio._append_lock(p))]

        a = threading.Thread(target=append_line, args=(p, "A" * 64), name="a")
        a.start()
        assert gate.first_in.wait(10)
        b = threading.Thread(target=append_line, args=(p, "B" * 64), name="b")
        b.start()
        assert _until(lambda: stripe.attempts == ["a", "b"])  # b 가 같은 락 앞에 섰다
        c = threading.Thread(target=append_line, args=(q, "C" * 64), name="c")
        c.start()
        c.join(10)
        assert not c.is_alive()  # 다른 락의 파일은 a 를 기다리지 않았다
        assert q.read_text() == "C" * 64 + "\n"
        assert gate.entered == ["a", "c"]  # b 는 쓰기에 들지 않았다
        assert p.read_text() == "A" * 32  # a 의 반 줄 뒤에 아무것도 붙지 않았다
        gate.release.set()
        a.join(10)
        b.join(10)
        assert p.read_text().splitlines() == ["A" * 64, "B" * 64]


class TestSwapTempName:
    """교체 tmp 이름의 형식은 fsio 하나가 정한다 — 작업공간을 훑는 쪽이 거르는 판정(git 에는 같은 조각의 glob)이
    짓는 이름과 맞는다."""

    def test_the_predicate_matches_the_names_a_swap_makes(self, tmp_path, monkeypatch):
        target = tmp_path / "data.json"
        names: list[str] = []
        real = os.replace

        def noting_replace(src, dst):
            names.append(os.path.basename(src))
            return real(src, dst)

        with monkeypatch.context() as m:
            m.setattr(fsio.os, "replace", noting_replace)
            write_target(target, "new", replace=True)
            atomic_write_text(tmp_path / "state.txt", "s")
        assert len(names) == 2
        for name in names:
            assert fsio.is_swap_temp(name), name
        assert len(names[0]) == len(target.name) + 14

    @pytest.mark.parametrize(
        ("name", "matches"),
        [
            (".a.py-0123abcd.tmp", True),
            ("a.py-0123abcd.tmp", False),  # 점으로 시작하지 않는다
            (".a.py-0123abc.tmp", False),  # 16진 7자
            (".a.py-0123abcg.tmp", False),  # 16진이 아니다
            (".a.py-0123abcd.tmp.bak", False),
        ],
    )
    def test_the_predicate_is_narrow(self, name, matches):
        assert fsio.is_swap_temp(name) is matches


class TestC5Separation:
    def test_records_render_store_standalone(self):
        # 세 모듈이 manager 없이 단독 임포트 + manager 역참조 0 (단방향)
        from agent_cli.context import render, store
        from agent_cli.session import records

        for mod in (records, render, store):
            with open(mod.__file__) as fh:
                src = fh.read()
            imports = [
                ln
                for ln in src.splitlines()
                if ln.strip().startswith(("import ", "from "))
            ]
            assert not any("context.manager" in ln for ln in imports), mod.__name__

    def test_store_compaction_roundtrip(self, tmp_path):
        from agent_cli.context.store import (
            COMPACTION_JSON_VERSION,
            load_compaction,
            save_compaction,
        )

        p = tmp_path / "compaction.json"
        save_compaction(p, {"summary": "s", "dynamic_start_index": 7})
        data = load_compaction(p)
        assert data["summary"] == "s" and data["dynamic_start_index"] == 7
        assert data["version"] == COMPACTION_JSON_VERSION
        # 버전 불일치 → None (fresh)
        p.write_text('{"version": 999}')
        assert load_compaction(p) is None

    def test_store_records_roundtrip_tolerant(self, tmp_path):
        from agent_cli.context.store import append_record, load_records

        p = tmp_path / "history.jsonl"
        append_record(p, {"role": "user", "content": "hi"})
        p.open("a").write("NOT JSON\n")  # 깨진 줄 관용
        append_record(p, {"role": "assistant", "thought": "t"})
        recs = load_records(p)
        assert len(recs) == 2 and recs[1]["thought"] == "t"
