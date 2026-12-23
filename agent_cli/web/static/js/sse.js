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

// ── 끊겼다 다시 붙은 스트림 ──────────
// EventSource 는 페이지를 둔 채 스스로 다시 붙고, 마지막으로 받은 이벤트의 번호를 돌려준다(`Last-Event-ID`). 서버는 그
// 뒤의 것만 보내고 `identity` 에 `resumed` 를 싣는다 — 끊긴 사이의 것이 그대로 이어 그려진다.
// 두 번째 `identity` 부터는 `resumed` 가 없으면 이어 준 것이 아니라 처음부터 보낸 것이다: 서버가 다시 떴거나, 그 사이 기록이
// 밀려났거나, 사이의 프록시가 번호를 떼었거나, 첫 스냅샷이 번호 하나 오기 전에 끊겼다. 이미 그린 화면에 겹쳐 그리지 않고
// 페이지를 새로 연다. 그 앞에 `agentcli:reopen` 을 document 로 보낸다(input.js 가 쓰던 글을 건넨다).
// `identity` 의 첫 리스너여야 한다 — 다른 모듈은 모두 이 모듈의 es 를 받아 건다.
let identified = false;
// 페이지는 열린 지 이만큼 지나야 스스로 새로 연다: 붙을 때마다 곧 끊기고 이어받지도 못하는 자리에서 방을 통째로 거듭 받으며
// 맴돌지 않는다.
const REOPEN_AFTER_MS = 10000;
const ASK_AGAIN_MS = 1000;
const ANSWER_WITHIN_MS = 5000;
es.addEventListener("identity", function (e) {
  if (identified && !JSON.parse(e.data).resumed) reopen(e);
  identified = true;
});

function reopen(e) {
  e.stopImmediatePropagation();
  es.close(); // 뒤이은 것을 옛 화면에 그리지 않는다
  $status.classList.remove("up");
  $status.classList.add("down");
  setTimeout(openAgain, REOPEN_AFTER_MS - performance.now());
}

// 서버가 답할 때만 새로 연다 — 내려가 있을 때 열면 탭이 브라우저의 오류 화면으로 가서 스스로 돌아오지 않는다.
// 연결만 받고 말이 없는 것(서버, 사이의 중계)도 답하지 않은 것이다.
async function openAgain() {
  const up = await fetch("api/health", {
    cache: "no-store",
    signal: AbortSignal.timeout(ANSWER_WITHIN_MS),
  }).then((r) => r.ok, () => false);
  if (!up) {
    setTimeout(openAgain, ASK_AGAIN_MS);
    return;
  }
  document.dispatchEvent(new CustomEvent("agentcli:reopen"));
  window.location.reload();
}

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

// 방이 끝났다 — 참가자가 없어 스스로 끝난 방(`--idle-timeout`)이 관전자의 스트림에만 보낸다. 다시 붙을 곳이 없다.
es.addEventListener("room_ended", function () {
  es.close();
  $status.classList.remove("up");
  $status.classList.add("down");
  document.getElementById("watching-note").textContent = "The room has ended — nobody was taking part";
});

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
    ws.onclick = function () { // 다시 붙을 때마다 온다 — 하나만 건다
      copyToClipboard(d.workspace).then(function () {
        ic.textContent = "✓";
        setTimeout(function () {
          ic.textContent = "📋";
        }, 1000);
      });
    };
  }
});
