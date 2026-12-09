"""平台浏览器隔离校验（12-09 Windows 去掉 VNC Task 2）：每个平台的执行浏览器用自己的资料目录和指纹种子。
资料目录共用、嵌套，或种子相同（多半是复制了资料目录），两个平台会被看成同一台设备：启动前拒绝、记库（待办由 attention 生成）、按页面问题暂停。
种子文件 <资料目录>/.cloakbrowser-seed 由 CloakBrowser 自己读写（十进制 + 换行）；本模块只在还没有有效种子时（缺失，或内容不是范围内的十进制）预先写一个不与其他平台相同的，
有效的种子从不改写、不删；无效的种子文件会被这个新种子覆盖（CloakBrowser 对无效种子同样另取新种子）。"""
from __future__ import annotations

import random
import time
from pathlib import Path

from cloakbrowser.config import PROFILE_SEED_FILE, SEED_MAX, SEED_MIN

from .logbook import log
from .pacing import jitter
from .sourcing import SourcingError
from .sourcing_platform import adapter_for, has_adapter, registered

KIND = 'browser_isolation'  # 库里文档种类，id 为平台名
WHY = {'same_dir': '是同一个目录（例如建了链接）', 'nested_dir': '互相包含（一个在另一个里面）'}
# 12-09 终审：资料目录读出错（OSError）先有上限地重读，Windows 上杀毒、同步软件短暂锁住目录不至于暂停任务；每次等 jitter(0.3)，最多 1 秒。
READ_RETRIES = 2
READ_WAIT_CAP = 1.0


class BrowserIsolationError(SourcingError):
    error_level = 'page'
    error_code = 'browser_isolation'


def label(platform) -> str:
    return (adapter_for(platform).label or platform) if platform else '其他平台'


def profile_of(root: Path, platform: str) -> Path:
    return Path(root) / adapter_for(platform).profile_dir


def read_seed(profile: Path) -> int | None:
    """资料目录里 CloakBrowser 的种子；缺失、不是十进制或不在范围内返回 None（本函数不删不改；prepare 会把无效的种子文件覆盖成新种子）。其他读取错误（OSError）照抛。"""
    try:text = (Path(profile) / PROFILE_SEED_FILE).read_bytes().decode('ascii', 'replace').strip()
    except FileNotFoundError:return None
    return int(text) if text.isdigit() and text.isascii() and SEED_MIN <= int(text) <= SEED_MAX else None


def conflicts(root: Path, platform: str) -> list[dict]:
    """与每个其他已登记平台比较资料目录和种子：{'other': 平台, 'why': 'same_dir'|'nested_dir'|'same_seed'}。"""
    mine = profile_of(root, platform).resolve();seed = read_seed(mine);found = []
    for other in registered():
        if other.platform == platform:continue
        theirs = profile_of(root, other.platform).resolve()
        if mine == theirs:found.append({'other': other.platform, 'why': 'same_dir'});continue
        if mine in theirs.parents or theirs in mine.parents:found.append({'other': other.platform, 'why': 'nested_dir'});continue
        if seed is not None and read_seed(theirs) == seed:found.append({'other': other.platform, 'why': 'same_seed'})
    return found


def path_of(platform: str) -> str:
    return 'data\\' + adapter_for(platform).profile_dir.replace('/', '\\')


RESUME = '再在任务页点“继续”恢复被暂停的任务（系统不会自动恢复）'


def todos(records: list[dict]) -> list[dict]:
    """库里 status='conflict' 的记录 → 待办（key、title、detail）。种子相同按平台对出一条（两边记录合并，key 按排序后的平台对），
    只让管理员删复制出来的那一个；目录共用／包含、目录读不了按平台各一条，从不建议删另一个平台在用的目录。异常说明也用这里的文字。"""
    out = {}
    for record in records:
        # 12-09 终审：已不再登记的平台留下的记录（或指向它的冲突）不出待办，免得 adapter_for 抛 KeyError 卡住 attention.reconcile。
        if record.get('status') != 'conflict' or not has_adapter(record.get('id')):continue
        me = record['id'];name = label(me);found = [c for c in record.get('conflicts') or [] if c.get('other') is None or has_adapter(c['other'])]
        done = f'没有启动{name}浏览器，没有打开网页，种子和资料都没改动；如有运行中的{name}任务，已按页面问题暂停。'
        bad = [c for c in found if c.get('why') == 'unreadable']
        if bad:
            out['browser_isolation:' + me] = {'key': 'browser_isolation:' + me, 'title': f'{name}浏览器资料目录读不了，没有启动', 'detail':
                f'启动{name}浏览器前读不了它的资料目录 `{path_of(me)}`（{bad[0].get("error") or "读取出错"}），无法确认它和其他平台没有共用资料。' + done +
                f'请先检查这个目录的权限、确认没有别的程序（另开的浏览器、杀毒或同步软件等）占用它，然后在工作台重新打开{name}浏览器；仍然读不了，最后才删掉这个目录、重新扫码登录。'
                f'浏览器打开后{RESUME}；下一次启动校验通过后这条待办自动关闭。'}
            continue
        dirs = [c for c in found if c.get('why') in WHY]
        if dirs:
            what = '，'.join(f'和{label(c["other"])}的资料目录 `{path_of(c["other"])}` {WHY[c["why"]]}' for c in dirs)
            keep = '、'.join(f'`{path_of(c["other"])}`' for c in dirs)
            out['browser_isolation:' + me] = {'key': 'browser_isolation:' + me, 'title': f'{name}浏览器和其他平台共用了资料目录，没有启动', 'detail':
                f'启动{name}浏览器前发现它的资料目录 `{path_of(me)}` {what}，两个平台会被看成同一台设备。' + done +
                f'请把{name}的资料目录改成独立的目录（例如去掉指向其他平台资料的链接），不要删除其他平台正在用的 {keep} 和里面的内容；'
                f'然后在工作台重新打开{name}浏览器、扫码登录，{RESUME}；下一次启动校验通过后这条待办自动关闭。'}
        for c in found:
            if c.get('why') != 'same_seed':continue
            pair = sorted([me, c['other']]);key = 'browser_isolation:' + '|'.join(pair);a, b = (label(p) for p in pair)
            item = out.setdefault(key, {'key': key, 'title': f'{a}和{b}的浏览器指纹相同，没有启动', 'stopped': []})
            if me not in item['stopped']:item['stopped'].append(me)
            stopped = '／'.join(label(p) for p in item['stopped'])
            item['detail'] = (f'{a}的资料目录 `{path_of(pair[0])}` 和{b}的资料目录 `{path_of(pair[1])}` 指纹种子相同（多半是其中一个从另一个复制而来），两个平台会被看成同一台设备。'
                f'启动{stopped}浏览器前发现后没有启动，没有打开网页，种子和资料都没改动；如有运行中的{stopped}任务，已按页面问题暂停。'
                f'请只删掉其中复制出来的那一个（后来才配置的那个平台的资料目录），另一个保留、不要两个都删；'
                f'然后在工作台重新打开被删目录那个平台的浏览器、扫码登录，{RESUME}；任一平台下一次启动校验通过后这条待办自动关闭。')
    return [{k: v for k, v in item.items() if k != 'stopped'} for item in out.values()]


def message(platform: str, found: list[dict]) -> str:
    return ''.join(t['detail'] for t in todos([{'id': platform, 'status': 'conflict', 'conflicts': found}]))


def _check(root: Path, platform: str, rng) -> list[dict]:
    found = conflicts(root, platform)
    if not found and read_seed(profile_of(root, platform)) is None:
        taken = {s for s in (read_seed(profile_of(root, a.platform)) for a in registered() if a.platform != platform) if s is not None}
        seed = rng.randint(SEED_MIN, SEED_MAX)
        while seed in taken:seed = rng.randint(SEED_MIN, SEED_MAX)
        profile = profile_of(root, platform);profile.mkdir(parents=True, exist_ok=True)
        with open(profile / PROFILE_SEED_FILE, 'w', encoding='ascii', newline='\n') as f:f.write(f'{seed}\n')
    return found


def prepare(root: Path, platform: str, db, *, rng=random, sleep=time.sleep) -> None:
    """启动平台浏览器前的校验：有冲突（或资料目录重读 READ_RETRIES 次仍读不了）记库、记日志并抛 BrowserIsolationError；
    没有有效种子（缺失或内容无效）就写一个不与其他平台相同的；无冲突时库里有该平台记录就改为 ok，其他平台的冲突记录复查后不再冲突也改为 ok（待办据此自动关闭）。"""
    for attempt in range(READ_RETRIES + 1):
        try:
            found = _check(root, platform, rng);break
        except OSError as exc:
            found = [{'other': None, 'why': 'unreadable', 'error': type(exc).__name__}]
            if attempt < READ_RETRIES:sleep(min(jitter(0.3), READ_WAIT_CAP))
    if found:
        db.put(KIND, platform, {'id': platform, 'status': 'conflict', 'conflicts': found, 'at': time.time()})
        log('state', type='browser_isolation', actor='system', reason='conflict', platform=platform, conflicts=found)
        raise BrowserIsolationError(message(platform, found))
    # 冲突对称：本平台通过时把其他平台还挂着的冲突也复查一遍（删掉一个目录后任一边启动都能让这对的待办关闭）。
    for record in db.list(KIND):
        if record.get('status') == 'ok':continue
        other = record.get('id')
        if other != platform:
            try:
                if other not in {a.platform for a in registered()} or conflicts(root, other):continue
            except OSError:continue
        db.put(KIND, other, {'id': other, 'status': 'ok', 'at': time.time()})
        log('state', type='browser_isolation', actor='system', reason='ok', platform=other)
