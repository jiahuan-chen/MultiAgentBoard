# 变更日志（CHANGELOG）

> 接手者阅读顺序：`HANDOFF.md`（方案对照与剩余工作）→ `README_MULTI_AGENT.md`（协议与运行）→ 本文件（历次改动）。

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