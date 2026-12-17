"""압축의 세 단계 — 요약 호출(모델) 동안 ctx 락을 놓고, 그 사이의 변형을 커밋이 다시 읽어 보존한다.

고정하는 계약 (docs/ARCHITECTURE.md §5.4 "압축의 세 단계"):
  1. 모델 호출(요약·매체 설명)과 압축 진행 알림은 ctx 락 밖이다 — 그 동안 다른 스레드의 ``add``·읽기·fork 는 기다리지
     않는다.
  2. 커밋(3단계)은 그때의 캐시를 다시 읽는다: 그 사이 붙은 레코드는 순서대로 남고, FIFO·fold 가 뺀 레코드는 되살아나지
     않으며, resume 경계는 뒤로 가지 않는다. 메모리와 디스크(history.jsonl + compaction.json)가 같은 캐시를 말한다.
  3. 컨텍스트 하나에 요약은 한 번에 하나다 — 다른 스레드는 기다리지 않고 건너뛴다.
  4. 다른 스레드의 요약이 진행 중이면 예방 FIFO 는 진짜 한계(목표치 ÷ 비율)까지만 한다 — 그 너머는 버린다.
  5. 요약 실패·정지는 컨텍스트를 그 시도가 없던 것처럼 둔다(그 사이 붙은 레코드는 남는다).
  6. compaction.json 은 ctx 락을 쥔 스레드만 쓴다.

연구 분기 ``TestCompactionBarrier``·``TestConcurrentCompactionCommitStarvation`` 의 뜻을 옮겼다. 다른 점: 요약 중의 FIFO 는
그 압축을 버리게 하지 않는다(커밋이 다시 읽는다) — 기본 비율 1.0 에서는 미룰 폭이 없어 연구 분기의 방식이면 동시
호출마다 압축이 버려진다.
"""

from __future__ import annotations

import inspect
import json
import threading
import time
import types

import pytest

from agent_cli import media
from agent_cli.context import manager as manager_mod
from agent_cli.context import store
from agent_cli.context.manager import ContextManager
from agent_cli.session.records import record_restart
from tests.test_media_describe import png


@pytest.fixture
def ctx(tmp_path):
    return ContextManager(tmp_path / "sess")


class _Summariser:
    """요약기 대역 — 부르면 ``entered`` 를 세우고 ``release`` 까지 멈춘다(최대 10초). 부를 때마다 모양과 이 스레드가
    ctx 락을 쥐고 있었는지를 적는다. ``fail`` 이 있으면 풀린 뒤 그것을 던진다(공급자 예외·정지)."""

    def __init__(self, ctx, text: str = "SUMMARY", fail: BaseException | None = None):
        self.ctx = ctx
        self.text = text
        self.fail = fail
        self.entered = threading.Event()
        self.release = threading.Event()
        self.returned = threading.Event()
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, messages, shape="transcript"):
        self.calls.append((shape, self.ctx._lock._is_owned()))
        self.entered.set()
        self.release.wait(10)
        self.returned.set()
        if self.fail is not None:
            raise self.fail
        return self.text


def _start(fn, *args) -> threading.Thread:
    """``fn`` 을 데몬 스레드로 — 예외는 ``t.errors`` 에 남긴다(스레드 밖으로 새지 않게)."""
    errors: list[BaseException] = []

    def run():
        try:
            fn(*args)
        except BaseException as e:  # 시험이 무엇이 났는지 본다
            errors.append(e)

    t = threading.Thread(target=run, daemon=True)
    t.errors = errors
    t.start()
    return t


def _join(t: threading.Thread) -> None:
    t.join(10)
    assert not t.is_alive(), "thread did not finish"


def _fill(ctx, n: int = 12, start: int = 0) -> None:
    for i in range(start, start + n):
        ctx.add({"role": "user", "content": f"filler-{i} " + "x" * 400})


def _contents(ctx) -> list[str]:
    return [m["content"] for m in ctx.get_raw_messages()]


def _resumed(ctx) -> list[str]:
    """디스크(history.jsonl + compaction.json)만으로 다시 연 캐시 — 핀이 없으면 메모리의 캐시와 같아야 한다."""
    return [
        m["content"]
        for m in ContextManager(ctx.session_dir, resume=True).get_raw_messages()
    ]


def _history(ctx) -> list[str]:
    return [r["content"] for r in store.load_records(ctx.history_path)]


def _tokens(session_dir, contents: list[str]) -> int:
    """``contents`` 를 user 레코드로 새 컨텍스트에 붙였을 때의 토큰 추정 — 압축 결과 수의 기대값."""
    probe = ContextManager(session_dir)
    for c in contents:
        probe.add({"role": "user", "content": c})
    return probe.get_estimated_tokens()


def _compacting(ctx, summariser, call) -> threading.Thread:
    """``call`` 을 다른 스레드에서 돌려 요약 호출 안에 세워 둔다."""
    ctx.set_compactor(summariser)
    t = _start(call)
    assert summariser.entered.wait(10), "the summary call never started"
    return t


class TestCompactionBarrier:
    """요약 동안 락은 풀려 있고, 그 사이의 쓰기는 커밋에 흡수된다 (연구 분기 ``TestCompactionBarrier``)."""

    def test_lock_is_released_during_summarisation(self, ctx):
        """요약이 도는 동안 다른 스레드가 ctx 를 쓰고 읽는다 — 요약이 아직 멈춰 있는 동안 끝난다."""
        _fill(ctx)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)

        def other_turn():
            ctx.add({"role": "user", "content": "other turn"})
            ctx.get_messages()
            ctx.context_view()

        other = _start(other_turn)
        _join(other)
        assert not s.returned.is_set()
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1

    def test_records_arriving_during_summarisation_survive(self, ctx):
        """꼬리 흡수 — 요약 중 도착한 레코드가 압축 커밋에 버려지지 않는다."""
        _fill(ctx)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        ctx.add({"role": "user", "content": "MIDFLIGHT"})
        s.release.set()
        _join(t)
        assert _contents(ctx)[-1] == "MIDFLIGHT"
        assert ctx.compaction_count == 1
        assert _resumed(ctx) == _contents(ctx)

    def test_only_one_summary_runs_at_a_time(self, ctx):
        """요약이 진행 중일 때 압축이 필요한 다른 스레드 셋은 요약하지 않고 곧장 돌아온다 — 요약은 한 번만 불린다."""
        _fill(ctx)
        target = ctx.get_estimated_tokens() - 1
        s = _Summariser(ctx)
        t = _compacting(ctx, s, lambda: ctx.ensure_within(target))
        others = [
            _start(ctx.ensure_within, target),
            _start(ctx.compact_now),
            _start(ctx.force_fit, 10**9),
        ]
        for o in others:
            _join(o)  # 요약이 아직 멈춰 있는 동안 끝났다 — 기다리지 않는다
        assert not s.returned.is_set()
        s.release.set()
        _join(t)
        assert len(s.calls) == 1
        assert ctx.compaction_count == 1

    def test_serial_compaction_is_unchanged(self, ctx):
        """경쟁자가 없으면 한 번에 하던 것과 같다 — 요약을 커밋하고 남는 절반, 디스크도 같은 캐시."""
        _fill(ctx)
        ctx.set_compactor(lambda _m: "SUMMARY TEXT")
        result = ctx.compact_now()
        assert result.compacted and not result.error
        assert ctx.summary == "SUMMARY TEXT"
        assert ctx.compaction_count == 1
        assert _contents(ctx) == [f"filler-{i} " + "x" * 400 for i in range(6, 12)]
        assert _resumed(ctx) == _contents(ctx)


class TestConcurrentCompactionCommitStarvation:
    """다른 스레드의 요약이 진행 중일 때의 예방 FIFO (연구 분기 ``TestConcurrentCompactionCommitStarvation``, ``93c74305``).

    진짜 한계 = 목표치 ÷ ``compaction_ratio``. 그 안이면 FIFO 하지 않고, 넘으면 한계까지만 버린다. 기본 비율 1.0 에서는
    한계가 곧 목표치라 미룰 폭이 없다 — 그래도 그 압축의 커밋은 산다."""

    def test_concurrent_caller_defers_within_the_hard_limit(self, ctx):
        _fill(ctx)
        ctx.set_compaction_ratio(0.5)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        before = _contents(ctx)
        tokens = ctx.get_estimated_tokens()
        ctx.ensure_within(tokens // 2 + 1)  # 한계 = 목표치 × 2 ≥ 지금 캐시
        assert _contents(ctx) == before  # 아무것도 버리지 않았다
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        assert ctx.summary == "SUMMARY"

    def test_concurrent_caller_still_evicts_beyond_the_hard_limit(self, ctx):
        _fill(ctx, n=20)
        ctx.set_compaction_ratio(0.5)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        target = 300
        hard_limit = int(target / 0.5)
        ctx.ensure_within(target)
        assert target < ctx.get_estimated_tokens() <= hard_limit  # 한계까지만 버렸다
        dropped = set(_history(ctx)) - set(_contents(ctx))
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        assert not dropped & set(_contents(ctx))  # 커밋이 되살리지 않았다
        assert _resumed(ctx) == _contents(ctx)

    def test_default_ratio_evicts_to_the_target_and_the_pass_still_commits(self, ctx):
        """비율 1.0: 미룰 폭이 없어 동시 호출자는 목표치까지 버린다 — 그래도 진행 중인 요약은 버려지지 않는다."""
        _fill(ctx)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        target = ctx.get_estimated_tokens() - 300
        ctx.ensure_within(target)
        assert ctx.get_estimated_tokens() <= target
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        assert ctx.summary == "SUMMARY"
        assert _resumed(ctx) == _contents(ctx)

    def test_serial_path_never_defers(self, ctx):
        """같은 스레드: 자기 압축이 끝난 뒤의 FIFO 는 목표치까지 — 미루는 분기는 다른 스레드의 요약에만 열린다."""
        _fill(ctx)
        ctx.set_compaction_ratio(0.5)
        ctx.set_compactor(lambda _m: "S")
        ctx.ensure_within(150)
        assert ctx.compaction_count == 1
        assert ctx.get_estimated_tokens() <= 150


class TestNothingWaitsForTheSummary:
    def test_twenty_adds_during_the_summary_are_kept_in_order(self, ctx):
        """F5 완료 기준: 요약하는 동안 다른 스레드가 ``add`` 를 20번 — 그 스레드는 요약이 멈춰 있는 동안 끝나고, 커밋은
        성공하며, 20개가 남는 레코드 뒤에 그 순서로 한 번씩만 남는다. 디스크도 같다."""
        _fill(ctx)
        target = ctx.get_estimated_tokens() - 1
        s = _Summariser(ctx)
        t = _compacting(ctx, s, lambda: ctx.ensure_within(target))
        adds = [f"add-{i}" for i in range(20)]
        adder = _start(lambda: [ctx.add({"role": "user", "content": a}) for a in adds])
        _join(adder)
        assert not s.returned.is_set()  # 추가는 요약을 기다리지 않았다
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        retained = [f"filler-{i} " + "x" * 400 for i in range(6, 12)]
        assert _contents(ctx) == retained + adds
        assert len(_history(ctx)) == 12 + 20
        assert [_history(ctx)[h] for h in ctx.cache_ordinals()] == _contents(ctx)
        assert _resumed(ctx) == _contents(ctx)

    def test_fork_during_the_summary_gets_a_consistent_copy(self, ctx, tmp_path):
        """요약이 멈춰 있는 동안 fork 가 끝나고, 자식은 압축 전의 한 시점을 받는다(요약 없이 레코드 전부)."""
        _fill(ctx)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        before = _contents(ctx)
        child = tmp_path / "child"
        fork = _start(ctx.fork_context_to, child)
        _join(fork)
        assert not s.returned.is_set()
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        resumed = ContextManager(child, resume=True)
        assert [m["content"] for m in resumed.get_raw_messages()] == before
        assert resumed.summary == ""

    @pytest.mark.parametrize("entry", ["ensure_within", "compact_now", "force_fit"])
    def test_no_model_call_or_progress_notice_holds_the_ctx_lock(
        self, ctx, tmp_path, monkeypatch, entry
    ):
        """경계 모양·전사 모양·매체 설명 — 세 모델 호출과 압축 진행 알림 어느 것도 이 스레드가 ctx 락을 쥔 채 부르지
        않는다(쥐고 부르면 그 호출 내내 다른 스레드가 기다린다). 세 입구 모두."""
        monkeypatch.chdir(tmp_path)
        img = media.make_ref(png(tmp_path / "a.png")).to_dict()
        ctx.add({"role": "user", "content": "look", "media": [img]})
        _fill(ctx)
        held: list[tuple[str, bool]] = []

        def summariser(messages, shape="transcript"):
            held.append((shape, ctx._lock._is_owned()))
            return "not a summary" if shape == "boundary" else "SUMMARY"

        def describer(refs):
            held.append(("describe", ctx._lock._is_owned()))
            return {}

        real_progress = manager_mod.render_compaction_progress

        def progress(**kw):
            held.append((f"progress {kw['phase']}", ctx._lock._is_owned()))
            real_progress(**kw)

        monkeypatch.setattr(manager_mod, "render_compaction_progress", progress)
        ctx.set_compactor(summariser, boundary_room=lambda: 10**9)
        ctx.set_describer(describer)
        if entry == "ensure_within":
            ctx.ensure_within(ctx.get_estimated_tokens() - 1)
        elif entry == "compact_now":
            assert ctx.compact_now().compacted
        else:
            assert ctx.force_fit(10**9)
        assert ctx.compaction_count == 1
        assert [name for name, _ in held] == [
            "progress start",
            "describe",
            "boundary",
            "transcript",
            "progress done",
        ]
        assert [name for name, owned in held if owned] == []

    def test_summary_inputs_are_read_under_the_ctx_lock(
        self, ctx, tmp_path, monkeypatch
    ):
        """모델 호출은 락 밖이어도 그 입력 — 전사·경계 접두와 내보낼 매체 칸 — 은 ctx 락 안에서 읽는다. 다른 스레드가
        캐시를 바꾸거나 매체 칸을 제자리에서 고치는 중의 레코드를 읽지 않게."""
        monkeypatch.chdir(tmp_path)
        img = media.make_ref(png(tmp_path / "a.png")).to_dict()
        ctx.add({"role": "user", "content": "look", "media": [img]})
        _fill(ctx)
        reads: list[tuple[str, bool]] = []

        def spy(name, read):
            def wrapped(*args, **kwargs):
                reads.append((name, ctx._lock._is_owned()))
                return read(*args, **kwargs)

            return wrapped

        monkeypatch.setattr(
            ctx, "_transcript_input", spy("transcript", ctx._transcript_input)
        )
        monkeypatch.setattr(
            ctx, "_boundary_messages", spy("boundary", ctx._boundary_messages)
        )
        monkeypatch.setattr(
            media.MediaRef, "from_dict", spy("media", media.MediaRef.from_dict)
        )

        def summariser(messages, shape="transcript"):
            return "not a summary" if shape == "boundary" else "SUMMARY"

        ctx.set_compactor(summariser, boundary_room=lambda: 10**9)
        ctx.set_describer(lambda refs: {})
        assert ctx.compact_now().compacted
        assert {name for name, _ in reads} == {"transcript", "boundary", "media"}
        assert [name for name, owned in reads if not owned] == []

    def test_compact_now_reports_this_compaction_not_the_adds(self, ctx, tmp_path):
        """``/compact`` 의 수는 그 압축의 전·후다 — 요약하는 동안 다른 스레드가 내보낸 것보다 많이 붙여도 "압축했다"
        이고, 전·후는 붙인 레코드를 세지 않는다. 컨텍스트 뷰의 마지막 압축도 같은 수다."""
        _fill(ctx)
        start = _contents(ctx)
        s = _Summariser(ctx)
        results: list = []
        t = _compacting(ctx, s, lambda: results.append(ctx.compact_now()))
        for i in range(8):  # 요약이 내보내는 6개보다 많이
            ctx.add({"role": "user", "content": f"add-{i} " + "y" * 400})
        s.release.set()
        _join(t)
        (r,) = results
        assert r.compacted and not r.error
        assert (r.before, r.after) == (
            _tokens(tmp_path / "a", start),
            _tokens(tmp_path / "b", start[6:]),
        )
        assert ctx.get_estimated_tokens() > r.before  # 전체로는 늘었다
        view = ctx.context_view()["summary"]
        assert (view["before_tokens"], view["after_tokens"]) == (r.before, r.after)


class TestWorldChangedDuringTheSummary:
    """3단계가 2단계 동안 바뀐 세상을 만났을 때 — 경우마다 결정한 대로(``ContextManager._compact`` docstring)."""

    def test_another_compaction_cannot_start_meanwhile(self, ctx):
        """다른 압축의 커밋은 일어날 수 없다: 두 번째 ``compact_now`` 는 요약하지 않고 오류 결과로 돌아온다."""
        _fill(ctx)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        second = ctx.compact_now()
        assert second.error == "another compaction is in progress"
        assert not second.compacted
        s.release.set()
        _join(t)
        assert len(s.calls) == 1
        assert ctx.compaction_count == 1
        assert ctx.compact_now().error == ""  # 끝난 뒤에는 다시 할 수 있다

    def test_records_evicted_meanwhile_stay_out(self, ctx, tmp_path):
        """요약 중 다른 스레드의 ``force_fit``(서버 거절 — 요약 진행 중이라 곧장 FIFO): 커밋은 성공하고, FIFO 가 뺀
        레코드는 되살아나지 않으며, 메모리와 디스크가 같은 캐시를 말한다. 압축의 "전" 에 FIFO 가 뺀 레코드는 없다."""
        _fill(ctx)
        s = _Summariser(ctx)
        results: list = []
        t = _compacting(ctx, s, lambda: results.append(ctx.compact_now()))
        assert ctx.force_fit(10**9)
        after_fifo = _contents(ctx)
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        assert ctx.summary == "SUMMARY"
        assert set(_contents(ctx)) <= set(after_fifo)
        assert _resumed(ctx) == _contents(ctx)
        (r,) = results
        assert (r.before, r.after) == (
            _tokens(tmp_path / "a", after_fifo),
            _tokens(tmp_path / "b", _contents(ctx)),
        )

    def test_eviction_past_a_pinned_request_never_moves_the_resume_boundary_back(
        self, ctx
    ):
        """FIFO 가 요약 구간 너머(남길 레코드)까지 버렸고 그 사이에 핀된 요청이 남았다 — 커밋이 resume 경계를 그 핀으로
        되돌리면 FIFO 가 버린 레코드가 resume 에서 돌아온다."""
        for i in range(12):
            rec = {"role": "user", "content": f"r{i} " + "x" * 400}
            if i == 7:
                rec["request_id"] = "u-7"
            ctx.add(rec)
        ctx.set_open_requests(lambda: ["u-7"])
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)  # 내보낼 구간 r0..r5 쯤, r7 은 핀
        keep = ("r7 ", "r10 ", "r11 ")
        floor = sum(
            ctx._scaled_tokens(m)
            for m in ctx.get_raw_messages()
            if m["content"].startswith(keep)
        )
        with ctx._lock:  # 다른 스레드의 FIFO — r0..r9 까지(핀 r7 은 건너뛴다)
            ctx._evict_fifo(floor)
        assert _contents(ctx)[:2] == ["r7 " + "x" * 400, "r10 " + "x" * 400]
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        resumed = _resumed(ctx)
        assert not any(c.startswith(("r8 ", "r9 ")) for c in resumed)
        assert resumed == ["r10 " + "x" * 400, "r11 " + "x" * 400]

    def test_records_folded_meanwhile_stay_out(self, ctx):
        """요약 중 fold(형식 개입 쌍을 접음): 커밋은 성공하고 접힌 쌍은 돌아오지 않는다."""
        _fill(ctx)
        ctx.add({"role": "assistant", "content": "bad emission"})
        ctx.add({"role": "user", "tool": "", "recovery": "format", "content": "nudge"})
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        assert ctx.fold_resolved_interventions(assume_tail_resolved=True) == 2
        # 접힌 뒤에 붙는 성공 레코드 — resume 의 fold 가 같은 판정을 하는 근거
        ctx.add({"role": "assistant", "content": "good", "ops": [{"action": "wait"}]})
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        assert "nudge" not in _contents(ctx)
        assert "bad emission" not in _contents(ctx)
        assert _resumed(ctx) == _contents(ctx)

    def test_media_marked_meanwhile_is_committed_as_marked(
        self, ctx, tmp_path, monkeypatch
    ):
        """요약 중 다른 스레드가 내보낼 레코드의 매체에 칸을 적었다(``record_on_media``) — 레코드는 제자리에서 고쳐지므로
        커밋은 그대로 가고, 매체 목록은 고친 칸으로 짓는다(막힌 매체는 목록에 없다)."""
        monkeypatch.chdir(tmp_path)
        img = media.make_ref(png(tmp_path / "a.png")).to_dict()
        ctx.add({"role": "user", "content": "look", "media": [img]})
        _fill(ctx)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        ctx.record_on_media("blocked", {img["sha256"]: "rejected"})
        s.release.set()
        _join(t)
        assert ctx.compaction_count == 1
        assert "look" not in _contents(ctx)
        assert ctx.media_list == []
        (first,) = [r for r in store.load_records(ctx.history_path) if r.get("media")]
        assert first["media"][0]["blocked"] == "rejected"
        assert _resumed(ctx) == _contents(ctx)

    def test_restart_record_meanwhile_is_kept(self, ctx):
        """요약 중 재시작 기록(``record_restart`` — 덧붙이기 하나): 꼬리에 남는다."""
        _fill(ctx)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        assert record_restart(ctx)
        s.release.set()
        _join(t)
        assert ctx.get_raw_messages()[-1]["tool"] == "interrupt"
        assert _resumed(ctx) == _contents(ctx)

    @pytest.mark.parametrize(
        "fail", [RuntimeError("provider stopped"), KeyboardInterrupt()]
    )
    def test_a_failed_or_stopped_summary_leaves_the_context_as_without_the_attempt(
        self, ctx, fail
    ):
        """요약 호출이 예외·정지로 끝났다 — 3단계가 없다. 캐시는 원래 것 + 그 사이 붙은 레코드, compaction.json 은
        없고(쓴 적 없음), 진행 중 표시는 내려가 다음 압축이 돈다."""
        _fill(ctx)
        before = _contents(ctx)
        s = _Summariser(ctx, fail=fail)
        t = _compacting(ctx, s, ctx.compact_now)
        ctx.add({"role": "user", "content": "meanwhile"})
        s.release.set()
        _join(t)
        if isinstance(fail, KeyboardInterrupt):
            assert [type(e) for e in t.errors] == [KeyboardInterrupt]
        else:
            assert t.errors == []
        assert _contents(ctx) == before + ["meanwhile"]
        assert ctx.compaction_count == 0 and ctx.summary == ""
        assert not (ctx.session_dir / "compaction.json").exists()
        ctx.set_compactor(lambda _m: "S")
        assert ctx.compact_now().compacted

    def test_a_stop_as_the_compaction_starts_leaves_no_mark(self, ctx, monkeypatch):
        """정지(KeyboardInterrupt)는 문장 사이 어디에나 온다 — 진행 중 표시를 세운 뒤 그것을 내리는 ``try`` 에 들기
        전에 오면 표시가 남아 이 컨텍스트의 압축이 영영 "진행 중" 이 된다. 압축 시작의 시각 재기에서 정지가 나도 다음
        압축이 돈다."""
        _fill(ctx)
        ctx.set_compactor(lambda _m: "S")
        stops = [KeyboardInterrupt()]

        def monotonic():
            if stops:
                raise stops.pop()
            return time.monotonic()

        monkeypatch.setattr(
            manager_mod,
            "time",
            types.SimpleNamespace(monotonic=monotonic, time=time.time),
        )
        with pytest.raises(KeyboardInterrupt):
            ctx.compact_now()
        assert ctx.compact_now().compacted


class TestForceFitConcurrentWithAdd:
    def test_adds_during_force_fit_are_kept_and_the_shrink_is_reported(self, ctx):
        """``force_fit`` 의 요약 중 다른 스레드가 레코드 8개를 덧붙였다(요약이 빼는 6개보다 많이). 목표가 실측에 거의
        같아 비율 FIFO 는 한 칸만 뺀다 — "줄었나" 는 이 호출이 뺀 것으로만 세므로(참) 앞으로 가기 위한 한 칸을 더 빼지
        않는다. 덧붙인 레코드는 끝에 그 순서로 남는다."""
        _fill(ctx)
        s = _Summariser(ctx)
        result: list[bool] = []
        t = _compacting(
            ctx, s, lambda: result.append(ctx.force_fit(10**9, actual_tokens=10**9 + 1))
        )
        adds = [f"add-{i}" for i in range(8)]
        for a in adds:
            ctx.add({"role": "user", "content": a})
        s.release.set()
        _join(t)
        assert result == [True]
        assert (
            _contents(ctx) == [f"filler-{i} " + "x" * 400 for i in range(7, 12)] + adds
        )
        assert _resumed(ctx) == _contents(ctx)


class TestStateFiles:
    def test_compaction_json_is_written_only_under_the_ctx_lock(self, ctx, monkeypatch):
        """compaction.json 을 쓰는 순간마다 쓰는 스레드가 ctx 락을 쥐고 있다 — 압축 커밋, 요약 중 다른 스레드의 FIFO
        (진짜 한계 너머), ``force_fit`` 의 한 칸. 쓰기 자체는 ``fsio.atomic_write_json``(임시 파일 + 교체)이다."""
        writes: list[bool] = []
        real = store.atomic_write_json

        def spy(path, data):
            if path.name == "compaction.json":
                writes.append(ctx._lock._is_owned())
            real(path, data)

        monkeypatch.setattr(store, "atomic_write_json", spy)
        _fill(ctx, n=20)
        s = _Summariser(ctx)
        t = _compacting(ctx, s, ctx.compact_now)
        ctx.ensure_within(300)  # 비율 1.0 — 한계 = 목표치, FIFO 가 경계를 적는다
        s.release.set()
        _join(t)
        ctx.force_fit(10**9)
        assert len(writes) >= 3
        assert all(writes)
        saved = json.loads((ctx.session_dir / "compaction.json").read_text("utf-8"))
        assert saved["compaction_count"] == ctx.compaction_count == 2


class TestBulkMutationPoint:
    def test_every_non_append_change_goes_through_one_point(self):
        """렌더 미러를 버리는 곳은 ``_mark_bulk_mutation`` 하나다 — 압축 커밋·FIFO 한 칸·fold·resume 복원·매체 칸
        적기가 모두 그것을 부른다. 다른 곳에서 미러를 직접 비우면(또는 새 변형이 그것을 건너뛰면) 여기서 드러난다."""
        source = inspect.getsource(ContextManager)
        assert source.count("self._nl_cache = None") == 1
        assert "self._nl_cache = None" in inspect.getsource(
            ContextManager._mark_bulk_mutation
        )
        callers = {
            name
            for name, f in vars(ContextManager).items()
            if callable(f)
            and name != "_mark_bulk_mutation"
            and "self._mark_bulk_mutation()" in inspect.getsource(f)
        }
        assert callers == {
            "_compact",
            "_pop_oldest_evictable",
            "fold_resolved_interventions",
            "_restore_cache",
            "record_on_media",
        }

    def test_an_in_place_media_change_is_rendered(self, ctx, tmp_path, monkeypatch):
        """길이가 그대로인 변형(매체 칸 적기)도 다음 요청에 보인다 — 미러가 길이로는 낡은 줄 모른다."""
        monkeypatch.chdir(tmp_path)
        img = media.make_ref(png(tmp_path / "a.png")).to_dict()
        ctx.add({"role": "user", "content": "look", "media": [img]})
        before = ctx.get_messages()
        ctx.record_on_media("description", {img["sha256"]: "A blue box."})
        after = ctx.get_messages()
        assert after != before
        fresh = ContextManager(ctx.session_dir, resume=True).get_messages()
        assert after == fresh
