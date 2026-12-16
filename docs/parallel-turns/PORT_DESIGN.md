# 병렬 턴 이식 설계 (W0) — "병렬 추론, 직렬 부수효과"

> 상태: **설계(W0)** · 작성 2026-12-16 · 코드 변경 없음.
> 기준: main `28667802` (v10.189.0) · 연구 분기 `upstream/research/multiplayer-coding-agents` tip `3c48fd4b` (2026-08-14) ·
> merge-base `a6ad48d9` (2026-07-27, 7.28.1). main 은 merge-base 뒤로 커밋 812개가 더 있다.
> 연구 분기는 체크아웃하지 않고 `git show`·`git diff a6ad48d9 <분기>` 로 읽었다. 아래에서 연구 분기 경로·커밋은 그 분기 기준이고,
> main 줄 번호는 `28667802` 기준이다. 코드로 확인하지 못한 것은 **(확인 필요)** 로 적었다.

## 0. 결론 먼저

1. **순서: 예상대로 효과 분류 → 효과 락이 먼저다.** 다만 전제 하나는 고친다. main 의 "한 스텝 안에서 `agent` 를 병렬로 묶어 돌리는 기능"은
   v10.141.0 에서 없어졌다. 근거는 `loop/dispatch.py:835-838` 주석이고, ARCHITECTURE §5.1 의 "연속 `agent` run 병렬 묶음" 서술은 낡았다.
   지금 동시 쓰기는 **상주 에이전트 스레드**(`agent-{key}`, `subagent/agents_live.py:1265`)에서 생긴다. 에이전트마다 자기 루프로
   같은 `AgentLoop`/`TurnDispatcher`/`ToolBridge` 경로를 돌고, 작업 디렉터리를 공유한 채 main 과도, 서로와도 동시에 돈다. 그 사이에 쓰기 락은 없다.
   main 의 락 전수 목록(§2.1)에 파일·효과 락이 없다. 그래서 효과 락은 병렬 턴이 없어도 **지금 바로 쓸모가 있다**.
2. 연구 분기의 효과 락은 턴 레지스트리·컨텍스트·턴 id 에 **의존하지 않는다**. `effect_lock.py` 가 import 하는 것은 `effect.py`,
   `turn_metrics.py`, `_confine.workspace_root()` 셋이고, 셋째는 main 에 이미 있다(`tools/_confine.py:70`). 따라서 단독으로 이식할 수 있다.
3. 병렬 턴 코어는 **텍스트 이식이 안 된다.** 연구 분기는 옛 `main.py` 워커 루프와 `input_queue.py` 를 고쳤다. main 에서 그 자리는
   `pump.py`·`actor.py`·`post/office.py`·`main_input.py`·`web/surface.py` 로 바뀌었고, `input_queue.py` 는 v10.147.0 에서 지워졌다.
   그래서 **계약과 테스트를 이식하고, 코드는 main 의 관용구로 다시 쓴다.**
4. 연구 분기가 풀지 않고 남긴 것이 셋 있어서 이식하면서 새로 설계해야 한다.
   - (a) **동시 턴의 화면 분리**: 연구 분기에서는 턴 태그 없는 SSE 한 줄기에 이벤트가 섞이고 스트리밍 카드도 하나다.
   - (b) **확인 카드를 기다리는 동안 효과 락을 쥐고 있는 문제**: main 의 shell 위험 명령 확인은 `tool.run` 안에서 블록된다.
   - (c) **main 의 drain-all·열린 항목 장부와 턴의 관계.**
5. 기본 동작은 끝까지 바뀌지 않는다. 새 플래그를 주지 않으면 serial 이고 락은 off 다.

## 1. 연구 분기 인벤토리

| ID | 기능 | 파일 | 플래그(기본) | 보장하는 것 | 테스트 | 커밋 |
|---|---|---|---|---|---|---|
| I1 | 효과 인텐트 | `tools/effect.py`, `tools/base.py` (`Tool.effect_intent()`, `non_workspace_or_composite`), 도구별 override | 없음 | 도구 호출 하나를 `EffectKind` 7종 중 하나로 분류한다: `FILE_READ`·`FILE_WRITE`·`FILE_DELETE`·`SHELL`·`PACKAGE`·`UNKNOWN_WORKSPACE_EFFECT`·`NON_WORKSPACE_OR_COMPOSITE`. 선언하지 않은 도구는 배타(fail-closed)다. | `tests/test_effect_intent.py` (`TestDefaultIsExclusive`, `TestFileTools`, `TestShell`, `TestCompatibilityMatrix`) | `e1d5e011`, `704f91a5` |
| I2 | 효과 락 | `tools/effect_lock.py`. 배선은 `loop/tool_bridge.py::_invoke_regular` 와 `loop/dispatch.py::_dispatch_edit_batch` | `--lock-scope {conflict\|workspace\|off}`, web 전용. 기본 `None` 이면 parallel 일 때 conflict, 아니면 off | 충돌하는 효과만 직렬화한다. 경로가 다른 읽기·쓰기는 병렬로 돈다. 같은 경로면 읽기·쓰기 구분 없이 직렬이다. SHELL·DELETE·PACKAGE·UNKNOWN·빈 경로는 작업공간 전체를 배타로 잡는다. 작업공간마다 큐 하나, 엄격 FIFO, 추월 없음. 경로는 `resolve` 로 정규화하고, 하드링크나 해석 실패는 배타로 처리한다. | `tests/test_effect_lock.py`(`TestCompatibilityMatrix`, `TestFairness`, `TestScopes`, `TestReleaseAndCleanup`, `TestAblationLostUpdate`, `TestNoDeadlockWithNestedTools`, `TestCooperativeProcessBoundary`, `TestLoopIntegration`, `TestEditBatchPath`), `test_parallel_turns_e2e::TestEffectLockUnderRealParallelTurns` | `64d86d7e`, `704f91a5`, `b9a11cfe`(테스트) |
| I3 | append 직렬화 | `fsio.py` (`_APPEND_LOCKS`, 64 stripe) | 없음 | 같은 파일에 동시에 append 해도 레코드가 섞이지 않는다. 비원자 O_APPEND 마운트(WSL drvfs, NFS)에서 128줄 중 45줄만 남던 것을 막는다(프로세스 안 한정). | `tests/test_fsio.py::TestAppendLineConcurrency`(4) | `91da8d3f` |
| I4 | 컨텍스트 동시 안전 | `context/manager.py` (RLock, `commit_atomic`, `get_messages(origin_turn, filter_inflight)`, 3단계 낙관적 압축, `_bulk_gen`, 기아 관용, `_commit_seq`) | 없음 | 행동과 관찰 사이에 다른 턴의 레코드가 끼지 않는다. `_cache` 순서와 `history.jsonl` 순서가 같다. 압축 커밋은 세대를 재검증한다. | `tests/test_context_concurrency.py`(15) | `a453a03c`, `93c74305`, `9b00a6d6` |
| I5 | 턴 레지스트리·계약 | `loop/turns.py` (`TurnRegistry`, `Turn`), `main.py web()` 분기 | `--concurrency-contract {serial\|reject\|parallel}`=serial, `--max-concurrent-turns`=4 | 턴마다 데몬 스레드 `agent-turn-t{n}` 을 띄운다. id 는 디스패치할 때 준다. 슬롯은 실패해도 `finally` 에서 회수한다. `on_change` 는 `_notify_lock` 으로 직렬화한다. serial 에서는 레지스트리를 아예 만들지 않는다. | `test_turn_registry`(34), `test_parallel_turns_e2e`(12), `test_web_boot_wiring`(21), `test_web_command`(+11) | `c61552f7`, `b9a11cfe` |
| I6 | per-user 게이트 | `turns.py::_next_eligible_locked` | `--per-user-gate`=on | conn_id 하나당 활성 턴은 1개다. 대기열에서 첫 적격 항목을 꺼내므로 다른 사용자는 빈 슬롯을 쓴다. 활성 목록을 스캔해서 판정하므로 영구히 막히는 일이 없다. | `TestPerUserFairness`, `TestPerUserGateAblation` | `cee1381c`, `93e42684` |
| I7 | 턴 단위 인터럽트 | `turns.py::interrupt`, `web/server.py`(`GET /api/turns`, `POST /api/turn/{id}/interrupt`), `/api/stop` → `interrupt_all` | — | 해당 턴의 `stop_event` 만 세운다. 소유자 한정은 호출자가 `conn_id` 를 줄 때만 걸린다. 확인 시점은 턴 경계와 스트림 청크마다다. | `TestPerTurnInterrupt`, `TestStopAllParallel` | `cee1381c` |
| I8 | 거부 계약 | `web/server.py` (`reject_when_busy`) | contract=reject | 바쁜 동안 `/api/chat` 에 409 를 준다. 벤치 대조군용이고 락은 켜지 않는다. | `TestRejectContract` | `2c725a85` |
| I9 | 응답 귀속·턴 출처 | `context/manager.py::_enrich_record`(query 에 `u{n}`, 나머지에 `reply_to`, `origin_turn`, thread-local), `agents_live.request(origin_turn)`·`drain_replies(turn_id)`, `skills/executor.py`, `loop/skill_invoke.py` | — | 동시에 나온 응답은 각자 자기 질문에 귀속된다. 에이전트 회신은 요청한 턴으로 간다. 스킬 하위 루프도 턴을 물려받는다. | `test_reply_attribution`(14), `test_agents_live`(+8) | `e1d5e011`, `c61552f7`, `b9a11cfe` |
| I10 | 턴 스코핑 | `loop/prompt.py::set_turn_scope` (시스템 섹션 "Your turn") | `--turn-scoping`=on (`origin_turn` 이 있어야 작동하므로 사실상 parallel 전용) | 프롬프트가 이 턴의 요청자와 요청 인용(400자 이하)을 밝히고, 다른 사람의 말은 맥락일 뿐임을 적는다. | `test_turn_scoping`(12) | `9ff0f8ce`, `f10acae0` |
| I11 | 턴-로컬 컨텍스트·격리(P1) | `tools/turn_isolation.py`, `loop/llm.py::_fit_turn_local_view`, `loop/run.py` | `--turn-local-context`=off. 격리는 요청마다 `write_paths`·`expected_contents` 로 켠다 | 승인한 canonical 쓰기 집합 밖으로는 게시하지 않는다. 스테이징 → oracle 검증 → 파일별 `os.replace` 로 게시한다. 범위 밖 shell·에이전트·hook 은 fail-closed 다. | `test_turn_isolation`(17), `bench/multiuser/p1_adversarial.py`(19 검사) | `69c79828` |
| I12 | 동시성 계측 | `turn_metrics.py` → `{session}/turns.jsonl` (`event` 키로 TurnRecorder 행과 구분) | `--turn-metrics`=off | `turn`(enqueue/dispatch/first_token/complete/interrupt/query_added), `lock`(wait_ms/held_ms), `compact`, `reject`, `ctx`(seq), `llm_call`(토큰), `isolation` 이벤트를 남긴다. | `test_turn_metrics`(22) | `2c725a85`, `ada75c25`, `9b00a6d6` |
| I13 | seq 증분 재생 | `render/web.py::_emit` seq, SSE `id: <epoch>:<seq>`, `Last-Event-ID`/`?after=`, `replay_reset` | — | 재접속하면 놓친 이벤트만 다시 보낸다. 다른 epoch 이거나 잘린 커서면 전체 스냅샷과 `replay_reset` 을 보낸다. | `TestStreamCursor`·`TestStreamCursorWiring`·`TestSeqCursor`·`TestParseCursor`·`TestSeqAllocationOrderUnderConcurrency` | `40bd9f27`, `f10acae0` |
| I14 | 관전자 | `web/server.py::_token_role`, static(`applySpectatorMode`) | `--spectators`=off, `--view-token` | 보기 토큰으로 쓰기를 시도하면 403, 모르는 토큰은 401 이다. 읽기 라우트는 `/api/stream`·`/api/turns` 뿐이다. | `test_web_server` Spectator 5개 클래스, `tests/browser/test_spectator_mode.py`(7), `TestTrustLocalWithSpectating`(3) | `3d877efa`, `13b8a016` |
| I15 | 상태 노출 | `render/web.py::set_active_turns`, `web/instance_file.py` | — | sticky `worker_state` 가 `{busy, active_turns, pending_turns}` 를 싣는다. `status.json` 의 `active_turns` 는 0 이면 생략한다. | `TestActiveTurns`, `test_web_instance_file`(+3) | `c61552f7`, `cee1381c` |
| I16 | 벤치 하네스 | `bench/multiuser/` (`driver.py`, `mock_llm.py`, `e1_ablation`, `e2_hol`, `p4_fairness` 등) | — | 결정적인 OpenAI 호환 mock 서버로 측정한다. 일부(`*_real`)는 실모델을 쓴다. | CI 밖 | `d46d8423` 외 |

**연구 분기가 남긴 공백 (이식하면서 메운다)**

- G1 화면: WebRenderer 는 하나뿐이고, 턴 태그 없는 SSE 한 줄기로 이벤트가 나간다. `app.js` 의 스트리밍 카드도 하나라서 두 턴이 같은 카드에 섞인다(코드에서 추론). 턴 수 표시나 턴별 정지 UI 도 없다.
- G2 확인: ask·confirm 은 전역 `input_required` 하나로 돌아서 두 턴의 질문이 부딪친다.
- G3 대기 중인 턴(`_pending`)은 아직 id 가 없어 UI 에 보이지 않고, 취소할 수 없고, `shutdown` 때 소리 없이 버려진다.
- G4 효과 락 대기에는 타임아웃도 정지 인지도 없다. 대기 중인 턴은 멈출 수 없다. `gate.wait()` 중에 예외가 나면 waiter 가 큐에 남아 키가 영구히 막힐 수 있다(추론, 테스트 없음).
- G5 docstring 이 낡았다: `hold()` 의 "UNKNOWN → no lock" 은 `704f91a5` 이후로 틀렸다.
- G6 edit batch 경로는 `turn_isolation` 검사와 hook 을 건너뛴다.
- G7 bench driver 는 POSIX `.venv/bin` 경로를 가정한다.

## 2. main 위의 착지 지도

### 2.1 main 이 이미 가진 것 (재사용)

| 필요한 것 | main 에 있는 것 | 위치 |
|---|---|---|
| 요청 id | `u-N`. 프로세스 전역 카운터 하나를 u/n/r/q/c 접두가 같이 쓴다. 재개할 때 `observe_records` 로 다시 시드한다. | `item_ids.py:45`, `main_input.py:84` |
| 런별 열린 항목 장부 | `LoopState.ledger`. `complete` 의 `answers` 로 닫고, 독촉은 런당 `NAG_BUDGET=8` 까지다. | `loop/ledger.py:126`, `loop/state.py:76` |
| 런별 정지 플래그 | `MainActor.open` 이 런마다 새 `threading.Event` 를 만든다. | `pump.py:219` |
| 레코드 귀속 | history 레코드에 `author`·`request_id` 를 찍는다. 재개하면 사용자 레인별 회신 화살표를 다시 그린다. | `loop/core.py:656-713` |
| 확인·질문 | cid 별로 카드를 띄우고 먼저 온 답 하나만 받는다(`PostOffice.close_confirm` 가 bool 을 돌려주고, 두 번째 답은 409). `ask_person(owner=, stopped=)` | `web/server.py:1639-1680`, `confirm.py:106` |
| 스레드별 렌더 scope | `WebRenderer.current_scope()`·`begin_scope(parent=)`. 스레드마다 scope 스택을 가진다. | `render/web.py:485` |
| 동시 루프 선례 | 상주 에이전트 = `run_actor(AgentActor)` 스레드. main 과 같은 루프 경로를 탄다. | `actor.py:80`, `subagent/resident_loop` |
| SSE 재생 | `EventHub` 가 영속 이벤트 5000개를 deque 에 둔다. 접속할 때마다 창 전체를 재생하고 seq 는 없다. | `render/web_hub.py:98, 207` |
| 신원 | SSE 접속마다 서버가 `conn_id` 를 발급하고, 클라이언트가 POST 본문에 실어 되돌린다(서버 검증 없음). 닉네임은 서버가 배정하고 바꿀 수 있다. | `web/server.py:1612` |
| 큐 취소 | `MainInput.cancel` 은 `conn_id` 가 맞는 소유자만 취소한다. | `main_input.py` |
| 턴 계측 | `TurnRecorder` 가 `<session>/turns.jsonl` 에 쓴다(`--record-turns` 기본 on). `agent-cli stats` 가 읽는다. | `recovery/observability.py` |
| 교차 스텝 stale edit 방지 | `edit_file` 은 hashline 으로 검증한다. 다른 쓰기가 줄을 바꿨으면 해시가 맞지 않아 거절된다. | `tools/edit_file.py:1-11` |
| 쓰기 도구 목록 | `snapshot.MUTATING_TOOLS = ("shell","edit_file","write_file")`, `_confine._can_mutate` | `snapshot.py:67`, `tools/_confine.py` |

main 의 락 전수(참고): `item_ids._ALLOC_LOCK`, `PostOffice.cv`, `memory._io_lock`, `GitSnapshot._lock`, `code_index._BUILD_LOCK`,
`JobRegistry._lock`, monitor·schedule registry RLock, `AgentRegistry._save_lock`, `render.base.interactive_lock`, `WebRenderer._lock`,
`EventHub._lock`, `WebServer._queue_step/_knobs_step/_stop_lock`, `browser._LOCK`. **파일·효과 락은 없고, ContextManager 에도 락이 없다.**

### 2.2 조각별 착지점

| 연구 조각 | main 에서 놓일 곳 | 비고 |
|---|---|---|
| I1 | 신규 `agent_cli/tools/effect.py`. `tools/base.py` 의 `Tool`(366-425)에 `effect_intent()`·`non_workspace_or_composite` 를 추가한다. 도구 21종(부록 A) | `base.py:385` 주석에 따르면 배선 없이 `parallel_safe` 속성만 선언한 것이 v8.37.0 전에 크래시 원인이었다. F1 docstring 에 "선언만 하고, F2 에서 읽는다" 를 명시한다. |
| I2 | 신규 `agent_cli/tools/effect_lock.py`. 배선은 `ToolBridge._invoke_regular`(`tool_bridge.py:453`)와 `ToolBridge.dispatch_edit_batch`(`tool_bridge.py:213` → `apply_edits_batch_parts`) | `_invoke_agent`(372)에는 락을 걸지 않는다(합성 도구). |
| I3 | `fsio.py::append_line`(68) | 지금은 그냥 `open(path,"a").write(...)` 다. |
| I4 | `context/manager.py::ContextManager`(229): `add`(471), `ensure_within`(896), `compact_now`(934), `force_fit`(1372). 관찰을 붙이는 지점은 `loop/dispatch.py` **(확인 필요: 연구 분기 `_append_observation` 에 해당하는 위치)** | main 의 압축은 연구 분기 뒤로 크게 바뀌었다(`docs/context-compaction`, `docs/context-redesign`). 설계는 그대로 가져가고 코드는 새로 쓴다. |
| I5·I6 | 신규 `agent_cli/turns.py`(pump 계층). `pump.py` 의 `MainActor`(172) 옆에 병렬 actor 를 둔다. `post/office.py` 의 `next_run`/`end_run`/`absorb` 를 다중 런으로 바꾸고, `web/surface.py` 의 stop handle 을 턴별로 나눈다. `main.py::web`(2244) 플래그 | §2.3 충돌 C1–C4 |
| I7 | `web/server.py`: `GET /api/turns`, `POST /api/turn/{id}/stop`. `trigger_stop` 은 전 턴을 멈춘다. | D3 |
| I8 | `web/server.py` `POST /api/input` 의 409 (연구 분기 경로는 `/api/chat`) | 선택(F12) |
| I9 | main 은 `request_id` 로 귀속의 절반을 이미 갖고 있다. 남는 것은 레코드의 `origin_turn` 키, 회신 우편을 보낸 턴으로 라우팅하는 것(`agents_live.absorb_main` 1948·PostOffice), 스킬 하위 루프로 전파하는 것이다. | D1·D2 |
| I10 | main 의 꼬리 블록(`## Open Items`, `Ledger.block`) 옆 | 시스템 섹션에 두면 KV 캐시 접두가 턴마다 깨진다(R5). |
| I12 | 신규 계측 모듈. 출력은 `turns.jsonl` 과 다른 파일로 둔다. | D8 |
| I13 | `render/web_hub.py::EventHub.register`/`_emit` | 턴과 무관한 독립 트랙 |
| I14 | `web/server.py::_AuthMiddleware`(v10.189.0 의 Host/Origin 검사와 같은 미들웨어), `--trust-local` | 독립 트랙 |
| I15 | `render/web.py` worker_state sticky, **`agent_cli/instance_file.py`** (`web/` 에서 이동함) | F7 |
| I16 | `bench/multiuser/` 신규 | 코드 의존은 플래그 이름과 계측 파일 이름뿐이다. |

### 2.3 충돌 — main 의 "런은 하나" 가정

- **C1 pump**: `MainActor` 하나가 `take → open → run_start → ended` 를 직렬로 돈다. `ended`(288)는 빚 정산(`main_run_ended`), 감사관, `surface.run_ended` 를 런마다 실행하는데, 병렬에서는 이것들이 동시에 돈다. 감사관이 동시에 돌아도 안전한지는 **(확인 필요)**.
- **C2 PostOffice**: `next_run("main")`/`end_run` 은 main 주소에 런이 하나라고 가정한다. picked 상태가 동시에 여럿 있어도 되는지 **(확인 필요)**.
- **C3 drain-all**: 턴 경계에서 `_intake` → `PostOffice.absorb("main")` 이 사람 말과 우편을 전부 가져간다. 병렬 런 둘이 서로의 말을 가져가게 된다.
- **C4 WebSurface**: stop handle 이 하나뿐이고, docstring 에 "워커는 하나라 두 런이 겹치지 않는다" 고 적혀 있다.
- **C5 ContextManager**: 락이 없다. 루프 스레드가 쓰는 동안 웹 요청 스레드(`/api/debug/prompt`, knobs)가 락 없이 읽는다.
- **C6 상태 노출**: `status.json`·`/api/health` 의 `open_items` 가 장부 하나를 기준으로 한다.
- **C7 변경 패널**: `/api/changes`·`/api/changes/undo` 가 런 단위 스냅샷이면 동시 턴의 변경이 섞이고, undo 가 남의 턴 변경까지 되돌린다 **(확인 필요)**.
- **C8 하니스 작업 소유자**: `wake.harness_work_running(owner)`, `shell background`, 모니터의 소유자가 런이다. 턴 단위로 나눠야 한다.
- **C9 계측 파일**: `turns.jsonl` 은 `TurnRecorder` 가 소유한다. 연구 분기 계측이 같은 파일에 쓰면 `agent-cli stats` 계약과 부딪친다.
- **C10 knob**: 세션 knob 은 웹 칩으로 세션 도중에도 바뀐다. 계약이나 락 범위를 knob 으로 두면 런이 도는 중에 바뀔 수 있다.
- **C11 구조 가드 테스트**: 다음이 이식 커밋마다 터진다.
  - `test_architecture_doc`: ARCHITECTURE §2 트리에 모든 소스 파일과 한 줄 설명이 있어야 한다.
  - `test_import_graph`: §3.1 층 표와 `CYCLE_AVOIDING_LAZY` 목록이 정확히 맞아야 한다. 연구 분기의 지연 import 가 여기에 걸린다.
  - `test_import_cycles`, `test_ui_english`(사용자에게 보이는 문자열은 영어), `conftest` 의 리포 루트 쓰기 가드.

## 3. F-시퀀스

**모든 F 에 공통**

- F 하나 = 커밋 하나 = 코드 + 테스트 + 문서. 사용자 표면이 바뀌면 `docs/REFERENCE.md`, 내부 구조가 바뀌면 `docs/ARCHITECTURE.md`(§2 트리 포함)를 같이 고친다. README 는 설치나 첫 실행이 바뀔 때만 고친다.
- 플래그를 주지 않으면 동작이 바뀌지 않는다. F 마다 "기본 경로 불변" 회귀 테스트를 1건 이상 둔다.
- 새 플래그는 일반 typer 옵션으로 둔다(knob 아님, D9). 잘못된 값이면 exit 2 다(v10.187.0 규칙).
- 버전 표기는 D10 결정을 따른다.
- **공통 완료 확인**: `ruff check agent_cli/ tests/`, `ruff format --check agent_cli/ tests/` (ruff 0.16.0), Linux/WSL 에서 `pytest tests/ -m "not ollama_integration"` 전부 통과.
  아래 각 F 의 "완료" 는 이 공통 확인에 더해 그 F 에만 해당하는 확인이다.

**의존 관계**: F1 → F2 → F3 · F4 → F5 · F4 → F6 · {F2, F4, F5, F6} → F7 → F8 → F9 · F10·F11 은 독립(어느 시점에도 넣을 수 있음) · F12 는 F7(+F3) 뒤.

### F1 — 효과 인텐트 선언 (동작 변화 없음)

- **목적**: 모든 도구가 자기 부수효과를 선언하게 한다. 아직 이 값을 읽는 곳은 없다.
- **파일**:
  - 신규 `tools/effect.py`.
  - 수정 `tools/base.py`.
  - 도구 override: `read_file.py`, `write_file.py`, `edit_file.py`, `shell.py`, `code_index.py`, `view_media.py`, `snapshot_tool.py`, `virtual.py`(Complete/Wait/Ask/Message/Reply/RunSkill), `agent_tool.py`, `fetch.py`, `browser_tool.py`, `monitor_tool.py`, `schedule.py`, `history.py`, `memory_tool.py`, `tool_help.py`.
  - MCP 도구는 기본값(배타)을 상속하므로 수정하지 않는다. 분류는 부록 A 를 따른다.
- **이식할 연구 테스트**: `test_effect_intent.py` 전부. `TestDefaultIsExclusive` 의 "나머지 내장 도구는 NON_WS" 목록은 main 의 21종으로 다시 쓴다.
- **새 테스트**:
  - (1) `_ALL_TOOLS` 의 모든 도구가 `effect_intent` 를 재정의하거나 `non_workspace_or_composite` 를 명시했는지 본다. 월간 upstream 병합으로 새 도구가 들어오면 이 테스트가 분류를 강제한다.
  - (2) `view_image`·`view_video` 는 FILE_READ, `snapshot` 은 배타, `wait` 은 NON_WS 인지 본다.
  - (3) MCP 도구가 기본으로 배타인지 본다.
- **문서**: ARCHITECTURE §2 트리와 도구 절에 "효과 인텐트" 문단을 추가한다. REFERENCE 는 해당 없음(사용자 표면 없음).
- **완료**: 새 테스트와 `test_architecture_doc` 이 통과하고, diff 에서 도구의 실행 코드가 바뀌지 않았다(선언 메서드만 추가).

### F2 — 효과 락 `--lock-scope` (기본 off)

- **목적**: 충돌하는 부수효과만 직렬화한다. 병렬 턴이 없어도 main↔상주 에이전트, 에이전트↔에이전트 동시 쓰기에 바로 적용된다.
- **플래그**: `--lock-scope {off|conflict|workspace}`. **run·web 둘 다**에 두고 기본은 `off` 다(D7). 프로세스 전역이고 시작할 때 고정한다.
- **파일**:
  - 신규 `tools/effect_lock.py`.
  - 수정 `loop/tool_bridge.py`(`_invoke_regular`, `dispatch_edit_batch`), `confirm.py`(D6), `main.py`(run·web 옵션).
  - 필요하면 import 그래프 테스트의 층 표와 lazy 목록.
- **연구 분기와 다르게 하는 점**:
  - (a) **정지를 인지하는 대기.** 런의 `stop_event` 를 받아 `gate.wait(timeout)` 을 반복한다. 정지되면 큐에서 waiter 를 빼고 중단을 돌려준다(G4 수리).
  - (b) **사람을 기다리는 동안 락을 내려놓는다**(D6).
  - (c) `hold` docstring 을 바로잡는다(G5).
  - (d) 계측 호출은 F3 에서 넣는다.
- **이식할 연구 테스트**:
  - `test_effect_lock.py` 에서 그대로 가져올 것: `TestCompatibilityMatrix`, `TestFairness`, `TestScopes`, `TestReleaseAndCleanup`, `TestAblationLostUpdate`, `TestNoDeadlockWithNestedTools`, `TestCooperativeProcessBoundary`.
  - main 의 `ToolBridge`·`dispatch_edit_batch` 에 맞춰 고쳐 쓸 것: `TestLoopIntegration`, `TestEditBatchPath`.
  - `test_web_command::test_unknown_lock_scope_exits_2` 는 run 에도 적용한다.
- **새 테스트**:
  - (1) 대기 중에 정지하면 빠져나오고 키가 정리된다.
  - (2) shell 위험 명령 확인을 기다리는 동안 다른 경로의 쓰기가 막히지 않는다.
  - (3) 실제 `AgentRegistry` 스레드로 상주 에이전트 둘을 띄우고 스크립트 provider 로 같은 파일을 edit 하게 한다. conflict 에서는 유실이 0 이다.
  - (4) off 에서는 상태를 만들지 않는다(기본 경로 불변).
  - (5) MCP 도구 호출은 conflict 에서 배타다.
- **문서**:
  - REFERENCE: run·web 옵션 표, 그리고 "부수효과 락" 짧은 절. 무엇이 충돌인지, shell 은 작업공간 전체를 잡는다는 것, 분리 실행된 프로세스는 락 밖이라는 것을 적는다.
  - ARCHITECTURE: §2 트리, 디스패치 절의 락 위치, 동시성 절의 락 순서.
- **완료**: `agent-cli web --lock-scope conflict` 로 두 에이전트에게 같은 파일의 서로 다른 부분을 고치게 했을 때 두 변경이 모두 남는다(스크립트 시나리오).

### F3 — 동시성 계측 `--concurrency-metrics` (기본 off)

- **목적**: 락 대기와 점유 시간을 재서 D7(기본값 전환)을 숫자로 결정한다. 이후 F 의 턴·ctx·압축 이벤트도 이 그릇에 담는다.
- **파일**:
  - 신규 계측 모듈(연구 분기 `turn_metrics.py` 에 해당. 이름은 D8 에 따라 정한다). 쓰기는 `fsio.append_line` 으로 한다.
  - `effect_lock.py` 에 emit 을 넣고, `main.py` 에 run·web 옵션을 단다.
- **출력**: `<session>/concurrency.jsonl` (D8). `turns.jsonl` 과 `agent-cli stats` 는 건드리지 않는다.
- **이식할 연구 테스트**: `test_turn_metrics.py` 의 `TestModuleContract`, `TestEffectLockEvents`(4).
- **새 테스트**: 플래그를 켜도 `turns.jsonl` 이 바이트 단위로 같다. 꺼져 있으면 파일을 만들지 않는다. 쓰기 실패는 조용히 삼킨다.
- **문서**: REFERENCE 의 옵션과 세션 파일 목록. ARCHITECTURE 의 관측 절과 트리.
- **완료**: F2 의 수동 시나리오를 플래그를 켜고 돌렸을 때 `lock` 행에 `wait_ms`·`held_ms` 가 남는다.

### F4 — 세션 파일·컨텍스트 원자성 (동작 변화 없음)

- **목적**: 여러 스레드가 같은 세션 파일과 같은 ContextManager 에 쓴다는 전제를 안전하게 만든다. 오늘 있는 C5(웹 스레드의 무잠금 읽기)도 같이 닫는다.
- **파일**:
  - `fsio.py`: stripe 락 64개.
  - `context/manager.py`: RLock, `_add_locked`, `commit_atomic`, 읽기 경로 잠금, `_commit_seq`.
  - 관찰을 붙이는 지점: 행동과 관찰을 `commit_atomic` 한 번으로 붙인다(연구 분기 `9b00a6d6` 의 교훈 — API 를 만들고 배선하지 않았던 버그).
- **락 순서 고정**: effect_lock(도구 실행 구간, ctx 를 만지지 않음) → ctx → renderer → fsio(말단). 렌더러는 ctx 를 만지기 전에 자기 락을 놓는다.
- **이식할 연구 테스트**: `test_fsio::TestAppendLineConcurrency`(4). `test_context_concurrency` 의 `TestCommitAtomic`, `TestSnapshot`, `TestAppendObservationBlockAtomicity` 는 main manager API 에 맞게 고쳐 쓴다.
- **새 테스트**: 웹 요청 스레드의 프롬프트 조회와 루프의 `add` 를 동시에 돌리는 스트레스 테스트(예외 0, 순서 보존). 직렬 경로에서 `history.jsonl` 이 바이트 단위로 같다.
- **문서**: ARCHITECTURE 컨텍스트 절에 "동시성 불변식" 과 락 순서를 적는다. REFERENCE 는 해당 없음.
- **완료**: WSL drvfs(`/mnt/d`) 위에서 fsio 동시 append 테스트가 통과한다. 비원자 O_APPEND 가 재현되는 환경이다.

### F5 — 낙관적 압축 배리어 (동작 변화 없음)

- **목적**: 다른 스레드가 쓰고 있는 동안에도 압축이 안전하게 커밋되게 한다.
- **파일**: `context/manager.py` 의 압축 경로(`ensure_within`/`compact_now`/`force_fit`)를 3단계로 나눈다.
  1. 락을 쥐고 분할하고 세대를 기록한다.
  2. 락 없이 요약을 만든다.
  3. 락을 쥐고 세대를 재검증한 뒤 anchor + retained + 그 사이 추가분을 커밋한다.
  - `_mark_bulk_mutation` 은 한 지점으로 모은다.
  - 다른 스레드가 압축하는 중이면 FIFO 비상 축출을 `hard_limit` 까지 미룬다(`93c74305` 의 기아 수리).
- **이식할 연구 테스트**: `TestCompactionBarrier`, `TestConcurrentCompactionCommitStarvation`.
- **새 테스트**: 기존 압축 테스트가 하나도 고치지 않고 통과해야 한다(직렬 결과 불변의 기준). `force_fit` 과 동시 `add` 를 같이 돌린다. `compaction.json` 이 원자적으로 쓰인다.
- **문서**: ARCHITECTURE 압축 절.
- **완료**: 요약하는 동안 다른 스레드가 `add` 를 20회 해도 커밋이 성공하고 추가분이 보존된다.

### F6 — 턴 출처·회신 라우팅 기반 (serial 에서 바이트 불변)

- **목적**: 레코드·우편·계측이 "어느 턴" 의 것인지 알게 한다. serial 에서는 키를 쓰지 않는다.
- **내용**:
  - `LoopConfig.origin_turn`(기본 ""). 비어 있으면 ctx 레코드에 `origin_turn` 키를 아예 쓰지 않는다.
  - 상주 에이전트 요청에 `origin_turn` 을 실어 보내고, 회신 우편을 그 턴에 배달한다(D2-b).
  - 스킬 하위 루프로 가는 두 경로(dispatch → run_skill, 직접 스킬 라우팅)에 전파한다(`b9a11cfe` 회귀 방지).
  - 재개할 때 복원한다. 턴 id 는 D1 을 따른다.
- **이식할 연구 테스트**:
  - `test_reply_attribution` 의 `TestSerialPathUnchanged`, `TestParallelAttribution`. `u{n}`/`reply_to` 는 main 의 `request_id` 로 바꾼다.
  - `test_agents_live` 의 `TestReplyTurnAttribution`(5), `TestReplyAttributionThroughSkillSubloop`(3).
- **새 테스트**: `t-N` 을 재시드한다(D1). 소유 턴이 있는 우편과 없는 우편이 각각 맞게 라우팅된다. 직렬 세션의 `history.jsonl` 이 바이트 단위로 같다.
- **문서**: ARCHITECTURE 의 post-office·ledger 절. history 스키마 문서(`docs/history-schema/`)에 additive 키를 적는다. REFERENCE 는 해당 없음.
- **완료**: 가짜 턴 id 두 개의 회신이 섞이지 않는다는 단위 테스트가 통과한다.

### F7 — 병렬 턴 디스패처 `--concurrency-contract parallel` (web 전용, 기본 serial)

- **플래그**:
  - `--concurrency-contract {serial|parallel}`. reject 는 F12 에서 다룬다.
  - `--max-concurrent-turns N`: 기본 4, 1 이상.
  - parallel 인데 `--lock-scope` 를 주지 않으면 conflict 가 된다. 명시하면 명시한 값이 이긴다.
- **구조**:
  - 신규 `agent_cli/turns.py` 의 `TurnRegistry` 는 연구 분기 계약을 이식한다: 디스패치할 때 id 를 주고, `finally` 에서 슬롯을 회수하고, `_notify_lock` 을 쓰고, 소유자 게이트를 두고, shutdown 때 드레인한다. **대기 중인 턴은 버리지 않고 장부에 `dropped` 로 닫는다**(G3).
  - `pump.py` 에 병렬 actor 를 둔다.
    - `take`: `u-N` 봉투 하나를 받는다.
    - `open`: 턴 스레드 `agent-turn-<id>` 를 띄우고 `MainLoop.run(start)` 를 돌린다. 턴마다 LoopState·ledger·stop_event·renderer scope 를 따로 가진다.
    - `ended`: 턴 단위로 실행한다(C1).
  - serial 에서는 레지스트리를 만들지 않는다.
- **drain 규칙** (D2):
  - `PostOffice.absorb(addr, owner=)`: 턴은 경계에서 **자기 소유자의 말과 자기 턴 앞으로 온 우편만** 흡수한다. 다른 소유자의 말은 새 턴이 된다(상한 안에서).
  - 무소유 우편은 D2-b 를 따른다.
- **web**:
  - `/api/stop`(scope=main) 은 모든 턴을 멈춘다(오늘의 계약 유지).
  - `worker_state` 는 `{busy, active_turns, pending_turns}` 를 싣는다. `status.json` 의 `active_turns` 는 0 이면 생략한다.
  - `open_items` 는 턴 장부들의 합집합이다.
  - 확인 카드는 기존의 cid 별 선착순을 그대로 쓰고 턴·소유자 라벨만 붙인다(D5).
  - 턴 스레드가 renderer scope 를 열어 **최소한의 화면 분리**를 한다. 제대로 된 UI 는 F8 이다.
- **이식할 연구 테스트**(main 구조에 맞게 고쳐 씀):
  - `test_turn_registry`: 레지스트리 의미 34건.
  - `test_parallel_turns_e2e`: 턴이 겹치는지, history 쌍이 보존되는지, 귀속이 맞는지, 기아가 없는지, 공유 꼬리 한계를 고정하는지, 같은 파일은 직렬이고 다른 파일은 병렬인지.
  - `test_web_boot_wiring` 의 `TestSerialContractBuildsNothing`·`TestParallelDispatcherWiring`·`TestQueuedMessageBecomesATurn`·`TestShutdownDrainsTheRegistry`.
  - `test_web_command::TestConcurrencyOptionValidation`, `test_web_renderer::TestActiveTurns`, `test_web_instance_file`(+3).
- **새 테스트**:
  - 소유자별 drain: A 의 추가 말은 A 턴으로 가고, B 의 말은 새 턴이 된다.
  - 턴 장부 격리: t-1 의 `complete` 가 t-2 의 `u-N` 을 닫지 못한다.
  - 무소유 우편 처리.
  - 턴이 교차된 history 를 재개해도 쌍이 맞는다.
  - 하니스 작업의 소유자가 턴이다(C8).
  - 활성 턴이 2개 이상이면 `/api/changes/undo` 가 거절되거나 턴 범위로 좁혀진다(C7, 확인 후 확정).
- **문서**:
  - REFERENCE: web 옵션, 새 절 "여러 사람이 동시에"(턴, 공정성, 정지, 한계), ledger 절에 턴 id.
  - ARCHITECTURE: pump/actor/post-office/web 절과 트리.
- **완료**: 스크립트 provider 로 사용자 둘을 시뮬레이션했을 때 B 의 첫 토큰 시각이 A 턴의 길이와 무관하다(연구 분기 `e2_hol` 을 축소해 테스트로 만든 것). 브라우저로 수동 확인한다.
- **분할 판단**: renderer scope 만으로는 화면을 도저히 쓸 수 없다고 확인되면 F8 과 합친다(착수할 때 결정).

### F8 — 턴 화면·턴 단위 정지

- **내용**:
  - SSE 이벤트에 `turn` 필드를 붙인다(scope 에서 유도).
  - `app.js` 에 턴별 카드·레인과 활성 턴 칩을 만든다.
  - `GET /api/turns`: `{id, owner, opened_by}` 만 돌려주고 본문 텍스트는 넣지 않는다.
  - `POST /api/turn/{id}/stop`(D3).
  - 대기 중인 턴도 목록에 보이고 취소할 수 있다. 취소는 기존 `/api/queue/cancel` 을 재사용한다.
- **이식할 연구 테스트**: `TestPerTurnInterrupt`, `TestStopAllParallel`, `test_turn_registry` 의 interrupt 그룹.
- **새 테스트**: `tests/web_static.py` 로 턴별 카드가 분리되는지 본다. `AGENT_CLI_BROWSER_TESTS=1` 에서 두 턴을 동시에 스트리밍하는 브라우저 테스트를 둔다. serial 에서 `/api/turns` 는 409 다.
- **문서**: REFERENCE web(턴 표시, 정지 단추). ARCHITECTURE web hub·static 절.
- **완료**: 브라우저 테스트가 통과한다(`RELEASING.md` 는 static 을 바꾸면 브라우저 테스트를 요구한다).

### F9 — 턴 스코핑 `--turn-scoping` (parallel 에서만 작동, 기본 on)

- **내용**: 연구 분기의 "Your turn" 문구를 **시스템 섹션이 아니라 꼬리 블록**(`## Open Items` 옆)에 둔다. serial 에서는 아무 일도 하지 않는다.
- **이식할 연구 테스트**: `test_turn_scoping` 의 `TestAgentLoopGating`, `TestSetTurnScope`. 바뀌는 것은 위치뿐이다.
- **새 테스트**: 턴이 바뀌어도 시스템 프롬프트가 바이트 단위로 같다(KV 캐시 접두 안정). 인용은 400자에서 자른다.
- **문서**: REFERENCE 옵션. ARCHITECTURE prompt·꼬리 절.
- **완료**: 위 테스트가 통과한다. 실모델로 소규모 확인(연구 분기 `n3c` 에 해당)은 선택이다.

### F10 — seq 증분 재생 (독립 트랙)

- **내용**: `EventHub` 에 seq 와 epoch 를 두고 SSE `id` 를 단다. `Last-Event-ID`/`?after=` 로 커서를 받고 `replay_reset` 을 보낸다. 범위 밖 커서면 전체를 재생한다. sticky 는 항상 다시 보낸다.
- **이식할 연구 테스트**: `TestStreamCursor`, `TestStreamCursorWiring`, `TestSeqCursor`, `TestParseCursor`, `TestSeqAllocationOrderUnderConcurrency`.
- **새 테스트**: main 의 `transcript_truncated` 와 함께 동작하는지 본다. `app.js` 가 `replay_reset` 을 처리하는지 본다.
- **문서**: REFERENCE web 재접속 서술. ARCHITECTURE web hub.
- **완료**: 재접속했을 때 중복 이벤트가 0 이다(브라우저 테스트).

### F11 — 관전자 `--spectators`/`--view-token` (독립 트랙)

- **내용**:
  - 토큰 역할은 `full`/`view`/`None` 이다. 보기 토큰으로 쓰면 403 이다. 보기 토큰이 `--token` 과 같으면 exit 2 다.
  - v10.189.0 의 Host/Origin 검사 뒤에서 판정한다. `--trust-local` 이면 루프백의 보기 토큰을 full 로 올린다.
- **이식할 연구 테스트**: Spectator 5개 클래스, `browser/test_spectator_mode`(7), `TestTrustLocalWithSpectating`(3).
- **문서**: REFERENCE web 옵션과 보안 절. ARCHITECTURE web.
- **완료**: 브라우저 테스트가 통과한다.

### F12 — 거부 계약과 벤치 하네스 (선택, 논문 재현용)

- **내용**: `--concurrency-contract reject` 이면 바쁜 동안 `POST /api/input` 에 409 를 준다. `bench/multiuser/` 의 driver 를 main 의 플래그와 계측 파일에 맞춘다. POSIX 가정은 그대로 두고 WSL 에서 돌린다.
- **테스트**: `TestRejectContract`. 벤치는 CI 밖이다.
- **완료**: `e1_ablation`(off 에서는 유실, conflict 에서는 0)과 `e2_hol`(serial 대비 parallel 의 TTFT 기울기) 재현 수치를 `bench/multiuser/out/` 에 남긴다.

### 보류 — I11 턴-로컬 컨텍스트·턴 격리(P1)

연구용 장치다. 요청마다 쓰기 manifest 와 oracle 을 API 로 받는다. F7 의 실사용 측정에서 "남의 턴 파일을 건드림" 이 실제로 관찰될 때 다시 본다.

## 4. 열린 결정 (사용자 결정 필요)

| # | 질문 | 선택지 | 권고 | 결과 |
|---|---|---|---|---|
| D1 | 턴 id 와 `u-N` 장부는 어떤 관계인가 | (a) 턴 id = 그 턴을 연 `u-N` (b) 새 접두 `t-N` 을 `item_ids.next_id` 공유 카운터에서 발급 (c) 연구 분기처럼 레지스트리 자체 카운터 `t{n}` | **(b)** | 턴 하나가 같은 소유자의 후속 `u-N` 을 여럿 담을 수 있으므로(D2) 턴과 요청은 1:N 이다. 공유 카운터를 쓰면 재개할 때 `observe_records` 가 재시드해 주고 id 공간도 하나로 남는다. 대신 UI·REFERENCE 에 접두가 하나 늘어난다. (c) 는 재개하면 id 가 충돌한다. |
| D2 | 병렬 모드에서 drain-all 은 어떻게 되나 | (a) 병렬이 drain-all 을 대체: 메시지마다 독립 턴(연구 분기). 같은 사용자의 후속 말은 게이트 뒤에서 기다린다 (b) **소유자별 drain**: 돌고 있는 턴은 자기 소유자의 말만 흡수하고, 다른 소유자의 말은 새 턴이 된다 (c) 모드 공존: serial 은 drain-all, parallel 은 (a) | **(b)** | main 의 "런 도중에 방향 틀기" 의미를 사용자별로 보존한다. per-user 게이트가 따로 필요 없어진다(소유자의 활성 턴이 곧 그 사람의 말을 받는 곳). serial 의 drain-all 은 바뀌지 않는다. `PostOffice.absorb` 에 소유자 필터를 추가해야 한다. |
| D2-b | 무소유 우편(모니터·예약 발화, 에이전트 사망 통지, 소유 턴이 이미 끝난 회신)은 어디로 가나 | (a) 활성 턴 중 가장 오래된 턴 (b) 소유자 `system` 인 자기 턴을 연다(상한 적용) (c) 활성 턴이 0 이 될 때까지 쌓아 둔다 | **(b)**. 단 소유 턴이 끝난 회신은 그 소유자의 다음 턴에 붙인다 | (a) 는 남의 요청을 처리하는 중인 턴에 엉뚱한 일을 끼운다. (c) 는 바쁜 방에서 굶는다. (b) 를 고르면 동시 턴 상한에 시스템 턴이 들어간다. |
| D3 | 정지 의미 | (a) `/api/stop` 은 전 턴(오늘 계약)으로 두고, 턴 단위 정지는 누구나 (b) 턴 단위 정지는 소유자만, 서버가 강제 (c) 턴 단위 정지는 넣지 않음 | **(a)** + UI 는 자기 턴에만 정지 단추를 보이고 누가 멈췄는지 기록한다 | main 의 "`user*` 는 하나의 주체" 모델(확인 카드 선착순)과 맞는다. 신원이 클라이언트 주장이라(D4) 서버가 강제해도 보안이 되지 않는다. 신뢰된 방에서만 맞는 모델이라는 점을 REFERENCE 에 적는다. |
| D4 | 신원이 클라이언트 주장이다 | (a) 지금처럼 협조 모델로 두고 문서화 (b) 접속별 비밀을 발급한다(identity 이벤트로 그 접속에만 보내고, `conn_id` 를 주장하는 POST 는 이것도 함께 보내야 함) (c) 사람마다 토큰 | **(a)** 로 F7 을 출시하고, 소유자 한정 기능이 보안 경계가 되면 (b) 를 작은 F 로 추가한다 | 공정성은 사람이 아니라 **접속** 단위다. 탭을 여럿 열면 슬롯을 더 얻는다. 로스터에 접속 id 가 보이면 남을 사칭해 큐를 취소할 수 있다(오늘도 같음). |
| D5 | 병렬에서 확인 카드는 누가 답하나 | (a) 오늘처럼 누구나, 선착순 (b) 턴 소유자만 | **(a)** + 카드에 턴·소유자 라벨 | 소유자가 자리를 비우면 턴이 멈춰 버리는 일을 피한다. (b) 는 D4 없이는 강제할 수 없다. |
| D6 | 사람 대기 중의 효과 락: `shell` 위험 명령 확인(`shell.py:142`)과 작업공간 밖 확인(`_confine.py:768`)은 `tool.run` 안에서 블록되는데, 그동안 SHELL 배타 락을 쥐고 있으면 방 전체의 쓰기가 사람을 기다린다 | (a) 브리지에서 감싸되 `confirm.ask_person` 이 현재 스레드의 hold 를 내려놓았다가 다시 큐 끝에 선다 (b) 도구 안에서 확인을 마친 뒤 좁게 감싼다(도구마다 배선) (c) 받아들인다 | **(a)** | 한 지점에서 감싸므로 MCP·플러그인까지 보장이 유지된다. 세 호출 지점 모두 효과를 내기 **전에** 확인하므로 내려놓아도 원자성이 깨지지 않는다. 확인 뒤에는 순서가 다시 매겨진다(FIFO 재진입). |
| D7 | `--lock-scope` 기본값 | (a) off 로 출시하고 F3 수치를 보고 conflict 로 전환(별도 커밋) (b) 처음부터 conflict | **(a)** | "기본 동작 불변" 원칙을 지킨다. 전환 전까지는 오늘의 에이전트 간 경합이 남는다. conflict 에서는 foreground shell 이 timeout 까지 모든 쓰기를 막을 수 있어(R6) 대기 시간을 먼저 재야 한다. |
| D8 | 계측을 어디에 쓰나 | (a) 연구 분기처럼 `turns.jsonl` 에 `event` 키를 붙여 같이 쓴다 (b) 별도 파일 `concurrency.jsonl`, 플래그 `--concurrency-metrics` | **(b)** | `TurnRecorder`·`agent-cli stats` 계약을 건드리지 않는다. `--record-turns`(이미 있음)와 이름이 헷갈리지 않는다. 벤치 driver 는 파일 이름 하나만 바꾸면 된다. |
| D9 | 플래그 형태 | (a) `knobs.KNOBS` (웹 칩으로 세션 중 변경 가능) (b) 일반 typer 옵션(시작할 때 고정) | **(b)**. `--lock-scope` 는 run·web 둘 다, 나머지는 web 만 | 계약이나 락 범위가 런 도중에 바뀌면 보유 중인 락과 활성 턴의 불변식이 깨진다. `--allowed-host` 라는 선례가 있다. |
| D10 | 포크 버전 번호. upstream 은 커밋마다 `__version__` 을 올리고, 월간 병합이 예정돼 있다 | (a) 포크도 SemVer 로 올림: upstream 의 다음 번호와 충돌하고 병합할 때마다 `__init__.py` 가 충돌한다 (b) **PEP 440 local 라벨** `X.Y.Z+pt.N` (X.Y.Z = 마지막으로 병합한 upstream 버전, N = 포크 기능 카운터) (c) 별도 `__fork_version__` 속성 | **(b)** | 병합 충돌은 한 줄이고 기계적으로 푼다(upstream 버전 + 포크 라벨을 다시 붙임). 커밋 제목은 `v10.189.0+pt.1 …` 꼴이 된다. **주의**: `main.py::_parse_version`(2100)은 `+` 뒤를 버리므로 `agent-cli update` 가 upstream 릴리스를 "업데이트" 로 안내하고 설치하면 포크를 덮어쓴다(R12). 포크에서는 update 대상 리포를 바꾸거나 경고를 넣는 작은 커밋이 필요하다. PyPI 에는 local 버전을 올릴 수 없다(온프렘이므로 무관). |
| D11 | 연구 전용 조각을 어디까지 이식하나 | reject 계약, P1 격리, 턴-로컬 컨텍스트, 벤치, 관전자, seq 재생 | F10·F11 은 제품 가치가 있어 이식(독립 트랙), F12 는 논문 재현이 필요할 때만, I11 은 보류 | 보류한 것은 이 문서 §3 "보류" 에 근거와 함께 남긴다. |
| D12 | MCP·플러그인 도구의 기본 효과 | (a) 배타(fail-closed, 연구 분기 `704f91a5`) (b) 비배타 (c) 서버별로 설정 | **(a)** + 나중에 필요하면 (c) | 안전하지만, conflict 에서는 느린 MCP 호출이 방의 쓰기를 직렬화한다. F3 수치로 판단한다. |
| D13 | 동시 턴 중의 압축 | (a) 낙관적 3단계를 이식(F5) (b) 활성 턴이 2개 이상이면 압축 금지 | **(a)** | (b) 는 긴 동시 턴에서 컨텍스트가 넘친다. (a) 는 연구 분기 테스트와 기아 수리(`93c74305`)까지 검증돼 있다. 대신 main 의 압축 코드를 다시 쓰는 비용이 든다. |

## 5. 위험과 검증

### 5.1 위험

| # | 위험 | 완화 |
|---|---|---|
| R1 | 단일 런 가정이 pump·PostOffice·WebSurface·status 에 퍼져 있다(C1–C6) | 병렬 경로는 새 모듈(`turns.py`, 병렬 actor)에 두고 serial 경로는 고치지 않는다(연구 분기의 "레거시 경로 불가침"). serial 에서는 레지스트리를 만들지 않는다는 테스트로 고정한다. |
| R2 | ctx 락과 렌더러 락이 서로 교착한다 | F4 에서 락 순서를 하나로 고정하고 문서화한다. 렌더러는 ctx 를 만지기 전에 자기 락을 놓는다. 효과 락 구간 안에서는 ctx 를 만지지 않는다(연구 분기에서 관찰 커밋은 락 밖). |
| R3 | 효과 락은 **도구 호출 한 번의 진입만** 직렬화한다 | `edit_file` 은 hashline 으로 교차 스텝 stale 을 막는다. `write_file`(전체 덮어쓰기)은 다른 턴이 그 사이에 바꾼 내용을 잃을 수 있다. 락으로는 못 막는다. F7 실사용에서 관찰되면 "읽은 뒤 바뀐 파일은 `write_file` 거절" 을 별도 F 로 검토한다(연구 분기에 없는 새 설계). |
| R4 | 분리 실행된 프로세스(`shell background`, 잡)는 락 밖이다(연구 분기 가정 A4) | REFERENCE 에 명시한다. 시작 호출만 SHELL 로 잡는다. |
| R5 | 턴 스코핑을 시스템 섹션에 두면 KV 캐시 접두가 턴마다 깨진다 | F9 에서 꼬리 블록에 둔다. 시스템 프롬프트 바이트 동일 테스트를 둔다. |
| R6 | conflict 에서 오래 걸리는 foreground shell(테스트 실행 등)이 timeout 까지 방의 모든 쓰기를 막는다 | 기본 off(D7). F3 의 `held_ms` p95 를 보고 판단한다. 긴 명령은 `shell background` 를 쓰라는 기존 안내를 활용한다. |
| R7 | 변경 패널의 undo 가 남의 턴 변경을 되돌린다(C7) | F7 에서 활성 턴이 2개 이상이면 거절하거나 턴 범위로 좁힌다(착수할 때 코드 확인). |
| R8 | 월간 upstream 병합 충돌. 뜨거운 파일은 `loop/core.py`, `loop/dispatch.py`, `loop/tool_bridge.py`, `pump.py`, `post/office.py`, `web/server.py`, `render/web.py`, `context/manager.py` 다 | 새 논리는 새 모듈에 두고 기존 파일에는 얇은 훅만 둔다. F1 의 "모든 도구 선언" 가드 테스트가 새 upstream 도구의 분류를 강제한다. 병합할 때마다 이 문서의 착지점 표를 다시 확인한다. |
| R9 | 구조 가드 테스트(C11) | F 마다 ARCHITECTURE §2 트리, import 층 표, `CYCLE_AVOIDING_LAZY` 를 같은 커밋에서 갱신한다. 사용자에게 보이는 문자열은 영어로 쓴다. |
| R10 | 연구 분기의 효과 락 대기 중 예외로 키가 막힐 수 있다(G4) | F2 에서 정지를 인지하는 대기와 예외 시 waiter 제거를 넣고 테스트로 고정한다. |
| R11 | GIL | 추론은 HTTP 스트리밍 I/O 대기라 스레드로 충분하다(연구 분기 판단). F7 의 TTFT 테스트로 확인한다. |
| R12 | `agent-cli update` 가 포크를 upstream 릴리스로 덮어쓴다 | D10 참조. 버전 정책을 확정하는 커밋에서 같이 처리한다. |
| R13 | 연구 분기 수치는 merge-base(7.28.1) 시스템에서 나온 것이다 | 이식한 뒤 논문 수치를 인용하려면 F12 로 재현한다. 재현하지 않았으면 "연구 분기 실측" 으로만 인용한다. |

### 5.2 검증 방법

- **환경**: Linux/WSL, Python 3.11·3.12(CI 와 같음)과 최소 의존성 3.10. ruff 는 `ruff==0.16.0`.
- **F 마다 공통**:
  - `ruff check agent_cli/ tests/`
  - `ruff format --check agent_cli/ tests/`
  - `pytest tests/ -m "not ollama_integration"` 전부 통과
  - `web/static/` 을 바꾸는 F(F7·F8·F10·F11)는 `AGENT_CLI_BROWSER_TESTS=1` 브라우저 테스트도 돌린다.
- **동시성 테스트 작성 규칙**:
  - sleep 대신 `threading.Event`·Barrier 로 결정적으로 겹치게 만든다.
  - "최대 동시 진입 수" 카운터로 직렬/병렬을 판정한다.
  - 이식한 동시성 테스트는 착수할 때 셸 반복(예: `for i in $(seq 20); do pytest tests/test_effect_lock.py -q || break; done`)으로 흔들림이 없는지 확인한다.
  - fsio 테스트는 `/mnt/d`(drvfs)에서도 돌린다.
- **기본 경로 불변 증명**: serial 고정 시나리오의 `history.jsonl`·`turns.jsonl` 이 바이트 단위로 같은지 보고, 레지스트리와 락 상태가 생성되지 않는지 본다.
- **수치 수용 기준**(F12, CI 밖): `e1_ablation` 은 off 에서 유실이 있고 conflict 에서 0 이어야 한다. `e2_hol` 은 parallel 에서 B 의 TTFT 가 A 의 턴 길이에 무관해야 한다. 결과는 `bench/multiuser/out/` 에 남긴다.
- **작성과 검증 분리**: F 마다 구현자와 다른 검증자(리뷰 에이전트 또는 사람)가 이 문서의 "완료" 항목을 대조한다.

## 부록 A — main 도구 21종의 효과 인텐트 제안

| 도구 | 인텐트 | 근거·비고 |
|---|---|---|
| `read_file` | `FILE_READ(path)` | 연구 분기와 같다. |
| `view_image`·`view_video` (`ViewMediaTool`) | `FILE_READ(path)` | main 전용. 작업공간 밖 경로면 NON_WS **(확인 필요)** |
| `write_file` | `FILE_WRITE(path)` | 연구 분기와 같다. |
| `edit_file` (단일·batch) | `FILE_WRITE(path)` | batch 는 `dispatch_edit_batch` 에서 같은 키를 쓴다. |
| `code_index` | `UNKNOWN_WORKSPACE_EFFECT` | 지연 갱신 때 `.agent-cli/code_index.db` 에 쓴다(연구 분기 판단). main 의 `_BUILD_LOCK` 과 겹친다. 성능은 D12 와 같은 방식으로 판단한다. |
| `shell` (foreground·background 시작) | `SHELL` | 명령을 파싱하지 않는다. 경로를 추측하지 않는다. |
| `fetch` | `NON_WORKSPACE_OR_COMPOSITE` | 작업공간에 저장하는 옵션이 있으면 `FILE_WRITE` **(확인 필요)** |
| `browser` | `UNKNOWN_WORKSPACE_EFFECT` (임시) | 다운로드·스크린샷을 저장하는 위치에 따라 재분류한다 **(확인 필요)** |
| `monitor`·`schedule` | `NON_WORKSPACE_OR_COMPOSITE` | 등록만 한다. 발화는 나중에 우편으로 온다. |
| `snapshot` | `UNKNOWN_WORKSPACE_EFFECT` | 복원이 작업 트리를 바꾼다. |
| `history`·`memory`·`tool_help` | `NON_WORKSPACE_OR_COMPOSITE` | memory 는 자체 `_io_lock` 이 있다. |
| `ask`·`message`·`reply`·`agent`·`run_skill`·`wait`·`complete` | `NON_WORKSPACE_OR_COMPOSITE` | 합성 도구이거나 사람·시간을 기다린다. 이것들이 락을 쥐면 교착하거나 방 전체가 멈춘다. |
| MCP·플러그인 | `UNKNOWN_WORKSPACE_EFFECT` (기본값 상속) | D12 |

## 부록 B — 연구 분기 플래그 전표 (모두 `web` 전용, `run` 에는 없음)

| 플래그 | 기본 | 검증 | 이 설계에서 |
|---|---|---|---|
| `--concurrency-contract {serial\|reject\|parallel}` | serial | 모르는 값이면 exit 2 | F7(parallel)·F12(reject) |
| `--max-concurrent-turns` | 4 | parallel 에서 1 미만이면 exit 2 | F7 |
| `--per-user-gate/--no-per-user-gate` | on | — | D2(b)로 흡수. ablation 용 스위치는 F12 에서 필요하면 |
| `--turn-scoping/--no-turn-scoping` | on (parallel 에서만 작동) | — | F9 |
| `--turn-local-context/--shared-inflight-context` | off | — | 보류 |
| `--lock-scope {conflict\|workspace\|off}` | None → parallel 이면 conflict, 아니면 off | 잘못된 값이면 exit 2 | F2(run·web, 기본 off) |
| `--turn-metrics/--no-turn-metrics` | off | — | F3(`--concurrency-metrics`, D8) |
| `--spectators` / `--view-token` | off / None | 보기 토큰이 `--token` 과 같으면 exit 2 | F11 |
