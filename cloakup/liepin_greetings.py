"""12-26 管理员：猎聘的首聊语不必按岗位来——平台一套通用首聊语，岗位单独填了才用岗位的。

BOSS 的招呼语按职位预设、由平台发出；猎聘是在开聊弹窗里从预存的几句中选一句，所以一套就够。只存在本机（与备用招呼语、搜索条件一样不进发布版本），
系统只选用、不写入猎聘；弹窗里找不到时照用已选中的那一句（liepin_contact._select_greeting，12-11 issue #1）。"""
import time

from .communication_policy import check_compensation_disclosure

KIND = 'first_contact_greetings'
PLATFORM = 'liepin'
ALTERNATES_MAX = 2
# 会发给候选人的原文，12-26 管理员确认；改动前先把新原文给管理员确认。
DEFAULT = (
    '您好，看了您的履历，和我这边在招的一个职位比较匹配，想和您交流一下。方便的话可以先看看职位详情，有兴趣随时回复我。',
    '您好，我这边有个职位和您的经历比较契合，不知道您近期是否考虑新的机会？方便的话我们聊聊。',
    '您好，冒昧打扰，想和您介绍一个工作机会，职责和要求都在职位详情里，您看是否感兴趣？',
)


def common(db) -> dict:
    """当前的通用首聊语 {'main', 'alternates', 'updated_at'}；没保存过就是默认三句，updated_at 为 None。只读。"""
    try:doc = db.get(KIND, PLATFORM)
    except FileNotFoundError:return {'main': DEFAULT[0], 'alternates': list(DEFAULT[1:]), 'updated_at': None}
    return {'main': doc['main'], 'alternates': list(doc['alternates']), 'updated_at': doc['updated_at']}


def texts(db) -> list:
    view = common(db);return [view['main'], *view['alternates']]


def _checked(text, name):
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 100:raise ValueError(f'{name}须为 1 至 100 字')
    if '{{' in text or '｛｛' in text:raise ValueError(f'{name}所有岗位共用，不能带岗位名称等参数')
    check_compensation_disclosure(text)  # 约束 10：薪酬不报数字，与岗位首聊语同一项检查
    return text.strip()


def save(db, body) -> dict:
    """管理员保存通用首聊语；下一次首聊生效，不碰猎聘页面。空白和重复的备用句去掉。"""
    from .logbook import log
    main = _checked(body.get('main'), '通用首聊语主句');items = body.get('alternates', []);alternates = []
    if not isinstance(items, list) or any(not isinstance(t, str) for t in items):raise ValueError('备用首聊语需为文字列表')
    for item in items:
        if not item.strip():continue
        text = _checked(item, '每句备用首聊语')
        if text != main and text not in alternates:alternates.append(text)
    if len(alternates) > ALTERNATES_MAX:raise ValueError(f'备用首聊语最多 {ALTERNATES_MAX} 句')
    db.put(KIND, PLATFORM, {'id': PLATFORM, 'main': main, 'alternates': alternates, 'updated_at': time.time()})
    log('state', type='first_contact_greetings', step='saved', platform=PLATFORM, actor='admin', reason='admin_edit', count=1 + len(alternates))
    return common(db)
