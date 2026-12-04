"""导出方案包：python scripts/export_scheme.py <输出目录> [--root 数据目录]
或 python scripts/export_scheme.py --default：写成随代码分发的默认方案 cloakup/schemes/default.json（提交、推送后新机器第一次启动自动带上；仓库公开，内容随之公开）。

方案包只有场景模板和测试事实（cloakup/scheme_package.py），不含岗位、任务、账号、候选人和授权记录，可以发给任何一台新机器。
写出 cloakup-scheme-<时间>.json 和同名 .sha256；只读数据库。数据库取法与 export_config.py 相同。
"""
import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from export_config import database_url  # noqa: E402
from cloakup.scheme_package import DEFAULT_SCHEME, export_scheme, manifest  # noqa: E402
from cloakup.storage import Database  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description='导出方案包（场景模板和测试事实，不含岗位、任务、账号、候选人）')
    parser.add_argument('out', nargs='?', help='输出目录')
    parser.add_argument('--default', action='store_true', help='写成随代码分发的默认方案 cloakup/schemes/default.json')
    parser.add_argument('--root', default=str(REPO / 'data'), help='工作台数据目录，与 web --root 相同')
    a = parser.parse_args()
    if bool(a.out) == a.default:raise SystemExit('请给出输出目录，或用 --default 写默认方案（二选一），没有做任何事。')
    bundle = export_scheme(Database(Path(a.root), database_url()))
    if a.default:
        DEFAULT_SCHEME.parent.mkdir(parents=True, exist_ok=True)
        DEFAULT_SCHEME.write_text(json.dumps(bundle, ensure_ascii=False, indent=1, sort_keys=True) + '\n', encoding='utf-8')
        print('已写入默认方案 ' + str(DEFAULT_SCHEME) + '：场景模板 ' + str(len(manifest(bundle)['scenario_template'])) + ' 个。提交并推送后，新机器第一次启动自动带上；已有机器用 import_scheme.py --default --overwrite 更新。')
        return 0
    out = Path(a.out);out.mkdir(parents=True, exist_ok=True)
    name = 'cloakup-scheme-' + datetime.fromtimestamp(bundle['exported_at']).strftime('%Y%m%d-%H%M%S') + '.json'
    data = json.dumps(bundle, ensure_ascii=False, indent=1, sort_keys=True).encode('utf-8')
    (out / name).write_bytes(data)
    (out / (name + '.sha256')).write_text(hashlib.sha256(data).hexdigest() + '  ' + name + '\n', encoding='utf-8')
    templates = manifest(bundle)['scenario_template']
    print('已导出 ' + str(out / name) + '：场景模板 ' + str(len(templates)) + ' 个')
    for ident, label in sorted(templates.items(), key=lambda kv: str(kv[1])):print('  ' + str(label) + '（' + ident + '）')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
