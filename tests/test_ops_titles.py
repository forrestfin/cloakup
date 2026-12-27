"""统一归并标题契约，正文由各自的测试覆盖。"""
from datetime import date

import pytest

from ops import ledger


@pytest.mark.parametrize('key,expected', [
    ('missing:node-a:boss', '[BOSS] 没收到日报：node-a'),
    ('missing:node-b:liepin', '[猎聘] 没收到日报：node-b'),
    ('missing:node-c:custom', '[custom] 没收到日报：node-c'),
    ('idle:node-a:boss', '[BOSS] 应该在运行却全天没有操作：node-a'),
    ('idle:node-b:liepin', '[猎聘] 应该在运行却全天没有操作：node-b'),
    ('idle:node-c:custom', '[custom] 应该在运行却全天没有操作：node-c'),
    ('blocked:node-a:boss', '日报隐私拦截：node-a BOSS'),
    ('blocked:node-b:liepin', '日报隐私拦截：node-b 猎聘'),
    ('blocked:node-c:custom', '日报隐私拦截：node-c custom'),
    ('error:TimeoutError:worker.py:Runner:step:42', '[程序错误] TimeoutError：worker.py:Runner:step:42'),
    ('error:KeyError', '[程序错误] KeyError：'),
    ('error::file.py:run', '[程序错误] ：file.py:run'),
    ('error:boss:worker.py:', '[程序错误] boss：worker.py:'),
    ('risk:boss:risk_notice', '[BOSS] 平台风险提示'),
    ('risk:liepin:account_incident', '[猎聘] 账号异常（登录失效或要求验证）'),
    ('behaviour:boss:reopen', '[BOSS] 同一会话反复打开'),
    ('signal:liepin:login', '[猎聘] 登录失效'),
    ('signal:custom:unknown', '[custom] unknown'),
])
def test_title_contract(key, expected):
    assert ledger.title(key) == expected


def test_create_uses_title_but_body_refresh_preserves_manual_rename():
    day = date(2026, 12, 20)
    machines = {'node-a': {'platforms': {'boss': 'expected'}, 'updated_at': 0}}
    problems = ledger.problems([], machines, day, set())
    created, = ledger.plan(problems, [], [], machines, day)
    writes = []

    def api(method, path, data):
        writes.append((method, path, data))

    assert created['do'] == 'create'
    assert ledger.apply([created], api, 'owner') == []
    method, path, data = writes.pop()
    assert (method, path, data['title']) == ('POST', '/issues', '[BOSS] 没收到日报：node-a')

    issue = dict(number=7, key=created['key'], state='open', labels=data['labels'],
                 title='手动标题', body=data['body'])
    assert ledger.plan(problems, [issue], [], machines, day) == []
    issue['body'] = '历史统计'
    updated, = ledger.plan(problems, [issue], [], machines, day)
    assert updated['do'] == 'update' and updated['title'] == data['title']
    assert ledger.apply([updated], api, 'owner') == []
    assert writes == [('PATCH', '/issues/7', {'body': data['body']})]
