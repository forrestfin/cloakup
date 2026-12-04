"""方案包（12-04 管理员：以后每台 Windows 机器都是新账号 + 新岗位，不迁移岗位，只分发跟岗位无关的方案）。

方案包只带场景模板（scenario_template：网站 + 场景的通用策略、话术模板、规划提示词、通用执行参数）和每个模板的测试事实
（scenario_test_context）。岗位、任务、账号、候选人、场景版本与任务绑定（应用到任务时在新机器上重新生成）、授权记录、
全局追聊策略（已改为各任务自己设置）一律不带。

导入可以在工作台已运行时做，不要求空库：同 id 或同一“网站 + 场景”已有模板时默认跳过；overwrite=True 时把方案换进已有的
那份模板（保留它的 id，修订号加 1，留历史版本）。导入后还要在新机器上把模板应用到任务（会做隔离验收）才对任务生效。
"""
import copy
import json
import time
from pathlib import Path

from .scenario_workspace import DEFAULT_TEST_FACTS, same_scenario, template_engine

FORMAT = 'cloakup-scheme/1'
KINDS = ('scenario_template', 'scenario_test_context')
# 12-04 管理员选定：调好的方案随代码仓库分发（仓库公开，方案内容随之公开，管理员已确认），新机器第一次启动时自动带上。
DEFAULT_SCHEME = Path(__file__).with_name('schemes') / 'default.json'
REPO_MANAGED_TEXT = '这台机器的方案以代码仓库为准，不能在这里修改；请在方案机器上修改，导出（scripts/export_scheme.py --default）并推送后，在这里更新代码。'


def is_follower() -> bool:
    """12-04 管理员选“以仓库为准”：CLOAKUP_SCHEME_SOURCE=0 的机器（Windows 启动器的默认值）跟随仓库，启动时同步、不能本机修改方案。
    没设或设为 1 的是方案机器（如 Mac 的 Docker）：方案在这里调，不被仓库覆盖。"""
    import os
    return os.environ.get('CLOAKUP_SCHEME_SOURCE') == '0'


def export_scheme(db) -> dict:
    docs = []
    for template in sorted(db.list('scenario_template'), key=lambda t: t['id']):
        docs.append({'kind': 'scenario_template', 'id': template['id'], 'payload': copy.deepcopy(template)})
        try:context = db.get('scenario_test_context', template['id'])
        except FileNotFoundError:continue
        docs.append({'kind': 'scenario_test_context', 'id': template['id'], 'payload': copy.deepcopy(context)})
    return {'format': FORMAT, 'exported_at': time.time(), 'documents': docs}


def manifest(bundle: dict) -> dict:
    return {'scenario_template': {d['id']: d['payload'].get('name') for d in bundle['documents'] if d['kind'] == 'scenario_template'}}


def _check(bundle):
    if not isinstance(bundle, dict) or bundle.get('format') != FORMAT:raise ValueError('这不是方案包（格式应为 ' + FORMAT + '），没有导入任何内容')
    for d in bundle.get('documents') or []:
        if d.get('kind') not in KINDS:raise ValueError('方案包里有不该有的类别 ' + str(d.get('kind')) + '（方案包只带场景模板和测试事实），没有导入任何内容')
        if d['kind'] == 'scenario_template' and not all(isinstance(d['payload'].get(k), str) for k in ('id', 'scenario')):raise ValueError('方案包里有不完整的场景模板，没有导入任何内容')


def _write_context(db, target, facts):
    try:current = db.get('scenario_test_context', target)
    except FileNotFoundError:
        db.put('scenario_test_context', target, {'id': target, 'revision': 1, 'facts': copy.deepcopy(facts or DEFAULT_TEST_FACTS)}, expected=0)
        return
    if facts is None or facts == current.get('facts'):return
    current.update(facts=copy.deepcopy(facts), revision=current['revision'] + 1)
    db.put('scenario_test_context', target, current, expected=current['revision'] - 1, history=True)


def import_scheme(db, bundle: dict, *, overwrite: bool = False, now: float) -> list[dict]:
    """把方案包写进当前库，返回每个模板的处理结果：created（新建）、skipped（已有，未改）、replaced（overwrite 时换进已有模板）。"""
    _check(bundle)
    contexts = {d['id']: d['payload'].get('facts') for d in bundle['documents'] if d['kind'] == 'scenario_test_context'}
    report = []
    for d in [d for d in bundle['documents'] if d['kind'] == 'scenario_template']:
        incoming = copy.deepcopy(d['payload']);engine = template_engine(incoming)
        existing = next((t for t in db.list('scenario_template') if t['id'] == incoming['id']), None) \
            or next((t for t in db.list('scenario_template') if same_scenario(t, engine, incoming['scenario'])), None)
        row = {'id': incoming['id'], 'name': incoming.get('name'), 'scenario': incoming['scenario']}
        if existing is None:
            # 库里的修订号从 1 起，记录里的 revision 必须跟着是 1，工作台保存时按它核对。
            db.put('scenario_template', incoming['id'], {**incoming, 'revision': 1, 'imported_at': now}, expected=0, history=True)
            _write_context(db, incoming['id'], contexts.get(incoming['id']))
            report.append({**row, 'action': 'created'})
        elif not overwrite:
            report.append({**row, 'action': 'skipped', 'existing_id': existing['id']})
        elif all(existing.get(k) == incoming.get(k) for k in ('policy', 'name', 'scenario')):
            _write_context(db, existing['id'], contexts.get(incoming['id']))
            report.append({**row, 'action': 'unchanged', 'existing_id': existing['id']})
        else:
            record = {**incoming, 'id': existing['id'], 'revision': existing['revision'] + 1, 'created_at': existing.get('created_at'), 'updated_at': now, 'imported_at': now}
            db.put('scenario_template', existing['id'], record, expected=existing['revision'], history=True)
            _write_context(db, existing['id'], contexts.get(incoming['id']))
            report.append({**row, 'action': 'replaced', 'existing_id': existing['id']})
    return report


def seed_default(db, path: Path = DEFAULT_SCHEME, *, now: float | None = None) -> list[dict] | None:
    """新机器第一次启动：库里还没有任何场景模板时，导入随代码分发的默认方案包。已有模板（老机器、已经导入过或建过任务）就什么都不做，返回 None。"""
    if db.list('scenario_template') or not Path(path).exists():return None
    report = import_scheme(db, json.loads(Path(path).read_text(encoding='utf-8')), now=time.time() if now is None else now)
    from .logbook import log
    log('state', type='scheme_seed', actor='system', reason='default_scheme_first_start', created=[r['id'] for r in report if r['action'] == 'created'])
    return report


def on_start(db, path: Path = DEFAULT_SCHEME, *, now: float | None = None) -> list[dict] | None:
    """工作台启动时调用。跟随仓库的机器：把本机方案同步成仓库里的版本（没变的不写；变了的换进去、留历史）；
    方案机器：只在库里还没有任何方案时带上默认方案。返回处理结果，没有动作时返回 None。"""
    if not Path(path).exists():return None
    if not is_follower():return seed_default(db, path, now=now)
    report = import_scheme(db, json.loads(Path(path).read_text(encoding='utf-8')), overwrite=True, now=time.time() if now is None else now)
    changed = [r for r in report if r['action'] in ('created', 'replaced')]
    if changed:
        from .logbook import log
        log('state', type='scheme_sync', actor='system', reason='repo_scheme_changed', changed=[{'id': r.get('existing_id') or r['id'], 'action': r['action']} for r in changed])
    return report
