"""``agent-cli`` with one more built-in model: ``launch.py <models file> <agent-cli arguments>``.

A room that does not know its model asks the server what it can do, every time it starts, and takes a failed question for
"not supported". Rooms of one experiment could then differ. The models file has the shape of ``agent_cli/default_models.json``
and takes its place, so a room asks nothing. It holds no address and no key.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

if __name__ == "__main__":
    del sys.path[0]  # this folder: agent-cli must not find the scripts beside this file
    from agent_cli import config

    config._PACKAGE_MODELS_PATH = Path(sys.argv.pop(1))
    runpy.run_module("agent_cli", run_name="__main__")
