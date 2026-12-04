"""导入方案包：python scripts/import_scheme.py <cloakup-scheme-<时间>.json> [--overwrite] [--root 数据目录]
或 python scripts/import_scheme.py --default [--overwrite]：导入随代码分发的默认方案 cloakup/schemes/default.json（由 git 保证完整，不需要 .sha256）。

先核对同名 .sha256。可以在工作台运行时导入，不要求空库：同 id 或同一“网站 + 场景”已有模板时默认跳过，
加 --overwrite 才把方案换进已有模板（保留它的 id，留历史版本）。导入后要在工作台“高级 → 场景模板”把模板应用到任务，
经隔离验收后才对任务生效。数据库取法与 export_config.py 相同。
"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_config import database_url  # noqa: E402
from cloakup import logbook  # noqa: E402
from cloakup.scheme_package import DEFAULT_SCHEME, import_scheme  # noqa: E402
from cloakup.storage import Database  # noqa: E402

ACTIONS = {'unchanged': '已是最新，未改动', 'created': '已新建', 'skipped': '已有同场景模板，未改动（要替换请加 --overwrite）', 'replaced': '已替换进已有模板'}


def main() -> int:
    parser = argparse.ArgumentParser(description='导入方案包（场景模板和测试事实）')
    parser.add_argument('bundle', nargs='?', help='export_scheme.py 写出的 cloakup-scheme-<时间>.json')
    parser.add_argument('--default', action='store_true', help='导入随代码分发的默认方案 cloakup/schemes/default.json')
    parser.add_argument('--overwrite', action='store_true', help='同场景已有模板时用方案包里的替换它')
    parser.add_argument('--root', default=str(REPO / 'data'), help='工作台数据目录，与 web --root 相同')
    a = parser.parse_args()
    if bool(a.bundle) == a.default:raise SystemExit('请给出方案包路径，或用 --default 导入随代码分发的默认方案（二选一），没有做任何事。')
    if a.default:
        path = DEFAULT_SCHEME
        if not path.exists():raise SystemExit('找不到默认方案 ' + str(path) + '，没有导入任何内容。')
        data = path.read_bytes()
    else:
        path = Path(a.bundle);check = path.with_name(path.name + '.sha256')
        if not check.exists():raise SystemExit('找不到 ' + str(check) + '：无法核对方案包是否完整，没有导入任何内容。')
        data = path.read_bytes()
        if check.read_text(encoding='utf-8').split()[0] != hashlib.sha256(data).hexdigest():raise SystemExit('方案包的 sha256 与 ' + check.name + ' 不一致（文件可能拷坏或被改过），没有导入任何内容。')
    root = Path(a.root);logbook.configure(root)
    try:report = import_scheme(Database(root, database_url()), json.loads(data.decode('utf-8')), overwrite=a.overwrite, now=time.time())
    except ValueError as exc:raise SystemExit(str(exc))
    logbook.log('state', type='scheme_import', actor='admin', reason='scheme_package', bundle=path.name, overwrite=a.overwrite,
                results=[{k: r.get(k) for k in ('id', 'action', 'existing_id')} for r in report])
    for r in report:
        print(str(r['name']) + '（' + r['scenario'] + '）：' + ACTIONS[r['action']] + ('，本机模板 ' + r['existing_id'] if r.get('existing_id') else ''))
    print('下一步：工作台“高级 → 场景模板”，把模板应用到任务（会做隔离验收），之后对任务生效。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
