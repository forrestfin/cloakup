if((!window.__cloakupRiskRec||window.__cloakupRiskRec.dead)&&typeof MutationObserver==='function'&&document.documentElement&&/(^|\.)zhipin\.com$/.test(location.hostname||'')){
 const old=window.__cloakupRiskRec,buf=old?old.buf:[],re=/__WORDS__/,vis=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0};
 const look=(e,retry)=>{if(!e||!e.isConnected)return;const raw=e.textContent||'';if(raw.length>4000||!re.test(raw))return;
  if(e.closest(__SKIP__)||e.querySelector(__AREAS__))return;
  if(!vis(e)){if(retry)setTimeout(()=>look(e,false),400);return}
  const t=(e.innerText||'').trim(),m=t.length<=200&&t.match(re);
  if(m&&buf.length<20&&!(buf.length&&buf[buf.length-1].word===m[0]))buf.push({word:m[0],at:Date.now()});};
 const surfaces=(n,deep)=>{const e=n&&(n.nodeType===1?n:n.parentElement);if(!e)return [];const up=e.closest(__SURFACES__),out=up?[up]:[];
  if(deep&&n.nodeType===1)out.push(...e.querySelectorAll(__SURFACES__));return out;};
 const rec={buf,last:Date.now(),dead:false,drain:()=>{rec.last=Date.now();return buf.splice(0,buf.length)}};
 const ob=new MutationObserver(ms=>{if(Date.now()-rec.last>600000){ob.disconnect();rec.dead=true;return}
  for(const m of ms)for(const n of (m.type==='childList'?Array.from(m.addedNodes||[]):[m.target]))for(const e of surfaces(n,m.type==='childList'))look(e,true);});
 ob.observe(document.documentElement,{childList:true,subtree:true,characterData:true,attributes:true,attributeFilter:['class','style','hidden']});
 window.__cloakupRiskRec=rec;}