"""``docker/demo_model.py`` — the scripted model of ``--demo``, with the real file tools and the sample project.

``docker/smoke.py`` runs the same three messages in the image, in a room.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cli.loop.ledger import Ledger
from agent_cli.tools import TOOLS, RunContext, effect_lock

DOCKER = Path(__file__).resolve().parent.parent / "docker"


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.syspath_prepend(str(DOCKER))
    import demo_model
    import start

    return SimpleNamespace(demo=demo_model, start=start)


@pytest.fixture
def demo(modules):
    return modules.demo


@pytest.fixture
def room(modules, monkeypatch, tmp_path):
    modules.start.fill(tmp_path)
    monkeypatch.chdir(tmp_path)
    effect_lock.set_scope("conflict")
    yield Room(modules.demo)
    effect_lock.reset()


class Room:
    """The part of a room that the script sees: one conversation, and one ledger and one memory of files per turn."""

    def __init__(self, demo) -> None:
        self.demo = demo
        self.script = demo.Script(pace=0)
        self.talk: list[dict] = []

    def ask(self, request: str, text: str) -> Turn:
        self.talk.append({"role": "user", "content": f"[Anna]: {text}"})
        return Turn(self, request, text)


class Turn:
    def __init__(self, room: Room, request: str, text: str) -> None:
        self.room, self.request, self.seen = room, request, effect_lock.Seen()
        self.ledger = Ledger()
        self.ledger.add_request(request, "Anna", text)

    def call(self) -> dict:
        """The next call of the "model", without running its tools."""
        tail = {"role": "user", "content": self.ledger.block(can_wait=True)}
        self.made, self.said = self.room.script.answer([*self.room.talk, tail])
        return self.made.tools[0]

    def run(self) -> str:
        """Run the tools of the last call, as the room does. What they returned."""
        results = [self._tool(dict(op)) for op in self.made.tools]
        self.room.talk += [
            {"role": "assistant", "content": self.said},
            {"role": "user", "content": "Observation: " + "\n\n".join(results)},
        ]
        return results[0]

    def step(self) -> str:
        self.call()
        return self.run()

    def finish(self) -> str:
        for _ in range(30):
            op = self.call()
            if op["action"] == "complete":
                assert op["answers"] == [self.request]
                assert op["result"].endswith(self.room.demo.NOTE)
                return op["result"]
            self.run()
        raise AssertionError("the script does not end")

    def _tool(self, op: dict) -> str:
        name = op.pop("action")
        if name == "shell":
            return self._shell(op["command"])
        tool = TOOLS[name]
        ctx = RunContext(owner=self.request, seen=self.seen)
        with effect_lock.hold(tool.effect_intent(op), seen=self.seen):
            result = tool._run(op, ctx=ctx)
        effect_lock.keep(self.seen, result.versions)
        return result.output if result.success else result.error

    def _shell(self, command: str) -> str:
        if command == self.room.demo.RUN_TESTS:
            run = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
            return subprocess.run(
                run, capture_output=True, text=True, check=False
            ).stdout
        assert command == self.room.demo.SEARCH
        name = "average_price"
        return "\n".join(
            f"./{path.as_posix()}:{number}:{line}"
            for path in sorted(Path().rglob("*.py"))
            for number, line in enumerate(path.read_text().splitlines(), 1)
            if name in line and f"_{name}" not in line
        )


def test_the_three_messages_repair_the_sample_and_meet_at_the_file(room):
    demo = room.demo
    fix = room.ask("u-1", demo.FIX)
    assert "2 failed" in fix.step()
    question = room.ask("u-3", demo.WHERE)
    answer = question.finish()
    assert "2 modules" in answer and "`shop/cart.py` defines it (line 17)" in answer
    assert "`shop/report.py`: lines 3 and 13" in answer

    hints = room.ask("u-5", demo.HINTS)
    hints.step()  # reads the file
    fix.step()
    assert "Edit complete" in fix.step()
    assert hints.call()["action"] == "write_file"
    assert "write_file rejected" in hints.run()
    assert "Tests: 3 passed, 1 failed" in (said := hints.finish())
    assert "refused my first write" in said

    said = fix.finish()
    assert "All 4 tests pass" in said and "pieces" in said and "empty cart" in said
    cart = Path(demo.CART).read_text()
    assert "if count else 0" in cart and "items: list[Item]" in cart


def test_a_question_that_joins_the_repair_is_answered_first(room):
    demo = room.demo
    fix = room.ask("u-1", demo.FIX)
    fix.step()
    fix.ledger.add_request("u-3", "Ben", demo.WHERE)
    assert fix.step().startswith("./shop/cart.py:")
    answer = fix.call()
    assert (answer["action"], answer["answers"]) == ("complete", ["u-3"])
    assert "2 modules" in answer["result"]
    fix.room.talk.append({"role": "assistant", "content": fix.said})

    fix.ledger = Ledger()  # the question is closed, and the repair goes on
    fix.ledger.add_request("u-1", "Anna", demo.FIX)
    assert fix.call()["action"] == "read_file"
    fix.run()
    assert "All 4 tests pass" in fix.finish()


def test_a_stopped_repair_goes_on_with_the_next_request(room):
    stopped = room.ask("u-1", room.demo.FIX)
    for _ in range(3):
        stopped.step()
    assert "/ count\n" in Path(room.demo.CART).read_text()
    said = room.ask("u-3", room.demo.FIX).finish()
    assert "All 4 tests pass" in said and "pieces" not in said


def test_a_repaired_sample_is_not_repaired_again(room):
    room.ask("u-1", room.demo.FIX).finish()
    before = Path(room.demo.CART).read_bytes()
    assert "already repaired" in room.ask("u-3", room.demo.FIX).finish()
    room.ask("u-5", room.demo.HINTS).finish()
    assert "already have type hints" in room.ask("u-7", room.demo.HINTS).finish()
    assert Path(room.demo.CART).read_bytes() != before


def test_two_repairs_at_the_same_time(room):
    one, two = (room.ask(u, room.demo.FIX) for u in ("u-1", "u-3"))
    for _ in range(2):
        one.step()
        two.step()
    assert "Edit complete" in one.step()
    assert "Hash mismatch" in two.step()
    assert "All 4 tests pass" in one.finish()
    assert "Another turn made the repair" in two.finish()


def test_a_project_that_is_not_the_sample_stays_as_it_is(room):
    cart = Path(room.demo.CART)
    cart.write_text("x = 1\n")
    assert "not the file" in room.ask("u-1", room.demo.FIX).finish()
    assert "not the file" in room.ask("u-3", room.demo.HINTS).finish()
    assert cart.read_text() == "x = 1\n"


def test_the_same_call_again_gives_the_same_answer(room):
    turn = room.ask("u-1", room.demo.FIX)
    turn.call()
    said = turn.said
    turn.call()
    assert turn.said == said


@pytest.mark.parametrize(
    "asked, script",
    [
        ("Fix the failing tests", "_fix"),
        ("The tests fail. Find the cause and fix it.", "_fix"),
        ("Which modules use average_price?", "_where"),
        ("Who calls average_price", "_where"),
        ("Add type hints to every function in shop/cart.py", "_hints"),
        ("please add type annotations", "_hints"),
        ("Which tests are failing?", "_other"),
        ("Hello", "_other"),
        ("prefix the names", "_other"),
    ],
)
def test_keywords(demo, asked, script):
    known = demo.Script()
    assert known._steps_for(asked) == getattr(known, script)


def test_another_message_names_the_three(room):
    said = room.ask("u-1", "Write a poem").finish()
    assert "not a language model" in said
    for message in (room.demo.FIX, room.demo.WHERE, room.demo.HINTS):
        assert message in said and message in Path("TRY.md").read_text()


def test_the_write_waits_for_the_next_edit_of_a_running_repair(room):
    script = room.script = room.demo.Script()  # with its real pauses
    fix, hints = room.ask("u-1", room.demo.FIX), room.ask("u-3", room.demo.HINTS)
    fix.step()
    fix.step()
    hints.step()
    hints.call()
    assert script.must_wait(hints.made)
    fix.step()  # the edit
    assert script.must_wait(hints.made)  # the script does not know yet that it worked
    fix.call()
    assert not script.must_wait(hints.made)

    script._edits -= 1
    script._edit_due = 0.0  # the turn was stopped long ago
    assert not script.must_wait(hints.made)


class TestServer:
    @pytest.fixture
    def server(self, demo):
        model = demo.DemoModel(pace=0)
        threading.Thread(target=model.server.serve_forever, daemon=True).start()
        yield model
        model.server.shutdown()
        model.server.server_close()

    def test_streams_a_whole_answer(self, server, demo):
        ledger = Ledger()
        ledger.add_request("u-1", "Anna", demo.FIX)
        messages = [{"role": "user", "content": ledger.block()}]
        body = json.dumps({"stream": True, "messages": messages}).encode()
        with urllib.request.urlopen(server.url + "/chat/completions", body) as reply:
            lines = reply.read().decode().split("\n\n")
        assert lines[-2:] == ["data: [DONE]", ""]
        events = [json.loads(line.removeprefix("data: ")) for line in lines[:-2]]
        said = "".join(e["choices"][0]["delta"].get("content", "") for e in events)
        assert said.startswith("Script for u-1, step 1.")
        assert json.loads(said.split("\n\n")[1])[0]["command"] == demo.RUN_TESTS

    def test_says_what_it_is_when_the_room_asks_for_its_abilities(self, server, demo):
        body = json.dumps({"messages": [{"role": "user", "content": "Hi"}]}).encode()
        with urllib.request.urlopen(server.url + "/chat/completions", body) as reply:
            message = json.load(reply)["choices"][0]["message"]["content"]
        assert "not a language model" in message


def test_the_room_learns_what_localhost_means(modules, monkeypatch, tmp_path):
    """The address that a person types in the room gets the same change as ``AGENT_CLI_BASE_URL``."""
    from agent_cli.providers.room_model import LOCALHOST_ENV, _address

    start = modules.start
    monkeypatch.setattr(start, "WORKSPACE", tmp_path)
    monkeypatch.setattr(start.os, "execvp", lambda name, line: None)
    monkeypatch.setattr(start, "models_of", lambda address, key: ["m"])
    monkeypatch.setenv(LOCALHOST_ENV, "")  # so that the test leaves nothing behind
    monkeypatch.delenv(LOCALHOST_ENV)
    for name in ("AGENT_CLI_PROVIDER", "AGENT_CLI_MODEL"):
        monkeypatch.setenv(name, "")
    typed = "http://localhost:8000/v1"
    monkeypatch.setenv("AGENT_CLI_BASE_URL", typed)
    start.main([])
    assert _address(typed) == start.seen_from_container(typed)
    assert start.HOST_NAME in _address(typed)


def test_without_an_address_the_message_leads_to_the_demo(modules, monkeypatch):
    monkeypatch.delenv("AGENT_CLI_BASE_URL", raising=False)
    monkeypatch.setenv("AGENT_CLI_LOCALHOST_AS", "")
    with pytest.raises(modules.start.CannotStart) as why:
        modules.start.main([])
    said = str(why.value)
    assert "start with --demo" in said and "add your model in the room" in said


def test_the_image_option(modules, monkeypatch, tmp_path, capsys):
    start, demo = modules.start, modules.demo
    began, became = [], []
    popen = subprocess.Popen

    def remember(line, **options):
        process = popen(line, **options)
        if str(start.DEMO_MODEL) in line:
            began.append(process)
        return process

    monkeypatch.setattr(start.subprocess, "Popen", remember)
    monkeypatch.setattr(start, "WORKSPACE", tmp_path)
    monkeypatch.setattr(start.os, "execvp", lambda name, line: became.append(line))
    monkeypatch.setenv("AGENT_CLI_BASE_URL", "http://real.example/v1")
    monkeypatch.setenv("AGENT_CLI_LOCALHOST_AS", "")
    try:
        start.main(["--demo", "--concurrency-contract", "serial", "--model", "real"])
        (line,) = became
        address = line[line.index("--base-url") + 1]
        with urllib.request.urlopen(address + "/models") as reply:
            assert start.models_of(address, "") == [demo.MODEL]
            assert json.load(reply)["data"][0]["id"] == demo.MODEL
    finally:
        for process in began:
            process.kill()
            process.wait()
            process.stdout.close()
    assert "--demo" not in line and "parallel" not in line
    assert line[-2:] == ["--dialect", "json_fc"]
    assert line[-4:-2] == ["--model", demo.MODEL]  # the last one counts
    assert line[line.index("--title") + 1] == demo.TITLE
    said = capsys.readouterr().out
    assert "No AI model is running" in said
    assert all(m in said for m in (demo.FIX, demo.WHERE, demo.HINTS))
