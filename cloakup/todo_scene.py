"""待办附现场截图（issue #41，2026-12-22 管理员确认）。

系统看不懂、要人判断的会话转人工时，趁会话还开着截一张会话区的图，管理员打开待办就能看到发生了什么。
截图里有候选人的姓名和聊天内容，所以：只截会话区（左侧列表里有其他候选人），只存本机 runs/todo-scenes/（不进库、不进版本库），
只经工作台 GET /api/attention/<待办>/scene 给看，不进飞书通知、日报和模型；满 KEEP_DAYS 天自动删除（process_dirs 的每日清理），到期没清掉的也不再给看。
截图失败只在待办上写明，不影响转人工和待办。目前只有猎聘卡片转人工（liepin_manual_card）用。
"""
from __future__ import annotations

import asyncio
import os
import re
import time
import uuid
from pathlib import Path

KEEP_DAYS = 7


def path(root, ident) -> Path:
    if not re.fullmatch(r'[a-f0-9]{32}', str(ident or '')):raise FileNotFoundError()
    return Path(root) / 'runs' / 'todo-scenes' / f'{ident}.jpg'


def read(root, todo) -> bytes:
    """待办的截图；没有、已删除或已满 KEEP_DAYS 天抛 FileNotFoundError。"""
    file = path(root, todo.get('scene_id'))
    if time.time() - (todo.get('scene_at') or 0) >= KEEP_DAYS * 86400:raise FileNotFoundError()
    return file.read_bytes()


async def capture(manager, session, css) -> dict:
    """截 css 这块区域存到本机，返回要记下的字段：成功 {scene_id, scene_at}，失败 {scene_failed: True}。只读：不点、不滚、不往页面写样式。"""
    try:
        page = session.page
        box = await asyncio.wait_for(page.locator(css).bounding_box(timeout=2500), timeout=3)
        if not box:raise ValueError('会话区不可见')
        data = await asyncio.wait_for(page.screenshot(type='jpeg', quality=70, clip=box, caret='initial', animations='allow', timeout=2500), timeout=3)
        ident = uuid.uuid4().hex;file = path(manager.root, ident)
        file.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:out.write(data)
    except Exception as exc:
        from .logbook import log
        log('error', type='todo_scene', actor='executor', reason='screenshot_failed', error=type(exc).__name__)
        return {'scene_failed': True}
    return {'scene_id': ident, 'scene_at': time.time(), 'scene_failed': False}


def prune(root, *, now: float | None = None) -> int:
    """删掉满 KEEP_DAYS 天的待办截图，返回删了几张。只管 runs/todo-scenes/ 里的 .jpg。"""
    cutoff = (time.time() if now is None else now) - KEEP_DAYS * 86400;removed = 0
    for file in (Path(root) / 'runs' / 'todo-scenes').glob('*.jpg'):
        try:
            if file.stat().st_mtime > cutoff:continue
            file.unlink();removed += 1
        except OSError:continue  # 被占用：下次再删（到期的已经不给看）
    if removed:
        from .logbook import log
        log('state', type='todo_scenes_pruned', actor='system', reason='retention', keep_days=KEEP_DAYS, removed=removed)
    return removed
