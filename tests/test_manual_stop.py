"""12-24 issue #86 现场：18:23 人工停机，21:05 外部自动化又把服务启动，任务自动恢复。
人工停机（Windows 启动器写 data/launcher/manual_stop.json）后再启动，任务保持暂停，管理员点“继续”才运行。"""
import json

import pytest

import cloakup.workbench as web
from cloakup.attention import AttentionStore
from cloakup.selection_recovery import PAGE_BLOCK_REASON
from cloakup.storage import Database
from cloakup.account_execution import AccountExecution


def _start(tmp_path, *, marker=True):
    if marker:
        folder = tmp_path / 'launcher'; folder.mkdir(exist_ok=True); (folder / 'manual_stop.json').write_text(json.dumps({'at': 1.0}))
    m = web.Workbench(tmp_path); m.attention_monitor_future.cancel(); return m


def _tasks(tmp_path):
    account = AccountExecution(Database(tmp_path))
    for tid, env, status, actor, reason in (('boss', 'boss:default', 'running', 'admin', 'start_or_resume'), ('liepin', 'liepin:default', 'running', 'admin', 'start_or_resume'),
                                            ('restarting', 'boss:default', 'paused', 'system', 'executor_error:TimeoutError'), ('page', 'boss:default', 'paused', 'system', PAGE_BLOCK_REASON),
                                            ('mine', 'boss:default', 'paused', 'admin', 'manual'), ('done', 'boss:default', 'stopped', 'admin', 'manual')):
        account.set_task(tid, ['case-' + tid], 'running', actor='admin', reason='start_or_resume')
        member = next(m for m in account.members() if m['id'] == tid); account.db.put('account_task', tid, {**member, 'environment_id': env})
        if status != 'running': account.set_task(tid, ['case-' + tid], status, actor=actor, reason=reason)


def _reasons(m): return {x['id']: (x['status'], x['history'][-1]['reason']) for x in m.account_execution.members()}


def test_12_24_tasks_stay_paused_after_a_manual_stop_whoever_starts_the_service(tmp_path):
    _tasks(tmp_path); m = _start(tmp_path)
    try:
        got = _reasons(m)
        assert {t: got[t] for t in ('boss', 'liepin', 'restarting', 'page')} == dict.fromkeys(('boss', 'liepin', 'restarting', 'page'), ('paused', 'manual_stop'))
        assert got['mine'] == ('paused', 'manual') and got['done'] == ('stopped', 'manual')
        assert m.restart_resume == [] and m.restart_resume_future is None and m.release_resume == [] and not (tmp_path / 'launcher' / 'manual_stop.json').exists()
        assert m.call(m.watch_executor()) in (None, [])
    finally: m.close()
    again = _start(tmp_path, marker=False)  # 再重启一次也不恢复
    try: assert again.restart_resume == [] and _reasons(again)['boss'] == ('paused', 'manual_stop')
    finally: again.close()


def test_without_the_marker_a_restart_resumes_as_before(tmp_path):
    _tasks(tmp_path); m = _start(tmp_path, marker=False)
    try: assert sorted(m.restart_resume) == ['boss', 'liepin'] and _reasons(m)['boss'] == ('paused', 'service_restart')
    finally: m.close()


def test_todo_tells_the_admin_and_closes_after_continue(tmp_path):
    _tasks(tmp_path); m = _start(tmp_path)
    def open_todos(): return [t for t in AttentionStore(m.db).reconcile([], []) if t['kind'] == 'manual_stop' and t['status'] != 'resolved']
    try:
        todos = open_todos(); assert len(todos) == 4 and all('人工停机' in t['title'] and '点“继续”' in t['detail'] for t in todos)
        for tid in ('boss', 'liepin', 'restarting', 'page'): m.account_execution.set_task(tid, ['case-' + tid], 'running', actor='admin', reason='start_or_resume')
        assert open_todos() == []
    finally: m.close()


def test_daily_report_counts_it_as_the_admin(tmp_path):
    from cloakup.daily_report import _cause_from_history
    assert _cause_from_history({'actor': 'system', 'reason': 'manual_stop'}) == 'admin'


async def test_browser_version_is_logged_at_every_start(tmp_path, monkeypatch):
    import cloakbrowser
    from types import SimpleNamespace as NS
    from cloakup import browser as b
    from cloakup.config import BrowserConfig, PacingConfig
    from cloakup.browser import BrowserSession
    logged = []; page = NS(url='about:blank', bring_to_front=None)
    async def launch(profile, **kw): return NS(pages=[page], on=lambda *a: None, browser=NS(version='146.0.7680.177'))
    monkeypatch.setattr(cloakbrowser, 'launch_persistent_context_async', launch)
    monkeypatch.setattr(b, 'event_log', lambda category, **f: logged.append((category, f)))
    session = BrowserSession(BrowserConfig(profile_dir=str(tmp_path)), PacingConfig())
    await session.start()
    assert logged[0][0] == 'state' and logged[0][1]['type'] == 'browser_started' and logged[0][1]['version'] == '146.0.7680.177'
