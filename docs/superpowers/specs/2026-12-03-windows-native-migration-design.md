# 迁移到 Windows 专用机（无虚拟化）设计

日期：2026-12-03　状态：待管理员确认

> **2026-12-09 更新（不装 VNC、平台浏览器隔离）**：管理员决定“Windows 环境不需要 VNC”，本机可以现场操作也可以远程操作，只要不同平台的 CloakBrowser 互相隔离。下文 §1（远程看浏览器画面）、§2、§4、§5.2、§6 第 10 步、§8、§9 里关于 TightVNC、本机 VNC 5900、`CLOAKUP_VNC_PORT`、`vendor/novnc`／`CLOAKUP_NOVNC_ROOT` 和“经 noVNC 画面扫码登录”的内容已不适用：Windows 上 `browser_view.browser_url` 为空、`/browser/...` 返回 404，`vendor/novnc` 已删，启动器不再设这两个变量；管理员在专用机桌面上（现场或经不锁屏、不换会话的远程工具）左侧 BOSS 窗口、右侧猎聘窗口里操作。另加 `cloakup/browser_isolation.py`：每次启动平台浏览器前校验资料目录不共用、指纹种子不相同，新目录预写不同的种子，不通过就拒绝启动、暂停该平台任务并生成待办。Mac + Docker（回滚用）的虚拟屏幕和 noVNC 不变。计划见 `docs/superpowers/plans/2026-12-09-windows-no-vnc-browser-isolation.md`，手册见 `docs/windows-install.md` §0、§3、§10.6。

## 1. 为什么、要达到什么

管理员要把整套寻访工作台从 Mac + Docker 迁到一台 **Windows 专用机**：无人值守，**不能用虚拟化**（没有 Docker Desktop、WSL2、Hyper-V）。迁移后要和现在一样自己跑：开机自己起来，执行器出错自己重启，管理员远程看工作台和浏览器画面。

**目标**
- 所有组件直接装在 Windows 上运行：Postgres、Python 工作台、CloakBrowser 有头浏览器（BOSS、猎聘各一个）。
- 配置完整迁过去：岗位、事实、FAQ、话术、必须项、任务计划、策略、凭据。
- 开机、断电、Windows 更新重启后能自己恢复，第一轮只读（沿用现有规则）。
- 管理员能远程打开工作台，并看到两个浏览器的画面。

**不做的事**
- 不为了 Windows 重构执行逻辑，不改约束 1–10 的任何行为。
- 不做 Mac 和 Windows 双机同时运行或热备。
- 不迁过程数据（候选人、会话、审计、运行记录、简历、日志），只进冷备份。
- 不改随机节奏，不朝“更难识别”的方向扩展（禁止事项）。

**算失败的情况（即使跑起来了）**
- **两台机器同时用同一账号操作 BOSS 或猎聘**，造成重复发送或账号异常。
- 迁移前后几天触发平台风险提示（换设备、换 IP、重新登录叠在一起）。
- 浏览器窗口被锁屏、遮挡或最小化，页面进入“后台”状态，读取超时或行为异常。
- 中文文件或日志因系统默认编码（GBK）读写出错。

## 2. 现状（2026-12-03 实测）

| 部分 | 现在 | 迁到 Windows 后 |
|---|---|---|
| 数据库 | 容器 `postgres:17`，库 1.3GB（`document_versions` 917MB、`documents` 366MB） | 原生 Windows 版 PostgreSQL 17，以系统服务运行 |
| 工作台 | 容器内 `cloakup web --root /data --port 8765`，由 supervisord 托管 | `.venv` 里直接运行，由新的启动脚本托管 |
| 浏览器屏幕 | Xvfb 两块虚拟屏 `:99`（BOSS）和 `:100`（猎聘），各 1440×1000 | 真实桌面一块屏，两个 1440×1000 窗口并排、互不遮挡 |
| 看浏览器画面 | 两个 x11vnc（5900、5901），工作台 `/browser/<平台>/` 把 WebSocket 原样转接到 VNC，noVNC 页面来自 Debian 包 `/usr/share/novnc` | 一个 Windows VNC 服务（只监听本机），两个平台都转接到它；noVNC 页面随仓库或安装步骤提供 |
| 端口 | 容器内 8765，映射到本机 8766 | 直接监听 `127.0.0.1:8766`，`CLOAKUP_PUBLIC_PORT=8766`，工作台链接、飞书通知链接不变 |
| 停止服务 | supervisord 发 SIGTERM，工作台捕获后走 `manager.close()` | Windows 不能给别的进程发 SIGTERM，改为 CTRL_BREAK（见 §5.1） |
| 凭据 | 容器环境变量 + `data/docker/postgres-password`、`lark.env` | `data\docker\` 下的文件，文件权限只给运行账号 |
| 浏览器指纹 | CloakBrowser 在 Linux 上**本来就伪装成 Windows** | 真 Windows，指纹与系统一致 |
| 时区 | 容器是 UTC，代码里显式用 `Asia/Shanghai` | 系统设为中国标准时间；Python 另需 `tzdata` 包 |

依赖都有 Windows 版本（已在 PyPI 核对）：`deepseek-harness-runtime-bin==0.2.2rc2`（win_amd64）、`playwright`、`psycopg-binary`（cp312 win_amd64）、`cloakbrowser`（纯 Python，下载 `windows-x64` 浏览器）。仓库已有 `.gitattributes`（`* text=auto eol=lf`），Windows 检出也是 LF，发布签名不会因为换行符变化。

**只迁配置数据，不迁过程数据**（2026-12-03 管理员决定）。数据库是文档库（`documents` 按 `kind` 分类），配置和过程有时混在同一份文档里。最典型的是岗位文档 `case`：岗位、FAQ、事实、话术和候选人、审计放在一起。所以不能整库搬，要按白名单把配置**挑出来**导出（见 §5.5）。

| 类别 | 迁 | 内容 |
|---|---|---|
| 岗位配置（`case` 中的配置字段） | ✅ | `job`、`anonymous_job`、`platform_job`、`source_job_snapshot`、`faq`、`confirmed_facts`、`task_policy`、`execution`、`autonomy`、`send_policy`、`search_plan`、`recommend_filters`、`recommend_pool` 的配置部分、`job_sourcing`（含必须项 must_haves）、`sourcing_channel`、`outreach_isolation_exceptions`、`platform`、`platform_source`、`greeting_draft`、`desired_greeting`、`platform_greeting_text`、`conversation_prompt`、`ai_data_policy`、`config_revision`、`stage` |
| 任务与账号任务（`task`、`account_task`） | ✅ 只取配置 | 任务计划、岗位成员与权重、`environment_id`、`work_factor`、`auto_restart`；状态一律导成“管理员暂停”，不带 `history`、`page_pause`、`platform_risk`、`rest_until` |
| 策略与授权 | ✅ | `followup_policy`、`outreach_level`（只取 `level`、`locked`）、`disclosure_consent`、`scenario_template`、`scenario_version`、`scenario_binding` |
| 任务参考计划（`plan`） | ✅ 每个任务只取最新一条 | 按 `at` 取最大（与 `agent_workspace` 比对生效版本相同），只取 `id`、`task_id`、`task_revision`、`origin`、`plan`、`at`、`signature`、`goal_enforced`、`original_success_criteria`、`planning_context_revision`；不带核验、验收、发布记录和模型原始输入输出（`verification`、`verified_at`、`verification_run_id`、`observed_case_ids`、`test_id`、`release_id`、`harness_trace`、`model_input`、`system_prompt`、`prompt_sha256`、`reply`、`goal_checked_at`）。导入时按导入后的配置重签（同 `job_changes._refresh_plan`） |
| 凭据（文件） | ✅ | `data/docker/postgres-password`、`lark.env`，以及从容器导出的 `runtime.env` |
| 候选人与会话 | ❌ | `case.candidates`、`deferred_chat_*`、`first_contact_*`、`identity_holds`、`withdrawn_unreadable` 等（见 §5.6） |
| 简历 | ❌ 只进冷备份 | `resume_file` 和 `artifacts/resumes/`（100 份） |
| 运行与审计 | ❌ | `case.audit`、`config_history`、`document_versions`（917MB）、`process_events`、`action_operations`、`action_leases`、`run`、`attention`、`task_notification`、`daily_report`、`executor_check`、`readiness`、`browser_errand`、`page_health`、`page_advisor`、`selector_sample`、`chat_reload_day`、`action_budget`、`platform_quota`、`greeting_readiness`、`boss_job_list`、`executor_duty`、`faq_application`、`job_change`、`planning_*`（含 `planning_dialogue`、`planning_request`） |
| 发布与验收 | ❌ | `agent_bundle`、`agent_draft`、`agent_release`、`agent_test`、`auto_release`、`agent_session`、`scenario_session`、`scenario_apply`、`scenario_test_context`（迁移后重新起草、验收、发布） |
| 文件目录 | ❌ 全部只进冷备份 | `harness/`、`agent-lab/`、`agent-sessions/`、`scenario-*`、`runs/`、`artifacts/`、`backups/`、`profiles/`、`data/logs`、`data/reports`、`data/analysis`、浏览器缓存 |

白名单以外的字段和类别一律不迁。实现时如果发现白名单漏了某个**配置**字段（导入后起草或验收报缺），补进白名单，不要整份文档照搬。

> **2026-12-04 更新（分发方式）**：管理员确定以后每台 Windows 机器都是新账号 + 新岗位，岗位信息不迁移。跨机器只分发**方案包**（`cloakup/scheme_package.py`，`scripts/export_scheme.py`／`import_scheme.py`）：只带场景模板（`scenario_template`）和测试事实（`scenario_test_context`），不带岗位、任务、账号、候选人、场景版本与任务绑定、授权记录、全局追聊策略。导入可在运行中的库上做，同场景已有模板默认跳过，`--overwrite` 时换进已有模板并留历史版本；导入后在“高级 → 场景模板”应用到任务，自动隔离验收并发布。调好的方案随代码仓库分发在 `cloakup/schemes/default.json`（仓库公开，方案随之公开，管理员 2026-12-04 确认），工作台启动时库里还没有任何场景模板就自动导入。下面 §2 的整包配置迁移只用于一次性搬迁（手册附录 A）。

## 3. 方案比较

1. **原生 Windows 直接运行（采用）**：Postgres 用 Windows 服务，工作台和浏览器在自动登录的桌面会话里运行。改动小：替换 Linux 专用的几件事（虚拟屏、x11vnc 与 noVNC 页面、supervisord 与 SIGTERM 停机），其余代码不动。
2. **数据库放到别的 Linux 机器或云上，只把浏览器放 Windows**：多一台机器、多一条网络依赖，数据库连接断了会导致整单暂停，而且“专用机”的意义就没了。不采用。
3. **无头浏览器 + 远程截图看画面**：可以绕开桌面会话的问题，但 `config.py` 已注明无头模式更容易被识别，违背最高准则 2。不采用。

数据迁移：**导出配置包（JSON）+ 在新库上用代码导入**，见 §5.5。不整库 `pg_dump`（会带上过程数据），也不拷 Postgres 数据目录（Linux 和 Windows 之间不兼容）。整库 `pg_dump` 只做冷备份。

## 4. Windows 机器准备（一次性，迁移前完成，不影响线上）

**系统与账号**
- Windows 10/11 专业版或 Server，64 位。系统时区设为“(UTC+08:00) 北京”，地区格式中文。
- 新建一个本地普通用户 `cloakup` 专门运行工作台（不是管理员）。
- 用 Sysinternals Autologon 设置开机自动登录 `cloakup`（密码由管理员自己输入，Autologon 会加密保存）。

**让桌面一直“可见”（关键）**
- 电源：从不睡眠、从不休眠、从不关闭显示器；关闭屏幕保护；关闭“离开时动态锁”；组策略关闭锁屏。
- 原因：Chromium 在 Windows 上会检测窗口是否被遮挡。锁屏、最小化或被别的窗口完全盖住时，页面会进入“后台”状态，计时器被节流、画面不再渲染，读取会超时；“页面不可见”本身也是一种异常信号。
- **没接显示器时**插一个 4K HDMI 假负载（dummy plug），分辨率 3840×2160，缩放 100%。两个浏览器窗口并排放：BOSS 在左（0,0），猎聘在右（1440,0），每个 **1440×1000**，和现在虚拟屏的尺寸一样，页面布局和定位不受影响，也不会压到任务栏。（我的选择：尺寸保持不变，比换尺寸风险小。）

**网络与远程访问**
- 出网 IP 尽量和现在 Mac 的网络相同（同一个办公网或同一条宽带）。做不到就在 §6 的观察期再加 1 天。
- **迁移前先向 CloakBrowser 确认许可是否绑定机器**；如果绑定，要先办好转移或第二份许可，否则切换当天浏览器起不来。
- 安装 Windows 自带的 OpenSSH Server，只允许密钥登录，并在防火墙里限定管理员来源 IP。管理员通过 `ssh -L 8766:127.0.0.1:8766 cloakup@<机器>` 访问工作台，浏览器画面也走这个端口。Claude Code 也通过 SSH 读日志、拉代码。
- 工作台继续只监听 `127.0.0.1`。不在局域网直接开放：写请求的令牌可以从 `/api/state` 取到，开放就等于局域网里任何人都能操作。
- **不用 RDP（远程桌面）看画面**：RDP 会接管控制台会话，断开后桌面会锁定或失去显示，浏览器立刻进入“后台”状态。实在要用 RDP 时，桌面上放一个“回到控制台”的快捷方式（`tscon %sessionname% /dest:console`，需要管理员权限），断开前先点它。

**软件**
- Git for Windows（`core.autocrlf=false`；仓库的 `.gitattributes` 已保证 LF）。
- uv，用它装 Python 3.12，在仓库里建 `.venv`：`uv venv --python 3.12`、`uv pip sync requirements-windows.lock`、`uv pip install --no-deps -e .`（仓库没有 `uv.lock`，不用 `uv sync`；实现时改，2026-12-04）。
- PostgreSQL 17（EDB 安装包）：只监听 `localhost`，作为服务开机自启。建用户 `cloakup` 和库 `cloakup`，密码用现在的 `data/docker/postgres-password`。
- VNC 服务端（TightVNC Server 或 UltraVNC，以服务方式运行）：只监听 `127.0.0.1:5900`，设访问密码，管理员在 noVNC 页面弹出时自己输入。它显示的是**整个桌面**，不像 Linux 上只显示一个浏览器。我的选择：保留可操作（管理员要靠它处理验证码），靠“只监听本机 + SSH 密钥 + VNC 密码”三层挡住外人；这台专用机上不放其他程序。
- Windows Defender：为 `<仓库>\data` 和 `%USERPROFILE%\.cloakbrowser` 添加排除项，避免扫描中途锁住文件、隔离浏览器程序。（这会降低这两个目录的防护，请管理员确认。）
- Windows 更新：设置“使用时段”覆盖执行时段（12-05 起 BOSS、猎聘每天 9:30–12:00、13:30–20:00，20:30 生成平台日报），自动重启只放在夜里。

**目录约定**
- 仓库：`D:\cloakup`（git clone 私有仓库，分支同线上）。
- 运行根目录：`D:\cloakup\data`（即 `--root`），从空目录开始，只放入 `data\docker\` 凭据；日志、日报等由新系统重新生成。`CLAUDE.md` 里的 `data/logs`、`data/reports` 路径不变。

## 5. 代码改动（在 Mac 上开发、测试，再在 Windows 上验证）

### 5.1 启动器 `scripts/windows_run.py`（新增，取代 `docker/entrypoint.py` + supervisord）
- 读 `data\docker\postgres-password` 拼出 `DATABASE_URL=postgresql+psycopg://cloakup:…@127.0.0.1:5432/cloakup`。读 `data\docker\runtime.env`（模型网关、令牌、模型名、CloakBrowser 许可、飞书）。都只放进子进程环境，不写进命令行。
- 设置 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`：代码里约 28 处 `open()`、`read_text()` 没写编码，Windows 默认会按 GBK 读写。
- 启动前删掉 `data\profiles` 下残留的 `SingletonLock/Cookie/Socket`（沿用 entrypoint 的做法）。
- 以新进程组（`CREATE_NEW_PROCESS_GROUP`）前台运行 `cloakup web --root D:\cloakup\data --port 8766`，并设 `CLOAKUP_PUBLIC_PORT=8766`。
- 停止：启动器给工作台发 `CTRL_BREAK_EVENT`。`workbench.py` 现在只在 SIGTERM 上触发 `KeyboardInterrupt` → `manager.close()`，要在 Windows 上同样注册 `signal.SIGBREAK`（一行改动）。等最多 30 秒（与 compose 的 `stop_grace_period` 一致），仍未退出再强杀，并清理残留的 Chromium 进程。`windows_up.py` 和回滚都用这个停止方式，不直接 `TerminateProcess`。进程退出后用 `pacing.jitter` 退避重启，有上限（例如 1 小时内最多 5 次）。到上限后停下，并写一个标记文件。
- 退避重启和到上限都要写 `logbook.log`（`actor='launcher'`、`reason`）；到上限要在 `attention.reconcile` 里生成待办（下次启动时读标记文件），状态解除后自动关闭。
- 由“任务计划程序”在 `cloakup` 用户**登录时**启动（不能做成服务：服务在 session 0，没有桌面，有头浏览器开不出窗口）。

### 5.2 屏幕与画面查看（改 `browser.py`、`sourcing_platform.py` / `liepin_adapter.py`、`browser_view.py`）
- Windows 上不设 `DISPLAY`（`browser.py:71` 只在 `cfg.display` 有值时才设，Windows 上让适配器给空值即可）。
- 平台适配器增加“窗口位置／大小”参数，启动浏览器时用 `--window-position`、`--window-size` 把 BOSS 和猎聘并排摆开、互不遮挡。Linux 上仍用各自的虚拟屏，行为不变。
- `vnc_port`：Windows 上两个平台都指向同一个本机 VNC（默认 5900，可用环境变量改）。`browser_view.bridge` 不变：它只把 WebSocket 原样转给 VNC，不解析内容；VNC 密码握手在管理员浏览器里的 noVNC 完成。
- noVNC 页面：Windows 没有 `/usr/share/novnc`。下载与现在容器里同版本（noVNC 1.3.0）的发布包，放到 `D:\cloakup\vendor\novnc`，用 `CLOAKUP_NOVNC_ROOT` 指过去（`browser_view.py:23` 已支持这个变量）。这算新增第三方组件，见 §9。
- 这些文件在发布签名里：上线后要按 §6 手动发布一次（本来迁移后就要重新验收）。

### 5.3 浏览器资料目录（profiles）
- Linux 和 Windows 上的 Chromium 用不同方式加密 Cookie（Linux 是固定密钥，Windows 是 DPAPI），拷过去的登录状态读不出来，一定要重新登录。
- **我的选择：Windows 上用全新的资料目录**，旧的进冷备份。如果把旧目录拷过去，页面本地存储里的旧设备标识会和新指纹混在一起，信号更乱，不如干干净净地当作“新电脑登录”。目录结构（`profiles/boss`、`liepin`、`tasks`、`preflight`）由代码按需创建。

### 5.4 其他
- 新增依赖 **`tzdata`**（Windows 没有系统时区库，`ZoneInfo('Asia/Shanghai')` 会报错）。按项目规矩，加依赖要管理员同意，这里一并请示。
- `scripts/windows_up.py`（新增，对应 `docker_up.py --reuse-runtime`）：`git pull --ff-only` → 请启动器停下工作台（Windows 上运行中的进程锁着已加载的扩展模块，要先停再装）→ `uv pip sync requirements-windows.lock` + `uv pip install --no-deps -e .` → `schtasks /Run /TN cloakup-workbench`（实现时改，2026-12-04）。`CLAUDE.md`「常用命令」「补充说明」里的 Docker 命令换成 Windows 版本（`.venv\Scripts\python.exe`、日志直接读文件、只读演练不用 `docker cp`，直接在本机 `sys.path.insert`）。Docker 相关文件保留，用于回滚。
- 在 Windows 上跑一遍全量单测和 ruff，修掉平台相关的失败（如 `chmod(0o600)` 的断言、路径分隔符）。

### 5.5 配置导出／导入（新增 `scripts/export_config.py`、`scripts/import_config.py`）
- **导出**：在 Mac 的 app 容器里只读运行（拷进容器的方式见 CLAUDE.md「容器内读线上数据」）。按 §2 的白名单读出配置，写成一个 `cloakup-config-<日期>.json`，同时写出 `sha256`，并附一份清单（每类几份、每个岗位哪些字段）。不写库、不碰页面。
- **导入**：在 Windows 的空库上，通过 `storage.Database` 和 `cases` 的正常接口写入。不手写 SQL，不改主键。岗位的 `candidates` 置空，任务状态一律设为“管理员暂停”，`agent_release_id` 清空（迁移后重新发布）。可以重复运行：同一个配置包再导一次结果不变。导入后打印和导出清单相同格式的清单，两份逐项比对。
- 测试：用现有测试夹具构造“配置 + 过程数据混在一起”的岗位，断言导出包里没有白名单以外的字段，导入后能正常起草和验收。

### 5.6 老会话（2026-12-04 管理员决定不做专门处理）
不迁候选人记录。新库里系统把沟通列表里的会话当成第一次见：猎聘上最早一条是我方发出的会话按原有来源规则判为“管理员手动发起”、不接手；候选人主动发起的会话按正常流程回复（可能是迟到的回复）。曾实现过一套“老会话封存 + 只读演练”，管理员认为超出“只迁配置、适配 Windows”的范围，已撤掉。

## 6. 切换步骤（迁移当天）

时间选在执行时段外（原定周末；12-05 起两个平台每天都运行，改为 20:30 以后开始、次日 9:30 前做完）。前一天先确认 §4 和 §5 都已完成，Windows 上用空库跑通单测和 `api/health`。空库验证会让工作台在库里建默认文档，而导入只往空库导：验证完要删库重建（`DROP DATABASE cloakup WITH (FORCE)` 再 `CREATE DATABASE`），之后到导入前不再启动工作台（2026-12-04 更正）。操作手册见 `docs/windows-install.md`。

**A. Mac 上停机（只读收尾）**
1. 工作台里**管理员暂停**所有任务（BOSS、猎聘），管理员暂停不会被自动恢复。等执行器到安全点，确认没有正在发送的动作：只读查询 `action_operations` 里 `state in ('claimed','executing')` 应为 0 行（超过 10 分钟仍有就停下找维护方；与 `docs/windows-install.md` §2 步骤 1 一致，2026-12-04 更正）。
2. 导出凭据：从 `docker inspect` 读出 app 容器里的 `ANTHROPIC_*`、`CLOAKUP_MODEL`、`CLOAKUP_API_COMPAT`、`CLOAKBROWSER_LICENSE_KEY`、`LARK_*`，写进 `data/docker/runtime.env`（权限 600，不打印、不提交）。用 `scripts/export_runtime_env.py` 做这件事（容器停着也能读；为了在 Windows 上做切换前验证，可以提前导出）。
3. `docker compose stop app`。
4. 配置导出：app 已停，用 `docker compose run --rm --no-deps --entrypoint sh` 以 app 镜像起临时容器、挂上本机仓库运行 `scripts/export_config.py`（`DATABASE_URL` 用 `/run/secrets/postgres_password` 拼、指向 `db`），得到配置包（含排除名单）、`manifest.json` 和 SHA-256。确切命令见 `docs/windows-install.md`。
5. 冷备份（只备份，不迁）：整库 `pg_dump -Fc`、workspace-data 卷全部内容（约 41GB）、仓库 `data/`，存移动硬盘，算 SHA-256。
6. `docker compose stop db`。Mac 上的容器和卷**保留不删**，用于回滚。

**B. Windows 上恢复**
7. 拷入配置包和 `data\docker\` 凭据，核对 SHA-256。`data\docker\` 用 `icacls` 去掉继承，只给 `cloakup` 用户和管理员访问。
8. **先导入，再启动工作台**：在空库上直接运行 `scripts\import_config.py`（它自己建表，不需要先用启动器建表结构——原写法有误，2026-12-04 更正：工作台一启动就会写默认文档，导入会因库不空而拒绝）。比对导入清单与导出清单（只多 `migration_cutover`）。屏幕上打印的 `task:<编号>` 原首聊额度记下来备用。
9. 通过任务计划程序启动（`schtasks /Run /TN cloakup-workbench`；不在 SSH 里直接运行 `windows_run.py`，那样没有桌面），看 `data\logs\workbench-console-<日期>.log`，确认 `curl 127.0.0.1:8766/api/health` 正常，CloakBrowser 下载好 `windows-x64` 浏览器，许可校验通过。（许可是否绑定机器，要事先和 CloakBrowser 确认。）

**C. 重新登录与观察期**
10. 管理员通过 SSH 隧道打开工作台，在 `/browser/boss/` 和 `/browser/liepin/` 的画面里**手动扫码登录**（系统不替人登录）。
11. 按上线流程手动发布一次：`draft` → `test`（mode=validate）→ `publish`。发布记录没有迁，本来就要重新起草、验收。
12. **观察期：迁移后两个工作日内不首聊**，只做收件同步和回复。理由：换设备、可能换 IP、重新登录，和平台风险提示后的保守做法一致。实现结果：`import_config.py` 导入时就把每日首聊额度置 0，原值打印在屏幕上并记在 `migration_cutover/current.original_daily_new_limit`，不用另外关（2026-12-04 更正）。
13. 恢复任务（`action: resume`，第一轮只读，原有规则）。第一天盯 `data/logs`、日报和待办，并在执行浏览器里抽看几条会话的回复是否合适。
14. 观察期结束，没有异常就恢复首聊：只把导入时打印的 `task:<编号>` 原值，经工作台“岗位与首聊额度”里的“每日首聊总额”（岗位变更 `limit`）恢复；不要直接改任务配置（参考计划签名会过期，反而挡住首聊）。`case:*` 的值只作参考（2026-12-04 更正）。

**回滚**（观察期内任何时候都可以）：Windows 上管理员暂停 → 从工作台和日报记下 Windows 期间发过消息的会话交给管理员核对 → 停止启动器并禁用计划任务 → Mac 上 `docker compose start db app`。**任何时候只允许一台机器在运行。**

## 7. 上线后的运维

- **每天备份**：任务计划程序每晚（执行时段外）用 `pg_dump -Fc` 导出到另一块盘或网络盘，保留 14 份，并顺带打包 `data\artifacts`。单机无人值守，没有备份就没有退路。`data/backups` 现在由什么写入，实现时先查清，别重复。（查过：代码里没有任何地方写 `data/backups`，备份只靠这个计划任务 `cloakup-backup`，见 `docs/windows-install.md` §1.7。）
- **代码更新**：Mac 上开发、测试、提交、推送私有仓库 → SSH 到 Windows 运行 `scripts\windows_up.py` → 按原上线流程发布。“同一时间只有一个维护方”不变。
- **日志与分析**：路径不变（`data/logs`、`data/reports`、`data/analysis`），通过 SSH 读取。

## 8. 留给实现者决定的事

- VNC 服务端选 TightVNC 还是 UltraVNC。
- 启动器的重启上限和退避参数（遵守“有上限、用 pacing”）。
- 观察期关首聊具体用哪个现有开关。

## 9. 需要管理员确认的点

1. 新增依赖 `tzdata`，以及 noVNC 静态页面（与容器里同版本，放进 `vendor/`）。
2. Defender 为 `data` 和浏览器缓存目录加排除项。
3. Windows 上用全新浏览器资料目录、重新扫码登录（旧目录只备份）。
4. 观察期两个工作日不首聊（换了出口 IP 再加一天）。
5. 远程访问用 SSH 隧道，不开放局域网端口，不用 RDP。
6. VNC 能看到并操作整个桌面（靠本机监听、SSH 密钥、VNC 密码三层保护）。
7. 迁移前确认 CloakBrowser 许可能否用在新机器上。
8. 配置白名单（§2）：有没有漏掉、或多带了什么。
9. 老会话不做专门处理（§5.6，2026-12-04 管理员决定）。
10. 简历附件和候选人记录只进冷备份，新机器工作台里看不到。
