import signal

from cloakup import workbench


def test_sigbreak_stops_like_sigterm(monkeypatch, tmp_path):
    # 12-03 Windows 迁移：启动器用 CTRL_BREAK_EVENT 停工作台（Python 收到 SIGBREAK），要和 SIGTERM 一样走 manager.close()。
    monkeypatch.setattr(signal, "SIGBREAK", 21, raising=False)
    original = {signal.SIGTERM: "orig-term", 21: "orig-break"}
    current = dict(original); calls = []
    def fake_signal(signum, handler):
        calls.append((signum, handler)); previous = current.get(signum); current[signum] = handler; return previous
    monkeypatch.setattr(signal, "signal", fake_signal)
    closed = []
    class FakeManager:
        def __init__(self, root): self.db = None
        def close(self): closed.append(1)
    class FakeServer:
        server_port = 8765
        def serve_forever(self): raise KeyboardInterrupt()
        def server_close(self): pass
    monkeypatch.setattr(workbench, "Workbench", FakeManager)
    monkeypatch.setattr(workbench, "make_server", lambda manager, port: FakeServer())
    from cloakup import scheme_package
    monkeypatch.setattr(scheme_package, "seed_default", lambda db: None)
    # 隔离真实监控线程，避免 FakeManager/FakeServer 缺少事件循环导致线程异常
    monkeypatch.setattr(workbench, "watch_loop", lambda a, b: None)
    workbench.serve(tmp_path, 0)
    registered = {signum: handler for signum, handler in calls[:2]}
    assert set(registered) == {signal.SIGTERM, 21}
    assert registered[signal.SIGTERM] is registered[21] and callable(registered[21])
    assert current == original
    assert closed == [1]
