"""``agent-cli update`` — GitHub release check + gh/pip self-update.

The real command shells out to ``gh`` and ``pip``; these tests mock both so
they run offline and don't touch the environment. The version-comparison and
gh-presence / up-to-date / available branches are what we cover.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

import agent_cli
from agent_cli import main as _main
from agent_cli.main import _parse_version, _release_repo, app

runner = CliRunner()


def test_parse_version_ordering():
    assert _parse_version("v2.3.1") == ((2, 3, 1), ())
    assert _parse_version("2.1.5-dev") == _parse_version("2.1.5")  # suffix dropped
    assert _parse_version("v2.0.0") < _parse_version("v2.1.0")
    assert _parse_version("v10.0.0") > _parse_version("v9.9.9")  # numeric, not lexical
    assert _parse_version("v10.190") == _parse_version("10.190.0")  # PEP 440 padding
    assert _parse_version("v10.190") < _parse_version("10.190.1")


def test_parse_version_orders_the_fork_label():
    """PEP 440 local 라벨 ``+pt.N`` — 같은 upstream 판 안에서는 포크 번호로,
    upstream 판이 다르면 upstream 판으로 줄 세운다."""
    assert _parse_version("v10.189.2+pt.2") == ((10, 189, 2), (2,))
    assert _parse_version("10.189.0+pt.10") > _parse_version("10.189.0+pt.9")
    assert _parse_version("10.189.0+pt.100") > _parse_version("10.189.0+pt.99")
    assert _parse_version("10.189.0+pt.1") > _parse_version("10.189.0")
    assert _parse_version("10.189.0+pt.0") > _parse_version("10.189.0")
    assert _parse_version("10.190.0+pt.1") > _parse_version("10.189.0+pt.9")
    assert _parse_version("10.190.0") > _parse_version("10.189.0+pt.9")


@pytest.mark.parametrize(
    "label", ["hotfix.99", "99", "build.99", "x.pt.99", "pt99", "pt.", "pt", "pt.99b"]
)
def test_only_the_fork_label_makes_a_later_build(label):
    """``pt.N`` 이 아닌 local 라벨의 숫자는 버전이 아니다 — 라벨이 없는 것과 같다."""
    assert _parse_version(f"10.189.0+{label}") == _parse_version("10.189.0")
    assert _parse_version(f"10.189.0+{label}") < _parse_version("10.189.0+pt.1")


def test_what_follows_the_fork_number_is_ignored():
    """손질한 빌드(``+pt.5.dirty``)는 그 번호의 빌드다 — 더 낮은 번호가 업데이트로 보이지 않는다."""
    assert _parse_version("10.189.0+pt.5.dirty") == _parse_version("10.189.0+pt.5")
    assert _parse_version("10.189.0+pt.5.99") < _parse_version("10.189.0+pt.6")


def test_local_numbers_never_compare_with_public_ones():
    """구성 요소 수가 달라도 — 라벨의 숫자가 upstream 자리에 끼지 않는다."""
    assert _parse_version("10.189+pt.5") < _parse_version("10.189.0+pt.26")
    assert _parse_version("10.189.0.1") > _parse_version("10.189.0+pt.26")


@pytest.mark.parametrize(
    "tag",
    ["", "v", "+", "garbage", "+pt.", "..", "v10..1", "1+pt." + "9" * 5000],
)
def test_malformed_tags_never_crash(tag):
    assert _parse_version(tag) < _parse_version("10.189.0+pt.1")


def test_release_repo_follows_the_build():
    assert _release_repo("10.189.0") == "dujeonglee/agent-cli"
    assert _release_repo("10.189.0+pt.1") == "littleanti/Coagora"
    assert _release_repo(agent_cli.__version__) == "littleanti/Coagora"


def _fake_gh(tag: str):
    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=tag + "\n", stderr="")

    return run


def test_no_gh_cli_errors(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 1
    assert "gh cli not found" in res.output.lower()


def test_check_up_to_date(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", _fake_gh("v" + agent_cli.__version__))
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 0
    assert "up to date" in res.output.lower()


def test_check_update_available(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", _fake_gh("v999.0.0"))
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 0
    assert "update available" in res.output.lower()
    assert "v999.0.0" in res.output


def test_no_releases_errors(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", _fake_gh(""))  # empty tag
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 1
    assert "no releases" in res.output.lower()


def _recording_gh(tag: str, calls: list):
    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=tag + "\n", stderr="")

    return run


def test_fork_build_asks_the_fork_only(monkeypatch):
    """포크 빌드는 upstream 릴리스를 보지 않는다 — 깔면 포크 기능이 사라진다."""
    calls: list = []
    monkeypatch.setattr(agent_cli, "__version__", "10.189.0+pt.1")
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", _recording_gh("v10.189.0+pt.2", calls))
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 0
    assert "update available" in res.output.lower()
    assert "littleanti/Coagora" in res.output
    assert [c[c.index("-R") + 1] for c in calls] == ["littleanti/Coagora"]


def test_fork_build_is_not_overwritten_by_an_older_fork_tag(monkeypatch):
    monkeypatch.setattr(agent_cli, "__version__", "10.189.0+pt.2")
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", _fake_gh("v10.189.0+pt.1"))
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 0
    assert "up to date" in res.output.lower()


@pytest.mark.parametrize(
    "current, latest",
    [
        ("10.189.0+pt.26", "v10.189.0+hotfix.99"),
        ("10.189.0+pt.26", "v10.189+pt.5"),
        ("10.189.0+pt.26.dirty", "v10.189.0+pt.3"),
        ("10.189.0", "v10.189.0+build.5"),
        ("10.189.0+pt.26", "v10.189.0+pt." + "9" * 5000),
    ],
)
def test_no_update_is_offered_in_the_wrong_direction(monkeypatch, current, latest):
    monkeypatch.setattr(agent_cli, "__version__", current)
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", _fake_gh(latest))
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 0, res.output
    assert "up to date" in res.output.lower()


def test_upstream_build_still_asks_upstream(monkeypatch):
    """local 라벨이 없는 빌드는 종전대로 upstream 을 본다."""
    calls: list = []
    monkeypatch.setattr(agent_cli, "__version__", "10.189.0")
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", _recording_gh("v10.190.0", calls))
    res = runner.invoke(app, ["update", "--check"])
    assert res.exit_code == 0
    assert [c[c.index("-R") + 1] for c in calls] == ["dujeonglee/agent-cli"]


def test_fork_install_downloads_from_the_fork(monkeypatch):
    """설치 단계(`gh release download`)도 같은 저장소에서 받는다."""
    calls: list = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:3] == ["gh", "release", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="v10.189.0+pt.9\n")
        if cmd[:3] == ["gh", "release", "download"]:
            dest = cmd[cmd.index("-D") + 1]
            (Path(dest) / "agent_cli-10.189.0+pt.9-py3-none-any.whl").write_bytes(b"")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(agent_cli, "__version__", "10.189.0+pt.1")
    monkeypatch.setattr(_main, "_is_editable_install", lambda: False)
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/gh")
    monkeypatch.setattr(subprocess, "run", run)
    res = runner.invoke(app, ["update", "--yes"])
    assert res.exit_code == 0, res.output
    gh = [c for c in calls if c[0] == "gh"]
    assert [c[c.index("-R") + 1] for c in gh] == ["littleanti/Coagora"] * 2
    assert any("pip" in c for c in calls)
