// turns.js — 병렬 방의 턴 화면: 활성 턴 칩 · 턴 목록(누가 돌고 누가 기다리나, 턴 하나의 정지) · 턴 카드 발치의
// ⏳/🔁 띠 · 사람마다의 레인 색. 순환 밖 잎이다 — 카드는 timeline.js 가 만들고, 발치를 여기서 받아 붙인다.
//
// 병렬 방인가는 `worker_state` 가 말한다(턴의 수 `active_turns` 를 실으면 병렬 — 첫 스냅샷부터 있다). 직렬 방에서는
// 아무것도 그리지도 부르지도 않는다.
//
// 목록의 출처는 `GET api/turns` 하나다(열린 턴의 주인, 기다리는 사람). 턴이 열리고 닫힐 때·턴의 수가 바뀔 때·이름이
// 바뀔 때·(다시) 붙었을 때 새로 가져온다 — 한 번에 하나, 그 사이 또 바뀌면 끝난 뒤 한 번 더: 늦은 옛 답이 새 답을
// 덮지 않는다.
//
// 누구나 아무 턴을 멈춘다 — 목록의 줄과 카드의 머리마다 Stop 이 있고, 누른 사람의 이름은 멈추는 동안 목록에(`stopped_by`), 멈춘 뒤엔 그 턴의
// 카드에(`scope_end` — timeline.js) 남는다. 입력창 옆 Stop 은 내 턴(주인 = 이 브라우저의 viewer id)만이다: 화면의
// 상태가 바뀌면 `agentcli:turns` 를 document 로 보내고, input.js 가 내 턴을 보고 그 단추를 세운다.

import { el } from "./dom.js";
import { session } from "./state.js";
import { viewerId } from "./viewer.js";
import { es } from "./sse.js";
import { attachMessage } from "./attach.js";
import { sendOnce } from "./send.js";
import { waitingFor } from "./ledger.js";
import { stuckText } from "./stuck.js";

const SYSTEM = "system"; // 주인이 없는 턴(방의 우편이 연 것) — 사람이 아니다
const LANES = 6; // 레인 색의 수 (style.css 의 `--lane-N`)

const $chip = document.getElementById("turn-chip");
const $list = document.getElementById("turn-list");

let counts = null; // {active, pending} — 직렬 방이면 null
let listed = { turns: [], waiting: [] }; // `GET api/turns` 의 마지막 답
const pressed = {}; // 턴 id → true: 여기서 정지를 눌렀고 아직 닫히지 않았다 — 서버의 `stopped_by` 가 오기 전에도 멈추는 중
const feet = {}; // 턴 id → {el, stop, wait, stuck} — 그 턴 카드의 발치, 머리의 Stop, 발치에 그릴 두 띠의 마지막 값

// ── 레인 ──
// 사람마다 색 하나 — 서버가 준 그 사람의 번호 `lane` 으로 가른다(이름은 바뀌고 겹친다). 번호가 없으면(시스템 턴) 색도 없다.
export function laneColor(lane) {
  return lane === undefined ? "" : String(lane % LANES);
}

// ── 내 턴 ──
export function roomIsParallel() {
  return counts !== null;
}
/** 이 브라우저의 사람의 열린 턴 — 한 사람에 하나. 없으면 null. */
export function myTurn() {
  return listed.turns.find(function (t) { return t.owner === viewerId; }) || null;
}
/** main 이 지금 **나에게** 바쁜가 — 직렬 방이면 런이 도는 동안, 병렬 방이면 내 턴이 열려 있는 동안. */
export function busyForMe() {
  return roomIsParallel() ? myTurn() !== null : session.workerBusy;
}
/** 그 턴이 멈추는 중인가 — 여기서 눌렀거나 누가 눌렀다. */
export function isStopping(turn) {
  return !!pressed[turn.id] || !!turn.stopped_by;
}
/** 화면에서 그 턴을 부르는 말 — "your turn t-3" · "the system turn t-4" · "ann's turn t-5". */
function nameOf(turn) {
  if (turn.owner === viewerId) return "your turn " + turn.id;
  return (turn.owner === SYSTEM ? "the system turn " : turn.label + "'s turn ") + turn.id;
}

/** 열린 턴 하나를 멈춘다. 상한 없이 기다린다 — 늦게라도 닿으면 멈춘다. 이미 닫힌 턴(404)은 실패가 아니다. */
export function stopTurn(id) {
  if (pressed[id]) return;
  pressed[id] = true;
  draw();
  sendOnce(
    { sending: false },
    function (signal) {
      return fetch("api/turn/" + encodeURIComponent(id) + "/stop", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ conn_id: session.connId, viewer: viewerId }),
        signal: signal,
      });
    },
    function (failure, status) {
      if (!failure || status === 404) return;
      delete pressed[id];
      attachMessage("Not stopped — " + failure);
      draw();
    },
    { limit: false }
  );
}

function stopButton(id) {
  const b = el("button", ["btn-danger", "turn-stop"]);
  b.type = "button";
  b.addEventListener("click", function (e) {
    e.stopPropagation(); // 카드 머리의 것이 카드를 접지 않는다 (⧉ 와 같다)
    stopTurn(id);
  });
  return b;
}
function labelStop(b, turn) {
  const wait = isStopping(turn);
  b.textContent = wait ? "Stopping…" : "Stop";
  b.disabled = wait;
  b.title = (wait ? "Stopping " : "Stop ") + nameOf(turn);
  b.setAttribute("aria-label", b.title);
}

// ── 턴 카드의 발치와 Stop ──
function footOf(id) {
  if (!feet[id]) {
    const node = el("div", ["turn-foot"]);
    const stop = stopButton(id);
    node.hidden = stop.hidden = true;
    feet[id] = { el: node, stop: stop, wait: null, stuck: null };
  }
  return feet[id];
}
/** 그 턴 카드의 발치 — timeline.js 가 카드 맨 끝에 붙인다(카드를 접어도 보인다). */
export function turnFoot(id) {
  return footOf(id).el;
}
/** 그 턴의 Stop — timeline.js 가 카드 머리에 붙인다. 열린 턴의 목록에 있는 동안만 보인다. */
export function turnStop(id) {
  return footOf(id).stop;
}
function drawFoot(id) {
  const f = feet[id];
  const turn = listed.turns.find(function (t) { return t.id === id; });
  f.el.innerHTML = "";
  f.el.hidden = !f.wait && !f.stuck;
  f.stop.hidden = !turn;
  if (turn) labelStop(f.stop, turn);
  if (f.wait) {
    // "type to steer it" 은 그 턴의 사람에게만 참이다 — 남의 말은 자기 턴을 연다
    const steer = turn && turn.owner === viewerId ? " — type to steer it or give new work" : "";
    f.el.appendChild(el("div", ["turn-wait"], "⏳ main is waiting for " + waitingFor(f.wait) + steer));
  }
  if (f.stuck) {
    const band = el("div", ["turn-stuck"]);
    band.appendChild(el("span", ["stuck-msg"], stuckText(f.stuck.turns)));
    if (f.stuck.asking) band.appendChild(el("span", ["stuck-asking"], "The run is paused — answer below."));
    f.el.appendChild(band);
  }
}

// ── 목록과 칩 ──
function row(id, person, note) {
  const r = el("div", ["turn-row"]);
  r.setAttribute("role", "listitem");
  r.dataset.lane = laneColor(person.lane);
  if (id) r.dataset.turn = id;
  r.appendChild(el("span", ["turn-id"], id || "…"));
  const name = el("span", ["turn-who"]);
  name.append(person.owner === SYSTEM ? "⚙ system" : el("bdi", [], person.label));
  if (person.owner === viewerId) name.append(" (you)");
  name.title = name.textContent;
  r.appendChild(name);
  const n = el("span", ["turn-note"]);
  if (person.stopped_by) n.append(el("bdi", [], person.stopped_by), " pressed Stop", note && " · ");
  n.append(note);
  n.title = n.textContent;
  r.appendChild(n);
  return r;
}
function noteOf(turn) {
  const f = feet[turn.id];
  const parts = [];
  if (turn.opened_by === "mail") parts.push("opened by mail");
  if (f && f.wait) parts.push("⏳ waiting for " + waitingFor(f.wait));
  if (f && f.stuck) parts.push("🔁 " + (f.stuck.asking ? "paused — answer above" : "no new results"));
  return parts.join(" · ");
}
function drawList() {
  const act = document.activeElement;
  const focused = act && $list.contains(act) ? act.parentNode.dataset.turn : null;
  $list.innerHTML = "";
  $list.hidden = listed.turns.length + listed.waiting.length === 0;
  listed.turns.forEach(function (t) {
    const r = row(t.id, t, noteOf(t));
    const stop = r.appendChild(stopButton(t.id));
    labelStop(stop, t);
    $list.appendChild(r);
    if (t.id === focused) stop.focus(); // 다시 그려도 키보드 초점을 잃지 않는다
  });
  listed.waiting.forEach(function (w) {
    $list.appendChild(row("", w, "waiting for a free turn"));
  });
}
function drawChip() {
  $chip.hidden = !counts || counts.active + counts.pending === 0;
  if ($chip.hidden) return;
  const open = counts.active + (counts.active === 1 ? " turn" : " turns");
  $chip.textContent = "▶ " + open + (counts.pending ? " · " + counts.pending + " waiting" : "");
  $chip.title = "Open turns: " + counts.active + " · waiting for a free turn: " + counts.pending;
}
function draw() {
  drawChip();
  drawList();
  Object.keys(feet).forEach(drawFoot);
  document.dispatchEvent(new CustomEvent("agentcli:turns"));
}

let fetching = false;
let again = false;
function refresh() {
  if (!roomIsParallel()) return;
  if (fetching) {
    again = true;
    return;
  }
  fetching = true;
  again = false;
  fetch("api/turns")
    .then(function (r) { return r.ok ? r.json() : listed; })
    .catch(function () { return listed; }) // 닿지 못했다 — 다음 이벤트·재접속이 다시 가져온다
    .then(function (view) {
      fetching = false;
      listed = view;
      draw();
      if (again) refresh();
    });
}

// ── 이벤트 ──
es.addEventListener("worker_state", function (e) {
  const d = JSON.parse(e.data);
  if (!("active_turns" in d)) return;
  counts = { active: d.active_turns, pending: d.pending_turns };
  drawChip();
  refresh();
});
es.addEventListener("viewers", refresh); // 이름이 바뀌었을 수 있다
es.addEventListener("snapshot_end", refresh);
es.addEventListener("turn_stopping", refresh); // 누가 정지를 눌렀다
es.addEventListener("scope_start", function (e) {
  if (JSON.parse(e.data).kind === "turn") refresh();
});
es.addEventListener("scope_end", function (e) {
  const d = JSON.parse(e.data);
  if (d.kind !== "turn") return;
  if (feet[d.task_id]) {
    feet[d.task_id].el.remove();
    feet[d.task_id].stop.remove();
  }
  delete feet[d.task_id];
  delete pressed[d.task_id];
  refresh();
});
// 다시 붙었다 — 그 사이 걷힌 띠는 스냅샷에 없다. 비우고, 뒤이은 스냅샷이 지금 선 것을 다시 세운다.
es.addEventListener("identity", function () {
  Object.keys(feet).forEach(function (id) {
    feet[id].wait = feet[id].stuck = null;
    drawFoot(id);
  });
});
// 턴의 띠 — `turn_id` 를 실은 것만(없는 것은 방의 띠: ledger.js·stuck.js). 턴이 닫힌 뒤에 오는 거두기는 발치가 이미
// 없다.
function setBand(turnId, which, value) {
  if (!turnId || (!value && !feet[turnId])) return;
  footOf(turnId)[which] = value;
  draw();
}
es.addEventListener("waiting_in_place", function (e) {
  const d = JSON.parse(e.data);
  setBand(d.turn_id, "wait", d.waiting ? d : null);
});
es.addEventListener("stuck", function (e) {
  const d = JSON.parse(e.data);
  setBand(d.turn_id, "stuck", d.turns ? d : null);
});
