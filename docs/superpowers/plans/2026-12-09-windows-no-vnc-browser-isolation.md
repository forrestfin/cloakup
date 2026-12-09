# Windows 去掉 VNC、守住平台浏览器隔离 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Windows 专用机上不再装 VNC／noVNC（管理员直接在机器上或远程操作桌面），同时保证 BOSS、猎聘等不同平台的 CloakBrowser 实例互相隔离，并在启动浏览器前校验。

**Architecture:** 画面链接集中在 `browser_view.py`：在 Windows 上 `browser_url` 返回 `None`、路由不再提供 noVNC，所有给管理员的提示改用“专用机桌面上左侧／右侧的某平台浏览器窗口”。新模块 `browser_isolation.py` 在每次启动平台浏览器前（`WebSession.start`）校验资料目录不共用、指纹种子不相同；新资料目录由它预先写入一个与其他平台都不同的种子；校验不过就拒绝启动（页面级错误），记库并由 `attention.reconcile` 生成待办，校验通过后待办自动关闭。Mac + Docker（回滚用）的 VNC 行为不变。

**Tech Stack:** Python 3.12，CloakBrowser（`cloakbrowser.config` 的 `PROFILE_SEED_FILE`、`SEED_MIN`、`SEED_MAX`），原生 JS 前端，pytest。

**Spec:** 管理员 2026-12-09 的决定（本节就是规格）：①“Windows 环境不需要 VNC”；②“这台电脑我是可以操作的，也可以远程，我只要保证打开的 cloakbrowser 不同的平台是隔离的就行了”；③隔离程度选“守住现有隔离并加校验”（各平台独立资料目录、指纹种子、进程和窗口；不另设 Windows 用户、不另配出口 IP）。背景设计：`docs/superpowers/specs/2026-12-03-windows-native-migration-design.md`。

## Global Constraints

- 只改 Windows（`sys.platform == 'win32'`）的行为；Linux／Docker 的虚拟屏幕、x11vnc、noVNC 链接与路由一字不变（回滚要用）。
- 判断平台一律用带默认值的参数 `platform_name: str = sys.platform`（沿用 `sourcing_platform.display_for`／`window_args` 的写法），测试传 `'win32'`／`'linux'`，不 monkeypatch `sys.platform`。
- 面向管理员的提示、待办用中文，说清“发生了什么、做了什么、要不要人处理”（CLAUDE.md 代码规范）。
- 需要管理员处理的状态在 `attention.reconcile` 生成待办，状态解除后自动关闭；拒绝启动同时写 `logbook.log`。
- 改了 `workbench.py`（发布签名里的共用文件），BOSS、猎聘已发布版本都会失效，上线后由系统自动起草、验收、发布并恢复；上线放在执行时段外（20:30 以后）。
- 不改已登录资料目录里已有的指纹种子（改了等于换了一台设备）；只为还没有种子的新目录预写种子。
- 跟随所在文件的紧凑单行写法；每批跑全量单测和 ruff；只提交自己的文件（同分支另有会话在改）。

## Review Focus

1. **两个平台的种子碰巧相同**（新资料目录随机出同一个数，概率约 1/90000）：期望新目录预写时就避开，不会走到“拒绝启动”。→ Task 2 `test_new_profile_seed_avoids_other_platforms_seeds`。
2. **管理员把一个平台的资料目录整份复制给另一个平台**（种子相同、Cookie 也相同）：期望拒绝启动这个平台、不改任何种子、生成待办写明哪两个平台、怎么处理。→ Task 2 `test_copied_profile_is_refused_and_recorded`。
3. **Windows 上待办和页面里还残留 noVNC 链接**（例如猎聘人工首聊待办里的“剪贴板”步骤）：期望全部换成桌面窗口说明，不出现 `vnc.html`。→ Task 1 `test_windows_todos_point_to_desk_windows_not_novnc`。
4. **`browser_url` 为 `None` 时前端拼出 `href="null"` 的按钮**：期望不显示“打开执行浏览器”按钮，改显示桌面窗口说明。→ Task 1 `test_platform_panel_without_browser_url_shows_desk_hint`。
5. **校验本身出错（资料目录读不了、种子文件损坏）**：期望损坏的种子按 CloakBrowser 的规则当作没有种子（不当成冲突），读不了目录则拒绝启动并说明原因，不能静默放行。→ Task 2 `test_corrupt_seed_is_treated_as_missing`。

---

### Task 1: Windows 上不提供 VNC 画面

**Files:**
- Modify: `cloakup/browser_view.py`（`browser_url`、`route`，新增 `viewer_available`、`desk_hint`、`where_to_operate`）
- Modify: `cloakup/attention.py:52-61`（`browser_control`、`browser_view_url`）、`cloakup/attention.py:822-823`（猎聘人工首聊待办第②步）
- Modify: `cloakup/web/platform.js:83,85,95`（`env.browser_url` 为空时不出按钮）
- Modify: `cloakup/workbench.py:1404`、`cloakup/account_execution.py:278`（同时下发 `browser_hint`）
- Modify: `scripts/windows_run.py:60-63`（去掉 `CLOAKUP_NOVNC_ROOT`、`CLOAKUP_VNC_PORT`）
- Delete: `vendor/novnc/`；Modify: `.gitattributes:13-14`
- Test: `tests/test_browser_view.py`、`tests/test_attention.py`、`tests/test_web_platform.py`、`tests/test_windows_launcher.py`

**Interfaces:**
- Produces（`cloakup/browser_view.py`）：
  - `viewer_available(platform_name: str = sys.platform) -> bool`：`platform_name != 'win32'`。
  - `browser_url(adapter, *, control: bool = False, platform_name: str = sys.platform) -> str | None`：Windows 返回 `None`，其他不变。
  - `desk_hint(adapter) -> str`：`adapter.window[0] == 0` 为“左侧”，否则“右侧”；返回 `'专用机桌面上左侧的BOSS浏览器窗口'` 这种形式（`adapter.label` 原样拼接）。
  - `where_to_operate(adapter, *, control: bool = False, platform_name: str = sys.platform) -> str`：有画面时返回原 `attention.browser_control` 的整句（`'打开执行浏览器 <url> 操作（如果画面只能看不能点，在 noVNC 左侧设置里关掉 View Only）'`）；Windows 返回 `'在' + desk_hint(adapter) + '里操作'`。
  - `route(path: str, platform_name: str = sys.platform)`：Windows 返回 `None`（工作台照常回 404）。
- `vnc_port` 保留（Docker 用），`CLOAKUP_VNC_PORT` 共享端口的分支删除。
- `/api/state` 的执行环境对象增加 `browser_hint: str`（`desk_hint(adapter)`），`browser_url` 在 Windows 上为 `null`。

- [ ] **Step 1: 写失败测试**

```python
def test_windows_has_no_viewer_links_or_routes():
    boss, liepin = sp.adapter_for('boss'), sp.adapter_for('liepin')
    assert bv.viewer_available('win32') is False and bv.viewer_available('linux') is True
    assert bv.browser_url(boss, platform_name='win32') is None
    assert bv.browser_url(boss, control=True, platform_name='linux').endswith('&view_only=0')
    assert bv.route('/browser/boss/vnc.html', platform_name='win32') is None
    assert bv.desk_hint(boss) == '专用机桌面上左侧的BOSS浏览器窗口'
    assert bv.desk_hint(liepin) == '专用机桌面上右侧的猎聘浏览器窗口'
    assert bv.where_to_operate(liepin, control=True, platform_name='win32') == '在专用机桌面上右侧的猎聘浏览器窗口里操作'
```

`tests/test_attention.py::test_windows_todos_point_to_desk_windows_not_novnc`：monkeypatch `cloakup.browser_view.viewer_available` 为 `lambda platform_name=None: False` 后跑 `reconcile`（所以 `browser_url`、`route`、`where_to_operate` 内部都必须经 `viewer_available(platform_name)` 判断，不各自比较 `'win32'`），造一个 `admin_pending` 的猎聘首聊记录（沿用该文件已有的 liepin_first_contact 造数据方式），断言待办正文含 `'专用机桌面上右侧的猎聘浏览器窗口'`、不含 `'vnc'`（大小写不敏感）和 `'剪贴板'`；`browser_control('boss')` 含 `'左侧的BOSS浏览器窗口'`。

`tests/test_web_platform.py::test_platform_panel_without_browser_url_shows_desk_hint`：按该文件已有的 JS 渲染方式，`state.account_execution` 里 `browser_url: null, browser_hint: '专用机桌面上左侧的BOSS浏览器窗口'`、`browser_alive: true`，断言输出不含 `href="null"`、不含 `打开执行浏览器</a>`，含 `browser_hint` 原文。

`tests/test_windows_launcher.py`：把 `assert env['CLOAKUP_NOVNC_ROOT'] == ...` 改成 `assert 'CLOAKUP_NOVNC_ROOT' not in env and 'CLOAKUP_VNC_PORT' not in env`；删掉 `CLOAKUP_VNC_PORT` 非法值的用例。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest tests/test_browser_view.py tests/test_attention.py tests/test_web_platform.py tests/test_windows_launcher.py -q`
Expected: 新用例 FAIL（`viewer_available` 不存在等）。

- [ ] **Step 3: 实现**

按 Interfaces 改 `browser_view.py`；`attention.browser_control` 改为调用 `where_to_operate`，`browser_view_url` 在没有画面时返回 `desk_hint`；第 822–823 行第②步按 `viewer_available()` 分两种文字，Windows 为 `'② 在'+desk_hint(猎聘)+'里新开一个标签页（不要在沟通页标签里操作），把下面的详情页地址粘贴到地址栏、回车：'`，Docker 保持原文。`platform.js` 三处 `<a ... href="${esc(env.browser_url)}">` 改为 `env.browser_url?按钮:'<span class="meta">'+esc(env.browser_hint)+'</span>'`。`windows_run.load_env` 不再设两个变量。删除 `vendor/novnc/` 与 `.gitattributes` 中对应两行。`page_health.py:72-75` 的链接允许为 `None`，用到它的文字改走 `browser_view_url`。

- [ ] **Step 4: 运行确认通过**

Run: `.venv/bin/python -m pytest tests -q && .venv/bin/ruff check .`
Expected: 全部 passed；`All checks passed!`；`git grep -n "vendor/novnc"` 无输出。

- [ ] **Step 5: 提交**

```bash
git add cloakup/browser_view.py cloakup/attention.py cloakup/web/platform.js cloakup/workbench.py cloakup/account_execution.py cloakup/page_health.py scripts/windows_run.py .gitattributes tests/test_browser_view.py tests/test_attention.py tests/test_web_platform.py tests/test_windows_launcher.py
git rm -r -q vendor/novnc
git commit -m "Drop the VNC viewer on Windows and point admins to the desk windows"
```

### Task 2: 平台浏览器隔离校验

**Files:**
- Create: `cloakup/browser_isolation.py`
- Modify: `cloakup/workbench.py`（`WebSession` 增加 `async def start(self)`：有平台时先 `prepare`，再 `await super().start()`）
- Modify: `cloakup/attention.py`（`reconcile` 里新增待办种类 `browser_isolation`）
- Test: `tests/test_browser_isolation.py`、`tests/test_attention.py`

**Interfaces:**
- Consumes：`sourcing_platform.registered()`、`adapter_for(p).profile_dir`；`cloakbrowser.config.PROFILE_SEED_FILE`、`SEED_MIN`、`SEED_MAX`；`SourcingError(message, error_level=..., error_code=...)`；`logbook.log`。
- Produces（`cloakup/browser_isolation.py`）：
  - `KIND = 'browser_isolation'`（库里文档种类，id 为平台名）。
  - `class BrowserIsolationError(SourcingError)`：`error_level='page'`，`error_code='browser_isolation'`。
  - `read_seed(profile: Path) -> int | None`：读 `<profile>/.cloakbrowser-seed`；缺失、非十进制或不在 `[SEED_MIN, SEED_MAX]` 都返回 `None`（不删文件，删由 CloakBrowser 自己做）。
  - `conflicts(root: Path, platform: str) -> list[dict]`：与每个其他已登记平台比较，返回 `{'other': <平台>, 'why': 'same_dir'|'nested_dir'|'same_seed'}`；目录用 `Path.resolve()` 比较，一方是另一方的父目录算 `nested_dir`；两边都有种子且相等算 `same_seed`。
  - `prepare(root: Path, platform: str, db, *, rng=random) -> None`：有冲突 → `db.put(KIND, platform, {'id': platform, 'status': 'conflict', 'conflicts': [...], 'at': time.time()})`、`logbook.log('state', type='browser_isolation', actor='system', reason='conflict', platform=platform, conflicts=...)`，抛 `BrowserIsolationError`（中文说明哪两个平台、为何、怎么处理）；无冲突且本平台还没有种子 → 建目录并写入 `f'{seed}\n'`（ASCII、`\n` 换行，seed 在范围内且不等于任何其他平台的种子，用 `rng.randint` 重抽）；无冲突 → 若库里有该平台文档则写 `status='ok'`。资料目录读不了（`OSError`）按冲突同样处理，`why='unreadable'`。

- [ ] **Step 1: 写失败测试**（`tests/test_browser_isolation.py`，`root=tmp_path`；`db` 为文件内夹具 `Database(tmp_path)`（`from cloakup.storage import Database`）；`write_seed(profile, n)` 为文件内小工具：建目录并写 `f'{n}\n'`）

```python
def test_new_profile_seed_avoids_other_platforms_seeds(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780)
    seq = iter([40780, 40780, 37103])
    bi.prepare(tmp_path, 'liepin', db, rng=SimpleNamespace(randint=lambda a, b: next(seq)))
    assert bi.read_seed(tmp_path/'profiles/liepin') == 37103
    assert (tmp_path/'profiles/liepin/.cloakbrowser-seed').read_bytes() == b'37103\n'

def test_existing_seeds_are_never_rewritten(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780); write_seed(tmp_path/'profiles/liepin', 37103)
    bi.prepare(tmp_path, 'boss', db)
    assert bi.read_seed(tmp_path/'profiles/boss') == 40780

def test_copied_profile_is_refused_and_recorded(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780); write_seed(tmp_path/'profiles/liepin', 40780)
    with pytest.raises(bi.BrowserIsolationError) as e: bi.prepare(tmp_path, 'liepin', db)
    assert e.value.error_level == 'page' and e.value.error_code == 'browser_isolation'
    assert db.get(bi.KIND, 'liepin')['conflicts'] == [{'other': 'boss', 'why': 'same_seed'}]
    assert bi.read_seed(tmp_path/'profiles/liepin') == 40780

def test_corrupt_seed_is_treated_as_missing(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780); (tmp_path/'profiles/liepin').mkdir(parents=True)
    (tmp_path/'profiles/liepin/.cloakbrowser-seed').write_text('abc')
    assert bi.conflicts(tmp_path, 'liepin') == []

def test_nested_or_shared_profile_dirs_conflict(tmp_path, monkeypatch):
    # monkeypatch 猎聘适配的 profile_dir 为 'profiles/boss/sub'
    assert bi.conflicts(tmp_path, 'liepin') == [{'other': 'boss', 'why': 'nested_dir'}]

def test_web_session_checks_isolation_before_launch(tmp_path, monkeypatch):
    # WebSession(platform='liepin').start()：prepare 抛错时 BrowserSession.start 不被调用；prepare 通过后才调用
```

`tests/test_attention.py::test_browser_isolation_todo_opens_and_closes`：库里写 `browser_isolation/liepin` `status='conflict'` → `reconcile` 生成一条种类 `browser_isolation` 的待办，正文含“猎聘”“BOSS”“资料目录”；改成 `status='ok'` 后再 `reconcile`，这条待办关闭。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/bin/python -m pytest tests/test_browser_isolation.py tests/test_attention.py -q`
Expected: FAIL（`cloakup.browser_isolation` 不存在）。

- [ ] **Step 3: 实现 `browser_isolation.py`、`WebSession.start`、待办**

待办文字（三段）：发生了什么——“启动{平台}浏览器前发现它和{其他平台}的浏览器资料{共用同一个目录／指纹种子相同（多半是复制了资料目录）}，两个平台会被看成同一台设备”；已做——“没有启动{平台}浏览器，没有打开网页，种子和资料都没改动，{平台}任务按页面问题暂停”；需要——“确认后删掉{平台}的资料目录 `data\profiles\{平台}`，再在工作台重新打开浏览器、扫码登录；下一次启动校验通过后这条待办自动关闭”。

- [ ] **Step 4: 运行确认通过**

Run: `.venv/bin/python -m pytest tests -q && .venv/bin/ruff check .`
Expected: 全部 passed；`All checks passed!`

- [ ] **Step 5: 提交**

```bash
git add cloakup/browser_isolation.py cloakup/workbench.py cloakup/attention.py tests/test_browser_isolation.py tests/test_attention.py
git commit -m "Check that each platform's browser keeps its own profile and fingerprint"
```

### Task 3: 文档

**Files:**
- Modify: `docs/windows-install.md`（§0 端口说明、§1 准备、§2.2 窗口说明、§4.4 整节删除、§8 控制台窗口、§9.3 登录、§11 排障表两行、§12 速查表两行、附录 A 第 10 步；新增“浏览器隔离”一小节）
- Modify: `CLAUDE.md`（“执行浏览器各一块屏幕…”一条的 Windows 部分；目录结构加 `browser_isolation.py`）
- Modify: `docs/superpowers/specs/2026-12-03-windows-native-migration-design.md`（加 12-09 更新说明）、`README.md:50`（注明只适用于 Docker）

- [ ] **Step 1: 改手册**：删去 TightVNC 安装、VNC 密码、`CLOAKUP_VNC_PORT`、noVNC 链接；登录与人工操作改为“在专用机桌面上（现场或远程连上去）左侧的 BOSS 窗口／右侧的猎聘窗口里扫码登录”；远程工具不限，但不要用会锁屏或断开后换会话的方式（沿用 §2.2、§3 对锁屏和 RDP 的说明）。新增“浏览器隔离”：每个平台一个资料目录（`data\profiles\boss`、`data\profiles\liepin`），各自的指纹种子由系统在第一次启动时写好；不要复制、互换或共用资料目录；冲突时系统拒绝启动并生成待办，按待办处理。
- [ ] **Step 2: 自查**：`git grep -niE "vnc|5900|novnc" -- docs/windows-install.md` 只剩“回滚到 Docker 时”的说明（或无输出）。
- [ ] **Step 3: 提交**

```bash
git add docs/windows-install.md CLAUDE.md docs/superpowers/specs/2026-12-03-windows-native-migration-design.md README.md docs/superpowers/plans/2026-12-09-windows-no-vnc-browser-isolation.md
git commit -m "Document the VNC-free Windows setup and per-platform browser isolation"
```

## 上线

执行时段外（20:30 以后）在 Mac 上 `.venv/bin/python scripts/docker_up.py --reuse-runtime`：Docker 上 VNC 照旧，隔离校验会给现有两个目录（种子 40780、37103）放行；确认两个任务自动验收、发布、恢复（验收偶发失败按 CLAUDE.md 手动起草→验收→发布→恢复），日志里没有 `browser_isolation` 冲突。Windows 专用机按手册更新（`windows_up.py`）。
