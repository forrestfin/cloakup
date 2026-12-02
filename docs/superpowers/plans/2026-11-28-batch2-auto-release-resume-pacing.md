# 第二批：自动验收发布、页面恢复后继续、首聊摊开、操作预算 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 代码更新且内容不变时系统自动走完整验收并发布恢复；页面问题处理好后系统只读确认并自己继续；首聊按小时摊开；所有页面操作有每小时与每天的总量上限。

**Architecture:** A 在 `agent_workspace.py` 加一个“仅运行时变化”的判定与自动发布流程，由 `workbench.py` 在遇到 `release_changed` 的各个恢复入口调用；B 扩展 `autopilot.heal_paused_tasks` 的范围；C 在 `job_quota.py` 加每小时上限、在 `autopilot.py` 的首聊调度加批次间隔与被拦退避；D 在页面操作的统一入口计数，存到账号成员记录。

**Tech Stack:** Python 3.12，`.venv/bin/python -m pytest`，`.venv/bin/ruff check .`，`pacing.jitter`。

**Spec:** `docs/superpowers/specs/2026-11-28-batch2-auto-release-resume-pacing-design.md`（先读它；数值以它为准）

## Global Constraints

- 读 `CLAUDE.md`：最高准则、不能破坏的约束 1–10、代码规范、禁止事项全部适用。第一批的共同规则：所有自动恢复都有上限、带退避、先只读。
- 不新增任何发给候选人的消息或话术；回执不明不重发。
- 自动发布只在“只有执行代码哈希变了、内容部分完全一致”时发生，验收门槛与人工发布完全相同（mode=validate、`incomplete_validation`、签名一致）。
- 系统绝不替人登录、填验证码、清除或发送输入框里的文字；平台风险提示暂停与管理员手动暂停／停止不被任何新路径恢复。
- 不改随机节奏的分布方式，不做以“更难识别”为目的的调整；新增的只有“少做、间隔、上限”。
- 重试、冷却、等待一律用 `pacing.jitter`／`lognormal`，必须有上限；数值用 spec 里的；预算等数值放配置，只能更严。
- 会暂停任务、改变执行阶段或写平台的新路径写 `logbook.log`，带 `actor` 和 `reason`；新事件文字同步 `daily_report.EVENT_RULES` 与 `tests/test_daily_report.py`。
- 需要管理员处理的状态在 `attention.reconcile` 生成待办并自动关闭；只能自动关闭的种类加入 `attention.AUTO_CLOSE_ONLY`。中文写清发生了什么、做了什么、要不要人处理。
- 跟随所在文件既有紧凑单行写法，不重排无关代码，不新增依赖。
- 每个任务：先写失败的复现测试（测试名或注释写明日期与现场）→ 实现 → 跑相关测试文件 → 跑全量与 ruff → 提交（英文祈使句标题 + 正文写根因与影响，不加署名行）。不运行 docker、不调用线上服务、不推送。

## Review Focus

- 自动发布：内容哪怕有一处不同（计划、岗位快照、事实、FAQ、话术、提示词、模型、必须项）都不得自动发布；不能绕过任何人工发布时的校验。
- 自动发布与第一批的执行器看护、重启后自动恢复、页面自愈恢复之间不能互相触发成循环；每份运行时签名最多 2 次。
- 页面恢复后继续：只在页面完全正常时恢复；风险提示暂停、管理员暂停永远不恢复。
- 首聊每小时上限、批次间隔与“额度是上限不是目标”一致，不会在傍晚加速。
- 操作预算：停止类检查（登录、风险提示）不受预算限制；预算用完不会导致看不到风险。

---

### Task 1: 代码更新后自动验收与发布（spec A）

**Files:** Modify `cloakup/agent_workspace.py`、`cloakup/workbench.py`、`cloakup/attention.py`、`cloakup/daily_report.py`；Test 对应测试文件

- [ ] 测试：生效版本内容不变、仅运行时签名变化 → 系统建草案、跑 validate、通过后发布、跑快速测试、恢复因 `release_changed` 暂停的任务（`actor='system'`、`reason='auto_release_after_code_change'`）。
- [ ] 测试：内容任一部分不同 → 不自动发布，生成待办；验收有场景失败 → 不发布、不重试、生成待办列出失败场景；同一运行时签名第 3 次不再尝试。
- [ ] 测试：管理员手动暂停／停止、平台风险提示暂停的任务不被恢复；与执行器看护、重启自动恢复不形成循环。
- [ ] 实现、同步 `EVENT_RULES`、全量测试与 ruff、提交。

### Task 2: 页面问题处理好后自动继续（spec B）

**Files:** Modify `cloakup/autopilot.py`（暂停期页面检查）、`cloakup/selection_recovery.py`、`cloakup/attention.py`；Test 对应测试文件

- [ ] 测试：因登录失效、验证码、输入框有未发送文字暂停的任务，页面完全正常后系统以 `reason='page_recovered'` 恢复，恢复后第一轮只读；页面仍有问题则继续等、不新增待办。
- [ ] 测试：每次暂停最多查 36 次、每天 72 次，到上限停止并在待办写明；风险提示暂停与管理员暂停不恢复；检查过程中不点击、不输入、不清除草稿。
- [ ] 实现、同步 `EVENT_RULES`、全量测试与 ruff、提交。

### Task 3: 首聊摊到全天（spec C）

**Files:** Modify `cloakup/job_quota.py`、`cloakup/autopilot.py`；Test `tests/test_job_quota.py` 与首聊调度测试

- [ ] 测试：每小时首聊不超过 `ceil(当日额度 ÷ 当天执行时段小时数 × 2)`（20 次、13 小时 → 4 次）；两批首聊间隔至少约 `jitter(900)`；被拦后退避约 10–15 分钟；额度没用完时傍晚不加速。
- [ ] 实现、全量测试与 ruff、提交。

### Task 4: 全局操作预算（spec D）

**Files:** Modify 页面操作统一入口（`cloakup/browser.py`／`cloakup/workbench.py` 的 `_act`、`navigate`，`boss_chat.py` 的程序滚动）、`cloakup/pacing.py` 或 `cloakup/config.py`、`cloakup/attention.py`、`cloakup/daily_report.py`；Test 对应测试文件

- [ ] 测试：点击、输入、跳转刷新、打开会话、程序滚动一段列表各计 1 次，按账号计每小时与每天；每小时 150 次用完后不再操作页面直到下一个小时，不生成待办；每天 1500 次用完后当天停止并生成待办，次日自动关闭。
- [ ] 测试：登录、风险提示等停止类检查不受预算限制；配置只能改得更严。
- [ ] 实现、同步 `EVENT_RULES`、全量测试与 ruff、提交。

### 收尾（控制方执行）

- [ ] 整体复审与一次修正。
- [ ] 更新 `CLAUDE.md`（约束 6、补充说明、发布签名一节）。
- [ ] 上线并核对日志。
