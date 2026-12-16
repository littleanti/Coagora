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

import pytest

from agent_cli import fsio
from agent_cli.fsio import (
    append_line,
    atomic_write_json,
    atomic_write_text,
    reserve_first_free,
    write_target,
)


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
            monkeypatch.setattr(os, name, missing(getattr(os, name)))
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
        append_line(p, "two")  # 가드 append — mkdir 는 실패 시에만
        assert p.read_text().strip() == "two"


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
