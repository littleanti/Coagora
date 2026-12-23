"""What every experiment script here shares: the output folder, the record of how a run was made, secrets, statistics.

An output folder holds three files and is never written twice:

- ``run.json`` — how the rows were made: tool version, commit, options, kind of host.
- ``raw.jsonl`` — one row per run. A run that did not show what it claims is a row with ``error``, not a data point.
- ``summary.json`` — computed from ``raw.jsonl`` as read back from disk, by the same function as ``--summarize DIR``.

A summary says ``incomplete`` when ``raw.jsonl`` has fewer rows than the experiment was started for. Errors and missing
runs both make the exit code 1, here and with ``--summarize``.

The address and key of a model server come from the environment only. Nothing here writes them: every file and every
line printed passes ``Secrets.check`` or ``Secrets.redact``.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import signal
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import agent_cli

ENV_URL, ENV_KEY, ENV_MODEL = (
    "AGENT_CLI_BASE_URL",
    "AGENT_CLI_API_KEY",
    "AGENT_CLI_MODEL",
)


class NotAMeasurement(Exception):
    """The run finished but did not show what it had to — its row says why and is left out of the statistics."""


# ── secrets ─────────────────────────────────────────────────────


#: a shorter key or path (``/v1``) cannot be told apart from ordinary text, so it could not be kept out of the files
MIN_LENGTH = 8


class Secrets:
    """The strings that must not leave the process: the key, the address, its path, and its host as a word of its own.
    Case does not matter: a host name reads the same in capitals."""

    def __init__(self, url: str = "", key: str = "") -> None:
        parts = urlsplit(url)
        path = parts.path.rstrip("/")
        whole = {v for v in (key, url.rstrip("/"), parts.netloc) if v}
        if len(path) >= MIN_LENGTH:  # connection errors quote it without the host
            whole.add(path)
        patterns = [re.escape(v) for v in sorted(whole, key=len, reverse=True)]
        host = parts.hostname or ""
        if host not in ("", "localhost", "127.0.0.1", "::1"):
            patterns.append(rf"(?<![\w-]){re.escape(host)}(?![\w-])")
        self._secret = (
            re.compile("|".join(patterns), re.IGNORECASE) if patterns else None
        )

    def redact(self, text: str) -> str:
        return self._secret.sub("[removed]", text) if self._secret else text

    def check(self, text: str) -> str:
        """``text`` unchanged, or an error that does not repeat the secret."""
        if self.redact(text) != text:
            raise ValueError(
                "refusing to write the model server's address or key to a file"
            )
        return text


def model_from_env() -> tuple[dict[str, str], Secrets]:
    """The live model's environment and its secrets, or exit 2 naming what is missing."""
    missing = [
        name for name in (ENV_URL, ENV_KEY, ENV_MODEL) if not os.environ.get(name)
    ]
    if missing:
        print(
            f"set {', '.join(missing)} in the environment (never as an option)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if len(os.environ[ENV_KEY]) < MIN_LENGTH:
        print(
            f"{ENV_KEY} is shorter than {MIN_LENGTH} characters: it cannot be told apart from ordinary text in "
            "the results. If the server needs no key, set any longer word",
            file=sys.stderr,
        )
        raise SystemExit(2)
    env = {name: os.environ[name] for name in (ENV_URL, ENV_KEY, ENV_MODEL)}
    if os.environ.get("AGENT_CLI_PROVIDER"):
        env["AGENT_CLI_PROVIDER"] = os.environ["AGENT_CLI_PROVIDER"]
    return env, Secrets(env[ENV_URL], env[ENV_KEY])


def live_model_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mock",
        action="store_true",
        help="use the timed mock instead of a live model: checks the script, says nothing about a model",
    )
    parser.add_argument(
        "--server-hardware",
        default="",
        help="the model server's hardware, in words (no address); required with a live model",
    )
    parser.add_argument(
        "--dialect",
        default="",
        help="the room's --dialect for this model; required with a live model",
    )
    parser.add_argument(
        "--room-arg",
        action="append",
        default=[],
        help="one more argument for the room, e.g. --room-arg=--thinking (repeatable; recorded)",
    )
    parser.add_argument("--timeout", type=float, default=600.0, help="per answer, in s")


def check_live_options(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> None:
    if args.mock:
        args.dialect = "json_fc"  # the one the mock speaks
    elif not args.server_hardware or not args.dialect:
        parser.error("a live model needs --server-hardware and --dialect")


# ── how the rows were made ──────────────────────────────────────


def _git(*args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(REPO), *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def host_type() -> dict:
    """The kind of machine — no host name, user name or path."""
    cpu = platform.processor()
    memory_gib = None
    try:
        for line in Path("/proc/cpuinfo").read_text("utf-8").splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
        kib = int(Path("/proc/meminfo").read_text("utf-8").split()[1])
        memory_gib = round(kib / 1024**2, 1)
    except (OSError, ValueError, IndexError):
        pass
    return {
        "system": platform.system(),
        "release": platform.release(),
        "wsl": "microsoft" in platform.release().lower(),
        "machine": platform.machine(),
        "cpu": cpu,
        "cores": os.cpu_count(),
        "memory_gib": memory_gib,
        "python": platform.python_version(),
    }


def run_record(
    experiment: str, args: argparse.Namespace, *, planned_runs: int, **more
) -> dict:
    """``run.json``. ``planned_runs`` is how many rows ``raw.jsonl`` has when the experiment is complete."""
    commit = _git("rev-parse", "HEAD") or args.commit or "unknown"
    if commit == "unknown":
        print("no git data here: give the commit with --commit", file=sys.stderr)
    changed = _git("status", "--porcelain", "--untracked-files=no")
    options = {
        k: str(v) if isinstance(v, Path) else v
        for k, v in vars(args).items()
        if k not in ("out", "summarize", "commit")
    }
    return {
        "experiment": experiment,
        "tool_version": agent_cli.__version__,
        "commit": commit,
        "uncommitted_changes": None if changed is None else bool(changed),
        "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "options": options,
        "planned_runs": planned_runs,
        "host": host_type(),
        **more,
    }


# ── the output folder ───────────────────────────────────────────


def common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--out",
        type=Path,
        help="new folder for the results; an existing one is refused",
    )
    parser.add_argument(
        "--quick", action="store_true", help="a small run that takes about a minute"
    )
    parser.add_argument(
        "--summarize",
        type=Path,
        metavar="DIR",
        help="only recompute and print the summary of an earlier run",
    )
    parser.add_argument(
        "--commit", default="", help="commit to record when this copy has no git data"
    )


class Results:
    def __init__(self, folder: Path, record: dict, secrets: Secrets) -> None:
        text = secrets.check(json.dumps(record, indent=2, ensure_ascii=False))
        try:
            folder.mkdir(parents=True)
        except FileExistsError:
            raise SystemExit(
                f"{folder} exists; results are never overwritten"
            ) from None
        self.folder, self.secrets = folder, secrets
        self._write("run.json", text)
        self._raw = (folder / "raw.jsonl").open("x", encoding="utf-8")

    def _write(self, name: str, text: str) -> None:
        with (self.folder / name).open("x", encoding="utf-8") as f:
            f.write(self.secrets.check(text) + "\n")

    def add(self, row: dict) -> None:
        if "error" in row:  # may quote what a server or a library said
            row = {**row, "error": self.secrets.redact(row["error"])}
        line = json.dumps(row, ensure_ascii=False)
        self._raw.write(self.secrets.check(line) + "\n")
        self._raw.flush()
        print(line, flush=True)

    def finish(self, summarize) -> int:
        """Close the raw rows, summarise what is on disk, print it. The exit code of the experiment."""
        self._raw.close()
        text = json.dumps(
            summary_of(self.folder, summarize), indent=2, ensure_ascii=False
        )
        self._write("summary.json", text)
        return print_summary(self.folder, summarize)


def read_rows(folder: Path) -> list[dict]:
    """The rows written so far; a last line cut short by a crash is not one."""
    text = (folder / "raw.jsonl").read_text(encoding="utf-8")
    # not splitlines(): it also ends a line at U+2028 or U+0085, which JSON carries as they are
    return [json.loads(line) for line in text.split("\n")[:-1]]


def summary_of(folder: Path, summarize) -> dict:
    """``summarize(rows, options)`` plus whether every planned run is there."""
    record = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    rows, planned = read_rows(folder), record["planned_runs"]
    missing = len(rows) != planned
    return {
        **summarize(rows, record["options"]),
        "incomplete": f"{len(rows)} of {planned} runs" if missing else None,
    }


def print_summary(folder: Path, summarize) -> int:
    """Exit code 1 if any run is missing or is not a data point."""
    summary = summary_of(folder, summarize)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary["incomplete"]:
        print(f"incomplete: {summary['incomplete']}", file=sys.stderr)
    return 1 if summary["errors"] or summary["incomplete"] else 0


def run_script(main) -> None:
    """``main()`` as a program. SIGTERM ends it the way Ctrl+C does, so a running room and its folder are cleaned up."""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    raise SystemExit(main())


def out_folder(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Path:
    if args.out is None:
        parser.error("--out is required")
    return args.out


# ── statistics ──────────────────────────────────────────────────


def usable(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """``(data points, errors)`` — warm-up rows are neither."""
    rows = [r for r in rows if not r.get("warmup")]
    good = [r for r in rows if "error" not in r]
    return good, [r for r in rows if "error" in r]


def median(values) -> float | None:
    values = list(values)
    return round(statistics.median(values), 4) if values else None


def spread(values) -> dict:
    """Count, median and range — every number the summaries give about a group of runs."""
    values = list(values)
    return {
        "n": len(values),
        "median": median(values),
        "min": round(min(values), 4) if values else None,
        "max": round(max(values), 4) if values else None,
    }


def slope(points: list[tuple[float, float]]) -> float | None:
    """Least-squares slope of y on x over all points; ``None`` without two different x."""
    if len({x for x, _ in points}) < 2:
        return None
    mean_x = sum(x for x, _ in points) / len(points)
    mean_y = sum(y for _, y in points) / len(points)
    over = sum((x - mean_x) * (y - mean_y) for x, y in points)
    return round(over / sum((x - mean_x) ** 2 for x, _ in points), 4)
