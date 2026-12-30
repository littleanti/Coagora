"""키를 요구하는 작은 OpenAI 호환 서버 — 방에서 모델을 더하는 테스트용 (`test_room_models`, 브라우저).

진짜 HTTP 다: 서버가 **받은** 인증 헤더와 모델 이름을 ``asked`` 에 적으므로 "어느 키가 어느 서버로 갔는가" 를 서버
쪽에서 본다. 대화 요청에는 ``answers`` 의 다음 답을, 다 쓰면 열린 요청(``## Open Items``)을 닫는 `complete` 를 준다.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_ITEM = re.compile(r'^\s*\[(u-\d+)\][^"\n]*".*"\s*$', re.MULTILINE)


class FakeOpenAI:
    """``with FakeOpenAI("key", {"모델": 창 크기}) as server`` — ``server.url`` 이 주소(``…/v1``)."""

    def __init__(
        self,
        key: str = "",
        models: dict[str, int] | None = None,
        *,
        lists: bool = True,
        chats: bool = True,
        answers: list[str] | None = None,
    ) -> None:
        self.key = key
        self.models = {"real-model": 65536} if models is None else models
        self.lists, self.chats = lists, chats
        self.answers = list(answers or [])
        #: ``(경로, Authorization 헤더, 모델)`` — 받은 순서대로
        self.asked: list[tuple[str, str, str]] = []
        self.bodies: list[str] = []  # 대화 요청의 본문
        self.probes: list[dict] = []  # 능력 탐지 요청의 본문
        self.adds: dict = {}  # 스트림 조각마다 최상위에 더 싣는 것 (OpenRouter 의 provider·usage)
        self.breaks = False  # 스트림을 오류로 끝낸다 — 401 처럼 받은 키를 되풀이하며
        #: 스트림(= 방의 본 호출) 하나가 도착하면 서고, ``go`` 가 설 때까지 답하지 않는다
        self.arrived, self.go = threading.Event(), threading.Event()
        self.go.set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                fake._get(self)

            def do_POST(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                fake._post(self, json.loads(self.rfile.read(size)))

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._http.daemon_threads = True
        self.port = self._http.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        self.url = f"http://{self.host}/v1"

    def __enter__(self):
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self.go.set()
        self._http.shutdown()
        self._http.server_close()

    def _allowed(self, http, model: str = "") -> bool:
        sent = http.headers.get("Authorization") or ""
        self.asked.append((http.path, sent, model))
        if self.key and sent != f"Bearer {self.key}":
            _send(http, 401, {"error": {"message": f"Incorrect API key: {sent}"}})
            return False
        return True

    def _get(self, http) -> None:
        if not self._allowed(http):
            return
        if not self.lists or http.path != "/v1/models":
            _send(http, 404, {"error": {"message": "no such path"}})
            return
        data = [{"id": m, "max_model_len": size} for m, size in self.models.items()]
        _send(http, 200, {"object": "list", "data": data})

    def _post(self, http, body: dict) -> None:
        if not self._allowed(http, body["model"]):
            return
        if not self.chats or body["model"] not in self.models:
            _send(http, 404, {"error": {"message": "no such model"}})
            return
        if not body.get("stream"):  # 능력 탐지
            self.probes.append(body)
            message = {"role": "assistant", "content": "Hello."}
            _send(http, 200, {"choices": [{"index": 0, "message": message}]})
            return
        self.bodies.append(json.dumps(body))
        self.arrived.set()
        self.go.wait(20)
        last = body["messages"][-1]["content"]
        text = last if isinstance(last, str) else json.dumps(last)
        ids = _ITEM.findall(text.rpartition("## Open Items")[2])
        op = {"action": "complete", "result": f"Answer of {body['model']}."}
        said = json.dumps([{**op, "answers": ids} if ids else op])
        if self.answers:
            said = self.answers.pop(0)
        http.send_response(200)
        http.send_header("Content-Type", "text/event-stream")
        http.end_headers()
        if self.breaks:
            sent = http.headers.get("Authorization")
            error = {"error": {"code": "server_error", "message": f"broken for {sent}"}}
            http.wfile.write(b"data: " + json.dumps(error).encode() + b"\n\n")
            return
        delta = {"content": said}
        if body.get("tools"):  # 함수 호출을 API 로 하는 방언 (native_fc)
            args = {k: v for k, v in json.loads(said)[0].items() if k != "action"}
            called = {"name": "complete", "arguments": json.dumps(args)}
            delta = {"tool_calls": [{"index": 0, "id": "c1", "function": called}]}
        for choice in (
            {"index": 0, "delta": delta},
            {"index": 0, "delta": {}, "finish_reason": "stop"},
        ):
            chunk = {"choices": [choice], **self.adds}
            http.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        http.wfile.write(b"data: [DONE]\n\n")


def _send(http, status: int, body: dict) -> None:
    data = json.dumps(body).encode()
    http.send_response(status)
    http.send_header("Content-Type", "application/json")
    http.send_header("Content-Length", str(len(data)))
    http.end_headers()
    http.wfile.write(data)
