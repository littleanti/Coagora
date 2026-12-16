"""부수효과 락이 켜졌을 때 파일 도구의 마지막 쓰기는 교체다 (docs/parallel-turns/PORT_DESIGN.md F2.1).

``write_file``·``edit_file``(단건·묶음)·``fetch`` 의 ``download_to`` 가 대상이다. 락이 off 면 종전대로 그 경로에
바로 쓴다 — inode 가 그대로인지로 그 경로를 본다(찢어진 읽기를 타이밍으로 잡으려 하지 않는다).
교체 자체의 규칙(권한·symlink·하드링크)은 ``tests/test_fsio.py`` 가 본다.
"""

from __future__ import annotations

import errno
import os
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_cli import fsio
from agent_cli.loop.state import LoopState
from agent_cli.loop.tool_bridge import ToolBridge
from agent_cli.tools import TOOLS, effect_lock
from agent_cli.tools.edit_file import tool_edit_file
from agent_cli.tools.fetch import tool_fetch
from agent_cli.tools.read_file import compute_line_hash
from agent_cli.tools.write_file import tool_write_file
from tests.loopkit import make_config

LINES = "a\nb\nc\nd\n"


@pytest.fixture(autouse=True)
def _room(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _ref(n: int, line: str) -> str:
    return f"{n}#{compute_line_hash(n, line)}"


def _names() -> list[str]:
    return sorted(p.name for p in Path().iterdir())


def _resp(body: bytes):
    r = MagicMock()
    r.status_code = 200
    r.headers = {"content-type": "application/octet-stream"}
    r.content = body
    r.apparent_encoding = "utf-8"
    return r


def _write(path: str) -> str:
    res = tool_write_file({"path": path, "content": "new\n"})
    assert res.success, res.error
    return "new\n"


def _edit(path: str) -> str:
    res = tool_edit_file(
        {"path": path, "op": "replace", "pos": _ref(2, "b"), "lines": ["B"]}
    )
    assert res.success, res.error
    return "a\nB\nc\nd\n"


def _batch(path: str) -> str:
    bridge = ToolBridge(
        make_config(tools_list=list(TOOLS.keys())), LoopState(), ctx=None, provider=None
    )
    edits = [
        {"op": "replace", "pos": _ref(2, "b"), "lines": ["B"]},
        {"op": "replace", "pos": _ref(4, "d"), "lines": ["D"]},
    ]
    result, _ = bridge.dispatch_edit_batch(path, edits)
    assert result.success, result.error
    return "a\nB\nc\nD\n"


def _download(path: str) -> str:
    with patch("agent_cli.tools.fetch.requests.get", return_value=_resp(b"new\n")):
        res = tool_fetch({"url": "https://example.com/x", "download_to": path})
    assert res.success, res.error
    return "new\n"


TOOL_WRITES = {
    "write_file": _write,
    "edit_file": _edit,
    "edit_file batch": _batch,
    "fetch download_to": _download,
}


class TestEachToolOnAndOff:
    @pytest.mark.parametrize("tool", TOOL_WRITES)
    def test_off_writes_in_place_as_before(self, tool):
        """기본 경로 불변 — 락 off 는 그 경로에 바로 쓴다(inode 그대로)."""
        p = Path("t.txt")
        p.write_text(LINES, encoding="utf-8")
        ino = os.stat(p).st_ino
        want = TOOL_WRITES[tool]("t.txt")
        assert p.read_text(encoding="utf-8") == want
        assert os.stat(p).st_ino == ino
        assert _names() == ["t.txt"]

    @pytest.mark.parametrize("scope", ["conflict", "workspace"])
    @pytest.mark.parametrize("tool", TOOL_WRITES)
    def test_on_replaces_the_file(self, tool, scope):
        effect_lock.set_scope(scope)
        p = Path("t.txt")
        p.write_text(LINES, encoding="utf-8")
        ino = os.stat(p).st_ino
        want = TOOL_WRITES[tool]("t.txt")
        assert p.read_text(encoding="utf-8") == want
        assert os.stat(p).st_ino != ino
        assert _names() == ["t.txt"]  # tmp 잔재 없음

    def test_a_name_too_long_for_a_sibling_tmp_still_writes(self):
        """tmp 이름은 대상보다 14 바이트 길다 — 250 바이트 이름은 새 파일이든 있는 파일이든 바로 쓴다."""
        effect_lock.set_scope("conflict")
        name = "a" * 246 + ".txt"
        for content in ("one\n", "two\n"):
            res = tool_write_file({"path": name, "content": content})
            assert res.success, res.error
            assert Path(name).read_text(encoding="utf-8") == content
        assert _names() == [name]


class TestRefusedReplace:
    """교체가 거절되면(Windows 에서 다른 프로그램이 연 파일, 파일 하나짜리 bind mount) 바로 쓴다 — 락을
    끄면 성공하는 쓰기는 켜도 성공한다. 같은 inode 에 새 내용, tmp 는 없다."""

    @pytest.fixture(autouse=True)
    def _busy(self, monkeypatch):
        effect_lock.set_scope("conflict")

        def busy(src, dst):
            raise OSError(errno.EBUSY, "Device or resource busy", str(dst))

        monkeypatch.setattr(fsio.os, "replace", busy)
        Path("t.txt").write_text(LINES, encoding="utf-8")
        self.ino = os.stat("t.txt").st_ino
        yield
        assert os.stat("t.txt").st_ino == self.ino
        assert _names() == ["t.txt"]

    @pytest.mark.parametrize("tool", ["write_file", "edit_file", "fetch download_to"])
    def test_the_tool_succeeds_in_place(self, tool):
        want = TOOL_WRITES[tool]("t.txt")
        assert Path("t.txt").read_text(encoding="utf-8") == want

    def test_a_data_write_failure_is_still_a_failure(self, monkeypatch):
        """tmp 에 데이터를 쓰지 못한 것만은 실패로 보고한다 — 대상은 옛 내용 그대로."""
        res = tool_write_file({"path": "t.txt", "content": "\ud800"})
        assert not res.success
        assert res.error.startswith("write_file failed: 'utf-8' codec can't encode")
        assert Path("t.txt").read_text(encoding="utf-8") == LINES


class TestOutsideReader:
    """밖의 프로그램(관문을 지나지 않는 평범한 ``open().read()``)이 보는 것."""

    BIG = 2_000_000

    def test_a_reader_never_sees_an_empty_or_cut_file(self):
        effect_lock.set_scope("conflict")
        versions = ["a" * self.BIG + "\n", "b" * self.BIG + "\n"]
        target = Path("big.txt")
        target.write_text(versions[0], encoding="utf-8")
        reading, done = threading.Event(), threading.Event()
        seen: list[int] = []
        bad: list[str] = []

        def reader():
            reading.set()
            while not done.is_set():
                try:
                    with open(target, encoding="utf-8") as f:
                        text = f.read()
                except OSError as e:  # 이름이 잠깐 사라진 것도 중간 상태다
                    bad.append(repr(e))
                    continue
                seen.append(len(text))
                if text not in versions:
                    bad.append(f"{len(text)} chars")

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        assert reading.wait(5)
        try:
            for i in range(30):
                res = tool_write_file({"path": "big.txt", "content": versions[i % 2]})
                assert res.success, res.error
        finally:
            done.set()
            t.join(10)
        assert seen, "the reader should have read while the tool was writing"
        assert not bad, bad[:3]
        assert _names() == ["big.txt"]

    def test_mid_write_the_old_file_is_whole_and_the_new_one_is_complete(
        self, monkeypatch
    ):
        """결정적 확인: 바꿔 끼우기 직전에 멈춰 세우면 대상은 옛 내용 그대로이고, 새 내용은 tmp 에 다 써 있다."""
        effect_lock.set_scope("conflict")
        Path("a.txt").write_text("old\n", encoding="utf-8")
        at_swap, go = threading.Event(), threading.Event()
        real_replace = os.replace

        def paused(src, dst):
            at_swap.set()
            assert go.wait(5)
            real_replace(src, dst)

        monkeypatch.setattr(fsio.os, "replace", paused)
        out: list = []
        t = threading.Thread(
            target=lambda: out.append(
                tool_write_file({"path": "a.txt", "content": "new\n"})
            ),
            daemon=True,
        )
        t.start()
        assert at_swap.wait(5)
        assert Path("a.txt").read_text(encoding="utf-8") == "old\n"
        (tmp,) = [p for p in Path().iterdir() if p.name != "a.txt"]
        assert tmp.read_text(encoding="utf-8") == "new\n"
        go.set()
        t.join(5)
        assert out[0].success
        assert Path("a.txt").read_text(encoding="utf-8") == "new\n"
        assert _names() == ["a.txt"]


class TestThroughLinks:
    def test_write_file_through_a_symlink_keeps_the_link(self):
        effect_lock.set_scope("conflict")
        Path("real.txt").write_text("old\n", encoding="utf-8")
        Path("link.txt").symlink_to(Path("real.txt").resolve())
        assert tool_write_file({"path": "link.txt", "content": "new\n"}).success
        assert Path("link.txt").is_symlink()
        assert Path("real.txt").read_text(encoding="utf-8") == "new\n"

    def test_edit_file_on_a_hard_link_writes_in_place(self):
        effect_lock.set_scope("conflict")
        Path("a.txt").write_text(LINES, encoding="utf-8")
        os.link("a.txt", "b.txt")
        ino = os.stat("a.txt").st_ino
        _edit("a.txt")
        assert os.stat("a.txt").st_ino == ino == os.stat("b.txt").st_ino
        assert Path("b.txt").read_text(encoding="utf-8") == "a\nB\nc\nd\n"
