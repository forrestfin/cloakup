"""岗位审计记录的统一入口（12-12 岗位文档瘦身，设计 docs/superpowers/specs/2026-12-12-case-document-slimming-design.md）。

现场：审计记录是只追加的流水，却放在岗位文档里，占文档九成（两个大岗位各约 10MB），每读一次、每存一次岗位都跟着搬一遍。
第 1 批：所有读取改走这里。第 2 批（现在）：审计记录在自己的表里（storage.case_audit），岗位文档不再带 audit。

- 读：entries／count 查表；岗位上还带着的 audit（没迁走的旧文档，或这份内存对象刚写的）里不在表里的接在后面，已经在表里的不重复。
  没传 db 的（测试里手写的岗位）只看岗位上带着的。
- 写：CaseStore.audit 插入一行；保存岗位时 detach 把岗位上还带着的同步进表，存下去的文档不含 audit。
- 迁移：migrate 在工作台启动时把旧文档里的搬进表，核对每一条都在表里之后才从文档里去掉；对不上不删，记 audit_migration 记录并生成待办。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

MIGRATION = 'audit_migration'   # 迁移没完成的岗位各一条记录（attention 据此生成待办，迁移成功后删除）


def _filter(trail, kinds, since, until, candidate_id):
    if isinstance(kinds, str):kinds = (kinds,)
    out = []
    for entry in trail or []:
        if kinds is not None and entry.get('kind') not in kinds:continue
        at = entry.get('at', 0)
        if since is not None and at < since:continue
        if until is not None and at >= until:continue
        if candidate_id is not None and entry.get('candidate_id') != candidate_id:continue
        out.append(entry)
    return out


def _tail(rows, last):
    if last is None:return rows
    return rows[-last:] if last > 0 else []


def _carried(case, db):
    """岗位上还带着、但不在表里的记录（按原顺序）。"""
    trail = [e for e in (case or {}).get('audit') or [] if isinstance(e, dict)]
    if not trail:return []
    known = db.audit_known(case['id'], [db._audit_key(e) for e in trail])
    return [e for e in trail if db._audit_key(e)[:96] not in known]


def entries(case, db=None, *, kinds=None, since=None, until=None, candidate_id=None, last=None):
    """本岗位的审计记录，按写入先后。kinds：一个类型或几个类型；since 含、until 不含；candidate_id：只要这一位的；last：筛完后只要最后几条。"""
    case_id = (case or {}).get('id')
    if db is None or not case_id:return _tail(_filter((case or {}).get('audit'), kinds, since, until, candidate_id), last)
    rows = db.audit_query(case_id, kinds=kinds, since=since, until=until, candidate_id=candidate_id, last=last)
    extra = _filter(_carried(case, db), kinds, since, until, candidate_id)
    return _tail(rows + extra, last) if extra else rows


def count(case, db=None, *, kinds=None):
    """本岗位审计记录的条数（可按类型）。"""
    case_id = (case or {}).get('id')
    if db is None or not case_id:return len(_filter((case or {}).get('audit'), kinds, None, None, None))
    return db.audit_count(case_id, kinds=kinds) + len(_filter(_carried(case, db), kinds, None, None, None))


def detach(db, case):
    """保存岗位前用：把岗位上还带着的审计记录同步进表（已在表里的跳过），返回不含 audit 的文档（浅拷贝；岗位对象本身不动）。"""
    if 'audit' not in case:return case
    if case.get('audit'):db.audit_import(case['id'], case['audit'])
    return {k: v for k, v in case.items() if k != 'audit'}


def migrate(db, root=None):
    """把还放在岗位文档里的审计记录搬进表。每个岗位：先把整份文档备份到 <root>/backup/audit-migration/（已有就不覆盖），
    写表（可重复），核对文档里的每一条都在表里，才把文档里的 audit 去掉。对不上：文档不动，记 audit_migration 记录（生成待办）。
    返回 {'migrated': 几个岗位, 'failed': 几个岗位}。"""
    from .logbook import log
    result = {'migrated': 0, 'failed': 0}
    for doc in db.list('case'):
        trail = doc.get('audit')
        if not trail:continue
        case_id = doc['id'];label = (doc.get('job') or {}).get('label', '')
        try:
            if root is not None:
                folder = Path(root) / 'backup' / 'audit-migration';folder.mkdir(parents=True, exist_ok=True)
                target = folder / (case_id + '.json')
                if not target.exists():
                    tmp = target.with_suffix('.tmp');tmp.write_text(json.dumps(doc, ensure_ascii=False));tmp.replace(target)
            db.audit_import(case_id, trail)
            keys = {db._audit_key(e)[:96] for e in trail if isinstance(e, dict)}
            missing = len(keys - db.audit_known(case_id, list(keys)))
            if missing:raise ValueError(str(missing) + ' 条没有写进审计表')
            db.put('case', case_id, {k: v for k, v in doc.items() if k != 'audit'})
            db.delete(MIGRATION, case_id);result['migrated'] += 1
            log('state', type='audit_migration', actor='system', case_id=case_id, status='migrated', entries=len(trail))
        except Exception as exc:
            result['failed'] += 1
            missing = int(str(exc).split(' ')[0]) if str(exc).split(' ')[0].isdigit() else len(trail)
            db.put(MIGRATION, case_id, {'id': case_id, 'status': 'failed', 'label': label, 'missing': missing, 'entries': len(trail), 'error': (str(exc) or type(exc).__name__)[:200], 'at': time.time()})
            log('state', type='audit_migration', actor='system', case_id=case_id, status='failed', entries=len(trail), error=(str(exc) or type(exc).__name__)[:200])
    return result
