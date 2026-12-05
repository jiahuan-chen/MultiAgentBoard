# 变更日志（CHANGELOG）

> 接手者阅读顺序：`HANDOFF.md`（方案对照与剩余工作）→ `README_MULTI_AGENT.md`（协议与运行）→ 本文件（历次改动）。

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