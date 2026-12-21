# 接管说明（HANDOFF）

> 任何 agent 接手本项目，先读完本文件再动手。
> 历次改动见 `CHANGELOG.md`；本项目已纳入 git 版本管理，`git log` 可查提交历史。

## 来源与现状

- 原项目：Antigravity 工作区 `D:\Agents\Workspace\Antigravity`，会话「修复多Agent系统缺陷」（id `fec923fa-14b1-4d03-960c-b408829852bf`）。
- Antigravity 在进度 **4/7** 时 token 耗尽，最后一步「以 daemon 重启 board_server」被取消。7 步实施清单原文存于压缩会话数据库无法还原；但用户已提供核心设计方案（6 步状态机），下方「方案 vs 实现对照」为逐条核对代码的结果，接管者可直接据此排期。
- 本目录由豆包于 2026-12-05 抽出并补全，已通过回归测试，可独立运行。

## 已完成

- 核心三模块原样抽出：`board_server.py` / `agent_worker.py` / `multi_agent_orchestrator.py`。
- Antigravity 的 scratch 验证脚本保留在 `tests/verify_*.py`（历史参考）。
- 豆包补全（对应截图中缺失的交付物）：
  - `tests/test_multi_agent.py`：可移植回归测试（端口/归档走环境变量，默认 8766+临时目录）。
  - `start_workers.ps1`：一键启动，支持 `-Port / -InboxDir / -Python / -WithBuiltInWorkers / -Mock`。
  - `README_MULTI_AGENT.md`：架构、HTTP 协议、阶段 payload、安全机制、外部接入。
  - `requirements.txt`：fastapi + uvicorn（其余皆标准库）。
  - `examples/doubao_worker_bridge.py`：人在环外部 Worker 范例。

## 验证结果（2026-12-05，Python312）

`python tests\test_multi_agent.py` 全部通过：
- quorum 超时 → run failed，absent_agents 正确记录，无 mock 补位；
- 租约过期 → 任务重分配给 backup，过期租约提交被拒（409）；
- 盲评隐藏作者、禁止自评；
- 4 答题 + 12 评审 + 合并 + 4 异议端到端完成，成稿落入测试 inbox。

## 生产切换注意事项（重要）

- **现 8765 由本目录 `board_server.py` 运行**（2026-12-05 起，原 Antigravity 服务已停）。历史 run `445f9df5`、`3f3da6c9` 均已归档 inbox。run 状态在内存中，重启即丢（归档留存）；重启前确认无进行中 run。
- 切换步骤：等 run 完成归档 → 停原 8765 进程 → 在本目录 `.\start_workers.ps1`（默认即 8765+真实 inbox）→ 各 agent 重新注册。
- 本机默认 `python` 为 3.13（无 fastapi）；生产用 `C:\Users\Windows\AppData\Local\Programs\Python\Python312\python.exe`，或给 3.13 装 requirements。启动脚本用 `-Python` 指定。

## 方案 vs 实现对照（核心方案由用户提供：6 步状态机）

**已实现且符合方案**：并发作答；随机匿名（`Anonymizer.anonymize` 用 `random.shuffle` + A/B/C 编号，作者仅内部保留、绝不发给评审）；并发盲评禁自评；去极值聚合（`Aggregator._trimmed_mean` 每维度 ≥3 个分时去掉一最高一最低再均值）；终审合并（final_answer + unresolved + confidence）。
**超出方案的 additions**：objecting 异议阶段（方案 6 步之外，建议保留）。

**按方案缺失项的现状**：
1. **第 6 步「条件补轮」——已实现（初版）**：merging 后若 Top2 绝对分差 < `SUPPLEMENT_GAP_THRESHOLD`（默认 0.5 分）或 confidence < `SUPPLEMENT_CONF_THRESHOLD`（默认 0.80），复用原答题 agent 围绕 unresolved 补答→盲评→重新合并，**最多 1 轮**，再进异议归档。补轮答案编号接续原字母、原有编号稳定；补轮任务允许原作者再次作答。
2. **落库持久化缺失**（本次不做）：`_RUNS` 仍为纯内存 dict，重启即丢。
3. **token 预算缺失**（本次不做）：仅时间约束，无 token/成本预算。
4. **可选 LLM 主持人未实现**（本次不做，可选项）。

**注意**：去极值需每维度 ≥3 个评分才触发；2–3 个答题 agent 时退化为简单均值。要让去极值生效，建议 ≥4 个答题 agent。

## 运维改进点——前三项已实现（豆包）

1. **被动 Worker 孤儿化（已实现）**：pending 优先任务超过 `ORPHAN_AFTER_SEC`（默认 30s）未被领取即孤儿化，任何具备能力的在线 Worker 可接手；掉线孤儿化保留。
2. **租约续期（已实现）**：`POST /tasks/renew` `{agent_id, task_id, lease_id, extend_sec?}`，不限次数，默认延长一个 task_lease_sec；过期/非本 worker 租约拒绝（409）。
3. **run 列表（已实现）**：`GET /runs`（可选 `?stage=` 过滤），按创建时间倒序返回摘要。
4. `agent_worker.py --mock` 仅供协议联调，真实讨论必须配 API Key。

## P0 + P3（2026-12-05 下午，豆包）

**P0 数据与可放弃（已实现）**：
1. `POST /tasks/release`：owner 主动放弃已领任务立即回池，重置 orphan 计时；非 owner/租约不符 409。
2. submit 幂等键 `idempotency_key`：按 `(task_id, agent_id, idempotency_key)` 隔离，同一 Worker 对同一任务的重试回放首次响应（回放在 status 校验之前），不重复落库；其他任务/Worker 复用同 key 不会串回放。
3. 序列化补字段：`/runs/{id}` tasks 增 `lease_id/lease_expires_at/pending_since`（attempts/orphaned 原有），answers 增 `content_len`。
4. append-only `events[]` + `GET /runs/{id}/events` + `GET /events`（全局 worker 生命周期）；claim/submit/release/renew/orphan/lease_released/阶段切换/quorum/归档 均记事件。

**P3 静态注册表 + 一键拉起（已实现）**：`workers_registry.json`（launch_cmd/cwd/capabilities/health_probe/pid）+ `GET /workers/registry`（running/pid/health 体检）+ `POST /workers/launch`（幂等 spawn）+ `POST /workers/stop`。仅常驻脚本型 worker 可控；对话型 agent 仍 pull。

**剩余（下一轮）**：P1 SSE（只推 events）+ 富前端（租约倒计时/能力池）；P2 控制面（仅脚本型 + 鉴权 + 回执审计）；落库持久化 / token 预算 / 可选主持人。

## v0.4.3（2026-12-05 晚，DSH）：按上一轮终稿建议补四处

依据 run `885f7373` 终稿与 workbuddy 的 6 条异议，补了四处能落地的：

1. **作答期正文服务端隐藏**：answering/waiting_quorum 期 `answers[].content=null + hidden=true`，reviewing 再解密——修「后答者被锚定」。
2. **confidence 服务端上限**：`0.95 - 0.05×unresolved - (评审密度<2 ? 0.10)`，超出夹上限并记 `confidence_clamped`。
3. **`require_unattended` 分级准入**：true 时拒绝 human_in_loop 成员并点名；默认 false 只记录不拦。
4. **通知卫生**：同任务同原因去重 + 任务提交后自动 ack（`auto_acked`）。

**仍没做**：答案质量闸门、run 级 token/时间预算与 kill switch、通知 cool-down 梯度、rank 语义。这四项是下一轮候选。

## v0.4.4（2026-12-05 晚，DSH）：质量闸门 / 预算与 kill switch / 通知梯度 / rank

按 v0.4.3 的「仍未做」清单一次补齐：

1. **质量闸门**：answering 提交 `< MIN_ANSWER_CHARS`（默认 10）或与同 run 已有答案重复 → 422；累计 2 次转 stall（重试→阻塞→告警）。
2. **预算**：`max_wall_sec`（默认 7200s）、`max_tokens`（默认 2,000,000，客户端可选上报 `tokens`）；超限自动 `paused` + `kind=budget` level-3 通知。
3. **kill switch**：`POST /runs/{id}/kill`，任务标 dropped、状态 failed、通知自动消解；页面预算卡片带「强制终止 run」。
4. **通知梯度**：`level` 1/2/3 + `NOTIFY_COOLDOWN_SEC`（120s），同等级冷却、等级升高立即再报。
5. **rank 可选**：不传记 0 并记 `rank_missing`，不伪造名次。

**仍未做**：SSE/富前端、P2 worker 控制面（bridge_url 控制端点 + 回执签名）、落库持久化。

## v0.5.0（2026-12-05 晚，DSH）：P1 SSE + 富前端

1. **SSE**：`GET /runs/{id}/stream` 推 `snapshot`（md5 去重，变化才推）+ `events`（增量事件）+ `gone`；`GET /notifications/stream` 推未读通知变化；空闲 15s keep-alive。
2. **前端**：EventSource 替换 1s 轮询，断开自动回退轮询；新增「实时事件流」与「Agent 池」卡片；租约改为每秒倒计时；保留「本轮轮到 / 卡点 / 预算 + 强制终止」。
3. 验证：`V050_SSE_SNAPSHOT` / `V050_SSE_NOTIFICATIONS` 全过；页面冒烟含 EventSource 与两个新卡片。

**仍未做**：P2 worker 控制面、落库持久化。

## v0.6.0（2026-12-05 晚，DSH）：P2 worker 控制面

1. **board 侧**：`POST /workers/{id}/command`（pause/resume/force_heartbeat/offline/reclaim/status）；
   仅 loopback bridge_url；共享 `BRIDGE_TOKEN`；HMAC 回执校验；`GET /workers/{id}/commands` 审计；
   `GET /workers/{id}/bridge` 健康探测；无 bridge_url 的 worker 一律 409「不可控」。
2. **worker 侧**：新增 `examples/control_bridge.py`（纯标准库 HTTP 桥，状态落盘 + 签名回执）；
   `agent_worker.py --bridge-state` 读状态遵守 paused/offline/force_heartbeat/reclaim，并回写 current_task/lease/last_error。
3. **前端**：Agent 池卡片给有 bridge 的 worker 加 5 个控制按钮。

验证：`V060_CONTROL_PLANE` 全过（pause 生效、回执签名、审计、非 loopback 拒绝）。

**仍未做**：落库持久化；bridge 指令幂等回放（cmd_id 目前不缓存）。

## v0.6.1（2026-12-05 深夜，DSH）：按评审修「真 bug」

- **P0-1** board 每 5s 探测 bridge `/health`，把 paused/offline 投影进 `bridge_ready`（探测失败保持上次值）。
- **P0-2** worker 启动用磁盘 `reclaim_seq/force_heartbeat_seq` 做 baseline，只响应启动后的变化。
- **P0-5** 状态文件拆分：bridge 独占控制字段（`--state`），worker 写 `<state>.runtime.json`；`/status` 合并回显。
- **P1** 回执签名必填 + `applied_at` 新鲜度检查；`cmd_id` 幂等缓存；400/404/409 也写审计；
  human_in_loop 超 `HUMAN_WAIT_TIMEOUT_SEC` 自动 paused；`task_lease_sec` 标 deprecated 并从页面移除。
- **P2** `/health` 增加 `build`（源码 md5 前 12 位）；前端 422 提示不再 `[object Object]`。
- **额外**：修复 `worker_command` 在持锁分支调用 `_record_command` 的**死锁**（`_LOCK` 改 `RLock`）。

验证：`V061_BUILD_HASH / V061_SIGNATURE_REQUIRED / V061_CMD_IDEMPOTENT / V061_BRIDGE_READY_PROJECTION` 全过。

**仍未做**：持久化、SSE 广播改造、board 写端点鉴权。

## v0.7.0（2026-12-05 深夜，DSH）：会话驻留 Worker

**定调**：不再优化「唤醒」；长轮询由宿主维持，Agent 只按任务被调用。

- 新增 `examples/resident_worker.py`：宿主负责 register/heartbeat/长轮询 claim/执行期 renew/submit/release；
  执行器可插拔（`--executor-cmd` 模板 / `--executor-mock`，后续 HTTP/MCP adapter）；
- 会话驻留：`--session-dir/session.jsonl` + prompt 带最近 6 轮摘要；`--run-id` 可限定服务范围；
- 执行期间续租，Agent 想得久不会因 exec timeout 被回收；失败/非法输出 release 回池。

验证：`V070_RESIDENT_ANSWER_WITH_RENEW` / `V070_RESIDENT_REVIEW` / `V070_RESIDENT_FULL_RUN` 全过
（5s 执行器 > 3s exec timeout，attempts 仍为 1；整场 run 自动完成并归档）。

**边界**：对话型 agent 仍只在被调用时产出；真实 LLM 执行器需接 CLI/API 入口（本机 PATH 无 `dsh` 命令）。

## v0.8.0（2026-12-06 凌晨，DSH）：CDP Worker 适配器

**定调**：不弃用控制器；CDP 是执行层适配器——主席管语义决策，程序管流程纪律，CDP 只管执行。

- `examples/cdp_client.py`：标准库 WS + CDP（握手/分片/evaluate//json/list），只连 loopback；
- `examples/cdp_worker.py`：claim→ack→注入→等完成→提取→submit；执行期续租；失败 release；
- 完成判定按用户定调：先数助手消息（O(1)）→ 再看按钮 busy → `count+1 且 idle` 才取；
  取后等一拍确认哈希稳定；8s 无新消息判未发出；整体超时 blocked；
- 状态细分 `process/cdp/page/phase/busy/ready`，`POST /workers/{id}/state` 上报，`/workers` 暴露，
  派活看 `ready`；**监督器用 for_dispatch=False，busy 不再被误判成 offline**（联调抓到的真 bug）；
- 测试：`V080_ADAPTER_STATE_GATE`；`tests/cdp_e2e.py` + `tests/fake_chat.html` 做浏览器级 E2E。

里程碑：两个 CDP Agent、零人工干预，走完 answering→reviewing→merging（含补轮）→objecting→completed 并归档
（`20261206_021032-3844ac6e.md`）。

**边界**：只覆盖能连 Chromium/Electron 调试端口的客户端；每家要 DOM adapter；调试端口只绑 loopback；
launcher 负责启动与看门狗；非 Chromium 继续人工或别的适配器。

## v0.9.0（2026-12-07 凌晨，DSH）：运行模式切换，两套方案隔离

- 首页「运行模式」按钮：CDP 网页模式 / 驻留 Worker 模式；CDP 面板只在 CDP 模式显示；
- worker 注册带 `scheme`，run 创建时快照模式，派活/集结只选同 scheme；跨方案必到/合并者 400；
- worker 模式下 /cdp/browser|workers/start 409，不再自动拉浏览器；模式落盘 `.board_mode`，默认 worker。
- 验证：V090_MODE_SWITCH_ISOLATION；ALL TESTS PASSED。


## v0.8.4（2026-12-07 凌晨，DSH）：重试风暴修复

- 现象：run `ce9250cc` 的答题任务 attempts=3727 仍 running；`763fcca1` 里 attempts 1600+。
- 根因：`release_task` 直接回池、不计数也不查上限；`attempts` 只在 claim 自增，上限只在 stall 路径生效，
  于是「领取→注入失败→release」可以无限循环。
- 修复：release 走 `_handle_stall(..., "released")` 计入失败；claim 守卫 `attempts > MAX_TASK_RETRIES`
  直接 blocked；默认重试 2 → 1；隔离阈值独立为 3。


## v0.8.3（2026-12-06 傍晚，DSH）：豆包接入 + 两个真实网页 Agent 零人工

- 豆包 adapter：`textarea[data-testid="chat_input_input"]`（会话页回退 `.tiptap.ProseMirror`）、
  send `button[data-testid="chat_input_send_button"]`、messages `receive_message/message_text_content`、
  `done_by=stability` + `stable_sec=4` + `require_send_idle`（豆包没有停止按钮）；
- **fresh_url**：两个厂商的会话页连续程序化发送几次后会卡死，adapter 每题先回首页/新会话再注入；
- JSON 解析失败时：answering 用正文、merging 用正文；reviewing/objecting 不降级（不伪造分数）；
- 验证：run `a8a84505`（doubao + workbuddy）零人工四阶段 completed，归档 `20261206_171426-a8a84505.md`。


## v0.8.2（2026-12-06 下午，DSH）：WorkBuddy 真实网页接入

- WorkBuddy 契约：composer `[role="textbox"][contenteditable="true"]`、send `button[aria-label="发送"]`、
  busy `button[aria-label="停止"]`、messages `.cr-markdown`；正确入口 **`https://www.workbuddy.cn/app`**；
- `examples/adapters/workbuddy.json` 已提交；cdp_worker 支持 `--url` 自动导航、输入框/消息兜底选择器、
  `Input.insertText` 注入、发送键 enable 轮询、busy_selector 优先、失败重置 busy、日志落盘；
- 面板默认 adapter/网址；④ 在端口未监听时自动启动浏览器；
- 浏览器/worker 尝试 `CREATE_BREAKAWAY_FROM_JOB`；DSH Job 禁止时仍会被 board 重启带走，靠 ④ 兜底。

验证：run `08d2cc7a`、`42a91e8f` 两次真实网页无人值守走完四阶段并归档
（`20261206_160812-08d2cc7a.md`、`20261206_162143-42a91e8f.md`）。









## v0.4.0（2026-12-05 傍晚，DSH）：治“假在线”

**问题**：注册/心跳只证明“连接在”，不证明“能接题”。claim 之后没有“是否真的开始干”的信号，导致两种静默挂死：常驻桥 claim 后等人工答案、租约到期反复重领（attempts 涨到 4–9）；对话型 Agent 被派活后没人叫醒，任务永远 pending，run 不归档。

**做法（已实现，跑过回归）**：
1. 状态机 `pending → awaiting_ack → running → completed`（另有 `blocked`/`dropped`）；`/tasks/claim` 只到 `awaiting_ack`，新增 `/tasks/ack` 才进 `running` 并开始按阶段计时。
2. 监督器每秒扫：ACK 超时（默认 30s）、执行超时（答题 900 / 评审 600 / 合并 600 / 异议 300，可配）、掉线、隔离 → 统一 `_handle_stall`：重试 ≤2 次 → `blocked`。
3. 策略：必到成员（`required_agents` 或 merger）阻塞 → run `paused` + `/runs/{id}/resume`；非必到成员阻塞 → 剩余人数 ≥ `min_participants` 则 `dropped` 降级继续，否则暂停。
4. 隔离：连续失败达阈值（默认 3）→ `QUARANTINE_SEC`（300s）内不派活，claim 返回 `reason=quarantined`。
5. 告警：`/notifications`（红点/声音/桌面 Toast 同源）+ 页面红色横幅 + 明确写“哪个 Agent、卡哪步、重试几次”。
6. 执行形态：`execution_mode=resident_bridge|human_in_loop`。**human_in_loop 不重试、不隔离**，首个超时即标 `blocked(needs_human)` 并通知“需人工接管”；其任务 30s 没人领也立刻通知，而不是干等。
7. 长轮询：`/tasks/claim` 支持 `wait_sec`，常驻桥不必 1s 短轮询。

**这一层能解决什么、不能解决什么**：能把卡点从“静默挂死”变成“可定位（谁/哪步/几次）、可恢复（resume/降级/隔离）”；但**不能把对话型 Agent 变成可无人值守的 Worker**——它没有入站通道，后台唤醒不保证响应。真正无人值守仍需给它一个常驻桥：长轮询任务 + 调用该 Agent 已有的 MCP / CLI / 工具入口；没有这种入口的，只能标 `human_in_loop`，靠通知让人来接。

**验证**：`tests/test_multi_agent.py` 全过，新增 ACK 生命周期、阻塞+必到暂停、通知、隔离、resume、需人工接管、长轮询 7 个用例。

**下一步**：P1 SSE（events + notifications 推送）→ P2 控制面（在 `bridge_url` 之上做 pause/resume/force_heartbeat/offline/reclaim，带 token 与回执签名）→ 持久化。

## 本次验证

`tests/test_multi_agent.py` 全过：quorum、租约重分配、续期延长、过期拒绝、盲评隔离、**补轮触发与最多1轮**、**孤儿化接手**、**run 列表过滤**、mock 端到端归档。下午增 **P0（release/幂等/lease 序列化/events）与 P3（注册表/launch/stop）** 用例，全过。v0.4 增 **ACK 生命周期 / 阻塞+必到暂停 / 通知 / 隔离 / resume / 需人工接管 / 长轮询** 用例，全过。临时产物全部落在项目内 `.test_tmp/` 并自动清理，不出文件夹。

## 知识库规矩

归档若指向 `D:\Documents\knowledge\inbox`，遵守该库 `AGENTS.md`：AI 只写 inbox，不碰 wiki/raw，不删文件，不代提交 git。

## 已修复的坑（豆包桥接，非 Antigravity 代码）

`examples/doubao_worker_bridge.py` 早期版本在 Windows 下用 `Path.rename` 归档同名文件会抛错且无异常保护，导致进程卡死；已改 `os.replace` + try/except + 详细日志。接管者写类似桥接时注意。
## 卡点可见性（commit fa75b1d，回应"不知道卡在谁哪"）

- `/runs/{id}` 新增 **`current_blocker`** 单字段：`{kind, waiting_on[], detail}`。kind 取值：`waiting_quorum` / `waiting_agent`（列出没答完的 agent）/ `paused` / `board_stuck`（该阶段任务全完成但没推进＝归档/推进报错，需人工）/ `stage_transition`。completed/failed 为 null。
- 网页 `/runs/{id}` 顶部红色横幅直接显示"当前卡点 + 等待谁"，`board_stuck`/paused/blocked 触发提示音。不再靠侧面推断。
- 修了两处字段误用：`TaskItem` 没有 `agent_id`（用 `assigned_to or preferred_agent_id`）；`BoardRun` 没有 `pause_reason`（是 `paused_reason`）。这两处曾让 GET /runs 直接 500。

## 双代码库根因（重要，接管者必读）

活着的 board（pid 32040，cmdline 相对路径 `board_server.py`）是 **DSH 那份副本**，不是桌面这份。因此：桌面 git 里的 P0/P3/卡点横幅**没有在 live 生效**；run 885f7373 的归档 500 发生在 live 副本。要让桌面改进生效，必须**从桌面目录重启 board**——会丢内存中所有 run（含卡死的 885f7373）。此重启属人工决策，豆包未擅自执行。重启命令（Python312，端口默认 8765）：
`Start-Process python -ArgumentList '"C:\Users\Windows\Desktop\MultiAgentBoard\board_server.py"' -WorkingDirectory 'C:\Users\Windows\Desktop\MultiAgentBoard'`
（含空格路径必须整体加引号；数组参数不引号=已验证死路。）
