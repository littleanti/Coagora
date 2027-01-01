"""F12 `+pt.19` — 요청의 단계 기록: ``concurrency.jsonl`` 의 ``turn``·``room`` 줄 (docs/parallel-turns/PORT_DESIGN.md F12).

main 앞 사람의 말 하나가 줄 서고(``enqueue``) 런이 꺼내고(``dispatch``) 모델이 첫 토큰을 내고(``first_token``) 답이
나가는(``complete``) 때를 계약 셋 모두에서 같은 뜻으로 적는다. 고정하는 것:

- 직렬에서 도는 런에 합류한 말: ``dispatch`` 는 합류한 때(``joined: true``), ``first_token`` 은 합류한 **뒤** 첫 모델
  호출의 것, ``complete`` 는 그 번호를 든 답의 것이다. 런을 연 말의 첫 토큰은 다시 적지 않는다.
- 답이 나가지 않은 말은 ``complete`` 가 아니라 ``ended`` 와 까닭이다 — 정지·실패·답 없음·취소·예외.
- 줄에는 번호와 id 만 있다. 꺼져 있으면 파일도 칸도 없다. 모델이 받는 것은 켜든 끄든 같다.

차례는 사건으로 묶는다(시계로 재지 않는다): 붙든 호출은 테스트가 풀 때까지 돌아오지 않는다.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from agent_cli import concurrency_metrics, early_answers, item_ids
from agent_cli.loop.core import _why_unanswered
from agent_cli.main_input import MainInput
from agent_cli.providers.capabilities import caps_to_entry
from agent_cli.tools import effect_lock
from agent_cli.tools.result import ToolResult
from tests.test_parallel_pump import _call, _complete_all
from tests.test_web_parallel_turns import (
    _BOUND,
    _boot,
    _held_until,
    _held_until_stopped,
    _until,
)

METRICS = "--concurrency-metrics"


def _file(folder):
    return folder / concurrency_metrics.FILE_NAME


def _rows(web) -> list[dict]:
    """``turn`` 줄을 단계가 일어난 순서로 — 파일의 줄 순서는 약속이 아니다."""
    lines = _file(web.server.ctx.session_dir).read_text("utf-8").splitlines()
    rows = [r for r in map(json.loads, lines) if r["event"] == "turn"]
    return sorted(rows, key=lambda r: r["mono_ms"])


def _steps(rows, rid) -> list[str]:
    return [r["phase"] for r in rows if r.get("request") == rid]


def _at(rows, rid, phase) -> float:
    (row,) = [r for r in rows if r.get("request") == rid and r["phase"] == phase]
    return row["mono_ms"]


def _row(rows, rid, phase) -> dict:
    (row,) = [r for r in rows if r.get("request") == rid and r["phase"] == phase]
    return row


def _streams(step, kind: str = "text"):
    """대본 한 걸음에 스트림을 붙인다 — 첫 조각을 낸 뒤 그 걸음을 한다."""
    name = {
        "text": "on_chunk",
        "thinking": "on_thinking",
        "tool_call": "on_tool_call",
    }

    def run(messages, kw):
        kw[name[kind]]("a")
        kw["on_chunk"]("b")
        return step(messages, kw)

    return run


def _idle(web):
    _until(web.server.main_input.idle, "main waits for the next message")


class TestSerial:
    def test_a_message_that_joins_a_running_turn(self, tmp_path, monkeypatch):
        """A 의 첫 호출이 도는 동안 B 의 말이 온다 → 다음 턴 경계에 합류 → 둘째 호출이 둘 다 갚는다."""
        started, release = threading.Event(), threading.Event()
        seen: dict = {}

        def first(messages, kw):
            kw["on_chunk"]("x")
            started.set()
            assert release.wait(_BOUND)
            return _call("shell", command="true")

        def second(messages, kw):
            seen["before_second"] = _rows(seen["web"])
            return _streams(_complete_all("both"), "thinking")(messages, kw)

        def scenario(web):
            seen["web"] = web
            _idle(web)
            seen["a"] = web.say("conn-a", "TASK-A", "ann")["id"]
            assert started.wait(_BOUND)
            seen["b"] = web.say("conn-b", "TASK-B", "bob")["id"]
            release.set()
            _idle(web)
            seen["rows"] = _rows(web)

        _boot(tmp_path, monkeypatch, scenario, METRICS, scripts={"": [first, second]})
        rows, a, b = seen["rows"], seen["a"], seen["b"]
        whole = ["enqueue", "dispatch", "first_token", "complete"]
        assert _steps(rows, a) == whole and _steps(rows, b) == whole
        assert _row(rows, a, "dispatch")["joined"] is False
        assert _row(rows, b, "dispatch")["joined"] is True
        # 합류한 말의 첫 토큰은 둘째 호출의 것이다 — 둘째 호출이 시작할 때는 아직 없었다
        assert _steps(seen["before_second"], a) == whole[:3]
        assert _steps(seen["before_second"], b) == whole[:2]
        assert _row(rows, a, "first_token")["kind"] == "text"
        assert _row(rows, b, "first_token")["kind"] == "thinking"
        assert _at(rows, a, "first_token") < _at(rows, b, "enqueue")
        assert _at(rows, b, "dispatch") < _at(rows, b, "first_token")
        assert not any("turn" in r for r in rows)  # 직렬에는 턴이 없다
        assert _row(rows, b, "complete")["conn"] == "conn-b"
        assert concurrency_metrics._requests == {}

    @pytest.mark.parametrize("contract", ["serial", "reject"])
    def test_one_answer_at_a_time_never_overlaps(self, tmp_path, monkeypatch, contract):
        """A 의 한 호출이 답이면 B 는 A 의 답 뒤에 제 런을 연다(직렬) — 거절이면 그동안의 시도가 ``reject`` 로 남는다."""
        started, release = threading.Event(), threading.Event()
        seen: dict = {}

        def post(web):
            return web.client().post(
                "/api/input",
                params={"token": web.server.token},
                json={"kind": "chat", "content": "TASK-B", "conn_id": "conn-b"},
            )

        def scenario(web):
            _idle(web)
            web.say("conn-a", "TASK-A", "ann")
            assert started.wait(_BOUND)
            seen["first_try"] = post(web).status_code
            release.set()
            _idle(web)
            if contract == "reject":
                assert post(web).status_code == 200
            _until(lambda: len(web.provider.calls) == 2, "B's own call")
            _idle(web)
            seen["rows"] = _rows(web)

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            METRICS,
            "--concurrency-contract",
            contract,
            scripts={
                "": [
                    _streams(_held_until(release, started)),
                    _streams(_complete_all("B")),
                ]
            },
        )
        rows = seen["rows"]
        a, b = (r["request"] for r in rows if r["phase"] == "enqueue")
        assert _row(rows, b, "dispatch")["joined"] is False
        assert _at(rows, b, "dispatch") >= _at(rows, a, "complete")
        refusals = [r for r in rows if r["phase"] == "reject"]
        if contract == "serial":
            assert seen["first_try"] == 200 and refusals == []
            assert _at(rows, b, "enqueue") < _at(rows, a, "complete")
        else:
            assert seen["first_try"] == 409
            assert [r["conn"] for r in refusals] == ["conn-b"]
            assert "request" not in refusals[0]
            assert refusals[0]["mono_ms"] < _at(rows, a, "complete")
            assert _at(rows, b, "enqueue") > _at(rows, a, "complete")


class TestParallel:
    def test_two_turns_at_once_overlap_and_name_their_turns(
        self, tmp_path, monkeypatch
    ):
        a_in, b_in = threading.Event(), threading.Event()
        release = threading.Event()
        seen: dict = {}

        def scenario(web):
            a = web.say("conn-a", "TASK-A", "ann")["id"]
            b = web.say("conn-b", "TASK-B", "bob")["id"]
            assert a_in.wait(_BOUND) and b_in.wait(_BOUND)
            seen["held"] = _rows(web)
            release.set()
            _idle(web)
            seen.update(a=a, b=b, rows=_rows(web))

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            METRICS,
            "--concurrency-contract",
            "parallel",
            scripts={
                "conn-a": [_streams(_held_until(release, a_in))],
                "conn-b": [_streams(_held_until(release, b_in))],
            },
        )
        rows, a, b = seen["rows"], seen["a"], seen["b"]
        # 둘 다 첫 토큰을 낸 때에 아무도 끝나지 않았다
        assert {r["phase"] for r in seen["held"]} == {
            "enqueue",
            "dispatch",
            "first_token",
        }
        turns = {}
        for rid in (a, b):
            assert _steps(rows, rid) == [
                "enqueue",
                "dispatch",
                "first_token",
                "complete",
            ]
            assert "turn" not in _row(rows, rid, "enqueue")
            (turns[rid],) = {
                r["turn"]
                for r in rows
                if r["request"] == rid and r["phase"] != "enqueue"
            }
        assert turns[a] != turns[b]
        assert max(_at(rows, x, "dispatch") for x in (a, b)) < min(
            _at(rows, x, "complete") for x in (a, b)
        )


class TestNoAnswer:
    @pytest.mark.parametrize("contract", ["serial", "reject", "parallel"])
    def test_a_stopped_request_ended_and_did_not_complete(
        self, tmp_path, monkeypatch, contract
    ):
        started = threading.Event()
        seen: dict = {}

        def scenario(web):
            _idle(web)
            seen["a"] = web.say("conn-a", "TASK-A", "ann")["id"]
            assert started.wait(_BOUND)
            r = web.client().post(
                "/api/stop",
                params={"token": web.server.token},
                json={"scope": "all", "conn_id": "conn-a"},
            )
            assert r.status_code == 200
            _idle(web)
            seen["rows"] = _rows(web)

        step = _streams(_held_until_stopped(started))
        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            METRICS,
            "--concurrency-contract",
            contract,
            scripts={"": [step], "conn-a": [step]},
        )
        rows, a = seen["rows"], seen["a"]
        assert _steps(rows, a) == ["enqueue", "dispatch", "first_token", "ended"]
        assert _row(rows, a, "ended")["reason"] == "stopped"

    @pytest.mark.parametrize("contract", ["serial", "parallel"])
    def test_a_failed_model_call(self, tmp_path, monkeypatch, contract):
        def fails(messages, kw):
            raise RuntimeError("the server said no")

        seen: dict = {}

        def scenario(web):
            seen["a"] = web.say("conn-a", "TASK-A", "ann")["id"]
            _until(lambda: "ended" in _steps(_rows(web), seen["a"]), "the end")
            seen["rows"] = _rows(web)

        _boot(
            tmp_path,
            monkeypatch,
            scenario,
            METRICS,
            "--concurrency-contract",
            contract,
            scripts={"": [fails], "conn-a": [fails]},
        )
        rows, a = seen["rows"], seen["a"]
        assert _steps(rows, a) == ["enqueue", "dispatch", "ended"]  # 토큰은 없었다
        assert _row(rows, a, "ended")["reason"] == "failed"

    def test_an_answer_that_never_names_the_request(self, tmp_path, monkeypatch):
        """답은 나갔지만 그 번호를 들지 않았다 — 되묻기 예산이 다해 끝나도 ``complete`` 로 적지 않는다."""
        seen: dict = {}

        def scenario(web):
            seen["a"] = web.say("conn-a", "TASK-A", "ann")["id"]
            _until(lambda: "ended" in _steps(_rows(web), seen["a"]), "the end")
            seen["rows"] = _rows(web)

        nameless = lambda messages, kw: _call("complete", result="done")
        _boot(tmp_path, monkeypatch, scenario, METRICS, scripts={"": [nameless] * 20})
        assert _steps(seen["rows"], seen["a"]) == ["enqueue", "dispatch", "ended"]
        assert _row(seen["rows"], seen["a"], "ended")["reason"] == "unanswered"

    def test_a_withdrawn_message(self, tmp_path):
        concurrency_metrics.enable(tmp_path)
        box = MainInput()
        rid = box.enqueue("conn-a", "one", origin_turn="")["id"]
        assert box.cancel("conn-b", rid) is False  # 남의 말은 못 뺀다 — 줄도 없다
        assert box.cancel("conn-a", rid) is True
        rows = [json.loads(x) for x in _file(tmp_path).read_text("utf-8").splitlines()]
        assert [(r["phase"], r.get("reason")) for r in rows] == [
            ("enqueue", None),
            ("ended", "withdrawn"),
        ]
        assert concurrency_metrics._requests == {}

    @pytest.mark.parametrize(
        ("result", "why"),
        [
            (None, "crashed"),
            (ToolResult(False, error="x"), "failed"),
            (ToolResult(True, output="x"), "unanswered"),
            (ToolResult(False, error="x", stopped=True), "stopped"),
            (ToolResult(False, error="x", session_ended=True), "session_end"),
        ],
    )
    def test_the_reason(self, result, why):
        assert _why_unanswered(result) == why


class TestTheScreenComesFirst:
    """줄을 쓰는 시간(느린 디스크면 몇 ms)이 화면을 늦추지 않는다."""

    def test_the_queue_is_redrawn_before_the_row_is_written(self, tmp_path):
        seen = []

        def redraw():
            written = _file(tmp_path).exists()
            seen.append(([i["text"] for i in box.snapshot()], written))

        box = MainInput(on_change=redraw)
        concurrency_metrics.enable(tmp_path)
        try:
            box.enqueue("conn-a", "waiting", origin_turn="")
        finally:
            concurrency_metrics.disable()
        assert seen == [(["waiting"], False)]
        assert '"enqueue"' in _file(tmp_path).read_text("utf-8")

    def test_an_answer_is_complete_after_it_was_shown(self, tmp_path, monkeypatch):
        shown = []
        real = concurrency_metrics.requests_completed

        def scenario(web):
            def spy(rids, *, turn):
                shown.append([e["final"] for e in web.events("assistant_turn")])
                real(rids, turn=turn)

            monkeypatch.setattr(concurrency_metrics, "requests_completed", spy)
            _idle(web)
            web.say("conn-a", "TASK-A", "ann")
            _until(lambda: shown, "the answer")
            _idle(web)

        steps = {"": [_complete_all("the answer")]}
        _boot(tmp_path, monkeypatch, scenario, METRICS, scripts=steps)
        assert shown == [["the answer"]]


class TestCommands:
    def test_a_command_ends_at_dispatch(self, tmp_path):
        concurrency_metrics.enable(tmp_path)
        box = MainInput(is_command=lambda text: text.startswith("/"))
        opened = box.enqueue("conn-a", "/help", origin_turn="")["id"]
        assert box.wait_to_open(timeout=0)["message"]["id"] == opened
        inside = box.enqueue("conn-a", "/sh ls", origin_turn="")["id"]
        assert box.take_first_command(origin_turn="")["id"] == inside
        rows = [json.loads(x) for x in _file(tmp_path).read_text("utf-8").splitlines()]
        assert [
            (r["phase"], r["request"], r.get("command"), r.get("joined")) for r in rows
        ] == [
            ("enqueue", opened, True, None),
            ("dispatch", opened, None, False),
            ("enqueue", inside, True, None),
            ("dispatch", inside, None, True),
        ]
        assert concurrency_metrics._requests == {}


class TestRoomRow:
    @pytest.mark.parametrize(
        ("args", "facts"),
        [
            ((), ("serial", "off", 1, False, True)),
            (("--early-answers", "off"), ("serial", "off", 1, False, False)),
            (("--early-answers", "plain"), ("serial", "off", 1, False, "plain")),
            (
                ("--concurrency-contract", "reject"),
                ("reject", "off", 1, False, True),
            ),
            (
                ("--concurrency-contract", "parallel"),
                ("parallel", "conflict", 4, True, True),
            ),
            (
                (
                    "--concurrency-contract",
                    "parallel",
                    "--no-turn-scoping",
                    "--max-concurrent-turns",
                    "2",
                    "--lock-scope",
                    "workspace",
                    "--early-answers",
                    "off",
                ),
                ("parallel", "workspace", 2, False, False),
            ),
        ],
    )
    def test_it_says_what_was_built(self, tmp_path, monkeypatch, args, facts):
        from agent_cli import __version__

        seen: dict = {}

        def scenario(web):
            path = _file(web.server.ctx.session_dir)
            _until(
                lambda: path.exists() and path.read_text("utf-8").endswith("\n"),
                "the room row",
            )
            seen["rows"] = [json.loads(x) for x in path.read_text("utf-8").splitlines()]
            seen["binding"] = web.server.binding

        _boot(tmp_path, monkeypatch, scenario, METRICS, *args)
        effect_lock.set_scope("off")
        early_answers.set_enabled(True)
        (row,) = seen["rows"]
        assert row["event"] == "room" and row["version"] == __version__
        keys = (
            *("contract", "lock_scope", "max_concurrent_turns", "turn_scoping"),
            "early_answers",
        )
        assert tuple(row[k] for k in keys) == facts
        # 방이 쓰는 모델 능력 — 바인딩의 것이고, 이름·주소는 없다
        binding = seen["binding"]
        assert row["model_entry"] == caps_to_entry(binding.capabilities)
        assert row["model_entry"]["context_window"] > 0
        assert row["dialect"] == binding.dialect.name
        assert set(row) == {
            *("event", "timestamp", "mono_ms", "version", "dialect", "model_entry"),
            *keys,
        }


class TestOffAndPrivate:
    def _conversation(self, tmp_path, monkeypatch, *args):
        seen: dict = {}
        requests: list = []

        def step(messages, kw):
            requests.append(json.loads(json.dumps(messages)))
            return _streams(_complete_all("ok"))(messages, kw)

        def scenario(web):
            _idle(web)
            web.say("conn-a", "a private question", "ann")
            _until(lambda: len(web.provider.calls) == 1, "the call")
            _idle(web)
            seen["dir"] = web.server.ctx.session_dir
            seen["requests"] = _requests_left()

        _boot(tmp_path, monkeypatch, scenario, *args, scripts={"": [step]})
        return SimpleNamespace(sent=requests, **seen)

    def test_off_leaves_no_file_and_no_state(self, tmp_path, monkeypatch):
        got = self._conversation(tmp_path, monkeypatch)
        assert not _file(got.dir).exists()
        assert got.requests == {}

    def test_off_reads_no_clock(self, monkeypatch):
        def boom():
            raise AssertionError("the clock was read with metrics off")

        monkeypatch.setattr(concurrency_metrics, "now_ms", boom)
        box = MainInput()
        rid = box.enqueue("conn-a", "one", origin_turn="")["id"]
        assert box.wait_to_open(timeout=0)["message"]["id"] == rid
        assert concurrency_metrics.awaiting_first_token([rid]) == ()
        concurrency_metrics.requests_completed([rid], turn="")
        concurrency_metrics.requests_ended([rid], turn="", reason="stopped")
        concurrency_metrics.request_refused(conn="conn-a", person="")

    def test_on_changes_nothing_the_model_gets_and_names_nobody(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "off").mkdir()
        (tmp_path / "on").mkdir()
        monkeypatch.setattr(item_ids, "_last", 0)
        off = self._conversation(tmp_path / "off", monkeypatch)
        monkeypatch.setattr(item_ids, "_last", 0)  # 두 대화가 같은 번호로 시작한다
        on = self._conversation(tmp_path / "on", monkeypatch, METRICS)
        clean = lambda sent, d: json.dumps(sent).replace(str(d), "")
        assert clean(on.sent, on.dir) == clean(off.sent, off.dir)
        text = _file(on.dir).read_text("utf-8")
        assert '"first_token"' in text
        assert "private" not in text and "ann" not in text

    def test_a_number_main_did_not_queue_leaves_no_row(self, tmp_path):
        """에이전트 창에 친 말도 ``u-N`` 이다 — main 상자를 지나지 않은 번호는 적지 않는다."""
        concurrency_metrics.enable(tmp_path)
        assert concurrency_metrics.awaiting_first_token(["u-77"]) == ()
        concurrency_metrics.first_token(["u-77"], turn="", kind="text")
        concurrency_metrics.requests_completed(["u-77"], turn="")
        concurrency_metrics.requests_ended(["u-77"], turn="", reason="stopped")
        assert not _file(tmp_path).exists()


def _requests_left() -> dict:
    return dict(concurrency_metrics._requests)


def test_the_first_token_of_every_kind(tmp_path, monkeypatch):
    """글·사고·도구 호출 어느 것이 먼저 오든 첫 조각 하나만 적는다."""
    for kind in ("text", "thinking", "tool_call"):
        folder = tmp_path / kind
        folder.mkdir()
        seen: dict = {}

        def scenario(web, seen=seen):
            _idle(web)
            web.say("conn-a", "TASK-A", "ann")
            _until(lambda: len(web.provider.calls) == 1, "the call")
            _idle(web)
            seen["rows"] = _rows(web)

        step = _streams(_complete_all("ok"), kind)
        _boot(folder, monkeypatch, scenario, METRICS, scripts={"": [step]})
        got = [r["kind"] for r in seen["rows"] if r["phase"] == "first_token"]
        assert got == [kind]
