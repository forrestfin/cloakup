"""12-04 管理员：以后每台 Windows 机器都是新账号 + 新岗位，不迁移岗位；只分发跟岗位无关的方案（场景模板及其测试事实）。
方案包只带 scenario_template、scenario_test_context；岗位、任务、账号、候选人、场景版本与任务绑定、授权记录一律不带。"""
import copy
from types import SimpleNamespace

import pytest

from cloakup import scheme_package as S
from cloakup.scenario_workspace import DEFAULT_POLICY, DEFAULT_TEST_FACTS, ScenarioWorkspace
from cloakup.storage import Database

NOW = 1_800_000_000.0


def _template(ident, scenario, engine, website, revision, budget):
    policy = copy.deepcopy(DEFAULT_POLICY);policy['goal'] = '目标：' + budget
    return {'id': ident, 'name': engine + '方案', 'website': website, 'scenario': scenario, 'engine': engine, 'revision': revision,
            'policy': policy, 'created_at': 1.0, 'updated_at': 2.0, 'origin': 'administrator'}


def _put(db, kind, ident, payload, times):
    for i in range(times):db.put(kind, ident, {**payload, 'revision': i + 1})  # 库里的修订号与记录里的 revision 一致（模拟多次保存）


def _source(tmp_path):
    db = Database(tmp_path)
    boss = _template('a' * 32, '候选人寻访与跟进', 'boss_sourcing', 'https://www.zhipin.com', 3, 'boss-v3')
    liepin = _template('b' * 32, '岗位寻访和获取简历', 'liepin_sourcing', 'https://www.liepin.com', 2, 'liepin-v2')
    _put(db, 'scenario_template', boss['id'], boss, 3);_put(db, 'scenario_template', liepin['id'], liepin, 2)
    for t in (boss, liepin):db.put('scenario_test_context', t['id'], {'id': t['id'], 'revision': 1, 'facts': {**DEFAULT_TEST_FACTS, 'role': t['engine'] + '测试岗位'}})
    # 不该带走的：岗位、任务、账号任务、场景版本、任务绑定、授权记录、全局追聊策略
    for kind in ('case', 'task', 'account_task', 'scenario_version', 'scenario_binding', 'disclosure_consent', 'followup_policy', 'scenario_apply'):
        db.put(kind, 'c' * 32, {'id': 'c' * 32, 'secret': '张三'})
    return db, boss, liepin


def _workspace(db):
    return ScenarioWorkspace(SimpleNamespace(db=db, definitions=SimpleNamespace(list=lambda: []), cases=SimpleNamespace(list=lambda: [])))


def test_export_carries_only_scenario_templates_and_test_facts(tmp_path):
    db, boss, liepin = _source(tmp_path)
    bundle = S.export_scheme(db)
    assert bundle['format'] == S.FORMAT and set(bundle) == {'format', 'exported_at', 'documents'}
    assert {(d['kind'], d['id']) for d in bundle['documents']} == {('scenario_template', boss['id']), ('scenario_template', liepin['id']),
                                                                     ('scenario_test_context', boss['id']), ('scenario_test_context', liepin['id'])}
    assert '张三' not in str(bundle)
    assert S.manifest(bundle) == {'scenario_template': {boss['id']: boss['name'], liepin['id']: liepin['name']}}


def test_import_into_fresh_machine_creates_usable_templates(tmp_path):
    db, boss, liepin = _source(tmp_path / 'old');bundle = S.export_scheme(db)
    new = Database(tmp_path / 'new')
    report = S.import_scheme(new, bundle, now=NOW)
    assert sorted((r['id'], r['action']) for r in report) == [(boss['id'], 'created'), (liepin['id'], 'created')]
    imported = new.get('scenario_template', boss['id'])
    assert imported['policy'] == boss['policy'] and imported['revision'] == 1 and imported['imported_at'] == NOW
    assert new.get('scenario_test_context', boss['id'])['facts']['role'] == 'boss_sourcing测试岗位'
    # 导入的模板能在工作台里照常保存（记录里的 revision 和库里的修订号一致）
    ws = _workspace(new);policy = copy.deepcopy(imported['policy']);policy['goal'] = '目标：edited'
    assert ws.save(boss['id'], {'expected_revision': 1, 'policy': policy})['revision'] == 2


def test_import_skips_existing_scenarios_without_overwrite(tmp_path):
    # 新机器上已经建过任务：工作台按任务场景自动生成了同场景的默认模板（另一个 id）。默认不覆盖，报告里说明。
    db, boss, liepin = _source(tmp_path / 'old');bundle = S.export_scheme(db)
    new = Database(tmp_path / 'new')
    local = _template('d' * 32, boss['scenario'], 'boss_sourcing', 'https://www.zhipin.com', 1, 'default');new.put('scenario_template', local['id'], local)
    report = {r['id']: r for r in S.import_scheme(new, bundle, now=NOW)}
    assert report[boss['id']]['action'] == 'skipped' and report[boss['id']]['existing_id'] == 'd' * 32
    assert new.get('scenario_template', 'd' * 32)['policy']['goal'] == '目标：default'
    with pytest.raises(FileNotFoundError):new.get('scenario_template', boss['id'])
    assert report[liepin['id']]['action'] == 'created'


def test_overwrite_replaces_policy_on_the_existing_template(tmp_path):
    db, boss, liepin = _source(tmp_path / 'old');bundle = S.export_scheme(db)
    new = Database(tmp_path / 'new')
    local = _template('d' * 32, boss['scenario'], 'boss_sourcing', 'https://www.zhipin.com', 2, 'default');_put(new, 'scenario_template', local['id'], local, 2)
    report = {r['id']: r for r in S.import_scheme(new, bundle, overwrite=True, now=NOW)}
    assert report[boss['id']]['action'] == 'replaced' and report[boss['id']]['existing_id'] == 'd' * 32
    replaced = new.get('scenario_template', 'd' * 32)
    assert replaced['policy'] == boss['policy'] and replaced['revision'] == 3 and replaced['created_at'] == local['created_at']
    assert new.get('scenario_test_context', 'd' * 32)['facts']['role'] == 'boss_sourcing测试岗位'
    policy = copy.deepcopy(replaced['policy']);policy['goal'] = '目标：edited'
    assert _workspace(new).save('d' * 32, {'expected_revision': 3, 'policy': policy})['revision'] == 4


def test_import_is_repeatable(tmp_path):
    db, *_ = _source(tmp_path / 'old');bundle = S.export_scheme(db)
    new = Database(tmp_path / 'new');S.import_scheme(new, bundle, now=NOW)
    assert {r['action'] for r in S.import_scheme(new, bundle, now=NOW)} == {'skipped'}


def test_import_rejects_foreign_bundles(tmp_path):
    new = Database(tmp_path)
    with pytest.raises(ValueError, match='方案包'):S.import_scheme(new, {'format': 1, 'documents': []}, now=NOW)
    bad = {'format': S.FORMAT, 'exported_at': NOW, 'documents': [{'kind': 'case', 'id': 'c' * 32, 'payload': {}}]}
    with pytest.raises(ValueError, match='case'):S.import_scheme(new, bad, now=NOW)
    assert new.list('case') == []


def test_scripts_round_trip_and_refuse_a_damaged_bundle(tmp_path):
    import os, subprocess, sys
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    _source(tmp_path / 'old')
    run = lambda script, *args, db: subprocess.run([sys.executable, str(repo / 'scripts' / script), *args], capture_output=True, text=True,
                                                    env={**os.environ, 'DATABASE_URL': 'sqlite:///' + str(db / 'data' / 'cloakup.db')})
    out = run('export_scheme.py', str(tmp_path / 'pkg'), '--root', str(tmp_path / 'old'), db=tmp_path / 'old')
    assert out.returncode == 0 and '场景模板 2 个' in out.stdout and '张三' not in out.stdout
    [bundle] = list((tmp_path / 'pkg').glob('cloakup-scheme-*.json'))
    (tmp_path / 'new' / 'data').mkdir(parents=True)
    ok = run('import_scheme.py', str(bundle), '--root', str(tmp_path / 'new'), db=tmp_path / 'new')
    assert ok.returncode == 0 and ok.stdout.count('已新建') == 2
    bundle.write_bytes(bundle.read_bytes() + b' ')
    bad = run('import_scheme.py', str(bundle), '--root', str(tmp_path / 'new'), db=tmp_path / 'new')
    assert bad.returncode != 0 and 'sha256' in bad.stderr
