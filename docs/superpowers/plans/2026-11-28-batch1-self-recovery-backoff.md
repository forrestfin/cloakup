# 第一批：自恢复、平台提示即停、重查退避 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 执行器出错后系统有上限地自己恢复；平台风险提示出现就停并交给管理员；对同一目标的重复操作按次数退避并有终点。

**Architecture:** 看护逻辑放在 `workbench.py`（执行器任务结束的异常分支与 `monitor_attention` 循环），计数存在账号任务成员记录上；岗位级放下与各类退避放在 `autopilot.py`／`selection_recovery.py`／`decision_runtime.py`，计数存在 case 或候选人记录上；待办一律由 `attention.reconcile` 从真实状态推导。

**Tech Stack:** Python 3.12，`.venv/bin/python -m pytest`，`.venv/bin/ruff check .`，`pacing.jitter`。

**Spec:** `docs/superpowers/specs/2026-11-28-batch1-self-recovery-backoff-design.md`（先读它；数值以它为准）

## Global Constraints

- 读 `CLAUDE.md`：不能破坏的约束 1–10、代码规范、禁止事项全部适用。
- 不新增任何发给候选人的消息或话术；回执不明（`delivery_unknown`）的消息任何情况下不重发。
- 登录失效、平台验证、输入框有未发送文字、授权／凭据问题、平台风险提示：不自动重启、不自动继续。
- 重试、冷却、等待一律用 `pacing.jitter`／`lognormal`，必须有上限；数值用 spec 里的。
- 会暂停任务、改变执行阶段的新路径同时写 `logbook.log`，暂停带 `actor` 和 `reason`。
- 新事件文字同步 `daily_report.EVENT_RULES` 与 `tests/test_daily_report.py`。
- 需要管理员处理的状态在 `attention.reconcile` 生成待办并在状态解除后自动关闭；只能自动关闭的种类加入 `attention.AUTO_CLOSE_ONLY`。
- 管理员可见文字用中文，写清“发生了什么、做了什么、要不要人处理”。
- 岗位信息只作参数，代码与提示词不写岗位或行业词。
- 跟随所在文件既有写法（紧凑单行），不重排无关代码；不新增依赖。
- 每个任务：先写失败的复现测试（测试名或注释写明日期与现场，如“11-27 17:08 TargetClosedError 停 7.8 小时”）→ 实现 → 跑相关测试文件 → 跑全量 `.venv/bin/python -m pytest tests -q` 与 `.venv/bin/ruff check .` → 一个提交（英文祈使句标题 + 正文写根因与影响，不加署名行）。
- 不运行 docker、不调用线上服务、不推送。

## Review Focus

- 自动重启后第一轮必须仍是只读恢复轮次，不能绕过 `resume_verification`。
- 看护重启与管理员手动暂停／停止竞争：管理员暂停后看护不得再拉起。
- 平台风险提示暂停后，看护、自愈、重启自动恢复三条路径都不得恢复它。
- 退避计数在成功、候选人新消息、配置变更时是否正确清零；跨天、服务重启后是否保留。
- 所有岗位同时超时与只有一个岗位超时的区分，不能把页面级问题当成单岗位问题无限放下。

---

### Task 1: 执行器看护与重启后自动恢复重试（spec A、C）

**Files:** Modify `cloakup/workbench.py`、`cloakup/attention.py`、`cloakup/daily_report.py`；Test `tests/test_workbench.py`、`tests/test_attention.py`、`tests/test_daily_report.py`

**Interfaces — Produces:** 成员暂停原因 `executor_error:<类型>` 之后由系统重启时的历史原因 `auto_restart_after_error`；到上限时的暂停原因 `auto_restart_exhausted`；待办种类 `auto_restart_exhausted`（加入 `AUTO_CLOSE_ONLY`）。Task 3 需要一个“不可自动重启”的判断入口：模块级函数 `restart_blocked(reason:str)->bool`（放 `workbench.py`），对 `platform_risk_notice` 等返回 True。

- [ ] 测试：执行器抛 `TimeoutError`／`TargetClosedError` 后，约 2 分钟（测试里把间隔打补丁成 0）系统以 `actor='system'` 重启；连续 4 次失败或当天满 6 次后停止并出现待办；正常运行 30 分钟后连续次数清零；管理员手动暂停后不再重启；登录／验证／草稿／授权类错误不重启。
- [ ] 测试：重启后自动恢复在环境检查未通过时最多再试 3 次（约 2、5、10 分钟）；`release_changed` 不重试。
- [ ] 测试：自动重启进行期间 `attention.reconcile` 不生成“任务异常”待办；到上限生成，恢复运行后关闭。修正 `attention.py` 里“执行器下轮自己重做”的假设。
- [ ] 实现、同步 `EVENT_RULES`、全量测试与 ruff、提交。

### Task 2: 单个岗位读取超时只放下该岗位（spec B）

**Files:** Modify `cloakup/autopilot.py`（`run_account_executor` 里“连续 3 次读取超时”处）、`cloakup/daily_report.py`；Test 对应的 autopilot 测试文件、`tests/test_daily_report.py`

- [ ] 测试：一个岗位连续 3 次读取超时 → 该岗位放下约 30 分钟（`jitter(1800)`），其余岗位本轮照常同步；同一轮所有岗位都连续超时 → 仍按页面级问题抛出。
- [ ] 实现（写 `logbook.log` 与任务事件）、同步 `EVENT_RULES`、全量测试与 ruff、提交。

### Task 3: 平台风险提示即停（spec D）

**Files:** Modify `cloakup/access.py`、`cloakup/workbench.py`、`cloakup/attention.py`、`cloakup/autopilot.py`（当天不再首聊）、`cloakup/daily_report.py`；Test 对应测试文件

**Interfaces — Consumes:** Task 1 的 `restart_blocked`。**Produces:** `access.boss_risk_notice(obs)->str|None`（返回命中的提示文字）；暂停原因 `platform_risk_notice`；待办种类 `platform_risk_notice`（加入 `AUTO_CLOSE_ONLY`）。

- [ ] 测试：页面文字含“操作过于频繁”“环境存在异常”“账号存在异常”之一 → 任务立即暂停（`actor='system'`、`reason='platform_risk_notice'`），生成待办，不调用 `wait_for_access` 等待；验证码类 `challenge` 仍走现有等待人工流程。
- [ ] 测试：看护（Task 1）、页面自愈、重启自动恢复都不恢复这种暂停；管理员恢复后当天首聊不进行（收件与回复照常），次日恢复；待办在管理员恢复任务后关闭。
- [ ] 实现、同步 `EVENT_RULES`、全量测试与 ruff、提交。

### Task 4: 放下会话重查退避与上限（spec E 第一行）

**Files:** Modify `cloakup/autopilot.py`（`recheck_deferred_chat`、`sync_and_follow` 的放下分支）、`cloakup/selection_recovery.py`、`cloakup/attention.py`（文字）；Test `tests/test_selection_sync.py`、`tests/test_selection_recovery.py`、`tests/test_attention.py`

- [ ] 测试：每条会话各自的下次重查时间，按该会话失败次数约 15 分钟 → 1 小时 → 4 小时 → 每天一次；失败满 8 次后不再重查、待办保留；列表摘要显示候选人新消息时再查一次；核实成功、另一岗位接手（`release_deferred_chat`）时清掉计数。撤下岗位的现有行为（只在摘要变化时复核）保持。
- [ ] 实现（现有岗位级 `deferred_chat_check_at` 改为每会话）、全量测试与 ruff、提交。

### Task 5: 回执不明与挂起决策的退避（spec E 第二、三行）

**Files:** Modify `cloakup/autopilot.py`（`delivery_due` 等重访触发）、`cloakup/decision_runtime.py`（`hold`）；Test `tests/test_decision_runtime.py` 及对应同步测试

- [ ] 测试：回执不明的重开间隔按次数 4–8 分钟 → 约 30 分钟 → 约 2 小时 → 每天一次；自发送起满 24 小时后不再因回执主动重开；任何情况下不重发；会话有新消息时照常处理。
- [ ] 测试：同一候选人连续挂起的间隔约 5 分钟 → 15 分钟 → 1 小时 → 4 小时封顶；等管理员答复（`pending_question_id`）的挂起不按时重开，答复后处理；候选人新消息重置计数。
- [ ] 实现、全量测试与 ruff、提交。

### 收尾（控制方执行，不派给实现者）

- [ ] 整体复审与一次修正。
- [ ] 更新 `CLAUDE.md`（约束 5 补“执行器出错由系统有上限地自动重启”；补充说明写平台风险提示规则）与 `docs/workbench-map.md`（如有新待办种类）。
- [ ] 上线：暂停 → 重建 → 草案 → 验收 → 发布 → 快速测试 → 恢复；以日志为证据核对。
