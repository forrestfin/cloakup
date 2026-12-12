"""回滚用：把审计表里的记录按先后写回岗位文档（12-12 岗位文档瘦身第 2 批之前的存法）。

只在要退回到第 2 批之前的代码时运行，运行前先停下工作台；可重复执行。表里的记录不删。
用法：python scripts/audit_to_documents.py <数据目录>（DATABASE_URL 按 CLAUDE.md“读线上数据”一节自己设置）
"""
import sys
from pathlib import Path

from cloakup.storage import Database


def main(root):
    db = Database(Path(root))
    for doc in db.list('case'):
        rows = db.audit_query(doc['id'])
        known = {db._audit_key(e)[:96] for e in rows}
        extra = [e for e in doc.get('audit') or [] if db._audit_key(e)[:96] not in known]
        db.put('case', doc['id'], {**doc, 'audit': rows + extra})
        print(doc['id'][:8], '写回', len(rows) + len(extra), '条')


if __name__ == '__main__':
    main(sys.argv[1])
