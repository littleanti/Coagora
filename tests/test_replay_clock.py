"""`--resume` 의 재생과 뒤로 간 시계 — `render.replay_order`.

세션 하나를 진짜 시간으로 적어 두고(`_Story`), 그 가운데 어디서든 시계를 뒤로 돌려 같은 일을 다시 적는다. 재생은 시계가 고른 세션의
것과 같은 카드에 같은 말을 같은 순서로 놓아야 하고, 보이는 시각은 기록의 것 그대로여야 한다. 시계가 뒤로 간 적이 없는 세션의 순서는
시각 순서 그대로다.
"""

from __future__ import annotations

import json
import random
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_cli.constants import INTERRUPT_NOTICE, RESTART_NOTICE
from agent_cli.main_input import human_addr
from agent_cli.render import replay_order
from agent_cli.render.web import WebRenderer, _iso_to_epoch
from tests import test_web_parallel_turns as web_turns
from tests.oracle.driver import call, closing_ids

START = 1_790_000_000.0
STEPS = (0.5, 0.97, 5.0, 3600.0)


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


class _Story:
    """적힌 일들 — ``step`` 초를 ``at`` 번째 일부터 뒤로 돌린 시계로. 일과 일 사이는 0.05초다."""

    def __init__(self, path, *, at: int = 10**9, step: float = 0.0, tags: bool = True):
        self.path, self.at, self.step, self.tags = path, at, step, tags
        self.n = 0
        self.main: list[dict] = []
        self.scopes: list[dict] = []
        self.inner: dict[str, list[dict]] = {}
        path.mkdir(parents=True, exist_ok=True)

    def _now(self) -> float:
        self.n += 1
        return START + self.n * 0.05 - (self.step if self.n > self.at else 0.0)

    def say(self, text: str, task: str = "") -> int:
        rec = {"role": "user", "content": text, "ts": _iso(self._now())}
        if task and self.tags:
            rec["task_id"] = task
        self.main.append(rec)
        return len(self.main) - 1

    def think(self, ctx_dir: str, text: str, **more) -> None:
        op = {"action": "complete", "action_input": {"result": text}}
        rec = {"role": "assistant", "ops": [op], "ts": _iso(self._now()), **more}
        self.inner.setdefault(ctx_dir, []).append(rec)

    def ask(self, key: str, text: str, **more) -> None:
        """에이전트의 런을 여는 레코드 — 갚을 요청이면 ``request_id`` 를 싣는다."""
        rec = {"role": "user", "content": text, "ts": _iso(self._now()), **more}
        if self.tags:
            rec["task_id"] = key
        self.inner.setdefault(f"agents/{key}", []).append(rec)

    def open(self, task: str, *, hidx: int | None = None, **data) -> None:
        rec = {
            "event": "scope_start",
            "task_id": task,
            "kind": "run",
            "parent": "",
            **data,
        }
        if hidx is not None and self.tags:
            rec["hidx"] = hidx
        self.scopes.append({**rec, "ts": self._now()})

    def close(self, task: str) -> None:
        self.scopes.append({"event": "scope_end", "task_id": task, "kind": "run", "success": True, "ts": self._now()})  # fmt: skip

    def events(self) -> list[tuple[str, dict]]:
        """재생이 낸 카드와 스코프 — 순서대로."""
        for ctx_dir, recs in self.inner.items():
            (self.path / ctx_dir).mkdir(parents=True, exist_ok=True)
            text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs)
            (self.path / ctx_dir / "history.jsonl").write_text(text, "utf-8")
        text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self.scopes)
        (self.path / "scopes.jsonl").write_text(text, "utf-8")
        renderer = WebRenderer(session_dir=str(self.path))
        renderer.replay_session(self)
        return [(e, dict(d)) for e, d in renderer.hub.events]

    # `ContextManager` 의 얼굴
    def get_raw_messages(self) -> list[dict]:
        return self.main

    def cache_ordinals(self) -> list[int]:
        return list(range(len(self.main)))


def _turns(s: _Story) -> None:
    """차례로 도는 턴 셋."""
    for t in ("t-1", "t-2", "t-3"):
        s.open(t, kind="turn")
        for text in ("asks", "looks", "answers"):
            s.say(f"{t} {text}", t)
        s.close(t)


def _together(s: _Story) -> None:
    """함께 도는 턴 둘, 그 뒤 하나."""
    s.open("t-1", kind="turn")
    s.say("t-1 asks", "t-1")
    s.open("t-2", kind="turn")
    s.say("t-2 asks", "t-2")
    s.say("t-1 looks", "t-1")
    s.say("t-2 looks", "t-2")
    s.say("t-1 answers", "t-1")
    s.close("t-1")
    s.open("t-3", kind="turn")
    s.say("t-2 answers", "t-2")
    s.say("t-3 asks", "t-3")
    s.close("t-2")
    s.say("t-3 answers", "t-3")
    s.close("t-3")


def _nested(s: _Story) -> None:
    """턴 안의 스킬 — 제 기록은 제 폴더에 있다."""
    s.open("t-1", kind="turn")
    called = s.say("t-1 calls the skill", "t-1")
    s.open("sk-1", kind="skill", parent="t-1", hidx=called, ctx_dir="skill_one")
    for text in ("skill works", "skill ends"):
        s.think("skill_one", text)
    s.close("sk-1")
    s.say("t-1 answers", "t-1")
    s.close("t-1")


def _serial(s: _Story) -> None:
    """직렬 방 — main 의 말은 어느 스코프의 것도 아니고, 스킬은 부른 말과 그 결과 사이에 선다."""
    for i in (1, 2):
        called = s.say(f"calls skill {i}")
        s.open(f"sk-{i}", kind="skill", hidx=called, ctx_dir=f"skill_{i}")
        s.think(f"skill_{i}", f"skill {i} works")
        s.close(f"sk-{i}")
        s.say(f"has the result {i}")


def _agent(s: _Story) -> None:
    """상주 에이전트 — 런 셋의 기록이 한 파일에 이어진다. 둘째는 알림이 열었다(id 가 없다)."""
    s.say("asks the agent")
    for i in (1, 2, 3):
        run, text = f"agt-a#r-{i}", f"run {i}, please"
        s.open(run, item=f"r-{i}", items=[f"r-{i}"], label=text, ctx_dir="agents/agt-a")  # fmt: skip
        s.ask("agt-a", text, **({} if i == 2 else {"request_id": f"r-{i}"}))
        s.think("agents/agt-a", f"run {i} works")
        s.think("agents/agt-a", f"run {i} answers")
        s.close(run)
    s.say("has the answers")


STORIES = {f.__name__[1:]: f for f in (_turns, _together, _nested, _serial, _agent)}


def _line(event: str, d: dict) -> tuple:
    text = d.get("content") or (d.get("final") or "") if "scope" not in event else ""
    return event, d.get("task_id", ""), str(text)


def _cards(events) -> dict[str, list[str]]:
    """카드(스코프) → 열리고 닫히는 사이에 그 안에 놓인 말. 어느 카드에도 들지 못한 말은 ``lost``, 카드 밖의 말은 ``""``."""
    cards: dict[str, list[str]] = {"": [], "lost": []}
    shut = set()
    for event, task, text in (_line(e, d) for e, d in events):
        if event == "scope_start":
            cards[task] = []
        elif event == "scope_end":
            shut.add(task)
        elif event in ("user_message", "assistant_turn"):
            cards[task if task in cards and task not in shut else "lost"].append(text)
    assert shut == set(cards) - {"", "lost"}
    return cards


def _runs(events) -> dict[str, list[int]]:
    """에이전트의 런 카드 → 그 안에 보인 레코드의 줄 번호."""
    cards: dict[str, list[int]] = {}
    shut = set()
    for event, d in events:
        task = d.get("task_id") or ""
        if "#" not in task:
            continue
        if event == "scope_start":
            cards[task] = []
        elif event == "scope_end":
            shut.add(task)
        elif d.get("hidx") is not None and d["hidx"] not in cards[task]:
            assert task not in shut
            cards[task].append(d["hidx"])
    return cards


def _asked(rec: dict) -> bool:
    """에이전트가 받은 말 — 그 카드는 이것을 보이지 않는다(🤝 창의 것이다)."""
    return rec["role"] == "user" and "tool" not in rec


def _by_time(path) -> dict[str, list[int]]:
    """종전의 규칙 — 런마다 시각이 그 시작과 끝 사이(1ms 여유)인 레코드의 줄 번호."""
    scopes = _lines(path / "scopes.jsonl")
    ends: dict[str, float] = {}
    for r in scopes:
        if r["event"] == "scope_end":
            task = r.get("task_id")
            ends[task] = max(r["ts"], ends.get(task, 0.0))
    cards = {}
    for r in scopes:
        task = r.get("task_id", "")
        if r["event"] == "scope_start" and "#" in task:
            file = path / r.get("ctx_dir", "none") / "history.jsonl"
            cards[task] = [
                n
                for n, rec in enumerate(_lines(file) if file.exists() else [])
                if not _asked(rec)
                and r["ts"] - 0.001 <= _iso_to_epoch(rec["ts"]) <= ends[task] + 0.001
            ]
    return cards


def _lines(path) -> list[dict]:
    return [json.loads(x) for x in path.read_text("utf-8").splitlines()]


def _told(tmp_path, story: str, **clock) -> _Story:
    s = _Story(tmp_path, **clock)
    STORIES[story](s)
    return s


def _without_ends(events) -> list[tuple]:
    return [_line(e, d) for e, d in events if e != "scope_end"]


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("story", STORIES)
def test_the_clock_may_go_back_anywhere(tmp_path, story, step):
    whole = _told(tmp_path / "true", story)
    want = whole.events()
    cards = _cards(want)
    assert cards["lost"] == [] and all(
        v for k, v in cards.items() if k not in ("", "lost")
    )
    for at in range(1, whole.n):
        s = _told(tmp_path / str(at), story, at=at, step=step)
        got = s.events()
        assert _cards(got) == cards, at
        if story in (
            "turns",
            "nested",
            "serial",
        ):  # 한 줄기의 대화 — 카드가 서는 자리까지
            assert _without_ends(got) == _without_ends(want), at
        # 보이는 시각은 기록의 것이다
        shown = {_line(e, d): d["ts"] for e, d in got}
        for rec in s.scopes:
            assert shown[(rec["event"], rec["task_id"], "")] == rec["ts"]
        for rec in s.main:
            line = ("user_message", rec.get("task_id", ""), rec["content"])
            assert _iso_to_epoch(shown[line]) == _iso_to_epoch(rec["ts"])


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("story", STORIES)
def test_an_old_session_without_ids_keeps_both_orders(tmp_path, story, step):
    """레코드가 제 스코프를 모르는 세션 — 말은 밖에 선다(종전과 같다). 두 파일의 순서와, 제 폴더에 기록이 있는 스킬 카드의 속은
    그대로다. 에이전트의 기록은 런을 연 레코드를 알 수 없어 종전대로 시각으로 자른다."""
    whole = _told(tmp_path / "true", story, tags=False)
    cards = _cards(whole.events())
    for at in range(1, whole.n):
        s = _told(tmp_path / str(at), story, at=at, step=step, tags=False)
        got = s.events()
        if story == "agent":
            assert _runs(got) == _by_time(s.path), at
        else:
            assert _cards(got) == cards, at
        assert [(e, d["task_id"]) for e, d in got if "scope" in e] == [
            (r["event"], r["task_id"]) for r in s.scopes
        ]


def test_a_turn_that_never_ended_is_closed_after_its_words(tmp_path):
    s = _Story(tmp_path, at=2, step=0.97)
    s.open("t-1", kind="turn")
    for text in ("asks", "looks", "looks again"):
        s.say(f"t-1 {text}", "t-1")
    assert _cards(s.events()) == {
        "": [], "lost": [], "t-1": ["t-1 asks", "t-1 looks", "t-1 looks again"],
    }  # fmt: skip


# ── 시계가 뒤로 간 적이 없는 세션 ───────────────────────────────


def _rows(*recs) -> list[tuple[int, dict]]:
    return list(enumerate(recs))


def _rec(t, task: str = "") -> dict:
    return {"ts": t, **({"task_id": task} if task else {})}


def _scope(t: float, event: str, task: str, **data) -> tuple[float, str, dict]:
    return t, f"scope_{event}", {"task_id": task, "ts": t, **data}


def _merged(scopes, rows):
    return replay_order.merge(list(scopes), rows, _iso_to_epoch)


@pytest.mark.parametrize("seed", range(60))
def test_without_a_step_the_order_is_that_of_the_time(seed):
    """시각으로 늘어놓고, 레코드 앞에 그때까지의 이벤트를 낸다. 스레드들이 몇 ms 어긋나게 적은 줄, 시작 시각을 나눠 가진 옛 묶음,
    끝이 없는 스코프, 시각이 없는 레코드가 섞여 있어도 그렇다."""
    rnd = random.Random(seed)
    batch = 100.0
    scopes, rows, now, live = [], [], 100.0, []
    for n in range(80):
        now += rnd.choice([0.0, 0.004, 0.3, 40.0])
        what = rnd.random()
        if what < 0.25:
            task = f"s-{n}"
            at = batch if rnd.random() < 0.3 else now
            batch = at
            scopes.append(_scope(at, "start", task))
            live.append(task)
        elif what < 0.45 and live:
            task = live.pop(rnd.randrange(len(live)))
            scopes.append(_scope(now, "end", task))
        else:
            rec = _rec(now, rnd.choice([*live, ""]))
            rows.append((len(rows), {} if rnd.random() < 0.1 else rec))
    for i in range(1, len(scopes)):  # 이웃한 두 줄이 몇 ms 뒤바뀌어 적혔다
        if (
            scopes[i][0] - scopes[i - 1][0] < 0.01
            and scopes[i][2]["task_id"] != scopes[i - 1][2]["task_id"]
        ):
            scopes[i - 1 : i + 1] = scopes[i], scopes[i - 1]
    if scopes:
        scopes += [(scopes[-1][0], "scope_end", {"task_id": t}) for t in live]
    got, cuts, step = _merged(scopes, rows)
    assert step == 0.0
    assert got == sorted(scopes, key=lambda s: s[0])
    done = 0
    for (_hidx, rec), cut in zip(rows, cuts, strict=True):
        if rec:
            done = max(done, sum(s[0] <= rec["ts"] for s in scopes))
        assert cut == done


def test_a_time_that_cannot_be_read_lets_everything_pass():
    scopes = [_scope(1.0, "start", "a"), _scope(2.0, "end", "a")]
    assert _merged(scopes, _rows(_rec("not a time"), _rec(3.0)))[1] == [2, 2]
    assert _merged(scopes, _rows({}, _rec(1.5)))[1] == [0, 1]


def test_a_pinned_request_is_not_a_step():
    """핀된 요청은 서수보다 뒤에, 빠진 레코드들 다음에 선다 — 시각이 줄어 보여도 시계 탓이 아니다."""
    rows = [(0, _rec(1.0)), (2, _rec(30.0)), (3, _rec(40.0)), (1, _rec(20.0)), (4, _rec(50.0))]  # fmt: skip
    assert _merged([_scope(35.0, "start", "a"), _scope(36.0, "end", "a")], rows)[1:] == ([0, 0, 2, 2, 2], 0.0)  # fmt: skip


# ── 흔적 ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("scopes", "rows", "cuts"),
    [
        # 끝이 마지막 말보다 이르다
        ([(90, "start"), (99.5, "end")], [95, 100.0], [1, 1]),
        # 첫 말이 시작보다 이르다
        ([(100.0, "start"), (103, "end")], [99.5, 101], [1, 1]),
        # 끝이 제 시작보다 이르다 — 폭이 작아도 한 스레드의 일이다
        ([(100.0, "start"), (99.95, "end")], [100.01], [1]),
    ],
)
def test_one_scope_alone_shows_the_step(scopes, rows, cuts):
    events = [_scope(t, e, "a") for t, e in scopes]
    got, at, step = _merged(events, _rows(*(_rec(t, "a") for t in rows)))
    assert (got, at) == (events, cuts) and step > 0


def test_a_time_that_has_passed_stays_passed():
    """끝은 제 마지막 말을 기다렸다가 선다 — 그다음 레코드의 시각이 끝보다 작아도, 그 시각은 이미 지났다."""
    scopes = [_scope(99.0, "start", "a"), _scope(100.5, "end", "a")]
    rows = _rows(_rec(99.1, "a"), _rec(101.0), _rec(100.2, "a"), _rec(99.5))
    assert _merged(scopes, rows)[1] == [1, 1, 1, 2]


def test_an_agents_own_file_shows_the_step():
    """세션의 두 파일에는 흔적이 없고 에이전트의 기록에만 있다 — 런의 끝보다 늦어 보이는 말도 그 런의 것이다."""
    run = _scope(90.0, "start", "a#r-1", item="r-1", ctx_dir="agents/a")
    after = _scope(120.0, "start", "a#r-2", item="r-2", ctx_dir="agents/a")
    scopes = [run, _scope(99.5, "end", "a#r-1"), after, _scope(130.0, "end", "a#r-2")]

    def divided(*times):
        said = [(n, _rec(t, "a")) for n, t in enumerate(times)]
        for n, item in ((0, "r-1"), (3, "r-2")):
            said[n][1].update(role="user", request_id=item)
        cards = replay_order.records_by_run("agents/a", said, scopes, 0.0, _iso_to_epoch)  # fmt: skip
        assert [d["task_id"] for d, _own in cards] == ["a#r-1", "a#r-2"]
        return [[n for n, _msg in own] for _d, own in cards]

    assert divided(90.0, 100.1, 99.3, 120.5) == [[0, 1, 2], [3]]
    # 흔적이 없으면 시각으로 자른다 — 런 사이의 레코드는 어느 런의 것도 아니다
    assert divided(90.0, 99.0, 100.1, 120.5) == [[0, 1], [3]]


@pytest.mark.parametrize("step", [0.0, 0.97])
def test_an_agents_file_is_read_once(tmp_path, monkeypatch, step):
    """런마다 다시 읽으면 오래 쓴 에이전트의 재생이 런 수의 제곱으로 느려진다. 에이전트마다 제 기록이다."""
    read = []
    real = WebRenderer._scope_history
    monkeypatch.setattr(
        WebRenderer, "_scope_history", lambda *a: read.append(a[1]) or real(*a)
    )
    s = _Story(tmp_path, at=9, step=step)
    runs = [f"{who}#r-{who}{n}" for n in range(4) for who in "ab"]
    for run in runs:
        who, item = run.split("#")
        s.open(run, item=item, ctx_dir=f"agents/{who}")
        s.ask(who, "please", request_id=item)
        s.think(f"agents/{who}", f"works {item}")
        s.close(run)
    want = {run: [f"works {run.split('#')[1]}"] for run in runs}
    assert _cards(s.events()) == {"": [], "lost": [], **want}
    assert read == ["agents/a", "agents/b"]


@pytest.mark.parametrize("step", [0.0, 0.97])
@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_a_line_break_inside_the_words_is_not_the_end_of_a_record(tmp_path, sep, step):
    """유니코드의 줄 가름 문자는 JSON 이 그대로 싣는다 — 여는 말에 있어도 답에 있어도 레코드는 하나다."""
    s = _Story(tmp_path, at=5, step=step)
    for n in (1, 2):
        text = f"ask {n}{sep}please"
        s.open(f"a#r-{n}", item=f"r-{n}", label=text, ctx_dir="agents/a")
        s.ask("a", text)
        s.think("agents/a", f"works {n}")
        s.think("agents/a", f"answers{sep}{n}")
        s.close(f"a#r-{n}")
    events = s.events()
    assert _cards(events) == {
        "": [],
        "lost": [],
        **{f"a#r-{n}": [f"works {n}", f"answers{sep}{n}"] for n in (1, 2)},
    }
    assert _runs(events) == {"a#r-1": [1, 2], "a#r-2": [4, 5]}


def test_a_made_up_end_shows_nothing():
    """끝이 없던 스코프의 끝은 지어낸 것이다 — 그 뒤의 레코드는 시계 탓이 아니다."""
    scopes = [_scope(1.0, "start", "a"), (1.0, "scope_end", {"task_id": "a"})]
    assert _merged(scopes, _rows(_rec(5.0, "a")))[1:] == ([2], 0.0)


# ── 진짜 방이 적은 세션 ─────────────────────────────────────────


ANN = human_addr("ann")


class _Model:
    """main 은 곧 답하고 fork 를 한 번 부른다. 에이전트는 도구 한 번과 답 한 번이고, ``hold`` 번째 부름에서 놓아줄 때까지 기다린다."""

    def __init__(self):
        self.calls: dict[str, int] = {}
        self.forked = False
        self.hold = 0
        self.held, self.free = threading.Event(), threading.Event()

    def __call__(self, messages, system, model, capabilities, **kw):
        who = threading.current_thread().name
        n = self.calls[who] = self.calls.get(who, 0) + 1
        if not who.startswith("agent-agt-"):
            if "please fork" in str(messages[-1].get("content")) and not self.forked:
                self.forked = True
                out = call("agent", mode="run", task="look at it", context="fork")
            else:
                out = call("complete", result=f"main {n}", answers=closing_ids(messages))  # fmt: skip
            return web_turns.LLMResponse(content=out)
        if self.hold == 2 - n % 2:
            self.held.set()
            assert self.free.wait(20)
        if n % 2:
            out = call("read_file", path=f"no-such-{n}.txt")
        else:
            out = call("complete", result=f"agent {n}", answers=closing_ids(messages))
        return web_turns.LLMResponse(content=out)


@pytest.fixture(scope="module")
def real(tmp_path_factory):
    """``agent-cli web`` 이 적은 세션 폴더 — main 과의 이야기, fork 한 에이전트, 상주 에이전트 하나: 알림들, 같은 글의 알림 둘,
    사람의 말, 런 도중에 온 알림과 사람의 말, 그리고 ``--resume`` 뒤의 알림. 적는 동안의 시계는 고르다."""
    root = tmp_path_factory.mktemp("room")
    model, box = _Model(), {}

    def scenario(web):
        web.provider.call = model
        reg = web.server.agent_registry
        state = web.renderer.hub.sticky_payload

        def say(text):
            before = model.calls.copy()
            web.say("c-1", text, "ann")
            web_turns._until(
                lambda: (
                    model.calls != before and state("worker_state") == {"busy": False}
                ),
                text,
            )

        def handled(count):
            tm = reg.get(box["key"])
            web_turns._until(
                lambda: tm.handled >= count and tm.state == "idle", f"{count} handled"
            )

        def tell(text, author="main"):
            assert not reg.request(box["key"], text, author=author, expects_reply=False)

        if "key" in box:  # 다시 뜬 방
            web_turns._until(lambda: reg.get(box["key"]), "the agent is back")
            web_turns._until(lambda: reg.get(box["key"]).state == "idle", "it is idle")
            had = reg.get(box["key"]).handled
            for i in (1, 2):
                tell(f"after the restart {i}")
                handled(had + i)
            return
        for i in range(3):
            say(f"to main {i}")
        say("please fork")
        box["dir"] = Path(web.renderer._status_dir)
        scopes = box["dir"] / "scopes.jsonl"
        web_turns._until(lambda: "scope_end" in scopes.read_text("utf-8"), "the fork")
        say("to main, later")
        box["key"], err = reg.spawn(name="helper")
        assert not err
        web_turns._until(lambda: reg.get(box["key"]).state == "idle", "the helper")
        said = [("note 1", "main"), ("ping", "main"), ("ping", "main"), ("a question", ANN), ("note 2", "main"), ("one more question", ANN)]  # fmt: skip
        for i, (text, author) in enumerate(said, 1):
            tell(text, author)
            handled(i)
        for i, during in enumerate(("its first step", "its last step")):
            model.hold = i + 1
            tell(f"a long one, {i}")
            assert model.held.wait(20)
            tell(f"a note in {during}")
            tell(f"a word in {during}", ANN)
            model.hold = 0
            model.free.set()
            handled(len(said) + 3 * (i + 1))
            model.held.clear()
            model.free.clear()

    with pytest.MonkeyPatch.context() as mp:
        zero = time.monotonic()
        steady = lambda: START + time.monotonic() - zero
        mp.setattr(time, "time", steady)
        mp.setattr("agent_cli.context.manager._now_iso", lambda: _iso(steady()))
        web_turns._boot(root, mp, scenario)
        web_turns._boot(root, mp, scenario, "--resume", box["dir"].name)
    return box["dir"]


class _Saved:
    """저장된 세션 — ``step`` 초를 시각 ``cut`` 뒤부터 뒤로 돌린 시계로 다시 적은 것."""

    def __init__(self, path, real, *, cut: float = 9e9, step: float = 0.0):
        self.path = path
        turn = lambda t: t - step if t > cut else t
        for src in [real / "scopes.jsonl", *real.rglob("history.jsonl")]:
            recs = _lines(src)
            for r in recs:
                iso = isinstance(r["ts"], str)
                r["ts"] = _iso(turn(_iso_to_epoch(r["ts"]))) if iso else turn(r["ts"])
            self.write(src.relative_to(real), recs)

    def write(self, name, recs) -> None:
        (self.path / name).parent.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(r) + "\n" for r in recs)
        (self.path / name).write_text(text, "utf-8")

    def read(self, name) -> list[dict]:
        return _lines(self.path / name)

    def events(self) -> list[tuple[str, dict]]:
        self.main = self.read("history.jsonl")
        renderer = WebRenderer(session_dir=str(self.path))
        renderer.replay_session(self)
        return [(e, dict(d)) for e, d in renderer.hub.events]

    get_raw_messages = _Story.get_raw_messages
    cache_ordinals = _Story.cache_ordinals


def _cuts(real, seed: int, count: int) -> list[float]:
    """어디서든 — 적힌 일 둘 사이의 ``count`` 자리."""
    s = [r["ts"] for r in _lines(real / "scopes.jsonl")]
    for path in real.rglob("history.jsonl"):
        s += [_iso_to_epoch(r["ts"]) for r in _lines(path)]
    return random.Random(seed).sample(sorted(s)[:-1], count)


REAL_STEPS = (0.77, 0.97, 5.0, 3600.0)


def test_what_the_real_room_wrote(tmp_path, real):
    """견줄 것 — 시계가 고른 세션에서 런마다 제 말만 있고, 베껴 온 main 의 말과 재시작 알림은 어느 카드에도 없다."""
    s = _Saved(tmp_path, real)
    runs = _runs(s.events())
    assert runs == _by_time(s.path)
    opened, files, shown = [], {}, {}
    for task, lines in runs.items():
        key = task.split("#")[0]
        recs = files[key] = s.read(f"agents/{key}/history.jsonl")
        shown[key] = shown.get(key, set()) | set(lines)
        door = lines[0]  # 그 런이 처음 받은 말
        while door and _asked(recs[door - 1]) and recs[door - 1].get("task_id") == key:
            door -= 1
        opened.append((recs[door]["content"], "request_id" in recs[door]))
        between = {*range(door, lines[-1])} - {*lines}  # 카드에 없는 줄은 받은 말뿐이다
        assert all(_asked(recs[n]) for n in between)
        assert {recs[n].get("task_id") for n in lines} == {key}
    assert opened == [
        ("look at it", True), ("note 1", False), ("ping", False), ("ping", False),
        ("[user:ann]: a question", True), ("note 2", False), ("[user:ann]: one more question", True), ("a long one, 0", False), ("a long one, 1", False),
        ("a note in its last step", False), ("after the restart 1", False), ("after the restart 2", False),
    ]  # fmt: skip
    _forked, helper = files.values()
    hidden = []
    for recs, lines in zip(files.values(), shown.values()):
        hidden.append([r for n, r in enumerate(recs) if n not in lines])
    assert [r for r in hidden[0] if r["role"] == "assistant" and "main 1" in str(r)]
    assert [r for r in hidden[1] if not _asked(r)] == [r for r in helper if r.get("content") == RESTART_NOTICE]  # fmt: skip
    # 연 말 열하나, 런 도중에 온 사람의 말 둘, 재시작 알림
    assert len(hidden[1]) == 11 + 2 + 1
    assert [r["item"] for r in helper if "a note in its first step" in str(r)]


@pytest.mark.parametrize("step", REAL_STEPS)
def test_a_real_agents_cards_hold_their_own_words(tmp_path, real, step):
    want = _runs(_Saved(tmp_path / "true", real).events())
    for i, cut in enumerate(_cuts(real, int(step * 100), 40)):
        s = _Saved(tmp_path / str(i), real, cut=cut, step=step)
        assert _runs(s.events()) == want, cut


@pytest.mark.parametrize("step", [0.0, *REAL_STEPS])
def test_an_end_without_a_name_stops_nothing(tmp_path, real, step):
    """``scope_end`` 줄에 ``task_id`` 가 없다(손상된 파일) — 세션은 열리고, 다른 카드는 그대로다."""
    want = _runs(_Saved(tmp_path / "true", real).events())
    for i, cut in enumerate(_cuts(real, int(step * 100) + 2, 12)):
        s = _Saved(tmp_path / str(i), real, cut=cut, step=step)
        scopes = s.read("scopes.jsonl")
        n = random.Random(i).randrange(1, len(scopes))
        scopes.insert(n, {"event": "scope_end", "ts": scopes[n - 1]["ts"]})
        s.write("scopes.jsonl", scopes)
        got = s.events()
        assert _runs(got) == want, cut
        assert [r["ts"] for r in scopes if "task_id" not in r] == [
            d["ts"]
            for e, d in got
            if e == "scope_end" and "#" not in d.get("task_id", "")
        ]


@pytest.mark.parametrize("step", REAL_STEPS)
def test_a_stop_stays_in_its_run(tmp_path, real, step):
    """■ 로 멈춘 런의 기록은 재시작 알림과 같은 모양이다 — 그 런의 것이고, 다른 카드도 제 말을 지닌다."""
    want = _runs(_Saved(tmp_path / "true", real).events())
    for i, cut in enumerate(_cuts(real, int(step * 100) + 3, 12)):
        s = _Saved(tmp_path / str(i), real, cut=cut, step=step)
        for path in s.path.glob("agents/*/history.jsonl"):
            recs = _lines(path)
            tool = next(r for r in reversed(recs) if r.get("tool") == "read_file")
            tool.update(tool="interrupt", content=INTERRUPT_NOTICE)
            s.write(path.relative_to(s.path), recs)
        assert _runs(s.events()) == want, cut


def _drop_an_opener(recs, scopes):
    """런을 열고 죽었다 — 연 레코드가 적히지 않았다."""
    recs.pop(next(n for n, r in enumerate(recs) if r.get("content") == "note 2"))


def _another_text(recs, scopes):
    next(r for r in recs if r.get("content") == "note 1")["content"] = "rewritten"


def _no_label(recs, scopes):
    next(r for r in scopes if r.get("label") == "ping")["label"] = ""


def _two_ends(recs, scopes):
    """같은 이름의 스코프가 두 번 닫혔다 — 늦은 시각이 끝이다, 먼저 적혔어도."""
    _another_text(recs, scopes)
    task = next(r["task_id"] for r in scopes if r.get("label") == "note 1")
    n = next(n for n, r in enumerate(scopes) if (r["event"], r["task_id"]) == ("scope_end", task))  # fmt: skip
    scopes.insert(n, {**scopes[n], "ts": scopes[n]["ts"] + 0.1})


def _nameless_end(recs, scopes):
    _another_text(recs, scopes)
    scopes.append({"event": "scope_end", "ts": scopes[-1]["ts"]})


def _no_start(recs, scopes):
    """사람의 말이 연 런의 시작 줄이 상했다 — 그 말은 앞 런의 도중에 온 말처럼 보인다."""
    start = next(r for r in scopes if r.get("label") == "one more question")
    del start["ctx_dir"]


def _no_start_nor_opener(recs, scopes):
    """알림이 연 런의 시작 줄도 그것을 연 레코드도 없다 — 수는 맞고, 남은 것은 끝 줄의 이름뿐이다."""
    scopes.remove(next(r for r in scopes if r.get("label") == "note 2"))
    recs.remove(next(r for r in recs if r.get("content") == "note 2"))


def _another_notice(recs, scopes):
    """재시작 알림의 글이 다르다(다른 판이 적은 것) — 런 안의 멈춤과 가릴 수 없다."""
    next(r for r in recs if r.get("content") == RESTART_NOTICE)["content"] = (
        "Restarted."
    )


def _another_id(recs, scopes):
    """사람의 말이 연 런 둘 — 연 레코드가 서로의 id 를 싣고 있다."""
    ids = [r for r in recs if _asked(r) and "question" in r["content"]]
    ids[0]["request_id"], ids[1]["request_id"] = ids[1]["request_id"], ids[0]["request_id"]  # fmt: skip


def _no_stamps(recs, scopes):
    for r in recs:
        r.pop("task_id", None)


@pytest.mark.parametrize("step", REAL_STEPS)
@pytest.mark.parametrize("spoil", [_drop_an_opener, _another_text, _two_ends, _nameless_end, _no_start, _no_start_nor_opener, _another_notice, _no_label, _another_id, _no_stamps])  # fmt: skip
def test_what_the_files_do_not_say_is_cut_by_time(tmp_path, real, spoil, step):
    """연 레코드를 다 알지 못한다 — 짐작하지 않는다: 그 에이전트의 카드는 모두 종전의 규칙 그대로다."""
    for i, cut in enumerate(_cuts(real, int(step * 100) + 1, 12)):
        s = _Saved(tmp_path / str(i), real, cut=cut, step=step)
        scopes = s.read("scopes.jsonl")
        helper = next(r["ctx_dir"] for r in scopes if r.get("label") == "note 1")
        recs = s.read(f"{helper}/history.jsonl")
        spoil(recs, scopes)
        s.write(f"{helper}/history.jsonl", recs)
        s.write("scopes.jsonl", scopes)
        key = helper.removeprefix("agents/")
        got, old = _runs(s.events()), _by_time(s.path)
        assert {k: v for k, v in got.items() if k.startswith(key)} == {
            k: v for k, v in old.items() if k.startswith(key)
        }, cut
