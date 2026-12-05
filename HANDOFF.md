# 接管说明（HANDOFF）

> 任何 agent 接手本项目，先读完本文件再动手。
> 历次改动见 `CHANGELOG.md`；本项目已纳入 git 版本管理，`git log` 可查提交历史。

## ★ Explorer「该文件没有与之关联的应用」弹窗：根因已定并已处置（2026-12-06 05:00）

**一句话**：不是文件关联没补，也不是哪个 agent 在"打开"文件，而是**一个状态异常的资源管理器窗口**（标题「输出为PDF」，浏览 WPS 云盘 `D:\Cache\WPS Cloud\WPSDrive\...\WPS云盘\应用\输出为PDF`，系统接口已查不到它在哪）在每次"桌面目录树内大量文件变动"时触发 Explorer 自带的"重新导航到父文件夹"任务，去打开一个打不开的东西，于是弹框。**关掉该窗口后，同样的突发从必弹 2～3 个变为 0 个（两轮验证）。**

- **触发面**（实测）：`C:\Users\Windows\Desktop\**` 下成批的创建/删除（git 提交、CDP 在项目内写浏览器 profile、任何 300 文件级突发都算）；**与文件类型无关**（已知后缀、无后缀、纯空目录都触发）；桌面顶层单个文件/文件夹不触发；D 盘任何位置突发都不触发。
- **调用链**（栈回溯 + 微软公开符号，非推测）：
  线程池线程 `explorerframe.dll!CheckAndReNavigateToParentTask::_RenavigateToParent` ← `CShellBrowser::_OnFSNotify → _CommonHandleFileSysChange`（某个资源管理器窗口收到文件系统变更通知）→ COM 调用 → Explorer 内常驻服务线程 `windows.storage.dll!ShellExecuteProvider::Provider → CShellExecute::ExecuteNormal` → 失败 → `_TryErrorMsgBox` 起新线程弹框。全系统当时只有 explorer.exe 自己有 RPC 客户端线程，创建时间与每个弹窗逐一对应（早 4～6 ms）。栈上无任何第三方 DLL（百度网盘/OneDrive/WPS 扩展不在链上）。
- **已证伪的旧结论**：`Unknown` 兜底关联、按后缀补关联、`.pb` 探针关联都拦不住（目标不是按后缀查关联的文件）；"DSH 用 shell 打开 .out/.err"不成立。
- **处置**：关闭僵尸窗口（句柄 201714）；清理残留弹窗；撤销临时 `.pb` 关联。原有按用户规则补的关联（代码类→VS Code、其余→记事本）保持不变，仍然有用。
- **复发时怎么办**：运行 `tools\explorer_window_check.ps1`，带 `<== ZOMBIE` 标记的窗口就是元凶，加 `-CloseZombies` 关掉；`-CloseDialogs` 清残留弹窗。WPS 云盘目录下开资源管理器窗口容易复现，**在修好 WPS 云盘之前尽量别在 `WPS云盘` 里开着窗口跑会批量改文件的 agent**。彻底不受影响的办法是把本仓库移出桌面目录树（未做，属用户决策）。
- **定罪工具**（都在 `tools\`，只读、无需提权）：`dialog_stack.ps1`（弹窗线程调用栈）、`caller_scan.ps1`（找卡在 CShellExecute 的线程）、`rpc_client_scan.ps1`（全系统找 RPC 客户端线程＝发起方）、`stack_pointers.ps1`（顺着栈上的指针捞目标字符串）、`pdb_symbols.ps1`（下载微软公开 PDB 到 `D:\downloads` 并把地址翻成函数名）、`sym_enum.ps1`、`sym_resolve.ps1`、`thread_probe.ps1`、`worker_catch.ps1`/`shell_execute_catch.ps1`（高速采样抓现行）、`burst_one.ps1`（受控突发）、`dialog_list.ps1`。

### 深挖：窗口为什么会失忆（2026-12-06 05:25）

**状态：源头机制未能在实验中复现；范围已大幅缩小，并布了哨兵——下次复发会自动留证并自动关窗。**

**已确认的事实**

1. `输出为PDF` 及其上级不是普通目录，是 Windows **Cloud Files（云文件占位符）目录**：属性带 `ReparsePoint`，标签 `0x9000601a`（`IO_REPARSE_TAG_CLOUD_F`）。同步根登记在 `HKLM\…\Explorer\SyncRootManager\WPSCloudProvider!…!603915818!WPS云盘`，由 `wpscloudsvr.exe` 提供。
2. WPS云盘在系统里有**两个**桌面命名空间入口，指向同一个本地目录：`{EEEEFCF7-867B-4FA2-9ABD-884CF531B622}`（现行，HKCU `Desktop\NameSpace`，导航栏固定，可正常解析）和 `{…884CF531B620}`（旧，HKCU `MyComputer\NameSpace`「此电脑」下，**现在解析不了**：`Shell.NameSpace()` 返回空，`explorer.exe "::{…20}\…"` 会退回「文档」）。
3. 时间线：12-03 20:07:52 WPS「输出为PDF」建目录，20:07:58 更新同步根 → 12-06 **01:29:30** `wpscloudsvr` 以 `/start_from=qingrestart`（WPS **整体重启**）启动 → **01:29:35 四个命名空间注册表项同秒被重写（含 HKLM）** → **01:29:36 首个弹窗**。
4. 弹窗发起方线程栈上有 `::{EEEEFCF7-867B…`（即 WPS 云盘命名空间）和目标路径字符串。

**已用实验排除**（在「输出为PDF」开着窗口时做 300 文件突发，全部 0 弹窗、窗口健康）

- 只改写 CLSID 键的值；把导航栏入口**删掉再重建**；广播 `SHCNE_UPDATEDIR / UPDATEITEM / ASSOCCHANGED`。
- **重启 `wpscloudsvr`**：5 秒内自愈（`/start_from=qingnse`），且这种普通重启**不重写**注册表。
- 经现行入口 `…22` 或普通路径打开窗口：都健康。经旧入口 `…20` 打开：直接退回「文档」。
- 把 `…22` 的 `TargetFolderPath` 临时改坏（只改到 HKCU，HKLM 无权限）：只得到一个「位置不可用」对话框（来自另一个 explorer 进程），**不是**「无关联」弹窗——说明“目录找不到”走的是另一条报错路径。

**最可能、但尚未证实的解释**：那个窗口是通过“入口”定位的；WPS 整体重启的全量初始化把入口重写成了无法解析的状态（旧入口 `…20` 现在就处于这种状态）；入口坏了，窗口就失忆。要坐实必须真实经历一次“WPS 整体重启 + 输出为PDF”，需要用户在场，不宜由 agent 擅自重启 WPS。

**哨兵（脚本保留在库里，当前未运行、未安排自启动——用户明确不要常驻）**：`tools\explorer_zombie_guard.ps1`，配 `start_zombie_guard.ps1` / `stop_zombie_guard.ps1`。每 5 秒巡检并写 `logs\zombie_guard.log`：新出现的 `wps / wpscloudsvr / explorer` 进程及命令行（`PROC` 行）、5 个 WPS 相关注册表项被改写（`REG` 行）、WPS 云盘目录内窗口的开/关（`CLOUDWIN` 行）；窗口一旦失忆立即记 `ZOMBIE` 行并关闭（`-NoClose` 可改为只观察）；顺带关闭残留的 `Explorer.EXE` 无关联弹窗（`-NoDialogClose` 关闭此行为）。稳态开销约 1.5% 单核、184 MB。启动用的是当前 PowerShell 的可执行文件；若启动失败改用 `powershell.exe -File tools\explorer_zombie_guard.ps1`（脚本按 5.1 兼容编写、纯 ASCII）。

**真实运行一次的结果（12-06 05:27–05:28，用户本人操作）**：用户从任务栏打开 WPS（`/prometheus /fromksolaunch /from=taskbar`，05:27:05）→ 05:28:26 生成新 PDF。全程 `wpscloudsvr` 未重启、命名空间注册表项未被重写、没有留下 WPS 云盘目录的资源管理器窗口、无失忆窗口、无弹窗，事后 300 文件突发 0 弹窗。**即：普通使用「输出为PDF」不会复发**；前一次出事时的前置条件（WPS 整体重启 `qingrestart` + 重写入口注册 + 云盘目录窗口留开）这一次都不满足，所以触发机制仍未坐实。

**复发后怎么定罪**：打开 `logs\zombie_guard.log`，找 `ZOMBIE` 行，看它前面 1 分钟内的 `PROC`（谁重启了）、`REG`（哪个键被重写）、`CLOUDWIN`（哪个窗口、何时开）。

**实验残留**：HKCU `…22` 键的 last-write 时间被实验改过，值已全部还原；备份在 `logs\clsid_b22_backup.reg`、`logs\clsid_b22_hklm_backup.reg`、`logs\namespace_b22_backup.reg`（logs 不入库）。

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
2. submit 幂等键 `idempotency_key`：同 key 重复提交回放首次响应（回放在 status 校验之前），不重复落库。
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
