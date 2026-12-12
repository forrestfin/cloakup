import json

from cloakup import case_audit
from cloakup.attention import AttentionStore
from cloakup.sourcing import CaseStore
from cloakup.storage import Database


def _case():
    rows = [('a', 10, 'search_run', None), ('b', 20, 'harness_decision', 'c1'), ('c', 30, 'conversation_visit', 'c2'),
            ('d', 40, 'harness_decision', 'c2'), ('e', 50, 'search_run', None), ('f', 60, 'program_decision', 'c1')]
    return {'id': 'x' * 32, 'audit': [{'id': i, 'at': at, 'kind': kind, 'candidate_id': cand, 'details': {}} for i, at, kind, cand in rows]}


def ids(entries):
    return [e['id'] for e in entries]


def test_entries_filter_like_the_inline_loops_they_replace_12_12():
    # 12-12 岗位文档瘦身第 1 批：17 处读审计记录的地方改走这一个入口；这一批它仍从岗位文档里读，筛选结果与原来各处的写法一致、保持原顺序。
    case = _case()
    assert ids(case_audit.entries(case)) == list('abcdef')
    assert ids(case_audit.entries(case, kinds=('search_run',))) == ['a', 'e']
    assert ids(case_audit.entries(case, kinds='harness_decision')) == ['b', 'd']
    assert ids(case_audit.entries(case, since=20, until=50)) == ['b', 'c', 'd']                 # since 含、until 不含，与 start<=at<end 相同
    assert ids(case_audit.entries(case, candidate_id='c2')) == ['c', 'd']
    assert ids(case_audit.entries(case, last=2)) == ['e', 'f']                                  # 等于 audit[-2:]
    assert ids(case_audit.entries(case, kinds=('harness_decision', 'program_decision'), last=2)) == ['d', 'f']  # 先筛再取最后几条
    assert ids(case_audit.entries(case, last=0)) == [] and ids(case_audit.entries(case, last=99)) == list('abcdef')
    assert case_audit.count(case) == 6 and case_audit.count(case, kinds=('search_run',)) == 2


def test_entries_tolerate_missing_or_odd_records_12_12():
    assert case_audit.entries({}) == [] and case_audit.entries({'audit': None}) == [] and case_audit.count({'id': 'y'}) == 0
    case = {'audit': [{'id': 'a', 'kind': 'k'}, {'id': 'b', 'at': 5, 'kind': 'k'}]}                # 没有时间的按 0
    assert ids(case_audit.entries(case, since=1)) == ['b'] and ids(case_audit.entries(case, until=1)) == ['a']


def test_entries_return_the_stored_records_not_copies_12_12():
    # 原来各处直接遍历 case['audit']，拿到的就是文档里的那一条；调用方要改就自己拷贝（rehearsal_view 等已经这么做）。
    case = _case()
    assert case_audit.entries(case, kinds='search_run')[0] is case['audit'][0]


def _legacy(db, cid='c' * 32, n=5):
    """迁移前的样子：审计记录在岗位文档里。"""
    trail = [{'id': 'e%d' % i, 'at': 100 + i, 'kind': 'search_run' if i % 2 else 'harness_decision', 'candidate_id': None, 'details': {}, 'previous_hash': ('h%d' % (i - 1)) if i else None, 'hash': 'h%d' % i} for i in range(n)]
    doc = {'id': cid, 'job': {'label': '岗位'}, 'candidates': {}, 'updated_at': 1, 'audit': trail}
    db.put('case', cid, doc)
    return doc


def test_entries_read_the_table_and_merge_what_is_still_in_the_document_12_12(tmp_path):
    # 第 2 批：审计记录在表里。文档（或内存里的岗位）上还带着的：已经在表里的不重复，不在表里的接在后面；筛选和 last 对合并后的结果生效。
    db = Database(tmp_path);cid = 'c' * 32
    db.audit_import(cid, [{'id': 'a', 'at': 10, 'kind': 'k', 'hash': 'ha'}, {'id': 'b', 'at': 20, 'kind': 'x', 'hash': 'hb'}, {'id': 'c', 'at': 30, 'kind': 'k', 'hash': 'hc'}])
    case = {'id': cid, 'audit': [{'id': 'a', 'at': 10, 'kind': 'k', 'hash': 'ha'}, {'id': 'd', 'at': 40, 'kind': 'k', 'hash': 'hd'}]}
    assert ids(case_audit.entries(case, db)) == ['a', 'b', 'c', 'd'] and case_audit.count(case, db) == 4
    assert ids(case_audit.entries(case, db, kinds='k')) == ['a', 'c', 'd'] and case_audit.count(case, db, kinds=('k',)) == 3
    assert ids(case_audit.entries(case, db, last=2)) == ['c', 'd'] and ids(case_audit.entries(case, db, since=20, until=40)) == ['b', 'c']
    assert ids(case_audit.entries({'id': cid}, db, last=1)) == ['c'] and ids(case_audit.entries(case)) == ['a', 'd']   # 没传库：只看岗位上带着的


def test_audit_writes_a_row_and_keeps_it_out_of_the_saved_document_12_12(tmp_path):
    store = CaseStore(tmp_path)
    case = store.create('https://www.zhipin.com/job_detail/x.html')
    first = store.audit(case, 'probe', note='一')
    second = store.audit(case, 'probe', candidate_id='p1', note='二')
    assert second['previous_hash'] == first['hash'] and ids(case['audit'])[-2:] == [first['id'], second['id']]    # 内存里这份还看得到刚写的
    assert 'audit' not in store.db.get('case', case['id'])                                                        # 库里的岗位文档不带审计
    assert 'audit' not in json.loads((store.root / (case['id'] + '.json')).read_text())                           # 本机文件也不带
    reloaded = store.load(case['id'])
    assert ids(case_audit.entries(reloaded, store.db, kinds='probe')) == [first['id'], second['id']]
    third = store.audit(reloaded, 'probe')                                                                        # 重新读出来的岗位：哈希链接着表里的最后一条
    assert third['previous_hash'] == second['hash'] and store.db.audit_count(case['id'], kinds=('probe',)) == 3


def test_saving_a_job_moves_entries_it_still_carries_into_the_table_12_12(tmp_path):
    # 文档里还带着审计的岗位（没迁走的，或别处直接追加的）一保存就同步进表、从文档里去掉；表里的顺序不变、不重复。
    store = CaseStore(tmp_path);doc = _legacy(store.db)
    case = store.load(doc['id'])
    assert ids(case_audit.entries(case, store.db)) == ['e0', 'e1', 'e2', 'e3', 'e4']
    store.save(case);store.save(case)
    assert 'audit' not in store.db.get('case', doc['id']) and ids(store.db.audit_query(doc['id'])) == ['e0', 'e1', 'e2', 'e3', 'e4']


def test_migration_moves_everything_backs_up_and_can_run_again_12_12(tmp_path):
    db = Database(tmp_path);doc = _legacy(db, n=7)
    assert case_audit.migrate(db, tmp_path) == {'migrated': 1, 'failed': 0}
    assert 'audit' not in db.get('case', doc['id']) and ids(db.audit_query(doc['id'])) == ['e%d' % i for i in range(7)]
    backup = json.loads((tmp_path / 'backup' / 'audit-migration' / (doc['id'] + '.json')).read_text())
    assert ids(backup['audit']) == ['e%d' % i for i in range(7)]                                                  # 迁移前的整份文档留一份
    assert case_audit.migrate(db, tmp_path) == {'migrated': 0, 'failed': 0} and db.audit_count(doc['id']) == 7 and db.list('audit_migration') == []


def test_failed_migration_keeps_the_document_and_raises_a_todo_12_12(tmp_path, monkeypatch):
    # 有记录没写进表：文档里的审计不删，岗位照常可读，生成待办；之后迁移成功待办自动关闭。
    db = Database(tmp_path);doc = _legacy(db)
    original = db.audit_import
    monkeypatch.setattr(db, 'audit_import', lambda cid, entries: original(cid, entries[:3]))
    assert case_audit.migrate(db, tmp_path) == {'migrated': 0, 'failed': 1}
    assert len(db.get('case', doc['id'])['audit']) == 5 and ids(case_audit.entries(db.get('case', doc['id']), db)) == ['e0', 'e1', 'e2', 'e3', 'e4']
    store = AttentionStore(db, root=tmp_path)
    [todo] = [t for t in store.reconcile([], []) if t['kind'] == 'audit_migration_failed']
    assert todo['status'] == 'pending' and not todo['manual_close'] and '岗位' in todo['detail'] and '2 条' in todo['detail']
    monkeypatch.setattr(db, 'audit_import', original)
    assert case_audit.migrate(db, tmp_path) == {'migrated': 1, 'failed': 0}
    [closed] = [t for t in store.reconcile([], []) if t['kind'] == 'audit_migration_failed']
    assert closed['status'] == 'resolved' and closed['auto_resolved']
