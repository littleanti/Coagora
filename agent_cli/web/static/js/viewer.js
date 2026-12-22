// viewer.js — 이 브라우저의 사람 id(viewer)와 localStorage 의 안전한 읽기·쓰기. 순환 밖 잎 — import 없음.
//
// 사람의 정체는 접속이 아니라 브라우저다: 처음 한 번 만들어 localStorage 에 별명과 나란히 두고, 스트림(sse.js)과
// 입력(input.js)에 늘 싣는다 — 새로고침해도, 탭이 둘이어도 같은 사람이다. 병렬 방에서만 효력이 있고 직렬 방은
// 서버가 버린다(`WebServer.viewer_in_effect`).
//
// - `crypto.getRandomValues` 를 쓴다: `randomUUID` 는 보안 컨텍스트 전용이라 LAN 의 평문 http 에 없다.
// - 저장된 값은 여기서 만든 모양일 때만 쓴다. 그 모양은 서버 규칙(`main_input.person_id_refusal`)의 부분집합이라
//   손으로 고친 값·예약된 이름을 보내 400 으로 스트림이 막히는 일이 없다 — 어긋나면 새로 만들어 덮는다.
// - localStorage 가 막혔으면 이 페이지 동안만 사는 id 다.
const VIEWER_KEY = "agentcli_viewer";
const VIEWER_SHAPE = /^v[0-9a-f]{32}$/;

export function storedItem(key) {
  try {
    return localStorage.getItem(key) || "";
  } catch (e) {
    return ""; // 막힌 저장소 — 없는 것과 같다
  }
}
export function storeItem(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (e) {
    // 막힌 저장소 — 이 페이지 동안만 기억한다
  }
}

function newViewerId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return "v" + Array.from(bytes, function (b) { return b.toString(16).padStart(2, "0"); }).join("");
}
function loadViewerId() {
  const saved = storedItem(VIEWER_KEY);
  if (VIEWER_SHAPE.test(saved)) return saved;
  const id = newViewerId();
  storeItem(VIEWER_KEY, id);
  return id;
}
export const viewerId = loadViewerId();
