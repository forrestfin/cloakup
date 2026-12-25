"""12-03 Windows 本机迁移 Task 3：启动器、更新脚本与凭据导出；不启动真实进程、不连 Docker、不用真实凭据。"""
import json
import os
import runpy
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'


def launcher():
    return runpy.run_path(str(SCRIPTS / 'windows_run.py'))


def write_runtime(root, password='p@ss:/w rd', runtime='', lark=''):
    folder = root / 'data' / 'docker'; folder.mkdir(parents=True, exist_ok=True)
    (folder / 'postgres-password').write_text(password + '\n')
    if runtime: (folder / 'runtime.env').write_text(runtime)
    if lark: (folder / 'lark.env').write_text(lark)


class Child:
    def __init__(self, code=None):self.code=code;self.signals=[];self.waited=[];self.killed=False
    def poll(self):return self.code
    def send_signal(self, sig):self.signals.append(sig)
    def wait(self, timeout=None):
        self.waited.append(timeout)
        if self.code is None and not self.killed:raise subprocess.TimeoutExpired('workbench', timeout)
        return self.code
    def kill(self):self.killed=True


class Clock:
    def __init__(self, step=60):self.t=1_000_000.0;self.step=step
    def __call__(self):self.t+=self.step;return self.t


def test_env_builds_database_url_and_utf8(tmp_path):
    write_runtime(tmp_path, runtime='# comment\nANTHROPIC_API_KEY=\nCLOAKUP_MODEL=deepseek\nCLOAKBROWSER_LICENSE_KEY=lic=with=eq\n', lark='LARK_APP_ID=cli_x\nLARK_APP_SECRET=\n')
    env = launcher()['load_env'](tmp_path)
    assert env['DATABASE_URL'] == 'postgresql+psycopg://cloakup:' + quote('p@ss:/w rd', safe='') + '@127.0.0.1:5432/cloakup'
    assert env['PYTHONUTF8'] == '1' and env['PYTHONIOENCODING'] == 'utf-8'
    assert env['CLOAKUP_BIND_HOST'] == '127.0.0.1' and env['CLOAKUP_PUBLIC_PORT'] == '8766'
    assert 'CLOAKUP_NOVNC_ROOT' not in env and 'CLOAKUP_VNC_PORT' not in env  # 12-09 Windows 上不提供 VNC 画面
    assert env['CLOAKUP_MODEL'] == 'deepseek' and env['CLOAKBROWSER_LICENSE_KEY'] == 'lic=with=eq' and env['LARK_APP_ID'] == 'cli_x'
    assert 'ANTHROPIC_API_KEY' not in env and 'LARK_APP_SECRET' not in env


def test_env_without_database_password_explains(tmp_path):
    with pytest.raises(SystemExit) as result:launcher()['load_env'](tmp_path)
    assert 'postgres-password' in str(result.value.code)


def test_profile_locks_cleared(tmp_path):
    names = ('SingletonLock', 'SingletonCookie', 'SingletonSocket')
    for profile in ('boss', 'liepin/inner'):
        folder = tmp_path / 'data' / 'profiles' / profile; folder.mkdir(parents=True)
        for name in names:(folder / name).write_text('x')
        (folder / 'Cookies').write_text('keep')
    assert launcher()['clear_profile_locks'](tmp_path) == 6
    assert not [p for p in (tmp_path / 'data' / 'profiles').rglob('*') if p.name in names]
    assert (tmp_path / 'data' / 'profiles' / 'boss' / 'Cookies').exists()


def test_restart_limit_writes_marker(tmp_path, monkeypatch):
    from cloakup import logbook
    logged = [];monkeypatch.setattr(logbook, 'log', lambda category, **fields:logged.append((category, fields)))
    spawned = [];slept = []
    def spawn(args, **kwargs):spawned.append((args, kwargs));return Child(1)
    code = launcher()['run'](tmp_path, env={}, spawn=spawn, sleep=slept.append, now=Clock(), stop_requested=lambda:False)
    assert code == 1 and len(spawned) == 5
    assert spawned[0][0][1:] == ['-m', 'cloakup', 'web', '--root', str(tmp_path / 'data'), '--port', '8766']
    marker = json.loads((tmp_path / 'data' / 'launcher' / 'halted.json').read_text())
    assert marker['restarts'] == 5 and marker['last_exit'] == 1 and marker['at']
    # 每次子进程退出后都先退避再起（第 5 次到上限，不再退避）。
    assert len(slept) >= 4 and all(s > 0 for s in slept)
    steps = [f for c, f in logged if c == 'state' and f.get('type') == 'launcher']
    assert [f['step'] for f in steps] == ['restart'] * 4 + ['halted']
    assert all(f['actor'] == 'launcher' and f['reason'] == 'child_exit' and f['code'] == 1 for f in steps)


def test_exits_spread_over_more_than_an_hour_keep_restarting(tmp_path):
    spawned = []
    def spawn(args, **kwargs):
        spawned.append(args);return Child(1)
    stops = iter([False] * 400 + [True])
    code = launcher()['run'](tmp_path, env={}, spawn=spawn, sleep=lambda s:None, now=Clock(step=1000), stop_requested=lambda:next(stops))
    assert code == 0 and len(spawned) > 5


@pytest.mark.parametrize('checks,kept', [(3, True), (20, False)])
def test_marker_cleared_after_stable_run(tmp_path, checks, kept):
    # 有意偏离 brief（原为启动时删）：启动时就删，工作台第一次对账前标记已没了，待办永远看不到。
    # 改为子进程连续运行满 STABLE_SECONDS（600 秒）才删，待办在管理员手动重启后出现，稳定后自动关闭。
    folder = tmp_path / 'data' / 'launcher'; folder.mkdir(parents=True)
    (folder / 'halted.json').write_text('{"restarts": 5}')
    seen = iter([False] * (checks - 1) + [True])
    assert launcher()['STABLE_SECONDS'] == 600
    code = launcher()['run'](tmp_path, env={}, spawn=lambda args, **kw:Child(), sleep=lambda s:None, now=Clock(step=60), stop_requested=lambda:next(seen))
    assert code == 0 and (folder / 'halted.json').exists() == kept


def test_running_marker_lives_exactly_as_long_as_run(tmp_path):
    folder = tmp_path / 'data' / 'launcher';seen = []
    def stop():
        seen.append((folder / 'running').exists());return True
    launcher()['run'](tmp_path, env={}, spawn=lambda args, **kw:Child(), sleep=lambda s:None, now=Clock(), stop_requested=stop)
    assert seen == [True] and not (folder / 'running').exists()
    def boom(args, **kw):raise OSError('spawn failed')
    with pytest.raises(OSError):launcher()['run'](tmp_path, env={}, spawn=boom, sleep=lambda s:None, now=Clock(), stop_requested=lambda:True)
    assert not (folder / 'running').exists()


def test_env_failure_keeps_the_update_marker(tmp_path):
    # 复核 Important 2：环境没建好（缺数据库密码）启动器就退出，stopped_for_update 要留着，下次更新不白等 60 秒。
    folder = tmp_path / 'data' / 'launcher';folder.mkdir(parents=True);(folder / 'stopped_for_update').write_text('')
    with pytest.raises(SystemExit):launcher()['run'](tmp_path, spawn=lambda args, **kw:Child(), sleep=lambda s:None, now=Clock(), stop_requested=lambda:True)
    assert (folder / 'stopped_for_update').exists() and not (folder / 'running').exists()


def test_run_clears_the_update_marker_on_start(tmp_path):
    # windows_up.py 停下工作台后写 stopped_for_update；启动器再起来就说明它在运行，下次更新要先请它停下。
    folder = tmp_path / 'data' / 'launcher'; folder.mkdir(parents=True)
    (folder / 'stopped_for_update').write_text('')
    launcher()['run'](tmp_path, env={}, spawn=lambda args, **kw:Child(), sleep=lambda s:None, now=Clock(), stop_requested=lambda:True)
    assert not (folder / 'stopped_for_update').exists()


def test_stop_file_stops_child(tmp_path, monkeypatch):
    folder = tmp_path / 'data' / 'launcher'; folder.mkdir(parents=True)
    (folder / 'stop').write_text('')
    child = Child();stopped = []
    run = launcher()['run']
    monkeypatch.setitem(run.__globals__, 'stop_child', lambda proc, **kw:stopped.append(proc))
    assert run(tmp_path, env={}, spawn=lambda args, **kw:child, sleep=lambda s:None, now=Clock()) == 0
    assert stopped == [child] and not (folder / 'stop').exists()


def test_child_console_goes_to_a_dated_log(tmp_path):
    # 启动阶段的报错（日志还没配好）也要留下：工作台的控制台输出追加到 <--root>/logs/workbench-console-<日期>.log。
    from datetime import datetime
    from cloakup.daily_report import report_timezone
    seen = [];clock = Clock()
    def spawn(args, **kw):
        kw['stdout'].write('启动报错\n');seen.append(kw);return Child()
    launcher()['run'](tmp_path, env={}, spawn=spawn, sleep=lambda s:None, now=clock, stop_requested=lambda:True)
    day = datetime.fromtimestamp(clock.t, report_timezone()).date().isoformat()
    path = tmp_path / 'data' / 'logs' / ('workbench-console-' + day + '.log')
    assert seen[0]['stdout'] is seen[0]['stderr'] and seen[0]['stdout'].name == str(path) and seen[0]['stdout'].closed
    launcher()['run'](tmp_path, env={}, spawn=spawn, sleep=lambda s:None, now=Clock(), stop_requested=lambda:True)
    assert path.read_text(encoding='utf-8') == '启动报错\n启动报错\n'


def test_new_console_log_prunes_files_older_than_14_days(tmp_path):
    from datetime import datetime, timedelta
    from cloakup.daily_report import report_timezone
    clock = Clock();logs = tmp_path / 'data' / 'logs';logs.mkdir(parents=True)
    today = datetime.fromtimestamp(clock.t + clock.step, report_timezone()).date()
    old, recent = (logs / ('workbench-console-' + (today - timedelta(days=d)).isoformat() + '.log') for d in (15, 14))
    for path in (old, recent, logs / 'error-2000-01-01.jsonl', logs / 'workbench-console-notadate.log'):path.write_text('x')
    launcher()['run'](tmp_path, env={}, spawn=lambda args, **kw:Child(), sleep=lambda s:None, now=clock, stop_requested=lambda:True)
    assert not old.exists() and recent.exists() and (logs / 'error-2000-01-01.jsonl').exists() and (logs / 'workbench-console-notadate.log').exists()


def test_stop_child_breaks_then_kills_after_timeout():
    ns = launcher();child = Child()
    ns['stop_child'](child, timeout=30)
    assert child.signals and child.waited[0] == 30 and child.killed


@pytest.mark.parametrize('platform_name,flag', [('win32', 0x200), ('darwin', None)])
def test_child_gets_its_own_process_group_on_windows(tmp_path, monkeypatch, platform_name, flag):
    # 不单独成组，CTRL_BREAK_EVENT 到不了工作台（Task 2 的 SIGBREAK 停止路径就走不到）。
    monkeypatch.setattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x200, raising=False)
    seen = []
    run = launcher()['run']
    run(tmp_path, env={'X': '1'}, spawn=lambda args, **kw:seen.append(kw) or Child(), sleep=lambda s:None, now=Clock(), stop_requested=lambda:True, platform_name=platform_name)
    assert seen[0].get('creationflags') == flag and seen[0]['env'] == {'X': '1'} and seen[0]['cwd'] == str(tmp_path)


def update_script():
    return runpy.run_path(str(SCRIPTS / 'windows_up.py'))


def launcher_alive(root):
    folder = root / 'data' / 'launcher';folder.mkdir(parents=True, exist_ok=True)
    (folder / 'running').write_text('');return folder


def test_update_stops_the_launcher_before_installing_then_restarts(tmp_path):
    # 先停工作台再装依赖：Windows 上运行中的工作台锁着已加载的扩展模块。
    ns = update_script();calls = [];launcher_alive(tmp_path)
    stop = tmp_path / 'data' / 'launcher' / 'stop'
    def call(args, **kw):
        calls.append((args, stop.exists() or (tmp_path / 'data' / 'launcher' / 'stopped_for_update').exists()))
        return 0
    def sleep(s):stop.unlink(missing_ok=True);(stop.parent / 'running').unlink(missing_ok=True)  # 启动器停下工作台后删掉 stop、退出时删掉 running
    assert ns['update'](tmp_path, call=call, sleep=sleep, now=Clock(step=1), python='py') == 0
    assert [a for a, _ in calls] == [['git', 'pull', '--ff-only'], ['uv', 'pip', 'sync', '--python', 'py', 'requirements-windows.lock'],
                                     ['uv', 'pip', 'install', '--python', 'py', '--no-deps', '-e', '.'], ['schtasks', '/Run', '/TN', 'cloakup-workbench']]
    assert [stopped for _, stopped in calls] == [False, True, True, True]
    assert not (tmp_path / 'data' / 'launcher' / 'stopped_for_update').exists()


def test_update_pull_failure_leaves_workbench_running(tmp_path, capsys):
    ns = update_script();calls = []
    code = ns['update'](tmp_path, call=lambda args, **kw:calls.append(args) or 1, sleep=lambda s:None, now=Clock(step=1), python='py')
    assert code != 0 and len(calls) == 1 and not (tmp_path / 'data' / 'launcher' / 'stop').exists()
    assert '工作台没有停' in capsys.readouterr().err


def test_update_install_failure_does_not_start_and_retry_skips_the_stop(tmp_path, capsys):
    ns = update_script();calls = [];launcher_alive(tmp_path)
    stop = tmp_path / 'data' / 'launcher' / 'stop'
    def call(args, **kw):calls.append(args);return 1 if args[:3] == ['uv', 'pip', 'sync'] else 0
    code = ns['update'](tmp_path, call=call, sleep=lambda s:[f.unlink(missing_ok=True) for f in (stop, stop.parent / 'running')], now=Clock(step=1), python='py')
    err = capsys.readouterr().err
    assert code != 0 and not any(a[0] == 'schtasks' for a in calls)
    assert '安装依赖' in err and '工作台已经停下' in err and 'windows_up.py' in err
    # 重试：启动器已不在运行，不再写 stop 文件等它（否则会白等 60 秒后失败）。
    calls.clear()
    assert ns['update'](tmp_path, call=lambda args, **kw:calls.append(args) or 0, sleep=lambda s:None, now=Clock(step=10), python='py') == 0
    assert calls[-1][0] == 'schtasks' and not stop.exists() and not (tmp_path / 'data' / 'launcher' / 'stopped_for_update').exists()


def test_update_gives_up_when_launcher_does_not_exit(tmp_path, capsys):
    ns = update_script();calls = [];launcher_alive(tmp_path)
    code = ns['update'](tmp_path, call=lambda args, **kw:calls.append(args) or 0, sleep=lambda s:None, now=Clock(step=10), python='py')
    assert code != 0 and calls == [['git', 'pull', '--ff-only']]
    assert not (tmp_path / 'data' / 'launcher' / 'stop').exists() and '60 秒' in capsys.readouterr().err


def test_update_skips_stopping_when_launcher_is_not_running(tmp_path):
    # 启动器没在运行（停止了自动重启、或环境检查没过就退出了）：没有 running 标记，不写 stop 文件白等。
    ns = update_script();calls = []
    folder = tmp_path / 'data' / 'launcher';folder.mkdir(parents=True);(folder / 'halted.json').write_text('{}')
    assert ns['update'](tmp_path, call=lambda args, **kw:calls.append(args) or 0, sleep=lambda s:None, now=Clock(), python='py') == 0
    assert calls[-1][0] == 'schtasks' and not (folder / 'stop').exists()


def test_update_still_stops_a_live_launcher_with_an_old_halt_marker(tmp_path):
    # 复核 Important 1：管理员手动重启后 halted.json 还要留 10 分钟，这期间更新也必须先停下在运行的工作台再装依赖。
    ns = update_script();calls = [];folder = launcher_alive(tmp_path);(folder / 'halted.json').write_text('{}')
    requested = []
    def sleep(s):
        if (folder / 'stop').exists():requested.append(True);(folder / 'stop').unlink();(folder / 'running').unlink()
    assert ns['update'](tmp_path, call=lambda args, **kw:calls.append(args) or 0, sleep=sleep, now=Clock(step=1), python='py') == 0
    assert requested and calls[-1][0] == 'schtasks'


def fake_docker(monkeypatch, env):
    def output(args, **kwargs):
        if args[:3] == ['docker', 'compose', 'ps']:
            assert '-a' in args;return 'app-container\n'
        assert args == ['docker', 'inspect', 'app-container']
        return json.dumps([{'Config': {'Env': env}}])
    monkeypatch.setattr(subprocess, 'check_output', output)


def export_script(tmp_path):
    script = tmp_path / 'scripts' / 'export_runtime_env.py';script.parent.mkdir()
    script.write_text((SCRIPTS / 'export_runtime_env.py').read_text())
    return script


def test_export_refuses_to_overwrite(tmp_path, monkeypatch):
    script = export_script(tmp_path)
    target = tmp_path / 'data' / 'docker' / 'runtime.env';target.parent.mkdir(parents=True);target.write_text('OLD=1\n')
    fake_docker(monkeypatch, ['ANTHROPIC_API_KEY=new-model-key'])
    monkeypatch.setattr(sys, 'argv', [str(script)])
    with pytest.raises(SystemExit) as result:runpy.run_path(str(script), run_name='__main__')
    assert result.value.code not in (0, None) and target.read_text() == 'OLD=1\n'


def test_export_writes_only_non_empty_keys_and_prints_names(tmp_path, monkeypatch, capsys):
    script = export_script(tmp_path)
    fake_docker(monkeypatch, ['ANTHROPIC_API_KEY=model-secret-value', 'ANTHROPIC_AUTH_TOKEN=', 'CLOAKUP_MODEL=deepseek', 'LARK_APP_SECRET=lark-secret-value', 'PATH=/usr/bin', 'DATABASE_URL=postgresql://x'])
    monkeypatch.setattr(sys, 'argv', [str(script)])
    with pytest.raises(SystemExit) as result:runpy.run_path(str(script), run_name='__main__')
    assert result.value.code in (0, None)
    target = tmp_path / 'data' / 'docker' / 'runtime.env'
    assert target.read_text().splitlines() == ['ANTHROPIC_API_KEY=model-secret-value', 'CLOAKUP_MODEL=deepseek', 'LARK_APP_SECRET=lark-secret-value']
    if os.name == 'posix':assert target.stat().st_mode & 0o777 == 0o600
    out = capsys.readouterr();printed = out.out + out.err
    assert 'ANTHROPIC_API_KEY' in printed and 'secret-value' not in printed and 'deepseek' not in printed


# ---- 12-24 issue #86：人工停机后不自动恢复任务；更新脚本的停止照旧自动恢复 ----

@pytest.mark.parametrize('content,manual', [('', True), ('stop', True), ('update', False)])
def test_12_24_stop_file_tells_a_manual_stop_from_an_update(tmp_path, monkeypatch, content, manual):
    folder = tmp_path / 'data' / 'launcher'; folder.mkdir(parents=True); (folder / 'stop').write_text(content)
    run = launcher()['run']; monkeypatch.setitem(run.__globals__, 'stop_child', lambda proc, **kw:None)
    assert run(tmp_path, env={}, spawn=lambda args, **kw:Child(), sleep=lambda s:None, now=Clock()) == 0
    assert (folder / 'manual_stop.json').exists() is manual and not (folder / 'stop').exists()


@pytest.mark.parametrize('content,manual', [('', True), ('update', False)])
def test_stop_request_left_behind_counts_the_same_at_the_next_start(tmp_path, monkeypatch, content, manual):
    # 停工作台途中启动器被强行结束、或启动器没在运行时写的 stop：下次启动照样算人工停机，但不会一启动就退出。
    folder = tmp_path / 'data' / 'launcher'; folder.mkdir(parents=True); (folder / 'stop').write_text(content)
    main = launcher()['main']
    for name, value in {'REPO': tmp_path, 'run': lambda root:0}.items():monkeypatch.setitem(main.__globals__, name, value)
    monkeypatch.setattr(main.__globals__['logbook'], 'configure', lambda root:None)
    assert main() == 0 and (folder / 'manual_stop.json').exists() is manual and not (folder / 'stop').exists()


def test_update_marks_its_own_stop_but_never_hides_a_manual_one(tmp_path):
    ns = update_script()
    for before, expected in ((None, 'update'), ('', '')):
        folder = launcher_alive(tmp_path); stop = folder / 'stop'; seen = []
        if before is not None:stop.write_text(before)
        def sleep(s, stop=stop, folder=folder, seen=seen):
            if stop.exists():seen.append(stop.read_text())
            stop.unlink(missing_ok=True); (folder / 'running').unlink(missing_ok=True)
        assert ns['update'](tmp_path, call=lambda args, **kw:0, sleep=sleep, now=Clock(step=1), python='py') == 0
        assert seen == [expected]


@pytest.mark.parametrize('runtime,outer,expected', [('', None, 'false'), ('CLOAKBROWSER_AUTO_UPDATE=true\n', None, 'true'), ('', 'true', None)])
def test_browser_does_not_update_itself_unless_the_admin_says_so(tmp_path, monkeypatch, runtime, outer, expected):
    write_runtime(tmp_path, runtime=runtime, lark='')
    monkeypatch.delenv('CLOAKBROWSER_AUTO_UPDATE', raising=False)
    if outer:monkeypatch.setenv('CLOAKBROWSER_AUTO_UPDATE', outer)
    assert launcher()['load_env'](tmp_path).get('CLOAKBROWSER_AUTO_UPDATE') == expected


def test_docker_does_not_update_the_browser_by_default():
    assert "CLOAKBROWSER_AUTO_UPDATE: '${CLOAKBROWSER_AUTO_UPDATE:-false}'" in (SCRIPTS.parent / 'compose.yaml').read_text(encoding='utf-8')
