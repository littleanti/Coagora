"""A model server without a model, for ``docker run ... <image> --demo``.

It speaks the OpenAI-compatible API and answers three messages about the sample project from a script. The tool calls are
real: the room runs them, and every next step depends on what they returned. Any other message gets a short answer that
says that this is a script. The HTTP part follows ``bench/multiuser/mock_model.py``.

One request of a person (``u-N``) is one generator: it yields its next ``Call`` and gets back what the tools returned. The
room sends the whole conversation with every call and lists the open requests of the turn under ``## Open Items``.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple

MODEL = "scripted-demo-no-ai"
TITLE = "Coagora demo"
FIX = "Fix the failing tests"
WHERE = "Which modules use average_price?"
HINTS = "Add type hints to every function in shop/cart.py"

CART, REPORT, TESTS = "shop/cart.py", "shop/report.py", "tests/test_shop.py"
RUN_TESTS = "python -m pytest -q"
SEARCH = "grep -rnw average_price --include='*.py' ."
NOTE = "\n\n(Scripted demo: no AI wrote this answer.)"

CHUNK_S = 0.05
#: The longest time from one step of the fix to its next edit, with a joined question answered in between. After that its
#: turn was stopped.
EDIT_WITHIN_S = 45.0

_ITEM = re.compile(r'^\s*\[(u-\d+)\][^"\n]*"(.*)"\s*$', re.MULTILINE)
_LINE = re.compile(r"^(\d+#[A-Z]{2}):(.*)$", re.MULTILINE)
_HIT = re.compile(r"^(?:Observation: )?\./([^:\n]+):(\d+):(.*)$", re.MULTILINE)


class Repair(NamedTuple):
    old: str
    new: list[str]
    seconds: float
    why: str
    did: str


REPAIRS = (
    Repair(
        "    return total(items) / len(items)",
        [
            "    count = sum(item.count for item in items)",
            "    return total(items) / count",
        ],
        10,
        "The cart in the test has 2 lines but 5 pieces: 4 pens and 1 book. `average_price` divides by "
        "`len(items)`, the number of lines, so it returns 900 and not 360. It must divide by the number of pieces.",
        "It divided by the number of lines in the cart. Now it divides by the number of pieces.",
    ),
    Repair(
        "    return total(items) / count",
        ["    return total(items) / count if count else 0"],
        14,
        "The report of an empty cart still fails. `report` calls `average_price` for every cart, also for one "
        "without items. Such a cart has no pieces, so the count is 0 and the division fails. The total of an empty "
        "cart is 0, and the average price can be 0 too. I change only this line, so `report` stays as it is.",
        "It failed for an empty cart. Now the average price of an empty cart is 0.",
    ),
)
TYPED = {
    "def total(items):": "def total(items: list[Item]) -> int:",
    "def average_price(items):": "def average_price(items: list[Item]) -> float:",
    "def discounted(items, percent):": "def discounted(items: list[Item], percent: int) -> int:",
}


class Call(NamedTuple):
    """One answer of the "model": it streams for ``seconds``, says ``say``, and calls ``tools``."""

    seconds: float
    say: str
    tools: list[dict]
    #: Do not end before the fix has made another edit after this many. See ``Script.must_wait``.
    after_edits: int | None = None


Steps = Generator[Call, str, None]


def _shell(command: str) -> dict:
    return {"action": "shell", "command": command}


def _read(path: str) -> dict:
    return {"action": "read_file", "path": path}


def _text(message: dict) -> str:
    content = message.get("content") or ""
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))


def _results(seen: str) -> tuple[int, int]:
    """``(passed, failed)`` of a test run."""
    passed, failed = (
        re.search(rf"(\d+) {word}", seen) for word in ("passed", "failed")
    )
    return int(passed[1]) if passed else 0, int(failed[1]) if failed else 0


def _all_pass(seen: str) -> bool:
    passed, failed = _results(seen)
    return passed > 0 and failed == 0 and "error" not in seen.lower()


class Script:
    """Which call comes next. ``pace`` shortens every wait (for tests)."""

    def __init__(self, pace: float = 1.0) -> None:
        self.pace = pace
        #: request → its generator, its last call, that call as it was sent, and the number of the call
        self._runs: dict[str, tuple[Steps, Call, str, int]] = {}
        self._edits = 0
        self._edit_due = 0.0

    # ── from the conversation to the next call ──────────────────

    def answer(self, messages: list[dict]) -> tuple[Call, str]:
        """The next call for the first open request, and its text."""
        _, _, tail = _text(messages[-1]).rpartition("## Open Items")
        items = _ITEM.findall(tail)
        if not items:  # the room asks what the model can do, or has nothing open
            call = next(self._other(""))
            return call, json.dumps(call.tools)
        # a short question first: its answer need not wait for the rest of the turn that it joined
        request, asked = next(
            (item for item in items if self._steps_for(item[1]) == self._where),
            items[0],
        )
        if request not in self._runs:
            steps = self._steps_for(asked)(request)
            return self._sent(request, steps, next(steps), 1)
        steps, call, said, number = self._runs[request]
        seen = self._result_of(messages, said)
        if seen is None:  # the room asks for the same call once more
            return call, said
        try:
            return self._sent(request, steps, steps.send(seen), number + 1)
        except StopIteration:
            return call, said

    def _sent(
        self, request: str, steps: Steps, call: Call, number: int
    ) -> tuple[Call, str]:
        said = json.dumps(call.tools)
        if call.say:
            said = f"Script for {request}, step {number}. {call.say}\n\n{said}"
        self._runs[request] = (steps, call, said, number)
        return call, said

    @staticmethod
    def _result_of(messages: list[dict], said: str) -> str | None:
        """What the tools of the call ``said`` returned: the message after it. None if the call is not there."""
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "assistant" and _text(messages[i]) == said:
                after = _text(messages[i + 1]) if i + 1 < len(messages) else ""
                return after.partition("\n── end of message")[0]
        return None

    def _steps_for(self, asked: str):
        text = asked.lower()
        if re.search(r"type.?hint|annotat", text):
            return self._hints
        if re.search(r"\b(which|where|who)\b", text) and re.search(
            r"average_price|\b(use|call)", text
        ):
            return self._where
        if re.search(r"\b(fix|repair)\b", text):
            return self._fix
        return self._other

    def must_wait(self, call: Call) -> bool:
        """True while the write of the type hints must wait for the next edit of the fix, so that the two meet at the
        file. Nothing to wait for if no fix runs."""
        return call.after_edits == self._edits and time.monotonic() < self._edit_due

    # ── the scripts ─────────────────────────────────────────────

    def _done(self, request: str, result: str, seconds: float = 5) -> Call:
        op = {"action": "complete", "result": result + NOTE}
        if request:
            op["answers"] = [request]
        return Call(seconds, "", [op])

    def _expect_edit(self) -> None:
        self._edit_due = time.monotonic() + EDIT_WITHIN_S * self.pace

    def _fix(self, request: str) -> Steps:
        repaired: list[Repair] = []
        refused = False
        self._expect_edit()
        seen = yield Call(4, "I run the tests to see what fails.", [_shell(RUN_TESTS)])
        for _ in range(6):
            if _all_pass(seen):
                break
            other = REPORT if repaired else TESTS
            seen = yield Call(
                6,
                f"Not all tests pass. I read {CART} and {other}.",
                [_read(CART), _read(other)],
            )
            at = {line: ref for ref, line in _LINE.findall(seen)}
            repair = next((r for r in REPAIRS if r.old in at), None)
            if repair is None:
                self._edit_due = 0.0
                yield self._done(
                    request,
                    f"The tests do not pass, but {CART} is not the file that this script can repair. Start the demo "
                    "again without your own folder to get a new copy of the sample.",
                )
                return
            edit = {"action": "edit_file", "path": CART, "op": "replace"}
            seen = yield Call(
                repair.seconds,
                repair.why,
                [{**edit, "pos": at[repair.old], "lines": repair.new}],
            )
            refused = "Edit complete" not in seen
            say = "I run the tests again."
            if refused:
                say = f"The tool refused my edit: {CART} has changed. {say}"
            else:
                repaired.append(repair)
                self._edits += 1
                self._expect_edit()
            if repair is REPAIRS[-1]:
                self._edit_due = 0.0
            seen = yield Call(4, say, [_shell(RUN_TESTS)])
        self._edit_due = 0.0
        passed, failed = _results(seen)
        if not _all_pass(seen):
            result = (
                f"I could not repair the sample: {passed} tests pass, {failed} fail."
            )
        elif repaired:
            changes = "\n".join(f"- {r.did}" for r in repaired)
            result = f"All {passed} tests pass. I changed `average_price` in `{CART}`:\n\n{changes}"
        elif refused:
            result = (
                f"All {passed} tests pass. Another turn made the repair while I worked."
            )
        else:
            result = (
                f"There is nothing to fix: the sample is already repaired, and all {passed} tests pass. Start the "
                "demo again to get a new copy of the sample."
            )
        yield self._done(request, result, 6)

    def _where(self, request: str) -> Steps:
        seen = yield Call(
            4,
            "I search all Python files for the name `average_price`.",
            [_shell(SEARCH)],
        )
        uses: dict[str, list[str]] = {}
        defined = ""
        for path, line, text in _HIT.findall(seen):
            if text.startswith("def average_price"):
                defined = f"`{path}` defines it (line {line})."
            else:
                uses.setdefault(path, []).append(line)
        if not uses:
            yield self._done(request, "My search found no module that uses it.")
            return
        found = "\n".join(
            f"- `{path}`: line{'s' * (len(lines) > 1)} {' and '.join(lines)}"
            for path, lines in sorted(uses.items())
        )
        yield self._done(
            request,
            f"{len(uses)} modules use `average_price`:\n\n{found}\n\n{defined}",
            6,
        )

    def _hints(self, request: str) -> Steps:
        seen = yield Call(3, f"I read {CART}.", [_read(CART)])
        before, refused = self._edits, 0
        say = "I add type hints to the three functions and write the whole file again."
        while True:
            lines = [line for _, line in _LINE.findall(seen)]
            typed = [TYPED.get(line, line) for line in lines]
            if typed == lines or refused == 5:
                known = set(TYPED.values()) <= set(lines)
                yield self._done(
                    request,
                    f"There is nothing to do: the functions in `{CART}` already have type hints."
                    if known
                    else f"I could not add type hints: `{CART}` is not the file that this script knows.",
                )
                return
            write = {"action": "write_file", "path": CART, "content": "\n".join(typed)}
            seen = yield Call(6 if refused else 8, say, [write], before)
            if "File saved" in seen:
                break
            before = None
            refused += 1
            say = (
                "The tool refused my write: another turn has changed the file since I read it, and my version would "
                "erase that change. I add the type hints to the new version."
            )
        seen = yield Call(4, "I run the tests.", [_shell(RUN_TESTS)])
        passed, failed = _results(seen)
        result = f"The three functions in `{CART}` have type hints. "
        result += f"Tests: {passed} passed, {failed} failed."
        if failed:
            result += " Type hints do not change what the code does, so they neither cause nor repair a failure."
        if refused:
            result += (
                "\n\nThe tool refused my first write, because another turn had changed the file after I read it. I added "
                "the type hints to the new version, so the file has both changes."
            )
        yield self._done(request, result)

    def _other(self, request: str) -> Steps:
        yield self._done(
            request,
            "This is a demo with a script, not a language model, so I cannot answer that. Send one of these messages:"
            f"\n\n- `{FIX}`\n- `{WHERE}`\n- `{HINTS}`\n\nFor real answers, add a model: click the model's name at "
            "the top of the page and fill in the form.",
            1,
        )


class DemoModel:
    """The HTTP server; ``url`` is its base URL."""

    def __init__(self, pace: float = 1.0) -> None:
        self.script = Script(pace)
        model = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                entry = {"id": MODEL, "object": "model", "max_model_len": 1_000_000}
                self.send_json({"object": "list", "data": [entry]})

            def do_POST(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                try:
                    model._answer(self, json.loads(self.rfile.read(size)))
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True  # a person stopped the turn

            def send_json(self, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def _answer(self, http, body: dict) -> None:
        messages = body["messages"]
        call, said = self.script.answer(messages)
        usage = {
            "prompt_tokens": sum(len(_text(m)) for m in messages) // 4,
            "completion_tokens": len(said) // 4,
        }
        if not body.get("stream"):
            message = {"role": "assistant", "content": said}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            http.send_json({"choices": [choice], "usage": usage})
            return
        http.send_response(200)
        http.send_header("Content-Type", "text/event-stream")
        # as real servers do: without it the client reads fixed-size blocks and sees the first tokens late
        http.send_header("Transfer-Encoding", "chunked")
        http.end_headers()
        pieces = max(1, round(call.seconds * self.script.pace / CHUNK_S))
        start = time.monotonic()
        for i in range(pieces):
            time.sleep(max(0.0, start + (i + 1) * CHUNK_S - time.monotonic()))
            while i == pieces - 1 and self.script.must_wait(call):
                time.sleep(CHUNK_S)
            piece = said[i * len(said) // pieces : (i + 1) * len(said) // pieces]
            self._event(http, {"index": 0, "delta": {"content": piece}})
        self._event(http, {"index": 0, "delta": {}, "finish_reason": "stop"}, usage)
        self._chunk(http, b"data: [DONE]\n\n")
        http.wfile.write(b"0\r\n\r\n")

    def _event(self, http, choice: dict, usage: dict | None = None) -> None:
        body = {"choices": [choice], **({"usage": usage} if usage else {})}
        self._chunk(http, b"data: " + json.dumps(body).encode() + b"\n\n")

    @staticmethod
    def _chunk(http, data: bytes) -> None:
        http.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        http.wfile.flush()


if __name__ == "__main__":
    demo = DemoModel()
    print(demo.url, flush=True)
    demo.server.serve_forever()
