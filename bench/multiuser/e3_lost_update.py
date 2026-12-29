"""E3, third part — two turns read one version of a file, then each writes the whole file: is a change lost? Needs no model
server.

Each run is a new Parallel room with a scripted model. A and B each ask for one line of their own in the same file. Each
turn calls ``read_file``; when both have the content, the model pauses, and then both turns call ``write_file`` with what
they read plus their own line. A turn whose write is refused does what the refusal asks: it writes again, from the content
in the refusal. A turn tells its person that the line is saved when the tool said so, and not otherwise.

A run is counted when one of the two lines is missing from the file at the end, when a write was refused, and when a line
is missing although both turns said "saved".

What this does not show. The schedule forces the worst case: both turns always hold the same old version when they write.
How often that happens in a real room is not measured. The check that refuses a write over a changed file comes with the
gate: ``--lock-scope off`` has neither, the other two have both. So this compares "neither" with "both" and says nothing
about the gate alone or the check alone. The scripted model always follows the refusal; a real one may not.

A run is an error when the room's own records do not show the schedule: each turn's read returned the file as it was at the
start, both reads are recorded before the first write, and each turn's first write was that content plus its own line.

  python bench/multiuser/e3_lost_update.py --quick --out /tmp/e3c-quick
  python bench/multiuser/e3_lost_update.py --out /tmp/e3c
"""

from __future__ import annotations

import argparse
import json
import random
import re
import threading
import time
from itertools import pairwise

from common import (
    NotAMeasurement,
    Results,
    Secrets,
    common_options,
    out_folder,
    print_summary,
    run_record,
    run_script,
    usable,
)
from mock_model import ENTRY, MODEL, MockModel, text_of
from room import Room, mock_env, prove, room_facts, steps

SCOPES = ("off", "workspace", "conflict")
PEOPLE = ("A", "B")
TARGET = "shared.txt"
START = "first line\nsecond line\nthird line\n"
SAVED, NOT_SAVED = "The line is saved.", "The line is not saved."
#: how long a turn waits for the other one's read; a run in which that was not enough fails its proof
READ_LIMIT_S = 30

_ASKED = re.compile(r"\[\[add (line-of-\w+)\]\]")
_SHOWN = re.compile(r"^\d+#\w+:(.*)$", re.MULTILINE)


def line_of(person: str) -> str:
    return f"line-of-{person}"


def request_of(person: str) -> str:
    return f"[[add {line_of(person)}]] at the end of {TARGET}"


def shown_content(observation: str) -> str:
    """The file's text from the numbered lines a tool result shows."""
    return "\n".join(_SHOWN.findall(observation))


class TwoEditors(MockModel):
    """The scripted model of both turns. It knows a turn by the line it was asked for.

    The turns share one conversation, so the last message may be the other turn's result. A turn finds its own write by
    its own line; the message after it is that write's result."""

    def __init__(self, pause_s: float) -> None:
        super().__init__()
        self._pause_s = pause_s
        self._begun: set[str] = set()
        self._have_read: set[str] = set()
        self._both_have_read = threading.Event()

    def reply(self, messages: list[dict], ids: list[str], words: str) -> str:
        line = _ASKED.findall(text_of(messages[-1]).rpartition("## Open Items")[2])[0]
        with self._lock:
            first_call = line not in self._begun
            self._begun.add(line)
        if first_call:
            return json.dumps({"action": "read_file", "path": TARGET})
        result = self._result_of_own_write(messages, line)
        if result is None:
            content = self._what_was_read(messages, line)
        elif "write_file rejected" in result:
            content = shown_content(result)
        else:
            said = SAVED if "File saved" in result else NOT_SAVED
            return json.dumps({"action": "complete", "result": said, "answers": ids})
        whole = {"path": TARGET, "content": f"{content}{line}\n"}
        return json.dumps({"action": "write_file", **whole})

    def _what_was_read(self, messages: list[dict], line: str) -> str:
        """Returns once both turns have read the file and the pause is over."""
        with self._lock:
            self._have_read.add(line)
            if len(self._have_read) == len(PEOPLE):
                self._both_have_read.set()
        self._both_have_read.wait(READ_LIMIT_S)
        time.sleep(self._pause_s)
        reads = [t for t in map(text_of, messages) if t.startswith("[read_file]")]
        return shown_content(reads[-1])

    @staticmethod
    def _result_of_own_write(messages: list[dict], line: str) -> str | None:
        for i in range(len(messages) - 2, -1, -1):
            if messages[i]["role"] != "assistant":
                continue
            for call in json.loads(text_of(messages[i])):
                if call.get("content", "").endswith(f"\n{line}\n"):
                    return text_of(messages[i + 1])
        return None


# ── what the room's records say ─────────────────────────────────


def _calls(history: list[dict], turn: str) -> list[dict]:
    """The turn's tool calls in order: ``at`` (its place in the history), ``tool``, ``content`` (what a write sent),
    ``ok`` and ``result``. A call and its result are recorded together, after the tool ran."""
    mine = [(i, r) for i, r in enumerate(history) if r.get("origin_turn") == turn]
    calls = []
    for (_, call), (at, result) in pairwise(mine):
        if call["role"] == "assistant" and result.get("tool"):
            (op,) = call["ops"]
            calls.append(
                {
                    "at": at,
                    "tool": op["action"],
                    "content": op["action_input"].get("content"),
                    "ok": result["success"],
                    "result": result["content"],
                }
            )
    return calls


def prove_schedule(calls: dict[str, list[dict]]) -> None:
    """Both turns held the file's first version when they wrote. A read that returned it came before every write that
    reached the file, because each of those adds a line."""
    for person, mine in calls.items():
        if [c["tool"] for c in mine[:2]] != ["read_file", "write_file"]:
            raise NotAMeasurement(f"{person}'s turn did not read and then write")
        read, write = mine[:2]
        if not read["ok"] or shown_content(read["result"]) != START:
            raise NotAMeasurement(f"{person} did not read the file as it was at first")
        if write["content"] != START + line_of(person) + "\n":
            raise NotAMeasurement(
                f"{person}'s first write was not its read plus a line"
            )
    if max(c[0]["at"] for c in calls.values()) > min(
        c[1]["at"] for c in calls.values()
    ):
        raise NotAMeasurement("a turn wrote before both had read")


def refusals(calls: list[dict], person: str) -> int:
    """How many of the turn's writes were refused; each was followed by a write from the content the refusal showed."""
    refused = 0
    for i, call in enumerate(calls[1:], 1):
        if call["ok"]:
            continue
        if "write_file rejected" not in call["result"]:
            raise NotAMeasurement(f"{person}'s write failed: {call['result'][:200]}")
        again = calls[i + 1]["content"] if i + 1 < len(calls) else None
        if again != shown_content(call["result"]) + line_of(person) + "\n":
            raise NotAMeasurement(f"{person} did not write again from the refusal")
        refused += 1
    return refused


def outcome(rows: list[dict], history: list[dict], final: str) -> dict:
    """One run's result from the room's records and the file at the end."""
    turns = {p: steps(rows, p)["turn"] for p in PEOPLE}
    calls = {p: _calls(history, t) for p, t in turns.items()}
    prove_schedule(calls)
    refused = {p: refusals(calls[p], p) for p in PEOPLE}
    counted = {
        p: sum(r["event"] == "stale_write" and r["owner"] == t for r in rows)
        for p, t in turns.items()
    }
    if counted != refused:
        raise NotAMeasurement(f"refusals: {refused} in the turns, {counted} recorded")
    added = final.removeprefix(START).splitlines()
    if not final.startswith(START) or not set(added) <= {line_of(p) for p in PEOPLE}:
        raise NotAMeasurement("the file holds something other than its lines")
    answers = {
        r["origin_turn"]: r["ops"][0]["action_input"]["result"]
        for r in history
        if r.get("kind") == "final"
    }
    return {
        "missing": [p for p in PEOPLE if line_of(p) not in added],
        "refused": [p for p in PEOPLE if refused[p]],
        "said_saved": [p for p in PEOPLE if answers.get(turns[p]) == SAVED],
    }


def one_run(scope: str, args) -> dict:
    with TwoEditors(args.pause) as model:
        options = {"dialect": "json_fc", "room_args": ["--lock-scope", scope]}
        with Room("parallel", mock_env(model.url), ENTRY, **options) as room:
            target = room.work / TARGET
            target.write_text(START, "utf-8", newline="\n")
            for person in PEOPLE:
                if room.say(person, request_of(person)) != 200:
                    raise NotAMeasurement(f"{person}'s message was not accepted")
            for person in PEOPLE:
                room.wait_phase(person, "complete", args.timeout)
            room.stop()
            rows, history = room.rows(), room.history()
            final = target.read_text("utf-8")
    prove(rows, "parallel", list(PEOPLE), ENTRY, lock_scope=scope)
    return {"room": room_facts(rows), **outcome(rows, history, final)}


def summarize(rows: list[dict], options: dict) -> dict:
    good, errors = usable(rows)
    scopes = {}
    for scope in SCOPES:
        mine = [r for r in good if r["lock_scope"] == scope]
        scopes[scope] = {
            "runs": len(mine),
            "runs_with_a_missing_line": sum(bool(r["missing"]) for r in mine),
            "runs_with_a_refusal": sum(bool(r["refused"]) for r in mine),
            "runs_with_a_missing_line_and_both_said_saved": sum(
                bool(r["missing"]) and len(r["said_saved"]) == len(PEOPLE) for r in mine
            ),
        }
    return {
        "experiment": "E3-lost-update",
        "note": "the schedule forces the worst case; the check for a changed file comes with the gate, so the two are "
        "not separated",
        "lock_scopes": scopes,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common_options(parser)
    parser.add_argument("--reps", type=int, default=30)
    parser.add_argument(
        "--pause", type=float, default=0.3, help="from both reads to the writes, in s"
    )
    parser.add_argument("--timeout", type=float, default=60.0, help="per answer, in s")
    parser.add_argument("--seed", type=int, default=20261222)
    args = parser.parse_args(argv)
    if args.summarize:
        return print_summary(args.summarize, summarize)
    if args.quick:
        args.reps = 3
    planned = args.reps * len(SCOPES)
    record = run_record(
        "E3-lost-update", args, planned_runs=planned, model=MODEL, model_entry=ENTRY
    )
    results = Results(out_folder(args, parser), record, Secrets())
    order = random.Random(args.seed)
    for rep in range(1, args.reps + 1):
        scopes = list(SCOPES)
        order.shuffle(scopes)
        for scope in scopes:
            row = {"rep": rep, "lock_scope": scope}
            try:
                row.update(one_run(scope, args))
            except NotAMeasurement as e:
                row["error"] = str(e)
            results.add(row)
    return results.finish(summarize)


if __name__ == "__main__":
    run_script(main)
