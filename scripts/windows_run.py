"""Windows 本机启动器：代替 docker/entrypoint.py + supervisord（任务计划程序 cloakup-workbench 运行本脚本）。

- 环境：读 data/docker/runtime.env、lark.env，按 postgres-password 拼出本机 Postgres 的 DATABASE_URL；凭据不进命令行。
- 启动前清掉浏览器资料目录里上次留下的单例锁（与 entrypoint 相同）。
- 工作台意外退出后按 pacing.jitter 退避再起；1 小时内满 5 次就停止自动重启，写 data/launcher/halted.json（工作台据此生成待办）；
  管理员手动重启后，工作台连续运行满 STABLE_SECONDS 才删掉它，待办随之自动关闭。
- 存在 data/launcher/stop 时，先发 CTRL_BREAK 让工作台正常收尾，最多等 30 秒再强杀，然后退出。
- 停止请求里写着 update 的是更新脚本（windows_up.py），重启后任务照旧自动恢复；其余都算人工停机（12-24 issue #86），写 data/launcher/manual_stop.json，
  工作台下次启动时让任务保持暂停，等管理员点“继续”。
"""
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:sys.path.insert(0, str(REPO))
from cloakup import logbook  # noqa: E402
from cloakup.pacing import jitter  # noqa: E402

PORT = '8766'
RESTART_LIMIT = 5          # 1 小时内最多意外退出这么多次，到了就停止自动重启
RESTART_WINDOW = 3600
BACKOFF_BASE, BACKOFF_CAP = 10, 300   # 第 n 次退出后约 10、20、40、80…秒（jitter 取右偏随机），封顶约 300 秒
POLL = 2                   # 子进程运行中、退避等待中每隔这么久看一次停止请求
STOP_TIMEOUT = 30
STABLE_SECONDS = 600       # 工作台连续运行满这么久才删掉上次的停止标记（待办随之关闭）
CONSOLE_KEEP_DAYS = 14     # 控制台输出文件保留天数
# 事件文字（daily_report.EVENT_RULES 按这些字样归到“工作台进程意外退出”）。
RESTART_MESSAGE = '工作台意外退出（退出码 {code}），启动器约 {delay} 秒后自动重启工作台（1 小时内第 {count}/{limit} 次），不需要处理'
HALTED_MESSAGE = '工作台 1 小时内意外退出 {count} 次（最近一次退出码 {code}），启动器已停止自动重启工作台；已生成待办，请管理员查看错误日志后在任务计划程序里手动运行 cloakup-workbench'
UPDATE_REQUEST = 'update'  # windows_up.py 写在 stop 里的内容
MANUAL_STOP_MESSAGE = '收到人工停机请求，启动器已停止工作台并退出；下次启动后任务保持暂停，需要管理员在任务页点“继续”'
STOPPED_MESSAGE = '收到停止请求，启动器已停止工作台并退出（更新脚本会重新运行任务计划程序里的 cloakup-workbench），不需要处理'
LOCK_NAMES = ('SingletonLock', 'SingletonCookie', 'SingletonSocket')
# 调用方环境里这些键是空值时去掉，避免空值盖住 runtime.env（与 docker/entrypoint.py 一致）。
OPTIONAL_SECRETS = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'CLOAKBROWSER_LICENSE_KEY')


def _read_env_file(path: Path) -> dict[str, str]:
    values = {}
    if not path.exists():return values
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip()
    return values


def load_env(root: Path) -> dict[str, str]:
    """工作台进程的环境变量（只返回要加上的部分）；值为空的不放进去。"""
    folder = root / 'data' / 'docker'
    values = {**_read_env_file(folder / 'runtime.env'), **_read_env_file(folder / 'lark.env')}
    values.update({k: v for k, v in _read_env_file(folder / 'ops.env').items() if k == 'CLOAKUP_OPS_TOKEN'})  # 12-26 日报上传的令牌：这个文件只认这一项
    password = folder / 'postgres-password'
    if not password.exists():raise SystemExit('找不到 ' + str(password) + '：没有数据库密码，工作台无法连接本机 Postgres。请先按迁移文档建好数据库并放入密码文件，再运行启动器。')
    values.setdefault('CLOAKUP_SCHEME_SOURCE', '0')  # 12-04：Windows 机器默认跟随仓库里的方案；调方案的那台在 runtime.env 写 CLOAKUP_SCHEME_SOURCE=1
    if not (os.environ.get('CLOAKBROWSER_AUTO_UPDATE') or values.get('CLOAKBROWSER_AUTO_UPDATE')):values['CLOAKBROWSER_AUTO_UPDATE'] = 'false'  # 12-24：浏览器不自己更新版本，由管理员安排（手册 §10.2）；已显式设置的值优先
    values['DATABASE_URL'] = 'postgresql+psycopg://cloakup:' + quote(password.read_text(encoding='utf-8').strip(), safe='') + '@127.0.0.1:5432/cloakup'
    values.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8', CLOAKUP_BIND_HOST='127.0.0.1', CLOAKUP_PUBLIC_PORT=PORT)  # 12-09 Windows 上不提供 VNC 画面：不再设 noVNC 目录和 VNC 端口
    return {k: v for k, v in values.items() if v}


def clear_profile_locks(root: Path) -> int:
    """浏览器资料目录里上次没正常退出留下的单例锁会让新浏览器起不来；启动器在任何浏览器启动前清掉。"""
    count = 0
    for name in LOCK_NAMES:
        for path in (root / 'data' / 'profiles').rglob(name):
            if path.is_symlink() or path.exists():path.unlink(missing_ok=True);count += 1
    return count


def stop_child(proc, *, timeout=STOP_TIMEOUT) -> None:
    """发 CTRL_BREAK（工作台按 SIGBREAK 走 manager.close() 正常收尾），等不到就强杀。"""
    try:proc.send_signal(getattr(signal, 'CTRL_BREAK_EVENT', signal.SIGTERM))
    except OSError:pass
    try:proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill();proc.wait()


def _paths(root: Path):
    folder = root / 'data' / 'launcher'
    return folder, folder / 'halted.json', folder / 'stop'


def stop_file_requested(root: Path) -> bool:
    return _paths(root)[2].exists()


def take_stop_request(root: Path) -> bool:
    """处理掉停止请求；人工停机的先留下 manual_stop.json（工作台启动时读、处理完删）。返回是不是人工停机。"""
    folder, _, stop = _paths(root)
    if not stop.exists():return False
    try:manual = stop.read_text(encoding='utf-8', errors='replace').strip() != UPDATE_REQUEST
    except OSError:manual = True
    if manual:(folder / 'manual_stop.json').write_text(json.dumps({'at': time.time()}), encoding='utf-8')
    stop.unlink(missing_ok=True)
    return manual


def console_log(root: Path, at: float) -> Path:
    from cloakup.daily_report import report_timezone
    folder = root / 'data' / 'logs';folder.mkdir(parents=True, exist_ok=True)
    day = datetime.fromtimestamp(at, report_timezone()).date()
    path = folder / ('workbench-console-' + day.isoformat() + '.log')
    if not path.exists():  # 新的一天：删掉超过保留天数的旧文件
        for old in folder.glob('workbench-console-*.log'):
            try:stamp = datetime.strptime(old.stem.removeprefix('workbench-console-'), '%Y-%m-%d').date()
            except ValueError:continue
            if stamp < day - timedelta(days=CONSOLE_KEEP_DAYS):old.unlink(missing_ok=True)
    return path


def run(root: Path, *, spawn=subprocess.Popen, sleep=time.sleep, now=time.time, stop_requested=None, env=None, platform_name=sys.platform) -> int:
    folder, marker, stop = _paths(root)
    # 上次停止自动重启的标记（marker）留到工作台稳定运行满 STABLE_SECONDS 才删：工作台据此出待办，管理员手动重启后能看到。
    stop_requested = stop_requested or (lambda: stop_file_requested(root))
    if env is None:env = {**{k: v for k, v in os.environ.items() if not (k in OPTIONAL_SECRETS and not v)}, **load_env(root)}
    args = [sys.executable, '-m', 'cloakup', 'web', '--root', str(root / 'data'), '--port', PORT]
    # 工作台单独成一个进程组，CTRL_BREAK_EVENT 才能只发给它。
    flags = {'creationflags': getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)} if platform_name == 'win32' else {}
    folder.mkdir(parents=True, exist_ok=True)
    # running：启动器在运行（windows_up.py 据此决定要不要先请它停下），任何返回或异常都删掉。
    running = folder / 'running';running.write_text(str(os.getpid()), encoding='utf-8')
    try:
        # 环境已建好、马上启动工作台：上次更新留下的“已停下”标记作废，下次更新要先请启动器停下。
        (folder / 'stopped_for_update').unlink(missing_ok=True)
        return _supervise(root, args, env, flags, spawn=spawn, sleep=sleep, now=now, stop_requested=stop_requested)
    finally:
        running.unlink(missing_ok=True)


def _supervise(root, args, env, flags, *, spawn, sleep, now, stop_requested) -> int:
    folder, marker, stop = _paths(root)
    exits = []
    def stopped():
        manual = take_stop_request(root)
        logbook.log('state', type='launcher', step='stopped', actor='admin', reason='manual_stop' if manual else 'stop_requested', message=MANUAL_STOP_MESSAGE if manual else STOPPED_MESSAGE)
        return 0
    while True:
        # 工作台的控制台输出（含启动阶段、日志还没配好时的报错）追加到当天的 workbench-console 文件，按子进程启动那天算。
        started = now()
        with console_log(root, started).open('a', encoding='utf-8') as console:
            proc = spawn(args, cwd=str(root), env=env, stdout=console, stderr=console, **flags)
            while proc.poll() is None:
                if stop_requested():
                    stop_child(proc)
                    return stopped()
                if marker.exists() and now() - started >= STABLE_SECONDS:marker.unlink(missing_ok=True)
                sleep(POLL)
        code = proc.poll();at = now()
        exits = [t for t in exits if at - t < RESTART_WINDOW] + [at]
        if len(exits) >= RESTART_LIMIT:
            folder.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps({'at': at, 'restarts': len(exits), 'last_exit': code}), encoding='utf-8')
            logbook.log('state', type='launcher', step='halted', actor='launcher', reason='child_exit', code=code, restarts=len(exits),
                        message=HALTED_MESSAGE.format(count=len(exits), code=code))
            return 1
        delay = jitter(min(BACKOFF_CAP, BACKOFF_BASE * 2 ** (len(exits) - 1)))
        logbook.log('state', type='launcher', step='restart', actor='launcher', reason='child_exit', code=code, restarts=len(exits), delay=round(delay),
                    message=RESTART_MESSAGE.format(code=code, delay=round(delay), count=len(exits), limit=RESTART_LIMIT))
        while delay > 0:
            if stop_requested():return stopped()
            sleep(min(POLL, delay));delay -= POLL


def main() -> int:
    logbook.configure(REPO / 'data')   # 与工作台同一个 <--root>/logs
    take_stop_request(REPO)  # 上次没被处理的停止请求不能让这次一启动就退出；是人工停机的照样让任务保持暂停
    clear_profile_locks(REPO)
    return run(REPO)


if __name__ == '__main__':
    raise SystemExit(main())
