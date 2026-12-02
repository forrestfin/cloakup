# 猎聘第 3b 批：首聊与额度分级放开 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 猎聘执行器在详情页完成“立即沟通”开聊（先人工一次、后自动），接手系统发起的会话，首聊额度按平台分开并按级别表从每天 5 个放开到 50 个。

**Architecture:** 沿用 `autopilot.first_contact` 链路，猎聘的开聊页面动作放在新模块 `liepin_contact.py`（接口与 BOSS 的 `BossRecommendContact` 相同，由 `P.recommend.BossRecommendContact` 取到）；额度级别放在新模块 `outreach_level.py`，`job_quota`、`account_execution`、执行器循环都向它取当前平台的上限；“我发起的”标签读取并进 `liepin_chat`。

**Tech Stack:** Python 3.12、pytest、项目 `.venv`；不新增依赖。

**Spec:** `docs/superpowers/specs/2026-12-02-liepin-batch3b-first-contact-design.md`（以下称“设计”）；项目规则见 `CLAUDE.md`。

## Global Constraints

- 只用 `.venv/bin/python`；每个任务结束跑 `.venv/bin/python -m pytest tests -q` 与 `.venv/bin/ruff check .`，一任务一提交，提交信息英文祈使句、不加署名行。
- 不提交 `data/`、`.env*`、`.tmp_incident/`；不 `git add` `AGENTS.md` 和别人未跟踪的 `docs/superpowers` 文件；不用 git worktree；不推送。
- 跟随所在文件的紧凑写法，不顺手重排；面向管理员的文字用中文，说清发生了什么、做了什么、要不要人处理。
- 代码、正则、提示词里不写任何岗位或行业词（约束 8）；候选人身份不进模型载荷（约束 7）。
- BOSS 行为零变化：BOSS 每天首聊 8、每小时 2、每天看 24 份、页面操作 40／250、整页跳转 6 都不变，现有 BOSS 测试不许改断言。
- 永不点击：免费开聊、推荐窗里的全选与勾选框、“七天内不再提示”、修改打招呼语、去发职位、超级聊聊、推荐职位、索要附件、查看联系方式、继续沟通、搜索卡片上的立即沟通、批量查看、全选。
- 先核验再发送、发送先占位、送达以回执为准（拿不到记 `delivery_unknown`，不重发）；风险提示即停。
- 重试、等待用 `pacing.jitter`／`lognormal` 且有上限；会暂停任务、改变阶段或写平台的新路径写 `logbook.log`；需要管理员处理的状态在 `attention.reconcile` 生成待办并能自动关闭；改事件文字同步 `daily_report.EVENT_RULES` 与 `tests/test_daily_report.py`。
- 猎聘级别表（设计 6.2，原样）：

| 级别 | 每天首聊 | 每小时首聊 | 每天打开详情 | 每批最多详情 | 两批最少间隔（秒，jitter 中值） | 页面操作 每小时／每天 | 整页跳转 每小时 |
|---|---|---|---|---|---|---|---|
| 1 | 5 | 2 | 24 | 3 | 900 | 40／250 | 6 |
| 2 | 10 | 3 | 30 | 3 | 900 | 50／300 | 6 |
| 3 | 20 | 5 | 60 | 4 | 720 | 80／450 | 8 |
| 4 | 35 | 8 | 105 | 6 | 600 | 110／600 | 10 |
| 5 | 50 | 11 | 150 | 6 | 480 | 140／750 | 12 |

## Review Focus

1. 弹窗默认选中的招呼语不是岗位那条、而岗位那条也在列表里：必须点选岗位那条并复核，不能直接点“立即开聊”。（Task 4）
2. 点“立即开聊”后推荐窗晚到（超过等待次数才出现），下一位候选人的详情页上残留它：下一次点“立即沟通”前必须先认出并只点 × 关掉。（Task 4）
3. BOSS 当天已用 8 次首聊时，猎聘当天额度不受影响；反之亦然，含每小时计数与两批间隔。（Task 2）
4. 管理员代点后改了招呼语或选了别的职位：会话首条消息与记录不等时不接手、待办保持，7 天后作废。（Task 6）
5. 级别升到 2 以上后服务重启或跨天：级别不丢、不重复升级；当天没发出首聊时不升也不降。（Task 1、Task 7）

---

### Task 0（维护方亲自做，不派子代理）：执行时段内只读摸底

**Files:**
- Modify: `data/analysis/2026-11-30-liepin-page-recon.md`（加第 8 节；不提交）
- Create: `tests/fixtures/liepin/resume_actions.html`、`tests/fixtures/liepin/chat_initiated_tab.html`（脱敏骨架，可提交）

- [ ] 管理员同意后暂停猎聘任务；`POST /api/platform-probe` 只读采集设计第 5 节的四样：详情页按钮区、打招呼语列表与“按职位设置”、首页“主动沟通”数字、沟通页“我发起的”标签下的行。不点任何写入按钮；详情复用演练看过的人。
- [ ] 把结论写进摸底文档第 8 节：按钮区定位、“我发起的”行结构与“新招呼”是否相同、额度数字含义；骨架去掉姓名与文字后存成上面两个 fixture。
- [ ] 恢复猎聘任务。时段外或管理员没空时本任务可后置：Task 1–3 不依赖它；Task 4、6 先用合成骨架（标“待核实”），摸底后在各自任务的修正提交里替换。

### Task 1：`outreach_level.py` 级别表与升降级

**Files:**
- Create: `cloakup/outreach_level.py`
- Test: `tests/test_outreach_level.py`

**Interfaces:**
- Produces:
  - `LEVELS: dict[str, tuple[Level,...]]`，只有 `'liepin'` 一项，5 级，字段 `daily, hourly, views, batch_reviews, batch_gap, actions_hour, actions_day, navigations_hour`（值取 Global Constraints 的表）。
  - `current(db, platform:str) -> int|None`：没有级别表的平台（BOSS）返回 None；猎聘没记录时返回 1。存库文档 `kind='outreach_level'`、`id=<platform>`，字段 `level, locked(bool), since_day, last_evaluated_day, history(list，最多 30 条)`。
  - `limits(db, platform:str) -> Level|None`：当前级别那一行；BOSS 返回 None。
  - `evaluate(db, platform:str, day:str, facts:dict) -> dict`：`facts={'risk':bool,'paused':bool,'unknown':int,'sent':int,'prev_unknown':int}`；返回 `{'from':int,'to':int,'reason':str}` 并存库、写 `logbook.log('state',type='outreach_level',platform=…,actor='system',reason=…)`。规则（设计 6.3）：同一 `day` 只评一次；`locked` 时不升；`risk` → 不升（退回 1 由 `reset` 做）；`sent==0` → 不变（reason `no_outreach`）；`unknown>1 and prev_unknown>1` → 退一级（下限 1，reason `delivery_unknown_two_days`）；`not paused and unknown<=1 and sent>=1` → 升一级（上限 5，reason `clean_day`）；其余不变。
  - `reset(db, platform, reason:str) -> None`：级别回 1，写日志。
  - `set_level(db, platform, level:int|None, locked:bool|None) -> dict`：管理员只能调到不高于当前的级别或加解锁；表外值抛 `ValueError('级别只能在 1 到 5 之间，且不能调高')`。

- [ ] **Step 1: 写失败测试**（内存假 `db`：`get` 找不到抛 `FileNotFoundError`，与 `storage.Database` 一致）

```python
def test_boss_has_no_level_and_liepin_starts_at_one(db):
    assert outreach_level.current(db,'boss') is None and outreach_level.limits(db,'boss') is None
    assert outreach_level.current(db,'liepin')==1
    lv=outreach_level.limits(db,'liepin');assert (lv.daily,lv.hourly,lv.views,lv.batch_reviews,lv.batch_gap,lv.actions_hour,lv.actions_day,lv.navigations_hour)==(5,2,24,3,900,40,250,6)
def test_level_five_matches_the_platform_quota(db):
    assert outreach_level.LEVELS['liepin'][4].daily==50 and [l.daily for l in outreach_level.LEVELS['liepin']]==[5,10,20,35,50]
def test_clean_day_promotes_once(db):
    f={'risk':False,'paused':False,'unknown':1,'sent':3,'prev_unknown':0}
    assert outreach_level.evaluate(db,'liepin','2026-12-03',f)['to']==2
    assert outreach_level.evaluate(db,'liepin','2026-12-03',f)['to']==2   # 12-02 Review Focus 5：同一天重复评不再升
def test_day_without_outreach_keeps_level(db):
    assert outreach_level.evaluate(db,'liepin','2026-12-03',{'risk':False,'paused':False,'unknown':0,'sent':0,'prev_unknown':0})['to']==1
def test_two_days_of_unknown_receipts_demote(db):
    outreach_level.evaluate(db,'liepin','2026-12-03',{'risk':False,'paused':False,'unknown':0,'sent':2,'prev_unknown':0})
    assert outreach_level.evaluate(db,'liepin','2026-12-04',{'risk':False,'paused':False,'unknown':2,'sent':2,'prev_unknown':2})['to']==1
def test_risk_or_pause_or_lock_blocks_promotion_and_reset_returns_to_one(db): ...
def test_admin_can_only_lower_or_lock(db):
    with pytest.raises(ValueError):outreach_level.set_level(db,'liepin',3,None)
```

- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_outreach_level.py -q` → FAIL（模块不存在）
- [ ] **Step 3:** 实现 `cloakup/outreach_level.py`（`Level` 用 `NamedTuple`；模块头注释写明 12-02 管理员决定与“只能更严”）
- [ ] **Step 4:** 同一命令 → PASS；全量与 ruff
- [ ] **Step 5:** 提交 `Add staged first-contact levels for Liepin`

### Task 2：首聊计数与上限按平台分开，接上级别

**Files:**
- Modify: `cloakup/job_quota.py`（`account_exhausted`、`allowed`、`task_target`、`hour_attempts`、`latest_attempt_at`、`views_remaining`、`task_quota`）、`cloakup/autopilot.py`（`daily_attempts`、`_outreach_hour_cap`、执行器开聊段的 `outreach_clock`／`gap_until`、`FIRST_CONTACT_REVIEWS_PER_BATCH` 的使用处、`REHEARSAL_PROFILES` 不动）、`cloakup/attention.py:825` 附近的当天首聊统计
- Test: `tests/test_job_quota.py`、`tests/test_autopilot.py`

**Interfaces:**
- Consumes: `outreach_level.limits(db, platform)`。
- Produces:
  - `autopilot.daily_attempts(store, intent=None, day=None, *, platform=None)`：`platform` 给出时只数该平台的岗位（岗位没有 `platform` 字段按 `'boss'`）。
  - `job_quota.account_cap(db, platform) -> int`：有级别的平台取 `limits.daily`，否则 `ACCOUNT_DAILY_CAP`。
  - `job_quota.platform_remaining(db, platform) -> int|None`：读第 2 批已存库的平台额度记录（`platform_quota`，`liepin_jobs.parse_quota` 的结果）里的“主动沟通”剩余；没有记录、读不到或不是当天的返回 None。首聊入口的当天可用数 = `min(account_cap − 当天已用, platform_remaining)`，None 时忽略这一项并写一条 `log('event',type='platform_quota_unreadable',platform=…)`（每天一次），不因此停首聊（设计 6.2）。
  - `job_quota.account_exhausted(store, day, *, platform='boss', db=None)`、`hour_attempts(store, now, *, platform=None)`、`latest_attempt_at(store, *, platform=None)`、`hourly_cap(quota, hours, *, ceiling=HOURLY_CAP_MAX)`。
  - `job_quota.task_target(task_id, limit, day, *, cap=ACCOUNT_DAILY_CAP)`；`views_remaining` 的上限：有级别的平台取 `limits.views`（任务配置更小仍取配置）。
  - 执行器：每小时上限 `ceiling=limits.hourly`，两批间隔 `jitter(limits.batch_gap)`，每批审阅数 `random.randint(1, limits.batch_reviews)`；BOSS 走原常量。平台取自 `P.platform`，`db` 取 `manager.db`。

- [ ] **Step 1: 写失败测试**

```python
def test_first_contact_counts_are_per_platform(store_with_boss_and_liepin_cases):
    # 12-02 Review Focus 3：BOSS 当天 8 次首聊占位，猎聘 0 次
    s=store_with_boss_and_liepin_cases(boss=8,liepin=0)
    assert daily_attempts(s,'first_contact',DAY,platform='boss')==8 and daily_attempts(s,'first_contact',DAY,platform='liepin')==0
    assert job_quota.account_exhausted(s,DAY,platform='boss') and not job_quota.account_exhausted(s,DAY,platform='liepin',db=FakeDb())
def test_liepin_cap_follows_level_and_boss_stays_eight(db):
    assert job_quota.account_cap(db,'boss')==8 and job_quota.account_cap(db,'liepin')==5
    db.put('outreach_level','liepin',{'id':'liepin','level':5});assert job_quota.account_cap(db,'liepin')==50
def test_platform_remaining_caps_the_day_and_none_is_ignored(db,store_with_boss_and_liepin_cases):
    db.put('platform_quota','liepin',quota_record(remaining=3,day=DAY));assert job_quota.platform_remaining(db,'liepin')==3
    db.put('platform_quota','liepin',quota_record(remaining=None,day=DAY));assert job_quota.platform_remaining(db,'liepin') is None   # 读不到：按级别算，不停首聊
def test_hourly_cap_ceiling_by_level():
    assert job_quota.hourly_cap(50,7,ceiling=11)==11 and job_quota.hourly_cap(5,7,ceiling=2)==2 and job_quota.hourly_cap(8,7)==2
def test_hour_and_gap_clock_ignore_other_platform(store_with_boss_and_liepin_cases): ...   # 猎聘刚占位不推迟 BOSS 下一批，反之亦然
def test_liepin_view_cap_follows_level(db): ...   # 级别 3 → 60；任务配置 profile_view_cap=10 时仍是 10
```

- [ ] **Step 2:** 跑新测试 → FAIL
- [ ] **Step 3:** 实现；所有现有调用点补上 `platform`（执行器里是当前执行器的平台，`attention`／`task_quota` 里是岗位或任务的平台）。`rg "daily_attempts\(|hour_attempts\(|latest_attempt_at\(|account_exhausted\(|ACCOUNT_DAILY_CAP|PROFILE_VIEW_CAP|HOURLY_CAP_MAX|OUTREACH_BATCH_GAP|FIRST_CONTACT_REVIEWS_PER_BATCH"` 逐个核对，没有漏网的全平台合计。
- [ ] **Step 4:** 新测试 PASS；全量（BOSS 断言不改）与 ruff
- [ ] **Step 5:** 提交 `Count first contacts per platform and cap Liepin by level`

### Task 3：页面操作与整页跳转上限按级别

**Files:**
- Modify: `cloakup/account_execution.py`（`action_limits`、`navigation_limit` 与其调用处；删除已为 None 的 `LIEPIN_VERIFY_HOUR_LIMIT`、`LIEPIN_VERIFY_NAVIGATION_LIMIT` 钩子）
- Test: `tests/test_account_execution.py`

**Interfaces:**
- Produces: `action_limits(env=BOSS_ENV, *, db=None) -> tuple[int,int]`、`navigation_limit(env=BOSS_ENV, *, db=None) -> int`：`env` 属于有级别的平台且给了 `db` 时取 `min(配置值按级别放大后的值)`——即 `actions_hour／actions_day／navigations_hour` 取级别表值，配置（`PacingConfig`）显式调得更低时取配置。`AccountExecution` 内部调用一律传 `db=self.db`。

- [ ] **Step 1: 写失败测试**

```python
def test_liepin_page_budget_follows_level(db):
    assert account_execution.action_limits('liepin:default',db=db)==(40,250) and account_execution.navigation_limit('liepin:default',db=db)==6
    db.put('outreach_level','liepin',{'id':'liepin','level':4})
    assert account_execution.action_limits('liepin:default',db=db)==(110,600) and account_execution.navigation_limit('liepin:default',db=db)==10
def test_boss_page_budget_ignores_levels(db):
    db.put('outreach_level','liepin',{'id':'liepin','level':5});assert account_execution.action_limits('boss:default',db=db)==(40,250)
def test_config_can_only_tighten(db,monkeypatch): ...   # 配置每小时 30 → 级别 4 时仍是 30
```

- [ ] **Step 2–4:** FAIL → 实现 → PASS；全量与 ruff（`tests/conftest.py` 默认不套上限的夹具照旧生效，标 `real_limits` 的用例覆盖新逻辑）
- [ ] **Step 5:** 提交 `Scale Liepin page budgets with the outreach level`

### Task 4：`liepin_contact.py` 开聊弹窗

**Files:**
- Create: `cloakup/liepin_contact.py`
- Modify: `cloakup/liepin_selectors.py`（新增 `contact.*` 定位，写入类一律 `never_replace`；`forbidden` 登记推荐窗的“免费开聊”、全选、勾选框、“七天内不再提示”、弹窗的“修改打招呼语”“去发职位”；`promo.close` 的使用处改为先按标题认弹窗）、`cloakup/liepin_search.py`（`recommend` 命名空间的 `BossRecommendContact` 指向新类；促销弹窗关闭逻辑按标题区分）、`cloakup/agent_workspace.py`（`PLATFORM_RUNTIME_FILES['liepin']` 加 `liepin_contact.py`）
- Test: `tests/test_liepin_contact.py`、`tests/test_liepin_selectors.py`、`tests/liepin_dom.py`（加弹窗与推荐窗的合成 DOM，标“合成自 11-28 视频，待核实”）

**Interfaces:**
- Produces: `class LiepinContact`，与 `boss_recommend.BossRecommendContact` 在 `autopilot.first_contact` 里用到的四个方法同名同序：
  - `__init__(self, session, require_greeting_proof=False)`
  - `async prepare(self, case, candidate, message) -> dict`：返回 `{'geek_id','job_id','job_title','greeting'}`；`greeting` 是 `message['text']`；绑定职位取 `case['platform_job']`。详情标签不是这位（沿用 `liepin_search` 的详情身份核对）抛 `ProfileChanged`。
  - `async configure(self, label, text) -> None`：只记下，不碰页面。
  - `async candidate(self, geek_id, job_id) -> None`：读详情页按钮：恰好一个且文字为“立即沟通”才通过；是“继续沟通”抛 `AlreadyContacted`（`SourcingError` 子类，单条问题，`error_code='already_contacted'`）；其他情况抛 `ProfileChanged`。
  - `async contact_once(self, proof) -> dict`：设计 4.1 第 3–10 步。返回 `{'click_completed':bool,'button_after':str,'recommend_closed':bool}`。分支：
    - 点“立即沟通”后弹窗没出现且出现已发送提示 → 抛 `SourcingError('点立即沟通后没有出现选择职位的窗口，消息可能已直接发出；已停止首聊，请人工查看',error_level='page',error_code='contact_dialog_missing')`。
    - 职位找不到或不唯一 → 点弹窗 ×，抛 `ContactSetupMismatch('job')`；招呼语找不到全等且唯一的一条 → 点 ×，抛 `ContactSetupMismatch('greeting')`；选完复核不一致 → 点 ×，抛 `ContactSetupMismatch('verify')`。`ContactSetupMismatch` 是单条问题，`error_code='contact_setup_mismatch'`，带 `kind`。这三种都发生在点“立即开聊”之前。
    - 点“立即开聊”后：等推荐窗（有上限的等待），出现就只点它的 ×；读按钮是否变“继续沟通”。
  - `async dismiss_leftovers(session) -> bool`（模块函数）：详情页上残留开聊弹窗或推荐窗时按标题认出并只点 ×；`candidate()` 开头先调用它。
- 所有点击经 `liepin_search` 现有的 `_click`／`_resolve`（计预算、遮挡检查），页面操作计入猎聘预算。文字匹配用全等（去首尾空白与不可见字符，沿用 `liepin_chat._HIDDEN`）。

- [ ] **Step 1: 写失败测试**（假页面按 `tests/liepin_dom.py` 的做法）

```python
async def test_selects_bound_job_and_greeting_when_default_greeting_differs(page):
    # 12-02 Review Focus 1：弹窗默认选中第一条，岗位那条是第三条
    page.dialog(jobs=[JOB_A,JOB_B],greetings=[G_OTHER,G_URL,G_BOUND],selected=0)
    out=await contact(page,job=JOB_B,greeting=G_BOUND)
    assert page.clicked==['立即沟通','开聊职位',JOB_B['title'],G_BOUND,'立即开聊','推荐窗×'] and out['click_completed'] and out['button_after']=='继续沟通'
async def test_never_clicks_free_chat_or_checkboxes(page): ...        # clicked 里不含“免费开聊”“全选”“七天内不再提示”
async def test_greeting_missing_closes_dialog_without_sending(page):
    with pytest.raises(ContactSetupMismatch) as e:await contact(page,greetings=[G_OTHER])
    assert e.value.kind=='greeting' and '立即开聊' not in page.clicked and page.clicked[-1]=='弹窗×'
async def test_duplicate_greeting_text_is_a_mismatch(page): ...
async def test_job_missing_closes_dialog_without_sending(page): ...
async def test_verify_mismatch_after_selection_does_not_send(page): ...   # 点选后页面显示的仍是别的招呼语
async def test_already_contacted_button_is_not_clicked(page):
    page.button='继续沟通'
    with pytest.raises(AlreadyContacted):await adapter(page).candidate('g','j')
    assert page.clicked==[]
async def test_sent_without_dialog_is_page_level(page): ...            # error_level=='page'，error_code=='contact_dialog_missing'
async def test_late_recommend_popup_is_dismissed_before_next_contact(page):
    # 12-02 Review Focus 2
    page.leftover='recommend';await adapter(page).candidate('g','j');assert page.clicked[0]=='推荐窗×'
async def test_recommend_popup_absent_is_fine(page): ...
def test_forbidden_selectors_registered():
    for name in ('contact.free_chat','contact.recommend_check','contact.no_remind','contact.edit_greeting','contact.post_job'):assert liepin_selectors.SELECTORS[name].get('forbidden') is True
def test_liepin_contact_is_in_release_signature():
    assert 'liepin_contact.py' in agent_workspace.PLATFORM_RUNTIME_FILES['liepin']
```

- [ ] **Step 2:** FAIL
- [ ] **Step 3:** 实现。弹窗标题常量 `DIALOG_TITLE='请选择职位开聊'`、`RECOMMEND_TITLE_PART='发送打招呼语'`、按钮文字 `'立即沟通'／'继续沟通'／'立即开聊'`。等待用 `lognormal`，读取次数上限沿用 `liepin_search.WAIT_READS`。
- [ ] **Step 4:** PASS；全量与 ruff
- [ ] **Step 5:** 提交 `Add the Liepin contact dialog flow`

### Task 5：首聊链路接入猎聘（人工阶段）

**Files:**
- Modify: `cloakup/autopilot.py`（`first_contact` 发送段、`_rehearsal_blocker` 不动）、`cloakup/attention.py`（待办 `liepin_first_contact`）、`cloakup/sourcing.py` 或 `CaseStore`（若需要新的占位状态助手，跟随 `liepin_requests` 的 `admin_pending` 写法）、`cloakup/daily_report.py`（新事件文字）、`cloakup/liepin_contact.py`（开关常量）
- Test: `tests/test_autopilot.py`、`tests/test_attention.py`、`tests/test_daily_report.py`

**Interfaces:**
- Consumes: Task 4 的 `LiepinContact`、`AlreadyContacted`、`ContactSetupMismatch`；Task 2 的按平台额度。
- Produces:
  - `liepin_contact.LIEPIN_FIRST_CONTACT_AUTO = False`、`ADMIN_PENDING_DAYS = 7`、`MANUAL_DAILY = 1`。
  - `first_contact` 新返回值 `'handed_to_admin'`（执行器按 `'blocked'` 处理并且当天该平台不再开批）。
  - 人工阶段（平台为猎聘且开关为 False）：Harness 决定联系后——`contact_filter.find(text)` 命中则不建记录、放下这个岗位当天首聊、生成待办 `liepin_greeting_contact`（不附号码）；否则 `store.draft(...,'first_contact',text)`，把消息标 `status='admin_pending'`、`admin_pending_at`、`admin_task={'job_title','greeting','resume_no','detail_url'}`，写 `store.audit(case,'first_contact_admin_pending',candidate_id=…)`，关详情，返回 `'handed_to_admin'`。不建 `LiepinContact`、不点任何按钮、不调 `claim_send`。当天已有一条 `admin_pending` 或已对上的代点记录时，`first_contact` 入口直接返回 `'blocked'`。
  - 演练结束读招呼语页的一步保留：平台上没有任何一条与岗位 `desired_greeting` 全等时，在演练结果里加一句“岗位记录的招呼语在猎聘上找不到，首聊时会被放下”，不作为开聊依据（设计 4.0）。
  - 自动阶段（开关为 True）：走现有发送段；`text` 取岗位 `desired_greeting`（现有逻辑）；先过 `contact_filter.find`。`AlreadyContacted` → 记 `status='contacted_elsewhere'`、看下一位；`ContactSetupMismatch` → 释放占位（`store.abort_send(...,'contact_setup_mismatch')`）、把岗位记入当天 `outreach_exhausted`、生成待办 `liepin_contact_setup`（文字按 `kind`：职位／招呼语／核对），返回 `'blocked'`。
  - `attention.reconcile`：`liepin_first_contact` 待办标题“请在猎聘上亲手打一次招呼”，正文含候选人编号、岗位、要选的开聊职位、招呼语原文、简历编号、详情页地址、操作顺序（设计 4.3“操作配合”）与“发出后弹出的‘一键免费开聊’请点 × 关闭”；记录转 `sent` 或超过 7 天作废后自动关闭。`liepin_contact_setup`、`liepin_greeting_contact` 在岗位记录或平台改好、下一次核对通过后自动关闭。

- [ ] **Step 1: 写失败测试**

```python
async def test_manual_phase_hands_first_contact_to_admin_without_clicking(liepin_env):
    out=await first_contact(m,job,session,case)
    msg=only_first_contact_message(m);assert out=='handed_to_admin' and msg['status']=='admin_pending' and msg['admin_task']['greeting']==case['desired_greeting']
    assert session.clicks_on_write_targets==[] and not m.cases.claimed
async def test_manual_phase_allows_one_handoff_per_day(liepin_env): ...      # 第二次调用返回 'blocked'，不打开找人页
async def test_greeting_with_contact_info_is_refused(liepin_env): ...        # desired_greeting 含网址 → 无消息记录，待办 liepin_greeting_contact，正文不含该网址
async def test_auto_phase_setup_mismatch_releases_claim_and_parks_job(liepin_env,monkeypatch): ...
async def test_auto_phase_already_contacted_moves_on(liepin_env,monkeypatch): ...
async def test_boss_first_contact_unchanged(boss_env): ...                   # 仍用 boss_recommend.BossRecommendContact，返回 'contacted'
def test_todo_for_admin_first_contact_and_auto_close(store): ...             # admin_pending → 有待办；status 改 sent → 待办关闭；admin_pending_at 早于 7 天 → 关闭且消息 status=='expired'
```

- [ ] **Step 2–4:** FAIL → 实现 → PASS；`daily_report.EVENT_RULES` 与其测试同步；全量与 ruff
- [ ] **Step 5:** 提交 `Route Liepin first contacts through an admin-first phase`

### Task 6：“我发起的”导入与首聊回执第二步

**Files:**
- Modify: `cloakup/liepin_chat.py`（标签读取、`importable`、行标记）、`cloakup/autopilot.py`（`conversation_origin`、`_unreconciled_first_contacts`、`_automated_first_contact` 对代点记录的处理）、`cloakup/liepin_selectors.py`（标签文字常量）
- Test: `tests/test_liepin_chat.py`、`tests/test_autopilot.py`

**Interfaces:**
- Consumes: Task 5 的 `admin_pending` 消息记录。
- Produces:
  - `liepin_chat`：`TAB_INITIATED='我发起的'`；一趟读两个标签（全部 → 新招呼 → 我发起的 → 全部，可见行；预算要求 `headroom(3)`，不够就两个都不读），行上标 `new_greeting`、`initiated`；只在 `adapter.outreach_enabled` 或存在未对上的首聊记录时才读“我发起的”。
  - `importable(case,row)`：`row['new_greeting'] is True`，或 `row['initiated'] is True` 且 `row['pending_first_contact'] is True`（由调用方在有未对上的首聊记录——系统 `submitted`／`delivery_unknown` 或 `admin_pending`——时标上；匹配方式沿用 `_unreconciled_first_contacts` 的脱敏身份匹配）。
  - 打开会话后的核对：沟通职位等于绑定职位，且最早一条我方消息文字与记录的招呼语全等 → 系统发的记 `confirm_delivery`（`sent`，带会话回执），代点的把 `admin_pending` 转 `sent`、`approval_actor='admin_on_behalf'`，两者 `conversation_origin` 都是 `system`。不等 → 不接手，记录保持原状态（Review Focus 4），写一条 `log('event',type='first_contact_mismatch',…)`，按放下的会话退避。
  - `_automated_first_contact` 认 `approval_actor in ('automation','admin_on_behalf')`；额度计数里代点记录计入当天首聊次数，不计入 Task 7 的 `sent`。

- [ ] **Step 1: 写失败测试**

```python
async def test_reads_greeting_and_initiated_tabs_in_one_pass(page):
    rows=await liepin_chat.read_list(session);assert page.tab_clicks==['新招呼','我发起的','全部']
    assert [r['chat_id'] for r in rows if r['initiated']]==['c2'] and [r['chat_id'] for r in rows if r['new_greeting']]==['c1']
async def test_initiated_tab_skipped_without_pending_first_contacts(page): ...   # tab_clicks==['新招呼','全部']
def test_initiated_row_importable_only_with_pending_record():
    assert liepin_chat.importable(case,{'initiated':True,'pending_first_contact':True}) and not liepin_chat.importable(case,{'initiated':True})
async def test_admin_on_behalf_contact_is_taken_over(liepin_env): ...           # 首条消息==记录 → status 'sent'，approval_actor 'admin_on_behalf'，origin 'system'，待办关闭
async def test_admin_changed_greeting_is_not_taken_over(liepin_env): ...        # 12-02 Review Focus 4：首条消息不等 → 仍 admin_pending，不回复
async def test_system_first_contact_receipt_confirmed_from_initiated_tab(liepin_env): ...
async def test_admin_manual_chat_still_not_taken_over(liepin_env): ...          # 3a 行为不变
```

- [ ] **Step 2–4:** FAIL → 实现 → PASS；全量与 ruff
- [ ] **Step 5:** 提交 `Take over system-initiated Liepin chats and confirm first-contact receipts`

### Task 7：级别的每日评定、风险后回退、接口与日报

**Files:**
- Modify: `cloakup/autopilot.py`（执行器每轮开头的评定钩子）、`cloakup/workbench.py`（恢复风险暂停时回退；`POST /api/outreach-level/<platform>`；`/api/state` 的 `platforms` 里加 `outreach_level`）、`cloakup/daily_report.py`、`cloakup/web/`（任务页显示当前级别与今日上限，一行文字）
- Test: `tests/test_autopilot.py`、`tests/test_workbench.py`、`tests/test_daily_report.py`

**Interfaces:**
- Consumes: `outreach_level.evaluate／reset／set_level／current／limits`。
- Produces:
  - `autopilot.outreach_day_facts(manager, platform, day) -> dict`：`risk`（该平台当天有风险提示记录或 `risk_flash` 命中，取自成员 `platform_risk` 与 `platform_risk_suspect/<平台>`）、`paused`（当天该平台任务有 actor 为 system、阶段为 `first_contact` 的页面级暂停）、`unknown`／`prev_unknown`（当天／前一评定日首聊消息里 `delivery_unknown` 条数）、`sent`（当天 `approval_actor=='automation'` 且 `status=='sent'` 的首聊条数）。
  - 评定时机：执行器每天第一轮，对“上一个有执行的工作日”评一次（`last_evaluated_day` 防重复）；只在 `LIEPIN_FIRST_CONTACT_AUTO` 为 True 时评。升降级写事件“猎聘首聊额度从每天 X 个调到 Y 个（原因）；不需要处理”。
  - 管理员恢复因风险提示暂停的任务时 `outreach_level.reset(db, platform, 'platform_risk')`。
  - 接口 `POST /api/outreach-level/liepin {"level":2,"locked":true}` → `set_level`；带 `X-Cloakup-Token`。
  - 日报多一行“猎聘首聊级别：L2（每天上限 10），今日已发 N”。

- [ ] **Step 1: 写失败测试**

```python
async def test_level_is_evaluated_once_on_the_first_round_of_a_new_day(liepin_runner): ...   # 12-02 Review Focus 5：重启后同一天不再评
async def test_no_evaluation_while_first_contact_is_manual(liepin_runner): ...
def test_resuming_after_a_risk_notice_resets_level(workbench): ...                             # 级别 3 → 恢复后 1
def test_admin_cannot_raise_level_via_api(client): ...                                         # 400，文字“级别只能在 1 到 5 之间，且不能调高”
def test_daily_report_shows_liepin_level(report): ...
```

- [ ] **Step 2–4:** FAIL → 实现 → PASS；全量与 ruff
- [ ] **Step 5:** 提交 `Evaluate the Liepin outreach level daily and expose it`

### Task 8：打开首聊开关、验收模拟、文档

**Files:**
- Modify: `cloakup/liepin_adapter.py`（`outreach_enabled=True`）、`cloakup/browser_errands.py`（可首聊后“演练一批”入口的闸：演练仍可用还是关闭——保留可用，文字改为“演练不占首聊额度”）、`cloakup/agent_workspace.py`（`simulate_bundle` 的猎聘能力集合加入首聊场景，与 BOSS 的首聊场景同一门槛）、`CLAUDE.md`（设计第 7 节最后一条：节奏与总量上限条目改写、3b 段落、发布签名文件清单加 `liepin_contact.py`）、`docs/workbench-map.md`（若任务页加了级别显示）
- Test: `tests/test_liepin_adapter.py` 或现有适配测试、`tests/test_agent_workspace.py`、`tests/test_browser_errands.py`

- [ ] **Step 1: 写失败测试**

```python
def test_liepin_outreach_enabled_but_first_contact_stays_manual():
    a=adapter_for('liepin');assert a.writes_enabled and a.outreach_enabled and liepin_contact.LIEPIN_FIRST_CONTACT_AUTO is False
def test_liepin_validation_covers_first_contact_scenario(): ...
def test_rehearsal_errand_still_available_when_outreach_enabled(): ...
```

- [ ] **Step 2–4:** FAIL → 实现 → PASS；`rg "outreach_enabled"` 逐处核对 3a 留下的“可写但不首聊”分支在开关打开后的行为；全量与 ruff
- [ ] **Step 5:** 提交 `Open Liepin outreach behind the admin-first switch`

### Task 9（维护方亲自做）：整体审阅、上线、人工第一次、开自动

- [ ] 整分支审阅（`superpowers:requesting-code-review`，最强模型），修复一轮。
- [ ] 只读演练（`.tmp_incident/`，新包拷进容器）：对线上数据算新旧代码的待办与写库差异、猎聘当天会生成几条 `liepin_first_contact`（应至多 1 条）、BOSS 额度视图不变。结果给管理员看。
- [ ] 管理员同意后：暂停猎聘 → 重建 → 保存场景模板四处改动（设计第 8 节）并 `apply` 到猎聘任务 → 猎聘任务配置每日首聊上限改 50 → BOSS 草案、验收、发布 → 管理员恢复猎聘。
- [ ] 待办出现后按设计 4.3 配合管理员代点一次，三个停顿各采集一次；与设计第 3 节逐项核对，差异写摸底文档；用真实骨架替换 Task 4、6 的合成 DOM 并修正定位（一个提交）。
- [ ] 把 `LIEPIN_FIRST_CONTACT_AUTO` 改为 True（一个提交，测试同步）→ 只读演练 → 重建、验收、发布 → 管理员恢复；之后按级别表自动放开，首日盯日志（回执、推荐窗关闭、级别评定）。
- [ ] 更新 `CLAUDE.md` 中 3b 的状态（已开自动、当前级别规则），写 `data/analysis/` 首日结论。
