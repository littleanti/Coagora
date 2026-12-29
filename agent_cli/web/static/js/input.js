// input.js — 입력: Send/Stop 가시성, 프롬프트 메타·위험 강조, POST, 입력 바인딩, worker_state 배선.
// (v10.117.0, docs/web-modules/DESIGN.md §8 — 옛 main.js 의 절 [19]·[20]·[21]·[22]·[32])

import { $chatStop, $chatStopMore, $input, $joinOff, $send, $stopMenu, el } from "./dom.js";
import { session } from "./state.js";
import { escapeHtml } from "./markdown.js";
import { es } from "./sse.js";
import {
  attachBusy,
  attachMessage,
  attachReadyPaths,
  attachRefreshSupport,
  attachRemove,
} from "./attach.js";
import { ovActiveChannel, ovSetChannel, postStop } from "./channels.js";
import { sendOnce } from "./send.js";
import {
  alsoStops,
  busyForMe,
  isStopping,
  joinTarget,
  leaveJoin,
  myTurn,
  roomIsParallel,
  stopTurn,
} from "./turns.js";
import { viewerId } from "./viewer.js";
import { ovSyncChannels } from "./runs.js";

// True when the Send button is acting as a Stop button: chat mode +
// worker busy. In that state a click POSTs /api/stop instead of
// sending, halting the in-flight turn at the next turn boundary
// (server.trigger_stop → run_loop stop_event). Enter is NOT wired to
// stop — the button is the deliberate affordance, so a stray Enter
// can't abort a run by accident.
// Whether a chat run is in flight (Stop button shown). Send is ALWAYS
// available in chat mode now — typing while busy QUEUES the message
// (injected at the next turn boundary), so Stop is a separate button.
function isBusyChat() {
  // 확인을 기다리는 동안에도 Stop 이 보인다(6d) — 그 정지가 기다리는 호출을 깨운다.
  // 병렬 방에서는 내 턴이 열려 있을 때만 — 이 단추는 내 턴의 것이다(남의 턴은 턴 목록에서).
  return busyForMe();
}

function updateSendEnabled() {
  // Send is always enabled (chat idle → starts a run; chat busy → queues).
  // Stop is a SEPARATE button shown only while a chat run is in flight.
  const busy = isBusyChat();
  const mine = roomIsParallel() ? myTurn() : null;
  const stopping = busy && (session.stopRequested || !!(mine && isStopping(mine)));
  $send.disabled = false;
  $send.textContent = "Send";
  if ($chatStop) {
    $chatStop.hidden = !busy;
    $chatStop.disabled = stopping;
    $chatStop.textContent = stopping ? "Stopping…" : "Stop";
  }
  if (roomIsParallel()) nameParallelStops(mine);
  // placeholder 는 채널(+busy) 인지형 — ovApplyChannelInput 단일 소유. 채널 줄 끝 ■ all·Stop ▾ 도
  // main 의 바쁨을 본다(v10.142.0) — 채널 동기화가 셋을 함께 다시 그린다.
  ovSyncChannels();
}

/** 병렬 방의 정지는 범위가 다르다 — 단추와 ▾ 메뉴가 그대로 말하게 한다: Stop 은 내 턴만, 방 전체는
 * "Stop everything" 하나다. */
function nameParallelStops(mine) {
  const others = mine ? alsoStops(mine) : "";
  if ($chatStop) $chatStop.title = "Stop your turn — " + (others && others + "; ") + "other people's turns keep going";
  if (!$stopMenu) return;
  const say = function (scope, name, what) {
    const item = $stopMenu.querySelector('[data-scope="' + scope + '"]');
    if (!item) return null;
    item.textContent = name;
    item.appendChild(el("small", [], what));
    return item;
  };
  const own = say("main", "Stop my turn", "Ends your turn only. Other people's turns and agents keep working.");
  if (own) own.hidden = !mine;
  say("all", "Stop everything", "Everyone's turns and all agents' current runs. Resident agents stay alive; background jobs keep running.");
}

// ── Input mode switching ───────────────────
// Provenance block (who/why/what) shown with a confirm so the user can
// tell which delegate agent is asking and about what.
// Returns null when there's nothing to show (e.g. main-agent confirm).
export function buildPromptMetaEl(data) {
  if (!data) return null;
  const agent = typeof data.agent === "string" ? data.agent : "";
  const reasoning = typeof data.reasoning === "string" ? data.reasoning : "";
  const action = typeof data.action === "string" ? data.action : "";
  // **agent 없으면 안 그린다** — CLI 가 이미 내린 판단을 옮긴 것
  // (옛 CLI 머리 블록의 판단: *"the main agent already prints its
  // thought/action inline right above the prompt, so a header would just
  // duplicate it"*). 웹에만 이 게이트가 없어서 main confirm 이 바로 위
  // 💭/⚡ 두 줄을 그대로 반복했다. 서브에이전트 confirm 의 `↳ from` 은
  // agent 가 있으므로 그대로 산다 — 거기선 출처를 달리 알 방법이 없다.
  if (!agent) return null;
  if (!reasoning && !action) return null;
  const box = el("div", ["prompt-meta"]);
  if (agent) {
    const a = el("div", ["prompt-meta-agent"]);
    a.textContent = "↳ from " + agent;
    box.appendChild(a);
  }
  if (reasoning) {
    const r = el("div", ["prompt-meta-reasoning"]);
    r.textContent = "💭 " + reasoning.split("\n")[0];
    box.appendChild(r);
  }
  if (action) {
    const ac = el("div", ["prompt-meta-action"]);
    ac.textContent = "⚡ " + action;
    box.appendChild(ac);
  }
  return box;
}

// Build the "$ <command>" HTML for a confirm dialog, wrapping each
// dangerous (start,end) char range in a <span class="danger">. Ranges are
// pre-computed server-side (single source of truth); we only paint them.
// Every segment is escaped, so a command with < > & stays inert.
export function highlightDangerHtml(command, spans) {
  const cmd = String(command);
  if (!Array.isArray(spans) || !spans.length) {
    return "$ " + escapeHtml(cmd);
  }
  let out = "$ ";
  let pos = 0;
  spans.forEach(function (sp) {
    const s = sp[0];
    const e = sp[1];
    if (typeof s !== "number" || typeof e !== "number") return;
    if (s < pos || s >= e || e > cmd.length) return; // skip bad/overlapping
    out += escapeHtml(cmd.slice(pos, s));
    out += '<span class="danger">' + escapeHtml(cmd.slice(s, e)) + "</span>";
    pos = e;
  });
  out += escapeHtml(cmd.slice(pos));
  return out;
}

// ── POST helpers ───────────────────────────
function postInput(body, signal) {
  body.conn_id = session.connId; // identifies the sender (queued-message ownership)
  body.viewer = viewerId; // the person — takes effect in a parallel room only
  return fetch(
    "api/input",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal: signal,
    }
  );
}

// ── 보내기 한 번 ─────────────────────────────
// 규칙과 함수는 `send.js`(`sendOnce`) — 입력창·트레이 답·확인·글 없는 버튼이 같이 쓴다.

// 트레이 항목 안 맨 아래의 알림 줄 하나(`.ask-failed`) — 있으면 글만 바꾼다.
export function noteOnAnswer(item, text) {
  let n = item.querySelector(":scope > .ask-failed");
  if (!n) n = el("div", ["ask-failed"]);
  n.textContent = text;
  item.appendChild(n); // 늘 맨 아래 — stall 경고가 먼저 섰어도 그 뒤
}
export function clearAnswerNote(item) {
  const n = item.querySelector(":scope > .ask-failed");
  if (n) n.remove();
}

// 입력창은 항상 chat(3b): 활성 채널로 라우팅(main → /api/input, agent →
// /api/agent/<key>/input). main 의 확인 대화 답은 글로벌 트레이가 담당.
const chatSlot = { sending: false };
function submitChatOrPrompt() {
  const text = $input.value.trim();
  const media = attachReadyPaths();
  if (!text && !media.length) return;
  if (chatSlot.sending) {
    attachMessage("Still sending the previous message");
    return;
  }
  if (attachBusy()) {
    attachMessage("Still uploading");
    return;
  }
  const target = ovActiveChannel === "main" ? joinTarget() : null; // 이 말을 받을 남의 턴 — 없으면 내 턴
  sendOnce(
    chatSlot,
    function (signal) {
      // 바로 불린다(`sendOnce` 가 시작하며) — 지금의 채널로 간다
      if (ovActiveChannel !== "main") {
        // 에이전트 채널도 이미지를 받는다 (v10.61.0): inbox 항목 → 그 런의 시작
        // user 레코드 `media`. 같은 업로드 경로, 같은 `media:[path]` 모양.
        const agentBody = { content: text, conn_id: session.connId };
        if (media.length) agentBody.media = media;
        return fetch("api/agent/" + encodeURIComponent(ovActiveChannel) + "/input", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(agentBody),
          signal: signal,
        });
      }
      const body = { kind: "chat", content: text };
      if (media.length) body.media = media;
      if (target) body.join = target.id;
      return postInput(body, signal);
    },
    function (failure, status) {
      // Join 은 말 하나의 것이다 — 보냈거나 그 턴이 이미 닫혔으면 끝난다. 그 사이 다른 턴을 골랐으면 그대로 둔다
      if (target && target === joinTarget() && (!failure || status === 409)) leaveJoin();
      if (target && status === 409) {
        attachMessage("Not sent — " + target.label + "'s turn has ended. Send again to use your own turn");
        return;
      }
      if (failure) {
        attachMessage("Not sent — " + failure);
        return;
      }
      // 보내는 사이 고쳐 쓴 글·새로 붙인 칩은 남긴다 — 보낸 것만 비운다
      if ($input.value.trim() === text) $input.value = "";
      attachRemove(media);
    }
  );
}

// 답할 물음이 이미 닫혔다는 알림 — 트레이 답의 409(다른 뷰어가 먼저 답함·묻기가 끝남), 그리고 보내는 사이
// 항목이 트레이에서 빠진 뒤의 실패. 입력창 아래 줄에 선다. 409 는 상태 코드로만 읽는다 — 웹에서 나오는
// 트레이 답의 409 는 "닫힌 물음" 뿐이고, 서버 문구(모델도 읽는 글)에 화면을 묶지 않는다.
export const ALREADY_CLOSED_NOTICE = "Not sent — already answered or closed";

// ── Input bindings ─────────────────────────
function requestStop(scope) {
  // Halt the in-flight chat turn at the next turn boundary. Fire and
  // forget — the worker's _on_interrupt path emits the observation and
  // flips back to worker_idle, which the SSE stream reflects.
  // Flip to "Stopping…" (disabled) immediately so the user gets
  // feedback and can't double-fire /api/stop.
  // ``scope`` (v10.142.0): "main"(본체) · "agents"(▾ Stop all agents — main 은 계속이라 Stopping… 없음) ·
  // "all"(▾ Stop everything).
  closeStopMenu();
  if (scope === "main" && roomIsParallel()) {
    const mine = myTurn();
    if (mine) stopTurn(mine.id); // "Stopping…" 은 그 턴의 것 — 닫힐 때 풀린다
    return;
  }
  if (scope !== "agents") {
    session.stopRequested = true;
    updateSendEnabled();
  }
  // 닿지 못했으면 "Stopping…" 을 푼다 — 다시 누를 수 있게 (v10.155.0; 종전엔 그 런이 끝날 때까지 잠겼다)
  postStop(scope, function () {
    if (scope === "agents") return;
    session.stopRequested = false;
    updateSendEnabled();
  });
}

function closeStopMenu() {
  if (!$stopMenu) return;
  $stopMenu.hidden = true;
  if ($chatStopMore) $chatStopMore.setAttribute("aria-expanded", "false");
}

if ($chatStop) {
  $chatStop.addEventListener("click", function () {
    if (!$chatStop.disabled) requestStop("main");
  });
}
if ($chatStopMore && $stopMenu) {
  $chatStopMore.addEventListener("click", function (e) {
    e.stopPropagation();
    var open = $stopMenu.hidden;
    $stopMenu.hidden = !open;
    $chatStopMore.setAttribute("aria-expanded", open ? "true" : "false");
  });
  $stopMenu.addEventListener("click", function (e) {
    var item = e.target.closest ? e.target.closest("[data-scope]") : null;
    if (item) requestStop(item.getAttribute("data-scope"));
  });
  document.addEventListener("click", function (e) {
    if (!$stopMenu.hidden && !$stopMenu.contains(e.target) && e.target !== $chatStopMore) {
      closeStopMenu();
    }
  });
}

$send.addEventListener("click", function () {
  if ($send.disabled) return;
  // 입력창은 항상 chat(idle→런 시작·busy→큐). main ask 답변은 트레이가 담당.
  submitChatOrPrompt();
});
// 페이지가 스스로 새로 열린다(sse.js) — 쓰던 글을 받을 창과 함께 새 페이지로 건넨다. 닫히기까지 더 친 글·보낸 글도(pagehide).
const DRAFT_KEY = "agentcli_draft";
function keepDraft() {
  try {
    sessionStorage.setItem(DRAFT_KEY, JSON.stringify({ text: $input.value, channel: ovActiveChannel }));
  } catch (e) {
    // 막힌 저장소 — 글을 건넬 곳이 없다
  }
}
document.addEventListener("agentcli:reopen", function () {
  keepDraft();
  window.addEventListener("pagehide", keepDraft);
});
function takeDraft() {
  try {
    const kept = sessionStorage.getItem(DRAFT_KEY);
    sessionStorage.removeItem(DRAFT_KEY);
    return JSON.parse(kept);
  } catch (e) {
    return null; // 막힌 저장소 — 건네받은 글이 없는 것과 같다
  }
}
const draft = takeDraft();
if (draft && draft.text) {
  // 이 페이지에 먼저 친 글은 그 뒤에 잇는다
  if (!$input.value.startsWith(draft.text)) $input.value = draft.text + $input.value;
  $input.focus();
  // 에이전트에게 쓰던 글이면 첫 스냅샷이 끝나는 대로 그 창에서 — 그 에이전트가 이제 없으면 main 이다(`ovSyncChannels`)
  let channel = draft.channel;
  es.addEventListener("snapshot_end", function () {
    if (channel !== "main") ovSetChannel(channel);
    channel = "main";
  });
}
$input.addEventListener("keydown", function (e) {
  // ``e.isComposing`` / ``keyCode === 229`` guard the IME commit
  // step: when typing Korean / Japanese / Chinese, the Enter that
  // finalises the in-flight syllable arrives as a keydown with
  // ``isComposing: true``. Submitting on that Enter races the IME
  // commit — the typed-but-not-yet-committed character lands in
  // the textarea after we already sent the (incomplete) value,
  // leaving an orphan glyph + newline behind. Only treat Enter as
  // submit when no composition is active.
  if (
    e.key === "Enter" &&
    !e.shiftKey &&
    !e.isComposing &&
    e.keyCode !== 229
  ) {
    e.preventDefault();
    if ($send.disabled) return;
    submitChatOrPrompt(); // chat (queues if busy). Stop 은 별도 버튼.
  }
});

if ($joinOff) {
  $joinOff.addEventListener("click", function () {
    leaveJoin();
    $input.focus();
  });
}
document.addEventListener("agentcli:join", function () {
  ovSetChannel("main"); // 턴은 main 의 것이다 — 에이전트 창에서 눌러도 말은 main 창에서 보낸다
  $input.focus();
});
document.addEventListener("agentcli:turns", updateSendEnabled); // 내 턴이 열렸다·닫혔다·멈추는 중이다
// Turns ever opened, as of the last worker_state (parallel turns — it only
// goes up; 0 when the event carries no counts).
let openedTurns = 0;
es.addEventListener("worker_state", function (e) {
  // Server-side flip: worker_busy fires right after popping a
  // user message, worker_idle right before the next dequeue
  // wait. Refresh / reconnect lands here too — the server
  // prepends the latest worker_state to the snapshot replay so
  // a freshly-connected client sees the correct send-button
  // state on the very first event, without having to wait for
  // the worker to actually transition.
  const d = JSON.parse(e.data);
  session.workerBusy = !!d.busy;
  session.refusesWhenBusy = !!d.refuses;
  // A real transition ends a pending stop: idle = the turns we were
  // stopping have finished; a turn opened since = a fresh turn (Stop applies
  // to it anew) — also when the open count stays 1 → 1 because a stopped turn
  // closed just before it. Parallel turns also send count-only updates while
  // busy — a person queued, a stopped turn closed — those keep it, so
  // "Stopping…" does not flip back to "Stop". Serial events carry no counts
  // and end it on every event, as before.
  if (!("opened_turns" in d) || !session.workerBusy || d.opened_turns > openedTurns) {
    session.stopRequested = false;
  }
  openedTurns = d.opened_turns || 0;
  updateSendEnabled();
  // 런이 끝났다 — 첫 이미지 런이 모델의 vision 여부를 정했을 수 있다 (v10.60.0).
  if (!session.workerBusy) attachRefreshSupport();
});
