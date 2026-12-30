"""방에서 모델 더하기 — 🤖 의 "Add an OpenAI-compatible model" (``+pt.37``, `POST /api/models`).

고정하는 것: 이 방의 메모리에만 산다(config.json·models.json 은 한 바이트도 안 바뀐다), 키는 응답·이벤트·파일·출력
어디에도 나오지 않는다, 시작 모델로 돌아갈 수 있다, 그리고 **서버·키·모델·능력은 함께만 바뀐다** — 턴이 도는 중에
바꿔도 옛 서버에 새 모델을 묻거나 한 서버의 키를 다른 서버로 보내는 호출이 없다. 서버는 `tests.fake_openai` 다.
"""

from __future__ import annotations

import itertools
import json
import socket
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent_cli.context.manager import ContextManager
from agent_cli.dialects import get as get_dialect
from agent_cli.loop.llm import LLMCaller
from agent_cli.loop.prompt import SystemPromptSvc
from agent_cli.loop.state import LoopState
from agent_cli.providers import create_provider
from agent_cli.providers.base import LLMResponse
from agent_cli.providers.binding import ModelBinding, ModelTarget
from agent_cli.providers.capabilities import ModelCapabilities
from agent_cli.providers.credentials import Credentials
from agent_cli.providers.room_model import LOCALHOST_ENV, _address, connect
from agent_cli.render.web import WebRenderer
from agent_cli.render.web_hub import WebConnection
from agent_cli.subagent.agents_live import AgentRegistry
from agent_cli.web.directives import generate_directive_section
from agent_cli.web.server import WebServer, create_app
from tests import fake_openai
from tests.binding_support import make_binding
from tests.endpoint_files import point_config
from tests.fake_openai import FakeOpenAI
from tests.loop_ports import make_ports
from tests.loopkit import make_config, run_loop

KEY = "sk-room-only-7f3a9c"
CAPS = ModelCapabilities(65536, 4096, False, False, False)


@pytest.fixture(autouse=True)
def _no_mapping(monkeypatch):
    monkeypatch.delenv(LOCALHOST_ENV, raising=False)


@pytest.fixture
def home():
    """방이 시작한 서버 — env 로 준 것처럼 models.json 에 없다."""
    with FakeOpenAI("home-key", {"start-model": 65536}) as server:
        yield server


@pytest.fixture
def other():
    with FakeOpenAI(KEY) as server:
        yield server


class Room:
    def __init__(self, tmp_path, home, dialect="json_fc", **server) -> None:
        self.renderer = WebRenderer(session_dir=str(tmp_path / "s"))
        credentials = Credentials("home-key")
        self.binding = make_binding(
            create_provider("openai", home.url, credentials),
            CAPS,
            model="start-model",
            base_url=home.url,
            credentials=credentials,
            dialect=dialect,
        )
        self.server = WebServer(
            self.renderer,
            token="full",
            ctx=ContextManager(tmp_path / "s", binding=self.binding),
            binding=self.binding,
            **server,
        )
        self.client = TestClient(
            create_app(self.server), base_url="http://localhost", cookies={}
        )
        #: 받은 응답 전부 — 키가 없는지 본다
        self.answers: list[str] = []

    def post(self, path: str, body: dict, token: str = "full"):
        r = self.client.post(f"{path}?token={token}", json=body)
        self.answers.append(r.text)
        return r

    def add(self, address: str, key: str = KEY, model: str = ""):
        return self.post(
            "/api/models", {"base_url": address, "api_key": key, "model": model}
        )

    def choose(self, name: str) -> dict:
        return self.post("/api/knobs/model", {"value": name}).json()

    def knob(self) -> dict:
        r = self.client.get("/api/knobs?token=full")
        self.answers.append(r.text)
        return next(k for k in r.json()["knobs"] if k["name"] == "model")


@pytest.fixture
def room(tmp_path, home):
    return Room(tmp_path, home)


class TestAdd:
    def test_the_only_model_is_added_and_used(self, room, other):
        r = room.add(other.url + "/")
        name = f"real-model @ {other.host}"
        assert r.status_code == 200 and r.json()["ok"] is True
        assert r.json()["value"] == name and r.json()["badge"] == "real-model"
        state = room.knob()
        assert state["options"] == ["start-model", name] and state["value"] == name
        assert state["context_window"] == 65536 and state["dialect"] == "json_fc"
        target = room.binding.target
        assert (target.base_url, target.model) == (other.url, "real-model")
        assert target.provider.base_url == other.url
        assert target.provider.credentials.api_key == KEY
        # 뒤의 프로브가 models.json 을 채우지 않게 능력은 모두 정해져 있다
        assert target.capabilities.supports_vision is False
        assert target.capabilities.supports_grammar is False

    def test_several_models_are_offered(self, room):
        with FakeOpenAI(KEY, {"a": 65536, "b": 32768}) as server:
            r = room.add(server.url)
            assert r.status_code == 409 and r.json()["models"] == ["a", "b"]
            assert "Choose one" in r.json()["detail"]
            r = room.add(server.url, model="c")
            assert r.status_code == 409 and r.json()["models"] == ["a", "b"]
            assert 'no model "c"' in r.json()["detail"]
            assert room.knob()["options"] == [
                "start-model"
            ]  # 아직 아무것도 안 바뀌었다
            assert room.add(server.url, model=" b ").status_code == 200
        assert room.binding.model == "b"
        assert room.binding.capabilities.context_window == 32768

    @pytest.mark.parametrize("key, said", [("wrong", "refused"), ("", "asks for")])
    def test_a_wrong_or_missing_key(self, room, other, key, said):
        r = room.add(other.url, key)
        assert r.status_code == 400 and r.json()["models"] == []
        assert said in r.json()["detail"] and "HTTP 401" in r.json()["detail"]
        assert room.binding.model == "start-model"
        assert room.add(other.url).status_code == 200  # 실패는 기억하지 않는다

    def test_an_unreachable_server(self, room, monkeypatch):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        said = room.add(f"http://localhost:{port}/v1", model="m").json()["detail"]
        assert said == (
            f"Cannot reach a model server at localhost:{port}: connection refused."
        )
        monkeypatch.setenv(LOCALHOST_ENV, "127.0.0.1")
        said = room.add(f"http://localhost:{port}/v1").json()["detail"]
        assert f"127.0.0.1:{port}: connection refused." in said
        assert "--add-host" in said and "0.0.0.0" in said

    def test_a_window_below_the_minimum(self, room):
        with FakeOpenAI(KEY, {"small": 8192}) as server:
            r = room.add(server.url)
        assert r.status_code == 400 and "below the 16,384 minimum" in r.json()["detail"]
        assert room.binding.model == "start-model"

    def test_a_server_that_does_not_list_its_models(self, room):
        with FakeOpenAI(KEY, {"hidden": 65536}, lists=False) as server:
            r = room.add(server.url)
            assert r.status_code == 400
            assert "does not list its models" in r.json()["detail"]
            assert "end in /v1" in r.json()["detail"]
            assert room.add(server.url, model="hidden").status_code == 200
        assert room.binding.model == "hidden"

    @pytest.mark.parametrize("data", [None, 3, {"a": 1}])
    def test_a_model_list_of_another_shape(self, room, other, monkeypatch, data):
        """목록을 못 읽은 것이다 — 이름을 주면 간다."""
        monkeypatch.setattr(
            other, "_get", lambda http: fake_openai._send(http, 200, {"data": data})
        )
        assert room.add(other.url).status_code == 400
        assert room.add(other.url, model="real-model").status_code == 200

    def test_a_model_that_does_not_answer(self, room):
        with FakeOpenAI(KEY, chats=False) as server:
            r = room.add(server.url)
        assert r.status_code == 400
        assert "did not answer a test message" in r.json()["detail"]
        assert room.binding.model == "start-model"

    @pytest.mark.parametrize(
        "address",
        [
            "",
            "localhost:8000/v1",
            "ftp://host/v1",
            "http://",
            "http://host:port/v1",
            f"http://user:{KEY}@host/v1",
            f"user:{KEY}@host/v1",
            f"https://host/v1?key={KEY}",
        ],
    )
    def test_an_address_that_cannot_be_right(self, room, address):
        r = room.add(address, "")
        assert r.status_code == 400 and KEY not in r.text
        assert r.json()["detail"].startswith("The address ")

    @pytest.mark.parametrize("key", [f"{KEY}\nx", f"{KEY} x", f"{KEY}é"])
    def test_a_key_that_no_header_can_hold(self, room, other, key):
        """HTTP 층까지 가면 그 오류 문구가 헤더 값을 싣는다."""
        r = room.add(other.url, key)
        assert r.status_code == 400 and KEY not in r.text
        assert "API key" in r.json()["detail"] and other.asked == []

    @pytest.mark.parametrize(
        "body", [[{"api_key": KEY}], KEY, None, {"api_key": [KEY]}]
    )
    def test_a_request_of_another_shape_is_not_echoed(self, room, body):
        r = room.post("/api/models", body)
        assert r.status_code == 400 and KEY not in r.text

    def test_the_dialect_of_the_room_stays(self, tmp_path, home, other):
        """``native_fc`` 방의 더한 모델은 함수 호출을 API 로 한다 — 방언은 모델이 아니라 방의 것이다."""
        room = Room(tmp_path, home, dialect="native_fc")
        assert room.add(other.url).status_code == 200
        assert room.knob()["dialect"] == "native_fc"
        result = _run(room)
        assert result.success and "Answer of real-model." in result.output

    def test_the_same_address_and_model_replaces_the_old_one(self, room, other):
        room.add(other.url)
        first = room.binding.target
        other.key = "sk-new"
        assert room.add(other.url, "sk-new").status_code == 200
        assert room.knob()["options"] == ["start-model", first.label]
        assert room.binding.credentials.api_key == "sk-new"

    def test_another_path_of_the_same_server_has_its_own_name(self, room, other):
        room.add(other.url)
        first = room.binding.target
        second = replace(first, base_url=f"http://{other.host}/v2")
        room.binding.add(second)
        room.binding.add(second)
        assert list(room.binding.added) == [
            first.label,
            f"real-model @ http://{other.host}/v2",
        ]
        room.choose(first.label)
        assert room.binding.base_url == other.url

    def test_not_without_the_token_and_not_for_spectators(self, tmp_path, home, other):
        room = Room(tmp_path, home, view_token="watch")
        body = {"base_url": other.url, "api_key": KEY}
        assert room.client.post("/api/models", json=body).status_code == 401
        assert room.post("/api/models", body, token="watch").status_code == 403
        foreign = {"Origin": "http://evil.example"}
        r = room.client.post("/api/models?token=full", json=body, headers=foreign)
        assert r.status_code == 403
        assert other.asked == [] and room.binding.model == "start-model"


class TestSwitchBack:
    def test_to_the_start_model_and_again(self, room, home, other):
        """시작 모델은 models.json 에 없다 (env 로 시작한 방)."""
        start = room.binding.target
        added = room.add(other.url).json()["value"]
        assert room.choose("start-model")["value"] == "start-model"
        assert room.binding.target is start
        state = room.choose(added)
        assert state["ok"] and state["value"] == added
        assert room.binding.base_url == other.url
        assert room.choose("nope")["ok"] is False
        assert room.binding.base_url == other.url

    def test_a_registered_model_is_on_the_start_server(
        self, room, home, other, tmp_path, monkeypatch
    ):
        entry = {"context_window": 40000, "dialect": "json_fc"}
        point_config(
            monkeypatch,
            tmp_path / "cfg",
            models={"t": {"registered": entry}},
            use="t",
        )
        room.add(other.url)
        assert room.choose("registered")["ok"]
        target = room.binding.target
        assert (target.model, target.base_url) == ("registered", home.url)
        assert target.credentials.api_key == "home-key" and target.label == ""


def test_localhost_means_the_computer_of_the_person(monkeypatch):
    """컨테이너에서만(docker/start.py 가 이름을 줄 때), 폼의 주소에만."""
    assert _address("http://localhost:8000/v1/") == "http://localhost:8000/v1"
    monkeypatch.setenv(LOCALHOST_ENV, "host.docker.internal")
    for typed, used in {
        "http://localhost:8000/v1": "http://host.docker.internal:8000/v1",
        "http://127.0.0.1/v1": "http://host.docker.internal/v1",
        "https://[::1]:9/x": "https://host.docker.internal:9/x",
        "http://10.0.0.5:8000/v1": "http://10.0.0.5:8000/v1",
    }.items():
        assert _address(typed) == used


class TestNothingIsKept:
    def test_no_file_changes_and_the_key_is_nowhere(
        self, tmp_path, home, other, monkeypatch, capfd
    ):
        """저장된 서버가 있는 방 — 그 칸에 같은 이름의 엔트리가 있어도 채우거나 더하지 않는다."""
        cfg, mdl = point_config(
            monkeypatch,
            tmp_path / "home",
            endpoints={"t": {"provider": "openai", "base_url": home.url}},
            models={"t": {"real-model": {"context_window": 99999}}},
            use="t",
        )
        before = cfg.read_bytes(), mdl.read_bytes()
        room = Room(tmp_path, home)
        conn = WebConnection(id="c")
        room.renderer.hub.register(conn)
        name = room.add(other.url).json()["value"]
        room.add(other.url, "wrong-key-1b2c")
        with FakeOpenAI(KEY, {"x": 1, "y": 2}) as several:
            room.add(several.url)
        assert _run(room).success
        room.choose("start-model")
        room.choose(name)

        assert (cfg.read_bytes(), mdl.read_bytes()) == before
        assert sorted(p.name for p in cfg.parent.iterdir()) == [
            "config.json",
            "models.json",
        ]
        events = []
        while not conn.queue.empty():
            events.append(conn.queue.get())
        assert any(e == "knob" and d["value"] == name for e, d in events)
        out = capfd.readouterr()
        seen = [
            *room.answers,
            repr(events),
            repr(list(room.renderer.hub.sticky_items())),
            repr(room.binding),
            out.out,
            out.err,
            *(p.read_text(errors="replace") for p in _files(tmp_path)),
        ]
        assert len(_files(tmp_path)) > 2 and any("real-model" in s for s in seen)
        for secret in (KEY, "wrong-key-1b2c"):
            assert not [s[:200] for s in seen if secret in s]

    @pytest.mark.parametrize("how", ["refused", "broken stream"])
    def test_a_server_that_repeats_the_key_in_its_error(
        self, room, home, other, tmp_path, capfd, how
    ):
        """오류 문구는 카드·기록에 남고 다음 요청에 실린다 — 모델을 바꾼 뒤에는 다른 서버에."""
        conn = WebConnection(id="c")
        room.renderer.hub.register(conn)
        room.add(other.url)
        if how == "refused":
            other.key = "a-new-key-9f8e"
        else:
            other.breaks = True
        assert not _run(room).success
        room.choose("start-model")
        assert _run(room).success
        events = []
        while not conn.queue.empty():
            events.append(conn.queue.get())
        out = capfd.readouterr()
        files = [p.read_text(errors="replace") for p in _files(tmp_path)]
        seen = [repr(events), out.out, out.err, *files, *home.bodies]
        assert home.bodies and any("***" in s for s in seen)
        assert not [s[:200] for s in seen if KEY in s]

    def test_the_start_model_is_not_detected_again(
        self, room, home, other, monkeypatch
    ):
        """스킬·프로파일이 시작 모델의 이름을 적은 때 — 능력은 시작할 때 안다."""
        room.add(other.url)
        asked = len(home.asked)
        pinned = room.binding.pinned("start-model")
        assert pinned.target is room.binding.home
        assert pinned.dialect is room.binding.dialect
        assert len(home.asked) == asked

    def test_a_pinned_model_stays_on_the_start_server(
        self, room, home, other, tmp_path, monkeypatch
    ):
        """프로파일·스킬의 ``model:`` 은 시작 서버의 이름이다 — 더한 서버에 묻지도, 그 답을 시작 서버의 칸에 적지도
        않는다."""
        home.models["pinned"] = 50000
        monkeypatch.setattr("agent_cli.dialects._override", "json_fc")
        room.add(other.url)
        asked = len(other.asked)
        target = room.binding.pinned("pinned").target
        assert (target.base_url, target.model) == (home.url, "pinned")
        assert target.capabilities.context_window == 50000
        assert len(other.asked) == asked
        assert room.binding.pinned("real-model") is room.binding  # 지금 쓰는 모델

    def test_the_model_of_a_profile_is_looked_up_on_the_start_server(
        self, room, home, other
    ):
        home.models["only-at-home"] = 50000
        room.add(other.url)
        asked = len(other.asked)
        registry = AgentRegistry(None, runtime={"binding": room.binding})
        look = registry._model_unavailable
        assert look("only-at-home", "p") == ""
        assert "real-model" in look("real-model", "p")
        assert len(other.asked) == asked

    def test_the_status_file_names_what_a_restart_can_use(self, room, other):
        """보드는 status.json 의 노브 값을 다음 부팅의 플래그로 돌려준다 — 더한 모델은 그 부팅이 모른다."""
        status = room.server.renderer._status_dir / "status.json"
        name = room.add(other.url).json()["value"]
        assert json.loads(status.read_text())["knobs"]["model"] == "start-model"
        assert room.knob()["value"] == name

    def test_an_agent_does_not_record_the_name(self, room, other, tmp_path):
        """명단(agents.json)에 더한 모델의 이름을 적으면 되살린 방이 시작 서버에서 그 이름을 찾는다."""
        for add, recorded in ((False, "start-model"), (True, "")):
            if add:
                room.add(other.url)
            reg = AgentRegistry(tmp_path / str(add), runtime={"binding": room.binding})
            reg._worker = lambda *a: None
            key, error = reg.spawn(name="a1")
            assert not error and reg._agents[key].model == recorded


def _run(room, **attrs):
    ports = make_ports()
    return run_loop(
        query="hi", ports=ports, ctx=room.server.ctx, binding=room.binding, **attrs
    )


# ── 서버·키·모델·능력은 함께만 바뀐다 ───────────────────────────


def test_a_switch_while_a_call_runs(room, home, other, tmp_path):
    """도는 호출은 옛 서버에서 끝나고, 같은 런의 다음 호출이 새 서버로 간다 — 각 서버는 자기 키와 모델만 본다."""
    home.answers = [json.dumps([{"action": "shell", "command": "echo from-tool"}])]
    home.go.clear()
    done = {}
    run = threading.Thread(
        target=lambda: done.update(result=_run(room, active_tools=["shell"]))
    )
    run.start()
    assert home.arrived.wait(10)
    assert room.add(other.url).status_code == 200  # 턴이 돌아도 거절하지 않는다
    assert not other.arrived.is_set()
    home.go.set()
    run.join(20)
    assert done["result"].success and "Answer of real-model." in done["result"].output
    assert {(key, model) for _, key, model in home.asked} == {
        ("Bearer home-key", "start-model")
    }
    assert {(key, model or "real-model") for _, key, model in other.asked} == {
        (f"Bearer {KEY}", "real-model")
    }


class _Restless(ModelBinding):
    """읽을 때마다 그 사이 누가 모델을 바꾼 것처럼 **새** `ModelTarget` 을 준다 — 두 번 읽는 호출은 반드시 섞인다."""

    target = property(lambda self: self.fresh(), lambda self, value: None)


def test_no_call_mixes_two_targets():
    """본 호출, 요약의 두 모양, ✨ 생성: 호출이 받은 공급자·모델·능력은 한 `ModelTarget` 의 것이다."""
    seen: list[tuple[int, str, int]] = []
    numbers = itertools.count(1)
    said = json.dumps([{"action": "complete", "result": "ok"}])

    def fresh(self) -> ModelTarget:
        n = next(numbers)

        def call(**kw):
            seen.append((n, kw["model"], kw["capabilities"].context_window))
            return LLMResponse(content=said, stop_reason="stop")

        return ModelTarget(
            provider=SimpleNamespace(call=call),
            provider_name="openai",
            base_url=f"http://{n}/v1",
            credentials=Credentials(),
            model=str(n),
            capabilities=ModelCapabilities(65536 + n, 1000, False, False, False),
        )

    _Restless.fresh = fresh
    binding = _Restless(None, dialect=get_dialect("json_fc"))
    cfg = make_config(binding=binding, tools_list=[])
    caller = LLMCaller(cfg, LoopState(), ctx=None, prompt=SystemPromptSvc(cfg, None))
    message = [{"role": "user", "content": "x"}]
    assert run_loop(query="hi", ports=make_ports(), binding=binding).success
    caller._llm_compact_summarize(message)
    caller._llm_compact_summarize(message, shape="boundary")
    generate_directive_section("common", "be brief", "", binding=binding)
    assert len({n for n, _, _ in seen}) == 4  # 네 호출이 저마다 다른 것을 읽었다
    assert seen == [(n, str(n), 65536 + n) for n, _, _ in seen]


def test_connect_does_not_touch_the_room(other):
    """확인은 수십 초 걸릴 수 있다 — 그동안 방은 옛 모델로 돈다. 바꾸는 것은 `ModelBinding.add` 하나다."""
    target = connect(other.url, KEY, "")
    assert target.label == f"real-model @ {other.host}"
    assert KEY not in repr(target)


def _files(root):
    return [p for p in root.rglob("*") if p.is_file()]
