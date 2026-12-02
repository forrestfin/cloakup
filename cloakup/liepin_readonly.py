"""猎聘只读接入的占位页面模块（11-29 猎聘第 2 批 Task 9）：推荐（recommend）、首聊（contact）、简历（resume）、资料申请（requests）、交换应答（consent）。

成员名与 boss_recommend／boss_contact／boss_resume／boss_requests／boss_contact_consent 里主循环经适配调用的同名成员一致，主循环不分平台。
读取类返回空（没有按钮、没有申请、没有可做的动作），本机记录核对类什么都不改；写入类（打开推荐、打开简历详情、首聊、讨要简历、接收简历、接受交换）
一律抛 PlatformWriteDisabled，什么都不做：本批不点设计文档 5.9 列出的任何写入按钮（沟通、简历、手机、微信、付费聊天、发送、应答类），不打开候选人简历详情（会留下“已查看”）。
主循环在 writes_enabled=False 时本来就不走这些路径；这里是第二道闸。第 3 批接入写入时换成真实现。
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

from .sourcing_platform import PlatformWriteDisabled


# 12-01 第 3a 批 Task 7：猎聘已可写（回复、追聊、要简历），这里的占位是本批仍未开放的写入；报错写明是哪类，不再说“只读接入”。
NOT_OPENED = '猎聘本批未开放这项写入动作（首聊、接收附件简历或交换联系方式），系统没有执行任何写入动作'


def _refuse(*_args, **_kwargs):
    raise PlatformWriteDisabled(NOT_OPENED)


async def _refuse_async(*_args, **_kwargs):
    raise PlatformWriteDisabled(NOT_OPENED)


def _empty_actions(*_args, **_kwargs):
    return {}


def _no(*_args, **_kwargs):
    return False


def _unchanged(*_args, **_kwargs):
    return None


class _RefusedContact:
    """首聊页面动作（BossFirstContact／BossRecommendContact 的位置）：一建就拒绝。"""
    def __init__(self, *_args, **_kwargs):
        raise PlatformWriteDisabled(NOT_OPENED)


def _job_identity(case):
    """岗位绑定的猎聘职位标识（case['platform_job'].encrypt_id）；没绑定为 None。纯读本机记录。"""
    job = (case or {}).get('platform_job') or {}
    return job.get('encrypt_id') if job.get('platform') == 'liepin' else None


def _card_fingerprint(card):
    return hashlib.sha256(json.dumps(card or {}, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


async def _empty_cards(*_args, **_kwargs):
    return []


async def _not_closed(*_args, **_kwargs):
    return False


async def _no_controls(*_args, **_kwargs):
    # 与 boss_resume.inspect_permissions 合并后的键一致：没有待应答的申请、没有交换请求、没有可点的按钮。
    return {'requests': [], 'accepted': False, 'contact_requests': [], 'contact_accepted': [], 'cards': [], 'buttons': {}, 'confirmations': {}, 'debug': []}


async def _liepin_controls(session):
    # 12-01 第 3a 批 Task 6：猎聘会话的可用控件取 liepin_requests.inspect（只读工具栏上要简历的按钮是否唯一可点），其余键保持为空，
    # decision_runtime 经 P.requests.available 才看得到按钮；没有待应答的简历申请、交换请求。
    from . import liepin_requests
    return {**await _no_controls(), **await liepin_requests.inspect(session)}


# 推荐列表与首聊入口：打开列表、打开资料、核对列表都会碰候选人资料或进入首聊流程，本批一律拒绝。
recommend = SimpleNamespace(
    RECOMMEND_URL='', BossRecommendContact=_RefusedContact,
    open_list=_refuse_async, open_profile=_refuse_async, verify_list=_refuse_async, switch_job=_refuse_async,
    read_cards=_empty_cards, close_profile=_not_closed, greeting_reusable=_unchanged,
    job_identity=_job_identity, card_fingerprint=_card_fingerprint, checked_filters=_refuse)

# 首聊：招呼语校验与页面动作都是发送前的步骤，本批一律拒绝。
contact = SimpleNamespace(
    BossFirstContact=_RefusedContact, valid_message=_refuse, run_first_contact=_refuse_async,
    _click=_refuse_async, _find=_refuse_async, _frame_value=_refuse_async)

# 简历：候选人申请发简历的系统提示按“不是”判断（不进接收简历路径）；可用控件读猎聘页面（只读）；接收简历拒绝。
resume = SimpleNamespace(
    is_permission_text=_no, is_resume_permission_text=_no, inspect_permissions=_liepin_controls,
    reconcile_permission=_unchanged, accept_resume_request=_refuse_async)

# 资料申请（讨要简历、换电话、换微信）：没有可做的申请，执行拒绝。
requests = SimpleNamespace(available=_empty_actions, reconcile=_unchanged, execute=_refuse_async)

# 接受交换（微信、电话）：不需要同步、没有可做的应答，执行拒绝。
consent = SimpleNamespace(needs_sync=_no, available=_empty_actions, reconcile=_unchanged, execute=_refuse_async)
