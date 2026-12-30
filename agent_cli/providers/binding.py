"""`ModelBinding` — 세션이 지금 쓰는 모델 하나 (v10.43.0, docs/knobs/DESIGN.md §1.5).

종전엔 모델 이름·능력(`ModelCapabilities`)·방언·토큰 예산이 부팅 때 풀려
`SessionBootstrap` → run/web 지역변수 → `LoopConfig`(런마다) → `AgentRuntime`
(팀원·하니스 런) → `WebServer.runtime` 으로 **값으로 복사**됐다. 모델을 세션
도중 바꿀 길이 없었고, 같은 정보를 다섯 곳이 들었다.

이제 세션은 바인딩 **하나**를 들고 나머지는 참조만 한다. `LoopConfig.model`·
`.capabilities`·`.dialect` 는 바인딩을 읽는 속성이고, LLM 호출은 호출마다
`binding.model`·`binding.capabilities` 를 꺼낸다. 토큰 예산도 창 크기에서 매번
계산한다. 그래서 `switch()` 가 바꾼 모델은 **다음 LLM 호출**부터 실린다 — 캐시도,
무효화도 없다.

바뀌는 것은 불변 객체 `ModelTarget` 하나다(``+pt.37``) — 서버(공급자·주소·인증)와 모델·능력이 늘 함께 바뀌고,
LLM 호출은 그것을 **한 번** 읽어 끝까지 쓴다. 그래서 병렬 턴이 도는 중에 바꿔도 옛 서버에 새 모델을 묻거나 한
서버의 키를 다른 서버에 보내는 호출이 없다. 방언은 세션 수명이다: history 렌더가 방언별이라 세션 도중 방언 전환은
막고, `--dialect` 로 강제된 세션은 어떤 모델이든 된다.

`switch()` 가 받는 것은 시작 모델, 시작 서버의 models.json 에 등록된 모델, 방에서 더한 모델이다. 미등록 모델의 능력
프로브는 수십 초라 여기서 돌리지 않는다 — 더할 때(`providers.room_model`) 한 번 한다. 더한 모델은 이 객체에만 산다.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from agent_cli.providers.capabilities import ModelCapabilities
from agent_cli.providers.credentials import Credentials


@dataclass(frozen=True)
class ModelTarget:
    """LLM 호출 하나가 향하는 곳 전부 — 서버와 모델. 불변이라 한 번 읽으면 서로 맞는 값들이다."""

    provider: Any
    provider_name: str
    base_url: str
    credentials: Credentials
    model: str
    capabilities: ModelCapabilities
    #: 방에서 더한 모델이 🤖 목록에 서는 이름(``<모델> @ <host:port>``) — 시작 서버의 모델은 "" (모델 이름이 곧 이름).
    label: str = ""


@dataclass
class ModelBinding:
    """지금 쓰는 `ModelTarget`(바꿀 수 있음) + 방언(고정)."""

    target: ModelTarget
    dialect: Any
    #: 이 세션의 서버 이름(`config.use_endpoint` 가 세운 것) — 서버 없이 env·플래그로 돈 실행은 "".
    #: 시작 서버의 이름이다 — 방에서 더한 모델로 바꿔도 그대로다.
    endpoint: str = ""
    #: 세션이 시작한 모델과 서버. 이름만으로 부르는 모델(models.json, 프로파일·스킬의 ``model:``)은 늘 이 서버의 것이다.
    home: ModelTarget = field(init=False)
    #: 방에서 더한 모델 — 목록 이름 → 그 서버와 모델. 이 프로세스의 메모리에만 있다(키가 들었다).
    added: dict[str, ModelTarget] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        self.home = self.target

    # ── 지금 것의 한 칸만 읽는 자리 (표시·잠김·문구). 둘 이상을 함께 쓰면 ``target`` 을 한 번 읽는다 ──
    @property
    def provider(self) -> Any:
        return self.target.provider

    @property
    def provider_name(self) -> str:
        return self.target.provider_name

    @property
    def base_url(self) -> str:
        return self.target.base_url

    @property
    def credentials(self) -> Credentials:
        return self.target.credentials

    @property
    def model(self) -> str:
        return self.target.model

    @property
    def capabilities(self) -> ModelCapabilities:
        return self.target.capabilities

    @property
    def choice(self) -> str:
        """🤖 목록에서 지금 것의 이름 — `switch` 가 받는 이름."""
        target = self.target
        return target.label or target.model

    def add(self, target: ModelTarget) -> None:
        """방에서 더한 모델(`room_model.connect`)을 목록에 넣고 그것으로 바꾼다. 같은 주소·모델이면 앞의 것을 갈음한다
        (새 키). 주소의 경로만 다른 것이 있으면 이름에 주소 전체를 써서 가른다."""
        same = self.added.get(target.label)
        if same is not None and same.base_url != target.base_url:
            target = replace(target, label=f"{target.model} @ {target.base_url}")
        self.added[target.label] = target
        self.target = target

    def switch(self, model: str) -> str:
        """모델을 바꾼다 — 오류 문자열 또는 ``""``. 같은 이름이면 no-op.

        받는 이름: 방에서 더한 모델의 목록 이름, 시작 모델, models.json 에 등록된 모델(능력을 프로브 없이 안다 —
        방언 바인딩이 지금 방언과 같거나 `--dialect` 강제). 성공하면 다음 LLM 호출부터 실린다."""
        model = (model or "").strip()
        if not model:
            return "model name is empty"
        if model == self.choice:
            return ""
        added = self.added.get(model)
        if added is not None:
            self.target = added
            return ""
        from agent_cli.config import get_model_entry
        from agent_cli.dialects import resolve_dialect
        from agent_cli.providers.capabilities import ModelEntryError, _build_from_entry

        entry = get_model_entry(model)
        if model == self.home.model and (entry is None or not self.endpoint):
            # env·플래그로 시작한 모델은 models.json 에 없다 — 패키지 표에 있어도 시작할 때의 것이 맞다(env 의 필드)
            self.target = self.home
            return ""
        if entry is None:
            where = (
                f"models.json (server '{self.endpoint}')"
                if self.endpoint
                else "models.json"
            )
            return (
                f"model '{model}' is not in {where} — register it (agent-cli "
                "setup / model detect) before switching to it mid-session"
            )
        try:
            dialect = resolve_dialect(model)
        except KeyError as exc:
            return str(exc.args[0] if exc.args else exc)
        if dialect.name != self.dialect.name:
            return (
                f"model '{model}' is bound to dialect '{dialect.name}' but this "
                f"session runs '{self.dialect.name}' — a session keeps one dialect "
                "(history is rendered per dialect); start a new session or force "
                "--dialect"
            )
        try:
            capabilities = _build_from_entry(entry)
        except ModelEntryError as exc:
            return str(exc)
        self.target = replace(self.home, model=model, capabilities=capabilities)
        return ""

    def pinned(self, model: str) -> ModelBinding:
        """프로파일·스킬이 고정한 다른 모델로 도는 런의 바인딩 — 시작 서버(``home``),
        그 모델의 능력·방언(종전 `create_subagent_ctx` 의 `resolve_dialect(model)`
        규칙 그대로). 세션 바인딩과 무관한 복사본이라 `switch` 가 닿지 않는다."""
        model = (model or "").strip()
        if not model or model == self.model:
            return self
        home = self.home
        if model == home.model:
            return replace(self, target=home)  # 능력은 시작할 때 안다
        from agent_cli.dialects import resolve_dialect
        from agent_cli.providers.capabilities import get_capabilities

        return replace(
            self,
            target=replace(
                home,
                model=model,
                capabilities=get_capabilities(
                    model, home.provider_name, home.base_url, home.credentials
                ),
            ),
            dialect=resolve_dialect(model),
        )
