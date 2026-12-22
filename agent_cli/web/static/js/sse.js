// sse.js — SSE 연결: EventSource 하나(es)와 연결 상태 표시, 클립보드 helper.
// 이벤트 핸들러는 각 소유 모듈이 es 를 import 해 건다(DESIGN §8.5).
// (v10.117.0, docs/web-modules/DESIGN.md §8 — 옛 main.js 의 절 [24])

import { showSetupHelp } from "./boot.js";
import { $status } from "./dom.js";
import { viewerId } from "./viewer.js";

// ── SSE connection ─────────────────────────
export const es = new EventSource(
  "api/stream?viewer=" + viewerId
);

// ── 끊겼다 다시 붙은 스트림 (병렬 방) ──────────
// EventSource 는 페이지를 둔 채 스스로 다시 붙고, 서버는 새 접속에 스냅샷 전체(재생 버퍼 + 스티키)를 다시 보낸다.
// 이미 그린 이벤트를 또 돌리면 말풍선·턴 카드가 겹쳐 선다. 그래서 받은 이벤트를 적어 두고, 다시 붙은 뒤의
// 스냅샷(`identity` … `snapshot_end`)에서 아는 것은 어느 리스너에도 넘기지 않는다 — 끊긴 사이의 것만 이어
// 그려진다(그 사이 닫힌 턴의 `scope_end` 도).
// - 아는 이벤트 = 이름·서버 시각(`ts`)·길이가 같은 것: 서버는 버퍼의 이벤트를 처음 보낸 글자 그대로 재생한다.
//   스냅샷의 스티키에는 `ts` 가 없다 — 지금 상태라 늘 넘긴다. 진행 틱(`*_tick`)은 버퍼에 남지 않아 적지 않는다.
// - 이어 붙일 수 없으면 페이지를 새로 연다. 그 앞에 `agentcli:reopen` 을 document 로 보낸다(input.js 가 쓰던 글을 건넨다):
//   - 서버가 다시 떴다 — `identity` 의 `epoch`(프로세스의 표식)이 다르다. 이벤트로는 알 수 없다: 재개한 방은 앞
//     프로세스들의 턴을 같은 글자로 재생하고, 마지막 프로세스의 턴은 다른 글자로 재생한다.
//   - 끊긴 사이 버퍼가 다 밀려났다 — 받아 둔 것이 있는데 재생된 것 중 아는 이벤트가 하나도 없다.
// - 사라진 스티키는 스냅샷이 말해 주지 않는다 — 턴의 띠·대기 줄은 그 모듈이 `identity` 에 걷고, 뒤이은 스냅샷이
//   지금 것을 다시 세운다.
// 직렬 방은 적지도 거르지도 않는다(`epoch` 도 없다): 병렬 방만 `worker_state` 에 턴의 수를 싣고, 그것은 첫 스냅샷부터 있다.
let received = new Set(); // 직렬 방으로 밝혀지면 null
let attached = false; // 한 번 붙은 적이 있나
let epoch; // 붙어 있던 서버의 표식
let replay = null; // 다시 붙은 뒤의 스냅샷을 받는 중이면 {before, known, fresh} — 그 전에 받은 것, 그 안의 아는 것·새 것의 수
function gate(e) {
  if (e.type === "identity") {
    const now = JSON.parse(e.data).epoch;
    if (attached && now !== epoch) {
      reopen();
      return;
    }
    epoch = now;
    replay = attached && received ? { before: received.size, known: 0, fresh: 0 } : null;
    attached = true;
    return;
  }
  if (!received) return;
  if (e.type === "snapshot_end") {
    if (replay && replay.before && replay.fresh && !replay.known) reopen();
    replay = null;
    return;
  }
  if (e.type === "transcript_truncated") {
    if (replay) e.stopImmediatePropagation(); // 앞부분은 이 페이지가 이미 그렸다
    return;
  }
  const d = JSON.parse(e.data);
  if (e.type === "worker_state" && !("active_turns" in d)) {
    received = replay = null;
    return;
  }
  if (d.ts === undefined || e.type.endsWith("_tick")) return;
  const mark = e.type + " " + d.ts + " " + e.data.length;
  if (replay) {
    if (received.has(mark)) {
      replay.known += 1;
      e.stopImmediatePropagation();
      return;
    }
    replay.fresh += 1;
  }
  received.add(mark);
}
function reopen() {
  es.close(); // 남은 스냅샷을 옛 화면에 그리지 않는다
  document.dispatchEvent(new CustomEvent("agentcli:reopen"));
  window.location.reload();
}
// 문지기는 그 이름의 첫 리스너여야 한다 — 모듈들이 거는 자리(`es.addEventListener`)에서 이름마다 한 번 먼저 건다.
const listen = es.addEventListener;
const gated = new Set();
es.addEventListener = function (name, fn) {
  if (!gated.has(name)) {
    gated.add(name);
    listen.call(es, name, gate);
  }
  listen.call(es, name, fn);
};

let sseConnected = false;
es.onopen = function () {
  sseConnected = true;
  $status.classList.remove("down");
  $status.classList.add("up");
};
es.onerror = function () {
  $status.classList.remove("up");
  $status.classList.add("down");
  // EventSource does NOT retry a failed handshake (401 → readyState CLOSED).
  // A hard failure before we ever connected means the browser holds no valid
  // auth cookie — show the setup help instead of a silently dead UI.
  if (!sseConnected && es.readyState === EventSource.CLOSED) showSetupHelp();
};

// Release the SSE when the page is hidden — navigation, tab close, or
// bfcache (back/forward cache). Browsers keep a bfcached page's connections
// open, so without this the server keeps counting a viewer that has left
// (roster grows on every revisit; idle-reap never fires). On bfcache restore
// reload to get a fresh connection rather than a frozen, already-closed one.
window.addEventListener("pagehide", function () {
  es.close();
});
window.addEventListener("pageshow", function (e) {
  if (e.persisted) {
    location.reload();
  }
});

/** Copy ``text`` to the clipboard. navigator.clipboard needs a secure
 * context (https / localhost) — board-proxied LAN sessions are plain
 * http, so fall back to the legacy textarea + execCommand path there. */
export function copyToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    return navigator.clipboard.writeText(text);
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
  } finally {
    document.body.removeChild(ta);
  }
  return Promise.resolve();
}

es.addEventListener("ready", function (e) {
  const d = JSON.parse(e.data);
  // 방 제목 (v10.71.0): 보드 글의 topic 이 --title 로 온다. 헤더 첫 자리와 브라우저
  // 탭 제목이 된다 — 방을 여럿 열어도 탭만 보고 고를 수 있게. 없으면 둘 다 종전대로.
  const $title = document.getElementById("room-title");
  if ($title) {
    if (d.title) {
      $title.textContent = d.title;
      $title.title = "Room title — " + d.title;
      $title.hidden = false;
      document.title = d.title + " · agent-cli";
    } else {
      $title.hidden = true;
      document.title = "agent-cli";
    }
  }
  // 서버 칩 (v10.144.0): 이 방의 서버 이름 — 방이 뜬 뒤엔 바뀌지 않는다.
  const $endpoint = document.getElementById("chip-endpoint");
  if ($endpoint) {
    // 보드 카드의 🖥 칩과 같은 모양
    $endpoint.textContent = d.endpoint ? "🖥 " + d.endpoint : "";
    $endpoint.title = d.endpoint
      ? "Server: " + d.endpoint + " — fixed for this room; clone the room on the board to use another server"
      : "";
    $endpoint.hidden = !d.endpoint;
  }
  // ``workspace`` is the agent's working directory at session
  // creation time. Showing it in the top bar disambiguates which
  // checkout you're talking to when several LAN sessions are open
  // side-by-side. Field is omitted (rather than empty-string) when
  // unavailable so we never render a dangling " · " separator.
  // 칩 헤더 (v7.1.0): 모델 칩 = 모델명만 (provider 는 hover), 워크스
  // 페이스는 별도 칩에 꼬리(마지막 세그먼트)만 — hover 로 전체 경로.
  // 모델은 🤖 노브 칩이 보여 준다 (v10.47.1 — 종전 #info 모델 박스 삭제)
  if (d.workspace) {
    // ws 칩 = 클릭-복사 버튼 (별도 내부 버튼은 칩 높이보다 커서 세로
    // 클리핑됐던 실사용 피드백의 수리). 표시는 마지막 2세그먼트,
    // hover = 전체 경로, 클릭 = 복사 + ✓ 플래시.
    const ws = document.getElementById("chip-ws");
    const ic = document.getElementById("ws-copy-ic");
    const segs = d.workspace.replace(/\/+$/, "").split("/").filter(Boolean);
    const tail =
      segs.length > 2 ? "…/" + segs.slice(-2).join("/") : d.workspace;
    document.getElementById("ws-tail").textContent = tail;
    ws.title = "Copy workspace path — " + d.workspace;
    ws.hidden = false;
    ws.addEventListener("click", function () {
      copyToClipboard(d.workspace).then(function () {
        ic.textContent = "✓";
        setTimeout(function () {
          ic.textContent = "📋";
        }, 1000);
      });
    });
  }
});
