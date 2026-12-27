# 12-26：私有仓库里的归并脚本 ops/ledger.py。每次从最近 90 天的日报重新算，重跑、补交、覆盖上传结果都一样。
import importlib.util
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SH = timezone(timedelta(hours=8))


def test_watchdog_missing_success_creates_only_one_alert():
    spec = importlib.util.spec_from_file_location('watchdog', ROOT / 'ops/watchdog.py')
    wd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wd)
    issues, runs = [], []

    def call(*args):
        if args[0] == 'api':
            assert 'created=>=2026-12-19T14:00:00Z' in args
            return json.dumps({'workflow_runs': runs})
        if args[1] == 'list':
            return json.dumps(issues)
        issues.append({'title': args[args.index('--title')+1]})

    now = datetime(2026,12,20,1,17,tzinfo=SH)
    for _ in range(2):
        assert wd.check('owner/repo', 'main', now, call) == 'alert'
    assert len(issues) == 1
    runs.append({'event':'schedule','head_branch':'dev','conclusion':'success'})
    assert wd.check('owner/repo', 'main', now, call) == 'alert'
    runs.append({'event':'workflow_dispatch','head_branch':'main','conclusion':'failure'})
    assert wd.check('owner/repo', 'main', now, call) == 'alert'
    runs[-1]['conclusion'] = 'success'
    assert wd.check('owner/repo', 'main', now, call) == 'alert'
    runs.append({'event':'schedule','head_branch':'main','conclusion':'success'})
    assert wd.check('owner/repo', 'main', now, call) == 'healthy'


def test_watchdog_alert_and_issue_api_failure_fail_job(monkeypatch):
    spec = importlib.util.spec_from_file_location('wd', ROOT / 'ops/watchdog.py')
    wd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wd)
    monkeypatch.setenv('GITHUB_REPOSITORY', 'owner/repo')
    monkeypatch.setenv('DEFAULT_BRANCH', 'main')
    original = wd.check
    monkeypatch.setattr(wd, 'check', lambda *_: 'alert')
    with pytest.raises(SystemExit) as exc:
        wd.main()
    assert exc.value.code == 1

    def fail(*args):
        raise wd.subprocess.CalledProcessError(1, 'gh')


    with pytest.raises(wd.subprocess.CalledProcessError):
        original('owner/repo', 'main', datetime(2026,12,20,1,17,tzinfo=SH), fail)


def test_grace_period_and_private_workflow_guards():
    spec = importlib.util.spec_from_file_location('wd', ROOT / 'ops/watchdog.py')
    wd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wd)
    assert wd.check('owner/repo', 'main', datetime(2026,12,20,0,59,tzinfo=SH),
                    lambda *a: pytest.fail('no requests during grace')) == 'grace'
    workflow = (ROOT/'ops/watchdog.yml').read_text()
    assert 'repository.private == true' in workflow and 'persist-credentials: false' in workflow
    assert "vars.LEDGER_HEARTBEAT_ENABLED == 'true'" in workflow
    assert "outcome == 'healthy'" in workflow and "--proto '=https'" in workflow
    assert 'contents: write' not in workflow and '--location' not in workflow
