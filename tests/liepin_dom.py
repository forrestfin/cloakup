"""11-29 猎聘第 2 批 Task 6：在 node 里把猎聘夹具解析成一棵最小的假 DOM，跑页面脚本（风险检查、记录器、弹窗识别）和定位写法。

本机没有 node 时调用方跳过（与第 1 批的页面脚本行为测试同样处理）。只支持夹具用到的 HTML 和 CSS 写法：
标签、#id、.类、[属性]、[属性=|~=|*=|^=|$="值"]、:not(选择器列表)、后代与子代组合符、逗号列表。"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / 'fixtures' / 'liepin'

DOM_JS = r'''
const VOID=new Set(['meta','img','input','br','col','hr','link','source','area','base','wbr']);
const ENT={'&nbsp;':' ','&amp;':'&','&lt;':'<','&gt;':'>','&quot;':'"','&#39;':"'"};
const dec=s=>s.replace(/&(nbsp|amp|lt|gt|quot|#39);/g,m=>ENT[m]);
function splitTop(s,ch){const out=[];let depth=0,q=null,cur='';for(const c of s){if(q){cur+=c;if(c===q)q=null;continue}
 if(c==='"'||c==="'"){q=c;cur+=c;continue}if(c==='('||c==='[')depth++;if(c===')'||c===']')depth--;
 if(c===ch&&depth===0){out.push(cur);cur='';continue}cur+=c}out.push(cur);return out.map(x=>x.trim()).filter(Boolean)}
function parseComplex(s){const parts=[];let i=0,cur='',depth=0,q=null,comb=' ';
 const flush=()=>{if(cur.trim()){parts.push({comb,compound:cur.trim()});comb=' '}cur=''};
 for(;i<s.length;i++){const c=s[i];if(q){cur+=c;if(c===q)q=null;continue}if(c==='"'||c==="'"){q=c;cur+=c;continue}
  if(c==='('||c==='[')depth++;if(c===')'||c===']')depth--;
  if(depth===0&&(c===' '||c==='>')){const had=cur.trim();flush();if(c==='>')comb='>';else if(!had&&comb==='>')comb='>';continue}
  cur+=c}flush();return parts}
function matchCompound(e,s){let i=0;
 const tag=s.match(/^(\*|[a-zA-Z][\w-]*)/);if(tag){i=tag[0].length;if(tag[0]!=='*'&&e.tagName!==tag[0].toUpperCase())return false}
 while(i<s.length){const r=s.slice(i);let m;
  if(m=r.match(/^\.([\w-]+)/)){if(!e.classList.includes(m[1]))return false}
  else if(m=r.match(/^#([\w-]+)/)){if(e.getAttribute('id')!==m[1])return false}
  else if(m=r.match(/^\[([\w-]+)(?:([~*^$]?=)"?([^"\]]*)"?)?\]/)){const v=e.getAttribute(m[1]);if(v==null)return false;
   if(m[2]==='='&&v!==m[3])return false;if(m[2]==='*='&&!v.includes(m[3]))return false;if(m[2]==='^='&&!v.startsWith(m[3]))return false;
   if(m[2]==='$='&&!v.endsWith(m[3]))return false;if(m[2]==='~='&&!v.split(/\s+/).includes(m[3]))return false}
  else if(r.startsWith(':not(')){let d=0,j=0;for(;j<r.length;j++){if(r[j]==='(')d++;if(r[j]===')'){d--;if(!d)break}}
   const inner=r.slice(5,j);if(matches(e,inner))return false;m=[r.slice(0,j+1)]}
  else throw new Error('unsupported selector '+s);
  i+=m[0].length}return true}
function matchParts(e,parts,k){if(!matchCompound(e,parts[k].compound))return false;if(k===0)return true;
 if(parts[k].comb==='>')return !!e.parent&&e.parent.nodeType===1&&matchParts(e.parent,parts,k-1);
 for(let p=e.parent;p&&p.nodeType===1;p=p.parent)if(matchParts(p,parts,k-1))return true;return false}
function matches(e,sel){return splitTop(sel,',').some(s=>{const parts=parseComplex(s);return matchParts(e,parts,parts.length-1)})}
function hiddenSelf(e){return e.attrs.hidden!=null||e.classList.includes('hide')||/display\s*:\s*none/.test(e.attrs.style||'')}
function mk(tag,attrs){const e={nodeType:1,tagName:tag.toUpperCase(),attrs,children:[],parent:null,isConnected:true};
 e.classList=(attrs.class||'').split(/\s+/).filter(Boolean);
 e.getAttribute=n=>n in e.attrs?e.attrs[n]:null;e.hasAttribute=n=>n in e.attrs;e.getAttributeNames=()=>Object.keys(e.attrs);
 e.contains=n=>{for(;n;n=n.parent)if(n===e)return true;return false};
 Object.defineProperty(e,'attributes',{get(){return Object.keys(e.attrs).map(name=>({name}))}});
 Object.defineProperty(e,'childNodes',{get(){return e.children}});
 Object.defineProperty(e,'parentElement',{get(){return e.parent&&e.parent.nodeType===1?e.parent:null}});
 Object.defineProperty(e,'textContent',{get(){return e.children.map(c=>c.nodeType===3?c.text:c.textContent).join('')}});
 Object.defineProperty(e,'innerText',{get(){if(e.hidden_())return '';const block=!['SPAN','A','I','B','STRONG','LABEL','SUP','SVG','IMG','EM'].includes(e.tagName);
  const t=e.children.map(c=>c.nodeType===3?c.text:c.innerText).join('');return block?t.replace(/^\s+|\s+$/g,'')+'\n':t},configurable:true});
 e.hidden_=()=>{for(let n=e;n&&n.nodeType===1;n=n.parent)if(hiddenSelf(n))return true;return false};
 e.getBoundingClientRect=()=>e.hidden_()?{width:0,height:0}:{width:100,height:20};
 e.getClientRects=()=>e.hidden_()?[]:[e.getBoundingClientRect()];
 Object.defineProperty(e,'value',{get(){return ['TEXTAREA','INPUT'].includes(e.tagName)?(e.attrs.value!=null?e.attrs.value:e.textContent):undefined},configurable:true});
 e.matches=s=>matches(e,s);
 e.closest=s=>{for(let n=e;n&&n.nodeType===1;n=n.parent)if(matches(n,s))return n;return null};
 e.querySelectorAll=s=>{const out=[];const walk=n=>{for(const c of n.children)if(c.nodeType===1){if(matches(c,s))out.push(c);walk(c)}};walk(e);return out};
 e.querySelector=s=>e.querySelectorAll(s)[0]||null;
 e.append=c=>{c.parent=e;e.children.push(c);return c};e.remove=()=>{if(e.parent){e.parent.children=e.parent.children.filter(x=>x!==e);e.parent=null}e.isConnected=false};
 return e}
function parseHTML(html){const root=mk('#root',{});let cur=root;
 const re=/<!--[\s\S]*?-->|<![^>]*>|<\/([a-zA-Z][\w-]*)\s*>|<([a-zA-Z][\w-]*)((?:\s+[^\s=>\/]+(?:\s*=\s*"[^"]*")?)*)\s*\/?>|([^<]+)/g;let m;
 while((m=re.exec(html))){if(m[4]!=null){cur.children.push({nodeType:3,text:dec(m[4]),nodeValue:dec(m[4]),parent:cur});continue}
  if(m[1]){for(let n=cur;n&&n!==root;n=n.parent)if(n.tagName===m[1].toUpperCase()){cur=n.parent;break}continue}
  if(!m[2])continue;const attrs={};const ar=/([^\s=>\/]+)(?:\s*=\s*"([^"]*)")?/g;let a;while((a=ar.exec(m[3]||'')))attrs[a[1].toLowerCase()]=dec(a[2]==null?'':a[2]);
  const e=mk(m[2].toLowerCase(),attrs);cur.append(e);if(!VOID.has(m[2].toLowerCase()))cur=e}
 return root}
function setup(html,url){const root=parseHTML(html);const htmlEl=root.querySelector('html')||root;const body=root.querySelector('body')||root;
 const title=root.querySelector('title');const u=new URL(url);const win={};win.top=win;
 globalThis.getComputedStyle=e=>{const s=e.attrs.style||'';return {display:hiddenSelf(e)?'none':'block',visibility:/visibility\s*:\s*hidden/.test(s)?'hidden':'visible'}};
 globalThis.window=win;globalThis.location={href:url,hostname:u.hostname,pathname:u.pathname};
 globalThis.document={body,documentElement:htmlEl,title:title?title.textContent:'',querySelectorAll:s=>root.querySelectorAll(s),querySelector:s=>root.querySelector(s)};
 globalThis.OBSERVERS=[];globalThis.MutationObserver=class{constructor(cb){this.cb=cb;this.live=false;OBSERVERS.push(this)}observe(){this.live=true}disconnect(){this.live=false}};
 return {root,body,html:htmlEl}}
const V=JSON.parse(VALUES);
const out=(function(){PROGRAM})();
console.log(JSON.stringify(out===undefined?null:out));
'''


def node():
    found = shutil.which('node')
    if not found: pytest.skip('本机没有 node，跳过页面脚本的行为测试')
    return found


def fixture(name):
    return (FIXTURES / name).read_text(encoding='utf-8')


def run(program, **values):
    """在假 DOM 环境里跑一段 JS（program 是函数体，用 return 返回可 JSON 化的结果）；values 以 V.<名字> 传入。"""
    script = DOM_JS.replace('VALUES', json.dumps(json.dumps(values, ensure_ascii=False))).replace('PROGRAM', program)
    # 12-20 issue #51：脚本从 stdin 传（`node -`），不进命令行；Windows 命令行约 32767 字符上限，大夹具会 WinError 206。
    done = subprocess.run([node(), '-'], input=script, capture_output=True, text=True, encoding='utf-8', timeout=30)
    if done.returncode: raise AssertionError(done.stderr[-3000:])
    return json.loads(done.stdout)


def evaluate(html, snippet, url='https://h.liepin.com/'):
    """把 html 装进假 DOM，对它求一段页面脚本表达式（如 RISK_NOTICE_JS）的值。"""
    return run('setup(V.html,V.url);return eval(V.snippet);', html=html, snippet=snippet, url=url)


def count(html, css, url='https://h.liepin.com/'):
    """定位写法在 html 上命中几个元素。"""
    return run('setup(V.html,V.url);return document.querySelectorAll(V.css).length;', html=html, css=css, url=url)


# ---- 12-02 第 3b 批 Task 4：简历详情页点开聊按钮之后的开聊弹窗、职位下拉、已发送提示、推荐窗 ----
# 合成自 11-28 视频，待核实：没有采到这几块的真实 DOM，只知道看得见的文字和控件种类，结构按 antd 弹窗／下拉／单选／勾选框的惯例写（prefix 可换成站内别的类名前缀）。
def _modal(title, body, footer, prefix='ant', header=True, close=True):
    """footer 为 None 时没有底部栏（12-03 核对：真实开聊弹窗的“立即开聊”在弹窗正文的 .btn-bar 里，没有 modal-footer）。"""
    p = prefix
    head = '<div class="%s-modal-header"><div class="%s-modal-title">%s</div></div>' % (p, p, title) if header else '<div class="pop-head"><span>%s</span></div>' % title
    return ('<div class="%s-modal-root"><div class="%s-modal-mask"></div><div tabindex="-1" class="%s-modal-wrap" role="dialog"><div role="document" class="%s-modal" aria-modal="true"><div class="%s-modal-content">'
            '%s%s<div class="%s-modal-body">%s</div>%s</div></div></div></div>'
            % (p, p, p, p, p, '<button type="button" aria-label="Close" class="%s-modal-close"><span class="%s-modal-close-x">×</span></button>' % (p, p) if close else '<span class="pop-close-icon"></span>',
               head, p, body, '' if footer is None else '<div class="%s-modal-footer">%s</div>' % (p, footer)))


def _job_label(job):
    return '<span class="job-title">%s</span><span class="job-comp">%s</span><span>%s</span><span>%s</span><span>%s</span>' % (job['title'], job.get('company', '示例公司A'), job.get('years', '3-5年'), job.get('salary', '面议'), job.get('city', '示例城市甲'))


def contact_dialog(greetings, checked=0, job=None, title='请选择职位开聊', prefix='ant', header=True, submit='立即开聊', ids=False):
    """开聊弹窗：开聊职位下拉（job 为当前显示的职位，None 时是占位文字）、打招呼语单选（checked 为选中的下标，默认第一条）、“修改打招呼语”链接、开聊按钮、右上角 ×。
    12-03 按 12-02 采到的真实骨架（data/analysis/liepin-pages-20261202-092028.json）改写：打招呼语是 .hpublic-message-select-box-new 里的 div.li-item
    （选中的带 li-select-active，文字在 p.lang-text），修改链接是 a.edit-btn，“立即开聊”在正文 .btn-bar 里的 button.btn-ok，没有 modal-footer。"""
    p = prefix
    value = '<span class="%s-select-selection-item"%s>%s</span>' % (p, ' data-value="%s"' % job['id'] if ids else '', _job_label(job)) if job else '<span class="%s-select-selection-placeholder">请选择开聊的职位</span>' % p
    select = '<div class="%s-select %s-select-single"><div class="%s-select-selector"><span class="%s-select-selection-search"><input type="search" class="%s-select-selection-search-input" readonly></span>%s</div></div>' % (p, p, p, p, p, value)
    items = ''.join('<div class="li-item li-select-new%s"><span class="select-circle-wrap%s"><span class="select-circle"></span></span><p class="lang-text">%s</p></div>'
                    % (' li-select-active' if i == checked else '', ' select-circle-wrap-active' if i == checked else '', text) for i, text in enumerate(greetings))
    body = ('<form class="%s-form"><div class="%s-form-item"><label class="%s-form-item-required">开聊职位</label>%s</div>'
            '<div class="%s-form-item"><label class="%s-form-item-required">打招呼语</label><div class="hpublic-message-select-box-new hpublic-message-select-box-auto"><ul>%s</ul>'
            '<a class="edit-btn"><span class="anticon"><svg></svg></span>修改打招呼语</a></div></div>'
            '<div class="btn-bar hide-btn-cancel"><button type="button" class="%s-btn %s-btn-primary %s-btn-lg btn-ok xpath-job-and-msg-ok-btn-new"><span>%s</span></button></div></form>'
            % (p, p, p, select, p, p, items, p, p, p, submit))
    return _modal(title, body, None, prefix, header)


def job_dropdown(jobs, prefix='ant', ids=False, holder=False):
    """展开的开聊职位下拉（antd 弹出层挂在 body 下，不在弹窗里）：每项是职位名、公司、年限、薪资、城市，末尾有“去发职位”链接。ids=True 时选项带职位标识属性（属性名是猜的）。"""
    p = prefix
    items = ''.join('<div class="%s-select-item %s-select-item-option"%s><div class="%s-select-item-option-content">%s</div></div>' % (p, p, ' data-value="%s"' % job['id'] if ids else '', p, _job_label(job)) for job in jobs)
    if holder:items = '<div class="rc-virtual-list-holder"><div class="rc-virtual-list-holder-inner">%s</div></div>' % items  # 12-20 issue #46：虚拟列表的滚动层
    return '<div class="%s-select-dropdown"><div class="rc-virtual-list">%s</div><div class="dropdown-foot">没有合适职位<a class="post-job">去发职位</a></div></div>' % (p, items)


def recommend_popup(label='测**', count=10, prefix='ant', header=True, close=True):
    """开聊后 1–2 秒弹出的推荐窗：标题“已向<称呼>发送打招呼语”，副标题，默认全选的相似候选人、全选、七天内不再提示、“免费开聊 N/N”、右上角 ×。"""
    p = prefix
    box = lambda text, cls='': '<label class="%s-checkbox-wrapper %s-checkbox-wrapper-checked %s"><span class="%s-checkbox %s-checkbox-checked"><input type="checkbox" class="%s-checkbox-input"><span class="%s-checkbox-inner"></span></span><span>%s</span></label>' % (p, p, cls, p, p, p, p, text)
    rows = ''.join('<div class="similar-item">%s</div>' % box('示**%d 示例职位甲 示例公司A' % i) for i in range(3))
    remind = '<label class="%s-checkbox-wrapper no-remind"><span class="%s-checkbox"><input type="checkbox" class="%s-checkbox-input"><span class="%s-checkbox-inner"></span></span><span>七天内不再提示</span></label>' % (p, p, p, p)
    body = '<p class="sub-title">限时福利，一键免费开聊相似候选人</p><div class="similar-list">%s</div>%s' % (rows, box('全选', 'check-all'))
    return _modal('已向%s发送打招呼语' % label, body, '%s<button type="button" class="%s-btn %s-btn-primary"><span>免费开聊 %d/%d</span></button>' % (remind, p, p, count, count), prefix, header, close)


SENT_TOAST = '<div class="ant-message"><div class="ant-message-notice"><div class="ant-message-notice-content"><span>已向候选人发出消息，可到我的沟通中查看</span></div></div></div>'
