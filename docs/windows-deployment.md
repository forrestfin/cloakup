# 在 Windows 上部署 Cloakup

> **旧指引**：本文是 Docker Desktop + WSL2 的方式，不适用于不能虚拟化的 Windows 专用机；专用机请按 `docs/windows-install.md`。

本文给拿到这套应用、要在 Windows 电脑上运行的人看。整套应用跑在 Docker 里（工作台、两个执行浏览器、数据库都在容器内），Windows 只负责运行 Docker 和打开网页。

> 说明：本指引按现有部署方式（`compose.yaml`、`scripts/docker_up.py`）整理，尚未在 Windows 实机完整跑通过；第一次部署请按“验证”一节逐项确认。

## 一、推荐方式：Docker Desktop + WSL2（Ubuntu）

在 WSL2 的 Linux 环境里取代码、启动，和在 Mac／Linux 上完全一样，可以避开 Windows 的换行符、路径和 Python 版本问题。

### 1. 准备环境

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10 22H2 或 Windows 11，64 位（x86_64） |
| 内存 | 建议 16 GB；Docker 至少分到 8 GB（两个浏览器 + 数据库） |
| 磁盘 | 至少 20 GB 空闲（镜像约 3 GB，浏览器缓存与数据另算） |
| 网络 | 能访问 Docker Hub、PyPI、CloakBrowser 下载地址和模型网关 |

1. 以管理员身份打开 PowerShell，安装 WSL2 和 Ubuntu：
   ```powershell
   wsl --install -d Ubuntu
   ```
   按提示重启，首次进入 Ubuntu 时设置用户名和密码。
2. 安装 [Docker Desktop for Windows](https://www.docker.com/products/docker-desktop/)。安装后在 Settings 里确认：
   - General：勾选 “Use the WSL 2 based engine”；
   - Resources → WSL integration：打开 Ubuntu；
   - Resources（如有）：内存至少 8 GB。
3. 在 Ubuntu 终端里确认：
   ```bash
   docker version
   docker compose version
   python3 --version   # 3.10 及以上即可，只用来运行启动脚本
   git --version
   ```

### 2. 取代码

代码放在 WSL 自己的目录里（`~/` 下），不要放在 `/mnt/c/...`：放在 C 盘下会很慢，换行符也容易出问题。

```bash
cd ~
git clone https://github.com/forrestfin/cloakup.git
cd cloakup
```

### 3. 准备凭据

需要三类凭据。它们只通过环境变量或本机 `data/` 目录传入，不进代码仓库，也不写进镜像。

| 凭据 | 用途 | 怎么给 |
|---|---|---|
| CloakBrowser 授权 | 执行浏览器 | 首次启动时脚本提示输入（不回显、不落盘） |
| 模型网关 | Harness 决策、初筛、规划 | 环境变量 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN`（或 `ANTHROPIC_API_KEY`）、`CLOAKUP_MODEL` |
| 飞书（可选） | 待办和日报推送 | 写在 `data/docker/lark.env`：`LARK_APP_ID=...`、`LARK_APP_SECRET=...` |

模型凭据在启动前设置到当前终端，例如：

```bash
export ANTHROPIC_BASE_URL='https://你的网关地址'
export ANTHROPIC_AUTH_TOKEN='你的令牌'
export CLOAKUP_MODEL='你的模型名'
```

数据库密码不用准备：启动脚本第一次运行时会在 `data/docker/postgres-password` 自动生成。

### 4. 启动

```bash
python3 scripts/docker_up.py --license
```

第一次会构建镜像、下载浏览器，约 10–20 分钟。完成后：

- 工作台：<http://127.0.0.1:8766>
- BOSS 执行浏览器画面：<http://127.0.0.1:8766/browser/boss/vnc.html?autoconnect=1&resize=scale&path=browser/boss/websockify>
- 猎聘执行浏览器画面：把上面链接里两处 `boss` 换成 `liepin`

以上地址直接在 Windows 的浏览器里打开即可（Docker Desktop 会把容器端口转到 Windows 的本机地址）。画面默认只能看，要点击或输入，在链接末尾加 `&view_only=0`。工作台任务页上的“打开执行浏览器”按钮会自动带上对应平台的链接。

端口 8766 被占用时，启动前设置 `export CLOAKUP_PUBLIC_PORT=8767`，所有链接里的端口跟着换。

### 5. 首次使用

1. **环境检查**：工作台“执行环境 → 环境检查”运行一次“快速测试”，要求全部通过。
2. **登录平台**：打开 BOSS、猎聘各自的执行浏览器画面（可操作模式），在里面手动登录（BOSS 用 App 扫码）。系统不会替人登录。
3. **建岗位、建任务**：按工作台页面操作；任务启动前需要先建草案、跑隔离验收、发布。
4. **启动任务**：在任务页启动。执行时段、额度、休息都按系统内置规则，只能调得更严。

### 6. 日常更新

```bash
cd ~/cloakup
git pull
python3 scripts/docker_up.py --reuse-runtime
```

`--reuse-runtime` 会复用运行中容器里已有的凭据，不用重新输入。更新了执行代码之后，已发布的版本会失效：要在工作台对每个任务重新建草案、跑验收、发布，再恢复任务。

### 7. 停止、备份、迁移

- 停止：`docker compose stop`；再启动：`python3 scripts/docker_up.py --reuse-runtime`。
- **不要** `docker compose down -v`：`-v` 会删掉数据库和浏览器登录资料。
- 数据都在三个 Docker 卷里：`cloakup_postgres-data`（数据库）、`cloakup_workspace-data`（浏览器登录资料、简历文件等）、`cloakup_browser-cache`（浏览器程序）。日志和日报另外直接写在仓库的 `data/logs`、`data/reports`。
- 备份数据库：
  ```bash
  docker compose exec db pg_dump -U cloakup cloakup > backup-$(date +%F).sql
  ```

## 二、不用 WSL：直接在 Windows 里运行（不推荐）

可以运行，但下面几点必须先处理，否则容器会起不来或行为异常。

1. **换行符**：Git for Windows 默认把换行转成 CRLF，`docker/supervisord.conf` 进镜像后每行末尾会多一个 `\r`，屏幕、VNC 等程序的参数会被破坏。仓库里的 `.gitattributes` 已规定所有文本文件一律以 LF 检出，正常 clone 即可；如果你的 Git 版本很旧或拿到的是压缩包而不是 clone，取代码前再加一道保险：
   ```powershell
   git config --global core.autocrlf input
   ```
   可以用 `git ls-files --eol docker/supervisord.conf` 确认，结果里应是 `w/lf`。
2. **Python**：从 python.org 安装 Python 3.12，安装时勾选 “Add python.exe to PATH”。
3. **环境变量**用 PowerShell 写法：
   ```powershell
   $env:ANTHROPIC_BASE_URL = 'https://你的网关地址'
   $env:ANTHROPIC_AUTH_TOKEN = '你的令牌'
   $env:CLOAKUP_MODEL = '你的模型名'
   python scripts\docker_up.py --license
   ```
4. **代码目录**放在短路径下（如 `C:\cloakup`），避免中文和空格。

## 三、必须知道的限制

- **一个账号只在一台电脑上用**：猎聘只允许单机登录，同一账号装在两台电脑上会互相挤下线；BOSS 也不要多台同时登录同一账号。每台电脑用自己的招聘账号。
- **数据不随代码走**：新装的电脑从空数据库开始，岗位、任务、候选人记录、待办都要重新建立；浏览器登录资料也要在新电脑上重新登录。
- **执行时段按上海时间**：容器内部是 UTC，系统按上海时间判断执行时段；猎聘执行浏览器对网站报告北京时间，BOSS 暂时还是 UTC（正在核实后再改）。与 Windows 本机时区无关。
- **只在本机访问**：工作台和浏览器画面只监听 `127.0.0.1`，同一局域网里的其他电脑访问不到，这是有意的安全设计。需要远程查看，请用远程桌面登录这台 Windows 电脑。
- **电脑不要休眠**：系统在执行时段内持续运行，Windows 休眠或 Docker Desktop 退出时任务会中断（恢复后按规则先只读核对，不会重复发送）。在“电源和睡眠”里设为“从不”，并让 Docker Desktop 开机自启。
- **授权与费用**：CloakBrowser 授权、模型网关的用量各自计费，分发前确认授权允许在多台电脑上使用。

## 四、验证（第一次部署必做）

| 检查 | 期望 |
|---|---|
| `docker compose ps` | `db`、`app` 都是 `healthy` |
| `curl http://127.0.0.1:8766/api/health` | `{"status": "ok", "database": "postgresql"}` |
| `docker compose exec app sh -c 'ps -eo args \| grep -E "Xvfb\|x11vnc"'` | 看到 `Xvfb :99`、`Xvfb :100` 和两个 `x11vnc`，参数末尾没有乱码 |
| 打开两个执行浏览器画面链接 | 标签页标题分别是 `cloakup-browser:99`、`cloakup-browser:100` |
| 工作台“快速测试” | 全部通过 |

有任何一项不对，先看 `docker compose logs app` 的最后几十行。
