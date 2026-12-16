#!/usr/bin/env python3
"""Micro-benchmark: the cost of one uncontended side-effect lock hold.

Not a test and not run in CI. Measures, in this process, nanoseconds per
operation of:

  bare                     the block body alone (an empty function call)
  scope off                ``effect_lock.hold`` under ``--lock-scope off``
                           (the default: the gate returns at once)
  conflict write / read    ``hold`` of a path write / path read under
                           ``--lock-scope conflict``, nobody else holding,
                           ``--concurrency-metrics`` off
  ... + metrics            the same with ``--concurrency-metrics`` on: one
                           ``lock`` row appended to a temporary folder per hold

Each case runs ``--repeats`` times after one warm-up run; the median per-op time
is printed with its overhead over ``bare``. A path write also stats the file
(hard-link check), so the target file exists in the temporary workspace.

Usage (the ``agent_cli`` package must be importable, e.g. ``pip install -e .``):

  python scripts/bench_effect_lock.py [--iterations N] [--repeats K]

Numbers depend on the machine, the Python build and the file system of the
temporary folder (the metrics row is a real append). Compare runs on one machine.
"""

from __future__ import annotations

import argparse
import os
import platform
import statistics
import tempfile
import time
from pathlib import Path

import agent_cli
from agent_cli import concurrency_metrics
from agent_cli.tools import effect_lock
from agent_cli.tools.effect import EffectIntent, EffectKind


def _body() -> None:
    pass


def _bare(n: int) -> int:
    start = time.perf_counter_ns()
    for _ in range(n):
        _body()
    return time.perf_counter_ns() - start


def _holds(intent: EffectIntent):
    hold = effect_lock.hold

    def run(n: int) -> int:
        start = time.perf_counter_ns()
        for _ in range(n):
            with hold(intent, tool="bench", owner="main"):
                _body()
        return time.perf_counter_ns() - start

    return run


def _median_ns_per_op(run, n: int, repeats: int, metrics_file: Path) -> float:
    run(n)  # warm-up
    per_op = []
    for _ in range(repeats):
        metrics_file.unlink(missing_ok=True)  # keep the appended file small
        per_op.append(run(n) / n)
    return statistics.median(per_op)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--iterations", type=int, default=20_000)
    parser.add_argument("--repeats", type=int, default=7)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="bench-effect-lock-") as tmp:
        os.chdir(tmp)
        Path("a.py").write_text("x\n", encoding="utf-8")
        session = Path(tmp) / "session"
        metrics_file = session / concurrency_metrics.FILE_NAME
        write = EffectIntent(EffectKind.FILE_WRITE, "a.py")
        read = EffectIntent(EffectKind.FILE_READ, "a.py")
        cases = [
            ("bare", "off", False, _bare),
            ("scope off", "off", False, _holds(write)),
            ("conflict write", "conflict", False, _holds(write)),
            ("conflict read", "conflict", False, _holds(read)),
            ("conflict write + metrics", "conflict", True, _holds(write)),
            ("conflict read + metrics", "conflict", True, _holds(read)),
        ]
        print(
            f"agent_cli {agent_cli.__version__} from {Path(agent_cli.__file__).parent}"
        )
        print(
            f"Python {platform.python_version()} on {platform.platform()}; "
            f"{args.iterations} iterations x {args.repeats} repeats (median)"
        )
        print(f"temporary workspace: {tmp}")
        bare_ns = None
        for name, scope, metrics, run in cases:
            effect_lock.set_scope(scope)
            if metrics:
                concurrency_metrics.enable(session)
            else:
                concurrency_metrics.disable()
            ns = _median_ns_per_op(run, args.iterations, args.repeats, metrics_file)
            if bare_ns is None:
                bare_ns = ns
            print(f"  {name:<26} {ns:>10.0f} ns/op   (+{ns - bare_ns:.0f} over bare)")
        effect_lock.reset()
        concurrency_metrics.disable()
        os.chdir(Path(__file__).resolve().parent)


if __name__ == "__main__":
    main()
