"""Windows 本机更新：拉代码 → 请启动器停下工作台 → 装依赖 → 重新运行任务计划程序里的 cloakup-workbench。

先停工作台再装依赖：Windows 上运行中的进程会锁住已加载的扩展模块，边跑边装会失败。
拉代码失败时工作台没有停；停下之后任何一步失败都不再启动，说明停在了哪一步和重试的命令。
"""
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TASK = 'cloakup-workbench'
WAIT = 60      # 最多等启动器退出这么久（启动器停工作台最多 30 秒）
SETTLE = 3     # 启动器删掉 running 后，再等它的进程完全退出
RETRY = r'.venv\Scripts\python.exe scripts\windows_up.py'


def update(root: Path, *, call=subprocess.call, sleep=time.sleep, now=time.monotonic, python=sys.executable) -> int:
    def fail(message):
        print(message, file=sys.stderr);return 1
    def step(label, args):
        print('==> ' + label, flush=True)
        try:return call(args, cwd=str(root))
        except OSError as exc:return str(exc)
    label = '拉取代码（git pull --ff-only）'
    code = step(label, ['git', 'pull', '--ff-only'])
    if code != 0:return fail('更新停在「' + label + '」这一步（' + str(code) + '）。工作台没有停，仍在运行更新前的代码；请处理上面的报错后重新运行：' + RETRY)
    # 启动器运行期间留着 running 标记（退出时删掉）。stopped_for_update：上次更新已停下工作台、装依赖失败没有再启动，
    # 重试时不用再停（启动器下次建好环境、启动工作台前删掉它）。halted.json 不能作依据：管理员手动重启后它还要留 10 分钟。
    folder = root / 'data' / 'launcher';stop = folder / 'stop';stopped = folder / 'stopped_for_update'
    if stopped.exists() or not (folder / 'running').exists():
        print('==> 启动器现在没有运行（停止了自动重启、没能启动，或上次更新已停下），不用再停', flush=True)
    else:
        print('==> 请启动器停下工作台（最多等 ' + str(WAIT) + ' 秒）', flush=True)
        folder.mkdir(parents=True, exist_ok=True)
        if not stop.exists():stop.write_text('update', encoding='utf-8')  # 写明是更新，重启后任务自动恢复；已有人工停机请求时不改它（12-24 issue #86）
        start = now()
        # 启动器停下工作台后删掉 stop 文件，退出时删掉 running：两个都没了才算它真的退出了。
        while (stop.exists() or (folder / 'running').exists()) and now() - start < WAIT:sleep(1)
        if stop.exists() or (folder / 'running').exists():
            if stop.exists() and stop.read_text(encoding='utf-8', errors='replace').strip() == 'update':stop.unlink(missing_ok=True)  # 只撤回自己的请求
            return fail('更新停在「停下工作台」这一步：启动器 ' + str(WAIT) + ' 秒内没有响应停止请求，已撤回请求，没有安装依赖，工作台（如果在运行）仍是更新前的代码。'
                        '请在任务计划程序里查看 ' + TASK + ' 的状态：在运行就先结束它；已经不在运行（例如被强行结束过）就删掉 data\\launcher\\running。然后重新运行：' + RETRY)
        sleep(SETTLE)
        stopped.write_text('', encoding='utf-8')
    for label, args in (('安装依赖（uv pip sync requirements-windows.lock）', ['uv', 'pip', 'sync', '--python', python, 'requirements-windows.lock']),
                        ('安装工作台本身（uv pip install --no-deps -e .）', ['uv', 'pip', 'install', '--python', python, '--no-deps', '-e', '.'])):
        code = step(label, args)
        if code != 0:return fail('更新停在「' + label + '」这一步（' + str(code) + '）。工作台已经停下，没有重新启动（依赖可能只装了一部分）。'
                                 '请处理上面的报错后重新运行：' + RETRY + '（它会重装依赖并启动工作台）')
    code = step('重新运行任务计划程序里的 ' + TASK, ['schtasks', '/Run', '/TN', TASK])
    if code != 0:return fail('更新停在「重新运行 ' + TASK + '」这一步（' + str(code) + '）：代码和依赖已更新，但工作台现在没有运行。请在任务计划程序里手动运行 ' + TASK + '，或运行：schtasks /Run /TN ' + TASK)
    stopped.unlink(missing_ok=True)
    print('更新完成：工作台已用新代码重新启动。', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(update(REPO))
