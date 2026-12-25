"""Authentication recovery UI. All mutations intercepted, no business actions."""
import copy,json,os,urllib.request
from playwright.sync_api import sync_playwright,expect
base=os.environ.get('CLOAKUP_TEST_URL','http://127.0.0.1:8766')
fixture=json.load(urllib.request.urlopen(base+'/api/state'))
task=next(t for t in fixture['definitions'] if t['config']['engine']=='boss_sourcing')
jid='a'*32
job={'id':jid,'mode':'automation_task','task_id':task['id'],'task_snapshot':task,'params':{},'created':1794701000,'status':'failed','phase':'exploration','phases':[{'phase':'readiness'},{'phase':'exploration'}],'events':[],'error':'SourcingError: BOSS 已显示登录表单','can_recover_login':True,'result':None,'interaction':None}
fixture['runs']=[job];fixture['busy']=None
writes=[]
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',headless=True)
    ctx=browser.new_context(viewport={'width':1440,'height':1000})
    def route(r):
        url=r.request.url
        if url==base+'/api/state':r.fulfill(json=fixture);return
        if r.request.method=='POST':
            b=r.request.post_data_json;writes.append(b)
            assert url==base+'/api/runs/'+jid+'/action'
            if b['action']=='recover_login':
                job.update(status='running',error=None,can_recover_login=False)
                fixture['busy']=jid;r.fulfill(json={'ok':True});return
            raise AssertionError(b)
        assert url.startswith(base)
        r.continue_()
    ctx.route('**/*',route)
    page=ctx.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
    page.goto(base+'/?view=execution&run='+jid,wait_until='networkidle')
    expect(page.get_by_role('button',name='登录并恢复此任务',exact=True)).to_be_visible()
    expect(page.get_by_role('link',name='导出完整记录',exact=True)).to_be_visible()
    page.get_by_role('button',name='登录并恢复此任务',exact=True).click()
    expect(page.get_by_role('button',name='登录并恢复此任务',exact=True)).to_have_count(0)
    assert len(writes)==1
    for width in [390,320]:
        page.set_viewport_size({'width':width,'height':900});page.reload(wait_until='networkidle')
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    assert not errors,errors
    browser.close()
print(json.dumps({'legacy_recovery':'verified','page_errors':errors},ensure_ascii=False))
