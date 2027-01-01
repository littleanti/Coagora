"""열린 항목 장부 — 이 런이 끝나기 전에 닫아야 하는 것 (docs/ledger/DESIGN.md).

- P1 (v10.54.0): 흩어져 있던 회계를 한 객체로.
- P2 (v10.55.0): main 앞 메일 7종이 요청으로 오르고, 열린 항목 전부가 압축 핀.
- P3 (v10.56.0): **장부 하나 · 정책 하나 · 순서 하나.**
- P4 (v10.119.0): 사람에게도 보인다 — :meth:`Ledger.snapshot` 이 화면용 사본을
  만든다(웹 📋 띠·status.json·CLI 한 줄). 꼬리는 그대로다(모델 입력 불변, §15).
- v10.141.0 (docs/agent-engine/DESIGN.md §3): **기다리는 회신** — 이 루프가 보낸 요청
  (`agent` run 의 과제·`message` 요청) 중 회신이 아직 오지 않은 것. 모델이 닫지 않는다
  (회신이 오면 닫힌다) — 남아 있으면 ``complete`` 를 되돌리고(같은 예산), 예산이 다하면
  결과 말미에 "아직 안 온 회신" 으로 적힌다.

  - 꼬리 블록 하나 ``## Open Items`` — 행동으로 닫는 것(회신 빚 ``reply``) 먼저,
    ``complete`` 의 ``answers`` 로 닫는 것(사람 요청·메일) 마지막. (v10.77.0:
    질문 답 빚 ``answer`` 는 없어졌다 — 에이전트는 질문을 받지 않는다.) 종전의 ``## Open Requests``·``## Owed Replies`` 두 블록을 합쳤다.
  - 정책은 **계속형 붙잡기 + 런 공유 예산** — ``complete`` 결과는 언제나 배달하고,
    열린 항목이 남으면 예산(:data:`NAG_BUDGET`) 안에서 되돌린다. 종전엔 되묻기
    런당 1회(결과 미배달)·요청 독촉 요청당 1회·빚 독촉 런 공유 3회(비사용자 런은
    결과 미배달 거부)로 셋이 달랐다.

출처: 사람 요청과 메일은 이 런이 소유한다(``{"id", "author", "text"}``). 빚과 기다리는
회신은 레지스트리가 소유하고 여기서는 질문 포트로 읽는 뷰다(`constants.open_debts`·
:meth:`Ledger.awaited`).
id 는 전부 ``<접두>-<토큰>``(`item_ids`) — 접두가 닫는 법을 말한다.
"""

from __future__ import annotations

from agent_cli import early_answers, item_ids

#: 한 런이 쓰는 되돌림 예산 — 되묻기·독촉이 전부 나눠 쓴다(사용자 결정 8, 2026-10-18).
#: 다 쓰면 남은 항목을 하니스가 닫는다: 요청은 최종 답에 미답으로, 빚은 런 끝의
#: "답하지 않았다" 회신으로(런의 결과는 요청자에게 가지 않는다 — v10.177.8).
NAG_BUDGET = 8

_HEAD = "## Open Items — close them in this order; `complete` is always the last step"
#: 사람의 요청이 둘 이상 열려 있는 동안의 머리 (F14, `several_requests`) — 아는 답은 바로 보내고 런은 나머지로 이어진다.
_HEAD_SEVERAL = (
    "## Open Items — close each one when it is ready; the run goes on with the rest"
)
#: 같은 두 머리에서 언제 답하라는 말만 뺀 것 (`--early-answers plain`, `says_no_time`)
_HEAD_PLAIN = "## Open Items — close each one"
_HEAD_SEVERAL_PLAIN = "## Open Items — close each one; the run goes on with the rest"
_TAIL = "  The run stays open until every item is closed."
#: wait 가 있는 루프에만 (v10.67.1) — 열린 항목을 보며 `complete` 를 고민하는 바로
#: 그 자리에 대안을 둔다. 도구 설명은 프롬프트 머리에 있어 그 순간 읽히지 않는다
#: (Task Guidelines·Open Items 를 꼬리로 옮긴 근거와 같다). 스킬 루프엔
#: wait 가 없으므로(`requires_handler="wake"`) 보여 주지 않는다.
_TAIL_WAIT = (
    "  Not finished because a job, monitor or agent of yours is still working? "
    "Call `wait` — the items stay open and its report wakes you (never "
    "`complete` to wait)."
)


#: 내가 사람에게 건 열린 질문의 꼬리 블록 머리 (6a) — 질문이 열린 턴에만 선다. 질문은 항목이 아니다: 모델이 닫지
#: 않고(사람이 답하거나 닫는다) `complete` 를 되돌리지 않는다. 그래서 ``## Open Items`` 밖에 선다 — 머리·꼬리말의
#: "닫는 순서"·"모두 닫힐 때까지" 가 질문에는 거짓이다. 묻고 나서 어디로 가나(기다리지 말고 할 수 있는 데까지, 더
#: 못 나아가면 `wait`)는 이 머리 한 곳에서만 말한다 — `ask` 의 관찰·설명·안내는 말하지 않는다.
OPEN_QUESTIONS_HEAD = (
    "## Your open questions (do not wait for the answer: do what you can without "
    "it, and call `wait` only when you cannot go further)"
)


#: 턴 안내(`Ledger.turn_block`)가 인용하는 요청 글·이름의 최대 글자 수 — 원문은 대화에 있고, 여기서는 어느 요청인지
#: 가리키기만 한다.
TURN_QUOTE_LIMIT = 400
TURN_NAME_LIMIT = 40

_TURN_HEAD = "## Your turn\nSeveral people share this conversation. "
_TURN_REQUEST = "This turn answers one person's request, quoted here:"
_TURN_NO_REQUEST = (
    "This turn belongs to the person named here. No request of theirs is open in "
    "it: handle what arrived for them and what `## Open Items` still lists."
)
_TURN_SYSTEM = (
    "No person opened this turn: handle what was delivered to it and what "
    "`## Open Items` lists."
)
#: 시스템 턴의 요청 — 예약 발화, 또는 그 턴의 제자리 고리 확인(StaleGuard)에 사람이 답한 말
_TURN_SYSTEM_REQUEST = "The request it answers, quoted here:"
#: 같은 사람이 열린 턴에 더한 말은 그 턴의 일이다(D2) — 장부에 올라 `## Open Items` 가 싣는다
_TURN_ADDED = (
    "A message the same person adds while you work joins this turn and is listed "
    "in `## Open Items`: act on it too."
)
_TURN_OTHERS = (
    "Requests from other people are handled by other turns: read them as context, "
    "and do not carry them out here."
)
#: 다른 사람이 이 턴에 보낸 요청(F13)이 열려 있는 동안 위의 두 줄 대신 — 그 요청도 이 턴의 일이다
_TURN_JOINED = (
    "Another person sent a request into this turn: every request in `## Open Items` "
    "is this turn's work, whoever wrote it. Act on all of them and answer each one."
)
_TURN_NOT_JOINED = (
    "Requests from other people that are not listed there are handled by other turns: "
    "read them as context, and do not carry them out here."
)
#: 시스템 턴의 것 — 이 턴에 답한 사람의 다른 요청도 그 사람의 턴이 맡으므로 "다른 사람" 으로 가르지 않는다
_TURN_SYSTEM_OTHERS = (
    "A request in the conversation that `## Open Items` does not list is handled "
    "by another turn: read it as context, and do not carry it out here."
)


#: ``complete`` 절의 끝, 닫는 줄 바로 아래 (v10.75.0) — result 의 모양. 도구 설명의
#: 같은 틀은 GLM 8/8 · 35B 0/8 이었다: 35B 는 머리의 형식을 고른 뒤에야 읽고,
#: 꼬리는 complete 를 고르는 그 순간에 읽는다.
RESULT_SHAPE_LINE = (
    "     `result` is your whole answer: the answer first; when it rests on work "
    "you did, end with a `Checked:` line and a `Not checked:` line"
)


def is_person_request(item_id) -> bool:
    """사람의 요청(``u-``)인가 — `complete` 의 ``answers`` 로 닫는 것 중 메일(``n-``)이 아닌 것."""
    return item_ids.prefix_of(str(item_id)) == item_ids.USER


def several_requests(requests: list[dict]) -> bool:
    """사람의 요청이 둘 이상 열려 있는가 (F14) — 그때만 "아는 답은 지금 보내라" 고 적는다. 끈 방(`early_answers`)에서는
    늘 거짓이다."""
    several = sum(is_person_request(r.get("id")) for r in requests) > 1
    return several and early_answers.enabled()


def says_no_time(requests: list[dict]) -> bool:
    """언제 답하라는 말을 모두 빼는가 (`--early-answers plain`) — 사람의 요청이 하나라도 열린 동안. 메일과 빚만 남은 런의
    글은 그대로다."""
    return early_answers.plain() and any(
        is_person_request(r.get("id")) for r in requests
    )


def complete_line(
    ids: list[str], *, several: bool = False, no_time: bool = False
) -> str:
    """``complete`` 절의 마지막 줄 — **문장**이지 호출 모양이 아니다 (§11.6).

    방언마다 호출이 생긴 모양이 다르다(native_fc 는 서버 함수 호출, 텍스트
    문법이 없다). 꼬리에 ``complete(result=…)`` 같은 텍스트 호출을 그리면 그
    모양을 산문으로 베껴 쓰는 길을 연다 — 도구 이름과 id 만 말한다."""
    quoted = ", ".join(f'"{i}"' for i in ids)
    if several and no_time:
        return (
            "     → to answer one of these: `complete` with only its id in `answers` "
            f"({quoted}). It is delivered at once and the run goes on with the rest"
        )
    if several:
        return (
            "     → you already have the answer to one of these? Send it now, before "
            "any other call: `complete` with only its id in `answers` "
            f"({quoted}). It is delivered at once and the run goes on with the "
            "rest; do not keep a finished answer for the end"
        )
    then = "" if no_time else "then "
    return f"     → {then}`complete`, listing in `answers` the ids it covers ({quoted})"


def early_answer_note(answered: list[dict], still_open: list[dict]) -> str:
    """먼저 한 답의 관찰 (F14) — 무엇이 닫혔고 무엇이 남았는지만. 되돌림이 아니라 예산을 말하지 않는다."""

    def ids(items: list[dict]) -> str:
        return ", ".join(f"[{i.get('id')}]" for i in items)

    return (
        f"your answer to {ids(answered)} is delivered and closed — do not repeat it in "
        f"a later answer. Still open: {ids(still_open)}. Go on with what is left."
    )


def _head(text) -> str:
    """항목 머리말 — **한 줄**, 120자. 본문이 여러 줄이면 줄바꿈을 공백으로 접는다:
    접지 않으면 항목 줄이 중간에서 끊겨 닫는 안내(`→ reply …`)가 엉뚱한 줄 끝에
    붙는다(P3 재생 덤프로 발견 — 감사 회신처럼 여러 줄인 메시지)."""
    return " ".join(str(text or "").split())[:120]


def _turn_quote(author, text: str | None = None) -> str:
    """턴 안내의 인용 한 줄 — ``> [이름]: 글``(대화에 보이는 꼴), ``text`` 가 None 이면 이름만. 사람이 쓴 것은 모두
    이 줄 안에 있다: 빈칸류(줄바꿈·유니코드 줄 구분자)를 공백 하나로 접어 줄이 갈리지 않고, 줄이 ``> [`` 로 시작해
    그 안의 ``##``·코드 울타리가 꼬리의 제목이나 새 절이 되지 못한다."""
    name = " ".join(str(author or "").split())[:TURN_NAME_LIMIT] or "name not known"
    if text is None:
        return f"> [{name}]"
    line = " ".join(text.split()) or "(no text, only an attachment)"
    if len(line) > TURN_QUOTE_LIMIT:
        line = line[:TURN_QUOTE_LIMIT] + "…"
    return f"> [{name}]: {line}"


def _debt_line(d: dict) -> str:
    """빚 한 줄 — 닫는 도구와 id 를 같이 적는다(호출 모양은 그리지 않는다)."""
    who = str(d.get("to") or "").split(":", 1)[-1]
    text = _head(d.get("text"))
    did = d.get("id", "")
    return f'     [{did}] ({who}) reply owed: "{text}"  → when it is done, `reply` with `id` "{did}"'


def _awaited_line(r: dict) -> str:
    """기다리는 회신 한 줄 — 닫는 것은 모델의 행동이 아니라 그 회신의 도착이다."""
    who = str(r.get("from") or "").split(":", 1)[-1]
    return f'     [{r.get("id")}] ({who}) reply awaited: "{_head(r.get("text"))}"'


#: 기다리는 회신 절의 머리 — 닫는 길이 도착이라 할 수 있는 일은 `wait` 하나다.
_AWAITED_HEAD = "by arrival — `wait`; each reply closes its item when it comes"


def _request_line(r: dict) -> str:
    who = f" ({r['author']})" if r.get("author") else ""
    return f'     [{r.get("id")}]{who} "{_head(r.get("text"))}"'


class Ledger:
    """런 수명 장부. 이월은 없다 — 다음 런은 새 장부로 시작한다."""

    def __init__(self) -> None:
        #: `complete` 의 `answers` 로 닫는 항목 — 사람 요청·메일, 도착 순서.
        self.requests: list[dict] = []
        #: 남은 되돌림 예산 (:data:`NAG_BUDGET`).
        self.budget = NAG_BUDGET
        self._port = None
        #: 이 런의 턴(F7) — 빚은 그 턴이 든 것만 읽는다(`QuestionPort.debts`)
        self._origin_turn = ""
        #: 요청 id → 오른 턴 (v10.119.0, 화면의 "N turns" 전용)
        self._opened: dict[str, int] = {}
        #: 다른 사람이 이 턴에 보낸 요청의 id (F13) — `turn_block` 만 읽는다
        self._joined: set[str] = set()

    # ── 출처 ──────────────────────────────────────────────

    def bind_questions(self, port, *, origin_turn: str) -> None:
        """빚을 읽을 질문 포트(`LoopPorts.questions`)와 이 런의 턴(턴 없는 런은 ""). None = 빚 없음."""
        self._port = port
        self._origin_turn = origin_turn

    def add_request(
        self,
        rid: str,
        author: str,
        text: str,
        *,
        turn: int = 0,
        joined: bool = False,
    ) -> None:
        """``turn`` (v10.119.0): 오른 때의 턴 — 화면의 "N turns" 만 쓴다(꼬리는
        안 읽는다). ``joined`` (F13): 이 턴의 사람이 아닌 다른 사람이 이 턴에 보냈는가. 둘 다 항목 dict 에 넣지 않고
        따로 둔다: 그 dict 는 최종 카드의 ``requests`` 로 그대로 흘러가 모양이 바뀌면 안 된다."""
        self.requests.append(
            {"id": str(rid), "author": author or "", "text": text or ""}
        )
        self._opened.setdefault(str(rid), int(turn))
        if joined:
            self._joined.add(str(rid))

    # ── 읽기 ──────────────────────────────────────────────

    def human_request_ids(self) -> tuple[str, ...]:
        """이 작업 구간이 든 사람의 요청 번호(``u-``) — 오른 순서. 닫힌 것도 남는다(메일 항목은 뺀다)."""
        return tuple(rid for rid in self._opened if is_person_request(rid))

    def unanswered_human_request_ids(self) -> list[str]:
        """아직 답하지 않은 사람의 요청 번호(``u-``) — 도착 순서. 메일 항목(``n-``)은 빼고 읽기만 한다."""
        return [
            str(r.get("id")) for r in self.requests if is_person_request(r.get("id"))
        ]

    def open_requests(self) -> tuple[dict, ...]:
        """`complete` 의 ``answers`` 로 닫을 열린 요청 ``({"id", "author", "text"}, …)`` — 도착 순서의 사본.
        읽기만 한다."""
        return tuple(dict(r) for r in self.requests)

    def request_ids(self) -> list[str]:
        """열린 요청의 id. 다른 턴의 스레드도 읽는다(그 턴의 압축이 거는 핀 — `ContextManager._pinned_indices`) —
        목록을 한 번에 복사해 읽어, 그 사이 이 루프가 정산(``requests[:] = ...``)해도 반쯤 바뀐 목록을 훑지 않는다."""
        return [str(r.get("id")) for r in list(self.requests)]

    def pin_ids(self) -> list[str]:
        """압축 핀을 걸 id — 열린 항목 전부. 그 원문 레코드가 같은 id 를
        ``request_id`` 로 싣는다(P2)."""
        return self.request_ids() + [str(d["id"]) for d in self.debts() if d.get("id")]

    def has_request(self, rid: str) -> bool:
        return any(str(r.get("id")) == rid for r in self.requests)

    def claimed_requests(self, claimed: set[str] | None) -> list[dict]:
        """`complete` 이 주장한 요청들 — **정산 전에** 뽑는다(정산이 지운다)."""
        if not claimed:
            return []
        return [r for r in self.requests if str(r.get("id")) in claimed]

    def answers_early(self, claimed: set[str] | None) -> bool:
        """``claimed`` 로 답하면 사람의 요청이 하나 이상 닫히고 하나 이상 남는가 (F14) — **정산 전에** 묻는다. 끝내려던
        `complete` 가 아니라 여럿 중 하나에 먼저 한 답이다."""
        asked = set(self.unanswered_human_request_ids())
        answered = asked & (claimed or set())
        return bool(answered) and answered != asked and several_requests(self.requests)

    def debts(self) -> list[dict]:
        """아직 갚지 않은 회신 빚(r-) — 포트가 없거나 깨지면 빈 목록."""
        from agent_cli.constants import open_debts

        return open_debts(self._port, origin_turn=self._origin_turn)

    def awaited(self) -> list[dict]:
        """이 런이 보내 놓고 아직 받지 못한 회신 ``[{"id", "from", "text"}]`` — 빚과 같은 질문 포트로, 같은 턴으로
        읽는다. 포트가 없거나 깨지면 빈 목록."""
        return self._from_port("awaited")

    def questions_block(self, *, can_wait: bool) -> str:
        """``## Your open questions`` (6a) — 이 런이 사람에게 건 열린 질문, 연 순서. 없으면 빈 문자열. 머리가
        `wait` 를 말하므로 `wait` 가 있는 루프에만(``can_wait`` — `block` 의 꼬리말과 같은 조건)."""
        questions = self._from_port("open_questions") if can_wait else []
        if not questions:
            return ""
        lines = [f'- "{qid}" · "{_head(text)}"' for qid, text in questions]
        return "\n".join([OPEN_QUESTIONS_HEAD, *lines])

    def turn_block(self, person: str | None) -> str:
        """``## Your turn`` (병렬 턴, docs/parallel-turns/PORT_DESIGN.md F9) — 이 턴이 누구의 것이고 어느 요청에
        답하는가, 남의 요청은 맥락일 뿐이라는 것. 모델에게 주는 안내지 강제가 아니다. ``person`` 은 턴의 사람의
        이름(모르면 ""), None 이면 사람이 없는 시스템 턴이다. 인용하는 요청은 장부에 열려 있는 첫 사람 요청이다 —
        답한 요청은 인용하지 않는다. 다른 사람이 이 턴에 보낸 요청(``joined``)이 열려 있는 동안만 그것도 이 턴의 일이라고
        적는다 — 그 밖의 턴의 글은 그대로다. 턴 id 는 쓰지 않는다(모델이 읽는 글에 ``t-N`` 은 없다)."""
        opened = set(self.unanswered_human_request_ids())
        request = next((r for r in self.requests if str(r.get("id")) in opened), None)
        quote = _turn_quote(request["author"], request["text"]) if request else ""
        if person is None:
            lines = [_TURN_HEAD + _TURN_SYSTEM]
            if quote:
                lines += [_TURN_SYSTEM_REQUEST, quote]
            lines.append(_TURN_SYSTEM_OTHERS)
        else:
            joined = not opened.isdisjoint(self._joined)
            lines = [
                _TURN_HEAD + (_TURN_REQUEST if quote else _TURN_NO_REQUEST),
                quote or _turn_quote(person),
                _TURN_JOINED if joined else _TURN_ADDED,
                _TURN_NOT_JOINED if joined else _TURN_OTHERS,
            ]
        return "\n".join(lines)

    def _from_port(self, name: str) -> list:
        """질문 포트의 목록 하나 — 이 런의 턴으로 묻는다(`bind_questions`). 포트가 없거나, 그 이름이 없거나, 깨지면 빈
        목록."""
        fn = getattr(self._port, name, None) if self._port is not None else None
        try:
            return list(fn(origin_turn=self._origin_turn)) if callable(fn) else []
        except Exception:
            return []

    # ── 정산 ──────────────────────────────────────────────

    def settle(self, claimed: set[str] | None) -> list[dict]:
        """주장된 요청을 지우고 아직 열린 것을 돌려준다.

        ``None``(``answers`` 생략)은 **모름** — 아무것도 닫지 않는다(P3: 종전엔
        모름을 "전부 닫음" 으로 처리해 진짜 미답이 꼬리·핀에서 사라졌다). 빈
        집합(``answers: []``)은 "아무것도 안 닫음" 이라는 진술 — 역시 아무것도
        닫지 않는다. 둘의 차이는 되돌림 문구와 최종 통지에서만 난다."""
        if claimed:
            self.requests[:] = [
                r for r in self.requests if str(r.get("id")) not in claimed
            ]
        return list(self.requests)

    def new_segment(self) -> None:
        """구간(깨어 있는 토막)이 새로 시작한다 — 되돌림 예산을 다시 :data:`NAG_BUDGET` 으로(5c-1). 항목은 그대로다."""
        self.budget = NAG_BUDGET

    def spend(self) -> bool:
        """되돌림 한 번을 쓴다 — 남았으면 True."""
        if self.budget <= 0:
            return False
        self.budget -= 1
        return True

    # ── 사람 화면 (P4) ────────────────────────────────────

    def snapshot(self, turn: int) -> dict:
        """화면용 사본 (v10.119.0, docs/ledger/DESIGN.md §15) — 꼬리와 **같은 출처·
        같은 머리말**, 모양만 다르다. ``hidx`` 는 언제나 ``None`` 으로 둔다: 장부는
        history 를 모르고, 원문 레코드의 서수를 아는 렌더러가 채운다.

        항목 순서: 기다리는 회신(v10.141.0 — 띠의 머리가 "Waiting for N reply" 로 말한다),
        행동으로 닫는 빚, `complete` 로 닫는 요청 마지막. 빚의 ``turns`` 는 포트가 연 때를
        모르므로 ``None``. 기다리는 회신은 사람이 보는 것이다(`QuestionPort.awaited_on_screen` — main 의 병렬 턴이면
        그 사람의 턴들이 기다리는 것 전부, F8). 꼬리(`block`)는 이 런의 것(`awaited`)이다."""
        items: list[dict] = []
        for r in self._from_port("awaited_on_screen"):
            items.append(
                {
                    "id": str(r.get("id") or ""),
                    "source": "awaiting",
                    "who": str(r.get("from") or "").split(":", 1)[-1],
                    "head": _head(r.get("text")),
                    "closer": "",  # 회신의 도착이 닫는다
                    "turns": None,
                    "hidx": None,
                }
            )
        for d in self.debts():
            did = str(d.get("id") or "")
            if not did:
                continue
            items.append(
                {
                    "id": did,
                    "source": "debt",
                    "who": str(d.get("to") or "").split(":", 1)[-1],
                    "head": _head(d.get("text")),
                    "closer": item_ids.closer_of(did),
                    "turns": None,
                    "hidx": None,
                }
            )
        for r in self.requests:
            rid = str(r.get("id"))
            items.append(
                {
                    "id": rid,
                    "source": "mail"
                    if item_ids.prefix_of(rid) == item_ids.MAIL
                    else "user",
                    "who": r.get("author") or "",
                    "head": _head(r.get("text")),
                    "closer": item_ids.closer_of(rid),
                    "turns": max(0, int(turn) - self._opened.get(rid, int(turn))),
                    "hidx": None,
                }
            )
        return {"items": items, "budget": {"left": self.budget, "total": NAG_BUDGET}}

    # ── 꼬리 ──────────────────────────────────────────────

    def items_lines(
        self, requests: list[dict], debts: list[dict], awaited: list[dict] = ()
    ) -> str:
        """열린 항목을 닫는 순서대로 — 꼬리와 되돌림 관찰이 같은 줄을 쓴다. 기다리는 회신이
        있으면 행동(1) 다음 둘째 자리이고 `complete` 가 셋째로 밀린다. 사람의 요청이 둘 이상이면(F14) `complete` 는
        마지막이 아니다 — 답이 선 요청마다 하나씩이다."""
        out: list[str] = []
        several = several_requests(requests)
        no_time = says_no_time(requests)
        if debts:
            out.append("  1. by action")
            out += [_debt_line(d) for d in debts]
        if awaited:
            out.append(f"  2. {_AWAITED_HEAD}")
            out += [_awaited_line(r) for r in awaited]
        if requests:
            when = " (one call per answer)" if several else "" if no_time else " (last)"
            out.append(f"  {3 if awaited else 2}. by `complete`{when}")
            out += [_request_line(r) for r in requests]
            out.append(
                complete_line(
                    [str(r.get("id")) for r in requests],
                    several=several,
                    no_time=no_time,
                )
            )
            out.append(RESULT_SHAPE_LINE)
        return "\n".join(out)

    def block(self, *, can_wait: bool = False) -> str:
        """``## Open Items`` — 열린 것이 없으면 빈 문자열. **1건에도 싣는다**(모델이
        id 어휘를 배울 기회 — 합쳐진 런에서만 보이면 처음 본 필드를 곧바로 채우라는
        요구가 된다). ``can_wait`` (v10.67.1): 이 루프에 `wait` 도구가 있으면 꼬리말에
        "못 닫는다면 wait" 한 줄."""
        debts = self.debts()
        awaited = self.awaited()
        if not self.requests and not debts and not awaited:
            return ""
        tail = f"{_TAIL}\n{_TAIL_WAIT}" if can_wait else _TAIL
        lines = self.items_lines(self.requests, debts, awaited)
        several = several_requests(self.requests)
        if says_no_time(self.requests):
            head = _HEAD_SEVERAL_PLAIN if several else _HEAD_PLAIN
        else:
            head = _HEAD_SEVERAL if several else _HEAD
        return f"{head}\n{lines}\n{tail}"

    def awaited_for_notice(self, awaited: list[dict]) -> str:
        """최종 답 말미의 "아직 안 온 회신" 목록 — 사람이 읽는 줄."""
        return "\n".join(
            f"   [{r.get('id')}] ({str(r.get('from') or '').split(':', 1)[-1]})"
            f' "{_head(r.get("text"))}"'
            for r in awaited
        )

    def lines_for_notice(self, requests: list[dict]) -> str:
        """최종 답 말미의 미답 목록 — 사람이 읽는 줄."""
        return "\n".join(
            f"   [{r.get('id')}]"
            + (f" ({r['author']})" if r.get("author") else "")
            + f' "{_head(r.get("text"))}"'
            for r in requests
        )


def wrong_closer_hint(item_id: str, used: str) -> str:
    """``used`` 도구로 닫을 수 없는 id 에 — 그 id 가 무엇이고 어떻게 닫는지 (§11.4).

    번호 공간이 하나라(v10.77.0) 접두가 그 id 의 종류를 정확히 말한다. 구제는
    하지 않는다 — 고쳐서 다시 보내게 한다. 모르는 형식이면 ``""``."""
    prefix = item_ids.prefix_of(item_id)
    closer = item_ids.closer_of(item_id)
    if not prefix or closer == used:
        return ""
    if prefix == item_ids.QUESTION:
        return (
            f'"{item_id}" is your question to the person, not a request — '
            "nothing to reply to."
        )
    if prefix == item_ids.USER:
        return f'"{item_id}" is a user request — it closes in `complete`\'s `answers`.'
    if prefix == item_ids.MAIL:
        return (
            f'"{item_id}" is a delivery, not a request — nothing to reply to. If it '
            "is listed in `## Open Items`, it closes in `complete`'s `answers`."
        )
    return f'"{item_id}" is closed by `{closer}` with `id` "{item_id}".'
