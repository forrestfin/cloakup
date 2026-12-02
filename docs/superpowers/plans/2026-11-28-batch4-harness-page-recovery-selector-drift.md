# 第四批：恢复顾问与页面定位登记 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 页面定位集中登记并能发现失效；固定自愈用尽时，Harness 看一份只含页面结构的快照，在只读导航动作里选一步帮助恢复；读取类定位失效时由 Harness 提议、经三轮只读校验后自动换上。

**Architecture:** 先做纯本机的定位登记与失效检测（`boss_selectors.py`），再做结构快照与恢复顾问（`page_advisor.py`，挂在 `page_health` 自愈用尽之后），最后做读取类定位的候选替换（复用快照与顾问的模型调用）。

**Tech Stack:** Python 3.12，`.venv/bin/python -m pytest`，`.venv/bin/ruff check .`，`pacing.jitter`。

**Spec:** `docs/superpowers/specs/2026-11-28-batch4-harness-page-recovery-selector-drift-design.md`（先读它；管理员已确认两项决定）

## Global Constraints

- 读 `CLAUDE.md`：最高准则、不能破坏的约束 1–10、代码规范、禁止事项、补充说明中前三批规则全部适用。
- 送给模型的页面结构快照只含：地址路径、页面标题、导航与菜单项目名、可见弹窗标题与按钮名、主要区域标签与角色，每项 ≤20 字；整块排除候选人区域（`page_health.MENU_SKIP`／`CANDIDATE_AREAS`）、沟通列表行、消息区、简历与详情内嵌页、输入框与可编辑区；再过 `redact`，含数字串或疑似身份信息的项目丢弃。快照是独立调用，不进 Harness 决策载荷；快照本身只存本机。
- 登录表单、验证码、风险提示、未发送草稿的页面：不生成快照、不调用顾问，照旧按前几批的停止规则处理。
- 顾问只能从程序给定的只读导航动作里选：重载、后退、点已登记的导航菜单项、关闭按钮名为“关闭/取消/我知道了/×”且弹窗文字不含“发送/确认/提交/删除/支付”的弹窗、等待、放弃。执行前程序再次核对；执行走节奏控制并计入操作预算。每次事故最多 3 步，每天最多 6 次事故。
- 发送类定位（输入框、发送按钮、会话头部身份核验、确认弹窗按钮）永不自动替换；失效按页面级问题暂停并生成待办。读取类定位的候选需连续 3 轮只读校验通过才正式启用。
- 不新增发给候选人的消息或话术；不做以“更难识别”为目的的调整。
- 新 `page_advisor.py` 含给模型的提示词，加入 `agent_workspace.WORDING_FILES`（不自动发布）。
- 新事件文字同步 `daily_report.EVENT_RULES` 与测试；待办由 `attention.reconcile` 从真实状态生成并自动关闭；中文写清发生了什么、做了什么、要不要人处理。
- 紧凑单行写法，不重排无关代码，不新增依赖。每个任务 TDD、全量测试与 ruff、提交（英文祈使句标题 + 根因与影响，无署名行）。不运行 docker、不调用线上服务、不推送。

## Review Focus

- 快照里绝不能出现候选人姓名、会话内容、联系方式、简历内容；任何候选人区域都被整块排除。
- 顾问不能触发任何写平台的动作；所选元素必须在快照里且在允许名单内。
- 发送类定位不会被替换；候选替换不能让发送前核验失效。
- 顾问、替换与前三批的看护、风险停止、页面问题自动继续、预算之间不形成循环。

---

### Task 1: 页面定位登记与失效检测（spec B 前半）

**Files:** Create `cloakup/boss_selectors.py`；Modify `boss_chat.py`、`boss_recommend.py`、`boss_jobs.py`、`page_health.py`、`boss_contact.py`、`boss_resume.py`、`attention.py`、`daily_report.py`；Test `tests/test_boss_selectors.py` 等

- [ ] 测试：所有 BOSS 页面定位从登记表取用，每项有页面、用途分类（读取类／发送类）与不变量；在正确页面上命中 0 或违背不变量时记 `selector_drift`；同一项当天连续 3 次失效生成待办，恢复后自动关闭；发送类失效按页面级问题暂停。现有行为与选择器写法不变。
- [ ] 实现、全量测试与 ruff、提交。

### Task 2: 结构快照与恢复顾问（spec A）

**Files:** Create `cloakup/page_advisor.py`；Modify `cloakup/page_health.py`、`cloakup/autopilot.py`、`cloakup/agent_workspace.py`（WORDING_FILES）、`cloakup/attention.py`、`cloakup/daily_report.py`；Test `tests/test_page_advisor.py` 等

- [ ] 测试：快照只含允许字段、长度上限、候选人区域整块排除、`redact` 后无身份信息；登录/验证码/风险提示/草稿页面不生成快照不调用模型；模型输出不在动作菜单或元素不在快照时拒绝执行；每次最多 3 步、每天 6 次；执行后复查；用尽或放弃时按现有规则暂停并生成附带判断与快照摘要的待办。
- [ ] 实现、同步 `EVENT_RULES`、全量测试与 ruff、提交。

### Task 3: 读取类定位的候选替换（spec B 后半）

**Files:** Modify `cloakup/boss_selectors.py`、`cloakup/page_advisor.py`、`cloakup/attention.py`；Test 对应测试文件

- [ ] 测试：读取类定位失效时请模型基于结构骨架提议替代写法；只读校验命中数与不变量；连续 3 轮通过才正式启用并留记录与提示；任一轮失败作废；发送类永不进入替换；替换记录跨重启保留。
- [ ] 实现、全量测试与 ruff、提交。

### 收尾（控制方执行）

- [ ] 整体复审与一次修正。
- [ ] 更新 `CLAUDE.md`（约束 7、补充说明）。
- [ ] 上线（手动发布一次）并核对日志。
