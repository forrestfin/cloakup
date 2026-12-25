# BOSS 登录失效后的恢复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans（管理员已回复“按这个做”，在当前会话直接执行）。

**Goal:** BOSS 登录失效、要求验证或出现一般风险提示后，系统停下等管理员恢复，恢复后低速到次日 24 点。

**Architecture:** 新模块 `account_incident.py` 管账号级记录（`account_incident/boss`）；停下和“只能管理员恢复”复用平台风险提示这条路（成员记录 `platform_risk`，新级别 `access`）；低速上限在 `account_execution` 取最小值。

**Tech Stack:** Python 3.12、pytest、ruff。不新增依赖。

**Spec:** `docs/superpowers/specs/2026-12-24-boss-access-recovery-design.md`

## Global Constraints

- 只对 BOSS 生效；猎聘行为不变（人工停机除外）。
- 低速：每小时 20 次、每天 100 次页面操作，每小时 4 次整页跳转、5 屏滚动；最近 10 分钟满 10 次不开下一个会话、不开下一轮；不首聊。
- 冷静期：距上一次异常不到 7×24 小时再发生，停到 D+4 日 0 点（上海时间）。
- 页面空白：每次只刷新 1 次，每天最多 3 次，2 小时后复查 1 次，每天最多自动恢复 1 次。
- 不改 `prompts.py`、`greeting_policy.py`、`communication_policy.py`、`conversation_semantics.py`、`decision_runtime.py`、`autonomy.py`、`page_advisor.py`；不改任何给候选人的话术。
- 事件文字同步 `daily_report.EVENT_RULES`；需要管理员处理的状态进 `attention.reconcile` 并能自动关闭。

## 与设计的一处实现差别

设计写“由 `Workbench.observe` 抛出页面级错误”。实际抛 `PlatformRiskNotice`（文字为“登录失效”“要求人工验证”，级别 `access`）：它不是 `SourcingError`，中途只放下单条会话的容错吞不掉它，风险提示已有的停止点全部自动生效。行为与设计一致。从没登录过、或交接后等新账号登录时不算异常，仍抛页面级错误，走原来的只读检查。

## Review Focus

- 低速期第一轮只读要核验的会话很多：10 分钟节奏要原地等，不能抛错重来，否则永远做不完第一轮。
- 登录页被 `boss_chat`、代办、环境检查等别的路径先看到：同样停下、只记一次。
- 更新前已经因登录失效暂停的任务：更新后不能被系统自动恢复。
- 交接账号：登录失效不能反过来挡住“交接账号”。
- 低速期滚动用完：会话当作“这轮没找到”，不报错、不计恢复失败。

---

### Task 1: 账号异常记录 `cloakup/account_incident.py`

**Files:** Create `cloakup/account_incident.py`；Modify `cloakup/access.py`（`risk_level`、`cooldown_end`、`cooldown_text`）、`cloakup/agent_workspace.py`（共用执行文件清单）；Test `tests/test_account_incident.py`

**Produces:** `note(db, kind, *, now=None, counted=True) -> dict`（`fresh` 表示新的一次）、`resumed(db, now=None)`、`close(db, now=None) -> dict|None`、`current(db) -> dict`、`limited(db, now=None) -> bool`、`cooldown_until(db) -> float|None`、`ever_logged_in(db)`；`access.ACCESS_NOTICES = {'登录失效': 'login_required', '要求人工验证': 'verification_required'}`，这两个文字的 `risk_level` 为 `'access'`。

- [ ] 测试：同一次重复记只算一次；`close` 要先 `resumed` 且其后没有再看到；低速到次日 24 点；第 6 天再发生有冷静期、第 8 天没有；硬风控打开的记录不算次数；冷静期文字与反自动化警告不同
- [ ] 看测试失败 → 实现 → 通过 → 提交

### Task 2: 停下与人工恢复

**Files:** Modify `cloakup/workbench.py`、`cloakup/autopilot.py`、`cloakup/browser_errands.py`、`cloakup/platform.py`、`cloakup/account_handover.py`、`cloakup/attention.py`；Test `tests/test_boss_access_recovery.py`、`tests/test_access.py`

**Consumes:** Task 1。**Produces:** `Workbench.access_problem_stop(job, code) -> bool`（算异常并已停下为真）、`Workbench.incident_round_done(platform)`。

- [ ] 测试（设计 §6 的 1、2、5、6）：运行中看到登录页即结束；定时检查、重启、自动发布、自动重启都不恢复；管理员恢复后第一轮只读；点早了仍是同一次；第二个任务恢复不重新计时；级别当场回 L1；从没登录过的环境走原来的检查；更新前留下的登录暂停不自动恢复
- [ ] 看测试失败 → 实现，删除 `wait_for_access`、`check_access`、`access_observation` 及其测试 → 通过 → 提交

### Task 3: 低速两天

**Files:** Modify `cloakup/account_execution.py`、`cloakup/autopilot.py`、`cloakup/boss_chat.py`、`cloakup/today.py`、`cloakup/workbench.py`；Test `tests/test_low_speed.py`

**Produces:** `AccountExecution.scroll_room(env=…) -> bool`、`burst_until(now=None, env=…) -> float|None`；`round_availability` 新状态 `action_budget_burst`。

- [ ] 测试（设计 §6 的 3、4）：三项上限、第三天 0 点恢复、重启不变、调高级别无效；第 6 屏不滚也不报错；满 10 次不开下一个会话、等到点再开；不开首聊；漏掉的来信不滚动补找
- [ ] 看测试失败 → 实现 → 通过 → 提交

### Task 4: 页面空白

**Files:** Modify `cloakup/page_health.py`、`cloakup/selection_recovery.py`、`cloakup/autopilot.py`、`cloakup/workbench.py`、`cloakup/sourcing.py`、`cloakup/boss_chat.py`、`cloakup/boss_recommend.py`、`cloakup/boss_jobs.py`、`cloakup/attention.py`；Test `tests/test_page_blank.py`、`tests/test_page_health.py`

**Produces:** 页面级错误码 `page_blank`；`autopilot.recheck_blank_pause(manager, job, session)`；记录 `page_blank/boss`。

- [ ] 测试（设计 §6 的 7）：沟通页、推荐页各只刷新 1 次并暂停任务；2 小时内不看，到点看出问题的那一页；恢复正常自动继续，第二次当天空白等管理员；当天刷新不超过 3 次；复查时看到登录页改按账号异常
- [ ] 看测试失败 → 实现 → 通过 → 提交

### Task 5: 人工停机与浏览器版本

**Files:** Modify `scripts/windows_run.py`、`scripts/windows_up.py`、`compose.yaml`、`cloakup/workbench.py`、`cloakup/attention.py`；Test `tests/test_windows_launcher.py`、`tests/test_boss_access_recovery.py`

**Produces:** `data/launcher/manual_stop.json`；`windows_up.py` 在 `stop` 里写 `update`；状态原因 `manual_stop`。

- [ ] 测试（设计 §6 的 8）：建 `stop` 留下标记；`update` 不留；已有标记时更新不清除；启动后 BOSS、猎聘任务都保持暂停并有待办；`CLOAKBROWSER_AUTO_UPDATE` 默认 `false` 且显式值优先；启动浏览器记版本号
- [ ] 看测试失败 → 实现 → 通过 → 提交

### Task 6: 日报与文档

**Files:** Modify `cloakup/daily_report.py`、`cloakup/platform_report.py`、`CLAUDE.md`、`docs/robot-behaviour-measures.md`、`docs/windows-install.md`；Test `tests/test_daily_report.py`、`tests/test_platform_report.py`

- [ ] 测试：新事件文字各有归类；平台日报写明当天异常和低速期
- [ ] 实现 → 全量单测与 ruff → 整个分支复查 → 开 PR
