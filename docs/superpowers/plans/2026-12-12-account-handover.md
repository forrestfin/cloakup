# 招聘账号交接 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 管理员在执行环境卡片上点一次“交接账号”，系统把旧账号的登录资料存档、按账号的状态清零、旧候选人标为已交接，之后引导新账号登录、重新绑定岗位、自动验收发布（不自动恢复任务）。

**Architecture:** 新模块 `cloakup/account_handover.py` 放纯数据部分（判断函数、拒绝条件、标记与清理、存档与恢复）；`workbench.py` 放流程编排（暂停、等安全点、关浏览器、改名目录、接口、状态）；计数、执行器门槛、待办、首聊防重、发布门槛各在原文件里改一处公共判断。页面改 `web/platform.js`（环境卡片）与岗位页。

**Tech Stack:** Python 3.12，pytest，原生 JS（node 跑页面测试，见 `tests/test_web_platform.py`）。

**Spec:** `docs/superpowers/specs/2026-12-12-account-handover-design.md`（必读；本计划按它的 §编号引用）

## Global Constraints

- 只用 `.venv/bin/python`；每个任务结束跑 `.venv/bin/python -m pytest tests -q` 与 `.venv/bin/ruff check .`，一个任务一个提交，提交信息英文祈使句标题 + 正文写清原因与影响，不加署名行。
- 跟随所在文件既有写法（紧凑单行），面向管理员的文字用中文，说清“发生了什么、做了什么、要不要人处理”。
- 平台风控记录（`platform_risk_cooldown/*`、成员 `platform_risk`、风险历史）交接时不读写、不清。
- 交接不改 `delivery_unknown`／`awaiting_verification`／`admin_pending` 的状态值，只加 `handed_over=True`；不重发任何消息。
- 只改名、不删除、不复制 `data/profiles/<平台>`；存档目录名 `<平台>.handed-over-<YYYYMMDD-HHMMSS>`，回滚时新账号目录改名 `<平台>.rejected-<YYYYMMDD-HHMMSS>`。
- 交接不自动恢复任何任务；“管理员暂停永不自动恢复”不破例。
- 候选人身份不进模型、不进日志：日志只记岗位编号、候选人编号、条数、命中方式。
- 会暂停任务、改变执行阶段的路径写 `logbook.log('state', type='account_handover', step=…, actor=…, reason=…)`；需要人处理的状态在 `attention.reconcile` 生成待办并自动关闭。
- 等待与重试用 `pacing.jitter`，必须有上限。
- 改 `autopilot.py`、`workbench.py` 的事件文字时同步 `daily_report.EVENT_RULES` 与 `tests/test_daily_report.py`。
- 测试名带 `_12_12` 后缀。

## Review Focus

1. 服务在交接进行中重启（目录已改名、库还没写）：重启后按交接记录状态继续写库或如实报 `aborted`，不能停在半途且页面显示正常。→ Task 4 测试 `test_restart_after_rename_finishes_the_database_step_12_12`。
2. 交接后同一位旧候选人主动给新账号来信：照常回复、计入新账号当天条数，但仍不被首聊。→ Task 1 测试 `test_new_message_to_a_handed_over_person_counts_12_12`、Task 6 测试 `test_handed_over_person_who_writes_in_is_still_not_first_contacted_12_12`。
3. 猎聘首聊记录 `sent` 但“我发起的”一直没对上的旧记录：交接后不再参与对会话、不再生成 `liepin_first_contact_unmatched` 待办。→ Task 5 测试 `test_handed_over_first_contact_records_leave_matching_and_todos_12_12`。
4. 回滚时新账号已经有发件占位：拒绝回滚并说明原因，什么都不改。→ Task 4 测试 `test_rollback_refused_after_new_account_wrote_12_12`。
5. 两个平台互不影响：交接猎聘不动 BOSS 的计数、岗位、候选人、浏览器。→ Task 3 测试 `test_handover_leaves_the_other_platform_untouched_12_12`。

---

### Task 1: 已交接判断与计数过滤（§5.6）

**Files:**
- Create: `cloakup/account_handover.py`
- Modify: `cloakup/job_quota.py`（`attempted_on`、`hour_attempts.counted`、`latest_attempt_at`、`views_by_case`）、`cloakup/followup.py:51`（`chase_times`）、`cloakup/autopilot.py:354`（每位候选人每天消息数）
- Test: `tests/test_account_handover.py`

**Interfaces:**
- Produces:
  - `account_handover.handed_over(message: dict) -> bool`：`message.get('handed_over') is True`
  - `account_handover.case_handover_at(case: dict) -> float | None`：`(case.get('account_handover') or {}).get('at')`
  - 文档种类常量 `KIND='account_handover'`、`CURRENT='account_handover_current'`；`current(db, platform) -> dict | None`（读 `CURRENT/<平台>` 指向的记录）

- [ ] **Step 1: 写失败测试**：`test_handed_over_messages_leave_daily_hour_latest_and_chase_counts_12_12`——构造猎聘岗位，一条今天的首聊占位带 `handed_over=True`、一条不带；断言 `autopilot.daily_attempts(store, 'first_contact', platform='liepin')==1`、`job_quota.usage_by_case`、`hour_attempts`、`latest_attempt_at`（返回不带标记那条的时间）、`followup.chase_times`（nudge 同理）都只算不带标记的。`test_views_after_handover_only_12_12`——岗位 `account_handover={'at':T}`，两位候选人 `profile_reviewed_at` 分别为 T-60、T+60，同一天；`views_by_case` 为 1。`test_new_message_to_a_handed_over_person_counts_12_12`——同一候选人旧发件带标记、新发件不带，`daily_attempts` 为 1，且 autopilot 每位候选人每天消息数只算 1。
- [ ] **Step 2: 运行确认失败**：`.venv/bin/python -m pytest tests/test_account_handover.py -q`
- [ ] **Step 3: 实现**：上述函数与五处过滤（在 `attempted_on` 开头、`counted` 开头、`latest_attempt_at` 条件、`chase_times` 条件、autopilot 每天消息数里加 `not handed_over(m)`；`views_by_case` 跳过 `profile_reviewed_at < case_handover_at(case)` 的）。
- [ ] **Step 4: 运行确认通过，跑全量与 ruff**
- [ ] **Step 5: 提交** `Exclude handed-over messages from account counts`

### Task 2: 拒绝条件（§5.2）

**Files:**
- Modify: `cloakup/account_handover.py`
- Test: `tests/test_account_handover.py`

**Interfaces:**
- Consumes: `access.cooldown_end(db, platform=…)`、`autopilot.risk_notice_holds_outreach(member)`、`autopilot._resume_offer_pending(person, platform)`、`resume_archive.archive_pending(person)`、`account_execution.members(env)`、`sourcing_platform.busy_on`
- Produces: `refusals(manager, platform: str, *, abandon_resumes: bool=False, now: float|None=None) -> list[dict]`，每项 `{'code': str, 'text': str, 'count': int|None}`；code 取值固定为：`test_running`、`auto_release_running`、`environment_check_running`、`risk_cooldown`、`risk_suspect`、`risk_hold`、`sending`、`manual_takeover`、`handover_open`、`resumes_pending`。`pending_resumes(store, platform) -> list[tuple[case_id, candidate_id]]`（`_resume_offer_pending`、`archive_pending`、`resume_archives` 里 `status=='failed'` 的任一）。

- [ ] **Step 1: 写失败测试**：`test_refusals_name_each_blocking_condition_12_12`（参数化，逐个造出上面 10 种情况，断言返回的 code 恰为那一个）；`test_abandon_resumes_drops_only_the_resume_refusal_12_12`；`test_refusals_ignore_the_other_platform_12_12`（BOSS 的 sending、冷静期不挡猎聘交接）。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 确认通过、全量、ruff**
- [ ] **Step 5: 提交** `List the conditions that refuse an account handover`

### Task 3: 标记、清理、存档快照与恢复（§5.5，§5.9 的库内部分）

**Files:**
- Modify: `cloakup/account_handover.py`
- Test: `tests/test_account_handover.py`

**Interfaces:**
- Produces:
  - `plan_counts(manager, platform) -> dict`：确认框的数字 `{'tasks', 'jobs', 'candidates', 'open_items', 'pending_resumes', 'counters': [文档种类]}`
  - `apply(manager, platform: str, handover_id: str, now: float) -> dict`：返回快照 `{'docs': {kind: {id: 原文档}}, 'cases': {case_id: 原岗位整份}}`，并完成 §5.5 全部改写
  - `restore(manager, snapshot: dict) -> None`：把快照里的文档与岗位写回（岗位按快照整份写回，带当前修订号）
- 删除的文档按 §5.5 列表；`chat_import_job_<平台>`、`chat_reload_day`（BOSS）／`chat_reload_day_liepin`（猎聘）按种类列出后逐个删；`greeting_readiness` 只删本平台岗位的（id 为 `sha256(task_id:case_id)[:32]`，用 `greeting_policy` 里现成的取 id 函数）；该平台未完成的 `browser_errand` 标失败，原因“账号已交接”。
- 候选人改写（凡有 `conversation`、有任何发件、或有首聊记录）：加 `account_handover={'at':now,'id':handover_id}`；`conversation`→`handed_over_conversation`；`draft`/`approved` 发件→`status='stale'`；其余发件加 `handed_over=True`；`followup_state={'state':'exhausted', 'reason':'account_handover', …}`（沿用 `followup_state` 现有字段格式）。
- 岗位：`case['account_handover']={'at':now,'id':handover_id}`；猎聘 `platform_job`→`handed_over_platform_job`；BOSS `handed_over_job_url=job['url']`、`needs_rebind=True`（猎聘也写 `needs_rebind=True`，统一由它判断）。

- [ ] **Step 1: 写失败测试**：`test_apply_marks_candidates_unbinds_jobs_and_deletes_account_docs_12_12`（猎聘、BOSS 各一个参数）；`test_apply_keeps_risk_cooldown_and_resume_files_12_12`；`test_restore_puts_everything_back_12_12`（apply 后 restore，岗位与文档与 apply 前逐字段相等，修订号可不同）；`test_handover_leaves_the_other_platform_untouched_12_12`。
- [ ] **Step 2: 确认失败** → **Step 3: 实现**（写库用一个 `put_batch`；单批过大时分批，但交接记录在全部写完前不进入 `waiting_login`，见 Task 4）→ **Step 4: 确认通过、全量、ruff**
- [ ] **Step 5: 提交** `Mark old-account candidates and clear account counters on handover`

### Task 4: 交接流程、回滚与接口（§5.1、§5.3、§5.4、§5.8 完成判断、§5.9）

**Files:**
- Modify: `cloakup/workbench.py`（新增方法与路由；把 `release_browser_seat` 里关浏览器的部分抽成按平台的 `close_platform_browser(platform)`，原 BOSS 释放席位改调它）、`cloakup/account_handover.py`
- Test: `tests/test_account_handover_flow.py`

**Interfaces:**
- Consumes: Task 2 `refusals`、Task 3 `plan_counts`/`apply`/`restore`
- Produces:
  - `Workbench.account_handover_preview(env_id) -> {'refusals': [...], 'counts': {...}}`，路由 `GET /api/account-envs/<env>/handover`
  - `async Workbench.start_account_handover(env_id, body) -> dict`，路由 `POST /api/account-envs/<env>/handover`，body `{'confirm': True, 'abandon_resumes': bool}`；`confirm` 不为真报 400
  - `async Workbench.rollback_account_handover(env_id) -> dict`，路由 `POST /api/account-envs/<env>/handover/rollback`
  - `Workbench.resume_account_handovers()`：启动时调用，把 `preparing`/`archived` 的记录做完或标 `aborted`
  - `Workbench.note_platform_login_ok(platform)`：登录检查通过的地方调用，`waiting_login`→`done`
  - `/api/state` 新字段 `account_handovers: {env_id: 记录}`
  - 等执行器退出上限 `HANDOVER_EXECUTOR_WAIT=600` 秒（每次查间隔用 `pacing.jitter`）
- 拒绝条件查两次：收到请求时，以及暂停任务、等到安全点之后真正改名之前；第二次有拒绝就恢复原样（任务保持暂停并说明），记 `aborted`。
- 回滚前提“新账号还没写平台”：交接时间之后本平台没有任何发件占位（`claimed_at` ≥ 交接时间）与新的首聊记录。
- 改名用 `os.replace`；捕获 `OSError` → `aborted`，`error` 写异常文字；快照写 `data/account_handover/<编号>/snapshot.json`，写失败把目录改回。

- [ ] **Step 1: 写失败测试**：`test_handover_pauses_tasks_closes_browser_archives_and_waits_for_login_12_12`（用假浏览器与 tmp 目录，断言任务 `paused` 且历史 `actor='admin'`、`reason='account_handover'`、目录已改名、状态 `waiting_login`、日志有每一步）；`test_rename_failure_aborts_and_changes_nothing_12_12`（monkeypatch `os.replace` 抛 `PermissionError`）；`test_restart_after_rename_finishes_the_database_step_12_12`；`test_rollback_restores_profile_and_records_12_12`；`test_rollback_refused_after_new_account_wrote_12_12`；`test_login_ok_marks_handover_done_12_12`；`test_handover_endpoint_requires_confirm_and_token_12_12`。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 确认通过、全量、ruff**
- [ ] **Step 5: 提交** `Run the account handover flow from the workbench`

### Task 5: 执行器门槛、首聊对账与待办（§5.5 岗位与待办、§5.8 待办）

**Files:**
- Modify: `cloakup/account_execution.py`（`availability` 在岗位层面：`needs_rebind` → `{'allowed':False,'state':'needs_rebind','reason':'账号已交接，请在新账号里重新绑定职位',…}`）、`cloakup/liepin_contact.py`（对“我发起的”与未对上判断跳过 `handed_over` 的首聊记录）、`cloakup/attention.py`
- Test: `tests/test_account_handover.py`、`tests/test_attention.py`

**Interfaces:**
- 待办 kind：`account_rebind`（每岗位一条，`needs_rebind` 为真时存在）、`account_handover_login`（记录 `waiting_login` 时存在）、`account_handover_resumes`（`abandon_resumes` 交接时列出岗位与候选人编号，管理员关闭）、`account_handover_failed`（`aborted` 时存在，下一次交接开始或管理员关闭后消失）。前两种加入 `AUTO_CLOSE_ONLY`。
- 候选人层面的待办（回执不明、待回复、首聊未对上、简历未能归档等）对 `handed_over` 发件与带 `handed_over_conversation` 且无 `conversation` 的候选人不生成。

- [ ] **Step 1: 写失败测试**：`test_unbound_job_after_handover_is_skipped_not_paused_12_12`；`test_handed_over_first_contact_records_leave_matching_and_todos_12_12`；`test_handover_todos_open_and_close_with_state_12_12`；`test_candidate_todos_disappear_for_handed_over_people_12_12`。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 确认通过、全量、ruff**
- [ ] **Step 5: 提交** `Skip unbound jobs and old-account items after a handover`

### Task 6: 旧账号联系过的人不再首聊（§5.7）

**Files:**
- Modify: `cloakup/account_handover.py`、`cloakup/autopilot.py`（首聊挑卡片处约 1741 行：开详情前；打开详情、Harness 决定联系之后、起草首聊之前）
- Test: `tests/test_account_handover.py`

**Interfaces:**
- Produces:
  - `handed_over_people(store, platform) -> list[dict]`：本平台所有带 `account_handover` 的候选人
  - `card_seen(people, geek_id: str) -> bool`：编号（去掉平台前缀后）相同
  - `same_person(people, platform: str, profile: dict) -> bool`：BOSS 用 `autopilot.professional_identity_matches`（把旧候选人资料当作 `profile`、新资料组成 `identity={'receiver': 新称呼, 'header': 新工作经历}` 的方向，二者任一方向对上即算）；猎聘：脱敏称呼首字相同，且 `liepin_contact.traits` 两边都读到的项里至少一项、`_traits_differ` 为假
- 命中记 `log('action', type='handed_over_contact', platform=…, case_id=…, candidate_id=…, by='card'|'profile', actor='executor')`，卡片命中的跳过原因文字“旧账号联系过”。

- [ ] **Step 1: 写失败测试**：`test_card_on_the_old_list_is_skipped_before_opening_12_12`；`test_boss_profile_match_blocks_first_contact_12_12`；`test_liepin_surname_and_traits_block_first_contact_12_12`（同首字、年龄差 1 → 拦；同首字、学历不同 → 不拦；同首字、两边都读不到任何项 → 不拦）；`test_handed_over_person_who_writes_in_is_still_not_first_contacted_12_12`；`test_old_list_covers_every_job_on_the_platform_12_12`。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 确认通过、全量、ruff**
- [ ] **Step 5: 提交** `Never first-contact people the handed-over account already reached`

### Task 7: 发布门槛、BOSS 重新绑定与交接后自动验收发布（§5.8）

**Files:**
- Modify: `cloakup/agent_workspace.py`（`publish` 在 `next_release` 记 `handover_id`：本平台 `account_handover_current` 的编号或 None；`assert_release_ready` 在已有检查之前：当前编号存在且与 `release.get('handover_id')` 不同 → `StartBlocked('账号已交接：请在新账号里重新绑定岗位，系统验收发布后再恢复任务','account_handover')`）、`cloakup/workbench.py`（BOSS 重新绑定路由与交接后的发布流程）、`cloakup/account_handover.py`、`cloakup/attention.py`（`StartBlocked` 新 code 的待办文字）
- Test: `tests/test_account_handover_release.py`

**Interfaces:**
- Produces:
  - `Workbench.rebind_boss_job(case_id, body)`，路由 `POST /api/cases/<id>/rebind`，body `{'encrypt_id': str}`：在 `boss_job_list/boss` 里找该职位，标题必须与岗位名称全等（不等报 400：“新账号的职位名称与岗位不同，请新建岗位”），只换 `case['job']['url']`（用 `boss.validate_job_url` 校验），去掉 `needs_rebind`，执行器空闲时生效（在跑就报“请等安全点”）；猎聘沿用现有绑定，绑定成功后同样去掉 `needs_rebind`。
  - `async Workbench.handover_release(task_id)`：本任务全部岗位 `needs_rebind` 都为假时由绑定处触发；草案 = 生效版本发布包，`sources[i]['job']` 换成当前岗位的 `job`；完整隔离验收、发布，最多试 2 次（与 `AUTO_RELEASE_MAX_ATTEMPTS` 同值），失败生成待办 `auto_release_failed`；**不调用恢复**；每步 `log('state', type='account_handover', step='release_…', actor='system')`。
- 发布后 `validated_cases` 包含全部岗位，`assert_release_ready` 不再抛。

- [ ] **Step 1: 写失败测试**：`test_release_before_handover_is_blocked_with_account_handover_code_12_12`；`test_boss_rebind_swaps_only_the_url_and_requires_same_title_12_12`；`test_last_rebind_triggers_validate_and_publish_without_resuming_12_12`（任务仍 `paused`）；`test_release_after_handover_carries_the_handover_id_12_12`。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 确认通过、全量、ruff**
- [ ] **Step 5: 提交** `Require a fresh validated release after an account handover`

### Task 8: 页面（§5.10）

**Files:**
- Modify: `cloakup/web/platform.js`（环境卡片约 86 行与点击处理约 203 行）、岗位页里 BOSS 岗位的“重新绑定”入口（`cloakup/web/platform.js` 中 `needs_rebind` 岗位）
- Test: `tests/test_web_platform.py`

**Interfaces:**
- Consumes: Task 4 的三个路由与 `state.account_handovers`，Task 7 的 `/api/cases/<id>/rebind`
- 卡片：按钮 `data-account-handover="<env>"`，有 `refusals` 时 `disabled` 并显示第一条 `text`；点击先 `GET` 预览，确认框列出 `counts` 各项与必须勾选的 `旧账号已交给他人，本机不再使用`，有 `resumes_pending` 时另显示可勾选的 `放弃这些简历，仍然交接`；进行中显示 `step`，其他任务按钮 `disabled`；`waiting_login` 显示 `登录态已存档 · 等待新账号登录`、`data-platform-login`（现有登录）与 `data-account-handover-rollback`。

- [ ] **Step 1: 写失败测试**（node）：`test_handover_button_disabled_with_reason_12_12`；`test_handover_confirm_posts_confirm_and_abandon_flag_12_12`；`test_waiting_login_card_offers_login_and_rollback_12_12`；`test_boss_job_needing_rebind_offers_rebind_12_12`。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 确认通过、全量、ruff**
- [ ] **Step 5: 提交** `Add the account handover controls to the environment card`

### Task 9: 日报、文档

**Files:**
- Modify: `cloakup/platform_report.py`（第一部分一行：`账号交接：<时间>，标记候选人 N 位，清零 <计数种类>`，来源是当天 `state` 日志 `account_handover` 的 `step='done'` 或 `waiting_login`）、`CLAUDE.md`（补充说明里加一条“账号交接”，写清 §2 反目标、拒绝条件、清什么不清什么、不自动恢复）、`docs/robot-behaviour-measures.md`（如有新的节奏相关取值则同步，否则不改）
- Test: `tests/test_platform_report.py`

- [ ] **Step 1: 写失败测试** `test_report_mentions_account_handover_12_12` → **Step 2–4** → **Step 5: 提交** `Report account handovers and document the rules`
