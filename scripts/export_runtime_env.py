"""在 Mac 上运行：从正在用的 app 容器读出模型、浏览器授权和飞书凭据，写进 data/docker/runtime.env，供 Windows 启动器使用。

文件只新建不覆盖，权限 0600；屏幕上只打印写了哪些键名，不打印任何值。
"""
import json
import os
import subprocess
from pathlib import Path

root = Path(__file__).resolve().parents[1]
KEYS = ('ANTHROPIC_BASE_URL', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY', 'CLOAKUP_MODEL', 'CLOAKUP_API_COMPAT', 'CLOAKBROWSER_LICENSE_KEY', 'LARK_APP_ID', 'LARK_APP_SECRET')
target = root / 'data' / 'docker' / 'runtime.env'
if target.exists():raise SystemExit(str(target) + ' 已存在，没有覆盖。确认要重新导出时，先自己核对并删除这个文件再运行。')
container = subprocess.check_output(['docker', 'compose', 'ps', '-a', '-q', 'app'], cwd=root, text=True).strip().splitlines()
if not container:raise SystemExit('找不到 app 容器（可能已被 docker compose down 删除），没有写任何文件。')
metadata = json.loads(subprocess.check_output(['docker', 'inspect', container[0]], text=True))[0]
settings = dict(item.split('=', 1) for item in metadata['Config']['Env'] if '=' in item)
written = [key for key in KEYS if settings.get(key)]
if not written:raise SystemExit('app 容器里这些键都是空的：' + '、'.join(KEYS) + '；没有写任何文件。')
target.parent.mkdir(parents=True, exist_ok=True)
fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:f.write(''.join(key + '=' + settings[key] + '\n' for key in written))
print('已写入 ' + str(target) + '（权限 0600）：' + '、'.join(written))
missing = [key for key in KEYS if key not in written]
if missing:print('容器里为空、没有写入：' + '、'.join(missing))
raise SystemExit(0)
