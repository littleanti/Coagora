"""Start the image twice, and let two people ask so that two turns run at the same time.

    python docker/smoke.py <image>

1. Against the scripted model of ``bench/multiuser``. The model runs in a container of its own whose network the room
   shares, so ``localhost`` in the address also shows that ``start.py`` points it at the computer that runs Docker
   (here: back at that container).
2. With ``--demo`` and without any network: the three messages of the demo, from the start to the repaired sample. This
   takes about a minute.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

from demo_model import FIX, HINTS, MODEL, TITLE, WHERE

MOCK = Path(__file__).resolve().parent.parent / "bench" / "multiuser" / "mock_model.py"
SERVE = (
    "import sys, time; sys.path.insert(0, '/mock'); from mock_model import MockModel\n"
    "with MockModel() as m:\n    print(m.url, flush=True)\n    time.sleep(600)"
)


def docker(*args: str) -> str:
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, encoding="utf-8", check=False
    )
    if done.returncode:
        raise SystemExit(f"docker {args[0]}: {done.stderr.strip()}")
    return done.stdout + done.stderr


def wait_for(what: str, look, limit_s: float = 60):
    end = time.monotonic() + limit_s
    while time.monotonic() < end:
        found = look()
        if found:
            return found
        time.sleep(0.3)
    raise SystemExit(f"no {what} within {limit_s:g} s")


def token_of(room: str) -> str:
    return wait_for(
        "address of the room",
        lambda: re.search(r"\?token=([\w-]+)", docker("logs", room)),
    ).group(1)


def check(image: str, model: str, room: str) -> None:
    docker(
        *("run", "-d", "--name", model, "-p", "127.0.0.1::8080"),
        *("--add-host", "host.docker.internal:127.0.0.1"),
        *("-v", f"{MOCK}:/mock/mock_model.py:ro", "--entrypoint", "python"),
        *(image, "-c", SERVE),
    )
    url = wait_for(
        "model", lambda: re.search(r"http://127\.0\.0\.1:\d+/v1", docker("logs", model))
    )
    docker(
        *("run", "-d", "--name", room, "--network", f"container:{model}"),
        *("-e", f"AGENT_CLI_BASE_URL={url.group()}", image),
    )
    token = token_of(room)
    base = "http://" + docker("port", model, "8080").split()[0]

    def call(path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body else None
        request = urllib.request.Request(f"{base}{path}?token={token}", data)
        request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)
        except ConnectionError:
            return None

    wait_for("answer of the room", lambda: call("/api/health"))
    for person in ("a", "b"):
        text = f"[[respond 4s]] Hello from {person}."
        call("/api/input", {"kind": "chat", "content": text, "conn_id": person})
    wait_for("second turn", lambda: len(call("/api/turns")["turns"]) == 2, 10)
    wait_for("end of both turns", lambda: not call("/api/turns")["turns"], 30)
    files = docker("exec", room, "git", "ls-files")
    if "TRY.md" not in files or "shop/cart.py" not in files:
        raise SystemExit(f"no sample project in the workspace: {files}")
    docker("exec", room, "git", "commit", "-q", "--allow-empty", "-m", "who am I")
    print("two turns ran at the same time and both ended")


def check_demo(image: str, room: str) -> None:
    docker("run", "-d", "--name", room, "--network", "none", image, "--demo")
    token = token_of(room)

    def curl(path: str, *more: str) -> str:
        url = f"http://localhost:8080{path}{'&' if '?' in path else '?'}token={token}"
        return docker("exec", room, "curl", "-sN", *more, url)

    def turns() -> set[str]:
        """Who has an open turn."""
        return {turn["owner"] for turn in json.loads(curl("/api/turns"))["turns"]}

    def say(person: str, text: str) -> None:
        body = {"kind": "chat", "content": text, "conn_id": person, "viewer": person}
        header = "Content-Type: application/json"
        curl("/api/input", "-H", header, "-d", json.dumps(body))
        wait_for(f"turn of {person}", lambda: person in turns(), 10)

    def happened(text: str) -> bool:
        return (
            docker(
                "exec",
                room,
                "grep",
                "-rcF",
                "--include=history.jsonl",
                *(text, ".agent-cli/sessions"),
            ).strip()[-1]
            != "0"
        )

    def expect(what: str, true: bool) -> None:
        if not true:
            raise SystemExit(f"the demo did not show this: {what}")
        print(f"{time.monotonic() - start:5.1f} s  {what}")

    start = time.monotonic()
    log = docker("logs", room)
    expect("the start says that no AI answers", "No AI model" in log and MODEL in log)
    for person in ("anna", "ben"):
        url = f"http://localhost:8080/api/stream?viewer={person}&token={token}"
        docker("exec", "-d", room, "sh", "-c", f"curl -sN '{url}' > /tmp/{person}")
    title = lambda: TITLE in docker("exec", room, "cat", "/tmp/anna", "/tmp/ben")
    wait_for("title of the room", title, 10)
    start = time.monotonic()
    say("anna", FIX)
    time.sleep(5)
    say("ben", WHERE)
    expect("two turns are open", turns() == {"anna", "ben"})
    wait_for("answer to the question", lambda: "ben" not in turns(), 30)
    expect("the question is answered", happened("2 modules use `average_price`"))
    expect("the first turn still runs", "anna" in turns())
    say("ben", HINTS)
    wait_for("end of the first turn", lambda: "anna" not in turns(), 90)
    expect("the first turn ended", happened("All 4 tests pass."))
    wait_for("end of the last turn", lambda: not turns(), 60)
    expect("the tool refused a stale write", happened("write_file rejected"))
    tests = docker("exec", room, "python", "-m", "pytest", "-q")
    cart = docker("exec", room, "cat", "shop/cart.py")
    expect("the 4 tests of the sample pass", "4 passed" in tests)
    expect(
        "both changes are in the file",
        "if count else 0" in cart and "items: list[Item]" in cart,
    )


def main(image: str) -> None:
    mark = uuid.uuid4().hex[:8]
    model, room, demo = (f"coagora-smoke-{n}-{mark}" for n in ("model", "room", "demo"))
    try:
        check(image, model, room)
        check_demo(image, demo)
    except SystemExit:
        for name in (model, room, demo):
            logs = subprocess.run(
                ["docker", "logs", name], capture_output=True, check=False
            )
            print(f"--- {name}\n{(logs.stdout + logs.stderr).decode(errors='replace')}")
        raise
    finally:
        subprocess.run(
            ["docker", "rm", "-f", room, model, demo], capture_output=True, check=False
        )


if __name__ == "__main__":
    main(sys.argv[1])
