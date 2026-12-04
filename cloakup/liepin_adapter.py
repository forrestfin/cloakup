"""猎聘 platform adapter（11-29 猎聘第 2 批 Task 9 起；12-01 第 3a 批 Task 7 打开回复；12-02 第 3b 批 Task 8 打开首聊）。沟通页（读取、发送、回执、取消选中、新招呼导入）用 liepin_chat，职位与额度、定位登记、访问检查用 liepin_* 模块，
找人（recommend：找人页搜索、读卡片、新标签页读简历详情，只读；11-30 外联演练 Task 5b）用 liepin_search，资料申请用 liepin_requests（第 3a 批 Task 5：要简历人工阶段，系统不点击），
简历的可用控件读 liepin_readonly.resume（Task 6：只读工具栏），沟通页里的首聊（contact）与交换应答（consent）仍是 liepin_readonly 的占位（不接受交换联系方式：读取返回空、写入抛 PlatformWriteDisabled）；
找人详情页的开聊动作在 liepin_contact（经 liepin_search.recommend.BossRecommendContact）。
writes_enabled=True：收件、回复、追聊、要简历；outreach_enabled=True（12-02 管理员决定）：执行器排首聊批次，是否由系统点击另看 liepin_contact.LIEPIN_FIRST_CONTACT_AUTO
（上线时为 False：人工阶段，系统不点任何按钮，12-03 起一次一位、每天至多交给管理员 5 位），首聊演练照常、不占首聊额度；origin_gate=True：只接手候选人发起的会话和本机有首聊记录的会话；
contact_filter=True：发出文字先查联系方式；self_heal=False：没有页面自愈、恢复顾问与定位替换（只读检查照常）。"""
from __future__ import annotations
from . import liepin_access, liepin_chat, liepin_jobs, liepin_readonly, liepin_requests, liepin_search, liepin_selectors
from .sourcing_platform import PlatformAdapter, register

LIEPIN=PlatformAdapter(platform='liepin',environment_id='liepin:default',state_key='liepin',hosts=('liepin.com',),chat_url=liepin_chat.CHAT_URL,chat_prefix='liepin-chat:',candidate_prefix='liepin-res:',profile_dir='profiles/liepin',label='猎聘',
    chat=liepin_chat,recommend=liepin_search.recommend,contact=liepin_readonly.contact,resume=liepin_readonly.resume,requests=liepin_requests,consent=liepin_readonly.consent,
    jobs=liepin_jobs,selectors=liepin_selectors,access=liepin_access,writes_enabled=True,outreach_enabled=True,origin_gate=True,contact_filter=True,self_heal=False,display=':100',vnc_port=5901,timezone='Asia/Shanghai',window=(1440,0,1440,1000))
register(LIEPIN)
