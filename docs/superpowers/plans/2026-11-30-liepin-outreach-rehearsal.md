# 猎聘首聊演练 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal：** 在猎聘上跑通正式首聊链路的前半段：读 JD → 必须项 → 定搜索条件 → 搜索 → 列表初筛 → ≤3 份详情初筛 → Harness 决定。在“决定联系”处停下，记成演练结果给管理员看，不写平台。

**Architecture：**
- 页面层：新增 `liepin_search.py`，替换适配 `recommend` 位置上的占位。`liepin_jobs.py` 增加读职位详情。`liepin_probe.py` 做一次性页面骨架采集。
- 决策层：新增独立模型调用 `liepin_search_plan.py`（不进 Harness 载荷）。必须项草稿复用 `screening.split_feedback`，新增 JD 入口。
- 执行层：`autopilot.first_contact` 增加 `rehearsal` 参数，在 Harness 决定联系后记录演练并返回。执行器在安全点处理新的代办类 `outreach_rehearsal`。

**Tech Stack：** Python 3.12、Playwright（CloakBrowser）、Postgres、原生 JS 前端、pytest、ruff。

**Spec：** `docs/superpowers/specs/2026-11-30-liepin-outreach-rehearsal-design.md`；上游 `docs/superpowers/specs/2026-11-28-liepin-sourcing-design.md`。

## Global Constraints
- 演练不点任何写入按钮（立即沟通、立即开聊、索要简历／手机／微信、超级聊聊、发送），不写 `operations`／`action_leases`，不写草稿，不调用 `authorize_automation`。适配的写入成员保持 `PlatformWriteDisabled`。
- 每批演练最多搜索 2 次、只看第 1 页、最多打开 3 份详情。打开详情计入现有 `job_quota.views_remaining`（按任务每天 24 份，比设计文档说的 30 份更严，按“只能更严”取 24，不新增常量）。
- 页面操作全部经 `session._act`，计入账号预算。开批前整页跳转至少剩 `NAVIGATE_HEADROOM`（3）次，页面操作至少剩 `ACTION_HEADROOM` 次。执行时段、休息、风险即停、登录失效、看不懂的弹窗按现有规则处理。
- 候选人身份不进模型：初筛只送 `redact` 后的正文；`plan_search` 只送岗位资料与搜索统计；Harness 载荷不变。
- 代码、正则、提示词里不写死岗位或行业词（约束 8）。界面固定用词（按钮名、表单标签）可以写。
- BOSS 行为不变：现有测试断言不改；`first_contact` 不传 `rehearsal` 时与现在完全一致。
- 面向管理员的文字用中文，说清发生了什么、做了什么、要不要人处理。改 `autopilot.py`／`workbench.py` 的事件文字时，同步 `daily_report.EVENT_RULES` 和 `tests/test_daily_report.py`。
- 每个任务结束跑 `.venv/bin/python -m pytest tests -q` 和 `.venv/bin/ruff check .`，一任务一提交，英文祈使句标题，正文写原因。
- 不提交 `data/`、`.tmp_incident/`。页面采集结果只存 `data/analysis/`。

## Review Focus
1. **找人页结果为空或只有已沟通的人**：演练正常结束，结果写“没有可看的人”，不打开详情、不报错、不重试第 3 次搜索。（Task 5、Task 6 测试）
2. **演练中途预算用完或进入休息**：停在当前位置，已打开的详情先关闭；演练记录写“预算用完，已看 N 位”；代办标完成，不留半截“进行中”。（Task 6 测试）
3. **详情在新标签页打开**：关闭后焦点回到结果页；沟通页标签不被关闭，执行器下一轮仍能唯一找到沟通页（`liepin_chat._selection_page`）。（Task 5 测试）
4. **岗位必须项为空**：不开批，代办失败并写明“请先确认必须项”；不搜索、不打开详情。（Task 6 测试）
5. **猎聘“打招呼语”列表为空或有多条**：演练照常完成；结果分别写“没有预存招呼语”或列出全部原文并写“未能确定招呼语”。（Task 5、Task 6 测试）

---

### Task 1：页面骨架采集（只读、不跳转）

**Files：**
- Create：`cloakup/liepin_probe.py`
- Modify：`cloakup/workbench.py`（新路由 `POST /api/platform-probe`）
- Test：`tests/test_liepin_probe.py`

**Interfaces：**
- Produces：`async def capture_tabs(session) -> dict`，返回 `{'at': float, 'tabs': [{'path': str, 'title_kind': str, 'skeleton': list, 'vocab': list[str], 'link_paths': list[str]}]}`；`def save_capture(capture: dict, root: Path) -> Path`，写 `data/analysis/liepin-pages-<YYYYMMDD-HHMMSS>.json`。

- [ ] **Step 1：写失败测试** `test_capture_keeps_structure_and_drops_free_text`
  - 用离线 HTML（含一个姓名“张某某”、一个手机号、按钮“立即沟通”、表单标签“关键词”）建假页面。
  - 断言：结果里有标签名、类名和层级；`vocab` 包含“立即沟通”“关键词”；整个 JSON 字符串里不出现“张某某”和手机号；`link_paths` 只有路径，没有查询串。
  - 再写 `test_capture_never_navigates_or_clicks`：假会话的 `navigate`、`click`、`_act` 都没被调用。
- [ ] **Step 2：运行确认失败**：`.venv/bin/python -m pytest tests/test_liepin_probe.py -q`
- [ ] **Step 3：实现**
  - 遍历会话上下文里所有 `h.liepin.com` 标签页。只用 `read_dom` 读一次 `SKELETON_JS`：节点标签、类名、`data-*` 属性名（不含值）、子节点数，深度上限 14，节点上限 4000。
  - 文字只保留 `UI_VOCAB` 白名单里的词。`UI_VOCAB` 是界面固定用词：立即沟通、继续沟通、立即开聊、搜索、关键词、职位名称、公司名称、城市、工作年限、学历、隐藏已沟通、下一页、职位描述、任职要求、打招呼语、查看简历、关闭、全部、任意。
  - 链接只取 `pathname`。
  - 路由只允许管理员调用（带 token），且只在猎聘任务暂停或停止、执行器不在运行时可用；否则返回 409 和中文原因。
- [ ] **Step 4：运行确认通过**，再跑全量单测和 ruff。
- [ ] **Step 5：提交** `Add a read-only Liepin page skeleton capture`

### Task 2：页面摸底（人工检查点，不写代码）

- [ ] **Step 1**：重建上线（`scripts/docker_up.py --reuse-runtime`）。在执行时段内由管理员（或经管理员同意由我）暂停猎聘任务。
- [ ] **Step 2**：用 noVNC（`127.0.0.1:6080`，非只读）在猎聘浏览器里依次打开下面三处，每到一处调用一次 `POST /api/platform-probe {"platform":"liepin"}`：
  1. 绑定职位 82493133 的详情页（从职位列表点“查看”）。
  2. 找人页。用岗位名做一次关键词搜索，勾“隐藏已沟通”。
  3. 结果里第 1 张卡片的简历详情。只开这 1 份，记下打开方式（新标签还是弹层）。
  还要看一眼“打招呼语”管理页。
- [ ] **Step 3**：把三份采集整理成 `data/analysis/2026-11-30-liepin-page-recon.md`：各页 URL 路径、关键节点选择器候选、写入按钮位置、详情打开方式、招呼语页结构。交给管理员看过后再恢复任务。
- [ ] **Step 4**：按采集结果把 Task 3、Task 5 里标“采集后定”的选择器写进本计划附录，提交计划修订 `Record Liepin page recon for the rehearsal plan`。

### Task 3：绑定时读 JD，补读 JD 的代办

**Files：**
- Modify：`cloakup/liepin_selectors.py`（新登记 `job_detail.*`，`page='job_detail'`，`use='read'`）
- Modify：`cloakup/liepin_jobs.py`
- Modify：`cloakup/browser_errands.py`（`_run_platform` 的 `job_bind`；新 kind `jd_read`；`READ_KINDS`、`PLATFORM_STEPS` 加它；`request_jd_read`）
- Modify：`cloakup/workbench.py`（路由 `POST /api/boss/jobs/jd {platform, case_id}`）
- Test：`tests/test_liepin_jobs.py`、`tests/test_browser_errands.py`、离线夹具 `tests/fixtures/liepin/job_detail.html`（结构来自采集，文字虚构）

**Interfaces：**
- Produces：`async def read_job_detail(session, encrypt_id: str) -> dict`，返回 `{'title','company','location','requirements'}`，能直接交给 `CaseStore.bind_job(case, snapshot)`。读完回沟通页，跳转前后各查一次 `_leave_check`，页面级问题按现有方式抛出。
- Produces：errand kind `'jd_read'`（`record` 带 `case_id`、`encrypt_id`）。

- [ ] **Step 1：写失败测试**
  - `test_read_job_detail_returns_a_snapshot_bind_job_accepts`：用夹具；`requirements` 非空；共 2 次整页跳转（去详情、回沟通页）。
  - `test_job_bind_reads_the_jd_after_confirming_the_job_is_published`：绑定后 `case['job']['snapshot']['requirements']` 有值，`platform_job` 照旧记下。
  - `test_jd_read_errand_for_an_already_bound_job`：已绑定岗位排 `jd_read` 代办，执行后写入 snapshot；岗位没绑定时请求被拒（中文原因）。
  - `test_jd_read_failure_does_not_undo_the_binding`：详情页读不出 `requirements` 时，绑定照样成立，代办结果写“JD 未读到，可在岗位页重读”，不抛页面级问题。
- [ ] **Step 2：运行确认失败。**
- [ ] **Step 3：实现。** 选择器取 Task 2 附录。`bind_job` 失败（缺字段）时捕获并记入结果，不影响绑定。
- [ ] **Step 4：运行确认通过**，全量单测和 ruff。
- [ ] **Step 5：提交** `Read the Liepin job description when binding a job`

### Task 4：由 JD 生成必须项草稿，提示发起规划

**Files：**
- Modify：`cloakup/screening.py`（新函数，复用拆分模型调用）
- Modify：`cloakup/browser_errands.py`（JD 写入后生成草稿）
- Modify：`cloakup/web/agents.js`（必须项编辑框显示草稿，标“来自 JD，待确认”）
- Test：`tests/test_screening.py`、`tests/test_browser_errands.py`、`tests/test_scenario_workspace.py`（前端用例按现有方式）

**Interfaces：**
- Produces：`async def draft_from_jd(manager, case: dict, *, llm=None) -> list[dict]`。输入是 `jd_lines(case)` 中可引用的句子拼成的文字，走与 `split_feedback` 相同的模型调用和校验；每条 `source='jd'`，不带 `note`。
- Produces：岗位字段 `case['job_sourcing']['must_have_drafts']`（列表，不参与初筛）。管理员在编辑框保存后按现有 `must_haves` 流程生效，并清空草稿。

- [ ] **Step 1：写失败测试**
  - `test_jd_draft_is_saved_as_drafts_not_must_haves`：假模型返回 2 条；`must_haves` 不变，`must_have_drafts` 有 2 条、`source=='jd'`。
  - `test_jd_draft_failure_leaves_a_retry_note`：模型失败时代办仍标完成，结果写“必须项草稿暂未生成，可在岗位页重试”。
  - `test_jd_text_goes_through_redact`：送模型的内容经过 `redact`（用含手机号的 JD 断言手机号不在载荷里）。
  - 前端：`test_must_have_editor_shows_jd_drafts_marked_pending`。
- [ ] **Step 2：运行确认失败。**
- [ ] **Step 3：实现。** JD 写入成功后生成草稿，并发一条事件：“已读到职位 JD，并生成 N 条必须项草稿，请在岗位页核对后保存；保存后请在规划端为猎聘任务发起规划，没有计划时演练不会做决定。”同步 `daily_report.EVENT_RULES`。
- [ ] **Step 4：运行确认通过**，全量单测和 ruff。
- [ ] **Step 5：提交** `Draft Liepin must-haves from the job description`

### Task 5：猎聘找人与详情（只读页面动作）、定搜索条件

**Files：**
- Create：`cloakup/liepin_search_plan.py`（独立模型调用）
- Create：`cloakup/liepin_search.py`（`recommend` 命名空间）
- Modify：`cloakup/liepin_selectors.py`（`search.*`、`resume.*`、`greeting.*`；所有点击目标和写入按钮 `never_replace`）
- Modify：`cloakup/liepin_adapter.py`（`recommend=liepin_search.recommend`）
- Modify：`CLAUDE.md` 约束 7（补一句“定搜索条件是独立调用，只送岗位资料”）
- Test：`tests/test_liepin_search_plan.py`、`tests/test_liepin_search.py`、夹具 `tests/fixtures/liepin/search.html`、`resume.html`、`greetings.html`

**Interfaces：**
- Produces：`async def plan_search(manager, case: dict, history: list[dict], *, llm=None) -> dict`，返回经 `SEARCH_SCHEMA` 校验的 `{'keywords': {'mode': 'all'|'any', 'words': [str]}, 'titles': [str], 'companies': [str], 'city': str, 'years': [int,int]|None, 'education': str|None, 'active': str|None}`。`history` 每项是 `{'conditions': dict, 'total': int, 'passed': int}`。失败抛 `screening.ScreeningUnavailable`。
- Produces：`liepin_search.recommend`，成员名与 `liepin_readonly.recommend` 一致：
  - `open_list(session, case) -> list[dict]`：调用 `plan_search`，打开找人页（1 次整页跳转），填条件，勾“隐藏已沟通”，搜索，读第 1 页。条件和结果数存到 `session._liepin_search`。结果数为 0 或超过 `SEARCH_MAX_RESULTS`（500）时，带着 history 再调一次 `plan_search`，一批最多 2 次。
  - `read_cards(session) -> list[dict]`：卡片字段 `geek_id`（简历标识）、`summary`、`work_history`、`contact_label`（“打招呼”表示可联系，已沟通的卡片换成其他值）、`availability`、`platform_label`。
  - `open_profile(session, geek_id, job_id, job_label)`：打开详情，把 `{'overview': str}` 存到 `session._boss_recommend_detail`（与 BOSS 同名，`first_contact` 直接用）。
  - `close_profile(session) -> bool`、`verify_list(session, job_id, job_label)`、`card_fingerprint(card)`、`job_identity(case)`、`greeting_reusable(...) -> True`。
  - `RECOMMEND_URL`：找人页地址。
  - `BossRecommendContact`、`switch_job`、`checked_filters` 仍为拒绝占位。
- Produces：`async def read_greetings(session) -> list[str]`，只读读取“打招呼语”原文列表，读完回原页。

- [ ] **Step 1：写失败测试**
  - `test_plan_search_payload_holds_only_job_material`：载荷只含 JD、事实、必须项和 history，不含 `candidates`。
  - `test_plan_search_rejects_output_outside_the_schema`：输出不合 schema 时抛 `ScreeningUnavailable`。
  - `test_no_industry_words_in_search_code`：在 `liepin_search_plan.py`、`liepin_search.py` 源码中查找两份测试岗位资料的特有词，都找不到。
  - `test_open_list_fills_conditions_and_hides_contacted`：夹具里填入的值等于 `plan_search` 输出；“隐藏已沟通”被勾选；预算记 1 次跳转加若干次操作。
  - `test_open_list_retries_once_when_results_are_empty`：第 1 次结果 0，第 2 次调用带着 history；第 3 次不会发生。
  - `test_detail_in_new_tab_is_closed_and_chat_tab_stays`（按 Task 2 结论二选一：新标签或弹层）。
  - `test_write_buttons_are_never_clicked`：夹具里有“立即沟通”“立即开聊”“超级聊聊”，整个流程这些节点都没被点。
  - `test_read_greetings_returns_all_texts`：0 条、1 条、多条三种夹具。
  - `test_risk_dialog_on_search_page_stops`：找人页出现风险弹窗时按 `stop_for_risk_notice` 处理。
- [ ] **Step 2：运行确认失败。**
- [ ] **Step 3：实现。**
  - 模型调用照 `screening._model` 的方式取模型，`effort='low'`，记 `model` 日志和岗位审计 `search_plan`（只记条件和结果数）。
  - 所有点击和输入经 `session._act`；填写之间用 `pacing.lognormal` 停顿。
  - 写入按钮只在 `assert_never_clicked` 一类的检查里出现。
- [ ] **Step 4：运行确认通过**，全量单测和 ruff。
- [ ] **Step 5：提交** `Read Liepin search results and profiles for screening`

### Task 6：演练模式与演练代办

**Files：**
- Modify：`cloakup/autopilot.py`（`first_contact` 增加 `rehearsal=False`；新函数 `run_outreach_rehearsal`；执行器安全点调用）
- Modify：`cloakup/browser_errands.py`（kind `outreach_rehearsal`，只在执行器安全点做，不在 `run_direct` 做；`request_rehearsal`）
- Modify：`cloakup/workbench.py`（路由 `POST /api/platform-cases/<case_id>/rehearsal`）
- Modify：`cloakup/daily_report.py`、`tests/test_daily_report.py`（新事件文字）
- Test：`tests/test_account_execution.py`、`tests/test_browser_errands.py`、`tests/test_autopilot.py`（或现有首聊测试所在文件）

**Interfaces：**
- Consumes：Task 5 的 `liepin_search.recommend`、`read_greetings`；现有 `screening.screen`、`decision_runtime.initial_contact_decision`、`job_quota.views_remaining`。
- Produces：`async def first_contact(manager, job, session, case, *, rehearsal: dict | None = None) -> str`。`rehearsal` 是本批演练记录（可变 dict），不为 None 时：
  - 跳过 `job_quota.allowed`／`daily_new_target` 判断和 `greeting_policy.ensure`。
  - 每位候选人写入 `rehearsal['people']`：`{'candidate_id','card_outcome','screening','decision','reason'}`。
  - Harness 返回联系时，记 `decision='contact'`，关闭详情，继续下一位，不写草稿、不授权。
  - 候选人记录加 `rehearsal_seen_at`；下一次演练跳过已有 `rehearsal_seen_at` 的人（只在 `rehearsal` 非空时跳过）。
  - 返回值沿用现有字符串。
- Produces：`async def run_outreach_rehearsal(manager, job, session, record) -> dict`。
  - 先查：必须项非空、计划存在（`plan_context`）、预算余量、详情余量。不满足就把代办标失败并写原因。
  - 然后 `job['outreach_review_budget']=min(3, views_left)`，调用 `first_contact(..., rehearsal=rec)`。
  - 读招呼语，结果写岗位审计 `outreach_rehearsal`：`{'at','record_id','searches':[{'conditions','total'}],'people':[...],'greetings':[str],'greeting_note':str,'budget':{'actions','navigations'},'ended':str}`。
  - 返回摘要。

- [ ] **Step 1：写失败测试**
  - `test_rehearsal_stops_before_any_write`：假猎聘适配和假 Harness（返回联系）；走完后 `operations`、`action_leases` 没有新记录；候选人 `outbox` 为空；没有调用 `authorize_automation`；审计里有 `outreach_rehearsal`，其中 `decision=='contact'`。
  - `test_rehearsal_opens_at_most_three_profiles_and_searches_at_most_twice`。
  - `test_rehearsal_skips_people_seen_in_an_earlier_rehearsal`。
  - `test_rehearsal_needs_must_haves_and_a_plan`：两种缺失都不开批，原因写清。
  - `test_rehearsal_ends_cleanly_when_budget_runs_out`（Review Focus 2）。
  - `test_rehearsal_with_no_usable_cards_ends_without_opening_profiles`（Review Focus 1）。
  - `test_rehearsal_does_not_use_first_contact_quota`：首聊额度为 0 时演练仍能跑；当天首聊计数不变。
  - `test_rehearsal_errand_waits_for_the_executor`：执行器不在运行时，请求保持排队并写原因。
  - `test_boss_first_contact_unchanged`：现有 BOSS 首聊测试不改断言全部通过。另加一条断言：BOSS 调用不传 `rehearsal`。
- [ ] **Step 2：运行确认失败。**
- [ ] **Step 3：实现。**
  - 执行器在 `run_browser_errands` 中：只读平台在 `READ_KINDS` 之外，另做 `outreach_rehearsal`（每轮最多一条）。
  - 事件文字：开始一句、结束一句（“演练完成：搜索 N 次，看了 M 位，建议联系 K 位；未开聊、未发送”），同步 `daily_report`。
- [ ] **Step 4：运行确认通过**，全量单测和 ruff。
- [ ] **Step 5：提交** `Rehearse Liepin first contact up to the Harness decision`

### Task 7：岗位页的“演练一批”与结果展示

**Files：**
- Modify：`cloakup/web/sourcing.js`（猎聘岗位页加按钮和“首聊演练”区）
- Modify：`cloakup/workbench.py`（`GET /api/cases/<id>/rehearsals`，返回最近 10 批 `outreach_rehearsal` 审计；状态快照里不带全文）
- Test：`tests/test_web_platform.py`、`tests/test_workbench.py`

**Interfaces：**
- Consumes：Task 6 的审计结构、路由 `POST /api/platform-cases/<case_id>/rehearsal`。

- [ ] **Step 1：写失败测试**
  - `test_rehearsal_results_route_returns_recent_batches`。
  - 前端：`test_liepin_job_page_shows_rehearsal_button_and_results`：每批显示时间、预算用量、搜索条件和结果数、每位候选人（编号，不显示姓名）的卡片结论、必须项逐条结论、Harness 决定与理由，以及招呼语原文或“未能确定招呼语”。
  - `test_rehearsal_button_hidden_for_boss_jobs`。
- [ ] **Step 2：运行确认失败。**
- [ ] **Step 3：实现。** 跟随文件现有紧凑写法。请求成功提示“已排队，执行器在安全点处理，约几分钟”。
- [ ] **Step 4：运行确认通过**，全量单测和 ruff。
- [ ] **Step 5：提交** `Show Liepin outreach rehearsals on the job page`

### Task 8：上线

- [ ] **Step 1**：把本地 `cloakup/` 拷到容器 `/tmp/<新目录>`，用只读脚本对线上数据演练。
  - 确认 BOSS 首聊、收件计算结果与旧代码一致。
  - 确认猎聘只多出代办类型，没有新的会发给候选人的内容。
- [ ] **Step 2**：重建。按发布流程为 BOSS 任务新建草案、验收（36 项）、发布，BOSS 不恢复（冷静期）。
- [ ] **Step 3**：在猎聘岗位页点“重读 JD”，确认 snapshot 写入、必须项草稿出现。交管理员核对必须项、在规划端发起规划。
- [ ] **Step 4**：管理员确认后点“演练一批”。检查日志：页面操作、整页跳转在预算内；没有风险提示；`operations`／`action_leases` 没有新增；演练结果完整。把结果给管理员看。
- [ ] **Step 5**：更新 CLAUDE.md 补充说明（猎聘演练入口、JD 读取、搜索条件调用），提交 `Document the Liepin outreach rehearsal`。

## 附录：页面摸底结果（2026-11-30 Task 2）
完整记录见 `data/analysis/2026-11-30-liepin-page-recon.md`（本机，不入库）。骨架采集文件是 `data/analysis/liepin-pages-20261130-124336.json` 到 `-124559.json`（深度 40，没有截断）。选择器由实现者从这些骨架里取，并用离线夹具复现结构。

**职位详情（Task 3）**
- 地址：`https://h.liepin.com/job/gethjobdetail?hjobId=<encrypt_id>&tab1=Details`，在新标签页打开。读完关闭这个标签，回沟通页。
- 读“职位要求”段：工作年限、学历要求、统招、语言、行业、“职位描述”正文。工作地点在“职位基本信息”段。

**找人页（Task 5）**
- 地址：`https://h.liepin.com/search/getConditionItem`。
- 条件区：
  - 关键词，可选“包含全部／任意关键词”。
  - 职位名称、公司名称，各自可选“全部／目前／过往”。
  - 目前城市、期望城市、工作年限选项、教育经历选项、统招、院校、当前行业、当前职位、活跃度、跳槽频率。
  - 不使用年龄、性别。
- 结果工具栏：隐藏已查看、隐藏已沟通、“共 N 位人选”。卡片上有“立即沟通”，永不点击。

**简历详情（Task 5）**
- 点卡片后在新标签页打开 `/resume/showresumedetail/?...res_id_encode=<id>...`。`res_id_encode` 作为 `geek_id`。
- 打开时可能弹出促销弹窗（优惠券，右上角有关闭）：登记为“可关闭的提示”，只点它自己的关闭，不点领取。风险词弹窗照旧即停。
- 写入或付费按钮永不点击：立即沟通、超级聊聊、推荐职位、查看联系方式、收藏、转发、索要附件。

**打招呼语（Task 5、6）**
- 地址：`https://h.liepin.com/im/mycommonlanguage?sayhi=true`。
- 单选列表：`.text-radio`，选中的是 `.text-radio-active`。分类标签：中性、急切、轻松、自定义、按职位设置。
- 确定规则：“按职位设置”里有本职位的就用那条，没有就用选中的通用打招呼语。`read_greetings` 改为返回 `{'selected': str|None, 'by_job': {职位名: str}}`；读不到时才写“未能确定招呼语”。
