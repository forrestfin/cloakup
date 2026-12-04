"""把配置包导入新建的空库（12-03 Windows 迁移）：python scripts/import_config.py <配置包.json> [--root 数据目录]

先核对同名 .sha256，对不上就不导入。导入后所有账号任务是“管理员暂停”、每日首聊额度为 0（观察期后由管理员恢复，原值打印在屏幕上，
也记在 migration_cutover/current 的 original_daily_new_limit 里）。同一个包重跑不重复写；库里已有别的配置包或同名配置就拒绝。
数据库取法与 export_config.py 相同。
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
from cloakup.config_migration import import_config  # noqa: E402
from cloakup.storage import Database  # noqa: E402


def restore_text(originals) -> str:
    """观察期后要恢复的首聊额度：工作台按任务恢复（task:<编号>）；岗位上的 case:* 原值只作参考，跟着任务设置走，不要手动改。"""
    items = sorted(originals.items());tasks = [(k, v) for k, v in items if k.startswith('task:')];rest = [(k, v) for k, v in items if not k.startswith('task:')]
    lines = ['观察期结束后，在工作台「岗位与首聊额度 → 每日首聊总额」恢复为：'] + ['  ' + k + ' = ' + str(v) for k, v in tasks]
    if rest:lines += ['仅供参考，不要手动改：'] + ['  ' + k + ' = ' + str(v) for k, v in rest]
    return '\n'.join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description='把配置包导入新建的空库')
    parser.add_argument('bundle', help='export_config.py 写出的 cloakup-config-<日期>.json')
    parser.add_argument('--root', default=str(REPO / 'data'), help='工作台数据目录，与 web --root 相同')
    a = parser.parse_args()
    path = Path(a.bundle);check = path.with_name(path.name + '.sha256')
    if not check.exists():raise SystemExit('找不到 ' + str(check) + '：无法核对配置包是否完整，没有导入任何内容。')
    data = path.read_bytes()
    if check.read_text(encoding='utf-8').split()[0] != hashlib.sha256(data).hexdigest():raise SystemExit('配置包的 sha256 与 ' + check.name + ' 不一致（文件可能拷坏或被改过），没有导入任何内容。')
    root = Path(a.root);logbook.configure(root)
    db = Database(root, database_url())
    try:result = import_config(db, json.loads(data.decode('utf-8')), now=time.time())
    except ValueError as exc:raise SystemExit(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=1, sort_keys=True))
    cut = db.get('migration_cutover', 'current')
    print('已导入。所有账号任务处于管理员暂停，每日首聊额度为 0，迁移演练标记已打开。')
    print(restore_text(cut['original_daily_new_limit']))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
