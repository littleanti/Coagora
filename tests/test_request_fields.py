"""모든 요청에 더 싣는 필드 (``+pt.39``) — models.json ``request_fields`` 와 ``AGENT_CLI_REQUEST_FIELDS``.

중계 서버에서 공급자를 하나로 고정하는 것이 쓰임새라, 하나라도 빠지면 다른 공급자가 답한다: 그래서 본 호출·옆 호출·
프로브마다 **서버가 받은 본문**(`tests.fake_openai`)을 본다. env 의 것은 방이 시작한 모델에만 간다.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import typer
from rich.console import Console

import agent_cli.main as m
from agent_cli import config, model_check
from agent_cli.context.manager import ContextManager
from agent_cli.loop.llm import LLMCaller
from agent_cli.loop.prompt import SystemPromptSvc
from agent_cli.loop.state import LoopState
from agent_cli.providers import capabilities as _caps
from agent_cli.providers import create_provider
from agent_cli.providers.capabilities import (
    ModelCapabilities,
    ModelEntryError,
    _build_from_entry,
    caps_to_entry,
)
from agent_cli.providers.credentials import Credentials
from agent_cli.providers.room_model import LOCALHOST_ENV, connect
from agent_cli.web.directives import generate_directive_section
from tests.binding_support import make_binding
from tests.endpoint_files import point_config, point_package
from tests.fake_openai import FakeOpenAI
from tests.loop_ports import make_ports
from tests.loopkit import make_config, run_loop

FIELDS = {
    "provider": {"only": ["baidu"], "allow_fallbacks": False},
    "reasoning": {"enabled": False},
}
ENV = "AGENT_CLI_REQUEST_FIELDS"
CAPS = ModelCapabilities(65536, 4096, False, False, False)


def _has(body: dict | str) -> bool:
    body = json.loads(body) if isinstance(body, str) else body
    return {k: body.get(k) for k in FIELDS} == FIELDS


@pytest.fixture
def home():
    with FakeOpenAI("home-key", {"start": 65536, "second": 65536}) as server:
        yield server


@pytest.fixture
def boot(tmp_path, monkeypatch, home):
    """env 만으로 하는 부트(Docker 이미지처럼) — ``boot(필드)`` 가 세션의 바인딩을 준다."""
    con = Console(width=10_000, record=True, color_system=None)
    monkeypatch.setattr(m, "console", con)
    monkeypatch.setattr("agent_cli.dialects._override", "json_fc")
    monkeypatch.setenv("AGENT_CLI_NO_INPUT", "1")
    for name in ("AGENT_CLI_ENDPOINT", "AGENT_CLI_PROVIDER", LOCALHOST_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_CLI_BASE_URL", home.url)
    monkeypatch.setenv("AGENT_CLI_API_KEY", "home-key")
    point_config(monkeypatch, tmp_path / "user", package=False)
    model_check._cache.clear()

    def start(fields=None):
        if fields is None:
            monkeypatch.delenv(ENV, raising=False)
        else:
            raw = fields if isinstance(fields, str) else json.dumps(fields)
            monkeypatch.setenv(ENV, raw)
        provider, caps, model, url, credentials, _name, endpoint = m._setup_provider(
            "", "start", None, None, quiet=True, explicit=True
        )
        binding = make_binding(
            provider,
            caps,
            model=model,
            base_url=url,
            credentials=credentials,
            dialect="json_fc",
        )
        binding.endpoint = endpoint or ""
        return binding

    start.said = con.export_text
    yield start
    model_check._cache.clear()


def _turn(binding, tmp_path):
    ctx = ContextManager(tmp_path / "session", binding=binding)
    result = run_loop(query="hi", ports=make_ports(), ctx=ctx, binding=binding)
    assert result.success, result.output
    return ctx


class TestTheEntry:
    def test_read_and_written_back(self):
        caps = _build_from_entry({"context_window": 32768, "request_fields": FIELDS})
        assert caps.request_fields == FIELDS
        assert caps_to_entry(caps)["request_fields"] == FIELDS
        for plain in ({"context_window": 32768}, {"request_fields": None}):
            caps = _build_from_entry(plain)
            assert caps.request_fields is None
            assert "request_fields" not in caps_to_entry(caps)

    @pytest.mark.parametrize(
        "value, said",
        [
            ([1], "must be a JSON object, got list"),
            ("provider", "must be a JSON object, got str"),
            (True, "must be a JSON object, got bool"),
            ({"stream": False, "top_k": 1}, "must not hold stream (not allowed here)"),
            ({"tools": [], "model": "x"}, "must not hold model, tools (not allowed"),
            ({"n": 2}, "must not hold n (not allowed"),  # 두 답이 한 글에 섞인다
            ({"models": ["other"]}, "must not hold models (not allowed"),
            ({"preset": "@preset/x"}, "must not hold preset (not allowed"),
            ({"top_k": float("nan")}, "must not hold NaN or Infinity"),
            ({"a": {"b": [float("inf")]}}, "must not hold NaN or Infinity"),
        ],
    )
    def test_a_value_that_cannot_be_used(self, value, said):
        with pytest.raises(ModelEntryError) as e:
            _build_from_entry({"request_fields": value})
        assert str(e.value).startswith(f"models.json: request_fields {said}")

    @pytest.mark.parametrize(
        "name",
        # 목록에서 가져오지 않고 적는다 — 가져오면 목록에서 키가 빠져도 통과한다
        [
            "model",
            "models",
            "preset",
            "n",
            "messages",
            "stream",
            "stream_options",
            "tools",
            "tool_choice",
            "max_tokens",
            "max_completion_tokens",
            "guided_grammar",
        ],
    )
    def test_every_key_of_the_program_is_refused(self, name):
        with pytest.raises(ModelEntryError, match=f"must not hold {name} "):
            _build_from_entry({"request_fields": {name: None}})

    def test_the_boot_ends_with_the_reason(self, boot, tmp_path, monkeypatch, home):
        """저장된 서버의 엔트리 — 종료 2. env 는 그 서버로 가지 않는다."""

        def saved(fields):
            monkeypatch.setattr(config, "_current", config._UNSET)
            entry = {"context_window": 65536, "request_fields": fields}
            point_config(
                monkeypatch,
                tmp_path / "saved",
                endpoints={"s": {"base_url": home.url, "api_key": "home-key"}},
                models={"s": {"start": entry}},
                package=False,
            )

        saved(["baidu"])
        with pytest.raises(typer.Exit) as e:
            boot()
        assert e.value.exit_code == 2
        assert "models.json: request_fields must be a JSON object" in boot.said()
        saved({"top_k": 7})
        assert boot(FIELDS).capabilities.request_fields == {"top_k": 7}


class TestTheBody:
    def _binding(self, home, fields=FIELDS):
        credentials = Credentials("home-key")
        return make_binding(
            create_provider("openai", home.url, credentials),
            replace(CAPS, request_fields=fields),
            model="start",
            base_url=home.url,
            credentials=credentials,
            dialect="json_fc",
        )

    def test_the_call_the_side_calls_and_a_child_run(self, home, tmp_path):
        binding = self._binding(home)
        ctx = _turn(binding, tmp_path)
        cfg = make_config(binding=binding, tools_list=[])
        caller = LLMCaller(cfg, LoopState(), ctx=ctx, prompt=SystemPromptSvc(cfg, None))
        message = [{"role": "user", "content": "x"}]
        home.answers = ["a summary", "a summary"]
        caller._llm_compact_summarize(message)
        caller._llm_compact_summarize(message, shape="boundary")
        assert binding.pinned("start") is binding  # 서브에이전트가 받는 바인딩
        generate_directive_section("common", "be brief", "", binding=binding)
        assert len(home.bodies) == 3 and all(map(_has, home.bodies))
        assert len(home.probes) == 1 and _has(home.probes[0])  # 스트림이 아닌 ✨ 호출

    def test_nothing_is_added_without_them(self, home, tmp_path):
        _turn(self._binding(home, None), tmp_path)
        assert not set(json.loads(home.bodies[0])) & set(FIELDS)

    def test_what_the_user_wrote_wins_over_the_knobs(self, home, tmp_path):
        binding = self._binding(home, {"temperature": 0.25})
        binding.target = replace(
            binding.target, capabilities=replace(binding.capabilities, temperature=0.9)
        )
        _turn(binding, tmp_path)
        assert json.loads(home.bodies[0])["temperature"] == 0.25

    def test_a_later_image_probe_has_them(self, home, monkeypatch):
        """``supports_vision`` 이 없는 엔트리는 첫 그림 때 묻는다."""
        monkeypatch.setattr(_caps, "_vision_probed", {})
        binding = self._binding(home)
        caps = replace(binding.capabilities, supports_vision=None)
        binding.target = replace(binding.target, capabilities=caps)
        _caps.binding_sees_images(binding)
        assert home.probes and all(map(_has, home.probes))

    def test_anthropic_does_not_send_them(self, monkeypatch):
        sent = []

        def post(url, json=None, **kw):
            sent.append(json)
            raise RuntimeError("stop here")

        monkeypatch.setattr("agent_cli.providers.anthropic.requests.post", post)
        monkeypatch.setattr(_caps.requests, "post", post)
        monkeypatch.setattr(_caps, "_vision_probed", {})
        provider = create_provider("anthropic", "http://a/v1", Credentials("k"))
        caps = replace(CAPS, request_fields=FIELDS, supports_vision=None)
        with pytest.raises(RuntimeError):
            provider.call([{"role": "user", "content": "x"}], "s", "m", caps)
        _caps.vision_support(
            caps, provider.capability_transport, "http://a/v1", "m", Credentials("k")
        )
        assert len(sent) == 2 and not any(set(FIELDS) & set(body) for body in sent)


class TestTheEnvironment:
    def test_every_probe_and_the_calls_of_the_start_model(self, boot, home, tmp_path):
        binding = boot(FIELDS)
        assert binding.capabilities.request_fields == FIELDS
        assert len(home.probes) >= 4 and all(map(_has, home.probes))
        _turn(binding, tmp_path)
        assert home.bodies and all(map(_has, home.bodies))

    def test_not_set_or_empty(self, boot, home):
        for nothing in (None, "  "):
            assert boot(nothing).capabilities.request_fields is None
        assert not any(set(FIELDS) & set(body) for body in home.probes)

    @pytest.mark.parametrize(
        "raw, said",
        [
            ("{provider: baidu}", f"{ENV} is not valid JSON: "),
            ('["baidu"]', f"{ENV} must be a JSON object, got list"),
            ('{"max_tokens": 5}', f"{ENV} must not hold max_tokens (not allowed here)"),
            ('{"top_k": NaN}', f"{ENV} must not hold NaN or Infinity"),
            ('{"a": [-1e999]}', f"{ENV} must not hold NaN or Infinity"),
        ],
    )
    def test_a_wrong_value_ends_the_boot(self, boot, home, raw, said):
        with pytest.raises(typer.Exit) as e:
            boot(raw)
        assert e.value.exit_code == 2 and said in boot.said()
        assert home.probes == []

    def test_a_model_added_in_the_room_does_not_get_them(self, boot, home, tmp_path):
        """다른 서버다 — 확인하는 프로브에도, 그 뒤의 호출에도 없다. 시작 모델로 돌아가면 다시 실린다."""
        binding = boot(FIELDS)
        with FakeOpenAI("k") as other:
            binding.add(connect(other.url, "k", ""))
            _turn(binding, tmp_path)
            assert other.probes and other.bodies
            sent = [*other.probes, *map(json.loads, other.bodies)]
            assert not any(set(FIELDS) & set(body) for body in sent)
        assert binding.switch("start") == ""
        _turn(binding, tmp_path)
        assert home.bodies and all(map(_has, home.bodies))

    def test_another_model_of_the_start_server_does_not_get_them(self, boot, home):
        """프로파일의 ``model:`` — 고정한 공급자가 그 모델을 갖고 있다는 보장이 없다."""
        binding = boot(FIELDS)
        home.probes.clear()
        assert binding.pinned("second").capabilities.request_fields is None
        assert home.probes and not any(map(_has, home.probes))

    def test_they_replace_the_key_of_a_packaged_entry(
        self, boot, home, tmp_path, monkeypatch
    ):
        """서버 없는 실행이 읽는 표는 패키지의 것뿐 — env 가 통째로 이기고, 다른 모델에 갔다 와도 그대로다."""
        entry = {"context_window": 65536, "request_fields": {"top_k": 1}}
        entry["dialect"] = "json_fc"
        point_package(
            monkeypatch, tmp_path, {"start": entry, "second": {"dialect": "json_fc"}}
        )
        assert boot().capabilities.request_fields == {"top_k": 1}
        binding = boot(FIELDS)
        assert binding.capabilities.request_fields == FIELDS
        assert binding.switch("second") == ""
        assert binding.capabilities.request_fields is None
        assert binding.switch("start") == ""
        assert binding.capabilities.request_fields == FIELDS

    def test_a_detected_model_is_not_saved_with_them(self, home, tmp_path, monkeypatch):
        """프로브는 이 키를 채우지 않는다 — 사용자만 적는다."""
        _cfg, models = point_config(
            monkeypatch,
            tmp_path,
            endpoints={"s": {"base_url": home.url}},
            use="s",
            package=False,
        )
        caps = _caps.get_capabilities(
            "start", "openai", home.url, Credentials("home-key"), FIELDS
        )
        assert caps.request_fields is None and all(map(_has, home.probes))
        assert "request_fields" not in models.read_text(encoding="utf-8")


def test_the_row_says_who_answered_and_what_it_cost(boot, home, tmp_path):
    home.adds = {
        "provider": "Baidu",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 5,
            "prompt_tokens_details": {"cached_tokens": 60},
            "cost": 3.9e-07,  # 실제로 받은 크기 — 0 으로 반올림하면 안 된다
        },
    }
    ctx = _turn(boot(FIELDS), tmp_path)
    text = (ctx.session_dir / "turns.jsonl").read_text(encoding="utf-8")
    row = json.loads(text.splitlines()[0])
    assert (row["served_by"], row["cost_usd"]) == ("Baidu", 3.9e-07)
    assert (row["input_tokens"], row["cache_read_input_tokens"]) == (40, 60)
