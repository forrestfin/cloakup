"""导出配置包（12-03 Windows 迁移，只迁配置）：python scripts/export_config.py <输出目录> [--root 数据目录]

写出 cloakup-config-<日期>.json、同名 .sha256 和 manifest.json（只有类别、记录标识和字段名，不含值）。只读数据库，不改任何记录。
数据库与工作台相同：取环境变量 DATABASE_URL；没有时用 <仓库>/data/docker/postgres-password 拼本机 Postgres（与 windows_run.py 相同）；都没有就不运行，免得读到空的 SQLite。
"""
import argparse
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:sys.path.insert(0, str(REPO))
from cloakup.config_migration import export_config, manifest  # noqa: E402
from cloakup.storage import Database  # noqa: E402


def database_url() -> str:
    if os.environ.get('DATABASE_URL'):return os.environ['DATABASE_URL']
    password = REPO / 'data' / 'docker' / 'postgres-password'
    if not password.exists():raise SystemExit('没有设置 DATABASE_URL，也找不到 ' + str(password) + '；不知道连哪个数据库，没有做任何事。')
    return 'postgresql+psycopg://cloakup:' + quote(password.read_text(encoding='utf-8').strip(), safe='') + '@127.0.0.1:5432/cloakup'


def main() -> int:
    parser = argparse.ArgumentParser(description='导出配置包（只迁配置，不迁候选人、会话、审计和运行记录）')
    parser.add_argument('out', help='输出目录')
    parser.add_argument('--root', default=str(REPO / 'data'), help='工作台数据目录，与 web --root 相同')
    a = parser.parse_args()
    bundle = export_config(Database(Path(a.root), database_url()))
    out = Path(a.out);out.mkdir(parents=True, exist_ok=True)
    name = 'cloakup-config-' + datetime.fromtimestamp(bundle['exported_at']).strftime('%Y%m%d-%H%M%S') + '.json'
    data = json.dumps(bundle, ensure_ascii=False, indent=1, sort_keys=True).encode('utf-8')
    (out / name).write_bytes(data)
    (out / (name + '.sha256')).write_text(hashlib.sha256(data).hexdigest() + '  ' + name + '\n', encoding='utf-8')
    summary = manifest(bundle)
    (out / 'manifest.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1, sort_keys=True), encoding='utf-8')
    print('已导出 ' + str(out / name) + '：' + '，'.join(f'{kind} {len(ids)} 条' for kind, ids in sorted(summary.items())) )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
