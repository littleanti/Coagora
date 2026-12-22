"""F7 `+pt.15` — web 의 병렬 턴 (docs/parallel-turns/PORT_DESIGN.md F7).

`+pt.13`·`+pt.14` 가 턴을 열고 턴에 제 것을 주었다면, 여기서 사람이 그것에 닿는다. 고정하는 것:

- 옵션: ``web --concurrency-contract serial|parallel``(기본 serial)·``--max-concurrent-turns N``(기본 4, 1 이상 — 병렬일
  때만 본다, 직렬은 무시). 병렬이면 주지 않은 ``--lock-scope`` 가 conflict 다(준 값이 이긴다). run 에는 둘 다 없다.
- 부트 배선(실제 ``web()`` 을 uvicorn 직전까지): 직렬은 `MainActor` 그대로, 병렬은 그 상한의 `TurnsActor`. 사람의 말이
  그 사람의 턴이 되어 ``main-<턴>`` 스레드에서 돈다. "Stop everything" 은 모든 턴을 멈춘다. 끄면 턴이 모두 닫힌다.
- 화면: ``worker_state`` 는 직렬이면 ``{busy}`` 그대로, 병렬이면 ``{busy, active_turns, pending_turns, opened_turns}``
  (``opened_turns`` 는 F8 ``+pt.16``). status.json 의
  ``active_turns`` 는 0 이면 없다. 턴마다 렌더러 스코프 하나(``kind="turn"``), 확인 카드는 그 턴의 이름표, 📋 띠는 주인마다의
  장부의 합.
- 완료 시험(벤치 ``e2_hol`` 의 축소판): 두 사람 — B 의 첫 모델 호출은 A 의 턴 길이와 무관하다. A 의 턴은 B 의 첫 호출을
  본 뒤에야 끝나므로(사건으로 묶었다 — 시계를 재지 않는다) 병렬이 아니면 그 호출은 오지 않는다. 직렬은 반대로 B 가
  A 의 턴이 끝난 뒤에만 부른다.

모든 기다림에 시한이 있다(``_BOUND`` — 넘으면 실패; 정상이면 사건이 곧 선다).
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from agent_cli.instance_file import read_status_file, write_status_file
from agent_cli.post.office import SYSTEM, Turn
from agent_cli.providers.base import LLMResponse
from agent_cli.providers.capabilities import ModelCapabilities
from agent_cli.pump import MainActor, TurnsActor
from agent_cli.render.web import WebRenderer
from agent_cli.render.web_hub import WebConnection
from agent_cli.tools import effect_lock
from agent_cli.web.surface import WebSurface
from tests.binding_support import make_binding
from tests.test_parallel_pump import _complete_all
from tests.test_web_command import _option_help

#: 모든 기다림의 시한(초)
_BOUND = 20
CAPS = ModelCapabilities(
    context_window=32768, max_output_tokens=4096, supports_thinking=False
)


def _until(pred, what: str) -> None:
    end = time.monotonic() + _BOUND
    while not pred():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.005)


# ── 옵션 ────────────────────────────────────────────────────────


class TestConcurrencyOptionValidation:
    """부트(`_bootstrap_provider`)에서 끊어 옵션의 판정만 본다 — 종료 코드 7 은 판정을 지나 부트에 닿았다는 뜻."""

    def _invoke(self, tmp_path, monkeypatch, *args):
        import typer
        from typer.testing import CliRunner

        import agent_cli.main as m

        def boot_stops_here(*a, **k):
            raise typer.Exit(7)

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(m, "_bootstrap_provider", boot_stops_here)
        return CliRunner().invoke(m.app, ["web", "--no-browser", *args])

    def test_an_unknown_contract_exits_2_before_anything(self, tmp_path, monkeypatch):
        r = self._invoke(
            tmp_path,
            monkeypatch,
            "--concurrency-contract",
            "refuse",
            "--lock-scope",
            "workspace",
        )
        assert r.exit_code == 2, r.output
        assert (
            "unknown concurrency contract 'refuse' "
            "(expected: serial | reject | parallel)" in r.output
        )
        assert effect_lock.get_scope() == "off"  # 락 범위보다 먼저 판정한다

    @pytest.mark.parametrize("cap", ["0", "-3"])
    def test_a_parallel_cap_below_one_exits_2(self, tmp_path, monkeypatch, cap):
        r = self._invoke(
            tmp_path,
            monkeypatch,
            "--concurrency-contract",
            "parallel",
            "--max-concurrent-turns",
            cap,
        )
        assert r.exit_code == 2, r.output
        assert f"--max-concurrent-turns must be at least 1, got {cap}" in r.output

    def test_the_cap_is_ignored_with_serial(self, tmp_path, monkeypatch):
        r = self._invoke(tmp_path, monkeypatch, "--max-concurrent-turns", "0")
        assert r.exit_code == 7, r.output

    @pytest.mark.parametrize(
        ("args", "scope"),
        [
            ((), "off"),
            (("--concurrency-contract", "serial"), "off"),
            (("--concurrency-contract", "reject"), "off"),
            (("--concurrency-contract", "parallel"), "conflict"),
            (("--concurrency-contract", "parallel", "--lock-scope", "off"), "off"),
            (
                ("--concurrency-contract", "parallel", "--lock-scope", "workspace"),
                "workspace",
            ),
            (("--lock-scope", "conflict"), "conflict"),
        ],
    )
    def test_parallel_defaults_the_lock_scope_to_conflict(
        self, tmp_path, monkeypatch, args, scope
    ):
        r = self._invoke(tmp_path, monkeypatch, *args)
        assert r.exit_code == 7, r.output
        assert effect_lock.get_scope() == scope

    def test_run_takes_neither_option(self):
        import inspect

        import agent_cli.main as m

        params = inspect.signature(m.run).parameters
        assert "concurrency_contract" not in params
        assert "max_concurrent_turns" not in params
        contracts = _option_help("web", "--concurrency-contract")
        assert "serial | reject | parallel" in contracts
        assert "Ignored with serial and reject" in _option_help(
            "web", "--max-concurrent-turns"
        )


# ── 부트 배선 ───────────────────────────────────────────────────


class _Provider:
    """턴의 스레드(``main-<턴>``)로 그 턴의 소유자를 찾아 그의 대본 한 걸음 — 없으면 `complete`. 부른 차례를
    ``calls`` 에 ``(소유자, 스레드 이름)`` 으로 적는다. 직렬은 턴이 없어 소유자가 ""다."""

    def __init__(self, scripts: dict | None = None):
        self.post = None
        self.scripts = {k: list(v) for k, v in (scripts or {}).items()}
        self.calls: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def owner_of_this_thread(self) -> str:
        tid = threading.current_thread().name.removeprefix("main-")
        if self.post is None:
            return ""
        return {t.id: t.owner for t in self.post.turns()}.get(tid, "")

    def call(self, messages, system, model, capabilities, **kw):
        owner = self.owner_of_this_thread()
        with self._lock:
            self.calls.append((owner, threading.current_thread().name))
            script = self.scripts.get(owner) or []
            step = script.pop(0) if script else _complete_all(f"{owner} done")
        out = step(messages, kw)
        return out if isinstance(out, LLMResponse) else LLMResponse(content=out)

    def called(self, owner: str) -> bool:
        with self._lock:
            return any(o == owner for o, _ in self.calls)


class _Web:
    """부팅한 ``web`` 의 살아 있는 것들 — 서버·앱·조립(`WiredSession`)."""

    def __init__(self, provider: _Provider):
        self.provider = provider
        self.server = None
        self.app = None
        self.wired = None
        self.error: BaseException | None = None

    @property
    def renderer(self) -> WebRenderer:
        return self.server.renderer

    @property
    def pump(self):
        return self.wired.pump

    def say(self, conn: str, text: str, nickname: str) -> dict:
        self.renderer.hub.set_nickname(conn, nickname)
        return self.server.enqueue(conn, text)

    def events(self, name: str) -> list[dict]:
        """지금까지 나간 ``name`` 이벤트 — 늦게 붙은 뷰어가 받는 재생(버퍼 + 스티키)으로 읽는다."""
        snap = self.renderer.hub.register(WebConnection(id=f"probe-{time.monotonic()}"))
        return [d for e, d in snap if e == name]

    def client(self) -> TestClient:
        return TestClient(self.app, base_url="http://localhost")


def _boot(tmp_path, monkeypatch, scenario, *args, scripts=None) -> _Web:
    """``agent-cli web <args>`` 를 끝까지 부팅해 uvicorn 이 서빙할 자리에서 ``scenario(web)`` 를 돌리고, 돌아오면 실제
    종료 경로(서버 종료 → main 상자 닫기 → 워커 정리 → 세션 저장)를 탄다. 신호 처리기를 거는 부트라 메인 스레드에서
    돈다 — 시나리오가 uvicorn 의 자리를 차지한다. 시나리오의 실패는 종료 뒤에 다시 던진다."""
    import uvicorn
    from typer.testing import CliRunner

    import agent_cli.main as main_mod
    import agent_cli.runtime as runtime_mod
    import agent_cli.web.server as server_mod
    from agent_cli.render import get_renderer, set_renderer

    web = _Web(_Provider(scripts))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        main_mod,
        "_bootstrap_provider",
        lambda *a, **k: make_binding(provider=web.provider, capabilities=CAPS),
    )
    real_create_app = server_mod.create_app

    def spy_create_app(server):
        web.server = server
        web.provider.post = server.main_input.post
        web.app = real_create_app(server)
        return web.app

    monkeypatch.setattr(server_mod, "create_app", spy_create_app)
    real_wire = runtime_mod.wire_session

    def spy_wire(*a, **k):
        web.wired = real_wire(*a, **k)
        return web.wired

    monkeypatch.setattr(runtime_mod, "wire_session", spy_wire)

    def serve(_self, sockets=None):
        try:
            _until(lambda: web.wired is not None, "the worker wires the session")
            scenario(web)
        except BaseException as exc:
            web.error = exc

    monkeypatch.setattr(uvicorn.Server, "run", serve)
    before = get_renderer()
    try:
        result = CliRunner().invoke(
            main_mod.app,
            ["web", "--no-browser", "--host", "127.0.0.1", "--port", "0", *args],
            catch_exceptions=False,
        )
    finally:
        set_renderer(before)
    if web.error is not None:
        raise web.error
    assert result.exit_code == 0, result.output
    return web


def _held_until(release: threading.Event, started: threading.Event):
    """모델 호출 하나를 ``release`` 까지 붙든다 — 들어오면 ``started``."""

    def step(messages, kw):
        started.set()
        assert release.wait(_BOUND), "the held call was never released"
        return _complete_all("held done")(messages, kw)

    return step


def _held_until_stopped(started: threading.Event):
    def step(messages, kw):
        started.set()
        _until(kw["interrupt_check"], "the stop")
        return LLMResponse(content="", stop_reason="interrupted")

    return step


class TestSerialContractBuildsNothing:
    def test_serial_is_the_serial_pump_and_worker_state_is_busy_only(
        self, tmp_path, monkeypatch
    ):
        seen: dict = {}

        def scenario(web):
            seen["pump"] = type(web.pump)
            web.say("conn-a", "hello", "ann")
            _until(lambda: web.provider.called(""), "the run calls the model")
            _until(
                lambda: (
                    web.renderer.hub.sticky_payload("worker_state") == {"busy": False}
                ),
                "the run ends",
            )
            seen["states"] = web.events("worker_state")
            seen["turn_scopes"] = [
                d for d in web.events("scope_start") if d.get("kind") == "turn"
            ]

        web = _boot(tmp_path, monkeypatch, scenario)
        assert seen["pump"] is MainActor
        assert web.provider.calls == [("", "agent-loop")]
        assert seen["states"] == [{"busy": False}]
        assert seen["turn_scopes"] == []
        assert effect_lock.get_scope() == "off"


class TestParallelDispatcherWiring:
    @pytest.mark.parametrize(
        ("args", "cap"), [((), 4), (("--max-concurrent-turns", "2"), 2)]
    )
    def test_the_contract_builds_the_turns_actor_with_the_cap(
        self, tmp_path, monkeypatch, args, cap
    ):
        seen: dict = {}

        def scenario(web):
            seen["pump"] = web.pump

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            *args,
        )
        assert type(seen["pump"]) is TurnsActor
        assert seen["pump"]._turns.max_concurrent == cap
        assert effect_lock.get_scope() == "conflict"


class TestQueuedMessageBecomesATurn:
    def test_a_persons_words_run_in_that_persons_turn_and_the_screen_shows_it(
        self, tmp_path, monkeypatch
    ):
        release, started = threading.Event(), threading.Event()
        seen: dict = {}

        def scenario(web):
            item = web.say("conn-a", "TASK-A first line\nsecond", "ann")
            assert started.wait(_BOUND)
            (turn,) = web.server.main_input.post.turns()
            seen["turn"] = turn
            seen["item"] = item
            _until(
                lambda: (
                    web.renderer.hub.sticky_payload("worker_state")
                    == {
                        "busy": True,
                        "active_turns": 1,
                        "pending_turns": 0,
                        "opened_turns": 1,
                    }
                ),
                "worker_state shows the open turn",
            )
            # status.json 은 스티키 다음에 쓰인다 — 그 파일 자체를 기다린다
            _until(
                lambda: (
                    (read_status_file(web.renderer._status_dir) or {}).get(
                        "active_turns"
                    )
                    == 1
                ),
                "status.json carries the open turn",
            )
            release.set()
            _until(
                lambda: (
                    web.renderer.hub.sticky_payload("worker_state")
                    == {
                        "busy": False,
                        "active_turns": 0,
                        "pending_turns": 0,
                        "opened_turns": 1,
                    }
                ),
                "the turn closes",
            )
            _until(
                lambda: (
                    "active_turns"
                    not in (
                        read_status_file(web.renderer._status_dir)
                        or {"active_turns": 1}
                    )
                ),
                "status.json drops active_turns",
            )
            seen["scopes"] = [
                d
                for d in web.events("scope_start") + web.events("scope_end")
                if d.get("kind") == "turn"
            ]
            seen["bubbles"] = web.events("user_message")

        web = _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            scripts={"conn-a": [_held_until(release, started)]},
        )
        turn = seen["turn"]
        assert turn.owner == "conn-a"
        assert web.provider.calls[0] == ("conn-a", f"main-{turn.id}")
        start, end = seen["scopes"]
        assert start["task_id"] == end["task_id"] == turn.id
        assert start["label"] == "TASK-A first line"
        assert start["agent"] == f"main · {turn.id} · ann"
        assert end["success"] is True
        # 말풍선은 그 턴의 카드 안이다
        (bubble,) = [b for b in seen["bubbles"] if "TASK-A" in str(b)]
        assert bubble["task_id"] == turn.id

    def test_stop_everything_stops_every_turn(self, tmp_path, monkeypatch):
        started = {k: threading.Event() for k in ("conn-a", "conn-b")}
        seen: dict = {}

        def scenario(web):
            web.say("conn-a", "TASK-A", "ann")
            web.say("conn-b", "TASK-B", "bob")
            assert started["conn-a"].wait(_BOUND) and started["conn-b"].wait(_BOUND)
            r = web.client().post(
                f"/api/stop?token={web.server.token}",
                json={"scope": "all", "viewer": "cat-1"},
            )
            seen["response"] = r.json()
            _until(lambda: web.server.main_input.post.turns() == (), "both turns stop")
            seen["by"] = [d["stopped_by"] for d in web.events("scope_end")]

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            scripts={
                "conn-a": [_held_until_stopped(started["conn-a"])],
                "conn-b": [_held_until_stopped(started["conn-b"])],
            },
        )
        assert seen["response"] == {"stopped": True, "agents": []}
        assert seen["by"] == ["cat-1", "cat-1"]

    def test_a_person_past_the_limit_waits_and_is_counted(self, tmp_path, monkeypatch):
        """상한 1 — B 의 명령은 A 의 턴이 닫히기를 기다리고 ``pending_turns`` 로 보인다."""
        release, started = threading.Event(), threading.Event()
        seen: dict = {}

        def scenario(web):
            web.say("conn-a", "TASK-A", "ann")
            assert started.wait(_BOUND)
            web.say("conn-b", "/help", "bob")
            _until(
                lambda: (
                    web.renderer.hub.sticky_payload("worker_state")
                    == {
                        "busy": True,
                        "active_turns": 1,
                        "pending_turns": 1,
                        "opened_turns": 1,
                    }
                ),
                "B waits for a slot",
            )
            seen["b_ran_before_release"] = any(
                "/help" in str(d) for d in web.events("user_message")
            )
            release.set()
            _until(
                lambda: any("/help" in str(d) for d in web.events("user_message")),
                "B's command runs in its own turn",
            )
            _until(lambda: web.server.main_input.post.turns() == (), "turns close")

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            "--max-concurrent-turns",
            "1",
            scripts={"conn-a": [_held_until(release, started)]},
        )
        assert seen["b_ran_before_release"] is False

    def test_a_report_at_the_limit_waits_counted_and_opens_its_persons_turn(
        self, tmp_path, monkeypatch
    ):
        """상한 1 — 사람의 말 없이 B 의 작업 보고(``main:conn-b``)가 main 상자에 서면 ``pending_turns`` 가 오르고(메일의
        알림 — `AgentRegistry.on_pending_change`), 자리가 나 그 보고가 B 의 턴을 열면 내린다."""
        release_a, started_a = threading.Event(), threading.Event()
        release_b, started_b = threading.Event(), threading.Event()
        seen: dict = {}

        def state():
            return web_box["web"].renderer.hub.sticky_payload("worker_state")

        web_box: dict = {}

        def scenario(web):
            web_box["web"] = web
            web.say("conn-a", "TASK-A", "ann")
            assert started_a.wait(_BOUND)
            _until(
                lambda: (
                    state()
                    == {
                        "busy": True,
                        "active_turns": 1,
                        "pending_turns": 0,
                        "opened_turns": 1,
                    }
                ),
                "A's turn is open",
            )
            seen["delivered"] = web.server.agent_registry.deliver(
                "main:conn-b",
                mail={"kind": "job", "output": "job #9 finished", "success": True},
                text="job #9 finished",
                author="job",
            )
            _until(
                lambda: (
                    state()
                    == {
                        "busy": True,
                        "active_turns": 1,
                        "pending_turns": 1,
                        "opened_turns": 1,
                    }
                ),
                "the report waits for a slot and is counted",
            )
            release_a.set()
            assert started_b.wait(_BOUND)
            _until(
                lambda: (
                    state()
                    == {
                        "busy": True,
                        "active_turns": 1,
                        "pending_turns": 0,
                        "opened_turns": 2,
                    }
                ),
                "the report's turn opened and the count fell",
            )
            seen["turns"] = web.server.main_input.post.turns()
            release_b.set()
            _until(lambda: web.server.main_input.post.turns() == (), "turns close")

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            "--max-concurrent-turns",
            "1",
            scripts={
                "conn-a": [_held_until(release_a, started_a)],
                "conn-b": [_held_until(release_b, started_b)],
            },
        )
        assert seen["delivered"] == ""
        assert [t.owner for t in seen["turns"]] == ["conn-b"]


class TestShutdownDrainsTheTurns:
    def test_closing_the_server_waits_for_the_turns(self, tmp_path, monkeypatch):
        release, started = threading.Event(), threading.Event()
        seen: dict = {}

        def scenario(web):
            web.say("conn-a", "TASK-A", "ann")
            assert started.wait(_BOUND)
            seen["web"] = web
            # 서버가 내려가는 동안 그 턴이 풀린다 — 종료는 턴을 기다린다
            threading.Timer(0.05, release.set).start()

        web = _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            scripts={"conn-a": [_held_until(release, started)]},
        )
        assert web.server.main_input.post.turns() == ()
        assert not [t for t in threading.enumerate() if t.name.startswith("main-t-")]


# ── 완료 시험: 앞사람의 긴 턴이 뒷사람을 막지 않는다 (e2_hol 축소) ─────


class TestHeadOfLine:
    def _scripts(self, b_called: threading.Event, outcome: dict, wait_s: float):
        """A 의 첫 호출은 B 의 첫 호출을 기다린다(``wait_s`` 까지) — 본 것을 ``outcome`` 에 적고 끝난다."""

        def a_waits_for_b(messages, kw):
            outcome["b_during_a"] = b_called.wait(wait_s)
            return _complete_all("A done")(messages, kw)

        def b_first(messages, kw):
            b_called.set()
            return _complete_all("B done")(messages, kw)

        return a_waits_for_b, b_first

    def test_b_gets_its_first_token_while_a_is_still_running(
        self, tmp_path, monkeypatch
    ):
        b_called, outcome = threading.Event(), {}
        a_step, b_step = self._scripts(b_called, outcome, _BOUND)

        def scenario(web):
            web.say("conn-a", "long task", "ann")
            _until(lambda: web.provider.called("conn-a"), "A calls the model")
            web.say("conn-b", "quick question", "bob")
            _until(lambda: "b_during_a" in outcome, "A's turn ends")
            _until(lambda: web.server.main_input.post.turns() == (), "turns close")

        web = _boot(
            tmp_path,
            monkeypatch,
            scenario,
            "--concurrency-contract",
            "parallel",
            scripts={"conn-a": [a_step], "conn-b": [b_step]},
        )
        # B 의 첫 호출은 A 의 호출이 돌아오기 전이다 — A 의 턴 길이(무한정)와 무관하다
        assert outcome["b_during_a"] is True
        assert [o for o, _ in web.provider.calls] == ["conn-a", "conn-b"]

    def test_serially_b_waits_for_a(self, tmp_path, monkeypatch):
        """대조 — 직렬은 모델을 부르는 워커가 하나라 B 의 호출은 A 의 호출이 돌아온 뒤다(B 의 말은 A 의 런이 턴 경계에서
        받거나 다음 런이 연다). A 는 B 를 0.2 초만 기다린다: 그 안에 오지 않는 것은 시계가 아니라 구조(워커 하나) 때문이므로
        시한은 시험의 길이만 정한다."""
        b_called, outcome = threading.Event(), {}
        a_step, b_step = self._scripts(b_called, outcome, 0.2)
        steps = iter([a_step, b_step])

        def scenario(web):
            web.provider.scripts[""] = [lambda m, kw: next(steps)(m, kw)] * 2
            web.say("conn-a", "long task", "ann")
            _until(lambda: web.provider.called(""), "A calls the model")
            web.say("conn-b", "quick question", "bob")
            _until(b_called.is_set, "B calls the model")

        _boot(tmp_path, monkeypatch, scenario)
        assert outcome["b_during_a"] is False


# ── 화면 (부트 없이) ────────────────────────────────────────────


class TestActiveTurns:
    def test_worker_state_is_unchanged_until_the_counts_arrive(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.worker_busy()
        assert r.hub.sticky_payload("worker_state") == {"busy": True}
        r.turn_counts(2, 1, 3)
        assert r.hub.sticky_payload("worker_state") == {
            "busy": True,
            "active_turns": 2,
            "pending_turns": 1,
            "opened_turns": 3,
        }
        r.worker_idle()
        assert r.hub.sticky_payload("worker_state") == {
            "busy": False,
            "active_turns": 2,
            "pending_turns": 1,
            "opened_turns": 3,
        }

    def test_the_same_counts_are_not_sent_twice(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        conn = WebConnection(id="v")
        r.hub.register(conn)
        while not conn.queue.empty():
            conn.queue.get()
        r.turn_counts(1, 0, 1)
        r.turn_counts(1, 0, 1)
        got = []
        while not conn.queue.empty():
            got.append(conn.queue.get())
        assert [e for e, _ in got if e == "worker_state"] == ["worker_state"]

    def test_status_carries_active_turns_only_when_some_are_open(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.turn_counts(2, 0, 2)
        assert read_status_file(tmp_path)["active_turns"] == 2
        r.turn_counts(0, 3, 2)
        assert "active_turns" not in read_status_file(tmp_path)
        assert "opened_turns" not in read_status_file(tmp_path)

    def test_a_late_viewer_gets_the_counts(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.turn_counts(1, 2, 4)
        snap = r.hub.register(WebConnection(id="late"))
        assert (
            "worker_state",
            {"busy": False, "active_turns": 1, "pending_turns": 2, "opened_turns": 4},
        ) in snap

    def test_the_status_file_writer(self, tmp_path):
        write_status_file(tmp_path, busy=True, awaiting_input=False, viewers=0)
        assert "active_turns" not in read_status_file(tmp_path)
        write_status_file(
            tmp_path, busy=True, awaiting_input=False, viewers=0, active_turns=3
        )
        assert read_status_file(tmp_path)["active_turns"] == 3


class TestBroadcastQueue:
    def test_the_counts_go_out_with_the_queue_only_for_a_box_with_turns(self):
        from agent_cli.turns import TurnRegistry
        from agent_cli.web.server import WebServer

        r = WebRenderer()
        server = WebServer(r, token="t")
        server.enqueue("conn-a", "hi")
        assert (
            r.hub.sticky_payload("worker_state") is None
        )  # 직렬 — 턴 수를 내지 않는다
        TurnRegistry(server.main_input.post, "main", max_concurrent=1)
        server.enqueue("conn-b", "hi")
        assert r.hub.sticky_payload("worker_state") == {
            "busy": False,
            "active_turns": 0,
            "pending_turns": 2,
            "opened_turns": 0,
        }


class TestPendingTurnsFollowTheBox:
    def test_mail_at_the_cap_is_counted_without_any_words_and_uncounted_when_its_turn_opens(
        self, tmp_path
    ):
        """웹의 배선(`main.web` — 사람의 말은 `MainInput.on_change`, 메일은 `AgentRegistry.on_pending_change`, 둘 다
        `WebServer.broadcast_queue`) 그대로: 상한이 찬 동안 에이전트의 메일(무소유 — 시스템 턴)과 사람의 작업 보고가 서면
        ``pending_turns`` 가 오르고, 자리가 나 그 봉투가 턴을 열면 내린다. 한 스레드라 사건 순서 그대로다."""
        from agent_cli.subagent.agents_live import AgentRegistry
        from agent_cli.turns import TurnRegistry
        from agent_cli.web.server import WebServer
        from tests.test_agents_live import make_runner
        from tests.test_wake_queries_table import _workerless

        r = WebRenderer()
        server = WebServer(r, token="t")
        mi = server.main_input
        reg = AgentRegistry(
            tmp_path,
            runtime={"model": "m", "timeout": 5},
            runner=make_runner(),
            post=mi.post,
        )
        reg.on_pending_change = server.broadcast_queue
        turns = TurnRegistry(mi.post, "main", max_concurrent=1)

        def counts():
            state = r.hub.sticky_payload("worker_state")
            return state["active_turns"], state["pending_turns"]

        try:
            _workerless(reg, "a")
            mi.enqueue("conn-a", "TASK-A", origin_turn="")
            a, _ = mi.wait_to_open_turn(turns, timeout=0)
            assert counts() == (1, 0)
            reg.message_to_main("a", "which file?", expects_reply=True)
            assert counts() == (1, 1)  # 에이전트의 메일 — 시스템 턴을 기다린다
            reg.deliver(
                "main:conn-b",
                mail={"kind": "job", "output": "done", "success": True},
                text="done",
                author="job",
            )
            assert counts() == (1, 2)  # B 의 작업 보고 — B 의 턴을 기다린다
            mi.close_turn(turns, a.id)
            assert counts() == (0, 2)
            turn, _ = mi.wait_to_open_turn(turns, timeout=0)
            assert turn.owner == SYSTEM  # 먼저 온 것부터
            assert counts() == (1, 1)
        finally:
            reg.shutdown_all()


class _StepProbe:
    """렌더러의 한 걸음 락 대역 — 스레드 ``who`` 가 들어오려 할 때 그 걸음이 이미 쥐여 있었는지 적는다."""

    def __init__(self, lock, who: str) -> None:
        self._lock, self._who = lock, who
        self.tried = threading.Event()
        self.held_when_tried: bool | None = None

    def __enter__(self):
        if threading.current_thread().name == self._who:
            self.held_when_tried = self._lock.locked()
            self.tried.set()
        self._lock.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self._lock.release()


def _hold_publish(r: WebRenderer, sticky: str, who: str):
    """스레드 ``who`` 의 ``sticky`` 내기(`set_sticky`)를 풀어 줄 때까지 붙든다 — ``(풀기, 들어왔다)``."""
    gate, entered = threading.Event(), threading.Event()
    real = r.set_sticky

    def set_sticky(name, event, payload, **kw):
        if name == sticky and threading.current_thread().name == who:
            entered.set()
            assert gate.wait(_BOUND)
        return real(name, event, payload, **kw)

    r.set_sticky = set_sticky
    return gate, entered


class TestStickyStepsAreOneStep:
    """여러 스레드가 내는 스티키는 뜨고 내는 일이 한 걸음이다(docs/ARCHITECTURE.md "읽기와 내기가 한 걸음") — 먼저 뜬
    값이 나중에 나가 새 값을 덮지 않는다. 한 스레드(Q)가 뜬 값을 내는 중에 붙들고, 다른 스레드(P)가 그 걸음에 들어오려
    할 때 Q 가 아직 그 걸음을 쥐고 있는지 보고, 둘을 마저 돌린 뒤 마지막 값이 사실과 같은지 본다."""

    def test_worker_state_counts_do_not_overwrite_a_later_busy(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.turn_counts(0, 1, 0)  # 한 사람이 자리를 기다린다
        step = _StepProbe(r._worker_state_step, "P")
        r._worker_state_step = step
        gate, entered = _hold_publish(r, "worker_state", "Q")
        # Q — 대기열 걸음이 턴 수를 떴다(busy 는 아직 거짓)
        q = threading.Thread(target=lambda: r.turn_counts(1, 0, 1), name="Q")
        # P — 펌프가 턴을 열며 바쁨을 낸다
        p = threading.Thread(target=r.worker_busy, name="P")
        try:
            q.start()
            assert entered.wait(_BOUND)
            p.start()
            assert step.tried.wait(_BOUND)
            assert (
                step.held_when_tried is True
            )  # Q 의 내기가 끝나기 전에는 P 가 뜨지 않는다
        finally:
            gate.set()
            q.join(_BOUND)
            if p.ident is not None:
                p.join(_BOUND)
        assert r.hub.sticky_payload("worker_state") == {
            "busy": True,
            "active_turns": 1,
            "pending_turns": 0,
            "opened_turns": 1,
        }

    def test_worker_state_counts_do_not_overwrite_a_later_idle(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.worker_busy()
        r.turn_counts(1, 0, 1)  # 마지막 턴 하나가 돈다
        step = _StepProbe(r._worker_state_step, "P")
        r._worker_state_step = step
        gate, entered = _hold_publish(r, "worker_state", "Q")
        # Q — 그 턴이 닫혀 대기열 걸음이 턴 수를 떴다(busy 는 아직 참)
        q = threading.Thread(target=lambda: r.turn_counts(0, 0, 1), name="Q")
        # P — 방이 한가해져 펌프가 한가함을 낸다. 그 걸음에 들어오려 하거나(걸음이 있으면 Q 를 기다린다) 걸음 없이
        # 다 냈으면 진행한다 — 어느 쪽이든 Q 를 풀어 준 뒤의 마지막 값을 본다
        p = threading.Thread(
            target=lambda: (r.worker_idle(), step.tried.set()), name="P"
        )
        try:
            q.start()
            assert entered.wait(_BOUND)
            p.start()
            assert step.tried.wait(_BOUND)
        finally:
            gate.set()
            q.join(_BOUND)
            if p.ident is not None:
                p.join(_BOUND)
        assert r.hub.sticky_payload("worker_state") == {
            "busy": False,
            "active_turns": 0,
            "pending_turns": 0,
            "opened_turns": 1,
        }
        # Q 의 내기가 끝나기 전에는 P 가 뜨지 않는다
        assert step.held_when_tried is True

    @pytest.mark.parametrize(
        "b_ends",
        [
            # B 의 런이 모두 닫고 끝났고(빈 장부) B 의 턴이 닫힌다
            lambda r: (
                r.open_items(_snap(), owner="main:conn-b"),
                r.close_open_items("main:conn-b"),
            ),
            # B 의 턴이 회신을 기다리는 항목을 든 채 닫힌다
            lambda r: r.close_open_items("main:conn-b"),
        ],
        ids=["empty-then-close", "close-with-items"],
    )
    def test_a_closed_turns_items_do_not_come_back(self, tmp_path, b_ends):
        r = WebRenderer(session_dir=str(tmp_path))
        r.open_items(_snap("u-1"), owner="main:conn-a")
        r.open_items(_snap("u-2"), owner="main:conn-b")
        step = _StepProbe(r._open_items_step, "P")
        r._open_items_step = step
        gate, entered = _hold_publish(r, "open_items", "Q")
        # Q — A 의 턴 경계가 띠를 떴다(B 의 u-2 가 아직 있다)
        q = threading.Thread(
            target=lambda: r.open_items(_snap("u-1", "n-3"), owner="main:conn-a"),
            name="Q",
        )
        p = threading.Thread(target=lambda: b_ends(r), name="P")
        try:
            q.start()
            assert entered.wait(_BOUND)
            p.start()
            assert step.tried.wait(_BOUND)
            assert step.held_when_tried is True
        finally:
            gate.set()
            q.join(_BOUND)
            if p.ident is not None:
                p.join(_BOUND)
        assert [it["id"] for it in r.hub.sticky_payload("open_items")["items"]] == [
            "u-1",
            "n-3",
        ]


def _snap(*ids, left=3):
    return {
        "items": [{"id": i, "turns": 1} for i in ids],
        "budget": {"left": left, "total": 3},
    }


class TestOpenItemsUnion:
    @pytest.mark.parametrize(
        ("origin_turn", "kwargs"),
        [("", {}), ("t-3", {"owner": "main:conn-a"})],
    )
    def test_a_turn_hands_its_ledger_over_as_its_persons(
        self, monkeypatch, origin_turn, kwargs
    ):
        """런 쪽(`dispatch.show_open_items`) — 턴의 런은 장부를 그 사람(일 주인)의 것으로 넘기고, 턴 없는 런(직렬)은
        예전 그대로 주인 없이 넘긴다."""
        from types import SimpleNamespace

        import agent_cli.render as render_mod
        from agent_cli.loop.dispatch import show_open_items

        got = []
        monkeypatch.setattr(
            render_mod,
            "get_renderer",
            lambda: SimpleNamespace(open_items=lambda *a, **k: got.append((a, k))),
        )
        cfg = SimpleNamespace(
            kind=SimpleNamespace(owns_main_view=True),
            origin_turn=origin_turn,
            work_owner="main:conn-a",
        )
        state = SimpleNamespace(
            turn=2, ledger=SimpleNamespace(snapshot=lambda turn: {"turn": turn})
        )
        show_open_items(cfg, state)
        assert got == [(({"turn": 2},), kwargs)]

    def test_serial_is_the_snapshot_as_it_was(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.open_items(_snap("u-1", left=2))
        assert r.hub.sticky_payload("open_items") == {
            "items": [{"id": "u-1", "turns": 1, "hidx": None}],
            "budget": {"left": 2, "total": 3},
        }

    def test_serial_keeps_the_budget_of_an_empty_snapshot(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.open_items(_snap("u-1", left=2))
        r.open_items(_snap(left=1))
        assert r.hub.sticky_payload("open_items") == {
            "items": [],
            "budget": {"left": 1, "total": 3},
        }

    def test_an_owner_with_nothing_open_does_not_pin_the_budget(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.open_items(_snap("u-1", left=3), owner="main:conn-a")
        r.open_items(_snap(left=0), owner="main:conn-b")
        assert r.hub.sticky_payload("open_items")["budget"] == {"left": 3, "total": 3}

    def test_a_closed_turns_items_leave_the_band(self, tmp_path):
        """턴이 닫히면(`WebSurface.turn_ended`) 그 턴 런의 장부가 띠에서 빠진다 — 항목도, 예산의 최소도."""
        r = WebRenderer(session_dir=str(tmp_path))
        surface = WebSurface(
            renderer=r,
            server=MagicMock(),
            ctx=None,
            binding=None,
            dispatch=lambda *a: False,
        )
        a, b = Turn("t-1", "conn-a"), Turn("t-2", "conn-b")
        surface.turn_began(a, {"message": {"text": "A"}}, threading.Event())
        surface.turn_began(b, {"message": {"text": "B"}}, threading.Event())
        r.open_items(_snap("u-1", left=3), owner="main:conn-a")
        r.open_items(_snap("r-2", left=1), owner="main:conn-b")
        assert r.hub.sticky_payload("open_items")["budget"]["left"] == 1
        surface.turn_ended(b)
        assert r.hub.sticky_payload("open_items") == {
            "items": [{"id": "u-1", "turns": 1, "hidx": None}],
            "budget": {"left": 3, "total": 3},
        }
        assert read_status_file(tmp_path)["open_items"]["ids"] == ["u-1"]
        surface.turn_ended(a)
        assert r.hub.sticky_payload("open_items")["items"] == []
        assert "open_items" not in read_status_file(tmp_path)

    def test_closing_an_owner_without_items_sends_nothing(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.open_items(_snap("u-1"), owner="main:conn-a")
        conn = WebConnection(id="v")
        r.hub.register(conn)
        while not conn.queue.empty():
            conn.queue.get()
        r.close_open_items("main:conn-b")
        assert conn.queue.empty()

    def test_the_band_is_the_union_of_each_owners_last_snapshot(self, tmp_path):
        r = WebRenderer(session_dir=str(tmp_path))
        r.open_items(_snap("u-1", left=3), owner="main:conn-a")
        r.open_items(_snap("u-2", "r-3", left=1), owner="main:conn-b")
        r.open_items(_snap("u-4", left=2), owner="main:conn-a")  # A 의 다음 런
        payload = r.hub.sticky_payload("open_items")
        assert [it["id"] for it in payload["items"]] == ["u-4", "u-2", "r-3"]
        assert payload["budget"] == {"left": 1, "total": 3}
        r.open_items(_snap(left=3), owner="main:conn-b")  # B 가 모두 닫았다
        assert [it["id"] for it in r.hub.sticky_payload("open_items")["items"]] == [
            "u-4"
        ]
        assert read_status_file(tmp_path)["open_items"]["ids"] == ["u-4"]


class TestTurnScopesAndConfirmLabels:
    def _surface(self, renderer):
        return WebSurface(
            renderer=renderer,
            server=MagicMock(),
            ctx=None,
            binding=None,
            dispatch=lambda *a: False,
        )

    @pytest.mark.parametrize(
        ("owner", "item", "label"),
        [
            (SYSTEM, None, "⚙ system"),
            ("user:alice", None, "alice"),
            ("user", None, "user"),
            # 사람의 지금 별명 — 말에 적힌(보낼 때의) 별명이 아니라
            ("conn-a", {"text": "hi", "nickname": "ann"}, "zed"),
            ("conn-a", None, "zed"),  # 우편이 연 턴 — 지금 별명
            # 끊긴 접속 — 말의 별명
            ("conn-x", {"text": "hi", "nickname": "ann"}, "ann"),
            ("conn-x", None, "?"),
        ],
    )
    def test_the_turn_card_names_the_turn_and_its_owner(self, owner, item, label):
        r = WebRenderer()
        r.hub.set_nickname("conn-a", "zed")
        surface = self._surface(r)
        turn = Turn("t-7", owner)
        surface.turn_began(
            turn, {"message": item} if item else {"mail": {}}, threading.Event()
        )
        surface.turn_ended(turn)
        snap = r.hub.register(WebConnection(id="v"))
        (start,) = [d for e, d in snap if e == "scope_start"]
        (end,) = [d for e, d in snap if e == "scope_end"]
        assert start["kind"] == end["kind"] == "turn"
        assert start["agent"] == f"main · t-7 · {label}"
        assert start["label"] == ("hi" if item else "mail")
        assert end["duration_s"] >= 0
        assert not r.in_nested_render()  # 스코프를 닫았다

    def test_the_turn_card_carries_the_turns_duration(self, monkeypatch):
        import agent_cli.web.surface as surface_mod

        clock = [100.0, 102.5]
        monkeypatch.setattr(
            surface_mod,
            "time",
            SimpleNamespace(
                monotonic=lambda: clock.pop(0) if len(clock) > 1 else clock[0]
            ),
        )
        r = WebRenderer()
        surface = self._surface(r)
        turn = Turn("t-3", "conn-a")
        surface.turn_began(turn, {"message": {"text": "hi"}}, threading.Event())
        surface.turn_ended(turn)
        snap = r.hub.register(WebConnection(id="v"))
        (end,) = [d for e, d in snap if e == "scope_end"]
        assert end["duration_s"] == 2.5

    def test_the_turn_card_is_kept_for_resume(self, tmp_path):
        import json

        r = WebRenderer(session_dir=str(tmp_path))
        surface = self._surface(r)
        turn = Turn("t-2", "user:alice")
        surface.turn_began(turn, {"message": {"text": "do it"}}, threading.Event())
        surface.turn_ended(turn)
        lines = [
            json.loads(x)
            for x in (tmp_path / "scopes.jsonl").read_text("utf-8").splitlines()
        ]
        assert [(x["event"], x["task_id"], x["kind"]) for x in lines] == [
            ("scope_start", "t-2", "turn"),
            ("scope_end", "t-2", "turn"),
        ]

    def test_a_confirm_from_a_turn_carries_the_turn_cards_label(self):
        r = WebRenderer()
        surface = self._surface(r)
        turn = Turn("t-7", "user:alice")
        surface.turn_began(turn, {"message": {"text": "do it"}}, threading.Event())
        try:
            r.open_confirms(
                [
                    {"id": "c-1", "asker": "t-7", "label": "t-7"},
                    {"id": "c-2", "asker": "k1", "label": "explorer (k1)"},
                    {"id": "c-3", "asker": "main", "label": "main"},
                    {"id": "c-4", "asker": "t-99", "label": "t-99"},  # 모르는 턴
                ]
            )
        finally:
            surface.turn_ended(turn)
        labels = [c["label"] for c in r.hub.sticky_payload("open_confirms")["confirms"]]
        assert labels == ["main · t-7 · alice", "explorer (k1)", "main", "t-99"]


class TestRunHasNoTurns:
    def test_the_terminal_surface_takes_every_pump_hook_and_draws_no_turn(self):
        """`run` 에는 병렬 턴이 없다 — 터미널 표면은 펌프 표면의 모든 자리(턴 묶음 포함)를 갖되 턴에는 아무것도 하지 않는다."""
        from agent_cli.command_dispatch import _ConsoleSurface
        from agent_cli.pump import PumpSurface

        surface = _ConsoleSurface(result_file="", dispatch=lambda *a: False)
        hooks = {
            n
            for n, v in vars(PumpSurface).items()
            if not n.startswith("_") and callable(v)
        }
        assert {"turn_began", "turn_ended"} <= hooks <= set(dir(surface))
        turn = Turn("t-1", "user")
        assert (
            surface.turn_began(turn, {"message": {"text": "x"}}, threading.Event())
            is None
        )
        assert surface.turn_ended(turn) is None
