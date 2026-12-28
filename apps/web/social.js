/* Embedded Social Ops Studio (运营). Mounted inside #v-social > #socialPage. */
const socialOpen = (() => {
  const path = "/api/social";
  const platform = {xhs:"小红书",douyin:"抖音",wechat:"微信公众号"};
  const modes = {observe:"观察",assist:"辅助",semi:"半自动",auto:"自主"};
  const states = {pending:"待精修",scheduled:"已排期",working:"发布中",reviewing:"核实中",published:"已发布",stored:"已存草稿",manual:"需处理",failed:"未成功",uncertain:"待核实",cancelled:"已取消"};
  const navTabs = {studio:"工作台",inbox:"评论",report:"复盘",account:"账号设置"};
  const platOrder = ["douyin","xhs","wechat"];
  const platDesc = {
    douyin:"个人抖音号通过本地 VM Chrome 固定工作流自动上传、挂蓝色 #话题并发布。",
    xhs:"支持图文/视频创作发布工作台，同时内置小红书互动养号（点赞、评论、回复与笔记草稿审核）。",
    wechat:"对接微信公众号官方接口（AppID + AppSecret），支持深度图文排版、一键存入公众号草稿箱或发布。"
  };
  const kinds = {post:"正式发布",draft:"存入草稿箱",reply:"回复评论"};
  const labels = {views:"浏览",likes:"点赞",favorites:"收藏",comments:"评论"};
  const vstyles = {
    auto:"AI 自主挑选（按选题自动轮换风格）",
    editorial:"杂志轻奢宋体（柔光投影 + 星光弧线）",
    cinema:"电影胶片感（细画幅线 + 宽字距宋体）",
    magazine:"高定干货排版（左对齐大字 + 琥珀竖标）",
    highlight:"荧光重点标色（粗黑体 + 暖黄笔刷高亮）",
    gallery:"极简画廊线框（细白描双线框 + 雅致宋体）",
    minimal:"极简纯净电影（无装饰轻盈宋体 + 纯净字幕）"
  };
  const xhsFormats = {
    auto:"AI 智能多形式轮换（图文/全文字/全图为主·偶尔视频）",
    photo_story:"全图实景组图（3–4 张电影/胶片氛围摄影）",
    text_card:"全文字大字报 / 备忘录（高冲击纯排版·无配图）",
    carousel_guide:"多图干货卡片（封面 + 重点拆解）",
    diary_note:"极简氛围单图 + 走心第一人称长文",
    short_video:"偶尔口播短视频（20 秒真人出镜·低频穿插）"
  };
  const xhsFmtShort = {
    photo_story:"全图实景",
    text_card:"全文字大字报",
    carousel_guide:"干货卡片",
    diary_note:"极简单图",
    short_video:"口播短视频"
  };
  const xhsStyles = {
    auto:"AI 智能匹配（有爆款原图则真复刻画风，否则多风格轮换）",
    viral_clone:"真·复刻原爆款画风与结构（AI 看图直出同款）",
    apple_memo:"苹果备忘录极简风（纯白+黄荧光高亮）",
    magazine_ink:"静奢报刊杂志风（墨绿刊头+新闻纸格）",
    obsidian_gold:"黑金高净值质感风（曜石黑+香槟金）",
    cobalt_bauhaus:"克莱因蓝包豪斯风（深海蓝+现代几何）",
    film_diary:"胶片电影日记风（35mm 白边相框）",
    warm_editorial:"暖米手账画册风（温润米纸+琥珀）"
  };
  const xhsStyleShort = {
    viral_clone:"真·复刻原爆款画风",
    apple_memo:"苹果备忘录风",
    magazine_ink:"静奢报刊风",
    obsidian_gold:"黑金高净值风",
    cobalt_bauhaus:"克莱因蓝风",
    film_diary:"胶片日记风",
    warm_editorial:"暖米画册风"
  };
  const viralRenderLabel = {
    ai_native_clone:"AI 看图直出同款画风",
    pure_photo_clone:"纯实拍同色调复刻",
    pure_memo_clone:"无框纯文字备忘录复刻"
  };

  const e = esc, req = (method,p="",body) => api(method,path+p,body);
  const date = ts => ts ? new Date(ts*1000).toLocaleString("zh-CN",{hour12:false}) : "—";
  const localTime = ts => {const d=new Date(ts*1000); return new Date(d-d.getTimezoneOffset()*60000).toISOString().slice(0,16)};
  const field = (k,label,val="",type="text",extra="",hint="") =>
    line(label,`<input aria-label="${label}" name="${k}" type="${type}" value="${e(val)}" ${extra}>`,hint);
  const area = (k,label,val="",rows=3,hint="") =>
    line(label,`<textarea aria-label="${label}" name="${k}" rows="${rows}">${e(val)}</textarea>`,hint);
  const tick = (k,label,on,value="1") => `<label class="soc-check"><input type="checkbox" name="${k}" value="${e(value)}" ${on?"checked":""}><span>${e(label)}</span></label>`;
  const opt = (map,v) => Object.entries(map).map(([k,t])=>`<option value="${e(k)}" ${k===v?"selected":""}>${e(t)}</option>`).join("");
  const btn = (action,label,id="",main=false) => `<button type="button" data-op="${action}" data-id="${e(id)}" class="btn sm${main?" primary":""}">${e(label)}</button>`;
  const empty = s => `<div class="soc-empty">${e(s)}</div>`;
  const tag = s => {
    const tone=["已发布","已同步","已绑定应用","已绑定本地 VM","已存草稿"].includes(s)?"ok":
      ["暂停中","风控暂停中","未成功","待核实","需处理"].includes(s)?"bad":
      ["待精修","发布中","核实中","已排期"].includes(s)?"warn":"";
    return `<span class="chip soc-badge ${tone}">${e(s)}</span>`;
  };
  const metric = (label,n,goal) => `<div><small>${label}</small><b>${e(n)}${goal?`<span> / ${e(goal)}</span>`:""}</b></div>`;
  const heading = title => `<div class="grp-h"><h2>${title}</h2></div>`;
  const line = (label,control,hint="") => row(label,hint,control,"",control.includes("<textarea")?"top":"");
  const choices = content => `<div class="soc-row">${content}</div>`;
  const submit = t => `<button class="btn primary" type="submit">${t}</button>`;

  const tagsOf = s => {
    const out=[];
    for(const m of (s||"").matchAll(/#([\u4e00-\u9fffA-Za-z0-9_-]{2,24})/g)){
      const t="#"+m[1];
      if(!out.includes(t))out.push(t);
      if(out.length>=8)break;
    }
    return out;
  };
  const bodyOf = s => (s||"").replace(/(?:^|\s)#[\u4e00-\u9fffA-Za-z0-9_-]{2,24}/g,"").replace(/\n{3,}/g,"\n\n").trim();
  const mergeTags = (body, rawTags) => {
    const cleanBody = bodyOf(body);
    const seen=[];
    for(const part of (rawTags||"").trim().split(/[\s,，、;；#]+/)){
      const t=part.replace(/[^\u4e00-\u9fffA-Za-z0-9_-]/g,"").replace(/^[_-]+|[_-]+$/g,"");
      if(t.length>=2&&t.length<=24&&!seen.includes(t))seen.push(t);
      if(seen.length>=8)break;
    }
    return seen.length?(cleanBody?cleanBody+"\n":"")+seen.map(t=>"#"+t).join(" "):cleanBody;
  };

  let root, data, a, xhsData=null, curPlat="douyin", tab="studio", stage="drafts", fresh=false, showCreate=false, createMode="ai",
      ideas=[], timer=null, pollTimer=null, busy=false, openSchedId="", selViralId="", selXhsFmt="auto", selXhsStyle="auto";

  const q = s => root?.querySelector(s);
  const job = id => (data?.jobs||[]).find(j=>j.id===id);

  function notice(text, ms=7000) {
    const el=q("[role=status]"); if(!el)return;
    el.textContent=text; clearTimeout(timer);
    if(ms) timer=setTimeout(()=>{if(el.isConnected)el.textContent=""}, ms);
  }

  let lbEl=null, lbList=[], lbIdx=0;
  function ensureLightbox() {
    if(lbEl&&lbEl.isConnected) return lbEl;
    lbEl=document.createElement("div");
    lbEl.id="socLightbox";
    lbEl.className="soc-lightbox";
    lbEl.hidden=true;
    lbEl.innerHTML=`<div class="soc-lb-top"><span id="socLbCount"></span><button type="button" class="soc-lb-btn" data-lb="close" aria-label="关闭">×</button></div>
      <div class="soc-lb-stage"><img id="socLbImg" alt="放大预览"></div>
      <button type="button" class="soc-lb-btn soc-lb-nav soc-lb-prev" data-lb="prev" aria-label="上一张">‹</button>
      <button type="button" class="soc-lb-btn soc-lb-nav soc-lb-next" data-lb="next" aria-label="下一张">›</button>`;
    lbEl.addEventListener("click",ev=>{
      const act=ev.target.closest("[data-lb]")?.dataset.lb;
      if(act==="close"||ev.target===lbEl){ lbEl.hidden=true; return; }
      if(act==="prev"){ lbIdx=(lbIdx-1+lbList.length)%lbList.length; renderLightbox(); }
      if(act==="next"){ lbIdx=(lbIdx+1)%lbList.length; renderLightbox(); }
    });
    document.addEventListener("keydown",ev=>{
      if(!lbEl||lbEl.hidden) return;
      if(ev.key==="Escape") lbEl.hidden=true;
      else if(ev.key==="ArrowLeft"&&lbList.length>1){ lbIdx=(lbIdx-1+lbList.length)%lbList.length; renderLightbox(); }
      else if(ev.key==="ArrowRight"&&lbList.length>1){ lbIdx=(lbIdx+1)%lbList.length; renderLightbox(); }
    });
    document.body.appendChild(lbEl);
    return lbEl;
  }
  function renderLightbox() {
    const el=ensureLightbox();
    const img=el.querySelector("#socLbImg");
    const cnt=el.querySelector("#socLbCount");
    const multi=lbList.length>1;
    img.src=lbList[lbIdx]||"";
    cnt.textContent=multi?`第 ${lbIdx+1} / ${lbList.length} 张（支持键盘 ← → 切换，Esc 关闭）`:"高清预览（点击空白处或按 Esc 关闭）";
    el.querySelector("[data-lb=prev]").hidden=!multi;
    el.querySelector("[data-lb=next]").hidden=!multi;
    el.hidden=false;
  }
  function openLightbox(urls, idx=0) {
    lbList=urls||[]; if(!lbList.length) return;
    lbIdx=Math.max(0,Math.min(idx,lbList.length-1));
    renderLightbox();
  }

  function mediaEl(keys, compact=false) {
    const list=keys||[];
    if(!list.length) return `<div class="soc-empty" style="padding:18px 8px">暂无视频/图片素材</div>`;
    const imgs=list.filter(k=>!k.endsWith(".mp4")).map(k=>path+"/assets/"+encodeURIComponent(k));
    const imgsAttr=e(JSON.stringify(imgs));
    if(!compact && list.length>1 && !list.some(k=>k.endsWith(".mp4"))){
      return `<div class="soc-carousel-wrap" data-imgs="${imgsAttr}">
        <div class="soc-carousel">${list.map((k,i)=>{
          const src=path+"/assets/"+encodeURIComponent(k);
          return `<figure class="soc-slide"><img src="${src}" alt="第 ${i+1} 页" data-op="zoom" data-idx="${i}"></figure>`;
        }).join("")}</div>
        <div class="soc-media-bar">
          <div class="soc-media-nav">
            <button type="button" class="soc-media-btn" data-op="slide_prev">‹</button>
            <span data-slide-ind>1 / ${list.length}</span>
            <button type="button" class="soc-media-btn" data-op="slide_next">›</button>
          </div>
          <button type="button" class="soc-media-btn" data-op="zoom_cur">放大查看</button>
        </div>
      </div>`;
    }
    return list.map((k,i)=>{
      const src=path+"/assets/"+encodeURIComponent(k);
      const cls=compact?"soc-asset-sm":"soc-asset";
      return k.endsWith(".mp4")
        ? `<video class="${cls}" controls playsinline preload="metadata" src="${src}"></video>`
        : `<div class="soc-carousel-wrap" data-imgs="${imgsAttr}"><img class="${cls}" src="${src}" alt="作品素材" data-op="zoom" data-idx="${i}">${compact?"":`<div class="soc-media-bar"><span>点击图片放大</span><button type="button" class="soc-media-btn" data-op="zoom" data-idx="${i}">放大查看</button></div>`}</div>`;
    }).join("");
  }

  function attach(keys, title="素材", fileName="files", keepName="keep", accept="image/jpeg,image/png,image/webp,video/mp4", hint="") {
    const list=(keys||[]).map(k=>`<label class="soc-row"><input type="checkbox" name="${keepName}" value="${e(k)}" checked>${mediaEl([k],true)}</label>`).join("");
    return line(title,`<input type="file" name="${fileName}" accept="${accept}" multiple><div class="soc-row" style="margin-top:6px">${list}</div>`,hint);
  }

  async function upload(form, current, fileName="files", keepName="keep", maxCount=10) {
    const keep=new Set(form.getAll(keepName)), out=(current||[]).filter(k=>keep.has(k));
    for(const f of form.getAll(fileName).filter(x=>x&&x.size)){
      if(out.length>=maxCount)throw Error("最多上传 "+maxCount+" 个文件");
      const r=await fetch(path+"/assets",{method:"POST",headers:{...H(),"Content-Type":f.type||"application/octet-stream"},body:f});
      const body=await r.json().catch(()=>({detail:"上传失败"}));
      if(!r.ok)throw Error(body.detail||"上传失败");
      out.push(body.asset);
    }
    return out;
  }

  function stageOf(j) {
    if(["working","reviewing","manual","uncertain","failed"].includes(j.status)) return "active";
    if(j.status==="scheduled") return "scheduled";
    if(["published","stored"].includes(j.status)) return "done";
    if(j.status==="pending") return "drafts";
    return "other";
  }

  function updateSidebarBadge() {
    const badge=document.getElementById("socialBadge");
    if(!badge||!data) return;
    const n=(data.jobs||[]).filter(j=>["working","reviewing","manual","uncertain"].includes(j.status)).length;
    badge.textContent=n?String(n):"";
    badge.style.display=n?"inline-flex":"none";
  }

  /* 7-step live publish stepper */
  function stepper(j) {
    const steps=Array.isArray(j.receipt?.steps)?j.receipt.steps:[];
    const wfs=j.receipt?.wf_stage||"";
    const s=j.status;
    const has=prefix=>steps.some(x=>String(x).startsWith(prefix));
    const defs=[
      {k:"preflight", label:"1.登录校验", done:has("preflight:")},
      {k:"upload", label:"2.直传素材", done:has("upload:")},
      {k:"editor", label:a?.platform==="xhs"?"3.图文就绪":"3.转码就绪", done:has("editor_ready:")},
      {k:"title", label:"4.填写标题", done:has("title:")},
      {k:"tags", label:a?.platform==="xhs"?"5.挂载话题":"5.蓝色话题", done:has("body+tags:")},
      {k:"submit", label:"6.点击发布", done:has("submit:")},
      {k:"verify", label:"7.作品核实", done:s==="published"||s==="stored"||has("verify:found")||has("verify:redirected")},
    ];
    let activeIdx=-1, warnIdx=-1;
    if(s==="working"||s==="reviewing"){
      if(wfs==="starting"||wfs==="uploading") activeIdx=has("preflight:")?1:0;
      else if(wfs==="filling") activeIdx=has("editor_ready:")?4:2;
      else if(wfs==="submitting") activeIdx=has("submit:")?6:5;
      else activeIdx=defs.findIndex(d=>!d.done);
    } else if(s==="manual"||s==="uncertain"||s==="failed"){
      const firstUndone=defs.findIndex(d=>!d.done);
      warnIdx=firstUndone>=0?firstUndone:6;
    }
    return `<div class="soc-stepper">${defs.map((d,i)=>{
      const cls=i===warnIdx?"warn":(d.done?"done":(i===activeIdx?"active":""));
      const mark=cls==="done"?"✓":(cls==="warn"?"!":(i+1));
      return `<div class="soc-step ${cls}"><span class="dot">${mark}</span><span>${d.label}</span></div>`;
    }).join("")}</div>`;
  }

  /* Creation panel (AI Studio or Manual) */
  function createPanel() {
    if(!showCreate) return "";
    const vrefs=data?.viral_refs||[];
    const viralOpts=Object.fromEntries([
      ["","自动匹配未复刻的爆款基因（无则按智能轮换）"],
      ...vrefs.map(r=>[r.id,`${xhsFmtShort[r.format]||r.format} · ${xhsStyleShort[r.visual_style]||r.visual_style}｜${(r.ref_title||"").slice(0,22)}${r.likes?` (${r.likes}赞)`:""}`])
    ]);
    return `<section class="soc-card" style="border-color:var(--acc)">
      <div class="soc-card-hd">
        <h3>${createMode==="ai"?"新建作品（AI 选题制作）":"手写新建作品"}</h3>
        <div class="soc-row soc-push">
          <button type="button" class="btn sm${createMode==="ai"?" primary":""}" data-op="cmode" data-id="ai">AI 选题制作</button>
          <button type="button" class="btn sm${createMode==="manual"?" primary":""}" data-op="cmode" data-id="manual">手写成稿</button>
          ${btn("toggle_create","收起")}
        </div>
      </div>
      ${createMode==="ai"?`<form data-form="generate" class="rows">
        ${line("目标账号",choices(data.accounts.map(x=>tick("targets",x.name+" · "+platform[x.platform],x.id===a.id,x.id)).join("")))}
        ${line("选题参考",choices(btn("ideas","查看 AI 资讯热点")+btn("pick","采用推荐选题"))+'<div id="socialTrends"></div>')}
        ${field("topic","选题","","text","","留空自动从账号选题库挑选最佳选题")}
        ${area("source","创作资料（可选）","",3,"补充具体事实、经历或参考要点")}
        ${a.platform==="xhs"?`
          ${line("小红书帖子形式",`<select aria-label="小红书帖子形式" name="xhs_format">${opt(xhsFormats,selXhsFmt||"auto")}</select>`,"智能轮换会自动在全图实景 / 全文字大字报 / 干货卡片 / 极简单图间切换，口播视频默认低频克制")}
          ${line("视觉风格模板",`<select aria-label="视觉风格模板" name="xhs_style">${opt(xhsStyles,selXhsStyle||"auto")}</select>`,"成稿后可在待精修区 1 秒免积分任意切换 6 套独特风格")}
          ${vrefs.length?line("对标爆款经验",`<select aria-label="对标爆款经验" name="viral_id">${opt(viralOpts,selViralId||"")}</select>`,"只学习爆款的形式、标题钩子与叙事节奏，100% 原创写我方题材"):""}
          ${field("cover_title","封面大标题（可选）","","text","maxlength=40","留空自动提炼吸睛封面金句")}
        `:""}
        ${a.platform==="douyin"?line("封面与字幕风格",`<select aria-label="封面与字幕风格" name="style">${opt(vstyles,a.video_style||"auto")}</select>`,"生成后可在工作台 3 秒免积分任意切换 6 套风格")+field("cover_title","封面大标题（可选）","","text","maxlength=60","留空自动用标题；可填更简短吸睛的封面金句")+field("cta_label","结尾互动按钮","评论区聊聊","text","maxlength=16"):""}
        <div id="socGenProgress" hidden>
          <div class="soc-gen-steps">
            ${a.platform==="xhs"
              ?`<div class="soc-gen-step" data-gs="1">1. 联网查实操攻略</div>
                <div class="soc-gen-step" data-gs="2">2. 按选定形式写稿+质检</div>
                <div class="soc-gen-step" data-gs="3">3. 生成实景素材 / 排版</div>
                <div class="soc-gen-step" data-gs="4">4. 保存待精修作品</div>`
              :a.platform==="wechat"
              ?`<div class="soc-gen-step" data-gs="1">1. 联网调研实操资料</div>
                <div class="soc-gen-step" data-gs="2">2. 撰写长文+逻辑质检</div>
                <div class="soc-gen-step" data-gs="3">3. 生成封面配图</div>
                <div class="soc-gen-step" data-gs="4">4. 保存待精修稿</div>`
              :`<div class="soc-gen-step" data-gs="1">1. 联网调研与写脚本</div>
                <div class="soc-gen-step" data-gs="2">2. 生成多段视频</div>
                <div class="soc-gen-step" data-gs="3">3. 语音质检/剪重复</div>
                <div class="soc-gen-step" data-gs="4">4. 压制封面与字幕</div>`}
          </div>
        </div>
        <div class="savebar"><span class="note">成稿后直接进入「待精修」，确认满意再一键发布。</span>${submit("开始制作待精修稿")}</div>
      </form>`:`<form data-form="write" class="rows">
        ${a.platform==="wechat"||a.browser_mode?line("发布方式",'<select aria-label="发布方式" name="kind"><option value="post">正式发布作品</option><option value="draft">仅存入草稿箱</option></select>'):""}
        ${field("title","标题","","text",`required maxlength=${a.platform==="xhs"?20:30}`)}
        ${area("text",a.platform==="xhs"?"笔记正文":"正文 / 视频简介","",5)}
        ${field("hashtags","话题标签（#话题）","","text","maxlength=240 placeholder=\"例如：#琼港双城 #海南生活 #香港日常\"")}
        ${attach([],"视频或图片素材")}
        <div class="savebar">${submit("保存到待精修")}</div>
      </form>`}
    </section>`;
  }

  /* Compact thumbnail strip + upload/replace/delete/set-cover controls for editable drafts */
  function assetEditor(j) {
    const id=j.id, list=j.assets||[];
    const hasMp4=list.some(k=>k.endsWith(".mp4"));
    if(hasMp4){
      return `<div class="soc-row" style="margin-top:6px;gap:6px">
        <button type="button" class="btn sm" data-op="asset_replace_vid" data-id="${e(id)}">上传替换视频</button>
        <input type="file" hidden accept="video/mp4" data-asset-file="replace_vid" data-id="${e(id)}">
      </div>`;
    }
    const canDel=list.length>1;
    const thumbs=list.map((k,i)=>{
      const src=path+"/assets/"+encodeURIComponent(k);
      return `<div style="position:relative;width:54px;flex:0 0 54px;border-radius:7px;overflow:hidden;border:1px solid var(--bd);background:rgba(255,255,255,.03)">
        <img src="${src}" alt="图 ${i+1}" data-op="asset_jump" data-id="${e(id)}" data-idx="${i}" style="width:54px;height:72px;object-fit:cover;display:block;cursor:pointer">
        <span style="position:absolute;left:3px;top:3px;font-size:10px;line-height:1;padding:2px 4px;border-radius:4px;background:rgba(0,0,0,.72);color:#fff">${i===0?"封面":"#"+(i+1)}</span>
        ${canDel?`<button type="button" title="删除第 ${i+1} 张" data-op="asset_del" data-id="${e(id)}" data-idx="${i}" style="position:absolute;right:2px;top:2px;width:18px;height:18px;border:none;border-radius:99px;background:rgba(190,38,38,.9);color:#fff;font-size:12px;line-height:1;cursor:pointer;padding:0;display:flex;align-items:center;justify-content:center">×</button>`:""}
        ${i>0?`<button type="button" title="设为第1张封面" data-op="asset_cover" data-id="${e(id)}" data-idx="${i}" style="position:absolute;left:0;right:0;bottom:0;border:none;background:rgba(0,0,0,.68);color:#f3d299;font-size:10px;line-height:1.5;cursor:pointer;padding:1px 0">设封面</button>`:""}
      </div>`;
    }).join("");
    return `<div style="margin-top:8px;display:flex;flex-direction:column;gap:6px">
      ${list.length?`<div style="display:flex;gap:6px;flex-wrap:wrap">${thumbs}</div>`:""}
      <div class="soc-row" style="gap:6px;flex-wrap:wrap">
        <button type="button" class="btn sm" data-op="asset_add" data-id="${e(id)}">+ 上传图片</button>
        ${list.length?`<button type="button" class="btn sm" data-op="asset_replace" data-id="${e(id)}">替换当前图</button>`:""}
        <input type="file" hidden accept="image/jpeg,image/png,image/webp" multiple data-asset-file="add" data-id="${e(id)}">
        <input type="file" hidden accept="image/jpeg,image/png,image/webp" data-asset-file="replace" data-id="${e(id)}">
      </div>
    </div>`;
  }

  /* Unified Studio card for editable drafts (待精修) */
  function editableCard(j) {
    const id=j.id, s=j.status;
    const hasMp4=(j.assets||[]).some(k=>k.endsWith(".mp4"));
    const curStyle=j.receipt?.video_style||"";
    const curXhsFmt=j.receipt?.xhs_format||"";
    const curXhsStyle=j.receipt?.xhs_visual_style||"";
    const viralInfo=j.receipt?.viral_ref||null;
    const styleLabel=hasMp4
      ?(curStyle?(vstyles[curStyle]||curStyle).split("（")[0]:"")
      :(curXhsStyle?(xhsStyleShort[curXhsStyle]||curXhsStyle):"");
    const fmtLabel=curXhsFmt?(xhsFmtShort[curXhsFmt]||curXhsFmt):"";
    const tags=tagsOf(j.text), body=bodyOf(j.text);
    const showSched=openSchedId===id;
    const defaultSched=localTime(Math.floor(Date.now()/1000)+3600);
    const titleMax=a.platform==="xhs"?20:(a.platform==="douyin"?30:64);
    const platName=platform[a.platform]||"平台";
    return `<article class="soc-card" data-card="${e(id)}">
      <div class="soc-card-hd">
        ${tag(states[s])}${fmtLabel?tag(fmtLabel):""}${styleLabel?tag(styleLabel):""}${(j.assets||[]).length>1?tag(`${j.assets.length} 张图集`):""}${(j.receipt?.research_queries||[]).length?tag("已联网核实"):""}${viralInfo?.ref_title?tag("复刻爆款风格"):""}
        <h3>${e(j.title||kinds[j.kind])}</h3>
        <small class="soc-push">${kinds[j.kind]} · 更新于 ${date(j.updated||j.created_at)}</small>
      </div>
      ${viralInfo?.ref_title?(()=>{
        const covUrl=viralInfo.ref_cover_asset?(path+"/assets/"+encodeURIComponent(viralInfo.ref_cover_asset)):"";
        const isClone=j.receipt?.render_engine==="ai_native_viral_clone"||curXhsStyle==="viral_clone";
        return `<div style="display:flex;gap:10px;align-items:center;font-size:12.5px;color:var(--mute);background:rgba(255,255,255,.025);border:1px solid var(--bd);border-radius:8px;padding:8px 11px">
          ${covUrl?`<div class="soc-carousel-wrap" data-imgs="${e(JSON.stringify([covUrl]))}" style="flex:0 0 46px"><img src="${covUrl}" alt="原爆款封面" data-op="zoom" data-idx="0" style="width:46px;height:62px;object-fit:cover;border-radius:6px;cursor:zoom-in;border:1px solid var(--bd)"></div>`:""}
          <div style="flex:1;min-width:0;line-height:1.5">
            <div class="soc-row" style="gap:6px;flex-wrap:wrap">
              <span>对标爆款：</span><b style="color:var(--fg)">${e(viralInfo.ref_title)}</b>
              ${viralInfo.viral_tier?tag(viralInfo.viral_tier):""}
              ${viralInfo.likes?`<small style="color:var(--acc);font-weight:600">${e(viralInfo.likes)} 赞${viralInfo.collects?` · ${e(viralInfo.collects)} 藏`:""}</small>`:""}
              ${tag(isClone?"AI 看图直出原爆款画风":"无框预设风格排版")}
              ${viralInfo.ref_url?`<a href="${e(viralInfo.ref_url)}" target="_blank" rel="noopener" style="color:var(--acc);font-weight:600;text-decoration:underline;margin-left:auto">打开原爆款帖子对比 ↗</a>`:""}
            </div>
            ${viralInfo.why_viral?`<div style="margin-top:2px;font-size:12px">${e(viralInfo.why_viral)}</div>`:""}
          </div>
        </div>`;
      })():""}
      ${j.note?`<p class="soc-warn">${e(j.note)}</p>`:""}
      <div class="soc-split">
        <div class="soc-media">
          ${mediaEl(j.assets,false)}
          ${assetEditor(j)}
          ${hasMp4?`<details style="margin-top:4px"><summary>换封面风格 / 标题（3 秒免积分）</summary>
            <form data-form="restyle" data-id="${e(id)}" class="soc-editor" style="margin-top:8px">
              <div class="soc-field"><label>风格模板</label><select name="style">${opt(vstyles,curStyle||"auto")}</select></div>
              <div class="soc-field"><label>封面大标题</label><input name="cover_title" value="${e(j.receipt?.cover_title||j.title)}" maxlength="60"></div>
              <div class="soc-field"><label>结尾问句（留空自动）</label><input name="cta_question" value="${e(j.receipt?.cta_question||"")}" maxlength="60"></div>
              <div class="soc-field"><label>结尾按钮</label><input name="cta_label" value="${e(j.receipt?.cta_label||"评论区聊聊")}" maxlength="16"></div>
              <button class="btn sm primary" type="submit">立即 3 秒重压</button>
            </form></details>`:(a.platform==="xhs"?`<details style="margin-top:4px"><summary>换视觉风格 / 封面标题（1 秒免积分）</summary>
            <form data-form="restyle" data-id="${e(id)}" class="soc-editor" style="margin-top:8px">
              <div class="soc-field"><label>视觉风格</label><select name="style">${opt(xhsStyles,curXhsStyle||"auto")}</select></div>
              <div class="soc-field"><label>封面大标题</label><input name="cover_title" value="${e(j.receipt?.xhs_cover_title||j.title)}" maxlength="40"></div>
              <button class="btn sm primary" type="submit">立即 1 秒换风格</button>
            </form></details>`:"")}
        </div>
        <form class="soc-editor" data-form="inline" data-id="${e(id)}">
          <div class="soc-field">
            <label><span>作品标题</span><small>最多 ${titleMax} 字</small></label>
            <input name="title" value="${e(j.title)}" maxlength="${titleMax}" required placeholder="输入吸引点击的标题">
          </div>
          <div class="soc-field">
            <label><span>${a.platform==="xhs"?"笔记正文":"作品简介 / 正文"}</span><small>共 ${body.length} 字 · ${a.platform==="xhs"?"建议 550–920 字（小红书单篇上限 1000 字）":"发布时原样填入"}</small></label>
            <textarea name="text" rows="${a.platform==="xhs"||a.platform==="wechat"?8:5}" required>${e(body)}</textarea>
          </div>
          <div class="soc-field">
            <label><span>${platName} #话题 标签</span><span>${btn("gen_tags","AI 生成话题",id)}</span></label>
            <div class="soc-tags" style="margin-bottom:4px">${tags.length?tags.map(t=>`<span class="soc-tag">${e(t)}</span>`).join(""):`<span class="soc-sub">暂无话题，点右上角 AI 生成或直接在下方输入</span>`}</div>
            <input name="hashtags" value="${e(tags.join(" "))}" maxlength="240" placeholder="空格分隔，例如：#琼港双城 #海南生活 #香港日常">
          </div>
          ${a.platform==="wechat"||a.browser_mode?`<div class="soc-row"><span class="soc-sub">发布方式</span>
            <div class="soc-seg">
              <label><input type="radio" name="kind" value="post" ${j.kind!=="draft"?"checked":""}><span>正式发布</span></label>
              <label><input type="radio" name="kind" value="draft" ${j.kind==="draft"?"checked":""}><span>仅存草稿箱</span></label>
            </div></div>`:""}
          <div class="soc-actions">
            <button type="submit" class="btn sm">保存修改</button>
            <button type="button" data-op="publish_now" data-id="${e(id)}" class="btn sm primary">立即发布</button>
            ${btn("toggle_sched",showSched?"收起定时":"定时排期",id)}
            <span class="soc-push"></span>
            ${btn("copy","复制文案",id)}
            ${btn("cancel","取消",id)}
          </div>
        </form>
      </div>
      ${showSched?`<form class="soc-sched-box" data-form="schedule" data-id="${e(id)}">
        <span class="soc-sub">选择未来发布时间：</span>
        <input type="datetime-local" name="due" value="${defaultSched}" required style="width:auto">
        <button type="submit" class="btn sm primary">确认排期</button>
      </form>`:""}
      ${j.script?`<details><summary>${a.platform==="xhs"?"查看多页图文卡片脚本":"查看分镜口播脚本"}</summary><div class="soc-copy" style="margin-top:6px">${e(j.script)}</div></details>`:""}
    </article>`;
  }

  /* Active / Needs-attention / Scheduled / Published card */
  function statusCard(j) {
    const id=j.id, s=j.status;
    const isLive=["working","reviewing"].includes(s);
    const needsMe=["manual","uncertain","failed"].includes(s);
    const isVerify=needsMe&&(/验证|滑块|短信|登录|暂停/.test((j.note||"")+(j.receipt?.verify_detail||""))||["verify","captcha","login"].includes(j.receipt?.wf_stage));
    const tags=tagsOf(j.text), body=bodyOf(j.text);
    const styleLabel=j.receipt?.video_style?(vstyles[j.receipt.video_style]||j.receipt.video_style).split("（")[0]:"";
    const pubUrl=j.receipt?.url||"";
    const viralInfo=j.receipt?.viral_ref||null;
    const mstr=Object.entries(labels).filter(([k])=>j.metrics?.[k]!=null).map(([k,t])=>`${t} ${j.metrics[k]}`).join(" · ");
    return `<article class="soc-card" data-card="${e(id)}">
      <div class="soc-card-hd">
        ${tag(states[s])}${styleLabel?tag(styleLabel):""}
        <h3>${e(j.title||kinds[j.kind])}</h3>
        <small class="soc-push">${s==="scheduled"?"计划于 "+date(j.due):"更新于 "+date(j.updated||j.created_at)}</small>
      </div>
      ${viralInfo?.ref_title?`<div class="soc-row" style="font-size:12px;color:var(--mute);padding:6px 10px;border:1px solid var(--bd);border-radius:8px"><span>对标爆款：<b>${e(viralInfo.ref_title)}</b>${viralInfo.likes?` (${e(viralInfo.likes)}赞)`:""}</span><span class="soc-push"></span>${viralInfo.ref_url?`<a href="${e(viralInfo.ref_url)}" target="_blank" rel="noopener" style="color:var(--acc);text-decoration:underline">打开原帖 ↗</a>`:""}</div>`:""}
      ${s!=="scheduled"?stepper(j):""}
      ${j.note?`<div class="soc-warn"><b>${isVerify?"需要你在本地 VM 完成验证":"提示"}</b>：${e(j.note)}${j.receipt?.verify_detail?`<div style="margin-top:4px;opacity:.9;font-size:12px">页面提示：${e(j.receipt.verify_detail)}</div>`:""}</div>`:""}
      ${s==="uncertain"&&!j.note&&j.receipt?.evidence?`<div class="soc-warn">${e(j.receipt.evidence)}</div>`:""}
      ${s==="published"||s==="stored"?`<div class="soc-ok">✅ ${e(j.receipt?.evidence||(s==="stored"?"已存入草稿箱":"已核实发布"))}${pubUrl?` · <a href="${e(pubUrl)}" target="_blank" rel="noopener" style="font-weight:600;text-decoration:underline">打开抖音作品 ↗</a>`:""}${mstr?` · ${e(mstr)}`:""}</div>`:""}
      <div class="soc-split">
        <div class="soc-media">${mediaEl(j.assets,false)}</div>
        <div class="soc-editor">
          <div class="soc-copy">${e(body)}</div>
          ${tags.length?`<div class="soc-tags">${tags.map(t=>`<span class="soc-tag">${e(t)}</span>`).join("")}</div>`:""}
          ${j.task_info?`<div class="soc-task-bar"><span>关联 VM 任务：<b>${e(j.task_info.status)}</b>${j.task_info.result?" · "+e(j.task_info.result):""}</span>${j.task_info.thread_id?btn("open_task","查看详情",j.task_info.thread_id):""}</div>`:""}
        </div>
      </div>
      <div class="soc-actions">
        ${isLive?`<span class="soc-sub">正在自动执行固定发布工作流，页面每 2.5 秒自动更新进度…</span>${s==="reviewing"?btn("check","立即回查结果",id):""}`:""}
        ${isVerify?btn("open_vm","打开 VM 桌面去验证","",true)+btn("verify_resume","已完成验证 · 核实并恢复",id,true):""}
        ${needsMe&&!isVerify?btn("publish_now","重新立即发布",id,true):""}
        ${needsMe?btn("reopen","退回待精修",id):""}
        ${needsMe||s==="reviewing"?btn("yes","手动标记已发布",id):""}
        ${s==="scheduled"?btn("publish_now","改为立即发布",id,true)+btn("reopen","退回待精修",id)+btn("cancel","取消排期",id):""}
        ${s==="published"&&j.kind==="post"?btn("metrics","录入/更新数据",id):""}
        <span class="soc-push"></span>
        ${btn("copy","复制文案",id)}
      </div>
      ${Object.keys(j.receipt||{}).length?`<details><summary>高级 · 平台回执明细</summary><div class="soc-copy" style="font-size:12px;margin-top:6px">${e(JSON.stringify(j.receipt,null,2))}</div></details>`:""}
    </article>`;
  }

  function xhsNurtureStrip() {
    if(a?.platform!=="xhs") return "";
    const o=xhsData;
    const s=o?.settings||{enabled:false,caps:{like:30,comment:8,reply:20},actions:{like:true,comment:true,reply:true},window:{start:"09:30",end:"22:30"},schedule:{sessions_min:4,sessions_max:7,float_min:55,float_max:90}};
    const c=o?.counts||{like:0,comment:0,reply:0};
    const b=o?.daily_budget||s.caps||{like:30,comment:8,reply:20};
    const p=o?.pause;
    const act=o?.active_task||null;
    const actLabels={running:"养号运行中",queued:"养号排队中",waiting:"养号等待中",waiting_input:"养号等待处理",waiting_confirm:"养号待确认",takeover:"养号等待接管"};
    const next=(o?.next_runs||[]).slice(0,6).map(t=>new Date(t*1000).toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"})).join("、");
    const pend=(o?.pending||[]).length;
    const chip=p?tag("风控暂停中"):(act?`<span class="soc-live-pill"><span class="soc-live-dot"></span><span>${e(actLabels[act.status]||"养号运行中")}${act.step?` · 第 ${act.step} 步`:""}</span></span>`:(s.enabled?tag("自动养号开启"):tag("手动养号")));
    const fmtQ=(done,target,cap)=>target&&target<cap?`<b>${done||0}/${target}</b> <small>(上限${cap})</small>`:`<b>${done||0}/${cap}</b>`;
    const schedTxt=act
      ?`当前任务 ${e(act.id)}（启动于 ${date(act.started_at)}），页面自动刷新进度`
      :(s.enabled
        ?(next?`今日随机分 ${o?.sessions_today||((o?.sessions_done||0)+(o?.next_runs||[]).length)} 批 · 剩余时段：${next}`:"今日随机养号批次已完成")
        :"定时养号未开启（可点右侧手动跑或去配置开启）");
    return `<section class="soc-card" style="padding:12px 16px;gap:10px">
      <div class="soc-row">
        <strong>互动养号（点赞 / 评论别人 / 浏览）</strong>${chip}
        ${pend?`<button type="button" class="btn sm" data-op="nav" data-id="inbox">待审核评论 ${pend} 条</button>`:""}
        <span class="soc-push"></span>
        ${act?(act.thread_id?btn("open_task","查看实时进度",act.thread_id,true):"")+btn("xhs_stop","停止养号"):btn("xhs_run","立即养号一次","",true)}
        ${btn("open_login_main","打开主站扫码")}
        ${btn("nav","配置养号","account")}
      </div>
      <div class="soc-row" style="font-size:13px;color:var(--mute);gap:14px">
        <span>今日点赞 ${fmtQ(c.like,b.like,s.caps?.like??30)}</span>
        <span>评论别人 ${fmtQ(c.comment,b.comment,s.caps?.comment??8)}</span>
        <span>回复评论 ${fmtQ(c.reply,b.reply,s.caps?.reply??20)}</span>
        <span>${schedTxt}</span>
      </div>
      ${o?.nurture_note?`<div class="soc-warn" style="margin:0">${e(o.nurture_note)}</div>`:""}
    </section>`;
  }

  function xhsViralRadar() {
    if(a?.platform!=="xhs") return "";
    const refs=data?.viral_refs||[];
    return `<section class="soc-card" style="padding:12px 16px;gap:10px">
      <div class="soc-row">
        <strong>爆款雷达 · 按「最多点赞」抓真爆款 &amp; 看图复刻画风</strong>
        ${tag(refs.length?`已沉淀 ${refs.length} 套爆款基因`:"待抓取")}
        <span class="soc-push"></span>
        <form data-form="viral_scan" class="soc-row" style="gap:8px;margin:0">
          <input name="keyword" type="text" placeholder="建议输大词抓千赞爆款，如：香港体检 / 香港银行卡" style="width:270px;padding:6px 10px;font-size:12.5px">
          <button type="submit" class="btn sm primary">按最多点赞抓爆款</button>
        </form>
      </div>
      ${refs.length?`<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(310px,1fr));gap:10px">
        ${refs.slice(0,6).map(r=>{
          const covUrl=r.ref_cover_asset?(path+"/assets/"+encodeURIComponent(r.ref_cover_asset)):"";
          const tier=r.viral_tier||(r.likes>=1000?"千赞爆款":(r.likes>=300?"高赞爆款":(r.likes>=100?"百赞热帖":"低赞参考")));
          const rmodeTxt=viralRenderLabel[r.render_mode]||(covUrl?"AI 看图直出同款画风":(xhsStyleShort[r.visual_style]||r.visual_style));
          return `<div style="border:1px solid var(--bd);border-radius:10px;padding:10px 12px;background:rgba(255,255,255,.02);display:flex;flex-direction:column;gap:8px">
          <div style="display:flex;gap:10px;align-items:flex-start">
            ${covUrl?`<div class="soc-carousel-wrap" data-imgs="${e(JSON.stringify([covUrl]))}" style="flex:0 0 64px"><img src="${covUrl}" alt="原爆款封面" data-op="zoom" data-idx="0" style="width:64px;height:85px;object-fit:cover;border-radius:7px;cursor:zoom-in;border:1px solid var(--bd)"></div>`:""}
            <div style="flex:1;min-width:0;display:flex;flex-direction:column;gap:5px">
              <div class="soc-row" style="gap:5px;flex-wrap:wrap">
                ${tag(tier)}
                ${tag(xhsFmtShort[r.format]||r.format)}
                ${r.likes?`<small style="color:var(--acc);font-weight:600">${e(r.likes)} 赞${r.collects?` · ${e(r.collects)} 藏`:""}</small>`:""}
                ${r.image_count?`<small style="color:var(--mute)">${e(r.image_count)}图</small>`:""}
              </div>
              <div style="font-weight:600;font-size:13px;line-height:1.4">${e(r.ref_title||r.keyword)}</div>
              <div class="soc-row" style="gap:8px;font-size:11.5px;color:var(--mute)">
                <span>制作方式：<b style="color:var(--fg)">${e(rmodeTxt)}</b></span>
                ${r.ref_url?`<a href="${e(r.ref_url)}" target="_blank" rel="noopener" style="color:var(--acc);font-weight:600;text-decoration:underline;margin-left:auto">查看原帖 ↗</a>`:""}
              </div>
            </div>
          </div>
          ${r.vision_cover_analysis?`<div style="font-size:12px;color:var(--mute);line-height:1.45"><b>原封面视觉：</b>${e(r.vision_cover_analysis)}</div>`:""}
          ${r.why_viral?`<div style="font-size:12px;color:var(--mute);line-height:1.45"><b>爆款原因：</b>${e(r.why_viral)}</div>`:""}
          ${r.adaptation_guide?`<div style="font-size:12px;color:var(--fg);opacity:.9;line-height:1.45"><b>同款打法：</b>${e(r.adaptation_guide)}</div>`:""}
          <div class="soc-row" style="margin-top:auto;padding-top:4px">
            ${btn("remix_viral",covUrl&&r.render_mode!=="pure_memo_clone"?"AI 直出同款画风创作":"按同款结构创作",r.id,true)}
            ${r.used_count?`<small style="color:var(--mute)">已复刻 ${r.used_count} 次</small>`:""}
            <span class="soc-push"></span>
            ${btn("del_viral","移除",r.id)}
          </div>
        </div>`;
        }).join("")}
      </div>`:`<div style="font-size:12.5px;color:var(--mute)">点击右侧「按最多点赞抓爆款」，系统会自动在本地 VM 小红书点击「筛选 → 最多点赞」抓真正的高赞大爆款，下载原帖封面并由 Vision 模型看图拆解画风，点击卡片上「查看原帖 ↗」可随时核对，制作时直接喂给生图模型复刻原爆款画风（不套死固定模板）。</div>`}
    </section>`;
  }

  function studioView() {
    const posts=(data.jobs||[]).filter(j=>j.kind!=="reply"&&j.status!=="cancelled");
    const buckets={
      drafts:posts.filter(j=>stageOf(j)==="drafts"),
      active:posts.filter(j=>stageOf(j)==="active"),
      scheduled:posts.filter(j=>stageOf(j)==="scheduled").sort((x,y)=>x.due-y.due),
      done:posts.filter(j=>stageOf(j)==="done"),
    };
    const list=buckets[stage]||[];
    const guard=a.guard_paused?`<div class="soc-guard">
      <div class="soc-guard-txt"><b>${e(platform[a.platform]||"平台")}发布已触发安全保护暂停（${e(a.guard_reason||"需要验证")}）</b>完成本地 VM 桌面上的短信/安全验证后，点击右侧按钮解除暂停并自动核实作品状态。</div>
      <div class="soc-row">${btn("open_vm","打开 VM 桌面", "", true)}${btn("resume_guard","解除风控暂停")}</div>
    </div>`:"";

    return `${guard}${xhsNurtureStrip()}${xhsViralRadar()}${createPanel()}
      <div class="soc-stages">
        <button type="button" class="soc-stage ${stage==="drafts"?"on":""}" data-op="stage" data-id="drafts"><span>① 待精修</span><b>${buckets.drafts.length}</b></button>
        <button type="button" class="soc-stage ${stage==="active"?"on":""} ${buckets.active.length?"alert":""}" data-op="stage" data-id="active"><span>② 发布中 / 需处理</span><b>${buckets.active.length}</b></button>
        <button type="button" class="soc-stage ${stage==="scheduled"?"on":""}" data-op="stage" data-id="scheduled"><span>③ 已排期</span><b>${buckets.scheduled.length}</b></button>
        <button type="button" class="soc-stage ${stage==="done"?"on":""}" data-op="stage" data-id="done"><span>④ 已发布</span><b>${buckets.done.length}</b></button>
      </div>
      <div>${list.length?list.map(j=>stage==="drafts"?editableCard(j):statusCard(j)).join(""):empty(
        stage==="drafts"?"暂无待精修作品，点击右上角「+ 新建作品」开始制作。":
        stage==="active"?"当前没有正在发布或需要人工处理的任务。":
        stage==="scheduled"?"暂无定时排期作品。":"还没有已发布作品。"
      )}</div>`;
  }

  function accountForm(x) {
    const plat=x.platform||"douyin";
    const dyBrowser=plat==="douyin"&&Boolean(x.machine);
    const xhsBrowser=plat==="xhs"&&Boolean(x.machine);
    const browserCtrl=dyBrowser||xhsBrowser;
    const machines=Object.fromEntries([["","使用官方开放平台 API（仅限企业号/已获批应用）"],...(data.machines||[]).map(m=>[m.id,m.name+"（"+(m.provider==="proxmox"?"本地 VM 推荐":m.provider||"远程电脑")+"）"])]);
    return `<form class="grp" data-form="account">${heading(x.id?"账号运营策略":"添加运营账号")}
      <div class="rows">
        ${line("平台",`<select aria-label="平台" name="platform" ${x.id?"disabled":""}>${opt(platform,plat)}</select>`)}
        ${field("name","账号名称",x.name,"text","required")}
        ${field("identity","账号标识",x.identity,"text","required","抖音号（个人号）/ 小红书用户 ID / 微信 AppID")}
        ${line("运营模式",`<select aria-label="运营模式" name="mode">${opt(modes,x.mode||"assist")}</select>`,"辅助模式由你点「立即发布」确认；自主模式可按计划自动发布。")}
        <div id="socMachine" ${plat==="wechat"?"hidden":""}>${line("绑定登录电脑",`<select aria-label="绑定登录电脑" name="machine">${opt(machines,x.machine)}</select>`,"个人抖音号 / 小红书号建议绑定本地 VM 的 Chrome，登录创作者中心即可通过固定工作流自动发布。")}</div>
        ${line("账号权限",choices(tick("publish","允许发布",x.publish)+tick("read_comments","同步评论",x.read_comments)+tick("reply","允许回复",x.reply)+tick("paused","暂停账号",x.paused)))}
        ${line("内容生成",choices(tick("generate","按计划生成日稿",x.generate)+tick("render","付费生成封面或视频",x.render)))}
        ${field("tz","时区",x.tz||"Asia/Shanghai","text","required")}
        ${field("slot","每日创作时间",x.slot||"18:00","time","required")}
        ${line("发布日",choices(["周一","周二","周三","周四","周五","周六","周日"].map((d,i)=>tick("weekdays",d,(x.weekdays||[0,2,4]).includes(i),i)).join("")))}
        ${field("target","每周发布目标",x.target||3,"number","min=1 max=21")}
        ${field("post_cap","每日发布上限",x.post_cap||1,"number","min=1 max=5")}
        ${field("reply_cap","每日回复上限",x.reply_cap||10,"number","min=1 max=30")}
        ${area("persona","内容定位与口吻",x.persona)}
        ${area("goal","长期目标与创作原则",x.goal)}
        ${area("topics","候选选题",x.topics,4,"每行一个")}
        ${area("knowledge","可信资料和知识库",x.knowledge,5,"免审问答每行写「问题 => 答案」。敏感问题保留人工审核。")}
        <div id="socDouyinVideo" ${plat!=="douyin"?"hidden":""}>
          ${line("抖音视频时长",`<select aria-label="抖音视频时长" name="video_seconds">${opt({"10":"10 秒（单段，28–34字口播）","15":"15 秒（单段，44–50字口播）","30":"30 秒（3段×10秒自动拼接·推荐）","45":"45 秒（3段×15秒自动拼接）"},String(x.video_seconds||30))}</select>`,"自动裁掉段间空白，每段走语音质检拦截女声插入与重复口播。")}
          ${line("出镜人声性别",`<select aria-label="出镜人声性别" name="voice_profile">${opt({"male":"成熟温和男声（严禁插女声/旁白）","female":"温柔清晰女声（严禁插男声/旁白）"},x.voice_profile||"male")}</select>`)}
          ${line("默认封面与字幕风格",`<select aria-label="默认封面与字幕风格" name="video_style">${opt(vstyles,x.video_style||"auto")}</select>`)}
          ${attach(x.persona_photos||[],"真人出镜照片","persona_files","keep_persona","image/*","最多 3 张清晰真人正面/半身照，严格锁定五官不变。")}
        </div>
        ${attach(x.assets,"默认素材")}
        <div class="savebar"><span class="note">修改策略后生效，已提交任务不受影响。</span>
          ${fresh&&a?btn("nav","放弃添加","studio"):""}${submit(x.id?"保存策略":"添加账号")}</div>
      </div></form>
      ${browserCtrl?`<section class="grp">
        <div class="grp-h"><h2>${platform[plat]} · 本地 VM Chrome 状态${plat==="xhs"?"（创作者中心 + 主站）":""}</h2>${tag(x.guard_paused?"风控暂停中":"已绑定本地 VM")}</div>
        <div class="grp-d">${plat==="xhs"
          ?"全部固定使用本地 VM 端口 9222 的 Google Chrome：创作者中心（<code>creator.xiaohongshu.com</code>）用于发布图文，主站（<code>www.xiaohongshu.com</code>）用于点赞与评论养号。各扫码一次即可持久记住。"
          :"使用本地 VM 端口 9222 的 Google Chrome（<code>creator.douyin.com</code>）执行固定发布与静默评论同步，无需企业开放平台。"
        }${x.guard_paused?" 当前暂停原因：「"+e(x.guard_reason||"安全验证")+"」。":""}</div>
        <div class="rows"><div class="soc-row" style="padding:12px 16px">
          ${btn("probe","检测 Chrome 登录态","",true)}
          ${btn("open_login",plat==="xhs"?"打开创作者中心扫码（发布用）":"在 VM 打开"+platform[plat]+"创作者中心扫码")}
          ${plat==="xhs"?btn("open_login_main","打开小红书主站扫码（养号用）"):""}
          ${btn("open_vm","打开 VM 桌面")}
          ${x.guard_paused?btn("resume_guard","解除风控暂停"):""}
        </div></div></section>`:""}
      ${plat==="xhs"&&x.id?(()=>{
        const ns=xhsData?.settings||{enabled:false,keywords:[],tone:"真诚、口语化、简短，像普通用户聊天",caps:{like:30,comment:8,reply:20},actions:{like:true,comment:true,reply:true},window:{start:"09:30",end:"22:30"},schedule:{sessions_min:4,sessions_max:7,float_min:55,float_max:90},auto_reply:false};
        const sc=ns.schedule||{sessions_min:4,sessions_max:7,float_min:55,float_max:90};
        return `<form class="grp" data-form="xhs_nurture">
          <div class="grp-h"><h2>互动养号设置（点赞 / 评论别人 / 浏览）</h2>${tag(ns.enabled?"已开启":"手动模式")}</div>
          <div class="grp-d">自动复用上方小红书账号的人设、本地 VM 电脑和风控暂停状态；发布笔记统一走上方工作台，这里只管日常互动养号。</div>
          <div class="rows">
            ${line("自动定时养号",tick("enabled","在活跃时段内随机分批安排养号会话",ns.enabled),"关闭时仅手动点「立即养号一次」才运行")}
            ${field("keywords","兴趣关键词（可选）",(ns.keywords||[]).join("，"),"text","","逗号分隔，留空自动沿用上方候选选题")}
            ${field("tone","互动评论语气",ns.tone||"真诚、口语化、简短，像普通用户聊天")}
            ${line("允许互动动作",choices(tick("act_like","点赞",ns.actions?.like!==false)+tick("act_comment","评论别人（需审核）",ns.actions?.comment!==false)+tick("act_reply","回复评论",ns.actions?.reply!==false)+tick("auto_reply","回复评论免审核",!!ns.auto_reply)))}
            ${field("cap_like","每日点赞上限",ns.caps?.like??30,"number","min=0 max=100","实际每天按下方浮动比例随机执行，不打满上限")}
            ${field("cap_comment","每日评论别人上限",ns.caps?.comment??8,"number","min=0 max=30")}
            ${field("cap_reply","每日回复评论上限",ns.caps?.reply??20,"number","min=0 max=60")}
            ${line("活跃时段",`<div class="soc-row"><input aria-label="开始时间" name="w_start" type="time" value="${e(ns.window?.start||"09:30")}" style="width:auto"> <span>至</span> <input aria-label="结束时间" name="w_end" type="time" value="${e(ns.window?.end||"22:30")}" style="width:auto"></div>`,"每天在该时段内打散成多个随机时间点，每次间隔 ≥45 分钟，绝不一次跑完当天额度")}
            ${line("每日分批次数",`<div class="soc-row"><input aria-label="最少次数" name="s_min" type="number" min="1" max="10" value="${e(sc.sessions_min??4)}" style="width:78px"> <span>至</span> <input aria-label="最多次数" name="s_max" type="number" min="1" max="12" value="${e(sc.sessions_max??7)}" style="width:78px"> <span>次 / 天</span></div>`,"每天随机抽取执行次数与随机分钟，每批只做少量互动（3–7 赞、0–2 评）即收尾")}
            ${line("每日目标浮动",`<div class="soc-row"><input aria-label="最低浮动" name="f_min" type="number" min="20" max="100" value="${e(sc.float_min??55)}" style="width:78px"> <span>% 至</span> <input aria-label="最高浮动" name="f_max" type="number" min="20" max="100" value="${e(sc.float_max??90)}" style="width:78px"> <span>%</span></div>`,"每天在上限基础上随机浮动目标（默认 55%–90%），避免每天机械打满上限被判 AI 自动运营")}
            <div class="savebar"><span class="note">保存立即重排今日随机批次与浮动目标，只操作本地 VM 9222 Chrome。</span>${btn("xhs_run","立即养号一次")}${submit("保存养号设置")}</div>
          </div></form>`;
      })():""}
      ${x.id&&x.platform!=="xhs"&&!dyBrowser?`<form class="grp" data-form="bind">
        <div class="grp-h"><h2>${x.platform==="wechat"?"微信公众号接口凭据":"开放平台连接"}</h2>${tag(x.bound?"已绑定应用":"未连接")}</div>
        <div class="rows">${field("client",x.platform==="wechat"?"AppID":"Client Key",x.platform==="wechat"?x.identity:"","text","required")}
        ${field("secret",x.platform==="wechat"?"AppSecret":"应用密钥","","password","autocomplete=new-password required")}
        <div class="savebar">${x.platform==="douyin"&&x.bound?btn("oauth","授权发布视频"):""}${submit("保存凭据")}</div></div>
      </form>`:""}`;
  }

  function inboxView() {
    const hint={xhs:"笔记链接（去掉 ? 后的参数）",douyin:a.browser_mode?"填 all 同步全部评论，或填作品链接 / item_id":"item_id",wechat:"msg_data_id"}[a.platform];
    const xhsNurtureInbox=a.platform==="xhs"?(()=>{
      const pend=xhsData?.pending||[];
      const appr=xhsData?.approved||[];
      return `<section class="grp"><div class="grp-h"><h2>互动养号 · 待审核评论草稿</h2>${pend.length?tag(pend.length+" 条待审"):""}</div>
        <div class="grp-d">${appr.length?`已批准 ${appr.length} 条，将在下次养号会话发出。`:"养号浏览时起草的评论与回复会先到这里等你审核通过再发出。"}</div>
        <div class="rows">${pend.map(d=>`<form class="soc-item" data-form="xhs_draft" data-id="${e(d.id)}">
          <div class="soc-row">${tag(d.kind==="reply"?"回复评论":"评论别人")}${d.target_url?`<a href="${e(d.target_url)}" target="_blank" rel="noopener">${e(d.target_title||d.target_url)}</a>`:`<strong>${e(d.target_title||"小红书笔记")}</strong>`}</div>
          ${d.target_excerpt?`<div class="soc-sub">${e(d.target_excerpt)}</div>`:""}
          ${area("text","评论内容",d.text||"",2)}
          <div class="soc-row">${submit("通过并立即发出")}${btn("xhs_skip","跳过",d.id)}</div></form>`).join("")||empty("暂无待审核的养号评论草稿")}</div></section>`;
    })():"";
    return `${xhsNurtureInbox}<form data-form="watch" class="grp">${heading("跟踪作品评论")}
      <div class="rows">${field("post",hint,"","text","required")}
      ${a.platform==="wechat"?field("index","文章序号，从 0 开始",0,"number","min=0"):""}
      <div class="savebar">${submit("添加跟踪")}</div></div></form>
      <section class="grp">${heading("已跟踪作品")}<div class="rows">${data.watches.map(w=>`<div class="soc-row soc-item">
        <span>${e(w.post)}</span><small>${e(w.note||"等待同步")}</small><span class="soc-push"></span>
        ${btn("sync","同步",w.id)}${btn("remove","移除",w.id)}</div>`).join("")||empty("还没有跟踪任何作品")}</div></section>
      <section class="grp">${heading("待处理评论")}<div class="rows">${data.comments.filter(c=>c.status==="open").map(c=>`<form class="soc-item" data-form="reply" data-id="${e(c.id)}">
        <div class="soc-row">${tag(c.category)}<strong>${e(c.author||"读者")}</strong><small class="soc-push">${e(c.post)}</small></div>
        <div class="soc-copy">${e(c.text)}</div>${area("text","回复草稿",c.suggestion,2)}
        <div class="soc-row">${btn("suggest","生成建议",c.id)}${submit("送审回复")}${btn("dismiss","忽略",c.id)}</div></form>`).join("")||empty("没有待处理评论")}</div></section>`;
  }

  function reportView() {
    const r=data.report||{};
    const rv=r.weekly_review||null;
    const posts=(data.jobs||[]).filter(j=>j.status==="published"&&j.kind==="post");
    const isXhs=a?.platform==="xhs";
    const listHtml=(arr,emptyTxt)=>(arr&&arr.length)?`<ul style="margin:6px 0 0;padding-left:18px;display:flex;flex-direction:column;gap:6px;font-size:13.5px;line-height:1.55">${arr.map(x=>`<li>${e(x)}</li>`).join("")}</ul>`:`<div class="soc-sub">${emptyTxt}</div>`;
    return `<section class="grp">
      <div class="grp-h">
        <h2>周复盘与下周方向调整</h2>
        <div class="soc-row">
          ${btn("sync_metrics","同步最新数据")}
          ${btn("run_review","立即深度复盘并调整方向","",true)}
        </div>
      </div>
      <div class="grp-d">${e(rv?.headline||r.summary||"")} · 系统每 4 小时后台静默同步双平台数据，每周日 21:00 自动结合本周数据与全网热点完成周复盘并调整下周制作与养号方向（随时可点右上角手动触发）。</div>
      <div class="rows" style="padding:12px 16px"><div class="ops-meter">
        ${metric("近 7 天已发",r.week||0,r.target||3)}
        ${metric("浏览",r.metrics?.views||0)}
        ${metric("点赞",r.metrics?.likes||0)}
        ${metric("收藏",r.metrics?.favorites||0)}
        ${metric("评论",r.metrics?.comments||0)}
      </div></div></section>
      <section class="grp">
        <div class="grp-h"><h2>当前生效的下周执行方向</h2>${r.strategy_brief||r.xhs_nurture_focus?tag("已自动生效"):tag("待首次复盘")}</div>
        <div class="rows">
          <div class="soc-item" style="display:flex;flex-direction:column;gap:6px">
            <strong>内容制作指导（下次 AI 创作自动执行）</strong>
            <div class="soc-copy" style="white-space:pre-wrap;font-size:13px">${e(r.strategy_brief||"尚未生成下周制作指令，点击上方「立即深度复盘并调整方向」即可结合本周数据与实时热点自动生成。")}</div>
          </div>
          ${isXhs?`<div class="soc-item" style="display:flex;flex-direction:column;gap:6px">
            <strong>小红书养号热点方向（下轮养号自动执行）</strong>
            <div class="soc-copy" style="white-space:pre-wrap;font-size:13px">${e(r.xhs_nurture_focus||"尚未生成热点养号方向，复盘后将自动聚焦最热垂类话题。")}</div>
            ${(r.xhs_keywords||[]).length?`<div class="soc-row" style="flex-wrap:wrap;gap:6px;margin-top:4px">${r.xhs_keywords.map(k=>tag(k)).join("")}</div>`:""}
          </div>`:""}
        </div>
      </section>
      ${rv?`<section class="grp">
        <div class="grp-h">
          <h2>AI 深度周复盘详情${rv.generated_at?` · ${date(rv.generated_at)}`:""}</h2>
          <div class="soc-row">${rv.applied_at?tag("已同步至选题/创作/养号"):""}${btn("apply_review","重新应用到下周方向")}</div>
        </div>
        <div class="rows">
          <div class="soc-item"><strong>1. 本周数据归因与诊断</strong>${listHtml(rv.diagnosis,"暂无归因")}</div>
          <div class="soc-item"><strong>2. 当前全网垂类热点与流量趋势</strong>${listHtml(rv.hot_trends,"暂无热点")}</div>
          <div class="soc-item"><strong>3. 下周制作方向调整指令</strong>${listHtml(rv.creation_adjustments,"暂无制作调整")}</div>
          ${isXhs?`<div class="soc-item"><strong>4. 下周养号互动与抓流量策略</strong><div class="soc-sub" style="margin-top:6px;color:var(--fg)">${e(rv.nurture_focus||"")}</div>${(rv.nurture_keywords||[]).length?`<div class="soc-row" style="flex-wrap:wrap;gap:6px;margin-top:8px">${rv.nurture_keywords.map(k=>tag("#"+k)).join("")}</div>`:""}</div>`:""}
          <div class="soc-item"><strong>${isXhs?"5":"4"}. 下周高潜力选题建议（已自动加入候选选题首位）</strong>
            <div style="display:flex;flex-direction:column;gap:8px;margin-top:8px">${(rv.next_week_topics||[]).map(t=>`<div class="soc-row">
              <span>${e(t)}</span><span class="soc-push"></span>${btn("use_topic","以此选题创作",t,true)}
            </div>`).join("")||`<div class="soc-sub">暂无新选题</div>`}</div>
          </div>
        </div>
      </section>`:""}
      <section class="grp">${heading("候选选题排序")}<div class="rows">${(r.ranking||[]).map(x=>`<div class="soc-row soc-item">
        <strong>${e(x.topic)}</strong><small>评分 ${x.score} · 互动 ${x.interactions}</small><span class="soc-push"></span>
        ${btn("use_topic","以此选题创作",x.topic,true)}</div>`).join("")||empty("请先在账号设置中填写候选选题")}</div></section>
      <section class="grp">${heading("已发布作品数据")}<div class="rows">${posts.slice(0,12).map(j=>`<div class="soc-row soc-item">
        <strong>${e(j.title)}</strong><small>${Object.entries(labels).filter(([k])=>j.metrics?.[k]!=null).map(([k,t])=>`${t} ${j.metrics[k]}`).join(" · ")||"等待同步（点右上角「同步最新数据」）"}</small>
        <span class="soc-push"></span>${btn("metrics","手动补录",j.id)}</div>`).join("")||empty("暂无已发布作品")}</div></section>
      <section class="grp">${heading("近期操作流水")}<div class="rows">${(data.events||[]).slice(0,20).map(x=>`<div class="soc-row soc-item">
        <small>${date(x.created_at)}</small>${tag(states[x.action]||x.action)}<span>${e(x.note)}</span></div>`).join("")||empty("暂无记录")}</div></section>`;
  }

  function schedulePolling() {
    clearInterval(pollTimer);
    pollTimer=null;
    if(!data||!root?.isConnected) return;
    const hasLive=(data.jobs||[]).some(j=>["working","reviewing"].includes(j.status));
    const hasXhsLive=a?.platform==="xhs"&&Boolean(xhsData?.active_task);
    if(!hasLive&&!hasXhsLive) return;
    pollTimer=setInterval(async()=>{
      if(typeof S!=="undefined"&&S.view!=="social"){clearInterval(pollTimer);pollTimer=null;return;}
      if(busy) return;
      const ae=document.activeElement;
      if(ae&&root.contains(ae)&&["INPUT","TEXTAREA","SELECT"].includes(ae.tagName)) return;
      try{
        const prevLive=(data.jobs||[]).filter(j=>["working","reviewing"].includes(j.status)).map(j=>j.id);
        data=await req("GET",a?.id?"?account="+encodeURIComponent(a.id):"");
        a=data.accounts.find(x=>x.id===data.account);
        if(curPlat==="xhs"||a?.platform==="xhs"){
          try{ xhsData=await api("GET","/api/xhs"); }catch(_){}
        }
        updateSidebarBadge();
        render(true);
        const nowLive=(data.jobs||[]).some(j=>["working","reviewing"].includes(j.status));
        const nowXhsLive=a?.platform==="xhs"&&Boolean(xhsData?.active_task);
        if(!nowLive&&!nowXhsLive){
          clearInterval(pollTimer);pollTimer=null;
          const finished=prevLive.map(id=>job(id)).filter(Boolean);
          const doneOne=finished.find(j=>j.status==="published"||j.status==="stored");
          const warnOne=finished.find(j=>j.status==="manual"||j.status==="uncertain");
          if(doneOne) notice("发布成功："+doneOne.title, 12000);
          else if(warnOne) notice("需要你处理："+(warnOne.note||"请检查验证弹窗"), 15000);
        }
      }catch(_){}
    }, 3000);
  }

  function platformBar() {
    const all=data?.accounts||[];
    return `<div class="soc-plats">${platOrder.map(p=>{
      const cnt=all.filter(x=>x.platform===p).length;
      const badge=cnt?cnt+" 个账号":(p==="xhs"?"互动可用":"未配置");
      return `<button type="button" class="soc-plat ${curPlat===p?"on":""}" data-op="plat" data-id="${p}"><span>${platform[p]}</span><small>${badge}</small></button>`;
    }).join("")}</div>`;
  }

  function render(preserveScroll=false) {
    if(!root||!data) return;
    const scroller=document.getElementById("v-social");
    const savedY=preserveScroll&&scroller?scroller.scrollTop:0;
    const statusText=q("[role=status]")?.textContent||"";
    const platAccounts=(data.accounts||[]).filter(x=>x.platform===curPlat);
    const curAcc=a&&a.platform===curPlat?a:(platAccounts[0]||null);
    const tabsMap=curPlat==="xhs"?{studio:"工作台",inbox:"评论与互动",report:"复盘",account:"账号策略"}:{studio:"工作台",inbox:"评论",report:"复盘",account:"账号策略"};
    if(tab==="xhs_auto") tab="studio";

    let body="";
    if(fresh||!curAcc){
      const emptyBanner=!curAcc?`<div class="soc-card"><div class="soc-row"><h3>尚未添加${platform[curPlat]}账号</h3></div>
        <p class="soc-sub">${platDesc[curPlat]}</p></div>`:"";
      body=emptyBanner+accountForm({
        platform:curPlat, mode:"assist", tz:"Asia/Shanghai", slot:"18:00", weekdays:[0,2,4],
        target:3, post_cap:1, reply_cap:10, video_seconds:30, voice_profile:"male", video_style:"auto",
        publish:true, read_comments:true, reply:true, generate:false, render:curPlat==="douyin"||curPlat==="xhs"
      });
    } else {
      body=({studio:studioView,inbox:inboxView,report:reportView,account:()=>accountForm(curAcc)}[tab]||studioView)();
    }

    const headBar=curAcc&&!fresh?`<div class="soc-head">
        ${platAccounts.length>1?`<select id="socialAccount" aria-label="切换账号">${opt(Object.fromEntries(platAccounts.map(x=>[x.id,x.name])),curAcc.id)}</select>`:`<strong>${e(curAcc.name)}</strong>`}
        <div class="soc-nav">${Object.entries(tabsMap).map(([k,t])=>`<button type="button" class="${tab===k?"on":""}" data-op="nav" data-id="${k}">${t}</button>`).join("")}</div>
        <span class="soc-push"></span>
        <div class="soc-row">
          ${tab==="studio"?btn("toggle_create",showCreate?"收起新建":"+ 新建作品","",true):""}
          ${btn("add","+ 添加"+platform[curPlat]+"账号")}
          ${btn("refresh","刷新")}
        </div>
      </div>`:"";

    root.innerHTML=`${platformBar()}${headBar}<div role="status">${e(statusText)}</div>${body}`;
    root.querySelectorAll(".soc-carousel").forEach(car=>{
      car.addEventListener("scroll",()=>{
        const wrap=car.closest(".soc-carousel-wrap");
        const ind=wrap?.querySelector("[data-slide-ind]");
        const urls=wrap?JSON.parse(wrap.dataset.imgs||"[]"):[];
        if(ind&&car.clientWidth&&urls.length){
          const idx=Math.max(0,Math.min(urls.length-1,Math.round(car.scrollLeft/car.clientWidth)));
          ind.textContent=`${idx+1} / ${urls.length}`;
        }
      },{passive:true});
    });
    if(preserveScroll&&scroller) scroller.scrollTop=savedY;
  }

  async function reload(id=a?.id, preserveScroll=false) {
    data=await req("GET",id?"?account="+encodeURIComponent(id):"");
    a=data.accounts.find(x=>x.id===data.account)||null;
    if(a&&!fresh&&id) curPlat=a.platform;
    else if(a&&!curPlat) curPlat=a.platform;
    if(curPlat==="xhs"||a?.platform==="xhs"){
      try{ xhsData=await api("GET","/api/xhs"); }catch(_){}
    }
    updateSidebarBadge();
    render(preserveScroll);
    schedulePolling();
  }

  async function saveInlineForm(cardEl) {
    const form=cardEl?.querySelector('form[data-form="inline"]');
    if(!form) return null;
    const f=new FormData(form), v=Object.fromEntries(f);
    const merged=mergeTags(v.text||"", v.hashtags||"");
    return await req("PUT","/jobs/"+form.dataset.id+"/inline",{
      title:(v.title||"").trim(), text:merged, kind:v.kind||""
    });
  }

  async function send(form) {
    const f=new FormData(form), v=Object.fromEntries(f);
    let msg="已保存";
    switch(form.dataset.form){
      case "account":{
        const x=(fresh||!a||a.platform!==curPlat)?null:a;
        const assets=await upload(f,x?.assets);
        const persona_photos=await upload(f,x?.persona_photos||[],"persona_files","keep_persona",3);
        delete v.keep;delete v.files;delete v.keep_persona;delete v.persona_files;
        for(const k of ["paused","publish","reply","read_comments","generate","render"]) v[k]=f.has(k);
        for(const k of ["target","post_cap","reply_cap","video_seconds"])v[k]=Number(v[k]||0);
        if(![10,15,30,45].includes(v.video_seconds))v.video_seconds=30;
        const saved=await req(x?"PUT":"POST","/accounts"+(x?"/"+x.id+"?version="+x.version:""),
          {...v,platform:x?.platform||v.platform||curPlat,weekdays:f.getAll("weekdays").map(Number),assets,persona_photos});
        curPlat=saved.platform||curPlat;fresh=false;tab="studio";
        await reload(saved.id);notice("已保存账号配置");return;
      }
      case "bind":{
        await req("POST","/accounts/"+a.id+"/bind",v);
        msg="已保存平台应用凭据";break;
      }
      case "generate":{
        const targets=f.getAll("targets");if(!targets.length)throw Error("请选择目标账号");
        const targetPlats=targets.map(tid=>data.accounts.find(x=>x.id===tid)?.platform).filter(Boolean);
        const hasVideo=targetPlats.includes("douyin")||(v.xhs_format==="short_video");
        const onlyXhs=targetPlats.length>0&&targetPlats.every(p=>p==="xhs")&&v.xhs_format!=="short_video";
        const prog=form.querySelector("#socGenProgress");
        if(prog){
          const labels=onlyXhs
            ?(v.xhs_format==="text_card"
              ?["1. 联网查实操攻略","2. 写高冲击金句大字报","3. 渲染纯排版视觉卡","4. 保存待精修作品"]
              :v.xhs_format==="photo_story"
              ?["1. 联网查实操攻略","2. 写纪实图文+分镜","3. 并发生成多张实景图","4. 胶片/杂志画框合成"]
              :["1. 联网查实操攻略","2. 按选定形式写稿+质检","3. 生成实景素材 / 排版","4. 保存待精修作品"])
            :hasVideo
            ?["1. 联网调研与写脚本","2. 生成多段视频","3. 语音质检/剪重复","4. 压制封面与字幕"]
            :["1. 联网调研实操资料","2. 撰写长文+逻辑质检","3. 生成封面配图","4. 保存待精修稿"];
          prog.querySelectorAll("[data-gs]").forEach((el,i)=>{if(labels[i]) el.textContent=labels[i];});
          prog.hidden=false;
        }
        const btnEl=form.querySelector("button[type=submit]");
        const oldLabel=btnEl?btnEl.textContent:"";
        let sec=0;
        const setStep=n=>{
          form.querySelectorAll("[data-gs]").forEach(el=>{
            const g=Number(el.dataset.gs);
            el.classList.toggle("done",g<n);
            el.classList.toggle("on",g===n);
          });
        };
        setStep(1);
        const iv=setInterval(()=>{
          sec+=1;
          const st=onlyXhs?(sec<8?1:(sec<24?2:(sec<38?3:4))):(sec<10?1:(sec<75?2:(sec<105?3:4)));
          setStep(st);
          if(btnEl) btnEl.textContent=`制作中 (${sec}s)…`;
          const desc=onlyXhs?"含互联网实操检索 + 爆款风格写稿与质检 + 多形式视觉渲染":(hasVideo?"含联网调研 + 多段视频生成 + 语音质检 + 封面压制":"含联网调研 + 深度长文与逻辑质检");
          notice(`正在制作待精修作品（已用 ${sec} 秒，${desc}）…`,0);
        },1000);
        let r;
        try{
          r=await req("POST","/generate",{
            accounts:targets,topic:v.topic||"",source:v.source||"",due:0,
            style:v.style||"",cover_title:v.cover_title||"",cta_label:v.cta_label||"评论区聊聊",
            xhs_format:v.xhs_format||"auto",xhs_style:v.xhs_style||"auto",viral_id:v.viral_id||""
          });
        }finally{clearInterval(iv);if(btnEl)btnEl.textContent=oldLabel;}
        const fail=r.results.filter(x=>x.error).map(x=>x.account+" · "+x.error);
        if(fail.length===r.results.length)throw Error(fail.join("，"));
        showCreate=false;selViralId="";selXhsFmt="auto";selXhsStyle="auto";tab="studio";stage="drafts";
        await reload(targets[r.results.findIndex(x=>x.id)]);
        notice("✅ 已生成待精修作品，现在可以在下方直接改标题/话题/1 秒换视觉风格或一键发布！",12000);return;
      }
      case "viral_scan":{
        notice("正在抓取同赛道高赞热帖并 AI 拆解爆款形式、标题钩子与风格经验（约 15–35 秒）…",0);
        const r=await req("POST","/accounts/"+a.id+"/viral-scan",{keyword:(v.keyword||"").trim(),limit:3});
        await reload(a.id,true);
        notice(`🔥 ${r.source_note||"已完成爆款拆解"}，新增 ${(r.added||[]).length} 套可复刻爆款风格！`,14000);return;
      }
      case "write":{
        const text=mergeTags(v.text||"", v.hashtags||"");
        const content={title:v.title||"",text,script:"",assets:await upload(f,[]),source:"",topic:"",due:0};
        await req("POST","/jobs",{account:a.id,kind:v.kind||"post",content});
        showCreate=false;tab="studio";stage="drafts";
        await reload();notice("已保存到「待精修」");return;
      }
      case "inline":{
        const merged=mergeTags(v.text||"", v.hashtags||"");
        await req("PUT","/jobs/"+form.dataset.id+"/inline",{title:(v.title||"").trim(),text:merged,kind:v.kind||""});
        msg="已保存修改（含标题、正文与 #话题）";break;
      }
      case "restyle":{
        const isXhsImg=a?.platform==="xhs"&&!(job(form.dataset.id)?.assets||[]).some(k=>k.endsWith(".mp4"));
        notice(isXhsImg?"正在 1 秒免积分重排视觉风格与封面…":"正在 3 秒免积分重压封面与字幕…",0);
        await req("POST","/jobs/"+form.dataset.id+"/restyle",{
          style:v.style||"auto",cover_title:v.cover_title||"",cta_question:v.cta_question||"",cta_label:v.cta_label||"评论区聊聊"
        });
        msg=isXhsImg?"已切换新的视觉风格与封面，可直接预览":"已换好新封面风格与标题，可直接预览视频";break;
      }
      case "schedule":{
        const due=v.due?Date.parse(v.due)/1000:0;
        const cardEl=form.closest("[data-card]");
        if(cardEl) await saveInlineForm(cardEl);
        await req("POST","/jobs/"+form.dataset.id+"/schedule",{due});
        openSchedId="";stage="scheduled";
        msg="已加入「已排期」，到点将自动通过固定工作流发布";break;
      }
      case "watch":{
        await req("POST","/watches",{account:a.id,post:v.post,index:Number(v.index||0)});
        msg="已添加作品评论跟踪";break;
      }
      case "xhs_nurture":{
        await api("PUT","/api/xhs/settings",{
          enabled:f.has("enabled"),
          machine_id:a?.machine||null,
          keywords:(v.keywords||"").trim(),
          tone:(v.tone||"").trim(),
          auto_reply:f.has("auto_reply"),
          window:{start:v.w_start||"09:30",end:v.w_end||"22:30"},
          schedule:{sessions_min:Number(v.s_min||4),sessions_max:Number(v.s_max||7),float_min:Number(v.f_min||55),float_max:Number(v.f_max||90)},
          caps:{like:Number(v.cap_like||0),comment:Number(v.cap_comment||0),reply:Number(v.cap_reply||0),post:0},
          actions:{like:f.has("act_like"),comment:f.has("act_comment"),reply:f.has("act_reply"),post:false}
        });
        msg="已保存小红书互动养号设置并重排今日随机批次";break;
      }
      case "xhs_draft":{
        await api("POST","/api/xhs/drafts/"+form.dataset.id,{action:"approve",text:(v.text||"").trim()});
        msg="已通过该条评论，正在通过本地 VM Chrome 立即发出";break;
      }
      case "reply":await req("POST","/comments/"+form.dataset.id+"/reply",{text:v.text});msg="已加入待审核回复";break;
    }
    await reload(a?.id,true);notice(msg);
  }

  async function click(b) {
    const {op,id}=b.dataset, j=job(id);
    switch(op){
      case "refresh":return reload(a?.id,true);
      case "plat":{
        curPlat=id; fresh=false; showCreate=false; openSchedId="";
        const match=(data?.accounts||[]).find(x=>x.platform===curPlat);
        if(match){ tab="studio"; return reload(match.id); }
        tab="account";
        return render();
      }
      case "nav":fresh=false;tab=id;showCreate=false;return render();
      case "stage":stage=id;openSchedId="";return render();
      case "zoom":{
        const wrap=b.closest(".soc-carousel-wrap");
        const urls=wrap?JSON.parse(wrap.dataset.imgs||"[]"):[];
        openLightbox(urls, Number(b.dataset.idx||0));
        return;
      }
      case "zoom_cur":{
        const wrap=b.closest(".soc-carousel-wrap");
        const urls=wrap?JSON.parse(wrap.dataset.imgs||"[]"):[];
        const car=wrap?.querySelector(".soc-carousel");
        const idx=car&&car.clientWidth?Math.round(car.scrollLeft/car.clientWidth):0;
        openLightbox(urls, idx);
        return;
      }
      case "slide_prev":
      case "slide_next":{
        const wrap=b.closest(".soc-carousel-wrap");
        const car=wrap?.querySelector(".soc-carousel");
        const urls=wrap?JSON.parse(wrap.dataset.imgs||"[]"):[];
        if(!car||!urls.length) return;
        const cur=car.clientWidth?Math.round(car.scrollLeft/car.clientWidth):0;
        const nxt=op==="slide_prev"?Math.max(0,cur-1):Math.min(urls.length-1,cur+1);
        car.scrollTo({left:nxt*car.clientWidth,behavior:"smooth"});
        const ind=wrap.querySelector("[data-slide-ind]");
        if(ind) ind.textContent=`${nxt+1} / ${urls.length}`;
        return;
      }
      case "asset_jump":{
        const cardEl=b.closest("[data-card]");
        const wrap=cardEl?.querySelector(".soc-media .soc-carousel-wrap");
        const car=wrap?.querySelector(".soc-carousel");
        const idx=Number(b.dataset.idx||0);
        if(car&&car.clientWidth){
          car.scrollTo({left:idx*car.clientWidth,behavior:"smooth"});
          const ind=wrap.querySelector("[data-slide-ind]");
          const urls=JSON.parse(wrap.dataset.imgs||"[]");
          if(ind&&urls.length) ind.textContent=`${idx+1} / ${urls.length}`;
        }
        return;
      }
      case "asset_del":{
        const idx=Number(b.dataset.idx||0);
        const list=[...(j?.assets||[])];
        if(list.length<=1) throw Error("至少需保留 1 张图片");
        if(!confirm(`确认删除第 ${idx+1} 张图片？`)) return;
        list.splice(idx,1);
        notice("正在更新图片列表…",0);
        await req("PUT","/jobs/"+id+"/assets",{assets:list});
        await reload(a?.id,true);
        notice(`已删除第 ${idx+1} 张图片（剩余 ${list.length} 张）`);
        return;
      }
      case "asset_cover":{
        const idx=Number(b.dataset.idx||0);
        const list=[...(j?.assets||[])];
        if(idx<=0||idx>=list.length) return;
        const [picked]=list.splice(idx,1);
        list.unshift(picked);
        notice("正在调整为第 1 张封面…",0);
        await req("PUT","/jobs/"+id+"/assets",{assets:list});
        await reload(a?.id,true);
        notice("已将该图片设为封面（第 1 张）");
        return;
      }
      case "asset_add":
      case "asset_replace":
      case "asset_replace_vid":{
        const mode=op==="asset_add"?"add":(op==="asset_replace"?"replace":"replace_vid");
        const cardEl=b.closest("[data-card]");
        const inp=cardEl?.querySelector(`input[data-asset-file="${mode}"]`);
        if(inp){ inp.value=""; inp.click(); }
        return;
      }
      case "add":fresh=true;return render();
      case "toggle_create":showCreate=!showCreate;return render();
      case "cmode":createMode=id;return render();
      case "toggle_sched":openSchedId=openSchedId===id?"":id;return render(true);
      case "open_vm":if(typeof go==="function")go("computer");return;
      case "open_task":
        if(typeof go==="function")go("chat");
        if(typeof openThread==="function")await openThread(id);
        return;
      case "remix_viral":{
        const vr=(data?.viral_refs||[]).find(r=>r.id===id);
        if(!vr) return;
        selViralId=vr.id;
        selXhsFmt=vr.format||"auto";
        selXhsStyle=(vr.ref_cover_asset&&vr.render_mode!=="pure_memo_clone")?"viral_clone":(vr.visual_style||"auto");
        tab="studio";showCreate=true;createMode="ai";render();
        if(q("[name=topic]")&&vr.suggested_topic) q("[name=topic]").value=vr.suggested_topic;
        const modeHint=selXhsStyle==="viral_clone"?"AI 看图直出原爆款画风":(xhsStyleShort[selXhsStyle]||selXhsStyle);
        notice(`已加载爆款基因「${vr.ref_title}」（${xhsFmtShort[vr.format]||vr.format} · ${modeHint}），确认选题后点开始制作即可！`,10000);
        return;
      }
      case "del_viral":{
        await req("DELETE","/accounts/"+a.id+"/viral/"+id);
        await reload(a?.id,true);
        notice("已移除该条爆款参考");
        return;
      }
      case "use_topic":
        tab="studio";showCreate=true;createMode="ai";render();
        if(q("[name=topic]")) q("[name=topic]").value=id;
        return;
      case "ideas":
        ideas=(await req("POST","/trends")).items;
        q("#socialTrends").innerHTML=ideas.map((x,i)=>btn("idea",x.title,i)).join("")||empty("暂无资讯");
        return;
      case "idea":
        if(q("[name=topic]")) q("[name=topic]").value=ideas[id].title;
        if(q("[name=source]")) q("[name=source]").value=[ideas[id].source,ideas[id].line,ideas[id].url].filter(Boolean).join("\n");
        return;
      case "pick":
        if(q("[name=topic]")) q("[name=topic]").value=data.report?.ranking?.[0]?.topic||"";
        if(!q("[name=topic]")?.value) notice("请先在「账号设置」里添加候选选题");
        return;
      case "gen_tags":{
        const cardEl=b.closest("[data-card]");
        if(cardEl) await saveInlineForm(cardEl).catch(()=>{});
        notice("正在 AI 生成 3–5 个合规热门 #话题…",0);
        await req("POST","/jobs/"+id+"/hashtags",{auto:true});
        await reload(a?.id,true);notice("已更新蓝色 #话题 标签");return;
      }
      case "publish_now":{
        const cardEl=b.closest("[data-card]");
        if(cardEl && cardEl.querySelector('form[data-form="inline"]')){
          await saveInlineForm(cardEl);
        }
        const pn=platform[a?.platform]||"平台";
        if(!confirm(`确认立即通过固定工作流发布此作品到${pn}？`))return;
        notice("已启动固定发布工作流，正在实时追踪 7 步进度…",0);
        await req("POST","/jobs/"+id+"/publish-now");
        stage="active";
        await reload(a?.id,false);
        notice("🚀 固定发布工作流已启动，下方 7 步进度条每 2.5 秒自动更新",8000);
        return;
      }
      case "verify_resume":{
        const pn=platform[a?.platform]||"平台";
        notice(`正在解除风控暂停并回查${pn}创作者中心作品列表…`,0);
        const r=await req("POST","/jobs/"+id+"/verify-resume");
        stage=r.verified?"done":"drafts";
        await reload(a?.id,false);
        notice(r.message||"已处理完成",14000);
        return;
      }
      case "reopen":{
        await req("POST","/jobs/"+id+"/reopen");
        stage="drafts";
        await reload(a?.id,false);
        notice("已退回「待精修」，可直接修改标题、话题或封面");return;
      }
      case "cancel":{
        if(!confirm("确认取消这条任务？"))return;
        await req("POST","/batch",{items:[{id:j.id,revision:j.revision}],action:"cancel"});
        await reload(a?.id,true);notice("已取消");return;
      }
      case "check":
        notice(`正在回查${platform[a?.platform]||"平台"}创作者中心发布状态…`,0);
        await req("POST","/jobs/"+id+"/check");
        await reload(a?.id,true);notice("已刷新平台状态");return;
      case "yes":{
        const pn=platform[a?.platform]||"平台";
        const evidence=prompt(`填写作品链接或核实说明（可填「已在${pn}看到」）`,`已在${pn}创作者中心确认发布`);
        if(!evidence)return;
        await req("POST","/jobs/"+id+"/resolve",{revision:j.revision,published:true,evidence});
        stage="done";
        await reload(a?.id,false);notice("已标记为「已发布」");return;
      }
      case "metrics":{
        const m={};
        for(const [k,t] of Object.entries(labels)){
          const v=prompt(t+"累计数（留空跳过）",j.metrics?.[k]??"");
          if(v===null)return;
          if(v.trim())m[k]=Number(v);
        }
        if(!Object.values(m).every(n=>Number.isSafeInteger(n)&&n>=0))throw Error("请输入非负整数");
        await req("PUT","/jobs/"+id+"/metrics",m);
        await reload(a?.id,true);notice("已更新作品数据");return;
      }
      case "copy":await navigator.clipboard.writeText([j.title,j.text].filter(Boolean).join("\n\n"));notice("已复制完整标题、正文与 #话题");return;
      case "probe":{
        const pn=platform[a?.platform]||"平台";
        notice("正在检测本地 VM 9222 Chrome 登录态…",0);
        const r=await req("POST","/accounts/"+a.id+"/probe");
        const lb={ok:"已登录",login:"未登录（需要扫码）",no_tab:`Chrome 已运行，未打开${pn}创作者中心`,no_browser:"Chrome 未就绪或未开 9222 调试端口",captcha:"出现滑块验证",verify:"需要短信/身份验证",rate_limit:"触发频繁限制",account_warning:"账号异常提示"};
        const who=[r.owner_name,r.owner].filter(Boolean).join(" / ");
        const match=r.state==="ok"?(r.matched?"，账号一致":"，⚠ 与已填账号不一致"):"";
        const mainTxt=a?.platform==="xhs"?(" ｜ 主站(养号)："+({ok:"已登录",login:"未登录（请点打开主站扫码）",no_tab:"未打开标签页"}[r.main_state]||r.main_state)):"";
        notice("创作者中心："+(lb[r.state]||r.state)+(who?"（"+who+"）":"")+match+mainTxt+(r.error?" · "+r.error:""), 12000);
        return;
      }
      case "open_login":{
        const r=await req("POST","/accounts/"+a.id+"/open-login?target=creator");
        notice("已在本地 VM Chrome 打开创作者中心（"+(r.url||"")+"），请到「电脑」页扫码",10000);
        return;
      }
      case "open_login_main":{
        const r=await req("POST","/accounts/"+a.id+"/open-login?target=main");
        notice("已在本地 VM Chrome 打开小红书主站（"+(r.url||"www.xiaohongshu.com")+"），请到「电脑」页扫码登录一次（养号用）",10000);
        return;
      }
      case "xhs_run":{
        notice("正在校验小红书主站登录态并启动互动养号…",0);
        await api("POST","/api/xhs/run");
        await reload(a?.id,true);
        notice("已在本地 VM 9222 Chrome 启动小红书互动养号会话",10000);
        return;
      }
      case "xhs_stop":{
        if(!confirm("确认停止当前正在运行的小红书互动养号任务？"))return;
        await api("POST","/api/xhs/stop");
        await reload(a?.id,true);
        notice("已停止当前小红书互动养号任务");
        return;
      }
      case "xhs_skip":{
        await api("POST","/api/xhs/drafts/"+id,{action:"skip"});
        await reload(a?.id,true);
        notice("已跳过该条评论草稿");
        return;
      }
      case "sync_metrics":{
        notice("正在通过本地 VM 9222 Chrome 同步创作者中心最新数据…",0);
        const r=await req("POST","/accounts/"+a.id+"/sync-metrics");
        await reload(a?.id,true);
        notice(r.warning?("同步提示："+r.warning):"已同步最新作品浏览/点赞/收藏/评论数据",10000);
        return;
      }
      case "run_review":{
        notice("正在同步数据 + 检索本周垂类热点 + 生成 AI 深度周复盘并自动调整下周方向（约 20–40 秒）…",0);
        const r=await req("POST","/accounts/"+a.id+"/review",{auto_apply:true});
        await reload(a?.id,true);
        const ap=r.applied||{};
        const msg=["深度周复盘已完成"];
        if((ap.topics_added||[]).length) msg.push(`新增 ${ap.topics_added.length} 个热点选题`);
        if(ap.creation_updated) msg.push("已更新下周制作方向");
        if(ap.nurture_updated) msg.push("已更新小红书养号热词与方向");
        notice(msg.join(" · "),14000);
        return;
      }
      case "apply_review":{
        const r=await req("POST","/accounts/"+a.id+"/review/apply",{apply_topics:true,apply_creation:true,apply_nurture:true,apply_knowledge:true});
        await reload(a?.id,true);
        notice("已将周复盘结论同步到下周候选选题、制作指令与养号方向",10000);
        return;
      }
      case "resume_guard":{
        await req("POST","/accounts/"+a.id+"/resume-guard");
        await reload(a?.id,true);notice("已解除风控暂停");return;
      }
      case "remove":await req("DELETE","/watches/"+id);await reload(a?.id,true);return;
      case "sync":await req("POST","/watches/"+id+"/sync");await reload(a?.id,true);notice("已同步评论");return;
      case "suggest":b.form.elements.text.value=(await req("POST","/comments/"+id+"/suggest")).suggestion;return;
      case "dismiss":await req("POST","/comments/"+id+"/dismiss");await reload(a?.id,true);return;
    }
  }

  async function task(fn){
    if(busy)return;
    busy=true;root?.setAttribute("aria-busy","true");
    try{await fn()}catch(err){notice(err.message||String(err),16000)}
    finally{busy=false;root?.removeAttribute("aria-busy")}
  }

  function ensureHost() {
    const page=document.getElementById("socialPage");
    if(!page) return null;
    if(!root||!page.contains(root)){
      page.innerHTML='<div id="socialCenter"></div>';
      root=page.firstElementChild;
      root.onclick=ev=>{const b=ev.target.closest("[data-op]");if(b){ev.preventDefault();task(()=>click(b))}};
      root.onsubmit=ev=>{ev.preventDefault();task(()=>send(ev.target))};
      root.onchange=ev=>{
        if(ev.target.dataset?.assetFile){
          const inp=ev.target;
          const mode=inp.dataset.assetFile;
          const jid=inp.dataset.id;
          const files=[...(inp.files||[])].filter(x=>x&&x.size);
          if(!files.length||!jid) return;
          task(async()=>{
            const curJob=job(jid);
            const list=[...(curJob?.assets||[])];
            const isVid=mode==="replace_vid";
            notice(`正在上传 ${files.length} 个本地素材…`,0);
            const uploaded=[];
            for(const file of files){
              const r=await fetch(path+"/assets"+(isVid?"?video=true":""),{method:"POST",headers:{...H(),"Content-Type":file.type||"application/octet-stream"},body:file});
              const body=await r.json().catch(()=>({detail:"上传失败"}));
              if(!r.ok) throw Error(body.detail||"上传失败");
              uploaded.push(body.asset);
            }
            let nextAssets;
            if(isVid){
              nextAssets=[uploaded[0]];
            } else if(mode==="replace"){
              const cardEl=inp.closest("[data-card]");
              const car=cardEl?.querySelector(".soc-media .soc-carousel");
              const curIdx=car&&car.clientWidth?Math.round(car.scrollLeft/car.clientWidth):0;
              const idx=Math.max(0,Math.min(curIdx,list.length-1));
              list[idx]=uploaded[0];
              nextAssets=list;
            } else {
              nextAssets=[...list,...uploaded].slice(0,18);
            }
            await req("PUT","/jobs/"+jid+"/assets",{assets:nextAssets});
            await reload(a?.id,true);
            notice(isVid?"已替换为本地新视频":(mode==="replace"?"已替换当前图片":`已上传并添加 ${uploaded.length} 张图片（共 ${nextAssets.length} 张）`));
          });
          return;
        }
        if(ev.target.name==="platform"){
          const sm=q("#socMachine"); if(sm) sm.hidden=ev.target.value==="wechat";
          if(sm?.hidden&&q("[name=machine]")) q("[name=machine]").value="";
          const dv=q("#socDouyinVideo"); if(dv) dv.hidden=ev.target.value!=="douyin";
        }
        if(ev.target.id==="socialAccount") task(()=>{tab="studio";fresh=false;showCreate=false;return reload(ev.target.value)});
      };
    }
    return root;
  }

  return async(accountID="", fromGo=false, targetPlat="", targetTab="")=>{
    if(!fromGo && typeof go==="function" && typeof S!=="undefined" && S.view!=="social"){
      if(targetPlat) curPlat=targetPlat;
      if(targetTab) tab=targetTab;
      go("social");
      if(accountID) await task(()=>reload(accountID));
      return;
    }
    if(busy)return;
    if(!ensureHost()) return;
    if(targetPlat) curPlat=targetPlat;
    if(targetTab) tab=targetTab;
    if(!data){
      root.innerHTML='<div class="soc-empty">正在加载运营工作台…</div>';
    }
    await task(async()=>{
      await reload(accountID||a?.id||"");
      if(targetPlat){
        curPlat=targetPlat;
        const m=(data?.accounts||[]).find(x=>x.platform===curPlat);
        if(m&&(!a||a.platform!==curPlat)) await reload(m.id);
        if(targetTab) tab=targetTab;
        render();
      } else {
        const posts=(data?.jobs||[]).filter(j=>j.kind!=="reply"&&j.status!=="cancelled");
        if(posts.some(j=>stageOf(j)==="active")&&stage==="drafts"&&!posts.some(j=>stageOf(j)==="drafts")){
          stage="active"; render();
        }
      }
    });
  };
})();
