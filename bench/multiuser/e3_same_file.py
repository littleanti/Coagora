"""E3, first part — two writers overwrite one file while a reader outside the gate polls it. Needs no model server.

The writers call the room's own ``write_file`` through its gate (``--lock-scope``): ``off``, ``workspace`` (one lock for the
whole folder) and ``conflict``. No model is involved, so the writers meet at the file as often as they can. Each run is a
new process, and a run counts once however many times something went wrong in it.

A run is counted for overlapping writes when both writers were inside ``write_file`` at once, and for the reader when it saw
content from both writers, a wrong checksum, or an empty or partial file. The second count shows the gate AND the
replacement of the file in one operation, which the tool does whenever the gate is on; it says nothing about the gate alone.
A gated run in which no writer ever had to wait is an error: it proves nothing.

  python bench/multiuser/e3_same_file.py --quick --out /tmp/e3a-quick
  python bench/multiuser/e3_same_file.py --out /tmp/e3a
"""

from __future__ import annotations

import argparse
import hashlib
import multiprocessing
import os
import random
import re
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
    usable,
)

GATES = ("off", "workspace", "conflict")
TARGET = "shared.txt"
_HEAD = re.compile(r"^#HEADER (\S+) \d+$", re.MULTILINE)
_FOOT = re.compile(r"^#FOOTER ([0-9a-f]{64})$", re.MULTILINE)
_BODY = re.compile(r"^(w\d+):\d+:", re.MULTILINE)


def payload(writer: str, seq: int, size_kib: int) -> str:
    line = f"{writer}:{seq}:{'ab' * 32}\n"
    body = line * max(1, size_kib * 1024 // len(line))
    digest = hashlib.sha256(body.encode()).hexdigest()
    return f"#HEADER {writer} {seq}\n{body}#FOOTER {digest}\n"


def classify(text: str) -> str:
    """``intact`` · ``mixed`` (two writers, or two copies) · ``broken`` (checksum) · ``partial`` (an end is missing) ·
    ``empty``."""
    if not text:
        return "empty"
    heads, feet = list(_HEAD.finditer(text)), list(_FOOT.finditer(text))
    writers = {m.group(1) for m in heads} | {m.group(1) for m in _BODY.finditer(text)}
    if len(writers) > 1 or len(heads) > 1 or len(feet) > 1:
        return "mixed"
    if not heads or not feet:
        return "partial"
    body = text[heads[0].end() + 1 : feet[0].start()]
    if hashlib.sha256(body.encode()).hexdigest() != feet[0].group(1):
        return "broken"
    return "intact"


def reader_was_misled(seen: dict[str, int]) -> bool:
    """Did any read return anything but one writer's whole content: mixed, broken, empty or partial."""
    return sum(seen.values()) > seen["intact"]


def one_run(gate: str, writes: int, size_kib: int, poll_ms: float) -> dict:
    """In this process, in a new folder. The writers' bodies differ in length, so a leftover tail shows."""
    from agent_cli.tools import effect_lock
    from agent_cli.tools.write_file import WriteFileTool

    folder = Path(tempfile.mkdtemp(prefix="multiuser-e3-"))
    target = folder / TARGET  # by its whole path: a stopped run writes nowhere else
    before = os.getcwd()
    os.chdir(folder)  # write_file takes the working directory for the workspace
    tool, seen = (
        WriteFileTool(),
        dict.fromkeys(("intact", "mixed", "broken", "partial", "empty"), 0),
    )
    inside, most, waited, failures = 0, 0, 0, []
    count, done, start = threading.Lock(), threading.Event(), threading.Barrier(3)

    def write(index: int) -> None:
        nonlocal inside, most, waited
        size = size_kib if index == 0 else max(1, size_kib // 2)
        start.wait()
        for seq in range(writes):
            args = {"path": str(target), "content": payload(f"w{index}", seq, size)}
            asked = time.monotonic()
            with effect_lock.hold(
                tool.effect_intent(args), tool="write_file", owner=f"w{index}"
            ):
                with count:
                    waited += time.monotonic() - asked > 0.001
                    inside += 1
                    most = max(most, inside)
                try:
                    result = tool._run(args)
                finally:
                    with count:
                        inside -= 1
            if not result.success:
                failures.append(result.error)

    def read() -> None:
        start.wait()
        while not done.is_set():
            try:
                text = target.read_text("utf-8", errors="replace")
            except OSError:
                continue  # not created yet
            seen[classify(text)] += 1
            time.sleep(poll_ms / 1000)

    try:
        effect_lock.set_scope(gate)
        reader = threading.Thread(target=read, daemon=True)
        writers = [threading.Thread(target=write, args=(i,)) for i in (0, 1)]
        began = time.monotonic()
        for t in (reader, *writers):
            t.start()
        for t in writers:
            t.join()
        elapsed = time.monotonic() - began
        done.set()
        reader.join(5)
        final = classify(target.read_text("utf-8", errors="replace"))
    finally:
        done.set()
        effect_lock.reset()
        os.chdir(before)
        shutil.rmtree(folder, ignore_errors=True)
    if failures:
        raise NotAMeasurement(f"{len(failures)} writes failed: {failures[0][:200]}")
    if not sum(seen.values()):
        raise NotAMeasurement("the reader never saw the file")
    if gate != "off" and not waited:
        raise NotAMeasurement("the writers never met at the gate")
    return {
        "writes_overlapped": most > 1,
        "reader_saw_mixed_empty_or_partial": reader_was_misled(seen),
        "reads": seen,
        "waits_at_gate": waited,
        "final_file": final,
        "elapsed_s": round(elapsed, 3),
    }


def _child(pipe, folder: str, *run) -> None:
    tempfile.tempdir = folder  # the parent deletes it, however this process ends
    try:
        pipe.send(one_run(*run))
    except NotAMeasurement as e:
        pipe.send({"error": str(e)})
    finally:
        pipe.close()


def in_new_process(limit_s: float, *run) -> dict:
    context = multiprocessing.get_context("spawn")
    ours, theirs = context.Pipe(duplex=False)
    with tempfile.TemporaryDirectory(prefix="multiuser-e3-") as folder:
        process = context.Process(target=_child, args=(theirs, folder, *run))
        process.start()
        theirs.close()
        try:
            return ours.recv() if ours.poll(limit_s) else {"error": "timed out"}
        except EOFError:
            return {"error": "the run's process died"}
        finally:
            process.terminate()
            process.join()


def summarize(rows: list[dict], options: dict) -> dict:
    good, errors = usable(rows)
    gates = {}
    for gate in GATES:
        mine = [r for r in good if r["gate"] == gate]
        gates[gate] = {
            "runs": len(mine),
            "runs_with_overlapping_writes": sum(r["writes_overlapped"] for r in mine),
            "runs_where_reader_saw_mixed_empty_or_partial": sum(
                r["reader_saw_mixed_empty_or_partial"] for r in mine
            ),
            "runs_with_damaged_final_file": sum(
                r["final_file"] != "intact" for r in mine
            ),
            "median_reads_per_run": median(sum(r["reads"].values()) for r in mine),
        }
    return {
        "experiment": "E3-same-file",
        "note": "gated runs also replace the file in one operation; the reader's count shows both together",
        "gates": gates,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common_options(parser)
    parser.add_argument("--reps", type=int, default=30)
    parser.add_argument("--writes", type=int, default=50, help="per writer and run")
    parser.add_argument("--size-kib", type=int, default=1024)
    parser.add_argument("--poll-ms", type=float, default=2.0)
    parser.add_argument("--timeout", type=float, default=600.0, help="per run, in s")
    parser.add_argument("--seed", type=int, default=20261222)
    args = parser.parse_args(argv)
    if args.summarize:
        return print_summary(args.summarize, summarize)
    if args.quick:
        args.reps, args.writes, args.size_kib = 3, 8, 256
    record = run_record("E3-same-file", args, planned_runs=args.reps * len(GATES))
    results = Results(out_folder(args, parser), record, Secrets())
    order = random.Random(args.seed)
    for rep in range(1, args.reps + 1):
        gates = list(GATES)
        order.shuffle(gates)
        for gate in gates:
            row = {"rep": rep, "gate": gate}
            row.update(
                in_new_process(
                    args.timeout, gate, args.writes, args.size_kib, args.poll_ms
                )
            )
            results.add(row)
    return results.finish(summarize)


if __name__ == "__main__":
    run_script(main)
