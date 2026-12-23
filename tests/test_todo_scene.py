"""12-22 issue #41：待办附现场截图。现场：12-20 候选人发来交换微信的卡片，待办只有文字，顾问要自己登录猎聘翻会话才能判断。
管理员 12-22 确认：截图只存本机、只在工作台待办里看，7 天后自动删除，不进飞书通知和日报；先做卡片转人工（liepin_manual_card）。"""
import os
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace as NS

import pytest

from cloakup import process_dirs, todo_scene
from tests.test_conversation_origin import _msg
from tests.test_platform_isolation import _card, card_world  # noqa: F401

BOX = {'x': 300, 'y': 60, 'width': 700, 'height': 800}


class Page:
    def __init__(self, box=BOX, error=None):self.box, self.error, self.shots, self.asked = box, error, [], []
    def locator(self, css):self.asked.append(css);return self
    async def bounding_box(self, timeout=None):return self.box
    async def screenshot(self, **kw):
        self.shots.append(kw)
        if self.error:raise self.error
        return b'\xff\xd8jpeg'


async def held(world, tmp_path, page):
    world.manager.root = tmp_path
    world.install([{'chat_id': 'k1', 'text': '[卡片]', 'unread': True, 'new_greeting': True}],
                  {'k1': {'messages': [_msg(1, 'in', '您好'), _card(2, 'in')], 'first_direction': 'in'}})
    from cloakup import autopilot as ap
    await ap.sync_and_follow(world.manager, {'id': 'run', 'params': {}}, NS(platform='liepin', page=page), world.store.load(world.case_id))
    [todo] = world.todos()
    return todo


async def test_card_todo_carries_a_screenshot_of_the_chat_only_12_22(card_world, tmp_path):  # noqa: F811
    page = Page();todo = await held(card_world, tmp_path, page)
    data = todo_scene.read(tmp_path, todo)
    assert data == b'\xff\xd8jpeg' and page.asked == ['.im-ui-chat-container']
    [shot] = page.shots
    # 只截会话区（左侧列表里有其他候选人）；不让截图工具往页面里写样式。
    assert shot['clip'] == BOX and shot['caret'] == 'initial' and shot['animations'] == 'allow'
    assert os.stat(todo_scene.path(tmp_path, todo['scene_id'])).st_mode & 0o077 == 0
    assert todo['scene_id'] not in todo['title'] + todo['detail']


@pytest.mark.parametrize('page', [Page(error=RuntimeError('x')), Page(box=None), None])
async def test_failed_screenshot_keeps_the_todo_and_the_hold_12_22(card_world, tmp_path, page):  # noqa: F811
    todo = await held(card_world, tmp_path, page)
    assert todo['status'] == 'pending' and todo['scene_failed'] is True and not todo.get('scene_id')
    assert card_world.conversations == [] and card_world.person('k1')['manual_review']['kind'] == 'card'
    with pytest.raises(FileNotFoundError):todo_scene.read(tmp_path, todo)


async def test_page_level_problem_during_the_screenshot_is_not_swallowed_as_cancel_12_22(card_world, tmp_path):  # noqa: F811
    import asyncio
    with pytest.raises(asyncio.CancelledError):await held(card_world, tmp_path, Page(error=asyncio.CancelledError()))


def test_screenshots_older_than_seven_days_are_deleted_and_not_served_12_22(tmp_path):
    now = time.time();old, new = 'a' * 32, 'b' * 32
    for ident, age in ((old, 7.1), (new, 6.9)):
        p = todo_scene.path(tmp_path, ident);p.parent.mkdir(parents=True, exist_ok=True);p.write_bytes(b'x');os.utime(p, (now - age * 86400,) * 2)
    other = tmp_path / 'runs' / 'workbench' / 'latest.jpg';other.parent.mkdir(parents=True);other.write_bytes(b'x');os.utime(other, (1, 1))
    # 清理约每天一次：到期还没清掉的也不再给看。
    with pytest.raises(FileNotFoundError):todo_scene.read(tmp_path, {'scene_id': old, 'scene_at': now - 7.1 * 86400})
    assert todo_scene.prune(tmp_path, now=now) == 1
    assert not todo_scene.path(tmp_path, old).exists() and todo_scene.path(tmp_path, new).exists() and other.exists()


def test_daily_cleanup_also_removes_old_screenshots_12_22(tmp_path, monkeypatch):
    done = threading.Event();seen = []
    monkeypatch.setattr(todo_scene, 'prune', lambda root, **k: (seen.append(root), done.set()))
    process_dirs.start(tmp_path)
    assert done.wait(5) and seen == [tmp_path]


def test_workbench_serves_the_screenshot_by_todo_12_22(tmp_path):
    from cloakup import workbench as web
    manager = web.Workbench(tmp_path);server = web.make_server(manager, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        shot, todo, bare = 'c' * 32, 'd' * 32, 'e' * 32
        p = todo_scene.path(manager.root, shot);p.parent.mkdir(parents=True, exist_ok=True);p.write_bytes(b'\xff\xd8jpeg')
        for ident, extra in ((todo, {'scene_id': shot, 'scene_at': time.time()}), (bare, {})):
            manager.db.put('attention', ident, {'id': ident, 'kind': 'liepin_manual_card', 'title': 't', 'detail': 'd', 'status': 'pending', 'created_at': 1, 'updated_at': 1, 'history': [], **extra})
        reply = urllib.request.urlopen(f'{base}/api/attention/{todo}/scene')
        assert reply.read() == b'\xff\xd8jpeg' and reply.headers['Content-Type'] == 'image/jpeg' and reply.headers['Cache-Control'] == 'no-store'
        for ident in (bare, 'f' * 32):
            with pytest.raises(urllib.error.HTTPError) as e:urllib.request.urlopen(f'{base}/api/attention/{ident}/scene')
            assert e.value.code == 404
        req = urllib.request.Request(f'{base}/api/attention/{todo}/scene', headers={'Host': 'evil.example'})
        with pytest.raises(urllib.error.HTTPError) as e:urllib.request.urlopen(req)
        assert e.value.code == 403
    finally:
        server.shutdown();server.server_close();manager.close()
