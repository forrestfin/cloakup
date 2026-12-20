"""12-09 Windows 配置评估：模型调用和隔离验收留下的过程目录（harness/runtimes、harness/calls、agent-lab、scenario-simulation）
没有任何清理，Mac 上 12-07 已有 47GB、7 天涨约 15GB。过程目录只保留最近 7 天；本进程启动后新建的 harness 运行目录可能正在用，不删。"""
import os
import time

from cloakup import process_dirs as P

NOW = 1_800_000_000.0
DAY = 86400


def _dir(root, rel, age_days, size=1000):
    path = root / rel;path.mkdir(parents=True)
    (path / 'blob').write_bytes(b'x' * size)
    stamp = NOW - age_days * DAY
    os.utime(path / 'blob', (stamp, stamp));os.utime(path, (stamp, stamp))
    return path


def test_prunes_only_old_process_directories(tmp_path):
    old = [_dir(tmp_path, f'{kind}/old{i}', 9) for i, kind in enumerate(P.KINDS)]
    fresh = [_dir(tmp_path, f'{kind}/new{i}', 2) for i, kind in enumerate(P.KINDS)]
    kept = [_dir(tmp_path, 'agent-sessions/chat', 30), _dir(tmp_path, 'scenario-sessions/chat', 30), _dir(tmp_path, 'profiles/boss', 30), _dir(tmp_path, 'artifacts/resumes/x', 30)]
    report = P.prune(tmp_path, now=NOW, started_at=NOW - DAY)
    assert all(not p.exists() for p in old) and all(p.exists() for p in fresh + kept)
    assert report['removed'] == len(P.KINDS) and report['bytes'] == 1000 * len(P.KINDS) and report['failed'] == 0


def test_keeps_runtime_directories_this_process_may_still_use(tmp_path):
    # 本进程启动后建的 harness 运行目录可能还开着（一个运行目录可以用好几天），不看年龄一律不删；上一个进程留下的按年龄删。
    started = NOW - 10 * DAY
    live = _dir(tmp_path, 'harness/runtimes/live', 9)   # 9 天前建、晚于本进程启动（10 天前）
    dead = _dir(tmp_path, 'harness/runtimes/dead', 11)  # 本进程启动前就有
    P.prune(tmp_path, now=NOW, started_at=started)
    assert live.exists() and not dead.exists()


def test_dry_run_reports_without_deleting(tmp_path):
    old = _dir(tmp_path, 'agent-lab/old', 9, size=2048)
    report = P.prune(tmp_path, now=NOW, started_at=NOW, dry_run=True)
    assert old.exists() and report['removed'] == 1 and report['bytes'] == 2048 and report['dry_run'] is True


def test_logs_what_was_removed(tmp_path, monkeypatch):
    logs = []
    monkeypatch.setattr('cloakup.logbook.log', lambda category, **f: logs.append((category, f)))
    _dir(tmp_path, 'harness/calls/old', 9)
    P.prune(tmp_path, now=NOW, started_at=NOW)
    [(category, fields)] = logs
    assert category == 'state' and fields['type'] == 'process_dirs_pruned' and fields['actor'] == 'system' and fields['reason'] == 'retention'
    assert fields['removed'] == 1 and fields['keep_days'] == P.KEEP_DAYS


def test_missing_root_or_kinds_is_fine(tmp_path):
    assert P.prune(tmp_path / 'nothing', now=NOW, started_at=NOW)['removed'] == 0


def test_web_command_starts_pruning_before_serving(tmp_path, monkeypatch):
    from cloakup import cli, workbench
    calls = []
    monkeypatch.setattr(P, 'start', lambda root: calls.append(('prune', root)))
    monkeypatch.setattr(workbench, 'serve', lambda root, port: calls.append(('serve', root)))
    cli.main(['web', '--root', str(tmp_path), '--port', '0'])
    assert calls == [('prune', tmp_path), ('serve', tmp_path)]


def _guarded_rmtree(*a, **k):
    # 12-20 issue #39 现场：运行环境的沙箱 shim 劫持 shutil.rmtree，一次删超过 50 项就抛 SystemExit(1)；ignore_errors 吞不掉。
    raise SystemExit(1)


def test_a_guarded_rmtree_does_not_kill_the_prune_thread_issue39_12_20(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(P.shutil, 'rmtree', _guarded_rmtree)
    monkeypatch.setattr('cloakup.logbook.log', lambda category, **kw: seen.append((category, kw)))
    old = _dir(tmp_path, f'{P.KINDS[0]}/old', 9)
    report = P.prune(tmp_path, now=NOW, started_at=NOW - DAY)
    assert old.exists() and report['removed'] == 0 and report['failed'] == 1
    assert ('error', {'type': 'cleanup_blocked', 'actor': 'system', 'where': 'process_dirs', 'error': 'SystemExit'}) in seen


def test_remove_tree_reports_instead_of_raising_issue39_12_20(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr('cloakup.logbook.log', lambda category, **kw: seen.append((category, kw)))
    gone = _dir(tmp_path, 'a', 1)
    assert P.remove_tree(gone, where='test') is True and not gone.exists()
    stuck = _dir(tmp_path, 'b', 1)
    monkeypatch.setattr(P.shutil, 'rmtree', _guarded_rmtree)
    assert P.remove_tree(stuck, where='test') is False and stuck.exists()
    assert seen == [('error', {'type': 'cleanup_blocked', 'actor': 'system', 'where': 'test', 'error': 'SystemExit'})]


def test_prunes_runtime_directories_moved_off_the_data_drive(tmp_path, monkeypatch):
    # 12-20 issue #52：Windows 上 harness 运行目录挪到 %LOCALAPPDATA%（或 CLOAKUP_HARNESS_RUNTIME_ROOT），清理也要跟过去。
    from cloakup.harness_runtime import RUNTIME_ROOT_ENV
    monkeypatch.setenv(RUNTIME_ROOT_ENV, str(tmp_path / 'rt'))
    old = _dir(tmp_path, 'rt/runtimes/old', 9);fresh = _dir(tmp_path, 'rt/runtimes/new', 2)
    report = P.prune(tmp_path / 'root', now=NOW, started_at=NOW - DAY)
    assert not old.exists() and fresh.exists() and report['removed'] == 1
