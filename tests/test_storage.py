import copy

from cloakup import storage
from cloakup.storage import Database


def _doc():
    return {'id': 'a', 'nested': {'items': [1, 2, {'k': 'v'}]}}


def test_reads_and_writes_stay_independent_of_the_callers_objects_12_12(tmp_path):
    # 库每次读出来的都是新解析的对象，写入在调用内就序列化完：调用方之后怎么改，都不影响库里的和别人读到的。
    db = Database(tmp_path)
    mine = _doc()
    db.put('probe_12_12', 'a', mine)
    mine['nested']['items'].append('changed after put')
    first = db.get('probe_12_12', 'a')
    assert first == _doc()
    first['nested']['items'][2]['k'] = 'tampered'
    second = db.get('probe_12_12', 'a')
    assert second == _doc() and second is not first and second['nested'] is not first['nested']
    listed = db.list('probe_12_12')
    listed[0]['nested']['items'].clear()
    assert db.list('probe_12_12') == [_doc()] and db.get('probe_12_12', 'a') == _doc()
    batch = _doc()
    db.put_batch([('probe_12_12', 'b', batch, 0, True)])
    batch['nested']['items'].clear()
    assert db.get('probe_12_12', 'b') == _doc()


def test_document_reads_and_writes_do_not_deep_copy_12_12(tmp_path, monkeypatch):
    # 12-12 现场：两个岗位文档各 11MB，读一次全部岗位 0.7 秒里有 0.24 秒花在多余的深拷贝上；每次保存也先整份拷一遍。
    db = Database(tmp_path)
    db.put('probe_12_12', 'a', _doc())
    calls = []
    original = copy.deepcopy
    monkeypatch.setattr(storage.copy, 'deepcopy', lambda value, *a: calls.append(1) or original(value, *a))
    db.get('probe_12_12', 'a')
    db.list('probe_12_12')
    db.put('probe_12_12', 'a', _doc())
    db.put_batch([('probe_12_12', 'c', _doc(), 0, False)])
    assert calls == []


def _entry(i, at, kind='k', cand=None, prev=None):
    return {'id': i, 'at': at, 'kind': kind, 'candidate_id': cand, 'details': {'n': at}, 'previous_hash': prev, 'hash': 'h-' + i}


def test_audit_rows_append_in_order_and_chain_from_the_last_hash_12_12(tmp_path):
    # 12-12 岗位文档瘦身第 2 批：审计记录一条一行存在自己的表里；追加时在同一事务里取上一条的 hash。
    db = Database(tmp_path)
    assert db.audit_tail('c1') == (0, None)
    first = db.audit_append('c1', lambda prev: _entry('a', 10, prev=prev))
    second = db.audit_append('c1', lambda prev: _entry('b', 20, kind='x', cand='p1', prev=prev))
    other = db.audit_append('c2', lambda prev: _entry('z', 5, prev=prev))
    assert first['previous_hash'] is None and second['previous_hash'] == 'h-a' and other['previous_hash'] is None
    assert db.audit_tail('c1') == (2, 'h-b') and db.audit_count('c1') == 2 and db.audit_count('c1', kinds=('x',)) == 1
    assert [e['id'] for e in db.audit_query('c1')] == ['a', 'b'] and db.audit_query('c1')[1] == second


def test_audit_query_filters_and_last_12_12(tmp_path):
    db = Database(tmp_path)
    rows = [('a', 10, 'search_run', None), ('b', 20, 'harness_decision', 'c1'), ('c', 30, 'conversation_visit', 'c2'),
            ('d', 40, 'harness_decision', 'c2'), ('e', 50, 'search_run', None), ('f', 60, 'program_decision', 'c1')]
    assert db.audit_import('c1', [_entry(i, at, kind, cand) for i, at, kind, cand in rows]) == 6
    ids = lambda **kw: [e['id'] for e in db.audit_query('c1', **kw)]
    assert ids(kinds=('search_run',)) == ['a', 'e'] and ids(since=20, until=50) == ['b', 'c', 'd'] and ids(candidate_id='c2') == ['c', 'd']
    assert ids(last=2) == ['e', 'f'] and ids(kinds=('harness_decision', 'program_decision'), last=2) == ['d', 'f'] and ids(last=0) == []
    assert ids(after=4) == ['e', 'f'] and db.audit_known('c1', ['a', 'f', 'nope']) == {'a', 'f'}


def test_audit_import_is_idempotent_and_keeps_order_12_12(tmp_path):
    # 迁移和保存岗位时的同步都走 audit_import：已经在表里的（按记录 id）不再插，其余按给的顺序接在后面；重复执行结果不变。
    db = Database(tmp_path)
    batch = [_entry('a', 10), _entry('b', 20), _entry('c', 30)]
    assert db.audit_import('c1', batch[:2]) == 2 and db.audit_import('c1', batch) == 1 and db.audit_import('c1', batch) == 0
    assert [e['id'] for e in db.audit_query('c1')] == ['a', 'b', 'c'] and db.audit_tail('c1') == (3, 'h-c')
    legacy = {'at': 40, 'kind': 'k', 'hash': 'only-hash'}                # 很早的记录可能没有 id：用 hash 认
    assert db.audit_import('c1', [legacy]) == 1 and db.audit_import('c1', [legacy]) == 0 and db.audit_count('c1') == 4


def test_change_mark_sees_new_audit_rows_12_12(tmp_path):
    db = Database(tmp_path)
    before = db.change_mark()
    db.audit_append('c1', lambda prev: _entry('a', 10, prev=prev))
    assert db.change_mark() != before
