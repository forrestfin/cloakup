"""12-09 Windows 去掉 VNC Task 2：两个平台的执行浏览器各用自己的资料目录和指纹种子（复制资料目录会让两个平台被看成同一台设备）。"""
import asyncio
import dataclasses
from types import SimpleNamespace

import pytest

from cloakup import browser_isolation as bi
from cloakup import sourcing_platform
from cloakup.storage import Database


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path)


def write_seed(profile, n):
    profile.mkdir(parents=True, exist_ok=True)
    (profile/'.cloakbrowser-seed').write_text(f'{n}\n')


def test_new_profile_seed_avoids_other_platforms_seeds(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780)
    seq = iter([40780, 40780, 37103])
    bi.prepare(tmp_path, 'liepin', db, rng=SimpleNamespace(randint=lambda a, b: next(seq)))
    assert bi.read_seed(tmp_path/'profiles/liepin') == 37103
    assert (tmp_path/'profiles/liepin/.cloakbrowser-seed').read_bytes() == b'37103\n'


def test_seed_format_matches_cloakbrowser(tmp_path, db):
    # CloakBrowser 自己读到范围内的十进制种子就沿用，不再另抽。
    from cloakbrowser.config import _read_profile_seed, PROFILE_SEED_FILE, SEED_MIN, SEED_MAX
    bi.prepare(tmp_path, 'boss', db)
    seed = bi.read_seed(tmp_path/'profiles/boss')
    assert SEED_MIN <= seed <= SEED_MAX and _read_profile_seed(tmp_path/'profiles/boss'/PROFILE_SEED_FILE) == seed


def test_existing_seeds_are_never_rewritten(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780); write_seed(tmp_path/'profiles/liepin', 37103)
    bi.prepare(tmp_path, 'boss', db)
    assert bi.read_seed(tmp_path/'profiles/boss') == 40780


def test_copied_profile_is_refused_and_recorded(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780); write_seed(tmp_path/'profiles/liepin', 40780)
    with pytest.raises(bi.BrowserIsolationError) as e: bi.prepare(tmp_path, 'liepin', db)
    assert e.value.error_level == 'page' and e.value.error_code == 'browser_isolation'
    assert '猎聘' in str(e.value) and 'BOSS' in str(e.value)
    assert db.get(bi.KIND, 'liepin')['conflicts'] == [{'other': 'boss', 'why': 'same_seed'}]
    assert db.get(bi.KIND, 'liepin')['status'] == 'conflict'
    assert bi.read_seed(tmp_path/'profiles/liepin') == 40780


def test_conflict_cleared_records_ok(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780); write_seed(tmp_path/'profiles/liepin', 40780)
    with pytest.raises(bi.BrowserIsolationError): bi.prepare(tmp_path, 'liepin', db)
    (tmp_path/'profiles/liepin/.cloakbrowser-seed').unlink()
    bi.prepare(tmp_path, 'liepin', db)
    assert db.get(bi.KIND, 'liepin')['status'] == 'ok'
    assert bi.read_seed(tmp_path/'profiles/liepin') not in (None, 40780)


def test_pass_on_either_side_closes_the_pair(tmp_path, db):
    # Fix round 1（I1）：两边都启动过、各记一条冲突；删掉复制出来的猎聘目录后，BOSS 先启动也要把猎聘那条复查成 ok（这一对的待办关闭）。
    write_seed(tmp_path/'profiles/boss', 40780); write_seed(tmp_path/'profiles/liepin', 40780)
    for p in ('liepin', 'boss'):
        with pytest.raises(bi.BrowserIsolationError) as e: bi.prepare(tmp_path, p, db)
    assert len(bi.todos(db.list(bi.KIND))) == 1 and '不要两个都删' in str(e.value)
    import shutil; shutil.rmtree(tmp_path/'profiles/liepin')
    bi.prepare(tmp_path, 'boss', db)
    assert {r['id']: r['status'] for r in db.list(bi.KIND)} == {'boss': 'ok', 'liepin': 'ok'} and bi.todos(db.list(bi.KIND)) == []
    assert bi.read_seed(tmp_path/'profiles/boss') == 40780


def test_other_conflict_kept_while_still_conflicting(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780); write_seed(tmp_path/'profiles/liepin', 40780)
    with pytest.raises(bi.BrowserIsolationError): bi.prepare(tmp_path, 'liepin', db)
    with pytest.raises(bi.BrowserIsolationError): bi.prepare(tmp_path, 'boss', db)
    assert {r['status'] for r in db.list(bi.KIND)} == {'conflict'}


def test_no_record_written_when_never_conflicted(tmp_path, db):
    bi.prepare(tmp_path, 'boss', db)
    assert db.list(bi.KIND) == []


def test_corrupt_seed_is_treated_as_missing(tmp_path, db):
    write_seed(tmp_path/'profiles/boss', 40780); (tmp_path/'profiles/liepin').mkdir(parents=True)
    (tmp_path/'profiles/liepin/.cloakbrowser-seed').write_text('abc')
    assert bi.conflicts(tmp_path, 'liepin') == []
    assert bi.read_seed(tmp_path/'profiles/liepin') is None
    assert (tmp_path/'profiles/liepin/.cloakbrowser-seed').exists()  # 不删，删由 CloakBrowser 自己做


def test_out_of_range_seed_is_treated_as_missing(tmp_path):
    write_seed(tmp_path/'profiles/boss', 123)
    assert bi.read_seed(tmp_path/'profiles/boss') is None


def test_nested_or_shared_profile_dirs_conflict(tmp_path, monkeypatch):
    liepin = sourcing_platform.adapter_for('liepin')
    monkeypatch.setitem(sourcing_platform._ADAPTERS, 'liepin', dataclasses.replace(liepin, profile_dir='profiles/boss/sub'))
    assert bi.conflicts(tmp_path, 'liepin') == [{'other': 'boss', 'why': 'nested_dir'}]
    monkeypatch.setitem(sourcing_platform._ADAPTERS, 'liepin', dataclasses.replace(liepin, profile_dir='profiles/x/../boss'))
    assert bi.conflicts(tmp_path, 'liepin') == [{'other': 'boss', 'why': 'same_dir'}]


def test_unreadable_profile_is_refused(tmp_path, db, monkeypatch):
    def boom(profile): raise PermissionError('denied')
    monkeypatch.setattr(bi, 'read_seed', boom)
    with pytest.raises(bi.BrowserIsolationError): bi.prepare(tmp_path, 'liepin', db)
    assert db.get(bi.KIND, 'liepin')['conflicts'][0]['why'] == 'unreadable'


def test_isolation_error_pauses_without_auto_restart():
    # 页面级、要人处理：执行器看护不自动重启，也不进“页面问题处理好后自动继续”的只读复查。
    from cloakup.workbench import error_needs_admin, page_problem_of
    exc = bi.BrowserIsolationError('x')
    assert error_needs_admin(exc) and page_problem_of(exc) is None


def test_web_session_checks_isolation_before_launch(tmp_path, monkeypatch):
    from cloakup import workbench
    from cloakup.browser import BrowserSession
    launched = []
    async def fake_start(self): launched.append(self.platform)
    monkeypatch.setattr(BrowserSession, 'start', fake_start)
    manager = SimpleNamespace(root=tmp_path, db=Database(tmp_path))
    session = workbench.WebSession(manager, {'mode': 'browser_open', 'params': {'platform': 'liepin'}})
    write_seed(tmp_path/'profiles/boss', 40780); write_seed(tmp_path/'profiles/liepin', 40780)
    with pytest.raises(bi.BrowserIsolationError): asyncio.run(session.start())
    assert launched == []
    (tmp_path/'profiles/liepin/.cloakbrowser-seed').unlink()
    asyncio.run(session.start())
    assert launched == ['liepin'] and bi.read_seed(tmp_path/'profiles/liepin') not in (None, 40780)
    generic = workbench.WebSession(manager, {'mode': 'run'})
    asyncio.run(generic.start())
    assert launched == ['liepin', None] and not (tmp_path/'profiles/default').exists()


def test_transient_unreadable_profile_is_reread_before_refusing(tmp_path, db, monkeypatch):
    # 12-09 终审 #4：Windows 上杀毒、同步软件可能短暂锁住资料目录；有上限地重读一两次，读到了就不暂停任务。
    real, calls, waits = bi.read_seed, [], []
    def flaky(profile):
        calls.append(profile)
        if len(calls) == 1:raise PermissionError('locked')
        return real(profile)
    monkeypatch.setattr(bi, 'read_seed', flaky)
    bi.prepare(tmp_path, 'liepin', db, sleep=waits.append)
    assert db.list(bi.KIND) == [] and len(waits) == 1 and 0 < waits[0] <= 1


def test_persistently_unreadable_profile_is_refused_after_bounded_rereads(tmp_path, db, monkeypatch):
    calls, waits = [], []
    def boom(profile):calls.append(profile);raise PermissionError('denied')
    monkeypatch.setattr(bi, 'read_seed', boom)
    with pytest.raises(bi.BrowserIsolationError):bi.prepare(tmp_path, 'liepin', db, sleep=waits.append)
    assert len(waits) == bi.READ_RETRIES and 1 <= bi.READ_RETRIES <= 2 and all(0 < w <= 1 for w in waits)
    assert db.get(bi.KIND, 'liepin')['conflicts'][0]['why'] == 'unreadable'


def test_todos_skip_records_of_unregistered_platforms():
    # 12-09 终审 #5：库里留着已不再登记的平台的冲突记录时，todos 不能抛 KeyError 卡住 attention.reconcile。
    records = [{'id': 'gone', 'status': 'conflict', 'conflicts': [{'other': 'boss', 'why': 'same_seed'}]},
               {'id': 'liepin', 'status': 'conflict', 'conflicts': [{'other': 'gone', 'why': 'same_dir'}, {'other': 'gone', 'why': 'same_seed'}]}]
    assert bi.todos(records) == []
    kept = bi.todos(records + [{'id': 'liepin', 'status': 'conflict', 'conflicts': [{'other': 'boss', 'why': 'same_seed'}]}])
    assert [t['key'] for t in kept] == ['browser_isolation:boss|liepin']
