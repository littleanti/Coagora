"""One room (``agent-cli web``) in a new temporary workspace, driven over HTTP the way browsers do, and what its records
prove.

Times come from the room's own ``concurrency.jsonl`` (``--concurrency-metrics``), all from one monotonic clock in one
process. The scripts read no other clock for a result: the wall clock of a WSL guest steps back while it runs.

What the model can do (its *entry*: context window, thinking, grammar, vision) is asked from the server once per
experiment (``probe``) and given to every room, so no room asks again and gets another answer. The server is not asked
about the few models in ``agent_cli/default_models.json``; their entry is the one there.

``answered`` turns the rows of one person's request into durations. ``prove`` decides whether a run shows the policy it
was started with: the room row must state the requested contract with that contract's default options and the
experiment's model entry, two parallel turns must have overlapped, and two serial ones must not have. Anything else
raises ``NotAMeasurement``.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import secrets as token_source
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from common import (
    ENV_KEY,
    ENV_MODEL,
    ENV_URL,
    REPO,
    NotAMeasurement,
    Secrets,
    model_from_env,
)
from mock_model import ENTRY, MODEL, MockModel

#: contract → what its room row must say when no other option is given
DEFAULTS = {
    "serial": {
        "lock_scope": "off",
        "max_concurrent_turns": 1,
        "turn_scoping": False,
        "early_answers": True,
    },
    "reject": {
        "lock_scope": "off",
        "max_concurrent_turns": 1,
        "turn_scoping": False,
        "early_answers": True,
    },
    "parallel": {
        "lock_scope": "conflict",
        "max_concurrent_turns": 4,
        "turn_scoping": True,
        "early_answers": True,
    },
}
LAUNCH = Path(__file__).resolve().parent / "launch.py"
POLL_S = 0.02
BOOT_S = 90


def mock_env(url: str) -> dict[str, str]:
    return {ENV_URL: url, ENV_KEY: "none", ENV_MODEL: MODEL}


def probe(env: dict[str, str], secrets: Secrets) -> dict:
    """The model's entry, asked from its server with the room's own questions. A question that fails counts as "not
    supported", so the answer is printed for the user to check. No answer at all ends the experiment."""
    from agent_cli.providers.capabilities import (
        DEFAULT_CAPABILITIES,
        UnsupportedModelError,
        caps_to_entry,
        get_capabilities,
    )
    from agent_cli.providers.credentials import Credentials

    said = io.StringIO()  # a failure prints the server's address
    try:
        with contextlib.redirect_stderr(said):
            capabilities = get_capabilities(
                env[ENV_MODEL],
                env.get("AGENT_CLI_PROVIDER", "openai"),
                env[ENV_URL],
                Credentials(api_key=env[ENV_KEY]),
            )
    except UnsupportedModelError as e:
        raise SystemExit(str(e)) from None
    if capabilities is DEFAULT_CAPABILITIES:
        raise SystemExit(
            f"the model server did not answer: {secrets.redact(said.getvalue().strip())}"
        )
    entry = caps_to_entry(capabilities)
    print(f"model entry for every room: {json.dumps(entry)}", file=sys.stderr)
    return entry


@contextlib.contextmanager
def model_server(mock: bool):
    """``(environment for the rooms, secrets, model entry)`` — the live model of this process's environment, or the
    mock."""
    if mock:
        with MockModel() as m:
            yield mock_env(m.url), Secrets(), ENTRY
    else:
        env, secrets = model_from_env()
        yield env, secrets, probe(env, secrets)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Room:
    """``with Room(contract, model_env, entry, dialect=…) as room`` — the workspace, its home folder and its log are
    deleted at the end."""

    def __init__(
        self,
        contract: str,
        model_env: dict[str, str],
        entry: dict,
        *,
        dialect: str,
        secrets: Secrets | None = None,
        room_args: list[str] | None = None,
    ) -> None:
        self._secrets = secrets or Secrets()
        self._token = token_source.token_urlsafe(16)
        self._top = Path(tempfile.mkdtemp(prefix="multiuser-room-"))
        self.work = work = self._top / "work"  # the folder the room works in
        home = self._top / "home"
        work.mkdir()
        home.mkdir()
        models = self._top / "models.json"
        models.write_text(
            json.dumps({"models": {model_env[ENV_MODEL]: entry}}), "utf-8"
        )
        # the user's own settings stay out: a saved server or knob would change the run without leaving a trace
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_CLI_")}
        env.update({"AGENT_CLI_PROVIDER": "openai", **model_env})
        env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            PYTHONPATH=str(REPO),
            PYTHONUTF8="1",
        )
        command = [sys.executable, str(LAUNCH), str(models), "web", "--no-browser"]
        port = _free_port()
        self._base = f"http://127.0.0.1:{port}"
        command += ["--host", "127.0.0.1", "--port", str(port), "--token", self._token]
        command += ["--concurrency-metrics", "--concurrency-contract", contract]
        command += ["--dialect", dialect, *(room_args or [])]
        self._sessions = work / ".agent-cli" / "sessions"
        self._log = (self._top / "room.log").open("wb")
        self._proc = subprocess.Popen(
            command,
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    def __enter__(self):
        try:
            self._wait(self._serving, BOOT_S, "the room to start")
            self._wait(self._room_row, BOOT_S, "the room's first record")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc) -> None:
        # a second Ctrl+C would cut the wait for the room short and leave its folder behind
        before = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            self.stop()
            shutil.rmtree(self._top, ignore_errors=True)
        finally:
            signal.signal(signal.SIGINT, before)

    def stop(self) -> None:
        """End the room as Ctrl+C does, so every record is on disk, and wait for it."""
        if self._proc.poll() is None:
            stop = signal.SIGTERM if os.name == "nt" else signal.SIGINT
            self._proc.send_signal(stop)
            try:
                self._proc.wait(20)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(20)
        self._log.close()

    # ── waiting ─────────────────────────────────────────────────

    def _wait(self, probe, limit_s: float, what: str):
        end = time.monotonic() + limit_s
        while True:
            got = probe()
            if got:
                return got
            if self._proc.poll() is not None:
                raise NotAMeasurement(f"the room ended early: {self._log_tail()}")
            if time.monotonic() > end:
                raise NotAMeasurement(
                    f"timed out after {limit_s:g} s waiting for {what}"
                )
            time.sleep(POLL_S)

    def _log_tail(self) -> str:
        text = (self._top / "room.log").read_text("utf-8", errors="replace")
        return self._secrets.redact(" ".join(text.split())[-400:]).replace(
            str(self._top), "<workspace>"
        )

    def _file(self, name: str) -> Path | None:
        return next(iter(self._sessions.glob(f"*/{name}")), None)

    def _serving(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self._base}/api/health", timeout=5):
                return True
        except OSError:
            return False

    def _room_row(self) -> bool:
        return any(r["event"] == "room" for r in self.rows())

    def wait_phase(self, conn: str, phase: str, limit_s: float) -> None:
        """Until ``conn``'s request reaches ``phase``; a request that ended without an answer is an error."""

        def reached() -> bool:
            mine = [r for r in self.rows() if r.get("conn") == conn]
            ended = [r["reason"] for r in mine if r.get("phase") == "ended"]
            if ended:
                raise NotAMeasurement(
                    f"{conn}'s request ended without an answer: {ended[0]}"
                )
            return any(r.get("phase") == phase for r in mine)

        self._wait(reached, limit_s, f"{conn}'s {phase}")

    # ── what people do ──────────────────────────────────────────

    def say(self, conn: str, text: str) -> int:
        """One message; the HTTP status (409: this room refuses while busy)."""
        body = json.dumps({"kind": "chat", "content": text, "conn_id": conn}).encode()
        request = urllib.request.Request(
            f"{self._base}/api/input?token={self._token}",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                return reply.status
        except urllib.error.HTTPError as e:
            return e.code
        except (OSError, http.client.HTTPException) as e:
            raise NotAMeasurement(
                f"the room did not take {conn}'s message: {type(e).__name__}; {self._log_tail()}"
            ) from None

    def say_until_taken(
        self, conn: str, text: str, retry_s: float, limit_s: float
    ) -> None:
        """Send, and while the room refuses send again every ``retry_s``."""
        end = time.monotonic() + limit_s
        while (status := self.say(conn, text)) == 409:
            if time.monotonic() > end:
                raise NotAMeasurement(f"{conn} was refused for {limit_s:g} s")
            time.sleep(retry_s)
        if status != 200:
            raise NotAMeasurement(f"{conn}'s message got HTTP {status}")

    # ── records ─────────────────────────────────────────────────

    def rows(self) -> list[dict]:
        """``concurrency.jsonl`` in the order things happened — the order of its lines is not that order."""
        rows = self._read("concurrency.jsonl")
        return sorted(rows, key=lambda r: r["mono_ms"])

    def model_calls(self) -> list[dict]:
        """``turns.jsonl``: one row per model call, with the tokens the server reported."""
        return [r for r in self._read("turns.jsonl") if "event" not in r]

    def history(self) -> list[dict]:
        """``history.jsonl``: the conversation as the turns recorded it, in that order."""
        return self._read("history.jsonl")

    def _read(self, name: str) -> list[dict]:
        found = self._file(name)
        if found is None:
            return []
        whole = found.read_text("utf-8").split("\n")[:-1]  # the last may be partial
        return [json.loads(line) for line in whole]


# ── what the records say ────────────────────────────────────────


def room_facts(rows: list[dict]) -> dict:
    """What the room said it is, for the raw row."""
    (room,) = [r for r in rows if r["event"] == "room"]
    return {k: v for k, v in room.items() if k not in ("event", "timestamp", "mono_ms")}


def steps(rows: list[dict], conn: str) -> dict:
    """``conn``'s one request: the time (ms) of each step, plus ``turn`` and ``joined``; ``refused`` is the times of its
    refusals."""
    mine = [r for r in rows if r["event"] == "turn" and r.get("conn") == conn]
    ids = {r["request"] for r in mine if "request" in r}
    if len(ids) != 1:
        raise NotAMeasurement(
            f"{conn} has {len(ids)} requests in the records, expected 1"
        )
    out: dict = {"refused": [r["mono_ms"] for r in mine if r["phase"] == "reject"]}
    for r in mine:
        if r["phase"] != "reject":
            out[r["phase"]] = r["mono_ms"]
        if r["phase"] == "dispatch":
            out["joined"], out["turn"] = r["joined"], r.get("turn")
    missing = [
        p for p in ("enqueue", "dispatch", "first_token", "complete") if p not in out
    ]
    if missing:
        raise NotAMeasurement(f"{conn}'s request has no {', '.join(missing)} record")
    return out


def answered(rows: list[dict], conn: str) -> dict:
    """Seconds from the moment ``conn`` first asked — the first refusal if there was one, else joining the queue — to
    the first token and to the complete answer."""
    s = steps(rows, conn)
    asked = min([*s["refused"], s["enqueue"]])
    return {
        "first_token_s": round((s["first_token"] - asked) / 1000, 4),
        "complete_s": round((s["complete"] - asked) / 1000, 4),
        "refusals": len(s["refused"]),
        "joined": s["joined"],
    }


def prove(
    rows: list[dict], contract: str, conns: list[str], entry: dict, **given
) -> None:
    """The run shows ``contract`` for the requests of ``conns``, all of which were meant to be open together, in a room
    with the model ``entry`` of the experiment. ``given`` is what the experiment set instead of a default."""
    room = room_facts(rows)
    expected = {"contract": contract, **DEFAULTS[contract], **given}
    expected["model_entry"] = entry
    wrong = {k: room[k] for k, v in expected.items() if room[k] != v}
    if wrong:
        raise NotAMeasurement(f"asked for {expected}, but the room reports {wrong}")
    all_steps = {c: steps(rows, c) for c in conns}
    if contract == "parallel":
        turns = {s["turn"] for s in all_steps.values()}
        last_start = max(s["dispatch"] for s in all_steps.values())
        first_end = min(s["complete"] for s in all_steps.values())
        if len(turns) != len(conns) or last_start >= first_end:
            raise NotAMeasurement("parallel run whose turns did not overlap")
        return
    # one run at a time: a request that opened a run did so after every earlier request was answered
    ordered = sorted(all_steps.values(), key=lambda s: s["dispatch"])
    for i, s in enumerate(ordered):
        if s["turn"] is not None:
            raise NotAMeasurement(f"{contract} run that used parallel turns")
        if not s["joined"] and any(e["complete"] > s["dispatch"] for e in ordered[:i]):
            raise NotAMeasurement(f"{contract} run whose turns overlapped")


def prove_b_waited_on_a(rows: list[dict], contract: str) -> None:
    """B asked while A's answer was being produced — otherwise there was nothing to wait for."""
    a, b = steps(rows, "A"), steps(rows, "B")
    asked = min([*b["refused"], b["enqueue"]])
    if not a["first_token"] <= asked < a["complete"]:
        raise NotAMeasurement("B did not ask during A's answer")
    if contract == "reject" and not b["refused"]:
        raise NotAMeasurement("reject run in which B was never refused")
