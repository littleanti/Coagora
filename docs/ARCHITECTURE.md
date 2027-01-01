# Agent-CLI 아키텍처

> 이 문서는 **지금의 구조를 그린 지도**다. 이력은 git log·릴리스 노트에, 설계 근거는 `docs/<영역>/DESIGN.md` 에 있다.
>
> - 지금의 구조만 적는다. 줄 수, 파일·테스트 개수, 버전 표기, 날짜, "종전엔 …"·"…에서 바뀌었다" 류의 이력 서술을 적지 않는다.
> - 고칠 때: 파일이 생기거나 없어지거나 이름·역할이 바뀔 때, 의존 방향이 바뀔 때, 데이터 구조·흐름이 바뀔 때. 커밋마다 고치는 문서가 아니다.
> - `tests/test_architecture_doc.py` 가 지키는 것:
>   §2 트리의 경로가 전부 있다 · `agent_cli/` 의 `.py` 와 `web/static/` 의 `app.js`·`js/*.js` 가 전부 §2 에 있다 · §2 의 줄은 200자 이하이고 줄 수 표기가 없다.
> - `tests/test_import_graph.py` 가 지키는 것: 모듈 수준 import 순환 0 · 순환을 피하는 지연 import 는 테스트의 이름 붙은 목록과 같다(§3).
> - 문서 전체에 `v<숫자>.<숫자>` 꼴 버전 표기가 없고, 백틱 안의 저장소 경로(`….py`·`….js`·`docs/….md` 등)는 실제로 있다 — `tests/test_architecture_doc.py`.

---

## 1. 프로젝트 개요

Agent-CLI는 on-premise LLM을 위한 모듈형 에이전트 CLI입니다. ReAct(Reasoning + Acting) 패턴으로 LLM이 도구를 사용하여 단계적으로 작업을 수행합니다.

### 핵심 특징

- **멀티 프로바이더**: Anthropic Messages API, OpenAI 호환 `/chat/completions`(vLLM, LM Studio, omlx 등)
- **방언(dialect)**: 모델이 도구를 부르는 와이어 모양을 스펙(데이터)으로 정의하고 엔진 하나가 렌더·파싱·문법·구제를 만든다. 텍스트 방언(`json_fc`·`xml_fc`·`hermes_json`·`glm_argkey`)과 서버 네이티브 함수 호출(`native_fc`) (§5.2·§5.3)
- **Hashline 편집**: 줄마다 CRC32 기반 2글자 태그(`LINE#HASH`)로 가리키는 편집, 불일치 시 주변 줄과 새 ref 를 돌려준다 (§6.4)
- **컨텍스트 관리**: 매 LLM 호출 직전 목표치를 넘으면 LLM 요약 압축, 부족하면 FIFO 축출, 호출 뒤 서버 실측으로 재조정, 서버가 컨텍스트 초과로 거절하면 축소 후 재시도 (§5.4)
- **모델 적응형**: 컨텍스트 창·사고·문법·vision 지원을 models.json 또는 런타임 프로브로 알아낸다 (§4.2)

### 외부 의존성

하한은 `pyproject.toml` 이 정한다.

| 패키지 | 용도 |
|--------|------|
| `typer` | CLI 프레임워크 |
| `rich` | 터미널 렌더링 |
| `requests` | HTTP 클라이언트 (LLM API 호출) |
| `pyyaml` | 스킬·프로파일 frontmatter 파싱 |
| `tree-sitter` | code_index 파서 코어 |
| `tree-sitter-python` / `-javascript` / `-typescript` / `-cpp` / `-go` / `-rust` / `-java` | code_index 언어 grammar |
| `tree-sitter-markdown` | code_index markdown 제목 색인 |
| `pysqlite3-binary` | code_index SQLite 폴백 (Linux only — `sqlite3` 없는 CPython 대비) |
| `pillow` (선택, `[image]`) | 이미지 입력 — 보내기 전 축소·재인코딩. 없으면 원본을 그대로 보내고 5MB 를 넘는 것만 거절한다 |

**Optional**: `[web]` → `fastapi` / `uvicorn[standard]` / `sse-starlette`. `[browser]` → `playwright` (`browser` 도구).
**Dev**: `pytest`, `pytest-asyncio`, `httpx`, `hypothesis`, `playwright`, `xgrammar`, `jsonschema`, `pillow`. `[macos]` → `gnureadline`.

**하한 원칙**: 핀은 우리가 쓰는 API 가 들어온 버전이다. 어떤 조합에서 깨지는 전이 의존성 때문에 직접 핀을 올리지 않는다. CI `min-deps` 잡이 Python 3.10 + `uv pip install --resolution lowest-direct` + `.github/constraints-min-deps.txt`(하한이 스스로 못 막는 전이 패키지만)로 유닛 수트를 돈다.

**시스템 패키지**: C/C++ 색인의 `unifdef` 단계는 번들된 pure-Python(`code_index/_unifdef.py`)이 처리한다. 시스템 `unifdef` 바이너리가 있으면 그것을 쓴다.

---

## 2. 디렉토리 구조

파일 하나 = 한 줄 = 지금 그 파일이 하는 일. 디렉터리 줄에는 한 구절 설명과, 있으면 설계 문서. 경로·누락·줄 길이는 `tests/test_architecture_doc.py` 가 지킨다.

```
agent_cli/
├── __init__.py              패키지 버전(`__version__`) 한 줄
├── __main__.py              `python -m agent_cli` 진입점
├── main.py                  typer CLI — `run`·`web`·`setup`·`mcp`·`knobs`·`sessions`·`stats`·`update` 명령
├── command_dispatch.py      `@agent`·`/skill` 명령 디스패치 — `try_dispatch_agent_or_skill` 와 `_dispatch_*` 보조들
├── runtime.py               run/web 세션 조립(`SessionSpec`→stores→owners→`wire_session`)·정리, `MainLoop`
├── wake.py                  한 주소를 무엇이 깨우나(`wake_items` — 에이전트 몫은 장부·명단 사본 `WakeFacts` 의 순수 함수, 고리 찾기 `parked_view`)·체크인 알림·메일 → 레코드·`release_owner`, 루프의 우편 창구 `Mailbox`(포트 `mailbox`)
├── pump.py                  세션 펌프 — main 상자에서 런을 열 것을 꺼내 라우팅·런·정지 판정. 직렬 `MainActor`, 병렬 턴 `TurnsActor`. 수명 정책과 표면만 호스트가 꽂는다 (docs/pump/DESIGN.md)
├── actor.py                 런을 여는 루프 하나 `run_actor` — 기다림·열기·런·끝 판정, main(`pump.MainActor`)과 에이전트 워커(`resident_loop.AgentActor`)가 같은 루프를 돈다
├── command_table.py         사용자 명령 표 하나 — 웹 `/help` 와 `run "/help"` 가 여기서 나온다
├── confirm.py               사람에게 건 확인 `c-N` — 항목(`Confirm`)·답의 어휘·도구가 여는 문(`ask_person`)·답하는 명령 하나(`answer_command`)
├── config.py                config.json 의 서버(endpoint) 표·고르는 순서·이 프로세스의 서버, 서버별 models.json 읽기·저장, 옛 모양 판정·`.v1` 이름 바꾸기, 방언 바인딩(`bind_user_dialect`)
├── setup.py                 첫 실행 설정 마법사 `SetupWizard` (Rich TUI — 프로바이더·연결·모델)
├── model_check.py           부팅 때 모델 이름 검증 — "없는 모델"(`ModelNotFound`)과 "확인할 수 없음"을 가른다
├── knobs.py                 세션 노브 선언 `KNOBS` 하나에서 env·CLI 플래그·web 칩 표면을 파생 (docs/knobs/DESIGN.md)
├── constants.py             공용 상수와 작은 판정 함수(`parse_duration`·`format_duration`·`open_debts`·env 노브 읽기)
├── paths.py                 `.agent-cli` 경로의 단일 소스 — 프로젝트·유저·세션·그림 보관소·스크래치 디렉터리, 모델에게 보이는 경로 표기(`display_path`)
├── fsio.py                  파일 저장 패턴 셋과 이름 잡기의 소유자 — 원자 교체(`atomic_write_*`)·가드 append(`append_line`)·도구 대상 쓰기(`write_target` — 바로 쓰기, 부수효과 락이 켜졌으면 교체)·하니스가 짓는 새 파일 이름의 배타 생성(`reserve_first_free`)
├── resource_loader.py       여러 경로에서 frontmatter 있는 .md 를 우선순위로 찾는 `ResourceLoader` (스킬·에이전트·지시사항)
├── extras.py                선택 의존성(extra) 설치 안내 — 빠진 패키지 이름을 설치 메타데이터에서 읽어 직접 댄다
├── net_errors.py            `requests` 예외 사슬 순회와 TLS 사유 한 줄 — 도구 층·공급자 층이 같이 쓴다(표준 라이브러리만 import)
├── token_estimator.py       토큰 추정(chars/4)과 `utf8_len` — import 없는 잎
├── instance_file.py         세션별 `web.json`·`status.json` 쓰기·읽기·지우기 — 서버와 렌더러가 같이 쓴다(`fsio` 만 import)
├── concurrency_metrics.py   동시성 계측 `--concurrency-metrics` — 프로세스 전역 `<session>/concurrency.jsonl` 기록(`emit`), main 앞 말의 단계 `turn` 줄, 계측 시계 `now_ms`(`fsio` 만 import)
├── early_answers.py         먼저 한 답(`web --early-answers`)을 켰는지, 언제 답하라고 말하는지 — 프로세스 전역 스위치 하나(import 없는 잎)
├── main_input.py            main 앞 사람의 입력 `MainInput` — 창구의 main 상자에 봉투로 넣기·보이기·취소·런(병렬이면 턴)을 열 것 기다리기·턴 닫기
├── turns.py                 턴 장부 `TurnRegistry` — 창구의 턴 칸 위에 `t-N` id·동시 턴 상한, 다음 턴 열기·닫기·목록 (PORT_DESIGN F7)
├── item_ids.py              열린 항목 id `<접두>-<토큰>` 의 할당·해석 — 접두가 닫는 법을 말한다 (docs/ledger/DESIGN.md)
├── images.py                그림 종류에 고유한 것 — 형식·크기 판정, 자리표시, 축소, 손상본 판정, 공급자 조각 모양, 능력 프로브 그림 (docs/vision/DESIGN.md)
├── video.py                 영상 종류에 고유한 것 — 형식 판정(파일 머리), 자리표시·크기 표기, 못 받는 모델의 줄, 공급자 조각 모양 표 (docs/vision/DESIGN.md §16)
├── media.py                 매체 입력 — 종류 표 `KINDS`, 참조 `MediaRef`·보관본(`.agent-cli/media/`)·올리기·공급자 경계 `expand` (docs/vision/DESIGN.md §14)
├── memory.py                세션 메모리 `memory.jsonl` — 압축·resume 를 넘기는 노트와 꼬리 색인 (docs/session-memory/DESIGN.md)
├── jobs.py                  백그라운드 작업 `JobRegistry` — `shell` `background` 의 자식 프로세스·로그·종료 통지 (docs/jobs/DESIGN.md)
├── snapshot.py              워크스페이스 git 그림자 저장소 스냅샷 `GitSnapshot` (docs/snapshot/DESIGN.md)
├── snapshot_ignored.py      `.gitignore` 가 무시하는 폴더와 그 크기 — 스냅샷에서 뺄 것·오래 걸린 까닭, 되돌리기가 뺀 것을 건드리는지의 판정(`LeftOut`·`destroyed_by`). `snapshot`·`snapshot_nested` 가 import (docs/snapshot/DESIGN.md §10)
├── snapshot_nested.py       하위 git 저장소의 기준점 기록·판정·비교 `NestedRepos`, 스냅샷 색인의 저장소 경계 — `snapshot` 만 import (§8·§9)
├── browser.py               헤드리스 브라우저 세션 — `browser` 도구의 엔진(접근성 트리·ref·전용 스레드) (docs/browser/DESIGN.md)
├── web_sources.py           꼬리 `## Web Sources` 정보원 목록 — 패키지 기본값 + 프로젝트의 바꾼 것만 (docs/web-sources/DESIGN.md)
├── thinking_tags.py         content 안 사고 태그를 걷어내는 `strip_think_blocks` 단일 소스
├── agent_icon.py            상주 에이전트 key → 아이콘·별명(표시 전용) — 프런트와 같은 풀·해시
├── speaker_name.py          말한 이의 이름 — 말머리 `[<이름>]:` 를 흉내 내거나 줄·방향을 바꾸는 글자를 뺀다(닉네임·예약의 작성자)
├── session_slots.py         세션 슬롯 다섯 — 잡·모니터·예약 레지스트리, 훅 러너, 에이전트 레지스트리의 프로세스 전역 자리(세션 끝에 비운다)
├── ctrl_c.py                `run` 의 Ctrl+C — 한 번은 main 의 런만, 2초 안에 두 번은 전부(main + 모든 에이전트), 주입 시계
├── terminate.py             SIGTERM 을 받으면 정상 정리 경로로 — 표시·정리 기한(`TEARDOWN_BUDGET_S`)·정리 뒤 신호 15 로 죽기
├── verbose.py               `--verbose` 기록기 — 모든 루프의 LLM 호출을 `<session>/verbose.jsonl` 에
├── default_models.json      패키지 기본 모델 정의 (배포본은 비어 있다; 서버와 무관한 바닥 — 서버의 models.json 칸이 그 위에 덮인다)
├── default_web_sources.json 기본 정보원 목록 (`web_sources.py` 가 읽는다)
├── loop/                    루프 엔진 — `AgentLoop` 와 협력자들, 루프 종류 (docs/loop-kinds/DESIGN.md)
│   ├── __init__.py          패키지 표식(docstring) — 재수출하지 않는다, 서브모듈을 직접 import
│   ├── kind.py              `LoopKind` 기본 틀 — 종류가 정체·포트·ctx·스코프·결과 포장을 결정, `PrivateLoop`·`Caller`·`Start`
│   ├── run.py               `run_loop(kind, start, ctx)` — `AgentLoop(...).run()` 의 함수 꼴, 종류가 부르는 엔진 이음매
│   ├── core.py              `AgentLoop` 오케스트레이터 — 런·턴 루프, 입력·메일 흡수, 응답 마감(절단·폭주·서버 오류)
│   ├── state.py             `LoopConfig`(런 시작 때 계산한 것)와 `LoopState`(협력자들이 공유하는 per-run 가변 상태)
│   ├── ports.py             루프에 주입되는 능력 포트 묶음 `LoopPorts` — 기본값 없음, 비움 사유·훅 포트·세션 자원 확인 (docs/wiring/DESIGN.md)
│   ├── prompt.py            `SystemPromptSvc` — 이름 붙은 섹션 리스트가 진실, 시스템 프롬프트 문자열은 그 join
│   ├── llm.py               `LLMCaller` — 스트리밍 호출·예방 압축·오버플로 재시도·압축 요약 호출
│   ├── dispatch.py          `TurnDispatcher` — 파싱된 턴의 op 순회·가드·배치·관찰 조립·recovery, `ask`·`complete` 처리
│   ├── wait_sentences.py    `wait` 가 모델에게 말하는 문장(이미 도착·서로 기다림·갚지 않은 회신·기다릴 것 없음·깸) — 판정 없이 글만, 의존 없는 잎
│   ├── tool_bridge.py       `ToolBridge` — 훅·도구 실행(일반·delegate)·`RunContext`·결과→관찰
│   ├── skill_invoke.py      `run_skill` op 처리 — 이름·인자 검사 뒤 `SkillLoop` 실행
│   ├── reroute.py           결과가 같다고 보장될 때만 도구 호출을 다른 도구로 바꾸는 층(`read_file` 매체 → `view_image`·`view_video`, 종류 표 한 번)
│   └── ledger.py            열린 항목 장부 `Ledger` — 꼬리 `## Open Items` 와 화면용 사본 (docs/ledger/DESIGN.md)
├── dialects/                방언 — LLM 응답의 와이어 모양. 스펙(데이터) + 엔진 하나 (docs/dialects/PHASE5.md)
│   ├── __init__.py          방언 레지스트리·해석(`resolve_dialect`·`dialect_for_model`)·`try_foreign_parse`
│   ├── base.py              `DialectBase` 프로토콜과 `Op`·`ParsedTurn`, history 직렬화
│   ├── spec.py              `DialectSpec` 과 축(`ArgStyle`·`NameSlot`·`Lenient`·`Prose`) — 메서드 없는 데이터
│   ├── engine.py            `Dialect` 엔진 — 스펙 하나로 렌더·파서·문법·산문·history 왕복
│   ├── grammar.py           디코딩 문법 — 와이어 모양을 서버가 강제할 EBNF 로
│   ├── specs/               방언 스펙 — 모듈 하나 = `DialectSpec` 하나
│   │   ├── __init__.py      패키지 표식(docstring)
│   │   ├── json_fc.py       `json_fc` — 산문 thought + flat op JSON 배열
│   │   ├── xml_fc.py        `xml_fc` — 태그-파라미터 function call (Qwen3-Coder XML 문법)
│   │   ├── hermes_json.py   `hermes_json` — `<tool_call>{"name", "arguments"}</tool_call>`
│   │   ├── glm_argkey.py    `glm_argkey` — `<arg_key>`/`<arg_value>` 쌍 태그 (GLM 네이티브 모양)
│   │   └── native_fc.py     `native_fc` — 서버 네이티브 함수 호출(`tools`/`tool_calls`) (docs/dialects/NATIVE.md)
│   └── recovery/            드리프트한 출력을 ops 로 되살리는 구제 기계
│       ├── __init__.py      공용 앞단 — 인용 영역(펜스·인라인 코드) 계산 `quote_spans`
│       ├── json.py          JSON 구제 — 토큰 수리·진단·op 추출 (json_fc·hermes_json)
│       └── tagged.py        태그 구제 — 변종 태그·closer·값 끝 (xml_fc·glm_argkey)
├── recovery/                회복 계층 — 감지기·회복 primitive·개입 조립·턴 기록 (docs/robust-harness/DESIGN.md)
│   ├── __init__.py          primitive·detector·observability 재수출
│   ├── primitives.py        포맷 무관 회복 primitive — 다음 user 메시지에 들어갈 글 조각
│   ├── intervention.py      `Intervention` — primitive 합성 결과(주입할 메시지 + 메타)
│   ├── common_recovery.py   방언과 무관한 개입 조립(행동 고리 넛지)
│   ├── dialect_recovery.py  방언 문구를 쓰는 개입 조립(형식 재시도·넛지)
│   ├── detectors.py         실패 감지기 — 상태 있는 `ActionLoopDetector`·`StaleGuard`, 상태 없는 `detect_*`
│   ├── recursion.py         재귀·깊이 상한 차단 시의 관찰 문구
│   ├── observability.py     턴 기록 `TurnRecorder` → `<session>/turns.jsonl`, 출력 상한 분류
│   ├── failures.py          쓸 수 없던 생성의 본문 기록 → `<session>/failures.jsonl`
│   └── stats.py             `agent-cli stats` — turns.jsonl 만 읽는 본문 없는 집계
├── providers/               LLM 프로바이더 어댑터
│   ├── __init__.py          프로바이더 self-register 와 `create_provider` 팩토리
│   ├── base.py              `LLMProvider` 프로토콜, `LLMResponse`·`TokenUsage`·`CallSettings`, 샘플링·사고 스위치
│   ├── binding.py           `ModelBinding` — 세션이 지금 쓰는 모델 하나(`ModelTarget`: 서버·키·모델·능력)와 방언, 고를 수 있는 것(시작 모델·방에서 더한 모델)
│   ├── capabilities.py      `ModelCapabilities` 조회(models.json > 런타임 탐지 > 기본값), vision·문법 프로브
│   ├── credentials.py       `Credentials` — API 키 + 추가 헤더, 요청 헤더를 만드는 유일한 곳·`extra_headers` 검증
│   ├── http.py              HTTP 재시도·SSE 스트림 읽기·재접속·연결 오류 분류
│   ├── room_model.py        방에서 모델 더하기(web `POST /api/models`) — 주소·키·모델 확인과 능력 탐지 → `ModelTarget`, 저장하지 않는다
│   ├── runaway.py           스트리밍 경로의 내용 무관 폭주 감지기 `RunawayDetector`
│   ├── openai.py            `OpenAIProvider` — `/v1/chat/completions` 호환 서버(vLLM·LM Studio·omlx). 출력 상한의 키는 `capabilities.output_limit_key`(OpenAI 자신의 서버만 `max_completion_tokens`)
│   └── anthropic.py         `AnthropicProvider` — Anthropic Messages API
├── context/                 컨텍스트·세션 영속화 (docs/context-compaction/DESIGN.md)
│   ├── __init__.py          `ContextManager`·`is_context_overflow` 재수출
│   ├── manager.py           `ContextManager` — history.jsonl·인메모리 캐시·예산 압축(요약 동안 락을 놓는 세 단계)·서버 실측 reconcile·여러 스레드의 쓰기와 읽기(재진입 락 하나, `commit_atomic`)
│   ├── render.py            record → LLM 메시지 렌더, 예산 추정, 압축 요약 입력 (무상태)
│   ├── store.py             세션 영속화 디스크 I/O primitive(history 추가·compaction.json·fork)
│   ├── exchanges.py         history 의 사용자 요청↔답 쌍 — 세션 목록·resume 의 요약(방언 알림 접두를 거른다)
│   └── overflow.py          프로바이더별 컨텍스트 초과 감지·`ContextOverflowError`
├── session/                 세션 디렉터리 저장소 — 맨 아래 층, 위로 아무것도 import 하지 않는다
│   ├── __init__.py          패키지 표식(docstring) — 아무것도 내보내지 않는다
│   ├── store.py             세션 디렉터리 배치·메타 `session.jsonl`·목록·resume
│   ├── records.py           디스크 레코드 모양의 단일 리더·분류기(ops·개입 종류)
│   └── lock.py              한 세션 한 프로세스 — `session.lock` flock
├── post/                    우편함과 요청 장부 — 나르는 것·주소별 상자·기다리는 의무의 줄을 조건변수 하나 아래 함께 바꾼다(잎 — 레지스트리와 `main_input` 이 쓴다)
│   ├── __init__.py          패키지 표식(docstring)
│   ├── envelope.py          봉투 `Envelope`(머리 + 불투명 payload)와 종류별 만드는 함수 — 닫는 법(`closes_by`)은 여기서만 정한다
│   ├── request_book.py      요청 장부 `RequestBook`·줄 `Row` — 줄 전이표(`CLOSES`)와 이름 있는 질문(빚·기다림·열린 요청·질문)
│   ├── postbox.py           주소 하나의 상자 `Postbox` — 줄 선 것·런이 든 것(든 턴과 함께), 꺼내는 순서와 이름 있는 수(락 없음)
│   └── office.py            창구 `PostOffice` — 모든 변경이 이름 있는 메서드 하나(한 락 구간), 도착 조회·기다림 표시·한가함, 턴 칸(`next_turn`·`close_turn`), 불변식 `check_consistency`
├── prompts/                 모델이 읽는 글 — 시스템 프롬프트·꼬리·압축 지침 (docs/prompt-notation/DESIGN.md)
│   ├── __init__.py          패키지 표식(docstring)
│   ├── system_prompt.py     능력에 맞춘 시스템 프롬프트 섹션 조립, 지시사항 파일 읽기·쓰기, 도구 설명 교체
│   ├── session_state.py     꼬리(세션 상태 블록) — 마지막 메시지에 붙는 휘발 상태 (docs/tail/DESIGN.md)
│   ├── compaction.py        압축 요약 호출의 글 — 제목 일곱 줄, 경계 지침
│   ├── inventory.py         프롬프트 인벤토리 — 루프가 부르는 함수로 모델이 받는 글 전부를 JSON·HTML 로
│   └── inventory.html       `inventory.py --html` 이 데이터를 끼워 넣는 HTML 틀
├── tools/                   도구 — `Tool` 하위 클래스 하나가 스키마·검증·실행을 소유
│   ├── __init__.py          레지스트리 표면 재수출(`TOOLS`·`RunContext`·`ToolResult` …)
│   ├── base.py              `Tool` 기반 클래스·`RunContext`·지연 로딩 뼈대·큰 출력 저장 (docs/tool-help/DESIGN.md)
│   ├── registry.py          `TOOLS` 인스턴스화, 도구 설명 렌더, 입력 검증, 액션 추론, 기록에서 건드린 파일 뽑기
│   ├── result.py            `ToolResult` 데이터클래스
│   ├── effect.py            부수효과 인텐트 어휘 — `EffectKind`·`EffectIntent`(작업공간 배타 판정)
│   ├── effect_lock.py       부수효과 락 — 충돌하는 도구 효과만 직렬화하는 프로세스 전역 관문(`--lock-scope`)
│   ├── virtual.py           루프가 가로채는 스키마 전용 도구 — `complete`·`wait`·`ask`·`message`·`reply`·`run_skill`
│   ├── read_file.py         `read_file` — 해시라인(`LINE#HASH`) 형식 읽기
│   ├── write_file.py        `write_file` — 파일 생성·덮어쓰기, 결과는 해시라인
│   ├── edit_file.py         `edit_file` — 해시라인 검증 편집, 단일·같은 파일 묶음이 한 적용 코어
│   ├── _diff.py             write_file·edit_file 공용 unified diff 포맷터
│   ├── _change_echo.py      write_file·edit_file 공용 변이 후 echo(diff + 바뀐 구간 새 ref)
│   ├── view_media.py        `view_image`·`view_video` 의 한 바탕 `ViewMediaTool` — 경로 검사·게이트·종류 판정·참조·결과 두 줄
│   ├── view_image.py        `view_image` — 이미지 파일을 모델에게 (문구·그림의 본문 검사)
│   ├── view_video.py        `view_video` — 영상 파일을 모델에게 (문구)
│   ├── shell.py             `shell` — 전경 실행·`background` 작업, 위험 명령 확인
│   ├── _confine.py          워크스페이스 봉쇄 — 밖을 바꾸는 쓰기·셸에 확인
│   ├── _sensitive.py        민감 경로 사전 — 자격증명 읽기에 확인
│   ├── human_note.py        확인 대화상자에서 사람이 남긴 말을 모아 도구 결과에 붙인다
│   ├── fetch.py             `fetch` — 웹 페이지를 마크다운·텍스트로, 바이너리는 파일로, 실패 원인 분류
│   ├── monitor_tool.py      `monitor` — 조건 → 보고 감시의 add·list·delete (docs/monitor/DESIGN.md)
│   ├── schedule.py          `schedule` — 이 세션의 반복 프롬프트 (docs/schedule/DESIGN.md)
│   ├── snapshot_tool.py     `snapshot` — 워크스페이스 스냅샷에서 파일 복구
│   ├── browser_tool.py      `browser` — 헤드리스 브라우저 도구 표면(엔진은 `browser.py`)
│   ├── agent_tool.py        `agent` — 스키마·의미 검증(실행은 `subagent/agent_modes.py`)
│   ├── history.py           `history` — 세션 기록을 SQL 로 조회
│   ├── memory_tool.py       `memory` — 세션 메모리 add·get·update·delete
│   ├── code_index.py        `code_index` — `agent_cli.code_index` 패키지의 도구 표면
│   └── tool_help.py         `tool_help` — 지연 도구 하나의 전문을 관찰로
├── monitor/                 조건 → 보고 감시 (docs/monitor/DESIGN.md)
│   ├── __init__.py          패키지 표식(docstring)
│   ├── conditions.py        감시 조건 레지스트리 — `match`·`silence`·`command`
│   └── registry.py          `MonitorRegistry` — 조건 평가 스레드, 설치한 주소로 보고 배달
├── schedule/                세션 소유 예약 실행 (docs/schedule/DESIGN.md)
│   ├── __init__.py          패키지 표식(docstring)
│   ├── cron.py              5필드 cron 식 엔진(의존성 0)
│   ├── registry.py          `ScheduleRegistry` — 예약 소유·발화 스레드, `schedules.json`, 놓친 발화는 질문으로
│   └── view.py              예약의 화면용 뷰(web API·SSE 공용)
├── subagent/                에이전트 — run·spawn 이 한 루프·한 레지스트리 (docs/agent-engine/DESIGN.md · docs/teammate/DESIGN.md)
│   ├── __init__.py          패키지 표식(docstring)
│   ├── runner.py            종류들이 공유하는 두 단계 — 역할 오버레이(`apply_role_overrides`)·ctx 생성
│   ├── profiles.py          에이전트 프로파일 카탈로그 로더(`agents/` 하나)
│   ├── run_agent.py         `agent` run 의 진입 — 거부 판정 → `spawn(ends_after_task)` → 과제 요청(`launch_run`·`start_run`), run 의 훅
│   ├── agent_stop.py        사람의 정지(■ 런 정지·✕ 제거) 규칙 한 장 `STOP_RULES`·런의 정지 `LinkedStop`·조용한 정지 `stopped_quietly`·stopped/removed 회신 문장
│   ├── delegation_checks.py 에이전트를 띄우기 전 거부 판정(빈 과제·provider·순환·깊이) — run·spawn 공통
│   ├── resident_loop.py     에이전트(run·spawn)의 루프 종류 `ResidentLoop`
│   ├── agents_live.py       `AgentRegistry`·`AgentInstance` — 명단·상한·스레드·agents.json 저장 시점, spawn·`message` 라우팅·메일함·회신 배달(`pay_debt`)·보낸 쪽 기록(기다리는 회신)·읽기 전용 조회(`queued_for`·`taken_by`)
│   ├── agent_modes.py       `agent` 도구의 실행 — 모드 표 `_MODE_HANDLERS`·`tool_agent`·모드 결과 문구
│   ├── agent_mail.py        에이전트 메일의 글 — 봉투 `envelope`·main 관찰 레코드 `build_reply_record`·대기열 한 줄·조회의 불변 사본 `MailView`
│   ├── question_port.py     루프의 질문·회신 seam `QuestionPort` — `reply(id)` 의 판정 하나(`judge_reply`, main·에이전트 공통)와 거절 글·`ReplyDebt`
│   ├── confirms.py          사람에게 건 확인 — 열기·그 자리에서 기다리기·답·목록(`AgentRegistry` 가 받는 믹스인 `ConfirmsMixin`)
│   ├── questions.py         사람에게 건 질문 — `Question`·등록·목록·답 배달·정리(`AgentRegistry` 가 받는 믹스인 `QuestionsMixin`)
│   ├── conversation_log.py  🤝 창의 줄 — `conversation.jsonl` 쓰기·읽기와 창에 내기(규칙: 기록이 원본, 막히지 않는 표면만 배달 구간 안)
│   └── agents_state.py      상태 어휘 `state_is_active`·`agents.json` 의 모양 — 명단만(항목 ↔ 에이전트), 버전·읽기
├── harness/                 하니스가 자기 몫으로 돌리는 일회성 작업 — 팀원이 아니다 (docs/auditor/DESIGN.md)
│   ├── __init__.py          패키지 표식(docstring)
│   ├── jobs.py              `HarnessJobs` 실행기와 `HarnessLoop`(private 종류), 프로파일은 `agents/harness/`
│   └── auditor.py           `SessionAuditor` — main 의 사용자 런마다 감사 작업 하나(병렬 턴은 방이 조용해질 때 끝난 런들을 한 구간으로)
├── hooks/                   Python·셸 라이프사이클 훅 (docs/hook-redesign/DESIGN.md)
│   ├── __init__.py          셸 훅 API 재수출
│   ├── events.py            이벤트 이름 상수와 이벤트 → 함수 이름 매핑
│   ├── context.py           훅 함수가 받는 `HookContext`
│   ├── loader.py            Python 훅 파일 스캔·로드(내장 먼저, 프로젝트 뒤)
│   ├── runner.py            `HookRunner` — 이벤트마다 Python(+선택적으로 셸) 훅 실행
│   ├── shell.py             셸 훅(`hooks.json`) — PreToolUse·PostToolUse·PostToolUseFailure
│   └── builtin/             패키지 내장 Python 훅
│       ├── __init__.py      내장 훅 관례(docstring)
│       └── 10_snapshot.py   워크스페이스 스냅샷 훅 — 세션 시작 안내, 변경 도구 직전 체크포인트
├── skills/                  프롬프트 스킬 (Claude Code 호환 포맷)
│   ├── __init__.py          로더 쪽만 재수출(`Skill`·`load_skills`·`model_skills`) — 실행기는 `skills.executor` 에서
│   ├── models.py            `Skill` 데이터 모델
│   ├── loader.py            스킬 검색·파싱(`load_skills`·`model_skills`)
│   ├── executor.py          인자 치환 `substitute_arguments` 와 루프 종류 `SkillLoop`
│   └── builtin/             패키지 내장 스킬
│       ├── create-skill/    스킬 생성 메타 스킬(사용자 전용, `SKILL.md`·`references/`)
│       ├── create-agent.md  에이전트 프로파일 생성 메타 스킬(사용자 전용)
│       ├── plan.md          구현 계획 작성
│       ├── orchestrate.md   계획 + 워커 조율
│       └── windows-dump/    Windows 덤프 분류 워크플로(`SKILL.md`·`references/`)
│           └── kdump.py     덤프 분류 도구(표준 라이브러리만) — info·modules·stack·pdbcheck
├── agents/                  에이전트 프로파일(.md + frontmatter)
│   ├── __init__.py          패키지 표식(docstring)
│   ├── builtin/             패키지 내장 프로파일 — spawn·delegate 가 고른다
│   │   ├── general.md       전문가가 없는 일
│   │   ├── code-writer.md   구현
│   │   ├── code-reviewer.md 읽기 전용 리뷰
│   │   ├── code-analyst.md  읽기 전용 분석
│   │   ├── unittest-writer.md 테스트 작성
│   │   ├── log-analyst.md   읽기 전용 로그·크래시 근본원인
│   │   └── orchestrator.md  spawn 전용 조율자
│   └── harness/             하니스 작업 프로파일 — 모델이 spawn 하지 않는다
│       └── auditor.md       런 감사자
├── code_index/              tree-sitter SQLite 코드 색인 (docs/code-index/DESIGN.md)
│   ├── __init__.py          공개 API 재수출(`build`·`load_index`·`callers_of` …)
│   ├── schema.py            공유 상수와 데이터 모양(`Symbol`·`Ref`·`Scope`·`Binding`)
│   ├── builder.py           증분 색인 빌더 — 파일 분류·정의/참조 수집·SQLite 쓰기
│   ├── store.py             SQLite 색인 리더 `IndexStore`
│   ├── callgraph.py         저장된 이름 해석에서 읽는 정의 단위 호출 그래프
│   ├── slice.py             이름 하나의 소스와 주변(호출자·피호출자·타입·매크로)을 마크다운으로
│   ├── preproc.py           C/C++ 전처리 — 정규식 재작성 + unifdef 구동, 줄 번호 보존
│   ├── _unifdef.py          `unifdef -b` 의 순수 Python 부분 구현
│   ├── _sqlite.py           sqlite3 import shim(없으면 `pysqlite3`)
│   ├── resolve/             색인 테이블에서 하는 이름 해석
│   │   ├── __init__.py      `resolve_files` — 해석 실행과 `resolve_deps` 기록
│   │   ├── python.py        Python 해석기 `Resolver`
│   │   └── c.py             C 해석기 `Resolver`(스코프 사슬·이름공간)
│   └── languages/           언어별 walker
│       ├── __init__.py      `LangSpec`·`LANGUAGES`·확장자 조회
│       ├── _shared.py       walker 공용 helper(`text`·`qualify`)
│       ├── python.py        Python walker(정의·스코프)
│       ├── c.py             C walker(정의·스코프)
│       ├── cpp.py           C++ walker
│       ├── go.py            Go walker
│       ├── rust.py          Rust walker
│       ├── java.py          Java walker
│       ├── javascript.py    JavaScript walker
│       ├── typescript.py    TypeScript walker(javascript helper 재사용)
│       └── markdown.py      Markdown 제목 → `section` 심볼
├── mcp/                     MCP(Model Context Protocol) 통합 (docs/mcp-integration/DESIGN.md)
│   ├── __init__.py          패키지 표식(docstring)
│   ├── config.py            `.agent-cli/mcp.json` 로더
│   ├── client.py            `McpClientManager` — stdio·SSE 서버 연결과 동기 래퍼
│   ├── adapter.py           MCP 도구를 `Tool` 로 감싸 `TOOLS` 에 등록
│   └── wizard.py            `agent-cli mcp` — 서버 등록·진단(저장 전 연결 시험)
├── render/                  렌더러 — 루프가 사용자를 보는 창(출력과 입력)
│   ├── __init__.py          활성 렌더러 전역과 `render_*` 함수 표면
│   ├── base.py              `Renderer` 기본 인터페이스
│   ├── minimal.py           `MinimalRenderer` — 상자 없는 들여쓰기 터미널 렌더러
│   ├── replay_order.py      `--resume` 재생의 순서 — 히스토리 레코드와 `scopes.jsonl` 을 한 흐름으로(뒤로 간 시계 포함)
│   ├── web.py               `WebRenderer` — 렌더러 이벤트를 SSE 로
│   └── web_hub.py           `EventHub` — SSE 구독자·이벤트 번호·재생 버퍼와 이어받기 기록·스티키·뷰어 별명·접속 뒤의 사람(viewer id)
└── web/                     `agent-cli web` 서버와 정적 UI (선택 의존성)
    ├── __init__.py          패키지 표식(docstring)
    ├── server.py            FastAPI 앱 `create_app` 과 `WebServer`(렌더러·워커 스레드·API 상태)
    ├── surface.py           web 의 펌프 표면 `WebSurface`
    ├── slash.py             웹 슬래시 명령(`/help`·`/sh`·`/compact`)과 디스패치 출력 어댑터
    ├── directives.py        지시사항 편집기의 ✨ 생성 로직
    ├── inspector.py         모델 시점 틀 — 시작 시 시스템 프롬프트 캡처
    ├── idle.py              `--idle-timeout` 자기 종료 판정 `IdleMonitor`
    └── static/              Vanilla JS 프런트엔드 — 빌드 없는 ES 모듈 (docs/web-modules/DESIGN.md)
        ├── index.html       페이지 뼈대와 첫 페인트 전 테마 적용
        ├── style.css        전체 스타일과 테마
        ├── app.js           진입 모듈 — 모듈 적재 순서만
        ├── fonts/           Jetendard 웹폰트(woff2)와 `OFL.txt`
        └── js/
            ├── boot.js          주소창 `?token=` 걷기, 관전자의 페이지(`watching`)에서 거절될 요청 막기, 인증 없을 때 안내
            ├── dom.js           공유 DOM 참조와 `el`·`elHtml`, 접히는 요소의 클릭 규칙 `foldOnClick`
            ├── state.js         여러 모듈이 대입하는 세션 전역 상태 `session`
            ├── markdown.js      HTML 이스케이프·최소 마크다운·diff 색칠·`mediaUrl`·`humanSize` (순수 모듈)
            ├── scroll.js        따라가기 — 자동 스크롤·새 줄 점프 버튼
            ├── viewer.js        이 브라우저의 사람 id `viewerId` 와 localStorage 의 안전한 읽기·쓰기
            ├── sse.js           `EventSource` 하나(`es`)와 연결 상태, 이어받지 못한 스트림이면 페이지 새로 열기, 클립보드 helper
            ├── copy.js          카드·타임라인 마크다운 복사
            ├── attach.js        📎 매체 첨부(버튼·붙여넣기·끌어놓기)·업로드 칩·종류별 능력(`mediaSupport`)
            ├── send.js          보내기 한 번(`sendOnce` — 응답·오류·상한, 사유 읽기)
            ├── ledger.js        📋 열린 항목 띠
            ├── stuck.js         🔁 제자리 고리 띠
            ├── jobs.js          🧵 백그라운드 작업 칩과 ■ 멈춤
            ├── turns.js         병렬 방의 턴 화면 — 활성 턴 칩, 턴 목록, 턴마다의 Join·Stop(목록·카드 머리), 카드 발치의 ⏳/🔁, 사람마다의 레인 색
            ├── changes.js       Changes 패널과 입구(📁 배지·main 의 마지막 complete 카드 줄)·📁 트리 행 표시(workspace.js 행의 data-rel·data-type, DOM 으로만) — 스냅샷 기준점 ↔ 지금 디스크의 바뀐 파일
            ├── channels.js      채널·트레이 상태, 채널 필터·점프 — 순환 묶음의 진입점
            ├── timeline.js      카드 시각, 접히는 그룹, 타임라인 추가, `scope_*` 배선
            ├── frames.js        모델 시점(`ctx_view`)과 틀(맨 위 카드·맨 아래 띠 — 채널 것은 `#ctx-head`·`#ctx-tail` 고정 자리)
            ├── progress.js      스트림 무진전 표시와 생성 중 표시
            ├── thumbs.js        사용자 말풍선과 매체 썸네일·플레이어 줄, 표시 줄(막힘·못 봄·빠짐·설명)
            ├── cards.js         한 줄 리듬 `makeRow`·도구 칩·스텝 카드
            ├── input.js         입력 — Send/Stop, POST, 확인 대기, 입력 바인딩
            ├── share.js         🔗 공유 링크·토큰 사용량·대화 카드 SSE 핸들러
            ├── runs.js          에이전트 런 블록과 채널 입력 라우팅
            ├── roster.js        identity·뷰어 로스터·별명·대기열
            ├── directives.js    📝 지시사항 편집기 서랍
            ├── workspace.js     📁 워크스페이스 파일 서랍(다운로드·업로드)
            ├── theme.js         🎨 테마 메뉴
            ├── knobs_client.js  노브 클라이언트(`api/knobs`)
            ├── add_model.js     🤖 팝업의 모델 더하기 폼(`api/models`)
            ├── knob_chips.js    서버 노브 표에서 칩 렌더
            ├── knob_popup.js    노브 칩 팝업 토글
            ├── mcp.js           🔌 MCP 상태 칩(읽기 전용)
            ├── presence.js      탭 존재 비콘(BroadcastChannel)
            ├── schedule.js      ⏰ 예약 서랍·배지·놓친 예약 카드
            └── web_sources.js   🌐 정보원 서랍

pyproject.toml               패키지 메타데이터·의존성 하한·extra
agent-cli.py                 하위 호환 래퍼 — `agent_cli.main.app` 실행
```

---

## 3. 모듈 의존성 그래프

여기서 **모듈 수준 import** 는 모듈이 import 될 때 실행되는 import(모듈·클래스 본문, 모듈 수준 `if`/`try` 안,
`if TYPE_CHECKING:` 블록 제외), **지연 import** 는 함수 본문 안의 import 다. 정의와 계산은 `tests/import_graph.py`.

### 3.1 층

최상위 패키지·모듈을 모듈 수준 import 방향으로 쌓은 것이다. 각 항목은 아래 층의 것만 모듈 수준에서 import 한다
(같은 층끼리는 서로 import 하지 않는다). 위층으로 가는 import 는 전부 지연 import 다(§3.2).

| 층 | 항목 |
|----|------|
| 10 | `__main__` |
| 9 | `main` |
| 8 | `web/` · `runtime` · `skills/` · `harness/` · `pump` · `command_dispatch` · `setup` |
| 7 | `loop/` · `subagent/` · `recovery/` · `context/` · `prompts/` · `providers/` (한 묶음) |
| 6 | `dialects/` · `mcp/` · `hooks/` |
| 5 | `tools/` |
| 4 | `confirm` |
| 3 | `render/` · `actor` |
| 2 | `session/` · `snapshot` · `monitor/` · `main_input` · `wake` · `browser` |
| 1 | `config` · `media` · `memory` · `schedule/` · `verbose` · `turns` · `constants` · `web_sources` · `instance_file` · `concurrency_metrics` · `snapshot_nested` |
| 0 | `code_index/` · `jobs` · `knobs` · `paths` · `fsio` · `early_answers` · `images` · `video` · `post/` · `agents/` · `item_ids` · `thinking_tags` · `net_errors` · `command_table` · `extras` · `model_check` · `resource_loader` · `token_estimator` · `agent_icon` · `speaker_name` · `session_slots` · `ctrl_c` · `terminate` · `snapshot_ignored` |

`loop/`·`subagent/`·`recovery/`·`context/`·`prompts/`·`providers/` 는 패키지 단위로 서로를 모듈 수준에서 import 한다(모듈 단위로는
순환이 없다). 그래서 한 층의 한 묶음으로 적는다. 이 표는 `tests/test_import_graph.py::test_layer_table_matches_the_imports` 가 지킨다.

### 3.2 규칙

- **모듈 수준 import 순환은 0 이다.** `tests/test_import_graph.py::test_no_module_level_import_cycle` 이 지킨다.
- **순환을 피하려고 지연인 import** — 대상 모듈이 모듈 수준 import 만으로 출발 모듈에 닿는 간선 — 는 테스트 안의 이름 붙은 목록
  `CYCLE_AVOIDING_LAZY` 와 정확히 같아야 한다(`test_cycle_avoiding_lazy_imports_are_the_named_list`). 간선 목록 자체는 테스트가 주인이다.
  남은 것은 하나, 재귀인 `loop.kind` → `loop.run` 이다(종류가 엔진을 돌리고 엔진은 `agent`·`run_skill` 도구로
  다시 종류를 만든다 — 기본 엔진은 호출 시점에 읽는다). 종류·엔진이 읽는 세션 상태는 조립(`runtime`)이 아니라
  아래층의 자리에서 온다 — 세션 슬롯 `session_slots`, 깨우기·메일·거두기 `wake`, 포트 비움 사유·세션 자원 `loop.ports`.
  `loop/__init__.py` 는 아무것도 재수출하지 않는다 — 재수출하면 `loop.kind` 만 쓰는 세션 쪽이 패키지 머리를 거쳐 엔진 전체를 끌고 와
  `loop.core`·`loop.dispatch`·`loop.tool_bridge`·`loop.skill_invoke` 의 세션 쪽 지연 import 까지 순환 회피가 된다.
- 그 밖의 지연 import 는 순환과 무관하고 가드하지 않는다. 출발 모듈로는 `main`·`runtime`·`prompts.inventory` 에 가장 많다.
  이유는 자리마다 다르다 — 예컨대 `main` 의 `web` 명령은 `agent_cli.web.server`(fastapi 선택 의존성)를 명령 안에서 import 해,
  없으면 그 명령만 안내와 함께 실패한다.
- 실제 콜드 스타트 순서(진입점 하나만 먼저 import 했을 때 터지는지)는 `tests/test_import_cycles.py` 가 서브프로세스로 본다.

---

## 4. 핵심 데이터 구조

### 4.1 LLM 응답 (`providers/base.py`)

```python
@dataclass
class TokenUsage:
    input_tokens: int                     # 캐시를 뺀 입력
    output_tokens: int                    # 추론 포함
    prompt_eval_ns / eval_ns / ttft_ns    # 클라이언트 측정 (스트리밍)
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    reasoning_tokens: int = 0             # output_tokens 안에 든 추론 몫
    cost_usd: float | None = None         # usage.cost (OpenRouter)
    total_input_tokens (property)         # input + cache_creation + cache_read

@dataclass
class LLMResponse:
    content: str                          # 텍스트 응답
    tool_calls: list[dict] | None = None  # 서버가 파싱해 준 함수 호출
    usage: TokenUsage | None = None
    stop_reason: str | None = None        # 루프 어휘 (§7.2)
    stop_detail: str = ""                 # 잘린 이유·감지 규칙
    thinking: str = ""                    # provider-side reasoning 채널
    served_by: str = ""                   # 중계 서버가 말한 실제 공급자 (응답 최상위 provider)
```

`thinking` 채널: Anthropic 은 `thinking` 블록(스트리밍 `thinking_delta`), OpenAI 호환은 `reasoning_content`, 없으면 `reasoning`(`capabilities.reasoning_text` — 프로브도 같은 함수). 채널이 없으면 `""`.
content 안의 `<think>…</think>` 태그는 별개다 — 방언의 stage 0(`strip_thinking`, `thinking_tags.py` 단일 소스)이 `ParsedTurn.thinking` 으로 분리한다.

토큰 칸: OpenAI 경로는 `providers/openai._usage_counts` 한 함수가 usage 를 읽는다 — `prompt_tokens` 에서 `cached_tokens` 를 뺀 것이 `input_tokens`,
적중분이 `cache_read_input_tokens`, `reasoning_tokens` 는 `output_tokens` 에서 빼지 않는다. 그래서 `total_input_tokens` 는 서버의 `prompt_tokens` 와 같다.

### 4.2 모델 능력치 (`providers/capabilities.py`)

```python
@dataclass(frozen=True)
class ModelCapabilities:
    context_window: int
    max_output_tokens: int
    supports_thinking: bool               # 사고 스위치를 보낼지의 단독 게이트
    supports_grammar: bool | None = None  # 서버가 디코딩 문법을 강제하는가 (None = 미확인)
    supports_vision: bool | None = None   # 이미지를 보는가 (None = 미확인 — 처음 필요할 때 프로브)
    temperature: float | None = None      # 등록된 샘플링 값
    top_p: float | None = None
    request_fields: dict | None = None    # 모든 대화 요청에 그대로 싣는 필드
```

`request_fields` 를 요청에 얹는 자리는 둘이다 — 호출은 `OpenAIProvider.call`(본·옆 호출과 서브에이전트가 모두 `target.capabilities` 를 넘긴다), 프로브는
`_OpenAITransport._post`. 값은 `_build_from_entry`(models.json)나 `request_fields_from_env`(이름 없는 서버의 시작 모델 — `main._setup_provider` 가 얹는다)가
같은 검사(`_checked_request_fields`)를 거쳐 준다. 능력의 칸이므로 모델을 바꾸면 함께 바뀌고, 방에서 더한 모델(`room_model.connect`)에는 없다. 감지 결과에는 넣지 않는다.

능력치 조회 우선순위 (`get_capabilities`):
1. `models.json` 등록값
2. 런타임 감지 `_detect_capabilities(model, transport)` — 프로바이더가 `capability_transport` 로 전송(끝점·인증·본문 모양)을 주고,
   흐름은 `_ProbeTransport` 한 곳이 소유한다. 감지 결과는 `max_output = context // 4` 로 만들고, 창이 `MIN_CONTEXT_WINDOW`(16K) 미만이면 `UnsupportedModelError`.
   감지 결과는 `~/.agent-cli/models.json` 에 `_auto_detected: true` 로 저장된다.
3. `DEFAULT_CAPABILITIES` — 창 `DEFAULT_CONTEXT_WINDOW`(256K)·출력 2048, 기능 전부 끔. 창은 일부러 낙관적이다: 실제가 더 작으면
   첫 호출이 서버에서 거절되고 `ContextManager.force_fit`(§5.4 flow 2)이 줄여 재시도한다.

컨텍스트 창 감지 3단 (`_ProbeTransport.context_window()`):
1. `_metadata_window()` — `/models` 메타데이터의 `max_model_len` → `context_length`.
2. `_overflow_window()` — 상한을 넘는 prompt 를 보내 400 본문에서 상한 숫자를 읽는다(`parse_overflow_amounts`). 토크나이즈 직후 거절되므로 생성이 돌지 않는다.
3. `_DEFAULT_CONTEXT_FALLBACK`(128K) — 둘 다 숫자를 못 주면.

첫 실행 프로브는 `constants.DETECTION_PROBE_TIMEOUT` 을 공유한다. vision 은 등록값이 없으면 `vision_support` 가 프로세스당 한 번 프로브하고
(두 색 PNG 를 보내 순서대로 답하는지), 판정이 나면 models.json 의 빠진 키에 적는다.

### 4.3 파서 결과 — `ParsedTurn` · `Op` (`dialects/base.py`)

방언이 돌려주는 경계 타입이다. 루프는 방언과 무관하게 이 타입만 소비한다.

```python
@dataclass
class Op:                      # 호출 하나
    action: str | None
    action_input: dict | str | None
    truncated: bool            # 절단 복구로 닫았다
    rewritten_from: dict | None  # 도구를 바꾸는 층(`loop/reroute.py`)이 바꿨으면 원래 호출

@dataclass
class ParsedTurn:              # 응답 하나
    thought: str | None
    ops: list[Op]
    terminal: bool             # 종결 op(`complete` 등)로 끝났다
    raw: str
    parse_stage: int           # 0 파싱 실패, 1 그대로 읽힘, 2 구제해서 읽힘
    thinking: str | None
    record: dict | None        # history 에 저장할 assistant 레코드(`TurnDispatcher._handle_text_path` 가 한 번 만든다)
    split_calls: bool          # 호출이 산문으로 나뉜 두 군데 이상에 있었다(형식 거부로 되묻는다)
```

### 4.4 도구 추상화 표면 (`tools/base.py` + `tools/registry.py`)

각 도구는 `Tool` 서브클래스 하나가 스키마(`name`/`description`/`parameters`)·검증·실행(`_run`)을 소유한다.
`tools/registry.py` 가 `_ALL_TOOLS` 를 한 번 인스턴스화해 `TOOLS` 를 만들고, 시스템 프롬프트의 도구 설명·입력 검증·액션 추론을 그 하나에서 파생한다.
`TOOLS` 의 순서가 프롬프트의 도구 순서다(`effective_tool_names`, MCP 도구는 내장 뒤).

- **광고 조건 `requires_handler`**: 루프에 그 자원이 없으면 도구가 프롬프트에서 빠진다(예: `ask`→`ctx`, `browser`→`browser`, `snapshot`→`snapshot`, `view_image`→`vision`, `view_video`→`video`, `run_skill`→`skills`, `wait`→`wake`, `reply`→`questions`).
  세션 자원은 `loop.ports.browser_resource`·`snapshot_resource`·`skills_resource` 가 답한다.
- **지연 설명 `deferred`**: 지연 도구는 프롬프트에 한 줄 요약과 인자 뼈대만 싣고, 전문은 `tool_help` 가 관찰로 준다 (docs/tool-help/DESIGN.md).
- **`RunContext`** (frozen): 루프가 도구 호출마다 아는 값(`session_dir`·`oversized_cap` 등)을 한 객체로 넘긴다. `ToolBridge._run_ctx()` 가 단일 생성점이다.
- **가상 도구** (`tools/virtual.py`): `complete`·`wait`·`ask`·`message`·`reply`·`run_skill` 은 스키마만 있고 루프가 이름으로 가로채 처리한다.
- **효과 인텐트 `effect_intent`** (`tools/effect.py`): 도구 호출 하나가 작업공간에 하는 일을 `EffectKind` 하나(+경로)로 선언한다. 기본값은 `UNKNOWN_WORKSPACE_EFFECT`(작업공간 배타, fail-closed)이고, 도구가 override 해 좁히거나 `non_workspace_or_composite = True` 로 `NON_WORKSPACE_OR_COMPOSITE` 를 밝힌다. 부수효과 락(`tools/effect_lock.py`, §6.7)이 이 값을 읽어 충돌하는 호출만 직렬화한다. 분류는 §6.1.

---

## 5. 핵심 플로우

### 5.1 ReAct 에이전트 루프 (`loop/` — `AgentLoop`)

엔진은 하나이고, 들어가고 나오는 길은 루프 종류(`LoopKind`, `loop/kind.py`)가 정한다 — **종류가 결정하고 엔진이 돈다** (docs/loop-kinds/DESIGN.md).

| 종류 | 자리 | 무엇 |
|------|------|------|
| `MainLoop` | `runtime.py` | 세션의 main — 펌프가 요청마다 `run(start)` |
| `ResidentLoop` | `subagent/resident_loop.py` | 에이전트(run·spawn) — 받은편지함 묶음마다. run 은 값 `ends_after_task` 로 런이 `complete` 로 끝나면 내려온다 |
| `SkillLoop` | `skills/executor.py` | `run_skill`·`/skill` |
| `HarnessLoop` | `harness/jobs.py` | 하니스 작업(감사자) (`PrivateLoop`) |

종류가 정체(주소·깊이·스택·바인딩·도구·훅 설정·포트·정지 이벤트), ctx 생성, 스코프 열기·닫기, 결과 포장, 정리, 턴 경계에서 받을 것(`intake`)을 정한다.
엔진 진입점은 `run_loop(kind, start, ctx)`(`loop/run.py`) = `AgentLoop(kind, start, ctx).run()`. `AgentLoop` 는 협력자에게 일을 나눈다:
`SystemPromptSvc`(`loop/prompt.py`) · `LLMCaller`(`loop/llm.py`) · `TurnDispatcher`(`loop/dispatch.py`) · `ToolBridge`(`loop/tool_bridge.py`),
공유 상태는 `LoopConfig`·`LoopState`(`loop/state.py`), 장부는 `Ledger`(`loop/ledger.py`).

#### 루프 플로우

```
AgentLoop.run()
    ├─ (graceful_interrupt) _install_signal_handler()   ← Ctrl+C 를 플래그 + stop_event 로
    ├─ _setup()                                         ← 시스템 프롬프트, 첫 사용자 메시지
    ├─ OnSessionStart 훅 → 주입된 시스템 섹션 반영
    ├─ while _should_continue():                        ← stop_event 가 서면 _interrupted
    │    ├─ _interrupted → _on_interrupt()
    │    ├─ _intake()            ← 종류의 intake(런의 턴): main 상자(턴이 있으면 그 턴에 가는 것)·받은편지함 항목을 도착 순서로 흡수
    │    ├─ show_open_items()    ← 장부를 화면에 (main 런만)
    │    └─ _execute_turn()
    │         ├─ 지시사항·메모리 변경 반영, PreLLMCall 훅
    │         ├─ LLMCaller.call → LLMResponse (§5.4 flow 1·2)
    │         ├─ usage 가 있으면 UsageTotals 에 더하고 render_token_usage (턴 줄·웹 상단 칩)
    │         ├─ tool_calls: 서버 파싱 방언이면 ops 로, 아니면 텍스트로 렌더해 이어 붙임
    │         ├─ PostLLMCall 훅
    │         └─ _finish_response → 잘림(length)·폭주·서버 오류는 각자의 처리로, 그 밖은 TurnDispatcher 로
    │              └─ 파싱 → op 순회(가드·같은 파일 edit 묶음·연속 `agent` run 병렬 묶음) → 관찰 기록 → OnTurnEnd
    └─ finally: 장부 표시, StaleGuard 정리, 런 합계(render_usage_totals — main·호출 있음), OnSessionEnd 훅, 시그널 핸들러 복원
```

**정지는 턴 경계에서.** 신호는 `stop_event`(threading.Event) 하나다. CLI 는 첫 Ctrl+C 가 `_interrupted` 와 `stop_event` 를 세우고 두 번째가 `KeyboardInterrupt` 다.
web 의 Stop 은 `POST /api/stop` → `WebServer.trigger_stop()` → 펌프 표면이 `set_stop_handle` 로 걸어 둔 이벤트를 세운다. Stop everything
(범위 `all`)은 세우기 전에 그 이벤트를 `AgentRegistry.quiet_stops`(약한 참조 집합)에 넣는다 — 그 플래그(병렬 턴이면 그 플래그를 부모로 둔
턴의 `LinkedStop`)로 멈춘 런의 정지 회신은 받는 쪽을 깨우지 않는다(`agent_stop.stopped_quietly`, 런 끝 정리가 그 런의 플래그로 묻는다).
다음 런·턴은 새 플래그로 돌아 조용하지 않다. 병렬 턴 하나의 정지는 `POST /api/turn/{id}/stop` → `WebServer.stop_turn` 이 그 턴의
`LinkedStop` 자신을 세운다(방의 플래그는 그대로). 병렬 방에서 범위 `main` 은 부른 사람의 턴만 그렇게 멈추고(`stop_own_turn`), 방의
플래그를 세우는 것은 `all` 뿐이다.
`_on_interrupt` 는 `{role: user, tool: "interrupt", content: INTERRUPT_NOTICE}` 관찰 레코드를 남긴다.

#### 저장과 표현

history.jsonl 은 구조화 레코드, LLM 에 가는 것은 방언이 렌더한 메시지다.

| 메시지 | 저장 |
|--------|------|
| 사용자 입력 | `{"role":"user", "content":"..."}` |
| assistant 턴 | 멀티-op `{"role":"assistant", "thought":…, "ops":[{"action", "action_input"}, …]}` 또는 단수 `{"action", "action_input"}` |
| 도구 결과 | `{"role":"user", "tool":…, "content":…}` |

assistant 레코드를 읽는 곳은 `session/records.py::iter_record_ops` 하나다(두 모양 모두).

### 5.2 프로바이더별 도구 호출 방식

방언이 정한다. 프로바이더 코드는 요청에 `tools` 를 싣느냐만 다르다.

- **텍스트 방언** (`json_fc`·`xml_fc`·`hermes_json`·`glm_argkey`): 모델이 본문에 호출을 쓰고 하니스가 파싱한다. 서버가 문법을 강제할 수 있으면
  (`supports_grammar`) 방언의 EBNF(`dialects/grammar.py`)를 `guided_grammar` 로 싣는다(OpenAI 호환만 — Anthropic 은 받을 곳이 없다).
- **서버 네이티브** (`native_fc`, `server_parsed`): 요청에 함수 스키마(`tools`, `tool_choice: "auto"`)를 싣고 서버가 파싱한 `tool_calls` 를 받는다.
  루프는 `ops_from_server_calls` 로 op 를 만든다 (docs/dialects/NATIVE.md).
- 텍스트 방언인데 서버가 `tool_calls` 를 돌려주면 루프가 그 방언의 모양으로 렌더해 본문 뒤에 붙인다(`_render_server_tool_calls`).

방언은 모델에 묶인다: `--dialect` 강제 > models.json 엔트리의 `dialect` 키 > 없으면 `DialectUnbound` (`dialects.resolve_dialect`). 기본값은 없다.

### 5.3 단계적 파싱 폴백 (`dialects/engine.py` + `dialects/recovery/`)

엔진의 `parse_turn` 파이프라인 (자세한 것은 docs/dialects/PHASE5.md):

```
0. strip_thinking (thinking_tags 단일 소스)
1. 인용 영역 — 균형 ``` 쌍 + 인라인 `…` (recovery.quote_spans) — 산문 언급·펜스 예시는 호출 후보에서 뺀다
2. 트리거/앵커 — 첫 자격 있는 호출
3. 호출 분할 — 호출 단위 세그먼트
4. 이름 — 스펙의 NameSlot
5. 인자 — 스펙의 ArgStyle (TAGGED · TAGGED_PAIR · JSON_IN_TAG · JSON_NATIVE)
→ 그대로 읽히면 parse_stage 1, 구제가 필요했으면 2, 못 읽으면 0
```

구제 기계는 둘이고 코드 공유가 없다: `dialects/recovery/json.py`(토큰 수리·진단·op 추출 — `json_fc`·`hermes_json`)와
`dialects/recovery/tagged.py`(태그 변종·closer·값 끝 — `xml_fc`·`glm_argkey`). 태그 구제의 어느 규칙을 켤지는 스펙의 `Lenient` 가 정한다.
바인딩 방언이 op 0개로 읽은 응답은 `try_foreign_parse` 가 다른 등록 방언의 파서로 한 번 더 본다.

### 5.4 컨텍스트 관리 (`context/manager.py`)

> 설계: `docs/context-compaction/DESIGN.md`. 이미지: `docs/vision/DESIGN.md`.

레코드와 요청 메시지의 `content` 는 끝까지 문자열이다. 매체(그림)는 user 레코드의 `media: [MediaRef]`(경로·크기·sha256)로 실리고
`content` 에는 자리표시 줄 `[image: path (W×H)]` 이 들어간다. 파일은 공급자 경계(`media.expand`)에서만 읽는다.

#### 세 흐름

- **flow 1 (예방)** — 매 LLM 호출 직전 `LLMCaller` 가 목표치
  `context_window × compaction_ratio − system(실측) − 세션상태 − (1024 + 512)` 를 계산해 `ctx.ensure_within(target)` 을 부른다
  (`compaction_ratio` 기본 1.0, 범위 0.5–1.0, 끝 항은 요청의 최소 출력 몫). 캐시가 목표치를 넘을 때만:
  1. 압축이 꺼져 있거나 요약기가 없으면 `_evict_fifo(target)`
  2. 그 밖에는 압축 — 가장 오래된 절반을 축출하고 한 번의 LLM 호출로 요약한다(이전 요약과 재귀 병합). 요약 호출의 모양은 경계 모양(본 호출 요청을
     마지막 축출 메시지까지 자르고 지침을 붙임), 실패하거나 창을 넘으면 전사 모양으로 한 번 (`prompts/compaction.py`).
     결과는 `[system][summary][file_list][retained]` 로 다시 짜이고 `compaction.json` 에 원자 저장된다. 요약 호출 동안은 ctx 락을 놓는다(아래 "압축의 세 단계").
  3. 그래도 목표치를 넘거나 요약이 실패(`CompactionError`)하면 `_evict_fifo(target)`
  호출이 성공하면 `ctx.reconcile_actual_tokens(usage.total_input_tokens, …)` 가 캐시 추정을 서버 실측에 다시 맞춘다(바이트당 토큰 비율).
  서버의 수는 요청을 지을 때의 캐시를 센 것이라, 호출하는 동안 다른 턴이 캐시를 바꿨으면 그 차를 얹는다 — 요청 메시지와 그때의 캐시
  토큰은 한 락 구간에서 읽는다(`messages_with_tokens`).
- **flow 0 (창에 닿은 절단)** — 출력이 요청 클램프(`max_tokens = min(등록 출력 상한, 창 − 프롬프트 추정 − 512)`, 하한 1024)에 닿아 `length` 로 끝났고 `classify_output_cap` 이
  `context_clamp` 라고 하면, `core._on_output_truncated` 가 `compact_now()` 로 그 자리에서 압축하고 재시도시킨다.
- **flow 2 (반응)** — 서버가 컨텍스트 초과로 거절한 경우.

```
provider.call() → 예외
    └─ classify_overflow(e) → (actual, limit) | None
         = ContextOverflowError(경계의 raise_for_status_with_body 가 400 + overflow 본문을 typed 로 올림)
           또는 HTTPError 이고 status ∈ {400, 413} 이고 overflow 본문
           그 밖 → None → force_fit 안 함(재전파)
         non-None & overflow_retries < _MAX_OVERFLOW_RETRIES(5)
         → target = (limit or budget) × compaction_ratio
         → ctx.force_fit(target, actual_tokens=actual): 압축 → 부족하면 비율 축출 → 아무것도 안 줄면 가장 오래된 1개
         → 줄었으면 재요청, 앵커만 남았으면 실패
```

#### 압축의 세 단계

`_compact` 는 모델 호출(매체 설명·요약) 동안 ctx 락을 놓는다 — 그동안 같은 ctx 의 `add`·읽기·fork 는 기다리지 않는다. 그래서 입구 셋
(`ensure_within`·`compact_now`·`force_fit`)은 `_locked` 를 달지 않고 단계마다 락을 잡는다.

1. **락 안 — 나누기**: `_split_for_compaction` 으로 내보낼 레코드를 고르고, 그 동일성과 마지막 history 서수를 적고, 진행 중 표시
   `_compacting` 을 세운다. 이미 서 있으면 아무것도 하지 않는다 — 컨텍스트 하나에 요약은 한 번에 하나다. 기다리지 않고 건너뛴다:
   `ensure_within`·`force_fit` 은 FIFO 로 이어 가고, `compact_now` 는 오류 결과(`another compaction is in progress`)를 돌려준다.
2. **락 없이 — 요약**: 압축 진행 알림(`render_compaction_progress`), 매체 설명, 요약 호출(경계 모양 → 전사 모양). 요약 입력을 짓는 짧은
   구간만 락을 잡는다(그때의 캐시로 짓는다).
3. **락 안 — 다시 읽고 커밋**: **그때의** 캐시에서 내보낸 레코드 가운데 아직 있는 것만 빼고 나머지를 지금 순서 그대로 둔다 — 1단계의
   목록을 다시 붙이지 않는다. 그래서 커밋이 빼는 레코드는 모두 요약 입력에 있었다(입력은 2단계에서 그때의 캐시로 짓고, 빠진 레코드는
   다시 생기지 않는다). `_dynamic_start_index` 는 뒤로 가지 않는다. 요약·목록·서수·`compaction.json` 을 같은 구간에서 바꾼다.
   이 압축의 전·후 토큰도 여기서 센다 — 전은 1단계의 토큰에서 그 사이 캐시를 떠난 레코드를, 후는 커밋 뒤의 토큰에서 그 사이 붙은
   레코드를 뺀다. `/compact` 의 결과·컨텍스트 뷰·압축 기록(turns.jsonl)·진행 알림이 이 수를 쓴다(다른 스레드가 한 일을 압축의 몫으로 세지 않는다).

2단계 동안 바뀐 것과 3단계가 하는 일:

| 2단계 동안 | 3단계 |
|---|---|
| 다른 스레드의 `add`·`commit_atomic`(재시작 기록 포함) | 남는 레코드 뒤에 그 순서로 남는다 |
| FIFO·`force_fit`·fold 가 레코드를 뺐다 | 빠진 채 커밋한다. 내보낼 레코드였으면 요약이 이미 봤고, 남길 레코드였으면 되살리지 않는다 |
| 매체 칸 적기(`record_on_media` — 설명·막힘) | 레코드가 제자리에서 고쳐지므로 그대로 커밋한다. 매체 목록은 고친 칸으로 짓는다 |
| 다른 압축의 커밋 | 일어나지 않는다 — 진행 중 표시가 1단계부터 3단계 끝까지 서 있어 요약은 늘 직전 요약 위에 쌓인다 |
| 요약 실패·정지(공급자 예외) | 3단계가 없다. 캐시는 그 사이의 다른 변형만 받은 채이고 `compaction.json` 은 그대로다 |

- **예방 FIFO 미루기**: 다른 스레드의 요약이 진행 중이면 `ensure_within` 의 FIFO 는 진짜 한계 `목표치 ÷ compaction_ratio` 까지만 버린다 —
  목표치까지 버리면 곧 요약될 가장 오래된 레코드가 요약 없이 사라진다. 한계를 넘은 만큼은 버린다. 한계의 근거: 목표치 = `창 × 비율 − F`
  (F = 시스템 + 꼬리 + 최소 출력 몫)라 `목표치 ÷ 비율 = 창 − F ÷ 비율 ≤ 창 − F` — 한계 안의 캐시로도 요청은 창 안에 최소 출력 몫을 남긴다.
  비율 1.0(기본)이면 한계가 곧 목표치라 미루는 폭이 없고, 그때 버린 레코드도 진행 중인 커밋을 망치지 않는다(3단계가 다시 읽는다).
  `force_fit` 은 미루지 않는다(서버가 이미 거절했다). 자기 압축을 마친 스레드에는 진행 중 표시가 없으므로 직렬 경로는 미루지 않는다.
- **렌더 미러**: 덧붙이기가 아닌 캐시 변형(압축 커밋·FIFO 한 칸·fold·resume 복원·매체 칸 적기)은 모두 `_mark_bulk_mutation` 을 지나
  렌더 미러(`_nl_cache`)를 버린다 — 다음 `get_messages` 가 처음부터 다시 그린다.

#### 그 밖의 규칙

- **과대 도구 출력**: 관찰이 `max(context_window, MIN_CONTEXT_WINDOW) // 10`(`ToolBridge._oversized_cap`)을 넘으면 본문 대신 over-cap 관찰을 넣는다.
  정책은 `Tool.render_oversized` 하나다 — 전문은 파일로(도구가 이미 쓴 파일이 아니면 `persist_oversized` 가 `<session_dir>/oversized/` 에),
  head/tail 발췌(`oversized_excerpt`)와 좁혀 읽는 길을 함께. 경로는 `paths.display_path()` 로 cwd 상대.
- **세션 상태 블록(꼬리)**: 매 턴 바뀌는 상태를 마지막 메시지 뒤에 붙인다 (`prompts/session_state.py`, docs/tail/DESIGN.md). 첫 줄은 `TAIL_BOUNDARY`.
  Task Guidelines, `## Your turn`(main 의 병렬 턴만), `## Open Items`(장부), `## Session Memory`, `## Background jobs`, `## Your open questions`(내가 사람에게 건 열린 질문 — 열린 동안만), `## Web Sources`, 상주 에이전트 목록, 턴 예산, 압축 안내
  (`COMPACTION_NOTICE_STEPS`)가 여기 있다. 컨텍스트 사용량 숫자는 싣지 않는다.
  - `## Your turn`(`Ledger.turn_block`)은 이 턴이 누구의 어느 요청에 답하는지, 남의 요청은 맥락일 뿐임을 말하는 안내다(강제가
    아니다). `LoopKind.turn_scoping` 이 참인 종류(`MainLoop` — `SessionSpec.turn_scoping`, web `--turn-scoping`)의 런이 턴에
    속할 때만 싣는다. 턴의 사람은 펌프가 `Start.turn_person` 에 적고(시스템 턴은 None), 인용은 장부에 열린 첫 사람 요청이다 —
    사람이 쓴 글·별명은 `> [` 로 시작하는 한 줄에만 든다. 남이 이 턴에 보낸 요청(항목의 `joins` → `Ledger.add_request(joined=)`)이
    열려 있는 동안만 끝의 두 문장이 바뀐다 — 장부에 열린 요청은 누가 썼든 이 턴의 일이다. 턴마다 달라 시스템 프롬프트에는 두지 않는다(모든 턴이 나눠 쓰는 접두).
    꼬리라 저장되지 않고, 압축 뒤에도 호출마다 장부에서 다시 짓는다.
  - `## Open Items`(`Ledger.block`)의 머리와 `complete` 줄은 두 꼴이다. 열린 사람의 요청(`u-…`)이 하나 이하면 "행동으로 닫는 것
    먼저, `complete` 는 마지막", 둘 이상이면(`several_requests`) "답이 선 요청에 지금 답하고 나머지로 이어 가라". 메일(`n-…`)과
    갚을 회신(`r-…`)은 세지 않는다. 시스템 프롬프트 쪽인 `complete` 의 설명은 런 내내 하나라 두 경우를 함께 적는다.
  - **먼저 한 답**: `complete` 가 사람의 요청을 하나 이상 닫고도 하나 이상 남기면(`Ledger.answers_early`, 정산 앞에서 묻는다) 답은 바로
    나가고, 되돌림(`_nag_open_items`) 대신 무엇이 닫혔고 무엇이 남았는지 적은 성공 관찰이 붙고, 예산을 쓰지 않고 런이 이어진다
    (`TurnDispatcher._go_on_after_early_answer`). 같은 응답의 뒤의 호출도 돈다 — `_answer_and_go_on` 이 응답을 앞의 호출·답·뒤의 호출로
    나눠 저마다 자기 기록을 남긴다. 스위치는 `early_answers`(web `--early-answers`)이고, 끄면 두 갈래 모두 하나일 때의 길로 간다.
    `plain` 은 동작은 켠 것과 같고 글만 다르다 — 사람의 요청이 하나라도 열려 있으면 언제 답하라는 말이 없다(`says_no_time`).
  - 병렬 턴의 요청은 마지막 레코드가 다른 턴의 assistant 일 수 있다 — 그때 꼬리는 user 메시지로 따로 붙는다
    (`ContextManager.get_messages`).
- **관측**: 압축마다 `TurnRecorder.record_compaction` 이 turns.jsonl 에 `event: "compaction"` 줄을 쓴다 (§7.7).
  화면은 `render_compaction_progress` → `Renderer.compaction`(web 은 `compaction` SSE 이벤트).
- **resume**: `compaction.json` 의 `dynamic_start_index` 가 유효하면 그 뒤부터 다시 읽는다.

#### assistant 턴의 저장과 재공급

assistant 턴 하나는 세 형태를 지난다 — (A) 모델이 낸 원문 · (B) history.jsonl 의 레코드 · (C) 다음 호출에 다시 들어가는 메시지.
(A)→(B) 는 방언의 `serialize_assistant_for_history`(종결 op 는 `serialize_terminal_for_history`), (B)→(C) 는 `render_assistant_from_history` 다.
같은 세션의 다음 턴도 resume 도 (B) 에서 (C) 를 다시 만든다 — 모델이 흘린 와이어 조각은 저장 때(`sanitize_thought`) 한 번 정제되어 다시 새지 않는다.
`context/render.py` 는 user·도구 분기만 직접 처리하고 assistant 분기는 방언에 맡긴다.

#### 동시성

ContextManager 하나를 여러 스레드가 만진다 — 쓰는 쪽은 그 ctx 의 루프 스레드(턴이 병렬이면 여럿), 함께 읽는 쪽은 그 ctx 를 fork 하는
자식 에이전트의 워커 스레드, 값 하나만 읽는 쪽은 웹의 이벤트 루프(`compaction_count`·노브)와 에이전트 목록·`wait` 타이머
(`get_estimated_tokens`·`last_ordinal`·`last_added_at`)다.

- **락 하나**: 캐시·렌더 미러·history 서수·토큰 추정·압축 상태를 바꾸거나 여럿을 함께 읽는 메서드는 재진입 락 `_lock` 안에서 돈다(`_locked` —
  `add`·`commit_atomic`·`get_messages`·`messages_with_tokens`·`get_raw_messages`·`records_since`·`cache_ordinals`·`record_on_media`·`reconcile_actual_tokens`·
  `fold_resolved_interventions`·`context_view`·`evicted_records`·`fork_context_to`·`_mark_bulk_mutation`). 압축의 입구 셋(`ensure_within`·`compact_now`·`force_fit`)은
  단계마다 잡고 요약 호출 동안은 놓는다(위 "압축의 세 단계"). history.jsonl 쓰기도 락 안이라 캐시 순서가 곧 파일 순서다. 재진입이라 잠긴
  메서드끼리 부를 수 있다(`commit_atomic` → `add`).
- **값 하나는 락 없이**: 위의 속성과 노브 setter 는 값 하나를 읽거나 바꿀 뿐이라 락을 잡지 않는다 — 락 안에는 세션 파일 쓰기(덧붙이기,
  `record_on_media` 의 다시 쓰기)가 있어 이벤트 루프가 거기서 기다리면 웹이 멈춘다. 한 걸음 늦은 값은 볼 수 있어도 찢어진 값은 없다.
- **행동과 관찰은 한 덩어리**: `dispatch._append_observation` 은 assistant 레코드와 그 관찰을 `commit_atomic` 한 번으로 붙인다 — 사이에 다른 스레드의
  레코드가 끼지 않고, 읽는 쪽은 짝 없는 행동을 보지 않는다. 혼자 서는 레코드(질의·종결·중단 기록)는 `add` 다.
- **레코드는 저마다 다른 객체**: `add`·`commit_atomic` 에 넘기는 레코드는 하나하나 다른 dict 다 — 이미 붙인 것을 다시 붙이지 않는다. 압축 커밋은
  요약하는 동안 캐시가 바뀌어 자리로는 가릴 수 없으므로 내보낼 레코드를 동일성으로 가린다 — 같은 객체가 두 자리에 있으면 남길 자리까지 빠진다.
- **fork**: `fork_context_to` 의 복사가 락 안이라 history.jsonl 과 compaction.json 이 한 시점의 것이고, 부모가 덧붙이던 줄의 반쪽을 가져가지 않는다.
- **레코드의 턴**: 턴에 속한 런(`LoopConfig.origin_turn`)은 `turn_scope(origin_turn)` 안에서 돈다(`AgentLoop.run`, 루프 밖 명령은
  `try_dispatch_agent_or_skill` — 둘 다 `origin_turn_scope` 로, 턴이 없으면 ctx 를 건드리지 않는다). 그 구간에서 그 스레드가 붙이는 레코드에
  `origin_turn` 이 붙는다(`add` 가 레코드에 달고 history 에는 `turn` 바로 뒤에 쓴다 — 재개한 캐시도 같은 키를 든다) — 값은 스레드별
  (`threading.local`)이라 여러 턴이 한 ctx 에 써도 섞이지 않는다. 모델 메시지에는 실리지 않는다. 턴 없는 레코드(직렬)에는 키가 없다.
- **턴의 칸** (`_TurnSlot`): 한 ctx 를 여러 턴이 함께 쓸 때 서로 덮으면 안 되는 것 — `turn`(LLM 턴 번호, `set_turn`), 노브 꼬리(`set_session_state`),
  그 턴이 마지막으로 붙인 서수(`own_last_ordinal`), 루프가 붙이는 콜백(`set_compactor`·`set_describer`·`set_recorder`·`set_open_requests`) — 는
  부른 스레드의 칸에 있다. 턴 구간이 열려 있는 동안 그 턴의 칸이 서고(같은 턴의 구간이 여럿이면 하나를 같이 쓰고 마지막이 닫힐 때 거둔다),
  턴 밖의 일은 ctx 의 칸 하나(`_slot`)를 쓴다 — 직렬은 그것뿐이다. 턴에 속한 루프는 런이 그 턴 구간을 연 뒤에 붙는다(`AgentLoop._attach_ctx`,
  턴 없는 루프는 세울 때). 그래서 한 턴의 압축은 그 턴 루프의 요약기·설명(그 루프의 호출별 상태와 정지)·기록기를 쓴다. 루프가 없는 턴(턴을
  연 `/compact`)은 직렬처럼 마지막으로 끝난 루프의 것을 쓴다 — 새 칸은 ctx 의 칸에서 그 배선을 물려받고, 루프가 배선을 붙인 칸은 거둘 때 그
  배선을 ctx 의 칸에 남긴다(돌고 있는 다른 턴의 것은 빌리지 않는다). 압축 핀만은 열린 칸
  모두의 열린 요청이다(`_pinned_indices` — 캐시는 함께 쓰므로 다른 턴의 미답 요청 원문도 자르지 않는다. 다른 턴의 장부는 목록을 한 번에 복사해
  읽는다, `Ledger.request_ids`). 매체를 다시 보는 도구 이름(`set_media_viewers`)은 ctx 에 하나다.
- **턴의 레코드만**: 레코드 뒤에 그리는 카드(관찰·중단 기록·받은 우편·장부 행)의 서수는 `own_last_ordinal` 이다(`last_ordinal` 은 누가 붙였든
  마지막 것). `records_since` 는 부른 턴의 레코드만 돌려준다(턴 밖이면 턴 없는 것 — StaleGuard 가 턴 끝에 읽는 것). 개입 접기는 개입을 남긴 턴의
  것이다 — live(`fold_resolved_interventions`)는 아직 열린 다른 턴의 개입(그 모델이 다음 호출에서 읽을 교정)을 남기고, 부른 턴과 끝난 턴의
  것은 접는다. 함께 접는 직전 실패 emission 은 그 개입과 같은 턴의 것일 때만이다. 재개(`fold_resolved_intervention_indices`)는 열린 턴이
  없으니 모두 끝난 턴의 것으로 보아 뒤에 해소하는 레코드가 있는 개입을 접는다. live 는 접기가 불릴 때(성공 직후·새 개입 직전)만 접으므로 재개와
  같은 뷰는 열린 턴이 모두 닫히고 그 뒤 다음 접기가 돈 뒤다 — 그 전까지 live 는 성공 없이 끝난 턴의 남은 쌍을 들고 있다(그 턴이 열려 있는 동안
  다른 턴이 성공했으면 재개는 그 쌍을 이미 접는다). 직렬은 모두 턴 없는 것이라 거르는 것이 없다.
- **파일 덧붙이기**: `fsio.append_line` 은 같은 파일로의 덧붙이기를 **프로세스 안에서** 차례로 한다 — 경로(`abspath` 후 `casefold`)를 해시해 락
  64개 중 하나에 걸고, 여는 것부터 닫는 것까지를 그 안에서 한다. `O_APPEND` 한 번 쓰기가 원자적이지 않은 WSL 의 `/mnt/<드라이브>`·Windows 에서
  여러 스레드의 줄이 섞이거나 사라지지 않게(깨진 줄은 `load_records` 가 소리 없이 버린다). 프로세스 사이는 막지 않는다 — 세션 하나는
  프로세스 하나다. history.jsonl·turns.jsonl·failures.jsonl·verbose.jsonl·concurrency.jsonl·scopes.jsonl 이 이 길로 쓴다.
- **락 순서**: 부수효과 관문(§6.7) → ctx `_lock` → 렌더러 `_lock` → `fsio` 덧붙이기 락. 앞의 것을 쥔 채 뒤의 것을 잡을 수는 있어도 거꾸로는 없다.
  관문 구간은 ContextManager 를 만지지 않는다(도구는 `RunContext` 만 받고 관찰은 놓은 뒤 기록한다). ctx 락 안에서 부르는 것 — 렌더러(모델 시점·
  매체 표시·현재 스코프·카드 묶기), 압축 핀의 열린 요청 조회(`Ledger.pin_ids` → 레지스트리 `_cv`) — 은 어느 것도 자기 락을 쥔 채 ctx 의 잠긴 메서드를
  부르지 않는다. 요약·설명 호출, 압축 진행 알림, 압축의 turns.jsonl 기록은 ctx 락 밖이다. 렌더러는 자기 락을 놓은 뒤에 ctx 를 읽고(`prompt_scope_info`·`_finalize_prompt_scope` 는 값
  하나, `replay_from_history` 는 락 밖), 레지스트리는 `_cv` 안에서 값 하나만 읽는다. `fsio` 락 안에는 열기·쓰기·닫기(실패 때 `mkdir`)뿐이다.

#### 세션 파일 구조 (`session/store.py`)

```
.agent-cli/sessions/{session_id}/
├── session.jsonl            ← 한 줄 메타 (id·workspace·updated_at, 있으면 title·endpoint — 서버 이름, §8.0)
├── history.jsonl            ← main 대화
├── compaction.json          ← 압축 상태(요약·파일 목록·dynamic_start_index)
├── turns.jsonl · failures.jsonl · verbose.jsonl   ← §7.6·§7.7
├── concurrency.jsonl        ← 동시성 계측(`--concurrency-metrics` 일 때만, §7.8)
├── memory.jsonl             ← 세션 메모리
├── agents/<key>/            ← 에이전트(run·spawn) — history.jsonl·conversation.jsonl
├── skill_<name>_<hash>_<ts>/← 스킬 런
└── harness/<job>/<label>/   ← 하니스 작업 (세션 대화가 아니다)
```

fork 모드 서브에이전트는 부모의 history.jsonl 과 compaction.json 을 복사해 resume 한다 — 부모가 마지막으로 본 요약과 그 뒤 기록(`ContextManager.fork_context_to`).

---

## 6. 도구 시스템

### 6.1 등록된 도구

`tools/registry.py::_ALL_TOOLS` 의 순서 그대로다. 인자는 각 `Tool.parameters` 가 주인이다 — 모델이 받는 설명은 `python -m agent_cli.prompts.inventory` 로 본다.

| 도구 | 모듈 | 광고 조건·비고 |
|------|------|----------------|
| `read_file` | `tools/read_file.py` | 해시라인 읽기 — 줄 범위·`search`·`stat` |
| `edit_file` | `tools/edit_file.py` | 해시라인 편집 — `op` = replace·append·prepend·delete |
| `write_file` | `tools/write_file.py` | 생성·덮어쓰기, 결과는 해시라인 |
| `code_index` | `tools/code_index.py` | 지연 설명 |
| `view_image` | `tools/view_image.py` | `vision` — 모델이 이미지를 볼 때만 |
| `view_video` | `tools/view_video.py` | `video` — 모델이 영상을 받을 때만(models.json `video_input`) |
| `shell` | `tools/shell.py` | 전경 실행 또는 `background` 작업(`jobs.py`) |
| `fetch` | `tools/fetch.py` | 지연 설명 |
| `browser` | `tools/browser_tool.py` | 지연 설명 · `browser` — playwright 가 있을 때만 |
| `monitor` | `tools/monitor_tool.py` | 지연 설명 |
| `schedule` | `tools/schedule.py` | 지연 설명 |
| `snapshot` | `tools/snapshot_tool.py` | 지연 설명 · `snapshot` — 저장소가 섰을 때만 |
| `history` | `tools/history.py` | 지연 설명 — 세션 기록을 SQL 로 |
| `memory` | `tools/memory_tool.py` | 지연 설명 |
| `ask` | `tools/virtual.py` | 가상 · `ctx` |
| `message` | `tools/virtual.py` | 가상 · 지연 설명 · `message_handler` — main·에이전트 모두(요청·통지) |
| `reply` | `tools/virtual.py` | 가상 · 지연 설명 · `questions` |
| `agent` | `tools/agent_tool.py` | 지연 설명 — 모드 run·spawn·status·resume·kill, 실행은 `subagent/agent_modes.py::tool_agent`(run 은 `subagent/run_agent.py`) |
| `run_skill` | `tools/virtual.py` | 가상 · `skills` — 실행은 `loop/skill_invoke.py` |
| `wait` | `tools/virtual.py` | 가상 · `wake` · 강제 탑재 — 깨울 것이 있으면 제자리에서 기다린다. 없으면 닫지 않은 것(`r-`·`u-`)이 있을 때 거절, 없을 때 작업 구간을 끝낸다 |
| `tool_help` | `tools/tool_help.py` | `deferred` — 지연 도구가 남은 루프에만 |
| `complete` | `tools/virtual.py` | 가상 · 항상 포함(`_ALWAYS_INCLUDE`) |

MCP 도구는 `mcp/adapter.py` 가 `Tool` 로 감싸 `TOOLS` 에 등록한다.

**효과 인텐트**(§4.4): 경로 단위 — `read_file`·`view_image`·`view_video` 는 `FILE_READ(path)`, `write_file`·`edit_file`(줄 삭제 포함)은 `FILE_WRITE(path)`, `fetch` 는 `download_to` 가 있으면 `FILE_WRITE(download_to)` 이고 없으면 `NON_WORKSPACE_OR_COMPOSITE`(바이너리 자동 저장 `.agent-cli/tmp/downloads/` 는 하니스 임시 자리라 분류 밖 — 이름은 `fsio.reserve_first_free` 로 잡는다). 작업공간 전체 읽기 — `code_index` 는 `WORKSPACE_READ`(질의마다 증분 갱신이 색인 대상 파일을 훑어 경로를 미리 모른다; 배타가 아니다). 작업공간 배타 — `shell` 은 `SHELL`(경로를 추측하지 않는다), `snapshot`·`browser` 는 `UNKNOWN_WORKSPACE_EFFECT` 를 명시하고(`browser` 는 작업공간에 쓰지 않지만 지금 페이지가 로컬 파일인지 인자로 알 수 없다), MCP 도구는 기본값으로 같다. 경로가 비어 있으면 `FILE_*` 도 배타다. 나머지(`monitor`·`schedule`·`history`·`memory`·`tool_help`·가상 도구·`agent`)는 `NON_WORKSPACE_OR_COMPOSITE` 다. `tests/test_effect_intent.py` 가 모든 내장 도구의 선언을 강제한다.

### 6.2 agent 프로파일 로딩

`agent` 의 `profile` 은 `subagent/profiles.py` 가 찾는다 — run 과 상주(`spawn`)가 같은 카탈로그를 쓴다.

```
검색 경로 (우선순위 순):
  1. .agent-cli/agents/{name}.md     (프로젝트)
  2. agent_cli/agents/builtin/       (패키지 내장)

frontmatter: description · allowed-tools · model · hooks · disable-model-invocation · auto-spawn(상주 전용)
본문: 시스템 프롬프트의 Role 을 대신한다
```

하니스 작업 프로파일(`agents/harness/`)은 이 카탈로그 밖이다(`harness/jobs.py`).
op 에 준 `tools`·`model` 이 프로파일 값보다 우선한다(`subagent/runner.apply_role_overrides`).

run 은 레지스트리의 에이전트다(값 `ends_after_task`, docs/agent-engine/DESIGN.md). `agent` 의 모든 모드가 `tool_agent`
(`subagent/agent_modes.py`)의 모드 표로 가고, run 은 `subagent/run_agent.py` 가 거부 판정(`subagent/delegation_checks.py`) →
`AgentRegistry.spawn(ends_after_task=True)` → 과제 요청(`request`, 요청자 = 부른 루프의 주소) 순으로 띄우고 **바로 돌아온다**.
결과는 그 에이전트의 회신이다 — 답은 `reply` 하나, 없이 끝나면 런 끝 정리가 "답하지 않았다" 는 사실 문장으로 그 요청을 닫는다(런의 결과는 가지 않는다). 런이 `complete` 로 끝나면 워커가 내려온다(dead, 채널은 회색) — 받아들여진 `wait` 는 그 자리에서 기다렸다 깨어 계속하고(닫지 않은 것도 깨울 것도 없는 `wait` 는 런을 끝내 내려온다), 런 중간의 `reply` 는 끝이 아니다.
깊이·순환은 호출자(`loop.kind.Caller`)의 것으로 센다 — 에이전트가 띄운 에이전트는 한 단계 깊다(`AgentInstance.caller_runtime`).
정지(docs/agent-engine/DESIGN.md §2.3): 에이전트마다 런의 정지(■ — `AgentRegistry.stop_run`, `ResidentLoop.start` 가 런마다
`agent_stop.LinkedStop` 을 세운다 — 평생 정지와 세션 종료(main 상자의 닫힘)도 본다)와 평생 정지(✕ — `kill`, 세션 종료)가 따로다. 부른 런의 정지에는 묶이지 않는다(방 ■·Ctrl+C 한 번은 main 만).
사람·모델이 멈추면 그 에이전트가 빚진 상대 모두에게 stopped/removed 회신이 간다 — 무엇을 누구에게는 `agent_stop.STOP_RULES` 한 장,
보내는 것은 레지스트리(`answer_debts_as_stopped` — 런의 정리에서, `_answer_after_stop` — 워커가 죽을 때).

우편 장부의 열린 r 줄이 장부의 "기다리는 회신"(`Ledger.awaited` → `AgentRegistry.awaited_replies`)이다 — 요청이 받은편지함에 들어갈 때
열리고, 회신 배달과 한 구간에서 닫힌다(갚음·답 없음 회신·정지 회신·줄 선 요청의 회신). 받는 쪽이 멈추는 중이어도 센다 — 회신 없이
닫히는 것은 세션 종료뿐이다. 남아 있으면 `complete` 가 되돌아온다. 받아들여진 `wait` 는 어느 루프에서나 런을 끝내지
않고 제자리에서(`dispatch._wait_in_place` 하나) 회신·메일·작업과 모니터의 보고·체크인을, main 은 사람 입력(`runtime.wait_for_human_words`,
run 은 터미널 줄도 — 대기 중 친 `/`·`@` 명령은 그 자리에서 라우팅하고 깨우지 않는다)도 기다린다. 깨면 새 구간(`_begin_segment`)이다.
회신·통지 메일은 장부 항목을 만들지 않는다(`loop/core.py::is_reply_or_notice` — 회신은 기다리던 항목을 닫을 뿐, 통지는 읽으면 끝);
요청만 받는 쪽에 빚을 만든다.

**턴** (docs/parallel-turns/PORT_DESIGN.md F6·F7, D1·D2·D2-b): 런은 자기가 속한 턴(`LoopConfig.origin_turn` ← `Start.origin_turn`,
id 는 `t-N`)을 든다 — 비면 턴 없이 돈다. 턴은 이 길로 다닌다: 런 → 호출자 `Caller.origin_turn`(루프 안 `from_loop`, 루프 밖 `@agent`·
`/skill` 은 `main_session`) → 요청(`message` 핸들러·`agent` 도구의 과제·run, `AgentRegistry.request(origin_turn=)`) → 받은편지함 항목의
`origin_turn` → 봉투 머리 `Envelope.origin_turn` → 장부 줄 `Row.origin_turn`. 사람에게 건 질문(`QuestionPort.ask` → `register_question`)과
확인(`confirm.ask_person` → `ask_confirm`)도 묻는 런의 턴을 그 줄에 적는다 — 엔진이 묻는 것(`ask`·진전 없음 확인)도 도구가 여는
확인(`shell`·`_confine`·`monitor` 의 명령 확인 — 런의 소유자에서 `constants.turn_of`)도 런의 턴을 넘긴다. 질문
(`QuestionPort.ask`)·확인(`confirm.ask_person`)의 `origin_turn` 은 기본값이 없다 — 묻는 자리마다 턴을 정한다. 회신·답은 갚는 길(`reply`·답 없음·정지·지워지는 요청에 먼저 보내는 회신·사람의
답)과 무관하게 배달될 때 창구가 그 줄의 턴을 머리에 단다(`PostOffice._with_origin_turn` — `deliver`·`pay`·`end_run`·`answer`). 줄이
사라진 회신은 턴이 없다.

턴의 칸은 창구가 우편과 한 락 아래 든다. 열린 턴마다 소유자가 하나이고 한 소유자의 열린 턴은 하나다. 봉투는 소유자의 열린 턴에
간다: 남의 열린 턴에 보낸 말(`Envelope.joins` — 아래)은 그 턴, 턴이 적힌 봉투는 그 턴의 소유자(끝난 턴이면 그 소유자의 다음 턴), 아니면 만든 쪽이 머리에 적은 `Envelope.turn_owner`(사람의
말 — `MainInput.enqueue` 가 접속 `conn_id`, 없으면 주소를 적는다; 예약 발화는 비운다), 둘 다 없으면 시스템(`SYSTEM`) — 모니터·예약
발화·사망 통지·턴 없는 요청의 회신·줄이 사라진 회신·잊은 턴의 회신. 창구는 소유자를 같다/다르다로만 비교한다. 턴을 여는 것은
`PostOffice.next_turn` 하나다: 어느 열린 턴에도 가지 않는 첫 깨우는 봉투가 그 소유자의 턴을 연다(열린 턴이 상한이면 하나가 닫힐 때까지
기다린다 — 시스템 턴도 센다). `turns.TurnRegistry` 가 그 위에 id(공유 카운터의 `t-N`, 재개는 기록의 `origin_turn` 에서 잇는다 —
`item_ids.observe_records`)와 상한을 얹는다(`open_next`·`close`·`open_turns`). 턴은 저장하지 않는다 — 재개한 장부는 비어 있다.
`close_turn` 은 장부의 줄·줄 선 봉투가 더 가리키지 않는 끝난 턴을 잊는다.

남의 턴에 보낸 말(`POST /api/input` 의 `join` → `MainInput.enqueue(join=)`)은 `Envelope.joins` 에 그 턴을, `turn_owner` 에 보낸 사람을 든다.
줄에 선 봉투의 `joins` 는 늘 열린 턴이다: `deliver` 가 아닌 것을 거절하고(`TurnError`), `close_turn` 이 턴을 닫는 그 락 안에서 줄에 남은
봉투의 `joins` 를 지운다(`Postbox.end_joining`) — 그 뒤로는 보낸 사람의 보통 말이라 그의 턴이 받는다. `origin_turn` 을 쓰지 않는 까닭도
이것이다: 그 머리의 봉투는 턴이 끝나면 그 **턴의** 소유자에게 간다. 턴이 흡수한 남의 말은 `PostOffice.joined_words(addr, turn_id)` 가 준다.
그 말의 레코드는 말머리(`[bob, into ann's turn]: …` — `speaker_name.speaker_label`, 턴의 이름은 `turn_name`)와 필드 `into` 에 받은 턴을 댄다 — 대화를
나눠 쓰는 다른 턴, 보낸 사람 자신의 턴까지 누구의 일인지 읽는다. 말머리를 떼는 쪽(재생·검색 글)은 `into` 로 같은 말머리를 지어 뗀다.

흡수와 도착 조회는 턴을 고를 수 있다: `PostOffice.absorb(addr, origin_turn=)`·`arrivals(…, origin_turn=)` 은 그 열린 턴에 가는 것만 —
그 소유자의 말과 그의 턴 앞으로 온 우편, 시스템 턴이면 무소유 우편 — 보고 꺼낸다(열린 턴이 아니면 `TurnError`); 턴을 고르지 않으면
전부다. 루프는 런의 턴으로 묻는다: 흡수 `kind.intake(origin_turn)` → `Mailbox.take(origin_turn)`(main 은 `AgentRegistry.absorb_main`),
`wait` 의 도착 판정·제자리 대기 `Mailbox.arrivals`·`wait(origin_turn=)` → `AgentRegistry.arrivals_for`·`arrived_for`. 턴은 main 의
상자만 가른다 — 에이전트·private·스킬 런의 상자는 런 하나의 것이라 턴을 받고 보지 않는다. 스킬 런은 호출자의 턴을 물려받는다
(`SkillLoop.start`) — 스킬 런은 main 의 메일을 흡수하지 않지만 호출자의 주소로 요청하므로, 그 회신이 부른 턴으로 돌아간다.

턴이 든 것: 턴이 꺼낸 봉투와 집은 줄은 그 턴이 든다(`Postbox` 의 든 봉투와 `Row.held_by` — 턴을 연 봉투, 흡수한 봉투, 봉투 없이 적은 빚
`AgentRegistry.note_owes(origin_turn=)`). 런 끝(`PostOffice.end_run(origin_turn=)` ← `AgentRegistry.run_ended`)은 그 턴이 든 줄만 닫고
그 턴이 든 봉투만 비운다. 빚 목록(`reply_debts`·`QuestionPort.debts`·`Ledger.debts`)과 갚기(`QuestionPort.reply`)도 런의 턴이 든 빚만
본다 — 레지스트리의 빚·런 끝 API(`note_owes`·`reply_debts`·`reply_facts`·`run_ended`·`end_run`·`answer_main_debts_as_stopped`),
창구의 `end_run`·`owed_by`·`open_confirm`, 질문 포트의 `debts`·`reply`, `Ledger.bind_questions` 의 `origin_turn` 은 기본값이 없다. 턴이
없는 쪽은 `""` 를 적어 넘긴다 — 에이전트와 직렬 main(`MainActor`). 한가함도 턴별이다: `next_turn` 이 열린 턴 없이 기다리는 동안 상자는 한가하고, 줄 선 봉투
하나에 대해서는 열린 턴이 있으면 그것을 받을 턴이 열려 있지 않은가, 열린 턴이 없으면 상자의 한가함이다(`PostOffice.idle_for` — main 에게
가는 메일을 레지스트리가 배달할 때마다 배달 구간에서 읽는다: 그 메일이 새 런·턴을 여는가). 턴 없는 런(직렬)은 빈 턴 `""` 으로 같은 길을 간다.

거절 계약(`web --concurrency-contract reject`)은 직렬 펌프 그대로이고 말이 들어오는 자리만 다르다: `WebServer(refuse_when_busy=)` 가
`MainInput.enqueue(only_if_free=True)` 로 넣고, 그 함수는 창구의 락(`PostOffice.cv`) 한 구간에서 main 이 비었는지 묻고(`would_wait` — 도는 런이 있거나
깨우는 봉투·말이 이미 섰는가) 번호를 떼어 배달한다. 비지 않았으면 번호도 봉투도 없이 `RoomBusy` 이고 `/api/input` 이 `409` 로 답한다. 도는 런은
`next_run` 이 봉투를 내준 때부터 펌프가 다시 물을 때까지다.

턴을 여는 것은 펌프다(`pump.TurnsActor`, `SessionSpec.parallel_turns` 가 1 이상일 때 — `web --concurrency-contract parallel` 이
`--max-concurrent-turns` 를 상한으로 세운다. 기본과 `run` 은 직렬 `MainActor`). 펌프 스레드는 `MainInput.wait_to_open_turn`(→
`TurnRegistry.open_next`)으로 턴과 그것을 연 봉투를 받아 바쁨을 알리고 그 턴의 스레드를 띄운다. 턴의 스레드는 `origin_turn_scope` 안에서
표면의 턴 묶음(`PumpSurface.turn_began`·`turn_ended` — 웹은 그 스레드의 렌더러 스코프 하나, run 은 없음)을 열고 그 안에서 말풍선을 낸 뒤
그 턴의 일을 한다 — 명령이면 그 턴의 정지와 턴으로 라우팅하고(표면
`route(…, stop=, origin_turn=)`), 아니면 런(`Start.origin_turn` = 턴 id)을 돌리고 그 턴의 끝 정리(`_settle` — 정지 회신·답 없음 회신은
그 턴이 든 빚만)를 한 뒤, 어떻게 끝나든 턴을 닫는다. 런 도중 턴 경계에서 흡수한 명령도 그 턴의 정지로 간다(`TurnsActor.route`). 정지는
턴마다 자기 플래그(`agent_stop.LinkedStop` — 엔진이 스스로 세우는 정지는 그 턴만)이고 그 플래그는 방의 플래그와 main 상자의 닫힘을
함께 본다. 표면은 턴 묶음을 열 때 그 플래그를 받는다(`turn_began(turn, opened, stop)` — 웹은 턴 하나의 정지에 건다). 방의 플래그는
표면(■·Ctrl+C)과 main 상자(닫기)에 걸린다 — 방 전체의 정지다. 이미 선 방의 플래그는 새 턴에 물려주지 않는다. 멈춘 턴의 정지 회신이
받는 쪽을 깨우는가는 그 턴의 플래그가 정한다(`AgentRegistry.quiet_stops` — 위 "정지는 턴 경계에서"). 턴 스레드를 띄우다 실패하면 펌프가
그 말풍선을 내고, 그마저 실패해도 시작의 실패를 그대로(그 원인·문맥 그대로) 던진다 — 말풍선의 실패는 표면의 오류 길(`run_failed`,
웹은 화면에 알린다)로 따로 알리고, 표면이 받지 않으면 시작의 실패의 비어 있는 문맥(`__context__`)에 단다(`_echo_after_failure`).
열린 턴이 하나도 없을 때(방이 조용해질 때) 방의 플래그를 풀고, 그동안 끝난 런들을 한 구간으로 감사하고(`SessionAuditor.runs_ended`),
표면에 한가함을 알린다. 표면이 삼키지 않은 턴의 예외(턴의 일, 턴 닫기)는 main 상자를 닫아 다른 턴과 펌프를 끝내고, 턴이 모두 끝난 뒤
펌프가 처음 것을 다시 던진다. 펌프 자신의 예외(턴 열기의 실패·Ctrl+C)는 열다 만 턴을 닫고 main 상자를 닫은 뒤, 돌던 턴이 모두 끝나기를
기다려 다시 던진다 — 남는 턴 스레드는 없다. 턴은 그 스레드와 펌프 가운데 먼저 쥔 쪽 하나가 맡는다(턴마다의 `claim`): 스레드는 첫 일로
쥐고, 펌프는 스레드를 띄우다 실패했을 때만 쥔다 — `start()` 를 기다리는 동안 Ctrl+C 가 들어 스레드가 이미 쥐었으면 펌프는 그 스레드를
기다리고, 펌프가 쥐었으면 턴을 닫는다(그 스레드는 돌더라도 쥐지 못해 아무것도 하지 않고 끝난다). 턴을 닫는 순서는 창구의 턴
(`MainInput.close_turn` — 턴 수가 바뀌었다고 표면에 알린다) → 그 턴의 체크인 기억(`AgentRegistry.drop_mailbox(턴 id)`) → 액터의 정지 칸이다 —
방이 한가하다고 알릴 때 창구에 열린 턴이 없다.

턴의 소유(C8): 런의 소유자는 `constants.run_owner` 하나다 — main 의 턴에 속한 런(그 턴에서 부른 스킬 런도)은 그 턴 id, 그 밖은 루프의
주소(`LoopConfig.run_owner`). `RunContext` 는 그 소유자(`owner`)를 든다(런의 턴은 거기서 나온다 — `constants.turn_of`) — 도구가
여는 확인의 묻는 쪽, 부수효과 락의 보유자, 동시성 계측(`concurrency.jsonl` 의 `lock`·`stale_write`)의 `owner` 가 그 이름이다. 직렬은
턴이 없어 `main` 그대로다.

턴보다 오래 사는 일은 사람의 것이다: 런이 띄운 작업(`shell` 의 백그라운드·남은 프로세스 입양)과 모니터의 소유자는 런의 일 주인
(`RunContext.work_owner` ← `LoopConfig.work_owner` ← `Mailbox.work_owner` ← `AgentRegistry.work_owner`, 런의 소유자 `LoopConfig.run_owner` 로
묻는다 — 메일함의 주소가 아니다: 스킬 런의 메일함은 그 스킬의 주소지만 일은 호출자의 것이다)이다 — `constants.work_owner`:
턴에 속한 런이면 `main:<그 턴의 소유자>`(`PostOffice.turn_owner` — 런이 도는 동안 턴은 열려 있어 늘 풀린다; 시스템 턴이면 `main:system`),
그 밖은 런의 소유자 그대로다(직렬 `main`, 에이전트 `agent:<key>`). 그 보고와 체크인은 main 메일함에 턴 없이 그 사람 앞으로 간다
(`AgentRegistry.deliver`·`fire_checkin` — 봉투의 `origin_turn` 은 비우고 `turn_owner` 에 `constants.person_of_work` 의 사람): 그 사람의
턴이 열려 있으면 그 턴이, 없으면 그 보고가 그 사람의 다음 턴을 연다. 턴 id 는 작업의 주소가 아니다 — `deliver` 는 받지 않는다. 체크인의
턴을 창구가 잊었으면(사람을 모르면) 보내지 않는다. 그 사람의 다음 턴은 그 일을 본다 — 이번 턴 꼬리의 작업 목록(`render_tail`)·
`running`·`wait` 의 깨울 것(`wake_items` — `wake.turn_work_owner`)·체크인(`wait_checkin`)·StaleGuard 의 작업 판정(`harness_work_running`)·
📋 띠(`Renderer.open_items(owner=)`)가 모두 일 주인으로 묻는다. 다른 사람의 턴은 보지 않는다. `wait` 의 깨울 것도 런의 소유자로 묻는다 — `Mailbox` 의 `accept_wait`·`wake_sources`·`parked_debtors`·`debts_to`·
`awaited`·체크인·기다림 표시는 런의 턴을 받고, 레지스트리의 사본(`AgentRegistry.wake_facts`)은 main 의 줄을 그 줄의 턴으로 적는다(요청·
질문은 건 턴 `origin_turn`, 빚은 든 턴 `held_by`, 에이전트가 든 main 의 요청은 그 봉투의 턴). 요청자가 사라졌다는 통지
(`agent_stop.close_debts_owed_to`)는 그 빚을 든 턴 앞으로 간다. 예약은 시스템 턴만 깨운다(`wake.schedule_wakes` — `WakeFacts.turn_owners`
에서 소유자가 `SYSTEM` 인 턴). 모델이 읽는 글에서 턴은 `main` 이다(`wake.shown_owner`·`wake_name`, 락의 이름표 `Hold.label_for` — 다른 턴이
읽으면 `another turn of main`). StaleGuard 의 확인은 런의 소유자로, Hint 는 그것을 물은 턴 앞으로 간다(`MainInput.enqueue(origin_turn=)`). 장부의
기다리는 회신과 열린 질문(`QuestionPort.awaited`·`open_questions` ← `Ledger`)도 런의 턴으로 읽는다. 턴 id 는 재개 뒤 다시 나올 수 있지만
(`turns` 머리말) `concurrency.jsonl` 에 적힌 턴은 모두 history 에도 있다 — 턴은 도구가 돌기 전에 query 레코드를 적고 재개가 history 에서
카운터를 잇는다.

제자리 대기의 사람 입력도 런의 턴 것이다(`runtime.wait_for_human_words`·스킬의 `commands_during_nested_wait` — `(timeout, *, origin_turn)`):
그 턴이 받을 사람의 말(`PostOffice.words_for` — 병렬 턴이면 그 소유자의 말)만 깨우고, 그 가운데 명령은 그 턴 안에서 라우팅한다(펌프의
`route` — 그 턴의 정지로). 다른 소유자의 말은 보지 않는다 — 그의 턴이 받는다(펌프가 연다). 런이 모두 턴인 상자(`PostOffice.use_turns` —
`TurnRegistry` 가 세운다)에서 턴 없는 런(에이전트 안의 스킬)은 아무 말도 받지 않는다. 그래서 병렬에서 턴 `""` 가 드는 줄은 생기지 않는다.

### 6.3 run_skill 결과

`SkillLoop`(`skills/executor.py`)이 호출자 세션 아래 `skill_<name>_…/` 에 돌고 결과를 result.md 로 남긴다.
- 도구: `skill.allowed_tools ∩ 호출자 도구` (공통이 없으면 거절, 스킬에 제한이 없으면 호출자 범위)
- 역할: 호출자의 역할
- 깊이: 호출자 +1 — 스킬→스킬 재귀도 깊이가 막는다
- 채운 글이 비면(인자 없이 부른 `$ARGUMENTS` 만의 스킬) 돌지 않고 거절한다 — `Skill "<name>" cannot run: …`
- 모델이 빈 결과로 끝내면 `Skill returned no result`, 예외는 `run_skill(<name>) failed: …`

### 6.4 Hashline 시스템 (`tools/read_file.py`)

```
원본 파일:             hashline 출력:
def hello():    →    1#VR:def hello():
    return "hi"      2#KT:    return "hi"

해시: zlib.crc32(줄, seed) & 0xFF → 2글자 태그 (알파벳 ZPMQVRWSNKTXJBYH 의 두 니블)
seed: 글자·숫자가 있는 줄 → 0, 없는 줄 → 줄 번호
```

편집(`edit_file`, 한 op = 한 편집):
```json
{"op": "replace", "pos": "2#KT", "lines": ["    return 'hello'"]}
{"op": "replace", "pos": "1#VR", "end": "2#KT", "lines": ["def greet():", "    pass"]}
{"op": "append",  "pos": "1#VR", "lines": ["    # 주석"]}
{"op": "prepend", "pos": "1#VR", "lines": ["# 헤더"]}
{"op": "delete",  "pos": "2#KT"}
```

- **같은 파일 묶음**: 연속된 같은 path 의 `edit_file` op 는 `ToolBridge.dispatch_edit_batch` → `apply_edits_batch_parts` 가 한 번 읽은 원본 기준으로
  모든 ref 를 풀고, 범위 겹침을 거부하고, 아래에서 위로 적용해 한 번 쓴다(all-or-nothing). 단건도 크기 1 의 묶음이다. 훅·이력 계약은 단건과 같다.
- **해시 불일치**: 오류에 그 줄 ±3줄(`_MISMATCH_WINDOW`)의 현재 내용과 새 ref 를 붙인다(`current_lines` — 남이 바꾼 파일 위의 `write_file` 거절이
  파일 전체를 같은 꼴로 보인다, §6.7). 자동 보정은 하지 않는다. ref 를 락 안에서 지금 내용과 맞춰 보므로 다른 루프가 바꾼 줄 위의 편집은 여기서 거절된다.
- **본 판본의 기록**(락이 켜졌을 때, §6.7): `read_file` 은 파일 전체를 내준 읽기(모드 없음·빈 파일)만 그 판본을 결과의 `ToolResult.versions`
  (`effect_lock.shown`)로 싣는다 — 기록은 브리지가 관찰을 만들며 본문이 잘리지 않았을 때만 한다(§6.7). 범위·`search`·`stat` 은 일부라 싣지 않는다
  (앞서 본 판본을 덮어 일부 밖의 변경을 가리지 않게). 지문과 보여 준 글이 같은 판본이도록 바이트로 한 번
  읽고 `read_file.decode_text`(`read_text` 와 같은 줄끝 풀이)로 푼다. `write_file`·`fetch` 의 `download_to` 는 쓴 뒤의 판본을 적는다. `edit_file` 은
  고치기 전의 파일이 그 루프가 적은 판본이었을 때만(`effect_lock.knows`) 쓴 뒤의 판본으로 옮긴다 — 남이 바꾼 판본 위의 편집은 ref 밖의 줄을 그 루프가
  본 적이 없다.
- **줄째 붙여 넣은 ref**: `pos`/`end` 가 `67#YB:def f():` 처럼 한 줄 전체면 콜론 앞 `LINE#HASH` 만 취한다(`_parse_ref`).
- **변이 후 echo**: write_file·edit_file 은 diff 뒤에 바뀐 구간 ±3줄의 새 해시라인을 붙인다(`_change_echo.render_change_echo`, 상한 `_MAX_REGION_LINES`) —
  read_file 왕복 없이 이어서 편집할 수 있다.
- **이미지·영상**: `read_file` 로 연 그림·영상은 도구를 바꾸는 층(`loop/reroute.py`)이 그 종류의 `view_image`·`view_video` 호출로 바꾼다(그 도구가 루프에 있을 때).

### 6.5 Tool Output 전달 방식

도구 출력은 잘리지 않고 그대로 관찰이 된다(shell 포함). 예외는 과대 출력 하나다 — 관찰이 `oversized_cap` 을 넘으면
본문 대신 over-cap 관찰(전문은 파일로, 발췌와 좁혀 읽는 길)을 넣는다 (§5.4). 도구별 표면: `Tool.render_observation`·`Tool.apply_oversized_cap`·`Tool.render_oversized`.
컨텍스트 예산은 압축과 FIFO 가 맡는다. 출력을 줄이려면 도구 호출 자체를 좁힌다.

### 6.6 스키마 검증 (`tools/registry.py::validate_tool_input`)

1. 도구 존재 확인
2. `action_input` 이 문자열이면 dict 변환 시도
3. 필수 필드 확인(`missing_fields_message`)
4. 타입 검증 + 자동 변환(`_try_coerce`): `"30"` → `30`(integer·number), `{}`·`"x"` → `[…]`(array), `42` → `"42"`(string)

### 6.7 부수효과 락 (`tools/effect_lock.py`)

같은 작업공간을 main 과 상주 에이전트 스레드가 동시에 만진다. 락은 프로세스에 하나이고(프로세스 하나 = 작업공간 하나),
범위는 `run`·`web` 의 `--lock-scope` 가 시작할 때 한 번 정한다(`effect_lock.set_scope`, 기본 `off`).

- **요청 모드**: 인텐트(§4.4)에서 나온다. X(배타) — `is_exclusive` 인 인텐트, 하드링크 이름이 여럿인 파일에 쓰기, 락 키를 구하지 못한 경로.
  W(P) — 경로 쓰기, R(P) — 경로 읽기, 키 없는 R — `WORKSPACE_READ`(작업공간 전체 읽기). `NON_WORKSPACE_OR_COMPOSITE` 는 지나지 않는다. 범위 `workspace` 는 모든 요청을 X 로 만든다.
- **충돌**: X–X·X–W·W(P)–W(P)·W(P)–R(P). X–R 은 충돌이 아니다 — 읽기는 셸을 기다리지 않고, X 와 겹친 읽기는 그 X 의 이름표를 받는다.
  키 없는 R 은 어떤 W(P) 의 키와도 같지 않아 아무것과도 충돌하지 않는다 — 이름표는 경로 읽기와 같은 길로 받는다.
- **입장**: 대기열을 도착 순서로 훑어, 실행 중인 것과도 앞선 막힌 대기자와도 충돌하지 않는 요청을 들인다 — 먼저 온 충돌 요청을 앞지르지 못한다.
  읽기는 같은 경로의 쓰기가 실행 중이거나 다음 차례일 때만 기다린다(읽기가 아닌 이유로 막힌 앞선 W(P) 는 지나간다).
  실행 중인 읽기만 기다리는 W(P) 뒤에는 새 읽기가 선다.
- **락 키**: 도구가 여는 경로 그대로(프로세스 cwd 기준, `~` 를 펼치지 않는다) → `resolve(strict=False)` → NFC → `casefold`.
- **자리**: `ToolBridge._invoke_regular` 가 `_execute_tool` 한 번을, `ToolBridge.dispatch_edit_batch` 가 `apply_edits_batch_parts` 한 번을
  감싼다(묶음의 인텐트는 `edit_file` 의 것). `_invoke_agent` 는 지나지 않는다 — 자식 루프의 잎 호출이 각자 지난다.
  설정 파일의 훅 명령(`hooks_config` — `run_hooks`)은 `ToolBridge._run_config_hooks` 가 `SHELL` 인텐트로 감싼다 — 그 사건·도구에 돌 명령이
  있을 때만(`hooks.shell.matching_hooks`, `run_hooks` 가 도는 명령과 같은 판정). 도구의 보유와 겹치지 않는다: PreToolUse 의 보유는
  `_run_pre_hooks` 안에서 끝나고 도구가 따로 잡으며, Post 는 도구가 놓은 뒤 `_run_post_hooks` 가 따로 잡는다(묶음은 편집마다의 Pre 와 한 번의 Post).
  Python 훅(`HookRunner.fire`)은 락 밖이다. 브리지는 세 자리 모두 도구 이름(훅 명령은 사건 — `PostToolUse hook`)과 이 루프의 주인(`RunContext.owner`)을
  `hold(tool=…, owner=…)` 로 넘기고, 이름표는 `Hold.label_for(읽는 쪽)` 가 만든다 — 도구는 `` `shell` (main) ``, 훅 명령은 `` `PostToolUse hook` (main) ``.
  main 의 턴이 쥐었으면 그 턴 id 대신 `main` 이고, 다른 턴이 읽으면 `another turn of main` 이다(모델이 읽는 글에 턴 id 를 내지 않는다).
  범위가 `off` 면 브리지는 인텐트도, 훅 명령이 맞는지도 계산하지 않는다. 정지는 줄 서기 전·기다리는 동안·들어간 직후에 본다. 멈추면 그 호출은 실행되지 않고
  (`STOPPED_WHILE_WAITING`) PreToolUse 뒤 정지와 같은 계약이다 — 실행 기록·PostToolUse·이력을 남기지 않는다. PreToolUse 훅 명령이 기다리다
  멈춰도 같다(같은 문구, 막힌 호출로 돌아간다 — 같은 파일 묶음은 막힌 반환 한 곳이 까닭이 정지일 때(`PRE_HOOK_STOPPED` 포함) 조각마다 `stopped` 를 붙여 관찰이 정지가 된다). Post 훅 명령이 기다리다 멈추면 그 훅만 건너뛰고 결과·이력은 그대로다.
  X 와 겹친 읽기면 결과 끝에 `Hold.note` 한 줄(사람이 남긴 말보다 앞) — 문구는 `overlap_note` 가 고른다(경로 읽기는 "그 파일", 키 없는 읽기는 "파일들 … 다시 실행").
- **사람을 기다릴 때**: `ConfirmsMixin.ask_confirm` 이 `effect_lock.released()` 로 이 스레드가 쥔 것을 내려놓고, 답이 오면 큐 끝에 다시 선다.
  다시 서 있는 동안 정지되면 확인은 `STOPPED` 로 끝난다. `confirm.py` 는 `tools/` 보다 아래층이라 락을 모른다.
- **계측**: `--concurrency-metrics` 가 켜져 있으면 `hold` 가 요청마다 `_Times` 를 달고 단계(대기·보유·내려놓음)가 바뀔 때 시각 하나씩 적는다 —
  들임(`_admit_locked`)은 `_lock` 아래에서 시각만 적고, 처음 줄을 설 때의 대기열 길이와 막은 요청(`_pump_locked` 의 `arriving`)도 그 아래에서
  참조만 모은다. 줄은 `hold` 를 나가며 **놓은 뒤에** `concurrency_metrics.emit("lock", …)` 한 번으로 쓴다(§7.8) — 기록하는 동안 다른 요청이
  들어갈 수 있다. 대기열에 서기 전에 정지로 떠난 요청은 기록하지 않는다. 꺼져 있으면 요청의 `times` 가 `None` 이고 시각을 재지 않는다.
- **락 순서**: 이 관문이 가장 바깥이다 — 관문 안에서 도구가 잡는 락(렌더러의 `_lock`, 작업 표의 `JobRegistry._lock`, 쓰기 뒤 색인의 `code_index._BUILD_LOCK` 등)은
  모두 그 안쪽이다. 관문 구간에는 도구 실행이나 훅 명령 실행만 있고 ContextManager 를 만지지 않는다(관찰 기록은 놓은 뒤 — 전체 순서는 §5.4
  "동시성"). 관문을 쥔 스레드가 다시 관문을 요구하면 `RuntimeError` 다.
- **밖에 있는 것**: Python 훅(내장 스냅샷 훅의 체크포인트 포함), 훅 명령이나 `shell` 이 떼어 낸 프로세스(`shell` 의 백그라운드 작업 등) — 관문은 시작 호출만 덮는다.
- **남이 바꾼 파일 위의 덮어쓰기**: 관문은 호출 한 번의 진입만 정하므로 "읽고-생각하고-쓰기" 는 한 덩어리가 아니다. 범위가 `off` 가 아니면 두 기록으로
  `write_file` 의 덮어쓰기를 가른다.
  - **루프의 기록** `effect_lock.Seen` — 락 키 → 그 루프가 본(또는 만든) 판본의 지문(내용 바이트의 sha256). 루프의 종류에 하나다(`LoopKind.seen`,
    첫 런의 브리지가 설 때 `ToolBridge.__init__` 이 물어 만든다 — "시작한 뒤" 는 첫 도구 호출이 아니라 런의 시작부터다): 런마다 브리지는 새로 서지만
    대화는 런을 넘어 이어지므로 기록도 이어진다. 브리지가 `RunContext.seen` 으로 도구에 넘기고(`off` 면 `None` — 아무것도 적거나 묻지 않는다),
    관문의 세 자리에 `hold(seen=…)` 로 넘긴다. 스킬·하니스 작업·상주 에이전트는 각자 종류가 있어 기록도 각자다 — 스킬은 부른 루프의 주인(`owner`)을
    쓰지만 다른 루프다. 턴에 속한 런(`LoopConfig.origin_turn`)은 종류의 기록에서 갈라 낸 자기 기록을 쓴다(`Seen.fork` — 판본과 `since` 를 이어받은
    다른 루프, `ToolBridge.__init__`)·런이 끝나면 그 판본을 종류의 기록에 합친다(`Seen.join` — 같은 경로는 나중 것, `ToolBridge.turn_ended`). 같은
    대화의 동시 턴도 서로 "다른 루프" 라 한 턴의 쓰기가 다른 턴의 기록을 옮겨 낡은 덮어쓰기를 통과시키지 않는다. 앞서 끝난 턴이 `write_file` 로
    쓴 경로는 그 판본이 합쳐져 다음 턴에서 그대로 통과한다. 한 번 거절되는 것은 앞서 끝난 턴이 X(셸)를 낸 뒤, 이 턴의 기록에 판본이 없는(이어받지도
    읽지도 않은) 기존 파일의 첫 덮어쓰기다 — 그 X 는 다음 턴에게 남의 것이다(직렬에서는 같은 루프의 X 라 통과한다).
    쓴 쪽(`write_file`·`edit_file`·`download_to`)과 `write_file` 의 거절은 `effect_lock.saw` 로 바로 적는다 — 거절은 관찰이 잘려도
    적는다(안 그러면 캡보다 큰 파일은 다시 쓸 길이 없다). 읽기는 결과에 판본을 싣고(`ToolResult.versions`) `ToolBridge.observe` 가 본문을 자르지 않고
    내보낼 때만 `effect_lock.keep` 한다 — 결과 하나가 캡을 넘거나 턴 예산을 넘겨 발췌로 바뀌면 버린다(§6.5). 한 호출의 판본은 함께 남거나 함께
    버려진다. 한 루프의 도구 호출은 차례로 돈다(`TurnDispatcher` — "Ops run sequentially") — 결과에 실린 판본이 다른 호출의 것과 섞이지 않는다.
  - **관문의 기록** — W·X 가 `hold` 를 나갈 때(`_release(finished=True)`, 확인 동안의 `released()` 는 끝이 아니다) 일련번호와 그 루프(`Hold.loop`)를 적는다.
    경로마다(`_writes`) 그리고 X 전체(`_exclusive`)에 서로 다른 루프의 최근 `(번호, 루프)` 둘만 둔다 — "이 루프가 시작한 뒤(`Seen.since`) 다른 루프가
    끝냈는가" 에는 그것으로 답한다. 경로 수는 `WRITES_KEPT`(4096)를 넘지 않는다 — 넘치면 가장 오래 갱신되지 않은 경로를 버리고 그 번호를 바닥(`_floor`)으로
    올린다. 바닥보다 먼저 시작한 루프가 기록에 없는 경로를 물으면 남이 썼다고 본다. 바닥이 선 뒤 기록에 새로 드는 경로는 `(바닥, 루프 0 — 남)` 에서
    시작한다(버려졌던 경로인지 가릴 수 없다 — 묻는 루프 자신의 쓰기가 앞선 남의 쓰기를 지우지 않게). 쓰기 요청은 실제로 바꿨는지와 상관없이 센다.
    계측 줄에 경로는 없다.
  - **판정** `effect_lock.stale(seen, path)` — `write_file` 이 경로 게이트(확인이 락을 내려놓는다) 뒤, 쓰기 바로 앞에서 그 경로의 W 를 쥔 채 부른다.
    파일이 없으면 `""`. 루프의 지문이 있으면 지금 디스크와 비교해 다르면 `"changed"`. 없으면 관문의 기록에 그 경로의 다른 루프 쓰기나 다른 루프의 X 가
    `since` 뒤에 있을 때 `"blind"`. 거절은 아무것도 쓰지 않고, 지금 파일 전체를 `edit_file.current_lines`(해시 불일치와 같은 꼴)로 돌려주고, 보여 준
    판본을 그 루프의 기록으로 삼는다 — 다음 `write_file` 은 통과한다. 계측이 켜져 있으면 `stale_write` 한 줄(`owner`·`tool`·`reason`, §7.8).
    잡지 못하는 것: 검사와 쓰기 사이의 프로세스 밖 변경, 루프가 읽은 적 없는 파일의 프로세스 밖 변경. 지나치게 잡는 것: 대소문자만 다른 두 이름은
    락 키가 같아 한 기록을 쓴다(대소문자를 구분하는 파일시스템에서 각각 한 번 거절될 수 있다), 본 적 없는 덮어쓰기는 새 내용이 지금 내용과 같아도 거절된다.
- **쓰기 방식**: 범위가 `off` 가 아니면 `write_file`·`edit_file`(단건·묶음)·`fetch` 의 `download_to` 가 마지막 쓰기를 `fsio.write_target(…, replace=True)`
  로 한다 — 같은 폴더 tmp(`.<이름>-<16진 8자>.tmp` — 꼴의 주인은 `fsio` 하나: git pathspec 용 `SWAP_TEMP_GLOB` 과 이름 판정 `is_swap_temp` 가 같은 조각에서 나온다. 작업공간을 훑는 쪽이 거른다 — 스냅샷 §14.1, 웹 파일 트리 `/api/workspace/tree`·zip `/api/workspace/download`)에 쓰고 `os.replace`(symlink 는 실제 파일 자리에서, 그룹과 권한 비트는 옮긴다 — 그룹 먼저, `chown` 이
  setuid/setgid 를 지울 수 있어서). 규칙은 "off 에서 되는 쓰기는 on 에서도 된다" 다: 있는 파일이 하드링크 이름 여럿·보통 파일 아님·
  다른 사용자 소유이거나 그룹·권한을 옮길 수 없으면, 그리고 새 파일이든 있는 파일이든 tmp 를 만들 수 없거나(이름 한도 — tmp 이름은
  14 바이트 길다) 교체가 거절되면(`PermissionError` 는 0.1 초 안에서 다시 해 본 뒤) 바로 쓴다 — off 의 쓰기와 똑같이(쓰다 실패하면 잘린
  파일이 남을 수 있다). 실패로 내는 것은 off 에서도 실패할 것(쓰기 권한이 없는 대상의 `PermissionError` — 교체하지 않는다 — 와 바로
  쓰다 난 오류)과 tmp 에 데이터를 쓰지 못한 것(대상은 옛 내용, 새 파일은 생기지 않는다)뿐이다. WSL 의 `/mnt/<드라이브>` 에서는
  대소문자만 다른 옛 항목의 이름이 호출의 철자가 된다(측정; Windows 에서 바로 돈 NTFS 는 `realpath` 가 디스크의 철자를 돌려줘 옛
  철자가 남는다).
  어느 단계가 실패했는지는 교체 구현 하나(`fsio._swap`)가 가르고, 상태 파일(`atomic_write_*`)은 같은 구현을 쓰되 어느 단계든 실패로 낸다.
  "락이 켜졌는가" 는 도구(`tools/`)가 판단하고 `fsio`(0층)는 락을 모른다. 그래서 `code_index`(키 없는 R)가 교체된 쓰기와 함께 돌아도
  파일 하나를 옛 것이나 새 것으로 통째로 읽는다(바로 쓴 경우는 그렇지 않다 — 하드링크 쓰기는 X 라 표시가 붙지만 나머지 경우는 표시가 없다).

---

## 7. 프로바이더 시스템

### 7.1 LLMProvider 프로토콜 (`providers/base.py`)

```python
class LLMProvider(Protocol):
    def call(
        self,
        messages: list[dict],
        system: str,
        model: str,
        capabilities: ModelCapabilities,
        **kwargs,          # settings=CallSettings(...) 등
    ) -> LLMResponse: ...
```

프로바이더 경계를 건너는 호출별 설정은 `CallSettings`(frozen) 하나에 담는다 — `thinking`·스트림 무진전 타임아웃·재시도 횟수·`max_output_tokens`(클램프)·
`grammar`·`tools`(native_fc 함수 스키마)·`sampling`. 루프가 매 호출 스냅샷을 만들어 넘긴다.

### 7.2 프로바이더별 구현

| 프로바이더 | 엔드포인트 | 인증 | 문법 | 사고 스위치 |
|-----------|-----------|------|------|-------------|
| `AnthropicProvider` | `/messages` | `x-api-key` + `anthropic-version` | 없음 | 켬 = `thinking: {type: adaptive}`(`capabilities.ANTHROPIC_THINKING_ON` — 프로브와 같은 모양), 끔 = 블록 없음 |
| `OpenAIProvider` | `/chat/completions` | Bearer | `guided_grammar` | `chat_template_kwargs.enable_thinking` — 끔도 명시 |

OpenAIProvider 하나로 OpenAI·vLLM·LM Studio·omlx 를 `--base-url` 만 바꿔 덮는다. native_fc 면 요청에 `tools`·`tool_choice: "auto"` 를 싣는다.

**stop_reason 은 루프 어휘다**: `"stop"`(정상) · `"length"`(출력 절단) · `"incomplete_tool_call"`(`STOP_INCOMPLETE_TOOL_CALL`) · `"server_error"`(`STOP_SERVER_ERROR`) ·
합성 `"interrupted"`·`"runaway"`·`"degenerate_runaway"`(`providers/runaway.py`·방언 감지기가 스트림을 닫음). 원어 매핑은 각 프로바이더의 책임이다
(Anthropic `_normalize_stop_reason`: `end_turn`→`stop`, `max_tokens`→`length`). 루프는 잘린 턴을 디스패치하지 않고 각자의 알림으로 되묻는다
(`OUTPUT_TRUNCATED_NOTICE`·`RUNAWAY_NOTICE`·`SERVER_ERROR_NOTICE`). 잘린 턴은 turns.jsonl 에 `stop_reason`·`stop_detail` 로, 본문은 failures.jsonl 에 남는다.

### 7.3 프로바이더 팩토리 (`providers/__init__.py`)

각 프로바이더 모듈이 import 될 때 `register_provider` 로 스스로 등록한다. 내장 목록은 `_BUILTIN_MODULES`(openai·anthropic).
`create_provider(name, base_url, credentials)` 가 이름으로 클래스를 찾고, 프로바이더 클래스는 능력 프로브 전송을 `capability_transport` 로 소유한다.
키는 `main._resolve_provider` 에서 `Credentials` 로 감싸여 provider·`ModelBinding.credentials`·능력 프로브·`model_check`(/models) 로 하나로 흐르고(방에서 더한 모델의 키는 `room_model.connect` 가 감싸 그 `ModelTarget` 에만 둔다),
요청 헤더(OpenAI `Authorization: Bearer` / Anthropic `anthropic-version` + `x-api-key`, 그 뒤에 config 의 켜진 `extra_headers`)는 모든 자리가 `Credentials.headers(provider)` 로 만든다. `Content-Type` 은 POST 하는 쪽이 붙인다.
`extra_headers` 검증(`validate_extra_headers` — 이름 token·줄바꿈/NUL·하니스 소유 이름·켜진 이름 중복)은 이 모듈 하나이고 보드 admin 도 이것을 부른다. 위반은 `ExtraHeaderError`(이름만, 값 없음) → `_resolve_provider` 가 종료 코드 2.

### 7.4 Thinking 적용

- **게이트**: `supports_thinking` 단독. false 인 모델에는 사고 관련 필드를 싣지 않는다 — `providers.base.thinking_switch(caps, flag)` 가 None.
- **스위치**: 세션 노브 `thinking` 은 on/off 둘, 기본 off (docs/knobs/DESIGN.md). 정도(`reasoning_effort`·`budget_tokens`)는 보내지 않는다 — 켰을 때 얼마나 사고하는지는 서버·모델 기본값의 몫.
- content 안의 사고 태그는 방언의 stage 0 이 떼어 `ParsedTurn.thinking` 으로 둔다.

### 7.5 재시도 헬퍼 (`providers/http.py`)

두 프로바이더 모두 `post_with_retry(post_fn, url, …)` 로 보내고 `stream_with_reconnect` 로 스트림을 읽는다.

| 실패 | 예산(최초 포함) | 간격 |
|------|-----------------|------|
| `requests.Timeout` · `ConnectionError` (전송 전) | `_DEFAULT_ATTEMPTS` 10 | `_DEFAULT_DELAY` 1초 |
| 502·503·504 (`_RETRYABLE_STATUS`) | `_DEFAULT_STATUS_ATTEMPTS` 3 | 1초 — 다 쓰면 마지막 응답을 그대로 돌려준다 |
| 429·529 (`_RATE_LIMIT_STATUS`) | `_RATE_LIMIT_ATTEMPTS` 8 | `Retry-After`(상한 `_RETRY_AFTER_CAP` 120초), 없으면 2초부터 두 배씩 64초까지 |
| 스트림 무진전(`StreamIdleTimeout`) | 세션 노브 `stream_max_attempts` | 재연결 |
| 종결 청크 없이 끊긴 스트림 | `_BROKEN_STREAM_ATTEMPTS` 10 | 1초 |

- 그 밖의 4xx·500 은 재시도하지 않는다 — `raise_for_status_with_body` 가 본문을 담아 올리고, 400 + overflow 본문이면 `ContextOverflowError`(§5.4 flow 2).
- 타임아웃(`constants.py`): 비스트리밍 `LLM_API_TIMEOUT`, 스트리밍 `LLM_STREAM_TIMEOUT`(헤더 대기). 헤더를 받은 뒤 `make_stream_patient` 가 본문 읽기 타임아웃을 늘린다.
- 재전송 전에는 `render_stream_reset()` 으로 부분 출력을 걷는다. 무진전 대기는 `render_stream_stall` 로 보인다.
- 연결 오류 분류(`classify_connection_error`)는 `net_errors.py` 의 예외 사슬을 본다.

### 7.6 공용 debug 유틸 (`verbose.py`)

`--verbose` 기록과 `debug_log()` 의 단일 소유자다(프로바이더 층이 루프를 역참조하지 않게). main 루프의 `_setup` 이 `configure(session_dir)` 로 켜고,
같은 프로세스의 모든 루프(서브에이전트 포함)가 `<session_dir>/verbose.jsonl` 에 LLM 호출마다 한 줄을 쓴다 — 원문과 디스패처의 판정(parse_stage·failure_signal·primitive·ops).
`scope` 는 main 세션 디렉터리 기준의 하위 루프 경로다.

### 7.7 턴 기록 `turns.jsonl` (`recovery/observability.py`)

세션 디렉터리(에이전트는 각자)에 턴마다 한 줄, `--record-turns`(기본 켬). **구조 메타데이터만** — 프롬프트·응답 본문·사고·도구 인자·결과·경로는 싣지 않는다
(본문은 `failures.jsonl`·`verbose.jsonl` 의 몫). 읽는 쪽은 모르는 키를 무시한다. **"안 쟀다" 와 "0" 을 구별한다** — 못 잰 값은 키를 쓰지 않는다.
버전·방언은 세션 메타가 아니라 줄마다 적는다 — 세션은 버전을 넘어 resume 되고, 웹은 런마다 recorder 를 새로 만든다.

| 필드 | 뜻 | 없을 때 |
|---|---|---|
| `model` · `timestamp`(ISO UTC) · `parse_stage` | 모델 이름·기록 시각·파서 단계 | 항상 |
| `failure_signal` | `FAILURE_*` 상수 값(`NO_JSON`·`OUTPUT_TRUNCATED` …) | 정상 턴 `null` |
| `primitives_applied` | 적용한 회복 primitive 이름(`foreign_parse:<방언>` 포함) | `[]` |
| `input_tokens` · `output_tokens` · `cache_read_input_tokens` · `cache_creation_input_tokens` | `TokenUsage` 그대로 — input 은 캐시를 뺀 값 | usage 없으면 0 |
| `stop_reason` · `stop_detail` | 잘린 턴만(`length`·`incomplete_tool_call`·`server_error`·`runaway`); detail 은 상한 종류·감지 규칙, 서버 오류는 서버 문구 | 디스패치한 턴 `null` |
| `harness_version` | `agent_cli.__version__` | 항상 |
| `dialect` | 이 루프의 방언 이름 | 항상 |
| `reasoning_tokens` | `output_tokens` 안에 든 추론 몫 | usage 없으면 키 없음 |
| `ttft_ms` | 요청 → 첫 토큰, 클라이언트 측정(스트리밍만) | 못 쟀으면 키 없음 |
| `llm_ms` | `provider.call` 벽시계 — 공급자 안의 재시도·재연결 포함 | 항상(루프가 쓴 줄) |
| `cost_usd` | 이 호출의 값 — 서버의 `usage.cost`(OpenRouter) | 서버가 말하지 않으면 키 없음 |
| `served_by` | 실제로 답한 공급자 — 응답 최상위의 `provider`(OpenRouter) | 서버가 말하지 않으면 키 없음 |
| `output_chars` · `thinking_chars` | 공급자가 돌려준 본문·사고 글자 수(서버가 구조로 준 `tool_calls` 인자는 세지 않는다) | 항상, 0 가능 |
| `tool_ms` | 턴 디스패치 벽시계 — 사람의 승인 대기 포함 | 디스패치 없는 턴은 키 없음 |
| `tools` | `[[이름, 성공, ms], …]` — 브리지를 거친 실행 한 번 = 한 줄(같은 파일 편집 묶음·`agent` 병렬 묶음도 한 줄) | 실행이 없던 턴은 키 없음 |

압축 이벤트 줄(`event: "compaction"`)은 `timestamp`·`tokens_before`·`tokens_after`·`evicted_count`·`fallback_used`·`failure_signal`·`duration_ms`·`summary_shape`·`shape_fallback`
에 같은 `harness_version`·`dialect` 를 싣는다. 쓰는 자리: 디스패치한 턴은 `loop/dispatch.py`, 잘린 턴은 `loop/core.py` 의 `_on_output_truncated`·`_on_server_error`·`_on_runaway`, 압축은 `context/manager.py`.

`agent-cli stats`(`recovery/stats.py`)는 이 파일만 읽어 숫자로 접는다 — 문자열은 닫힌 어휘로, 어휘 밖은 `other` (§11.3).

### 7.8 동시성 계측 `concurrency.jsonl` (`concurrency_metrics.py`)

`--concurrency-metrics`(`run`·`web`, 기본 끔)가 세션 폴더를 안 뒤에 `concurrency_metrics.enable(<session>)` 을 한 번 부른다. 상태는 프로세스에 하나다 —
기록하는 자리(도구 스레드의 효과 락)가 세션 객체를 모른다. 꺼져 있으면 `emit` 은 한 번 보고 돌아가고 파일을 만들지 않는다. 줄마다 `event`·`timestamp`(ISO UTC)·`mono_ms`
(`now_ms` — 단조 밀리초, 같은 프로세스의 스레드끼리 비교할 수 있다)가 붙고 `fsio.append_line` 으로 덧붙인다 — 여러 스레드의 줄이 섞이지 않는 것은
그 함수가 지킨다(같은 파일로의 덧붙이기를 프로세스 안에서 차례로, §5.4 "동시성").
기록 실패 — 쓰기 오류(`OSError`), 직렬화·인코딩할 수 없는 필드(`TypeError`·`ValueError`) — 는 삼킨다.
`turns.jsonl`·`agent-cli stats` 와는 다른 파일이다. 모델 호출마다의 토큰(캐시 적중·쓰기 포함)은 이미 §7.7 의 줄마다 있어 여기에 다시 쓰지 않는다
(에이전트의 호출은 `agents/<key>/turns.jsonl`).

`lock` — 효과 락(§6.7)에 줄을 선 요청 하나가 끝나면 한 줄, 놓은 뒤에 쓴다. `stale_write` — `write_file` 이 남이 바꾼
파일 위의 덮어쓰기를 거절할 때 한 줄(`owner`·`tool`·`reason` = `changed`·`blind`, 경로 없음 — §6.7). 범위 `off` 에는 관문이 없어 둘 다 없다.
`room` — 웹 방의 배선이 끝나면 한 줄(`main._record_room`): 받은 옵션이 아니라 지어진 서버·펌프·관문·모델 바인딩에서 읽은 계약·락 범위·상한·턴 안내·먼저 한 답·대화 형식·모델 능력. `turn` — main
앞 사람의 말(`u-N`)이 지나는 단계마다 한 줄:

| `phase` | 쓰는 자리 |
|---|---|
| `enqueue` · `reject` | `MainInput.enqueue` — 창구의 락 밖에서, 대기열을 알린 뒤에. 때는 넣기 직전에 잰다 |
| `dispatch` | 봉투를 연 자리: 런·턴을 연 말은 `MainInput`(`joined` 거짓), 턴 경계가 흡수한 말은 `agents_live.absorb_main`(참), 제자리에서 기다리는 런이 꺼낸 명령은 `MainInput.take_first_command`·`take_command`(참) |
| `first_token` | 스트림의 첫 조각을 받는 `loop/llm.py` — 그 호출의 입력에 든 말 중 아직 적지 않은 것 |
| `complete` | `loop/dispatch.py` — 최종 답을 낸 직후, `answers` 의 번호마다 |
| `ended` | `loop/core.py` 의 런 정리(답 없이 남은 말), `MainInput.cancel`(거둔 말) |

말마다의 칸(`_requests`)은 넣을 때 생기고 `complete`·`ended`(명령은 `dispatch`)에서 지워진다. 칸이 없는 번호는 어느 단계도 적지 않는다 — 에이전트 창의
말이 같은 루프 코드를 지나도 줄이 없는 까닭이다. `mono_ms` 는 단계의 때라 줄의 순서와 다를 수 있다.

아래 표는 `lock` 의 필드다.

| 필드 | 뜻 |
|---|---|
| `owner` · `tool` | 브리지가 넘긴 루프의 주인(`main`·`agent:<key>` — 스레드 이름이 아니다)과 도구 이름(훅 명령은 `PreToolUse hook` 꼴) |
| `kind` · `mode` · `scope` | 효과 종류(`EffectKind` 값) · 관문의 모드 `X`·`W`·`R`(키 없는 읽기도 `R`) · 범위 |
| `wait_ms` · `held_ms` · `released_ms` | 도착→들임(확인 뒤 다시 선 대기 포함) · 쥔 시간(내려놓은 동안 제외) · 사람의 확인 동안 내려놓은 시간 |
| `queued_on_arrival` · `blocked_by` | 처음 줄을 설 때 앞의 대기자 수 · 그때 막은 요청 `[[종류, "running"\|"queued"], …]`(바로 들어갔으면 `[]`) |
| `overlap` · `outcome` | 배타 효과와 겹친 읽기(결과 끝 표시가 붙는 경우) · `ran`·`stopped`(기다리다 정지)·`error`(기다리다 다른 예외) |

락 키(경로)는 싣지 않는다. 대기열에 서기 전에 정지로 떠난 요청(이미 멈춘 런)은 기록하지 않는다.

---

## 8. 설정 시스템

설정의 집은 하나씩이다 (`paths.py`, docs/config-scopes/DESIGN.md): 유저 `~/.agent-cli/` 에 `config.json`·`models.json`(머신 사실),
프로젝트 `.agent-cli/` 에 `mcp.json`·`skills/`·`agents/`·`hooks/`·`hooks.json`·`DIRECTIVE.md`, 세션은 `paths.sessions_dir()`(`AGENT_CLI_SESSIONS_DIR` 로 옮길 수 있다).

### 8.0 config.json (모델 서버 표)

```json
{
  "endpoint": "home",
  "endpoints": {
    "home": {
      "provider": "openai",
      "base_url": "http://127.0.0.1:8000/v1",
      "api_key": "",
      "default_model": "<model>",
      "extra_headers": [{"name": "x-service-id", "value": "…", "enabled": true}]
    }
  }
}
```

서버는 이름(`ENDPOINT_NAME_RE` — 소문자·숫자·`-`)으로 저장되고, `endpoint` 가 선택된 서버다. 한 프로세스(방 하나)는 서버 하나를 쓴다:

1. 이름 고르기 — `config.pick_endpoint_name(flag, environ, recorded, default)` 하나: `--endpoint` > `AGENT_CLI_ENDPOINT` > 되살리는 세션 메타의 `endpoint` > config 의 `endpoint`.
2. 값 읽기 — `config.endpoint_config(name)`(빈 값은 빼고 문자열로 접고, `extra_headers` 만 목록 그대로). 없는 이름은 `EndpointError`, 못 읽는 파일은 `ConfigError` — `main._select_endpoint` 가 둘 다 종료 코드 `2` 로 끝낸다(다른 서버로 넘어가지 않는다).
   고른 이름이 없고 저장된 서버도 0개면 `config.env_endpoint_config()` — env `AGENT_CLI_PROVIDER`·`AGENT_CLI_BASE_URL`·`AGENT_CLI_API_KEY` 가 이름 없는 서버다(시작 모델의 추가 필드는 `AGENT_CLI_REQUEST_FIELDS`). 서버는 있는데 고른 이름이 없으면(기본 없음 — 손으로 고친 파일) 종료 코드 `2`. 서버가 골라지면 env 는 쓰지 않는다.
3. 세우기 — `config.use_endpoint(name)` 을 부트가 한 번 부른다(다른 이름으로 다시 부르면 `RuntimeError`). 그 뒤 모델 표 함수가 그 서버 칸을 본다(§8.1).
4. 덮기 — `main._resolve_provider(provider, model, base_url, api_key, values, source)` 가 플래그를 필드 단위로 덮는다. 파일은 읽지 않는다.
5. 기록 — 고른 이름은 `ModelBinding.endpoint` 로 나와 `main._apply_endpoint` 가 `SessionMeta.endpoint` 에 적는다(기록과 다르면 한 줄). `web.json` 의 `endpoint`, 웹 `ready` 이벤트의 `endpoint`(머리 줄 칩)도 이 값이다.

**옛 모양**(최상위에 `endpoints` 가 없는 파일)은 읽지 않는다 — `is_legacy_shape` 가 내용을 보지 않고 판정하고, 그 파일은 "서버 없음" 이다. 첫 서버를 저장하기 직전에 셋업(CLI 마법사·보드 admin)이 `retire_legacy_files(paths)` 로 `<name>.v1`(있으면 `.v1-2` …, `legacy_backup_path`)로 이름만 바꾼다. 쓰기 함수(`save_endpoint`·`set_default_endpoint`·`set_endpoint_value`)는 옛 모양 파일에 섞어 쓰지 않는다.

**SetupWizard** (`setup.py`): 서버 하나를 만들거나 고친다 — 이름·provider·접속·기본 모델. 고치는 서버의 `extra_headers` 와(빈 입력이면) 키는 보존한다. 첫 서버는 기본이 된다. 저장된 서버가 없고, 대화형이고, 이름을 대지 않았고, env·`--base-url`·`-m` 으로 다 주지 않았을 때만 자동으로 뜬다(`main._maybe_setup`). `agent-cli setup` 으로 다시 띄운다. `agent-cli endpoints` 는 이름·provider·호스트(`config.endpoint_host`)만 보인다.

**DIRECTIVE.md**: `.agent-cli/DIRECTIVE.md` 하나(`prompts/system_prompt.project_directive_file`). 공통·`## @main`·`## @agents` 청중 스코프로 나뉘고
(`split_directive_scopes`/`join_directive_scopes`), 시스템 프롬프트의 Directives 절에 들어간다. 바뀌면 다음 턴에 시스템 프롬프트를 다시 짠다.

### 8.1 models.json 구조

```json
{
  "endpoints": {
    "<서버 이름>": {
      "models": {
        "<model_id>": {
          "provider": "anthropic | openai",
          "context_window": 32768,
          "max_output_tokens": 4096,
          "supports_thinking": true,
          "supports_grammar": true,
          "supports_vision": false,
          "temperature": 0.7,
          "dialect": "json_fc"
        }
      }
    }
  }
}
```

모델 표는 서버별이다 — 같은 이름도 서버에 따라 방언이 다를 수 있다. `get_model_entry`·`model_names`·`save_model_entry`·`fill_model_entry`·`bind_user_dialect` 는 `current_endpoint()` 의 칸을 읽고 쓴다. 서버가 없는 실행(`use_endpoint(None)`)은 패키지 바닥만 읽고 아무것도 저장하지 않는다. 사용자 문구의 "어느 표" 는 `models_path_label()`(경로 + 서버 이름).

능력치로 읽는 키는 `_build_from_entry` 가 정한다(`context_window`·`max_output_tokens`·`supports_thinking`·`supports_grammar`·`supports_vision`·`temperature`·`top_p`·`video_input`·`separate_media`·`request_fields`).
`dialect` 는 `dialects.dialect_for_model` 이 읽는다 — 묶이지 않은 모델은 터미널이면 그 자리에서 묻고 저장한다(`config.bind_user_dialect`).

### 8.2 파일 위치 및 정책

| 우선순위 | 위치 | 역할 | 자동 저장 |
|---------|------|------|----------|
| 1 | `~/.agent-cli/models.json` 의 `endpoints.<이 프로세스의 서버>.models` | 사용자 설정·감지 캐시 | 감지한 모델을 `_auto_detected: true` 로 (그 서버 칸에) |
| 2 | `agent_cli/default_models.json` | 패키지 기본값 — 서버와 무관한 바닥 | 안 함 |

### 8.3 설정 로딩 우선순위 (`config.py`)

`_load_registry()` 가 기본값 파일의 `models` 위에 유저 파일의 이 서버 칸을 모델 단위로 덮는다. (서버, 파일 수정 시각) 이 바뀌면 다음 조회가 다시 읽는다.
주소도 모델 이름도 추측하지 않는다. 주소는 플래그나 고른 서버(이름 없는 실행은 `AGENT_CLI_BASE_URL`)의 것뿐이고, 없으면 `_resolve_provider` 가 종료 코드 `2` 로 끝낸다 — 프로바이더 공개 주소로 가지 않는다(setup 마법사의 입력 칸 기본값으로만 보인다). 모델이 해석되지 않으면 `model_check.NoModelSelected`.

### 8.4 능력치 조회 우선순위 (`providers/capabilities.py`)

§4.2 와 같다: 등록값 > 런타임 감지(유저 models.json 에 저장) > `DEFAULT_CAPABILITIES`.
감지 진행은 `set_progress_callback` 으로 사용자에게 보인다. 수동 등록 엔트리(`_auto_detected` 없음)는 감지가 덮어쓰지 않는다(`config.save_model_entry`).
감지가 실패해 기본값이 되면, 터미널에서는 사용자에게 능력치를 묻는다.

### 8.5 모델 정보 출력

감지해 저장한 모델은 `render_model_detected`, 등록된 모델은 `render_model_loaded` 로 알린다(`main.py`).

### 8.6 Thinking 감지 방식

`_ProbeTransport.thinking_probe()` — 2단계:
1. "Say hello." 를 보내 사고가 보이는지 본다(OpenAI 전송은 `reasoning_content`·`reasoning` 필드를 `<think>` 로 정규화; content 의 `<think>`·`<thinking>`·`<reasoning>`·`<reflection>` 태그).
2. 안 보이면 방언의 사고 켜기 스위치(OpenAI `chat_template_kwargs.enable_thinking=true`, Anthropic `thinking` 블록)로 다시 묻는다 — 기본 off 인 모델(Qwen 등)을 잡는다. 재프로브 실패는 미지원.

감지되면 `supports_thinking=True` 로 저장된다. 이미 저장된 엔트리는 다시 감지하지 않는다 — 고치려면 엔트리를 지우거나 손으로 고친다.

---

## 9. 시스템 프롬프트 아키텍처 (`prompts/system_prompt.py`)

`build_system_prompt_sections(...)` 가 이름 붙은 섹션 리스트를 만들고 `SystemPromptSvc` 가 그것을 진실로 들고 있다(시스템 문자열은 join).
순서는 앞(정체성·원칙) → 가운데(레퍼런스) → 끝(환경·즉시 제약)이다. 매 턴 바뀌는 것은 시스템 프롬프트가 아니라 꼬리(§5.4)에 둔다 — KV 프리픽스 캐시 때문이다.

```
Role                 main 은 ROLE_PROMPT, 서브에이전트는 프로파일 본문, 스킬은 호출자의 역할
Context Discipline
Response Format      방언의 format_rules()
Available Tools      서버 파싱 방언(native_fc)이면 없다 — 도구는 요청의 tools 로 간다
Skills               run_skill 이 있을 때만
Agent Profiles       agent 가 있을 때만
Live Agents          상주 에이전트에게 주는 로스터가 있을 때만
Reply Discipline     (Live Agents 와 함께)
Environment          작업 디렉터리·플랫폼 — 날짜는 일부러 뺀다(자정마다 프리픽스가 깨진다)
Context Recovery     세션이 있고 history 도구가 있을 때만
Directives           DIRECTIVE.md 의 해당 청중(main / agents) 몫
Execution Context    호출 스택이 있을 때만(서브에이전트·스킬) — 재귀 금지 목록
```

Task Guidelines(`TASK_GUIDELINES`)는 이 파일이 단일 소스지만 꼬리로 렌더된다. 모델이 받는 글 전부는 `python -m agent_cli.prompts.inventory`
(`--html` 이면 `prompts/inventory.html` 틀로)로 코드에서 바로 뽑는다. 표기 규칙은 docs/prompt-notation/DESIGN.md, 가드는 `tests/test_prompt_notation.py`.

---

## 10. 테스트 아키텍처

### 10.1 테스트 분류

| 분류 | 자리 | 실행 |
|------|------|------|
| 유닛·통합(가짜 서버) | `tests/` | `pytest tests/` |
| omlx 통합 (E2E) | `omlx_integration` 마커 | `pytest tests/ -m omlx_integration` — 서버가 없으면 skip |
| 실브라우저 | `tests/browser/` | `AGENT_CLI_BROWSER_TESTS=1 pytest tests/browser/` — 기본 수트에서는 skip |
| 하니스 벤치 어댑터 | `bench/harbor/` | `pytest bench/harbor` |
| 여러 사람 실험(CI 밖) | `bench/multiuser/` — 계약과 락 범위를 재는 스크립트. 산식·판정은 `tests/test_multiuser_bench.py` | `python bench/multiuser/e1_waiting.py --quick --out <폴더>` |
| 마이크로 벤치(CI 밖) | `scripts/bench_effect_lock.py` — 경합 없는 효과 락 한 번의 비용(계측 끔·켬) | `python scripts/bench_effect_lock.py` |

- **실브라우저 테스트**는 실서버(`WebRenderer`+`WebServer`+uvicorn)와 헤드리스 Chromium 으로 유닛이 못 보는 것 — 연결 풀, CSS 렌더링,
  실 SSE 타이밍, 서버↔프런트 계약 — 을 본다. 파일 하나가 화면의 한 부분(카드·띠·서랍·칩·스크롤·재생)이다. CI 의 브라우저 잡이 옵트인으로 돈다.
- **멈춤 기록**: `pyproject.toml` 의 `faulthandler_timeout`(120초) — 한 테스트가 넘기면 모든 스레드의 스택을 터미널에 남긴다(테스트는 계속).
- **등가성 코퍼스** `tests/equivalence/` — 방언 엔진의 고정 출력.
- **구조 가드**: `tests/test_architecture_doc.py`(이 문서) · `tests/test_import_graph.py`(§3) · `tests/test_import_cycles.py`(콜드 스타트) · `tests/test_ui_english.py`(사용자 표면은 영어).
- 공용 도우미: `tests/loopkit.py`·`tests/loop_ports.py`·`tests/binding_support.py`·`tests/pump_support.py`·`tests/web_static.py`·`tests/import_graph.py`.

### 10.2 테스트 실행

```bash
pytest tests/                      # 전체 (통합은 서버가 없으면 skip)
pytest tests/test_dialects_json_fc.py
pytest tests/ -m omlx_integration  # 실 서버 필요
```

**수트는 저장소 루트에 쓰지 않는다**: `tests/conftest.py` 의 autouse 가드가 테스트 앞뒤로 저장소 루트와 `.agent-cli/` 아래 두 단계의 항목을 찍어
(`tests/cwd_guard.py`) 새 항목이 생기면 그 테스트를 실패시킨다. 저장소에 쓰는 테스트는 `monkeypatch.chdir(tmp_path)` 나 자기 격리 픽스처로 돈다.
hypothesis 는 예제 DB 를 끄고 홈을 수트 임시 디렉터리로 옮긴다. 가드는 테스트 밖(종료 시 `atexit`)의 쓰기는 못 본다 — 수트 뒤 `git status --short --ignored` 로 본다.

---

## 11. CLI 명령어 레퍼런스

명령과 옵션의 사용법은 docs/REFERENCE.md 가 주인이다. 여기는 구조만 적는다. 명령은 `main.py` 의 typer 앱 하나다:
`run` · `web` · `setup` · `mcp`(`add`·`test`·`remove`) · `knobs` · `sessions` · `stats` · `update`.
세션 노브(`knobs.py::KNOBS`)는 `@knob_options` 가 `run`·`web` 의 플래그로 합성한다 — 표 하나에서 env·플래그·web 칩이 나온다.
사용자 명령 표(`/help`·`/stop` 등)는 `command_table.py` 하나다.

### 11.1 `run` — 단발 실행

`run` 과 `web` 은 같은 세션 조립(`runtime.py`: `SessionSpec` → stores → owners → `wire_session`)과 같은 펌프(`pump.MainActor` — 에이전트 워커와 같은 루프 `actor.run_actor`)를 쓴다.
병렬 턴의 펌프(`pump.TurnsActor`, §6 턴)는 `SessionSpec.parallel_turns` 로 고르고, 그것을 세우는 호스트는 `web` 하나다(§11.2).
다른 것은 펌프 표면과 수명 정책뿐이다 — `run` 은 큐·에이전트·모니터·예약이 전부 조용하면 끝나고(`QuietPolicy`), `web` 은 종료 요청까지 산다(`ForeverPolicy`).
세션은 `web --resume <id>` 로 이어 갈 수 있다.

Ctrl+C 는 `ctrl_c.py` 의 처리기다 — 한 번은 main 의 런만(웹 Stop 과 같은 stop Event), 2초 안에 두 번은 전부, 멈출 것이 없으면 종전처럼 중단(130).
종료 코드: 0 성공 · 1 실패(LLM 오류·턴 상한·실패한 스킬·모르는 명령) · 2 설정·사용 오류 · 130 사람이 멈춤·중단(결과의 `stopped`). `/sh <cmd>` 는 그 명령의 종료 코드(시간 초과 124).
SIGTERM(보드가 방을 끌 때)은 `run`·`web` 모두 같은 정리(`close_session`)를 돈 뒤 신호 15 로 죽는다 — 대기는 `terminate.TEARDOWN_BUDGET_S` 안으로(`terminate.py`).

### 11.2 `web` — 대화형 브라우저 UI

- 서버: FastAPI 앱 `web/server.py::create_app` 이 `WebServer`(렌더러·워커 스레드·API 상태)를 감싼다. 엔드포인트 목록은 그 파일 머리에 있다.
- 렌더러와 허브: 이벤트 모양·스코프·재생·status.json 은 `WebRenderer`(`render/web.py`), 연결·재생 버퍼·스티키·뷰어 별명은 `EventHub`(`render/web_hub.py`).
  렌더러의 `_emit` 이 이벤트 하나를 한 번 직렬화해 `hub.publish` 에 넘기면, 허브가 재생 버퍼와 열린 연결 전부의 큐에 넣는다.
- `--resume` 재생(`replay_session`)은 히스토리와 `scopes.jsonl` 을 시각 순서로 잇는다(`render/replay_order.py`). 시계가 뒤로 간 흔적이 있으면
  (한 파일 안에서 시각이 줄었거나 레코드가 제 스코프의 시작·끝 밖이다) 두 파일의 적힌 순서를 지키고 레코드의 `task_id` 와 스코프의 `hidx` 로
  맞춘다. 상주 에이전트의 이어진 기록은 런을 연 레코드(그 항목의 id, 알림이면 `label` 의 글)에서 나누고, 하나라도 찾지 못하면 그 에이전트의
  것은 시각으로 자른다. 보이는 시각은 기록의 것이다.
- 이어받기: 허브는 이벤트에 번호(`seq`)를 팬아웃과 같은 락 안에서 준다 — 여러 턴이 동시에 내도 보낸 순서·기록의 순서·번호의 순서가 하나다.
  서버가 SSE `id` 로 `<stream_epoch>:<seq>` 를 싣고(`stream_epoch` 는 허브마다 새로 만든다), 끊긴 클라이언트가 돌려준 것(`Last-Event-ID`,
  없으면 `?after=`)을 `EventHub.parse_cursor` 가 읽어 `register(conn, after=)` 가 그 뒤의 것만 보낸다. 번호 받는 이벤트는 두 기록에 나뉘어
  남는다: 영속 이벤트는 재생 버퍼(새로 온 사람도 받는다), 지나가는 이벤트(`compaction`·`status`·`agent_cleared`·띠를 걷으라는 신호 …)는
  이어받기 기록(`_catch_up` — 이어받는 사람만 받는다). 둘 다 길이가 묶여 있고 이어받을 때 번호로 합친다. 진행 틱(`_emit(passing=True)`)과
  스티키의 라이브 송출에는 번호가 없다 — 다음 값이 덮고, 스티키는 붙을 때마다 지금 값이 간다. 스냅샷을 닫는 `snapshot_end` 는 붙은 때의
  방의 마지막 번호를 싣는다: 번호 있는 이벤트가 없던 방에 붙은 화면도 커서를 갖고, 늦게 온 화면이 끊겨도 오기 전의 지나간 이벤트는 가지 않는다.
- 이어 줄 수 없으면 — 커서 뒤의 것이 기록에서 밀려났거나(`_gone`), 준 적 없는 번호이거나, 다른 프로세스의 것이면 — `identity` 다음에
  `replay_reset` 을 보내고 처음부터 재생한다. 이어 준 `identity` 만 `resumed` 를 싣는다. 화면(`sse.js`)은 두 번째 `identity` 부터 `resumed` 가
  없으면 스트림을 닫고 페이지를 새로 연다 — 번호를 떼는 프록시 뒤에서도 겹쳐 그리지 않는다. 열린 지 10초가 안 된 페이지는 그때까지 기다려
  맴돌지 않고, 서버가 답할 때(`/api/health`)만 연다(그 앞의 `agentcli:reopen` 에 `input.js` 가 쓰던 글과 그 글을 받을 창을 `sessionStorage` 로 건넨다).
- 다시 붙은 화면에서 접속 id 는 새것이다. 직렬 방의 이름은 접속의 것이라 `roster.js` 가 쓰던 이름을 되보낸다. 고른 이름은 그대로 달고, 뽑아
  준 이름은 이 페이지의 앞선 접속들(`back_from`)과 함께 보내 `EventHub.set_nickname` 이 락 안에서 가린다 — 열려 있는 다른 사람이 쓰고 있으면
  새 이름이 남는다. 이어받는 동안의 말풍선은 스냅샷 뒤에 오는 대기열과 맞춰 떠난 줄의 영수증을 정한다.
- 읽은 값을 내는 일은 읽기와 내기가 한 걸음이다: 다른 곳의 상태를 떠서 스티키·status.json 으로 내는 함수 — 명단(`AgentRegistry._notify_roster`), 대기열(`WebServer.broadcast_queue`), 작업(`JobRegistry._changed`), 노브(`WebServer.broadcast_knobs`), status.json(`WebRenderer._publish_status`), 입력창 상태(`WebRenderer.worker_busy`·`worker_idle`·
`turn_counts` — `_worker_state_step`), 📋 띠(`WebRenderer.open_items`·`close_open_items` — `_open_items_step`) — 는 여러 스레드가 부르므로 각자 그 일만 하는 락 하나로 뜨기와 내기를 묶는다. 묶지 않으면 먼저 뜬 값이 나중에 나가 새 값을 덮는다. 그 락은 그 걸음에만 쓴다(레지스트리의 `_cv`·작업 표의 락·렌더러의 `_lock` 을 쥔 채 렌더러를 부르지 않는다).
- 관문: 순수 ASGI `_AuthMiddleware` 하나가 요청 출처(`_origin_refusal` — `Host` 이름·`Origin`, 403)를 먼저, 인증(401)을 그다음에 본다. 엔드포인트에는 둘 다 없다.
- 관전자(`--spectators`): 토큰의 역할은 `WebServer.token_role` 이 정한다 — `full`·`view`·없음. 관문이 쿠키와 `?token=` 가운데 높은 쪽을 요청의
  역할(`request.state.role`)로 삼고, 루프백을 믿는 방(`--trust-local`)의 루프백 요청은 늘 `full` 이다. `view` 는 `_VIEW_ROUTES`(메서드와 길의 짝)에
  든 것만 지나가고 나머지 `/api` 는 403 이라, 새 길은 적지 않는 한 저절로 닫혀 있다. 쿠키는 그 링크의 역할이 더 높을 때만 그 링크의 토큰으로
  심고, 쿠키에서 다르게 읽힐 토큰(``;``·따옴표·빈칸)은 심지 않는다. 스트림은 `WebConnection.readonly` 로 열린다: 사람이 아니라(대는 viewer id 를 보지 않고 별명 풀도 쓰지 않는다) 유휴 판정
  (`EventHub.has_live_connections`)에 들지 않고, 나가는 이벤트마다 `_for_spectator` 를 거쳐 노브·압축 요약·사람과 접속의 id 가 빠진다. 큐를 기다리는
  스레드는 관전자만의 풀이다 — 몇이 보든 참가자의 스트림과 정지가 쓰는 기본 풀이 마르지 않는다. 이미 온 것은 스레드 없이 꺼내, 풀보다 많은
  관전자도 뒤처지지 않는다. 유휴로 끝나는 방은 스트림을 스스로 닫는다(`EventHub.shutdown_all` — uvicorn 은 열린 응답을 기다린다): 관전자의
  스트림은 `room_ended` 로 끝나고, 읽지 않아 닫히지 않는 것은 5초 뒤 끊긴다. 화면은 `index.html` 의 `<body class="watching">`
  하나로 안다: 조작은 `style.css` 의 목록이 숨기고, 거절될 요청은 `boot.js` 가 `fetch` 에서 막는다.
- 다중 뷰어 — 관전자가 아니면 모두 동등하게 입력·대기열을 쓸 수 있다. 접속(`WebConnection.id`, 스트림마다의 전송 id — 대기열 취소·명단)과 사람은 따로다:
  사람은 스트림을 연 브라우저의 viewer id(`/api/stream?viewer=`, `WebConnection.viewer`), 없으면 접속 id 다(`EventHub.person_of`). 말은
  `/api/input` 본문의 `viewer` 로 사람을 댈 수 있고 그것이 앞선다(`WebServer.sender` — 스트림이 먼저 닫힌 말·스트림 없는 호출자). viewer id 는
  병렬 방에서만 효력이 있다 — 두 문 모두 `WebServer.viewer_in_effect` 하나가 검사하고(틀리면 400) 직렬 방이면 버린다(""; 그 아래 허브·대기열은
  viewer 없는 접속만 본다). 방이 병렬인지는 main 상자가 턴의 상자인가(`parallel_turns`)이고, 서버를 지을 때 `parallel` 이 세운다 — 펌프의
  `TurnRegistry` 보다 먼저 붙은 스트림도 같이 판정되게. 허브는
  viewer id 마다 별명을 접속이 끊긴 뒤에도 든다(`_viewer_names` — 돌아온 브라우저가 되찾는다). 주는 별명(`_assign_nickname_locked`)은 다른
  열린 사람의 것과 겹치지 않는다: 아무도 갖지 않고 기억되지도 않은 풀 이름 → 열린 사람이 갖지 않은 풀 이름(떠난 브라우저의 것도 된다) →
  `<풀 이름> #<k>`(k 는 열린 이름을 피해 센다). 돌아온 브라우저의 이름을 그 사이 다른 열린 사람이 가졌으면 새로 뽑아 그것을 기억한다 — 그
  사람의 탭이 이미 열려 있으면 그 이름 그대로다. 고른 별명은 겹칠 수 있다. 별명은 viewer 가 있으면 사람의 것이라 `set_nickname` 이 그
  사람의 열린 접속 모두를 바꾼다(없으면 접속마다).
  모델이 읽는 작성자는 `person_name`(모르면 `?`), 화면의 이름표는 `person_label`(이름 없는 viewer 는 그 id)이다. 대기열 취소의 소유권은
  사람이 아니라 말을 넣은 접속이다(`MainInput.cancel`) — `roster.js` 는 제 접속 id 를 끊긴 것까지 기억해 그 말에 적힌 id 로 묻는다. 사람 id 의 형식과 예약어(`system`·주소·항목 id 꼴)는
  `main_input.person_id_refusal` 하나가 판정한다 — `/api/stream` 의 viewer 와 `/api/input` 본문의 `conn_id`·`viewer`(확인 명령보다 먼저).
- 병렬 턴: `web --concurrency-contract parallel` 이 `SessionSpec.parallel_turns` 를 `--max-concurrent-turns` 로 세우고(`main._parallel_turns`),
  `--lock-scope` 를 주지 않았으면 `conflict` 로 연다. 말의 주인(턴의 소유자, 그 사람의 일의 주인 `main:<사람>`)은 위의 사람이다
  (`WebServer.enqueue` → `MainInput.enqueue(person=)`). 턴 수는 `WebServer.broadcast_queue` 가 대기열과 같은
  걸음에서 창구(`PostOffice.turn_counts` — 열린 턴, 상한에 막혀 기다리는 소유자 `waiting_owners`, 이제까지 연 턴)를 떠
  `WebRenderer.turn_counts` 로 낸다 — `worker_state` 가 `{busy, active_turns, pending_turns, opened_turns}` 가 되고 status.json 은 열린 턴이
  있을 때만 `active_turns` 를 싣는다(직렬은 창구에 턴이 없어 `{busy}` 그대로). 그 걸음은 main 상자가 바뀔 때마다 돈다 — 사람의 말은
  `MainInput` 의 알림(넣기·꺼내기·취소·턴 열기·닫기), 메일은 레지스트리의 알림(`AgentRegistry.on_pending_change` — 메일이 서거나
  흡수·회수될 때). 그래서 상한이 찬 동안 선 보고·메일도 곧바로 `pending_turns` 에 든다.
- 턴의 화면: 턴마다 `WebSurface.turn_began` 이 그 턴을 서버의 턴 표(`WebServer.add_turn` — 턴·그 턴을 연 말의 id·그 턴의 정지; `GET
  /api/turns` 가 읽고 `POST /api/turn/{id}/stop` 이 멈춘다, 직렬은 둘 다 409; 줄의 `joined` 는 `joined_words` 가운데 그 턴의 마지막 장부에 아직 열린 요청의 사람들이다 — `WebRenderer.open_request_ids`)에 건 뒤 그 턴 스레드의 렌더러 스코프(`kind="turn"`, 이름표
  `main · t-N · <사람>`)를 열고, `turn_ended` 는 턴 표에서 먼저 뺀 뒤 스코프를 닫는다. 확인 카드(`WebRenderer.open_confirms`)는 묻는 턴의
  이름표를 받는다. 렌더러는 턴 스코프의 사슬 안에서 난 이벤트에 `turn_id` 를 단다(`_shape` — 스코프 사슬을 거슬러 `kind="turn"` 을 찾는다;
  직렬에는 턴 스코프가 없다). 스티키(`set_sticky`)는 달지 않는다 — 방의 상태라 늦게 붙은 화면의 스냅샷과 라이브가 같아야 한다. ⏳·🔁 띠(`wait_in_place`·`stale_loop`)는 턴 자신의 루프(스레드의 가장 안쪽 스코프가 턴)이면
  `<이름>:<턴>` 스티키와 `turn_id` 를 실은 같은 이벤트로 내고(status.json 은 방의 것만), 턴이 닫히면 `WebRenderer.turn_closed` 가 거둔다.
  스트림 무진전 줄(`stream_stall`)은 턴 안의 호출이면 스코프마다 `stream_stall:<스코프>` 스티키이고, 턴이 닫힐 때 남은 것도 `turn_closed` 가 거둔다.
  🧵 잡의 주인이 사람의 일(`main:<사람>`)이면 `jobs_changed` 가 `owner_label`(`WebRenderer.person_label`)을 단다.
- 멈춘 사람: 정지를 누른 사람(`WebServer.presser` — 본문의 `conn_id`·`viewer`)의 이름을 서버의 턴 표가 든다. 적기와 플래그 세우기는 한
  락 안이고 이미 멈추던 턴에는 적지 않아, 먼저 누른 사람이 남는다. 새로 적으면 `turn_stopping` 을 내어 화면들이 턴 목록을 다시 가져온다.
  정지가 그 턴의 일을 끊었는지는 일의 결과(`ToolResult.stopped`)가 말한다 — 런이면 `WebSurface.run_ended`, 명령이면
  `WebDispatchOutput` 이 `WebRenderer.turn_work_ended` 에 알린다. 끊긴 턴의 `scope_end` 만 `stopped_by` 를 싣는다. 그 이벤트는 재접속 버퍼와
  사이드카 `scopes.jsonl` 에 들어, 다시 붙은 화면과 재개한 방의 카드에도 이름이 있다. "Stop everything" 의 이름은 방의 플래그와 함께 산다
  (`_flag_set_by`) — 방이 새 플래그를 건 뒤에야 턴 표에 걸린 턴도 자기를 멈춘 플래그(`LinkedStop.parent`)에서 그 이름을 읽는다.
- 레인: 사람마다 번호 하나(`WebRenderer.lane_of` — 처음 물은 차례)를 턴의 `scope_start` 와 턴 목록의 줄이 `lane` 으로 싣고, 화면은 그것으로
  색을 고른다. 이름은 바뀌고 겹치므로 쓰지 않고, 카드에 사람의 id 도 싣지 않는다. 재개한 방은 되살린 카드들의 번호 다음부터 센다.
- 사람의 id(viewer)는 브라우저가 만들어(`viewer.js`) 스트림·입력·정지에 싣는 주장이다 — 서버는 모양만 본다(`person_id_refusal`). 신뢰된 방의
  모델이고 보안 경계가 아니다.
- 화면(`turns.js`)은 `worker_state` 에 턴의 수가 있을 때만 산다. 목록의 출처는 `GET /api/turns` 하나이고, 턴이 열리고 닫힐 때·수나 이름이
  바뀔 때·정지가 눌릴 때·열린 사람의 요청이 바뀔 때·다시 붙을 때 가져온다(한 번에 하나). 다음 말을 받을 남의 턴(Join)도 여기 산다
  (`joinTarget`) — `input.js` 가 그것을 `join` 으로 싣고, 목록에서 그 턴이 빠지면 지운다.
- 레코드보다 먼저 그리는 카드의 서수: 카드가 가리킬 레코드는 `ContextManager.card_ordinal()` 이 정한다 — 턴 구간 밖(직렬)은
  `next_ordinal`, 병렬 턴 안은 그 사이 다른 턴이 기록할 수 있어 None 이고 렌더러에 그 턴의 레코드를 기다린다고 알린다
  (`card_awaits_record(턴)` — 다음 카드 이벤트가 `hidx` 대신 열쇠 `card` 를 싣는다). 그 턴의 칸이 다음 레코드를 붙이면 `add` 가
  `turn_record_added(턴, 서수)` 를 부르고 렌더러가 영속 이벤트 `card_hidx {cards, hidx}` 로 묶는다(프런트 `timeline.js` 가 그 카드에
  `data-hidx` 를 달고 모델 시점을 다시 본다). 그 카드에서 열린 스코프는 컨테이너의 마지막 카드의 서수(`_container_hidx`) 대신 그 열쇠
  (`_container_card`)를 싣고 같은 `card_hidx` 로 묶인다 — 묶일 때 재개 사이드카에 `scope_hidx` 를 적어 `_scope_replay_events` 가 그
  스코프에 서수를 준다(열쇠는 프로세스마다라 재생하지 않는다). 턴이 닫히면 남은 열쇠는 잊는다.
- 📋 띠(`WebRenderer.open_items`)는 열린 항목이 있는 일 주인마다 마지막 장부를 들고 그 합을 낸다(남은 예산은 예산이 있는 주인 가운데
  가장 적은 것, 빈 장부는 주인을 뺀다). 병렬 턴의 주인은 그 사람이다. 턴이 닫히면 `WebSurface.turn_ended` 가 그 주인의 장부에서 그 턴의
  런이 닫은 것을 빼고(`close_open_items`) 회신 기다림(`source="awaiting"`)만 예산 없이 남긴다. 기다림의 출처는 우편 장부의 열린 r 줄이다 —
  회신이 닿을 때 닫히고, 턴이 닫혀도 열려 있으며 그 동안 창구가 그 턴의 소유자를 기억한다. 그래서 화면의 장부 사본(`Ledger.snapshot` →
  `QuestionPort.awaited_on_screen` → `AgentRegistry.person_awaited_replies`)은 그 사람의 턴들이 기다리는 것 전부를 싣고, 모델의 꼬리
  (`awaited`)는 그 턴의 것이다. 띠와 `worker_state` 는 턴들이 저마다 내므로 뜨고 내는 일이 한 걸음이다(아래 "읽기와 내기가 한 걸음").
  `/api/stop` 의 `all` 은 방의 정지라 모든 턴을 멈춘다.
- `--base-path <prefix>`: 프런트 URL 이 전부 상대 경로이고 `index` 가 `<base href="<prefix>/">` 를 넣어, 리버스 프록시의 경로 접두 밑에서 돈다.
- 세션별 `web.json`(주소·토큰·pid, 있으면 title·endpoint)과 `status.json` 을 `instance_file.py` 가 쓴다 — 바깥 오케스트레이터(보드)가 읽는다. `--idle-timeout` 이면 `web/idle.py` 가 스스로 끝낸다.
- 프런트(`web/static/`)는 빌드 없는 ES 모듈이다(docs/web-modules/DESIGN.md). 요소는 `dom.js` 의 `el(tag, classes, text)`(세 번째 인자는 textContent)로 만들고,
  HTML 은 이미 이스케이프·조립된 것만 `elHtml` 로 넣는다.
- 웹 슬래시 명령(`/help`·`/sh`·`/compact`)은 `web/slash.py`, `@agent`·`/skill` 디스패치는 run 과 공용(`command_dispatch.try_dispatch_agent_or_skill`).

### 11.3 `stats` — 본문 없는 집계

`agent-cli stats [PATH …] [--since YYYY-MM-DD] [--json] [--out FILE]` — `recovery/stats.py`. 이름이 정확히 `turns.jsonl` 인 파일만 열고
심볼릭 링크는 따라가지 않는다. 모델 서버·설정이 필요 없다. 출력의 문자열은 닫힌 어휘뿐이다(§7.7).

---

## 12. 확장 가이드

### 12.1 새 프로바이더 추가

1. `providers/<name>.py` 에 `LLMProvider` 를 만족하는 클래스 — `call(messages, system, model, capabilities, **kwargs) -> LLMResponse`, 원어 stop_reason 을 루프 어휘로 매핑(§7.2),
   능력 프로브 전송 `capability_transport`(`_ProbeTransport` 하위 클래스).
2. 모듈 끝에서 `register_provider("<name>", Cls)`, `providers/__init__.py::_BUILTIN_MODULES` 에 한 줄.
3. 공개 엔드포인트가 있으면 setup 마법사의 입력 칸 기본값(`setup._DEFAULT_URLS`)에 추가 — 실행 중 기본 주소는 없다(§8.3).

### 12.2 새 도구 추가

1. `tools/<name>.py` 에 `Tool` 하위 클래스 — `name`·`description`·`parameters`·`_run(args, *, ctx=None) -> ToolResult`. 필요하면 `requires_handler`·`deferred`·`render_oversized`.
   부수효과를 선언한다 — `effect_intent` override 또는 `non_workspace_or_composite = True`(§6.1 효과 인텐트; 빠뜨리면 `tests/test_effect_intent.py` 가 실패한다).
2. `tools/registry.py::_ALL_TOOLS` 의 알맞은 자리에 인스턴스 하나(순서가 곧 프롬프트 순서).
3. 루프가 가로채야 하는 가상 도구면 `tools/virtual.py` 에 스키마를 두고 `loop/dispatch.py` 에서 이름으로 처리한다.
4. 모델이 받는 설명이 바뀌므로 `python -m agent_cli.prompts.inventory` 로 확인하고, 표기 가드(`tests/test_prompt_notation.py`)를 지킨다.

### 12.3 새 모델 등록

`~/.agent-cli/models.json` 에 엔트리(§8.1). 방언(`dialect`)은 반드시 묶는다 — 기본값이 없다. 미등록 모델은 런타임 감지 또는 기본값으로 돈다.

### 12.4 새 dialect 추가

방언은 데이터다 (docs/dialects/PHASE5.md):
1. `dialects/specs/<name>.py` 에 `DialectSpec` 하나 — 시작 트리거·호출 구분자·`NameSlot`·`ArgStyle`·종결 op·문법 opener·`Lenient`·`Prose`(모델이 읽는 산문 조각).
2. `dialects/__init__.py::_register_builtin_plugins()` 에 `register(Dialect(SPEC))` 한 줄.
3. 루프·프롬프트·회복 층은 고치지 않는다 — 그들은 `DialectBase` 와 `ParsedTurn` 만 안다.
4. 사용: models.json 엔트리의 `dialect` 키 또는 `--dialect <name>`.

---

## 13. 스킬 시스템 (`skills/`)

### 13.1 개요

프롬프트 스킬은 재사용 가능한 프롬프트 템플릿이다. 파일 포맷은 Claude Code 스킬과 호환된다. 사용법은 docs/REFERENCE.md.

### 13.2 스킬 파일 포맷

```markdown
---
name: review-code
description: Review code for bugs and security
allowed-tools: [read_file]
max-turns: 5
argument-hint: "<file_path>"
---

You are a code reviewer. Read $ARGUMENTS and analyze for bugs.
```

`Skill`(`skills/models.py`) 필드: `name`·`description`·`prompt_template`·`allowed_tools`·`max_turns`·`argument_hint`·`model`·`context`·`hooks`·
`disable_model_invocation`(모델이 `run_skill` 로 부르지 못함)·`user_invocable`(`/skills` 목록에서 숨김)·`source_path`.

### 13.3 인자 치환 (`skills/executor.substitute_arguments`)

`$ARGUMENTS`(전체) · `$ARGUMENTS[N]`·`$N`(N번째) · `${SKILL_DIR}`(별칭 `${CLAUDE_SKILL_DIR}`) · `${SESSION_ID}` · `` !`cmd` ``(명령 출력).

### 13.4 스킬 검색 경로 (`skills/loader.py`)

1. `.agent-cli/skills/*.md` 또는 `.agent-cli/skills/<name>/SKILL.md` (프로젝트, 우선)
2. `agent_cli/skills/builtin/` (패키지 내장)

`load_skills()` 는 부를 때마다 디스크를 다시 읽는다 — 세션 중에 만든 스킬도 바로 보인다. `model_skills()` 는 모델이 부를 수 있는 것만.

### 13.5 실행 플로우

```
/review-code src/auth.py  또는  run_skill {name, arguments}
    → load_skills() → Skill
    → substitute_arguments()
    → SkillLoop(skill, arguments, caller).run()   (§6.3 — 도구 교집합·호출자 역할·깊이 +1)
    → result.md 저장, ToolResult
```

### 13.6 스킬 스택 (재귀 방지)

- `run_skill` 처리(`loop/skill_invoke.py`)가 호출 스택에 같은 이름이 있으면 거절한다(`recovery/recursion.format_recursion_error`), 깊이 상한이면 `format_depth_limit_error`.
- 시스템 프롬프트의 Execution Context 절이 호출 스택과 금지 목록(`Do not run or invoke: …`), 깊이 상한에 닿았으면 그 사실을 적는다.

### 13.7 커스텀 스킬 작성

`.agent-cli/skills/my-skill.md`(또는 `my-skill/SKILL.md`)를 만들면 `/my-skill` 이 된다. 내장 `create-skill` 이 대화로 만들어 준다.

### 13.8 기본 내장 스킬

| 스킬 | 누가 부르나 | 무엇 |
|------|-------------|------|
| `plan` | 모델·사용자 | 구현 계획 작성 |
| `orchestrate` | 모델·사용자 | 계획 + 워커 조율 |
| `windows-dump` | 모델·사용자 | Windows 덤프 분류 — `kdump.py`(표준 라이브러리만) 동봉 |
| `create-skill` | 사용자 | 스킬 파일 생성 |
| `create-agent` | 사용자 | 에이전트 프로파일 생성 |

---

## 14. Hook 시스템 (`hooks/`)

### 14.1 개요

- **Python 훅**: `agent_cli/hooks/builtin/`(내장, 먼저) 다음 `.agent-cli/hooks/*.py`(프로젝트) — 컨텍스트 조작, MCP 메모리 접근.
  세션에 러너 하나(`runtime.build_hook_runner` → `session_slots.set_hook_runner`)를 모든 루프 종류가 같이 쓴다.
- **셸 훅**: `.agent-cli/hooks.json` — 외부 명령, stdin 으로 JSON, 종료 코드 0 허용 · 2 차단(PreToolUse) · 그 밖 경고 (`hooks/shell.py`).
- **스킬·에이전트 로컬 셸 훅**: SKILL.md 나 프로파일 frontmatter 의 `hooks:` — `merge_hooks_configs(parent, local)` 로 호출자의 훅 뒤에 붙는다.
- 내장 훅 `10_snapshot.py`: 세션 시작 안내와 변경 도구(`snapshot.MUTATING_TOOLS`) 직전 체크포인트 (docs/snapshot/DESIGN.md).
- 웹 Changes 패널의 기준점은 같은 저장소의 ref `refs/agent-cli/baseline`(없으면 이 세션 id 의 가장 이른 시작 커밋) — HEAD 는 옮기지 않고, 지금 디스크는 임시 색인으로 읽는다(`GitSnapshot.baseline`·`recount`·`clear`, `web/server.py` `/api/changes*`, docs/snapshot/DESIGN.md §7). 한 번의 셈은 그 트리 하나로(`recount(disk)` — Clear 는 찍은 트리로 새 목록까지).
- 체크포인트·Changes 셈·하위 저장소의 dirty 셈은 제외 하나(`snapshot_nested.exclude_pathspec`)를 쓴다 — 제외 디렉터리와, 모든 깊이의 교체 tmp(`fsio.SWAP_TEMP_GLOB`; 체크포인트는 부수효과 락 밖이라 락을 켠 파일 도구의 교체 중간을 찍을 수 있다).
- 하위 git 저장소 안의 변경은 `snapshot_nested.NestedRepos` 가 그 저장소의 git 으로(읽기만, `GIT_OPTIONAL_LOCKS=0`) 센다 — 기준점마다 기록(HEAD·첫 커밋·dirty 내용)을 ref `refs/agent-cli/nested/{start/<sid>,baseline,baseline-prev}` 에 두고 기준점 ref 와 짝으로 옮긴다. 판정은 순수 함수 `judge`, 스냅샷 저장소 git 은 주입받는다. 기록을 고치는 것은 `GitSnapshot.sync_nested_records` 뿐이고 목록·diff 는 읽기만 한다(docs/snapshot/DESIGN.md §8).
- 실제 색인과 ref 를 고치는 것 — 체크포인트(`add`·`commit`), `snapshot` 도구의 복원(`GitSnapshot.restore` 의 `checkout <커밋> -- <경로>`, 어느 스냅샷을 고르는 것까지), Clear·Undo 의 기준점 ref 옮기기 — 은 모두 `GitSnapshot._lock` 안이다. 두 루프(턴·에이전트)가 함께 돌아도 한 쪽의 체크포인트와 다른 쪽의 복원이 한 색인을 동시에 고치지 않는다.
- 큰 무시된 폴더 빼기(`AGENT_CLI_SNAPSHOT_IGNORED_MAX_MB`, 기본 끔): `GitSnapshot.init` 이 세션에 한 번 `left_out` 을 정한다(`snapshot_ignored` 가 무시된 폴더와 크기를 센다). 뺀 것은 `add` 범위·색인·폴더 걷기에서 빠지고 스냅샷 커밋의 본문(`Left-out: <JSON>`)에 적힌다 — 되돌리기·기록 목록·Changes 비교는 지금 뺀 것과 그 스냅샷이 뺀 것을 함께 건너뛴다. 그동안 `path` 는 git 에 글자 그대로 가고(`_spec`), 되돌리기는 `_write_listed` 한 자리로만 쓴다 — 쓸 파일의 목록에서 뺀 것을 빼고, 남은 것이 뺀 것을 덮거나 지우면 하지 않는다. 오래 걸린 스냅샷의 한 줄(`slow_line`)은 `10_snapshot.py` 가 화면에 낸다 — 시작 스냅샷의 것도 첫 루프가 설 때(그 전에는 web 에 연결한 사람이 없다).
- 스냅샷 색인과 디스크의 저장소 경계: 체크포인트(`_lock` 안, 실제 색인)와 Changes 셈(임시 색인)이 같은 두 단계를 거친다 — `GitSnapshot._align_index_with_repos`(`.git` 이 사라진 gitlink·커밋 있는 저장소가 된 일반 폴더를 색인에서 뺀다; 무엇을 뺄지는 `snapshot_nested.index_paths_to_untrack`) 뒤 `_stage_workspace`(`add` 가 커밋 없는 하위 저장소를 거부하면 그 호출에서만 빼고 다시). 되돌리기는 쓸 파일의 목록(`_would_write`)이 저장소를 담은 폴더를 지우게 되면 거절한다(`snapshot_nested.repository_replaced_by`). 체크포인트 실패는 `stats.failing_since`·`failure` 에 남고 Changes 안내 줄이 된다(docs/snapshot/DESIGN.md §9).

### 14.2 라이프사이클 이벤트 (`hooks/events.py`)

| 이벤트 | 시점 | 함수명 |
|--------|------|--------|
| OnSessionStart | 런 시작 | `on_session_start(ctx)` |
| PreLLMCall | LLM 호출 직전 (매 턴) | `pre_llm_call(ctx)` |
| PostLLMCall | LLM 응답 수신 후 | `post_llm_call(ctx)` |
| PreToolUse | 도구 실행 직전 | `pre_tool_use(ctx)` |
| PostToolUse | 도구 실행 직후 | `post_tool_use(ctx)` |
| OnTurnEnd | 턴 종료 후 | `on_turn_end(ctx)` |
| OnAgentStart / OnAgentEnd | agent run 앞뒤 | `on_agent_start(ctx)` / `on_agent_end(ctx)` |
| OnSkillStart / OnSkillEnd | 스킬 앞뒤 | `on_skill_start(ctx)` / `on_skill_end(ctx)` |
| OnSessionEnd | 런 끝 (finally) | `on_session_end(ctx)` |

### 14.3 Python Hook 파일 규약

```python
# .agent-cli/hooks/00_memory.py
EVENTS = ["OnSessionStart", "OnTurnEnd"]

def on_session_start(ctx):
    memories = ctx.search_memory("project context")
    if memories:
        ctx.inject_system_section("Memory", format_memories(memories))
```

- `EVENTS` 로 구독할 이벤트를 선언하고, 이벤트의 snake_case 이름으로 함수를 둔다(`EVENT_TO_FUNC`).
- 밑줄로 시작하는 파일은 훅이 아니다.

### 14.4 HookContext (`hooks/context.py`)

- **조작**: `inject_message()`, `inject_system_section()`, `remove_system_section()`
- **도구 제어** (PreToolUse): `block(reason)`, `modify_input(new_input)`
- **MCP 메모리**: `store_memory()`, `search_memory()`, `read_memory()` — MCP 매니저가 없으면 아무것도 안 한다

### 14.5 실행 순서

```
이벤트 → HookContext → Python 훅(내장 → 프로젝트, 파일 이름 순) → 셸 훅(hooks.json)
```

### 14.6 루프 통합

```
AgentLoop.run()
  ├─ _setup() 뒤 OnSessionStart
  ├─ _execute_turn()
  │   ├─ PreLLMCall → 주입된 시스템 섹션 반영
  │   ├─ LLM 호출
  │   ├─ PostLLMCall
  │   ├─ ToolBridge 실행 경로
  │   │   ├─ PreToolUse (셸 훅 명령은 락을 켜면 따로 배타 — §6.7)
  │   │   ├─ OnAgentStart / OnSkillStart (agent run·스킬)
  │   │   ├─ 도구 실행 (잎 도구는 부수효과 락 안 — §6.7)
  │   │   ├─ OnAgentEnd / OnSkillEnd
  │   │   └─ PostToolUse (셸 훅 명령은 락을 켜면 도구가 놓은 뒤 따로 배타)
  │   └─ OnTurnEnd
  └─ OnSessionEnd (finally)
```

---

## 15. 설계 원칙

1. **모델은 commodity, harness가 성패를 결정한다** — 파싱 구제, 과대 출력 처리, 해시라인 편집 등 harness 레벨의 처리가 핵심
2. **와이어 모양은 모델에 묶는다** — 방언은 스펙(데이터)이고 모델마다 바인딩한다. 서버가 함수 호출을 파싱하는 환경이면 `native_fc`
3. **소형 모델 우선 설계** — 보수적 출력 상한, 구제 가능한 모양은 막지 않는다, 스키마 자동 변환
4. **비용 제로 보정 우선** — LLM 재호출 없이 harness 에서 보정 (ref 구제, 타입 변환)
5. **점진적 기능 저하** — 기능 미지원 시 에러 대신 다음 폴백으로 (도구 광고 조건, 감지 실패 시 기본값)
6. **모듈 수준 import 순환 0** — 위층을 올려다보는 지연 import 는 이름 붙인 목록으로만 둔다 (§3.2, `tests/test_import_graph.py`)
