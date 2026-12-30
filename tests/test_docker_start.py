"""``docker/start.py`` — what the image does before it becomes ``agent-cli web``."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "docker_start", ROOT / "docker" / "start.py"
)
start = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(start)


class TestAddress:
    @pytest.mark.parametrize(
        "given, seen",
        [
            ("http://localhost:8000/v1", "http://host.docker.internal:8000/v1"),
            ("http://127.0.0.1/v1", "http://host.docker.internal/v1"),
            ("http://[::1]:1234/v1", "http://host.docker.internal:1234/v1"),
            ("http://192.0.2.7:8000/v1", "http://192.0.2.7:8000/v1"),
            ("https://models.example/v1", "https://models.example/v1"),
        ],
    )
    def test_localhost_means_the_computer_that_runs_docker(self, given, seen):
        start.check_address(given)
        assert start.seen_from_container(given) == seen

    @pytest.mark.parametrize(
        "given, said",
        [
            ("localhost:8000/v1", "begin with http://"),
            ("models.example/v1", "begin with http://"),
            ("http:///v1", "begin with http://"),
            ("http://me:secret@models.example/v1", "user name or password"),
            ("http://models.example:port/v1", "wrong port"),
            ("http://me:secret@models.example:99999/v1", "wrong port"),
            ("http://[::1/v1", "wrong port or host"),
        ],
    )
    def test_a_wrong_address_gets_one_line_without_it(self, given, said):
        with pytest.raises(start.CannotStart, match=said) as why:
            start.check_address(given)
        assert "\n" not in str(why.value)
        assert "secret" not in str(why.value) and "models.example" not in str(why.value)


class _Server:
    def __init__(self, status: int, body: bytes) -> None:
        self.seen: list[tuple[str, str | None]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                outer.seen.append((self.path, self.headers.get("Authorization")))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_address[1]}/v1"

    def __enter__(self):
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self._http.shutdown()
        self._http.server_close()


class TestModels:
    def test_names_come_from_the_server_with_the_key(self):
        body = json.dumps({"data": [{"id": "one"}, {"id": "two"}]}).encode()
        with _Server(200, body) as server:
            assert start.models_of(server.url + "/", "k") == ["one", "two"]
        assert server.seen == [("/v1/models", "Bearer k")]

    def test_no_key_sends_no_header(self):
        with _Server(200, b'{"data": []}') as server:
            assert start.models_of(server.url, "") == []
        assert server.seen == [("/v1/models", None)]

    @pytest.mark.parametrize("status", [401, 403])
    def test_refused_key(self, status):
        refused = pytest.raises(start.CannotStart, match="AGENT_CLI_API_KEY")
        with _Server(status, b"") as server, refused:
            start.models_of(server.url, "wrong")

    @pytest.mark.parametrize(
        "status, body", [(404, b""), (200, b"hello"), (200, b"[]"), (200, b"{}")]
    )
    def test_a_server_that_does_not_list_models_is_no_error(self, status, body):
        with _Server(status, body) as server:
            assert start.models_of(server.url, "") is None

    def test_unreachable_server_says_what_to_do(self):
        with _Server(200, b"") as server:
            url = server.url
        with pytest.raises(start.CannotStart, match="host-gateway.*(?s:.*)0.0.0.0"):
            start.models_of(url, "")

    def test_a_server_that_does_not_speak_http(self, monkeypatch):
        def answer(*args, **kwargs):
            raise start.http.client.BadStatusLine("SSH-2.0")

        monkeypatch.setattr(start.urllib.request, "urlopen", answer)
        with pytest.raises(start.CannotStart, match="at models.example:22: "):
            start.models_of("http://models.example:22/v1", "k")

    def test_choice(self):
        assert start.choose_model("mine", None) == "mine"
        assert start.choose_model("", ["only"]) == "only"
        with pytest.raises(start.CannotStart, match="(?s)several.*  a\n  b"):
            start.choose_model("", ["a", "b"])
        for listed in (None, []):
            said = pytest.raises(start.CannotStart, match="end in /v1.*AGENT_CLI_MODEL")
            with said:
                start.choose_model("", listed)

    def test_guessed_dialects_exist(self):
        from agent_cli.dialects import summaries

        guesses = {
            "org/GLM-5": "glm_argkey",
            "Qwen3-Coder-30B": "xml_fc",
            "qwen2.5-coder:7b": "json_fc",
            "Qwen3-30B": "json_fc",
            "some-model": "json_fc",
        }
        assert {m: start.dialect_for(m) for m in guesses} == guesses
        assert set(guesses.values()) <= {name for name, _ in summaries()}


class TestCommand:
    def test_defaults(self):
        assert start.command([], "m") == [
            *("agent-cli", "web", "--host", "0.0.0.0", "--no-browser"),
            *("--port", "8080", "--concurrency-contract", "parallel"),
            *("--dialect", "json_fc"),
        ]

    @pytest.mark.parametrize(
        "options",
        [["--concurrency-contract", "serial"], ["--concurrency-contract=serial"]],
    )
    def test_an_option_of_the_user_wins(self, options):
        line = start.command([*options, "--dialect", "xml_fc", "--port", "9"], "glm")
        assert "parallel" not in line and "glm_argkey" not in line
        assert "8080" not in line
        assert line[-len(options) - 4 :] == [
            *options,
            *("--dialect", "xml_fc", "--port", "9"),
        ]

    def test_the_options_exist(self):
        from typer.testing import CliRunner

        from agent_cli.main import app

        shown = CliRunner().invoke(app, ["web", "--help"], env={"COLUMNS": "200"})
        # typer colours the help when GITHUB_ACTIONS is set, also inside an option's name
        plain = re.sub(r"\x1b\[[0-9;]*m", "", shown.output)
        for option in [*start.command([], "m"), "--title", "--provider", "--base-url"]:
            if option.startswith("--"):
                assert option in plain


class TestMain:
    @pytest.fixture
    def became(self, monkeypatch, tmp_path):
        """The command that the process turned into, and its environment."""
        calls: list = []
        for name in ("PROVIDER", "BASE_URL", "API_KEY", "MODEL"):
            monkeypatch.setenv(f"AGENT_CLI_{name}", "x")
            monkeypatch.delenv(f"AGENT_CLI_{name}")
        monkeypatch.setattr(start, "WORKSPACE", tmp_path)
        monkeypatch.setattr(start.os, "execvp", lambda name, line: calls.append(line))
        return calls

    def test_no_address(self, became):
        with pytest.raises(start.CannotStart, match="AGENT_CLI_BASE_URL"):
            start.main([])
        assert became == []

    def test_address_is_enough(self, became, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_CLI_BASE_URL", "http://localhost:8000/v1")
        monkeypatch.setattr(start, "models_of", lambda address, key: ["GLM-9"])
        (tmp_path / "mine.py").write_text("")
        start.main(["--title", "T"])
        assert became[0][-2:] == ["--title", "T"] and "glm_argkey" in became[0]
        env = start.os.environ
        assert env["AGENT_CLI_BASE_URL"] == "http://host.docker.internal:8000/v1"
        assert env["AGENT_CLI_MODEL"] == "GLM-9"
        assert env["AGENT_CLI_PROVIDER"] == "openai"

    @pytest.mark.parametrize(
        "options",
        [
            ["--base-url", "http://localhost:8000/v1", "--model", "GLM-9"],
            ["--base-url=http://localhost:8000/v1", "--model=GLM-9"],
            ["--base-url", "http://localhost:8000/v1", "-m", "GLM-9"],
        ],
    )
    def test_address_model_and_key_as_options(
        self, became, monkeypatch, tmp_path, options
    ):
        asked = []
        monkeypatch.setenv("AGENT_CLI_MODEL", "another")
        monkeypatch.setattr(
            start, "models_of", lambda *a: asked.append(a) or ["GLM-9", "another"]
        )
        (tmp_path / "mine.py").write_text("")
        start.main([*options, "--api-key", "k"])
        address = "http://host.docker.internal:8000/v1"
        assert asked == [(address, "k")]
        assert became[0][-2:] == ["--base-url", address]  # the last one counts
        assert "glm_argkey" in became[0]
        assert start.os.environ["AGENT_CLI_MODEL"] == "GLM-9"

    def test_anthropic_needs_its_address(self, became, monkeypatch, tmp_path):
        monkeypatch.setenv("AGENT_CLI_PROVIDER", "anthropic")
        address = "https://api.anthropic.com/v1"
        with pytest.raises(start.CannotStart, match=address):
            start.main([])
        monkeypatch.setenv("AGENT_CLI_BASE_URL", address)
        (tmp_path / "mine.py").write_text("")
        start.main([])
        assert became[0][:2] == ["agent-cli", "web"]
        assert start.os.environ["AGENT_CLI_BASE_URL"] == address


class TestWorkspace:
    def test_an_empty_one_gets_the_sample_as_a_repository(self, tmp_path):
        assert start.fill(tmp_path) is True
        git = ["git", "-C", str(tmp_path)]
        status = subprocess.run(
            [*git, "status", "--porcelain"], capture_output=True, check=False
        )
        assert (status.returncode, status.stdout) == (0, b"")
        assert (tmp_path / "TRY.md").is_file()

    def test_a_folder_of_someone_else(self, tmp_path, monkeypatch):
        """Writable, but only its owner may set its attributes."""
        copystat = start.shutil.copystat

        def refuse(source, target, **options):
            if Path(target) == tmp_path:
                raise PermissionError(1, "Operation not permitted")
            copystat(source, target, **options)

        monkeypatch.setattr(start.shutil, "copystat", refuse)
        assert start.fill(tmp_path) is True

    def test_a_used_one_stays_as_it_is(self, tmp_path):
        (tmp_path / "mine.py").write_text("x = 1\n")
        assert start.fill(tmp_path) is False
        assert [p.name for p in tmp_path.iterdir()] == ["mine.py"]

    def test_not_writable(self, tmp_path, monkeypatch):
        monkeypatch.setattr(start.os, "access", lambda *a: False)
        monkeypatch.setattr(start.os, "getuid", lambda: 1234, raising=False)
        with pytest.raises(start.CannotStart, match="1234.*--user"):
            start.fill(tmp_path)

    def test_the_sample_has_the_two_failures_it_promises(self, tmp_path):
        """From a folder above it, so that only its ``pytest.ini`` makes ``shop`` importable, as for a plain ``pytest``."""
        (tmp_path / "work").mkdir()
        start.fill(tmp_path / "work")
        run = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "work"]
        done = subprocess.run(
            run, cwd=tmp_path, capture_output=True, text=True, check=False
        )
        assert "2 failed, 2 passed" in done.stdout


def test_the_image_copies_what_exists_and_ignores_the_rest():
    lines = (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    copied = [w for x in lines if x.startswith("COPY ") for w in x.split()[1:-1]]
    kept = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for path in copied:
        assert (ROOT / path).exists()
        assert "!" + path.split("/")[0] in kept
