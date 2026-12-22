"""E2 — Serial against Parallel with a live model, in paired blocks.

A block is one Serial and one Parallel run, in random order, each in a new room. A asks for one long response; B asks for
a one-word answer ``--ask-after`` seconds after A's first token. B's time to the first token and to the complete answer
both come from the room's records. A ratio is computed inside a block, and only when both of its runs are data points.
``--warmup`` blocks run first and are left out.

Under Serial, B's message may join A's turn when A's answer takes more than one model response; the row says so
(``b.joined``). That is still Serial.

The model comes from AGENT_CLI_BASE_URL, AGENT_CLI_API_KEY and AGENT_CLI_MODEL. Nothing writes the first two.

  python bench/multiuser/e2_live_model.py --quick --mock --out /tmp/e2-check
  python bench/multiuser/e2_live_model.py --dialect json_fc --server-hardware "..." --out /tmp/e2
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
from mock_model import respond_for
from room import (
    Room,
    answered,
    model_server,
    prove,
    prove_b_waited_on_a,
    room_facts,
    steps,
)

POLICIES = ("serial", "parallel")
LONG_TASK = (
    "Count from 1 to {count}, one number per line, in plain text. "
    "Do not use any tools. When finished call complete with result 'counted'."
)
SHORT_TASK = "Reply with just the word pong. Then call complete with result 'pong'."


def one_run(policy: str, env: dict, secrets, entry: dict, args) -> dict:
    long_task = LONG_TASK.format(count=args.count)
    if args.mock:
        long_task = f"{respond_for(args.mock_seconds)} {long_task}"
    with Room(
        policy,
        env,
        entry,
        dialect=args.dialect,
        secrets=secrets,
        room_args=args.room_arg,
    ) as room:
        if room.say("A", long_task) != 200:
            raise NotAMeasurement("A's message was not accepted")
        room.wait_phase("A", "first_token", args.timeout)
        time.sleep(args.ask_after)
        if room.say("B", SHORT_TASK) != 200:
            raise NotAMeasurement("B's message was not accepted")
        room.wait_phase("B", "complete", args.timeout)
        room.wait_phase("A", "complete", args.timeout)
        room.stop()
        rows, calls = room.rows(), room.model_calls()
    prove(rows, policy, ["A", "B"], entry)
    prove_b_waited_on_a(rows, policy)
    a = steps(rows, "A")
    return {
        "room": room_facts(rows),
        "a_response_s": round((a["complete"] - a["first_token"]) / 1000, 4),
        "model_calls": len(calls),
        "b": answered(rows, "B"),
    }


def summarize(rows: list[dict], options: dict) -> dict:
    good, errors = usable(rows)
    by_block: dict[int, dict] = {}
    for r in good:
        by_block.setdefault(r["block"], {})[r["contract"]] = r["b"]
    pairs = [b for b in by_block.values() if set(b) == set(POLICIES)]
    out: dict = {"experiment": "E2", "blocks": len(pairs), "policies": {}, "ratio": {}}
    for policy in POLICIES:
        out["policies"][policy] = {
            what: spread(p[policy][what] for p in pairs)
            for what in ("first_token_s", "complete_s")
        }
    for what in ("first_token_s", "complete_s"):
        out["ratio"][what] = spread(
            p["serial"][what] / p["parallel"][what] for p in pairs
        )
    out["blocks_where_parallel_was_faster"] = sum(
        p["parallel"]["first_token_s"] < p["serial"]["first_token_s"] for p in pairs
    )
    out["serial_runs_where_b_joined_a"] = sum(p["serial"]["joined"] for p in pairs)
    out["errors"] = errors
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    common_options(parser)
    live_model_options(parser)
    parser.add_argument("--blocks", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=1, help="blocks left out")
    parser.add_argument("--count", type=int, default=120, help="A counts to this")
    parser.add_argument("--ask-after", type=float, default=0.5)
    parser.add_argument("--mock-seconds", type=float, default=4.0)
    parser.add_argument("--seed", type=int, default=20261222)
    args = parser.parse_args(argv)
    if args.summarize:
        return print_summary(args.summarize, summarize)
    if args.quick:
        args.blocks, args.warmup = 2, 0
    check_live_options(args, parser)
    out = out_folder(args, parser)
    order = random.Random(args.seed)
    with model_server(args.mock) as (env, secrets, entry):
        record = run_record(
            "E2",
            args,
            planned_runs=(args.warmup + args.blocks) * len(POLICIES),
            model=env[ENV_MODEL],
            model_entry=entry,
            a_task=LONG_TASK.format(count=args.count),
            b_task=SHORT_TASK,
        )
        results = Results(out, record, secrets)
        for block in range(1 - args.warmup, args.blocks + 1):
            policies = list(POLICIES)
            order.shuffle(policies)
            for policy in policies:
                row = {"block": block, "contract": policy}
                if block < 1:
                    row["warmup"] = True
                try:
                    row.update(one_run(policy, env, secrets, entry, args))
                except NotAMeasurement as e:
                    row["error"] = str(e)
                results.add(row)
        return results.finish(summarize)


if __name__ == "__main__":
    run_script(main)
