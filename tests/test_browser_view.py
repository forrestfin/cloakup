# 12-02 管理员：浏览器画面和工作台共用一个端口，用链接区分不同浏览器，链接按平台直接生成（后面可能会有更多浏览器）。
# 工作台在 /browser/<平台>/ 下提供 noVNC 页面，并把 /browser/<平台>/websockify 的 WebSocket 原样转接到该平台屏幕的 VNC。
import base64
import hashlib
import os
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cloakup import browser_view as bv
from cloakup import sourcing_platform as sp


def test_links_are_generated_per_platform_on_the_workbench_port(monkeypatch):
    monkeypatch.setenv('CLOAKUP_PUBLIC_PORT', '8766')
    assert bv.browser_url(sp.adapter_for('boss')) == 'http://127.0.0.1:8766/browser/boss/vnc.html?autoconnect=1&resize=scale&path=browser/boss/websockify'
    assert bv.browser_url(sp.adapter_for('liepin'), control=True) == 'http://127.0.0.1:8766/browser/liepin/vnc.html?autoconnect=1&resize=scale&path=browser/liepin/websockify&view_only=0'
    # 每个登记的平台一块屏幕、一个 VNC 端口，互不相同；以后加平台只要在适配里登记，链接自动生成。
    adapters = sp.registered()
    assert len({a.display for a in adapters}) == len(adapters) and len({a.vnc_port for a in adapters}) == len(adapters)
    assert (sp.adapter_for('boss').vnc_port, sp.adapter_for('liepin').vnc_port) == (5900, 5901)


def test_route_parses_platform_and_rejects_unknown_or_escaping_paths():
    assert bv.route('/browser/liepin/vnc.html') == ('liepin', 'vnc.html')
    assert bv.route('/browser/boss/app/ui.js') == ('boss', 'app/ui.js')
    assert bv.route('/browser/boss/websockify') == ('boss', 'websockify')
    assert bv.route('/api/state') is None
    for bad in ('/browser/nope/vnc.html', '/browser/boss/../../etc/passwd', '/browser/boss/%2e%2e/x', '/browser/boss/', '/browser/boss'):
        assert bv.route(bad) is None or bv.static_file(*bv.route(bad), root=None) is None, bad


def test_static_files_come_only_from_the_novnc_folder(tmp_path):
    (tmp_path / 'app').mkdir();(tmp_path / 'vnc.html').write_text('<html>v</html>');(tmp_path / 'app' / 'ui.js').write_text('x')
    (tmp_path.parent / 'secret.txt').write_text('no')
    body, kind = bv.static_file('boss', 'vnc.html', root=tmp_path)
    assert body == b'<html>v</html>' and kind.startswith('text/html')
    assert bv.static_file('liepin', 'app/ui.js', root=tmp_path)[1].startswith(('application/javascript', 'text/javascript'))
    assert bv.static_file('boss', '../secret.txt', root=tmp_path) is None
    assert bv.static_file('boss', 'missing.js', root=tmp_path) is None


def _vnc_echo():
    srv = socket.socket();srv.bind(('127.0.0.1', 0));srv.listen(1)
    def run():
        conn, _ = srv.accept()
        conn.sendall(b'RFB 003.008\n')
        while True:
            data = conn.recv(65536)
            if not data:break
            conn.sendall(data[::-1])
        conn.close()
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


def _ws_server(vnc_port):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):pass
        def do_GET(self):bv.bridge(self, vnc_port)
    srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _frame(payload, opcode=2):
    mask = os.urandom(4);n = len(payload)
    head = bytes([0x80 | opcode]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack('!H', n))
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def _read_frame(sock):
    def need(n):
        buf = b''
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            assert chunk, 'closed'
            buf += chunk
        return buf
    b0, b1 = need(2)
    n = b1 & 0x7f
    if n == 126:n = struct.unpack('!H', need(2))[0]
    elif n == 127:n = struct.unpack('!Q', need(8))[0]
    assert not b1 & 0x80  # 服务器发给浏览器的帧不加掩码
    return b0 & 0x0f, need(n)


def test_websocket_is_bridged_byte_for_byte_to_the_platform_vnc():
    srv = _ws_server(_vnc_echo())
    try:
        s = socket.create_connection(('127.0.0.1', srv.server_port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        s.sendall(('GET /browser/boss/websockify HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                   f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: binary\r\n\r\n').encode())
        head = b''
        while b'\r\n\r\n' not in head:head += s.recv(1)
        text = head.decode()
        accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        assert text.startswith('HTTP/1.1 101') and f'Sec-WebSocket-Accept: {accept}' in text and 'Sec-WebSocket-Protocol: binary' in text
        assert _read_frame(s) == (2, b'RFB 003.008\n')
        s.sendall(_frame(b'hello'));assert _read_frame(s) == (2, b'olleh')
        big = bytes(range(256)) * 3;s.sendall(_frame(big));got = b''
        while len(got) < len(big):got += _read_frame(s)[1]
        assert got == big[::-1]
        s.sendall(_frame(b'', opcode=8))  # 浏览器关闭：转接结束、断开 VNC
        s.close()
    finally:
        srv.shutdown()


def test_bridge_refuses_a_request_that_is_not_a_websocket_upgrade():
    srv = _ws_server(_vnc_echo())
    try:
        s = socket.create_connection(('127.0.0.1', srv.server_port), timeout=5)
        s.sendall(b'GET /browser/boss/websockify HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n')
        assert s.recv(64).startswith(b'HTTP/1.0 400') or s.recv(64).startswith(b'HTTP/1.1 400')
    finally:
        srv.shutdown()


@pytest.mark.parametrize('platform', ['boss', 'liepin'])
def test_environment_view_and_todo_links_use_the_generated_link(tmp_path, platform, monkeypatch):
    monkeypatch.setenv('CLOAKUP_PUBLIC_PORT', '8766')
    from cloakup.account_execution import AccountExecution
    from cloakup.storage import Database
    env = sp.adapter_for(platform).environment_id
    assert AccountExecution(Database(tmp_path)).view(None, False, env=env)['browser_url'] == bv.browser_url(sp.adapter_for(platform))


# 12-09 Windows 专用机不再提供 VNC 画面：管理员直接在专用机桌面上操作；CLOAKUP_VNC_PORT 不再让两个平台共用一个端口，vnc_port 只按平台登记（Docker 用）。
def test_vnc_port_is_per_platform_and_ignores_the_old_shared_env(monkeypatch):
    monkeypatch.setenv('CLOAKUP_VNC_PORT', '5900')
    assert (bv.vnc_port('boss'), bv.vnc_port('liepin')) == (5900, 5901)


def test_windows_has_no_viewer_links_or_routes():
    boss, liepin = sp.adapter_for('boss'), sp.adapter_for('liepin')
    assert bv.viewer_available('win32') is False and bv.viewer_available('linux') is True
    assert bv.browser_url(boss, platform_name='win32') is None
    assert bv.browser_url(boss, control=True, platform_name='linux').endswith('&view_only=0')
    assert bv.route('/browser/boss/vnc.html', platform_name='win32') is None
    assert bv.desk_hint(boss) == '专用机桌面上左侧的BOSS浏览器窗口'
    assert bv.desk_hint(liepin) == '专用机桌面上右侧的猎聘浏览器窗口'
    assert bv.where_to_operate(liepin, control=True, platform_name='win32') == '在专用机桌面上右侧的猎聘浏览器窗口里操作'
    assert bv.where_to_operate(boss, control=True, platform_name='linux') == '打开执行浏览器 ' + bv.browser_url(boss, control=True, platform_name='linux') + ' 操作（如果画面只能看不能点，在 noVNC 左侧设置里关掉 View Only）'
