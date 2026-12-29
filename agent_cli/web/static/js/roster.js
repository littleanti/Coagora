// roster.js — identity·뷰어 로스터 + 별명 + 대기열(전달 상태).
// (v10.117.0, docs/web-modules/DESIGN.md §8 — 옛 main.js 의 절 [33]·[34]·[35])

import { el } from "./dom.js";
import { session } from "./state.js";
import { attachMessage } from "./attach.js";
import { sendOnce } from "./send.js";
import { revealAtBottom } from "./scroll.js";
import { es } from "./sse.js";
import { storedItem, storeItem } from "./viewer.js";
import { roomIsParallel } from "./turns.js";
import { miniThumbs } from "./thumbs.js";

// ── Identity + viewer roster ───────
// Every connection is equal (all may send input / queue). conn_id is needed
// only to mark "(you)" in the roster and to own queued messages.
es.addEventListener("snapshot_end", function () {
  revealAtBottom();
  qMissed = null;
});
es.addEventListener("identity", function (e) {
  const d = JSON.parse(e.data);
  // 직렬 방은 접속마다 이름을 새로 준다 — 끊겼다 붙은 사람은 쓰던 이름을 되찾는다. 병렬 방은 서버가 돌려준다.
  if (session.connId && !roomIsParallel()) {
    nameBefore = nameChosen || nameBefore || myNickname; // 되찾기 전에 다시 끊겼으면 그 이름 그대로
  }
  if (d.resumed) qMissed = qMissed || [];
  session.connId = d.conn_id;
  myConns.add(d.conn_id);
  // 상주 에이전트 대화 창 IIFE(별도 클로저)가 닉네임 attribution 에 쓰도록 노출.
  window.AGENTCLI_CONN_ID = session.connId;
});

const $viewers = document.getElementById("viewers");
const $renameBtn = document.getElementById("rename-btn");
es.addEventListener("viewers", function (e) {
  if (!$viewers) return;
  const d = JSON.parse(e.data);
  $viewers.textContent = "👁 " + d.count;
  // 보기만 하는 사람들은 이름이 없다 — 이름들 뒤에 몇 명인지만 선다.
  const named = (d.viewers || []).filter(function (v) { return !v.readonly; });
  named.forEach(function (v, i) {
    $viewers.append(i ? ", " : " · ", el("bdi", [], v.name), v.id === session.connId ? " (you)" : "");
  });
  const watchers = (d.viewers || []).length - named.length;
  if (watchers) $viewers.append(" · " + watchers + " watching");
  $viewers.title = $viewers.textContent.split(" · ").slice(1).join(" · ");
  // ✎ rename: visible once we know who we are and we're in the roster.
  const me = (d.viewers || []).find(function (v) {
    return v.id === session.connId;
  });
  // 2인 이상일 때만 말풍선에 보낸 사람 이름을 보인다(위 renderUserMessage).
  document.body.classList.toggle("multi-viewer", (d.count || 0) > 1);
  if (me) {
    // 이름은 사람의 것이라 이 브라우저의 다른 탭이 바꾸기도 한다(병렬 방 — 서버가 사람의 접속 모두에 단다).
    // 열려 있는 이름 줄이 옛 이름을 채워 둔 채면 새 이름으로: 그대로 눌러도 되돌리지 않게.
    if ($nbInput && $nbInput.value === myNickname) $nbInput.value = me.name;
    myNickname = me.name; // latest name for rename prefill
    // 고른 이름은 그대로 다시 단다. 뽑아 준 이름은 그 사이 남의 것이 되었으면 놓는다 — 묻는 사이에 그렇게 되면 서버가 락 안에서 가린다.
    const taken = !nameChosen && d.viewers.some(function (v) {
      return v.name === nameBefore && !myConns.has(v.id);
    });
    if (taken || nameBefore === me.name) nameBefore = "";
    if (nameBefore && askedBackAs !== session.connId) {
      askedBackAs = session.connId; // 접속마다 한 번
      const back = d.viewers.filter(function (v) { return myConns.has(v.id); });
      postNickname(nameBefore, nameChosen ? {} : { back_from: back.map(function (v) { return v.id; }) });
    }
  }
  if ($renameBtn) $renameBtn.hidden = !me;
  maybeNamePrompt(d.viewers || []);
});

// ── Nickname (input on first connect; fun default pre-filled) ───────
// Once per page load: if a name was saved before, re-apply it silently;
// otherwise show a bar pre-filled with the assigned fun default so the
// user can edit/confirm (or ✕ to keep the default).
const NICK_KEY = "agentcli_nickname";
const $nameBar = document.getElementById("name-bar");
const $nbInput = document.getElementById("nb-input");
const $nbSet = document.getElementById("nb-set");
const $nbSkip = document.getElementById("nb-skip");
let namePrompted = false;
let myNickname = ""; // latest roster name, for prefill on rename
let nameChosen = ""; // 사람이 고른 이름 — 없으면 서버가 뽑아 준 이름을 쓰는 중이다
let nameBefore = ""; // 끊기기 전의 이름 — 되찾거나 남의 것이 될 때까지
let askedBackAs = ""; // 그 이름을 되찾아 달라고 한 접속
// 이 페이지의 접속 id 들 — 지금 것과 끊긴 것. 옛 접속은 서버가 끊긴 줄 모르는 동안 명단에 남고, 거기서 보낸 말은 그 id 로
// 줄을 선다: 그 말의 취소는 그 id 로 한다(서버는 말에 적힌 id 만 견준다). 새로 연 페이지는 모른다.
const myConns = new Set();

function postNickname(name, extra) {
  fetch("api/nickname", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(Object.assign({ conn_id: session.connId, name: name }, extra)),
  }).catch(function () {});
}
function chooseNickname(name) {
  nameChosen = name;
  nameBefore = "";
  postNickname(name);
}

// Show the name-bar pre-filled with `current`, focused. Shared by the
// first-connect prompt and the ✎ rename entry point.
function openNameBar(current) {
  if (!$nameBar) return;
  $nbInput.value = current || "";
  $nameBar.hidden = false;
  $nbInput.focus();
  $nbInput.select();
}

function maybeNamePrompt(viewers) {
  if (namePrompted || !session.connId || !$nameBar) return;
  namePrompted = true;
  const saved = storedItem(NICK_KEY).trim();
  if (saved) {
    chooseNickname(saved); // remembered from a previous session
    return;
  }
  const me = viewers.find(function (v) {
    return v.id === session.connId;
  });
  openNameBar(me ? me.name : ""); // pre-fill the fun default
}

function applyNickname() {
  const name = $nbInput.value.trim();
  if (name) {
    chooseNickname(name);
    storeItem(NICK_KEY, name);
  }
  $nameBar.hidden = true;
}
if ($nbSet) $nbSet.addEventListener("click", applyNickname);
if ($nbSkip) {
  $nbSkip.addEventListener("click", function () {
    $nameBar.hidden = true;
  });
}
if ($nbInput) {
  $nbInput.addEventListener("keydown", function (e) {
    if (e.key === "Enter") {
      e.preventDefault();
      applyNickname();
    }
  });
}
if ($renameBtn) {
  $renameBtn.addEventListener("click", function () {
    if (!session.connId) return; // identity not yet known
    openNameBar(myNickname); // prefill with current nickname
  });
}

// ── Pending message queue (live) + 전달 상태 ───────
// Messages queued while the worker is busy; injected one-per-turn-boundary.
// Each viewer can cancel their OWN still-pending items.
//
// 조용히 사라지는 대신 "전달됨" 을 보여준다(단계 3): 큐를 떠난 항목은
// ⏳ → ✓ 주입됨(내 것=✓ 내 요청 반영됨) 또는 ✕ 취소됨 영수증으로 잠깐 남았다
// 사라진다. 주입/취소 판정은 기존 이벤트로 추론(로직 불변): 큐에서 빠진 항목의
// 텍스트가 곧 user_message 로 재방출되면 주입(그리고 개요의 다음 응답 블록
// 요청으로 자동 승격), ~1.4s 내 매칭이 없으면 취소. 내가 ✕ 누른 건 즉시 취소.
const $queueList = document.getElementById("queue-list");
let qPrevById = {}; // 직전 pending: id → item
const qLeaving = {}; // id → {item, state:'wait'|'injected'|'cancelled', _timer}
// 내 ✕ 의 결과 (v10.155.0) — "취소됨" 은 서버가 뺐다고 답한 뒤에만 그린다. 종전엔 누르는 즉시 확정해, 그 사이 워커가
// 꺼내 처리한 말도 "Cancelled" 로 보였다(서버는 ``cancelled: false``). id → "asked"(답을 기다림) | "cancelled".
const qMyCancel = {};
let qPending = [];
// 다시 붙어 놓친 것을 받는 동안의 말들, 그 밖에는 null. 그때는 말풍선이 대기열보다 먼저 온다(대기열은 스냅샷의 뒤에
// 선다) — 그대로 두면 이미 들어간 말이 "취소됨" 으로 보인다.
let qMissed = null;
// main 앞 미배달 메일도 같은 대기열에 선다 (v10.51.0, `mail: true`) — 사용자
// 요청이 바쁠 때 서는 그 자리, 같은 ⏳ → ✓ 주입됨. 다른 점 둘: 아무도 취소할
// 수 없고, **유예 뒤에야** 그린다 — main 이 놀면 1초 안에 깨우기 런이 흡수해
// 종전처럼 떴다 사라지는 줄(사용자 지적)이 되기 때문.
// 큐에서 빠진 메일은 곧 주입된 것이다(메일박스 drain = 관찰 주입).
const Q_MAIL_GRACE_MS = 1500;
// 유예는 단조 시계(`performance.now`)로 잰다 — 벽시계(`Date.now`)는 시각 맞추기로 뒤로 갈 수 있고, 유예 중에 뒤로
// 가면 유예 끝의 다시 그리기가 아직 유예라 보고 지나가 다음 queue 이벤트까지 메일 줄이 서지 않는다.
const qMailSince = {}; // id → 처음 본 시각 (유예 판정, 단조)
function qVisible(it) {
  return !it.mail || performance.now() - qMailSince[it.id] >= Q_MAIL_GRACE_MS;
}

function qScheduleRemove(id) {
  setTimeout(function () {
    delete qLeaving[id];
    delete qMyCancel[id];
    qRender();
  }, 1800);
}
function qRender() {
  if (!$queueList) return;
  const leaving = Object.keys(qLeaving);
  $queueList.innerHTML = "";
  const shown = qPending.filter(qVisible);
  $queueList.hidden = shown.length + leaving.length === 0;
  shown.forEach(function (it) {
    const row = el("div", ["queue-item"]);
    // id 칩 (v10.119.0) — 디큐되면 같은 id 로 📋 띠에 오른다. 두 띠를 잇는다.
    if (it.id) row.appendChild(el("span", ["oi-id"], it.id));
    const txt = el("span", ["queue-text"]);
    txt.append("⏳ [", el("bdi", [], it.nickname), "] " + it.text);
    row.appendChild(txt);
    if (it.joins) {
      const into = el("span", ["queue-joins"], "joins " + it.joins); // 턴 목록의 그 턴
      into.title = "Goes into turn " + it.joins + " at its next step";
      row.appendChild(into);
    }
    if (Array.isArray(it.media) && it.media.length) row.appendChild(miniThumbs(it.media));
    if (!it.mail && myConns.has(it.conn_id)) {
      const x = el("button", ["queue-cancel"]);
      x.type = "button";
      x.textContent = "✕";
      x.title = "Cancel this queued message";
      x.disabled = !!qMyCancel[it.id]; // 답을 기다리는 동안 다시 누르지 않는다
      x.addEventListener("click", function () {
        qAskCancel(it);
        x.disabled = true;
      });
      row.appendChild(x);
    }
    $queueList.appendChild(row);
  });
  leaving.forEach(function (id) {
    const lv = qLeaving[id];
    const cancelled = lv.state === "cancelled";
    const asking = lv.state === "asked"; // 대기열을 떠났는데 내 ✕ 의 답이 아직 — 판정 전
    const mine = myConns.has(lv.item.conn_id);
    const row = el("div", ["queue-item", cancelled ? "q-cancelled" : "q-injected"]);
    if (lv.item.id) row.appendChild(el("span", ["oi-id"], lv.item.id));
    const txt = el("span", ["queue-text"]);
    txt.append(
      (cancelled ? "✕" : asking ? "…" : "✓") + " [", el("bdi", [], lv.item.nickname), "] " + lv.item.text
    );
    row.appendChild(txt);
    if (Array.isArray(lv.item.media) && lv.item.media.length) row.appendChild(miniThumbs(lv.item.media));
    const st = el("span", ["queue-state"]);
    st.textContent = cancelled
      ? "Cancelled"
      : asking
        ? "Cancelling…"
        : mine && !lv.item.mail
        ? "✓ My request applied"
        : "Injected · applies to the next answer";
    row.appendChild(st);
    $queueList.appendChild(row);
  });
}
export function qOnUserMsg(d) {
  // 큐를 떠나 대기 중인 항목이 user_message 로 재방출 → 주입 확정. 내 ✕ 의 답을 기다리는 줄이면 본 것만 적어
  // 둔다 — 답이 "못 뺐다" 면 그때 주입됨으로(`qCancelAnswered`).
  const c = d.content || "";
  if (qMissed) qMissed.push(d);
  Object.keys(qLeaving).forEach(function (id) {
    const lv = qLeaving[id];
    if (!(c === lv.item.text || c.indexOf(lv.item.text) >= 0 || lv.item.text.indexOf(c) >= 0)) return;
    if (lv.state === "asked") {
      lv.seen = true;
      return;
    }
    if (lv.state === "wait") {
      if (lv._timer) clearTimeout(lv._timer);
      lv.state = "injected";
      qRender();
      qScheduleRemove(id);
    }
  });
}

// 내 ✕ — 서버에 빼 달라고 묻는다(상한 없음: 늦게라도 닿으면 적용). 답을 본 뒤에 영수증을 정한다.
function qAskCancel(item) {
  const id = item.id;
  if (qMyCancel[id]) return;
  qMyCancel[id] = "asked";
  sendOnce(
    { sending: false },
    function (signal) {
      return fetch("api/queue/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ conn_id: item.conn_id, id: id }),
        signal: signal,
      });
    },
    function (failure, status, r) {
      if (failure) return qCancelAnswered(id, false, "Not cancelled — " + failure);
      r.json().then(
        function (d) {
          qCancelAnswered(id, !!(d && d.cancelled), "Not cancelled — it was already sent");
        },
        function () {
          qCancelAnswered(id, false, "Not cancelled — HTTP " + status);
        }
      );
    },
    { limit: false }
  );
}

// ✕ 의 답 — 뺐으면 취소 영수증(이미 대기열을 떠났으면 지금, 아니면 떠날 때). 못 뺐으면 입력창 아래에 사유를 알리고
// 그 말은 평소 길로(대기열에 있으면 ✕ 를 다시 누를 수 있고, 떠났으면 말풍선이 오는 대로 "주입됨").
function qCancelAnswered(id, cancelled, notice) {
  const lv = qLeaving[id];
  if (cancelled) {
    qMyCancel[id] = "cancelled";
    if (lv && lv.state === "asked") {
      lv.state = "cancelled";
      qRender();
      qScheduleRemove(id);
    }
    return;
  }
  delete qMyCancel[id];
  attachMessage(notice);
  if (lv && lv.state === "asked") {
    if (lv.seen) {
      lv.state = "injected";
      qScheduleRemove(id);
    } else {
      qAwaitInjection(id, lv.item);
    }
  }
  qRender();
}

// 대기열을 떠난 남의 말·판정 전의 말 — 곧 말풍선(user_message)이 오면 주입됨, 오지 않으면 다른 뷰어가 취소한 것.
function qAwaitInjection(id, item) {
  qLeaving[id] = { item: item, state: "wait" };
  qLeaving[id]._timer = setTimeout(function () {
    if (qLeaving[id] && qLeaving[id].state === "wait") {
      qLeaving[id].state = "cancelled";
      qRender();
      qScheduleRemove(id);
    }
  }, 1400);
}
es.addEventListener("queue", function (e) {
  if (!$queueList) return;
  const pending = JSON.parse(e.data).pending || [];
  const newIds = {};
  pending.forEach(function (it) {
    newIds[it.id] = true;
  });
  // pending 에서 빠진 항목 → 영수증(즉시 취소 or 판정 대기)
  Object.keys(qPrevById).forEach(function (id) {
    if (newIds[id] || qLeaving[id]) return;
    const item = qPrevById[id];
    if (item.mail) {
      // 메일: 빠짐 = 주입. 유예 안에 빠졌으면(main 이 놀았다) 영수증도 없다 —
      // 타임라인의 관찰 줄이 전부다.
      const wasShown = qVisible(item);
      delete qMailSince[id];
      if (!wasShown) return;
      qLeaving[id] = { item: item, state: "injected" };
      qScheduleRemove(id);
      return;
    }
    if (qMyCancel[id] === "cancelled") {
      qLeaving[id] = { item: item, state: "cancelled" };
      qScheduleRemove(id);
    } else if (qMyCancel[id] === "asked") {
      qLeaving[id] = { item: item, state: "asked" }; // 답을 기다린다 — `qCancelAnswered` 가 정한다
    } else {
      qAwaitInjection(id, item);
    }
  });
  const missed = qMissed || [];
  qMissed = null;
  missed.forEach(qOnUserMsg);
  qPending = pending;
  qPrevById = {};
  let graceTimer = false;
  pending.forEach(function (it) {
    qPrevById[it.id] = it;
    if (it.mail && qMailSince[it.id] === undefined) {
      qMailSince[it.id] = performance.now();
      graceTimer = true;
    }
  });
  // 유예가 끝나도 아직 서 있으면 그때 그린다(새 queue 이벤트가 없어도).
  if (graceTimer) setTimeout(qRender, Q_MAIL_GRACE_MS + 20);
  qRender();
});
