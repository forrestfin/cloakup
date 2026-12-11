# CLAUDE.md

## 项目概述
本机运行的 BOSS 直聘寻访自动化工作台：CloakBrowser 操作网页，DeepSeek Harness（Anthropic 兼容网关）做决策，确定性执行网关负责授权、去重与回执核验。Python 3.12，Postgres，目前线上是 Mac + Docker 部署；切换到 Windows 专用机之后改为 Windows 原生部署（Docker 只用于回滚），前端为原生 JS（`cloakup/web/`）。概况见 `README.md`，策略来龙去脉见 `docs/architecture-boundaries.md`。

## 最高准则（2026-11-28 管理员确定）
1. **Harness 驱动，不是固化流程**：本平台由 LLM Harness 驱动，要能高度适配目标网站的操作流程，具备最大的容错性和自主性；尽可能减少人的介入，只有必要的业务事实才交给人。
2. **安全性是头等大事**：减少或避免机器人式的行为。

设计与取舍先按这两条判断；下面“不能破坏的约束”和“禁止事项”继续有效。

## 常用命令
- Python 只用项目 `.venv`（uv 管理），不要用全局 Python：`.venv/bin/python`（切换到 Windows 专用机之后，专用机上是 `.venv\Scripts\python.exe`）
- 运行单个测试：`.venv/bin/python -m pytest tests/test_followup.py::test_xxx -q`
- 运行全部单元测试：`.venv/bin/python -m pytest tests -q`（不依赖真实凭据；`tests/e2e_*.py` 需真实浏览器，不在默认集）
- 静态检查：`.venv/bin/ruff check .`（只拦 E9/F/B，无格式检查、无类型检查）
- 用新代码重建服务（切换前，目前线上是 Mac + Docker）：`.venv/bin/python scripts/docker_up.py --reuse-runtime`（约 1 分钟，重建会中断任务）；日志 `docker compose logs app`
- 切换到 Windows 专用机之后（手册 `docs/windows-install.md`），SSH 进去在 `D:\cloakup` 下运行：用新代码更新 `.venv\Scripts\python.exe scripts\windows_up.py`（拉代码 → 请启动器停下工作台 → `uv pip sync requirements-windows.lock` + `uv pip install --no-deps -e .` → 重新运行计划任务 `cloakup-workbench`；会中断任务）；启动 `schtasks /Run /TN cloakup-workbench`（不要在 SSH 里直接运行 `scripts\windows_run.py`，那样没有桌面）；停止 `type nul > data\launcher\stop`
- 日志（切换到 Windows 专用机之后直接读专用机上的文件）：结构化日志 `data/logs/<event|state|action|model|error>-<日期>.jsonl`；工作台控制台输出 `data/logs/workbench-console-<日期>.log`；日报 `data/reports/<日期>.md`；健康 `curl 127.0.0.1:8766/api/health`
- 切换到 Windows 专用机之后 Docker 只用于回滚（Windows 运行期间 Mac 上不运行，任何时候只允许一台机器在运行）：命令同上面的 `docker_up.py --reuse-runtime`、`docker compose logs app`

## 目录结构
- `cloakup/autopilot.py`：账号执行器主循环（收件同步 → 回复 → 首聊），`sync_and_follow`、`dispatch_reply`
- `cloakup/decision_runtime.py`：每个会话的动作准入（`capabilities`）、程序直办（`direct_proposal`）、Harness 决策与暂缓（`hold`）
- `cloakup/answering.py`、`faq.py`、`facts.py`：静态答复路由；岗位依据分两处：已确认事实 + 岗位 FAQ（管理员补答进 FAQ）
- `cloakup/conversation_semantics.py`：对话理解与脱敏 `redact`；`followup.py`：追聊与体验底线；`resume_closure.py`：收简历致谢
- `cloakup/screening.py`：首聊前初筛，脱敏资料逐条对照岗位必须项（符合／不符合／看不出），明确不符合就不开聊
- `cloakup/outreach_level.py`：按平台的首聊额度级别表与升降级（目前只有猎聘）
- `cloakup/liepin_contact.py`：猎聘首聊（开聊弹窗、人工阶段、“我发起的”接手与回执）
- `cloakup/attention.py`：管理员待办（由真实状态推导，`reconcile`）；`agent_workspace.py`：草案、隔离验收、发布与签名
- `cloakup/workbench.py`：HTTP 服务、任务管理、重启恢复；`boss_*.py`：BOSS 页面适配；`logbook.py`：结构化日志
- `cloakup/browser_isolation.py`：平台浏览器隔离校验（资料目录不共用、指纹种子不相同，新目录预写种子；不通过拒绝启动并生成待办，2026-12-09）
- `cloakup/process_dirs.py`：模型调用和隔离验收留下的过程目录（`harness/runtimes`、`harness/calls`、`agent-lab`、`scenario-simulation`）只留 7 天，`cloakup web` 启动时一次、之后约每天一次（2026-12-09，之前从不清理，7 天涨约 15GB）
- `tests/test_<模块>.py`：与模块一一对应
- 菜单 → 页面 → 代码对照：docs/workbench-map.md

## 不能破坏的约束（测试都有覆盖）
1. **先核验再发送**：发送前核实当前会话收件人与岗位；核不实就只放下这一条。
2. **送达以回执为准**：拿不到回执记为 `delivery_unknown`，不自动重发。
3. **发送先占位**：写平台的动作先在 `operations`／`action_leases` 占位。
4. **恢复轮次只读**（`autopilot.recovery_pass`），只允许同意接收候选人主动发起的简历。
5. **单条问题不停整单**：只有页面级问题（登录失效、平台验证、未发送草稿、页面换了）才暂停任务。一个岗位连续读取超时只放下这个岗位；执行器意外出错由系统有上限、带退避地自动重启（重启后第一轮只读；只读轮只打开原会话核验、同意接收简历、资料或回执待核验的会话，不为回复滚动；执行浏览器在两轮之间或时段外断开的记 `browser_closed_idle`，重启后不跑只读轮，2026-12-04 Mac 睡眠后），到上限或遇到启动前置检查拒绝才生成待办；需要人处理的错误（登录、验证、草稿、授权等）不自动重启（2026-11-28）；其中 CloakBrowser 连不上授权服务器（退出码 78）是暂时的网络问题，按执行器出错自动重启，授权无效、席位用满仍等管理员（2026-12-04）。页面级还是单条问题按错误类型（`SourcingError.error_level`／`error_code`）判断，不再匹配报错文字；没标类型的旧错误按原关键词兜底并记 `untyped_error_fallback` 日志，发现后补上类型（2026-11-28）。
6. **发布走草案与隔离验收**：运行中的任务不直接换版本；例外是 `faq_answers.apply`、`job_changes.apply` 与 `job_changes` 的 `must_haves`（必须项）在安全点换绑，新岗位和必须项改动须先通过本岗位的隔离验收（必须项 2026-11-27 管理员决定）。代码更新且发布内容（计划、岗位、事实、FAQ、话术、提示词、模型、必须项，以及含话术的 `prompts.py`、`greeting_policy.py`、`communication_policy.py`、`conversation_semantics.py`、`decision_runtime.py`、`autonomy.py`、`page_advisor.py`）都没变时，由系统自动发起草案、完整隔离验收（与人工同一门槛）、发布并恢复，同一份代码最多试 2 次，失败生成待办（2026-11-28 管理员确认）。
7. **候选人身份不进模型**：`redact` 隐去姓名、称呼、联系方式、证件／平台标识、年龄性别、附件文件名；单位、学校、城市保留；只隐去、不整段拒绝（2026-11-24 管理员确认）。Harness 决策载荷只含意图标签与资料状态（首聊前初筛另加 `screening.passed`／`unclear_count`）。首聊前初筛（`screening.py`）把经 `redact` 脱敏的资料正文送模型，是独立调用、不进 Harness 载荷，不另设授权记录（2026-11-27 管理员确认）。页面恢复顾问与定位替换（`page_advisor.py`）也是独立调用、不进 Harness 载荷：顾问只送固定界面用词表里的菜单名、按钮名、弹窗标题与区域角色，表外文字一律不送；定位替换只送不含文字与属性值的页面骨架，行／卡片以下只留标签与层次（2026-11-28 管理员确认）。猎聘“定搜索条件”（`liepin_search_plan.py`）也是独立调用、不进 Harness 载荷，只送经 `redact` 的岗位资料（JD、已确认事实、必须项、以往搜索统计），不送任何候选人信息（2026-11-30 管理员确认）；岗位页“猎聘搜索条件”的补充说明经 `redact` 后同样只进这次调用，固定条件覆盖模型给的同名字段（2026-12-04 管理员）。
8. **岗位信息只作为参数**：代码、正则、提示词里不写死任何岗位或行业的词。
9. **不让候选人不适**：追聊受 `followup.py` 顶部底线约束（无回复者最多 1 次、回复后沉默最多 2 次、未读不追、已读后 ≥72 小时、只在 9–20 点），配置只能更严。
10. **薪酬不报数字**：只说已确认的结构，数字类追问回“进一步详聊”（`communication_policy.SALARY_POLICY`）。

## 代码规范
- 跟随所在文件既有写法（大量紧凑单行），不顺手大面积重排格式。
- 面向管理员的提示、事件消息、待办用中文，说清“发生了什么、做了什么、要不要人处理”。
- 重试、冷却、等待用 `pacing.jitter`／`lognormal`，必须有上限。
- 会暂停任务、改变执行阶段或写平台的新路径，同时写 `logbook.log`；暂停带 `actor` 和 `reason`。
- 改 `autopilot.py`、`selection_recovery.py`、`workbench.py` 的事件文字时，同步 `daily_report.EVENT_RULES` 和 `tests/test_daily_report.py`。
- 需要管理员处理的状态必须在 `attention.reconcile` 生成待办，并在状态解除后自动关闭；不要只写一行日志或原因。

## 工作流规则
- 先定位根因再改：修 bug 先写能复现的测试（测试名或注释写明日期和现场，如“11-22 候选人 30”）。
- 每批改动跑全量单测和 ruff，一批一个提交。
- 涉及多个文件或方案不确定（尤其隐私、追聊、发送规则）时，先给方案等确认。
- 发给候选人的新话术、补发或更正，上线前把原文给管理员确认。
- 会给候选人发消息的改动，上线前先用新代码对线上数据只读演练影响范围（见补充说明）。
- 不改与当前任务无关的代码，发现的问题单独列出；新增依赖先征求同意。
- 已启用 Superpowers 插件，按场景使用其技能：排查线上异常用 `systematic-debugging`；修 bug、加功能用 `test-driven-development`（先写失败的复现测试）；多文件或规则类改动先用 `brainstorming` → `writing-plans` 出方案，确认后用 `executing-plans`；宣布“已修好／已上线”前用 `verification-before-completion`（以测试输出、日志、回执为证据）；合入前用 `requesting-code-review`。
- 与本文件冲突时以本文件为准：不能破坏的约束、上线流程（发布签名、隔离验收）、给候选人发消息前确认原文，都优先于插件的通用建议；不用 git worktree 并行改线上相关代码（同一时间只有一个维护方）。

## Git 约定
- 当前工作分支 `cursor/resume-text-invite-policy`；不要直接推送 `main`，不要 `--force`。
- 提交信息用英文祈使句标题 + 正文写清根因与影响（沿用 `git log` 风格），不加署名行。
- 计划新建**私有**仓库推送完整历史（`gh repo create <名称> --private --source . --push`），原远端改名 `old`。

## 禁止事项
- 不提交 `data/`（数据库密码、飞书凭据）、`.env*`、`.tmp_incident/`。
- 不手工改线上数据库里的候选人记录来“修数据”；用代码里的幂等恢复逻辑在执行器安全点处理。

## 补充说明
- **发布签名**：`agent_workspace.signature` 按平台算（平台取自任务的 `engine`），含共用执行文件（`SHARED_RUNTIME_FILES`，含 `page_advisor.py`、`sourcing_platform.py`、`contact_filter.py`、`outreach_level.py`）加该平台文件（`PLATFORM_RUNTIME_FILES`；BOSS 为 `boss_chat.py`、`boss_contact.py`、`boss_recommend.py`、`boss_selectors.py`、`boss_adapter.py`、`boss_access.py`；猎聘为 `liepin_*.py`（含 `liepin_resume.py`）加其导入闭包里的 `boss_chat.py`、`boss_contact.py`、`boss_selectors.py`、`boss_recommend.py`）的哈希：改共用文件所有平台都失效，改某平台文件只影响该平台，改这四个 BOSS 文件两个平台都失效（2026-11-28 猎聘第 1 批；2026-11-29 第 2 批补猎聘；2026-12-01 第 3a 批补 `contact_filter.py`、`liepin_requests.py`；2026-12-02 第 3b 批补 `liepin_contact.py`、`outreach_level.py`）。改了这些文件，更新重启后已发布版本失效，自动恢复会失败（`auto_resume_failed:release_changed`，并生成待办）。上线流程：重建（`docker_up.py --reuse-runtime`；切换到 Windows 专用机之后为 `windows_up.py`）→ `POST /api/tasks/<id>/agent-workspace/draft` → `.../test`（mode=validate，9 个场景；猎聘岗位有招呼语时多一个“我方打招呼后候选人回复”，共 10 个）→ `.../publish` → `POST /api/account-tasks/<id> {"action":"resume"}`，写请求带 `X-Cloakup-Token`（取自 `/api/state`）。多个改动尽量合并一次上线。 只有执行代码变了时，上述流程由系统自动完成（见约束 6）；上线后的第一次发布仍需手动一次（旧验收记录缺少新的比对字段）。
- **读线上数据**：目前（Mac + Docker）`DATABASE_URL` 只在容器入口进程里设置，脚本要自己用 `/run/secrets/postgres_password` 组装，否则会连到 `/data/data/cloakup.db` 旧 SQLite（空）；脚本放 `.tmp_incident/`，`docker compose cp` 进容器运行。切换到 Windows 专用机之后：在专用机本机运行脚本（`.venv\Scripts\python.exe`，脚本放 `.tmp_incident/`）；`DATABASE_URL` 只在启动器给工作台的环境里设置，脚本要照 `scripts/export_config.database_url` 用 `data\docker\postgres-password` 拼本机 Postgres，否则会连到 `data/data/cloakup.db` 旧 SQLite（空）。
- **只读演练**：目前（Mac + Docker）把本地 `cloakup/` 拷到容器 `/tmp/newpkg`（`chmod -R a+rX`），脚本里 `sys.path.insert(0,'/tmp/newpkg')`，对线上数据只读计算谁会收到什么。切换到 Windows 专用机之后：拷到专用机仓库外的目录（如 `D:\drill\newpkg\cloakup`），脚本里 `sys.path.insert(0,r'D:\drill\newpkg')`，在本机只读计算，不用 `docker cp`。
- **核对“系统没回答”**：已确认事实和岗位 FAQ 两处都要查；“确认收到、等待核实”不是回答（`decision_runtime.answer_sent`）。
- **平台风险提示**：平台提示框出现“操作过于频繁”“环境存在异常”“账号存在异常”时立即暂停并生成待办（当时没有任务在跑则只记录并生成待办），任何自动路径都不恢复，只能管理员恢复；恢复后当天不再首聊（2026-11-28 管理员确认）。“外挂”“插件工具”“第三方工具”“违规”“封禁”“限制使用”属硬风控（`access.HARD_RISK_NOTICES`，反自动化类警告）：同样即停，成员记录 `platform_risk.level='hard'`，管理员恢复后当天和次日都不首聊，待办建议先人工登录 BOSS 查看账号状态和平台通知（2026-11-28 外挂警告后加固）。管理员可对某一天的“次日”破例（`autopilot.HARD_RISK_SECOND_DAY_WAIVED`，代码改动；恢复当天不破例；2026-12-03 BOSS 破例一次）。硬风控后账号冷静 3 个自然日（`access.HARD_RISK_COOLDOWN_DAYS`；提示当天 D 到 D+3 日 24 点，D+4 日 0 点起才可恢复，上海时间）：期间系统和管理员的启动／恢复都被拒绝（`platform_risk_cooldown`），浏览器代办也不做，由人登录 BOSS 处理消息；期满后仍只能管理员恢复（2026-11-28 管理员选定低强度自动）。冷静期按账号、按平台记（库里 `platform_risk_cooldown/<平台>`，BOSS 为 `boss`；疑似风险提醒同样是 `platform_risk_suspect/<平台>`；猎聘的冷静期与 BOSS 互不影响，2026-11-29 猎聘第 2 批；任何一次硬风控都刷新，任务全部停止时也记）；运行入口 `Workbench.create`（`/api/runs`）在冷静期内拒绝除管理员登录、打开浏览器外的一切 BOSS 运行，环境检查也不打开 BOSS 页面。一闪而过的提示由隔离环境里的只读记录器（`access.RISK_RECORDER`，MutationObserver，不改页面、不进页面主环境）只在 BOSS 页面上挂，记下命中的词和时间（最多 20 条，10 分钟没被取过自行断开），每次风险检查（observe、`HEALTH_JS`、`RECOVERY_GUARD_JS` 都内嵌 `RISK_FLASH_JS`，结果在 `risk_flash`，与当场看到的 `risk_notice` 分开，日志带 `source`）以及跳转、刷新、点菜单离开前（`WebSession.check_risk_flash`，只读、不计预算）取出，按看到风险提示处理；登录／打开浏览器会话和诊断读到的交给 `platform_risk_stop(None, …)` 记下、不停管理员操作；后来的硬风控把未确认的一般风控记录升级为 hard。页面跳转后 `BrowserSession._settle` 重新挂上，挂不上记一次 `risk_recorder` 日志、退回只在检查时看。候选人消息和简历里的同样字样不算。
- **猎聘第 2 批只读接入**（2026-11-29，第 3a 批起已打开回复，见下条）：猎聘与 BOSS 各用自己的浏览器资料、会话、预算、休息计时、冷静期和执行器；`self_heal=False`。只读期（`writes_enabled=False`）不纳入验证后发布（R1，启动时记 `release_gate_exempt`），执行器只读、从不打开会话、从不发送；仍未接入的写入口（首聊、接收简历、接受交换）照旧抛 `PlatformWriteDisabled`，按页面级问题暂停。首页常驻合规公告只在首页排除。
- **猎聘第 3a 批：回复**（2026-12-01）：开关 `writes_enabled=True`、`origin_gate=True`、`contact_filter=True`（`outreach_enabled` 当时为 False，3b 已打开，见下条）。接手“新招呼”里候选人发起的会话（`conversation_origin`，一经判定不改；3b 起另接手本机有首聊记录的“我发起的”会话），管理员手动发起的（最早一条是我方、本机没有系统发送记录）不回复、不追聊、不索要；读不出来源的按放下的会话退避。读完点“新招呼”再点“全部”取消选中，不耗整页跳转。还没建档的会话点开后认不出岗位（头部读不出沟通职位等单条原因）当天跳过、不进选中恢复，之前留下的这类待核验记录一并释放（2026-12-04）。发出的文字（答复、追聊、文字索要）先查联系方式（网址、微信、微博、邮箱、电话），命中不发、记日志、生成待办（不附号码）。索要简历 12-07 起自动（`liepin_requests.LIEPIN_ASK_RESUME_AUTO=True`，此前人工一次，12-06 管理员亲手点过并采集了前后页面）：先占位，点前复读会话核实收件人与沟通职位、按钮唯一可点，只点会话工具栏的要简历按钮一次，点后弹出的确认框“确定向对方…简历吗？”核对标题、“确定”唯一后点确定（对不上不点、停下；12-07 10:42 第一次自动时漏了这一步，被当成看不懂的弹窗停了任务）；回执＝按钮变为不可点且会话里多了一张我方卡片（`pending`），没看到回执记 `awaiting_verification`、不重点，之后看到卡片补记；转自动时还在等管理员点的改记 `superseded`、待办关闭，由系统重新决定。测试默认仍钉在人工阶段（`tests/conftest.py`）。候选人发来的卡片类消息（附件、平台卡片、交换联系方式请求）不自动回复、转人工待办，3a 不同意交换。R1 发布豁免已去掉：猎聘任务与 BOSS 一样走草案、隔离验收（模拟按猎聘能力集合）、发布，必须项改动走本岗位隔离验收。
- **猎聘第 3b 批：首聊**（2026-12-02 管理员决定）：
  - **开关**：`outreach_enabled=True`，执行器排首聊批次；`liepin_contact.LIEPIN_FIRST_CONTACT_AUTO=True`（12-03 管理员转自动；此前是人工阶段，下面“人工阶段”一条留作说明；测试默认仍钉在人工阶段，见 `tests/conftest.py`）。探索和非托管运行仍不支持，只由账号任务运行。
  - **人工阶段**：Harness 决定联系后系统不点任何按钮，记一条 `admin_pending` 首聊记录、关详情，生成待办 `liepin_first_contact`（职位名、招呼语原文、简历标识、详情页地址、操作顺序），请管理员亲手打一次招呼。一次交出一位，每天至多 5 位（12-03 管理员由 1 位放到 5 位，代点的已对上不再挡后面的交出）；有一条在等管理员代点时不再开批；7 天没人处理记录作废、这位不再联系。管理员关待办备注写“已发”＝已发出（记录继续等核对），写别的＝不联系（记录作废）；待办提醒交出后到亲手打招呼前别用同一招呼语在同一职位上联系其他同姓的人（12-02 终审）。回复和追聊照常。
  - **职位与招呼语**：职位用岗位绑定的猎聘职位，招呼语用岗位的 `desired_greeting` 原文（管理员在平台预存，系统只选用、不写不改），先过联系方式检查。弹窗里必须有全等且唯一的一条；平台上改了而岗位记录没改，就放下这个岗位的首聊并生成待办。
  - **开聊弹窗（自动阶段）**：先占位。详情页点“立即沟通”（已是“继续沟通”记为已联系、不点）→ 等“请选择职位开聊”→ 选绑定职位、选全等的招呼语（弹窗默认选中的那条不可信）→ 重读核对两样一致 → “立即开聊”→ 之后的“一键免费开聊”推荐窗只点 ×。没弹窗就出现已发送提示：记 `delivery_unknown`，按页面级问题暂停。页面预算不够一次开聊就不起草。
  - **永不点击**（`liepin_selectors` 的 `forbidden`；弹窗内目标 `never_replace`）：免费开聊、推荐窗里的全选与勾选框、“七天内不再提示”、修改打招呼语、去发职位、超级聊聊、推荐职位、索要附件、查看联系方式、继续沟通、搜索卡片上的立即沟通、批量查看、全选。关弹窗先按标题认出是哪一种。
  - **接手“我发起的”**：有未对上的首聊记录（或已开自动）时，读沟通列表的同一趟多读“我发起的”标签，否则不读。记录与会话对上要同时满足：称呼第一个字、沟通职位（岗位名或绑定的猎聘职位名）、首条我方消息与招呼语原文全等、时间对得上，且唯一；消息时间读不出就不接手（有上限地重试后按 `time_unreadable` 记为没对上），行上时间读不出也不打开（12-02 终审）；只在把“我发起的”读全的一轮才下结论。12-07 起分不清（同一岗位先后给同姓的人发同一句招呼）时再比会话头部的年龄、工作年限、学历（`liepin_contact.traits`，只在本机比，差 1 年不算不同），以前判 ambiguous 的重新打开核对一次（`reopen_ambiguous`）；本岗位还有 6 小时内发出、没对上的同姓招呼时先不联系同姓的人（`surname_pending`）。对上后记 `sent`（管理员代点的记 `approval_actor='admin_on_behalf'`）、会话按系统发起接手、待办自动关闭；对不上的仍按管理员手动发起，不接手。
  - **回执**：第一步是详情页按钮变“继续沟通”，第二步是在“我发起的”里对上会话；第一步拿不到记 `delivery_unknown`，不重发；第二步一直对不上时记录保持 `sent`、回执里没有会话，超过 24 小时生成待办 `liepin_first_contact_unmatched`（对上后自动关闭）。
  - **收简历**（12-07 陈姓候选人现场起自动）：候选人消息里并列的附件卡片有恰好一项“附件简历”就记为收到简历（标记不进消息编号）；执行器点那一项弹出“附件预览”，只收 PDF 原文件响应或浏览器下载（不把页面图片当简历），没拿到就点标题栏第一个图标（下载，三个图标对得上才点），之后只点最后一个图标（关闭，收尾不受预算限制，关不掉按 Esc，仍关不掉由之后的读取按看不懂的弹窗停下）；存档、推飞书、致谢与 BOSS 共用 `resume_archive`／`resume_closure`，下载不到生成“简历未能归档”待办（`liepin_resume.py`）。只有“在线简历”的卡片仍按卡片转人工。
  - **仍由人做**：其他卡片类消息、交换联系方式（索要简历 12-07 起自动）。
- **猎聘首聊演练**（2026-11-30，方案 A）：
  - **读 JD**：绑定猎聘职位时只读读取职位详情（`/job/gethjobdetail`）的 JD，写进岗位快照；已绑定的岗位可在岗位页点“重读 JD”（`jd_read` 代办）。
  - **必须项草稿**：读到 JD 后由模型生成必须项草稿（`job_sourcing.must_have_drafts`，不参与初筛、不进计划签名），同时生成待办；管理员核对保存后才生效。只读期保存必须项不走隔离验收（执行器空闲时直接生效，在跑时等安全点换上）；第 3a 批起猎聘可写，必须项改动走本岗位隔离验收。
  - **演练入口**：岗位页“演练一批”排 `outreach_rehearsal` 代办，只在猎聘执行器的安全点做，每轮一条；放开首聊后照常可用，不占首聊额度。
  - **演练过程**：走正式首聊链路，依次是定搜索条件（`liepin_search_plan`，独立调用）、找人页搜索、列表初筛、最多打开 3 份详情（新标签页，身份对不上就放下）、逐条对照必须项、Harness 决定。决定“联系”就停，不写草稿、不授权、不点任何写入或付费按钮。
  - **演练结果**：写岗位审计 `outreach_rehearsal`，岗位页“首聊演练”区展示，候选人只显示编号。
  - **找人收窄（所有猎聘岗位通用，2026-12-04 管理员）**：每次正式搜索记 `search_run` 审计；定条件时历史带上之后初筛的审阅、通过数和各条必须项（按序号）筛掉的人数（`liepin_search_plan.run_history`）；最近连续 n 次 3000+ 由代码按“目前职位 → 全部包含 → 活跃度（选项核实前跳过）→ 工龄下限 +2”的前 n 步收紧，连续过少按反顺序放宽（`adjust`，管理员固定的字段不动）；上一次结果 50–500、审阅至少 2 人且通过过半就直接沿用、不问模型（`reusable`）；每批最多搜一次，只有 0 个结果才放宽再搜。
  - **演练额度**：开批前要求本小时整页跳转至少剩 3 次、页面操作至少剩 30 次，不够就排队等。打开详情计入当天看资料上限，BOSS 与猎聘分开计数。
  - **收尾**：先读招呼语（`/im/mycommonlanguage`，按职位设置优先，否则用选中的通用打招呼语），再回沟通页。关详情标签、回沟通页这两步收尾不受预算限制。
  - **中途停下**：暂停、休息、时段结束都会让演练停下并关闭详情；被取消的演练记为失败并留待办，不会自己重跑。
  - **促销弹窗**：只点它自己的关闭按钮，风险提示照旧立即停。
- **自动恢复的共同规则**：有上限、带退避、先只读。放下的会话、回执不明按次数退避并有终点，挂起的决策退避到 4 小时封顶（见 `docs/superpowers/specs/2026-11-28-batch1-self-recovery-backoff-design.md`）。
- **节奏与总量上限**：首聊按平台各数各的，互不占用；下面是 BOSS 第 1 级的值（12-03 起 BOSS 按级别表逐级放开到每天 20，见下条“首聊额度分级”），猎聘的首聊、看资料、页面操作和整页跳转按级别表（见下条），其余规则两个平台相同。BOSS 账号每天首聊最多 8 次（`job_quota.ACCOUNT_DAILY_CAP`，任务配置更大按 8 算），每小时不超过 `ceil(当日额度 ÷ 当天执行时段小时数 × 1.5)` 且最多 2 次，两批首聊至少间隔约 15 分钟，每批最多打开 3 份推荐资料；沟通列表约每 20 分钟读一次（`account_execution.POLL_FLOOR_SECONDS`，配置的 `poll_seconds` 低于 1200 按 1200 算，开聊批次结束后也不立即重读）；页面操作（点击、输入、跳转刷新、打开会话、滚动列表）按账号每小时最多 40 次、每天最多 250 次，其中整页跳转（打开网址、刷新、后退）每小时最多 6 次：用完后本小时不再整页跳转，执行器下一轮起等下一个整点、不碰页面，首聊批次、页面自愈、浏览器代办开始前要求至少还剩 3 次；执行器连续运行约 50 分钟后休息 `jitter(900)`（限制在 10–20 分钟，`account_execution.duty_tick`，计时按账号存库、重启不跳过），休息期间不读、不点、不跳转，代办、页面检查和自愈也不做；单次 BOSS 运行（只读同步、读推荐、绑定、代办、探索）同样要在执行时段上限内且执行器不在休息；非只读的 `boss_autopilot` 和未托管的寻访 `automation_task` 不再从运行入口启动，自动沟通只由账号任务运行（`account_task_required`）。预算（含整页跳转）拒绝是有类型的等待（`item/action_budget`），不计恢复失败、不计开聊入口失败；候选人申请发简历时的快速重读每个申请最多 2 次；一批首聊共用一个审阅额度。以上配置只能改得更严；登录、验证码、风险提示等停止类检查不受预算限制（2026-11-28 管理员确认；同日外挂警告后由 ×2、150／1500 下调到 120／1000，选定低强度自动后再下调到 40／250）。
- **首聊额度分级（猎聘、BOSS）**（2026-12-02 管理员决定）：目标是在保证质量的前提下把平台额度用起来——BOSS 每天 20、猎聘每天 50，是平台额度也是最高上限；BOSS 12-03 起同样分级（管理员选定分级快升）：级别表 `outreach_level.LEVELS['boss']` L1–L3，每天首聊 8／12／20，每小时 2／3／5，每天看资料 24／36／60，每批最多看 3／3／4 份，两批间隔约 15／15／12 分钟，页面操作每小时 60／60／80、每天 350／350／450，整页跳转每小时 6／6／8；L1 的首聊各项与之前的固定上限一字不差，页面操作 12-03 因回复积压由 40／250 提到 60／350（管理员决定）；L3 与猎聘 L3 相同；同日起回复优先：收件因预算没读完的一轮不开首聊批次，开一批首聊前本小时和今天还要剩 `ACTION_HEADROOM` + `autopilot.OUTREACH_INBOX_RESERVE`（20）次页面操作；升降级、风险回退、管理员只能调低或锁定的规则与猎聘相同（BOSS 不读平台剩余额度）。猎聘级别表 `outreach_level.LEVELS`（L1–L5，只能改得更严）：每天首聊 5／10／20／35／50，每小时首聊 2／3／5／8／11，每天看资料 24／30／60／105／150，每批最多看 3／3／4／6／6 份，两批间隔约 15／15／12／10／8 分钟，页面操作每小时 40／50／80／110／140、每天 250／300／450／600／750，整页跳转每小时 6／6／8／10／12。实际每天首聊上限 = min(级别值, 任务配置, 平台剩余主动沟通)，平台剩余读不到就忽略这一项并记日志；任务配置里猎聘最高可填 50（级别表最高一级，`job_quota.limit_ceiling`），BOSS 的范围不变（更大仍按 8 算）。自动首聊开启当天从 L1 起（人工阶段不评级，管理员代点的不计）；一个工作日里没有风险提示、首聊没有页面级暂停、回执不明不超过 1 条且至少发出 1 次系统首聊，下一个工作日升一级，一次都没发出保持原级；连续两天回执不明超过 1 条退一级并生成待办，已在 L1 时级别不动、待办照样生成；平台风险提示照旧即停、只能管理员恢复，恢复时级别退回 L1（`outreach_level.reset`；读到提示时没有运行中的猎聘任务则当场退回），回退当天和之前的日子都不再用来升级，最早由回退后的第一个完整的干净工作日升级。锁定只拦升级，不拦降级。级别按平台存库，管理员可调低或锁定（`POST /api/outreach-level/<平台>`）；12-03 起显式带 `"raise": true` 也可直接调高（管理员当天把 BOSS 调到 L3、猎聘调到 L5，“以平台额度为上限，一步到位”），风险提示照样退回 L1；任务页显示当前级别。额度是上限不是目标，不为凑数放宽初筛。每天额度 35 个以上的级别（猎聘 L4、L5）每批首聊 2–3 个（其余 1–3 个随机）；猎聘一批审阅的人都不符合必须项时约 12 分钟后换一批再找，BOSS 仍约 30 分钟（`autopilot._batch_range`、`_screened_out_backoff`，2026-12-04 管理员）。
- **页面问题处理好后自动继续**：因登录失效、验证码、输入框有未发送文字暂停的任务，执行时段内约每 10 分钟只读查看一次，页面完全正常就自动恢复（第一轮只读）；系统不替人登录、填验证码、清除或发送输入框文字；平台风险提示暂停与管理员暂停永不自动恢复。
- **来信优先于首聊、新会话核不上只放下这一条**（2026-12-10 管理员确认，设计 `docs/superpowers/specs/2026-12-10-boss-reply-first-design.md`；现场：BOSS 登录恢复后先开了三批首聊，27 分钟后才第一次可写收件，又因一条新会话定位超时、一条头部是别的职位中断，8 条带未读数字的来信没人看）：恢复／重启的只读轮做完后，该岗位下一次收件排在约 1–2 分钟后（`autopilot.INBOX_AFTER_RESTART_SECONDS`，不等约 20 分钟的基准），做完一轮正常收件之前这个任务不开首聊批次（`outreach_waits_for_inbox`，最多等 `INBOX_AFTER_RESTART_HOLD` 30 分钟；恢复核验轮不算），两个平台相同；BOSS 还没建档的新会话点开后核不上只放下这一条（`boss_chat.import_gate`／`import_mismatch`，按会话按天记在库里 `chat_import_job_boss`）：头部只有一个沟通职位且不是本岗位的今天不再为本岗位点开，列表里定位超时、详情没打开、头部读不出的当天最多点开 2 次（`IMPORT_UNREADABLE_TRIES`；同一轮第二次定位超时仍按原规则抛出），都不进选中恢复、不停该岗位首聊、不中断这一轮，记 `action` 日志 `import_other_job`／`import_unreadable`（带 `import_row_facts` 的布尔诊断，不含行文字）；连续两个自然日都认不出生成待办 `new_chat_unreadable`（只写条数），接手成功后自动关闭；已建档会话的核验和选中恢复不变；选中恢复里留下的、导入闸记过的未建档会话记录同样释放（`boss_chat.import_noted`，猎聘 12-04 起全部释放）。同日晚补充（12-11 实现）：BOSS 必须核实的读取遇到“列表里找不到原目标会话”先把列表滚回顶部重读一次，仍找不到才抛出并带会话编号；会话打开核验后处理到一半出的单条身份问题只放下这一条、这一轮继续（轮末交给恢复）；`boss_chat.importable` 行上读得出职位时按职位名全等认领，读不出才看行文字；重启后已试过、仍卡在选中恢复里的岗位只停自己的首聊，不让整个任务等（`autopilot.restart_blocks_outreach`，每个岗位第一轮只读不变）；工作台状态快照超过 5 秒记分步耗时日志 `snapshot_timing`（10 分钟最多一条）。处理顺序里“有未读的在前”改按未读角标里有数字的行（`autopilot.counted_unread`，来自 `boss_chat.UNREAD_PROBE_JS` 的 `counted`，读不出时仍按行上的未读标记）；是否打开、是否算“新未读”不看它（BOSS 每行都有一个空角标、全被判成未读，这一点保持不变：手机上点掉未读的来信仍要处理）。
- **少做重复操作**：执行器每一轮只读一次沟通列表、只滚一遍，各岗位共用（发送前仍逐条在页面上核验）；每条会话每天最多整页重载一次，当天再对不上就放下；BOSS 招呼语每个职位每天核对一次（12-09 管理员：原来凭证只管 5 分钟、只有一格，几乎每批首聊都打开招呼语设置页；现在凭证当天有效、按职位各存一份，`boss_recommend.current_greeting`，话术变了、隔天、服务重启才重读）。近一周没有沟通（最后一条收发消息超过 7 天，`followup.contact_stale`）的候选人不再扫描，BOSS、猎聘同一规则：追聊到时已过 7 天就放弃，简历申请 7 天外不接，原会话核验放下、放下的会话不再滚出来复核，列表上看得到也只在新未读或附件待归档时打开，回执不明超过 7 天待办自动关闭（仍不重发）；候选人再来消息照常处理（2026-11-30 管理员确定）。
- **少做没有结果的打开、节奏不每天一样**（2026-12-09 管理员确认，设计 `docs/superpowers/specs/2026-12-09-reduce-repetitive-behaviour-design.md`；12-08 现场：两个会话因“追聊到期”各被打开 13 次、一条没发）：只因“追聊到期”“资料或回执待核验”打开、打开后业务状态没变的会话按约 1 小时 → 4 小时 → 每天一次退避（`autopilot.idle_open_filter`／`note_open_outcome`，状态一变立即解除，回执到期复查、新未读、来信待处理不受影响，只读轮不计）；列表摘要哈希去掉行上的时间和日期说法（`_row_hash`，旧哈希由 `row_unchanged` 兼容）；执行时段上限每个平台、每天、每个时段开工晚 3–20 分钟、收工早 0–15 分钟（`task_policy.WINDOW_EDGE`，稳定随机、只往里收）；收件基准每天取 1–1.5 倍（`account_execution.POLL_DAY_SPREAD`）；连续运行每段取 40–50 分钟（`DUTY_WORK_SPREAD`）。每天首聊上限取当前级别值的 85%–100%（`job_quota.DAILY_VOLUME_SPREAD`／`todays_cap`，按平台 + 日期稳定、只会更少，管理员由 70%–100% 收窄）。猎聘招呼语轮换：岗位页“备用招呼语”最多 2 句（`job_sourcing.greeting_alternates`，只存本机岗位，岗位变更 `greeting_alternates` 在安全点生效，原文由管理员先在猎聘预存），每位候选人在主句和备用句里稳定地选一句（`autopilot.pick_greeting`）；备用句在弹窗里找不到就停用这一句并生成待办 `liepin_greeting_alternate`，岗位不放下；BOSS 的招呼语由平台按职位预设的一句发出，按天轮换（同日管理员要求）：岗位有备用句时每天在主句和备用句里随机取一句（`job_sourcing.todays_greeting`，按岗位 + 日期稳定），首聊前由 `greeting_policy.ensure` 写到平台并读回核对，写入没成功时照写不拦、首聊记录跟着平台上实际的那一句（`platform_greeting_text`）；没有备用句的岗位与原来一字不差。测试默认都关掉（`tests/conftest.py`）。猎聘处理完会话后的取消选中（点“新招呼”再点“全部”）改为每个岗位的收件循环结束时只做一次（`autopilot._flush_release`；12-08 现场一天 135 次、占页面操作近四成，16 点用完当天预算），中途异常退出的留到下一轮。现有做法、取值和待检视的缺口见 `docs/robot-behaviour-measures.md`，改规则时同步。不做只为规避检测的假动作。
- **模型偶发失败先重试**：规划请求失败自动重试 2 次（约 10、30 分钟后）；Harness 连续选“等待”按挂起退避，同一候选人连续暂缓满 6 次才生成待办；快速测试的模型检查失败自动重跑一次。重试只重做模型调用，不重发消息（2026-11-28）。
- **页面定位与恢复顾问**：BOSS 页面定位集中在 `boss_selectors.py`（每项有页面、读取／发送分类、不变量、`never_replace`）；定位失效只读检测，读取类同一项当天连续 3 次生成待办；发送类失效经复读确认后立即按页面级问题暂停。固定自愈用尽后由恢复顾问在只读导航动作里选一步（每次最多 3 步、每天 6 次、每次暂停 1 次，环境检查里不用）。读取类且非 `never_replace` 的定位失效时可由模型提议替代写法，连续 3 轮只读校验通过才换上，替换不进发布签名；发送类、收件人核验、回执相关、点击目标永不替换；已换上的写法失效时系统会先只读试一次原登记写法，可用就自动恢复原写法；管理员撤销用 `POST /api/selector-overrides/<名字>/revert`，管理员撤销后不再自动提议，直到登记写法更新（2026-11-28 管理员确认自动替换）。
- **执行时段**：任务有自己的时段（配置目前 9:00–12:00、13:30–23:30），BOSS 账号任务另有代码里的上限 `task_policy.BOSS_WINDOW_CEILING`：每天 9:30–12:00、13:30–20:00（上海时间；2026-12-05 管理员由“工作日 9:30–12:00、13:30–18:00、周末不运行”统一调整为一周 7 天、下午到 20:00）；猎聘另有自己的上限 `task_policy.LIEPIN_WINDOW_CEILING`，与 BOSS 相同，猎聘还没有运行中的任务时代办只按这个上限看；猎聘任务自己的时段同日改为每天 9:30–12:00、13:30–20:00；实际时段取两者交集（`boss_window_status`，任务配置不用改，只能更严），时段外不操作网站（收件、首聊、代办、页面检查、自动重启都不做）；例外是岗位维护代办（读职位列表、绑定职位、读 JD，`browser_errands.MAINTENANCE_KINDS`）：低频、由管理员发起，任何时候都可以做，执行器在时段外等待时也在安全点做，冷静期、风险与页面问题暂停、休息、页面预算照旧拦（2026-12-06 管理员）；追聊另受 9–20 点限制，同样落在上限内（2026-11-28 管理员选定低强度自动）。测试默认不套上限、定时休息和每批审阅随机数（`tests/conftest.py`，标 `real_limits` 的用例除外）。每天首聊额度是上限不是目标（2026-11-27 管理员：宁缺毋滥）；BOSS 账号每天最多打开 24 份推荐资料（猎聘按级别），按岗位权重分。
- **执行浏览器各一块屏幕、画面和工作台一个端口**（2026-12-02 管理员：两个浏览器不要冲突或互相覆盖；画面和工作台一个端口，用链接区分，链接直接生成）：BOSS 在虚拟屏幕 `:99`（容器内 VNC 5900），猎聘在 `:100`（5901），见 `PlatformAdapter.display`／`vnc_port`，容器 `docker/supervisord.conf` 各起一块 1440x1000。画面链接由 `browser_view.browser_url` 按平台生成：`http://127.0.0.1:8766/browser/<平台>/vnc.html?autoconnect=1&resize=scale&path=browser/<平台>/websockify`，工作台在 `/browser/<平台>/` 下提供 noVNC 页面并把 WebSocket 原样转接到该平台的 VNC（只允许本机访问）；不再单独开 6080 等端口。noVNC 默认只能看，要操作加 `&view_only=0`。新平台只需在适配里登记 `display`／`vnc_port` 并在容器里加一块屏幕和 VNC。切换到 Windows 专用机之后没有虚拟屏幕：一块真实桌面（4K 假负载，缩放 100%）上 BOSS 窗口在 `(0,0)`、猎聘在 `(1440,0)`，各 1440x1000（`PlatformAdapter.window`、`sourcing_platform.window_args`）；12-09 起 Windows 上不装 VNC／noVNC（管理员：“Windows 环境不需要 VNC”）：`browser_view.viewer_available()` 为假、`browser_url` 为空、`/browser/...` 返回 404，`vendor/novnc` 已删，启动器不再设 `CLOAKUP_NOVNC_ROOT`／`CLOAKUP_VNC_PORT`；管理员在机器前或用远程工具（不能锁屏或换会话，见 `docs/windows-install.md` §2.2、§3）直接操作桌面，提示和待办写“在专用机桌面上左侧的BOSS浏览器窗口／右侧的猎聘浏览器窗口里操作”（`browser_view.desk_hint`／`where_to_operate`）。切换之后上面的虚拟屏幕、容器 VNC 和 noVNC 链接只在回滚到 Docker 时用。**平台浏览器隔离**（12-09，`browser_isolation.py`）：每次启动平台浏览器前（`WebSession.start`）校验该平台资料目录（`data/profiles/boss`、`data/profiles/liepin`）不与其他平台同一、不互相包含，指纹种子 `.cloakbrowser-seed` 不相同；新目录预写一个与其他平台不同的种子，已有种子从不改；不通过就不启动（页面级 `browser_isolation`，该平台运行中的任务暂停、不自动恢复），记 `state` 日志 `browser_isolation`，生成待办 `browser_isolation`（种子相同按平台对一条，只让删后配置的那个目录、不两个都删；目录读不了先查权限和占用，删目录是最后一步），之后任一次启动校验通过自动关闭。
- **Windows 专用机**（切换到 Windows 专用机之后适用；切换前线上仍是 Mac + Docker。2026-12 迁移，设计 `docs/superpowers/specs/2026-12-03-windows-native-migration-design.md`，手册 `docs/windows-install.md`）：计划任务 `cloakup-workbench` 在 `cloakup` 用户登录时、“只在用户登录时运行”、用 `python.exe`（不是 `pythonw.exe`，CTRL_BREAK 要有控制台）运行启动器 `scripts/windows_run.py`；任务本身不设失败重启：启动器意外退出后带退避自己重启，1 小时内满 5 次就停，写 `data/launcher/halted.json` 并生成待办 `launcher_halted`，工作台稳定运行 10 分钟后自动清掉；停止经 `data/launcher/stop`，先发 CTRL_BREAK、最多等 30 秒。强杀后留下的 `data/launcher/running` 会让 `windows_up.py` 等不到停止，删掉再重试。**分发方式**（2026-12-04 管理员）：每台新机器都是新账号 + 新岗位，岗位信息不迁移；跨机器只分发方案（`cloakup/scheme_package.py`：场景模板和测试事实），**以代码仓库为准**：一个网站 + 场景只有一份方案，放在 `cloakup/schemes/default.json`（仓库公开，方案随之公开，管理员已确认）。`CLOAKUP_SCHEME_SOURCE=0`（Windows 启动器默认）的机器每次启动由 `workbench.serve`→`scheme_package.on_start` 同步成仓库版本，不能本机修改方案；方案机器（没设或 `=1`，Mac 的 Docker）只在空库时带上默认方案，调好后 `scripts/export_scheme.py --default` 写出、提交、推送。方案含话术，同步后不自动用到任务（约束 6）：`attention` 生成 `scheme_pending_apply` 待办，管理员核对后点“应用到全部待更新任务”（`ScenarioWorkspace.apply_all`：暂停、等安全点、验收发布、恢复）。寻访任务的业务场景只能选已有场景（`scenario_choices`），bootstrap 不再为已有方案的网站另建模板；同网站两份方案用 `ScenarioWorkspace.merge` 合并。`scripts/export_config.py`／`import_config.py` 只用于把现有账号的整套配置一次性搬过来（手册附录 A）；导入把首聊额度置 0，观察期后只把导入时打印的 `task:<编号>` 原值经工作台“调整每日首聊总额”（岗位变更 `limit`）恢复，不直接改任务配置。回滚前先从工作台和日报记下 Windows 期间发过消息的会话。
- **沟通页卡在“加载中”**：`boss_chat.open_menu` 会有冷却地重新打开一次；仍不行再打开 BOSS 的执行浏览器画面查看。
- **平台日报**（2026-12-07 管理员，设计 `docs/superpowers/specs/2026-12-07-platform-daily-report-design.md`）：`platform_report.py` 每个平台每天一份（程序错误与中断、业务漏斗、机器人特征分析），执行时段结束后 20:30 生成，存 `data/reports/<日期>-<平台>.md|html`；打开自动发送后用飞书应用按邮箱发消息＋HTML 附件（收件人与开关存库 `platform_report_settings`，不写进代码；`POST /api/platform-reports/settings`），失败有上限重试，最终失败生成待办。报告不含候选人身份信息。
- 用户说“看一下日志”时，读 `data/logs/`、`data/reports/`，结论写到 `data/analysis/<日期>-<时>.md`。
- 待办：拆分 `run_account_executor`、`sync_and_follow` 等超大函数；日报可选飞书摘要、日报页面、读取 operations／action_leases；候选人 30 的“上班时间”作息尚无 FAQ。
