"""E1 — how long B waits for A, by request policy and by the length of A's task. Needs no model server.

A's task is ONE UNINTERRUPTED MODEL RESPONSE of a set length: the worst case for Serial, because B's message cannot join
before that response ends. A task made of many short steps would let B in at the next step. B asks ``--ask-after``
seconds after A's first token. Under Reject B's client sends again every ``--retry`` seconds, and B's time starts at the
first refusal. Each run is a new room.

  python bench/multiuser/e1_waiting.py --quick --out /tmp/e1-quick
  python bench/multiuser/e1_waiting.py --out /tmp/e1
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
import time

from common import (
    NotAMeasurement,
    Results,
    Secrets,
    common_options,
    out_folder,
    print_summary,
    run_record,
    run_script,
    slope,
    spread,
    summary_of,
    usable,
)
from mock_model import ENTRY, MODEL, MockModel, respond_for
from room import (
    Room,
    answered,
    mock_env,
    prove,
    prove_b_waited_on_a,
    room_facts,
    steps,
)

POLICIES = ("serial", "reject", "parallel")
A_TASK = (
    "A's task is one uninterrupted model response of the given length — the worst case for serial, not a task of many "
    "short steps"
)
#: how far A's measured response, first token to answer, may be from the length asked for: seconds, or a share of it
TOLERANCE_S, TOLERANCE_SHARE = 0.15, 0.05


def one_run(policy: str, length_s: float, args) -> dict:
    with MockModel() as model:
        with Room(policy, mock_env(model.url), ENTRY, dialect="json_fc") as room:
            if room.say("A", f"{respond_for(length_s)} A's long task") != 200:
                raise NotAMeasurement("A's message was not accepted")
            room.wait_phase("A", "first_token", 30)
            time.sleep(args.ask_after)
            limit = length_s + 60
            room.say_until_taken("B", "B's one-line question", args.retry, limit)
            room.wait_phase("B", "complete", limit)
            room.wait_phase("A", "complete", limit)
            room.stop()
            rows = room.rows()
        blocks = [c["your_turn"] for c in model.calls]
    prove(rows, policy, ["A", "B"], ENTRY)
    prove_b_waited_on_a(rows, policy)
    facts = room_facts(rows)
    if blocks != [facts["turn_scoping"]] * 2:
        raise NotAMeasurement(f"expected 2 model calls, 'Your turn' in each: {blocks}")
    a = steps(rows, "A")
    response_s = round((a["complete"] - a["first_token"]) / 1000, 4)
    if abs(response_s - length_s) > max(TOLERANCE_S, TOLERANCE_SHARE * length_s):
        raise NotAMeasurement(f"A's response took {response_s} s, not {length_s:g} s")
    return {"room": facts, "a_response_s": response_s, "b": answered(rows, "B")}


def summarize(rows: list[dict], options: dict) -> dict:
    """Every policy has a cell for every length of the experiment. One without a run is ``n: 0``, and the numbers that
    need it are ``null``: never the number of a shorter task."""
    good, errors = usable(rows)
    lengths = sorted(set(options["lengths"]))
    policies = {}
    for policy in POLICIES:
        mine = [r for r in good if r["contract"] == policy]
        cells = [
            {
                "a_length_s": length,
                "first_token_s": spread(
                    r["b"]["first_token_s"] for r in mine if r["a_length_s"] == length
                ),
                "complete_s": spread(
                    r["b"]["complete_s"] for r in mine if r["a_length_s"] == length
                ),
            }
            for length in lengths
        ]
        points = [(r["a_length_s"], r["b"]["first_token_s"]) for r in mine]
        whole = all(c["first_token_s"]["n"] for c in cells)
        policies[policy] = {
            "added_wait_per_second": slope(points) if whole else None,
            "complete_at_longest_s": cells[-1]["complete_s"]["median"],
            "cells": cells,
        }
    counts = [c["first_token_s"]["n"] for p in policies.values() for c in p["cells"]]
    return {
        "experiment": "E1",
        "a_task": A_TASK,
        "lengths_s": lengths,
        "runs_per_cell": [min(counts), max(counts)],
        "policies": policies,
        "errors": errors,
    }


def write_figure_data(results: Results, summary: dict) -> None:
    """``figure.csv`` — one line per policy and length: the points of the paper's figure."""
    with (results.folder / "figure.csv").open("x", encoding="utf-8", newline="") as f:
        out = csv.writer(f)
        out.writerow(["policy", "a_length_s", "n", "median_s", "min_s", "max_s"])
        for policy, p in summary["policies"].items():
            for c in p["cells"]:
                w = c["first_token_s"]
                out.writerow(
                    [policy, c["a_length_s"], w["n"], w["median"], w["min"], w["max"]]
                )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common_options(parser)
    parser.add_argument("--lengths", type=float, nargs="+", default=[2, 6, 15, 30])
    parser.add_argument("--reps", type=int, default=20)
    parser.add_argument("--ask-after", type=float, default=0.5)
    parser.add_argument("--retry", type=float, default=0.25)
    parser.add_argument("--seed", type=int, default=20261222)
    args = parser.parse_args(argv)
    if args.summarize:
        return print_summary(args.summarize, summarize)
    if args.quick:
        args.lengths, args.reps = [2, 5], 1
    if min(args.lengths) < args.ask_after + 1:
        parser.error("every length must exceed --ask-after by at least 1 s")
    planned = args.reps * len(POLICIES) * len(args.lengths)
    record = run_record(
        "E1", args, planned_runs=planned, model=MODEL, model_entry=ENTRY, a_task=A_TASK
    )
    results = Results(out_folder(args, parser), record, Secrets())
    order = random.Random(args.seed)
    print(f"E1: {A_TASK}", file=sys.stderr)
    for rep in range(1, args.reps + 1):
        cells = [(p, n) for p in POLICIES for n in args.lengths]
        order.shuffle(cells)
        for policy, length in cells:
            row = {"rep": rep, "contract": policy, "a_length_s": length}
            try:
                row.update(one_run(policy, length, args))
            except NotAMeasurement as e:
                row["error"] = str(e)
            results.add(row)
    code = results.finish(summarize)
    write_figure_data(results, summary_of(results.folder, summarize))
    return code


if __name__ == "__main__":
    run_script(main)
