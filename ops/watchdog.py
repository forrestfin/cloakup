"""Independent observer of ledger.yml. Run from the private report repository."""
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

SH = timezone(timedelta(hours=8))


def gh(*args):
    return subprocess.check_output(['gh', *args], text=True)


def check(repo, branch, now, call=gh):
    local = now.astimezone(SH)
    start = local.replace(hour=22, minute=0, second=0, microsecond=0)
    if local.hour < 22:
        start -= timedelta(days=1)
    # Allow two hours after the 23:00 scheduled run before alerting.
    if local < start + timedelta(hours=3):
        return 'grace'
    since = start.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    try:
        runs = json.loads(call('api', '-X', 'GET', f'repos/{repo}/actions/workflows/ledger.yml/runs',
                               '-f', f'branch={branch}', '-f', 'status=success', '-f', f'created=>={since}'))
        if any(r['event'] == 'schedule' and r['conclusion'] == 'success'
               and r['head_branch'] == branch for r in runs['workflow_runs']):
            return 'healthy'
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError):
        pass  # Missing or unreadable run history also needs attention.
    title = f'[ledger] {start.date()} 巡检未确认成功'
    issues = json.loads(call('issue', 'list', '-R', repo, '--state', 'all', '--search', f'in:title "{title}"', '--json', 'title'))
    if not any(i['title'] == title for i in issues):
        call('issue', 'create', '-R', repo, '--title', title, '--body',
             '请检查 ledger.yml 的调度、执行结果和读取权限。巡检未确认，不能据此判断各设备是否正常。')
    return 'alert'


def main():
    outcome = check(os.environ['GITHUB_REPOSITORY'], os.environ['DEFAULT_BRANCH'], datetime.now(SH))
    print(f'outcome={outcome}')
    if outcome == 'alert':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
