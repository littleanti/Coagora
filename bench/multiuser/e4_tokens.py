"""E4 — input tokens when three people each ask a one-sentence question at about the same time, Serial and Parallel.

Tokens are what the server reported for every model call of the run (``turns.jsonl``): input includes the cached part,
which is also given on its own. Under Serial, questions that waited together can share a call; under Parallel each turn
makes its own. How many share one depends on how close together they arrive: ``--gap`` seconds apart, 0 by default, and
each row says how many joined a running turn and how many calls were made. A repetition counts only when both of its runs
are data points, so both medians come from the same repetitions.

The model comes from AGENT_CLI_BASE_URL, AGENT_CLI_API_KEY and AGENT_CLI_MODEL. Nothing writes the first two.

  python bench/multiuser/e4_tokens.py --quick --mock --out /tmp/e4-check
  python bench/multiuser/e4_tokens.py --dialect json_fc --server-hardware "..." --out /tmp/e4
"""

from __future__ import annotations

import argparse
import random
import time

from common import (
    ENV_MODEL,
    NotAMeasurement,
    Results,
    check_live_options,
    common_options,
    live_model_options,
    out_folder,
    print_summary,
    run_record,
    run_script,
    spread,
    usable,
)
from room import Room, model_server, prove, room_facts, steps

POLICIES = ("serial", "parallel")
QUESTIONS = {
    "A": "In one sentence, explain what a mutex is. Then call complete.",
    "B": "In one sentence, explain what a semaphore is. Then call complete.",
    "C": "In one sentence, explain what a spinlock is. Then call complete.",
}


def count_tokens(calls: list[dict]) -> dict:
    """Sums over the run's model calls. ``input_tokens`` of a call excludes both cache fields; the sum here does not."""
    cached = sum(c["cache_read_input_tokens"] for c in calls)
    total = sum(c["input_tokens"] + c["cache_creation_input_tokens"] for c in calls)
    return {
        "input": total + cached,
        "input_from_cache": cached,
        "output": sum(c["output_tokens"] for c in calls),
        "model_calls": len(calls),
    }


def one_run(policy: str, env: dict, secrets, entry: dict, args) -> dict:
    with Room(
        policy,
        env,
        entry,
        dialect=args.dialect,
        secrets=secrets,
        room_args=args.room_arg,
    ) as room:
        for i, (conn, question) in enumerate(QUESTIONS.items()):
            time.sleep(args.gap if i else 0)
            if room.say(conn, question) != 200:
                raise NotAMeasurement(f"{conn}'s message was not accepted")
        for conn in QUESTIONS:
            room.wait_phase(conn, "complete", args.timeout)
        room.stop()
        rows, calls = room.rows(), room.model_calls()
    prove(rows, policy, list(QUESTIONS), entry)
    tokens = count_tokens(calls)
    if not tokens["input"]:
        raise NotAMeasurement("the server reported no input tokens")
    return {
        "room": room_facts(rows),
        "tokens": tokens,
        "joined": sum(steps(rows, c)["joined"] for c in QUESTIONS),
    }


def summarize(rows: list[dict], options: dict) -> dict:
    good, errors = usable(rows)
    by_rep: dict[int, dict] = {}
    for r in good:
        by_rep.setdefault(r["rep"], {})[r["contract"]] = r["tokens"]
    pairs = [p for p in by_rep.values() if set(p) == set(POLICIES)]
    out: dict = {"experiment": "E4", "repetitions": len(pairs), "policies": {}}
    for policy in POLICIES:
        mine = [p[policy] for p in pairs]
        keys = ("input", "input_from_cache", "output", "model_calls")
        out["policies"][policy] = {k: spread(t[k] for t in mine) for k in keys}
    serial, parallel = (out["policies"][p]["input"]["median"] for p in POLICIES)
    out["input_ratio"] = round(parallel / serial, 4) if serial and parallel else None
    out["errors"] = errors
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common_options(parser)
    live_model_options(parser)
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument(
        "--gap", type=float, default=0.0, help="between questions, in s"
    )
    parser.add_argument("--seed", type=int, default=20261222)
    args = parser.parse_args(argv)
    if args.summarize:
        return print_summary(args.summarize, summarize)
    if args.quick:
        args.reps = 2
    check_live_options(args, parser)
    out = out_folder(args, parser)
    order = random.Random(args.seed)
    with model_server(args.mock) as (env, secrets, entry):
        record = run_record(
            "E4",
            args,
            planned_runs=args.reps * len(POLICIES),
            model=env[ENV_MODEL],
            model_entry=entry,
            questions=QUESTIONS,
        )
        results = Results(out, record, secrets)
        for rep in range(1, args.reps + 1):
            policies = list(POLICIES)
            order.shuffle(policies)
            for policy in policies:
                row = {"rep": rep, "contract": policy}
                try:
                    row.update(one_run(policy, env, secrets, entry, args))
                except NotAMeasurement as e:
                    row["error"] = str(e)
                results.add(row)
        return results.finish(summarize)


if __name__ == "__main__":
    run_script(main)
