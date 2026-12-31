# 变更日志（CHANGELOG）

> 接手者阅读顺序：`HANDOFF.md`（方案对照与剩余工作）→ `README_MULTI_AGENT.md`（协议与运行）→ 本文件（历次改动）。

## 2026-12-31 — bridge 探测失败时保留上次 ready 投影

### 问题

`_bridge_probe_loop` 的注释约定探测失败保持上次值，但异常分支把局部 `ready` 设为 `None` 后仍写回
`worker.bridge_ready`。已确认暂停（`bridge_ready=False`）的 bridge 一旦探测超时/退出，
该字段就被抹成 `None`，`_worker_available` 于是把仍暂停的 Worker 重新判为可派活。

### 修复

- 仅在 health 探测成功时更新 `bridge_ready`（及对应全局事件），失败保留上次投影；
- 探测失败仍更新 `bridge_checked_at`，方便判断最近尝试时间；
- 回归 `V061_BRIDGE_PROBE_FAILURE_PRESERVES_READY`：将已暂停的 bw1 的 bridge 进程停掉并保持心跳，
  等到下一轮探测后断言 `bridge_ready` 与 `ready` 仍为 `False`。

### 验证

`python tests/test_multi_agent.py` 基线及修改后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-30 — 隔离到期后清除过期的 quarantined_until

### 问题

`_worker_available` 在 `now >= quarantined_until` 时已判定 Worker 可用，但没有清除这个时间戳。
于是隔离到期后 `/workers` 仍返回旧的 `quarantined_until`，前端继续显示“隔离中”，
即使 Worker 已重新可派活；成功提交也只清零 `fail_streak`，不会清理该字段。

### 修复

- 可用性判断确认隔离已到期时清除 `worker.quarantined_until`，保留 `fail_streak` 供后续失败累计；
- 有效隔离期内行为不变，`/workers.quarantined` 与 `ready` 的判定保持一致；
- 回归 `V04_QUARANTINE_EXPIRED_CLEARED`：测试把隔离期压到 3 秒，到期后 `ready=true` 且 `quarantined_until=null`。

### 验证

`python tests/test_multi_agent.py` 基线及修改后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-29 — 重新注册不再清零失败计数与隔离

### 问题

`POST /workers/register` 每次都会用默认值新建 `WorkerInfo`。已因连续超时被隔离的 Worker
只要重新调一次注册接口，`fail_streak` 和 `quarantined_until` 就被清零，立刻恢复 `ready`，
可以绕过 `QUARANTINE_SEC` 的隔离窗口继续接题。

### 修复

- 同一 `agent_id` 重新注册时保留服务端已有的 `fail_streak` 与 `quarantined_until`；
- 重新注册/心跳只刷新在线状态，成功提交才清零失败计数，人工 `/runs/{id}/resume` 仍可解除隔离；
- 回归 `V04_REQUARANTINE_RE_REGISTER`：被隔离的 `v2` 重新注册后仍 `ready=false`、`fail_streak=3`，领取返回 `quarantined`。

### 验证

`python tests/test_multi_agent.py` 基线及修改后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-28 — 修正 README 中过时的重试与隔离默认值

### 问题

v0.8.4 已把 `MAX_TASK_RETRIES` 默认值从 2 降为 1，并把 `QUARANTINE_FAIL_THRESHOLD` 独立为默认 3；
README 仍写“默认 2”“默认 = 重试+1 = 3”和“重试(≤2)”，排障和调参时会误判重试次数与隔离条件。

### 修复

- 环境变量表改为默认 1（共 2 次领取机会），隔离阈值标明默认 3 且独立、不随重试次数自动变化；
- 状态机和隔离说明按当前实现同步；
- 仅修正文档，不修改运行逻辑。

### 验证

`python tests/test_multi_agent.py` 修改前后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-27 — 未就绪的 Worker 领取任务不再误报为 quarantined

### 问题

`POST /tasks/claim` 原先只要 `_worker_available(..., for_dispatch=True)` 为假就一律返回
`reason=quarantined`。但适配器 busy（`adapter_state.ready=False`）或控制桥暂停也会让该函数返回假，
此时 `quarantined_until` 为空、`fail_streak=0`，Worker 却收到“已被隔离”的错误原因，误导排障与重试判断。

### 修复

- 仅当隔离期确实有效时返回 `reason=quarantined`；
- 适配器明确未就绪返回 `adapter_not_ready`，控制桥未就绪返回 `bridge_not_ready`，其他情况返回 `not_ready`；
- 回归 `V080_CLAIM_NOT_READY_REASON`：busy 的适配器领取得到 `adapter_not_ready`，且无隔离时间/失败计数。

### 验证

`python tests/test_multi_agent.py` 基线及修改后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-26 — 控制指令 cmd_id 幂等缓存按 Worker 隔离

### 问题

`POST /workers/{agent_id}/command` 的 `_COMMAND_CACHE` 只按 `cmd_id` 索引，而且回放在 Worker/指令校验之前。
两个 Worker 若各自使用相同 `cmd_id`，后一个请求会拿到前一个 Worker 的缓存回执，自己的 bridge 根本没收到指令；
同一 Worker 复用 `cmd_id` 发不同指令也会静默回放旧响应。

### 修复

- 缓存键改为 `(agent_id, cmd_id)`；同一 Worker 用同一 `cmd_id` 发不同 `cmd` 明确返回 409，并记录审计；
- 同 Worker 重试同一条指令仍在 `COMMAND_CACHE_TTL_SEC` 内回放首次回执、不重复执行。
- 回归 `V061_CMD_ID_SCOPED`：同一 id 在两个 bridge 上各执行一次；同 id 不同 cmd 返回 409。

### 验证

`python tests/test_multi_agent.py` 基线及修改后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-23 — 指定不存在的 run_id 领取任务时不再回退到其他 run

### 问题

`POST /tasks/claim` 只在 `run_id` 存在于 `_RUNS` 时限定到该 run，否则落到全部 run。
Worker 指定了不存在的 `run_id`（写错或 run 已清理）时，会从其他 run 领走任务，
破坏 run 作用域，也让调用方误以为该任务属于自己指定的 run。

### 修复

- 明确传入 `run_id` 时只查该 run；不存在返回 `{"has_task": false, "reason": "run_not_found"}`；
- 不传 `run_id` 仍保持原有的全局领取行为；
- 回归新增 `P0_CLAIM_RUN_SCOPE`：用不存在的 run_id 领取不返回任务，原 run 的任务保持 `pending`。

### 验证

`python tests/test_multi_agent.py` 基线及修改后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-22 — ACK 不再清零失败计数，避免反复超时逃避隔离

### 问题

`POST /tasks/ack` 成功时会把 `worker.fail_streak` 清零。Worker 每次领取后先 ACK、再执行超时，
就会被当成已恢复，连续失败永远到不了 `QUARANTINE_FAIL_THRESHOLD`，可反复拖到超时而不被隔离。

### 修复

- ACK 只代表开始执行，不再清零 `fail_streak`；仅在 submit 成功后清零，人工 resume 仍可解除隔离；
- 回归 `V04_QUARANTINE` 改为每次重试都先 ACK 再超时，仍能累计 3 次失败并进入隔离。

### 验证

`python tests/test_multi_agent.py` 基线及修改后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-21 — 提交幂等键按任务与 Worker 隔离

### 问题

`POST /tasks/submit` 的幂等缓存原先只按 `idempotency_key` 存在 run 上，且回放在任务/租约校验之前。
同一 Worker 在同一 run 的不同任务复用 key（如补轮再答）时，后一次提交会回放前一次的成功响应，
实际答案/评审没有落库；其他 Worker 复用同 key 也能命中已缓存任务的响应。

### 修复

- 缓存键改为 `(task_id, agent_id, idempotency_key)`，只允许同一 Worker 对同一任务的重试回放；
- 回放仍在校验任务状态/租约之前，任务完成后网络重试依然安全、不重复落库；
- 回归新增 `P0_IDEMPOTENCY_SCOPED`：同 key 跨任务提交正常落库，跨 Worker 请求被拒。

### 验证

`python tests/test_multi_agent.py` 基线及修改后均 exit 0、`ALL TESTS PASSED`。


## 2026-12-07 凌晨 — v0.9.0 运行模式切换（CDP / 驻留 Worker 隔离）

### 问题

CDP 网页适配器与 resident/human 两套方案混在同一池子里：CDP 面板会自动拉起浏览器、
CDP worker 和普通 worker 抢同一批任务，前端看不出当前是哪种模式，容易互相干扰。

### 改动

- 前端首页新增「运行模式」切换：**CDP 网页模式** / **驻留 Worker 模式**，
  当前模式高亮；CDP 接入面板只在 CDP 模式显示；
- Worker 注册新增 `scheme`（`cdp` / `worker`），cdp_worker 固定上报 `cdp`；
- 每个 run 创建时快照当前模式；`_is_worker_eligible` 与集结只选同 scheme 的 Agent，
  切模式**不打断进行中的 run**；
- 跨方案的必到 Agent / 合并者在创建 run 时直接 400，附清楚提示；
- worker 模式下 `/cdp/browser/start`、`/cdp/workers/start` 返回 409，不再偷偷拉起浏览器；
- 模式落盘 `.board_mode`，重启后保持；默认 `worker`（更安全，不自动开浏览器）。

### 验证

测试新增 `V090_MODE_SWITCH_ISOLATION`：worker 模式下把 cdp Agent 设为必到 → 创建 run 直接 400；
切到 cdp / 切回 worker 均生效。全套 `ALL TESTS PASSED`。


## 2026-12-07 凌晨 — v0.8.4 重试风暴修复

### 现象

run `ce9250cc` 卡在 answering：workbuddy 的答题任务 `attempts=3727`、`lease_left≈797s`；
run `763fcca1` 里两个 Agent 的 attempts 也到 1600+。任务永远不 blocked，CPU 一直被领取/释放循环占用。

### 根因

`release_task` 直接把任务打回 `pending`，**没有计入失败、也没有检查重试上限**；
`attempts` 只在 claim 时自增，上限只在监督器的 stall 路径生效。
于是 worker「领取 → 注入失败 → release」可以无限循环，attempts 一路涨到几千。

### 修复

- `release_task` 改走 `_handle_stall(..., "released")`：主动还书也算一次失败，
  统一走重试/阻塞/通知/降级策略；
- `_claim_once` 增加守卫：`attempts > MAX_TASK_RETRIES` 时不再出借，直接 `blocked(retry_exhausted)`；
- 默认 `MAX_TASK_RETRIES` 从 2 降为 **1**（共 2 次领取机会），可用环境变量覆盖；
- 隔离阈值独立为 `QUARANTINE_FAIL_THRESHOLD=3`，避免降重试后一失败就隔离。

### 验证

全套回归 `ALL TESTS PASSED`；测试里 `MAX_TASK_RETRIES=2` 保持旧断言，事件流里能看到
`released` 后紧跟 `task_stalled` / `retry_scheduled`。


## 2026-12-06 傍晚 — v0.8.3 豆包接入 + 两个真实网页 Agent 零人工

### 豆包契约（实测）

- composer：首页 `textarea[data-testid="chat_input_input"]`，会话页回退 `.tiptap.ProseMirror`；
- send：`button[data-testid="chat_input_send_button"]`（有文字才出现）；
- 助手消息：`[data-testid="receive_message"] [data-testid="message_text_content"]`；
- **没有“停止/停止生成”按钮**，无法用 busy 判完成 → `done_by=stability`（count+1 后文本稳定 4s，
  且发送按钮消失 `require_send_idle`）。

### 关键修复

- **fresh_url**：豆包/WorkBuddy 在同一会话连续程序化发送几次后会卡死（输入保留、发送无反应）。
  adapter 现在每题先 `Page.navigate` 回首页/新会话再注入；
- 豆包每题从新会话开始，规避会话页卡死；
- 真实页面不返回 JSON 时做无损降级：answering 用正文当 `content`、merging 用正文当 `final_answer`；
  reviewing/objecting 仍要求结构化（**不编造评分**）。

### 验证：两个真实网页 Agent、零人工

```
run a8a84505：doubao + workbuddy
answering → reviewing → merging → objecting → completed
归档 20261206_171426-a8a84505.md
scores A 8.5 / B 7.3333；objections: doubao True, workbuddy True
```

上一轮 WorkBuddy 单 Agent 的两次无人值守（08d2cc7a / 42a91e8f）仍有效；豆包这边先用
`--selftest` 连续两次验证了注入/提取，再跑完整 run。

### 限制

- fresh_url 意味着每个任务独立会话，不共享跨任务上下文（提示词本身自带全部信息）；
- 评审/异议需要模型按要求输出 JSON，真实页面偶尔会写成 Markdown（此时任务失败重试，不会伪造分数）。


## 2026-12-06 下午 — v0.8.2 第一个真实网页 Agent：WorkBuddy 接入

### 页面契约（实测）

- 输入框：`[role="textbox"][contenteditable="true"]`
- 发送：`button[aria-label="发送"]`（输入为空时 disabled）
- 生成中：`button[aria-label="停止"]` 存在
- 助手消息：`.cr-markdown`（最后一条为最新回答）
- 正确入口：**`https://www.workbuddy.cn/app`**（`/` 只是登录引导，不是网页端）

adapter 文件：`examples/adapters/workbuddy.json`。

### cdp_worker 修正

- `--url`：连上后找不到输入框时先 `Page.navigate` 到指定地址（默认面板填 `/app`）；
- 输入框兜底选择器：`[role=textbox][contenteditable=true]` / `.tiptap.ProseMirror` / `textarea`；
- 消息容器兜底：`.cr-markdown` / `[data-role=assistant]`；
- contenteditable 用 CDP `Input.insertText`（受信任输入，React/ProseMirror 能感知）；
- 发送键 enable 轮询（最多 3.6s），仍不可点退 Enter；
- `busy_selector` 存在时以它为准（不再把“发送 disabled”误当生成中）；
- 失败/释放后重置 `busy`，避免 `ready` 永远 false；
- worker 日志落 `.cdp-logs/<agent>.log`。

### 面板

- adapter 默认 `examples/adapters/workbuddy.json`，网址默认 `https://www.workbuddy.cn/app`；
- 「④ 接进白板」在端口未监听时**自动先启动浏览器**（白板重启后只需点一次）；
- 浏览器/worker 尝试 `CREATE_BREAKAWAY_FROM_JOB` 脱离 board 进程树；受 DSH 后台 Job 限制可能失败，
  失败时 board 重启仍会带走它们，靠 ④ 自动重启兜底。

### 验证（两次真实网页无人值守）

```
run 08d2cc7a：answering → reviewing → merging → objecting → completed
归档 20261206_160812-08d2cc7a.md
run 42a91e8f：同上，completes；归档 20261206_162143-42a91e8f.md
```

WorkBuddy 全程自己完成作答/评审/异议；对合并稿返回 `agree=false`（记录在案，不影响归档）。


## 2026-12-06 凌晨 — v0.8.0 CDP Worker 适配器（执行层接进原控制器）

**定调**：不弃用原控制器，也不让某个主席 Agent 接管全局；把「宿主拥有的 GUI 页面」做成一种新的
Worker 适配器，接到原控制器下面——**主席管语义决策，程序管流程纪律，CDP 只管执行**。

### 新增

- `examples/cdp_client.py`：纯标准库的极简 CDP 客户端（RFC6455 WebSocket 握手/分片/ping-pong +
  `Runtime.evaluate` + `/json/list` 发现）。不依赖第三方包，只连本机 127.0.0.1。
- `examples/cdp_worker.py`：CDP Worker 适配器。循环 `claim → ack → 注入 prompt → 等生成完成 →
  提取回答 → submit`；执行期续租；失败/超时 `release` 回池。
- `tests/fake_chat.html`：假页面（消息区 / textarea / 发送↔停止按钮 / 模拟流式），用于无厂商依赖的联调。
- `tests/cdp_e2e.py`：端到端集成脚本（起测试板 + 两个 headless Chrome + 两个 cdp_worker，
  断言两个 CDP Agent 全程无人值守跑完四阶段）。

### 完成判定（按用户定调实现）

1. 先数助手消息条数（O(1)）：比注入前 +1 才说明有新回复；
2. 再看按钮 busy 语义（“停止生成” / 发送 disabled）；
3. `count+1` 且 idle → 取文本；取完再等一拍确认哈希稳定（防尾字/后处理）；
4. 注入后 8s 无新消息且 idle → 视为未发出，`release` 回池；整体超时 → `blocked`。

### 状态细分（不再让心跳冒充可工作）

- 适配器通过 `POST /workers/{id}/state` 上报 `process / cdp / page / phase / busy / ready`；
- board 的 `/workers` 暴露 `adapter_state`，派活时 `ready=False` 视为不可用；
- **监督器不受 busy 影响**：`_worker_available(..., for_dispatch=False)` 让执行期的 worker
  不被误判成掉线回收——这是联调时抓到的真 bug（第一版把 busy 当 offline，任务被反复 release）。

### 验证

- `V080_ADAPTER_STATE_GATE`：ready=false 不参与集结，busy 不等于 offline（全套 `ALL TESTS PASSED`）；
- 手工里程碑（两个 CDP Agent、零人工干预）：

```
02:10:32 answering (cdp1,cdp2) → reviewing → merging (补轮) → reviewing → merging → objecting → completed
FINAL: completed | output: 20261206_021032-3844ac6e.md
scores: A/B/C/D 8.3333 | supplement: True | objections: cdp1 True, cdp2 True
```

### 边界

- 只覆盖能稳定连接 Chromium/Electron 调试端口的那部分客户端；非 Chromium 继续人工或其他适配器；
- 每家页面要一个 DOM adapter（选择器/按钮语义），DOM 改版即断，需降级到人工；
- 调试端口只绑 127.0.0.1；per-agent 独立 `--user-data-dir`；launcher 负责启动与看门狗保活。


## 2026-12-05 深夜 — v0.7.0 会话驻留 Worker（宿主维持长轮询）

**定调**：不再继续优化「唤醒」；**长轮询必须由宿主程序维持**，不能指望 Agent 回答完一次后自己持续运行。

### 新增 `examples/resident_worker.py`

- 宿主进程负责：register / heartbeat / **长轮询 claim（`--wait-sec` ≤60）** / 执行期 **renew** / submit / release；
- Agent 只是**执行器**：每个任务被调用一次，输出 JSON 由宿主提交（`--executor-cmd` 模板、`--executor-mock`；
  后续可加 HTTP/MCP adapter）；
- **会话驻留**：`--session-dir/session.jsonl` 追加任务与输出，构造 prompt 时自动带上最近 6 轮摘要，
  执行器可据此延续同一会话；
- `--run-id` 可只服务指定 run；执行失败/输出非法 → `release` 回池并记日志；
- 执行期间按 `--renew-sec` 续租：Agent「想得久」不会被判超时回收；
- 执行器契约：命令模板占位符 `{prompt_file} {task_file} {output_file} {agent_id} {stage}`，
  或 `--executor-stdout` 直接读 stdout JSON；同时注入 `MAB_*` 环境变量。

### 边界（写清楚，避免误解）

- 本组件解决的是「**宿主持续运行 + 长轮询 + 续租**」，不是「Agent 自主唤醒」；
- 对话型 agent 仍然只在被调用时产出——这正是它的运行方式，不需要它自己保活；
- 真实 LLM 执行器需要提供 CLI/API 入口；当前机器 PATH 上没有 `dsh` 命令，需按 `--executor-cmd` 接线。

### 验证

`python tests\test_multi_agent.py` 全过，新增：

```
V070_RESIDENT_ANSWER_WITH_RENEW: YES (attempts=1, 5s executor > 3s exec timeout)
V070_RESIDENT_REVIEW: YES
V070_RESIDENT_FULL_RUN: YES -> 20261205_213328-169cf340.md
```

（5 秒执行器 > 3 秒 exec timeout，靠宿主续租仍 `attempts=1`；整场 run 由驻留 Worker 自动走完并归档。）


## 2026-12-05 深夜 — v0.6.1 按上一轮评审修「真 bug」

上一轮 run `63b66b44`（评审 v0.6.0）确认的缺陷，逐条修复：

### P0

1. **控制面把「假在线」带回来**：board 现在每 `BRIDGE_PROBE_SEC`（默认 5s）探测有 `bridge_url` 的 worker 的
   `/health`，把 `paused/offline` 投影进 `bridge_ready`；`_worker_available` 会把 `bridge_ready=False` 视为不可用。
   探测失败保持上次值（避免网络抖动把整池标红），`/workers` 暴露 `bridge_ready/bridge_checked_at/bridge_version`。
2. **重启后首笔领取必被 release**：`agent_worker.py` 启动时用磁盘上的 `reclaim_seq/force_heartbeat_seq` 初始化
   `_seen_reclaim/_seen_force_heartbeat`，只响应启动后的变化；状态文件不存在时按 0 处理。
3. **共享状态文件读改写竞争**：拆成两个文件——bridge 独占控制字段（`--state`），worker 只写运行字段
   （默认 `<state>.runtime.json`），`control_bridge /status` 同时读两个文件回显；worker 不再覆盖控制指令。

### P1

4. **回执签名必填**：无 `sig` 直接 502（`ALLOW_UNSIGNED_RECEIPTS=1` 可临时放行并记 `worker_command_unsigned`）；
   增加 `applied_at` 新鲜度检查（`RECEIPT_MAX_AGE_SEC`，默认 300s）防重放。
5. **指令幂等**：`cmd_id` 缓存 `COMMAND_CACHE_TTL_SEC`（默认 600s），重复下发回放首次响应、不重复执行。
6. **审计补全**：400（白名单）/404（未注册）/409（无 bridge、非 loopback）也写 `_COMMAND_AUDIT`。
7. **human_in_loop 兜底**：任务 orphan 后超过 `HUMAN_WAIT_TIMEOUT_SEC`（默认 300s）仍无人领 → run 自动 `paused`
   并发 level-3 通知，不再无限等待。
8. **`task_lease_sec` 标 deprecated**：实际计时早已由 `ACK_TIMEOUT_SEC` + `EXEC_TIMEOUT_*` 决定；页面移除该输入框，
   API 保留字段仅为兼容并在 schema 注释里标注。

### P2

9. **`/health` 增加 `build`**：源码 md5 前 12 位，用来判断「跑着的服务是不是磁盘这份代码」。
10. **前端 422 提示**：`detail` 是数组时 `JSON.stringify`，不再弹 `[object Object]`。

### 测试过程中额外发现并修掉的 bug

- `worker_command` 的 404/409 分支在持有 `_LOCK` 时调用 `_record_command`，而 `_record_command` 又会取同一把
  `threading.Lock` → **死锁**（表现为 `/workers/{id}/command` 请求 5s 超时）。已把 `_LOCK` 改为 `RLock` 并注释原因。

### 验证

`python tests\test_multi_agent.py` 全过，新增：

```
V061_BUILD_HASH: <12 位>
V061_SIGNATURE_REQUIRED: YES
V061_CMD_IDEMPOTENT: YES (reclaim_seq=1)
V061_BRIDGE_READY_PROJECTION: YES
```

### 仍未做

- 落库持久化（`_RUNS/_WORKERS/_NOTIFICATIONS/_COMMAND_AUDIT` 仍内存态）
- SSE 单 poller + `asyncio.Queue` 广播（当前每客户端一线程）
- board 写端点统一鉴权（`X-Board-Token`）、质量闸门语义化、confidence 与补轮解耦


## 2026-12-05 晚 — v0.6.0 P2：worker 控制面（bridge 指令 / 回执签名 / 审计）

对应终稿第七节「P2 控制面」：只对常驻脚本型 worker 生效，对话型 agent 仍不可控。

### board 侧

- `POST /workers/{agent_id}/command` `{cmd, cmd_id?, params?}`：
  - 指令白名单：`pause_claiming / resume_claiming / force_heartbeat / offline / reclaim / status`；
  - **只允许 loopback bridge_url**（127.0.0.1 / localhost / ::1），非 loopback 409；
  - 共享令牌 `BRIDGE_TOKEN`（默认 `local-bridge-token`），请求头 `X-Bridge-Token`；
  - 回执校验：若 bridge 返回 `sig`，board 用 `HMAC-SHA256(token, f"{agent_id}|{cmd_id}|{cmd}|{applied_at}")` 校验，不符 502；
  - 无 `bridge_url`（human_in_loop）→ 409「不可控」；未知指令 400；bridge 拒绝/不可达 → 502。
- `GET /workers/{agent_id}/commands`：该 worker 的指令审计（时间/指令/cmd_id/ok/回执）。
- `GET /workers/{agent_id}/bridge`：探测 bridge `/health`。
- `WorkerInfo.last_receipt` 暴露在 `GET /workers`；全局事件 `worker_command` 留痕。

### worker 侧

- 新增 `examples/control_bridge.py`（纯标准库）：`GET /health`、`GET /status`、`POST /cmd`；
  状态落盘到 `--state` 文件（paused/offline/reclaim_seq/force_heartbeat_seq/current_task/lease_id/last_error），
  回执带 HMAC 签名。
- `agent_worker.py` 新增 `--bridge-state`（或 `BRIDGE_STATE` 环境变量）：
  - 每次领取前读状态：`offline` 停止领取、`paused` 跳过领取、`force_heartbeat_seq` 变化立即心跳；
  - 领到任务后若 `reclaim_seq` 变化，立即 `POST /tasks/release` 还书；
  - 领题/交卷/失败时把 `current_task/lease_id/last_error` 写回状态文件，供 bridge `/status` 暴露。

### 前端

- `/runs/{id}/view` 的「Agent 池」卡片：对有 `bridge_url` 的 worker 显示
  `pause_claiming / resume_claiming / force_heartbeat / offline / reclaim` 按钮（点击即下发并刷新），
  同时显示 bridge 地址与最近回执状态。

### 验证

`python tests\test_multi_agent.py` 全过，新增：

```
V060_CONTROL_PLANE: YES (pause applied, receipt signed, audit, non-loopback rejected)
```

### 仍未做

- 落库持久化（`_RUNS`/审计仍内存态，重启丢）
- bridge 指令的幂等回放（同一 `cmd_id` 重复下发目前会重复执行，幂等由 bridge 侧状态天然吸收）


## 2026-12-05 晚 — v0.5.0 P1：SSE 实时推送 + 富前端（事件流/租约倒计时/Agent 池）

对应上一轮终稿第七节「P1 可观测」：SSE 只推事件与快照，不另造状态协议。

### 服务端

- `GET /runs/{run_id}/stream`（`text/event-stream`）：
  - `event: snapshot` —— 序列化后的 run 快照，仅在内容变化时推送（md5 去重），空闲每 15s 发 `: keep-alive`；
  - `event: events` —— 新增的 append-only 事件（claim/submit/stall/blocked/阶段切换…）；
  - `event: gone` —— run 不存在/已清空。
- `GET /notifications/stream`：未读通知变化时推 `event: notifications`（网页红点/声音的数据源）。
- 端口保活：`Cache-Control: no-cache` + `X-Accel-Buffering: no`；同步生成器由 FastAPI 线程池驱动，不阻塞事件循环。

### 前端（`/runs/{id}/view`）

- 用 `EventSource('/runs/{id}/stream')` 替换 1s 轮询；**SSE 断开自动回退到 1.5s 轮询**（页面顶部事件流会出现 `sse_disconnected -> 回退轮询`）。
- 新增「实时事件流（SSE）」卡片：滚动展示最近 80 条事件（时间 + kind + agent + task），`task_blocked/budget_notified/run_paused` 触发提示音。
- 新增「Agent 池」卡片：🟢/🔴 ready、常驻/需人工模式、能力、心跳、失败次数、隔离状态（每 5s 刷新）。
- 任务列表的租约改为**每秒倒计时**（`租约剩余=<span data-exp>`），不再只显示固定时间。
- 保留原有「本轮轮到」「当前卡点」「预算 + 强制终止」等显示。

### 验证

`python tests\test_multi_agent.py` 全过，新增：

```
V050_SSE_SNAPSHOT: YES
V050_SSE_NOTIFICATIONS: YES
```

冒烟：页面含「实时事件流」「Agent 池」「EventSource」；`/runs/nope/stream` 返回 `text/event-stream` 且首个事件为 `gone`。

### 仍未做

- P2 worker 控制面（bridge_url + pause/resume/force_heartbeat/offline/reclaim + 回执签名）
- 落库持久化（`_RUNS` 仍内存态）


## 2026-12-05 晚 — v0.4.4 质量闸门 / 预算与 kill switch / 通知梯度 / rank 语义

对应上一轮终稿第六节「自主化后的新风险」与第八节「rank 字段语义」；预算按用户要求先给宽松默认。

### 1. 答案质量闸门（防「假在线」升级成「假答案」）

`submit`（answering）现在会拦：
- **过短**：`len(content) < MIN_ANSWER_CHARS`（默认 10，可调）→ 422；
- **重复**：与同 run 已提交答案归一化后完全相同 → 422。

被拒会记 `answer_rejected` 事件并累加 `quality_rejects`；同一任务累计 `QUALITY_REJECT_LIMIT`（默认 2）次后自动进入
stall 流程（重试 → 阻塞 → 告警/暂停），不再让空答/复读刷满 quorum。

### 2. run 级预算 + kill switch（默认宽松）

- 预算：`max_wall_sec`（默认 `RUN_MAX_WALL_SEC=7200` 秒 = 2 小时）与 `max_tokens`（默认 `RUN_MAX_TOKENS=2000000`）；
  创建 run 可覆盖；客户端可在 submit payload 里带 `tokens` 上报消耗（不带按 0 计）。
- 超预算：监督器自动 `paused`，写 `paused_reason=预算超限…`，发一条 `kind=budget` 的 level-3 通知。
- kill switch：`POST /runs/{id}/kill` 立即终止（未完成任务标 `dropped`，状态 `failed`，`error=killed: ...`，相关通知自动消解）；
  页面在预算卡片上提供「强制终止 run」按钮。

### 3. 通知 cool-down 梯度

- 新增 `level`：1=等待重试、2=阻塞、3=需人工/预算；
- 同任务同等级在 `NOTIFY_COOLDOWN_SEC`（默认 120s）内不重复打扰；**等级升高立即再报**（重试→阻塞→人工）；
- 与既有去重、任务完成自动 ack 叠加，避免通知风暴。

### 4. rank 语义

- `reviewing` 提交时 `rank` 改为**可选**：不传则记 0 并记 `rank_missing` 事件（单份答案评审无法横向排序，不伪造名次）；
- `README` 注明：要么留空，要么等全量匿名答案可见时统一排序。

### 验证

`python tests\test_multi_agent.py` 全过，新增：

```
V044_QUALITY_GATE: YES (short/duplicate rejected)
V044_RANK_OPTIONAL: YES (rank=0 recorded)
V044_BUDGET_PAUSE: YES -> 预算超限：wall-clock 1s > 1s
V044_KILL_SWITCH: YES
```

### 仍未做

- SSE / 富前端（事件流实时推送）
- P2 worker 控制面（bridge_url + pause/resume/offline/reclaim + 回执签名）
- 落库持久化（`_RUNS` 仍内存态）


## 2026-12-05 晚 — v0.4.3 按上一轮终稿建议补的四处（盲评隔离 / 置信度 / 准入 / 通知卫生）

**依据**：上一轮白板终稿（run `885f7373`，归档 `inbox/20261205_183024-885f7373.md`）第四节「自愈阶梯与两处现成缺陷」、
第五节「卡点可见性」、第六节「自主化后的新风险」；以及 workbuddy 的 6 条异议（分档告警、服务端裁剪、confidence 约束、通知去重）。

### 1. 作答阶段答案正文服务端隐藏（盲评独立性）

旧行为：`GET /runs/{id}` 在 answering 阶段把已提交答案的 `content` 全文发给任何人（`agent_id` 只是匿名），
后答者会被锚定或刻意回避，背对背独立首答不成立。
新行为：answering / waiting_quorum 阶段 `answers[].content = null`、`hidden = true`，只返回 `content_len`；
进入 reviewing 后自动解密全文（评审仍只拿到单份目标答案，作者继续隐藏）。页面文案同步改为「作答阶段正文对所有人隐藏」。

### 2. merger 的 confidence 服务端上限

此前 merger 可自报 0.99（无统计支撑）。现在 `submit` 在 merging 阶段计算上限：

```
cap = 0.95 - 0.05 × len(unresolved) - (评审密度 <2 份/答案 ? 0.10 : 0)
```

超出即**夹到上限**并记 `confidence_clamped` 事件（不 422，避免打断正常流程）；
测试验证 0.99 + 1 条 unresolved + 单评审 → 0.80。

### 3. `create_run` 分级准入 `require_unattended`

- 新增参数 `require_unattended: bool = false`；
- 为 true 时，quorum 选中的人里若有 `human_in_loop`，直接判 `failed` 并点名（错误信息含 `human_in_loop`），
  不再「开跑后再喊人」；默认 false 时只记录，不拦（实验 run 仍可创建）。
- `/runs/{id}` 与 `/runs` 返回 `require_unattended`。

### 4. 通知卫生：去重 + 任务完成自动消解

- 同一 `task_id` + 同一 `reason` 只保留一条未读（状态升级 reason 变化时才再报）；
- 任务提交成功后自动把该任务的通知标为已读（`auto_acked=true`），避免「任务早就完成了红点还挂着」；
- 通知记录新增 `auto_acked / acked_reason` 字段。

### 验证

`python tests\test_multi_agent.py` 全过，新增：

```
V043_ANSWERING_CONTENT_HIDDEN: YES (len=8)
V043_REVIEW_CONTENT_VISIBLE: YES
V043_CONFIDENCE_CAPPED: 0.99 -> 0.80
V043_UNATTENDED_GATE: YES -> require_unattended=true，但以下成员是 human_in_loop：['hu1']
V043_NOTIFICATION_AUTO_ACKED: YES
```

### 仍未做（下一轮）

- 答案质量闸门（最短长度 / 重复度 / rubric 自检 / 空答转人工）
- run 级 token 预算、wall-clock 上限、kill switch
- 通知按 task 的「状态升级梯度」（当前是去重 + 同原因合并，还没有 cool-down 升级）
- `rank` 字段语义（单份答案评审无法横向排序）


## 2026-12-05 晚 — v0.4.2 修 Explorer 关联弹窗 + 页面显示「本轮轮到谁」

### 1. Explorer「该文件没有与之关联的应用」弹窗

**排查**：该弹窗是 Windows 在 `ShellExecute` 打开**未关联扩展名**时弹的。本机实测：
`.md` 的 Markdown progid 已指向 Obsidian（正常）、`http/https` 有 Chrome/Edge（正常），但
**`.log` 与 `.json` 完全没有关联**——而白板/桥接每次运行都会产出 `.log`/`.json`，任何一次打开都会弹。

**修复**：
- 新增 `tools/fix_file_associations.ps1`：在 HKCU 注册 `.md→Obsidian`、`.log→记事本`、`.json→VS Code`（只写当前用户，不动 UserChoice，不需要管理员）。
- 新增 `tools/audit_shell_open.ps1`：列出仍无关联的扩展名，并扫描项目内是否还有 `os.startfile / webbrowser.open / Start-Process <url|file>` 调用。
- 已在本机执行并验证：`.log` 双击/`Start-Process` 现在会正常拉起记事本，不再弹窗。
- 纪律写入 `README_MULTI_AGENT.md`：agent 不要用 shell 打开 URL/文件，路径当文本给用户。

### 2. 页面显示「当前轮到哪个 agent」

- 新增 `_current_turn(run)`，`GET /runs/{id}` 与 `GET /runs` 返回：
  `{stage, waiting_on[], label:"answering（workbuddy_main）", tasks[]}`；
- `/runs/{id}/view`：阶段徽标直接显示 `label`（括号内是当前 agent），页面顶部新增「本轮轮到：<agent>」大字块；
- 任务列表每行增加 `轮到=<agent>` 与 `租约至=<本地时间>`，一眼能看出卡在谁身上。

### 验证

`python tests\test_multi_agent.py` 全过（新增 `current_turn` 断言）；8767 冒烟页面 200，含「本轮轮到」块与 `current_turn` 字段。


## 2026-12-05 傍晚 — v0.4.0 任务生命周期 + 监督器 + 阻塞告警（解决 Worker「假在线」）

**背景**：注册/心跳只能证明“连接在”，不能证明“此时能接题”。旧状态机只有 `pending/leased/completed`，claim 之后没有任何“是否真的开始干”的信号，于是出现两种坏情况：① 常驻桥 claim 后等人工答案，租约到期反复重领（attempts 涨到 4–9，占住宿主位）；② 对话型 Agent 被派活后没人叫醒，任务静默挂死，整场 run 永远不归档。

### 任务生命周期（breaking：状态枚举变化）

`pending（待领取）→ awaiting_ack（已领取，等 ACK）→ running（执行中）→ completed（已提交）`，另有 `blocked`（重试耗尽/需人工接管）与 `dropped`（降级剔除）。

- `POST /tasks/claim` 现在把任务置为 `awaiting_ack`，返回 `status/ack_deadline/ack_timeout_sec/exec_timeout_sec/attempts`；默认 30s 内不 ACK 即视为假在线。
- 新增 `POST /tasks/ack`：ACK 后置 `running`，进入按阶段分档的执行超时（答题 900s / 评审 600s / 合并 600s / 异议 300s，可用环境变量覆盖）。
- `POST /tasks/submit` 在 `awaiting_ack` 阶段直接交卷按“隐式 ACK”处理（快 Worker 不受状态机影响）。

### 监督器（每秒随 reaper 跑）

- ACK 超时、执行超时、掉线、被隔离，统一进 `_handle_stall`：记录失败 → 重试（默认最多 2 次，共 3 次领取机会）→ 仍无响应标 `blocked`。
- **必到成员**（`required_agents` 或 merger）阻塞 → run 置 `paused`，记录 `paused_reason/paused_stage`；`POST /runs/{id}/resume` 人工恢复（重置 blocked 任务与相关成员隔离）。
- **非必到成员**阻塞 → 若剩余可用人数 ≥ `min_participants` 则 `dropped` 降级继续，否则同样暂停。
- 连续失败达到阈值（默认 = 重试次数+1 = 3）的 Worker 进入隔离（`QUARANTINE_SEC` 默认 300s），claim 返回 `reason=quarantined`，不再派活，恢复后自动可用。

### 执行形态（常驻 vs 需人工接管）

- `POST /workers/register` 新增 `execution_mode`（`resident_bridge` | `human_in_loop`）与 `bridge_url`；新增 `POST /workers/{agent_id}/mode` 供人工改标注。
- `human_in_loop` 的 Agent：**不重试、不隔离**，首个 ACK/执行超时即标 `blocked`（`blocked_reason=needs_human`）并通知“需人工接管”；其任务若 30s 没人领（`ORPHAN_AFTER_SEC`）也会立刻发一条 `needs_human` 通知，而不是干等。
- `GET /workers` 返回 `execution_mode/bridge_url/unattended/ready/fail_streak/quarantined_until`。

### 告警（桌面通知 + 网页红点 + 声音）

- 新增 `GET /notifications`（可 `since=/unacked_only=`）与 `POST /notifications/{id}/ack`，记录 `agent_id/stage/retries/reason/needs_human/action/message`。
- 阻塞时服务端播放系统提示音并尝试 Windows Toast（PowerShell WinRT，`DESKTOP_NOTIFY=0` 可关）；`/` 与 `/runs/{id}/view` 显示红点/红色横幅、明确写出“哪个 Agent、卡在哪一步、重试几次”，并用 WebAudio 蜂鸣；run 详情页提供「恢复 run」按钮。

### 长轮询

- `POST /tasks/claim` 支持 `wait_sec`（≤60）：常驻桥可用长轮询替代 1s 短轮询，减少空转请求。

### 客户端适配

- `agent_worker.py`：claim 后立即 `POST /tasks/ack`。
- `examples/doubao_worker_bridge.py`：claim 后立即 ACK；超时 release 逻辑保留。
- 旧客户端不 ACK 也能靠“提交即隐式 ACK”工作，但一旦卡住会在 30s 后被判假在线并重试/阻塞——这是有意为之。

### 验证

`tests/test_multi_agent.py` 全过（新增 `V04_ACK_LIFECYCLE` / `V04_BLOCKED_AND_PAUSED` / `V04_NOTIFICATION` / `V04_QUARANTINE` / `V04_RESUME` / `V04_HUMAN_TAKEOVER` / `V04_LONG_POLL`）。测试通过环境变量把 ACK 超时压到 1.5s、执行超时压到 3s，临时 inbox 仍只落 `.test_tmp/`。版本 0.3.0 → 0.4.0。

### 剩余

- SSE（直接推 events + notifications）；富前端（租约倒计时/事件流/颜色分级）；
- 落库持久化（`_RUNS` 仍内存态）、token 预算、可选主持人；
- P2 worker 控制面（bridge_url 之上做 pause/resume/force_heartbeat/offline/reclaim + 回执签名）。


## 2026-12-05 夜 — 桥接存活与人在环阈值修复（豆包）

**事故**：run 885f7373 卡在 doubao 盲评且"无提醒"。根因三层：
1. **桥接进程启动即退**：`Start-Process -ArgumentList` 数组元素不自动加引号，workdir 含空格被 argparse 拆词报 unrecognized arguments → 进程不在 → 无人领题/释放/写提醒/恢复。改用带引号单串参数后持久运行。
2. **release-after=45s 对人在环过短**：正常人工回合(>45s)被误判阻塞 needs_human。改默认 `--release-after 0`＝等满执行租约、期间每 120s 自动 `/tasks/renew` 续期；仅真超时才 release+暂停+提醒。
3. **提醒可达性缺口**：提醒仅落 REMINDERS.md + board 网页红点/toast，不主动推对话；会话轮驱动下无法自推。真正无人值守需 resident worker（见 run 885f7373 答案）。

**验证**：桥接 pid 持久、claim+ack+submit 盲评成功、run 推进 merging。

## 2026-12-05 晚 — 桥接适配 board v0.4.0（豆包）

**背景**：board 被升级至 v0.4.0（提交 073dbb1：任务生命周期 ACK/监督器+阻塞告警+需人工接管，治假在线）。claim 后须 ACK 才进 running；注册须标执行形态。旧桥接不适配导致掉线。

**桥接适配**（examples 与运行中同步）：
- 注册带 `execution_mode`（默认 `human_in_loop`，可选 `resident_bridge`）。
- claim 后立即 `POST /tasks/ack`，用 ACK 返回的 `lease_expires_at`（执行计时）作为等待截止；ACK 失败回退 claim 租约。
- 保留防空转改进（release-after/暂停领取/REMINDERS 人工唤醒）。

**验证**：重启桥接，doubao 注册 online、mode=human_in_loop，轮询待题。

## 2026-12-05 傍晚 — 桥接防空转唤醒改进（豆包）

**背景**：人在环桥接领任务后若会话未及时作答，租约到期→自动重领→再唤醒，形成空转循环（run ac509c7c 曾循环 7 次唤醒）。

**改进**（`examples/doubao_worker_bridge.py` 与运行中桥接同步）：
- 新增 `--release-after`（默认 45s）：领任务后 N 秒无答案即调 `POST /tasks/release` 主动回池，不再干等租约到期。
- release 后**暂停领取**（心跳保持、不注销、不离会），写 `REMINDERS.md` 提醒**人工唤醒**；写入 `answers/<task_id>.json` 或 touch `RESUME` 后自动恢复领取并提交。
- 已 release 待人工的任务进入 `human_wait`，仅当答案文件出现才恢复，杜绝"释放→立即重领"空转。

**验证**：重启桥接加载新逻辑；后续无答案场景应表现为单次 release+提醒，而非循环唤醒。

## 2026-12-05 下午 — P0 数据与可放弃 + P3 静态注册表/一键拉起（豆包）

**背景**：交叉评审 run `3f3da6c9` 终稿指出补齐应按依赖排序：先数据层与可放弃（P0），再可观测（P1），再控制面（P2），再拉起（P3）。本次落地 P0 与 P3。

### P0（已实现）
1. `POST /tasks/release`：owner 主动还书，已领任务立即回池并重置 orphan 计时；非 owner/租约不符 409。治"任务被空占只能等租约到期"。
2. submit 幂等键 `idempotency_key`：同 key 重复提交回放首次响应（回放在 status 校验之前，故任务完成后重试仍安全），不重复落库。治"网络抖动重复提交/被迫重领"。
3. 序列化补字段：`/runs/{id}` tasks 增 `lease_id/lease_expires_at/pending_since`，answers 增 `content_len`。租约倒计时 UI 的数据基础（原本有数据没暴露）。
4. append-only `events[]` + `GET /runs/{id}/events` + `GET /events`：claim/submit/release/renew/orphan/lease_released/阶段切换/quorum/归档/worker 注册掉线 全记只增不改流水。SSE/遥测/审计的共同数据源。

### P3（已实现）
- `workers_registry.json` 静态注册表（agent_id/role/capabilities/launch_cmd/cwd/health_probe/pid）。
- `GET /workers/registry`（running/pid/health 体检）、`POST /workers/launch`（幂等 spawn）、`POST /workers/stop`（terminate→kill 兜底）。
- 把"挨个手动连"变成"一键拉起"；仅常驻脚本型 worker 可控，对话型 agent 仍 pull（形态边界，非漏洞）。

### 修复
- 幂等回放最初放在 status 校验之后，导致任务完成后重试先被 409；已提前到 status 校验之前（回归用例 P0_IDEMPOTENT_SUBMIT 覆盖）。

### 验证
`tests/test_multi_agent.py` 全过，新增 P0_RELEASE_AND_RECLAIM / P0_IDEMPOTENT_SUBMIT / P0_LEASE_SERIALIZED / P0_EVENTS_APPEND_ONLY / P3_REGISTRY_LAUNCH_STOP。版本 0.2.0 → 0.3.0。

### 剩余
P1 SSE+富前端；P2 控制面（鉴权+回执审计）；落库/预算/主持人。

## 2026-12-05 上午 — 豆包独立完善（抽出后首次增强）

**背景**：Antigravity 在「修复多Agent系统缺陷」会话进度 4/7 时 token 耗尽。豆包将多 Agent 系统抽出为独立项目，先置于 `D:\Agents\Workspace\MultiAgentBoard`，后应用户要求移至桌面 `C:\Users\Windows\Desktop\MultiAgentBoard`，并独立完成下述四项需求与工程配套。原始基线代码仍在 `D:\Agents\Workspace\Antigravity`，可与本仓库 diff 对照。

### 新增功能（四项，参数经用户确认）

1. **条件补轮（初版，最多 1 轮）**：merging 后若 Top2 **绝对分差 < 0.5 分**（`SUPPLEMENT_GAP_THRESHOLD`）或 **confidence < 0.80**（`SUPPLEMENT_CONF_THRESHOLD`），复用原答题 agent 围绕 `unresolved` 补答→盲评→重新合并，再进异议归档。补轮答案编号接续原字母、原编号稳定；补轮题目 payload 自动追加 unresolved。
2. **被动 Worker 孤儿化**：pending 优先任务超过 `ORPHAN_AFTER_SEC`（默认 **30s**）未被领取即孤儿化，任何具备能力的在线 Worker 可接手；原掉线孤儿化保留。
3. **租约续期** `POST /tasks/renew`：`{agent_id, task_id, lease_id, extend_sec?}`，**不限次数**，默认延长一个 `task_lease_sec`；过期或非本 worker 租约拒绝（409）。
4. **run 列表** `GET /runs`：可选 `?stage=` 过滤，按创建时间倒序返回摘要（含 supplement_done）。

### 修复

- **answering eligibility 连带 bug**：原逻辑禁止「已作答 agent」再次作答，会卡死补轮（含 mock 联调）。改为补轮任务按 `supplement_answer_ids` 判定是否已补答，原作者可再答。

### 工程配套

- `tests/test_multi_agent.py`：可移植回归测试，端口/归档走环境变量；**临时产物全部落项目内 `.test_tmp/` 并自动清理，不出文件夹**。
- `start_workers.ps1`：一键启动，`-Port / -InboxDir / -Python / -WithBuiltInWorkers / -Mock`。
- `requirements.txt`：fastapi + uvicorn（其余标准库）。
- `examples/doubao_worker_bridge.py`：人在环外部 Worker 范例（含 Windows `os.replace` 归档修复与异常兜底）。
- `README_MULTI_AGENT.md` / `HANDOFF.md`：协议、运行、方案对照、剩余工作。
- **git 版本管理初始化** + `.gitignore`（忽略 `__pycache__`、`.test_tmp`、日志）。

### 验证

`python tests\test_multi_agent.py` 全过：quorum 超时、租约重分配、续期延长、过期拒绝、盲评隔离、**补轮触发与最多1轮**、**孤儿化接手**、**run 列表过滤**、mock 端到端归档。

### 本次未做（留待后续排期）

落库持久化（`_RUNS` 仍纯内存）、token 预算、可选 LLM 主持人。详见 HANDOFF。

### 生产切换提醒

原 8765 服务仍从 Antigravity 目录运行未完成讨论 run；切换步骤见 HANDOFF「生产切换注意事项」。
