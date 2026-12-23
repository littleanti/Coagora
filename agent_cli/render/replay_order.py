"""resume 재생의 순서 — 히스토리 레코드와 스코프 이벤트(`scopes.jsonl`), 두 파일을 한 흐름으로 잇는다 (`WebRenderer.replay_session`).

두 파일은 저마다 일어난 순서대로 적혀 있고, 둘을 잇는 것은 벽시계의 시각이다. 시계가 도는 동안 뒤로 간 세션은 시각 순서가 적힌 순서를
뒤집는다 — 스코프의 끝이 제 레코드보다 앞서 카드가 빈 채 닫히고 그 말은 밖에 선다. 그 흔적이 있을 때만(`step_back`) 적힌 순서를
지키고, 시각보다 확실한 것으로 둘을 맞춘다: 레코드는 제 스코프(``task_id``) 안에 있고, 스코프는 그것을 부른 레코드(``hidx``) 뒤,
부른 쪽의 다음 레코드 앞에 열린다. 흔적이 없으면 시각 순서 그대로다. 보이는 시각은 어느 쪽이든 기록된 것이다 — 여기서는 순서만 정한다.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Iterable
from typing import Any

from agent_cli.constants import INTERRUPT_NOTICE, RESTART_NOTICE

#: 스코프 이벤트 하나 — ``(ts, scope_start | scope_end, 자료)``. 기록에 끝이 없어 지어낸 끝은 자료에 ``ts`` 가 없다.
Scope = tuple[float, str, dict[str, Any]]
#: 레코드 하나 — ``(history 서수(모르면 None), 레코드)``
Row = tuple[int | None, dict[str, Any]]

#: 시계가 뒤로 갔다고 볼 폭 — 여러 스레드가 시각을 찍고 줄을 쓰는 사이에 생기는 뒤바뀜보다 크다.
_STEP_S = 0.1
#: 한 스레드가 차례로 찍은 두 시각(스코프의 시작과 그 레코드)에 두는 여유
_SAME_THREAD_S = 0.001


def merge(
    scopes: list[Scope], rows: list[Row], epoch: Callable[[Any], float | None]
) -> tuple[list[Scope], list[int], float]:
    """``(낼 순서의 스코프 이벤트, 레코드마다 그 앞까지 낼 이벤트의 수, 시계가 뒤로 간 폭)``. ``scopes`` 는 적힌 순서다."""
    times = [epoch(msg.get("ts")) for _hidx, msg in rows]
    step = step_back(scopes, rows, times)
    if step:
        return scopes, _by_written_order(scopes, rows, times), step
    scopes = sorted(scopes, key=lambda s: s[0])
    cuts, cut = [], 0
    for (_hidx, msg), limit in zip(rows, times):
        # 시각이 없는 레코드는 아무것도 앞세우지 않고, 읽지 못하는 시각은 다 앞세운다
        while (
            msg.get("ts")
            and cut < len(scopes)
            and (limit is None or scopes[cut][0] <= limit)
        ):
            cut += 1
        cuts.append(cut)
    return scopes, cuts, 0.0


def largest_dip(times: Iterable[float | None]) -> float:
    """적힌 순서의 시각이 앞선 것보다 작아진 가장 큰 폭 — `_STEP_S` 이하면 0."""
    top, dip = -math.inf, 0.0
    for t in times:
        if t is not None:
            top = max(top, t)
            dip = max(dip, top - t)
    return dip if dip > _STEP_S else 0.0


def step_back(scopes: list[Scope], rows: list[Row], times: list[float | None]) -> float:
    """시계가 뒤로 간 폭(짐작의 아래쪽), 흔적이 없으면 0 — 한 파일 안에서 시각이 줄었거나, 레코드가 제 스코프의 시작보다 이르거나
    끝보다 늦다."""
    starts: set[float] = set()
    stamps = []
    opened: dict[Any, float] = {}
    closed: dict[Any, float] = {}
    for t, event, data in scopes:
        task = data.get("task_id")
        if event == "scope_start":
            opened[task] = min(t, opened.get(task, t))
            if t in starts:
                continue  # 옛 병렬 묶음은 시작 시각 하나를 나눠 가졌다 — 늦게 적혔어도 시계 탓이 아니다
            starts.add(t)
        elif "ts" in data:
            closed[task] = max(t, closed.get(task, t))
        stamps.append(t)
    # 핀된 요청은 캐시의 맨 앞에 서수와 어긋나게 선다 — 적힌 순서는 서수다
    order = range(len(rows))
    if all(hidx is not None for hidx, _msg in rows):
        order = sorted(order, key=lambda i: rows[i][0])
    gaps = [
        gap
        for task, t in [
            *closed.items(),
            *((msg.get("task_id"), t) for (_h, msg), t in zip(rows, times)),
        ]
        if t is not None
        for gap in (opened.get(task, t) - t, t - closed.get(task, t))
        if gap > _SAME_THREAD_S
    ]
    return max(largest_dip(stamps), largest_dip(times[i] for i in order), *gaps, 0.0)


def _by_written_order(
    scopes: list[Scope], rows: list[Row], times: list[float | None]
) -> list[int]:
    """레코드마다 그 앞까지 낼 이벤트의 수 — 두 흐름은 적힌 순서 그대로다. 둘을 잇는 레코드의 시각은 앞선 것보다 작아지지 않는다."""
    first: dict[Any, int] = {}
    last: dict[Any, int] = {}
    said: dict[str, list[tuple[int, int]]] = {}  # 부른 쪽 → (서수, 자리), 서수 순서
    for i, (hidx, msg) in enumerate(rows):
        task = msg.get("task_id") or ""
        first.setdefault(task, i)
        last[task] = i
        if hidx is not None:
            said.setdefault(task, []).append((hidx, i))
    for lines in said.values():
        lines.sort()

    due = [0] * len(rows)  # 레코드마다: 적어도 여기까지는 먼저 낸다
    waits = []  # 이벤트마다: 이 레코드가 나간 뒤에 낸다
    for j, (_t, event, data) in enumerate(scopes):
        task, wait = data.get("task_id"), -1
        if event == "scope_end":
            wait = last.get(task, -1)
        else:
            before = [first[task]] if task in first else []
            if data.get("hidx") is not None:
                lines = said.get(data.get("parent") or "", [])
                n = bisect_right(lines, (data["hidx"], len(rows)))
                if n and lines[n - 1][0] == data["hidx"]:
                    wait = lines[n - 1][1]
                if n < len(lines):
                    before.append(lines[n][1])
            for i in before:
                due[i] = max(due[i], j + 1)
        waits.append(wait)

    cuts, cut, now = [], 0, -math.inf
    for i, t in enumerate(times):
        cut = max(cut, due[i])
        if t is not None:
            now = max(now, t)
        while cut < len(scopes) and scopes[cut][0] <= now and waits[cut] < i:
            cut += 1
        cuts.append(cut)
    return cuts


def records_by_run(
    ctx_dir: str,
    records: list[tuple[int, dict]],
    scopes: list[Scope],
    step: float,
    epoch: Callable[[Any], float | None],
) -> list[tuple[dict, list[tuple[int, dict]]]]:
    """상주 에이전트의 이어진 기록(``records`` — 줄 번호와 레코드)을 런마다 나눈 것 — ``(그 scope_start 의 자료, 레코드들)``.
    런의 것은 시각이 그 시작과 끝 사이인 레코드다. 시각이 없는 레코드는 어느 런의 것도 아니다. 시계가 뒤로 갔으면(``step``, 또는 이
    기록 안의 흔적) 그 런을 연 레코드부터 다음 런을 연 레코드 앞까지다(`_openers`) — 런 밖에서 적히는 것은 재시작 알림뿐이다. 연
    레코드를 다 알지 못하면 짐작하지 않고 시각대로 자른다."""
    runs = [
        d
        for _t, event, d in scopes
        if event == "scope_start" and d.get("ctx_dir") == ctx_dir
    ]
    times = [epoch(msg.get("ts")) for _line, msg in records]
    if step or largest_dip(times):
        key = ctx_dir.removeprefix("agents/")
        names = {str(d.get("task_id")) for _t, _event, d in scopes}
        started = {d.get("task_id") for d in runs}
        # 이름만 남은 런이 있으면 그 시작 줄이 상한 것이다 — 그 말이 어디부터인지 모른다
        whole = all(n in started for n in names if n.startswith(f"{key}#"))
        seats = _openers(key, runs, [msg for _line, msg in records]) if whole else []
        if seats:
            return [
                (d, [r for r in records[a:b] if r[1].get("content") != RESTART_NOTICE])
                for d, a, b in zip(runs, seats, seats[1:])
            ]
    ends = {
        d.get("task_id"): t
        for t, event, d in sorted(scopes, key=lambda s: s[0])
        if event == "scope_end"
    }
    cards = []
    for d in runs:
        start, end = d.get("ts"), ends.get(d.get("task_id"))
        low = -math.inf if start is None else float(start) - _SAME_THREAD_S
        high = math.inf if end is None else end + _SAME_THREAD_S
        own = [r for r, t in zip(records, times) if t is not None and low <= t <= high]
        cards.append((d, own))
    return cards


def _openers(key: str, runs: list[dict], records: list[dict]) -> list[int]:
    """런마다 그것을 연 레코드의 자리, 끝에 기록의 길이. 런을 연 것은 그 에이전트 ``key`` 의(fork 가 베껴 온 부모의 기록은 아니다)
    도구 결과가 아닌 ``user`` 레코드다: 갚을 요청이면 그 항목의 id 를, 알림이면 id 없이 ``label`` 의 글을 싣는다. 런 도중에 온
    사람의 말은 어느 런의 항목도 아닌 id 를 싣는다. 하나라도 짝이 맞지 않거나, 런 안의 멈춤인지 런 밖의 재시작 알림인지 모를 레코드가
    있으면 빈 목록."""
    items = [d.get("items") or [d.get("item")] for d in runs]
    opening = {None, *(i for its in items for i in its)}
    seats = [
        n
        for n, msg in enumerate(records)
        if msg.get("role") == "user"
        and "tool" not in msg
        and msg.get("task_id") == key
        and msg.get("request_id") in opening
    ]
    notices = {m.get("content") for m in records if m.get("tool") == "interrupt"}
    if len(seats) != len(runs) or notices - {INTERRUPT_NOTICE, RESTART_NOTICE}:
        return []
    for d, its, n in zip(runs, items, seats):
        item, label = records[n].get("request_id"), d.get("label")
        if item is None:
            sure = bool(label) and label in str(records[n].get("content"))
        else:
            sure = item in its
        if not sure:
            return []
    return [*seats, len(records)]
