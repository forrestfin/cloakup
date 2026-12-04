# Windows 专用机迁移 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal：** 让工作台不靠虚拟化直接跑在 Windows 专用机上；只把配置迁过去，老会话封存，不重复打扰候选人。

**Architecture：** 平台适配加上 Windows 下的窗口位置和共用 VNC，用一个 Python 启动器取代 supervisord 和 entrypoint。新增 `config_migration` 模块，按白名单导出、导入配置。新增 `legacy_conversations` 模块，判定老会话并在追聊、索要简历、回复各处加闸。所有代码都在 Mac 上开发、测试，Windows 上只做验证和切换。

**Tech Stack：** Python 3.12、uv、SQLAlchemy（Postgres／SQLite）、CloakBrowser + Playwright、pytest、ruff。

**Spec：** `docs/superpowers/specs/2026-12-03-windows-native-migration-design.md`（执行者两份都要读）

## Global Constraints

- CLAUDE.md 的约束 1–10 全部不变；本计划没有一个任务可以放宽追聊底线、核验、回执或薪酬口径。
- 不改随机节奏；重试、退避一律用 `pacing.jitter`，并且有上限。
- 新路径凡是会暂停任务、改变执行阶段、写平台的，都要写 `logbook.log`，带 `actor` 和 `reason`。需要管理员处理的状态在 `attention` 生成待办，状态解除后自动关闭。
- 改 `autopilot.py`、`workbench.py` 的事件文字，要同步 `daily_report.EVENT_RULES` 和 `tests/test_daily_report.py`。
- 新增依赖只有 `tzdata`（只在 win32 上装）和 noVNC 1.3.0 静态页面（`vendor/novnc/`），都已获管理员同意。不得再加别的依赖。
- 每个任务结束都跑 `.venv/bin/python -m pytest tests -q` 和 `.venv/bin/ruff check .`，全部通过才提交，一个任务一个提交。提交信息用英文祈使句，不加署名行。
- 面向管理员的文字一律用中文，说清楚发生了什么、做了什么、要不要人处理。
- 端口：Windows 上工作台直接监听 `127.0.0.1:8766`，`CLOAKUP_PUBLIC_PORT=8766`。
- 浏览器窗口：BOSS 在 `(0,0)`、大小 `1440×1000`；猎聘在 `(1440,0)`、大小 `1440×1000`。
- 启动器重启上限：1 小时内最多 5 次；停止时先发 CTRL_BREAK，最多等 30 秒。
- 本计划不涉及给候选人的**新话术**。老会话的回复走原有的答复流程。

## Review Focus

1. **候选人在切换前发来、我方没回的老消息**：切换后不能回复，只有 T 之后的新来信才回复（Task 5 测试 `test_old_unanswered_message_not_replied`）。
2. **切换后才第一次出现在列表、只有候选人消息的老会话**（第一次读取的列表里没有它，之后才滚出来）：会话里已有我方消息就判为老会话；只有对方消息，就把当时已有的消息全记为基线，不回复（Task 5 测试 `test_late_row_with_history_is_legacy`）。
3. **切换后系统自己首聊的新会话**：不能被误判为老会话（Task 5 测试 `test_post_cutover_system_contact_not_legacy`）。
4. **同一个配置包导入两次**：结果不变，不重复改首聊额度、不覆盖管理员导入后改过的东西（Task 4 测试 `test_import_is_idempotent`）。
5. **启动器被反复拉起**（工作台启动即退出，比如数据库没起来）：1 小时 5 次后停下并生成待办；下次手动启动后待办自动关闭（Task 3 测试 `test_restart_limit_writes_marker` 和 `test_marker_cleared_on_start`）。

---

### Task 1：Windows 显示、窗口与画面查看

**Files：**
- Modify：`cloakup/sourcing_platform.py`（`PlatformAdapter` 加 `window` 字段，新增两个函数）
- Modify：`cloakup/boss_adapter.py`、`cloakup/liepin_adapter.py`（填 `window`）
- Modify：`cloakup/workbench.py:338-342`（用 `display_for`、`window_args`）
- Modify：`cloakup/browser_view.py:63-64`（`vnc_port` 读环境变量）
- Modify：`pyproject.toml`（加 `tzdata; sys_platform == "win32"`）；Create：`requirements-windows.lock`（控制方裁定：不引入 uv.lock，`requirements.lock` 不变）
- Create：`vendor/novnc/`（noVNC 1.3.0 发布包原样放入，附 `vendor/novnc/VERSION` 写 `1.3.0` 和来源地址）
- Test：`tests/test_browser_displays.py`、`tests/test_browser_view.py`

**Interfaces：**
- Produces：`PlatformAdapter.window: tuple[int,int,int,int] = (0,0,1440,1000)`（x、y、宽、高）
- Produces：`sourcing_platform.display_for(adapter, platform_name: str = sys.platform) -> str | None`：win32 返回 `None`，其他系统返回 `adapter.display`
- Produces：`sourcing_platform.window_args(adapter, platform_name: str = sys.platform) -> list[str]`：win32 返回 `['--window-position=x,y', '--window-size=w,h']`，其他系统返回 `[]`
- Produces：`browser_view.vnc_port(platform) -> int`：设置了 `CLOAKUP_VNC_PORT` 就用它，否则用 `adapter.vnc_port`

- [ ] **Step 1：写失败的测试**

```python
def test_windows_has_no_display_and_side_by_side_windows():
    from cloakup.sourcing_platform import adapter_for, display_for, window_args
    boss, liepin = adapter_for('boss'), adapter_for('liepin')
    assert display_for(boss, 'win32') is None and display_for(boss, 'linux') == ':99'
    assert window_args(boss, 'win32') == ['--window-position=0,0', '--window-size=1440,1000']
    assert window_args(liepin, 'win32') == ['--window-position=1440,0', '--window-size=1440,1000']
    assert window_args(liepin, 'linux') == []

def test_shared_vnc_port_from_env(monkeypatch):
    from cloakup import browser_view
    monkeypatch.setenv('CLOAKUP_VNC_PORT', '5900')
    assert browser_view.vnc_port('boss') == browser_view.vnc_port('liepin') == 5900
    monkeypatch.delenv('CLOAKUP_VNC_PORT')
    assert browser_view.vnc_port('liepin') == 5901
```

- [ ] **Step 2：运行测试，确认失败**
Run：`.venv/bin/python -m pytest tests/test_browser_displays.py tests/test_browser_view.py -q`
Expected：FAIL，报 `display_for` 不存在

- [ ] **Step 3：实现上面三个接口，并在 `workbench.py:341` 改用 `display_for(adapter)`**，把 `window_args(adapter)` 追加到 `self.cfg.extra_args`（不覆盖原有参数）。Linux 下行为必须和现在完全一致。

- [ ] **Step 4：加 tzdata**：在 `pyproject.toml` 的 dependencies 加 `"tzdata; sys_platform == 'win32'"`，按 `requirements.lock` 文件头的命令重新生成锁文件，再 `uv lock`。

- [ ] **Step 5：放入 noVNC 1.3.0**，在 `.gitattributes` 里把 `vendor/novnc/**` 标成 `-text`（原样保存，不做换行转换）。

- [ ] **Step 6：跑全量单测和 ruff，确认通过**

- [ ] **Step 7：提交**：`git commit -m "Run browsers side by side on one Windows desktop with a shared VNC"`

---

### Task 2：Windows 上的优雅停止

**Files：**
- Modify：`cloakup/workbench.py:2932-2944`（`serve`）
- Test：`tests/test_restart_resume.py`（或新建 `tests/test_workbench_signals.py`）

**Interfaces：**
- Produces：`serve()` 在有 `signal.SIGBREAK` 的系统上，把它也注册为“抛 `KeyboardInterrupt`”，退出时恢复原来的处理函数；走的还是同一条 `manager.close()` 路径。

- [ ] **Step 1：写失败的测试** `test_sigbreak_stops_like_sigterm`：monkeypatch `signal.SIGBREAK = 21`，并记录 `signal.signal` 的调用；用替身 `make_server`（`serve_forever` 立刻抛 `KeyboardInterrupt`）和替身 `Workbench`。断言 SIGTERM 和 SIGBREAK 都注册过 `stop_signal`，退出后两者都恢复原值，`manager.close()` 调用了 1 次。
- [ ] **Step 2：运行测试，确认失败**
- [ ] **Step 3：实现**（`hasattr(signal, 'SIGBREAK')` 时同样注册）
- [ ] **Step 4：跑全量单测和 ruff**
- [ ] **Step 5：提交**：`git commit -m "Stop the workbench cleanly on CTRL_BREAK for Windows"`

---

### Task 3：Windows 启动器、更新脚本与凭据导出

**Files：**
- Create：`scripts/windows_run.py`、`scripts/windows_up.py`、`scripts/export_runtime_env.py`
- Modify：`cloakup/attention.py`（`reconcile` 读启动器停止标记，生成或关闭待办）
- Modify：`cloakup/daily_report.py`（`EVENT_RULES` 加启动器重启、停止两类事件）
- Test：`tests/test_windows_launcher.py`、`tests/test_attention.py`、`tests/test_daily_report.py`

**Interfaces：**
- Produces（`windows_run.py`）：
  - `load_env(root: Path) -> dict[str, str]`：读 `data/docker/runtime.env`、`lark.env`，再按 `postgres-password` 拼出 `DATABASE_URL=postgresql+psycopg://cloakup:<quote 后的密码>@127.0.0.1:5432/cloakup`。另外固定加上 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`CLOAKUP_BIND_HOST=127.0.0.1`、`CLOAKUP_PUBLIC_PORT=8766`、`CLOAKUP_VNC_PORT=5900`（`runtime.env` 里有就以它为准）、`CLOAKUP_NOVNC_ROOT=<仓库>/vendor/novnc`。值为空的不放进去（与 `docker/entrypoint.py` 一致）。
  - `clear_profile_locks(root: Path) -> int`：删除 `data/profiles/**` 下的 `SingletonLock`、`SingletonCookie`、`SingletonSocket`，返回删掉的个数。
  - `run(root: Path, *, spawn, sleep, now, stop_requested) -> int`：循环启动 `[python, '-m', 'cloakup', 'web', '--root', str(root/'data'), '--port', '8766']`（Windows 上带 `CREATE_NEW_PROCESS_GROUP`）。子进程退出后按 `pacing.jitter` 退避再起；1 小时内满 5 次就写 `data/launcher/halted.json`（`{at, restarts, last_exit}`）并返回 1；`stop_requested()` 为真时调用 `stop_child`，返回 0。启动时如果有旧的 `halted.json` 就删掉。
  - `stop_child(proc, *, timeout=30) -> None`：发 `CTRL_BREAK_EVENT`，等待超时就强杀。
  - 停止请求：存在 `data/launcher/stop` 文件即为真，处理后删除。
- Produces（`windows_up.py`）：顺序执行 `git pull --ff-only` → `uv pip sync requirements-windows.lock` → `uv pip install --no-deps -e .` → 写 `data/launcher/stop` → 等启动器退出（最多 60 秒）→ `schtasks /Run /TN cloakup-workbench`。每一步失败都用中文说明停在了哪一步。
- Produces（`export_runtime_env.py`）：在 Mac 上运行，用 `docker inspect` 读 app 容器，把 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_API_KEY`、`CLOAKUP_MODEL`、`CLOAKUP_API_COMPAT`、`CLOAKBROWSER_LICENSE_KEY`、`LARK_APP_ID`、`LARK_APP_SECRET` 中非空的写进 `data/docker/runtime.env`（`O_EXCL`、权限 0o600；已存在就报错退出，不覆盖），只打印写了哪些**键名**。
- Produces（attention）：`data/launcher/halted.json` 存在时生成待办 kind=`launcher_halted`（中文写明：工作台 1 小时内意外退出 N 次，已停止自动重启，请查看 `data/logs/error-<日期>.jsonl` 后在任务计划程序里手动运行 `cloakup-workbench`）；文件不存在时自动关闭。
- 日志：每次重启写 `log('state', type='launcher', step='restart', actor='launcher', reason='child_exit', code=...)`；到上限写 `step='halted'`。

- [ ] **Step 1：写失败的测试**（`tests/test_windows_launcher.py`，用 `runpy` 加载脚本，风格同 `tests/test_docker_launcher.py`）
  - `test_env_builds_database_url_and_utf8`：断言 `DATABASE_URL` 指向 `127.0.0.1:5432`，密码经过 quote，`PYTHONUTF8=='1'`，空值的键不出现。
  - `test_profile_locks_cleared`：建两个带锁文件的资料目录，断言返回 6、文件都没了。
  - `test_restart_limit_writes_marker`：`spawn` 每次立刻退出码 1，`now` 递增 60 秒；断言一共启动 5 次后返回 1、`halted.json` 写了 `restarts==5`、`sleep` 每次都被调用过（退避）。
  - `test_marker_cleared_on_start`：先放一个 `halted.json`，`stop_requested` 第一次检查就为真；断言返回 0 且标记已删。
  - `test_stop_file_stops_child`：断言调用了 `stop_child` 且 `stop` 文件被删。
  - `test_export_refuses_to_overwrite`：`runtime.env` 已存在时退出码非 0，内容不变。
  - `tests/test_attention.py::test_launcher_halted_todo_opens_and_closes`。
- [ ] **Step 2：运行测试，确认失败**
- [ ] **Step 3：实现三个脚本，以及 attention、daily_report 的改动**
- [ ] **Step 4：跑全量单测和 ruff**
- [ ] **Step 5：提交**：`git commit -m "Add a Windows launcher with bounded restarts and a runtime env export"`

---

### Task 4：配置导出、导入

**Files：**
- Create：`cloakup/config_migration.py`、`scripts/export_config.py`、`scripts/import_config.py`
- Test：`tests/test_config_migration.py`

**Interfaces：**
- Produces：
  - `CASE_FIELDS: tuple[str, ...]`：设计 §2 白名单里的岗位字段，逐字照抄（含 `outreach_isolation_exceptions`、`recommend_pool`、`job_sourcing` 等）；另外保留 `id`、`created_at`。
  - `CONFIG_KINDS = ('followup_policy', 'disclosure_consent', 'scenario_template', 'scenario_version', 'scenario_binding')`：整份导出。
  - `task`：整份导出（`id`、`config`、`created_at`）。`account_task`：只导出 `id`、`case_ids`、`environment_id`、`work_factor`、`auto_restart`。`outreach_level`：只导出 `level`、`locked`。
  - `export_config(db) -> dict`，返回 `{'format': 1, 'exported_at': float, 'documents': [{'kind', 'id', 'payload'}], 'admin_manual_chats': [{'platform', 'chat_id'}]}`。`admin_manual_chats` 取自所有岗位里 `conversation_origin == 'admin_manual'` 的候选人，只带平台和 `conversation.chat_id`。
  - `manifest(bundle: dict) -> dict[str, dict[str, list[str]]]`：返回 `{kind: {id: 排好序的字段名列表}}`。
  - `import_config(db, bundle: dict, *, now: float) -> dict`，返回写入后的 manifest。规则：
    - 岗位补齐 `candidates={}`、`audit=[]`、`events=[]`，去掉 `agent_release_id`。
    - `account_task` 补 `status='paused'`，`history=[{'at': now, 'actor': 'admin', 'reason': 'migration_import', 'status': 'paused'}]`（不能是 `service_restart`，否则会被自动恢复，见 `workbench.py:718`）。
    - 凡是出现 `daily_new_limit` 的地方（task 的 config、岗位的 `execution`）都置 0，原值记到 `migration_cutover`。
    - 写一份 `('migration_cutover', 'current')`：`{'at': now, 'platforms': [...], 'admin_manual_chats': [...], 'original_daily_new_limit': {...}}`。
    - 只往空库导：`migration_cutover/current` 已存在且 `at` 不同就报错（中文）；已存在且 `at` 相同（同一个包重导）就什么都不改，返回同样的 manifest。
  - 脚本：`export_config.py <输出目录>` 写出 `cloakup-config-<日期>.json`、`.sha256` 和 `manifest.json`。`import_config.py <包路径>` 先核对 sha256，导入后打印 manifest，以及要在观察期后恢复的首聊额度原值。

- [ ] **Step 1：写失败的测试**（SQLite 临时库，用 `Database(tmp_path)` 和 `CaseStore`）
  - `test_export_keeps_only_whitelisted_fields`：岗位里塞 `candidates`、`audit`、`deferred_chat_ids`、`first_contact_checked`，外加 `run`、`attention`、`resume_file`、`agent_release` 文档；断言导出的 kind 集合 ⊆ 白名单，岗位字段 ⊆ `CASE_FIELDS`。
  - `test_admin_manual_chats_exported_without_names`：断言每条只有 `platform` 和 `chat_id` 两个键。
  - `test_import_pauses_tasks_and_zeroes_first_contact`：断言 status 是 paused、history 的 reason 是 `migration_import`、`daily_new_limit==0`、原值进了 `migration_cutover`。
  - `test_import_is_idempotent`：同一个包导两次，第二次 manifest 相同，`documents` 各条 revision 不变。
  - `test_import_refuses_different_cutover`：库里已有另一个 `at` 时报错。
  - `test_imported_case_loads`：导入后 `CaseStore(tmp_path).load(case_id)` 不报错，`candidates == {}`。
- [ ] **Step 2：运行测试，确认失败**
- [ ] **Step 3：实现**
- [ ] **Step 4：跑全量单测和 ruff**
- [ ] **Step 5：只读试跑**：按 CLAUDE.md「容器内读线上数据」把包拷进容器，对线上库跑 `export_config.py /tmp/out`，把 manifest 拷回本机核对：没有白名单外字段，每个岗位都有 `job_sourcing`。**不导入线上库。**
- [ ] **Step 6：提交**：`git commit -m "Export and import configuration only, for the Windows move"`

---

### Task 5：老会话封存

**Files：**
- Create：`cloakup/legacy_conversations.py`
- Modify：`cloakup/autopilot.py`：`sync_and_follow` 里核验通过之后、`sync_snapshot` 之前（约 `:1209`）调用判定；读完列表后（约 `:1058`）记基线；`resume_collection_due`（`:497`）、`can_revisit_question`（`:188`）加闸
- Modify：`cloakup/followup.py`（`evaluate` 和 `positive_resume_at` 加闸）、`cloakup/resume_closure.py`（`pending` 加闸）、`cloakup/decision_runtime.py`（回复目标只取基线之外的来信）
- Modify：`cloakup/daily_report.py`（`EVENT_RULES` 加 `legacy_conversation`）
- Test：`tests/test_legacy_conversations.py`、`tests/test_daily_report.py`

**Interfaces：**
- Consumes：Task 4 写入的 `('migration_cutover', 'current')`（`at`、`admin_manual_chats`）。
- Produces：
  - `cutover(db) -> dict | None`：没有迁移记录时返回 None，下面所有闸门都不生效（现有部署不受影响）。
  - `note_list_baseline(db, platform: str, rows: list[dict]) -> None`：第一次完整读列表时，把列表里所有 `chat_id` 记进 `('legacy_baseline', platform)`。只记一次，之后不再增加。
  - `classify(db, case, person, snapshot, platform: str) -> str | None`：已有 `person['legacy']` 就原样返回。判定顺序：
    1. `chat_id` 在 `admin_manual_chats` 里 → 设 `conversation_origin='admin_manual'`，返回 `'admin_manual'`。
    2. person 没有任何系统发出的首聊记录，并且 `chat_id` 在基线里，或快照里有我方消息 → 设 `person['legacy'] = {'at': now, 'baseline_ids': [快照里全部 external_id]}`，返回 `'legacy'`。
    3. 其他情况 → 返回 None。
    - **只有对方消息、又不在基线里**的会话：也记 `baseline_ids`（当时已有的消息都算基线），但不设 legacy，照常是新会话。见 Review Focus 2。
  - `is_legacy(person) -> bool`
  - `reply_candidates(person, messages) -> list`：legacy 时只保留 `external_id` 不在 `baseline_ids` 里的来信；非 legacy 但有 `baseline_ids` 的同样过滤。
- 闸门（legacy 时）：`followup.evaluate` 返回 `{'state': 'legacy', 'due': False, 'why': 'legacy_conversation'}`；`positive_resume_at`、`resume_collection_due`、`resume_closure.pending`、`can_revisit_question` 都返回“不需要”；候选人主动发起的简历申请照常同意（不加闸）。
- 日志与审计：判定时 `store.audit(case, 'legacy_conversation', candidate_id=..., chat_id=..., origin=...)`，以及 `log('state', type='legacy_conversation', ..., actor='executor', reason='legacy_conversation')`。日报 `EVENT_RULES` 加一行，中文说明“切换前已有的会话只回复切换后的新来信，不追聊、不索要简历”。

- [ ] **Step 1：写失败的测试**（替身沿用 `tests/test_conversation_origin.py` 的 `_Chat` 写法，BOSS、猎聘各一遍，用 parametrize）
  - `test_no_cutover_no_change`：没有 `migration_cutover` 时，现有的 `test_conversation_origin` 用例全部照旧（直接跑原测试文件即可）。
  - `test_baseline_row_is_legacy_and_never_nudged`：基线里的会话 → legacy；把时间拨到 100 天后，`followup.evaluate(...)['due'] is False`，`resume_collection_due` 为假。
  - `test_old_unanswered_message_not_replied`：快照最后一条是对方 T 之前的来信，一轮下来没有发送（替身 `send` 调用 0 次）。
  - `test_new_message_after_cutover_is_replied`：第二轮快照多了一条新来信，进入决策（替身决策被调用 1 次，目标是那条新来信）。
  - `test_late_row_with_history_is_legacy`：不在基线、快照里有我方消息 → legacy。
  - `test_post_cutover_system_contact_not_legacy`：person 的 outbox 有 `approval_actor='automation'`、`intent='first_contact'`、`status='sent'` → 返回 None。
  - `test_admin_manual_list_respected_on_boss`：BOSS 上排除名单里的会话判为 admin_manual，不打开回复。
  - `test_candidate_resume_offer_still_accepted`：legacy 会话里候选人主动申请发简历，同意动作照常执行。
  - `tests/test_daily_report.py`：新事件能被归类。
- [ ] **Step 2：运行测试，确认失败**
- [ ] **Step 3：实现模块和各处闸门**（闸门都用 `is_legacy(person)` 判断，不复制判定逻辑）
- [ ] **Step 4：跑全量单测和 ruff**
- [ ] **Step 5：提交**：`git commit -m "Seal pre-migration conversations: reply only to new messages, never nudge"`

---

### Task 6：老会话只读演练与清单

**Files：**
- Modify：`cloakup/account_execution.py`（演练开关：`migration_cutover.rehearsal is True` 时，每一轮都按 `recovery_pass` 只读运行）
- Create：`scripts/legacy_report.py`
- Test：`tests/test_legacy_conversations.py`（追加用例）

**Interfaces：**
- Consumes：Task 4 的 `migration_cutover`（导入时默认 `rehearsal: True`，Task 4 的导入要补这个字段，同时改 Task 4 的测试），Task 5 的 `classify`、`reply_candidates`。
- Produces：
  - 演练期间执行器只读同步，判定照常写入，但不发送、不点平台按钮。
  - `legacy_report.py`：按平台列出每个会话的判定（legacy／admin_manual／新会话）、基线条数，以及“会被回复”的来信（`reply_candidates` 非空的）。只打印会话编号和条数，不打印姓名和正文；结果写到 `data/analysis/<日期>-legacy-report.md`。
  - `legacy_report.py --sent-since-cutover`：列出 T 之后有系统发送记录的会话（平台、会话编号、条数、最后发送时间），用于回滚前交给管理员人工核对（设计 §6 回滚）。
  - 管理员看过清单后，用 `scripts/import_config.py --end-rehearsal` 把 `rehearsal` 设为 False，写 `logbook.log`（`actor='admin'`，`reason='legacy_rehearsal_reviewed'`）。
  - 演练期间 `attention` 有一条待办 kind=`legacy_rehearsal`（“迁移后老会话演练中，请查看 data/analysis 里的清单后结束演练”），结束后自动关闭。

- [ ] **Step 1：写失败的测试**：`test_sent_since_cutover_lists_only_post_cutover_sends`、`test_rehearsal_rounds_are_read_only`（rehearsal 为真时，一个有新来信的会话也不发送）、`test_end_rehearsal_closes_todo`
- [ ] **Step 2：运行测试，确认失败**
- [ ] **Step 3：实现**
- [ ] **Step 4：跑全量单测和 ruff**
- [ ] **Step 5：提交**：`git commit -m "Keep the executor read-only until the admin reviews the legacy report"`

---

### Task 7：Windows 运维文档

**Files：**
- Create：`docs/windows-install.md`（设计 §4 的机器准备，做成可勾选清单；§6 的切换步骤；回滚步骤）
- Modify：`CLAUDE.md`（「常用命令」「补充说明」：加 Windows 的命令；Docker 部分注明只用于回滚，Windows 期间 Mac 上不再运行）
- Modify：`README.md`（加一节“Windows 专用机”，指向 `docs/windows-install.md`）

- [ ] **Step 1：写 `docs/windows-install.md`**。内容包括：任务计划程序的设置（触发器“`cloakup` 用户登录时”、“只在用户登录时运行”、失败不重启（启动器自己管）、名称 `cloakup-workbench`）；自动登录、电源和锁屏设置；4K 假负载；OpenSSH；PostgreSQL 17 只监听 localhost；VNC 服务；Defender 排除项；`icacls` 命令；`tscon` 快捷方式；每晚 `pg_dump` 的计划任务（保留 14 份）。
- [ ] **Step 2：改 CLAUDE.md 和 README**（只改涉及部署的段落，其余不动）
- [ ] **Step 3：提交**：`git commit -m "Document the Windows dedicated-machine setup and cutover"`

---

### Task 8：在 Windows 机器上验证（切换前，不碰线上）

- [ ] **Step 1：** 按 `docs/windows-install.md` 准备好机器；`git clone` 私有仓库，`uv venv --python 3.12`，`uv pip sync requirements-windows.lock`，`uv pip install --no-deps -e .`。
- [ ] **Step 2：** 运行 `.venv\Scripts\python.exe -m pytest tests -q`。平台相关的失败（如 `chmod(0o600)` 的断言、路径分隔符、编码）逐条修：先在 Mac 上写复现测试（monkeypatch `sys.platform` 或 `os.name`），每批一个提交。
- [ ] **Step 3：** 用空库启动 `scripts\windows_run.py`。确认 `curl http://127.0.0.1:8766/api/health` 正常；CloakBrowser 下载了 `windows-x64`，许可校验通过；两个浏览器窗口按 `(0,0)` 和 `(1440,0)` 并排；经 SSH 隧道打开 `/browser/boss/` 能看到画面并输入 VNC 密码。
- [ ] **Step 4：** 在任务计划程序里关掉再打开启动器，确认工作台日志出现正常关闭（`manager.close`），而不是被强杀。
- [ ] **Step 5：** 重启机器，确认自动登录 → 启动器 → 工作台都自己起来。
- [ ] **Step 6：** 在 `data/analysis/<日期>-windows-verify.md` 记下每一项的结果作为证据。

### Task 9：切换（按 `docs/windows-install.md` 的切换清单，周末进行）

- [ ] 执行清单 A–C。每一步的核对结果（SHA-256、manifest 比对、health、演练清单）记到 `data/analysis/<日期>-cutover.md`。**任何时候只允许一台机器在运行。**
- [ ] 观察期（两个工作日；换了出口 IP 再加一天）结束后，管理员在工作台把首聊额度恢复成导入时打印的原值。
