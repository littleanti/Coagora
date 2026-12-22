"""인덱스 root — `.agent-cli/` 가 있는 가장 가까운 조상. 홈의 것은 사용자 설정 폴더라 조상으로 치지 않는다."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_cli.tools.code_index import _dispatch_one, _resolve_index_root, post_hook


@pytest.fixture
def home(tmp_path, monkeypatch):
    """설정 폴더가 있는 홈 — 프로젝트와 상관없는 소스 하나가 그 밑에 있다."""
    home = tmp_path / "home"
    (home / ".agent-cli").mkdir(parents=True)
    (home / "elsewhere.py").write_text("def not_ours():\n    pass\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def _enter(monkeypatch, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(folder)
    return folder


def test_the_settings_folder_does_not_make_home_a_project(home, monkeypatch):
    project = _enter(monkeypatch, home / "work" / "p")
    (project / "mod.py").write_text("def ours():\n    pass\n")
    assert _resolve_index_root() == project
    found = _dispatch_one({"mode": "lookup", "name": "ours"})
    assert found.success and "mod.py" in found.output
    missing = _dispatch_one({"mode": "lookup", "name": "not_ours"})
    assert missing.output.startswith("No symbol named ")
    assert (project / ".agent-cli" / "code_index.db").is_file()
    assert not (home / ".agent-cli" / "code_index.db").exists()


def test_a_project_below_home_is_still_found_from_its_subfolder(home, monkeypatch):
    project = home / "work" / "p"
    (project / ".agent-cli").mkdir(parents=True)
    _enter(monkeypatch, project / "src" / "deep")
    assert _resolve_index_root() == project


def test_home_itself_is_the_root_when_it_is_the_cwd(home, monkeypatch):
    (home.parent / ".agent-cli").mkdir()
    _enter(monkeypatch, home)
    assert _resolve_index_root() == home
    assert (
        "elsewhere.py" in _dispatch_one({"mode": "lookup", "name": "not_ours"}).output
    )


def test_a_linked_home_is_the_same_folder(home, tmp_path, monkeypatch):
    """`HOME` 이 심볼릭 링크여도 — cwd 는 늘 실제 경로로 온다."""
    link = tmp_path / "link"
    link.symlink_to(home, target_is_directory=True)
    monkeypatch.setenv("HOME", str(link))
    monkeypatch.setenv("USERPROFILE", str(link))
    project = _enter(monkeypatch, home / "p")
    assert _resolve_index_root() == project


def test_an_edit_leaves_an_old_index_in_home_alone(home, monkeypatch):
    """편집 훅 — 홈에 남은 옛 인덱스를 홈 아래 프로젝트의 편집이 갱신하지 않는다."""
    old = home / ".agent-cli" / "code_index.db"
    old.write_bytes(b"old index")
    project = _enter(monkeypatch, home / "p")
    (project / "mod.py").write_text("def ours():\n    pass\n")
    post_hook(project / "mod.py")
    assert old.read_bytes() == b"old index"
    assert not (project / ".agent-cli").exists()
