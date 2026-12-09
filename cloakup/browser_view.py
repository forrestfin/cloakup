"""执行浏览器画面经工作台端口查看（12-02 管理员：和工作台一个端口，用链接区分不同浏览器，链接按平台直接生成）。

每个平台的执行浏览器在自己的虚拟屏幕上（PlatformAdapter.display），容器里每块屏幕一个只监听本机的 x11vnc（PlatformAdapter.vnc_port）。
工作台在 /browser/<平台>/ 下提供 noVNC 页面（容器里的 /usr/share/novnc），并把 /browser/<平台>/websockify 的 WebSocket
原样转接到该平台的 VNC：不解析、不改动画面数据。只用标准库。访问检查沿用工作台的本机检查（Host、Origin），与原来单独的 noVNC 端口相同。
"""
from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import re
import select
import socket
import struct
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .sourcing_platform import PlatformAdapter, adapter_for, has_adapter

NOVNC_ROOT = Path(os.environ.get('CLOAKUP_NOVNC_ROOT', '/usr/share/novnc'))
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
SOCKET_PATH = 'websockify'
# 转接空闲上限（秒）：两边都没有数据这么久就断开，浏览器端 noVNC 会自行重连。
IDLE_LIMIT = 3600
_ROUTE = re.compile(r'^/browser/([a-z][a-z0-9_]*)/(.+)$')
# noVNC 页面的内容安全策略：只允许同源脚本，WebSocket 只连同源；样式允许内联（noVNC 运行时会写样式），图片允许 data:。
VIEW_CSP = "default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def public_base() -> str:
    return 'http://127.0.0.1:' + os.environ.get('CLOAKUP_PUBLIC_PORT', '8766')


def viewer_available(platform_name: str = sys.platform) -> bool:
    """有没有执行浏览器画面（noVNC）：12-09 Windows 专用机不提供，管理员直接在专用机桌面上操作；Docker（Linux）照旧。"""
    return platform_name != 'win32'


def browser_url(adapter: PlatformAdapter, *, control: bool = False, platform_name: str = sys.platform) -> str | None:
    """该平台执行浏览器的画面链接（工作台端口下）；control=True 为可操作模式（noVNC 默认只能看）。没有画面（Windows）返回 None。"""
    if not viewer_available(platform_name):return None
    prefix = 'browser/' + adapter.platform
    return f'{public_base()}/{prefix}/vnc.html?autoconnect=1&resize=scale&path={prefix}/{SOCKET_PATH}' + ('&view_only=0' if control else '')


def desk_hint(adapter: PlatformAdapter) -> str:
    """专用机桌面上该平台浏览器窗口的位置（PlatformAdapter.window：BOSS 在 (0,0) 左侧，猎聘在 (1440,0) 右侧）。"""
    return '专用机桌面上' + ('左侧' if adapter.window[0] == 0 else '右侧') + '的' + adapter.label + '浏览器窗口'


def where_to_operate(adapter: PlatformAdapter, *, control: bool = False, platform_name: str = sys.platform) -> str:
    """告诉管理员在哪里操作执行浏览器：有画面时给 noVNC 链接，Windows 上指向专用机桌面上的窗口。"""
    if not viewer_available(platform_name):return '在' + desk_hint(adapter) + '里操作'
    return '打开执行浏览器 ' + str(browser_url(adapter, control=control, platform_name=platform_name)) + ' 操作（如果画面只能看不能点，在 noVNC 左侧设置里关掉 View Only）'


def route(path: str, platform_name: str = sys.platform) -> tuple[str, str] | None:
    """/browser/<平台>/<文件> → (平台, 文件)；平台没有登记、路径不合法或没有画面（Windows）返回 None。"""
    if not viewer_available(platform_name):return None
    m = _ROUTE.match(unquote(path.split('?', 1)[0]))
    if not m or not has_adapter(m.group(1)):return None
    rel = m.group(2)
    if rel.startswith('/') or any(part in ('', '.', '..') for part in rel.split('/')):return None
    return m.group(1), rel


def static_file(platform: str, rel: str, *, root: Path | None = NOVNC_ROOT) -> tuple[bytes, str] | None:
    """noVNC 目录里的文件内容与类型；不在目录里、不存在或不是文件返回 None。"""
    if root is None or not has_adapter(platform):return None
    base = Path(root).resolve()
    target = (base / rel).resolve()
    if base not in target.parents or not target.is_file():return None
    kind = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
    if kind.startswith('text/') or kind in ('application/javascript', 'application/json'):kind += '; charset=utf-8'
    return target.read_bytes(), kind


def vnc_port(platform: str) -> int:
    """该平台画面的 VNC 端口（Docker 里每块虚拟屏幕一个）；12-09 起 Windows 上不提供画面，不再有共用端口。"""
    return adapter_for(platform).vnc_port


def _refuse(handler: Any, status: int, text: str) -> None:
    body = text.encode()
    handler.send_response(status)
    handler.send_header('Content-Type', 'text/plain; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = b''
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:return None
        buf += chunk
    return buf


def _read_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    """读一帧浏览器发来的 WebSocket 数据（浏览器发的帧必有掩码）；连接断开返回 None。"""
    head = _recv_exact(sock, 2)
    if head is None:return None
    opcode, masked, n = head[0] & 0x0F, head[1] & 0x80, head[1] & 0x7F
    if n == 126:
        ext = _recv_exact(sock, 2);n = struct.unpack('!H', ext)[0] if ext else -1
    elif n == 127:
        ext = _recv_exact(sock, 8);n = struct.unpack('!Q', ext)[0] if ext else -1
    if n < 0:return None
    mask = _recv_exact(sock, 4) if masked else b''
    if masked and mask is None:return None
    payload = _recv_exact(sock, n) if n else b''
    if payload is None:return None
    if masked:payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _frame(payload: bytes, opcode: int = 2) -> bytes:
    n = len(payload)
    if n < 126:head = struct.pack('!BB', 0x80 | opcode, n)
    elif n < 65536:head = struct.pack('!BBH', 0x80 | opcode, 126, n)
    else:head = struct.pack('!BBQ', 0x80 | opcode, 127, n)
    return head + payload


def bridge(handler: Any, port: int) -> None:
    """完成 WebSocket 握手，然后在浏览器与本机 VNC（port）之间原样转发，直到任一端断开或空闲超过 IDLE_LIMIT。"""
    headers = handler.headers
    key = headers.get('Sec-WebSocket-Key')
    if 'websocket' not in (headers.get('Upgrade') or '').lower() or not key:
        _refuse(handler, 400, '需要 WebSocket 连接');return
    try:
        vnc = socket.create_connection(('127.0.0.1', port), timeout=5)
    except OSError:
        _refuse(handler, 502, '执行浏览器的画面服务没有响应');return
    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
    offered = [p.strip() for p in (headers.get('Sec-WebSocket-Protocol') or '').split(',') if p.strip()]
    lines = ['HTTP/1.1 101 Switching Protocols', 'Upgrade: websocket', 'Connection: Upgrade', 'Sec-WebSocket-Accept: ' + accept]
    if offered:lines.append('Sec-WebSocket-Protocol: ' + ('binary' if 'binary' in offered else offered[0]))
    handler.wfile.write(('\r\n'.join(lines) + '\r\n\r\n').encode());handler.wfile.flush()
    handler.close_connection = True
    client = handler.connection
    client.settimeout(None);vnc.settimeout(None)
    try:
        while True:
            ready, _, _ = select.select([client, vnc], [], [], IDLE_LIMIT)
            if not ready:break
            if vnc in ready:
                data = vnc.recv(65536)
                if not data:break
                client.sendall(_frame(data))
            if client in ready:
                frame = _read_frame(client)
                if frame is None:break
                opcode, payload = frame
                if opcode == 8:
                    try:client.sendall(_frame(b'', 8))
                    except OSError:pass
                    break
                if opcode == 9:client.sendall(_frame(payload, 10));continue
                if opcode in (0, 1, 2) and payload:vnc.sendall(payload)
    except OSError:
        pass
    finally:
        try:vnc.close()
        except OSError:pass
