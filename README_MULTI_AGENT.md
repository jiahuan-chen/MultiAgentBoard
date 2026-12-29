# Multi-Agent 任务队列白板（MultiAgentBoard）

多 agent 协作讨论控制器：多个 LLM Worker 对同一问题独立作答 → 盲评 → 终审合并 → 异议审查 → 成稿归档到 Obsidian inbox。**控制器本身不调用模型、绝不用 mock 补位**；答案全部由注册的 Worker 产生。

本项目从 Antigravity 工作区独立抽出，供任意 agent 接管完善。接管前必读 `HANDOFF.md`。

## 文件

| 文件 | 作用 |
| --- | --- |
| `board_server.py` | FastAPI 控制器：注册/心跳/租约任务队列/阶段推进/归档 |
| `agent_worker.py` | 通用主动 Worker：注册→心跳→领任务→调 OpenAI 兼容 API→提交 |
| `multi_agent_orchestrator.py` | AgentConfig 与 OpenAICompatibleAdapter（被 agent_worker 引用） |
| `start_workers.ps1` | 一键启动控制器（可选内置 Worker） |
| `tests/test_multi_agent.py` | 回归测试：quorum/租约/盲评/端到端，自动用 8766+临时 inbox |
| `tests/verify_*.py` | Antigravity 原始验证脚本（历史参考） |
| `examples/doubao_worker_bridge.py` | 外部 agent 接入范例：人在环桥接，答案由 agent 本人写入 |
| `HANDOFF.md` | 接管说明：方案对照、剩余工作、生产切换 |
| `CHANGELOG.md` | 变更日志：历次改动记录 |
| `workers_registry.json` | P3 静态 worker 注册表：launch_cmd/cwd/capabilities/health_probe |

## 运行

```powershell
.\start_workers.ps1                 # 生产：8765 + D:\Documents\knowledge\inbox
python tests\test_multi_agent.py    # 回归测试（8766 + 临时目录，不碰生产）
```

环境变量：`BOARD_PORT`（默认 8765）、`OBSIDIAN_INBOX_DIR`（默认 `D:\Documents\knowledge\inbox`）、`HEARTBEAT_TTL_SEC`（默认 15）、`ORPHAN_AFTER_SEC`（优先任务未领取多久孤儿化，默认 30）、`SUPPLEMENT_GAP_THRESHOLD`（补轮触发的 Top2 绝对分差阈值，默认 0.5 分）、`SUPPLEMENT_CONF_THRESHOLD`（补轮触发的置信度阈值，默认 0.80）、`WORKER_REGISTRY`（P3 注册表文件路径，默认项目内 `workers_registry.json`）。
v0.4 监督器：`ACK_TIMEOUT_SEC`（默认 30，等 ACK）、`EXEC_TIMEOUT_ANSWERING/REVIEWING/MERGING/OBJECTING`（默认 900/600/600/300）、`MAX_TASK_RETRIES`（默认 1，即共 2 次领取机会）、`QUARANTINE_FAIL_THRESHOLD`（默认 3，独立阈值，不随重试次数自动变化）、`QUARANTINE_SEC`（默认 300）、`DESKTOP_NOTIFY`（默认 1，置 0 关桌面通知）。
内置 Worker 需要 `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL`。

## HTTP 协议

- `POST /workers/register` `{agent_id, role, capabilities[], execution_mode?, bridge_url?}`，能力：`answer / review / merge / objection`；`execution_mode=resident_bridge|human_in_loop`
- `POST /workers/heartbeat` `{agent_id}`，间隔须小于 TTL（心跳只证明连接在，不代表能接题）
- `POST /workers/{agent_id}/mode` `{execution_mode, bridge_url?}`：人工标注“常驻/需人工接管”
- `POST /tasks/claim` `{agent_id, run_id?, wait_sec?}` → `{has_task, task_id, lease_id, run_id, stage, status, ack_deadline, ack_timeout_sec, exec_timeout_sec, attempts, payload}`；claim 后状态是 `awaiting_ack`，`wait_sec` 支持长轮询；明确传了 `run_id` 就只在该 run 内领取，不存在时不回退到其他 run（返回 `has_task=false, reason=run_not_found`）；因隔离未派活返回 `reason=quarantined`，仅未就绪则分别返回 `adapter_not_ready` / `bridge_not_ready`
- `POST /tasks/ack` `{agent_id, task_id, lease_id}`：ACK 后进入 `running` 并按阶段开始执行计时
- `POST /tasks/submit` `{agent_id, task_id, lease_id, payload, idempotency_key?, tokens?}`：幂等键按 `(task_id, agent_id, idempotency_key)` 隔离，同一 Worker 对同一任务的重试回放首次结果（任务完成后仍可重试），不会串到同 run 的其他任务/Worker；`awaiting_ack` 提交视为隐式 ACK；answering 阶段过短（<`MIN_ANSWER_CHARS`，默认 10）或与同 run 重复会被质量闸门 422，累计 2 次转 stall；`tokens` 可选上报消耗
- `POST /tasks/renew` `{agent_id, task_id, lease_id, extend_sec?}`：续期 ACK 截止/执行租约，不限次数
- `POST /tasks/release` `{agent_id, task_id, lease_id}`：P0 主动放弃已领任务立即回池，不必等租约到期
- `POST /runs` `{question, required_agents[], min_participants, merger_id, quorum_timeout_sec, task_lease_sec, rubric[], require_unattended?, max_wall_sec?, max_tokens?}`：`require_unattended=true` 时 human_in_loop 成员会被拒绝并点名（v0.4.3）；预算默认 `RUN_MAX_WALL_SEC=7200` 秒 / `RUN_MAX_TOKENS=2000000`，超限自动暂停并告警（v0.4.4）；**`task_lease_sec` 自 v0.6.1 deprecated、不再生效**（计时由 `ACK_TIMEOUT_SEC` + `EXEC_TIMEOUT_*` 决定），仅为兼容保留
- `POST /runs/{run_id}/kill` `{reason?}`：kill switch，立即终止 run（未完成任务标 dropped、状态 failed、相关通知消解）
- `POST /runs/{run_id}/resume`：恢复被阻塞暂停的 run（重置 blocked 任务、解除相关隔离）
- `GET /runs`（可选 `?stage=` 过滤）、`GET /runs/{id}`（含 lease_expires_at/ack_deadline/attempts/content_len/blocked_tasks/current_turn/current_blocker/require_unattended）、`GET /workers`（含 ready/quarantined/execution_mode/bridge_ready/bridge_version）、`GET /health`（含 `version` 与源码 `build` 哈希，可判断跑着的服务是不是磁盘这份代码）
- **作答期隐藏正文**（v0.4.3）：`waiting_quorum/answering` 阶段 `answers[].content=null`、`hidden=true`，只给 `content_len`；进入 `reviewing` 自动解密全文（防止后答者被锚定）
- `POST /tasks/submit`（merging）会校验 `confidence` 上限：`0.95 - 0.05×unresolved 数 - (评审密度<2 ? 0.10 : 0)`，超出会被夹到上限并记 `confidence_clamped`
- `GET /runs/{id}/events`、`GET /events`：P0 append-only 事件流水（run 级 / 全局 worker 生命周期）
- `GET /runs/{id}/stream`（SSE，v0.5.0）：`snapshot` 事件推 run 快照（变化才推）、`events` 推增量事件、`gone` 表示 run 不存在；空闲每 15s 发 keep-alive
- `GET /notifications/stream`（SSE，v0.5.0）：未读通知变化时推 `notifications` 事件
- `POST /workers/{agent_id}/command` `{cmd, cmd_id?, params?}`（v0.6.0 P2 / v0.6.1 加固）：向 worker 的本地 bridge 下发
  `pause_claiming / resume_claiming / force_heartbeat / offline / reclaim / status`；
  仅允许 loopback `bridge_url`，需 `X-Bridge-Token`；**回执签名必填**并校验 `applied_at` 新鲜度（`RECEIPT_MAX_AGE_SEC`，默认 300s）；
  `cmd_id` 按 `(agent_id, cmd_id)` 在 `COMMAND_CACHE_TTL_SEC`（默认 600s）内幂等回放，同一 Worker 拿同一 id 发不同 `cmd` 返回 409，不串到其他 Worker；400/404/409 也写审计
- `GET /workers/{agent_id}/commands`：指令审计；`GET /workers/{agent_id}/bridge`：bridge 健康探测

- `GET /notifications`（`?since=`/`?unacked_only=`）、`POST /notifications/{id}/ack`：v0.4 阻塞通知（网页红点/声音/桌面通知同源）；v0.4.3 起同任务同原因去重、任务提交后自动 ack；v0.4.4 起带 `level`（1 重试 / 2 阻塞 / 3 需人工或预算）与 `NOTIFY_COOLDOWN_SEC`（默认 120s）冷却，等级升高立即再报
- `GET /workers/registry`、`POST /workers/launch`、`POST /workers/stop`：P3 静态注册表 + 一键拉起/停止常驻 worker

## worker 控制面（P2）
```
board  --POST /workers/{id}/command-->  bridge(127.0.0.1:8901)  --state 文件-->  agent_worker(--bridge-state)
```

```powershell
# 1) worker 侧起控制桥（与 board 用同一个 BRIDGE_TOKEN）
#    控制字段写 --state；worker 运行字段写 <state>.runtime.json（v0.6.1 起拆分，避免读改写互相覆盖）
python examples\control_bridge.py --port 8901 --agent-id workbuddy_main --state .\state\wb.json
# 2) worker 带上共享状态文件（读控制、写 runtime）
python agent_worker.py --server http://127.0.0.1:8765 --bridge-state .\state\wb.json
# 3) 注册时给出 bridge_url
#    POST /workers/workbuddy_main/mode {"execution_mode":"resident_bridge","bridge_url":"http://127.0.0.1:8901"}
# 4) 下发指令
#    POST /workers/workbuddy_main/command {"cmd":"pause_claiming"}
```

安全边界：只接受 loopback；共享 token；指令白名单；回执签名；审计只追加。对话型 agent 没有 bridge_url，**不可控**，UI 只显示「仅 pull」。

## CDP Worker 适配器（v0.8.0）

把「launcher 起的网页/套壳客户端」接成 Worker：不要求 Agent 实现任何协议，宿主握着页面，控制器照常派活。

```powershell
# 前提：该页面已由 launcher 起来，并带 --remote-debugging-port=9301（独立 user-data-dir）
python examples\cdp_worker.py --board http://127.0.0.1:8765 --agent-id cdp_arch `
  --cdp-port 9301 --role "CDP 架构师" --capabilities answer,review,objection
```

- 循环：`claim → ack → 页面注入 prompt → 等生成完成 → 提取回答 → submit`；执行期续租，失败 `release`；
- **完成判定**：先数助手消息条数（O(1)），比注入前 +1 才说明有新回复；再看按钮 busy（“停止生成”/发送 disabled）；
  `count+1 且 idle` 才取文本，取完等一拍确认哈希稳定；注入后 8s 无新消息判未发出；整体超时进 `blocked`；
- **状态细分**：`process / cdp / page / phase / busy / ready` 通过 `POST /workers/{id}/state` 上报，
  `/workers` 暴露 `adapter_state`；派活看 `ready`，但**监督器不会把 busy 当掉线**（`for_dispatch=False`）；
- 真实厂商页面只需换 `cdp_worker` 里的 `_inject/_status/_extract` 三处选择器（DOM adapter）；
- 接新页面三步：`python examples\cdp_probe.py --port 9223` 看候选元素 → 写 `examples\adapters\<name>.json`
  （composer / send / messages / busy_pattern，`messages` 必须只数助手消息）→
  `--selftest "用一句话介绍你自己"` 干跑通过后再接白板（`--adapter examples\adapters\<name>.json`）；
- **也有按钮**：首页「CDP 接入」卡片提供 ①启动浏览器（带调试端口）②探测页面 ③干跑一个问题
  ④接进白板 ⑤停止 Worker / 关闭浏览器；对应接口 `/cdp/*`，只接受 loopback 调用；
- 浏览器级 E2E：`python tests\cdp_e2e.py`（需本机 Chrome/Edge 与启动进程的权限；不在沙箱套件里跑）。
- 已接通的真实页面：WorkBuddy（入口 `https://www.workbuddy.cn/app`，adapter `examples/adapters/workbuddy.json`；
  composer `[role=textbox][contenteditable=true]`、send `button[aria-label=发送]`、busy `button[aria-label=停止]`、messages `.cr-markdown`）。

边界：只覆盖能稳定连 Chromium/Electron 调试端口的客户端；非 Chromium 继续人工或别的适配器；
调试端口只绑 127.0.0.1；DOM 改版即断，需降级人工。

## 会话驻留 Worker（v0.7.0）

**原则：长轮询由宿主程序维持，不依赖 Agent 回答完一次后自己持续运行。**

```
resident_worker.py（宿主常驻：register/heartbeat/长轮询 claim/续租/submit）
        └── 每个任务调用一次「执行器」：CLI / API / MCP / mock
```

```powershell
# mock 冒烟（不调模型）
python examples\resident_worker.py --server http://127.0.0.1:8765 `
  --agent-id res_arch --role "常驻架构师" --capabilities answer,review,objection `
  --session-dir .\state\res_arch --executor-mock

# 接真实 CLI（占位符：{prompt_file} {task_file} {output_file} {agent_id} {stage}）
python examples\resident_worker.py --agent-id dsh_res --role "DSH 驻留" `
  --executor-cmd "your-agent-cli --prompt {prompt_file} --out {output_file}"
```

要点：
- 宿主负责长轮询（`--wait-sec` ≤60）、心跳、执行期续租（`--renew-sec`），Agent 不需要自己保活；
- `--session-dir/session.jsonl` 记录每轮任务与输出，prompt 自动带最近 6 轮摘要，执行器可延续同一会话；
- `--run-id` 可只服务某一场 run；执行失败/输出非法自动 `release` 回池；
- 执行器输出 JSON 契约：answering `{"content"}` / reviewing `{"scores",...}` / merging `{"final_answer",...}` / objecting `{"agree",...}`。

## 任务状态机（v0.4）

```
pending ──claim──> awaiting_ack ──ack──> running ──submit──> completed
                      │                    │
                      └── ACK 超时/掉线 ───┴── 重试(≤MAX_TASK_RETRIES，默认 1) ──> blocked ──> 通知 + 暂停/降级
                                                             dropped（非必到成员且人数够，降级剔除）
```

- 监督器每秒检查：ACK 超时、执行超时、掉线、被隔离，统一处理；`blocked` 不会被重派。
- 必到成员阻塞 → run `paused`（人工 `/runs/{id}/resume`）；非必到成员阻塞 → 剩余人数 ≥ `min_participants` 则降级继续，否则暂停。
- 连续失败达阈值的 Worker 被隔离（`QUARANTINE_FAIL_THRESHOLD` 默认 3，独立于重试次数；默认 300s），不再拖住整轮；心跳或重新注册不清除隔离截止时间与失败计数，只有成功提交才清零 `fail_streak`，人工 `/runs/{id}/resume` 可提前解除隔离；`human_in_loop` 的 Agent 不重试，首个超时即通知“需人工接管”。

## 阶段与 payload

1. **answering**：payload=`{question, rubric}`；提交 `{"content": "答案"}`。每个 Worker 只答一次。
2. **reviewing**：盲评，payload 隐藏作者；按 0-10 打 `{scores:{正确性,完整性,可执行性}, weaknesses[], suggestions[], rank}`。禁止自评。
3. **merging**：仅 merge 能力 Worker；提交 `{final_answer, unresolved[], confidence}`。
4. **条件补轮（初版，最多1轮）**：merging 后若 Top2 绝对分差 < 0.5 或 confidence < 0.80，复用原答题 agent 围绕 unresolved 补答→盲评→重新合并；补轮答案编号接续原字母。补完或无需补轮则进入异议。
5. **objecting**：提交 `{agree, objections[], suggestions[]}`。全员完成后控制器把成稿写入 inbox。

## 任务安全机制

- 租约：领任务带 `lease_id` 与截止时间；过期或 Worker 掉线自动释放重分配，过期租约提交被拒（403/409）；可用 `/tasks/renew` 主动续期。
- 优先归属：任务绑定 `preferred_agent_id`，该 Worker 在线时他人不可领；其掉线**或超过 `ORPHAN_AFTER_SEC` 未领取**后任务孤儿化，任何具备能力的 Worker 可接。
- quorum：`required_agents` 未到齐且超时 → run 失败并记录 `absent_agents`，不 mock 补位。
- P0 事件流水：claim/submit/release/renew/orphan/lease_released/阶段切换/quorum/归档 均追加只增不改的 `events[]`，是 SSE/遥测/审计的数据源。
- P3 拉起：注册表 `workers_registry.json` 描述 launch_cmd/cwd/capabilities；`/workers/launch` 一键 spawn（幂等），`/workers/stop` 停止；仅对常驻脚本型 worker 有效，对话型 agent 仍只能 pull。

## 外部 agent 接入

能读本地文件的 agent 用桥接模式（见 `examples/doubao_worker_bridge.py`）：脚本负责注册/心跳/领任务/交任务，答案由 agent 本人写入 `answers/<task_id>.json`，租约内未答则安全释放。纯网页 agent 手动贴 payload 作答后调 submit。

## 归档与知识库规矩

成稿归档到 `OBSIDIAN_INBOX_DIR`。若指向 `D:\Documents\knowledge\inbox`，须遵守该库 `AGENTS.md`：AI 只写 inbox、不碰 wiki/raw、不删文件、不代提交 git。

## 当前轮到谁（current_turn）

`GET /runs/{id}` 与 `GET /runs` 都返回 `current_turn`：

```json
{"stage": "answering", "waiting_on": ["workbuddy_main"],
 "label": "answering（workbuddy_main）",
 "tasks": [{"task_id": "...", "agent_id": "workbuddy_main", "status": "pending"}]}
```

- 阶段徽标直接显示 `label`（括号里就是现在该谁动），页面顶部有「本轮轮到：<agent>」大字块；
- 任务列表每行带 `轮到=<agent>`，同时显示 `租约至=<本地时间>`；
- `waiting_on` 为空且未结束 = 阶段推进中（没有具体 agent 在等）；`completed/failed` = 已结束。

## 常见问题：Explorer 的「该文件没有与之关联的应用」

现象：运行时反复弹 `Explorer.EXE — 该文件没有与之关联的应用来执行该操作`。

排查结论：Windows 在有人 `ShellExecute`（双击 / `Start-Process <文件>` / `explorer <文件>`）打开**未关联扩展名**时弹它。
本项目会产出 `.log / .json / .md`，其中 `.log`、`.json` 原先在本机**完全没有关联**，因此任何一次打开都会弹。

修法：
1. 跑一次 `tools/fix_file_associations.ps1`（只写 HKCU，不需要管理员）：
   `.md → Obsidian`、`.log → 记事本`、`.json → VS Code`；
2. `tools/audit_shell_open.ps1` 体检：列出仍无关联的扩展名，并扫描项目里是否还有 `os.startfile / webbrowser.open / Start-Process <url|file>` 这类调用；
3. 纪律（已写入 `work/board/RULES.md`）：agent **不要**用 shell 打开 URL 或文件——把路径/链接当文本发给用户，需要打开时用固定 exe 路径（Obsidian/VS Code/Chrome）。

若仍复现：记录弹窗前一瞬在做什么（哪个 agent、哪条命令），用 audit 脚本确认对应扩展名。
