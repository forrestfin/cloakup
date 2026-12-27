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
    assert {r['action'] for r in S.import_scheme(new, bundle, overwrite=True, now=NOW)} == {'unchanged'}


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


def test_seed_default_fills_only_an_empty_machine(tmp_path):
    # 12-04 管理员选定：调好的方案随代码仓库分发，新机器第一次启动（库里还没有任何场景模板）时自动带上；已有模板的机器（如 Mac）不动。
    import json
    db, boss, liepin = _source(tmp_path / 'old');path = tmp_path / 'default.json'
    path.write_text(json.dumps(S.export_scheme(db), ensure_ascii=False), encoding='utf-8')
    new = Database(tmp_path / 'new')
    report = S.seed_default(new, path, now=NOW)
    assert sorted(r['action'] for r in report) == ['created', 'created'] and new.get('scenario_template', boss['id'])['policy'] == boss['policy']
    assert S.seed_default(new, path, now=NOW) is None  # 已有模板：不再导
    assert S.seed_default(db, path, now=NOW) is None and db.get('scenario_template', boss['id'])['revision'] == 3
    assert S.seed_default(Database(tmp_path / 'empty'), tmp_path / 'missing.json', now=NOW) is None


def test_shipped_default_scheme_has_boss_and_liepin_templates():
    import json
    bundle = json.loads(S.DEFAULT_SCHEME.read_text(encoding='utf-8'))
    S._check(bundle)
    templates = [d['payload'] for d in bundle['documents'] if d['kind'] == 'scenario_template']
    assert sorted(t['engine'] for t in templates) == ['boss_sourcing', 'liepin_sourcing']
    # 12-04 管理员：猎聘只留一份，用第 3 版内容覆盖第 2 版，挂在新任务的默认场景名称下，新机器新建的猎聘任务直接配上最新方案。
    from cloakup.scenarios import SCENARIOS
    liepin = next(t for t in templates if t['engine'] == 'liepin_sourcing')
    assert liepin['scenario'] == SCENARIOS['liepin_sourcing']['default_scenario']
    assert any('不做任何批量操作' in step for step in liepin['policy']['plan']['risks'] + liepin['policy']['plan']['steps'])
    assert 'kind=jd' in liepin['policy']['conversation_prompt']
    assert {d['kind'] for d in bundle['documents']} == {'scenario_template', 'scenario_test_context'}


def test_serve_seeds_the_default_scheme_on_a_fresh_machine(monkeypatch, tmp_path):
    from cloakup import workbench
    seeded = []
    class FakeManager:
        def __init__(self, root): self.db = 'db-of-' + str(root)
        def close(self): pass
    class FakeServer:
        server_port = 8765
        def serve_forever(self): raise KeyboardInterrupt()
        def server_close(self): pass
    monkeypatch.setattr(workbench, 'Workbench', FakeManager)
    monkeypatch.setattr(workbench, 'make_server', lambda manager, port: FakeServer())
    monkeypatch.setattr(S, 'on_start', lambda db, *a, **k: seeded.append(db))
    # 隔离真实监控线程，避免 FakeManager/FakeServer 缺少事件循环导致线程异常
    monkeypatch.setattr(workbench, "watch_loop", lambda a, b: None)
    workbench.serve(tmp_path, 0)
    assert seeded == ['db-of-' + str(tmp_path)]


def test_import_default_flag_updates_an_existing_machine(tmp_path):
    # 已有机器更新默认方案：import_scheme.py --default --overwrite（仓库里的默认方案由 git 保证完整，不要 .sha256）。
    import os, subprocess, sys
    from pathlib import Path
    repo = Path(__file__).resolve().parents[1]
    (tmp_path / 'data').mkdir()
    env = {**os.environ, 'DATABASE_URL': 'sqlite:///' + str(tmp_path / 'data' / 'cloakup.db')}
    run = lambda *args: subprocess.run([sys.executable, str(repo / 'scripts' / 'import_scheme.py'), *args, '--root', str(tmp_path)], capture_output=True, text=True, env=env)
    first = run('--default')
    assert first.returncode == 0 and first.stdout.count('已新建') == 2
    again = run('--default', '--overwrite')
    assert again.returncode == 0 and again.stdout.count('已是最新') == 2  # 内容没变：不写、不加修订号
    both = run('x.json', '--default')
    assert both.returncode != 0 and '二选一' in both.stderr


def test_sourcing_task_must_pick_an_existing_scenario(tmp_path):
    # 12-04 管理员：一个网站 + 场景就是一份独立的方案。某网站已有方案时，寻访任务的“业务场景”只能选已有的，
    # 不能随手填新名字（11-30～12-02 猎聘就是这样多出一份模板）；要新增场景只能在“高级 → 场景模板”明确新建。
    from cloakup.platform import TaskStore
    from cloakup.scenario_workspace import scenario_choices
    db = Database(tmp_path)
    db.put('scenario_template', 'b' * 32, _template('b' * 32, '岗位寻访和获取简历', 'liepin_sourcing', 'https://www.liepin.com', 1, 'x'))
    assert scenario_choices(db, 'liepin_sourcing') == ['候选人寻访与跟进', '岗位寻访和获取简历']
    store = TaskStore(db)
    base = {'name': '猎聘寻访', 'website': 'https://h.liepin.com/', 'engine': 'liepin_sourcing', 'goal': '取得简历', 'case_ids': ['a' * 32]}
    with pytest.raises(ValueError, match='只能从已有场景中选择'):store.save({'config': {**base, 'scenario': '随手填的新场景'}})
    t = store.save({'config': {**base, 'scenario': '候选人寻访与跟进'}})
    assert t['config']['scenario'] == '候选人寻访与跟进'


def test_existing_task_keeps_its_legacy_scenario_until_merged(tmp_path):
    # 旧任务已有的场景名称（合并前的“岗位寻访和获取简历”）原样再保存不拦，免得合并前改不了别的配置。
    from cloakup.platform import TaskStore
    db = Database(tmp_path);store = TaskStore(db)
    base = {'name': '猎聘寻访', 'website': 'https://h.liepin.com/', 'engine': 'liepin_sourcing', 'goal': '取得简历', 'case_ids': ['a' * 32]}
    t = store.save({'config': {**base, 'scenario': '旧名字'}})  # 库里还没有方案时不限制
    db.put('scenario_template', 'e' * 32, _template('e' * 32, '候选人寻访与跟进', 'liepin_sourcing', 'https://www.liepin.com', 1, 'x'))
    again = store.save({'expected_revision': t['revision'], 'config': {**base, 'scenario': '旧名字', 'goal': '改了目标'}}, t['id'])
    assert again['config']['scenario'] == '旧名字'


def test_bootstrap_never_adds_a_second_template_for_a_site(tmp_path):
    # 某网站已有方案时，工作台不再按任务另建模板（只在这个网站还没有任何方案时，按任务生成第一份）。
    db = Database(tmp_path)
    db.put('scenario_template', 'b' * 32, _template('b' * 32, '岗位寻访和获取简历', 'liepin_sourcing', 'https://www.liepin.com', 1, 'x'))
    task = {'id': 'f' * 32, 'revision': 1, 'config': {'engine': 'liepin_sourcing', 'website': 'https://h.liepin.com/', 'scenario': '另一个名字', 'execution': {}}}
    ScenarioWorkspace(SimpleNamespace(db=db, definitions=SimpleNamespace(list=lambda: [task]), cases=SimpleNamespace(list=lambda: [])))
    assert sorted(t['scenario'] for t in db.list('scenario_template') if t['engine'] == 'liepin_sourcing') == ['岗位寻访和获取简历']


def _repo_file(tmp_path, db):
    import json
    path = tmp_path / 'default.json';path.write_text(json.dumps(S.export_scheme(db), ensure_ascii=False), encoding='utf-8');return path


def test_follower_machine_syncs_from_the_repository_on_start(tmp_path, monkeypatch):
    # 12-04 管理员选“以仓库为准”：非方案机器（Windows 启动器默认 CLOAKUP_SCHEME_SOURCE=0）每次启动都把本机方案同步成仓库里的版本，留历史。
    monkeypatch.setenv('CLOAKUP_SCHEME_SOURCE', '0')
    src, boss, liepin = _source(tmp_path / 'src');path = _repo_file(tmp_path, src)
    local = Database(tmp_path / 'local')
    old = _template('d' * 32, boss['scenario'], 'boss_sourcing', 'https://www.zhipin.com', 1, '本机旧方案');local.put('scenario_template', old['id'], old)
    report = {r['id']: r['action'] for r in S.on_start(local, path, now=NOW)}
    assert report == {boss['id']: 'replaced', liepin['id']: 'created'}
    assert local.get('scenario_template', 'd' * 32)['policy'] == boss['policy']
    assert {r['action'] for r in S.on_start(local, path, now=NOW)} == {'unchanged'}  # 再启动：没变就不写、不加修订号
    assert local.get('scenario_template', 'd' * 32)['revision'] == 2


def test_scheme_machine_only_seeds_an_empty_database(tmp_path, monkeypatch):
    # 方案机器（没设或设为 1，如 Mac 的 Docker）：不被仓库覆盖，只在库里还没有方案时带上默认方案。
    monkeypatch.delenv('CLOAKUP_SCHEME_SOURCE', raising=False)
    src, boss, liepin = _source(tmp_path / 'src');path = _repo_file(tmp_path, src)
    local = Database(tmp_path / 'local')
    old = _template('d' * 32, boss['scenario'], 'boss_sourcing', 'https://www.zhipin.com', 1, '本机调过的方案');local.put('scenario_template', old['id'], old)
    assert S.on_start(local, path, now=NOW) is None and local.get('scenario_template', 'd' * 32)['policy']['goal'] == '目标：本机调过的方案'


def test_follower_machine_cannot_edit_schemes(tmp_path, monkeypatch):
    db, boss, liepin = Database(tmp_path), None, None
    db.put('scenario_template', 'b' * 32, _template('b' * 32, '候选人寻访与跟进', 'liepin_sourcing', 'https://www.liepin.com', 1, 'x'))
    db.put('scenario_test_context', 'b' * 32, {'id': 'b' * 32, 'revision': 1, 'facts': dict(DEFAULT_TEST_FACTS)})
    ws = _workspace(db);policy = copy.deepcopy(db.get('scenario_template', 'b' * 32)['policy']);policy['goal'] = '想改'
    monkeypatch.setenv('CLOAKUP_SCHEME_SOURCE', '0')
    with pytest.raises(ValueError, match='以代码仓库为准'):ws.save('b' * 32, {'expected_revision': 1, 'policy': policy})
    with pytest.raises(ValueError, match='以代码仓库为准'):ws.create({'website': 'https://www.zhipin.com', 'scenario': '另一个场景'})
    with pytest.raises(ValueError, match='以代码仓库为准'):ws.test_context('b' * 32, {'expected_revision': 1, 'facts': dict(DEFAULT_TEST_FACTS)})
    assert ws.catalog()['repo_managed'] is True
    monkeypatch.setenv('CLOAKUP_SCHEME_SOURCE', '1')
    assert ws.save('b' * 32, {'expected_revision': 1, 'policy': policy})['revision'] == 2 and ws.catalog()['repo_managed'] is False


def test_windows_launcher_defaults_to_follower(tmp_path):
    import runpy
    from pathlib import Path
    mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts' / 'windows_run.py'))
    (tmp_path / 'data' / 'docker').mkdir(parents=True);(tmp_path / 'data' / 'docker' / 'postgres-password').write_text('pw')
    assert mod['load_env'](tmp_path)['CLOAKUP_SCHEME_SOURCE'] == '0'
    (tmp_path / 'data' / 'docker' / 'runtime.env').write_text('CLOAKUP_SCHEME_SOURCE=1\n')
    assert mod['load_env'](tmp_path)['CLOAKUP_SCHEME_SOURCE'] == '1'
