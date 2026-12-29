"""A model with fixed response times, behind the OpenAI-compatible streaming API.

It answers whatever the call's own tail lists as open: the harness ends every request with ``## Open Items`` (the
requests this run has to answer) and the ids to name in ``answers``. A message may start with ``[[respond 8s]]``; the
answer to a call then streams evenly, 8 s from its first token to its last, for the longest time any of its open messages
asks for, and for ``DEFAULT_SECONDS`` otherwise. Under Parallel each turn lists only its own person's messages, so a short question is
never slowed by someone else's long one here; whether the calls really overlap is read from the room's records, not
assumed from this file.

Every call is logged in memory (``calls``): when it came, what it was asked for, and whether it carried the
``## Your turn`` block.
"""

from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "timed-mock"
#: what a room is told this model can do (the shape of an entry in ``models.json``)
ENTRY = {
    "context_window": 131072,
    "max_output_tokens": 32768,
    "supports_thinking": False,
    "supports_grammar": False,
    "supports_vision": False,
}
DEFAULT_SECONDS = 0.2
FIRST_TOKEN_S = 0.05
CHUNK_S = 0.05

_ASKED = re.compile(r"\[\[respond (\d+(?:\.\d+)?)s\]\]")
_ITEM = re.compile(r'^\s*\[(u-\d+)\][^"\n]*"(.*)"\s*$', re.MULTILINE)


def respond_for(seconds: float) -> str:
    """The marker that sets a message's response length."""
    return f"[[respond {seconds:g}s]]"


def text_of(message: dict) -> str:
    content = message.get("content") or ""
    if isinstance(content, str):
        return content
    return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))


def plan(messages: list[dict]) -> tuple[list[str], float]:
    """``(ids to answer, seconds to stream)`` for one call, from the tail of its last message."""
    _, _, tail = text_of(messages[-1]).rpartition("## Open Items")
    items = _ITEM.findall(tail)
    asked = [float(s) for _, text in items for s in _ASKED.findall(text)]
    return [rid for rid, _ in items], max(asked, default=DEFAULT_SECONDS)


class MockModel:
    """``with MockModel() as m`` — ``m.url`` is the base URL; ``path`` puts it under a prefix."""

    def __init__(self, path: str = "") -> None:
        self.calls: list[dict] = []
        self._lock = threading.Lock()
        model = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                self._json(
                    {"object": "list", "data": [{"id": MODEL, "object": "model"}]}
                )

            def do_POST(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                model._answer(self, json.loads(self.rfile.read(size) or b"{}"))

            def _json(self, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}{path}/v1"

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    def reply(self, messages: list[dict], ids: list[str], words: str) -> str:
        """The action this call returns. A scripted model overrides it, and may take its time."""
        return json.dumps({"action": "complete", "result": words, "answers": ids})

    def _answer(self, http, body: dict) -> None:
        messages = body.get("messages") or [{}]
        ids, seconds = plan(messages)
        prompt = "\n".join(text_of(m) for m in messages)
        usage = {"prompt_tokens": len(prompt) // 4, "completion_tokens": 0}
        with self._lock:
            self.calls.append(
                {
                    "at": time.monotonic(),
                    "answers": ids,
                    "seconds": seconds,
                    "your_turn": "## Your turn" in text_of(messages[-1]),
                }
            )
        # numbered words: a real answer does not repeat itself, and the harness cuts one that does
        steps = round(seconds / CHUNK_S) + 1
        words = " ".join(f"w{i}" for i in range(steps))
        reply = self.reply(messages, ids, words)
        if not body.get("stream"):
            time.sleep(seconds)
            usage["completion_tokens"] = steps
            message = {"role": "assistant", "content": reply}
            http._json(
                {
                    "choices": [
                        {"index": 0, "message": message, "finish_reason": "stop"}
                    ],
                    "usage": usage,
                }
            )
            return
        http.send_response(200)
        http.send_header("Content-Type", "text/event-stream")
        # as real servers do: without it the client reads fixed-size blocks and sees the first tokens late
        http.send_header("Transfer-Encoding", "chunked")
        http.end_headers()
        start = time.monotonic() + FIRST_TOKEN_S
        try:
            for i in range(steps):
                time.sleep(max(0.0, start + i * CHUNK_S - time.monotonic()))
                piece = reply[i * len(reply) // steps : (i + 1) * len(reply) // steps]
                self._event(
                    http, {"choices": [{"index": 0, "delta": {"content": piece}}]}
                )
            usage["completion_tokens"] = steps
            end = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            self._event(http, {**end, "usage": usage})
            self._chunk(http, b"data: [DONE]\n\n")
            http.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            http.close_connection = (
                True  # the room stopped reading: the run was stopped
            )

    def _event(self, http, body: dict) -> None:
        self._chunk(http, b"data: " + json.dumps(body).encode() + b"\n\n")

    @staticmethod
    def _chunk(http, data: bytes) -> None:
        http.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        http.wfile.flush()
