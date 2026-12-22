"""E3, second part — how much two simulated turns overlap under each gate, and what that saves. Needs no model server.

Each turn repeats: pause (the model's time, outside the gate), then write a file through the room's own ``write_file`` and its
gate. The turns write different files, or the same one as a control. ``--shares`` sets the part of a turn's working time that
goes to writing: the time of one ungated write, measured once at the start, sets the pause and nothing else. The share that
was really reached is reported (``share_measured``).

Every run does the same work twice under the same gate, in random order: the two turns together, and one after the other.

``effective_parallelism`` = (work of A + work of B) / elapsed time, from the run together; work is a turn's time minus its
waits at the gate. 1 is one after the other, 2 is full overlap. It is not a gain in time: ``write_file`` is mostly Python work
(it compares the old text with the new), the two turns are threads of one process, and such work does not run at once. A
write that is slowed down by the other turn's write counts as work.

``speedup`` = elapsed time one after the other / elapsed time together. That is the gain in time. It can be below 1.

A run is an error when its records do not show what it claims: turns that did not overlap, turns "one after the other" that
did, or two turns writing at once where the gate allows one.

The files are named by their whole path in a temporary folder, and a stopped script waits for its writers before it deletes
that folder: nothing is written where the script was started.

  python bench/multiuser/e3_overlap.py --quick --out /tmp/e3p-quick
  python bench/multiuser/e3_overlap.py --shares 75 --reps 20 --out /tmp/e3p     (the cell of the paper)
"""

from __future__ import annotations

import argparse
import os
import random
import shutil
import tempfile
import threading
import time
from pathlib import Path

from common import (
    NotAMeasurement,
    Results,
    Secrets,
    common_options,
    median,
    out_folder,
    print_summary,
    run_record,
    run_script,
    spread,
    usable,
)

GATES = ("off", "workspace", "conflict")
FILES = ("different", "same")
_LINE = "w:" + "ab" * 32 + "\n"


def payload(size_kib: int, turn: str, seq: int) -> str:
    return f"#T {turn} {seq}\n" + _LINE * max(1, size_kib * 1024 // len(_LINE))


def _elapsed(run: dict) -> float:
    turns = run["turns"]
    return max(t["end"] for t in turns) - min(t["begin"] for t in turns)


def measures(together: dict, in_turn: dict) -> dict:
    """From two runs of the same work; each has ``turns`` (``begin``, ``end``, ``waited``, ``wrote``, in s)."""
    turns, elapsed = together["turns"], _elapsed(together)
    work = sum(t["end"] - t["begin"] - t["waited"] for t in turns)
    return {
        "effective_parallelism": round(work / elapsed, 4),
        "speedup": round(_elapsed(in_turn) / elapsed, 4),
        "share_measured": round(sum(t["wrote"] for t in turns) / work, 4),
        "waited_s": round(sum(t["waited"] for t in turns), 4),
        "elapsed_together_s": round(elapsed, 4),
        "elapsed_in_turn_s": round(_elapsed(in_turn), 4),
        "most_writing_at_once": together["most_writing"],
    }


def prove(gate: str, files: str, together: dict, in_turn: dict) -> None:
    """The two runs are what they are called, and the gate held where it allows one writer."""
    a, b = together["turns"]
    if max(a["begin"], b["begin"]) >= min(a["end"], b["end"]):
        raise NotAMeasurement("the turns that ran together did not overlap")
    a, b = in_turn["turns"]
    if b["begin"] < a["end"] or in_turn["most_writing"] > 1:
        raise NotAMeasurement("the turns that ran one after the other overlapped")
    for run in (together, in_turn):
        if run["gate"] != gate:
            raise NotAMeasurement(f"asked for gate {gate}, but {run['gate']} was set")
    one_writer = gate == "workspace" or (gate == "conflict" and files == "same")
    if one_writer and together["most_writing"] > 1:
        raise NotAMeasurement(f"two turns were writing at once under gate {gate}")


def _write(tool, path: str, content: str) -> None:
    result = tool._run({"path": path, "content": content})
    if not result.success:
        raise NotAMeasurement(f"a write failed: {result.error[:200]}")


def under_gate(gate: str, work):
    """``work(folder)`` with the gate set, in a new folder."""
    from agent_cli.tools import effect_lock

    folder, before = Path(tempfile.mkdtemp(prefix="multiuser-e3p-")), os.getcwd()
    os.chdir(folder)  # write_file takes the working directory for the workspace
    try:
        effect_lock.set_scope(gate)
        return work(folder)
    finally:
        effect_lock.reset()
        os.chdir(before)
        shutil.rmtree(folder, ignore_errors=True)


def one_write_ms(size_kib: int, samples: int = 8) -> float:
    """Median time of one ungated overwrite with nobody else writing."""
    from agent_cli.tools.write_file import WriteFileTool

    def work(folder: Path) -> float:
        tool, times = WriteFileTool(), []
        for seq in range(samples + 1):
            began = time.monotonic()
            _write(tool, str(folder / "alone.txt"), payload(size_kib, "alone", seq))
            times.append((time.monotonic() - began) * 1000)
        return median(times[1:])  # the first one creates the file

    return under_gate("off", work)


def one_run(
    gate: str,
    files: str,
    pause_ms: float,
    rounds: int,
    size_kib: int,
    *,
    together: bool,
) -> dict:
    """Two turns of ``rounds`` writes each, started together or one after the other. However it ends, no turn is still
    writing when it returns."""
    from agent_cli.tools import effect_lock
    from agent_cli.tools.write_file import WriteFileTool

    def work(folder: Path) -> dict:
        tool, count = WriteFileTool(), threading.Lock()
        stop, at_work = threading.Event(), []
        start = threading.Barrier(2 if together else 1)
        turns: list[dict] = [{}, {}]
        writing, most, failed = 0, 0, []

        def turn(i: int) -> None:
            ended = threading.Event()
            with count:
                if stop.is_set():
                    return
                at_work.append(ended)
            try:
                write(i)
            except Exception as e:
                failed.append(e)
            finally:
                ended.set()

        def write(i: int) -> None:
            nonlocal writing, most
            path = str(folder / ("shared.txt" if files == "same" else f"turn{i}.txt"))
            waited = wrote = 0.0
            start.wait()
            began = time.monotonic()
            for seq in range(rounds):
                time.sleep(pause_ms / 1000)
                if stop.is_set():
                    return
                content = payload(size_kib, f"w{i}", seq)
                intent = tool.effect_intent({"path": path, "content": content})
                asked = time.monotonic()
                with effect_lock.hold(intent, tool="write_file", owner=f"w{i}"):
                    entered = time.monotonic()
                    with count:
                        writing += 1
                        most = max(most, writing)
                    try:
                        _write(tool, path, content)
                    finally:
                        with count:
                            writing -= 1
                    wrote += time.monotonic() - entered
                waited += entered - asked
            end = time.monotonic()
            turns[i] = {"begin": began, "end": end, "waited": waited, "wrote": wrote}

        threads = [threading.Thread(target=turn, args=(i,)) for i in (0, 1)]
        try:
            for t in threads:
                t.start()
                if not together:
                    t.join()
            for t in threads:
                t.join()
        finally:  # Ctrl+C or SIGTERM arrives in the lines above
            with count:
                stop.set()  # from here on no turn begins to write
            start.abort()
            for ended in at_work:
                ended.wait()  # not join(): after an interrupted one the next returns at once (Python 3.12)
        if failed:
            raise failed[0]
        return {"turns": turns, "most_writing": most, "gate": effect_lock.get_scope()}

    return under_gate(gate, work)


def both_ways(together_first: bool, gate: str, files: str, *work) -> dict:
    """The same work together and one after the other; the measures of the pair."""
    runs = {
        together: one_run(gate, files, *work, together=together)
        for together in (together_first, not together_first)
    }
    prove(gate, files, runs[True], runs[False])
    return measures(runs[True], runs[False])


def summarize(rows: list[dict], options: dict) -> dict:
    good, errors = usable(rows)
    cells = []
    for share in sorted(set(options["shares"])):
        for files in FILES:
            for gate in GATES:
                cell = {"share_target": share, "files": files, "gate": gate}
                mine = [r for r in good if cell.items() <= r.items()]
                keys = (
                    "effective_parallelism",
                    "speedup",
                    "share_measured",
                    "elapsed_together_s",
                    "elapsed_in_turn_s",
                )
                cells.append({**cell, **{k: spread(r[k] for r in mine) for k in keys}})
    return {"experiment": "E3-overlap", "cells": cells, "errors": errors}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common_options(parser)
    parser.add_argument("--shares", type=int, nargs="+", default=[25, 50, 75, 90])
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--rounds", type=int, default=40)
    parser.add_argument("--size-kib", type=int, default=1024)
    parser.add_argument("--seed", type=int, default=20261222)
    args = parser.parse_args(argv)
    if args.summarize:
        return print_summary(args.summarize, summarize)
    if args.quick:
        args.shares, args.reps, args.rounds, args.size_kib = [50, 90], 1, 10, 256
    if not all(0 < s < 100 for s in args.shares):
        parser.error("--shares are percentages between 1 and 99")
    out = out_folder(args, parser)
    cells = [(s, f, g) for s in args.shares for f in FILES for g in GATES]
    write_ms = one_write_ms(args.size_kib)
    record = run_record(
        "E3-overlap", args, planned_runs=args.reps * len(cells), one_write_ms=write_ms
    )
    results = Results(out, record, Secrets())
    order = random.Random(args.seed)
    for rep in range(1, args.reps + 1):
        order.shuffle(cells)
        for share, files, gate in cells:
            pause = write_ms * (100 / share - 1)
            first = order.random() < 0.5
            row = {"rep": rep, "gate": gate, "files": files, "share_target": share}
            row.update(pause_ms=round(pause, 3), together_first=first)
            try:
                row.update(
                    both_ways(first, gate, files, pause, args.rounds, args.size_kib)
                )
            except NotAMeasurement as e:
                row["error"] = str(e)
            results.add(row)
    return results.finish(summarize)


if __name__ == "__main__":
    run_script(main)
