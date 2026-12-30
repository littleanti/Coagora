// ── 🤖 팝업의 "Add an OpenAI-compatible model" (+pt.37) ─────────────────────
// 주소·키·모델을 서버에 보내(POST api/models) 이 방에만 더하고 그 모델로 바꾼다. 바뀐 것은 다른 뷰어와 같이 노브
// 이벤트(SSE `knob`)로 온다. 서버가 모델 이름을 고르라고 하면(409 ``{detail, models}``) 그 이름들을 datalist 에 채운다.
// 확인은 수십 초 걸릴 수 있다 — 그동안 단추가 "Checking...". 키 칸은 더한 뒤 비운다.
function el(tag, attrs, text) {
  const n = document.createElement(tag);
  Object.keys(attrs).forEach((k) => n.setAttribute(k, attrs[k]));
  if (text) n.textContent = text;
  return n;
}

export function addModelForm() {
  const $form = el("form", { id: "add-model", class: "add-model", autocomplete: "off" });
  $form.appendChild(el("b", {}, "Add an OpenAI-compatible model"));
  function field(id, label, attrs) {
    const $in = el("input", Object.assign({ id: id, type: "text", spellcheck: "false" }, attrs));
    $form.appendChild(el("label", { for: id }, label));
    $form.appendChild($in);
    return $in;
  }
  const $address = field("add-model-address", "Address", { placeholder: "http://localhost:8000/v1" });
  const $key = field("add-model-key", "API key", {
    type: "password",
    placeholder: "optional",
    autocomplete: "new-password",
  });
  const $model = field("add-model-name", "Model", { placeholder: "optional", list: "add-model-names" });
  const $names = el("datalist", { id: "add-model-names" });
  const $go = el("button", { id: "add-model-go", type: "submit" }, "Add and use");
  const $said = el("span", { id: "add-model-said", class: "knob-note", role: "status" });
  $form.append($names, $go, $said);

  $form.addEventListener("submit", (e) => {
    e.preventDefault();
    if ($go.disabled) return;
    $go.disabled = true;
    $go.textContent = "Checking...";
    $said.textContent = "";
    fetch("api/models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ base_url: $address.value, api_key: $key.value, model: $model.value }),
    })
      .then((r) => r.json().then((d) => ({ ok: r.ok, status: r.status, d: d })))
      .catch(() => ({ ok: false, d: { detail: "Could not reach the server." } }))
      .then(({ ok, status, d }) => {
        $go.disabled = false;
        $go.textContent = "Add and use";
        if (ok) {
          $key.value = "";
          $said.textContent = "Added. The next request goes to " + d.value + ".";
          return;
        }
        $said.textContent = typeof d.detail === "string" ? d.detail : "HTTP " + status;
        const names = d.models || [];
        $names.textContent = "";
        names.forEach((n) => $names.appendChild(el("option", { value: n })));
        if (names.length) {
          $model.value = ""; // 적힌 글이 목록을 거르지 않게
          $model.focus();
        }
      });
  });
  return $form;
}
