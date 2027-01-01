# 병렬 턴 이식 설계 (W0) — "병렬 추론, 직렬 부수효과"

> 상태: **이식 진행 중** · 작성 2026-12-16(그때는 설계만, 코드 변경 없음) · F1~F4 는 구현되어 fork main 에 있다 — 각 절의 "완료" 와 "검증에서 고친 것" 이 구현 기준이다.
> 기준: main `28667802` (v10.189.0) · 연구 분기 `upstream/research/multiplayer-coding-agents` tip `3c48fd4b` (2026-08-14) ·
> merge-base `a6ad48d9` (2026-07-27, 7.28.1). main 은 merge-base 뒤로 커밋 812개가 더 있다.
> 연구 분기는 체크아웃하지 않고 `git show`·`git diff a6ad48d9 <분기>` 로 읽었다. 아래에서 연구 분기 경로·커밋은 그 분기 기준이고,
> main 줄 번호는 `28667802` 기준이다. 코드로 확인하지 못한 것은 **(확인 필요)** 로 적었다.
> 개정 2026-12-16: 이식하면서 고칠 것을 검토해 §3 "개선 반영" 과 F2·F2.1·F3·F3.1·F3.2, 결정 D14–D17 을 넣었다.
> 개정 2026-12-17: F2~F4 를 구현하며 각 절을 구현에 맞췄다. F2.2(훅 명령)를 새로 넣었고 결정 D18·D19, 위험 R15 를 더했다. F3.1(락 기본값)은 실제 작업의 계측이 올 때까지 보류다.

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
| I1 | 신규 `agent_cli/tools/effect.py`. `tools/base.py` 의 `Tool`(366-425)에 `effect_intent()`·`non_workspace_or_composite` 를 추가한다. 도구 22종(부록 A) | `base.py:385` 주석에 따르면 배선 없이 `parallel_safe` 속성만 선언한 것이 v8.37.0 전에 크래시 원인이었다. F1 docstring 에 "선언만 하고, F2 에서 읽는다" 를 명시한다. |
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
- **공통 완료 확인**: `ruff check agent_cli/ tests/`, `ruff format --check agent_cli/ tests/` (ruff 0.16.0), Linux/WSL 에서 `pytest tests/ -m "not ollama_integration and not omlx_integration and not browser"` 를 돌려 기준선의 환경 탓 실패 3개 외에 새 실패가 없다.
  아래 각 F 의 "완료" 는 이 공통 확인에 더해 그 F 에만 해당하는 확인이다.

**의존 관계**: F1 → F2 → F2.1 → F2.2 → F3 → F3.1 → F3.2 · F4 → F5 · F4 → F6 · {F2, F4, F5, F6} → F7 → F8 → F9 · F10·F11 은 독립(어느 시점에도 넣을 수 있음) · F12 는 F7(+F3) 뒤.

**개선 반영 (2026-12-16)** — 연구 분기 코드를 그대로 옮기지 않고 고쳐 옮기는 것들이다. 효과는 모두 기대이고 수치는 이식본에서 잰다.

| 개선 | 어디서 | 결정 |
|---|---|---|
| 읽기는 같은 경로의 쓰기만 기다린다. 배타 효과와 겹친 읽기는 기다리지 않고 결과에 표시한다 | F2 | D14 |
| 충돌하는 요청 뒤에서만 기다린다(엄격 FIFO 대신 충돌 순서) | F2 | D15 |
| 락 키는 대소문자와 유니코드 정규화를 접는다 | F2 | D15 |
| 파일 도구의 쓰기를 원자 교체로 — 락을 켰을 때만 | F2.1 | D16 |
| `code_index` 를 배타에서 "작업공간 전체 읽기" 로 | F2.1 | D16 |
| 계측은 락 한 번에 한 줄, 해제한 뒤에 쓴다. 누구의 락인지는 명시적으로 넘긴다(루프의 주소, F7 뒤에는 턴 번호). 집계는 하지 않고 줄을 읽는 쪽이 한다 | F3 | D8 |
| 남이 바꾼 파일 위의 `write_file` 은 거절한다 — 락을 켰을 때만 | F3.2 | D17 |
| 턴 안내는 프롬프트 꼬리에 두고(F9 그대로) 캐시 적중 토큰으로 접두 캐시가 사는지 본다 — 호출별 값은 이미 `turns.jsonl` 에 있어 새로 쓰지 않는다 | F3·F9 | R5 |

계측을 넣은 뒤 수치를 보고 정할 것: 읽기 전용 셸 명령을 배타에서 빼는 것(판정 규칙에 구멍이 있다 — `yq -i`, `xxd -r`), 다른 턴의 편집으로 밀린 줄 참조를 자동으로 다시 맞추는 것, 버려지는 긴 대화 요약.

### F1 — 효과 인텐트 선언 (동작 변화 없음)

- **목적**: 모든 도구가 자기 부수효과를 선언하게 한다. 아직 이 값을 읽는 곳은 없다.
- **파일**:
  - 신규 `tools/effect.py`.
  - 수정 `tools/base.py`.
  - 도구 override: `read_file.py`, `write_file.py`, `edit_file.py`, `shell.py`, `code_index.py`, `view_media.py`, `snapshot_tool.py`, `virtual.py`(Complete/Wait/Ask/Message/Reply/RunSkill), `agent_tool.py`, `fetch.py`, `browser_tool.py`, `monitor_tool.py`, `schedule.py`, `history.py`, `memory_tool.py`, `tool_help.py`.
  - MCP 도구는 기본값(배타)을 상속하므로 수정하지 않는다. 분류는 부록 A 를 따른다.
- **이식할 연구 테스트**: `test_effect_intent.py` 전부. `TestDefaultIsExclusive` 의 "나머지 내장 도구는 NON_WS" 목록은 main 의 22종으로 다시 쓴다.
- **새 테스트**:
  - (1) `_ALL_TOOLS` 의 모든 도구가 `effect_intent` 를 재정의하거나 `non_workspace_or_composite` 를 명시했는지 본다. 월간 upstream 병합으로 새 도구가 들어오면 이 테스트가 분류를 강제한다.
  - (2) `view_image`·`view_video` 는 FILE_READ, `snapshot` 은 배타, `wait` 은 NON_WS 인지 본다.
  - (3) MCP 도구가 기본으로 배타인지 본다.
- **문서**: ARCHITECTURE §2 트리와 도구 절에 "효과 인텐트" 문단을 추가한다. REFERENCE 는 해당 없음(사용자 표면 없음).
- **완료**: 새 테스트와 `test_architecture_doc` 이 통과하고, diff 에서 도구의 실행 코드가 바뀌지 않았다(선언 메서드만 추가).

### F2 — 효과 락 `--lock-scope` (기본 off)

- **목적**: 충돌하는 부수효과만 직렬화한다. 병렬 턴이 없어도 main↔상주 에이전트, 에이전트↔에이전트 동시 쓰기에 바로 적용된다.
- **플래그**: `--lock-scope {off|conflict|workspace}`. **run·web 둘 다**에 두고 기본은 `off` 다(D7). 프로세스 전역이고 시작할 때 고정한다.
- **규칙** (연구 분기와 다르다 — D14·D15):
  - 요청은 셋으로 나뉜다. **배타 X**(`SHELL`·`FILE_DELETE`·`PACKAGE`·`UNKNOWN_WORKSPACE_EFFECT`, 그리고 좁힐 수 없는 경로), **경로 쓰기 W(P)**, **경로 읽기 R(P)**. `NON_WORKSPACE_OR_COMPOSITE` 는 락을 지나지 않는다.
  - 충돌하는 짝: X↔X, X↔W, W(P)↔W(P), W(P)↔R(P). 충돌하지 않는 짝: W(P)↔W(Q), W(P)↔R(Q), R↔R, **X↔R**.
  - 입장: 실행 중인 것과도, 자기보다 먼저 와서 기다리는 것과도 충돌하지 않으면 들어간다. 예외는 읽기 하나다. 먼저 온 같은 경로의 쓰기가 읽기 아닌 이유로 막혀 있으면(예: 셸 뒤에서 대기) 읽기는 그 쓰기를 앞지른다. 그 쓰기가 실행 중인 읽기만 끝나면 들어갈 차례이면 읽기는 그 뒤에 선다. 어느 경우인지는 펌프마다 다시 판정한다.
  - 그래서 굶는 요청이 없다. 쓰기와 배타 요청은 먼저 온 충돌 요청을 앞지르지 못한다. 쓰기를 앞지를 수 있는 읽기는 그 쓰기가 다른 이유로 막혀 있는 동안에만 들어오고, 그 이유가 사라진 뒤에 온 읽기는 쓰기 뒤에 선다. 배타 요청은 읽기를 기다리지 않는다.
  - 읽기는 같은 경로의 쓰기가 실행 중이거나 다음 차례일 때만 기다린다. 배타 효과와 겹친 읽기는 기다리지 않고, 결과 끝에 무엇과 겹쳤는지 한 줄을 붙인다(D14).
  - `workspace` 범위는 읽기를 포함한 모든 효과를 X 로 만든다. ablation 의 "너무 넓은 락" 팔이다.
  - 락 키는 도구가 여는 경로 그대로(실행 디렉터리 기준, `~` 는 펼치지 않는다)를 `resolve(strict=False)` 하고 NFC 로 정규화한 뒤 `casefold` 한 것이다. 대소문자나 정규화만 다른 두 이름이 한 키가 된다. 대소문자를 구분하는 파일시스템에서는 그런 두 파일이 차례로 돌 뿐이다(안전한 쪽으로 틀린다). 하드링크 이름이 여럿인 파일의 쓰기와 해석에 실패한 경로는 X 다.
- **파일**:
  - 신규 `tools/effect_lock.py`. 상태는 프로세스에 하나다(작업공간이 프로세스에 하나이므로 연구 분기의 키별 사전은 두지 않는다).
  - 수정 `loop/tool_bridge.py`(`_invoke_regular`, `dispatch_edit_batch`), `subagent/confirms.py`(D6), `main.py`(run·web 옵션).
  - D6 의 자리는 `confirm.py` 가 아니라 `ConfirmsMixin.ask_confirm` 이다. `confirm` 은 `tools/` 보다 아래층이라 락 모듈을 import 할 수 없고, 모든 확인의 기다림은 `ask_confirm` 한 곳을 지난다.
- **연구 분기와 다르게 하는 점**:
  - (a) **정지를 인지하는 대기.** 런의 정지 콜러블을 받아 `gate.wait(timeout)` 을 반복한다. 정지되면 큐에서 자기를 빼고 다음 대기자를 진행시킨 뒤, 도구를 실행하지 않고 정지 결과를 돌려준다(G4 수리). 기다리는 중의 예외도 같은 정리를 거친다(R10). 정지는 줄 서기 전과 들어간 직후에도 한 번씩 본다(앞선 호출이 락을 놓는 순간에 선 정지를 놓치지 않게). 이렇게 끝난 호출은 실행되지 않았으므로 훅이 실행 전에 막은 호출과 같이 실행 기록·PostToolUse·이력을 남기지 않는다.
  - (b) **사람을 기다리는 동안 락을 내려놓는다**(D6). 확인이 끝나면 큐 끝에 다시 선다. 다시 서 있는 동안 정지되면 그 확인은 `STOPPED` 로 끝난다(도구는 효과를 내지 않는다).
  - (c) `hold` docstring 을 바로잡는다(G5).
  - (d) 계측 호출은 F3 에서 넣는다.
  - (e) 한 스레드가 락을 쥔 채 다시 락을 요구하면 `RuntimeError` 다. 잎 도구는 다른 잎 도구를 부르지 않는다는 불변식이 깨진 것이고, 조용한 교착 대신 그 호출이 실패한다.
- **이식할 연구 테스트**:
  - `test_effect_lock.py` 에서 가져올 것: `TestCompatibilityMatrix`, `TestFairness`, `TestScopes`, `TestReleaseAndCleanup`, `TestAblationLostUpdate`, `TestNoDeadlockWithNestedTools`, `TestCooperativeProcessBoundary`. 읽기 규칙과 입장 규칙이 바뀐 만큼 고친다(같은 경로 읽기끼리는 병렬, 셸 뒤의 읽기는 진행).
  - main 의 `ToolBridge`·`dispatch_edit_batch` 에 맞춰 고쳐 쓸 것: `TestLoopIntegration`, `TestEditBatchPath`.
  - `test_web_command::test_unknown_lock_scope_exits_2` 는 run 에도 적용한다.
- **새 테스트**:
  - (1) 대기 중에 정지하면 빠져나오고 상태가 정리된다. 뒤에 있던 대기자는 진행한다.
  - (2) shell 위험 명령 확인을 기다리는 동안 다른 경로의 쓰기가 막히지 않는다. 확인 뒤 다시 서 있는 동안 정지하면 명령은 실행되지 않는다.
  - (3) 실제 `AgentRegistry` 스레드로 상주 에이전트 둘을 띄우고 스크립트 provider 로 같은 파일을 edit 하게 한다. conflict 에서는 유실이 0 이다.
  - (4) off 에서는 상태를 만들지 않는다(기본 경로 불변).
  - (5) MCP 도구 호출은 conflict 에서 배타다.
  - (6) 입장 규칙: W(P) 가 실행 중이고 W(P) 가 기다릴 때 W(Q) 는 바로 들어간다. X 가 기다릴 때 뒤에 온 W 는 앞지르지 못한다. R(P) 가 계속 들어와도 기다리던 W(P) 는 자기 차례에 들어간다. X 가 실행 중이고 W(P) 가 기다릴 때 R(P) 는 바로 들어가고, X 가 끝난 뒤에 온 R(P) 는 W(P) 뒤에 선다.
  - (7) 읽기: 셸이 도는 동안 읽기가 바로 끝나고 결과에 표시가 붙는다. 겹치지 않은 읽기에는 표시가 없다. 같은 경로의 쓰기가 도는 동안의 읽기는 그 쓰기가 끝난 뒤의 내용을 본다.
  - (8) 락 키: 대소문자만 다른 이름, NFC·NFD 만 다른 이름, 아직 없는 파일의 그런 이름이 한 키가 된다.
- **문서**:
  - REFERENCE: run·web 옵션 표, 그리고 "부수효과 락" 짧은 절. 무엇이 충돌인지, shell 은 작업공간 전체를 잡는다는 것, 읽기는 셸을 기다리지 않고 표시가 붙는다는 것, 분리 실행된 프로세스는 락 밖이라는 것을 적는다.
  - ARCHITECTURE: §2 트리, 디스패치 절의 락 위치, 동시성 절의 락 순서. 효과 인텐트 문단의 "지금은 선언만 있고 읽는 곳이 없다" 를 구조 서술로 바꾼다.
- **완료**: `agent-cli web --lock-scope conflict` 로 두 에이전트에게 같은 파일의 서로 다른 부분을 고치게 했을 때 두 변경이 모두 남는다(스크립트 시나리오).

### F2.1 — 원자 교체와 작업공간 전체 읽기 (락을 켰을 때만)

- **목적**: 쓰는 중간 상태가 밖의 프로그램에 보이지 않게 하고(D16), 조회 도구가 방 전체의 쓰기를 막지 않게 한다.
- **원자 교체**: `--lock-scope` 가 off 가 아닐 때 `write_file`·`edit_file` 은 같은 폴더의 임시 파일에 쓰고 한 번의 교체로 반영한다. 권한 비트와 그룹은 옮긴다(D19). symlink 는 실제 대상을 찾아 그 자리에서 교체한다. 하드링크 이름이 여럿인 파일, 보통 파일이 아닌 것(FIFO·장치), 소유자가 다른 파일(D19)은 지금처럼 바로 쓴다. 교체를 할 수 없는 자리에서는 바로 쓰기로 물러선다(D18) — 새 파일도 같다(검증 실측: 이름이 242바이트 이상인 새 파일은 임시 이름이 한도를 넘어 락을 켰을 때만 실패했다). off 에서는 `fsio` 머리말이 적은 대로 바로 쓴다(동작 불변).
- **작업공간 전체 읽기**: 효과 종류를 하나 더한다. 어떤 경로 쓰기와도 충돌하지 않고 배타 효과와 겹치면 표시가 붙는 읽기다(경로를 모르는 R). `code_index` 를 이것으로 선언한다. 근거: 원자 교체 뒤에는 색인이 옛 내용이나 새 내용 가운데 하나를 통째로 읽고, `write_file`·`edit_file` 은 끝에 그 파일을 다시 색인한다(`post_hook`; `fetch` 의 `download_to` 는 다시 색인하지 않고 다음 질의의 증분 갱신이 크기·mtime 으로 잡는다 — 구현 때 정정). 색인 DB 쓰기는 자체 `_BUILD_LOCK` 이 직렬화한다. 한계: 바로 쓰기로 물러선 쓰기(D18·D19 — 남의 파일, 교체를 할 수 없는 자리)와 겹친 질의는 쓰는 중간의 파일을 표시 없이 읽을 수 있다. 틀리는 것은 그 질의의 결과뿐이고 색인은 위의 재색인이 바로잡는다.
- **`fetch`**: `download_to` 저장은 경로 쓰기이고 바로 쓴다. 원자 교체에 넣지 않으면 내려받는 중인 파일을 색인이 반쯤 읽을 수 있으므로 같은 방식으로 교체한다(사용자 결정 2026-12-17). 바이너리 자동 저장(`.agent-cli/tmp/downloads/`)은 하니스 임시 자리라 락 밖에 두되, 이름 정하기(`_auto_dest` 의 "없으면 그 이름")를 배타 생성으로 바꿔 같은 URL 두 번이 서로를 덮어쓰지 않게 한다. 같은 경합이 `media.fresh_upload_path`(웹 업로드·MCP 그림·`--image` 복사·`browser` 스크린샷)에도 있어, 이름 잡기를 한 곳에 두고 둘이 같이 쓴다(2026-12-17 범위에 넣음).
- **`browser`**: 저장 위치를 확인해 다시 분류한다. → 확인 결과 배타(`UNKNOWN_WORKSPACE_EFFECT`)로 둔다(구현 때 정정): 작업공간에 쓰지 않지만(내려받기 거부, 프로필은 메모리) 지금 페이지가 로컬 `file:` 인지는 세션 상태라 인자로 가를 수 없다. 읽기로 분류하면 원격 페이지를 다루는 호출에도 "파일이 바뀌고 있었을 수 있다" 는 표시가 붙는다.
- **새 테스트**: 쓰는 동안 밖에서 읽는 스레드가 빈 파일이나 잘린 파일을 한 번도 보지 않는다(off 는 찢어진 읽기를 타이밍으로 잡지 않고 바로 쓰기 경로 — inode 불변 — 를 본다; 구현 때 정정). 권한 비트·symlink·하드링크·남의 파일 각 경우. 교체가 거절되는 세 단계(임시 파일 생성·내용 쓰기·바꿔 끼우기)별 결과와 다시 시도 횟수. 이름 잡기의 동시 호출(`fetch` 자동 저장, 업로드 자리). `code_index` 호출이 경로 쓰기와 함께 들어가고 셸과 겹치면 표시가 붙는다. 새 효과 종류의 가드 테스트.
- **문서**: REFERENCE 의 "부수효과 락" 절에 "락을 켜면 파일 도구의 쓰기가 교체로 바뀐다(inode 가 바뀐다)" 를 적는다. ARCHITECTURE 의 `fsio` 설명과 도구 절.
- **완료**: 락을 켠 채 파일을 반복해서 쓰는 동안 밖의 읽기가 중간 상태를 0 회 본다(원자 교체가 되는 파일 시스템에서). 락을 꺼서 되는 쓰기는 켜도 된다.

### F2.2 — 훅 명령을 락 안으로 (락을 켰을 때만)

- **목적**: 설정 파일의 훅 명령(`hooks_config` — `PreToolUse`·`PostToolUse`·`PostToolUseFailure` 에 건 임의의 프로세스)이 효과 락 밖에서 돈다(R14). 포매터 훅이 방금 쓴 파일을 고치는 동안 다른 루프의 쓰기가 같은 파일에 들어오지 않게 한다.
- **훅은 두 층이다** (main `f8607d6c` 에서 확인):
  - 설정 파일의 훅 명령 — `hooks/shell.py::run_hooks` 가 사건과 도구 이름에 맞는 명령을 프로세스로 실행한다. 부르는 곳은 `ToolBridge._run_pre_hooks`·`_run_post_hooks` 둘이다. **이것을 락 안에 넣는다.**
  - Python 훅 — `HookRunner.fire` 가 훅 폴더의 함수를 프로세스 안에서 부른다. 내장 훅(`hooks/builtin/10_snapshot.py`)과 사용자 훅이 같은 목록에 섞여 있고, 도구 사건 말고도 `PreLLMCall`·`OnTurnEnd` 같은 사건에 걸린다. **락 밖에 둔다**: 내장 스냅샷 훅은 변경 도구마다 불리므로 배타로 감싸면 모든 쓰기가 직렬이 되고, LLM 호출 사건의 훅을 배타로 감싸면 추론이 남의 셸 명령 뒤에서 기다린다. REFERENCE 에 한계로 적는다.
- **방법**: `--lock-scope` 가 off 가 아니고 그 사건·도구에 맞는 훅 명령이 하나라도 있을 때, 그 명령들의 실행을 `SHELL` 과 같은 배타 요청으로 감싼다. 도구 호출의 보유와 겹치지 않는다 — `PreToolUse` 는 도구가 락을 잡기 전에, `PostToolUse` 는 놓은 뒤에 따로 잡는다. 맞는 명령이 없으면 락을 지나지 않는다(상태도 만들지 않는다). 겹친 읽기에 붙는 표시의 보유자 이름은 훅임을 알 수 있게 한다.
- **정지**: `PreToolUse` 훅이 락을 기다리다 정지되면 훅도 도구도 실행되지 않는다 — 기록하는 것과 건너뛰는 것은 훅이 정지로 끊긴 경우(`PRE_HOOK_STOPPED`)와 같고, 문구는 락 대기 정지의 것(`STOPPED_WHILE_WAITING`)을 쓴다(훅은 돌지 않았으므로 "훅이 돌던 중" 이라는 문구는 사실이 아니다 — 구현 때 정함). `PostToolUse` 훅이 기다리다 정지되면 훅만 건너뛰고 도구 결과는 그대로다(도구는 이미 실행됐다). 묶음 편집은 편집마다 `PreToolUse` 를 부르므로 훅이 다 맞으면 배타 구간이 편집 수 + 1 개 생긴다. 묶음이 정지로 막히면 조각에도 정지 표시를 단다(훅이 정지로 끊긴 기존 경로에는 이 표시가 빠져 있었다).
- **확인한 것** (구현 때 조사, R15 로 넘김): 내장 스냅샷 훅의 체크포인트는 스토어의 자체 락으로 직렬화되어 여러 루프에서 동시에 불려도 한 번에 하나씩 돈다. 다만 효과 락 밖에서 `git add -A --force` 로 파일을 하나씩 읽으므로 작업공간 전체를 한 시점으로 담지 않고, 원자 교체의 임시 파일을 담을 수 있다 — 실측: 교체 직전에 찍은 체크포인트에 임시 파일이 담겼고 복원하면 다시 생겼다. 임시 파일은 이 커밋에서 체크포인트·변경 셈·웹 파일 트리·zip 내려받기에서 뺀다(이름 형식의 주인은 `fsio` 하나). zip 내려받기는 훑은 뒤 사라진 파일 하나로 전체가 500 이 되던 것도 함께 고친다. `hooks.shell` 은 `722ffe4a`(v10.177.25)부터 `tools.shell` 을 import 한다 — ARCHITECTURE §3.1 의 층 표(`hooks/` 가 `tools/` 아래)와 어긋나지만 이 변경이 만든 것이 아니다(검증에서 HEAD 기준으로 확인). 표는 정리 커밋에서 다시 계산한다. 한계: 훅 명령이 같은 방의 다른 루프가 락을 지나 해야 하는 일을 기다리면 그 훅의 `timeout`(기본 30초)까지 방이 선다 — REFERENCE 에 적는다.
- **새 테스트**: 훅 명령이 도는 동안 다른 스레드의 경로 쓰기가 들어가지 않는다. 맞는 훅이 없으면 보유가 생기지 않는다. off 에서는 훅이 락을 지나지 않는다(기본 경로 불변). `PreToolUse` 훅을 기다리는 중에 정지하면 훅도 도구도 실행되지 않는다. `PostToolUse` 훅을 기다리는 중에 정지하면 결과는 그대로이고 훅은 돌지 않는다. 묶음 편집(`dispatch_edit_batch`)도 같다.
- **문서**: REFERENCE 의 "부수효과 락" 절에서 "훅은 락 밖" 을 고친다(훅 명령은 안, Python 훅은 밖). ARCHITECTURE 의 락 절.
- **완료**: 포매터 훅을 건 방에서 두 루프가 같은 파일을 고칠 때 유실이 0 이다 — 실제 상주 에이전트 둘과 파일을 고쳐 쓰는 가짜 포매터로 본다(conflict 에서는 세 변경이 다 남고 off 에서는 하나가 사라진다). 진짜 훅 프로세스를 락 아래에서 돌리는 확인은 하지 않았다.

### F3 — 동시성 계측 `--concurrency-metrics` (기본 off)

- **목적**: 락 대기와 보유 시간을 재서 D7(기본값 전환)을 숫자로 결정한다. 이후 F 의 턴·ctx·압축 이벤트도 이 그릇에 담는다.
- **파일**: `agent_cli/concurrency_metrics.py`(프로세스 전역, 기본 off, `fsio` 만 import — `enable`·`disable`·`is_enabled`·`emit`·`now_ms`). `effect_lock.py` 가 락 줄을 쓰고, `main.py` 의 `run`·`web` 이 세션 폴더가 정해진 뒤 켠다. `hold` 는 이름표 대신 `tool`·`owner` 를 따로 받는다(주인이 줄의 `owner` 와 이름표에 겹치지 않게).
- **출력**: `<session>/concurrency.jsonl` (D8). `turns.jsonl` 과 `agent-cli stats` 는 건드리지 않는다.
- **락 줄** (`event: "lock"`): 대기열에 섰던 요청 하나에 정확히 한 줄, **놓은 뒤에** 쓴다. 연구 분기는 세 줄(줄 서기·획득·해제)을 쓰고 획득 줄을 락을 쥔 채 써서 기록 시간이 보유 시간과 남의 대기 시간에 섞였다.
  - 필드: `timestamp`, `mono_ms`, `owner`(명시적으로 넘긴 루프의 주소 — 스레드 이름이 아니다. F7 뒤에는 턴 번호), `tool`(훅은 `PostToolUse hook` 꼴), `kind`, `mode`(X·W·R), `scope`, `wait_ms`(확인 뒤 다시 선 대기 포함), `held_ms`(내려놓은 시간 제외), `released_ms`, `queued_on_arrival`, `blocked_by`(`[종류, running|queued]` 의 목록), `overlap`, `outcome`(`ran`·`stopped`·`error`).
  - 경로는 글자로도 해시로도 남기지 않는다 — 판단 자료(보유 시간 p95, 셸 때문인 대기 비율, 조회·MCP 호출 빈도)에 파일별 통계가 필요 없고, 같은 파일끼리의 경합은 `mode` 와 `blocked_by` 로 보인다.
  - 대기열에 서기 전에 정지로 떠난 요청은 줄을 쓰지 않는다. 범위가 off 면 관문이 없으므로 줄도 없다.
- **모델 호출의 캐시 적중 토큰**: 새로 쓰지 않는다 — `turns.jsonl` 의 줄마다 이미 `cache_read_input_tokens` 가 있다(`--record-turns`, 기본 켬; 에이전트는 `<session>/agents/<key>/turns.jsonl`). F9 의 꼬리 배치가 접두 캐시를 살리는지는 그 값으로 본다. REFERENCE 에 적고 테스트로 고정했다(구현 때 정정).
- **비용** (마이크로 벤치 `scripts/bench_effect_lock.py`, CI 밖; i7-7820X·WSL2·ext4, 20000회 × 7번의 중앙값 — 같은 기계 안의 비교로만 읽는다): 경합 없는 경로 락 한 번이 약 30µs 이고 그 대부분은 락 키의 경로 해석(`Path.resolve`, 약 18µs)이다. 계측을 켜면 줄마다 약 50µs 가 더 든다(파일 열기·덧붙이기·닫기 — 놓은 뒤라 남의 대기에는 들지 않는다). 계측을 꺼도 락 한 번에 약 0.4µs 가 더 든다(`is_enabled()` 한 번과 시각 칸; 별도 검증자가 앞 커밋과 번갈아 다시 잰 값은 0.4~0.6µs) — 꺼진 경로와 켜진 경로를 둘로 나누지 않기로 했다(중복이 더 큰 비용이다; 2026-12-17 권고안으로 정함).
- **동시 기록**: 여러 스레드의 줄 쓰기는 모듈의 락 하나로 직렬화한다. `fsio.append_line` 은 줄이 통째로 남는 것을 운영체제의 덧붙이기 동작에 맡기는데, 검증 실측(16스레드 × 2000줄)에서 ext4 는 32000줄이 다 온전했지만 WSL 의 `/mnt/<드라이브>` 는 14577줄만 남고 4514줄이 깨졌으며 네이티브 Windows 는 29883줄이 남고 662줄이 깨졌다. **같은 성질이 `turns.jsonl`·`history.jsonl` 에도 해당한다 — 턴이 병렬이 되기 전에 F4 에서 다룬다.**
- **테스트**: 연구 분기 `TestModuleContract`·`TestEffectLockEvents` 의 뜻을 한 줄 형식으로 옮기고(`active_turns` 프로바이더는 해당 API 가 없어 옮기지 않음), 시계를 바꿔 끼워 값을 본다. 플래그를 켜도 `turns.jsonl` 이 바이트 단위로 같다. 꺼져 있으면 파일을 만들지 않는다. 쓰기 실패는 삼킨다. 기록 중에 다른 요청이 들어갈 수 있다.
- **문서**: REFERENCE 의 옵션·"동시성 계측" 절·세션 파일 목록. ARCHITECTURE 의 트리·층 표·락 절·관측 절.
- **완료**: 실제 상주 에이전트 스레드로 도는 테스트에서 `lock` 줄에 `wait_ms`·`held_ms` 가 남는다. web 에 에이전트 둘을 띄운 수동 시나리오는 돌리지 않았다.

### F3.1 — 락 기본값을 conflict 로 (D7)

- **목적**: F3 의 수치를 보고 `--lock-scope` 기본값을 `off` 에서 `conflict` 로 바꾼다. 별도 커밋이다.
- **상태 (2026-12-17)**: 보류. 판단 자료는 실제 작업 부하에서 나와야 하는데(셸 명령의 보유 시간 — R6) 구현 환경에는 모델 서버가 없다. 스크립트 provider 의 수치나 연구 분기의 옛 수치로 대신하지 않는다. `--lock-scope conflict --concurrency-metrics` 로 실제 세션을 돌린 `concurrency.jsonl` 이 생기면 진행한다. F3.2 이후는 기본값과 무관하므로 먼저 간다.
- **판단 자료**: 보유 시간의 95번째 백분위(R6), 대기의 몇 % 가 셸 때문인지, `code_index`·MCP 호출이 얼마나 잦은지. 같은 자료로 "읽기 전용 셸 명령을 배타에서 뺄지" 를 정한다.
- **문서**: REFERENCE 의 기본값. `fsio` 머리말의 "도구 대상 파일은 바로 쓴다" 가 기본 동작이 아니게 되므로 그 서술을 고친다.
- **완료**: 기본 실행에서 락이 켜지고, `--lock-scope off` 로 예전 동작이 돌아온다.

### F3.2 — 남이 바꾼 파일 위의 덮어쓰기 거절 (락을 켰을 때만, D17)

- **목적**: 락은 도구 호출 한 번의 진입만 정한다(R3). 루프 A 가 파일을 읽고, 루프 B 가 그 파일을 고치고, A 가 읽어 둔 옛 내용으로 `write_file` 을 하면 B 의 변경이 오류 없이 사라진다. 이것을 거절한다. `edit_file` 은 해시라인 참조를 락 안에서 지금 내용과 대조하므로 원래부터 안전하다.
- **두 기록**:
  - *루프가 본 판본* (`effect_lock.Seen`): 파일의 락 키 → 그 루프가 마지막으로 보거나 쓴 내용의 지문(바이트의 해시). 루프의 종류 객체에 하나(`LoopKind.seen`), 곧 **대화 하나에 하나**다. `RunContext` 는 런마다 새로 생기므로 거기 두면 "런 1 에서 읽고, 그 사이 남이 쓰고, 런 2 에서 덮어쓰기" 를 놓친다 — `RunContext.seen` 은 도구까지 넘기는 통로일 뿐이다. 런이 설 때(`ToolBridge` 생성) 만든다. 락이 `off` 면 만들지 않는다. F7 에서 턴마다로 쪼갠다.
  - *관문이 기억하는 쓰기*: W·X 요청이 `hold` 를 나갈 때 (일련번호, 루프)를 적는다. 경로마다, 그리고 배타 효과 전체에 대해 **서로 다른 루프의 최근 둘**만 둔다 — "내가 시작한 뒤 나 아닌 루프가 끝낸 것이 있나" 는 이것으로 정확히 답한다. 경로는 4,096개까지 기억하고, 넘치면 가장 오래된 경로를 버리며 그 번호를 바닥으로 올린다. 바닥이 선 뒤 새로 적히는 경로의 이력은 바닥에서 "남이 썼다" 로 시작한다(버려졌던 경로인지 가릴 수 없어서). 루프는 주인 이름이 아니라 기록 객체로 가른다 — 스킬과 그것을 부른 루프는 이름이 같아도 다른 루프다. 확인 때문에 잠시 내려놓는 것은 끝으로 치지 않고, 기다리다 정지된 요청은 적지 않으며, 실패·거절된 쓰기 요청은 쓰기로 센다(보수적).
- **무엇이 판본을 기록하나**:
  - `read_file` 의 전체 읽기 — **모델이 그 결과를 통째로 받았을 때만.** 도구는 보여 준 바로 그 바이트의 지문을 결과에 실어 보내고(`ToolResult.versions`), 브리지가 관찰을 만들 때(`observe`) 본문이 잘리지 않고 나가는 경우에만 기록한다. 결과 하나가 상한을 넘거나 턴의 출력 예산을 넘어 발췌만 나가면 버린다. 범위·검색·stat 읽기는 지문을 싣지 않는다. 일부만 본 읽기가 기록을 남기면 "남이 100번째 줄을 바꾼 뒤 1–20줄만 다시 읽고 덮어쓰기" 가 통과하기 때문이다.
  - `write_file`·`fetch` 의 `download_to` — 쓴 뒤 곧바로(모델은 자기가 쓴 내용을 안다).
  - `edit_file` — **고치기 전 내용이 기록한 판본이었을 때만** 기록을 쓴 뒤의 판본으로 옮긴다. 무조건 옮기면 "V1 읽음 → 남이 다른 줄 수정 → 내 편집 성공 → V1 기준으로 덮어쓰기" 가 통과한다.
  - 거절 — 돌려준 판본을 곧바로 기록한다(잘려 나가도). 그러지 않으면 상한보다 큰 파일은 다시 쓸 길이 없다.
- **판정** (`write_file`, 대상이 이미 있을 때, 락 안에서, 사람 확인이 끝난 뒤 쓰기 직전):
  - 기록이 있다 → 디스크의 지문과 다르면 거절(`changed`).
  - 기록이 없다 → 이 루프가 선 뒤 다른 루프가 그 경로에 썼거나 배타 효과(셸 등)를 돌렸으면 거절(`blind`). 아니면 쓴다.
  - 새 파일은 거절하지 않는다.
- **거절**: 아무것도 쓰지 않는다. 실패 결과로, 파일이 바뀌었다는 설명과 지금 내용 전체를 `edit_file` 의 불일치 화면과 같은 꼴(`current_lines`)로 돌려준다. 다음 `write_file` 은 통과하므로 모델 호출 한 번이 더 든다. 계측이 켜져 있으면 `stale_write` 한 줄(`owner`·`tool`·`reason`, 경로 없음). 상한을 넘는 실패 결과의 머리줄은 "the call failed" 로 나간다.
- **잡지 못하는 것 / 보수적으로 거절하는 것** (REFERENCE 에 적음):
  - 검사한 뒤 쓰기 직전에 밖의 프로그램이 바꾼 경우, 그 루프가 읽은 적 없는 파일을 밖의 프로그램만 바꾼 경우는 잡지 못한다.
  - 다른 루프의 셸 명령 뒤, 읽은 적 없는 기존 파일의 첫 덮어쓰기는 한 번 거절된다. 새 내용이 지금 내용과 같아도 그렇다.
  - 자기 루프의 셸·포매터 훅이 바꾼 파일은 한 번 거절된다.
  - 대소문자를 가리는 파일 시스템에서 대소문자만 다른 두 이름은 기록 하나를 같이 써서 한 번씩 거절될 수 있다.
  - 기억하는 경로 4,096개를 넘긴 뒤에는, 그 전에 선 루프의 읽은 적 없는 덮어쓰기가 한 번 거절될 수 있다.
- **검증에서 고친 것**: 발췌만 나간 전체 읽기가 판본을 기록하던 것, 기억에서 밀려난 경로에 자기 쓰기가 다시 적히면 남의 쓰기가 가려지던 것 — 둘 다 조용한 유실로 재현되어 고쳤다. 런이 선 뒤 첫 도구 호출 전에 남이 쓴 것이 보이지 않던 틈도 닫았다.
- **비용** (락을 켰을 때만): 전체 읽기마다 해시 한 번, 기존 파일 덮어쓰기마다 읽기와 해시가 두 번 더 든다. 루프의 기록에는 상한이 없다(그 루프가 만진 파일 수만큼).
- **`read_file`**: 지문과 보여 준 글이 같은 판본이 되도록 바이트로 한 번 읽어 푼다(`decode_text`). 줄끝·인코딩 16종 × 읽기 방식 7개에서 결과가 앞 커밋과 바이트까지 같다.
- **테스트**: `tests/test_stale_write.py` — "A 읽기 → B 쓰기 → A 덮어쓰기" 를 브리지 수준과 실제 상주 에이전트 둘로(끄면 유실 1, 켜면 0), 같은 루프의 순서들, 읽은 적 없는 덮어쓰기의 네 경우, 확인 대기 중의 남의 쓰기, 부분 읽기, 잘린 전체 읽기 둘, 하위 루프, 훅 명령의 소속, 런 시작 기준, 기억의 상한과 바닥, `off`.
- **완료**: 위 테스트가 통과하고, `off` 에서 `write_file`·`read_file`·`edit_file` 의 결과가 앞 커밋과 바이트까지 같다.

### F4 — 세션 파일·컨텍스트 원자성 (직렬 동작 변화 없음)

- **목적**: 여러 스레드가 같은 세션 파일과 같은 ContextManager 에 쓴다는 전제를 안전하게 만든다.
- **세션 파일의 덧붙이기** (`fsio.append_line`): 경로로 고른 락 64개 가운데 하나를 쥐고 열기·쓰기·닫기(폴더가 사라졌을 때의 다시 만들기 포함)를 한다. 키는 `abspath` 뒤 `casefold` — 상대·절대, `..`, 대소문자만 다른 표기가 한 락으로 모인다. 심볼릭 링크·하드 링크로 생긴 다른 이름은 다른 락일 수 있으나, 세션 파일은 쓰는 쪽이 경로를 한 곳에서 지으므로 그런 이름이 생기지 않는다. 파일의 inode 를 키로 쓰는 안은 락 밖에서 파일을 열어야 해서 버렸다(drvfs 실측에서 줄이 깨졌다). **프로세스 사이의 덧붙이기는 막지 않는다.**
  - 실측(16스레드 × 2000줄, 온전한 줄 / 깨진 줄): WSL `/mnt/c` 는 고치기 전 7667 / 5925 → 뒤 32000 / 0, 네이티브 Windows(Python 3.10)는 24955 / 4269 → 32000 / 0, ext4 는 앞뒤 모두 32000 / 0. 비용은 ext4 에서 경합 없는 한 번에 약 +2µs, drvfs 에서는 파일을 여닫는 13ms 에 묻힌다.
  - 이 락으로 `history.jsonl`·`turns.jsonl`·`failures.jsonl`·`verbose.jsonl`·`concurrency.jsonl`·일정 로그가 함께 보호된다. `scopes.jsonl` 도 이 길로 옮기고 그 파일만의 락을 없앴다. F3 이 계측에 둔 모듈 락도 중복이라 없앴다.
- **ContextManager**: 재진입 락 하나. 기록 목록·토큰 추정·세션 파일을 만지는 메서드는 그 락 안에서 돈다(데코레이터 `_locked`). `commit_atomic(records)` 가 여러 레코드를 한 번에 붙인다. 값 하나만 읽는 속성과 노브 setter 는 락 없이 둔다. 연구 분기의 `_commit_seq` 는 넣지 않았다 — main 에는 그것을 읽는 곳이 없다.
- **배선**: 행동과 그 관찰을 붙이는 곳(`loop/dispatch.py::_append_observation`)이 `commit_atomic` 한 번을 쓴다. 연구 분기는 API 를 만들고 배선하지 않았다가 `9b00a6d6` 에서 고쳤다 — 배선을 되돌리면 실패하는 테스트를 둔다.
- **무잠금 읽기**: 설계 때의 전제(웹 요청 스레드가 `get_messages` 를 부른다, C5)는 연구 분기 얘기였다. main 에서 락 없이 살아 있는 컨텍스트를 읽던 곳은 **fork 모드 에이전트의 작업 스레드가 부르는 `parent_ctx.fork_context_to`** 다. 앞 커밋에서 각본으로 재현하면 부모의 반쪽 줄을 복사하고, 자식의 첫 기록이 거기 이어 붙어 레코드 둘이 함께 사라졌다. 이제 그 줄이 다 쓰일 때까지 기다린다.
- **락 순서**: 부수효과 관문(도구 실행 구간 — 도구는 컨텍스트를 만지지 않고, 관찰은 관문을 놓은 뒤 붙인다) → 컨텍스트 → 렌더러 → fsio(말단, 다른 락을 잡지 않는다). 렌더러는 자기 락을 놓은 뒤에 컨텍스트를 읽는다. 레지스트리는 자기 조건 변수 안에서 컨텍스트의 락 없는 값만 읽는다.
- **직렬 경로**: 각본 실행에서 `history.jsonl` 과 프롬프트가 앞 커밋과 바이트까지 같다. `turns.jsonl` 은 시각·버전 칸을 빼면 같다.
- **남긴 것 — F5·F7 에서 다룬다**:
  - 압축이 요약 모델 호출 내내 컨텍스트 락을 쥔다. 그 동안 fork 는 기다린다. 범위를 좁히는 것은 F5.
  - 병렬 턴 전에 풀 것: 해결된 개입을 접는 일과 commit 이 한 덩어리가 아니다 / 카드가 쓰는 `last_ordinal` 이 다른 스레드의 레코드를 가리킬 수 있다 / `set_turn`·`set_session_state` 가 컨텍스트 하나에 한 자리뿐이라 레코드의 `turn` 이 섞일 수 있다 / `record_restart` 의 확인과 기록 사이에 틈이 있다.
  - 세션 폴더가 지워진 뒤 `scopes.jsonl` 도 폴더를 다시 만들어 적는다(`history.jsonl` 과 같은 규칙이 됐다. 전에는 조용히 버렸다).
- **테스트**: `tests/test_fsio.py::TestAppendLineConcurrency`(연구 분기 3개 + 직렬화 자체를 이벤트로 증명하는 1개), `tests/test_context_concurrency.py`(commit_atomic, 스냅샷, 행동·관찰 짝, fork, 읽는 스레드, 락 순서).
- **문서**: ARCHITECTURE 컨텍스트 절의 "동시성" — 불변식과 락 순서. REFERENCE 는 해당 없음.
- **완료**: 위 테스트가 WSL drvfs(`/mnt/c`) 위에서도 통과한다 — 비원자 덧붙이기가 재현되는 환경이다.

### F5 — 낙관적 압축 (직렬 결과 변화 없음)

- **목적**: 요약 모델 호출이 도는 동안 컨텍스트 락을 쥐지 않는다. F4 뒤에는 압축이 그 호출 내내 락을 쥐어서 fork 모드 에이전트의 시작이 기다렸고, 턴이 병렬이 되면 다른 턴의 `add` 가 모두 그 호출 길이만큼 멈출 것이었다.
- **세 단계** (`ensure_within` / `compact_now` / `force_fit` 공통):
  1. 락을 쥐고 어디서 자를지 정한다. "요약 진행 중" 표시를 세운다.
  2. **락 없이** 요약을 만든다(요약·매체 설명 호출, 진행 알림). 요약의 입력은 락을 쥐고 뜬 그때의 캐시다.
  3. 락을 쥐고 커밋한다 — 그때의 캐시를 **레코드 동일성으로** 다시 읽는다. 표시를 내린다.
- **요약하는 동안 세상이 바뀌었을 때** (3단계가 하는 일):

  | 2단계 동안 일어난 일 | 3단계 |
  |---|---|
  | 다른 스레드의 `add`·`commit_atomic`·재시작 기록 | 남는 레코드 뒤에 그 순서로 남는다 |
  | 비상 축출·`force_fit`·해결된 개입 접기가 레코드를 뺐다 | 빠진 채 커밋한다. 되살리지 않는다 |
  | 매체 설명·막힘 칸을 제자리에서 적었다 | 고친 레코드를 그대로 커밋한다 |
  | 다른 압축의 커밋 | 일어나지 않는다 — 표시가 1단계부터 3단계 끝까지 서 있다 |
  | 요약 실패·중단(공급자 예외, KeyboardInterrupt) | 3단계가 없다. 캐시는 원래 것에 그 사이 추가분만 더해지고 `compaction.json` 은 쓰지 않으며 표시는 내려간다 |

  불변식: 커밋이 빼는 레코드는 모두 요약의 입력에 있었다.
- **세대 카운터를 두지 않았다** (설계 때의 안과 다르다). 연구 분기는 요약 중에 벌크 변형이 있었으면 그 압축을 버렸다. 그런데 기본 비율 1.0 에서는 아래의 미룰 폭이 0 이라, 겹치는 쓰기가 비상 축출을 일으킬 때마다 압축이 버려지는 기아(`93c74305` 가 고치려던 것)가 기본 설정에서 다시 생긴다. 위치가 아니라 레코드 동일성으로 커밋하면 버릴 필요가 없다.
- **요약은 한 번에 하나**: 표시가 서 있으면 두 번째 요청은 기다리지 않고 건너뛴다 — `ensure_within` 은 아래의 미룬 축출로 이어 가고, `force_fit` 은 곧장 축출하고(서버가 이미 거절한 뒤라 미루지 않는다), `compact_now` 는 `another compaction is in progress` 오류를 돌려준다. 기다리면 다른 턴이 모델 호출 길이만큼 멈추고, 요약을 둘 돌리면 같은 구간에 값을 두 번 치른다.
- **비상 축출 미루기**: 요약이 진행 중이면 예방 축출을 `목표치 ÷ compaction_ratio` 까지 미루고, 넘으면 그 한계까지만 버린다(곧 요약될 레코드를 덜 잃는다). 루프의 목표치가 `창 × 비율 − F`(F = 시스템 + 꼬리 + 최소 출력 몫)이므로 한계 안의 캐시로도 요청은 최소 출력 몫을 남긴다. 비율 1.0(기본)에서는 미룰 폭이 0 이다. 목표치가 하한 1 로 잘린 경우(시스템 프롬프트만으로 창이 찬 경우)에는 이 부등식이 서지 않으나, 그때는 어차피 요청이 창에 들어가지 않는다.
- **`_mark_bulk_mutation`**: 렌더 미러를 버리는 한 지점. 덧붙이기가 아닌 변형 다섯 곳(압축 커밋, 축출 한 칸, 접기, resume 복원, 매체 칸 적기)이 모두 이것을 지난다.
- **`force_fit`**: 락을 놓는 동안 다른 스레드가 덧붙일 수 있으므로, "줄었나" 는 요약 중 추가된 레코드를 빼고 판정한다.
- **`compaction.json`**: 쓰는 스레드가 락을 쥔 채 원자 교체로 쓴다.
- **압축 결과의 전·후 토큰**: 그 압축의 것만 센다. "후" 는 커밋 뒤 토큰에서 요약 중에 붙은 레코드를 뺀 값, "전" 은 1단계의 토큰에서 그 사이 캐시를 떠난 레코드를 뺀 값이다(둘 다 락 안에서). 살아 있는 캐시의 크기로 재면 요약 중에 다른 스레드가 덧붙였을 때 성공한 압축이 "압축 안 됨" 으로 보고된다 — 검증에서 재현해 고쳤다. `/compact` 의 결과, 컨텍스트 뷰, `turns.jsonl` 의 압축 기록, 완료 알림이 같은 수를 쓴다.
- **레코드는 저마다 다른 객체여야 한다**: 커밋이 동일성으로 거르므로, 같은 dict 를 두 번 `add` 하면 앞 커밋과 결과가 갈린다. 지금 호출자는 모두 새 dict 를 넘긴다.
- **직렬 경로**: 기존 압축 테스트는 하나도 고치지 않고 통과한다. 각본 실행(압축 9회, `compact_now`, `force_fit` 포함)에서 프롬프트·`history.jsonl`·`compaction.json` 이 앞 커밋과 바이트까지 같다 — 이 비교는 스위트 안의 테스트가 아니라 앞 커밋 사본과의 대조 스크립트로 했다.
- **남긴 것 — F7 에서 다룬다**: F4 가 남긴 넷(접기와 commit 이 한 덩어리 아님, `last_ordinal`, `set_turn`·`set_session_state` 가 한 자리, `record_restart` 의 틈)에 더해, 압축·설명 콜백이 컨텍스트당 하나(마지막에 등록한 루프의 것)라 병렬 턴이 그 내부 상태를 같이 쓴다.
- **알고 둔 것** (드물고, 유실은 없다): 요약 중에 다른 스레드가 토큰 비율을 크게 바꾸면(첫 실측처럼 비율이 뛰는 때) 전·후가 다른 비율로 세어져 실제로 압축하고도 "압축 안 됨" 으로 보고될 수 있다 / 내보낼 레코드가 그 사이 모두 빠졌어도 요약은 커밋되는데 `/compact` 는 "Nothing to compact" 라고 한다 / 요약이 실패했을 때 `turns.jsonl` 의 `tokens_after` 는 그 사이 추가분까지 든 실제 캐시 값이다.
- **테스트**: `tests/test_context_compaction_barrier.py` — 연구 분기 `TestCompactionBarrier`·`TestConcurrentCompactionCommitStarvation` 의 뜻을 main 의 API 로(벌크 변형 테스트는 기대를 뒤집었다: 커밋은 살고 빠진 레코드는 되살아나지 않는다), 요약이 멈춰 있는 동안의 `add` 20회, fork, `force_fit`, 요청 둘, 공급자 예외, 미루기와 그 한계, "공급자를 부를 때 락을 쥐고 있지 않다".
- **문서**: ARCHITECTURE 컨텍스트 절의 "압축의 세 단계", REFERENCE 의 `/compact` 결과.
- **완료**: 요약하는 동안 다른 스레드가 `add` 를 20회 해도 커밋이 성공하고 추가분이 순서대로 남으며, 그 스레드들은 요약이 끝나기 전에 끝난다.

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
- **구현 (2026-12-17)**: 요청의 턴은 항목의 `origin_turn` → 봉투 `turn` → 요청 장부 `Row.turn` 으로 가고, 창구가 회신을 갚는 모든 길(`deliver`·`pay`·`end_run`)에서 한 곳(`_to_turn`)이 요청 줄의 턴을 회신에 단다. 기록의 `origin_turn` 은 쓰는 스레드의 범위(`origin_turn_scope`, 스레드 로컬)에서 찍고, 값이 있을 때만 `turn` 바로 뒤에 쓴다(`history.jsonl` 에만). 턴 id 의 재시드는 기록의 `origin_turn` 키에서만 한다 — 글 속의 `t-<숫자>` 는 보지 않아 직렬 재개의 id 가 앞 커밋과 같다. 사람의 `@agt` 메시지·체크인·통지·에이전트에게 가는 정지 회신은 턴이 없다.
- **F6 이 놓기만 하고 쓰지 않는 것 — F7 이 첫 사용자다**: `Postbox.take_all(turn=)`·`PostOffice.absorb(addr, turn=)`·`absorb_main(turn)` 은 테스트만 부른다(완료 기준을 행동으로 보이는 유일한 수단이라 남겼다). 이 필터는 무소유 우편과 다른 턴의 우편을 줄에 남기는데, D2-b 는 끝난 턴의 회신을 그 소유자의 다음 턴에, 무소유를 시스템 턴에 보내기로 했다 — F7 은 이 필터를 `owner` 와 합쳐 그 규칙으로 바꾼다. 엔진의 흡수(`kind.intake`)는 아직 턴을 넘기지 않는다. 그 밖에 F7 이 할 일: 턴을 여는 쪽(펌프가 `Start.origin_turn` 지정), `wait`/`arrivals_for` 의 깨움을 턴별로, 사람의 질문 답 회신(`PostOffice.answer`)과 confirm 에 턴, 요청 줄이 사라진 회신의 소유, 이름 정리(`Envelope.turn`·`Row.turn` 은 `t-N`, 레코드의 `turn` 은 LLM 턴 번호).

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

- **나눔 (2026-12-17)**: 한 커밋으로 내지 않고 다섯으로 나눈다(처음엔 넷 — `+pt.13` 을 구현하며 둘로 더 나눴다) — 나중 둘의 번호가 하나씩 밀려 턴 소유가 `+pt.14`, 웹 연결이 `+pt.15` 다. `+pt.13b` 같은 라벨은 쓰지 않는다: 업데이트 확인의 버전 비교(`main._parse_version`)가 숫자 아닌 local 라벨 조각을 버려 `+pt.13` 보다 낮게 본다. 커밋마다 직렬 기본값은 앞 커밋과 바이트가 같고, 따로 검증한다.
  | 커밋 | 내용 | 위험 |
  | --- | --- | --- |
  | `+pt.11` 선행 작업 | 세션 하나에서 턴 둘이 돌 때 깨지는 공유 상태: 턴마다의 칸(`_TurnSlot` — 턴·세션 상태·마지막 서수·압축기·설명기·기록기·미답 요청, 참조 수), `own_last_ordinal`, `records_since` 의 턴 필터, 턴 기준 개입 접기, 핀 합집합, 장부 복사 읽기, `Seen.fork`/`join`, 스냅샷 `restore` 의 저장소 락(R15) | 낮음 — 턴을 여는 쪽이 아직 없다 |
  | `+pt.12` 턴 장부와 라우팅 | `TurnRegistry`(열기·닫기·목록, id 배정, 재개 재시드), 턴별 우편(D2·D2-b, 흡수의 턴, 누가 턴을 여나, `wait`/`arrivals_for`, `answer`·confirm 의 턴, 요청 줄이 사라진 회신, 이름 정리). 라이브러리만, 연결 안 함 | 중저 |
  | `+pt.13` 펌프의 병렬 actor | 턴 열기·턴마다 스레드·`finally` 닫기, 턴별 끝정리(`_run_from`·`records_since`·`end_run`)와 감사 구간, 꺼낸 봉투·요청 줄의 `held_by`, 병렬에서 `idle` 의 뜻, 명령(`/compact` 등)을 턴 안으로, 방 전체 정지, `reconcile_actual_tokens` 재고정. 내부 필드로만 켠다 | 높음 — 핵심 경로 |
  | `+pt.14` 턴 소유(C8) | C8 owner = 턴 id(`RunContext`·도구 확인 `shell`/`_confine`·confirm owner·모니터 라우팅·계측 owner), 하네스 깨움(`accept_wait`·`wake_sources`·`WakeFacts`·체크인)과 `Mailbox.debts_to` 턴별, 소유자별 `wait_input`, StaleGuard 턴별, 장부의 기다리는 회신·열린 질문 턴별 | 높음 — `+pt.15` 전에 반드시 |
  | `+pt.15` 웹 연결 | `--concurrency-contract parallel`, `/api/stop` 전체 정지, `worker_state` `{busy, active_turns, pending_turns}`, `open_items` 합집합, confirm 라벨, 렌더러 범위 턴별, C7 undo 거절(→ 불필요로 닫음, 아래 `+pt.15` 절), parallel 에서 lock-scope 기본 conflict, REFERENCE; `+pt.14` 가 넘긴 것(턴보다 오래 사는 잡·모니터의 주인, 턴 id 표시 세 곳, 턴 상한의 명령 정책, 거절 문구 "another agent", requester-gone 통지의 턴) | 중 — UI |
- **`+pt.11` 에서 정한 것** (권고안):
  - 기록의 `origin_turn` 은 캐시 레코드에도 붙는다(F6 은 history 에만이었다) — 그래야 살아 있는 세션과 재개한 세션의 접기 뷰가 같다. 모델 메시지에는 싣지 않는다.
  - 개입 접기: 아직 열린 다른 턴의 개입은 남기고, 부른 턴과 끝난 턴의 것은 접는다. 재개에는 열린 턴이 없으니 모두 끝난 턴의 것이다. 함께 접는 직전 실패 assistant 는 같은 턴일 때만. 재개 뷰는 열린 턴이 모두 닫히고 **다음 접기가 돈 뒤의** 살아 있는 뷰와 같다 — 그 사이 살아 있는 세션은 끝난 턴이 남긴 실패·넛지 쌍을 더 든다(검증에서 재현, 코드는 두고 문구를 맞춤).
  - 덮어쓰기 거절의 "본 판본" 은 턴마다 갈라 쓰고(`fork`) 턴이 끝날 때 합친다(`join`). 앞 턴이 `write_file` 로 쓴 경로는 합친 판본으로 통과하지만, 앞 턴이 셸(X)을 돌린 뒤 이 턴의 기록에 판본이 없는(이어받지도 읽지도 않은) 기존 파일의 첫 덮어쓰기는 한 번 거절된다(병렬에서만, 안전한 쪽). 턴이 차례로 돌아도 병렬 모드면 생기고, 거절 문구의 "another agent" 가 같은 대화의 다른 턴에게는 어색하다 — `+pt.13`/`+pt.14` 에서 다룬다(지금 번호로 `+pt.15`).
  - `set_media_viewers` 는 컨텍스트에 하나 — 병렬 턴이 같은 도구 목록을 쓴다는 전제.
  - 목록에서 뺀 것: 접기와 커밋이 한 단위가 아니라는 항목(행동·관찰은 F4 부터 `commit_atomic`; 실제 위험은 남의 턴 레코드를 접는 것이었고 턴 기준 접기로 고쳤다), `record_restart` 의 틈(부팅 때와 상주 에이전트를 되살릴 때, 컨텍스트를 만든 직후 루프 전에만 돈다 — 동시에 쓰는 쪽이 없다).
  - 미룬 것: 계측 owner = 턴 id 와 C8(`+pt.13`), F6 의 남은 라우팅(`+pt.12`), `reconcile_actual_tokens`·감사 구간·`_run_from`(`+pt.13`), 병렬일 때 턴 밖 `/compact` 의 요약기(`+pt.13` 에서 명령을 턴 안으로), 레코드 앞에 그리는 카드의 `next_ordinal`(F8).
- **`+pt.12` 에서 정한 것** (권고안):
  - 턴 장부는 `PostOffice` 가 우편과 같은 락 아래에 든다(턴 → 소유자, 소유자 → 열린 턴 하나). 턴을 여는 곳은 `next_turn` 하나 — 어느 열린 턴에도 가지 않는 첫 깨우는 봉투가 그 소유자의 턴을 연다. `close_turn` 은 장부 줄이나 줄 선 봉투가 더는 가리키지 않는 끝난 턴을 잊는다. `agent_cli/turns.py` 의 `TurnRegistry(post, addr, *, max_concurrent)` 가 그 위에 열기·닫기·목록과 상한을 얹는다. 설계의 대기 목록·드레인·"대기 턴을 dropped 로 닫기" 는 두지 않았다 — 대기 중인 턴은 상자에 줄 선 봉투 그대로라 잃을 곳이 없고, 종료 처리는 연결(`+pt.13`)의 일이다.
  - 소유자: 봉투의 `origin_turn` 이 있으면 그 턴의 소유자, 없으면 새 머리 `Envelope.turn_owner`(만드는 쪽이 채운다 — `MainInput.enqueue` 는 접속이 있으면 `conn_id`(D4), 없으면 사람 주소, 예약 발화는 빈 값; 창구는 주소를 해석하지 않는다), 둘 다 없으면 `SYSTEM`. 시스템 턴도 상한에 센다.
  - D2·D2-b: 소유자의 다음 말은 그의 열린 턴이 흡수하고 다른 소유자의 말은 새 턴을 연다. 끝난 턴 앞의 회신은 그 소유자의 열린 턴이, 없으면 그 회신이 다음 턴을 연다. 무소유 우편(모니터·예약 발화·사망 통지·턴 없는 요청의 회신·요청 줄이 사라진 회신)은 시스템 턴.
  - F6 의 턴 필터는 술어(`take_all/arrivals/count(where=)`)로 바꿨다 — 같은 일을 하는 장치를 둘 두지 않는다. 설계의 `absorb(addr, owner=)` 대신 `absorb(addr, origin_turn=)`(소유자당 열린 턴이 하나라 같은 뜻). 흡수(`kind.intake`)·도착(`arrivals`)·`wait` 의 깨움은 런의 턴 기준이고, 턴은 main 상자만 가른다.
  - 사람의 질문 답은 질문 줄의 턴으로 간다. 질문·확인 줄은 `origin_turn` 을 적고, 엔진의 `ask` 와 StaleGuard 확인이 런의 턴을 넘긴다. 질문 중복 접기는 턴마다. `confirm.ask_person`·`QuestionPort.ask` 의 `origin_turn` 은 필수 인자다 — 도구 경로의 확인(`shell`·`_confine`)은 지금 `origin_turn=""` 를 명시하고, C8(`+pt.13`)에서 confirm owner 와 함께 런의 턴으로 바꾼다(빠뜨린 곳이 시그니처로 드러난다).
  - 이름: `Envelope.turn`·`Row.turn` → `origin_turn`, `_to_turn` → `_with_origin_turn`(F6 항목의 옛 이름).
  - 기록 없는 턴의 번호는 재개 뒤 다시 나올 수 있다 — 봉투·장부 줄은 저장되지 않아 가리키는 것이 없다(테스트로 고정). 턴 id 를 다른 파일(예: `concurrency.jsonl`)에 적게 되면 다시 정한다.
- **`+pt.13` 이 연결할 것** (`+pt.12` 구현 담당이 정리): 펌프가 `TurnRegistry` 로 턴을 열고 런에 `Start.origin_turn` 을 넣고 `finally` 에서 닫기, 꺼낸 봉투를 런에, 대기열 갱신 알림; `post.idle("main")` 을 읽는 곳의 턴별 의미; `end_run("main")` 이 그 턴의 줄만 닫기; `accept_wait`·`wake_sources`·`WakeFacts`·체크인(C8 owner = 턴 id), 소유자별 `wait_input`, 명령을 턴 안으로, 정지 이벤트; 도구 확인과 `RunContext` 가 턴을 들기(C8).
- **`+pt.13` 에서 정한 것** (권고안):
  - 나눔: 위 목록 가운데 턴 열기·실행·끝정리·명령·방 정지·재고정만 이 커밋에 두고, 턴 소유(C8)·하네스 깨움·소유자별 `wait_input`·StaleGuard·장부의 기다리는 회신과 열린 질문은 `+pt.14` 로 넘겼다. 하네스 job 의 소유를 지나는 별개 경로라 한 커밋이면 검토가 어렵고, 병렬 모드를 아직 아무도 고를 수 없어 앞 절반만 내도 사용자에게 닿는 틈이 없다. 지금 병렬을 켜면 생기는 틈은 이렇다 — 제자리 대기(`wait_for_human_words`)가 아무 소유자의 말에 깨고, 다른 소유자의 줄 선 명령을 턴 `""` 로 보내고, 하네스 owner 와 StaleGuard 가 주소 단위다. 그래서 `+pt.15` 앞에 `+pt.14` 가 반드시 온다.
  - 고르는 곳은 `SessionSpec.parallel_turns`(0 = 직렬, 기본) 필드다. `wire_session` 의 매개변수로 두지 않은 것은 조립이 호스트를 모른다는 가드(`test_assembly_does_not_know_its_host`) 때문이다. 플래그는 `+pt.15`.
  - 펌프의 `TurnsActor` 가 `MainInput.wait_to_open_turn`(턴 열기·꺼낸 봉투로 intake 항목 만들기·대기열 갱신 알림)으로 턴을 열고, 턴마다 스레드(`origin_turn_scope` 안, `Start.origin_turn`)에서 런을 돌리고 `finally` 에서 닫는다. 직렬 `MainActor` 는 `_run`/`_settle` 로 나눴을 뿐 동작이 같다.
  - **`held_by`**(설계에 없던 개념): 꺼낸 봉투와 요청 줄을 "어느 턴이 들고 있나" 라는 한 사실로 우편국 락 아래에 둔다. 턴별 `end_run(origin_turn=)` 이 줄과 봉투 둘 다에 필요하다. I6 검사가 둘의 어긋남을 잡는다.
  - 병렬에서 `post.idle("main")` 은 "열린 턴 없이 `next_turn` 이 기다리는 중" 이다. 회신 배달은 `idle_for(턴)` 을 본다. 빚·회신 사실·`run_ended`·`note_owes` 는 턴별이고, `QuestionPort.debts`/`reply`·`Ledger.bind_questions`·`open_debts` 의 `origin_turn` 은 필수 인자다.
  - 감사는 방이 조용해질 때 한 번, 그 사이 끝난 런 전부를 한 구간으로 본다(`runs_ended`). 설계의 "턴별 감사 구간" 과 다르다 — 턴들이 레코드를 섞어 쓰니 커서 하나로 턴마다의 구간을 낼 수 없다. 직렬에서 `runs_ended([r])` 는 옛 `run_ended` 와 같다.
  - 명령은 소유자의 턴을 열고 그 턴의 정지·턴 id 로 보낸다. 런 도중 흡수한 명령도 그 턴의 정지를 받는다. 턴 밖 `/compact` 는 마지막으로 끝난 루프의 요약기를 쓴다(병렬의 "요약기 없음" 틈이 닫혔다).
  - 정지: 방 전체 정지(■)가 모든 턴을 멈춘다. 턴마다 방 정지·세션 닫기에 묶인 `LinkedStop` 을 두고, 이미 선 방 정지는 새 턴에 넘기지 않는다. 턴 단위 정지는 F8.
  - 턴이 삼키지 않은 예외는 main 입력을 닫고, 펌프가 모든 턴 스레드를 join 한 뒤 다시 던진다 — 남는 스레드가 없다.
  - `reconcile_actual_tokens(cache_tokens_at_request=)` 는 LLM 호출 동안 다른 턴이 바꾼 만큼 다시 고정한다. `llm` 이 메시지와 캐시 토큰을 한 락 구간에서 읽는다(`messages_with_tokens`).
  - 턴 칸은 압축 배선을 이어받고, 루프가 실제로 배선한 칸만 되돌려 쓴다(`wired`). 루프 없는 턴은 마지막으로 끝난 루프의 배선을 쓰고, 아직 도는 턴의 것은 빌리지 않는다. 이 규칙으로 `+pt.11` 의 단정 하나(`test_a_turns_loop_attaches_to_its_turn_slot_for_the_run`)를 "칸이 거둬지고 배선이 컨텍스트 자기 칸에 남는다" 로 바꿨다.
  - 턴 id 를 새 파일에 적는 일은 이 커밋에 없다. `concurrency.jsonl` 에 턴 id 를 적게 될 `+pt.14` 의 권고: 재사용을 받아들인다 — 턴은 도구가 돌기 전에 query 레코드를 history 에 적으므로 `concurrency.jsonl` 의 턴 id 는 모두 history 에도 있고, history 재시드가 덮는다.
  - 거절 문구 "another agent" 가 같은 대화의 다른 턴에게 어색한 것(위 `+pt.11` 항목)은 `+pt.15` 로 넘겼다.
  - 레지스트리 API(`agents_live`·`agent_stop`·`office`)의 `origin_turn` 도 필수 인자로 했다(`QuestionPort`·`Ledger` 와 같은 이유 — 빠뜨린 호출이 시그니처로 드러난다). `origin_turn=""` 를 명시하는 곳은 셋이다 — main 밖의 호출(에이전트), 직렬 main, 아직 턴별이 아닌 main 경로(제자리 대기 중에 친 명령, 도구 확인 `shell`/`_confine`, main 의 `wait` 거절 문장을 만드는 `Mailbox.debts_to` — 모두 `+pt.14`).
  - 알고 둔 것(병렬에서만): 두 턴의 호출이 겹치면 둘째 턴의 "요청 뒤 변화" 에 첫 턴의 재고정 보정이 섞여 추정치가 그만큼 어긋나고, 겹치지 않는 다음 호출에서 바로잡힌다(한정된 오차). 턴이 열릴 때마다 `main_stop_wakes=True` 가 다시 서서 "모두 정지" 뒤에 열린 턴이 회신 깨움을 되살린다 — F8 의 정지 의미론에서 다룬다. 병렬에서 턴 `""` 가 든 줄(제자리 대기 중에 보낸 명령의 빚 등)은 어느 턴의 `end_run` 도 닫지 않는다 — `+pt.14` 의 소유자별 `wait_input` 이 없앤다. 턴 스레드의 `start()` 가 기다리는 동안 Ctrl+C 가 들면 이미 도는 스레드가 join 목록에 들지 않는 좁은 창이 있다(읽기로만 찾음) — `+pt.14` 에서 펌프를 다시 만질 때 닫는다.
- **`+pt.14` 에서 정한 것** (권고안):
  - 런의 주인: `constants.run_owner(addr, origin_turn)` — main 이고 턴이 있으면 턴 id, 아니면 주소. 턴에서 부른 스킬 런은 그 턴의 것이다(스킬의 포트 주인은 부른 쪽). `LoopConfig.run_owner`·`RunContext.owner` 를 거쳐 확인(셸·`_confine`·모니터 명령·읽기/쓰기/고치기·보기·fetch·브라우저), 효과 락의 주인, 잡·모니터의 주인, `concurrency.jsonl` 의 `owner`, 턴 꼬리에 보이는 잡이 모두 런의 주인을 쓴다(C8). `RunContext` 는 주인 하나만 들고, 턴이 필요한 곳(셸·`_confine` 의 확인)은 `constants.turn_of(owner)` 로 끌어낸다 — 비지 않은 턴은 포트 주인이 main 인 런(턴의 런, 턴에서 부른 스킬 런, `Caller.main_session`)에만 있어 `turn_of(run_owner(addr, turn)) == turn` 이 모든 런에서 성립한다(같은 사실을 두 칸에 두지 않는다).
  - 턴 앞으로 오는 보고·체크인: `deliver`·`fire_checkin` 은 턴 주인 앞이면 main 상자에 그 턴의 `origin_turn` 을 달아 넣는다 — 열린 턴이 받고, 닫혔지만 아직 장부가 기억하는 턴이면 그 사람의 다음 턴이, 잊힌 턴이면 시스템 턴이 받는다. 닫힌 턴은 어느 턴이 닫힐 때(`close_turn`) 장부 줄이나 줄 선 봉투가 더는 가리키지 않으면 잊히므로 — 보통 자기가 닫힐 때다 — 턴보다 오래 사는 잡·모니터의 보고는 보통 시스템 턴을 연다 — 그 잡은 같은 사람의 다음 턴의 꼬리·`running`·`wake_sources`·StaleGuard 의 `harness_work_running` 어디에도 보이지 않는다(병렬에서만; 꼬리·`running`·`wake_sources`·시스템 턴 보고는 검증의 탐침으로, `harness_work_running` 은 같은 주인 필터라 읽기로 확인).
  - 깨움을 턴별로: `WakeFacts` 가 main 의 줄을 턴별로 든다(요청·질문은 연 턴, 빚은 든 턴). 새 `system_turns` 로 예약 발화는 시스템 턴만 깨운다. `Mailbox` 의 메서드는 모두 런의 턴을 필수 인자로 받는다. 모델이 읽는 문장에서 턴은 여전히 "main" 이다.
  - 소유자별 `wait_input`: `PostOffice.words_for`·`wait_words(..., origin_turn)` 는 턴에게 그 소유자의 말만 준다. `TurnRegistry` 가 켜는 `PostOffice.use_turns(addr)` 아래에서는 턴 없는 런이 그 상자의 말을 가져가지 않는다 — 그래서 병렬에서 턴 `""` 가 든 줄이 생기지 않는다(테스트로 고정). 제자리 대기는 그 턴의 명령을 펌프의 `route`(그 턴의 정지)로 보낸다 — 이 때문에 `wire_session(on_wait_input=)`·`main._terminal_steer_input` 을 없애고 터미널 읽기를 `wait_for_human_words(read_line=)` 로 접었다.
  - StaleGuard: 도는 일을 런의 주인으로 판정하고, 런의 주인·턴으로 묻고, 힌트를 물은 턴에 보낸다(`MainInput.enqueue(origin_turn=)`).
  - 장부: `QuestionPort.open_questions`·`awaited` 가 턴을 필수 키워드로 받는다 — 기다리는 회신·열린 질문이 턴별이다.
  - `thread.start()` 의 창: 턴마다 "주인 잡기" 락을 둔다. 턴 스레드가 먼저 잡고, 펌프는 스레드 시작이 실패했을 때만 잡는다 — 진 쪽은 아무것도 하지 않는다. 남는 턴 스레드는 이제 정말 없다(`+pt.13` 의 예외 문장을 지웠다).
  - 닫는 순서: 우편국의 턴 → `drop_mailbox(턴)` → `_turn_closed`(방이 한가하다고 알림). 한가함 안에서 `post.turns() == ()` 를 테스트로 고정(`+pt.13` 검증의 X4).
  - 턴 id 재사용: 받아들이고 테스트로 고정했다 — `concurrency.jsonl` 의 턴 id 는 모두 history 에도 있고, 재개 뒤 번호는 그 너머로 잇는다. 턴 id 를 적을 수 있는 다른 파일(에이전트 `conversation.jsonl` 항목, `status.json` 잡 주인)도 모두 도구 호출 중에, 곧 턴의 history 레코드 뒤에 적힌다. `monitors.json` 은 주인을 적지 않는다.
  - 기존 API 에 붙인 턴도 필수 인자다 — `MainInput.enqueue`·`envelope.words`·`_push_reply`(·`_in_section`). 턴을 말하지 않는 호출(에이전트, 직렬 main, 사람의 말이 들어오는 터미널·웹 입구)은 `origin_turn=""` 를 적는다. 줄을 갚는 회신·답은 전처럼 우편국이 줄의 턴을 찍는다(`_with_origin_turn`).
  - 기존 직렬 버그를 이 커밋에서 고쳤다: 에이전트가 main 의 회신을 기다리는데 main 이 자기 `wait` 에 잠든 채이면, 그 에이전트의 체크인이 타이머 스레드에서 `IndexError`(`agents_live.checkin_agent_lines` 의 `debtor.split(":", 1)[1]`)로 사라졌다. 이 커밋이 턴을 잠든 채무자로 만들기에 병렬에서 더 잦아진다. 잠든 main 과 그 턴은 `main` 으로 보인다 — 에이전트 줄과 같은 꼴(기다리는 것, 사람에게 묻고 답 없는 질문)이지만 main 줄에 들어 "멈췄을 수 있다 … kill" 힌트는 붙지 않는다. 첫 루프(`agent_relations`)는 잠든 채무자를 일부러 빼므로 건너뛰면 main 이 잠든 줄을 어디서도 알 수 없다. 질문 조회는 `open_questions_of(debtor)`(에이전트에게는 옛 `q.asker == key` 와 같은 집합). 직렬 oracle 은 이 경로에 닿지 않아 바이트 비교는 그대로다.
  - 터미널 읽기를 접으며 옛 `_terminal_steer_input` 의 동작(줄 선 말·명령, `/`·`@`·`!`, 빈 줄, EOF, tty 아님, 전경 아님, 프롬프트가 터미널을 쥠, 폴 불가, `/approve`·`/allow`·`/deny`, Ctrl+C)을 하나씩 테스트로 고정했다 — 새 테스트는 HEAD 의 옛 함수에서도 통과한다.
  - 새 개념(설계에 없던 것): `run_owner`, `turn_of`, `use_turns`, `WakeFacts.system_turns`, 턴의 주인 잡기 락.
  - 위의 "`+pt.13` 에서 정한 것" 이 미룬 틈 셋(제자리 대기가 아무 소유자의 말에 깸, 다른 소유자의 줄 선 명령을 턴 `""` 로 보냄, 하네스 owner 와 StaleGuard 가 주소 단위)은 닫혔다. `origin_turn=""` 를 명시하는 곳은 둘만 남는다 — 에이전트와 직렬 main(그리고 사람의 말이 들어오는 터미널·웹의 `main_input` 입구).
  - `+pt.15` 로 넘긴 것 — 플래그로 병렬을 켜기 전에 반드시 정할 것: **턴보다 오래 사는 하니스 일(잡·모니터)의 주인** — 턴이 닫힌 뒤 그 일을 누가 보고 누가 보고를 받나(그 일이 도는 동안 턴을 잊지 않기, 또는 주인을 턴에서 사람으로 넘기기 등). 그 밖에: 턴 id `t-N` 이 글자로 보이는 세 곳(모델이 읽는 효과 락 주인 표시, 확인의 묻는 이, `status.json` `jobs.list[].owner`)을 어떻게 보일지, 턴 상한에서 다른 소유자의 명령이 빈자리를 기다리는 정책, 덮어쓰기 거절 문구 "another agent", 에이전트가 사라졌다는 통지(`agent_stop.close_debts_owed_to` 의 requester-gone — 회신이 아닌 통지라 지금은 시스템 턴으로 간다; 빚을 든 턴 `row.held_by` 가 더 맞는 받는 이일 것).
- **`+pt.15` 에서 정한 것** (권고안 — 착수 때 정한 것을 구현 결과로 정정):
  - 플래그(web 전용): `--concurrency-contract {serial|parallel}`(기본 serial; reject 는 F12), `--max-concurrent-turns N`(기본 4). serial 이면 상한은 무시하고 도움말에 그렇게 적는다. 모르는 계약은 잠금 범위를 정하기 전에, parallel 에서 상한이 1 미만이면 종료 코드 2 로 끝난다. parallel 은 `runtime.for_session(parallel_turns=)` 로 `SessionSpec.parallel_turns = N` 을 넣고, `--lock-scope` 를 주지 않으면 `conflict`(명시가 이긴다). `run`(터미널)에는 두지 않는다.
  - **턴보다 오래 사는 하니스 일(잡·모니터)의 주인은 사람이다.** 주인 표기는 `main:<사람>`(`constants.PERSON_WORK_PREFIX`·`work_owner`·`person_of_work`) — 사람은 `conn_id`·사람 주소·`system` 이고, 접두는 접속이 고른 `conn_id` 가 다른 주소와 부딪히지 않게 한다. 사람은 도구가 일을 시작할 때 찾는다(그 런의 턴은 런이 도는 동안 늘 열려 있다). 보고·체크인은 main 상자에 턴 없이 `turn_owner=<사람>` 으로 넣어, 그 사람의 열린 턴이 받거나 그 사람의 다음 턴을 연다(시스템 턴이 아니다). 턴 id 는 더는 일의 주소가 아니다 — `deliver` 가 거절한다. 꼬리·`running`·`wake_sources`·체크인·StaleGuard·📋 띠가 일의 주인으로 찾아, 같은 사람의 다음 턴이 그 일을 본다. `WakeFacts.turn_owners`(턴 → 사람)가 `+pt.14` 의 `system_turns` 를 대신한다. 확인·효과 락 주인·`concurrency.jsonl` 주인은 "누가 했나" 라 턴(`run_owner`)으로 둔다. 소유자당 열린 턴이 하나(D2)라 "그 사람" 과 "그 열린 턴" 이 어긋나는 경우가 없어, 착수 때 적은 멈춤 조건은 어느 것도 걸리지 않았다. 일의 주인은 상자 주소가 아니라 **런의 주인**(`run_owner`)에서 끈다(`LoopConfig.work_owner` → `Mailbox.work_owner(run_owner)`) — 스킬 런의 상자는 `skill:<scope>` 지만 포트의 주인은 호출자라, 스킬 안에서 띄운 잡·모니터는 호출자(main·에이전트, 턴이면 `main:<사람>`)의 일이다. 처음 구현은 상자 주소로 만들어 직렬에서도 스킬의 잡·모니터 보고가 아무도 읽지 않는 `skill:` 상자로 갔다(검증이 찾음 — oracle·web 추가 시나리오에 스킬이 없어 바이트 비교가 놓쳤다; 직렬 스킬 시나리오를 비교에 더했다). 새 개념: `work_owner`·`person_of_work`, `LoopConfig.work_owner`(도구·꼬리·StaleGuard·띠로 이어진다), `Mailbox.work_owner`·`wake.turn_work_owner`. 턴 쪽 이름(`Turn`·`SYSTEM`)은 `agent_cli.turns` 가 다시 내보내 펌프·웹 표면이 우편국을 직접 import 하지 않는다(우편국 사용자 가드 `tests/post/test_guards.py` 의 허용 목록을 넓히지 않았다).
  - 모델이 읽는 글에는 `t-N` 을 쓰지 않는다 — 효과 락 주인은 `Hold.label_for(reader)` 가 `main` 으로, 읽는 쪽이 main 의 다른 턴이면 `another turn of main` 으로 보인다(`Hold.holder` 를 대신). 덮어쓰기 거절 문구는 "other work in this session wrote it" 로 중립이 됐다(다른 턴·에이전트 모두에 맞다). 사람이 보는 곳은 턴 id·사람 라벨을 보인다 — 확인 카드(D5), `worker_state`, `status.json` `jobs.list[].owner`(`main:<사람>`).
  - 턴 상한에서 다른 소유자의 명령은 이미 그의 말처럼 빈자리를 기다렸다 — 테스트로 고정했다. `worker_state.pending_turns` 는 빈자리를 기다리는 소유자 수다(`PostOffice.turn_counts`).
  - requester-gone 통지는 `origin_turn=row.held_by` 로 보낸다. **오늘은 관찰되는 차이가 없다** — 에이전트가 main 에 보내는 요청은 턴이 없어(`message_to_main(origin_turn="")`) 그 줄은 늘 시스템 턴이 들고, `held_by` 와 `""` 가 같은 턴에 닿는다. 사람의 턴이 그런 요청을 들게 되는 때(F9)부터 뜻이 생긴다. 이 규칙의 변이가 살아남는 것은 그래서다(등가).
  - **C7 은 불필요로 닫았다** — 전제가 틀렸다. `/api/changes/undo` 는 `GitSnapshot.undo_clear` 로 `_lock` 아래 기준 ref 만 옮겨 Changes 목록의 마지막 Clear 를 되돌릴 뿐 작업 파일을 건드리지 않는다. 웹에 파일을 되돌리는 끝점은 없고, 되돌리는 것은 `snapshot` 도구의 restore 뿐인데 그것은 이미 작업공간 전체 효과로, parallel 기본값인 `conflict` 락 아래 있다.
  - 웹: `/api/stop` 은 원래 방 정지라 모든 턴을 멈춘다(끝-끝 테스트로 고정). `worker_state` 는 직렬이면 `{busy}` 그대로, 병렬이면 `{busy, active_turns, pending_turns}` — `WebServer.broadcast_queue` 가 대기열과 같은 걸음(`_queue_step`)에 낸다. `status.json` 의 `active_turns` 는 0 이 아닐 때만 싣는다. `pending_turns` 는 main 상자를 따라간다 — 기다리는 집합은 main 상자에 봉투가 들고 나거나 턴이 열리고 닫힐 때만 바뀌고, 그 모두가 두 알림 가운데 하나에 닿는다: `MainInput`(사람의 말·명령의 넣기·거두기·취소, 턴 열기·닫기)과 `AgentRegistry.on_pending_change`(main 앞 우편 — 에이전트 우편, 사람의 잡·모니터 보고, 체크인, 답, requester-gone, 미룬 정지 회신; `absorb_main`·`take_reply`). 우편국 수준의 알림은 두지 않았다 — 우편국 메서드는 `cv` 안에서 돌고 `broadcast_queue` 는 `_queue_step` 을 `cv` 보다 먼저 잡아 락 순서가 뒤집힌다(1차 보고의 "낡는다" 는 틀린 주장이었다 — 테스트·변이로 확인). 📋 띠는 주인마다의 마지막 스냅샷의 합이다. 턴이 닫히면 그 주인의 항목을 거둔다(`close_open_items`) — 장부는 턴의 런 것이고 `end_run(origin_turn)` 이 그 턴이 든 빚·요청 줄을 닫으며, 그 사람의 뒤 일은 다음 턴이 자기 장부로 낸다. 다만 그 턴이 **낸** 요청의 회신 기다림은 닫히지 않은 채 띠에서만 빠진다(아래 "F8 로 넘긴 것"). 빈 스냅샷은 그 주인을 지우고, 예산은 항목이 남은 주인들 가운데 가장 적게 남은 것(아무도 없으면 들어온·거둔 스냅샷 자신의 것 — 직렬이 바이트까지 같다). `worker_state` 와 띠는 이제 여러 스레드(턴 스레드·대기열 알림)가 내므로 뜨기와 내기를 한 걸음으로 묶었다(`_worker_state_step`·`_open_items_step` — 중복 판정도 그 안에서). 묶지 않으면 낡은 `{busy False, …}` 가 `busy True` 뒤에 나가 정지 단추가 숨고, 다른 턴의 낡은 띠가 닫힌 턴의 항목을 되살린다(검증이 사건 순서로 재현). 화면(`input.js`)은 수만 바뀐 `worker_state` 에 "Stopping…" 을 풀지 않는다 — 수가 없는 사건(직렬, 전과 같다), busy 가 꺼질 때, `active_turns` 가 늘 때만 푼다. 확인 카드는 턴 카드의 라벨(`main · t-N · <별명>`)을 받고 선착순 규칙은 그대로다. 직렬의 `show_open_items` 는 주인을 넘기지 않아 호출 자취가 바이트까지 같다.
  - 렌더러 범위: 턴마다 펼친 카드 하나(`main · t-N · <사람>: <첫 줄>`)에 그 턴의 말풍선·걸음·답이 든다. 범위는 `scopes.jsonl` 에 남아 재개에도 같다. 펌프가 새 `PumpSurface.turn_began`/`turn_ended` 로 알리고, 말 되울림(echo)은 턴 스레드 안·그 범위 안에서 일어나며, 턴은 `MainInput.close_turn` 으로 닫는다. 턴 스레드가 뜨지 못하면 꺼낸 말은 전처럼 되울린다. 범위 라벨(`_prompt_scope_labels`)은 턴이 끝나도 지우지 않는다 — 끝난 범위의 프롬프트 보기(`prompt_scope_info`)가 읽고, 런·스킬 범위도 전부터 지우지 않았다. `run` 의 콘솔 표면은 턴을 보이지 않으므로 둘 다 아무것도 하지 않는다. **분할 판단**: 최소 분리로 쓸 수 있다 — F8 과 합치지 않는다.
  - 문서: REFERENCE — web 옵션 둘, 새 절 "여러 사람이 동시에", `history.jsonl` 레코드의 `origin_turn`(계획의 "ledger 절에 턴 id" 를 이것으로 읽었다 — `history` SQL 표에는 그 칸이 없고 REFERENCE 가 그렇게 적는다), `concurrency.jsonl` 의 owner, 새 거절 문구, 띠의 합. ARCHITECTURE — pump·턴 소유·락·`run`/`web`·web 절. README 는 설치·첫 실행이 그대로라 두었다.
  - 완료 테스트(`e2_hol` 축소): `TestHeadOfLine` 이 실제 `web` 을 사용자 둘로 띄운다. A 의 모델 호출은 B 의 첫 호출을 볼 때까지 막혀, 병렬이면 B 의 호출이 A 의 호출이 열린 동안 와야 하고, 직렬 대조에서는 A 의 호출이 돌아온 뒤에야 온다 — 시각이 아니라 사건 순서로 판정한다. 브라우저 수동 확인은 실험 세션 몫이다.
  - 연구 테스트: 레지스트리·끝-끝(`test_turn_registry`·`test_parallel_turns_e2e`)은 앞 커밋의 `tests/test_turns.py`·`tests/test_parallel_pump.py` 가 대신하고, 웹 연결(부트 배선·옵션 검증·활성 턴·instance file)은 `tests/test_web_parallel_turns.py`, 사람 소유의 일은 `tests/test_person_work.py` 가 맡는다.
  - F8 로 넘긴 것: 턴 목록과 턴 단위 정지(원래 F8), 🧵 잡 칩이 `main:<hex>` 를 그대로 보이는 것(별명으로), 턴 스레드 안에서 꺼 둔 ⏳ 제자리 대기·🔁 반복 띠, **사람의 정체가 접속 하나라는 것** — `conn_id` 가 스트림마다 `secrets.token_hex(8)` 이라 새로고침이 새 사람이 되고, 옛 접속으로 시작한 일의 보고는 옛 주인 앞으로 가 그 주인의 턴을 연다(접속을 넘어 이어지는 정체를 F8·F9 에서 정한다). 이미 있던 `next_ordinal`, 턴을 열 때마다 다시 서는 `main_stop_wakes` 도 F8. 검증에서 더 넘긴 것: **턴이 닫히면 그 턴이 기다리는 회신이 📋 띠에서 빠진다** — `end_run` 은 그 턴이 든 빚·요청만 닫고 그 턴이 낸 요청의 회신 기다림은 남는데, 띠는 턴이 닫힐 때 그 주인의 항목을 거두고, 장부가 턴별이라 그 사람의 다음 턴도 그 기다림을 싣지 않는다; 회신이 오면 그 사람의 다음 턴을 열어 모델은 받는다(병렬에서만, 사람이 보는 띠만의 틈 — 턴 목록에서 턴마다 남은 기다림을 보일 때 함께 정한다). 정지 단추의 넘김 틈: 남은 자리가 하나일 때 정지를 누르고, 닫히는 턴의 수 읽기가 기다리던 사람의 턴이 열린 뒤에 돌면 화면은 `active_turns` 1 → 1(busy 계속)만 보아 "Stopping…" 이 아무도 멈추지 않은 새 턴 동안 남는다(사건 순서를 강제하면 재현, 자연 스케줄 20회 0회; 방이 한가해지거나 다른 턴이 열리거나 새로고침하면 풀린다) — 턴 단위 정지를 만들 때 늘기만 하는 "연 턴 수" 를 `worker_state` 에 싣고 그것이 늘 때 푼다. `TurnsActor.open` 에서 스레드 시작 실패 뒤 되울림마저 실패하면 그 예외가 시작 실패를 가린다(드묾 — 펌프를 다시 만질 때 원래 예외를 잇는다). `POST /api/input` 이 본문의 `conn_id` 를 그대로 받아 접속이 `system` 을 대면 시스템 턴·그 일에 붙는다(보는 이는 서로 믿는 동등한 사람이라 지금은 막지 않고, 접속을 넘어 이어지는 정체와 함께 정한다).
  - F9 로 넘긴 것: 모든 턴이 한 컨텍스트를 나눠 한 턴의 모델이 다른 턴의 레코드를 본다(F9 의 일 자체). `held_by` 로 보내는 requester-gone 통지가 뜻을 갖는 것.
  - 검증이 찾은 기존 틈(이 커밋이 만든 것 아님, 직렬에도 있음 — 정리 목록): 스킬 런의 `wait` 는 자기가 띄운 잡에 깨지 않는다 — 꼬리는 호출자의 잡을 보이지만(일의 주인 = 호출자) `wake_sources`·`accept_wait` 는 상자 주소 `skill:<scope>` 로 찾는다. → `+pt.28` 에서 닫음: 깨지 않는 것은 뜻한 동작이고(docs/wait §7), 그때 스킬이 결과 없이 끝나던 것이 결함이었다 — 문서대로 거절하고 스킬을 잇는다. `tests/test_jobs.py::TestResultFileContinuation` 의 두 테스트가 WSL 벽시계가 주기적으로 뒤로 가는 때 흔들린다(HEAD 에서도 — 단조 시계나 잡 id 경계로 고친다).

### F8 — 턴 화면·턴 단위 정지

- **내용**:
  - SSE 이벤트에 턴 필드(`turn_id`)를 붙인다(scope 에서 유도).
  - `app.js` 에 턴별 카드·레인과 활성 턴 칩을 만든다.
  - `GET /api/turns`: `{id, owner, label, opened_by}` 만 돌려주고 본문 텍스트는 넣지 않는다.
  - `POST /api/turn/{id}/stop`(D3).
  - 대기 중인 턴도 목록에 보이고 취소할 수 있다. 취소는 기존 `/api/queue/cancel` 을 재사용한다.
- **이식할 연구 테스트**: `TestPerTurnInterrupt`, `TestStopAllParallel`, `test_turn_registry` 의 interrupt 그룹.
- **새 테스트**: `tests/web_static.py` 로 턴별 카드가 분리되는지 본다. `AGENT_CLI_BROWSER_TESTS=1` 에서 두 턴을 동시에 스트리밍하는 브라우저 테스트를 둔다. serial 에서 `/api/turns` 는 409 다.
- **문서**: REFERENCE web(턴 표시, 정지 단추). ARCHITECTURE web hub·static 절.
- **완료**: 브라우저 테스트가 통과한다(`RELEASING.md` 는 static 을 바꾸면 브라우저 테스트를 요구한다).
- **나눔 (2026-12-18)**: 두 커밋 — `+pt.16` 서버 쪽(끝점·정지 의미·정체·띠·카드 서수), `+pt.17` 화면(static·브라우저 테스트). 그래서 F9 는 `+pt.18`, F12 는 그 뒤 번호다. 두 커밋 모두 직렬은 바이트가 같다(SSE 스트림·`status.json`·history·oracle).
- **`+pt.16` 에서 정한 것** (권고안 — 착수 때 정한 것을 구현 결과로 정정):
  - **턴 끝점**:
    - `GET /api/turns`(병렬)는 `{turns:[{id, owner, label, opened_by}], waiting:[{owner, label}]}` 를 돌려준다. 말 본문은 없다.
      - `opened_by` 는 `u-N` 이나 `mail` 이다.
      - `label` 은 사람의 표시 이름이다. 시스템 턴은 `system`.
      - 직렬은 409.
    - `POST /api/turn/{id}/stop` 은 그 턴의 정지 깃발만 세운다. 방 깃발·다른 턴·에이전트는 그대로 돈다. 모르는 턴이나 닫힌 턴은 404, 직렬은 409.
    - 방의 누구나 아무 턴을 멈출 수 있다. 보는 이는 모두 동등하다. `+pt.16` 은 누가 멈췄는지 보이지 않는다 — `+pt.17` 이 채운다(아래).
  - **"Stop everything" 의 조용함**:
    - `main_stop_wakes` 를 없애고 `AgentRegistry.quiet_stops` 를 두었다. "Stop everything" 이 세운 정지 깃발을 담는 약한 집합이다.
    - 런의 `LinkedStop` 이나 그 부모인 방 깃발이 이 집합에 있으면, 그 런의 정지 회신은 턴을 깨우지 않는다.
    - 집합은 사람이 아니라 깃발을 담는다. 그래도 효과는 사람별과 같다:
      - 한 사람에게 열린 턴은 하나뿐이다(`_open_turns` 가 주인에서 턴으로 간다). 그래서 그 사람의 다음 턴은 멈춘 턴이 정리된 뒤에야 새 깃발로 열린다.
      - 이미 세워진 방 깃발은 새 턴에 다시 주지 않고 새 깃발을 묶는다.
    - 다른 사람의 턴이 열려도 조용함은 풀리지 않는다. 턴 하나만 멈추면 조용하지 않다.
    - 검증 시나리오로 확인한 결과, 한 사람의 턴 셋이 차례로 조용 → 깸 → 조용이었다. 직렬은 HEAD 와 같다.
  - **사람의 정체 = 브라우저의 viewer id**:
    - **받는 곳**: `GET /api/stream?viewer=` 와 `/api/input` 본문의 `viewer`. 본문으로 받으므로 스트림 없이도 사람이 정해진다 — 새로고침 경합을 막고, F12 벤치가 쓸 길이 된다.
    - **한 곳에서 정한다**: 요청을 사람으로 바꾸는 곳은 `WebServer.sender(conn_id, viewer)` 하나다.
    - **형식**:
      - 1–64 자의 `[A-Za-z0-9_-]` 이고 첫 글자는 영숫자다.
      - 예약된 값은 400 이다. 대소문자를 무시하고 `system`·`main`·`user`·`agent`, 그리고 항목 id 꼴(`u-`·`n-`·`r-`·`q-`·`c-`·`t-`)이 해당한다.
      - `/api/input` 의 `conn_id` 에도 두 방식 모두 같은 규칙을 쓴다. 직렬이 달라지는 것은 이것 하나다. 실제 브라우저의 16 hex·테스트·벤치는 모두 통과한다.
    - **viewer 는 병렬에서만 효과가 있다**:
      - 직렬은 형식만 검사하고 값을 버린다. 갈림은 `WebServer.viewer_in_effect` 한 곳뿐이다.
      - 그래서 `+pt.17` 화면이 직렬에서도 viewer 를 보내도 직렬은 바이트가 같다(viewer 를 보내는 직렬 web 시나리오로 비교).
      - 방이 병렬인지는 서버를 만들 때 정한다(`WebServer(parallel=)`). 턴 레지스트리는 uvicorn 이 뜬 뒤에 만들어지므로, 그렇게 하지 않으면 부팅 중에 연 스트림이 viewer 를 잃는다.
    - **한 브라우저의 두 탭은 한 사람이다**:
      - 열린 턴도 하나, 이름도 하나다. 한 탭에서 이름을 바꾸면 다른 탭도 바뀌고, 턴 카드 제목은 사람의 이름을 쓴다.
      - 대기열 취소는 지금처럼 메시지·접속별이다(D4). 대기열 항목은 사람이 접속과 다를 때 `person` 을 싣는다.
    - **이름**:
      - 다시 온 viewer 는 자기 이름을 돌려받는다.
      - 서버가 주는 이름은 지금 열려 있는 다른 사람의 이름과 겹치지 않는다. 사람이 직접 고른 이름은 겹칠 수 있다.
      - 뽑는 차례: 살아 있지도 기억되지도 않은 풀 이름 → 살아 있지 않은 풀 이름(없는 viewer 의 기억된 이름도 다시 쓸 수 있다) → `<풀 이름> #k`(k 는 겹치지 않을 때까지 센다).
      - 돌아온 viewer 의 기억된 이름을 지금 다른 사람이 쓰고 있으면 새로 뽑고, 그것을 기억한다.
      - 이미 접속한 viewer 의 다른 탭은 그 사람의 지금 이름을 그대로 받는다 — 한 사람이 두 이름을 갖지 않게.
      - 기억은 한 세션에서 브라우저마다 짧은 줄 하나라 따로 줄이지 않는다.
      - 이름 없는 viewer 는 화면에는 id 로, 모델에는 `?` 로 보인다.
    - **사칭**: viewer 를 아는 사람은 그 사람으로 말할 수 있다. 보는 이는 토큰을 나눈 동등한 사람이라 막지 않는다. 이것으로 본문이나 기다리는 회신이 새로 드러나지는 않는다.
  - **📋 띠의 기다리는 회신**:
    - 근거는 우편국의 열린 회신 줄이다(`awaited_replies` 가 읽는 것). 회신이 오면 정확히 닫히고, 턴보다 오래 산다.
    - 턴이 닫혀도 기다리는 항목은 띠에 남는다(`close_open_items`).
    - 그 사람의 다음 턴은 그 사람의 턴들이 기다리는 회신을 모두 띠에 싣는다(`awaited_on_screen` → `person_awaited_replies`).
    - 모델의 `## Open Items` 꼬리는 그대로 턴별이다(`awaited`). 사람 단위로 모으는 것은 화면뿐이다.
  - **카드 `hidx`**:
    - `ContextManager.card_ordinal()` 이 정한다:
      - 턴 밖(직렬)에서는 `next_ordinal` 이다.
      - 턴 안에서는 값이 없다. 대신 카드가 키 `card` 를 싣고, 그 턴의 다음 레코드가 영속 사건 `card_hidx {cards, hidx}` 로 카드를 묶는다.
    - 키 달린 카드에서 연 스킬·런 범위도 `card` 를 싣고, 같은 사건으로 호출자 `hidx` 를 받는다. 재개할 때는 사이드카의 `scope_hidx` 로 받는다.
    - 레코드를 남기지 않는 명령의 카드는 `hidx` 없이 남는다.
    - 카드·범위 장부(`_container_card`·`_scopes_awaiting` 등)는 `turn_record_added`·`turn_closed` 에서 렌더러 `_lock` 안에서 바꾼다(ctx → 렌더러, 문서의 순서). `_shape` 는 HEAD 의 `_container_hidx` 처럼 그 턴의 사건이 그 턴의 스레드에서 난다는 것에 기댄다.
  - **스레드 시작 실패 뒤의 되울림 실패**:
    - 시작 실패를 자기 사슬 그대로 올린다.
    - 되울림 실패는 `surface.run_failed` 로 알린다. surface 가 받지 못하면 — `run_failed` 가 던져도 받지 못한 것으로 친다 — 시작 실패의 `__context__` 가 비어 있을 때만 거기에 붙인다.
    - 시작 실패의 원인으로 잇지는 않는다.
  - **연 턴 수**: 병렬 `worker_state` 에 늘기만 하는 `opened_turns` 를 싣는다(`PostOffice.turn_counts` 의 셋째 값). 직렬은 `{busy}` 그대로다.
  - **SSE `turn_id`**:
    - 이름이 `turn` 이 아닌 것은 `turn` 이 이미 LLM 턴 번호이기 때문이다.
    - 턴 안에서 난 사건에 병렬에서만 붙는다. 안에서 연 스킬·에이전트 범위의 사건도 포함한다.
    - 방 sticky(`worker_state`·`queue`·`open_items`·`jobs` …)는 턴 스레드에서 내도 싣지 않는다 — 실시간에도, 재생에도.
  - **⏳/🔁 띠는 턴별**:
    - 턴별 sticky 슬롯 `waiting_in_place:<t>`·`stuck:<t>` 에 둔다. 사건 이름은 같고 `turn_id` 를 싣는다.
    - 그 턴 자신의 루프만 그린다. 턴이 닫히면 지운다(정지·오류로 닫혀도).
    - `status.json` 에는 방 슬롯만 싣는다.
    - **지금 화면의 한계**: 이 슬롯을 방 띠에 그려서 한 턴의 지움이 다른 턴의 띠를 가린다. `+pt.17` 이 닫는다. 그때까지 병렬(opt-in)에서만 생긴다.
  - **잡 칩**: `main:<사람>` 잡에 `owner_label` 을 싣는다(`jobs` sticky·`status.json`·`/api/health`). 모델에는 보이지 않는다.
  - **메일 줄 유예는 단조 시계로 잰다** (5차):
    - 대기열의 메일 줄은 처음 본 뒤 1.5초가 지나야 선다(`roster.js` `Q_MAIL_GRACE_MS`). 그 경과를 벽시계(`Date.now`)로 재면, 유예 중에 시계가 뒤로 갈 때 유예 끝의 다시 그리기가 "아직 유예" 로 보고 지나가고, 다음 `queue` 사건까지 메일 줄이 서지 않는다.
    - 이 기계의 WSL 벽시계는 약 31초마다 약 1.6초 뒤로 간다. 그래서 `performance.now()`(단조)로 잰다.
    - 브라우저 `test_mail_queue.py` 의 흔들림 셋(재접속 테스트, `test_busy_mail…`, `test_no_hint_line…`)이 모두 이것이었고 HEAD 에서도 났다. HEAD 와 번갈아 돌려 재접속 테스트 HEAD 4/30 → 0/30, 파일 전체 HEAD 5/20 → 0/20.
    - 처음에 회귀로 본 수치(HEAD 0/62 대 트리 7/63)는 한쪽씩 몰아 돌린 것이 시계 주기와 맞물린 탓이었다. 흔들림 비교는 번갈아 돌린다.
    - node 테스트 `TestTheQueueGrace` 가 단조 시계는 나아가고 벽시계는 뒤로 갈 때 두 줄이 다 서는지 본다(옛 코드에서 실패).
  - **테스트**:
    - 새 파일 `tests/test_web_turn_control.py`.
    - 연구 테스트와의 대응:
      - `TestPerTurnInterrupt` → `TestTurnEndpoints`·`TestStoppingOneTurnInARunningRoom`.
      - `TestStopAllParallel` → `TestQuietStops`, 그리고 `+pt.15` 의 방 정지 끝-끝 테스트.
      - `test_turn_registry` 의 interrupt 그룹 → 404·턴 정지 테스트.
      - `test_interrupted_turn_releases_the_gate` → 턴 정지 뒤 같은 사람의 다음 말이 새 턴을 연다.
    - 직렬 비교: oracle 51 파일, web 추가, 스킬, "Stop everything", viewer 변형이 모두 HEAD 와 같다.
  - **기존 틈(정리 목록)**:
    - 브라우저 테스트 `test_task_group_collapse::test_header_toggles_and_body_padding_click_collapses` 가 HEAD 에서도 실패할 때가 많다(2026-12-22 단독 실행: HEAD 와 `+pt.17` 모두 12번 중 10번). 펼친 본문이 750 px 뷰포트보다 커서 바닥을 따라가는 목록이 스크롤되고, 테스트의 클릭이 화면 밖에 떨어진다.
    - 기준선 실패 `test_export_endpoints_are_gone` 의 원인: 편집 설치가 추적하지 않는 `agent_cli/integrations/__pycache__` 를 이름공간 패키지로 잡는다.
- **`+pt.17` 에서 정한 것**:
  - **정지는 누구나, 멈춘 사람을 보인다** (2026-12-22 사용자 결정, 병렬 방만. 같은 날 "자기 턴만" 으로 정정했다가 다시 바꿨다 — 이것이 마지막 결정):
    - 턴마다 정지 단추가 있고 누구나 누른다. 멈춘 턴의 카드에 누른 사람의 이름이 남는다 — 새로고침·재접속·재개 뒤에도. 먼저 누른 사람이 남고, 정지가 닿기 전에 스스로 끝난 턴은 멈췄다고 적지 않는다.
    - `POST /api/turn/{id}/stop` 은 누른 사람을 댄다(`WebServer.sender`). 대지 않으면 400.
    - 기본 Stop 단추와 `/api/stop` 범위 `main` 은 병렬 방에서 누른 사람의 턴만 멈춘다 — 평범한 한 번이 모두의 일을 끝내지 않게. 방 전체는 "Stop everything"(범위 `all`)이고 역시 누가 눌렀는지 보인다.
    - "Stop everything" 은 모두의 턴과 에이전트들이 지금 하는 런을 멈춘다. 에이전트는 살아 있고 뒤에서 도는 잡은 계속 돈다 — 단추의 설명이 그렇게 말한다.
    - 범위 `all` 은 신원 없이도 받는다. 비상 정지라서이고, 누른 사람은 "someone" 으로 보인다. 누른 사람을 알리는 방의 한 줄은 재접속 뒤에는 남고 `--resume` 뒤에는 없다. 카드의 이름은 둘 다 남는다.
    - "Stopping…" 은 내 정지면 내 턴이 닫힐 때, 방 전체 정지면 busy 가 꺼지거나 `opened_turns` 가 늘 때 푼다. 새로고침 뒤에도 남고 다른 사람에게도 보인다.
  - **화면**: 턴마다 카드 하나와 레인 색 하나(사람마다 하나, 시스템 턴은 없음), 활성 턴 칩과 턴 목록. 정지 단추는 카드 머리와 목록에 있다. 기다리는 말은 보낸 접속이 취소한다(`/api/queue/cancel`).
    - ⏳/🔁 띠는 턴 카드의 발치에 있고 카드를 접어도 보인다 — 위의 중간 한계를 닫는다. ⏳ 의 "type to steer it" 은 그 턴의 사람에게만 보인다.
    - `stream_stall` 은 부른 스코프마다 따로다(`stream_stall:<scope>`). 한 자리를 나눠 쓰면 한 호출의 끝이 다른 호출의 표시를 지운다. 직렬은 그대로다.
    - 잡 칩은 `owner_label` 을 보인다.
    - 연구 분기에는 main 의 턴 목록·턴 카드가 없어 옮길 테스트도 없다. 새로 썼다.
  - **재접속과 재시작**: 서버가 다시 뜨면 페이지가 스스로 다시 연다(이름과 쓰던 말은 남기고, 보내지 않은 첨부는 잃는다). 끊겼다 다시 붙는 규칙은 F10 이 바꿨다 — 아래 § F10.
    - 옛 기록을 받는 도중에 떠난 접속도 명단에서 빠진다(`WebServer.stream_events`). HEAD 에도 있던 구멍이라 직렬에도 걸린다 — 그때 남은 사람들이 바로잡힌 `viewers` 를 한 번 더 받는 것이 직렬에서 달라지는 유일한 이벤트다.
  - **이름과 색**: 레인 색은 이름이 아니라 사람을 따른다. 서버가 처음 턴을 열거나 기다린 순서의 번호를 매긴다. 카드에는 번호만 싣고 id 는 싣지 않는다(`/api/turns` 의 `owner` 에는 id 가 있다). 재개 뒤에는 번호를 새로 매기므로 옛 카드와 색이 다를 수 있다.
    - 이름은 `<bdi>` 로 감싼다 — 직렬 방에서도, 보이는 글과 자리는 같다. 방향 제어 문자를 이름에서 빼는 것은 직렬에도 걸리므로 뒤로 미룬다.
    - 멈춘 카드의 머리에서는 요청 글이 먼저 줄고, 멈춘 사람의 이름이 남는다.
    - 누른 사람의 이름은 방의 정지 깃발과 함께 둔다 — 턴 스레드가 시작되고 등록되기 전에 눌려도 이름이 남는다.
  - **클라이언트**: viewer id 를 `localStorage` 에 두고 `/api/stream` 과 `/api/input` 모두에 보낸다. 저장된 값이 틀리면 새로 만들고, `localStorage` 가 막혀 있어도 동작한다.
  - **테스트**: `tests/browser/test_parallel_turns.py` — 두 사람이 동시에 스트리밍하는 방, 정지, 재접속·재개, 이름의 마크업.
- **환경**: 이 기계의 WSL 에서 브라우저 테스트가 돈다. 2026-12-18 에 Playwright 가 기대하는 Chromium 1259 를 받았다. 그 전에 구현 담당이 "Chromium 없음" 으로 본 것은 판이 맞지 않았던 탓이다.
  - WSL 벽시계가 약 31초마다 약 1.6초 뒤로 간다. 클라이언트의 경과 시간 판정은 단조 시계로 하고, 흔들림 비교는 HEAD 와 번갈아 돌린다.
  - node 는 Windows 에만 있다. Windows 에서는 `PYTHONUTF8=1` 로 돌린다 — 없으면 node 출력을 cp949 로 읽어 node 테스트가 실패한다.

### F9 — 턴 스코핑 `--turn-scoping` (parallel 에서만 작동, 기본 on)

- **내용**: 연구 분기의 "Your turn" 문구를 **시스템 섹션이 아니라 꼬리 블록**(`## Open Items` 옆)에 둔다. serial 에서는 아무 일도 하지 않는다.
- **이식할 연구 테스트**: `test_turn_scoping` 의 `TestAgentLoopGating`, `TestSetTurnScope`. 바뀌는 것은 위치뿐이다.
- **새 테스트**: 턴이 바뀌어도 시스템 프롬프트가 바이트 단위로 같다(KV 캐시 접두 안정). 인용은 400자에서 자른다.
- **문서**: REFERENCE 옵션. ARCHITECTURE prompt·꼬리 절.
- **완료**: 위 테스트가 통과한다. 실모델로 소규모 확인(연구 분기 `n3c` 에 해당)은 선택이다.
- **`+pt.18` 에서 정한 것**:
  - 블록 `## Your turn` 은 꼬리에서 `## Open Items` 바로 앞에 둔다. 이 턴이 답할 요청 가운데 아직 열린 첫 요청을 한 줄로 인용한다(400자, 이름은 40자에서 자른다). 이름을 모르면 `[name not known]`.
  - 마지막 문장은 목록에 없는 대화 속 요청은 다른 턴의 일이니 맥락으로만 읽고 여기서 하지 말라는 것이다. 턴 id 는 모델에게 보이지 않는다(`+pt.15` 와 같은 원칙).
  - 시스템 턴(보고·일정)은 사람을 대지 않고 "이 턴이 답하는 요청" 으로 인용한다.
  - 스킬 런, 에이전트, 직렬 방에는 블록이 없다. `--no-turn-scoping` 이 끈다 — 토큰 비용(E4)과 효과를 견주기 위한 것이다.
  - **함께 고친 결함(F7)**: `context/manager.py::get_messages` 가 다른 턴의 `complete` 가 마지막 레코드일 때 꼬리를 통째로 잃었다 — 모델이 `## Open Items` 없이 불렸다. 겹치는 턴 25번의 실행 중 11번에서 보였다. 직렬에서는 일어나지 않는다.
  - 실모델 확인은 하지 않았다. 문구의 효과는 측정 때 본다.

### F10 — seq 증분 재생 (독립 트랙)

- **내용**: `EventHub` 에 seq 와 epoch 를 두고 SSE `id` 를 단다. `Last-Event-ID`/`?after=` 로 커서를 받고 `replay_reset` 을 보낸다. 범위 밖 커서면 전체를 재생한다. sticky 는 항상 다시 보낸다.
- **이식할 연구 테스트**: `TestStreamCursor`, `TestStreamCursorWiring`, `TestSeqCursor`, `TestParseCursor`, `TestSeqAllocationOrderUnderConcurrency`.
- **새 테스트**: main 의 `transcript_truncated` 와 함께 동작하는지 본다. `app.js` 가 `replay_reset` 을 처리하는지 본다.
- **문서**: REFERENCE web 재접속 서술. ARCHITECTURE web hub.
- **완료**: 재접속했을 때 중복 이벤트가 0 이다(브라우저 테스트).
- **`+pt.29` 에서 정한 것**:
  - **번호**는 이벤트를 보내는 락 안에서 매긴다 — 보낸 순서가 곧 번호 순서다. 진행 틱과 스티키의 라이브 송출에는 번호가 없고, 스티키는 이어받을 때 지금 값으로 늘 다시 간다.
  - **기록은 둘**이고 저마다 5000개로 묶인다. 새로 온 사람에게 주는 재생 버퍼(전과 같다)와, 새로 온 사람에게는 가지 않지만 끊긴 사람은 놓치면 안 되는 것(`status`·`compaction`·카드를 걷는 말)의 기록이다. 재생 버퍼만으로는 이어받은 화면이 이것들을 잃는다.
  - `snapshot_end` 는 그때까지의 마지막 번호를 싣는다. 번호 있는 이벤트가 아직 없는 방에 붙은 사람도 커서를 갖는다.
  - **이어 준 것인지는 서버가 말한다**: `identity` 의 `resumed`. 두 번째 `identity` 부터 그것이 없으면 페이지를 새로 연다 — 서버가 다시 떴거나, 기록이 밀려났거나, 사이의 프록시가 `id:` 를 떼었거나. 번호로 짐작하지 않는다. F8 의 `epoch` 비교와 "겹치는 것이 없으면 다시 연다" 는 이 규칙이 대신한다.
  - 페이지는 열린 지 10초가 지나야 스스로 새로 열고, 그 앞에 서버가 답하는지 묻는다. 거듭 끊기는 자리에서 방을 통째로 받으며 맴돌지 않고, 서버가 꺼진 순간에 브라우저의 오류 화면으로 가지 않는다.
  - **직렬·거부 방의 이름**: 끊겼다 붙은 사람은 쓰던 이름을 되찾는다. 뽑아 준 이름은 그 사이 남이 받았으면 돌려주지 않는다(서버가 락 안에서 가린다) — 모델이 그 이름을 말한 사람으로 읽는다. 고른 이름은 전과 같이 겹칠 수 있다.
  - 페이지는 자기 접속 id 를 모두 기억해, 끊기기 전에 보낸 말도 취소할 수 있다. 새로 연 페이지는 모른다.
  - 직렬 방이 재접속 뒤 모든 것을 두 번 그리던 것(이식 전부터)이 이것으로 없어졌다.
  - **남은 작은 것**: 새로 열기를 기다리는 동안(최대 10초) 보낸 말에는 틀린 이름이 붙을 수 있다(직렬은 "?", 병렬은 뽑은 이름). 첫 스냅샷을 받는 도중에 끊긴 새 사람은 오기 전의 상태 줄을 볼 수 있다. 둘 다 대화의 글은 바꾸지 않는다.

### F11 — 관전자 `--spectators`/`--view-token` (독립 트랙)

- **내용**:
  - 토큰 역할은 `full`/`view`/`None` 이다. 보기 토큰으로 쓰면 403 이다. 보기 토큰이 `--token` 과 같으면 exit 2 다.
  - v10.189.0 의 Host/Origin 검사 뒤에서 판정한다. `--trust-local` 이면 루프백의 보기 토큰을 full 로 올린다.
- **이식할 연구 테스트**: Spectator 5개 클래스, `browser/test_spectator_mode`(7), `TestTrustLocalWithSpectating`(3).
- **문서**: REFERENCE web 옵션과 보안 절. ARCHITECTURE web.
- **완료**: 브라우저 테스트가 통과한다.
- **`+pt.30` 에서 정한 것**:
  - **적힌 것만 열린다**: 관전자가 부를 수 있는 길과 받을 수 있는 이벤트를 목록으로 두고 미들웨어 한 곳에서 가른다. 새 길을 더하면서 잊어도 닫혀 있다. 페이지도 스스로 보내는 요청을 막되, 새로 열기 전에 묻는 `api/health` 는 보낸다.
  - **사람의 id 는 나가지 않는다**: 관전자의 스트림과, 보기 토큰이 있는 방의 `/api/health` 에서는 `main:<id>` 가 `main` 으로 보인다. 모델 설정과 요약도 보내지 않고, 파일과 그림은 이름만 보인다.
  - **보기 토큰의 글자**는 영문·숫자와 `. _ ~ -` 뿐이고 아니면 exit 2 다. 그 밖의 글자는 쿠키에서 잘려 다른 토큰이 될 수 있다(`방토큰;보기` 가 방 토큰이 된다). 빈 값은 안 준 것과 같다. 토큰 둘은 늘 둘 다, 같은 시간에 비교한다.
  - **쿠키**: 보기 링크는 참가자의 쿠키를 바꾸지 않는다. 참가자 링크는 관전자의 쿠키를 바꾼다.
  - **`--trust-local`** 이면 같은 컴퓨터를 거쳐 온 보기 링크는 아무것도 막지 못한다. 터널이 그런 경우라 시작 줄에서 말한다.
  - **`--idle-timeout`** 은 관전자를 사람으로 세지 않는다. 방이 그렇게 끝나면 관전자의 스트림을 닫고 `room_ended` 를 보내, 페이지가 끝났다고 말하고 다시 붙지 않는다.
  - **관전자의 스트림은 스레드 풀이 따로다**(64개). 기다릴 때만 스레드를 쓰고, 밀린 것은 하나마다 방에 차례를 내주며 꺼낸다. 관전자가 많아도 참가자의 스레드가 모자라지 않는다. 관전자의 수에는 제한이 없다. 200명이 한꺼번에 붙어도 방은 1초 안에 답하지만(잰 값은 0.65초까지), 관전자의 화면은 잠깐(약 7초) 늦는다.
  - **기존 틈(정리 목록)**: 아무도 읽지 않는데 보낼 것이 몇 MB 쌓인 스트림이 있으면 Ctrl+C 와 SIGTERM 이 그것을 기다린다(60초 넘게. 한 번 더 누르면 끝난다). F11 이 만든 것이 아니다.
  - **`+pt.31` 에서 닫은 것과 남은 것** (F10 을 검증하다 찾은 옛 틈): `--resume` 이 기록을 벽시계 순서로 합쳐, 도중에 시계가 뒤로 가면 턴 카드가 비었다. 이제 파일에 적힌 순서와 여는 기록으로 나누고, 하나라도 확실하지 않으면 그 에이전트는 전처럼 시각으로 나눈다. 말 속의 U+2028 같은 줄 가름 문자를 레코드의 끝으로 읽던 여섯 곳도 고쳤다(메모리는 그 항목을 지웠다). 남은 것: 턴 도중에 프로세스가 죽으면 마지막 턴의 말이 그 카드 밖에 설 수 있다(시계와 무관, 이식 전부터).
  - 명단에는 이름 없이 수만 선다(`viewers` 의 `readonly`). 연구 분기의 `identity.readonly` 는 옮기지 않았다.
  - 연구 테스트를 참고해 이 코드에 맞게 새로 썼다. 옛 테스트와 하나씩 짝지은 표는 만들지 않았다.

### F12 — 거부 계약과 벤치 하네스 (선택, 논문 재현용)

- **내용**: `--concurrency-contract reject` 이면 바쁜 동안 `POST /api/input` 에 409 를 준다. `bench/multiuser/` 의 driver 를 main 의 플래그와 계측 파일에 맞춘다. POSIX 가정은 그대로 두고 WSL 에서 돌린다.
- **두 사람 동시 과제 (2026-12-22 사용자 확정)**: Harbor 단일 사용자 비교 대신 CooperBench 의 기능 쌍을 쓴다. 조건과 채점은 논문 계획 5.3절을 따른다. 조건 셋 — 각자 1인 세션으로 따로 작업한 뒤 병합(충돌하면 한쪽 세션에 한 번 풀게 한다) / 한 `web` 방에 두 사람, 직렬 / 한 `web` 방에 두 사람, 병렬. 두 사람을 흉내 내는 실행기는 확인 질문에도 답해야 한다. 실행기·쌍 목록·원자료는 별도 공개 저장소에 두고, `bench/multiuser/` 에는 E1~E4 만 둔다. 먼저 시험 실행으로 우리 모델이 혼자 푸는 쌍을 고르고 목록을 고정한다.
- **계측 (2026-12-22 추가)**: 지금 `concurrency.jsonl` 에는 `lock`·`stale_write` 만 있다. 연구 분기의 스크립트는 턴마다 `enqueue`·`dispatch`·`first_token`·`complete` 와 `reject` 를 읽는다 — 다섯 모두 이식본에 없다. 화면에는 글이 스텝이 끝날 때 나오므로 답이 끝난 때도 함께 잰다. `e2_hol` 의 `wallMs` 는 입력이 받아들여진 때부터라 거부 정책에서는 거부당한 시간이 빠진다 — 첫 거부부터 잰다(`ttft_ms` 는 이미 그렇게 한다). `p6_ttft_replication` 의 `wallMs` 는 서버 시작까지 포함한 실행 전체라 쓰지 않고, 읽고 있는 `complete` 로 B 의 답이 끝난 때를 따로 남긴다.
- **테스트**: `TestRejectContract`. 벤치는 CI 밖이다.
- **정정 (2026-12-22)**: `e1_ablation` 은 유실을 세지 않는다 — 동시 쓰기의 겹침과, 락에 참여하지 않는 reader 가 본 섞임·파손·부분 노출만 낸다. reader 는 같은 프로세스의 스레드다. `hold(intent, key=…)` 는 이식본에 없는 인자라 고쳐 옮긴다(`p2_scope` 도 같다). workspace 와 conflict 의 차이는 `e1_ablation` 으로는 안 보이고 `p2_scope`(서로 다른 파일)로 잰다. 유실은 `tests/test_stale_write.py` 의 순서(A 읽기 → B 쓰기 → A 덮어쓰기)를 따로 재야 한다.
- **완료**: `e1_ablation`(off 에서는 겹친 쓰기가 있고 conflict 에서는 0)과 `e2_hol`(serial 대비 parallel 의 TTFT 기울기) 재현 수치를 `bench/multiuser/out/` 에 남긴다.
- **`+pt.19` 에서 정한 것** (위의 "완료" 줄은 고친다 — 수치는 커밋하지 않는다. 가짜 모델의 작은 실행으로 스크립트가 도는 것만 보였고, 재는 일은 논문의 일이다):
  - **거부 계약**은 직렬 펌프에 입구만 다르다. 직렬이라면 줄을 설 말이 409 를 받고 아무것도 남기지 않는다(슬래시 명령도 같다). 판정과 배달은 큐 락 안의 한 걸음이라 동시에 온 둘 중 하나만 들어간다. 정지·질문의 답·확인·에이전트 앞 말·업로드는 바쁠 때도 받는다. 비교용이며 권하는 방식이 아니다.
  - **계측**: `turn` 행의 `phase` 는 `enqueue`·`dispatch`·`first_token`·`complete`·`reject` 에 `ended`(이유와 함께 — 답 없이 끝난 말이 끝난 것처럼 보이지 않게)를 더했다. `room` 행 하나가 실제로 만들어진 방의 상태(계약·락 범위·턴 상한·스코핑·모델이 할 수 있는 것)를 적는다. id 만 적고 글·별명·주소는 적지 않는다. 순서는 파일이 아니라 `mono_ms` 로 읽는다.
  - **스크립트**(`bench/multiuser/`): 이름은 논문의 실험 번호를 따른다(`e1_waiting`·`e2_live_model`·`e3_same_file`·`e3_overlap`·`e4_tokens`). 주장한 조건을 기록으로 증명하지 못한 실행은 값이 아니라 오류 행이다. 모델이 할 수 있는 것은 실험마다 한 번만 묻고 모든 방에 같은 값을 준다.
  - `e3_overlap` 의 이득은 `speedup`(같은 일을 차례로 한 시간 ÷ 함께 한 시간, 매 회 둘 다 잰다)으로 말한다. 유효 병렬도는 서로 느려진 시간도 일로 센다. 한 프로세스의 두 스레드가 `write_file` 의 Python 계산을 나눠 쓰므로 좁은 락이 시간을 아낀다고 미리 말할 수 없다.

### F13 — 남의 열린 턴에 보내기 (`join`, `+pt.35`)

- **까닭**: 방의 동작이 시작할 때 하나로 정해져 있었다. 측정에서 이어지는 두 수정 요청은 둘째가 도는 턴에 들어갈 때(한 에이전트가 둘 다) 훨씬 빨리 끝났고, 짧은 질문은 자기 턴이 나았다. 어느 쪽인지는 보내는 사람이 안다 — 말마다 고르게 한다. 기본은 자기 턴이다.
- **내용**: `POST /api/input` 의 `join: "t-N"`, 화면의 `Join`. 그 턴이 다음 경계에 받고, 말은 보낸 사람의 것으로 남는다.
- **정한 것**:
  - 봉투에 `joins` 를 새로 둔다. `origin_turn` 을 쓰면 턴이 먼저 끝났을 때 그 턴의 사람에게 새 턴이 열린다. 턴을 닫는 락 안에서 `joins` 를 지우므로 잃는 말도, 남의 턴을 여는 말도 없다.
  - 끝난 턴과 없던 턴은 가르지 않는다(둘 다 409) — 끝난 턴은 잊는다. 턴 id 가 아닌 값과 슬래시 명령은 400, 직렬·거절 방은 409. 명령은 부른 사람의 턴에서 도는 것이라 남의 턴에 넣지 않는다.
  - 자기 턴은 보통 말이다. 시스템 턴은 API 로는 되고 화면에는 단추가 없다. 상한은 보지 않는다 — 턴을 열지 않는다.
  - `## Your turn` 은 남의 요청이 열려 있는 동안만 다르다 — 아무도 들어오지 않은 턴의 글은 한 글자도 바뀌지 않는다(앞의 측정과 비교할 수 있다).
  - 정지는 턴의 것이다: 받은 요청은 모두 멈추고, 아직 줄에 있던 말은 보낸 사람의 턴이 받는다. `/api/turns` 의 `joined` 는 답을 기다리는 요청의 사람만 적는다 — 정지가 닿는 사람이다.
  - 대화의 줄이 받은 턴을 댄다(`[bob, into ann's turn]: …`). 없으면 bob 의 턴이 자기 이름의 그 말을 읽고 제 일로도 할 수 있다 — `## Your turn` 은 "같은 사람이 더한 말은 이 턴의 일" 이라고 한다. 턴이 받은 때에만 붙으므로 보낸 사람에게 돌아온 말은 어느 턴도 대지 않는다.
  - 계측에 칸을 더하지 않는다: `turn` 과 `person` 으로 누가 누구의 턴에 들어갔는지 나온다.
- **알려진 것** (보통 말과 같다): 방이 끝날 때 아직 줄에 있던 말은 `enqueue` 줄 하나만 남기고 사라진다. 턴이 이미 읽은 요청은 그 턴의 모델 호출이 실패하면 턴과 함께 `failed` 로 끝나고 보낸 사람에게 돌아가지 않는다.
- **남은 것**: 들어온 요청으로 시작한 백그라운드 작업의 보고는 턴의 사람에게 간다. 페이지를 새로 열면 고른 `Join` 은 풀린다. 모델이 두 요청을 다 하는지는 안내이지 보장이 아니다 — 다만 답하지 않은 요청이 있으면 런은 끝나지 않는다.
- **테스트**: `tests/test_join_turn.py`, `tests/browser/test_parallel_turns.py::TestJoiningATurn`.

### F14 — 답이 선 요청에 먼저 답한다 (`--early-answers`, `+pt.36`)

- **까닭**: 한 런이 두 사람의 요청을 들면 짧은 질문의 답이 긴 일이 끝날 때까지 나오지 않았다. 실제 모델로 잰 직렬 방에서 82초, 다른 과제에서는
  사용자가 "다른 일을 이어 하기 전에 바로 답해 달라" 고 써도 593초였다. 하니스가 그렇게 시키고 있었다 — 꼬리가 매 호출
  "`complete` 는 언제나 마지막", 도구 설명도 "언제나 마지막 호출" 이라고 했다. 일부만 닫은 답은 전에도 바로 나갔지만 되돌림을 받고 예산을 썼다.
- **내용**: 사람의 요청이 둘 이상 열린 동안 꼬리 `## Open Items` 의 머리와 `complete` 줄이 바뀐다. 그때 일부를 닫는 `complete` 는 끝내려던 것이 아니다.
- **정한 것**:
  - 세는 것은 사람의 요청(`u-…`)뿐이다. 메일과 갚을 회신은 답을 기다리는 사람이 아니고, 회신은 `reply` 로 닫는다. 요청이 하나인 런의 꼬리는 한 글자도
    바뀌지 않는다.
  - 직렬 방에도 적용한다 — 문제가 먼저 보인 곳이 직렬 방이다. "플래그를 주지 않으면 동작이 바뀌지 않는다" 의 예외다.
  - 도구 설명은 캐시되는 접두라 상태마다 바꾸지 않고, 두 경우에 모두 참인 글 하나로 둔다("마지막 호출. 예외 하나: …").
  - 먼저 한 답의 관찰은 되돌림이 아니라 사실이다(닫힌 번호·남은 번호·되풀이하지 말 것). 예산을 쓰지 않아도 끝없이 돌지 않는다 — 답마다 요청이 하나 이상
    닫히고, 닫은 것이 없는 `complete` 는 되돌림이다.
  - 같은 응답의 뒤의 호출은 돌린다. 런이 이어지므로 버릴 까닭이 없다. 관찰의 순서를 지키려고 응답 하나를 기록 셋(앞의 호출·답·뒤의 호출)으로 나눈다.
  - 끄는 스위치 `--early-answers off` 는 측정용이다. 꼬리·도구 설명·되돌림 셋을 함께 되돌려 모델의 입력이 `+pt.35` 와 바이트까지 같다. 도구 설명을 모든 루프가
    나눠 쓰므로 프로세스 전역이다. 켰는지는 `room` 줄의 `early_answers` 에 남는다.
  - `--early-answers plain` (`+pt.40`) 도 측정용이다: 동작은 `on` 그대로 두고 언제 답하라는 말만 뺀다. 요청이 하나일 때의 "`complete` 는 언제나 마지막" 도
    뺀다 — 그것도 언제 답하라는 말이다. 그 말의 몫만 가르는 비교는 `on` 과 `plain` 이다. `plain` 과 `off` 의 차이는 동작만이 아니다 — `plain` 에는 "언제나
    마지막" 이 없고 "답마다 `complete` 를 하나씩" 이 있다. `room` 줄에는 글자 `"plain"` 으로 남는다. 아래 "반대로 당기는 글" 은 세 값에서 모두 같다.
- **실제 모델 (한 번)**: 같은 모델·직렬 방에서 뒤에 온 질문을 읽고 17초 뒤에 그 번호만 닫는 `complete` 로 답했고, 먼저 온 일은 이어서 끝나 테스트를 통과했다.
  글을 정하는 데 쓴 확인이지 측정값이 아니다.
- **알려진 것 — 반대로 당기는 글이 남아 있다**: ① 모든 방언의 규칙 "When the task is done, end with a `complete` call carrying your final answer" 와 그 형식의
  되돌림("To finish, call `complete`…"). ② 관찰 끝의 `(If nothing remains to do, call `complete`.)`(`context/manager.py`). ③ 회복 안내의 "Call `complete` only if the
  task itself is finished"(`recovery/primitives.py`). ④ 상주 에이전트의 "`complete` … only ends your run"(`prompts/system_prompt.py`) — 에이전트의 런에는
  사람의 요청이 둘 이상 드는 일이 드물다. 모두 요청이 하나인 런에서도 읽는 글이라 그대로 두었다. 거꾸로 지금 답하라고 하는 글도 하나 있다 — ⑤ 사람의
  말이 와 있어 거절된 `wait` 의 "Answer the user now with `complete`"(그 말만 왔으면 "Answer now with …", `loop/wait_sentences.py`).
- **남은 것**: 디코딩 문법을 쓰는 서버는 종결 호출을 끝에만 허용하므로 거기서는 먼저 한 답 뒤의 호출이 다음 응답에서 온다. 모델이 따르는지는 안내이지 보장이 아니다.
- **테스트**: `tests/test_early_answers.py`, 끈 방의 글은 `tests/test_ledger_golden.py`·`tests/oracle/`.

### 정리 — 측정 전에 고친 것 (`+pt.20`~`+pt.26`)

- **정한 것**:
  - 이름은 늘 한 줄이고 말머리 `[<이름>]:` 를 닫거나 방향을 바꾸지 못한다(`speaker_name`, 닉네임·예약의 작성자). 남의 이름을 그대로 쓰는 것은 막지 않는다 — 이름은 계정이 아니라 브라우저가 대는 말이다. 말의 본문에 든 줄바꿈도 전과 같다.
  - 홈의 `~/.agent-cli` 는 프로젝트 표시가 아니다. 코드 인덱스의 root 가 홈인 것은 cwd 가 홈일 때뿐이다.
  - 스트림을 연 적 없는 호출자는 카드 제목·턴 목록·작업 칩에서 `someone` 이다. 턴을 멈춘 사람만은 그가 댄 `viewer` 를 보인다 — 누가 멈췄는지가 우선이다.
  - 펼친 카드의 Head·Tail 줄은 새 내용이 아니다. 바닥을 따라가던 사람이 카드를 펼치면 머리부터 보이고, 위로 올려 둔 사람의 화면은 움직이지 않는다. 직렬 방도 같다.
  - 360 px 에서 상태 글이 다음 줄로 내려가는 것도 직렬 방에 함께 적용된다(스타일을 함께 쓴다).
- **남은 작은 것**: 펼친 카드의 Head 줄 9 px 가 붙박이 머리에 가린다. 이미 다 보이는 안쪽 카드도 펼치면 움직인다. 홈보다 위 폴더에 `.agent-cli/` 가 있으면 홈 아래 프로젝트가 그 폴더를 root 로 삼는다.

### 보류 — I11 턴-로컬 컨텍스트·턴 격리(P1)

연구용 장치다. 요청마다 쓰기 manifest 와 oracle 을 API 로 받는다. F7 의 실사용 측정에서 "남의 턴 파일을 건드림" 이 실제로 관찰될 때 다시 본다.

## 4. 열린 결정 (사용자 결정 필요)

| # | 질문 | 선택지 | 권고 | 결과 |
|---|---|---|---|---|
| D1 | 턴 id 와 `u-N` 장부는 어떤 관계인가 | (a) 턴 id = 그 턴을 연 `u-N` (b) 새 접두 `t-N` 을 `item_ids.next_id` 공유 카운터에서 발급 (c) 연구 분기처럼 레지스트리 자체 카운터 `t{n}` | **(b)** | 턴 하나가 같은 소유자의 후속 `u-N` 을 여럿 담을 수 있으므로(D2) 턴과 요청은 1:N 이다. 공유 카운터를 쓰면 재개할 때 `observe_records` 가 재시드해 주고 id 공간도 하나로 남는다. 대신 UI·REFERENCE 에 접두가 하나 늘어난다. (c) 는 재개하면 id 가 충돌한다. |
| D2 | 병렬 모드에서 drain-all 은 어떻게 되나 | (a) 병렬이 drain-all 을 대체: 메시지마다 독립 턴(연구 분기). 같은 사용자의 후속 말은 게이트 뒤에서 기다린다 (b) **소유자별 drain**: 돌고 있는 턴은 자기 소유자의 말만 흡수하고, 다른 소유자의 말은 새 턴이 된다 (c) 모드 공존: serial 은 drain-all, parallel 은 (a) | **(b)** | main 의 "런 도중에 방향 틀기" 의미를 사용자별로 보존한다. per-user 게이트가 따로 필요 없어진다(소유자의 활성 턴이 곧 그 사람의 말을 받는 곳). serial 의 drain-all 은 바뀌지 않는다. `PostOffice.absorb` 에 소유자 필터를 추가해야 한다. |
| D2-b | 무소유 우편(모니터·예약 발화, 에이전트 사망 통지, 소유 턴이 이미 끝난 회신)은 어디로 가나 | (a) 활성 턴 중 가장 오래된 턴 (b) 소유자 `system` 인 자기 턴을 연다(상한 적용) (c) 활성 턴이 0 이 될 때까지 쌓아 둔다 | **(b)**. 단 소유 턴이 끝난 회신은 그 소유자의 다음 턴에 붙인다 | (a) 는 남의 요청을 처리하는 중인 턴에 엉뚱한 일을 끼운다. (c) 는 바쁜 방에서 굶는다. (b) 를 고르면 동시 턴 상한에 시스템 턴이 들어간다. |
| D3 | 정지 의미 | (a) `/api/stop` 은 전 턴(오늘 계약)으로 두고, 턴 단위 정지는 누구나 (b) 턴 단위 정지는 소유자만, 서버가 강제 (c) 턴 단위 정지는 넣지 않음 | **(a)** + UI 는 자기 턴에만 정지 단추를 보이고 누가 멈췄는지 기록한다 | main 의 "`user*` 는 하나의 주체" 모델(확인 카드 선착순)과 맞는다. 신원이 클라이언트 주장이라(D4) 서버가 강제해도 보안이 되지 않는다. 신뢰된 방에서만 맞는 모델이라는 점을 REFERENCE 에 적는다. **(2026-12-22, 사용자)**: 누구나 남의 턴도 멈출 수 있고 멈춘 사람을 보인다 — (a) 를 지키되 정지 단추를 모든 턴에 둔다(2026-12-16 의 "자기 턴에만 단추" 를 대신한다). `+pt.16` 이 빠뜨린 "누가 멈췄는지 기록" 은 `+pt.17` 에서 넣는다. |
| D4 | 신원이 클라이언트 주장이다 | (a) 지금처럼 협조 모델로 두고 문서화 (b) 접속별 비밀을 발급한다(identity 이벤트로 그 접속에만 보내고, `conn_id` 를 주장하는 POST 는 이것도 함께 보내야 함) (c) 사람마다 토큰 | **(a)** 로 F7 을 출시하고, 소유자 한정 기능이 보안 경계가 되면 (b) 를 작은 F 로 추가한다 | 공정성은 사람이 아니라 **접속** 단위다. 탭을 여럿 열면 슬롯을 더 얻는다. 로스터에 접속 id 가 보이면 남을 사칭해 큐를 취소할 수 있다(오늘도 같음). |
| D5 | 병렬에서 확인 카드는 누가 답하나 | (a) 오늘처럼 누구나, 선착순 (b) 턴 소유자만 | **(a)** + 카드에 턴·소유자 라벨 | 소유자가 자리를 비우면 턴이 멈춰 버리는 일을 피한다. (b) 는 D4 없이는 강제할 수 없다. |
| D6 | 사람 대기 중의 효과 락: `shell` 위험 명령 확인(`shell.py:142`)과 작업공간 밖 확인(`_confine.py:768`)은 `tool.run` 안에서 블록되는데, 그동안 SHELL 배타 락을 쥐고 있으면 방 전체의 쓰기가 사람을 기다린다 | (a) 브리지에서 감싸되 확인을 기다리는 한 곳(`ConfirmsMixin.ask_confirm`)이 현재 스레드의 hold 를 내려놓았다가 다시 큐 끝에 선다 (b) 도구 안에서 확인을 마친 뒤 좁게 감싼다(도구마다 배선) (c) 받아들인다 | **(a)** | 한 지점에서 감싸므로 MCP·플러그인까지 보장이 유지된다. 세 호출 지점 모두 효과를 내기 **전에** 확인하므로 내려놓아도 원자성이 깨지지 않는다. 확인 뒤에는 순서가 다시 매겨진다(FIFO 재진입). |
| D7 | `--lock-scope` 기본값 | (a) off 로 출시하고 F3 수치를 보고 conflict 로 전환(별도 커밋) (b) 처음부터 conflict | **(a)** | "기본 동작 불변" 원칙을 지킨다. 전환 전까지는 오늘의 에이전트 간 경합이 남는다. conflict 에서는 foreground shell 이 timeout 까지 모든 쓰기를 막을 수 있어(R6) 대기 시간을 먼저 재야 한다. |
| D8 | 계측을 어디에 쓰나 | (a) 연구 분기처럼 `turns.jsonl` 에 `event` 키를 붙여 같이 쓴다 (b) 별도 파일 `concurrency.jsonl`, 플래그 `--concurrency-metrics` | **(b)** | `TurnRecorder`·`agent-cli stats` 계약을 건드리지 않는다. `--record-turns`(이미 있음)와 이름이 헷갈리지 않는다. 벤치 driver 는 파일 이름 하나만 바꾸면 된다. |
| D9 | 플래그 형태 | (a) `knobs.KNOBS` (웹 칩으로 세션 중 변경 가능) (b) 일반 typer 옵션(시작할 때 고정) | **(b)**. `--lock-scope` 는 run·web 둘 다, 나머지는 web 만 | 계약이나 락 범위가 런 도중에 바뀌면 보유 중인 락과 활성 턴의 불변식이 깨진다. `--allowed-host` 라는 선례가 있다. |
| D10 | 포크 버전 번호. upstream 은 커밋마다 `__version__` 을 올리고, 월간 병합이 예정돼 있다 | (a) 포크도 SemVer 로 올림: upstream 의 다음 번호와 충돌하고 병합할 때마다 `__init__.py` 가 충돌한다 (b) **PEP 440 local 라벨** `X.Y.Z+pt.N` (X.Y.Z = 마지막으로 병합한 upstream 버전, N = 포크 기능 카운터) (c) 별도 `__fork_version__` 속성 | **(b)** | 병합 충돌은 한 줄이고 기계적으로 푼다(upstream 버전 + 포크 라벨을 다시 붙임). 커밋 제목은 `v10.189.0+pt.1 …` 꼴이 된다. **주의**: `main.py::_parse_version`(2100)은 `+` 뒤를 버리므로 `agent-cli update` 가 upstream 릴리스를 "업데이트" 로 안내하고 설치하면 포크를 덮어쓴다(R12). 포크에서는 update 대상 리포를 바꾸거나 경고를 넣는 작은 커밋이 필요하다. PyPI 에는 local 버전을 올릴 수 없다(온프렘이므로 무관). |
| D11 | 연구 전용 조각을 어디까지 이식하나 | reject 계약, P1 격리, 턴-로컬 컨텍스트, 벤치, 관전자, seq 재생 | F10·F11 은 제품 가치가 있어 이식(독립 트랙), F12 는 논문 재현이 필요할 때만, I11 은 보류 | 보류한 것은 이 문서 §3 "보류" 에 근거와 함께 남긴다. |
| D12 | MCP·플러그인 도구의 기본 효과 | (a) 배타(fail-closed, 연구 분기 `704f91a5`) (b) 비배타 (c) 서버별로 설정 | **(a)** + 나중에 필요하면 (c) | 안전하지만, conflict 에서는 느린 MCP 호출이 방의 쓰기를 직렬화한다. F3 수치로 판단한다. |
| D13 | 동시 턴 중의 압축 | (a) 낙관적 3단계를 이식(F5) (b) 활성 턴이 2개 이상이면 압축 금지 | **(a)** | (b) 는 긴 동시 턴에서 컨텍스트가 넘친다. (a) 는 연구 분기 테스트와 기아 수리(`93c74305`)까지 검증돼 있다. 대신 main 의 압축 코드를 다시 쓰는 비용이 든다. |
| D14 | 락 안에서 읽기를 어떻게 다루나 | (a) 연구 분기처럼 경로 요청은 읽기·쓰기 구분 없이 직렬, 셸 뒤에서 대기 (b) 읽기는 줄을 서지 않고 쓰기 진행 번호로 검증해 겹치면 다시 읽는다 (c) 읽기는 같은 경로의 쓰기만 기다리는 공유 보유, 배타 효과와 겹치면 기다리지 않고 결과에 표시 | **(c)** | 읽기는 작업공간을 바꾸지 않으므로 직렬로 만들 대상이 아니다. (b) 는 다시 읽기가 정한 횟수를 넘기면 결국 줄을 서야 하므로 (c) 의 장치 위에 하나가 더 얹힌다. 다시 읽기는 브리지가 도구 본문을 다시 실행하는 것이어서, 같은 경로를 쓰는 중에 시작한 읽기는 헛돌고, 민감 경로를 "이번만" 으로 허용한 읽기는 같은 확인을 또 묻는다(`read_file` 은 `check_workspace=False` 로 `_confine.guard` 를 불러 민감 경로에서만 확인을 연다). (c) 는 다시 실행하지 않는다: 읽기는 다른 읽기와 셸을 기다리지 않고, 같은 경로의 쓰기가 실행 중이거나 다음 차례일 때만 기다린다. 먼저 온 쓰기가 셸 뒤에서 막혀 있으면 읽기가 앞지르므로 읽기의 대기가 셸 명령의 길이를 따라가지 않는다. 대신 같은 경로의 쓰기는 진행 중인 읽기가 끝나기를 기다린다(읽기는 대개 짧다). 셸과 겹친 읽기를 기다리게 할지는 사용자가 "바로 읽고 표시" 로 정했다. |
| D15 | 대기열 규칙과 락 키 | (a) 엄격 FIFO(맨 앞만 입장) (b) 실행 중인 것과도 먼저 온 대기 요청과도 충돌하지 않으면 입장 | **(b)**, 키는 NFC + `casefold` | (a) 에서는 W(P) 가 실행 중이고 W(P) 가 기다리면 무관한 W(Q) 도 기다린다. (b) 에서도 먼저 온 충돌 요청은 앞지르지 못하므로 셸이 굶지 않는다. 키를 접지 않으면 대소문자를 구분하지 않는 파일시스템에서 아직 없는 파일의 `NEW.md`·`new.md` 가 다른 키가 되어 같은 파일에 두 쓰기가 함께 들어간다(Windows 에서 확인). 항상 접으면 파일시스템을 판별할 필요가 없다. |
| D16 | 파일 도구의 쓰기를 원자 교체로 바꾸나. upstream 은 "그 경로에 그대로 쓴다" 를 의도로 적어 두었다(`fsio` 머리말) | (a) 그대로 (b) 항상 교체 (c) 락을 켰을 때만 교체 | **(c)** (사용자 결정) | 바로 덮어쓰면 쓰는 도중의 빈 파일이나 잘린 파일이 밖의 프로그램에 보인다. 교체하면 inode 가 바뀌어 파일을 감시하거나 열어 둔 프로그램의 동작이 달라질 수 있으므로 기본 동작은 그대로 둔다. 하드링크 이름이 여럿인 파일은 바로 쓴다. Windows 에서 다른 프로그램이 파일을 열어 둔 경우는 D18 참조. |
| D17 | 남이 바꾼 파일 위의 `write_file` | (a) 그대로(락은 진입만 정한다) (b) 거절하고 지금 내용을 돌려준다 (c) 경고만 붙이고 쓴다 | **(b)**, 락을 켰을 때만 (사용자 결정) | R3 참조. (c) 는 변경이 이미 사라진 뒤에 알린다. 거절이 잘못 나면 모델 호출이 한 번 더 든다(같은 루프의 포매터가 파일을 바꾼 경우). 검사와 쓰기 사이의 밖의 변경, 읽은 적 없는 파일의 밖의 변경은 잡지 못한다. 기록의 수명은 대화, 읽기의 기록은 모델이 결과를 통째로 받았을 때만 — F3.2 절. |
| D18 | 교체를 할 수 없는 자리에서의 쓰기. 실측(Windows 10, NTFS): 다른 핸들이 파일을 열어 둔 동안 `os.replace` 가 60번 중 60번 `PermissionError` 로 실패했다. 컨테이너에 파일 하나만 마운트한 경우(`/etc/hosts` 등)는 `EBUSY`, 폴더에 쓸 수 없고 파일에만 쓸 수 있는 경우는 임시 파일을 만들 수 없다 | (a) 실패로 보고 (b) 바로 쓰기로 물러선다 (c) 잠깐 다시 시도한 뒤 바로 쓰기로 물러선다 | **(c)** (2026-12-17, 권고안으로 정함) | 락이 기본값이 되면(F3.1) (a) 는 off 에서 되던 쓰기가 실패하는 회귀다. 규칙은 "락을 켜서 실패가 늘지 않는다" 이다. 다시 시도는 `PermissionError` 에만, 합쳐 0.1초쯤 — Windows 에서 잠깐 여는 쪽(색인의 읽기, 백신)과 겹쳤을 때 교체를 지키기 위해서다. 임시 파일에 내용을 쓰다 난 실패(디스크 부족 등)는 물러서지 않고 실패로 보고한다 — 물러서면 온전하던 대상이 잘린다. 물러선 쓰기는 off 와 같으므로 그 순간 파일을 열고 있던 쪽은 쓰는 중간을 볼 수 있다. |
| D19 | 교체가 바꾸는 파일 속성 | (a) 권한 비트만 옮긴다 (b) 소유자가 다른 파일은 바로 쓴다 (c) 소유자·ACL·확장 속성을 모두 옮긴다 | **(a)+(b)**, 그룹도 권한 비트처럼 옮긴다 (2026-12-17, 권고안으로 정함) | 남의 파일을 교체하면 소유자가 조용히 바뀐다 — 하드링크와 같은 종류의 문제라 같은 방식(바로 쓰기)으로 피한다. 그룹은 임시 파일에 옮기고(검증 실측: 옮기지 않으면 gid 가 쓰는 사용자의 것으로 바뀐다), 권한 비트나 그룹을 옮길 수 없으면 바로 쓴다. ACL·확장 속성은 표준 라이브러리로 운영체제마다 고르게 옮길 수 없어 옮기지 않고 REFERENCE 에 적는다. 원자 교체가 안 되는 파일 시스템(WSL 의 `/mnt/<드라이브>`)에서는 교체 순간 파일이 잠깐 없는 것으로 보이고 권한 비트가 남지 않는다(실측) — 코드로 고칠 수 없어 REFERENCE 에 한계로 적는다. WSL 의 `/mnt/<드라이브>` 에서는 호출에 적은 철자로 이름이 바뀐다(`readme.md` 위에 `README.md` 로 쓰면 — 실측, off 에서는 옛 철자가 남는다). 네이티브 Windows(NTFS)에서는 락을 켜도 옛 철자가 남았다(실측). 다른 파일 시스템은 재지 않았다. 이것도 한계로 적는다. |

## 5. 위험과 검증

### 5.1 위험

| # | 위험 | 완화 |
|---|---|---|
| R1 | 단일 런 가정이 pump·PostOffice·WebSurface·status 에 퍼져 있다(C1–C6) | 병렬 경로는 새 모듈(`turns.py`, 병렬 actor)에 두고 serial 경로는 고치지 않는다(연구 분기의 "레거시 경로 불가침"). serial 에서는 레지스트리를 만들지 않는다는 테스트로 고정한다. |
| R2 | ctx 락과 렌더러 락이 서로 교착한다 | F4 에서 락 순서를 하나로 고정하고 문서화한다. 렌더러는 ctx 를 만지기 전에 자기 락을 놓는다. 효과 락 구간 안에서는 ctx 를 만지지 않는다(연구 분기에서 관찰 커밋은 락 밖). |
| R3 | 효과 락은 **도구 호출 한 번의 진입만** 직렬화한다 | `edit_file` 은 hashline 으로 교차 스텝 stale 을 막는다. `write_file`(전체 덮어쓰기)은 다른 턴이 그 사이에 바꾼 내용을 잃을 수 있다. 락으로는 못 막는다. F3.2 에서 "읽은 뒤 바뀐 파일은 `write_file` 거절" 을 넣었다(D17, 연구 분기에 없는 새 설계). 남는 것: 프로세스 밖의 변경. |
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
| R14 | 훅(`PreToolUse`·`PostToolUse` 등)은 임의의 명령을 실행하는데 효과 락 밖에서 돈다(연구 분기도 같다). 포매터 훅이 방금 쓴 파일을 고치는 동안 다른 루프의 쓰기가 들어올 수 있다 | F2 는 REFERENCE 에 "훅과 분리 실행된 프로세스는 락 밖" 이라고 적는다. F2.2 에서 락을 켰을 때 설정 파일의 훅 명령을 배타 효과로 감싼다(사용자 결정 2026-12-17). 맞는 훅이 걸린 도구 호출마다 배타 구간이 하나씩 생긴다. 프로세스 안에서 도는 Python 훅은 락 밖에 남는다(F2.2 절의 이유). |
| R15 | 스냅샷 스토어가 병렬 턴을 가정하지 않는다(F2.2 조사, main `24cd09aa`): (1) 체크포인트의 최소 간격이 루프별이 아니라 작업공간에 하나라, 다른 루프가 방금 찍었으면 이 루프의 변경 직전 체크포인트가 건너뛰어진다 (2) `restore` 는 스토어 락을 잡지 않고 실제 색인 위에서 `git checkout` 을 한다 — 다른 루프의 체크포인트(Python 훅, 효과 락 밖)와 겹치면 `index.lock` 다툼이나 반쯤 복원된 폴더의 체크포인트가 날 수 있다 (3) 체크포인트의 시한 초과 같은 예외는 훅 러너가 삼켜 통계에 남지 않는다 (4) 같은 작업공간에 프로세스가 둘이면 스토어 락이 서로를 막지 못한다 | 변경 패널(C7)을 다루는 F 에서 함께 고친다. (2) 는 그 전에 턴이 실제로 병렬이 되는 F7 의 전제 조건으로 둔다. (1)·(3)·(4) 는 그때 정한다. |

### 5.2 검증 방법

- **환경**: Linux/WSL, Python 3.11·3.12(CI 와 같음)과 최소 의존성 3.10. ruff 는 `ruff==0.16.0`.
- **F 마다 공통**:
  - `ruff check agent_cli/ tests/`
  - `ruff format --check agent_cli/ tests/`
  - `pytest tests/ -m "not ollama_integration and not omlx_integration and not browser"` — 기준선의 환경 탓 실패 3개 외 새 실패 0
  - `web/static/` 을 바꾸는 F(F7·F8·F10·F11)는 `AGENT_CLI_BROWSER_TESTS=1` 브라우저 테스트도 돌린다.
- **동시성 테스트 작성 규칙**:
  - sleep 대신 `threading.Event`·Barrier 로 결정적으로 겹치게 만든다.
  - "최대 동시 진입 수" 카운터로 직렬/병렬을 판정한다.
  - 이식한 동시성 테스트는 착수할 때 셸 반복(예: `for i in $(seq 20); do pytest tests/test_effect_lock.py -q || break; done`)으로 흔들림이 없는지 확인한다.
  - fsio 테스트는 `/mnt/d`(drvfs)에서도 돌린다.
- **기본 경로 불변 증명**: serial 고정 시나리오의 `history.jsonl`·`turns.jsonl` 이 바이트 단위로 같은지 보고, 레지스트리와 락 상태가 생성되지 않는지 본다.
- **수치 수용 기준**(F12, CI 밖): `e3_same_file` 은 off 에서 겹친 쓰기가 있고 conflict 에서 0 이어야 한다(유실은 이 스크립트가 세지 않는다). `e1_waiting` 은 parallel 에서 B 의 첫 토큰 시각이 A 의 응답 길이에 무관해야 한다. 결과는 `--out` 으로 준 폴더에 남고 커밋하지 않는다.
- **작성과 검증 분리**: F 마다 구현자와 다른 검증자(리뷰 에이전트 또는 사람)가 이 문서의 "완료" 항목을 대조한다.

## 부록 A — main 도구 22종의 효과 인텐트

| 도구 | 인텐트 | 근거·비고 |
|---|---|---|
| `read_file` | `FILE_READ(path)` | 연구 분기와 같다. |
| `view_image`·`view_video` (`ViewMediaTool`) | `FILE_READ(path)` | main 전용. 경로가 어디든 읽기로 선언한다. |
| `write_file` | `FILE_WRITE(path)` | 연구 분기와 같다. |
| `edit_file` (단일·batch) | `FILE_WRITE(path)` | batch 는 `dispatch_edit_batch` 에서 같은 키를 쓴다. |
| `code_index` | `WORKSPACE_READ` | 작업공간 전체 읽기 — 키 없는 읽기라 누구와도 충돌하지 않는다(F2.1). 지연 갱신 때 `.agent-cli/code_index.db` 에 쓰지만 그 쓰기는 `_BUILD_LOCK` 아래의 원자 교체다. 연구 분기는 `UNKNOWN_WORKSPACE_EFFECT` 였다. |
| `shell` (foreground·background 시작) | `SHELL` | 명령을 파싱하지 않는다. 경로를 추측하지 않는다. |
| `fetch` | `download_to` 가 있으면 `FILE_WRITE(download_to)`, 없으면 `NON_WORKSPACE_OR_COMPOSITE` | 바이너리 자동 저장(`.agent-cli/tmp/downloads/`)은 하니스 임시 자리라 분류에 넣지 않는다. 이름 정하기의 경합은 F2.1 에서 고친다. |
| `browser` | `UNKNOWN_WORKSPACE_EFFECT` | `open` 은 로컬 파일을 읽고 `screenshot` 은 `.agent-cli/tmp/` 에 쓴다. 페이지 동작이 무엇을 내려받을지는 미리 알 수 없다. F2.1 에서 다시 보고 배타로 남겼다. |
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
| `--lock-scope {conflict\|workspace\|off}` | None → parallel 이면 conflict, 아니면 off | 잘못된 값이면 exit 2 | F2(run·web, 기본 off), F3.1 에서 기본 conflict |
| `--turn-metrics/--no-turn-metrics` | off | — | F3(`--concurrency-metrics`, D8) |
| `--early-answers {on\|off\|plain}` (연구 분기에 없음) | on | 모르는 값이면 exit 2 | F14 |
| `--spectators` / `--view-token` | off / None | 보기 토큰이 `--token` 과 같거나 영문·숫자·`. _ ~ -` 밖의 글자가 있으면 exit 2. `--view-token` 은 `--spectators` 를 겸한다 | F11 |
