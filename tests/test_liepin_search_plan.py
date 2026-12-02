import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cloakup import liepin_search_plan as sp
from cloakup.screening import ScreeningUnavailable

# 11-30 猎聘外联演练 Task 5a：定搜索条件是独立模型调用，只送岗位资料与以往搜索统计（约束 7）；
# 两份测试岗位资料可以写岗位词，代码与提示词不行（约束 8）。
JOB_A = {'title':'供应商质量工程师','company':'示例企业甲','location':'苏州-工业园区','requirements':'任职要求：\n1. 5 年以上 SQE 工作经验\n2. 熟悉 PPAP、8D 流程\n3. 本科及以上学历'}
JOB_B = {'title':'锂电池电芯工艺主管','company':'示例企业乙','location':'宁德','requirements':'岗位要求：\n1. 3 年以上电芯涂布工艺经验\n2. 硕士学历优先'}
WORDS_A = ('供应商', '质量', 'SQE', 'PPAP', '8D', '工程师')
WORDS_B = ('锂电', '电芯', '涂布', '工艺', '主管')

GOOD = {'keywords':{'mode':'all','words':['SQE']},'titles':{'scope':'current','words':['供应商质量工程师']},'companies':{'scope':'all','words':[]},
        'city':'苏州','years':'5-10年','education':'本科','unified':None,'industry':None,'current_title':None,'active':None}


class FakeLLM:
    def __init__(self, result=None, error=None, host='ark.cn-beijing.volces.com'):
        self.client = NS(raw=NS(base_url='https://%s/api/v3' % host))
        self.model = 'test-model'
        self.result = result
        self.error = error
        self.calls = []

    async def json(self, *, system, content, schema, effort='low', structured=True):
        self.calls.append({'system':system,'content':content,'schema':schema,'effort':effort})
        if self.error: raise self.error
        return self.result


class Cases:
    def __init__(self): self.audits = []
    def audit(self, case, kind, **details): self.audits.append((kind, details))


def job_case(snapshot=JOB_A):
    return {'id':'case1','job':{'snapshot':dict(snapshot)},
            'confirmed_facts':[{'id':'f1','kind':'education','value':'统招本科及以上','status':'confirmed','scope':'job'},
                               {'id':'f2','kind':'experience','value':'未确认的说法','status':'unconfirmed','scope':'job'},
                               {'id':'f3','kind':'cooperation','value':'账号级的说法','status':'confirmed','scope':'account'}],
            'job_sourcing':{'must_haves':[{'id':'mh_a','text':'有供应商质量相关经历','source':'jd','note':'客户原话：王经理说的 13812345678'}]},
            'candidates':{'p1':{'id':'p1','profile':{'display_name':'张三','summary':'候选人私密经历'}}}}


async def test_plan_search_payload_holds_only_job_material():
    llm, cases = FakeLLM(GOOD), Cases()
    history = [{'conditions':GOOD,'total':1200,'passed':3}]
    out = await sp.plan_search(NS(cases=cases), job_case(), history, llm=llm)
    assert out == GOOD
    call = llm.calls[0]
    assert call['effort'] == 'low' and call['schema'] is sp.SEARCH_SCHEMA
    payload = json.loads(call['content'])
    assert set(payload) == {'job', 'facts', 'must_haves', 'history', 'unsupported'}
    assert payload['job']['title'] == '供应商质量工程师' and any('SQE' in line for line in payload['job']['lines'])
    assert payload['facts'] == ['统招本科及以上']  # 只送已确认、岗位范围的事实
    assert payload['must_haves'] == ['有供应商质量相关经历']  # 必须项的 note（客户原话）不送
    assert payload['history'] == [{'conditions':GOOD,'total':1200,'passed':3,'capped':False,'skipped':[]}]
    text = call['content']
    for secret in ('张三', '候选人私密经历', 'candidates', '13812345678', '王经理', '示例企业甲'): assert secret not in text
    # 审计只记条件与结果数
    assert cases.audits == [('search_plan', {'conditions':GOOD,'history':[{'total':1200,'passed':3}]})]


async def test_plan_search_runs_job_text_through_redact(monkeypatch):
    seen = []
    real = sp.redact
    def spy(text, person, **kw):
        seen.append(text);return real(text, person, **kw)
    monkeypatch.setattr(sp, 'redact', spy)
    llm = FakeLLM(GOOD)
    await sp.plan_search(NS(cases=Cases()), job_case(), [], llm=llm)
    assert seen and any('SQE' in t for t in seen) and any('供应商质量工程师' in t for t in seen)


@pytest.mark.parametrize('bad', [
    None, {}, {**GOOD, 'age':[25, 35]}, {**GOOD, 'gender':'男'}, {**GOOD, 'years':'7年'}, {**GOOD, 'years':[10, 3]},
    {**GOOD, 'education':'小学'}, {**GOOD, 'keywords':{'mode':'some','words':['x']}},
    {**GOOD, 'keywords':{'mode':'all','words':['a','b','c','d','e','f']}}, {**GOOD, 'titles':{'scope':'future','words':[]}},
    {**GOOD, 'city':'x' * 50},
])
async def test_plan_search_rejects_output_outside_the_schema(bad):
    cases = Cases()
    with pytest.raises(ScreeningUnavailable): await sp.plan_search(NS(cases=cases), job_case(), [], llm=FakeLLM(bad))
    assert not cases.audits


async def test_plan_search_accepts_custom_year_range_and_page_options():
    out = await sp.plan_search(NS(cases=Cases()), job_case(), [], llm=FakeLLM({**GOOD, 'years':[3, 8], 'education':'博士/博士后', 'unified':True}))
    assert out['years'] == [3, 8]


async def test_plan_search_fails_closed():
    with pytest.raises(ScreeningUnavailable): await sp.plan_search(NS(cases=Cases()), job_case(), [], llm=FakeLLM(error=RuntimeError()))
    llm = FakeLLM(GOOD, host='evil.example.com')
    with pytest.raises(ScreeningUnavailable): await sp.plan_search(NS(cases=Cases()), job_case(), [], llm=llm)
    assert not llm.calls
    empty = {'id':'c','job':{'snapshot':{}},'confirmed_facts':[],'job_sourcing':{'must_haves':[]}}
    llm = FakeLLM(GOOD)
    with pytest.raises(ScreeningUnavailable): await sp.plan_search(NS(cases=Cases()), empty, [], llm=llm)
    assert not llm.calls


async def test_plan_search_keeps_only_recent_valid_history():
    llm = FakeLLM(GOOD)
    junk = [{'conditions':{'age':[20, 30]},'total':5,'passed':0}, {'conditions':GOOD,'total':'x','passed':0}]
    history = junk + [{'conditions':GOOD,'total':n,'passed':0} for n in range(10)]
    await sp.plan_search(NS(cases=Cases()), job_case(), history, llm=llm)
    sent = json.loads(llm.calls[0]['content'])['history']
    assert len(sent) == sp.HISTORY_LIMIT and [h['total'] for h in sent] == list(range(10))[-sp.HISTORY_LIMIT:]
    assert all('age' not in json.dumps(h) for h in sent)


async def test_capped_totals_and_unused_conditions_reach_the_model():
    # 12-01 演练现场：结果数页面只显示“3000+”（读成 3001），模型不知道这是封顶，也不知道哪些条件页面没填上，重搜还是 3000+。
    llm = FakeLLM(GOOD)
    history = [{'conditions':GOOD,'total':3001,'passed':0,'skipped':['unified','industry','titles_scope','unticked_hide_chat','页面文字']},
               {'conditions':GOOD,'total':120,'passed':2}]
    await sp.plan_search(NS(cases=Cases()), job_case(), history, llm=llm)
    payload = json.loads(llm.calls[0]['content'])
    assert payload['history'][0]['capped'] is True and payload['history'][1]['capped'] is False
    assert payload['history'][0]['skipped'] == ['unified', 'industry', 'titles_scope']  # 只送条件名，勾选框和页面文字不送
    assert payload['unsupported'] == list(sp.UNSUPPORTED) and set(sp.UNSUPPORTED) <= set(sp.SEARCH_SCHEMA['properties'])
    assert '3000' in llm.calls[0]['system'] and 'unsupported' in llm.calls[0]['system']


def test_schema_has_no_age_or_gender():
    assert sp.SEARCH_SCHEMA['additionalProperties'] is False
    assert not any(k in sp.SEARCH_SCHEMA['properties'] for k in ('age', 'gender', 'sex'))


def test_no_industry_words_in_search_code():  # 约束 8；Task 5b 补进 liepin_search.py
    from cloakup import liepin_search
    for module in (sp, liepin_search):
        source = Path(module.__file__).read_text(encoding='utf-8')
        for word in WORDS_A + WORDS_B: assert word not in source, (module.__name__, word)
