from cloakup.resume_capture import professional_sections


def test_sections_exclude_personal_header_and_preserve_professional_details():
 text='姓名甲\n女 30岁\n个人优势\n多年招聘交付经验\n工作经历\n2020-2025 某企业\n负责寻访、项目管理\n教育经历\n某大学 专业\n技能特长\n人才地图\n举报\n网站页脚'
 result=professional_sections(text)
 assert set(result)=={'个人优势','工作经历','教育经历','技能特长'}
 assert '负责寻访' in result['工作经历']
 assert '姓名甲' not in str(result) and '30岁' not in str(result) and '网站页脚' not in str(result)


def test_no_recognized_sections_does_not_invent_resume():
 assert professional_sections('页面没有可读在线简历，需要授权')=={}


async def test_online_resume_capture_passes_the_persistent_daily_reload_gate(tmp_path,monkeypatch):
 # 11-28 三批终审：在线简历采集打开会话时也带上每天一次的整页重载闸门（数据库记录，跨重启保留）。
 from types import SimpleNamespace as NS
 from cloakup import boss_chat
 from cloakup.resume_capture import capture_online_resume
 from cloakup.sourcing import CaseStore
 store=CaseStore(tmp_path);case=store.create('https://www.zhipin.com/web/chat/job/edit?encryptId=test-job')
 store.bind_job(case,{'title':'测试岗位','requirements':'招聘经历'})
 person=store.add_candidate(case,'candidate:12-0','https://www.zhipin.com/web/chat/recommend',{'summary':'招聘经历'})
 person['conversation']={'chat_id':'12-0','receiver':'测试候选人','job_title':'测试岗位'};store.save(case)
 gates=[]
 async def open_chat(session,**binding):gates.append(binding.get('reload_gate'));raise boss_chat.ChatSelectionUnavailable('对不上',stage='list_identity',reason='list_identity_mismatch')
 monkeypatch.setattr(boss_chat,'open_conversation',open_chat)
 async def press(key):pass
 await capture_online_resume(NS(cases=store),{'id':'run'},NS(page=NS(url=boss_chat.CHAT_URL),press_key=press),case['id'],person['id'])
 assert gates and callable(gates[0]) and gates[0]('12-0') is True
 gates[0].consume('12-0');assert store.db.get(boss_chat.RELOAD_KIND,'12-0')['chat_id']=='12-0' and gates[0]('12-0') is False
