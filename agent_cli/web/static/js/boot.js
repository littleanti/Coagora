// boot.js — 부트스트랩: 주소창의 ?token= 을 걷고, 관전자의 페이지면 거절될 요청을 막고, 인증이 없을 때의 안내(showSetupHelp).
// app.js 의 첫 import 다: 다른 모듈이 fetch 하기 전에 주소가 정리된다.
// (v10.117.0, docs/web-modules/DESIGN.md §8 — 옛 main.js 의 절 [1])

// ── Bootstrap token → cookie ───────────────
// The index response set an HttpOnly ``act`` cookie from the one-time
// ``?token=`` URL, so every request (and the SSE stream, which cannot send
// headers) authenticates via that cookie — the token never rides in a
// per-request URL. Strip it from the address bar. If we hold no valid cookie,
// the SSE handshake fails and ``showSetupHelp`` (below) explains what to do.
const params = new URLSearchParams(window.location.search);
if (params.has("token")) {
  params.delete("token");
  const q = params.toString();
  history.replaceState(
    null,
    "",
    window.location.pathname + (q ? "?" + q : "") + window.location.hash
  );
}

// ── 관전자 (F11) ───────────────
// 보기 링크로 연 페이지는 서버가 <body class="watching"> 로 표시한다. 조작은 style.css 가 숨긴다. 물을 수 있는 것은
// 스트림, 턴 목록, 새로 열기 전에 서버가 떠 있는지(sse.js — 토큰 없이 열려 있는 길)뿐이고 그 밖은 서버가 403 으로
// 거절한다 — 모듈마다 가리는 대신 여기 한 곳에서 내지 않는다(닿지 못한 요청과 같은 길로 끝난다).
const WATCHER_ASKS = ["api/turns", "api/health"];
export const watching = document.body.classList.contains("watching");
if (watching) {
  const ask = window.fetch;
  window.fetch = function (url, init) {
    return WATCHER_ASKS.includes(url) ? ask.call(window, url, init) : Promise.reject(new Error("watching only"));
  };
}

export function showSetupHelp() {
  document.body.innerHTML =
    '<div class="setup-message">' +
    "<h1>agent-cli web</h1>" +
    "<p>Not authenticated. Open the URL printed by " +
    "<code>agent-cli web</code> — it carries a one-time " +
    "<code>?token=</code> that installs your session cookie.</p>" +
    "</div>";
}
