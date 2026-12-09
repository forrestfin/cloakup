"""过程目录定期清理（12-09 Windows 配置评估）。

模型调用（harness/runtimes 每个约 94MB、harness/calls）和隔离验收、方案模拟（agent-lab 每个约 95MB、scenario-simulation）
每次都会留下一个目录，结果已经存进数据库、之后不再读这些目录，但原来从不清理：Mac 上 12-07 已有 47GB，7 天涨约 15GB。
这里只保留最近 KEEP_DAYS 天；harness 运行目录只要在本进程启动后还有动静就不删（一个运行目录可能开着好几天）。
对话类目录（agent-sessions、scenario-sessions，管理员和规划端的对话）、浏览器资料、简历附件、日志都不在清理范围。
由 `cloakup web` 启动时在后台线程里跑一次，之后约每天一次（pacing.jitter）。
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path

KINDS = ('harness/runtimes', 'harness/calls', 'agent-lab', 'scenario-simulation')
LIVE_KINDS = ('harness/runtimes',)  # 本进程可能还在用的
KEEP_DAYS = 7
INTERVAL = 86400


def _last_activity(path: Path) -> float:
    stamps = [path.stat().st_mtime]
    try:stamps += [child.stat().st_mtime for child in path.iterdir()]
    except OSError:pass
    return max(stamps)


def _size(path: Path) -> int:
    total = 0
    for folder, _dirs, files in os.walk(path):
        for name in files:
            try:total += os.path.getsize(os.path.join(folder, name))
            except OSError:pass
    return total


def prune(root, *, now: float | None = None, started_at: float, keep_days: int = KEEP_DAYS, dry_run: bool = False) -> dict:
    """删掉 root 下过程目录里超过 keep_days 天没有动静的子目录，返回 {removed, bytes, failed, dry_run}。"""
    root = Path(root);now = time.time() if now is None else now;cutoff = now - keep_days * 86400
    removed = failed = size = 0
    for kind in KINDS:
        base = root / kind
        if not base.is_dir():continue
        for path in base.iterdir():
            if not path.is_dir():continue
            try:last = _last_activity(path)
            except OSError:continue
            if last >= cutoff or (kind in LIVE_KINDS and last >= started_at):continue
            bytes_ = _size(path)
            if not dry_run:
                shutil.rmtree(path, ignore_errors=True)
                if path.exists():failed += 1;continue  # Windows 上被占用的文件删不掉：下次再试
            removed += 1;size += bytes_
    report = {'removed': removed, 'bytes': size, 'failed': failed, 'dry_run': dry_run}
    if (removed or failed) and not dry_run:
        from .logbook import log
        log('state', type='process_dirs_pruned', actor='system', reason='retention', keep_days=keep_days, **report)
    return report


def start(root) -> threading.Thread:
    """后台线程：启动时清一次，之后约每天一次；出错只记日志，不影响工作台。"""
    started_at = time.time()

    def loop():
        from .pacing import jitter
        while True:
            try:prune(root, started_at=started_at)
            except Exception as exc:
                from .logbook import log
                log('error', type='process_dirs_pruned', actor='system', reason='retention', error=type(exc).__name__)
            time.sleep(jitter(INTERVAL))

    thread = threading.Thread(target=loop, name='process-dirs-prune', daemon=True);thread.start()
    return thread
