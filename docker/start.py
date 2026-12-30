"""Start a room inside the container: ``docker run ... <image> [options of agent-cli web]``.

Only the address of a model server is needed (``AGENT_CLI_BASE_URL``). This script asks the server for its models,
puts a sample project into an empty ``/workspace``, and then becomes ``agent-cli web`` with the options that a room in
a container needs. An option given by the user always wins.

With ``--demo`` it needs nothing: a script (``demo_model.py``) runs in the container and answers in place of a model.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

WORKSPACE = Path("/workspace")
SAMPLE = Path(__file__).resolve().parent / "sample"
DEMO_MODEL = Path(__file__).resolve().parent / "demo_model.py"
HOST_NAME = "host.docker.internal"
PORT = "8080"

NO_ADDRESS = """\
Set AGENT_CLI_BASE_URL to the address of an OpenAI-compatible model server, for example:

  docker run --rm -it -p 127.0.0.1:8080:8080 --add-host host.docker.internal:host-gateway \\
    -e AGENT_CLI_BASE_URL=http://localhost:8000/v1 ghcr.io/littleanti/coagora

Add -e AGENT_CLI_API_KEY=... if the server needs a key, and -e AGENT_CLI_MODEL=... if it has several models.
For Anthropic: -e AGENT_CLI_PROVIDER=anthropic -e AGENT_CLI_BASE_URL=https://api.anthropic.com/v1, a key, and a model.
Or start with --demo, where a script answers, and add your model in the room with the model chip:

  docker run --rm -p 127.0.0.1:8080:8080 --add-host host.docker.internal:host-gateway \\
    ghcr.io/littleanti/coagora --demo"""


class CannotStart(Exception):
    """The message is all the user needs to see."""


def check_address(address: str) -> None:
    """The mistakes that would otherwise show as a failed connection. The messages do not repeat the address, which may
    hold a password."""
    try:
        parts = urlsplit(address)
        host, _ = parts.hostname, parts.port
    except ValueError:
        raise CannotStart(
            "The server's address has a wrong port or host. It must look like http://localhost:8000/v1."
        ) from None
    if parts.scheme not in ("http", "https") or not host:
        raise CannotStart(
            "The server's address must begin with http:// or https://, like http://localhost:8000/v1."
        )
    if "@" in parts.netloc:
        raise CannotStart(
            "The server's address must not hold a user name or password. Give a key with -e AGENT_CLI_API_KEY=..."
        )


def seen_from_container(address: str) -> str:
    """``localhost`` is the container itself here; the user means the computer that runs Docker."""
    parts = urlsplit(address)
    if parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        return address
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit(parts._replace(netloc=HOST_NAME + port))


def models_of(address: str, key: str) -> list[str] | None:
    """Names of the server's models; None if the server answers but does not list them."""
    request = urllib.request.Request(address.rstrip("/") + "/models")
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            listed = json.load(response)["data"]
            return [entry["id"] for entry in listed]
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise CannotStart(
                f"The model server refused the key (HTTP {error.code}). Set AGENT_CLI_API_KEY."
            ) from None
        return None
    except (KeyError, TypeError, ValueError):
        return None
    except (OSError, http.client.HTTPException) as error:
        reason = getattr(error, "reason", error)
        raise CannotStart(
            f"Cannot reach the model server at {urlsplit(address).netloc}: {reason}\n"
            f"If it runs on this computer, `docker run` needs --add-host {HOST_NAME}:host-gateway, and on Linux the\n"
            f"server must listen on an address that the container can reach (0.0.0.0), not only on 127.0.0.1."
        ) from None


def choose_model(wanted: str, listed: list[str] | None) -> str:
    if wanted:
        return wanted
    if listed and len(listed) == 1:
        return listed[0]
    if listed:
        names = "\n".join(f"  {name}" for name in listed)
        raise CannotStart(
            f"The server has several models. Choose one with -e AGENT_CLI_MODEL=<name>:\n{names}"
        )
    raise CannotStart(
        "The server does not list its models. Does its address end in /v1? If it does, name a model with "
        "-e AGENT_CLI_MODEL=<name>."
    )


def dialect_for(model: str) -> str:
    """How the model writes tool calls. A guess by its name; ``--dialect`` overrides it."""
    name = model.lower()
    if "glm" in name:
        return "glm_argkey"
    if "qwen" in name and "coder" in name and "2.5" not in name:  # 2.5 writes JSON
        return "xml_fc"
    return "json_fc"


def fill(workspace: Path) -> bool:
    """Put the sample project into an empty workspace. True if it did."""
    if not os.access(workspace, os.W_OK):
        raise CannotStart(
            f"{workspace} is not writable for user {os.getuid()}. With your own folder, add --user $(id -u):$(id -g)."
        )
    if any(workspace.iterdir()):
        return False
    # not the folder itself: its attributes cannot be set in a workspace that belongs to someone else
    for entry in SAMPLE.iterdir():
        copy = shutil.copytree if entry.is_dir() else shutil.copy2
        copy(entry, workspace / entry.name)
    git = [
        "git",
        "-c",
        "user.name=Coagora sample",
        "-c",
        "user.email=sample@example.invalid",
    ]
    for step in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "Sample shop"]):
        subprocess.run([*git, *step], cwd=workspace, check=True)
    return True


def given(options: list[str], *names: str) -> str | None:
    """The value of an option, also if it is empty; None if it is not there. The last one counts, as in agent-cli."""
    value = None
    for option, following in zip(options, [*options[1:], ""]):
        name, equals, rest = option.partition("=")
        if name in names:
            value = rest if equals else following
    return value


def command(options: list[str], model: str) -> list[str]:
    line = ["agent-cli", "web", "--host", "0.0.0.0", "--no-browser"]
    if given(options, "--port") is None:
        line += ["--port", PORT]
    if given(options, "--concurrency-contract") is None:
        line += ["--concurrency-contract", "parallel"]
    if given(options, "--dialect") is None:
        line += ["--dialect", dialect_for(model)]
    return line + options


def demo(options: list[str]) -> list[str]:
    """Start the scripted model, and return the options that make the room use it, whatever else is set."""
    from demo_model import FIX, HINTS, MODEL, TITLE, WHERE

    # a process group of its own: Ctrl+C is for the room, which ends the container
    script = subprocess.Popen(
        [sys.executable, str(DEMO_MODEL)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    address = script.stdout.readline().strip()
    if not address:
        raise CannotStart("The scripted model of the demo did not start.")
    print(
        "DEMO: a script answers in this room. No AI model is running.\n"
        "It knows these messages. Send the second and the third from another browser window while the first turn runs:\n"
        f"  1. {FIX}\n  2. {WHERE}\n  3. {HINTS}"
    )
    options = [o for o in options if o != "--demo"]
    if given(options, "--title") is None:
        options += ["--title", TITLE]
    options += ["--provider", "openai", "--base-url", address, "--model", MODEL]
    return [*options, "--dialect", dialect_for(MODEL)]


def real_model(options: list[str]) -> tuple[list[str], str]:
    """Check the server, and return the options for the room and the model's name."""

    def setting(variable: str, *names: str) -> str:
        value = given(options, *names)
        return (os.environ.get(variable, "") if value is None else value).strip()

    address = setting("AGENT_CLI_BASE_URL", "--base-url")
    if not address:
        raise CannotStart(NO_ADDRESS)
    check_address(address)
    address = seen_from_container(address)
    os.environ["AGENT_CLI_BASE_URL"] = address
    if given(options, "--base-url") is not None:
        options = [*options, "--base-url", address]
    model = setting("AGENT_CLI_MODEL", "--model", "-m")
    if (setting("AGENT_CLI_PROVIDER", "--provider", "-p") or "openai") == "openai":
        os.environ.setdefault("AGENT_CLI_PROVIDER", "openai")
        key = setting("AGENT_CLI_API_KEY", "--api-key")
        model = choose_model(model, models_of(address, key))
        os.environ["AGENT_CLI_MODEL"] = model
    return options, model


def main(options: list[str]) -> None:
    if given(options, "--help") is not None:
        os.execvp("agent-cli", ["agent-cli", "web", "--help"])
    # what ``localhost`` means in an address that a person types in the room (see seen_from_container)
    os.environ.setdefault("AGENT_CLI_LOCALHOST_AS", HOST_NAME)
    if "--demo" in options:
        options, model = demo(options), ""
    else:
        options, model = real_model(options)
    if fill(WORKSPACE):
        print(
            "The workspace was empty, so it now holds a small sample project. TRY.md in it says what to ask."
        )
    print(
        "Open the address below in two browser windows, one of them private, to be two people."
    )
    sys.stdout.flush()
    if model:
        print("First it checks what the model can do. This can take a minute or two.")
        sys.stdout.flush()
    line = command(options, model)
    os.execvp(line[0], line)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except CannotStart as why:
        sys.exit(f"coagora: {why}")
