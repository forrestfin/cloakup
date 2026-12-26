# 运行日报入库与问题跟踪（第一步）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 每台机器每晚把不含候选人信息的日报上传到私有仓库，仓库自动归并成问题单、发现漏报并验证修复。

**Architecture:** 本机新模块 `cloakup/ops_report.py` 从现有平台日报按白名单取字段，过隐私检查后用 GitHub Contents 接口写文件。私有仓库里的 `ops/ledger.py` 每晚从最近 90 天的文件**重新算出**全部问题（不做累加，重跑、补交、覆盖上传结果都一样），再与现有 issue 比对，决定新开、更新、关闭或重开。

**Tech Stack:** Python 3.12，只用标准库（`urllib`），pytest，GitHub Actions。不新增依赖。

**Spec:** `docs/superpowers/specs/2026-12-26-ops-report-loop-design.md`（本计划只做第一步：第 4、5 节；第 6、7 节另写计划）

## Global Constraints

- 上传内容只含白名单字段：数字、时间、固定代号、岗位名、异常类型、代码位置。
- 只上传到私有仓库；保存设置时和每次上传前都查，查不到按不是私有处理。
- 令牌只在 `data/docker/ops.env` 的 `CLOAKUP_OPS_TOKEN`；不进数据库、日志、页面、报错文字和命令行。
- 默认关闭；上传失败不影响寻访；失败重试间隔沿用 `platform_report.SEND_RETRY_SECONDS`（600、1800、3600 秒）。
- 不改任何执行规则、限额和发送规则。
- 代码、测试、`ops/` 里不写真实机器名、岗位名、仓库名、候选人信息（本仓库公开）。
- 待办用中文写清“发生了什么、做了什么、要不要人处理”，状态解除后自动关闭。
- 跟随所在文件的紧凑写法；每批跑全量单测（`TZ=Asia/Shanghai`）和 `ruff check .`；提交信息英文、不加署名行。

## Review Focus

1. 两台机器误填同一个机器名：后者会覆盖前者的日报。应拒绝上传并生成待办，不能悄悄覆盖。→ Task 3
2. 仓库后来被改成公开：下一次上传必须停下，而不是只在保存设置时查。→ Task 3
3. GitHub 定时任务晚跑，过了零点：漏报仍要按前一天算，不能把刚开始的新一天全报成漏交。→ Task 5
4. 同一天日报重新生成、再次上传，或流程重跑：次数不翻倍，不重复开单、不重复评论。→ Task 5、6
5. 日报 JSON 损坏或版本不认识：只跳过这一份并在流程输出里写明，其他机器照常归并。→ Task 5

## 文件

| 文件 | 职责 |
|---|---|
| `cloakup/platform_report.py`（改） | 机器人特征提示和信号各加固定代号 `code` |
| `cloakup/ops_report.py`（新） | 白名单数据、隐私检查、设置、上传、重试 |
| `cloakup/attention.py`（改） | 待办 `ops_report_blocked`、`ops_report_failed` |
| `cloakup/workbench.py`、`cloakup/web/platform.js`（改） | 每晚调用、设置接口与设置卡片 |
| `scripts/windows_run.py`、`scripts/docker_up.py`、`compose.yaml`（改） | 传入令牌和提交号 |
| `ops/ledger.py`、`ops/workflow.yml`、`ops/README.md`（新） | 归并逻辑、定时流程、安装说明 |
| `tests/test_ops_report.py`、`tests/test_ops_ledger.py`（新） | 对应测试 |

---

### Task 1: 给提示和信号加固定代号

**Files:** Modify `cloakup/platform_report.py`（`SIGNALS`、`signals_section`、`errors_section`、`behaviour_section`）；Test `tests/test_platform_report.py`

**Interfaces — Produces:** `behaviour.flags[]` 和 `signals[]` 各多一个 `code: str`；`errors[]` 多 `file: str`、`function: str`。现有字段、正文和 HTML 不变。

代号（写死，以后不改名）：
- 特征：`outside_window`、`uniform_gap`、`burst`、`read_no_reply`、`view_no_contact`、`reopen`、`chase_burst`、`chase_repeat`、`greeting_repeat`、`path_repeat`、`no_rest`
- 信号，按 `SIGNALS` 现有顺序：`browser_idle_closed`、`browser_license`、`unknown_popup`、`login`、`risk_notice`、`account_incident`、`verify_failed`、`action_budget`、`navigate_budget`、`executor_error`、`auto_restart`

- [ ] **Step 1: 写失败的测试** `test_flags_signals_and_errors_carry_stable_codes_12_26`：用现有 `env` 夹具生成猎聘日报，断言
```python
assert 'uniform_gap' in {f['code'] for f in r['behaviour']['flags']}
assert {'browser_idle_closed'} <= {s['code'] for s in r['signals']}
assert (r['errors'][0]['file'], r['errors'][0]['function']) == ('liepin_chat.py', 'read_conversation')
```
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_platform_report.py -q`，预期 `KeyError: 'code'`
- [ ] **Step 3: 实现**：`flag()` 第一个参数加 `code`；`SIGNALS` 每项改为 `(code, 名称, 关键词)`；没有 frames 时 `file`、`function` 为 `''`
- [ ] **Step 4:** 同一命令，预期全过
- [ ] **Step 5: 提交** `Give report flags and signals stable codes`

### Task 2: 白名单数据与隐私检查

**Files:** Create `cloakup/ops_report.py`、`tests/test_ops_report.py`

**Interfaces**
- Consumes: Task 1 的代号；`platform_report.build(...)` 的返回值
- Produces:
  - `SCHEMA = 1`
  - `code_version(root: Path) -> dict`：`{'commit': str|None, 'recent': list[str]}`；先读环境变量 `CLOAKUP_CODE_COMMITS`（逗号分隔，第一个是当前提交），没有再运行 `git log -200 --format=%h`，都失败返回 `{'commit': None, 'recent': []}`
  - `platform_state(db, platform: str, now: float) -> str|None`：`None`（没有未停止任务）、`'expected'`、`'admin_paused'`、`'cooldown'`、`'manual_stop'`、`'system_paused'`
  - `payload(report, *, machine, state, version, history: list[dict]) -> dict`
  - `violations(data: dict, names: Iterable[str]) -> list[tuple[str, str]]`：`(种类, 字段路径)`，不含命中的原文
  - `render(data: dict) -> str`：由 payload 生成 `.md`，不读原日报

payload 的顶层键**只有**：
```python
{'schema','machine','platform','day','generated_at','late','state','code','metrics','level','jobs',
 'counts','funnel','model','restarts','pauses','problems','compared'}
```
- `metrics` 取 `behaviour.metrics` 里的数字项，去掉 `open_reasons`；`pauses` 每条只有 `minutes`、`cause`、`resumed_by`；`rejected_by` 不带文字，只带按次数排序的数字列表。
- `cause` 取 `daily_report._pauses` 的固定分类，没有就是 `'other'`；`resumed_by` 只取 `admin`、`system`、`null`。为此 `pauses_section` 多返回一个 `cause`。
- `compared`：`page_actions`、`first_contacts`、`max_opens_one_conversation`、`peak_per_5min` 各为 `{'today', 'median7'}`；`history` 是该平台之前最近 7 个运行日（页面操作 ≥ 30）的日报，不足 3 天时 `median7` 为 `None`。
- `problems[]` 每项 `{'key', 'priority': 'top'|'normal', 'count': int}`：
  - `risk:<平台>:risk_notice`、`risk:boss:account_incident` → `top`
  - `idle:<机器>:<平台>`：`state == 'expected'` 且全天页面操作为 0 → `top`
  - `behaviour:<平台>:<code>`：`high` → `top`，`medium`、`low` → `normal`
  - `error:<异常类型>:<file>:<function>` → `normal`
  - 其余信号 `signal:<平台>:<code>`：当天满 3 次才列 → `normal`

- [ ] **Step 1: 写失败的测试**
  - `test_payload_has_only_allowed_keys`：顶层键集合与上面全等；往日报里塞 `report['secret']='x'` 后 `'x'` 不出现
  - `test_payload_drops_free_text`：待办标题、必须项文字、`handovers` 错误里放“张三丰”，`json.dumps(payload)` 和 `render` 都不含它
  - `test_problems_use_stable_keys_and_priorities`：覆盖上面五类；错误的 key 不含行号；信号 2 次不列、3 次列
  - `test_violations_name_the_field_not_the_text`：岗位名分别含手机号、邮箱、`123456789-0`、`oc_` 加 20 位字母、本机候选人姓名“张三丰”和称呼“张先生”，各命中一次，返回值里不含原文；正常岗位名返回 `[]`
  - `test_idle_only_when_expected`：五种状态里只有 `expected` 生成 `idle:`
  - `test_code_version_prefers_env_then_git_then_none`
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_ops_report.py -q`，预期导入失败
- [ ] **Step 3: 实现**。候选人名字取本机全部候选人 `profile` 的 `display_name`、`platform_label`、`name`，去掉少于 2 个字的
- [ ] **Step 4:** 同一命令，预期全过
- [ ] **Step 5: 提交** `Build an upload-safe daily report payload`

### Task 3: 设置与上传

**Files:** Modify `cloakup/ops_report.py`、`tests/test_ops_report.py`

**Interfaces**
- Consumes: Task 2 全部；`platform_report.KIND`、`SEND_RETRY_SECONDS`
- Produces:
  - `settings(db) -> {'enabled': bool, 'repo': str|None, 'machine': str|None, 'since': str|None, 'install_id': str, 'token_ready': bool}`
  - `save_settings(db, body: dict, *, client=None) -> dict`
  - `class GitHub(repo, token)`：`is_private() -> bool`、`read(path) -> tuple[bytes|None, str|None]`（内容、sha）、`write(path, data: bytes, message: str) -> None`
  - `class UploadError(Exception)`：`retryable: bool`
  - `ensure(manager, *, now=None, client=None) -> list[str]`：返回本次上传的日报编号
  - `test_upload(manager, *, client=None) -> dict`
  - 上传记录：文档 `ops_report_upload/<日报编号>`，`{'status': 'sent'|'retrying'|'failed'|'blocked', 'attempts', 'next_at', 'error', 'digest', 'violations'}`

规则：
- 仓库名须匹配 `[\w.-]+/[\w.-]+`；机器名须匹配 `[a-z0-9][a-z0-9-]{1,30}`。打开开关时须有仓库、机器名、令牌，且 `is_private()` 为真，否则 `ValueError`。`since` 与 `platform_report.save_settings` 同一规则。
- 写入 `reports/<机器>/<日期>-<平台>.json`、同名 `.md`，每轮最后写 `machines/<机器>.json`：`{'machine', 'install_id', 'platforms': {平台: 状态}, 'updated_at'}`。先写 `md` 再写 `json`，归并只认 `json`。
- `install_id` 首次读取设置时随机生成并存库。上传前读 `machines/<机器>.json`，`install_id` 不同就拒绝，错误“这个机器名已被另一台机器使用”，不重试。
- 只传 `complete` 且日期 ≥ `since` 的日报；`state` 为 `None` 的平台不传、不登记。日期早于上海时间今天的标 `late: true`。内容摘要（不含 `generated_at`）与上次相同就不再传。
- 仓库非私有、401、403、404、422、机器名冲突：不可重试，直接 `failed`；其余 HTTP 错误、超时可重试，409 重新取 sha 后当场再写一次。隐私命中：`blocked`，日报重新生成且不再命中后自动补传。
- 错误文字只写状态码和固定说明，不带网址、响应正文、令牌。
- 令牌请求头不跟随重定向（照 `task_notifications.NoRedirect`）。

- [ ] **Step 1: 写失败的测试**（用内存假仓库，不联网）
  - `test_disabled_by_default_and_nothing_is_sent`
  - `test_enabling_needs_private_repo_machine_name_and_token`
  - `test_upload_writes_md_then_json_then_machine_file_once`：再调一次 `ensure` 写入次数不变；日报内容变了则覆盖
  - `test_repo_turned_public_later_stops_the_upload`：`failed`，写入次数为 0
  - `test_machine_name_taken_by_another_install_is_refused`
  - `test_privacy_hit_blocks_until_the_report_is_clean`
  - `test_retry_times_then_failed`：重试时刻为 +600、+1800、+3600，第 4 次失败为 `failed`
  - `test_conflict_is_written_again_with_the_new_sha`
  - `test_token_never_appears`：令牌设为 `tok-secret`，令所有请求失败，库里全部文档、日志和异常文字都不含它
- [ ] **Step 2:** 运行，预期失败
- [ ] **Step 3: 实现**；每次结果写 `logbook.log('state', type='ops_report', step='upload', report_id=…, status=…, attempts=…, actor='system', reason=…)`
- [ ] **Step 4:** 运行，预期全过
- [ ] **Step 5: 提交** `Upload daily reports to a private repository`

### Task 4: 接入工作台、待办与部署

**Files:** Modify `cloakup/workbench.py`（`ensure_platform_reports` 及 `/api/platform-reports` 附近）、`cloakup/attention.py`（`AUTO_CLOSE_ONLY`、`platform_report_failed` 附近）、`cloakup/web/platform.js`、`scripts/windows_run.py`（`load_env`）、`scripts/docker_up.py`、`compose.yaml`、`docs/workbench-map.md`、`docs/windows-install.md`；Test `tests/test_ops_report.py`、`tests/test_attention.py`、`tests/test_web_platform.py`、`tests/test_scheme_package.py`

**Interfaces — Produces:** `GET /api/ops-report`（设置和最近 14 条上传记录）、`POST /api/ops-report/settings`、`POST /api/ops-report/test`；返回值都不含令牌，只有 `token_ready`

- [ ] **Step 1: 写失败的测试**
  - 待办 `ops_report_failed:<日报编号>`、`ops_report_blocked:<日报编号>`：各生成一条，写明要做什么；`blocked` 的只写种类和字段名；状态变 `sent` 或关掉上传后自动关闭
  - `ensure_platform_reports`：上传抛异常时照常返回，飞书发送不受影响；上传在 `asyncio.to_thread` 里执行
  - `load_env`：`ops.env` 里只取 `CLOAKUP_OPS_TOKEN`，其他键忽略；文件不存在时照旧
  - 设置卡片：没有令牌时显示“请在 data/docker/ops.env 填写 CLOAKUP_OPS_TOKEN 后重启”，页面上没有令牌输入框；保存、测试上传各发一次对应请求
- [ ] **Step 2:** 运行这四个测试文件，预期新用例失败
- [ ] **Step 3: 实现**。卡片放在执行环境页平台卡片之后，标题“日报上传”。`docker_up.py`：从 `ops.env` 取令牌，并设 `CLOAKUP_CODE_COMMITS` 为 `git log -200 --format=%h` 的结果；`compose.yaml` 两个变量都默认空
- [ ] **Step 4:** 运行同样四个文件，预期全过
- [ ] **Step 5: 提交** `Wire report uploads into the workbench and launchers`

### Task 5: 归并计算（纯函数）

**Files:** Create `ops/ledger.py`、`tests/test_ops_ledger.py`

**Interfaces**
- Consumes: Task 2 的 JSON、Task 3 的 `machines/<机器>.json`
- Produces（都不联网、不读时钟）：
  - `load(root: Path) -> tuple[list[dict], dict[str, dict], list[str]]`：日报、机器登记、跳过的文件说明
  - `report_day(now: datetime) -> date`：上海时间减 12 小时后的日期
  - `problems(reports, machines, day, retired: set[str]) -> dict[str, dict]`：每个 key 的 `priority`、`first_day`、`last_day`、`days`、`total`、`machines`、`commits`、`last14: dict[str, int]`
  - `verdict(problem_key, reports, machines, day, fixed: str|None) -> tuple[str, str]`：`('open'|'close', 说明)`
  - `plan(problems, issues, reports, machines, day) -> list[dict]`：动作 `{'do': 'create'|'update'|'close'|'reopen'|'comment', 'key', …}`
- 常量 `LOOKBACK_DAYS=90`、`RUN_DAY_ACTIONS=30`、`FIXED_DAYS=3`、`QUIET_DAYS=7`、`ACTIVE_MACHINE_DAYS=7`

规则：
- `missing:<机器>:<平台>`：登记过的平台当天没有日报。机器恢复交报后关闭，说明列出缺的日期和补交的日期。
- `/retire`、`/fixed <提交号>` 只认仓库所有者、成员、协作者的评论；提交号至少 7 位，按前缀匹配 `code.recent`。`/retire` 之后该机器交了新日报就恢复检查。
- `risk:` 永不自动关闭。
- 运行日计数从最近一次出现的次日起；有修复提交的，只数 `code.recent` 含该提交的运行日。最近 14 天出现过且最近 7 天交过日报的机器每台都要满足；没有一台满足“在交日报”时保持打开。
- 只有最近一次出现晚于关闭日期才重开：管理员当天手动关掉的单子，重跑不会又打开。还没开过单、按规则已该关闭的旧问题不新开。
- issue 用正文首行 `<!-- cloakup-problem: <key> -->` 识别，不看标题。

- [ ] **Step 1: 写失败的测试**
  - `test_same_problem_on_two_machines_is_one_entry`
  - `test_rerun_gives_the_same_plan`：把第一次的 `create` 结果当作已有 issue 再算，动作为空
  - `test_late_schedule_still_checks_the_previous_day`：上海时间 00:40 运行，检查的是前一天
  - `test_missing_opens_once_and_closes_with_dates`；`test_retired_machine_is_not_checked_until_it_reports_again`
  - `test_paused_machine_still_reports_and_is_not_missing_or_idle`
  - `test_fixed_needs_the_commit_running_and_three_run_days`：修复前的运行日不算；第 2 天不关、第 3 天关
  - `test_quiet_seven_run_days_closes_without_a_fix`；`test_every_active_machine_must_pass`；`test_risk_is_never_closed_automatically`
  - `test_recurrence_reopens_the_same_issue`
  - `test_issue_closed_by_hand_stays_closed_until_it_happens_again`；`test_long_quiet_problem_is_not_opened`
  - `test_commands_from_strangers_are_ignored`
  - `test_broken_or_unknown_schema_file_is_skipped_and_reported`
- [ ] **Step 2:** `.venv/bin/python -m pytest tests/test_ops_ledger.py -q`，预期导入失败
- [ ] **Step 3: 实现**
- [ ] **Step 4:** 同一命令，预期全过
- [ ] **Step 5: 提交** `Merge daily reports into one record per problem`

### Task 6: 写入 issue、定时流程与安装说明

**Files:** Modify `ops/ledger.py`、`tests/test_ops_ledger.py`；Create `ops/workflow.yml`、`ops/README.md`

**Interfaces — Produces:** `body(problem, key) -> str`、`title(key) -> str`、`apply(actions, api) -> None`、`main() -> int`（读 `GITHUB_TOKEN`、`GITHUB_REPOSITORY`、`GITHUB_REPOSITORY_OWNER`；支持 `--dry-run` 只打印动作）

- 读 issue 和评论要翻完所有页，含已关闭的，排除 PR。
- 标签：`cloakup`、`top`／`normal`；`top` 的单子指派给仓库所有者。
- 正文没变就不写；只有新开、关闭、重开、优先级升高才评论。
- 单个动作失败继续做其余的，最后以非零退出，让 GitHub 发失败邮件。
- `workflow.yml`：`cron: '0 15 * * *'`（上海 23:00）加 `workflow_dispatch`；`permissions` 只有 `contents: read`、`issues: write`；`concurrency: cloakup-ledger`，不取消进行中的。
- `README.md`：建私有仓库、复制两个文件、建令牌（只选这一个仓库，Contents 读写，设到期日）、填 `ops.env`、测试上传、停掉外部日报程序、`/fixed` 与 `/retire` 的用法。

- [ ] **Step 1: 写失败的测试**：`test_apply_reads_every_page`（150 个 issue，目标在第 2 页，不重复开单）、`test_unchanged_body_is_not_written`、`test_one_failed_action_does_not_stop_the_rest`（返回值非零）、`test_top_is_assigned_to_the_owner`、`test_workflow_has_minimal_permissions`（按文本核对权限、时间和 `concurrency`）
- [ ] **Step 2:** 运行，预期失败
- [ ] **Step 3: 实现**
- [ ] **Step 4:** 运行，预期全过
- [ ] **Step 5: 提交** `Run the problem ledger nightly in the private repository`

### Task 7: 整体核对

**Files:** Modify `CLAUDE.md`（目录结构与补充说明各一条）、`docs/robot-behaviour-measures.md`（每天自查一节加一行）

- [ ] **Step 1:** 用本机 `data/` 前 3 天的日报只读生成 payload 和 `.md`，写到 `.tmp_incident/ops-preview/`（不联网、不写库），`violations` 应为空；把预览给管理员看
- [ ] **Step 2:** 用这些预览文件跑一遍 `load`、`problems`、`plan`，核对会开哪些单，一并给管理员看
- [ ] **Step 3:** 全量单测和 `ruff check .`，预期全过
- [ ] **Step 4:** 请独立审阅者看整个分支，改完再跑一遍 Step 3
- [ ] **Step 5: 提交** `Document the daily report upload`，开 PR；合并、上线、打开开关都等管理员

## 上线后由管理员做

建私有仓库、建令牌、填 `ops.env`、起机器名、点“测试上传”、打开开关；第一台跑 3 天后再开其余机器，并停掉外部日报程序。
