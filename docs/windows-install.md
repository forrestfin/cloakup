# 寻访工作台 Windows 专用机安装手册

本手册带你从一台**全新的 Windows 电脑**开始，一步步装到工作台能自己开机运行、能远程查看和维护为止。每一步都写了“怎么做”和“✅ 怎么确认做对了”，按顺序照做即可。

- 适用：无人值守的 Windows 专用机，**不能虚拟化**（没有 Docker Desktop、WSL2、Hyper-V），工作台直接装在系统上运行。
- **分发方式**（2026-12-04 管理员决定）：每台新机器都用**新的 BOSS／猎聘账号和新的岗位**，岗位信息不迁移。跨机器复用的只有**方案**：场景模板（如“BOSS · 候选人寻访”“猎聘 · 脱敏寻访”的通用策略、话术模板、规划提示词、通用执行参数）和它们的测试事实，随代码仓库分发，新机器第一次启动自动带上。
- 主线：第 1–8 章装好机器 → 第 9 章确认方案已自动带上、登录新账号、建岗位和任务、应用方案、上线。
- 附录 A 是一次性把 Mac 上现有账号的整套配置原样搬过来的做法，附录 B 是它的回滚；新机器分发用不到。
- 设计背景见 `docs/superpowers/specs/2026-12-03-windows-native-migration-design.md`。
- `docs/windows-deployment.md` 是 Docker Desktop + WSL2 的旧指引，专用机不能虚拟化，**不适用**。

---

## 目录

0. 约定（先读）
1. 开始前准备好的东西
2. 系统设置：账户、时区、自动登录、桌面常亮
3. 远程访问：SSH（不用 RDP）
4. 安装软件
5. 凭据与数据库
6. 开机自启：任务计划程序
7. 每晚备份
8. 首次启动与验收
9. 方案、建岗位和任务、上线
10. 日常运维
11. 常见问题
12. 速查表
- 附录 A. 从 Mac 一次性迁移整套配置（同一账号原样搬过来）
- 附录 B. 回滚到 Mac（只适用于附录 A）

---

## 0. 约定（先读）

- **两个账户**：`cloakup` 是运行工作台的本地普通用户（不是管理员）；另有一个本机管理员账户。标了 **【管理员】** 的步骤用管理员账户做（或在 `cloakup` 里右键“以管理员身份运行”后输入管理员密码）；没标的一律用 `cloakup` 用户做。
- **目录**：仓库 `D:\cloakup`，运行数据 `D:\cloakup\data`。机器没有 D 盘就用 `C:\cloakup`，下文所有 `D:\cloakup` 一起换掉。
- **命令行**：没有特别说明的命令都在 **cmd**（命令提示符）里运行；标了 PowerShell 的在 PowerShell 里运行。SSH 登录后默认就是 cmd。
- **每次打开命令行先运行这三行**（进入仓库、让中文按 UTF-8 显示和读写）：
  ```bat
  cd /d D:\cloakup
  chcp 65001
  set PYTHONUTF8=1
  ```
- **同一个 BOSS／猎聘账号任何时候只能在一台机器上运行**。不同机器用不同账号可以同时运行，但都占用 CloakBrowser 许可席位，许可数量要够。
- **端口**：工作台 `127.0.0.1:8766`，只在本机监听，远程一律走 SSH 隧道。
- **浏览器在专用机桌面上直接操作**（2026-12-09 管理员：Windows 上不需要 VNC；VNC 画面只在回滚到 Docker 时有）：执行浏览器就在专用机桌面上，左侧是 BOSS 窗口、右侧是猎聘窗口。要人操作（扫码登录、验证码等）时，在机器前直接操作，或用远程工具连上这块桌面操作；远程工具不限，但不能让桌面锁屏或换会话（§2.2、§3）。工作台的待办和提示也会写“在专用机桌面上左侧的BOSS浏览器窗口里操作”（猎聘是“右侧的猎聘浏览器窗口”）。
- 系统**不替人登录、不填验证码**；扫码登录、数据库密码、自动登录密码都由管理员自己输入。

---

## 1. 开始前准备好的东西

- [ ] **电脑**（一台跑 BOSS、猎聘各一个账号；依据 2026-12 Mac 线上实测：工作台约 2GB 内存、两个浏览器 2–3GB、数据库约 0.5GB，工作台常占 1 个 CPU 核）：

  | 项目 | 最低 | 建议 |
  |---|---|---|
  | 系统 | Windows 10/11 **专业版**（或 Windows Server），64 位（家庭版没有组策略，关不掉锁屏） | 同左 |
  | CPU | 4 核 8 线程 | 6 核以上（i5-12400、R5 5600 这一级） |
  | 内存 | 16GB | **32GB** |
  | 系统盘 | NVMe 固态 512GB | **NVMe 固态 1TB** |
  | 显卡 | 集成显卡，但必须能经 HDMI 或 DP 输出 **3840×2160** | 同左 |
  | 网络 | 有线，出口 IP 稳定（带宽 10Mbps 就够） | 固定宽带 |

  磁盘：数据库每天约多 60–80MB；模型调用和隔离验收的过程目录由工作台自动只保留最近 7 天（`cloakup/process_dirs.py`，启动时一次、之后每天一次），长期占用约几十 GB。
- [ ] **BIOS**：打开“来电自动开机”（AC Power Recovery／Restore on AC Power Loss = On），停电后机器自己开机、自动登录、工作台自己起来。建议再接一台小型 **UPS**，避免断电损坏数据库或浏览器资料。
- [ ] **4K HDMI 假负载**（dummy plug），没接显示器时用。两个浏览器窗口并排需要 3840×2160 的桌面。
- [ ] **网络**：出网 IP 稳定（有线、固定宽带）。新账号、新设备头几天最容易触发平台风控，上线后要放慢（§9.6）。
- [ ] **管理员自己的电脑**：装有 SSH 客户端（Mac、Windows 10 以上都自带），已生成 SSH 密钥（`ssh-keygen -t ed25519`），知道公钥文件 `~/.ssh/id_ed25519.pub` 在哪。
- [ ] **要远程操作浏览器的话**，选好一个远程控制工具：连上的是 `cloakup` 正在用的那块桌面（不另开会话），断开后桌面不锁屏、不黑屏。RDP 不满足这一条，实在要用按 §3 的做法。只在机器前操作就不用准备。
- [ ] **私有代码仓库**的访问方式（建议给这台机器配一个只读的部署密钥）和线上用的分支名。
- [ ] **CloakBrowser 许可**：向 CloakBrowser 确认许可是否绑定机器、能同时用几个浏览器（每台机器两个：BOSS、猎聘）；不够的话先办好，否则浏览器起不来。
- [ ] **这台机器要用的 BOSS／猎聘新账号**（扫码登录用的手机在手边），以及要上线的岗位资料（招呼语主句和最多 2 句备用句、已确认事实、FAQ、必须项）。
- 方案不用另外准备：调好的场景模板以代码仓库为准（`cloakup\schemes\default.json`），工作台启动时自动同步（§9.1）。
- [ ] **模型网关凭据**：网关地址、令牌（或 API Key）、模型名。
- [ ] **飞书凭据**（可选）：`LARK_APP_ID`、`LARK_APP_SECRET`，用于待办提醒和把平台日报发给管理员（§9.6）。应用要有以机器人身份发消息（`im:message:send_as_bot`）和按邮箱查用户的权限，收件人在应用的可用范围内。不用飞书也能运行，日报只存在本机。
- [ ] **备份盘**：另一块硬盘或网络盘，至少 500GB、建议 1TB，每晚备份用（§7；数据库每份约 1.5GB 且在增长，保留 14 份，另加简历附件）。
- [ ] Sysinternals **Autologon**（微软官网下载，`Autologon64.exe`）。

---

## 2. 系统设置：账户、时区、自动登录、桌面常亮

### 2.1 账户与时区

- [ ] 【管理员】时区设为北京时间：
  ```bat
  tzutil /s "China Standard Time"
  tzutil /g
  ```
  ✅ 第二行显示 `China Standard Time`。
- [ ] 【管理员】新建本地普通用户 `cloakup`：设置 → 账户 → 其他用户 → 添加账户 → “我没有这个人的登录信息” → “添加一个没有 Microsoft 账户的用户”。账户类型保持“标准用户”，密码由管理员设置并保管。
- [ ] 【管理员】用 **Autologon** 设置开机自动登录 `cloakup`：运行 `Autologon64.exe`，Username 填 `cloakup`，Domain 保持本机名，Password 由管理员输入，点 **Enable**（Autologon 会加密保存密码）。
- [ ] 重启一次。
  ✅ 开机后直接进入 `cloakup` 的桌面，不停在登录界面。

### 2.2 让桌面一直“可见”（关键）

浏览器窗口一旦被锁屏、最小化或被别的窗口完全盖住，页面就进入“后台”状态，读取会超时，“页面不可见”本身也是异常信号。所以：

- [ ] 【管理员】电源从不睡眠、从不休眠、从不关显示器：
  ```bat
  powercfg /change standby-timeout-ac 0
  powercfg /change hibernate-timeout-ac 0
  powercfg /change monitor-timeout-ac 0
  powercfg /hibernate off
  ```
- [ ] 屏幕保护程序设为“无”（设置 → 个性化 → 锁屏界面 → 屏幕保护程序）。
- [ ] 关闭动态锁；“如果你离开，Windows 应在何时要求你重新登录”选“从不”（设置 → 账户 → 登录选项）。
- [ ] 【管理员】组策略关闭锁屏：运行 `gpedit.msc` → 计算机配置 → 管理模板 → 控制面板 → 个性化 → “不显示锁屏”设为“已启用”。同一编辑器里，计算机配置 → Windows 设置 → 安全设置 → 本地策略 → 安全选项 → “交互式登录: 计算机不活动限制”保持“未定义”或 0。
- [ ] 插上 **4K HDMI 假负载**。在 `cloakup` 桌面：设置 → 系统 → 屏幕，分辨率 **3840×2160**，缩放 **100%**。
  ✅ 工作台启动后，BOSS 浏览器窗口在左上 `(0,0)`、猎聘在 `(1440,0)`，各 **1440×1000**，并排不重叠，也不压任务栏（在 §8 验收）。这台机器上不要再开别的程序窗口。
  这两个窗口就是管理员操作执行浏览器的地方（扫码登录、处理验证码、按待办代点等）：左侧 BOSS、右侧猎聘。操作完让窗口留在原位，不要最小化、拖动或关掉；不要用别的浏览器打开 BOSS、猎聘。
- [ ] 默认终端设为 **“Windows 控制台主机”**：`cloakup` 桌面 → 设置 → 系统 → 面向开发人员（有的版本叫“开发者选项”）→ 终端 → 选“Windows 控制台主机”。Windows 10 和较早的 Windows 11 没有这一项，本来就是控制台主机，跳过。不要用 Windows Terminal。

---

## 3. 远程访问：SSH（不用 RDP）

- [ ] 【管理员】安装并启动 OpenSSH Server（PowerShell，以管理员身份）：
  ```powershell
  Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
  Set-Service -Name sshd -StartupType Automatic
  Start-Service sshd
  ```
- [ ] 把管理员（以及维护方）的 SSH **公钥**放进 `C:\Users\cloakup\.ssh\authorized_keys`（每行一个；`.ssh` 文件夹不存在就新建）。
- [ ] 【管理员】只允许密钥登录：用记事本（以管理员身份）打开 `C:\ProgramData\ssh\sshd_config`，确认或改成下面两行（行首不能有 `#`），保存后重启服务：
  ```text
  PubkeyAuthentication yes
  PasswordAuthentication no
  ```
  ```powershell
  Restart-Service sshd
  ```
- [ ] 【管理员】防火墙只放行管理员的来源 IP（PowerShell，以管理员身份；`<管理员IP>` 换成实际地址，多个用逗号分开）：
  ```powershell
  Set-NetFirewallRule -Name OpenSSH-Server-In-TCP -RemoteAddress <管理员IP>
  ```
- [ ] 在管理员自己的电脑上试：
  ```bash
  ssh -L 8766:127.0.0.1:8766 cloakup@<机器地址>
  ```
  ✅ 不用输密码就登录，看到 `cloakup@...` 的 cmd 提示符。以后打开工作台都靠这条隧道（浏览器窗口不经隧道，在桌面上看，见下面两条）：隧道开着时，在自己电脑的浏览器打开 `http://127.0.0.1:8766`。（自己电脑上的 8766 端口不能被别的程序占用。）
- [ ] **不要用 RDP（远程桌面）**：RDP 会接管 `cloakup` 的桌面，断开后桌面锁定或没有显示，浏览器立刻进入“后台”。实在要用 RDP：
  1. 只用 `cloakup` 账户登录 RDP（用别的账户会把 `cloakup` 的桌面挤掉）。
  2. 事先在 `cloakup` 桌面上新建文本文件，改名为 `回到控制台.bat`，内容：
     ```bat
     @echo off
     for /f "tokens=3" %%i in ('query session ^| findstr /b ">"') do %windir%\System32\tscon.exe %%i /dest:console
     ```
  3. 用完 RDP **不要点“断开”**，而是右键 `回到控制台.bat` → “以管理员身份运行”。RDP 窗口自己断开，桌面回到假负载显示器上、保持解锁。
  4. 回来后（在机器前或经远程工具）确认两个浏览器窗口还在原位；乱了就按 §10.1 重启一次工作台（重启时会重新摆好窗口）。
- [ ] **远程操作桌面**（要远程扫码登录、处理验证码时）：用 §1 选好的远程控制工具连上 `cloakup` 的桌面，在左侧 BOSS 窗口／右侧猎聘窗口里操作。工具要满足：连上的是当前控制台桌面、不另开会话；断开后桌面保持解锁、有显示（不要选“断开后锁定桌面／注销”之类的选项）。用完断开后，确认（或下次连上时确认）两个窗口还在原位。

---

## 4. 安装软件

### 4.1 Git 与 uv

- [ ] 【管理员】安装 Git：
  ```bat
  winget install --id Git.Git -e
  ```
- [ ] 在 `cloakup` 的命令行里：
  ```bat
  git config --global core.autocrlf false
  winget install --id astral-sh.uv -e
  ```
  装完**关掉命令行重新打开**。
  ✅ `git --version`、`uv --version` 都能显示版本号。

### 4.2 取代码、建 Python 环境

- [ ] 取代码（`<私有仓库地址>`、`<线上分支>` 按实际填写）：
  ```bat
  git clone <私有仓库地址> D:\cloakup
  cd /d D:\cloakup
  git checkout <线上分支>
  ```
- [ ] 建 Python 3.12 环境并安装依赖（**不用 `uv sync`**：仓库没有 `uv.lock`，Windows 用专门的 `requirements-windows.lock`）：
  ```bat
  cd /d D:\cloakup
  uv venv --python 3.12
  uv pip sync requirements-windows.lock
  uv pip install --no-deps -e .
  ```
  ✅ `.venv\Scripts\python.exe --version` 显示 `Python 3.12.x`。

### 4.3 PostgreSQL 17

- [ ] 【管理员】下载 EDB 的 PostgreSQL 17 安装包安装：超级用户 `postgres` 的密码由管理员自己设、自己保管；端口 `5432`；不装 Stack Builder。装好后服务 `postgresql-x64-17` 默认开机自启。
- [ ] 【管理员】只监听本机：用记事本（以管理员身份）打开 `C:\Program Files\PostgreSQL\17\data\postgresql.conf`，把 `listen_addresses` 改成（行首不能有 `#`）：
  ```text
  listen_addresses = 'localhost'
  ```
  然后重启服务并检查：
  ```bat
  net stop postgresql-x64-17
  net start postgresql-x64-17
  netstat -ano | findstr :5432
  ```
  ✅ 只看到 `127.0.0.1:5432` 和 `[::1]:5432`，没有 `0.0.0.0:5432`。

数据库用户和库在 §5.2 建（要先有密码文件）。

### 4.4 杀毒排除项与 Windows 更新

- [ ] 【管理员】Windows Defender 排除工作台数据和浏览器缓存目录（避免扫描时锁住文件、误隔离浏览器程序；这会降低这两个目录的防护，已由管理员确认）。PowerShell，以管理员身份：
  ```powershell
  Add-MpPreference -ExclusionPath 'D:\cloakup\data'
  Add-MpPreference -ExclusionPath 'C:\Users\cloakup\.cloakbrowser'
  Get-MpPreference | Select-Object -ExpandProperty ExclusionPath
  ```
  ✅ 最后一条列出这两个目录。
- [ ] 【管理员】Windows 更新：设置 → Windows 更新 → 高级选项 → 使用时段，手动设为 8:00–24:00（覆盖执行时段：BOSS、猎聘每天 9:30–12:00、13:30–20:00，代码里的上限，任务配置只能更严；20:30 生成平台日报），自动重启只会落在夜里。重启后机器自动登录、工作台自己起来（第一轮只读）。

---

## 5. 凭据与数据库

凭据只放在 `D:\cloakup\data\docker\`（`data\` 不进 git），不打印、不提交。文件如下：

| 文件 | 内容 | 必需 |
|---|---|---|
| `postgres-password` | 数据库用户 `cloakup` 的密码（一行） | 是 |
| `runtime.env` | 模型网关、模型名、CloakBrowser 许可等（`键=值`，每行一个） | 是 |
| `lark.env` | 飞书 `LARK_APP_ID`、`LARK_APP_SECRET` | 否 |
| `ops.env` | 日报上传的令牌 `CLOAKUP_OPS_TOKEN`（做法见 `ops/README.md`） | 否 |

先建目录：
```bat
mkdir D:\cloakup\data\docker
```

按 §5.1 写好凭据，再做 §5.2、§5.3。（附录 A 一次性迁移时，凭据从 Mac 导出，见附录 A。）

### 5.1 写凭据文件

- [ ] 生成数据库密码（PowerShell，`cloakup` 用户；密码不显示在屏幕上）：
  ```powershell
  $b = New-Object byte[] 32
  [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  $pw = [Convert]::ToBase64String($b).TrimEnd('=').Replace('+','-').Replace('/','_')
  Set-Content -Path D:\cloakup\data\docker\postgres-password -Value $pw -Encoding ascii -NoNewline
  Remove-Variable pw, b
  ```
- [ ] 用记事本新建 `D:\cloakup\data\docker\runtime.env`（另存为时编码选 UTF-8，文件名不要带 `.txt`），按实际填写：
  ```text
  ANTHROPIC_BASE_URL=<模型网关地址>
  ANTHROPIC_AUTH_TOKEN=<网关令牌>
  CLOAKUP_MODEL=<模型名>
  CLOAKUP_API_COMPAT=auto
  CLOAKBROWSER_LICENSE_KEY=<CloakBrowser 许可>
  ```
  网关给的是 API Key 而不是令牌时，把 `ANTHROPIC_AUTH_TOKEN` 一行换成 `ANTHROPIC_API_KEY=<API Key>`。以 `#` 开头的行是注释；值为空的行会被忽略。
- [ ] 用飞书的话，同样新建 `D:\cloakup\data\docker\lark.env`：
  ```text
  LARK_APP_ID=<应用 ID>
  LARK_APP_SECRET=<应用密钥>
  ```

### 5.2 建数据库用户和库

- [ ] 用记事本打开 `D:\cloakup\data\docker\postgres-password`，复制里面的密码。然后：
  ```bat
  "C:\Program Files\PostgreSQL\17\bin\psql.exe" -h 127.0.0.1 -U postgres
  ```
  输入 `postgres` 的密码后，在 `postgres=#` 提示符下逐行输入（`\password` 会让你输两次密码，粘贴刚才复制的那个）：
  ```sql
  CREATE ROLE cloakup LOGIN;
  \password cloakup
  CREATE DATABASE cloakup OWNER cloakup ENCODING 'UTF8' TEMPLATE template0;
  \q
  ```
  ✅ 用新密码能登录：`"C:\Program Files\PostgreSQL\17\bin\psql.exe" -h 127.0.0.1 -U cloakup -d cloakup -c "select 1;"`，输入密码后显示 `1`。数据表不用手工建：配置导入和工作台都会自己建表。

### 5.3 收紧凭据目录权限

- [ ] 【管理员】去掉继承，只给 `cloakup` 和管理员组访问（`*S-1-5-32-544` 是本机 Administrators 组）：
  ```bat
  icacls D:\cloakup\data\docker /inheritance:r /grant:r "cloakup:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F"
  icacls D:\cloakup\data\docker
  ```
  ✅ 第二条只列出 `cloakup` 和 `BUILTIN\Administrators`。

---

## 6. 开机自启：任务计划程序

工作台由启动器 `scripts\windows_run.py` 托管，启动器由任务计划程序在 `cloakup` 登录时运行。**不能做成 Windows 服务**：服务没有桌面，有头浏览器开不出窗口。

启动器会：读 `data\docker\` 里的凭据拼出数据库连接；启动前清掉浏览器上次留下的锁文件；工作台意外退出后等一会儿自动重启，1 小时内满 5 次就停下并生成待办；收到停止请求时让工作台正常收尾。

### 6.1 创建任务 `cloakup-workbench`

用 **`cloakup` 用户**（不要用管理员账户）创建，这样 `cloakup` 自己（包括 SSH 里运行的更新脚本）才能运行和查看它：

1. 开始菜单搜“任务计划程序”打开，右侧点 **“创建任务…”**（不是“创建基本任务”）。
2. **常规**：名称 `cloakup-workbench`；运行账户显示 `cloakup`；选 **“只在用户登录时运行”**（**不要**选“不管用户是否登录都要运行”：那样会在没有桌面的后台运行，浏览器开不出窗口，停机信号也送不到）；不勾“使用最高权限运行”。
3. **触发器** → 新建：开始任务选 **“登录时”**，“特定用户”= `cloakup`，勾“已启用”；不设延迟、重复、到期。
4. **操作** → 新建：启动程序。
   - 程序或脚本：`D:\cloakup\.venv\Scripts\python.exe`（**必须是 `python.exe`，不能用 `pythonw.exe`**：启动器要有控制台窗口，才能让工作台正常收尾）
   - 添加参数：`scripts\windows_run.py`
   - 起始于：`D:\cloakup`
5. **条件**：全部取消勾选（空闲、交流电源、唤醒、网络）。
6. **设置**：
   - 勾“允许按需运行任务”。
   - **不勾**“如果任务失败，按以下频率重新启动”（启动器自己管重启）。
   - **不勾**“如果任务运行时间超过以下时间，停止任务”（默认 3 天，必须取消，否则 3 天后启动器被强行结束）。
   - “如果此任务已经运行，以下规则适用”选 **“请勿启动新实例”**。
7. 确定。然后在 `cloakup` 的命令行里：
   ```bat
   schtasks /Query /TN cloakup-workbench /V /FO LIST
   ```
   ✅ 能看到任务，“登录模式”为“仅交互式”。报“拒绝访问”或找不到任务，说明不是用 `cloakup` 建的，删掉重建。

### 6.2 把启动器的控制台窗口固定在浏览器右边（第一次启动后做一次）

每次开机、Windows 更新重启或运行更新脚本后，启动器都会开一个黑色控制台窗口，默认出现在左上角，会盖住 BOSS 浏览器。第一次启动后（§8.2），在专用机桌面上（在机器前或经远程工具）：

1. 右键控制台窗口标题栏 → **属性** → **布局** 页。
2. 取消勾选 **“由系统定位窗口”**，“窗口位置”设为 左 = `2900`、上 = `0`（浏览器占用 x 0–2880、y 0–1000，右边是空的）；窗口大小保持默认。
3. 点“确定”。系统按窗口标题记住这个位置，以后每次都出现在这里。

最小化它可以，但**不要关闭**（关掉就停掉了启动器和工作台）。不要为了隐藏窗口把任务改成 `cmd /c start /min ...` 之类：那样任务会立刻结束，“请勿启动新实例”就挡不住第二个启动器。工作台自己的输出写在 `data\logs\workbench-console-<日期>.log`。

---

## 7. 每晚备份

备份放到**另一块盘或网络盘**（下面以 `E:\cloakup-backup` 为例）。

- [ ] 生成数据库密码文件（PowerShell，`cloakup` 用户；密码不出现在任何命令行里）：
  ```powershell
  $pw = (Get-Content D:\cloakup\data\docker\postgres-password -Raw).Trim()
  Set-Content -Path D:\cloakup\data\docker\pgpass.conf -Value "127.0.0.1:5432:cloakup:cloakup:$pw" -Encoding ascii -NoNewline
  Remove-Variable pw
  ```
- [ ] 用记事本新建 `C:\Users\cloakup\cloakup-backup.ps1`（`$pgdump` 按实际安装路径核对；`$dest` 换成实际的备份盘）：
  ```powershell
  $ErrorActionPreference = 'Stop'
  $dest   = 'E:\cloakup-backup'
  $pgdump = 'C:\Program Files\PostgreSQL\17\bin\pg_dump.exe'
  $env:PGPASSFILE = 'D:\cloakup\data\docker\pgpass.conf'
  $stamp  = Get-Date -Format 'yyyyMMdd-HHmmss'
  New-Item -ItemType Directory -Force -Path $dest | Out-Null
  & $pgdump -h 127.0.0.1 -p 5432 -U cloakup -d cloakup -w -Fc -f "$dest\cloakup-$stamp.dump"
  if ($LASTEXITCODE -ne 0) { Remove-Item -Force -ErrorAction SilentlyContinue "$dest\cloakup-$stamp.dump"; "$stamp pg_dump FAILED exit=$LASTEXITCODE" | Add-Content "$dest\backup.log"; exit 1 }
  if (Test-Path 'D:\cloakup\data\artifacts') {
    tar.exe -cf "$dest\artifacts-$stamp.tar" -C 'D:\cloakup\data' artifacts
    if ($LASTEXITCODE -ne 0) { Remove-Item -Force -ErrorAction SilentlyContinue "$dest\artifacts-$stamp.tar"; "$stamp artifacts tar FAILED exit=$LASTEXITCODE" | Add-Content "$dest\backup.log"; exit 1 }
  }
  foreach ($pattern in 'cloakup-*.dump', 'artifacts-*.tar') {
    Get-ChildItem $dest -Filter $pattern | Sort-Object Name -Descending | Select-Object -Skip 14 | Remove-Item -Force
  }
  "$stamp OK" | Add-Content "$dest\backup.log"
  ```
  每晚一份数据库和一份 `data\artifacts`（简历附件），各保留最近 14 份；失败时删掉这次写了一半的文件，不删旧备份。
- [ ] 建计划任务（`cloakup` 的 cmd；每天 03:00，在执行时段外）并立刻试跑一次：
  ```bat
  schtasks /Create /TN cloakup-backup /SC DAILY /ST 03:00 /IT /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\Users\cloakup\cloakup-backup.ps1"
  schtasks /Run /TN cloakup-backup
  ```
  ✅ 过一两分钟，`E:\cloakup-backup\backup.log` 最后一行是 `OK`，目录里有 `cloakup-<时间>.dump`。
- [ ] 以后每周看一眼 `backup.log`，最后一行不是 `OK` 就找维护方。

---

## 8. 首次启动与验收

这一章只验证机器本身，先不登录平台账号（登录放在 §9）。工作台启动时会自动同步代码仓库里的方案（§9.1）。

### 8.1 跑单元测试

```bat
.venv\Scripts\python.exe -m pytest tests -q
```
✅ 最后一行是 `N passed`，没有 `failed`。有失败就把输出交给维护方，先不要继续。

### 8.2 启动工作台

**一律通过任务计划程序启动**（在 SSH 里直接运行 `windows_run.py` 的话，工作台会跑在没有桌面的 SSH 会话里，浏览器开不出窗口）：
```bat
schtasks /Run /TN cloakup-workbench
curl.exe http://127.0.0.1:8766/api/health
```
启动要几十秒，`curl` 没有回应就等一会儿再试。
✅ `curl` 返回一段 JSON；`data\launcher\running` 文件存在。然后按 §6.2 固定控制台窗口位置。

### 8.3 打开工作台和浏览器

- [ ] 在自己电脑上开 SSH 隧道（§3），浏览器打开 `http://127.0.0.1:8766`。
  ✅ 看到工作台页面。
- [ ] 左侧“执行环境” → “账号与浏览器”页：
  - BOSS：点 **“启动并连接浏览器”**；
  - 猎聘：在猎聘那一块点 **“打开浏览器”**。
  - 这一步先**不要**点“登录 / 连接账号”或“登录”，登录放在 §9.3。
  - 窗口里显示**没登录的登录页／扫码页**是正常的。
  - 如果提示许可**席位／数量已满**（seat、capacity 之类）：别的机器上的浏览器占着 CloakBrowser 席位，**不是安装失败**；确认许可数量（§1）。
- [ ] 看桌面：在机器前或经远程工具（§3）看专用机桌面。
  ✅ BOSS 窗口在左 `(0,0)`、猎聘在 `(1440,0)`，各 1440×1000，不重叠；控制台窗口在它们右边。
- [ ] 看日志：`type data\logs\workbench-console-<日期>.log`
  ✅ 第一次打开浏览器时 CloakBrowser 下载了 `windows-x64` 浏览器，没有下载或许可报错。
- [ ] 看浏览器隔离：`type data\profiles\boss\.cloakbrowser-seed` 和 `type data\profiles\liepin\.cloakbrowser-seed`。
  ✅ 两个文件都在、数字不同；待办里没有“浏览器指纹相同”“共用了资料目录”之类（§10.6）。

### 8.4 停止、重启、断电恢复

- [ ] 按 §10.1 正常停止工作台。
  ✅ `data\launcher\running` 消失；`data\logs\workbench-console-<日期>.log` 末尾没有报错堆栈；`data\logs\state-<日期>.jsonl` 里有一条 `"step": "stopped"` 的启动器记录。
- [ ] `schtasks /Run /TN cloakup-workbench` 启动回来。
- [ ] 重启机器。
  ✅ 自动登录 → 控制台窗口出现在右边 → 几分钟内 `curl.exe http://127.0.0.1:8766/api/health` 正常。
- [ ] 每一项结果记到 `data\analysis\<日期>-windows-verify.md`。

---

## 9. 方案、建岗位和任务、上线

以下都在工作台里做：开 SSH 隧道（§3），在自己电脑的浏览器打开 `http://127.0.0.1:8766`。工作台已经在 §8 启动过，没在运行就 `schtasks /Run /TN cloakup-workbench`。菜单与按钮的完整对照见 `docs/workbench-map.md`。

### 9.1 方案：以代码仓库为准，自动同步

- 每个网站 + 场景只有**一份**方案（场景模板），调好的方案放在代码仓库 `cloakup\schemes\default.json`，以它为准（2026-12-04 管理员决定）。
- 这台机器默认**跟随仓库**（启动器默认 `CLOAKUP_SCHEME_SOURCE=0`）：工作台每次启动都把本机方案同步成仓库里的版本（没变的不动，变了的换进去并留历史），第一次启动自然也就带上了。这台机器上**不能修改或新建方案**，“高级 → 场景模板”页面会说明原因。
- 只有负责调方案的那一台（目前是 Mac）设为方案机器：它不被仓库覆盖。Windows 机器要当方案机器，就在 `data\docker\runtime.env` 里加一行 `CLOAKUP_SCHEME_SOURCE=1`。

- [ ] 工作台“高级 → 场景模板”。
  ✅ 能看到“BOSS · 候选人寻访”和“猎聘 · 脱敏寻访”，页面上有“这台机器的方案以代码仓库为准”的说明。

### 9.2 方案怎么更新

1. 在方案机器上调好方案，写出默认方案并提交、推送：
   - Mac（Docker）：`docker compose run --rm --no-deps -T --entrypoint sh -v "$PWD:/src" app -c 'export DATABASE_URL="postgresql+psycopg://cloakup:$(cat /run/secrets/postgres_password)@db:5432/cloakup"; cd /src && python scripts/export_scheme.py --default --root /data'`
   - Windows 方案机器：`.venv\Scripts\python.exe scripts\export_scheme.py --default`
2. 各台机器更新代码（§10.2）。工作台重启时自动同步成新方案。
3. 方案里有发给候选人的话术和提示词，**系统不会自动用到任务上**。同步后，待办里会出现“××方案有更新，N 个任务待应用”，写明改了哪些部分。核对原文后，到“高级 → 场景模板”打开这份方案 → “应用到任务” → 点 **“应用到全部待更新任务”**：系统先暂停其中运行中的任务、等安全点，隔离验收通过后发布并恢复；没通过的保持原版本。全部用上后待办自动关闭。

### 9.3 登录这台机器的新账号

- [ ] “执行环境” → “账号与浏览器”：BOSS 点“登录 / 连接账号”、猎聘点“登录”。然后在专用机桌面上（在机器前或经远程工具，§3）左侧的 BOSS 窗口、右侧的猎聘窗口里**手动扫码登录**。系统不替人登录、不填验证码。
- [ ] “执行环境” → “健康检查”页签 → “快速测试”。
  ✅ 数据库、数据目录、模型、浏览器各项都通过；不通过的点“重试未通过项”，仍不通过就看提示或交给维护方。

### 9.4 建岗位和任务

- [ ] **加岗位**：BOSS 在菜单“岗位” → “新增岗位” → “刷新岗位列表”（从 BOSS 读取新账号正在发布的职位）→ 勾选后绑定；猎聘的岗位在任务里从猎聘正在发布的职位建立，按页面提示操作。
- [ ] 在每个岗位里填**招呼语、已确认事实、FAQ、必须项**（岗位信息不迁移，每台机器按自己的岗位填）。岗位维护（刷新岗位列表、绑定职位、读 JD）不受执行时段限制，晚上也能做；收件、回复、首聊只在执行时段内。
- [ ] **招呼语要先放到平台上**（系统只核对、选用，新岗位不替你写）：
  - BOSS：把岗位的招呼语主句**手动粘贴**到 BOSS 的“按职位设置招呼语”里，首聊前系统会读回核对。岗位页“备用招呼语”可再填最多 2 句：填了以后系统每天在主句和备用句里随机取一句，首聊前写到 BOSS 上这个职位并读回核对（一天最多改写一次）。
  - 猎聘：主句和备用句都要先在猎聘的打招呼语设置里**预存同样的原文**（一字不差），再填进岗位（主句对不上时系统会改用开聊弹窗里默认选中的那一句并记下原文，但最好一致）；系统每次首聊在里面选一句，同一位候选人始终是同一句。弹窗里找不到某句备用句时，这一句停用并生成待办，岗位照常首聊。
  - 招呼语里不能有联系方式（网址、微信、邮箱、电话）。
- [ ] **建任务**：菜单“任务” → 新建任务，“业务场景”从下拉框选（BOSS、猎聘都是“候选人寻访与跟进”），加入岗位，设置执行时间；“每日首聊总额”先设为 **0**（§9.6）。任务先保持暂停。

### 9.5 把方案应用到任务（自动验收并发布）

- [ ] 建好任务后，待办里会出现“××方案有更新，N 个任务待应用”（新任务还没用上方案）。菜单“高级 → 场景模板”，选中“BOSS · 候选人寻访”或“猎聘 · 脱敏寻访” → “应用到任务” → 点 **“应用到全部待更新任务”**（也可以在下面勾选具体任务应用，任务须是暂停的）。
- [ ] 系统会对每个任务自动起草 → 隔离验收 → 通过后发布，并记下任务用的是哪一版方案。
  ✅ 应用记录里每个任务显示“已应用”。验收没通过的，任务保持原样，按报告修改后再应用。
- [ ] 在任务页右上角点“继续”，开始运行。

### 9.6 上线头几天

- **先放慢**：新账号、新设备最容易触发平台风控。前两个工作日“每日首聊总额”保持 0，只收件和回复；没有异常，再在任务页“岗位与首聊额度 → 每日首聊总额”调上去、点“保存总额”。系统的首聊额度本身也会从最低一级起步、逐级上调。
- **停机恢复验证**（第一天做一次）：在执行器正在同步时运行 `.venv\Scripts\python.exe scripts\windows_up.py`（更新方式的停机会自动恢复；按 §10.1 手动停止的不会，见那一节）。
  ✅ 任务自动恢复；`data\logs\error-<日期>.jsonl` 在停机之后没有新的失败记录；待办里没有新增条目。任何一项不符合就暂停任务，把现象交给维护方。
- **盯日志**：第一天看日志、日报和待办，重点看风险提示、读取超时和编码报错：
  ```bat
  findstr /i "risk_flash risk_notice untyped_error_fallback UnicodeDecodeError gbk" data\logs\*-<日期>.jsonl
  ```
- **节奏每天不一样，属正常**：每个平台每天开工比 9:30／13:30 晚 3–20 分钟、收工比 12:00／20:00 早 0–15 分钟；每天的首聊上限是当前级别值的 85%–100%；读沟通列表的间隔和连续工作时长也每天浮动。刚到 9:30 没动静不用处理。
- **日报上传**（可选，默认关闭）：把不含候选人信息的日报数据每晚传到一个私有仓库，由仓库归并问题、发现漏报。做法见 `ops/README.md`；令牌写在 `data\docker\ops.env`。
- **平台日报**：每个平台每天 20:30 后生成一份（程序错误与中断、业务漏斗、机器人特征分析），存 `data\reports\<日期>-<平台>.md` 和 `.html`；停机错过的，下次启动后补生成（最多补 3 天）。看过一两份、确认内容合适后，可打开用飞书自动发送（默认不发；需要 §5.1 的 `lark.env`）。设置存在本机库里，工作台页面上还没有入口，在 `cloakup` 的 cmd 里（先运行 §0 的三行）把收件人换成实际的飞书邮箱后运行：
  ```bat
  .venv\Scripts\python.exe -c "import json,urllib.request as u;b='http://127.0.0.1:8766';t=json.loads(u.urlopen(b+'/api/state').read(),strict=False)['token'];print(u.urlopen(u.Request(b+'/api/platform-reports/settings',json.dumps({'recipient':'<收件人飞书邮箱>','enabled':True}).encode(),{'Content-Type':'application/json','X-Cloakup-Token':t})).read().decode())"
  ```
  ✅ 打印的内容里 `enabled` 为 `true`、收件人正确。只自动发打开当天及以后的报告；要关掉把 `True` 换成 `False` 再运行一次；发送多次失败会生成待办。

### 9.7 一个网站只有一份方案

- 新建任务时，“业务场景”只能从下拉框里选（这个网站已有的场景），不能随手填新名字；工作台也不会再按任务自动另生成一份方案。要新增场景，只能在方案机器的“高级 → 场景模板”里明确新建。
- 如果某个网站出现了两份方案，可以在方案机器上合并（`POST /api/scenarios/<来源方案>/merge_preview` 先看会改什么，确认后 `.../merge`；由维护方操作）：目标方案换成来源方案的内容，任务随草案改到目标场景、隔离验收、发布，再删掉来源方案。

---

## 10. 日常运维

所有命令在 `cloakup` 的 cmd 里运行，先运行 §0 的三行。

### 10.1 启动、停止、看状态

- **启动**（始终通过任务计划程序）：
  ```bat
  schtasks /Run /TN cloakup-workbench
  ```
  **只用这一种方式启动。** 不要在 AI 助手（Claude Code、WorkBuddy 等）的后台任务、SSH 会话或临时打开的命令行里直接运行 `pg_ctl … start`、`scripts\windows_run.py` 或 `python -m cloakup web`：这样启动的进程归那个会话所有，会话结束或上下文压缩时会被一起结束，工作台没有任何报错就停了（2026-12-20，issue #36）。让助手启动时，也只让它运行上面这条 `schtasks /Run`。数据库由 Windows 服务 `postgresql-x64-17` 启动（§4.3），不要手动 `pg_ctl start`。`sc query postgresql-x64-17` 提示服务不存在（便携版 Postgres 没有服务）时，先停掉工作台和手动启动的数据库，再由管理员在 Postgres 的 `bin` 目录运行 `pg_ctl register -N postgresql-x64-17 -D <数据目录> -S auto`，然后 `net start postgresql-x64-17`。
  如果现在的工作台是用别的方式启动的（包括仓库外的 `start-windows.bat`）：先按下面“正常停止”停掉，确认 `running` 已消失，再用这条命令启动，不要两个一起跑。
- **正常停止**（启动器让工作台收尾，最多等 30 秒，然后自己退出）：
  ```bat
  type nul > data\launcher\stop
  dir data\launcher
  ```
  等到 `dir` 里 `running` 和 `stop` 都没有了，就停好了。如果写 `stop` 之前 `running` 就不存在，说明启动器本来没在运行：直接 `del data\launcher\stop`（留着的话，下次启动会当作人工停机，任务保持暂停）。
  **这样停下算人工停机**：再启动后，之前在运行的、正等系统自动恢复的任务（BOSS、猎聘都是）都保持暂停，并生成待办“人工停机后任务保持暂停”，要在任务页点“继续”才运行。不管谁、用什么方式启动服务都一样，包括之后再运行 `windows_up.py`。直接结束进程、关机认不出是人工停机，仍会自动恢复；要确保不恢复，请先在任务页点“暂停”。
- **看状态**：`curl.exe http://127.0.0.1:8766/api/health`；`schtasks /Query /TN cloakup-workbench`；`data\launcher\running` 存在表示启动器在运行。
- 尽量不要在任务计划程序里点“结束”：那是强杀，工作台来不及收尾。只在正常停止不起作用时用；用了之后检查有没有残留的进程（`tasklist /fi "imagename eq python.exe"`），有就结束掉，再删掉 `data\launcher\running`，然后正常启动。

### 10.2 更新代码

Mac 上开发、测试、提交、推送私有仓库；然后在**执行时段外**（20:30 以后或 9:30 以前）SSH 到 Windows 更新。时段内更新会中断任务，重启后 BOSS 先跑一轮只读核验、占用页面操作预算；几处改动尽量攒在一起更新一次：
```bat
cd /d D:\cloakup
.venv\Scripts\python.exe scripts\windows_up.py
```
它依次：拉代码（`git pull --ff-only`）→ 请启动器停下工作台 → 装依赖（`uv pip sync requirements-windows.lock`、`uv pip install --no-deps -e .`）→ 重新运行 `cloakup-workbench`。每一步失败都会说明停在哪一步、工作台现在是什么状态、怎么重试。
- 提示启动器 60 秒内没有响应时：在任务计划程序里看 `cloakup-workbench`，还在运行就先结束它；已经不在运行（之前被强行结束过）就删掉残留标记，再重新运行：
  ```bat
  del data\launcher\running
  .venv\Scripts\python.exe scripts\windows_up.py
  ```
- 更新脚本自己发出的停止请求写明是更新，重启后任务照旧自动恢复；更新之前已经人工停机的，任务仍保持暂停。
- **更新浏览器**：执行浏览器不会自己更新版本（`CLOAKBROWSER_AUTO_UPDATE` 默认 `false`；要改回自动更新，在 `data\docker\runtime.env` 写 `CLOAKBROWSER_AUTO_UPDATE=true`）。浏览器的安全更新不要长期不做，建议每月一次、在执行时段外：先停止工作台（上面的“正常停止”），再运行下面的命令，然后启动工作台、点“继续”。每次启动用的版本记在 `data\logs\state-<日期>.jsonl` 的 `browser_started`。
  ```bat
  .venv\Scripts\python.exe -m cloakbrowser update
  ```
- 更新之后按上线流程发布（只改了执行代码、发布内容没变时系统会自动起草、验收、发布并恢复）。

### 10.3 日志与分析

直接读文件（SSH 进来读，或 Claude Code 经 SSH 读）：
- 结构化日志 `data\logs\<event|state|action|model|error>-<日期>.jsonl`
- 工作台控制台输出 `data\logs\workbench-console-<日期>.log`（启动阶段的报错在这里；保留 14 天）
- 日报 `data\reports\<日期>.md`；平台日报 `data\reports\<日期>-<boss|liepin>.md|html`（§9.6）；分析结论 `data\analysis\`
- 模型调用和隔离验收的过程目录（`data\harness\runtimes`、`data\harness\calls`、`data\agent-lab`、`data\scenario-simulation`）由工作台自动只留 7 天，清理记在 `state` 日志 `process_dirs_pruned`；不用手动删
- 部署目录不在系统盘（如 `D:\cloakup`）时，harness 运行目录（`harness\runtimes`）放在 `%LOCALAPPDATA%\cloakup\harness\runtimes`，不在 `data\` 下（12-20 issue #52）；调用记录仍在 `data\harness\calls`；清理同样覆盖。要换位置设环境变量 `CLOAKUP_HARNESS_RUNTIME_ROOT`

### 10.4 待办“工作台多次意外退出，启动器已停止自动重启”

工作台 1 小时内意外退出 5 次，启动器停了，期间没有操作网站。看 `data\logs\error-<日期>.jsonl` 和 `workbench-console-<日期>.log` 找原因（看不懂就交给维护方），处理后运行 `schtasks /Run /TN cloakup-workbench`。工作台连续正常运行约 10 分钟后，这条待办自动关闭。

### 10.5 停电、Windows 更新重启之后

开机 → 自动登录 `cloakup` → 任务计划程序运行 `cloakup-workbench` → 工作台起来，原先在运行的任务自动核验后恢复（第一轮只读）。管理员暂停的、平台风险提示暂停的任务不会自动恢复。开机 10 分钟后 `curl.exe http://127.0.0.1:8766/api/health` 仍没有回应，就看 `data\logs\workbench-console-<日期>.log`。

### 10.6 浏览器隔离：每个平台一份资料

BOSS、猎聘的执行浏览器各用自己的资料目录（登录状态、缓存都在里面）：`data\profiles\boss`、`data\profiles\liepin`。每个目录里有一个指纹种子文件 `.cloakbrowser-seed`，决定这个浏览器在网站看来是哪一台设备；新目录第一次启动时由系统写好，保证和其他平台的不一样，已有的种子系统从不改动（改了等于换了一台设备）。

- **不要**复制、互换或共用这两个目录（包括建链接、把一个放进另一个里面、拿一个平台的资料去“恢复”另一个平台）：两个平台会被看成同一台设备。
- 每次启动某个平台的浏览器前，系统都会检查它的资料目录和其他平台不是同一个、不互相包含、指纹种子不相同。查出问题就**不启动**这个平台的浏览器、不打开网页、不改种子和资料；这个平台运行中的任务按页面问题暂停，**不会自动恢复**；生成一条待办，写明是哪两个目录、怎么处理：
  - **指纹相同**（多半是复制出来的）：只删掉后来才配置的那个平台的资料目录，另一个保留，**不要两个都删**；然后在工作台重新打开这个平台的浏览器、扫码登录。
  - **目录共用或互相包含**：把这个平台的资料目录改回独立的目录（例如去掉链接），不要删另一个平台正在用的目录；然后重新打开浏览器、扫码登录。
  - **目录读不了**：先查权限、有没有别的程序（另开的浏览器、杀毒、同步软件）占着它，再重新打开浏览器；仍然读不了，最后才删掉这个目录、重新扫码登录。
  - 处理完在任务页点 **“继续”** 恢复被暂停的任务。下一次启动校验通过后，待办自动关闭。
- 每次检查出问题都记在 `data\logs\state-<日期>.jsonl`（`"type": "browser_isolation"`）。

---

---

## 11. 常见问题

| 现象 | 原因与处理 |
|---|---|
| `uv`／`git` 提示“不是内部或外部命令” | 装完没重新打开命令行。关掉重开；仍不行就重新登录 `cloakup`。 |
| `uv pip sync` 失败、提示找不到 Python 3.12 | 先运行 `uv python install 3.12`，再重做 §4.2。 |
| `curl.exe http://127.0.0.1:8766/api/health` 一直没回应 | 看 `data\logs\workbench-console-<日期>.log` 末尾的报错。常见：`找不到 ...postgres-password`（§5 没做完）；数据库连不上（PostgreSQL 服务没起来：`net start postgresql-x64-17`，或密码和 §5.3 设的不一致）。 |
| `password authentication failed for user "cloakup"` | `postgres-password` 和数据库里的密码不一致。按 §5.2 用 `\password cloakup` 重新设成文件里的那个。 |
| 浏览器打不开，日志提示许可／席位 | 许可无效或席位被别的机器占着。迁移时先停 Mac；仍不行找 CloakBrowser 确认许可。 |
| 远程工具连上后是锁屏、黑屏，或看不到浏览器窗口 | 机器被锁屏、RDP 断开过，或远程工具断开时锁定了桌面（§2.2、§3）。解锁后按 §10.1 重启一次工作台，重新摆好窗口。 |
| 待办“××浏览器和其他平台共用了资料目录”“××和××的浏览器指纹相同”“××浏览器资料目录读不了”，对应任务暂停 | 两个平台的浏览器资料被复制、互换或共用了，或资料目录读不了。按 §10.6 和待办里写的步骤处理。 |
| 浏览器窗口叠在一起、被控制台盖住 | 分辨率不是 3840×2160 或缩放不是 100%（§2.2）；控制台位置没固定（§6.2）。改好后重启一次工作台。 |
| 读取频繁超时、页面像“卡住” | 桌面被锁屏、窗口被最小化或被盖住。检查 §2.2 的每一项，到专用机桌面上（在机器前或经远程工具）看是否正常。 |
| 日志或页面里中文乱码 | 命令行没运行 §0 的三行；用记事本存的 `runtime.env` 不是 UTF-8。 |
| 工作台过一阵就没了，日志里没有报错 | 多半是从 AI 助手的后台任务或 SSH 会话里启动的，会话结束时被一起结束。改用 `schtasks /Run /TN cloakup-workbench`（§10.1）。 |
| `schtasks /Run` 提示“拒绝访问”或找不到任务 | 任务不是用 `cloakup` 建的，删掉后按 §6.1 用 `cloakup` 重建。 |
| `schtasks /Run` 失败、任务显示“已禁用” | 附录 A 或回滚时禁用过：`schtasks /Change /TN cloakup-workbench /ENABLE`。 |
| 启动后任务都是暂停，待办写“人工停机后任务保持暂停” | 上次是用 `data\launcher\stop` 停的（§10.1）。确认可以继续后在任务页点“继续”。 |
| 导入配置提示库不空 | （附录 A）工作台在导入前启动过。按附录 A 清空数据库后重新导入。 |
| 隔离验收全部失败，`data\agent-lab\<验收>\harness\calls\*\cloakup-trace.json` 里是 `TransportClosedError: DeepSeek Harness runtime stdout closed`、`gateway_requests=0` | Harness SDK（`deepseek-harness` 0.2.2rc2）的 Windows 运行程序找不到原生模块 `koffi.node`（它按打包机器上的绝对路径找，wheel 里也没带）。12-11 现场：手动从 npm 取 `@koromix/koffi-win32-x64@3.1.1`，把 `win32_x64\koffi.node` 放进 `.venv` 里 `deepseek_harness_runtime\runtime\win-x64\` 下对应位置，**重启一次工作台**后通过。同一文件里有 `gateway_errors` 时，那是本机桥接口记下的上游失败原因（12-11 起），按原因处理。 |
| 部署在 D: 盘，隔离验收全部失败（0／N），`cloakup-trace.json` 里 `RuntimeError: Harness未正常完成`、`gateway_requests=0`，运行事件里是 `The specified module could not be found. \\?\D:\snapshot\...\koffi.node` | 打包的 harness 运行时按运行目录所在盘的 `\snapshot` 解析 `koffi.node`，运行目录在 D: 盘就加载失败。12-20 起（issue #52）运行目录不在系统盘时自动放到 `%LOCALAPPDATA%\cloakup\harness`；仍失败就设 `CLOAKUP_HARNESS_RUNTIME_ROOT` 指到 C: 盘上的目录，重启工作台。 |
| 备份 `backup.log` 最后一行是 FAILED | 看同一行的退出码；常见是备份盘没接上或 `pgpass.conf` 没生成（§7）。 |

仍解决不了：把 `data\logs\error-<日期>.jsonl`、`workbench-console-<日期>.log` 和现象描述交给维护方。

---

## 12. 速查表

| 项目 | 值 |
|---|---|
| 仓库／运行数据 | `D:\cloakup`／`D:\cloakup\data` |
| Python | `D:\cloakup\.venv\Scripts\python.exe`（3.12，uv 建） |
| 安装依赖 | `uv pip sync requirements-windows.lock` + `uv pip install --no-deps -e .` |
| 工作台 | `127.0.0.1:8766`（远程：`ssh -L 8766:127.0.0.1:8766 cloakup@<机器地址>`） |
| 浏览器窗口 | 专用机桌面上：BOSS 在左 `(0,0)`、猎聘在右 `(1440,0)`，各 1440×1000；在机器前或经远程工具操作 |
| 浏览器资料 | `data\profiles\boss`、`data\profiles\liepin`，各有自己的指纹种子；不复制、不互换、不共用（§10.6） |
| 数据库 | PostgreSQL 17，`127.0.0.1:5432`，库和用户都是 `cloakup` |
| 计划任务 | `cloakup-workbench`（登录时，只在用户登录时运行）、`cloakup-backup`（每天 03:00） |
| 凭据 | `data\docker\postgres-password`、`runtime.env`、`lark.env`、`pgpass.conf` |
| 启动器标记 | `data\launcher\running`（在运行）、`stop`（停止请求，内容 `update` 表示更新脚本发的）、`manual_stop.json`（人工停机，下次启动后任务保持暂停）、`halted.json`（停止自动重启） |
| 停止／启动 | `type nul > data\launcher\stop`／`schtasks /Run /TN cloakup-workbench` |
| 更新 | `.venv\Scripts\python.exe scripts\windows_up.py` |
| 方案 | 以仓库 `cloakup\schemes\default.json` 为准，启动时自动同步（`CLOAKUP_SCHEME_SOURCE=0`，Windows 默认）；方案机器设 `=1`，用 `scripts\export_scheme.py --default` 写出后提交推送；同步后按待办“应用到全部待更新任务” |
| 一次性整套迁移 | 附录 A：`scripts/export_config.py`（Mac）／`scripts\import_config.py`（Windows，空库） |

---

## 附录 A. 从 Mac 一次性迁移整套配置（同一账号原样搬过来）

只在要把 Mac 上**现有账号和岗位**原样搬到这台机器时用（会带上岗位、任务、参考计划、场景模板等配置，不带候选人和运行记录）。新机器分发用第 9 章，不用这一节。在执行时段外做（两个平台每天都运行，到 20:00 收工；20:30 以后开始，第二天 9:30 前做完）。

**凭据**：从 Mac 导出，代替 §5.1 手写：

- [ ] 在 **Mac** 上（只读 app 容器的环境变量，容器停着也能读，不影响线上）：
  ```bash
  cd <Mac 上的仓库目录>
  .venv/bin/python scripts/export_runtime_env.py
  shasum -a 256 data/docker/postgres-password data/docker/runtime.env data/docker/lark.env
  ```
  它写出 `data/docker/runtime.env`（权限 600），屏幕上只列键名，不显示值。文件已存在时不会覆盖：确认要重导，先删掉旧文件再运行。没有 `lark.env` 的话下面就不拷它。
- [ ] 拷到 Windows（也可以用 U 盘）：
  ```bash
  scp data/docker/postgres-password data/docker/runtime.env data/docker/lark.env cloakup@<机器地址>:D:/cloakup/data/docker/
  ```
  报路径错误的话，把目标写成 `cloakup@<机器地址>:/D:/cloakup/data/docker/` 再试。
- [ ] 在 Windows 上核对 SHA-256，和 Mac 上打印的逐个对比：
  ```bat
  certutil -hashfile data\docker\postgres-password SHA256
  certutil -hashfile data\docker\runtime.env SHA256
  certutil -hashfile data\docker\lark.env SHA256
  ```
  ✅ 三个值都和 Mac 上的一致。


**验收完清空数据库**：做完第 8 章后，导入前必须清空：

工作台一启动就会在库里建默认文档，而配置导入只往空库导：

- [ ] 按 §10.1 停止工作台，确认 `data\launcher\running` 已经没有了，然后：
  ```bat
  "C:\Program Files\PostgreSQL\17\bin\psql.exe" -h 127.0.0.1 -U postgres -c "DROP DATABASE cloakup WITH (FORCE);" -c "CREATE DATABASE cloakup OWNER cloakup ENCODING 'UTF8' TEMPLATE template0;"
  ```
  输入 `postgres` 的密码。
- [ ] 禁用计划任务，免得重启机器后又把工作台带起来、往空库里写东西：
  ```bat
  schtasks /Change /TN cloakup-workbench /DISABLE
  ```
  到切换当天导入配置之前**不要再启动工作台**。禁用期间 `schtasks /Run` 会失败，这是预期的。不小心启动了，就停掉再清一次库。


**切换步骤**

第 8 章做的时候 **Mac 仍是线上**：不要在 Windows 上登录 BOSS 或猎聘。前一天确认第 1–8 章都已完成、第 8 章的验收都通过、数据库已经清空。


**Mac 上停机（只读收尾）**

1. 在 Mac 工作台里把所有任务（BOSS、猎聘）都设为**管理员暂停**，等状态都显示已暂停。确认没有正在发送的动作（只读查询，结果应为 0 行；有行就等几分钟再查，超过 10 分钟仍有就停下来找维护方）：
   ```bash
   cd <Mac 上的仓库目录>
   docker compose exec -T db psql -U cloakup -d cloakup -c "select state, count(*) from action_operations where state in ('claimed','executing') group by state;"
   ```
2. 凭据：§5.1 导出后没改过就跳过；改过就删掉 Mac 上的 `data/docker/runtime.env`，重新运行 `.venv/bin/python scripts/export_runtime_env.py`，按附录 A 开头的步骤重新拷贝和核对。
3. 停掉工作台容器：
   ```bash
   docker compose stop app
   ```
4. 导出配置（用 app 镜像起一个临时容器，只读数据库；不开浏览器、不碰页面）：
   ```bash
   mkdir -p data/migration
   docker compose run --rm --no-deps -T --entrypoint sh -v "$PWD:/src:ro" -v "$PWD/data/migration:/out" app -c 'export DATABASE_URL="postgresql+psycopg://cloakup:$(cat /run/secrets/postgres_password)@db:5432/cloakup"; python /src/scripts/export_config.py /out --root /data'
   ls data/migration
   ```
   数据库密码只含字母、数字、`-`、`_`，直接拼进 `DATABASE_URL` 即可。
   ✅ 得到 `cloakup-config-<时间>.json`、同名 `.sha256` 和 `manifest.json`；屏幕上打印每类配置各几条，抄进切换记录。
5. 冷备份（只备份，不迁；`<移动硬盘>` 换成实际挂载名）：
   ```bash
   B=/Volumes/<移动硬盘>/cloakup-backup-$(date +%Y%m%d)
   mkdir -p "$B"
   docker compose exec -T db pg_dump -U cloakup -Fc cloakup > "$B/cloakup.dump"
   docker compose run --rm --no-deps -T --entrypoint tar -v "$B:/backup" app cf /backup/workspace-data.tar -C /data .
   tar cf "$B/repo-data.tar" data
   (cd "$B" && shasum -a 256 * > SHA256SUMS)
   ```
6. 停掉数据库：
   ```bash
   docker compose stop db
   ```
   Mac 上的容器和卷**保留不删**（不要 `docker compose down`，更不要删卷），回滚要用。

**Windows 上导入**

7. 把配置包拷到 Windows：
   ```bash
   scp -r data/migration cloakup@<机器地址>:D:/cloakup/data/
   ```
   凭据按步骤 2 重新导出过的，再核对一次 SHA-256（附录 A 开头）。
8. **先导入，再启动工作台**。确认工作台没在运行（`data\launcher\running` 不存在、`curl.exe http://127.0.0.1:8766/api/health` 没有回应），且数据库是上面清空过的。然后：
   ```bat
   .venv\Scripts\python.exe scripts\import_config.py data\migration\cloakup-config-<时间>.json > data\migration\import-output.txt
   type data\migration\import-output.txt
   ```
   - 导入脚本自己建表、核对 `.sha256`；对不上、库不空、或已导入过另一个包都会拒绝，什么也不写。
   - 输出末尾“观察期结束后，在工作台「岗位与首聊额度 → 每日首聊总额」恢复为：”下面列出各任务原来的每日首聊额度（`task:<编号> = <数字>`）。**把这几行抄进切换记录**，观察期后要用。“仅供参考，不要手动改”下面 `case:` 开头的几行不用恢复。
   - 导入后所有任务是“管理员暂停”，每日首聊额度为 0。
   - 比对导入和导出清单：
     ```bat
     .venv\Scripts\python.exe -c "import json;a=json.load(open(r'data\migration\manifest.json',encoding='utf-8'));b=json.JSONDecoder().raw_decode(open(r'data\migration\import-output.txt',encoding='utf-8').read())[0];print('kind export import');[print(k,len(a.get(k,{})),len(b.get(k,{}))) for k in sorted(set(a)|set(b))];print('id mismatch:',[(k,i) for k in a for i in sorted(set(a[k])^set(b.get(k,{})))])"
     ```
     ✅ 只多一类 `migration_cutover`，最后一行 `id mismatch: []`。
9. 启用计划任务并启动工作台：
   ```bat
   schtasks /Change /TN cloakup-workbench /ENABLE
   schtasks /Run /TN cloakup-workbench
   curl.exe http://127.0.0.1:8766/api/health
   ```
   ✅ `curl` 返回 JSON；工作台里能看到迁过来的任务和岗位；CloakBrowser 许可正常（Mac 停了，席位已空出）。
   平台日报的收件人和自动发送开关不随配置迁移，要用飞书发送的话按 §9.6 重新设置一次。

**登录、发布、观察**

10. 开 SSH 隧道，打开 `http://127.0.0.1:8766`，打开执行浏览器，在专用机桌面上（在机器前或经远程工具，§3）左边的 BOSS 窗口里**手动扫码登录**；猎聘同样，在右边的猎聘窗口登录。
11. 给每个任务手动发布一次：起草 → 隔离验收（validate）→ 发布（发布记录没有迁，本来就要重新验收；流程同 CLAUDE.md「发布签名」）。
12. 恢复任务。恢复后的第一轮是只读的，之后按正常流程收件、回复；首聊额度是 0，不会首聊。
    - **停机恢复验证**：在执行器正在同步时运行 `.venv\Scripts\python.exe scripts\windows_up.py`（按 §10.1 手动停止的不会自动恢复）。
      ✅ 任务自动恢复；`data\logs\error-<日期>.jsonl` 在停机之后没有新的失败记录；待办里没有新增条目。任何一项不符合就暂停任务，记下现象交给维护方，需要时按附录 B 回滚。
    - 新库里没有候选人记录，系统把沟通列表里的会话当成第一次见到：猎聘上最早一条是我方发出的会话按原有规则判为“管理员手动发起”、不接手；候选人主动发起的会话按正常流程回复（可能是迟到的回复）。第一天在执行浏览器里抽看几条回复是否合适。
13. 第一天盯日志、日报和待办，重点看风险提示、读取超时和编码报错：
    ```bat
    findstr /i "risk_flash risk_notice untyped_error_fallback UnicodeDecodeError gbk" data\logs\*-<日期>.jsonl
    ```
14. **观察期**：两个工作日不首聊（出口 IP 和 Mac 不同的话再加一天），只做收件和回复。观察期结束、没有异常，恢复首聊额度：工作台任务页“岗位与首聊额度”里把“每日首聊总额”填成步骤 8 抄下的 `task:<编号>` 原值，点“保存总额”。**只用这个入口**，不要直接改任务配置里的每日新联系上限（那样参考计划签名会过期，首聊反而被挡住）。

---

## 附录 B. 回滚到 Mac（只适用于附录 A，观察期内随时可以）

**任何时候只允许一台机器在运行。** Windows 期间新发生的联系记录不导回 Mac。

1. Windows 工作台里把所有任务设为**管理员暂停**。
2. 在工作台和 `data\reports\<日期>.md` 日报里看 Windows 期间发过消息的会话，记下来交给管理员人工核对（Mac 上没有这些记录）。
3. 停止工作台，并禁用计划任务（否则机器一重启又会起来）：
   ```bat
   type nul > data\launcher\stop
   dir data\launcher
   schtasks /Change /TN cloakup-workbench /DISABLE
   ```
   ✅ `data\launcher\running` 已经没有，`curl.exe http://127.0.0.1:8766/api/health` 没有回应。写 `stop` 之前 `running` 就不存在的话，直接 `del data\launcher\stop`。
4. Mac 上：
   ```bash
   cd <Mac 上的仓库目录>
   docker compose start db app
   ```
   Mac 上是切换前的完整数据；任务在切换时已是管理员暂停，管理员核对过第 2 步的清单后再恢复。平台可能因为 Windows 上登录过而要求在 Mac 上重新扫码登录。
5. Windows 正常运行 2 周后，由管理员决定是否删掉 Mac 上的 Docker 卷。冷备份长期保留。
