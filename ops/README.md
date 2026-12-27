# 日报仓库的安装与使用

每台机器的工作台每晚 20:30 后把不含候选人信息的日报数据传到一个私有仓库；仓库里的定时流程每晚 23:00 把它们归并成 issue：同一种问题一张单，没交日报会提醒，修好并验证后自动关单。

## 安装（只做一次）

1. 在 GitHub 新建一个**私有**仓库，勾选“Add a README file”（空仓库不能直接上传文件），保持 Issues 打开。
2. 把本目录的 `ledger.py` 复制到新仓库根目录，把 `workflow.yml` 复制为新仓库的 `.github/workflows/ledger.yml`。
3. 在 GitHub 的 Settings → Developer settings → Fine-grained tokens 新建令牌：Repository access 只选这一个仓库；Permissions 只给 Contents 的 Read and write；设一个到期日，并在日历里记下。

本目录的脚本以后有更新时，重新复制一次即可。

## 每台机器

1. 新建 `data/docker/ops.env`，写一行 `CLOAKUP_OPS_TOKEN=<令牌>`。令牌只放在这里，不要发到聊天、issue 或提交里。
2. 重启工作台：Windows 运行 `.venv\Scripts\python.exe scripts\windows_up.py`；Mac + Docker 运行 `.venv/bin/python scripts/docker_up.py --reuse-runtime`。重启会中断正在运行的任务。
3. 打开工作台“执行环境”最下面的“日报上传”，填仓库（`账号/仓库名`）和机器名，保存。每台机器的名字必须不同，只用小写字母、数字和短横线，不要写人名或公司名。
4. 点“测试上传”，成功后勾选“每晚自动上传”再保存。
5. 确认数据正常后，停掉这台机器上原来另写的日报程序，免得重复。

## 日常

- 修好一个问题后，在 issue 里单独一行评论 `/fixed <提交号>`（至少 7 位）。代码上线并连续 3 个运行日没再出现就自动关单；没有评论的，要 7 个运行日。
- 机器不再使用，在它的漏报 issue 里评论 `/retire`；之后它再交日报会自动恢复检查。
- 平台风险提示和账号异常只由管理员关闭，再次出现会重新打开同一张单。
- 想先看会做什么：在新仓库的 Actions 里手动运行，或在本机设好 `GITHUB_TOKEN`、`GITHUB_REPOSITORY` 后运行 `python3 ledger.py --dry-run`。

## 换令牌

令牌快到期时新建一个，改 `ops.env` 并重启，再点一次“测试上传”；之前没传成的会自动补传。

## 分件重试、免报与巡检

更新私库的 ledger.py 和 .github/workflows/ledger.yml 后再更新客户端。正文发送成功后保存消息编号，附件重试沿用同收件人的正文回执。仓库按路径比较完整字节，已写入的相同内容不再提交。如果响应不明或发送中进程中止，自动重试停止，请人工核对飞书回执。仅明确可重试的失败自动补发。升级前无分件记录的任务请先核实。

- 在私库 Actions 的仓库变量 REPORT_EXEMPTIONS 中配置已审批的单日免报，例如 `["pc-1:boss:2026-12-27"]`。日期按上海时间。保留历史记录至少 90 天，提前删除可能重新触发缺报。未设置时无豁免。不要授予设备令牌变量管理权限。
- 隐私拦截只写入 `status/设备代号/日期-平台.json` 的 blocked 布尔值。使用随机代号。检查本机待办，修复并确认补交成功后人工关闭拦截单。拦截优先于免报。状态文件写入失败时会重试，未送达前仍可能显示缺报。
- 将 watchdog.py 复制到私库根目录，watchdog.yml 复制为 .github/workflows/watchdog.yml。上海时间 01:17 和 03:17 检查前晚 22 点以来默认分支 ledger.yml 的成功记录。缺少成功记录会创建当日告警并让检查失败。适用于计划运行的 23 点巡检，无法识别脚本内部误报成功。
- 如需覆盖 GitHub 自身停摆，在私库设置可选密钥 LEDGER_HEARTBEAT_URL，指向受信任的外部 HTTPS 心跳地址，另在外部设每日缺失告警。仅巡检成功时请求该地址。未配置时两套工作流仍共用 GitHub 故障域。不要在公开仓库配置此密钥。保护工作流及脚本，限制写入权限。
