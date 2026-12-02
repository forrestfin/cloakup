# 第三批：共用列表读取、减少重载、带类型的错误、模型重试 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 同一轮里沟通列表只读一次、只滚一次；每条会话每天最多整页重载一次；首聊复用招呼语缓存；暂停与否按错误类型判断；模型偶发失败先自动重试。

**Architecture:** E（错误类型）先做，作为后续各项判断暂停的基础；A+B 在 `boss_chat.py` 提供一轮内的列表快照与滚动位置复用，由 `autopilot.run_account_executor`／`sync_and_follow` 共用；C 在 `boss_chat` 记每条会话当天是否已重载；D 去掉首聊前强制清缓存；F 在 `decision_runtime`、规划请求与快速测试各加有上限的重试。

**Tech Stack:** Python 3.12，`.venv/bin/python -m pytest`，`.venv/bin/ruff check .`，`pacing.jitter`。

**Spec:** `docs/superpowers/specs/2026-11-28-batch3-shared-reads-error-codes-model-retry-design.md`（先读它；数值以它为准）

## Global Constraints

- 读 `CLAUDE.md`：最高准则、不能破坏的约束 1–10、代码规范、禁止事项、补充说明中第一批与第二批的规则全部适用。
- 不新增任何发给候选人的消息或话术；回执不明不重发；发送前对当前会话收件人与岗位的核验照旧逐条在页面上做，不能用列表缓存代替。
- 登录失效、平台验证、风险提示、未发送草稿、页面换了属于页面级问题，任何改动后仍然暂停整单（风险提示仍只能管理员恢复）。
- 只做“少做、复用、上限”，不改随机节奏分布，不做以“更难识别”为目的的调整；滚动步数上限只能更严。
- 重试、冷却、等待一律用 `pacing.jitter`／`lognormal`，必须有上限；数值用 spec 里的。
- 新事件文字同步 `daily_report.EVENT_RULES` 与 `tests/test_daily_report.py`；需要管理员处理的状态在 `attention.reconcile` 生成待办并自动关闭；中文写清发生了什么、做了什么、要不要人处理。
- 跟随所在文件既有紧凑单行写法，不重排无关代码，不新增依赖。
- 每个任务：先写失败的复现测试（测试名或注释写明日期与现场）→ 实现 → 跑相关测试文件 → 跑全量与 ruff → 提交（英文祈使句标题 + 正文写根因与影响，不加署名行）。不运行 docker、不调用线上服务、不推送。

## Review Focus

- 错误类型重构后，“暂停整单 / 只放下一条 / 看护可否重启 / 待办文字”与重构前完全一致（除非 spec 明确改变）。
- 列表缓存过时：发送、跳转、刷新后必须作废；任何发送前都在页面上重新核验。
- 每天一次重载的记录跨重启保留；第二次对不上走放下与退避，不形成循环。
- 模型重试不会触发重复发送；重试有上限，到上限生成待办并自动关闭。

---

### Task 1: 带类型的错误（spec E）

**Files:** Modify `cloakup/autopilot.py`（三处关键词判断）、`cloakup/workbench.py`（`error_needs_admin` 等）、`cloakup/access.py`、`cloakup/selection_recovery.py`、`cloakup/attention.py`、错误产生处（`boss_chat.py`、`boss_contact.py` 等抛 `SourcingError` 的页面级位置）；Test 对应测试文件

- [ ] 测试：页面级错误（登录失效、平台验证、风险提示、未发送草稿、页面换了）带类型后仍暂停整单、看护不重启；单条级错误只放下一条；没有类型的旧错误按现有关键词表处理并写一条过渡日志。行为与重构前一致。
- [ ] 实现、全量测试与 ruff、提交。

### Task 2: 一轮只读一次列表、滚动只做一遍（spec A、B）

**Files:** Modify `cloakup/boss_chat.py`（`open_menu`、`include_chat_rows`、`_reveal`、`open_conversation`、`select_chat_row`）、`cloakup/autopilot.py`（`run_account_executor`、`sync_and_follow`）；Test `tests/test_boss_chat.py`、`tests/test_selection_sync.py` 等

- [ ] 测试：一轮里多个岗位只调用一次列表读取；需要滚出来的目标合并后只滚一遍；`open_conversation`／`select_chat_row` 复用位置不再从顶部重滚；每次扫描最多 20 步、每步走节奏控制；发送、跳转、刷新后缓存作废；发送前仍逐条核验。
- [ ] 实现、全量测试与 ruff、提交。

### Task 3: 每条会话每天最多整页重载一次、首聊复用招呼语缓存（spec C、D）

**Files:** Modify `cloakup/boss_chat.py`（`refresh_chat_list` 调用处）、`cloakup/autopilot.py`（首聊前 `_boss_greeting=None`）、`cloakup/boss_recommend.py`；Test 对应测试文件

- [ ] 测试：同一会话当天第二次对不上不再整页重载，按单条问题放下；次日允许再重载一次；记录跨重启保留。首聊前不再清掉未过期的招呼语缓存；过期、岗位变化或上次写入失败时重读。
- [ ] 实现、全量测试与 ruff、提交。

### Task 4: 模型偶发失败先自动重试（spec F）

**Files:** Modify `cloakup/decision_runtime.py`（连续等待挂起）、规划请求所在模块（`task_planning.py`／`workbench.py`）、`cloakup/platform.py`（快速测试）、`cloakup/attention.py`；Test 对应测试文件

- [ ] 测试：Harness 连续选“等待”按挂起退避继续，同一候选人连续挂起满 6 次才生成待办；规划请求失败自动重试 2 次（约 jitter(600)、jitter(1800)），都失败才生成待办；快速测试“模型网关响应”失败自动只重跑一次。重试不触发任何发送。
- [ ] 实现、同步 `EVENT_RULES`、全量测试与 ruff、提交。

### 收尾（控制方执行）

- [ ] 整体复审与一次修正。
- [ ] 更新 `CLAUDE.md`（约束 5、补充说明）。
- [ ] 上线（手动发布一次）并核对日志。
