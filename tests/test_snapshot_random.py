"""뺀 것은 한 바이트도 바뀌지 않는다 — 무작위 이력으로 (docs/snapshot/DESIGN.md §10).

워크스페이스를 만들고, 파일·폴더·링크·하위 저장소를 뒤섞고, `.gitignore` 와 상한을 바꿔 가며 세션을 이어 붙이고,
아무 경로(패턴처럼 생긴 것도)나 아무 스냅샷으로 되돌린다. 경우를 손으로 고르면 고르지 않은 경우가 샌다.

규칙 일곱: 뺀 것 안의 바이트가 그대로다 · 거절했으면 아무것도 바뀌지 않고, 까닭이 아는 것이다 · 저장소는 사라지지 않는다 ·
정션 너머의 파일은 사라지지 않는다(되돌린 파일의 자리에 있던 폴더만 그 파일로 바뀐다) · 성공이면 뺀 것이 아닌 파일은 그
스냅샷의 내용이다 · 그 경로 밖은 그대로다.

여기서는 짧게 돈다. 길게: ``python -m tests.test_snapshot_random <이력 수> [씨앗] [폴더]``.
"""

from __future__ import annotations

import os
import random
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import pytest

from agent_cli.snapshot import GitSnapshot, git_available
from agent_cli.snapshot_ignored import LeftOut, is_junction

pytestmark = pytest.mark.skipif(not git_available()[0], reason="git not installed")

NAMES = ["a", "b", "data", "Data", "big", "x.csv", "y[1]", "y1", "n.md"]
IGNORES = [
    "data/",
    "big/",
    "*.csv",
    "/a/b/",
    "b",
    "y*",
    "data/*",
    "!data/*.md",
    "[Dd]ata/",
    "zz/",
]
PATTERNS = [
    "*",
    "?",
    "[ab]",
    "d*",
    ":",
    ":/",
    "*.csv",
    "**/*.csv",
    "*/x.csv",
    "?ata/*",
    ":/data",
    ":(top)data",
    ":(glob)**",
    ":(icase)DATA",
    ":!a",
    "a/*",
    "a/b*",
    "y?1?",
    "*/",
    "b/../data",
    "./data",
    "DATA",
    "A/B",
    "--",
    "-f",
]
LIMIT = 1000
#: 거절의 아는 까닭 — 다른 말이 나오면 되돌리기가 고장 난 것이다
REASONS = [
    "is not in the snapshots",
    "nothing named",
    "all that snapshot holds of",
    "would delete or overwrite",
    "would delete the git repository",
    "would delete everything behind the directory junction",
    "cannot be followed",
    "no snapshot contains",
    "every snapshot of",
    "is not a path inside",
    "did not match any file",
    "is outside repository",  # Windows 의 `:/data`
]


def _is_link(p: Path) -> bool:
    return p.is_symlink() or is_junction(p)


def _to_junction(v: object) -> bool:
    """`_state` 의 값이 정션인가."""
    return isinstance(v, tuple) and v[0] == "junction"


def _state(ws: Path) -> dict[str, object]:
    """워크스페이스 전체 — 폴더는 None, 링크는 가리키는 곳, 파일은 내용. 스냅샷 저장소와 하위 저장소의 `.git` 은 빼고."""
    out: dict[str, object] = {}
    for root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if d not in (".agent-cli", ".git")]
        for name in dirs + files:
            p = Path(root) / name
            out[p.relative_to(ws).as_posix()] = (
                ("junction", os.path.realpath(p))
                if is_junction(p)
                else ("link", os.readlink(p))
                if p.is_symlink()
                else None
                if p.is_dir()
                else p.read_bytes()
            )
        dirs[:] = [d for d in dirs if not is_junction(Path(root) / d)]
    return out


def _remove(p: Path) -> None:
    if p.is_dir() and not _is_link(p):
        if os.name == "nt":  # git 의 객체 파일은 읽기 전용이다
            for f in p.rglob("*"):
                f.chmod(0o700)
        shutil.rmtree(p)
    else:
        p.unlink()


class History:
    """이력 하나 — ``rng`` 가 모든 것을 정한다."""

    def __init__(self, ws: Path, rng: random.Random):
        self.ws, self.rng = ws, rng
        self.seen: list[str] = []
        self.tally: Counter = Counter()
        # 정션은 여기만 가리킨다(Windows) — 정션을 담지 않는 폴더라 도는 길이 생기지 않는다
        (ws / "zz" / "sub").mkdir(parents=True)
        for name in ("a", "x.csv", "sub/a", "sub/big"):
            (ws / "zz" / name).write_bytes(rng.randbytes(8).hex().encode() * 200)

    def path(self) -> str:
        return "/".join(self.rng.choice(NAMES) for _ in range(self.rng.randint(1, 3)))

    def _free(self, p: Path) -> bool:
        """``p`` 를 쓸 수 있게 — 윗자리의 파일·링크는 치우고(가끔은 그만두고) 폴더를 만든다."""
        cur = self.ws
        for part in p.relative_to(self.ws).parts[:-1]:
            cur = cur / part
            if os.path.lexists(cur) and (_is_link(cur) or not cur.is_dir()):
                if self.rng.random() < 0.4:
                    return False
                _remove(cur)
            cur.mkdir(exist_ok=True)
        if os.path.lexists(p):
            if p.is_dir() and self.rng.random() < 0.5:
                return False
            _remove(p)
        return True

    def change(self) -> None:
        rng = self.rng
        for _ in range(rng.randint(1, 6)):
            p, kind = self.ws / self.path(), rng.random()
            if kind < 0.2:
                if os.path.lexists(p) and not p.parent.is_symlink():
                    _remove(p)
            elif kind < 0.3:  # 이름만(대소문자까지) 바꾼다
                to = p.with_name(rng.choice([p.name.swapcase(), rng.choice(NAMES)]))
                if os.path.lexists(p) and not os.path.lexists(to):
                    p.rename(to)
            elif kind < 0.45:  # 있던 파일이 큰 무시된 폴더를 담은 폴더가 된다
                files = [
                    f for f, v in _state(self.ws).items() if v and f[0] not in ".z"
                ]
                if files:
                    was = self.ws / rng.choice(sorted(files))
                    _remove(was)
                    (was / rng.choice(["data", "big", "b"])).mkdir(parents=True)
                    for d in was.iterdir():
                        (d / "x").write_bytes(rng.randbytes(8).hex().encode() * 200)
                    if rng.random() < 0.5:
                        self._repository(was / "r")
            elif kind < 0.51 and os.name == "nt":
                self._junction()
            elif self._free(p):
                if kind < 0.51:
                    p.symlink_to(rng.choice(NAMES))
                elif kind < 0.55:
                    self._repository(p)
                else:
                    p.write_bytes(
                        rng.randbytes(8).hex().encode() * rng.choice([1, 200])
                    )

    def _junction(self) -> None:
        """있던 파일이나 폴더의 자리가 `zz` 를 가리키는 정션이 된다."""
        import _winapi

        there = [p for p in _state(self.ws) if p[0] not in ".z"]
        if there:
            p = self.ws / self.rng.choice(sorted(there))
            _remove(p)
            target = self.ws / self.rng.choice(["zz", "zz/sub"])
            _winapi.CreateJunction(str(target), str(p))

    @staticmethod
    def _repository(p: Path) -> None:
        p.mkdir()
        (p / "f").write_text("1")
        git = ["git", "-C", str(p), "-c", "user.name=t", "-c", "user.email=t@t"]
        for args in (["init", "-q"], ["add", "f"], ["commit", "-qm", "x"]):
            subprocess.run([*git, *args], check=True)

    def session(self, limit: int) -> GitSnapshot:
        rules = self.rng.sample(IGNORES, self.rng.randint(1, 4))
        (self.ws / ".gitignore").write_bytes("\n".join(rules).encode() + b"\n")
        s = GitSnapshot(self.ws, min_interval_s=0, ignored_max_bytes=limit)
        assert s.init(), s.reason
        self.seen.append(s.head())
        for _ in range(self.rng.randint(0, 2)):
            self.change()
            s.checkpoint("c")
            self.seen.append(s.head())
        return s

    def _target(self, s: GitSnapshot, at: str | None, gone: LeftOut) -> str:
        """되돌릴 경로 — 뺀 것의 둘레(그 자신·윗폴더·안의 것), 그 스냅샷에 정말 있는 파일이나 그 윗폴더, 패턴처럼 생긴 것,
        아무 이름."""
        kind = self.rng.random()
        held = sorted(s._nested._tree_items(at)) if at else []
        junctions = [p for p, v in _state(self.ws).items() if _to_junction(v)]
        near = [p for p in held for j in junctions if f"{p}/".startswith(f"{j}/")]
        if near and self.rng.random() < 0.5:
            return self.rng.choice(near)
        if kind < 0.4 and gone:
            e = self.rng.choice(gone.entries)
            inside = [p for p in held if p.startswith(f"{e}/")]
            above = [u.as_posix() for u in Path(e).parents][:-1]
            return self.rng.choice([e, *above * 4, *inside[:2]])
        if kind < 0.7 and held:
            parts = self.rng.choice(held).split("/")
            return "/".join(parts[: self.rng.randint(1, len(parts))])
        return self.rng.choice(PATTERNS) if kind < 0.9 else self.path()

    def restore(self, s: GitSnapshot) -> None:
        rng = self.rng
        at = rng.choice([*self.seen, None])
        # 시험 대상(`_gone`)에게 묻지 않고 두 목록에서 만든다
        left = {*s.left_out, *(s._left_out_of(at) if at else ())}
        gone = LeftOut(tuple(sorted(left)), s._ignores_case)
        path = self._target(s, at, gone)
        key = (
            str.casefold if s._ignores_case else str
        )  # 디스크가 같다고 보는 이름은 하나다
        before = {key(p): v for p, v in _state(self.ws).items()}
        repositories = set(self.ws.rglob(".git"))
        ok, said = s.restore(path, at=at)
        after = {key(p): v for p, v in _state(self.ws).items()}
        assert repositories == set(self.ws.rglob(".git")), (path, at, said)
        what = (path, at, gone.entries, said)
        self.tally["restored" if ok else "refused"] += 1
        self.tally["with something left out"] += bool(gone)
        self.tally["would destroy"] += "would delete or overwrite" in said
        self.tally["would delete a repository"] += REASONS[4] in said
        self.tally["would delete behind a junction"] += REASONS[5] in said
        for p in {p for p in before if p.startswith("zz/")} - set(after):
            # 정션 너머에서도 되돌린 파일의 자리에 있던 폴더는 그 파일로 바뀐다
            ups = [after.get(u.as_posix()) for u in Path(p).parents]
            assert any(isinstance(v, bytes) for v in ups), (p, *what)
        for p in {*before, *after}:
            if gone.covering(p) is not None:
                assert before.get(p, "none") == after.get(p, "none"), (p, *what)
        if not ok:
            assert before == after, what
            assert any(r in said for r in REASONS), what
        elif gone:
            rel = key(Path(s.relative(path)[0]).as_posix())
            for p in {*before, *after}:
                inside = f"{p}/".startswith(f"{rel}/") or f"{rel}/".startswith(f"{p}/")
                through = os.name == "nt" and p.startswith("zz/")
                same = before.get(p, "none") == after.get(p, "none")
                assert inside or through or same, (p, *what)
            if at is not None:
                self._holds(s, at, rel, after, gone, what, key)

    def _holds(self, s, at, rel, after, gone, what, key) -> None:
        held = s._nested._tree_items(at)
        same = Counter(key(p) for p in held)
        for p, (mode, sha) in held.items():
            if f"{key(p)}/".startswith(f"{rel}/") and gone.covering(p) is None:
                got = after.get(key(p), "none")
                ups = [u.as_posix() for u in Path(key(p)).parents]
                if any(_to_junction(after.get(u)) for u in ups):
                    continue  # 정션 너머에 썼다
                if mode == "160000" or same[key(p)] > 1:
                    continue
                want = s._git("cat-file", "blob", sha).stdout
                if mode == "120000":
                    assert got == ("link", want), (p, *what)
                else:
                    assert got == want.encode(), (p, *what)


def run(folder: Path, seed: int, histories: int) -> Counter:
    tally: Counter = Counter()
    for i in range(histories):
        h = History(folder / f"{seed}-{i}", random.Random(f"{seed}-{i}"))
        try:
            for _ in range(h.rng.randint(2, 4)):
                h.change()
                s = h.session(h.rng.choice([-1, 0, LIMIT, LIMIT]))
            if h.rng.random() < 0.5:
                h.change()
            for _ in range(12):
                h.restore(s)
                if h.rng.random() < 0.3:
                    h.change()
        except AssertionError as e:
            raise AssertionError(f"seed {seed}, history {i}: {e}") from e
        tally += h.tally
        _remove(h.ws)
    return tally


@pytest.mark.parametrize("seed", range(4))
def test_nothing_left_out_ever_changes(tmp_path, seed):
    tally = run(tmp_path, seed, 10)
    assert tally["restored"] and tally["refused"] and tally["with something left out"]


if __name__ == "__main__":
    count, first = int(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 0
    with tempfile.TemporaryDirectory(
        dir=sys.argv[3] if len(sys.argv) > 3 else None
    ) as d:
        print(dict(run(Path(d), first, count)))
