"""Optional Node-driven tests for the web front's pure helpers — node **imports the
real modules** (v10.117.0, docs/web-modules/DESIGN.md §8.6).

These tests run only when a working ``node`` binary is on ``PATH``.

- ``js/markdown.js`` 는 순수 모듈이다(import 없음, top-level 에서 DOM·window 를
  건드리지 않음). 하니스가 DOM 대역 없이 그 파일을 그대로 import 한다 — 대역이
  필요해지면 import 시점에 브라우저 전역을 건드린다는 뜻이라 테스트가 깨진다.
- ``obsSummary``(cards.js)·에이전트 아이콘(channels.js)은 순환 묶음 안에 있어
  메인 화면 모듈 그래프 전체가 딸려 온다. 하니스는 DOM 대역(``_DOM_STUB``)을 먼저
  평가하고 메인 화면 모듈을 **app.js 순서 그대로** import 한다 — 같은 순서의
  평가가 TDZ 없이 끝나는 것 자체가 ``test_main_screen_graph_evaluates`` 의 단정이다.

v10.116.0 까지는 ``main.js`` 소스를 긁어 함수로 감싸거나(``(function(){…})()``),
``js_fn_body`` 로 함수 하나씩 떼어 이어 붙였다. 이제 긁기는 없다 — 브라우저와 같은
파일을 같은 ES 모듈 의미론으로 실행한다.

If ``node`` is missing (clean dev box, CI without Node), the whole
module is skipped — the markdown contract is then validated via the
manual checklist in ``docs/web-fixes-3/TEST_PLAN.md`` §1.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.web_static import STATIC, module_order

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None,
    reason="node not installed — markdown smoke tests skipped",
)

# 하니스가 모듈에서 import 하는 이름 — 다른 모듈이 쓰지 않아도 export 되는 것은
# 이것뿐이다(tests/test_web_static_modules.py 의 "쓰이지 않는 export 금지" 가 센다).
HARNESS_IMPORTS = {
    "markdown": (
        "escapeAndFormat",
        "extractCodeFences",
        "renderHeadings",
        "humanSize",
    ),
    "cards": ("obsSummary",),
    "state": ("session",),
    "sse": ("es",),
    "turns": ("laneColor",),
    "share": ("usageLine", "usageTooltip"),
    "channels": (
        "ovAgentIcon",
        "ovAgentNickname",
        "OV_AGENT_ICONS",
        "OV_AGENT_ANIMALS",
    ),
}

# 브라우저 전역 대역 — 메인 화면 모듈의 top-level 코드(DOM 참조·리스너 등록·
# 관찰자·EventSource·첫 fetch)가 node 에서 돌 만큼만. 하니스의 첫 import 로
# 평가되므로 다른 모듈보다 먼저 전역이 선다.
_DOM_STUB = """\
function _stubEl() {
  return new Proxy({}, {
    get: function (t, k) {
      if (k === "classList") return { add: function () {}, remove: function () {}, toggle: function () {}, contains: function () { return false; } };
      if (k === "addEventListener") return function () {};
      if (k === "appendChild") return function () {};
      if (k === "insertBefore") return function () {};
      if (k === "removeChild") return function () {};
      if (k === "parentNode") return _stubEl();
      if (k === "querySelector") return function () { return null; };
      if (k === "querySelectorAll") return function () { return []; };
      if (k === "remove") return function () {};
      if (k === "style") return {};
      // v9.26.0 따라가기: #messages[data-pinned] 상태 노출 + 버튼 배치
      if (k === "dataset") return t.__ds || (t.__ds = {});
      if (k === "getBoundingClientRect") return function () { return { left: 0, top: 0, width: 0, height: 0, bottom: 0 }; };
      return t[k];
    },
    set: function (t, k, v) { t[k] = v; return true; },
  });
}
globalThis.window = {
  location: { search: "?token=t", pathname: "/", hash: "", reload: function () {} },
  addEventListener: function () {},
};
// boot.js 가 주소창의 ?token= 을 history.replaceState 로 걷는다.
globalThis.history = { replaceState: function () {} };
// 이름마다 리스너를 모으는 이벤트 대상 — 브라우저처럼 건 차례로 부르고 ``stopImmediatePropagation`` 에 멎는다.
function _target(self) {
  self.on = {};
  self.addEventListener = function (name, f) { (self.on[name] = self.on[name] || []).push(f); };
  self.dispatchEvent = function (e) {
    let stopped = false;
    const ev = { type: e.type, data: e.data, lastEventId: e.lastEventId || "", detail: e.detail, stopImmediatePropagation: function () { stopped = true; } };
    (self.on[e.type] || []).forEach(function (f) { if (!stopped) f(ev); });
  };
  return self;
}
globalThis.document = _target({
  getElementById: function () { return _stubEl(); },
  createElement: function () { return _stubEl(); },
  body: _stubEl(),
});
// 하니스가 ``__sse.fire(name, data, id)`` 로 서버 이벤트를 흘린다. ``__sse.url`` 은 연 스트림의 주소. ``id`` 는 브라우저처럼
// 기억한다 — id 없이 온 이벤트의 ``lastEventId`` 는 마지막 것이다.
globalThis.__sse = {
  lastId: "",
  fire: function (name, data, id) {
    if (id) this.lastId = id;
    this.source.dispatchEvent({ type: name, data: JSON.stringify(data), lastEventId: this.lastId });
  },
};
globalThis.EventSource = function (url) {
  globalThis.__sse.url = url;
  globalThis.__sse.source = _target(this);
  this.close = function () { globalThis.__sse.fire = function () {}; };  // 닫은 뒤에는 아무것도 오지 않는다
};
// v9.26.0 따라가기가 로드 시 붙이는 관찰자 — 여기선 아무것도 안 본다.
globalThis.MutationObserver = function () { return { observe: function () {} }; };
globalThis.ResizeObserver = function () { return { observe: function () {} }; };
globalThis.fetch = function () { return Promise.resolve({}); };
"""


def _module_url(name: str) -> str:
    return (STATIC / "js" / f"{name}.js").as_uri()


def _main_screen() -> list[str]:
    """app.js 적재 순서 중 메인 화면 모듈 — 기능 모듈(``directives`` 부터)의 앞."""
    order = module_order()
    return order[: order.index("directives")]


def _harness_import(module: str, *names: str) -> str:
    assert set(names) <= set(HARNESS_IMPORTS[module]), (module, names)
    return "import { " + ", ".join(names) + ' } from "' + _module_url(module) + '";\n'


def _run_node_harness(source: str, *, dom_stub: bool = False) -> str:
    """ES 모듈 소스 ``source`` 를 node 로 실행해 stdout 을 돌려준다.

    ``dom_stub`` 이면 브라우저 전역 대역을 먼저 평가하고 메인 화면 모듈을 app.js
    순서로 import 한 뒤 ``source`` 를 잇는다(정적 import 는 적힌 순서로 평가된다).
    """
    with tempfile.TemporaryDirectory() as tmp:
        if dom_stub:
            (Path(tmp) / "stub.mjs").write_text(_DOM_STUB, encoding="utf-8")
            source = (
                'import "./stub.mjs";\n'
                + "".join(f'import "{_module_url(m)}";\n' for m in _main_screen())
                + source
            )
        # 파일로 넘긴다 — ``node -e <script>`` 는 리눅스의 인자 **1개** 상한
        # (MAX_ARG_STRLEN = 32페이지 = 128 KiB)에 걸린다. app.js 가 커지다
        # 128,642 바이트에서 벼랑 끝에 서 있었고, 1 KB 를 더한 커밋이 CI 를
        # 통째로 빨갛게 만들었다(macOS 엔 그 상한이 없어 로컬은 초록 — "로컬
        # 통과는 증거가 아니다" 의 교과서적 사례). 파일에는 상한이 없다.
        # ``.mjs`` 라 node 가 ES 모듈로 읽는다.
        script = str(Path(tmp) / "harness.mjs")
        Path(script).write_text(source, encoding="utf-8")
        result = subprocess.run(
            ["node", script],
            capture_output=True,
            text=True,
            # 평소 0.4 초 미만인데 CI 기계가 멈칫한 순간 10 초에 걸려 무관한 릴리스가 실패했다(2026-11-20).
            # 60 초도 정말로 멈춘 node 는 잡는다.
            timeout=60,
            check=False,
        )
    if result.returncode != 0:
        raise AssertionError(
            f"node harness failed: {result.stderr.strip()}\nstdout: {result.stdout!r}"
        )
    return result.stdout


def _write_out(expr: str) -> str:
    return (
        f"const out = {expr};\n"
        "process.stdout.write(typeof out === 'string' ? out : JSON.stringify(out));\n"
    )


def _markdown(name: str, call: str, input_value: str) -> str:
    """markdown.js 의 ``name`` 을 DOM 대역 **없이** import 해 ``call`` 을 평가한다."""
    return _run_node_harness(
        _harness_import("markdown", name)
        + "const input = "
        + json.dumps(input_value)
        + ";\n"
        + _write_out(call)
    )


def _format(text: str) -> str:
    return _markdown("escapeAndFormat", "escapeAndFormat(input)", text)


class TestEscapeAndFormat:
    """End-to-end pipeline. The composition is what the live
    renderer calls; individual helpers below pin corner cases."""

    def test_heading_levels_1_2_3(self):
        out = _format("# Big\n## Sub\n### Tiny")
        assert "<h1>Big</h1>" in out
        assert "<h2>Sub</h2>" in out
        assert "<h3>Tiny</h3>" in out

    def test_four_hashes_stays_raw(self):
        """Only h1-h3 are recognised; deeper headers stay as text."""
        out = _format("#### NotAHeader")
        assert "<h4>" not in out
        assert "#### NotAHeader" in out

    def test_bold_and_italic(self):
        out = _format("**bold** and *italic*")
        assert "<strong>bold</strong>" in out
        assert "<em>italic</em>" in out

    def test_stars_with_spaces_are_not_emphasis(self):
        """v9.22.3 CommonMark flanking: 공백을 사이에 둔 별표 쌍은 강조가
        아니다 — cron 식·곱셈이 사용자 말풍선에서 사라지던 자리."""
        for text in ("0 9 * * 1-5", "*/5 * * * *", "2 * 3 * 4", "a ** b ** c"):
            out = _format(text)
            assert "<em>" not in out and "<strong>" not in out, (text, out)
            assert out.count("*") == text.count("*"), (text, out)
        # 진짜 강조는 그대로
        assert "<em>단어</em>" in _format("앞 *단어* 뒤")
        assert "<strong>굵게</strong>" in _format("앞 **굵게** 뒤")

    def test_unordered_list(self):
        out = _format("- one\n- two\n- three")
        assert "<ul>" in out
        assert "<li>one</li>" in out
        assert "<li>two</li>" in out
        assert "<li>three</li>" in out

    def test_ordered_list(self):
        out = _format("1. first\n2. second")
        assert "<ol>" in out
        assert "<li>first</li>" in out
        assert "<li>second</li>" in out

    def test_pipe_table(self):
        out = _format("| Name | Age |\n|------|-----|\n| Bob  | 30  |\n| Eve  | 25  |")
        assert "<table>" in out
        assert "<th>Name</th>" in out
        assert "<th>Age</th>" in out
        assert "<td>Bob</td>" in out
        assert "<td>30</td>" in out
        assert "<td>Eve</td>" in out

    def test_code_fence_preserves_inner_tokens(self):
        """Markdown tokens inside fenced code MUST not be converted —
        ``##`` and ``|`` stay literal inside the ``<pre>`` block."""
        src = "```\n## Inside should stay\n| not | a | table |\n```"
        out = _format(src)
        # The fence is rendered as a <pre><code> block.
        assert "<pre" in out
        # Heading marker stays raw inside the fence.
        assert "## Inside should stay" in out
        # No <h2> conversion happened on that line.
        assert "<h2>" not in out
        # No <table> built from the pipe row.
        assert "<table>" not in out

    def test_code_fence_with_hyphen_lang_tag(self):
        """Hyphenated language tags (``objective-c``, ``f-sharp``,
        ``x-yaml``) are common and the DESIGN-spec regex (``[\\w-]*``)
        accepts them. Without the hyphen class the fence boundary
        would be lost and inner ``##`` would leak into heading
        conversion, breaking M-5 (code fence preservation)."""
        src = "```objective-c\n## inside\n```"
        out = _format(src)
        assert "<pre" in out
        assert "## inside" in out
        assert "<h2>" not in out

    def test_xss_safety_script_stays_escaped(self):
        """Untrusted ``<script>`` must remain HTML-escaped after the
        markdown pipeline runs. Any new transform that revives raw HTML
        from already-escaped text is a vulnerability — this test pins
        the contract.
        """
        out = _format("<script>alert(1)</script>")
        assert "<script>" not in out
        assert "&lt;script&gt;" in out
        assert "alert(1)" in out

    def test_xss_in_heading_payload_stays_escaped(self):
        out = _format("### Header <img onerror=x>")
        # Header IS converted; payload IS escaped.
        assert "<h3>" in out
        assert "<img" not in out
        assert "&lt;img" in out


class TestMarkdownHelpers:
    """Direct invocations to pin behaviour of individual helpers."""

    def test_extract_code_fences_replaces_with_placeholder(self):
        out = _markdown(
            "extractCodeFences",
            "extractCodeFences(input).stripped",
            "before\n```\ninside\n```\nafter",
        )
        # The fence is replaced by an HTML comment placeholder.
        assert "<!--cf:" in out
        assert "inside" not in out
        assert "before" in out and "after" in out

    def test_render_headings_only_h1_h3(self):
        out = _markdown(
            "renderHeadings",
            "renderHeadings(input)",
            "# a\n## b\n### c\n#### d\n##### e",
        )
        assert "<h1>a</h1>" in out
        assert "<h2>b</h2>" in out
        assert "<h3>c</h3>" in out
        assert "<h4>" not in out
        assert "<h5>" not in out
        # ``####`` row stays raw.
        assert "#### d" in out


def test_markdown_module_is_pure():
    """markdown.js 는 import 가 없다 — node 가 DOM 대역 없이 import 하는 전제.
    (실행 쪽 증거는 위 테스트들: 대역 없이 import 해 돌린다.)"""
    src = (STATIC / "js" / "markdown.js").read_text(encoding="utf-8")
    assert not re.search(r"^import\b", src, re.MULTILINE)


def test_main_screen_graph_evaluates():
    """메인 화면 모듈 그래프가 app.js 순서로 TDZ 없이 평가된다 (DESIGN §8.4).

    모듈끼리 함수 호출로 순환하고, 순환에서는 처음 import 된 모듈이 마지막에
    평가된다. top-level 에서 순환 안 함수를 부르는 채널 바 IIFE(channels.js)가
    다른 모듈의 const(frames 등)를 읽으므로, 진입점이 바뀌어 channels 가 먼저
    평가되면 ``ReferenceError: Cannot access 'frames' before initialization`` 이
    난다 — 브라우저에선 화면이 통째로 안 뜬다."""
    out = _run_node_harness("process.stdout.write('ok');\n", dom_stub=True)
    assert out == "ok"


_PARITY_KEYS = [
    "agt-c83d4f82",
    "agt-9859a1e1",
    "agt-ba9813fa",
    "x",
    "agt-deadbeef",
    "agt-00000000",
    "",
    "agent-writer#3",
]


def _channels(names: tuple[str, ...], body: str) -> str:
    """channels.js 의 ``names`` 를 메인 화면 그래프째(DOM 대역 위) import 해 ``body`` 를 돌린다."""
    return _run_node_harness(_harness_import("channels", *names) + body, dom_stub=True)


class TestAgentIconParity:
    """에이전트별 결정적 **시각 정체성** — JS 와 Python 이 같은 key 에 같은
    아이콘·같은 별명을 내야 한다(서버 스윔레인·주체 배지·CLI 문답 창 ↔ 웹 개요
    채널 일치). 풀/해시가 어긋나면 같은 agent 가 화면마다 다른 얼굴이 된다.

    별명은 **표시 전용**이고 주소는 언제나 key 다 — 그래서 이 함수들은 순수
    함수(로스터 미참조)이고, 양쪽이 같은 산술만 하면 일치가 보장된다."""

    def test_js_python_icon_parity(self):
        from agent_cli.agent_icon import agent_icon

        out = _channels(
            ("ovAgentIcon",),
            f"const ks = {json.dumps(_PARITY_KEYS)};\n"
            "process.stdout.write(ks.map((k) => ovAgentIcon(k)).join('\\n'));\n",
        ).splitlines()
        assert len(out) == len(_PARITY_KEYS)
        for key, js_icon in zip(_PARITY_KEYS, out):
            assert agent_icon(key) == js_icon, (
                f"{key}: py={agent_icon(key)} js={js_icon}"
            )

    def test_js_python_nickname_parity(self):
        """v9.9.0 — 별명 풀·해시도 양쪽이 같아야 한다."""
        from agent_cli.agent_icon import agent_nickname

        out = _channels(
            ("ovAgentNickname",),
            f"const ks = {json.dumps(_PARITY_KEYS)};\n"
            "process.stdout.write(ks.map((k) => ovAgentNickname(k)).join('\\n'));\n",
        ).splitlines()
        assert len(out) == len(_PARITY_KEYS)
        for key, js_nick in zip(_PARITY_KEYS, out):
            assert agent_nickname(key) == js_nick, (
                f"{key}: py={agent_nickname(key)} js={js_nick}"
            )

    def test_animal_pool_is_paired_with_the_icon_pool(self):
        """ "🦊 날쌘 여우" 가 어긋나지 않으려면 같은 인덱스여야 한다 — 길이
        불일치는 조용히 짝을 깨므로(아이콘만 늘리면 % 가 달라진다) 고정한다."""
        from agent_cli.agent_icon import AGENT_ANIMALS, AGENT_ICONS

        assert len(AGENT_ICONS) == len(AGENT_ANIMALS)
        pools = json.loads(
            _channels(
                ("OV_AGENT_ICONS", "OV_AGENT_ANIMALS"),
                "process.stdout.write(JSON.stringify("
                "{ OV_AGENT_ICONS, OV_AGENT_ANIMALS }));\n",
            )
        )
        for py_pool, js_name in (
            (AGENT_ICONS, "OV_AGENT_ICONS"),
            (AGENT_ANIMALS, "OV_AGENT_ANIMALS"),
        ):
            assert pools[js_name] == py_pool, f"{js_name}: 풀이 서버와 다르다"


def test_harness_does_not_pass_the_script_as_an_argv_string():
    """``node -e <script>`` 를 쓰면 안 된다 — 리눅스 인자 1개 상한(128 KiB).

    이 가드는 **플랫폼 독립**이어야 한다. 실제 실행 테스트는 macOS 에서
    상한이 없어 전부 초록이고 리눅스 CI 에서만 빨갛다 — app.js 가 커지다
    128,642 바이트에서 벼랑에 걸렸고, 1 KB 를 더한 커밋이 CI 를 통째로
    무너뜨렸다. 소스를 직접 보는 것만이 어느 OS 에서든 잡는다.

    ``node`` 유무와도 무관해야 하므로 모듈의 skipif 를 타지 않게 별도
    함수로 둔다(모듈 skipif 는 여전히 적용되지만, 이 검사는 실행이 아니라
    소스만 본다 — node 없는 개발기에서 건너뛰어도 CI 가 잡는다).
    """
    import inspect

    src = inspect.getsource(_run_node_harness)
    assert '["node", "-e"' not in src, "하네스가 스크립트를 argv 로 넘긴다"
    assert '["node", script]' in src, "하네스가 파일 실행이 아니다"


class TestStopRequestedAndWorkerState:
    """``worker_state`` 와 방 전체의 "Stopping…"(``session.stopRequested``, input.js) — 한가해지면 끝나고(멈추던 턴이
    끝났다), 그 사이 새 턴이 열려도 끝난다(연 턴의 수 ``opened_turns`` 가 늘었다). 병렬 턴은 바쁜 동안 턴 수만 바뀐
    ``worker_state`` 도 보낸다 — 그것은 "Stopping…" 을 풀지 않는다. 직렬 이벤트에는 턴 수가 없고 예전처럼 매번 푼다."""

    @staticmethod
    def _stopping_after(steps: list) -> list:
        """``steps`` — ``[worker_state, 그 전에 Stop 을 눌렀나]`` 차례. 이벤트마다 그 뒤의 ``stopRequested``."""
        body = (
            "const out = [];\n"
            f"for (const [d, stop] of {json.dumps(steps)}) {{\n"
            "  if (stop) session.stopRequested = true;\n"
            "  globalThis.__sse.fire('worker_state', d);\n"
            "  out.push(session.stopRequested);\n"
            "}\n"
            "process.stdout.write(JSON.stringify(out));\n"
        )
        return json.loads(
            _run_node_harness(_harness_import("state", "session") + body, dom_stub=True)
        )

    @staticmethod
    def _room(active: int, pending: int, opened: int) -> dict:
        return {
            "busy": active > 0,
            "active_turns": active,
            "pending_turns": pending,
            "opened_turns": opened,
        }

    def test_a_count_only_update_keeps_stopping_until_the_room_is_idle(self):
        assert self._stopping_after(
            [
                [self._room(2, 0, 2), False],
                [self._room(2, 1, 2), True],  # Stop, 그리고 누가 줄을 섰다
                [self._room(1, 1, 2), False],  # 멈춘 턴 하나가 닫혔다
                [self._room(0, 1, 2), False],
            ]
        ) == [False, True, True, False]

    def test_a_fresh_turn_ends_it(self):
        """새 턴이 열리면 정지는 그 턴에 다시 걸 수 있다 — 멈춘 턴이 닫히며 열려 열린 수가 1 → 1 이어도."""
        assert self._stopping_after(
            [
                [self._room(0, 0, 0), False],
                [self._room(1, 0, 1), True],
                [self._room(1, 1, 1), True],
                [self._room(1, 0, 2), False],
            ]
        ) == [False, False, True, False]

    def test_serial_events_end_it_every_time(self):
        assert self._stopping_after(
            [[{"busy": True}, True], [{"busy": True}, True], [{"busy": False}, True]]
        ) == [False, False, False]


class TestViewerId:
    """viewer.js — 이 브라우저의 사람 id. 만든 것도 저장된 것도 언제나 서버가 받는 모양이다."""

    _KEY = "agentcli_viewer"

    def _load(self, stored: str | None, *, blocked: bool = False) -> dict:
        """``stored`` 가 든 localStorage(``blocked`` 면 막힌 것)로 viewer.js 를 연다 — ``{id, kept}``. ``crypto`` 는
        평문 http 의 것이다(``getRandomValues`` 뿐, ``randomUUID`` 없음)."""
        body = (
            f"const store = new Map({json.dumps([[self._KEY, stored]] if stored is not None else [])});\n"
            "const real = globalThis.crypto;\n"
            "Object.defineProperty(globalThis, 'crypto', { value: { getRandomValues: (a) => real.getRandomValues(a) } });\n"
            "Object.defineProperty(globalThis, 'localStorage', { get() {\n"
            f"  if ({json.dumps(blocked)}) throw new Error('blocked');\n"
            "  return { getItem: (k) => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, v) };\n"
            "} });\n"
            f"const m = await import({json.dumps(_module_url('viewer'))});\n"
            f"process.stdout.write(JSON.stringify({{ id: m.viewerId, kept: store.get({json.dumps(self._KEY)}) ?? null }}));\n"
        )
        return json.loads(_run_node_harness(body))

    def test_a_new_browser_gets_an_id_the_server_takes_and_keeps_it(self):
        from agent_cli.main_input import person_id_refusal

        first, second = self._load(None), self._load(None)
        for made in (first, second):
            assert person_id_refusal(made["id"]) == ""
            assert made["kept"] == made["id"]
        assert first["id"] != second["id"]
        assert self._load(first["id"]) == first  # 다음에도 그 사람이다

    @pytest.mark.parametrize(
        "stored",
        ["", "system", "user", "t-3", "u-1-x", "-v", "a b", "<b>", "v" + "0" * 80],
    )
    def test_a_stored_value_the_server_may_refuse_is_replaced(self, stored):
        from agent_cli.main_input import person_id_refusal

        got = self._load(stored)
        assert got["id"] != stored and got["kept"] == got["id"]
        assert person_id_refusal(got["id"]) == ""

    def test_a_blocked_storage_still_names_the_browser(self):
        from agent_cli.main_input import person_id_refusal

        got = self._load(None, blocked=True)
        assert person_id_refusal(got["id"]) == "" and got["kept"] is None


def test_there_are_six_lane_colours():
    """일곱 번째 사람부터 되풀이된다 — 색 없는 사람은 없고, 번호가 없는 시스템 턴만 색이 없다."""
    out = _run_node_harness(
        _harness_import("turns", "laneColor")
        + "process.stdout.write(JSON.stringify([0, 5, 6, 13, undefined].map(laneColor)));\n",
        dom_stub=True,
    )
    assert json.loads(out) == ["0", "5", "0", "1", ""]


class TestReattachedStream:
    """끊겼다 다시 붙은 스트림(sse.js) — 서버가 이어 주었으면(`resumed`) 그대로 그리고, 처음부터 보냈으면 겹쳐 그리지 않고
    페이지를 새로 연다. 어느 방이든 같다."""

    def _heard(self, *streams: list, answers: tuple = (200,)) -> dict:
        """접속마다 ``(identity 의 값, [(번호, n), …])`` 를 흘린다 — ``probe`` 리스너가 들은 ``n`` 들, 새로고침한 횟수,
        쓰던 글을 건네라는 신호의 수. ``answers`` 는 새로 열기 전에 묻는 말에 서버가 차례로 하는 답(0 = 닿지 않는다,
        -1 = 연결만 받고 말이 없다 — 기다림을 끊을 때까지)."""
        body = (
            "globalThis.setTimeout = (fn) => fn();\n"
            f"const answers = {json.dumps(answers)};\n"
            "AbortSignal.timeout = (ms) => {\n"
            "  const limit = new AbortController();\n"
            "  if (ms <= 5000) queueMicrotask(() => limit.abort());\n"
            "  return limit.signal;\n"
            "};\n"
            "globalThis.fetch = async (url, init) => {\n"
            "  if (url !== 'api/health' || !answers.length) return new Promise(() => {});\n"
            "  const status = answers.shift();\n"
            "  if (!status) throw new TypeError('Failed to fetch');\n"
            "  if (status < 0) return new Promise((_, no) => init.signal?.addEventListener('abort', no));\n"
            "  return { ok: status === 200 };\n"
            "};\n"
            "const heard = [];\n"
            "let reloads = 0, reopens = 0, joined = 0;\n"
            "window.location.reload = () => { reloads += 1; };\n"
            "document.addEventListener('agentcli:reopen', () => { reopens += 1; });\n"
            "es.addEventListener('identity', () => { joined += 1; });\n"
            "es.addEventListener('probe', (e) => heard.push(JSON.parse(e.data).n));\n"
            f"for (const [identity, events] of {json.dumps(streams)}) {{\n"
            "  globalThis.__sse.fire('identity', { conn_id: 'c', ...identity });\n"
            "  for (const [id, n] of events) globalThis.__sse.fire('probe', { n }, id);\n"
            "}\n"
            "await new Promise((done) => setImmediate(done));\n"
            "process.stdout.write(JSON.stringify({ heard, reloads, reopens, joined }));\n"
        )
        return json.loads(
            _run_node_harness(_harness_import("sse", "es") + body, dom_stub=True)
        )

    def test_a_resumed_stream_is_drawn_on(self):
        out = self._heard(
            [{}, [("a:1", 1), ("a:2", 2)]],
            [{"resumed": True}, [("a:3", 3)]],
            [{"resumed": True}, []],
        )
        assert out == {"heard": [1, 2, 3], "reloads": 0, "reopens": 0, "joined": 3}

    @pytest.mark.parametrize("identity", [{}, {"epoch": "b"}])
    def test_a_stream_that_starts_over_reopens_the_page(self, identity):
        """다시 뜬 서버·밀려난 기록·번호를 떼는 프록시 — 옛 화면에는 하나도 그리지 않는다."""
        out = self._heard([{}, [("a:1", 1)]], [identity, [("b:1", 1), ("b:2", 2)]])
        assert out == {"heard": [1], "reloads": 1, "reopens": 1, "joined": 1}

    def test_the_page_needs_no_number_to_know(self):
        """사이의 프록시가 번호를 떼었다 — 받은 번호가 하나도 없어도 그린 것은 있다."""
        out = self._heard([{}, [("", 5)]], [{}, [("", 5), ("", 6)]])
        assert out == {"heard": [5], "reloads": 1, "reopens": 1, "joined": 1}

    @pytest.mark.parametrize("down", [(), (0,), (502,), (-1,), (0, 502, -1, 0)])
    def test_the_page_opens_only_when_the_server_answers(self, down):
        """내려가 있는 동안(닿지 않거나, 사이의 프록시가 502 로 답하거나, 말이 없다)은 다시 묻는다 — 열면 오류 화면으로 가서 돌아오지 못한다."""
        cut = [[{}, [("a:1", 1)]], [{}, [("b:1", 1)]]]
        out = self._heard(*cut, answers=(*down, 200))
        assert out == {"heard": [1], "reloads": 1, "reopens": 1, "joined": 1}
        out = self._heard(*cut, answers=down)  # 아직 내려가 있다
        assert out == {"heard": [1], "reloads": 0, "reopens": 0, "joined": 1}

    @pytest.mark.parametrize(("age", "left"), [(0, 10_000), (3_200, 6_800)])
    def test_a_young_page_waits_before_it_reopens(self, age, left):
        """열린 지 10 초가 되어야 스스로 새로 연다 — 잇달아 끊겨도 맴돌지 않는다. 기다리는 동안 옛 화면에는 그리지 않는다."""
        body = (
            "const heard = [], waited = [];\n"
            f"performance.now = () => {age};\n"
            "globalThis.setTimeout = (_fn, ms) => { waited.push(ms); };\n"
            "es.addEventListener('probe', () => heard.push(1));\n"
            "for (const conn_id of ['c', 'd', 'e']) globalThis.__sse.fire('identity', { conn_id });\n"
            "globalThis.__sse.fire('probe', {}, 'b:1');\n"
            "process.stdout.write(JSON.stringify({ heard, waited }));\n"
        )
        out = _run_node_harness(_harness_import("sse", "es") + body, dom_stub=True)
        assert json.loads(out) == {"heard": [], "waited": [left]}

    def test_the_stream_names_the_browser(self):
        out = _run_node_harness(
            "process.stdout.write(globalThis.__sse.url);\n", dom_stub=True
        )
        assert re.fullmatch(r"api/stream\?viewer=v[0-9a-f]{32}", out)


class TestObsSummaryAbsorbedRequest:
    """런 도중 흡수된 요청 관찰의 한 줄 요약 (v9.26.1).

    "성공은 마지막 줄" 규칙이 이 관찰에선 꼬리 상용구 `(You now owe …)` 만
    보여줘, 2an3cv 에서 33건이 전부 같은 한 줄로 보였다 — 무엇을 요청받았는지
    카드를 펼치기 전엔 알 수 없었다."""

    ABSORBED = (
        "Observation: ── request [6] from agent:agt-6700099c "
        "(arrived while you were working) ──\n"
        "FREEZE AMENDMENT — main has ruled on the contract shape.\n"
        "Second paragraph that must not be picked.\n"
        "(You now owe agent:agt-6700099c a reply for [6] as well — "
        'reply(id="6", text="...") when you have it. Your current task stays '
        "open; see ## Owed Replies.)"
    )

    def _sum(self, text, failed=False):
        return _run_node_harness(
            _harness_import("cards", "obsSummary")
            + f"const input = {json.dumps(text)};\n"
            + _write_out(f"obsSummary(input, {'true' if failed else 'false'})"),
            dom_stub=True,
        )

    def test_shows_who_and_the_first_line_of_the_request(self):
        assert (
            self._sum(self.ABSORBED)
            == "[6] agent:agt-6700099c: FREEZE AMENDMENT — main has ruled on the contract shape."
        )

    def test_human_request_from_main(self):
        text = (
            "── request [22] from main (arrived while you were working) ──\n"
            "[ORCH DIRECTIVE — pixel byte-order fix]\n"
            '(You now owe main a reply for [22] as well — reply(id="22", text="...").)'
        )
        assert self._sum(text) == "[22] main: [ORCH DIRECTIVE — pixel byte-order fix]"

    def test_other_observations_fold_to_their_first_line(self):
        # v10.74.1: 성공도 첫 줄 — 접힌 줄은 사람이 보는 것(마지막 줄은 read_file 의 `}`,
        # `/sh ls` 의 마지막 항목 같은 임의의 줄이었다). `Observation:` 접두는 뗀다.
        assert self._sum("Observation: first\nlast line") == "first"
        assert (
            self._sum("Wrote 3 lines to a.py\n1#ab:x = 1\n3#cd:}")
            == "Wrote 3 lines to a.py"
        )
        assert self._sum("🔔 monitor m-1 fired\n  ↳ retired") == "🔔 monitor m-1 fired"
        assert self._sum("\n\n") == "(no output)"

    def test_failed_path_is_untouched(self):
        assert self._sum("Observation: boom", failed=True) == "boom"


class TestImages:
    """``![alt](src)`` (v10.64.0) — 그림은 그려지는 순간 요청을 내므로 출처를 좁힌다:
    작업 폴더 경로와 래스터 ``data:`` 만 ``<img>``, 외부 URL 은 링크, 나머지는 글."""

    PNG = "data:image/png;base64,iVBORw0KGgo="

    def test_workspace_path_goes_through_the_image_endpoint(self):
        out = _format("see ![chart](out/a&b.png)")
        # ``&t=<그린 시각>`` (v10.100.1 ``v`` → v10.101.0 ``t``) — 덮어쓴 그림이 메모리 캐시의 옛 그림으로
        # 나오지 않게 그릴 때마다 주소가 다르다.
        m = re.search(
            r'src="api/workspace/file\?path=out%2Fa%26b\.png&amp;t=([0-9a-z]+)"', out
        )
        assert m, out
        assert 'alt="chart"' in out and 'target="_blank"' in out
        # 링크(원본 보기)와 그림이 같은 주소다.
        assert (
            out.count(
                f'href="api/workspace/file?path=out%2Fa%26b.png&amp;t={m.group(1)}"'
            )
            == 1
        )

    def test_raster_data_uri_is_inlined(self):
        out = _format(f"![dot]({self.PNG})")
        assert f'<img class="md-img" src="{self.PNG}" alt="dot">' in out

    def test_svg_data_uri_stays_text(self):
        out = _format("![x](data:image/svg+xml;base64,PHN2Zz4=)")
        assert "<img" not in out and "![x](data:image/svg+xml" in out

    def test_external_url_is_a_link_not_an_image(self):
        out = _format("![leak](https://evil.example/p.png?d=secret)")
        assert "<img" not in out
        assert 'href="https://evil.example/p.png?d=secret"' in out
        assert 'rel="noopener noreferrer"' in out and "🖼 leak" in out

    def test_other_schemes_and_protocol_relative_stay_text(self):
        for src in ("javascript:alert(1)", "//evil.example/x.png", "file:///etc/x.png"):
            out = _format(f"![x]({src})")
            assert "<img" not in out and "<a" not in out, src

    def test_quotes_cannot_break_out_of_the_attribute(self):
        out = _format('![a" onerror="x](p.png)')
        assert 'onerror="x"' not in out and "&quot;" in out

    def test_inline_code_and_fences_are_left_alone(self):
        assert "<img" not in _format("`![x](p.png)`")
        assert "<img" not in _format("```\n![x](p.png)\n```")


def _usage_js(fn: str, payload: dict) -> str:
    """share.js 의 상단 사용량 칩 글/툴팁 — 메인 화면 그래프째(DOM 대역 위) import."""
    return _run_node_harness(
        _harness_import("share", fn)
        + "const input = "
        + json.dumps(payload)
        + ";\n"
        + _write_out(f"{fn}(input)"),
        dom_stub=True,
    )


_USAGE_FULL = {
    "in": 41_000,
    "out": 812,
    "context_window": 128_000,
    "out_speed": 38.4,
    "in_speed": 1520.2,
    "ttft_ms": 830.6,
    "total_in": 1_430_000,
    "total_cached": 1_100_000,
    "total_out": 9_100,
    "calls": 23,
}


class TestUsageTopBar:
    """웹 상단 사용량 칩 (v10.136.0) — 출력 속도·Σ↑(루프 입력 합) 추가, 0/없는 조각 생략."""

    FULL = _USAGE_FULL

    def test_line_with_speed(self):
        out = _usage_js("usageLine", self.FULL)
        assert out == "ctx 41.0K/128.0K (32%) · ↓812 · 38 tok/s · Σ↑1.4M · Σ↓9.1K"

    def test_line_without_times_drops_speed(self):
        d = {
            k: v
            for k, v in self.FULL.items()
            if k not in ("out_speed", "in_speed", "ttft_ms")
        }
        out = _usage_js("usageLine", d)
        assert out == "ctx 41.0K/128.0K (32%) · ↓812 · Σ↑1.4M · Σ↓9.1K"

    def test_line_old_payload_has_no_sums(self):
        # 이전 판이 남긴 스냅샷(resume) — 누적 키가 없으면 그 조각은 없다
        out = _usage_js("usageLine", {"in": 5200, "out": 320, "context_window": 262144})
        assert out == "ctx 5.2K/262.1K (2%) · ↓320"

    def test_tooltip_full(self):
        out = _usage_js("usageTooltip", self.FULL)
        assert out.split("\n") == [
            "context 41.0K / 128.0K",
            "turn out 812 (38 tok/s)",
            "ttft 831 ms",
            "prefill 1520 tok/s",
            "run in 1.4M (cached 1.1M) · out 9.1K · 23 calls",
        ]

    def test_tooltip_without_cache_or_times(self):
        d = {
            "in": 900,
            "out": 5,
            "context_window": 4096,
            "total_in": 900,
            "total_out": 5,
            "calls": 1,
        }
        out = _usage_js("usageTooltip", d)
        assert out.split("\n") == [
            "context 900 / 4.1K",
            "turn out 5",
            "run in 900 · out 5 · 1 call",
        ]


class TestHumanSize:
    """``humanSize`` 는 서버 ``video.human_size`` 와 같은 글 — 칩·캡션과 자리표시 줄이 같은 숫자 (영상 입력 5단계)."""

    def test_matches_the_server(self):
        from agent_cli.video import human_size

        sizes = [0, 512, 1023, 1024, 1280, 1331, 1408, 5393, 426624, 1048575]
        sizes += [1048576, 4260297, 3 * 1024**3 // 2, 5 * 1024**4]
        got = _markdown("humanSize", "input.map(humanSize)", sizes)
        assert json.loads(got) == [human_size(n) for n in sizes]


#: 카드 꼬리 배관(복사 단추·틀·스크롤)과 모델 시점의 묶음이 만지는 만큼의 요소 — 대역의 요소보다 조금 더. ``made`` 가
#: 만든 요소 전부다.
_FAKE_DOM = (
    "globalThis.requestAnimationFrame = function () { return 0; };\n"  # 스크롤 병합
    "const made = [];\n"
    "const noop = function () {};\n"
    "function fakeEl() {\n"
    "  const cls = new Set();\n"
    "  return {\n"
    "    dataset: {}, style: {}, children: [], hidden: false, textContent: '',\n"
    "    classList: { add: (...c) => c.forEach((x) => cls.add(x)),\n"
    "      remove: (...c) => c.forEach((x) => cls.delete(x)),\n"
    "      toggle: (c, on) => { if (on === undefined ? !cls.has(c) : on) cls.add(c); else cls.delete(c); },\n"
    "      contains: (c) => cls.has(c) },\n"
    "    appendChild(c) { this.children.push(c); return c; },\n"
    "    append(...cs) { cs.forEach((c) => { this.textContent += c.textContent ?? c; }); },\n"
    "    insertBefore: noop, removeChild: noop, remove: noop, insertAdjacentElement: noop,\n"
    "    addEventListener: noop, setAttribute: noop,\n"
    "    querySelector: () => fakeEl(), querySelectorAll: () => [],\n"
    "  };\n"
    "}\n"
    "document.createElement = function () { const e = fakeEl(); made.push(e); return e; };\n"
    "const tick = () => new Promise((r) => setTimeout(r, 0));\n"  # 모델 시점의 다시 보기는 한 박자 뒤다
)


class TestCardsBoundToTheirRecord:
    """병렬 턴의 카드는 자기 레코드보다 먼저 그려져 서수 대신 열쇠(``card``)를 싣는다 — ``card_hidx`` 가 그 카드와, 그
    카드에서 열린 스코프 카드(``scope_start`` 의 ``card``)를 함께 그 서수로 묶는다(F8). 서수를 처음부터 실은 스코프는
    그대로다."""

    def _fire(self, events: list) -> str:
        return (
            f"for (const [name, d] of {json.dumps(events)}) {{\n"
            "  globalThis.__sse.fire(name, { ts: 1, label: 's', ...d });\n"
            "}\n"
        )

    def test_card_hidx_binds_the_card_and_the_scopes_opened_from_it(self):
        events = [
            ("user_message", {"content": "hi", "author": "ann", "card": 7}),
            ("scope_start", {"task_id": "sk-1", "kind": "skill", "card": 7}),
            ("scope_start", {"task_id": "sk-2", "kind": "skill", "hidx": 3}),
        ]
        events = [(n, {"task_id": "t-1", "parent": "t-1", **d}) for n, d in events]
        body = (
            _FAKE_DOM
            + "const bound = () => made.filter((e) => e.dataset.hidx !== undefined)\n"
            "  .map((e) => [e.dataset.taskId || '', e.dataset.hidx]).sort();\n"
            + self._fire(events)
            + "const before = bound();\n"
            "globalThis.__sse.fire('card_hidx', { cards: [7], hidx: 5 });\n"
            "process.stdout.write(JSON.stringify({ before, after: bound() }));\n"
        )
        out = json.loads(_run_node_harness(body, dom_stub=True))
        assert out == {
            "before": [["sk-2", "3"]],
            "after": [["", "5"], ["sk-1", "5"], ["sk-2", "3"]],
        }

    def test_a_card_bound_out_of_the_models_view_folds(self):
        """묶인 카드는 모델 시점을 다시 본다 — 그 서수가 컨테이너의 뷰에서 빠진 것(``gone.hidx`` 보다 작다)이면 "컨텍스트
        밖" 으로 접히고, 아직 보이는 서수면 그대로다. 묶이기 전에는 서수가 없어 빠졌는지 모른다."""
        events = [
            (
                "scope_start",
                {"task_id": "sk-0", "kind": "skill", "parent": "", "hidx": 1},
            ),
            ("ctx_view", {"task_id": "sk-0", "gone": {"hidx": 6}}),
            (
                "scope_start",
                {"task_id": "sk-1", "kind": "skill", "parent": "sk-0", "card": 7},
            ),
            (
                "scope_start",
                {"task_id": "sk-2", "kind": "skill", "parent": "sk-0", "card": 8},
            ),
        ]
        body = (
            _FAKE_DOM
            + "const folded = () => made.filter((e) => e.classList.contains('ctx-folded'))\n"
            "  .map((e) => [e.dataset.taskId, e.dataset.hidx, e.dataset.ctxKey]);\n"
            + self._fire(events)
            + "await tick();\n"
            "const before = folded();\n"
            "globalThis.__sse.fire('card_hidx', { cards: [7], hidx: 5 });\n"
            "globalThis.__sse.fire('card_hidx', { cards: [8], hidx: 6 });\n"
            "await tick();\n"
            "process.stdout.write(JSON.stringify({ before, after: folded() }));\n"
        )
        out = json.loads(_run_node_harness(body, dom_stub=True))
        assert out == {"before": [], "after": [["sk-1", "5", "sk-0"]]}


class TestTheQueueGrace:
    """main 앞 메일 줄은 유예(1.5 초) 뒤에 선다 — 유예는 단조 시계로 잰다. 유예 중에 벽시계가 뒤로 가도(시각 맞추기)
    유예 끝의 다시 그리기가 메일 줄을 세운다(종전엔 벽시계로 재서 다음 queue 이벤트까지 서지 않았다)."""

    def test_the_mail_row_stands_after_the_grace_even_if_the_wall_clock_steps_back(
        self,
    ):
        pending = [
            {
                "id": "u-1",
                "conn_id": "",
                "nickname": "ann",
                "text": "user ask",
                "media": [],
            },
            {
                "id": "n-2",
                "conn_id": "",
                "nickname": "job",
                "text": "done",
                "mail": True,
            },
        ]
        body = (
            _FAKE_DOM + "let mono = 1000, wall = 1797557133000;\n"
            "performance.now = () => mono;\n"
            "Date.now = () => wall;\n"
            "const timers = [];\n"
            "globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };\n"
            "const rows = () => made.filter((e) => e.classList.contains('queue-text')).map((e) => e.textContent);\n"
            f"globalThis.__sse.fire('queue', {{ pending: {json.dumps(pending)} }});\n"
            "const first = rows();\n"
            "made.length = 0;\n"
            # 유예 중에 온 다음 queue 이벤트 — 유예를 처음부터 다시 재지 않는다: 줄은 처음 일정대로 선다
            "mono += 1000;\n"
            f"globalThis.__sse.fire('queue', {{ pending: {json.dumps(pending)} }});\n"
            "const again = rows();\n"
            "made.length = 0;\n"
            "mono += 520; wall -= 1600;\n"  # 유예가 지났고, 그 사이 벽시계가 1.6 초 뒤로 갔다
            "timers.filter(([, ms]) => ms >= 1500)[0][0]();\n"  # 처음 건 다시 그리기
            "process.stdout.write(JSON.stringify({ first, again, after: rows() }));\n"
        )
        out = json.loads(_run_node_harness(body, dom_stub=True))
        assert out == {
            "first": ["⏳ [ann] user ask"],
            "again": ["⏳ [ann] user ask"],
            "after": ["⏳ [ann] user ask", "⏳ [job] done"],
        }
