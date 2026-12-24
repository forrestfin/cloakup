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


def test_years_mean_total_work_years_not_the_must_have_experience_12_04():
    # 12-04 现场：条件一直是“工作年限 5-10 年”，找人页的工作年限是总工龄；最近 10 位被初筛筛掉的全是“某类从业经验 5 年以上”没满足（实际 1.5–4.7 年，
    # 前面是别的工作），10 年以上工龄的人反而被排除。规则里补上：工作年限是总工龄；必须项要求某类经验满 N 年时，下限要明显高于 N 且不设上限。不写岗位、行业的词（约束 8）。
    assert '工作年限是总工龄' in sp.SYSTEM and '不设上限' in sp.SYSTEM and '[最少年数, 50]' in sp.SYSTEM


# 12-04 管理员：岗位页“猎聘搜索条件”。固定条件由管理员定死、覆盖模型给的同名字段；补充说明脱敏后送给定条件模型参考；
# 存在岗位的 job_sourcing.search_preset，不进寻访配置与发布快照（不走隔离验收），由岗位变更在安全点换上。年龄、性别永远不提供。
PRESET = {'fixed': {'years': [7, 50], 'titles': {'scope': 'current', 'words': ['供应商质量工程师']}}, 'note': '优先在甲方工厂任职的人，联系 13812345678'}


def test_checked_preset_accepts_only_page_fields_and_short_note():
    out = sp.checked_preset(PRESET)
    assert out['fixed'] == PRESET['fixed'] and out['note'] == PRESET['note']
    assert sp.checked_preset({'fixed': {}, 'note': ''}) == {'fixed': {}, 'note': ''}
    assert sp.checked_preset(None) == {'fixed': {}, 'note': ''}
    assert set(sp.PRESET_FIELDS) == {'years', 'education', 'city', 'titles', 'companies', 'keywords', 'active', 'expected_city', 'enrollment', 'school', 'job_hop'}
    for bad in ({'fixed': {'age': [25, 35]}}, {'fixed': {'gender': '男'}}, {'fixed': {'industry': 'x'}}, {'fixed': {'years': '7年'}},
                {'fixed': {'years': [10, 3]}}, {'fixed': {'titles': {'scope': 'now', 'words': []}}}, {'note': 'x' * 201}, {'fixed': [], 'note': ''}, 'x'):
        with pytest.raises(ValueError):sp.checked_preset(bad)


async def test_fixed_conditions_override_the_model_and_note_reaches_it_redacted():
    llm, cases = FakeLLM(GOOD), Cases()
    case = job_case();case['job_sourcing']['search_preset'] = sp.checked_preset(PRESET)
    out = await sp.plan_search(NS(cases=cases), case, [], llm=llm)
    assert out == {**GOOD, 'years': [7, 50], 'titles': {'scope': 'current', 'words': ['供应商质量工程师']}}
    payload = json.loads(llm.calls[0]['content'])
    assert payload['fixed'] == PRESET['fixed'] and '优先在甲方工厂任职的人' in payload['admin_note'] and '13812345678' not in llm.calls[0]['content']
    assert 'fixed' in sp.SYSTEM and 'admin_note' in sp.SYSTEM
    assert cases.audits[0][1]['fixed'] == ['titles', 'years']
    # 没设搜索条件时载荷不变（不出现空的 fixed、admin_note）
    llm2 = FakeLLM(GOOD);await sp.plan_search(NS(cases=Cases()), job_case(), [], llm=llm2)
    assert set(json.loads(llm2.calls[0]['content'])) == {'job', 'facts', 'must_haves', 'history', 'unsupported'}


def test_preset_city_is_one_plain_name_12_23():
    # 12-23 管理员固定城市：只能填一个城市名，和找人页选项一致（不带“市”），多个城市写在一起要拒绝并说明。
    city = lambda v: sp.checked_preset({'fixed': {'city': v}, 'note': ''})['fixed']
    assert city(' 武汉市 ') == city('武汉') == {'city': '武汉'}
    for bad in ('武汉、长沙', '武汉,长沙', '武汉，长沙', '武汉 长沙', '武汉/长沙'):
        with pytest.raises(ValueError, match='城市只能填一个'):city(bad)
    with pytest.raises(ValueError):city(3)
    assert city('') == {} and city('  ') == {} and city(None) == {}


async def test_fixed_city_and_companies_override_the_model_12_23():
    # 12-23：管理员固定的城市、公司名称覆盖模型给的同名字段。
    fixed = {'city': '武汉', 'companies': {'scope': 'past', 'words': ['示例公司']}}
    case = job_case();case['job_sourcing']['search_preset'] = sp.checked_preset({'fixed': fixed, 'note': ''})
    out = await sp.plan_search(NS(cases=Cases()), case, [], llm=FakeLLM({**GOOD, 'city': None}))
    assert out['city'] == '武汉' and out['companies'] == fixed['companies']


def test_recent_searches_for_the_job_page():
    # 12-04：岗位页“猎聘搜索条件”的最近效果：最近几次定下的条件（含哪些是管理员固定的）、时间；只取程序自己写的审计，不含候选人信息。
    audit = [{'kind': 'search_run', 'at': 10.0 + i, 'details': {'conditions': {**GOOD, 'years': [i, 50]}, 'total': 100 + i, 'skipped': [], 'reused': i == 4}} for i in range(5)]
    audit.insert(2, {'kind': 'search_plan', 'at': 11.5, 'details': {}})
    out = sp.recent_searches({'audit': audit, 'candidates': {'a': {'screening': {'at': 14.5, 'outcome': 'pass', 'items': []}}}})
    assert [x['at'] for x in out] == [14.0, 13.0, 12.0] and out[0]['reused'] and out[0]['total'] == 104 and out[0]['conditions']['years'] == [4, 50]
    assert (out[0]['reviewed'], out[0]['passed'], out[1]['reviewed']) == (1, 1, 0)
    assert sp.recent_searches({}) == []


# 12-04 管理员“统一的找人收窄方案”：① 正式批次的搜索带上这次搜索之后的初筛审阅、通过数和各条必须项筛掉的人数；
# ②（12-23 起作废：改为按上一次结果数定档位，见 next_level／adjust；原做法是连续 3000+ 时按固定顺序收紧、过少时反顺序放宽）；③ 效果好的条件下一批直接沿用；
# （④ 12-23 起：结果超过 500 时当批最多再收紧搜一次，在 liepin_search）。只改字段的收窄方式，不加任何岗位词；管理员固定的字段不动。
def _person(at, outcome, unmet=()):
    return {'screening': {'at': at, 'outcome': outcome, 'items': [{'id': i, 'verdict': 'unmet'} for i in unmet]}}


def test_run_history_counts_screening_after_each_search():
    case = {'job_sourcing': {'must_haves': [{'id': 'mh_a', 'text': 'A'}, {'id': 'mh_b', 'text': 'B'}]},
            'audit': [{'kind': 'search_run', 'at': 100.0, 'details': {'conditions': GOOD, 'total': 3001, 'skipped': ['industry']}},
                      {'kind': 'conversation_visit', 'at': 150.0, 'details': {}},
                      {'kind': 'search_run', 'at': 200.0, 'details': {'conditions': {**GOOD, 'city': None}, 'total': 120, 'skipped': [], 'level': -1}}],
            'candidates': {'1': _person(110, 'reject', ['mh_b']), '2': _person(120, 'pass'), '3': _person(130, 'reject', ['mh_b', 'mh_a']),
                           '4': _person(210, 'pass'), '5': _person(220, 'pass'), '6': {'screening': None}, '7': _person(50, 'reject', ['mh_a'])}}
    assert sp.run_history(case) == [
        {'conditions': GOOD, 'total': 3001, 'passed': 1, 'reviewed': 3, 'rejected_by': {'1': 1, '2': 2}, 'skipped': ['industry']},
        {'conditions': {**GOOD, 'city': None}, 'total': 120, 'passed': 2, 'reviewed': 2, 'rejected_by': {}, 'skipped': [], 'level': -1}]
    out = sp._history(sp.run_history(case))
    assert out[0]['reviewed'] == 3 and out[0]['rejected_by'] == {'1': 1, '2': 2} and out[0]['capped']
    assert 'rejected_by' in sp.SYSTEM


# 12-23 管理员：条件限制太少、结果常 3000+。改为按档位（-2～+1）收紧或放宽，每次按上一次的结果数升降一档，起点就收紧。
def test_next_level_12_23():
    run = lambda total, level=None: {'total': total, **({} if level is None else {'level': level})}
    assert sp.next_level([]) == 0 and sp.next_level([run(3001)]) == 0      # 旧记录没有档位：从 0 开始
    assert sp.next_level([run(501, 0)]) == 1 and sp.next_level([run(3001, 1)]) == 1
    assert sp.next_level([run(49, 0)]) == -1 and sp.next_level([run(0, -2)]) == -2
    assert [sp.next_level([run(t, -1)]) for t in (50, 500)] == [-1, -1]
    assert sp.next_level([run(3001, 0), run(60, 1)]) == 1                  # 只看最后一次


def test_levels_tighten_and_loosen_12_23():
    base = {**GOOD, 'titles': {'scope': 'all', 'words': ['职位一']}, 'keywords': {'mode': 'any', 'words': ['一', '二', '三', '四']}, 'years': '5-10年', 'active': '示例活跃'}
    zero = sp.adjust(base, 0)[0]
    assert zero == {**base, 'titles': {'scope': 'current', 'words': ['职位一']}, 'keywords': {'mode': 'all', 'words': ['一', '二', '三']}}
    assert sp.adjust(base, 1)[0] == {**zero, 'years': [7, 50]}
    assert sp.adjust({**base, 'years': None}, 1)[0]['years'] is None
    one = sp.adjust(zero, -1)[0]
    assert (one['titles']['scope'], one['keywords']['mode'], one['active']) == ('current', 'any', None)
    two = sp.adjust(zero, -2)[0]
    assert (two['titles']['scope'], two['keywords']['mode'], two['active']) == ('all', 'any', None)
    for level in range(sp.LEVEL_MIN, sp.LEVEL_MAX + 1):
        assert sp.adjust(base, level, fixed=('titles', 'keywords', 'years', 'active')) == (base, [])
        assert sp.checked(sp.adjust(base, level)[0])
    empty = {**base, 'titles': {'scope': 'all', 'words': []}, 'keywords': {'mode': 'any', 'words': []}}
    assert sp.adjust(empty, 0) == (empty, [])


async def test_plain_city_location_reaches_the_model_12_23():
    # 12-23：工作地点只写城市名时原来不送模型，模型无从填城市。
    llm = FakeLLM(GOOD);await sp.plan_search(NS(cases=Cases()), job_case(JOB_B), [], llm=llm)
    assert json.loads(llm.calls[0]['content'])['job']['location'] == '宁德'
    llm = FakeLLM(GOOD);await sp.plan_search(NS(cases=Cases()), job_case({**JOB_B, 'location': ''}), [], llm=llm)
    assert 'location' not in json.loads(llm.calls[0]['content'])['job']


def test_prompt_asks_for_a_narrow_start_12_23():
    for text in ('50 到 500 人', 'job.location', '不限城市', '超过 500'): assert text in sp.SYSTEM


def test_good_conditions_are_reused_without_asking_the_model():
    good = {'conditions': GOOD, 'total': 200, 'passed': 2, 'reviewed': 3}
    case = {'job_sourcing': {}}
    assert sp.reusable(case, [{'conditions': {**GOOD, 'city': None}, 'total': 3001, 'passed': 0, 'reviewed': 3}, good]) == GOOD
    for last in ({**good, 'total': 3001}, {**good, 'total': 20}, {**good, 'passed': 1}, {**good, 'reviewed': 1, 'passed': 1}):
        assert sp.reusable(case, [good, last]) is None
    assert sp.reusable(case, []) is None
    # 沿用时管理员现在的固定条件仍然优先
    case = {'job_sourcing': {'search_preset': {'fixed': {'years': [7, 50]}, 'note': ''}}}
    assert sp.reusable(case, [good]) == {**GOOD, 'years': [7, 50]}


async def test_plan_search_applies_the_ladder_before_admin_fixed_fields():
    llm, cases = FakeLLM({**GOOD, 'titles': {'scope': 'all', 'words': ['职位一']}}), Cases()
    out = await sp.plan_search(NS(cases=cases), job_case(), [{'conditions': GOOD, 'total': 3001, 'passed': 0}], llm=llm)
    assert out['titles']['scope'] == 'current' and cases.audits[0][1]['adjusted'] == ['titles_current']


# 12-23 管理员“目前猎聘中支持的搜索条件都要能去设置”：期望城市、统招、院校、跳槽频率只由管理员设置；连同活跃度都要在从找人页读回的选项里。
OPTS = {'at': 1.0, 'fields': {'city': ['武汉'], 'expected_city': ['武汉'], 'enrollment': ['选项甲'], 'active': ['选项乙'], 'job_hop': ['选项丙']}, 'missing': ['school']}
ADMIN = {'expected_city': '武汉', 'enrollment': '选项甲', 'school': '选项丁', 'job_hop': '选项丙'}


def _options_db(doc):
    def get(kind, key):
        assert (kind, key) == (sp.OPTIONS_KIND, 'liepin')
        if doc is None:raise FileNotFoundError(key)
        return doc
    return NS(get=get)


def test_admin_fields_must_be_page_options_12_23():
    ok = {'expected_city': '武汉', 'enrollment': '选项甲', 'active': '选项乙', 'job_hop': '选项丙'}
    assert sp.checked_preset({'fixed': ok, 'note': ''}, OPTS)['fixed'] == ok
    for bad in ({'enrollment': '没有这项'}, {'active': '活跃'}, {'city': '宁德'}):
        with pytest.raises(ValueError, match='不在猎聘的选项里'):sp.checked_preset({'fixed': bad, 'note': ''}, OPTS)
    for options in ({}, OPTS):
        with pytest.raises(ValueError, match='请先读取猎聘选项'):sp.checked_preset({'fixed': {'school': '选项丁'}, 'note': ''}, options)
    with pytest.raises(ValueError, match='请先读取猎聘选项'):sp.checked_preset({'fixed': {'active': '选项乙'}, 'note': ''}, {})
    assert sp.checked_preset({'fixed': {'city': '宁德'}, 'note': ''}, {})['fixed'] == {'city': '宁德'}   # 没读过选项：城市照旧可填
    assert sp.checked_preset({'fixed': {'city': '武汉市', 'school': None}, 'note': ''}, OPTS)['fixed'] == {'city': '武汉'}
    # 读取已存的预设不核对选项：以前自由填写的活跃度、选项后来变了的条件照旧有效
    old = {'active': '活跃', **ADMIN}
    assert sp.checked_preset({'fixed': old, 'note': ''})['fixed'] == old


def test_reused_conditions_drop_unfixed_admin_fields_12_23():
    last = {'conditions': {**GOOD, 'expected_city': '武汉'}, 'total': 200, 'passed': 2, 'reviewed': 3}
    assert sp.reusable({'job_sourcing': {}}, [last]) == GOOD
    fixed = {'job_sourcing': {'search_preset': {'fixed': {'expected_city': '武汉'}, 'note': ''}}}
    assert sp.reusable(fixed, [last]) == {**GOOD, 'expected_city': '武汉'}


async def test_only_the_admin_sets_the_four_admin_fields_12_23():
    case = job_case();case['job_sourcing']['search_preset'] = {'fixed': {**ADMIN, 'education': '硕士'}, 'note': ''}
    history = [{'conditions': {**GOOD, **ADMIN}, 'total': 3001, 'passed': 0, 'skipped': ['school']}]
    llm = FakeLLM(GOOD);out = await sp.plan_search(NS(cases=Cases()), case, history, llm=llm)
    assert {k: out[k] for k in sp.ADMIN_FIELDS} == ADMIN and out['education'] == '硕士'
    # 模型的输出格式里没有这四项，载荷里也不出现（提示词要求照原样填写 fixed，填了就不合格）
    payload = json.loads(llm.calls[0]['content'])
    assert payload['fixed'] == {'education': '硕士'} and payload['history'][0]['conditions'] == GOOD
    assert llm.calls[0]['schema'] is sp.SEARCH_SCHEMA and not set(sp.ADMIN_FIELDS) & set(sp.SEARCH_SCHEMA['properties'])
    with pytest.raises(ScreeningUnavailable):await sp.plan_search(NS(cases=Cases()), job_case(), [], llm=FakeLLM({**GOOD, 'school': '选项丁'}))
    # 只固定了这四项：载荷里没有空的 fixed
    case['job_sourcing']['search_preset']['fixed'] = dict(ADMIN)
    llm = FakeLLM(GOOD);await sp.plan_search(NS(cases=Cases()), case, [], llm=llm)
    assert 'fixed' not in json.loads(llm.calls[0]['content'])
    # 任何档位都不动这四项
    for level in range(sp.LEVEL_MIN, sp.LEVEL_MAX + 1):
        assert {k: sp.adjust({**GOOD, **ADMIN}, level)[0][k] for k in ADMIN} == ADMIN


async def test_model_activity_outside_the_page_options_is_dropped_12_23():
    async def plan(active, db):
        llm = FakeLLM({**GOOD, 'active': active});out = await sp.plan_search(NS(cases=Cases(), db=db), job_case(), [], llm=llm)
        return out['active'], json.loads(llm.calls[0]['content'])
    active, payload = await plan('活跃', _options_db(OPTS))
    assert active is None and payload['active_options'] == ['选项乙'] and 'active_options' in sp.SYSTEM
    assert (await plan('选项乙', _options_db(OPTS)))[0] == '选项乙'
    for doc in (None, {'at': 1.0, 'fields': {}, 'missing': ['active']}):   # 没有读到活跃度的选项：和原来一样
        active, payload = await plan('活跃', _options_db(doc))
        assert active == '活跃' and 'active_options' not in payload


def test_recent_searches_say_what_did_not_apply_12_23():
    run = lambda at, **kw: {'kind': 'search_run', 'at': at, 'details': {'conditions': GOOD, 'total': 100, 'skipped': [], **kw}}
    out = sp.recent_searches({'audit': [run(1.0), run(2.0, not_applied=None), run(3.0, not_applied=['school'])]})
    assert [x['not_applied'] for x in out] == [['school'], [], []]   # 旧记录没有这一项、那次页面没读出来都不显示


def test_reused_activity_must_still_be_a_page_option_12_23():
    # 12-23 审查：以前搜得好的条件里带着页面没有的活跃度，沿用时也要去掉；管理员固定的不动，没读过选项时照旧。
    last = {'conditions': {**GOOD, 'active': '活跃'}, 'total': 200, 'passed': 2, 'reviewed': 3};case = {'job_sourcing': {}}
    assert sp.reusable(case, [last], _options_db(OPTS)) == GOOD
    for db in (None, _options_db(None)):assert sp.reusable(case, [last], db)['active'] == '活跃'
    listed = {**last, 'conditions': {**GOOD, 'active': '选项乙'}}
    assert sp.reusable(case, [listed], _options_db(OPTS))['active'] == '选项乙'
    fixed = {'job_sourcing': {'search_preset': {'fixed': {'active': '活跃'}, 'note': ''}}}
    assert sp.reusable(fixed, [last], _options_db(OPTS))['active'] == '活跃'


async def test_long_page_options_can_be_saved_and_used_12_23():
    # 12-23 审查：超过 20 字的选项能选却存不进去，报错还写着英文字段名。
    long = '近五年' * 9
    fields = {k: [long] for k in ('expected_city', 'enrollment', 'school', 'active', 'job_hop')};fixed = {k: long for k in fields}
    assert sp.checked_preset({'fixed': fixed, 'note': ''}, {'fields': fields})['fixed'] == fixed
    assert sp.checked({**GOOD, **fixed})
    out = await sp.plan_search(NS(cases=Cases(), db=_options_db({'fields': fields})), job_case(), [], llm=FakeLLM({**GOOD, 'active': long}))
    assert out['active'] == long   # 模型照选项填的也合格
    for field, name in (('school', '院校要求'), ('active', '活跃度'), ('years', '工作年限'), ('titles', '职位名称')):
        with pytest.raises(ValueError, match='固定条件「' + name + '」格式不对'):sp.checked_preset({'fixed': {field: 3}, 'note': ''})


def test_old_audits_without_the_new_fields_keep_working_12_23():
    # 终审：years_base（加工龄之前的值）和 fixed（当时固定的字段名）是新加的；旧记录没有，照旧沿用、照原样送模型。
    last = {'conditions': {**GOOD, 'years': [7, 50]}, 'total': 200, 'passed': 2, 'reviewed': 3}
    out = sp.reusable({'job_sourcing': {}}, [last])
    assert out == last['conditions'] and out.years_base is None and sp._history([last])[0]['conditions'] == last['conditions']
    # 管理员后来固定了工龄：沿用时以固定的为准，不再记加之前的值
    fixed = {'job_sourcing': {'search_preset': {'fixed': {'years': [3, 50]}, 'note': ''}}}
    out = sp.reusable(fixed, [{**last, 'years_base': '5-10年'}])
    assert out['years'] == [3, 50] and out.years_base is None
    # 坏记录不让整批失败
    assert sp.reusable({'job_sourcing': {}}, [{**last, 'conditions': '坏记录'}], _options_db(OPTS)) is None


async def test_model_city_is_normalised_like_the_admin_one_12_23():
    # 终审：找人页的城市选项不带“市”；模型写了“苏州市”就对不上选项，这一批不搜索。
    for given, want in (('苏州市', '苏州'), (' 苏州 ', '苏州'), ('津市', '津市'), (' ', None), (None, None)):
        assert (await sp.plan_search(NS(cases=Cases()), job_case(), [], llm=FakeLLM({**GOOD, 'city': given})))['city'] == want


def test_recent_searches_include_what_was_skipped_12_23():
    # 终审：公司、职位名称、工龄、学历没填上时只记在 skipped 里，岗位页看不到。
    run = {'kind': 'search_run', 'at': 1.0, 'details': {'conditions': GOOD, 'total': 100, 'not_applied': ['school', 'keywords'], 'skipped': ['titles', 'school', 'years']}}
    assert sp.recent_searches({'audit': [run]})[0]['not_applied'] == ['school', 'keywords', 'titles', 'years']
