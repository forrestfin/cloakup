"""Sourcing platform adapter registry: one place the main loop asks which page modules drive a session's platform.

Declarations and forwarding only, no business logic. Platform adapters register themselves; the BOSS adapter is
imported at the end of this module (the Liepin adapter after it) so `boss_*` modules are never imported at the top (avoids import cycles)."""
from __future__ import annotations
import sys
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from .sourcing import SourcingError

@dataclass(frozen=True)
class PlatformAdapter:
    platform:str;environment_id:str;state_key:str;hosts:tuple[str,...];chat_url:str;chat_prefix:str;candidate_prefix:str;profile_dir:str
    chat:Any;recommend:Any;contact:Any;resume:Any;requests:Any;consent:Any;jobs:Any;selectors:Any;access:Any
    # label：面向管理员的平台显示名；writes_enabled：是否允许写平台的动作；self_heal：是否有 page_health、page_advisor 和定位替换。
    # outreach_enabled：是否首聊、排开聊批次（另须 writes_enabled，12-01 3a 设计 5.1：可写 ≠ 可首聊）；origin_gate：按会话发起方准入；contact_filter：发出文字的联系方式拦截。
    label:str='';writes_enabled:bool=True;self_heal:bool=True;outreach_enabled:bool=True;origin_gate:bool=False;contact_filter:bool=False
    # 12-02 管理员“两个任务，两个浏览器，不要冲突或者互相覆盖”：每个平台的执行浏览器在自己的虚拟屏幕上（容器 docker/supervisord.conf 各起一块 1440x1000），
    # display 交给浏览器进程的 DISPLAY；vnc_port 是这块屏幕只监听本机的 x11vnc。画面经工作台端口查看，链接按平台生成（browser_view.browser_url）。
    display:str=':99';vnc_port:int=5900
    # 12-02 管理员：执行浏览器对网站报告北京时间（原来没设，跟着容器用 UTC：页面时间差 8 小时，猎聘认人把 17:21 代点的招呼读成上午 9:21；
    # 国内招聘顾问报 UTC 也不自然）。None 沿用容器时区。BOSS 暂不改：361 条历史来信的去重指纹含消息元素上的时间属性，
    # 该属性与时区是否相关尚未在页面上核实，改了可能让旧消息被当成新消息。liepin_contact.TZ 读页面时间与猎聘这里一致。
    timezone:str|None=None
    # 12-03 Windows 本机迁移：Windows 上没有虚拟屏幕，两个平台的浏览器在同一块真实桌面上左右并排（x、y、宽、高），窗口大小与 Linux 虚拟屏幕相同；Linux 不用。
    window:tuple[int,int,int,int]=(0,0,1440,1000)

class PlatformWriteDisabled(SourcingError):
    """平台没有开放的写入动作被调用：只读接入（writes_enabled=False）时的发送、点按钮，或可写平台本批仍未接入的动作（猎聘 3a 的首聊、接收简历、交换联系方式，
    message 写明是哪类）。页面适配的写入入口直接抛出，什么都不做。
    页面级（不是单条问题）：执行器停下，工作台暂停该平台的任务、不自动重启，attention 生成“任务异常”待办。"""
    def __init__(self,message='该平台当前只读接入，系统没有执行任何写入动作'):
        super().__init__(message,error_level='page',error_code='platform_write_disabled')

def display_for(adapter:PlatformAdapter,platform_name:str=sys.platform)->str|None:
    """浏览器进程的 DISPLAY：Windows 没有虚拟屏幕返回 None，其他系统用该平台自己的虚拟屏幕。"""
    return None if platform_name=='win32' else adapter.display
def window_args(adapter:PlatformAdapter,platform_name:str=sys.platform)->list[str]:
    """Windows 上浏览器窗口的位置与大小参数（两个平台并排、不重叠）；其他系统各有一块屏幕，不加参数。"""
    if platform_name!='win32':return []
    x,y,w,h=adapter.window
    return [f'--window-position={x},{y}',f'--window-size={w},{h}']

_ADAPTERS:dict[str,PlatformAdapter]={}

def register(adapter:PlatformAdapter)->None:
    """登记平台适配；同名平台已登记过就报错（11-29 第 2 批 Task 9：重复导入或两份适配抢同一个平台名都不能悄悄覆盖）。"""
    if adapter.platform in _ADAPTERS:raise ValueError(f'平台适配 {adapter.platform} 已登记，不能重复登记')
    _ADAPTERS[adapter.platform]=adapter
def registered()->list[PlatformAdapter]:return list(_ADAPTERS.values())
def adapter_for(platform:str)->PlatformAdapter:return _ADAPTERS[platform]
def has_adapter(platform:str)->bool:return platform in _ADAPTERS
def platform_of(session)->str:return getattr(session,'platform',None) or 'boss'
def adapter_of(session)->PlatformAdapter:return adapter_for(platform_of(session))

def busy_on(manager,platform):
    """manager 上与该平台冲突的活动运行（Workbench.busy(platform)）；只接受无参调用的测试替身照旧无参调用（与改造前相同，返回任意活动运行）。"""
    import inspect
    busy=manager.busy
    try:inspect.signature(busy).bind(platform)
    except TypeError:return busy()
    except ValueError:pass  # 取不到签名的可调用对象：按新形状调用
    return busy(platform)

def adapter_for_url(url:str)->PlatformAdapter|None:
    host=(urlparse(str(url or '')).hostname or '').lower()
    if not host:return None
    return next((a for a in registered() if any(host==root or host.endswith('.'+root) for root in a.hosts)),None)

# Built-in adapters register on import; error aliases are the same class objects as where they are defined.
from . import boss_adapter as _boss_adapter  # noqa: E402,F401
from . import liepin_adapter as _liepin_adapter  # noqa: E402,F401
from .access import PlatformRiskNotice  # noqa: E402,F401
from .boss_chat import ChatSelectionUnavailable, SendAborted  # noqa: E402,F401
from .boss_contact import ObservationUnavailable  # noqa: E402,F401
from .boss_recommend import GreetingVerificationError, ProfileChanged  # noqa: E402,F401
