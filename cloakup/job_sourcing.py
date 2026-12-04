"""Job-owned business preferences, snapshotted with the JD in validated bundles."""
import copy,hashlib,json,time,uuid
from .greeting_policy import render

KEYS={'greeting','outreach_terms','recommend_filters','must_haves'}
MUST_HAVE_SOURCES={'jd','client_feedback'}
DRAFTS='must_have_drafts'
# 12-04 管理员：岗位页“猎聘搜索条件”（liepin_search_plan.checked_preset），只存在本机岗位上，由岗位变更在安全点换上。
PRESET='search_preset'
# 只存在本机岗位上、不进寻访配置与发布快照的键：保存配置、按生效版本加载岗位时都原样保留。
LOCAL_KEYS=(DRAFTS,PRESET)

def local(value,keys=LOCAL_KEYS):
 """job_sourcing 里只属于本机岗位的部分（见 LOCAL_KEYS）。按生效版本加载、发布时只带 (PRESET,)：必须项草稿在这两处原来就不保留，不改。"""
 return {k:copy.deepcopy(value[k]) for k in keys if isinstance(value,dict) and value.get(k)}

def checked_must_haves(items):
 if not isinstance(items,list):raise ValueError('岗位必须项需为列表')
 result,seen,ids=[],set(),set()
 for item in items:
  if not isinstance(item,dict) or not isinstance(item.get('text'),str):raise ValueError('每条岗位必须项需包含文字条件')
  text=item['text'].strip();note=item.get('note') or ''
  if not 1<=len(text)<=60:raise ValueError('每条岗位必须项为1至60字')
  if item.get('source') not in MUST_HAVE_SOURCES:raise ValueError('岗位必须项来源只能是岗位 JD 或客户反馈')
  if not isinstance(note,str) or len(note.strip())>120:raise ValueError('岗位必须项备注最多120字')
  if text in seen:continue
  ident=str(item.get('id') or 'mh_'+uuid.uuid4().hex[:8])
  if ident in ids:raise ValueError('岗位必须项标识重复')
  seen.add(text);ids.add(ident);added=item.get('added_at')
  result.append({'id':ident,'text':text,'source':item['source'],'note':note.strip(),'added_at':float(added) if isinstance(added,(int,float)) and not isinstance(added,bool) else time.time()})
 if len(result)>10:raise ValueError('每个岗位最多10条必须项')
 return result

def must_haves_revision(items):
 if not items:return ''
 return hashlib.sha256(json.dumps(sorted([str(v['id']),v['text']] for v in items),ensure_ascii=False).encode()).hexdigest()[:16]

def checked(value,case):
 from .sourcing_platform import adapter_for
 checked_filters=adapter_for('boss').recommend.checked_filters  # 推荐筛选条件目前只有 BOSS 一套校验
 if isinstance(value,dict) and 'must_haves' not in value:value={**value,'must_haves':[]} # 旧版本已发布配置无必须项
 if isinstance(value,dict) and set(value)&set(LOCAL_KEYS):value={k:v for k,v in value.items() if k not in LOCAL_KEYS} # 11-30 Task 4：JD 必须项草稿（12-04 起还有搜索条件）只在本机岗位上，不进寻访配置与快照
 if not isinstance(value,dict) or set(value)!=KEYS:raise ValueError('岗位寻访配置需包含首聊、职业关键词与推荐条件')
 result=copy.deepcopy(value)
 result['must_haves']=checked_must_haves(result['must_haves'])
 if not isinstance(result['greeting'],str):raise ValueError('岗位首聊必须为文字')
 render(result['greeting'],case)
 terms=result['outreach_terms']
 if not isinstance(terms,list) or len(terms)>30 or any(not isinstance(t,str) or not 1<=len(t.strip())<=40 for t in terms):raise ValueError('每个岗位最多30个职业关键词，每个1至40字')
 result['outreach_terms']=list(dict.fromkeys(t.strip() for t in terms))
 checked_filters(result['recommend_filters'])
 return result

def raw_profile(case,legacy=None):
 """岗位寻访配置原样（不校验）：有 job_sourcing 用它，没有就按旧字段投影。resolve 在此之上做校验；
 11-30 Task 4 fix round 1：给猎聘岗位写 JD 必须项草稿时只用它，不在别的平台岗位上跑 BOSS 的首聊、推荐条件校验。"""
 if case.get('job_sourcing') is not None:return copy.deepcopy(case['job_sourcing'])
 # Explicit compatibility projection only; new task saves never copy job A into B.
 legacy=legacy or {}
 return {'greeting':case.get('desired_greeting') or case.get('greeting_draft') or legacy.get('greeting') or case.get('platform_greeting_text',''),
  'outreach_terms':list(case.get('execution',{}).get('outreach_terms') or legacy.get('execution',{}).get('outreach_terms',[])),
  'recommend_filters':list(case.get('recommend_filters') or legacy.get('recommend_filters',[])),'must_haves':[]}

def resolve(case,legacy=None):
 return checked(raw_profile(case,legacy),case)

def apply(case,value):
 profile=checked(value,case)
 case['job_sourcing']={**profile,**local(case.get('job_sourcing'))}  # 保存寻访配置不丢未核对的 JD 必须项草稿、搜索条件
 case['desired_greeting']=render(profile['greeting'],case)
 case['recommend_filters']=copy.deepcopy(profile['recommend_filters'])
 case.setdefault('execution',{})['outreach_terms']=copy.deepcopy(profile['outreach_terms'])
 return case
