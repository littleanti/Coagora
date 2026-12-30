"""``bench/multiuser/`` — 논문 실험 E1~E4 스크립트의 산식·판정·비밀 지키기 (F12 `+pt.19`).

값은 손으로 셈한 것이다 — 스크립트의 함수로 기대값을 만들지 않는다. 판정(`room.prove`)은 "주장한 정책을 보이지 못한 런은
자료가 아니라 오류" 를 지킨다: 겹치지 않은 병렬, 겹친 직렬, 요청과 다른 계약의 방. 끝의 시험들은 실제 방과 스크립트를 띄운다(목 모델).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_cli import config
from agent_cli.providers import capabilities
from agent_cli.tools import effect_lock
from agent_cli.tools.write_file import WriteFileTool

BENCH = Path(__file__).resolve().parents[1] / "bench" / "multiuser"
sys.path.insert(0, str(BENCH))

import common
import e1_waiting
import e2_live_model
import e3_lost_update
import e3_overlap
import e3_same_file
import e4_tokens
import mock_model
import room

FAKE_KEY = "sk-fake-5e1f0a77"
FAKE_PATH = "/fake-address-c41d"


# ── 기록을 읽는 산식과 판정 ─────────────────────────────────────


ENTRY = mock_model.ENTRY


def _room_row(contract="serial", /, **changed) -> dict:
    facts = {"contract": contract, **room.DEFAULTS[contract], "model_entry": ENTRY}
    facts.update(changed)
    return {"event": "room", "mono_ms": 0.0, "version": "v", **facts}


def _request(conn, rid, enqueue, dispatch, first, complete, *, joined=False, turn=None):
    at = {
        "enqueue": enqueue,
        "dispatch": dispatch,
        "first_token": first,
        "complete": complete,
    }
    rows = []
    for phase, mono in at.items():
        row = {"event": "turn", "phase": phase, "request": rid, "conn": conn}
        row["mono_ms"] = mono
        if turn and phase != "enqueue":
            row["turn"] = turn
        if phase == "dispatch":
            row["joined"] = joined
        rows.append(row)
    return rows


def _refusal(conn, mono) -> dict:
    return {"event": "turn", "phase": "reject", "conn": conn, "mono_ms": mono}


SERIAL = [
    _room_row(),
    *_request("A", "u-1", 1000, 1001, 1050, 6050),
    *_request("B", "u-2", 1550, 6060, 6100, 6300),
]


class TestReadingTheRecords:
    def test_a_queued_request_is_timed_from_the_queue(self):
        assert room.answered(SERIAL, "B") == {
            "first_token_s": 4.55,  # (6100 − 1550) / 1000
            "complete_s": 4.75,  # (6300 − 1550) / 1000
            "refusals": 0,
            "joined": False,
        }

    def test_a_refused_request_is_timed_from_the_first_refusal(self):
        rows = [
            _room_row("reject"),
            *_request("A", "u-1", 1000, 1001, 1050, 6050),
            _refusal("B", 1800),
            _refusal("B", 1550),
            *_request("B", "u-2", 6100, 6101, 6150, 6350),
        ]
        got = room.answered(rows, "B")
        assert (got["first_token_s"], got["complete_s"]) == (4.6, 4.8)
        assert got["refusals"] == 2
        room.prove(rows, "reject", ["A", "B"], ENTRY)
        room.prove_b_waited_on_a(rows, "reject")

    @pytest.mark.parametrize("phase", ["first_token", "complete"])
    def test_a_missing_step_is_an_error(self, phase):
        rows = [r for r in SERIAL if r.get("phase") != phase or r["conn"] != "B"]
        with pytest.raises(common.NotAMeasurement, match=f"no {phase} record"):
            room.answered(rows, "B")

    def test_two_requests_of_one_person_are_ambiguous(self):
        rows = [*SERIAL, *_request("B", "u-3", 7000, 7001, 7002, 7003)]
        with pytest.raises(common.NotAMeasurement, match="2 requests"):
            room.answered(rows, "B")


class TestProof:
    def test_serial(self):
        room.prove(SERIAL, "serial", ["A", "B"], ENTRY)
        room.prove_b_waited_on_a(SERIAL, "serial")

    def test_serial_joined_to_the_running_turn(self):
        rows = [
            _room_row(),
            *_request("A", "u-1", 1000, 1001, 1050, 6050),
            *_request("B", "u-2", 1550, 3000, 3100, 6050, joined=True),
        ]
        room.prove(rows, "serial", ["A", "B"], ENTRY)

    def test_serial_whose_turns_overlapped(self):
        rows = [
            _room_row(),
            *_request("A", "u-1", 1000, 1001, 1050, 6050),
            *_request("B", "u-2", 1550, 1551, 1600, 1800),
        ]
        with pytest.raises(common.NotAMeasurement, match="overlapped"):
            room.prove(rows, "serial", ["A", "B"], ENTRY)

    def _parallel(self, b_dispatch, b_turn="t-2", **facts):
        return [
            _room_row("parallel", **facts),
            *_request("A", "u-1", 1000, 1001, 1050, 6050, turn="t-1"),
            *_request("B", "u-2", 1550, b_dispatch, 6100, 6300, turn=b_turn),
        ]

    def test_parallel(self):
        room.prove(self._parallel(1551), "parallel", ["A", "B"], ENTRY)

    @pytest.mark.parametrize(
        ("dispatch", "turn"), [(6050, "t-2"), (7000, "t-2"), (1551, "t-1")]
    )
    def test_parallel_whose_turns_did_not_overlap(self, dispatch, turn):
        with pytest.raises(common.NotAMeasurement, match="did not overlap"):
            room.prove(self._parallel(dispatch, turn), "parallel", ["A", "B"], ENTRY)

    @pytest.mark.parametrize(
        "facts",
        [
            {"contract": "serial"},
            {"turn_scoping": False},
            {"early_answers": False},
            {"lock_scope": "off"},
            {"max_concurrent_turns": 2},
            {"model_entry": {**ENTRY, "supports_grammar": True}},
        ],
    )
    def test_a_room_that_is_not_the_one_asked_for(self, facts):
        with pytest.raises(common.NotAMeasurement, match="the room reports"):
            room.prove(self._parallel(1551, **facts), "parallel", ["A", "B"], ENTRY)

    def test_b_asked_when_a_was_already_done(self):
        rows = [
            _room_row(),
            *_request("A", "u-1", 1000, 1001, 1050, 1500),
            *_request("B", "u-2", 1550, 1551, 1600, 1800),
        ]
        with pytest.raises(common.NotAMeasurement, match="during A's answer"):
            room.prove_b_waited_on_a(rows, "serial")

    def test_reject_in_which_nothing_was_refused(self):
        with pytest.raises(common.NotAMeasurement, match="never refused"):
            room.prove_b_waited_on_a(SERIAL, "reject")


# ── 통계 ────────────────────────────────────────────────────────


class TestStatistics:
    def test_slope(self):
        assert common.slope([(1, 3), (2, 5), (3, 7)]) == 2.0
        # 평균 (2, 4): (−1·−2 + 0·−1 + 1·3) / (1 + 0 + 1) = 5/2
        assert common.slope([(1, 2), (2, 3), (3, 7)]) == 2.5
        assert common.slope([(2, 1), (2, 9)]) is None

    def test_spread(self):
        assert common.spread([4, 1, 3, 10]) == {
            "n": 4,
            "median": 3.5,
            "min": 1,
            "max": 10,
        }
        assert common.spread([]) == {"n": 0, "median": None, "min": None, "max": None}

    def test_errors_and_warm_up_are_not_data(self):
        rows = [{"rep": 1}, {"rep": 2, "error": "x"}, {"warmup": True, "error": "y"}]
        assert common.usable(rows) == ([{"rep": 1}], [{"rep": 2, "error": "x"}])


def _e1(contract, length, first, complete):
    b = {"first_token_s": first, "complete_s": complete}
    return {"contract": contract, "a_length_s": length, "rep": 1, "b": b}


class TestSummaries:
    def test_e1(self):
        rows = [
            _e1("serial", 2, 1.5, 1.7),
            _e1("serial", 2, 1.7, 1.9),
            _e1("serial", 10, 9.6, 9.8),
            _e1("serial", 10, 9.6, 10.0),
            _e1("parallel", 2, 0.1, 0.3),
            _e1("parallel", 10, 0.1, 0.4),
            {"contract": "reject", "rep": 1, "a_length_s": 2, "error": "no"},
        ]
        got = e1_waiting.summarize(rows, {"lengths": [10, 2]})
        assert got["policies"]["serial"]["added_wait_per_second"] == 1.0  # 8 s / 8 s
        assert got["policies"]["serial"]["complete_at_longest_s"] == 9.9
        assert got["policies"]["parallel"]["added_wait_per_second"] == 0.0
        assert got["policies"]["reject"]["added_wait_per_second"] is None
        assert got["policies"]["reject"]["complete_at_longest_s"] is None
        assert got["lengths_s"] == [2, 10] and got["runs_per_cell"] == [0, 2]
        assert got["errors"] == [rows[-1]]
        assert "one uninterrupted model response" in got["a_task"]

    def test_e2_pairs_inside_a_block(self):
        def run(block, contract, first, complete, **more):
            b = {"first_token_s": first, "complete_s": complete, "joined": False}
            return {"block": block, "contract": contract, "b": b, **more}

        rows = [
            run(0, "serial", 100, 100, warmup=True),
            run(0, "parallel", 1, 1, warmup=True),
            run(1, "serial", 8, 10),
            run(1, "parallel", 2, 5),
            run(2, "parallel", 1, 2),
            run(2, "serial", 10, 12),
            run(3, "serial", 50, 60),
            {"block": 3, "contract": "parallel", "error": "did not overlap"},
        ]
        got = e2_live_model.summarize(rows, {})
        assert got["blocks"] == 2  # 짝이 깨진 3번은 직렬 쪽도 빠진다
        assert got["policies"]["serial"]["first_token_s"]["median"] == 9
        assert got["policies"]["parallel"]["complete_s"]["median"] == 3.5
        assert got["ratio"]["first_token_s"]["median"] == 7  # (8/2 + 10/1) / 2
        assert got["ratio"]["complete_s"]["median"] == 4  # (10/5 + 12/2) / 2
        assert len(got["errors"]) == 1

    def test_e3_same_file_counts_runs_not_reads(self):
        def run(gate, overlapped, seen, **reads):
            return {
                "gate": gate,
                "writes_overlapped": overlapped,
                "reader_saw_mixed_empty_or_partial": seen,
                "final_file": "intact",
                "reads": {"intact": 5, **reads},
            }

        rows = [
            run("off", True, True, mixed=40),
            run("off", True, False),
            run("conflict", False, False),
        ]
        gates = e3_same_file.summarize(rows, {})["gates"]
        assert gates["off"]["runs_with_overlapping_writes"] == 2
        assert gates["off"]["runs_where_reader_saw_mixed_empty_or_partial"] == 1
        assert gates["conflict"]["runs_with_overlapping_writes"] == 0
        assert gates["workspace"]["runs"] == 0

    def test_e3_overlap_keeps_the_cells_apart(self):
        """칸마다 제 줄만 — 비중·파일·게이트 하나만 다른 줄이 섞이면 어느 값인가가 틀린다."""
        keys = ("effective_parallelism", "speedup", "share_measured")
        keys += ("elapsed_together_s", "elapsed_in_turn_s")
        shares, rows, expected, value = (75, 90), [], {}, 0
        for share in shares:
            for files in e3_overlap.FILES:
                for gate in e3_overlap.GATES:
                    cell = {"share_target": share, "files": files, "gate": gate}
                    value += 100
                    for i in (1, 2, 6):  # 값마다 다르다: 칸 + 회차 + 열
                        numbers = {k: value + i + j / 10 for j, k in enumerate(keys)}
                        rows.append({**cell, "rep": i, **numbers})
                    expected[share, files, gate] = value
        rows.append({**cell, "rep": 7, "error": "x"})
        got = e3_overlap.summarize(rows[::-1], {"shares": [90, 75]})
        assert len(got["cells"]) == len(expected) == 12 and got["errors"] == [rows[-1]]
        for c in got["cells"]:
            value = expected[c["share_target"], c["files"], c["gate"]]
            for j, k in enumerate(keys):
                assert c[k] == {
                    "n": 3,
                    "median": value + 2 + j / 10,
                    "min": value + 1 + j / 10,
                    "max": value + 6 + j / 10,
                }
        empty = e3_overlap.summarize([], {"shares": [75]})["cells"]
        assert len(empty) == 6 and all(c["speedup"]["n"] == 0 for c in empty)

    def test_e4(self):
        call = {
            "input_tokens": 100,
            "cache_read_input_tokens": 30,
            "cache_creation_input_tokens": 5,
            "output_tokens": 7,
        }
        tokens = e4_tokens.count_tokens([call, call])
        assert tokens == {
            "input": 270,
            "input_from_cache": 60,
            "output": 14,
            "model_calls": 2,
        }
        rows = [
            {"contract": c, "rep": i, "tokens": {**tokens, "input": n}}
            for c, counts in (
                ("serial", (100, 300, 200, 900)),
                ("parallel", (500, 700, 600)),
            )
            for i, n in enumerate(counts)
        ]
        rows.append({"contract": "parallel", "rep": 3, "error": "x"})
        got = e4_tokens.summarize(rows, {})
        assert got["input_ratio"] == 3.0  # 600 / 200 — 짝이 깨진 반복의 900 은 빠진다
        assert got["repetitions"] == 3 and got["policies"]["serial"]["input"]["n"] == 3


# ── 스크립트가 판정을 쓰는가 ────────────────────────────────────
#
# 위의 시험은 판정 함수의 것이다. 여기서는 스크립트에게 방 대신 정해 둔 기록을 주고, 조건 하나를 깬 런이 자료가 아니라
# 오류 줄이 되는지 본다 — 스크립트에서 판정 한 줄이 빠지면 그 조건의 시험이 깨진다.


def _run_of(contract, *, a=None, b=None, refused=(1550,), **facts) -> list[dict]:
    """그 계약대로 돈 방의 기록: A 의 답이 5초 걸렸고 B 는 그 0.5초 뒤에, C 는 B 바로 뒤에 물었다."""
    usual_b = {
        "serial": (1550, 6060, 6100, 6300),
        "reject": (6100, 6101, 6150, 6350),
        "parallel": (1550, 1551, 1600, 1800),
    }
    usual_c = {"serial": (1560, 6310, 6350, 6500), "parallel": (1560, 1561, 1600, 1900)}
    people = {"A": a or (1000, 1001, 1050, 6050), "B": b or usual_b[contract]}
    if contract in usual_c:
        people["C"] = usual_c[contract]
    rows = [_room_row(contract, **facts)]
    for i, (conn, at) in enumerate(people.items(), 1):
        turn = f"t-{i}" if contract == "parallel" else None
        rows += _request(conn, f"u-{i}", *at, turn=turn)
    if contract == "reject":
        rows += [_refusal("B", at) for at in refused]
    return rows


class _Stage:
    """스크립트가 여는 방의 대역 — 계약마다 정해 둔 기록과 모델 호출을 돌려준다."""

    def __init__(self):
        self.records = {c: _run_of(c) for c in room.DEFAULTS}
        self.your_turn: dict[str, list[bool]] = {
            c: [facts["turn_scoping"]] * 2 for c, facts in room.DEFAULTS.items()
        }
        self.input_tokens = 100
        self.said = 200
        self.entries: list[dict] = []
        self.options: list[dict] = []
        self.mock = SimpleNamespace(url="http://127.0.0.1:1/v1", calls=[])

    def room(self, contract, env, entry, **options):
        self.entries.append(entry)
        self.options.append(options)
        self.mock.calls = [{"your_turn": seen} for seen in self.your_turn[contract]]
        tokens = {
            "input_tokens": self.input_tokens,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "output_tokens": 1,
        }
        return nullcontext(
            SimpleNamespace(
                say=lambda conn, text: self.said,
                say_until_taken=lambda *a: None,
                wait_phase=lambda *a: None,
                stop=lambda: None,
                rows=lambda: self.records[contract],
                model_calls=lambda: [tokens],
            )
        )


SCRIPTS = {
    "e1": (e1_waiting, ["--lengths", "5", "--reps", "1", "--ask-after", "0"]),
    "e2": (
        e2_live_model,
        ["--mock", "--blocks", "1", "--warmup", "0", "--ask-after", "0"],
    ),
    "e4": (e4_tokens, ["--mock", "--reps", "1"]),
}


@pytest.fixture
def stage(monkeypatch):
    stage = _Stage()
    for script, _ in SCRIPTS.values():
        monkeypatch.setattr(script, "Room", stage.room)
    monkeypatch.setattr(e1_waiting, "MockModel", lambda: nullcontext(stage.mock))
    return stage


def _run_script(name, tmp_path, *more) -> tuple[int, list[dict], dict]:
    script, options = SCRIPTS[name]
    code = script.main([*options, *more, "--out", str(tmp_path / "r")])
    summary = json.loads((tmp_path / "r" / "summary.json").read_text("utf-8"))
    return code, common.read_rows(tmp_path / "r"), summary


NO_OVERLAP = {"b": (1550, 7000, 7050, 7200)}
AT_ONCE = {"b": (1550, 1551, 1600, 1800)}
OTHER_ENTRY = {"model_entry": {**ENTRY, "supports_grammar": True}}
B_LATE = {"b": (6100, 6101, 6150, 6350)}  # A 의 답은 6050 에 끝났다

BROKEN = [
    # 계약, 깨진 기록, 까닭 — 세 스크립트 모두
    *[
        (name, contract, changes, why)
        for name in SCRIPTS
        for contract, changes, why in (
            ("parallel", NO_OVERLAP, "did not overlap"),
            ("serial", AT_ONCE, "overlapped"),
            ("parallel", {"turn_scoping": False}, "the room reports"),
            ("parallel", {"lock_scope": "off"}, "the room reports"),
            ("serial", OTHER_ENTRY, "the room reports"),
        )
    ],
    # B 가 A 를 기다린다고 말하는 두 스크립트
    ("e1", "serial", B_LATE, "during A's answer"),
    ("e2", "serial", B_LATE, "during A's answer"),
    ("e1", "reject", {"b": (1550, 6060, 6100, 6300), "refused": ()}, "never refused"),
    # A 의 답이 5초가 아니라 2초
    ("e1", "serial", {"a": (1000, 1001, 1050, 3050)}, "A's response took 2.0 s"),
]


class TestTheScriptsUseTheChecks:
    @pytest.mark.parametrize("name", SCRIPTS)
    def test_runs_that_show_their_policy_are_data(self, name, stage, tmp_path):
        code, rows, summary = _run_script(name, tmp_path)
        assert code == 0 and summary["errors"] == [] and summary["incomplete"] is None
        assert not any("error" in r for r in rows)
        assert stage.entries == [ENTRY] * len(rows)
        for r in rows:  # 줄마다 그 방의 계약·턴 안내·모델 능력
            assert r["room"]["contract"] == r["contract"]
            assert r["room"]["turn_scoping"] is (r["contract"] == "parallel")
            assert r["room"]["model_entry"] == ENTRY

    @pytest.mark.parametrize("name", SCRIPTS)
    def test_the_record_says_what_the_rooms_were_given(self, name, stage, tmp_path):
        given = [] if name == "e1" else ["--thinking", "--reasoning-effort=low"]
        code, rows, _ = _run_script(name, tmp_path, *(f"--room-arg={a}" for a in given))
        record = json.loads((tmp_path / "r" / "run.json").read_text("utf-8"))
        assert code == 0 and record["planned_runs"] == len(rows)
        assert record["model"] == mock_model.MODEL and record["model_entry"] == ENTRY
        assert record["options"].get("room_arg", []) == given
        assert len(stage.options) == len(rows)
        for options in stage.options:
            assert options.get("room_args", []) == given
            assert options["dialect"] == "json_fc"

    @pytest.mark.parametrize(("name", "contract", "changes", "why"), BROKEN)
    def test_a_run_that_breaks_a_condition_is_an_error_row(
        self, name, contract, changes, why, stage, tmp_path
    ):
        stage.records[contract] = _run_of(contract, **changes)
        code, rows, summary = _run_script(name, tmp_path)
        assert code == 1
        for r in rows:
            assert ("error" in r) == (r["contract"] == contract), r
            assert why in r.get("error", why)
        assert [e["contract"] for e in summary["errors"]] == [contract]

    @pytest.mark.parametrize(
        ("contract", "your_turn"),
        [("parallel", [True, False]), ("serial", [False, True]), ("serial", [False])],
    )
    def test_e1_reads_the_your_turn_text_in_the_calls(
        self, contract, your_turn, stage, tmp_path
    ):
        stage.your_turn[contract] = your_turn
        _, rows, _ = _run_script("e1", tmp_path)
        (bad,) = [r for r in rows if "error" in r]
        assert bad["contract"] == contract and "'Your turn' in each" in bad["error"]

    def test_e4_without_reported_tokens(self, stage, tmp_path):
        stage.input_tokens = 0
        code, rows, summary = _run_script("e4", tmp_path)
        assert code == 1 and summary["input_ratio"] is None
        assert {r["error"] for r in rows} == {"the server reported no input tokens"}

    @pytest.mark.parametrize("name", SCRIPTS)
    def test_a_message_that_was_not_taken(self, name, stage, tmp_path):
        stage.said = 500
        code, rows, _ = _run_script(name, tmp_path)
        assert code == 1 and all("not accepted" in r["error"] for r in rows)

    def test_e2_leaves_the_warm_up_out(self, stage, tmp_path):
        code, rows, summary = _run_script("e2", tmp_path, "--warmup", "1")
        assert code == 0 and [r.get("warmup") for r in rows] == [True, True, None, None]
        assert summary["blocks"] == 1

    def test_the_figure_is_the_wait_for_the_first_token(self, stage, tmp_path):
        _run_script("e1", tmp_path)
        lines = (tmp_path / "r" / "figure.csv").read_text("utf-8").splitlines()
        assert lines == [
            "policy,a_length_s,n,median_s,min_s,max_s",
            "serial,5.0,1,4.55,4.55,4.55",  # (6100 − 1550) / 1000 — 답까지는 4.75
            "reject,5.0,1,4.6,4.6,4.6",
            "parallel,5.0,1,0.05,0.05,0.05",
        ]


def _shuffled(per_rep: list[list]) -> None:
    """반복마다 모든 조건이 한 번씩, 순서는 반복마다 같지 않다."""
    assert len({tuple(sorted(map(str, cells))) for cells in per_rep}) == 1
    assert all(len(set(map(str, cells))) == len(cells) for cells in per_rep)
    assert len({str(cells) for cells in per_rep}) > 1


def _by(rows, rep, *keys) -> list[list]:
    reps = sorted({r[rep] for r in rows})
    return [[[r[k] for k in keys] for r in rows if r[rep] == n] for n in reps]


class TestOrder:
    @pytest.mark.parametrize(
        ("name", "options", "rep", "keys"),
        [
            ("e1", ["--reps", "6"], "rep", ("contract", "a_length_s")),
            ("e2", ["--blocks", "8"], "block", ("contract",)),
            ("e4", ["--reps", "8"], "rep", ("contract",)),
        ],
    )
    def test_the_rooms(self, name, options, rep, keys, stage, tmp_path):
        _, rows, _ = _run_script(name, tmp_path, *options)
        _shuffled(_by(rows, rep, *keys))

    def test_the_gates(self, tmp_path, monkeypatch):
        run = {
            "writes_overlapped": False,
            "reader_saw_mixed_empty_or_partial": False,
            "final_file": "intact",
            "reads": {"intact": 1},
        }
        monkeypatch.setattr(e3_same_file, "in_new_process", lambda *a: dict(run))
        out = tmp_path / "a"
        assert e3_same_file.main(["--reps", "6", "--out", str(out)]) == 0
        _shuffled(_by(common.read_rows(out), "rep", "gate"))

    def test_the_lock_scopes(self, tmp_path, monkeypatch):
        run = {"missing": [], "refused": [], "said_saved": ["A", "B"]}
        monkeypatch.setattr(e3_lost_update, "one_run", lambda *a: dict(run))
        out = tmp_path / "c"
        assert e3_lost_update.main(["--reps", "6", "--out", str(out)]) == 0
        _shuffled(_by(common.read_rows(out), "rep", "lock_scope"))

    def test_the_overlap_cells_and_their_two_runs(self, tmp_path, monkeypatch):
        keys = ("effective_parallelism", "speedup", "share_measured")
        done = dict.fromkeys((*keys, "elapsed_together_s", "elapsed_in_turn_s"), 1.0)
        asked = []

        def both_ways(first, gate, files, pause, *work):
            asked.append((first, pause))
            return done

        monkeypatch.setattr(e3_overlap, "both_ways", both_ways)
        monkeypatch.setattr(e3_overlap, "one_write_ms", lambda size: 20.0)
        out = tmp_path / "p"
        assert e3_overlap.main(["--reps", "3", "--out", str(out)]) == 0
        rows = common.read_rows(out)
        _shuffled(_by(rows, "rep", "share_target", "files", "gate"))
        assert {r["together_first"] for r in rows} == {True, False}
        assert [(r["together_first"], r["pause_ms"]) for r in rows] == [
            (first, round(pause, 3)) for first, pause in asked
        ]
        # 쓰기 20 ms 가 일의 25·50·75·90 % 가 되는 쉼
        pauses = {r["share_target"]: r["pause_ms"] for r in rows}
        assert pauses == {25: 60.0, 50: 20.0, 75: 6.667, 90: 2.222}


class TestIncomplete:
    def _folder(self, tmp_path, planned, lengths, rows):
        out = common.Results(
            tmp_path / "r",
            {"planned_runs": planned, "options": {"lengths": lengths}},
            common.Secrets(),
        )
        for row in rows:
            out.add(row)
        out._raw.close()
        return tmp_path / "r"

    def test_an_interrupted_e1_names_what_is_missing_and_fills_nothing(
        self, tmp_path, capsys
    ):
        rows = [
            _e1("parallel", 2, 0.1, 0.27),
            _e1("parallel", 5, 0.1, 0.28),
            _e1("serial", 2, 1.5, 1.77),
            _e1("reject", 5, 4.6, 4.8),
        ]
        folder = self._folder(tmp_path, 6, [2, 5], rows)
        capsys.readouterr()
        assert e1_waiting.main(["--summarize", str(folder)]) == 1
        said = capsys.readouterr()
        got = json.loads(said.out)
        assert got["incomplete"] == "4 of 6 runs" and "4 of 6 runs" in said.err
        policies = got["policies"]
        assert (
            policies["serial"]["complete_at_longest_s"] is None
        )  # 2초의 1.77 이 아니다
        assert policies["serial"]["added_wait_per_second"] is None
        assert policies["parallel"]["complete_at_longest_s"] == 0.28
        assert policies["reject"]["complete_at_longest_s"] == 4.8
        assert policies["reject"]["added_wait_per_second"] is None
        assert got["lengths_s"] == [2, 5] and got["runs_per_cell"] == [0, 1]

    def test_two_of_three_lengths_make_no_slope(self):
        rows = [_e1("serial", 2, 1.5, 1.7), _e1("serial", 30, 29.5, 29.7)]
        got = e1_waiting.summarize(rows, {"lengths": [2, 15, 30]})["policies"]["serial"]
        assert got["added_wait_per_second"] is None
        assert got["complete_at_longest_s"] == 29.7
        assert [c["first_token_s"]["n"] for c in got["cells"]] == [1, 0, 1]
        assert got["cells"][1]["first_token_s"]["median"] is None

    def test_a_last_row_cut_short_is_not_a_run(self, tmp_path, capsys):
        folder = self._folder(tmp_path, 2, [2], [_e1("serial", 2, 1.5, 1.7)])
        with (folder / "raw.jsonl").open("a", encoding="utf-8") as f:
            f.write('{"contract": "rej')
        capsys.readouterr()
        assert e1_waiting.main(["--summarize", str(folder)]) == 1
        assert json.loads(capsys.readouterr().out)["incomplete"] == "1 of 2 runs"

    def test_more_rows_than_planned_are_reported_too(self, tmp_path, capsys):
        """두 번 쓰인 폴더이거나 손댄 파일이다."""
        folder = self._folder(tmp_path, 1, [2], [_e1("serial", 2, 1.5, 1.7)] * 2)
        capsys.readouterr()
        assert e1_waiting.main(["--summarize", str(folder)]) == 1
        assert json.loads(capsys.readouterr().out)["incomplete"] == "2 of 1 runs"


class TestSharedFiles:
    def test_classify(self):
        a = e3_same_file.payload("w0", 1, 1)
        b = e3_same_file.payload("w1", 1, 1)
        assert e3_same_file.classify(a) == "intact"
        assert e3_same_file.classify("") == "empty"
        assert e3_same_file.classify(a[: len(a) // 2]) == "partial"
        assert e3_same_file.classify(a[a.index("\n") + 1 :]) == "partial"
        assert e3_same_file.classify(a + b[-300:]) == "mixed"
        assert e3_same_file.classify(a.replace("abab", "abaa", 1)) == "broken"

    @pytest.mark.parametrize("gate", ["workspace", "conflict"])
    def test_the_gate_keeps_writers_apart(self, gate):
        got = e3_same_file.one_run(gate, writes=4, size_kib=64, poll_ms=1)
        assert got["writes_overlapped"] is False
        assert got["reader_saw_mixed_empty_or_partial"] is False
        assert got["waits_at_gate"] > 0

    def test_without_it_they_overlap(self):
        got = e3_same_file.one_run("off", writes=8, size_kib=256, poll_ms=1)
        assert got["writes_overlapped"] is True

    def test_the_file_is_named_by_its_whole_path(self, monkeypatch):
        paths, real = set(), WriteFileTool._run

        def run(tool, args, **more):
            paths.add(args["path"])
            return real(tool, args, **more)

        monkeypatch.setattr(WriteFileTool, "_run", run)
        e3_same_file.one_run("conflict", writes=4, size_kib=64, poll_ms=1)
        (path,) = map(Path, paths)
        assert path.is_absolute() and path.name == "shared.txt"
        assert path.parent.name.startswith("multiuser-e3-")

    @pytest.mark.parametrize("kind", ["mixed", "broken", "empty", "partial"])
    def test_anything_but_one_whole_content_counts(self, kind):
        seen = dict.fromkeys(("intact", "mixed", "broken", "partial", "empty"), 0)
        assert not e3_same_file.reader_was_misled({**seen, "intact": 9})
        assert e3_same_file.reader_was_misled({**seen, "intact": 9, kind: 1})

    def test_writers_that_never_met_are_an_error(self, monkeypatch):
        """관문을 거치지 않는 쓰기 — `_child` 가 오류 줄로 부모에게 보낸다. 쓰는 쪽은 읽는 쪽이 파일을 본 뒤에
        끝나고(먼저 끝나면 다른 오류다), 시계는 서 있다(밀려난 스레드가 기다린 것으로 세이지 않는다)."""
        looked, run, classify = (
            threading.Event(),
            WriteFileTool._run,
            e3_same_file.classify,
        )

        def run_until_seen(tool, args, **more):
            result = run(tool, args, **more)
            assert looked.wait(10)
            return result

        def look(text):
            looked.set()
            return classify(text)

        monkeypatch.setattr(WriteFileTool, "_run", run_until_seen)
        monkeypatch.setattr(e3_same_file, "classify", look)
        clock = SimpleNamespace(monotonic=lambda: 0.0, sleep=time.sleep)
        monkeypatch.setattr(e3_same_file, "time", clock)
        monkeypatch.setattr(effect_lock, "hold", lambda *a, **k: nullcontext())
        sent = []
        pipe = SimpleNamespace(send=sent.append, close=lambda: None)
        before = tempfile.tempdir
        try:
            e3_same_file._child(pipe, None, "conflict", 1, 1, 1.0)
        finally:
            tempfile.tempdir = before
        assert sent == [{"error": "the writers never met at the gate"}]


# ── E3 셋째: 두 턴이 같은 판본을 읽고 저마다 파일 전체를 쓴다 ───


FIRST = "first line\nsecond line\nthird line\n"  # e3_lost_update.START 와 같은 글
WITH_A, WITH_B = FIRST + "line-of-A\n", FIRST + "line-of-B\n"
BOTH = FIRST + "line-of-A\nline-of-B\n"


def _numbered(text: str) -> str:
    return "\n".join(f"{i}#XY:{s}" for i, s in enumerate(text.split("\n"), 1))


def _call(turn, tool, result, *, ok=True, **sent) -> list[dict]:
    """도구 호출 하나와 그 결과 — 방의 history.jsonl 의 두 줄."""
    return [
        {
            "role": "assistant",
            "origin_turn": turn,
            "ops": [{"action": tool, "action_input": {"path": "shared.txt", **sent}}],
        },
        {
            "role": "user",
            "origin_turn": turn,
            "tool": tool,
            "success": ok,
            "content": f"Observation: {result}",
        },
    ]


def _read_of(turn, text=FIRST) -> list[dict]:
    return _call(turn, "read_file", f"[read] shared.txt\n{_numbered(text)}")


def _saved(turn, text) -> list[dict]:
    return _call(turn, "write_file", f"File saved: x\n{_numbered(text)}", content=text)


def _refused(turn, text, now) -> list[dict]:
    why = f"write_file rejected: it has changed\n{_numbered(now)}"
    return _call(turn, "write_file", why, ok=False, content=text)


def _answer(turn, said) -> list[dict]:
    done = {"action": "complete", "action_input": {"result": said}}
    return [{"role": "assistant", "origin_turn": turn, "kind": "final", "ops": [done]}]


OK, NOT_OK = "The line is saved.", "The line is not saved."
READS = [*_read_of("t-2"), *_read_of("t-4")]
ANSWERS = [*_answer("t-2", OK), *_answer("t-4", OK)]
#: 관문이 없다 — B 의 쓰기가 A 의 줄을 지운다
LOST = [*READS, *_saved("t-2", WITH_A), *_saved("t-4", WITH_B), *ANSWERS]
#: B 가 거절되어 거절문의 내용 위에 다시 쓴다
KEPT = [
    *READS,
    *_saved("t-2", WITH_A),
    *_refused("t-4", WITH_B, WITH_A),
    *_saved("t-4", BOTH),
    *ANSWERS,
]


def _two_turns(*stale: str) -> list[dict]:
    """A 의 턴 t-2 와 B 의 턴 t-4 의 단계, 그리고 ``stale`` 턴들의 거절."""
    return [
        *_request("A", "u-1", 1000, 1001, 1050, 1900, turn="t-2"),
        *_request("B", "u-3", 1002, 1003, 1060, 1950, turn="t-4"),
        *[{"event": "stale_write", "owner": t, "mono_ms": 1500.0} for t in stale],
    ]


class TestLostUpdate:
    def test_a_line_that_is_gone(self):
        assert e3_lost_update.outcome(_two_turns(), LOST, WITH_B) == {
            "missing": ["A"],
            "refused": [],
            "said_saved": ["A", "B"],
        }

    def test_a_refused_write_that_was_redone(self):
        assert e3_lost_update.outcome(_two_turns("t-4"), KEPT, BOTH) == {
            "missing": [],
            "refused": ["B"],
            "said_saved": ["A", "B"],
        }

    def test_only_a_turn_that_says_so_reported_success(self):
        honest = [*LOST[:-2], *_answer("t-2", NOT_OK), *_answer("t-4", OK)]
        got = e3_lost_update.outcome(_two_turns(), honest, WITH_B)
        assert got["missing"] == ["A"] and got["said_saved"] == ["B"]

    @pytest.mark.parametrize(
        ("history", "stale", "final", "why"),
        [
            # B 가 A 의 쓰기 뒤에 읽었다 — 읽은 글이 다르다
            (
                [
                    *_read_of("t-2"),
                    *_saved("t-2", WITH_A),
                    *_read_of("t-4", WITH_A),
                    *_saved("t-4", BOTH),
                    *ANSWERS,
                ],
                (),
                BOTH,
                "B did not read the file as it was at first",
            ),
            # 읽은 글은 같지만 A 의 쓰기가 B 의 읽기보다 먼저 적혔다
            (
                [
                    *_read_of("t-2"),
                    *_saved("t-2", WITH_A),
                    *_read_of("t-4"),
                    *_saved("t-4", WITH_B),
                    *ANSWERS,
                ],
                (),
                WITH_B,
                "a turn wrote before both had read",
            ),
            (
                [*READS, *_saved("t-2", WITH_A), *_saved("t-4", BOTH), *ANSWERS],
                (),
                BOTH,
                "B's first write was not its read plus a line",
            ),
            (
                [*READS, *_saved("t-4", WITH_B), *ANSWERS],
                (),
                WITH_B,
                "A's turn did not read and then write",
            ),
            (
                [
                    *READS,
                    *_saved("t-2", WITH_A),
                    *_call("t-4", "write_file", "disk full", ok=False, content=WITH_B),
                    *ANSWERS,
                ],
                (),
                WITH_A,
                "B's write failed: Observation: disk full",
            ),
            # 거절을 따르지 않았다: 다시 쓰지 않았거나, 옛 글을 또 썼다
            (
                [
                    *READS,
                    *_saved("t-2", WITH_A),
                    *_refused("t-4", WITH_B, WITH_A),
                    *ANSWERS,
                ],
                ("t-4",),
                WITH_A,
                "B did not write again from the refusal",
            ),
            (
                [
                    *READS,
                    *_saved("t-2", WITH_A),
                    *_refused("t-4", WITH_B, WITH_A),
                    *_saved("t-4", WITH_B),
                    *ANSWERS,
                ],
                ("t-4",),
                WITH_B,
                "B did not write again from the refusal",
            ),
            # 방의 계측과 대화가 다르다
            (KEPT, (), BOTH, "refusals"),
            (LOST, ("t-2",), WITH_B, "refusals"),
            (LOST, (), WITH_B + "line-of-C\n", "something other than its lines"),
            (LOST, (), "line-of-B\n", "something other than its lines"),
        ],
    )
    def test_a_run_that_does_not_show_the_schedule(self, history, stale, final, why):
        with pytest.raises(room.NotAMeasurement, match=why):
            e3_lost_update.outcome(_two_turns(*stale), history, final)

    def test_summary(self):
        def row(scope, missing=(), refused=(), said=("A", "B")) -> dict:
            return {
                "lock_scope": scope,
                "missing": list(missing),
                "refused": list(refused),
                "said_saved": list(said),
            }

        rows = [
            row("off", "A"),
            row("off", "B", said="B"),
            row("off"),
            row("conflict", refused="A"),
            {"lock_scope": "conflict", "error": "why"},
        ]
        s = e3_lost_update.summarize(rows, {})
        keys = (
            "runs",
            "runs_with_a_missing_line",
            "runs_with_a_refusal",
            "runs_with_a_missing_line_and_both_said_saved",
        )
        assert {g: tuple(c[k] for k in keys) for g, c in s["lock_scopes"].items()} == {
            "off": (3, 2, 0, 1),
            "workspace": (0, 0, 0, 0),
            "conflict": (1, 0, 1, 0),
        }
        assert s["errors"] == [rows[-1]]

    def test_the_room_must_have_the_scope_asked_for(self):
        rows = [_room_row("parallel", lock_scope="off"), *_two_turns()]
        room.prove(rows, "parallel", ["A", "B"], ENTRY, lock_scope="off")
        for given in ({}, {"lock_scope": "workspace"}):
            with pytest.raises(room.NotAMeasurement, match="the room reports"):
                room.prove(rows, "parallel", ["A", "B"], ENTRY, **given)


class TestTheTwoEditors:
    """대본 모델 — 두 턴이 대화 하나를 나눠 쓰므로 마지막 메시지가 남의 결과일 수 있다."""

    @staticmethod
    def _reply(model, line, *calls) -> dict:
        tail = f'\n\n## Open Items\n     [u-1] (?) "[[add {line}]] at the end"\n'
        messages = [{"role": "user", "content": "[?]: hello"}]
        for sent, result in calls:
            messages.append({"role": "assistant", "content": json.dumps([sent])})
            messages.append({"role": "user", "content": result})
        messages[-1]["content"] += tail
        return json.loads(model.reply(messages, ["u-1"], ""))

    def _read(self, text=FIRST):
        sent = {"action": "read_file", "path": "shared.txt"}
        return sent, f"[read_file]\nObservation: [read] shared.txt\n{_numbered(text)}"

    def _write(self, text, result):
        sent = {"action": "write_file", "path": "shared.txt", "content": text}
        return sent, f"[write_file]\nObservation: {result}"

    def test_no_turn_writes_before_both_have_read(self):
        with e3_lost_update.TwoEditors(0.0) as model:
            # B 의 첫 호출에 A 의 읽기가 이미 보여도 B 는 제 손으로 읽는다
            assert self._reply(model, "line-of-A")["action"] == "read_file"
            assert (
                self._reply(model, "line-of-B", self._read())["action"] == "read_file"
            )
            sent = {}
            a = threading.Thread(
                target=lambda: sent.update(
                    self._reply(model, "line-of-A", self._read())
                )
            )
            a.start()
            a.join(0.3)
            assert a.is_alive() and sent == {}
            b = self._reply(model, "line-of-B", self._read(), self._read())
            a.join(10)
            assert (sent["content"], b["content"]) == (WITH_A, WITH_B)

    def test_it_reads_the_result_of_its_own_write(self):
        saved, refused = "File saved: shared.txt", "write_file rejected: changed\n"
        mine = self._write(WITH_B, refused + _numbered(WITH_A))
        others = self._write(WITH_A, saved)
        with e3_lost_update.TwoEditors(0.0) as model:
            self._reply(model, "line-of-B")
            for calls in ((others, mine), (mine, others)):
                again = self._reply(model, "line-of-B", *calls)
                assert (again["action"], again["content"]) == ("write_file", BOTH)
            done = self._write(BOTH, saved)
            assert self._reply(model, "line-of-B", mine, done, others) == {
                "action": "complete",
                "result": OK,
                "answers": ["u-1"],
            }
            failed = self._write(WITH_B, "write_file failed: disk full")
            assert self._reply(model, "line-of-B", failed, others)["result"] == NOT_OK


def test_a_change_is_lost_without_the_gate_and_kept_with_it(tmp_path, monkeypatch):
    """실제 방 셋 — 락 범위마다 하나."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    out = tmp_path / "e3c"
    assert e3_lost_update.main(["--reps", "1", "--out", str(out)]) == 0
    rows = {r["lock_scope"]: r for r in common.read_rows(out)}
    assert {s: r["room"]["lock_scope"] for s, r in rows.items()} == {
        s: s for s in e3_lost_update.SCOPES
    }
    assert len(rows["off"]["missing"]) == 1 and rows["off"]["refused"] == []
    for scope in ("workspace", "conflict"):
        assert rows[scope]["missing"] == [] and len(rows[scope]["refused"]) == 1
    assert all(r["said_saved"] == ["A", "B"] for r in rows.values())
    record = json.loads((out / "run.json").read_text("utf-8"))
    assert record["planned_runs"] == 3 and record["model"] == mock_model.MODEL


def _turn(begin, end, waited=0.0, wrote=1.0) -> dict:
    return {"begin": begin, "end": end, "waited": waited, "wrote": wrote}


def _pair(*turns, most_writing=1, gate="workspace") -> dict:
    return {"turns": list(turns), "most_writing": most_writing, "gate": gate}


class TestOverlap:
    def test_measures(self):
        # 함께: 0~10초와 0~8초, 기다림 0·3초 → 일 10 + 5 = 15초, 쓰기 6 + 3 = 9초. 차례로: 0~7초, 7~14초
        together = _pair(_turn(0, 10, 0, 6), _turn(0, 8, 3, 3), most_writing=2)
        in_turn = _pair(_turn(0, 7, 0, 5), _turn(7, 14, 0, 5))
        assert e3_overlap.measures(together, in_turn) == {
            "effective_parallelism": 1.5,
            "speedup": 1.4,  # 14 / 10
            "share_measured": 0.6,
            "waited_s": 3,
            "elapsed_together_s": 10,
            "elapsed_in_turn_s": 14,
            "most_writing_at_once": 2,
        }

    @pytest.mark.parametrize(
        ("gate", "files", "together", "in_turn", "why"),
        [
            ("workspace", "different", {"b": (10, 18)}, {}, "together did not overlap"),
            (
                "workspace",
                "different",
                {},
                {"b": (6, 14)},
                "after the other overlapped",
            ),
            ("workspace", "different", {}, {"most": 2}, "after the other overlapped"),
            ("workspace", "different", {"most": 2}, {}, "writing at once"),
            ("workspace", "same", {"most": 2}, {}, "writing at once"),
            ("conflict", "same", {"most": 2}, {}, "writing at once"),
            ("conflict", "different", {"most": 2}, {}, None),
            ("off", "same", {"most": 2}, {}, None),
            ("conflict", "different", {"gate": "off"}, {}, "gate off|but off"),
            ("conflict", "different", {}, {"gate": "off"}, "gate off|but off"),
            ("workspace", "different", {}, {}, None),
        ],
    )
    def test_proof(self, gate, files, together, in_turn, why):
        def pair(changes, usual_b):
            b = _turn(*changes.get("b", usual_b))
            return _pair(
                _turn(0, 7),
                b,
                most_writing=changes.get("most", 1),
                gate=changes.get("gate", gate),
            )

        runs = pair(together, (0, 8)), pair(in_turn, (7, 14))
        if why is None:
            e3_overlap.prove(gate, files, *runs)
        else:
            with pytest.raises(common.NotAMeasurement, match=why):
                e3_overlap.prove(gate, files, *runs)

    @pytest.fixture
    def slow_write(self, monkeypatch):
        """쓰기 하나가 20 ms — 겹칠 수 있으면 반드시 겹친다. 쓴 경로와 그때 실제로 걸린 게이트를 모은다."""
        written = []

        def write(tool, path, content):
            written.append((Path(path), effect_lock.get_scope()))
            time.sleep(0.02)

        monkeypatch.setattr(e3_overlap, "_write", write)
        return written

    @pytest.mark.parametrize(
        ("gate", "files", "most"),
        [
            ("off", "different", 2),
            ("off", "same", 2),
            ("workspace", "different", 1),
            ("workspace", "same", 1),
            ("conflict", "different", 2),
            ("conflict", "same", 1),
        ],
    )
    def test_each_gate_end_to_end(self, gate, files, most, slow_write):
        got = e3_overlap.both_ways(True, gate, files, 0.0, 4, 1)
        assert got["most_writing_at_once"] == most
        names = {"different": {"turn0.txt", "turn1.txt"}, "same": {"shared.txt"}}
        assert {path.name for path, _ in slow_write} == names[files]
        assert len(slow_write) == 16  # 두 런이 같은 일을, 둘 다 청한 게이트로
        assert {scope for _, scope in slow_write} == {gate}
        for path, _ in slow_write:  # 시작한 폴더에 기대지 않는다
            assert path.is_absolute() and path.parent.name.startswith("multiuser-e3p-")
        # 8번 × 20 ms = 160 ms 를 차례로; 함께면 겹칠 수 있을 때만 절반(2배, 바쁜 기계의 몫을 남긴다)
        assert got["elapsed_in_turn_s"] >= 0.16
        assert (got["speedup"] > 1.4) == (most == 2), got
        assert (got["waited_s"] > 0.05) == (most == 1), got

    def test_waiting_at_the_gate_is_not_writing(self, slow_write):
        run = e3_overlap.one_run("workspace", "same", 0.0, 3, 1, together=False)
        assert all(t["waited"] < 0.02 and t["wrote"] >= 0.06 for t in run["turns"])
        assert effect_lock.get_scope() == "off"  # 다음 런에 남기지 않는다

    @pytest.mark.skipif(sys.platform == "win32", reason="no signal to one thread")
    @pytest.mark.parametrize("together", [True, False])
    @pytest.mark.parametrize("nth", [1, 3])
    def test_a_stopped_run_returns_when_nobody_writes(
        self, together, nth, tmp_path, monkeypatch
    ):
        """Ctrl+C 는 주 스레드만 끊는다 — 쓰는 스레드가 남으면 폴더가 지워지고 작업 폴더가 돌아온 뒤에 쓴다."""
        written, inside = [], []

        def write(tool, path, content):
            inside.append(path)
            written.append(path)
            if len(written) == nth:
                signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
            time.sleep(0.05)
            inside.pop()

        monkeypatch.setattr(e3_overlap, "_write", write)
        monkeypatch.chdir(tmp_path)
        with pytest.raises(KeyboardInterrupt):
            e3_overlap.one_run("off", "different", 0.0, 60, 1, together=together)
        assert inside == [] and len(written) < nth + 6  # 60번씩 다 쓰고 온 것이 아니다
        after = len(written)
        time.sleep(0.15)
        assert len(written) == after
        assert Path.cwd() == tmp_path and list(tmp_path.iterdir()) == []
        assert not Path(written[0]).parent.exists()
        assert effect_lock.get_scope() == "off"

    @pytest.fixture
    def time_limit(self):
        """끝나지 않는 스크립트는 시험을 멈추지 않고 실패시킨다."""
        if sys.platform == "win32":
            pytest.skip("Windows has no SIGALRM")

        def too_long(*_):
            raise TimeoutError("still waiting for a turn")

        before = signal.signal(signal.SIGALRM, too_long)
        signal.alarm(10)
        yield
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)

    def test_a_stop_before_the_second_turn_began(self, monkeypatch, time_limit):
        """첫 턴은 둘째를 기다리는 중이다 — 풀어 주지 않으면 스크립트가 끝나지 않는다."""
        started, start = [], threading.Thread.start

        def start_one(thread):
            if started:
                raise KeyboardInterrupt
            started.append(thread)
            thread.daemon = True
            start(thread)

        monkeypatch.setattr(e3_overlap, "_write", lambda *a: pytest.fail("wrote"))
        monkeypatch.setattr(threading.Thread, "start", start_one)
        with pytest.raises(KeyboardInterrupt):
            e3_overlap.one_run("off", "same", 0.0, 3, 1, together=True)
        started[0].join(5)
        assert not started[0].is_alive()

    @pytest.mark.parametrize("together", [True, False])
    def test_an_unexpected_error_in_a_turn_ends_the_script(
        self, together, monkeypatch, time_limit
    ):
        def write(tool, path, content):
            raise ZeroDivisionError("a bug")

        monkeypatch.setattr(e3_overlap, "_write", write)
        with pytest.raises(ZeroDivisionError, match="a bug"):
            e3_overlap.one_run("conflict", "same", 0.0, 3, 1, together=together)

    def test_a_run_without_the_gate_is_an_error_row(
        self, slow_write, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(effect_lock, "hold", lambda *a, **k: nullcontext())
        monkeypatch.setattr(e3_overlap, "one_write_ms", lambda size: 0.01)
        out = tmp_path / "p"
        options = ["--shares", "90", "--reps", "1", "--rounds", "2"]
        assert e3_overlap.main([*options, "--out", str(out)]) == 1
        bad = {(r["gate"], r["files"]) for r in common.read_rows(out) if "error" in r}
        assert bad == {
            ("workspace", "different"),
            ("workspace", "same"),
            ("conflict", "same"),
        }

    @pytest.mark.parametrize("first", [True, False])
    def test_the_two_runs_take_the_same_work_in_the_order_asked(
        self, first, monkeypatch
    ):
        calls = []

        def one_run(*work, together):
            calls.append((together, work))
            b = _turn(0, 7) if together else _turn(7, 14)
            return _pair(_turn(0, 7), b, gate="off")

        monkeypatch.setattr(e3_overlap, "one_run", one_run)
        got = e3_overlap.both_ways(first, "off", "same", 3.0, 4, 5)
        assert got["speedup"] == 2.0
        work = ("off", "same", 3.0, 4, 5)
        assert calls == [(first, work), (not first, work)]


# ── 목 모델 ─────────────────────────────────────────────────────


def test_the_mock_answers_what_the_tail_lists():
    tail = (
        '## Open Items\n     [u-3] (ann) "[[respond 8s]] long"\n'
        '     [u-4] "short"\n     → then `complete`'
    )
    history = {"role": "user", "content": "[[respond 99s]] an earlier request"}
    call = [history, {"role": "user", "content": f"[[respond 50s]] text\n{tail}"}]
    assert mock_model.plan(call) == (["u-3", "u-4"], 8.0)
    assert mock_model.plan([history]) == ([], mock_model.DEFAULT_SECONDS)


def test_the_mock_takes_as_long_under_every_contract(monkeypatch):
    """`## Your turn` 은 병렬 턴의 호출에만 있다 — 목이 그것을 보고 느려지면 E1 은 목을 잰다. 목의 시계만 가짜다:
    잠든 시간의 합이 그 답의 길이다."""
    import requests

    slept = []
    clock = SimpleNamespace(monotonic=lambda: sum(slept), sleep=slept.append)
    monkeypatch.setattr(mock_model, "time", clock)

    def sleeps(head):
        slept.clear()
        text = f'{head}## Open Items\n     [u-1] "[[respond 0.4s]] x"\n'
        body = {"stream": True, "messages": [{"role": "user", "content": text}]}
        with requests.post(f"{model.url}/chat/completions", json=body, timeout=9) as r:
            assert r.status_code == 200 and "[DONE]" in r.text
        return pytest.approx(slept[0]), pytest.approx(sum(slept))

    first_and_whole = (mock_model.FIRST_TOKEN_S, mock_model.FIRST_TOKEN_S + 0.4)
    with mock_model.MockModel() as model:
        assert sleeps("") == first_and_whole
        assert sleeps("## Your turn\nyou\n") == first_and_whole
    assert [c["your_turn"] for c in model.calls] == [False, True]


# ── 결과 폴더와 비밀 ────────────────────────────────────────────


class TestResultsFolder:
    def test_an_existing_folder_is_refused_untouched(self, tmp_path):
        (tmp_path / "raw.jsonl").write_text("mine", "utf-8")
        with pytest.raises(SystemExit, match="never overwritten"):
            common.Results(tmp_path, {}, common.Secrets())
        assert [p.name for p in tmp_path.iterdir()] == ["raw.jsonl"]
        assert (tmp_path / "raw.jsonl").read_text("utf-8") == "mine"

    @pytest.mark.parametrize(
        "leak",
        [FAKE_KEY, "http://box.example:8000/v1", "box.example:8000", "BOX.example"],
    )
    def test_no_file_takes_a_secret(self, tmp_path, leak, capsys):
        secrets = common.Secrets("http://Box.example:8000/v1/", FAKE_KEY)
        out = common.Results(tmp_path / "r", {}, secrets)
        with pytest.raises(ValueError) as e:
            out.add({"note": f"could not reach {leak}"})
        assert leak not in str(e.value)
        out.add({"error": f"could not reach host='{leak}'"})  # 남의 글은 지우고 남긴다
        out._raw.close()
        with (tmp_path / "r" / "raw.jsonl").open("a", encoding="utf-8") as f:
            f.write('{"error": "x\u2028y\x85z"}\n{"error": "cut sho')
        row, odd = common.read_rows(tmp_path / "r")  # 줄바꿈에서만 끝난다
        assert odd == {"error": "x\u2028y\x85z"}
        assert row == {"error": "could not reach host='[removed]'"}
        assert leak not in capsys.readouterr().out
        with pytest.raises(ValueError):
            common.Results(tmp_path / "s", {"options": {"note": leak}}, secrets)
        assert not (tmp_path / "s").exists()  # 다시 시작할 수 있다

    def test_a_host_named_like_a_word_is_only_that_word(self):
        secrets = common.Secrets("http://server:8000/v1", FAKE_KEY)
        text = '{"server_hardware": "x", "note": "observer"}'
        assert secrets.check(text) == text
        assert secrets.redact("the Server said") == "the [removed] said"

    @pytest.mark.parametrize("key", ["x", "1", "seven77"])
    def test_a_key_too_short_to_recognise_is_refused_first(
        self, key, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setenv(common.ENV_URL, "http://box.example/v1")
        monkeypatch.setenv(common.ENV_MODEL, "m")
        monkeypatch.setenv(common.ENV_KEY, key)
        with pytest.raises(SystemExit) as e:
            common.model_from_env()
        assert e.value.code == 2 and "8 characters" in capsys.readouterr().err

    def test_the_summary_is_computed_from_the_rows_on_disk(self, tmp_path, capsys):
        record = {"planned_runs": 2, "options": {"lengths": [2]}}
        out = common.Results(tmp_path / "r", record, common.Secrets())
        out.add(_e1("serial", 2, 1.5, 1.7))
        out.add({"contract": "serial", "rep": 2, "a_length_s": 2, "error": "x"})
        assert out.finish(e1_waiting.summarize) == 1  # 오류가 있으면 성공이 아니다
        written = json.loads((tmp_path / "r" / "summary.json").read_text("utf-8"))
        capsys.readouterr()
        assert e1_waiting.main(["--summarize", str(tmp_path / "r")]) == 1
        assert json.loads(capsys.readouterr().out) == written

    def test_the_commit_is_recorded_or_missed_aloud(self, monkeypatch, capsys):
        def record(commit):
            args = argparse.Namespace(commit=commit, reps=3)
            return common.run_record("E1", args, planned_runs=3)

        monkeypatch.setattr(common, "_git", lambda *a: None)
        assert record("abc123")["commit"] == "abc123"
        assert capsys.readouterr().err == ""
        got = record("")
        assert got["commit"] == "unknown" and got["uncommitted_changes"] is None
        assert "--commit" in capsys.readouterr().err
        monkeypatch.setattr(common, "_git", lambda *a: "def456")
        got = record("abc123")
        assert got["commit"] == "def456" and got["uncommitted_changes"] is True
        assert got["options"] == {"reps": 3}

    def test_a_live_run_without_its_environment_names_what_is_missing(
        self, tmp_path, monkeypatch, capsys
    ):
        for name in (common.ENV_URL, common.ENV_KEY, common.ENV_MODEL):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(common.ENV_KEY, FAKE_KEY)
        args = ["--server-hardware", "x", "--dialect", "json_fc"]
        args += ["--out", str(tmp_path / "r")]
        with pytest.raises(SystemExit) as e:
            e4_tokens.main(args)
        assert e.value.code == 2
        said = capsys.readouterr().err
        assert common.ENV_URL in said and common.ENV_KEY not in said
        assert FAKE_KEY not in said and not (tmp_path / "r").exists()

    @pytest.mark.parametrize("script", [e2_live_model, e4_tokens])
    @pytest.mark.parametrize("given", ["--dialect", "--server-hardware"])
    def test_a_live_run_needs_its_dialect_and_hardware(
        self, script, given, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(script, "model_server", lambda mock: pytest.fail("started"))
        with pytest.raises(SystemExit) as e:
            script.main([given, "x", "--out", str(tmp_path / "r")])
        assert e.value.code == 2
        assert "needs --server-hardware and --dialect" in capsys.readouterr().err


# ── 실제 방 ─────────────────────────────────────────────────────


def _everything(folder: Path) -> str:
    return "".join(p.read_text("utf-8") for p in folder.rglob("*") if p.is_file())


def test_e1_end_to_end_in_all_three_policies(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    out = tmp_path / "e1"
    assert e1_waiting.main(["--lengths", "1.5", "--reps", "1", "--out", str(out)]) == 0
    b = {r["contract"]: r["b"] for r in common.read_rows(out)}
    # A 의 답(1.5초)이 시작하고 0.5초 뒤에 물었다: 직렬·거절은 남은 1초를 기다리고 병렬은 기다리지 않는다
    assert b["serial"]["first_token_s"] > 0.8 and b["reject"]["first_token_s"] > 0.8
    assert b["parallel"]["first_token_s"] < 0.8
    assert b["reject"]["refusals"] >= 1 and b["serial"]["refusals"] == 0
    figure = (out / "figure.csv").read_text("utf-8").splitlines()
    assert figure[0] == "policy,a_length_s,n,median_s,min_s,max_s" and len(figure) == 4


@pytest.fixture
def temporary(tmp_path, monkeypatch) -> Path:
    """이 시험이 만드는 임시 폴더의 자리 — 끝에 비어 있어야 하는 곳."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setenv("TMPDIR", str(folder))
    monkeypatch.setattr(tempfile, "tempdir", None)
    return folder


class TestTheRoomsProcess:
    @pytest.fixture
    def started(self, temporary, monkeypatch):
        """방을 띄우는 명령과 환경만 잡는다 — 프로세스는 없다."""
        seen = []

        def popen(command, *, env, **more):
            models = json.loads(Path(command[2]).read_text("utf-8"))
            seen.append(SimpleNamespace(command=command, env=env, models=models))
            return SimpleNamespace(poll=lambda: 0)

        monkeypatch.setattr(
            room, "subprocess", SimpleNamespace(**{**vars(subprocess), "Popen": popen})
        )
        return seen

    def _room(self):
        env = {
            common.ENV_URL: f"http://GPU-Box:8000{FAKE_PATH}/v1",
            common.ENV_KEY: FAKE_KEY,
            common.ENV_MODEL: "some-model",
        }
        secrets = common.Secrets(env[common.ENV_URL], FAKE_KEY)
        return env, room.Room(
            "reject",
            env,
            ENTRY,
            dialect="json_fc",
            secrets=secrets,
            room_args=["--thinking"],
        )

    def test_the_address_and_key_go_by_environment_only(
        self, started, temporary, monkeypatch
    ):
        monkeypatch.setenv("AGENT_CLI_ENDPOINT", "the-users-own")
        monkeypatch.setenv("AGENT_CLI_STYLE", "minimal")
        env, r = self._room()
        ((launch,),) = [started]
        written = "".join(p.read_text("utf-8") for p in temporary.rglob("*.json"))
        for text in (" ".join(launch.command), written):
            assert text and common.Secrets(env[common.ENV_URL], FAKE_KEY).check(text)
        mine = {k: v for k, v in launch.env.items() if k.startswith("AGENT_CLI_")}
        assert mine == {**env, "AGENT_CLI_PROVIDER": "openai"}  # 사용자의 설정은 빠진다
        env["AGENT_CLI_PROVIDER"] = "anthropic"
        room.Room("serial", env, ENTRY, dialect="native").__exit__()
        assert started.pop().env["AGENT_CLI_PROVIDER"] == "anthropic"  # 준 것은 간다
        assert launch.env["HOME"].startswith(str(temporary))
        assert launch.models == {"models": {"some-model": ENTRY}}
        given = launch.command[3:]
        assert given[0] == "web" and given[-1] == "--thinking"
        assert given[given.index("--concurrency-contract") + 1] == "reject"
        assert given[given.index("--dialect") + 1] == "json_fc"
        r.__exit__()
        assert list(temporary.iterdir()) == []

    def test_a_second_ctrl_c_while_the_room_ends_leaves_no_folder(
        self, started, temporary
    ):
        _, r = self._room()
        sent = []

        def wait(_limit):
            signal.raise_signal(signal.SIGINT)  # 방이 끝나기를 기다리는 동안 또 누른다

        r._proc = SimpleNamespace(poll=lambda: None, send_signal=sent.append, wait=wait)
        try:
            r.__exit__()
        except KeyboardInterrupt:  # 그대로 새면 pytest 전체가 멈춘다
            pytest.fail("the second Ctrl+C cut the wait short")
        assert len(sent) == 1 and list(temporary.iterdir()) == []
        with pytest.raises(KeyboardInterrupt):  # 방이 끝난 뒤에는 다시 듣는다
            signal.raise_signal(signal.SIGINT)

    def test_a_room_that_is_gone_makes_an_error_not_a_crash(self, started, temporary):
        """접속이 끊긴 런도 줄 하나다 — 남은 런은 계속 돈다."""
        _, r = self._room()
        (r._top / "room.log").write_text("no route to host='GPU-Box'", "utf-8")
        with pytest.raises(common.NotAMeasurement, match="did not take B's") as e:
            r.say_until_taken("B", "x", 0.1, 1)
        assert "host='[removed]'" in str(e.value)
        r.__exit__()

    def test_an_answer_cut_short_is_an_error_too(self, started):
        """방이 답하다 죽었다 — `http.client` 의 이 오류는 `OSError` 가 아니다."""
        _, r = self._room()
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            r._base = f"http://127.0.0.1:{server.getsockname()[1]}"

            def half_an_answer():
                conn, _ = server.accept()
                with conn:
                    conn.recv(65536)
                    conn.sendall(b"HT\r\n")

            threading.Thread(target=half_an_answer, daemon=True).start()
            with pytest.raises(common.NotAMeasurement, match="BadStatusLine"):
                r.say("A", "x")
        r.__exit__()


class TestTheModelsEntry:
    def _env(self, monkeypatch, url) -> tuple[dict, common.Secrets]:
        monkeypatch.setenv(common.ENV_URL, url)
        monkeypatch.setenv(common.ENV_KEY, FAKE_KEY)
        monkeypatch.setenv(common.ENV_MODEL, mock_model.MODEL)
        return common.model_from_env()

    def test_it_is_what_the_server_shows(self, monkeypatch, capsys):
        with mock_model.MockModel(FAKE_PATH) as model:
            entry = room.probe(*self._env(monkeypatch, model.url))
        assert entry == ENTRY  # 목에게 준 값이 목이 실제로 하는 것과 같다
        said = capsys.readouterr().err
        assert '"supports_grammar": false' in said and FAKE_PATH not in said

    @pytest.mark.parametrize("provider", [None, "anthropic"])
    def test_it_is_asked_the_way_the_rooms_will_ask(self, provider, monkeypatch):
        """다른 종류의 서버로 물으면 답이 없거나 틀리다 — 방에도 같은 값이 간다."""
        asked = []

        def get_capabilities(model, kind, url, credentials):
            asked.append((model, kind, url, credentials.api_key))
            return capabilities._build_from_entry(ENTRY)

        monkeypatch.setattr(capabilities, "get_capabilities", get_capabilities)
        monkeypatch.delenv("AGENT_CLI_PROVIDER", raising=False)
        if provider:
            monkeypatch.setenv("AGENT_CLI_PROVIDER", provider)
        env, secrets = self._env(monkeypatch, "http://box.example/v1")
        assert room.probe(env, secrets) == ENTRY
        kind = provider or "openai"
        assert asked == [(mock_model.MODEL, kind, "http://box.example/v1", FAKE_KEY)]
        assert env.get("AGENT_CLI_PROVIDER", "openai") == kind

    def test_a_model_agent_cli_knows_is_not_asked_about(self, monkeypatch):
        monkeypatch.setenv("HOME", "/nonexistent")
        env, secrets = self._env(monkeypatch, "http://127.0.0.1:9/v1")  # 아무도 없다
        known = json.loads(config._PACKAGE_MODELS_PATH.read_text("utf-8"))["models"]
        for model, entry in known.items():
            got = room.probe({**env, common.ENV_MODEL: model}, secrets)
            assert got["context_window"] == entry["context_window"]

    def test_a_server_that_does_not_answer_starts_nothing(self, monkeypatch, capfd):
        env, secrets = self._env(monkeypatch, f"http://127.0.0.1:9{FAKE_PATH}/v1")
        with pytest.raises(SystemExit) as e:
            room.probe(env, secrets)
        said = capfd.readouterr()
        text = str(e.value) + said.out + said.err
        assert "did not answer" in text
        assert FAKE_KEY not in text and FAKE_PATH not in text


def test_a_live_run_writes_neither_the_address_nor_the_key(
    tmp_path, temporary, monkeypatch, capfd
):
    """가짜 주소·키로 실제 방을 돌린다 — 한 번은 답하는 서버로, 한 번은 시작한 뒤 사라진 서버로(방의 오류 글에 주소가
    실린다). 서버에게 능력을 묻는 것은 실험이 시작할 때뿐이다."""
    monkeypatch.setenv(common.ENV_KEY, FAKE_KEY)
    monkeypatch.setenv(common.ENV_MODEL, mock_model.MODEL)
    options = ["--server-hardware", "a test", "--dialect", "json_fc"]
    options += ["--reps", "1", "--timeout", "30"]
    asked = []
    real_probe = room.probe

    def probe(env, secrets):
        entry = real_probe(env, secrets)
        asked.append(len(model.calls))
        return entry

    with mock_model.MockModel(FAKE_PATH) as model:
        monkeypatch.setenv(common.ENV_URL, model.url)
        monkeypatch.setattr(room, "probe", probe)
        served = tmp_path / "served"
        assert e4_tokens.main([*options, "--out", str(served)]) == 0
        (probed,) = asked
        rest = model.calls[probed:]
        assert probed and rest and all(c["answers"] for c in rest)
    record = json.loads((served / "run.json").read_text("utf-8"))
    assert record["model"] == "timed-mock" and record["model_entry"] == ENTRY
    assert {str(r["room"]["model_entry"]) for r in common.read_rows(served)} == {
        str(ENTRY)
    }
    dead = tmp_path / "dead"
    monkeypatch.setattr(room, "probe", lambda env, secrets: ENTRY)
    monkeypatch.setenv(common.ENV_URL, f"http://127.0.0.1:9{FAKE_PATH}/v1")
    assert e4_tokens.main([*options, "--out", str(dead)]) == 1
    assert all("error" in r for r in common.read_rows(dead))
    said = capfd.readouterr()
    text = _everything(served) + _everything(dead) + said.out + said.err
    for secret in (FAKE_KEY, FAKE_PATH, model.url):
        assert secret not in text
    assert list(temporary.iterdir()) == []  # 방의 폴더(기록·설정)도 남지 않는다


ENDLESS = {
    "e1_waiting.py": (["--lengths", "30"], "*/work/.agent-cli/**/concurrency.jsonl"),
    "e3_same_file.py": (["--writes", "100000"], "*/*/shared.txt"),
    "e3_lost_update.py": (["--pause", "1000"], "multiuser-room-*/work/shared.txt"),
    "e3_overlap.py": (["--shares", "75", "--rounds", "100000"], "*/[st]*.txt"),
}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM to catch")
@pytest.mark.parametrize(
    ("script", "seed", "stop"),
    [
        ("e1_waiting.py", 1, "SIGTERM"),
        ("e3_same_file.py", 1, "SIGTERM"),
        ("e3_same_file.py", 1, "SIGINT"),
        ("e3_lost_update.py", 1, "SIGTERM"),
        ("e3_lost_update.py", 1, "SIGINT"),
        # 첫 칸이 (다른·끔·차례로), (같은·끔·함께), (다른·workspace·차례로), (다른·conflict·함께)
        ("e3_overlap.py", 3, "SIGTERM"),
        ("e3_overlap.py", 4, "SIGINT"),
        ("e3_overlap.py", 5, "SIGINT"),
        ("e3_overlap.py", 6, "SIGTERM"),
    ],
)
def test_a_stopped_script_leaves_nothing_behind(
    script, seed, stop, tmp_path, temporary
):
    """방·임시 폴더·쓰던 스레드 모두. 시작한 폴더에 실험의 것과 이름이 같은 사용자의 파일이 있어도 그대로다."""
    options, running = ENDLESS[script]
    mine = tmp_path / "mine"
    mine.mkdir()
    names = {"turn0.txt", "turn1.txt", "shared.txt", "alone.txt"}
    for name in names:
        (mine / name).write_text("mine", "utf-8")
    command = [sys.executable, str(BENCH / script), *options, "--seed", str(seed)]
    process = subprocess.Popen(
        [*command, "--out", str(tmp_path / "r")],
        cwd=mine,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        end = time.monotonic() + 60
        while not list(temporary.glob(running)):
            assert process.poll() is None and time.monotonic() < end
            time.sleep(0.05)
        time.sleep(0.2)
        if stop == "SIGINT":  # 터미널의 Ctrl+C 는 자식 프로세스에게도 간다
            os.killpg(process.pid, signal.SIGINT)
            assert process.wait(30) == -signal.SIGINT
        else:
            process.send_signal(signal.SIGTERM)
            assert process.wait(30) == 143
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    assert list(temporary.iterdir()) == []
    assert {f.name: f.read_text("utf-8") for f in mine.iterdir()} == dict.fromkeys(
        names, "mine"
    )
    mentions = [
        p for p in Path("/proc").glob("[0-9]*/cmdline") if str(temporary) in _read(p)
    ]
    assert mentions == []


def _read(path: Path) -> str:
    try:
        return path.read_text("utf-8", errors="replace")
    except OSError:
        return ""  # 그 사이 끝난 프로세스
