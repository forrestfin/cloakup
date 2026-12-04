"""BOSS直聘 platform adapter: forwards to the existing `boss_*` modules with the legacy keys unchanged."""
from __future__ import annotations
from . import boss_access, boss_chat, boss_contact, boss_contact_consent, boss_jobs, boss_recommend, boss_requests, boss_resume, boss_selectors
from .sourcing_platform import PlatformAdapter, register

BOSS=PlatformAdapter(platform='boss',environment_id='boss:default',state_key='boss',hosts=('zhipin.com',),chat_url=boss_chat.CHAT_URL,chat_prefix='boss-chat:',candidate_prefix='boss-geek:',profile_dir='profiles/boss',label='BOSS',
    chat=boss_chat,recommend=boss_recommend,contact=boss_contact,resume=boss_resume,requests=boss_requests,consent=boss_contact_consent,jobs=boss_jobs,selectors=boss_selectors,access=boss_access,window=(0,0,1440,1000))
register(BOSS)
