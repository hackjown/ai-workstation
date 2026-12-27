/* Multi-account creator console. All material and platform state comes from /api/social. */
const socialOpen = (() => {
  const path = "/api/social";
  const platform = {xhs:"小红书",douyin:"抖音",wechat:"微信公众号"};
  const modes = {observe:"观察",assist:"辅助",semi:"半自动",auto:"自主"};
  const states = {pending:"待审核",scheduled:"已排期",working:"执行中",reviewing:"待平台核实",published:"已核实",stored:"已存草稿箱",manual:"需人工",failed:"未成功",uncertain:"结果未知",cancelled:"已取消"};
  const tabs = {home:"概览",create:"创作",queue:"发布日历",inbox:"评论",report:"复盘",account:"账号设置"};
  const kinds = {post:"发布作品",draft:"存入草稿箱",reply:"回复评论"};
  const labels = {views:"浏览",likes:"点赞",favorites:"收藏",comments:"评论"};
  const e = esc, req = (method,p="",body) => api(method,path+p,body);
  const date = ts => new Date(ts*1000).toLocaleString("zh-CN",{hour12:false});
  const localTime = ts => {const d=new Date(ts*1000); return new Date(d-d.getTimezoneOffset()*60000).toISOString().slice(0,16)};
  const field = (k,label,val="",type="text",extra="",hint="") =>
    line(label,`<input aria-label="${label}" name="${k}" type="${type}" value="${e(val)}" ${extra}>`,hint);
  const area = (k,label,val="",rows=3,hint="") =>
    line(label,`<textarea aria-label="${label}" name="${k}" rows="${rows}">${e(val)}</textarea>`,hint);
  const tick = (k,label,on,value="1") => `<label><input type="checkbox" name="${k}" value="${e(value)}" ${on?"checked":""}>${e(label)}</label>`;
  const opt = (map,v) => Object.entries(map).map(([k,t])=>`<option value="${e(k)}" ${k===v?"selected":""}>${e(t)}</option>`).join("");
  const btn = (action,label,id="",main=false) => `<button type="button" data-op="${action}" data-id="${e(id)}" class="btn sm${main?" primary":""}">${e(label)}</button>`;
  const empty = s => `<div class="soc-empty">${e(s)}</div>`;
  const tag = s => {
    const tone=["已核实","已同步","已绑定应用","已绑定本地 VM","已存草稿箱"].includes(s)?"ok":
      ["暂停中","风控暂停中","未成功","结果未知","需人工"].includes(s)?"bad":
      ["待审核","待平台核实"].includes(s)?"warn":"";
    return `<span class="chip soc-badge ${tone}">${e(s)}</span>`;
  };
  const metric = (label,n,goal) => `<div><small>${label}</small><b>${e(n)}${goal?`<span> / ${e(goal)}</span>`:""}</b></div>`;
  const heading = title => `<div class="grp-h"><h2>${title}</h2></div>`;
  const line = (label,control,hint="") => row(label,hint,control,"",control.includes("<textarea")?"top":"");
  const choices = content => `<div class="soc-row">${content}</div>`;
  const submit = t => `<button class="btn primary" type="submit">${t}</button>`;
  let root, data, a, tab, edit, fresh, filter, day, week, ideas, timer, versions=[], busy=false;
  const q = s => root.querySelector(s);
  const job = id => versions.find(j=>j.id===id)||data.jobs.find(j=>j.id===id);
  const files = keys => (keys||[]).map(k => {
    const src=path+"/assets/"+encodeURIComponent(k);
    return k.endsWith(".mp4") ? `<video controls preload="metadata" class="soc-asset" src="${src}"></video>` :
      `<a href="${src}" target="_blank" rel="noopener"><img class="soc-asset" src="${src}" alt="已绑定的图片"></a>`;
  }).join("");
  const attach = (keys=[],label="素材",fileName="files",keepName="keep",accept="image/*,video/mp4",hint="图片或 MP4；微信首图作封面，抖音个人号支持 1 条视频或 1–10 张图文") => line(label,
    (keys.length?choices(files(keys)+tick(keepName,"保留以上"+label,true)):"")+
    `<input aria-label="${label}" name="${fileName}" type="file" accept="${accept}" multiple>`,
    hint);
  async function upload(form,keys,fileName="files",keepName="keep",limit=10) {
    const out=form.get(keepName)?[...(keys||[])]:[];
    for(const file of form.getAll(fileName).filter(f=>f.size)) {
      if(out.length>=limit)throw Error("最多上传 "+limit+" 个文件");
      const r=await fetch(path+"/assets?video="+file.name.toLowerCase().endsWith(".mp4"),{
        method:"POST",headers:TOKEN?{Authorization:"Bearer "+TOKEN}:{},body:file});
      const x=await r.json();
      if(!r.ok)throw Error(x.detail||"素材上传失败");
      out.push(x.asset);
    }
    return out;
  }
  function notice(s, ms=7500) {
    clearTimeout(timer);
    const n=q("[role=status]"); if(!n)return;
    n.textContent=s;
    if(ms>0) timer=setTimeout(()=>n.textContent="",ms);
  }
  function account() {
    const x=fresh?{}:a||{};
    const machines=Object.fromEntries(data.machines.map(m=>[m.id,(m.name||m.id)+(m.provider==="local"?"（本地 VM）":"")]));
    const plat=x.platform||"xhs";
    const dyBrowser=x.id&&x.platform==="douyin"&&!!x.machine;
    return `<form class="grp" data-form="account">
      ${heading(x.id?"账号策略":"添加运营账号")}
      <div class="rows">
        ${line("平台",`<select aria-label="平台" name="platform" ${x.id?"disabled":""}>${opt(platform,x.platform)}</select>`)}
        ${field("name","账号名称",x.name,"text","required maxlength=60")}
        ${field("identity","账号标识",x.identity,"text",x.id?"readonly":"required","小红书用户 ID、抖音号（个人号）/ open_id（企业 API）或微信 AppID")}
        ${line("运营模式",`<select aria-label="运营模式" name="mode">${opt(modes,x.mode)}</select>`,"辅助模式逐稿审核，半自动可回复知识库问答，自主模式可按计划自动创作并发布。")}
        <div id="socMachine" ${plat==="wechat"?"hidden":""}>
          ${line("绑定登录电脑",`<select aria-label="绑定登录电脑" name="machine"><option value="">不绑定电脑（仅抖音企业 API / 暂不关联）</option>${opt(machines,x.machine)}</select>`,"个人抖音号与小红书均建议选本地 VM 电脑，在本地 VM 的 Chrome 登录创作者中心即可全自主运营，无需企业开放平台。")}
        </div>
        ${line("账号权限",choices(tick("publish","允许发布",x.publish)+tick("read_comments","同步评论",x.read_comments)+tick("reply","允许回复",x.reply)+tick("paused","暂停账号",x.paused)))}
        ${line("内容生成",choices(tick("generate","按计划生成日稿",x.generate)+tick("render","付费生成封面或视频",x.render)))}
      </div>
      ${heading("发布计划")}
      <div class="rows">
        ${field("tz","运营时区",x.tz||"Asia/Shanghai")}
        ${line("发布日",choices(Array.from("一二三四五六日",(d,i)=>tick("weekdays","周"+d,!x.weekdays||x.weekdays.includes(i),i)).join("")))}
        ${field("slot","每日发布时间",x.slot||"18:00","time","required")}
        ${field("post_cap","每日发布上限",x.post_cap??1,"number","min=0 max=10")}
        ${field("reply_cap","每日回复上限",x.reply_cap??10,"number","min=0 max=100")}
        ${field("target","每周目标篇数",x.target??5,"number","min=1 max=500")}
      </div>
      ${heading("创作与回复")}
      <div class="rows">
        ${area("persona","内容定位与口吻",x.persona)}
        ${area("goal","长期目标与创作原则",x.goal)}
        ${area("topics","候选选题",x.topics,4,"每行一个")}
        ${area("knowledge","可信资料和知识库",x.knowledge,6,"免审问答每行写「问题 => 答案」。敏感问题保留人工审核。")}
        <div id="socDouyinVideo" ${plat!=="douyin"?"hidden":""}>
          ${line("抖音视频时长",`<select aria-label="抖音视频时长" name="video_seconds">${opt({"10":"10 秒（单段快节奏，≤26字口播）","15":"15 秒（单段精炼，≤42字口播）","30":"30 秒（3段×10秒自动拼接·推荐）","45":"45 秒（3段×15秒自动拼接·深度口播）"},String(x.video_seconds||30))}</select>`,"按时长严格控制每段口播字数并在结尾留气口，避免话没说完截断；30/45 秒自动分段生成并用 ffmpeg 无缝拼接。")}
          ${attach(x.persona_photos||[],"真人出镜照片","persona_files","keep_persona","image/*","最多 3 张清晰真人正面/半身照。AI 生成视频时会严格锁定你的五官不变，服装可根据分镜场景自然切换。")}
        </div>
        ${attach(x.assets,"默认素材")}
        <div class="savebar"><span class="note">修改策略需重新审核排期，已提交的请求无法撤回。</span>
          ${fresh&&a?btn("tab","放弃添加","account"):""}${submit(x.id?"保存策略":"添加账号")}</div>
      </div></form>
      ${dyBrowser?`<section class="grp">
        <div class="grp-h"><h2>抖音个人号 · 本地 VM Chrome 连接</h2>${tag(x.guard_paused?"风控暂停中":"已绑定本地 VM")}</div>
        <div class="grp-d">当前使用已绑定的本地 VM 电脑 Chrome（<code>https://creator.douyin.com</code>）自主运营，无需抖音开放平台应用或小程序权限。${x.guard_paused?" 当前因「"+e(x.guard_reason||"平台风控")+"」暂停中，请先在 VM 桌面处理后再解除暂停。":""}</div>
        <div class="rows"><div class="soc-row">
          ${btn("probe","检测 Chrome 登录态","",true)}
          ${btn("open_login","在 VM 打开创作者中心扫码")}
          ${x.guard_paused?btn("resume_guard","解除风控暂停"):""}
        </div></div></section>`:""}
      ${x.id&&x.platform!=="xhs"&&!dyBrowser?`<form class="grp" data-form="bind">
        <div class="grp-h"><h2>开放平台连接</h2>${tag(x.bound?"已绑定应用":"未连接")}</div>
        <div class="rows">${field("client",x.platform==="wechat"?"AppID":"Client Key",x.platform==="wechat"?x.identity:"","text","required")}
        ${field("secret","应用密钥","","password","autocomplete=new-password required")}
        <div class="savebar">${x.platform==="douyin"&&x.bound?btn("oauth","授权发布视频"):""}${submit("保存应用凭据")}</div></div>
        ${x.platform==="douyin"?`<div class="soc-sub">回调地址 ${e(location.origin)}${path}/oauth/callback<br>当前授权 ${e(x.scopes||"尚未授权")}。个人号只需在上方绑定本地 VM 电脑即可，无需填写此处。</div>`:""}</form>`:""}
      ${x.bound&&x.platform==="douyin"&&!dyBrowser?`<form class="grp" data-form="mini">${heading("小程序独立授权")}
      <div class="grp-d">仅适用于已获批的小程序。请使用所绑定应用的 tt.showDouyinOpenAuth 返回的临时授权码，open_id 必须匹配。每次只授予一项能力。</div>
      <div class="rows">${line("授权范围",'<select aria-label="授权范围" name="scope"><option value="ma.item.comment">视频评论</option><option value="ma.video.bind">公开视频数据和回查</option></select>')}
      ${field("code","临时授权码","","password","autocomplete=off required")}<div class="savebar">${submit("验证并保存授权")}</div></div></form>`:"" }`;
  }
  function home() {
    const r=data.report, n=k=>data.jobs.filter(j=>j.status===k).length;
    const needs=data.jobs.filter(j=>["failed","manual","uncertain","reviewing"].includes(j.status));
    return `<section class="grp"><div class="grp-h"><h2>今日运营</h2>${tag(modes[a.mode])}${a.paused?tag("暂停中"):""}<span class="soc-push sub">${e(a.tz)} · ${e(a.slot)}</span></div>
      <div class="grp-d">${e(r.summary)}</div>
      <div class="rows"><div class="ops-meter">${metric("近 7 天作品",r.week,r.target)}${metric("待审核",n("pending"))}${metric("已排期",n("scheduled"))}${metric("新评论",data.comments.filter(c=>c.status==="open").length)}</div></div>
      <div class="soc-row">${btn("tab","开始创作","create",true)}${btn("tab","查看排期","queue")}${btn("pause",a.paused?"恢复运营":"暂停运营")}</div></section>
      <section class="grp">${heading("需要你处理")}<div class="rows">${needs.slice(0,8).map(card).join("")||empty("暂无待核实的发布任务")}</div></section>
      <section class="grp">${heading("近期操作")}<div class="rows">${data.events.slice(0,8).map(x=>`<div class="soc-row soc-item"><small>${date(x.created_at)}</small>${tag(states[x.action]||x.action)} ${e(x.note)}</div>`).join("")||empty("还没有运营记录")}</div></section>`;
  }
  function create() {
    const j=job(edit)||{}, reply=j.kind==="reply";
    return `${!j.id?`<form class="grp" data-form="generate">${heading("一份选题，多端成稿")}
      <div class="rows">
      ${line("目标账号",choices(data.accounts.map(x=>tick("targets",x.name+" · "+platform[x.platform],x.id===a.id,x.id)).join("")))}
      ${line("选题参考",choices(btn("ideas","查看 AI 资讯热点")+btn("pick","采用推荐选题"))+'<div id="socialTrends"></div>')}
      ${field("topic","选题","","text","","留空由账号选题库推荐")}
      ${area("source","创作资料","",4,"可引用事实、资料出处或活动说明")}
      ${field("due","发布时间","","datetime-local","","本机时间，留空为审核后执行")}
      <div class="savebar"><span class="note">使用各账号的模型与素材策略</span>${submit("生成各平台待审稿")}</div></div></form>`:""}
      <form class="grp" data-form="write">${heading((j.id?"编辑后重新送审":"手写成稿")+" · "+e(a.name))}
      <div class="rows">
      ${!j.id&&(a.platform==="wechat"||a.browser_mode)?line("发布方式",'<select aria-label="发布方式" name="kind"><option value="post">正式发布作品</option><option value="draft">仅存入草稿箱</option></select>'):""}
      ${reply?"":field("title","标题",j.title,"text","required")}
      ${area("text",reply?"回复":"正文 / 视频简介",j.text,reply?4:9)}
      ${reply?"":area("script","分镜、口播与配图说明",j.script,3,"不随正文发布")+attach(j.assets)}
      ${field("due","排期 · 本机时间",j.due?localTime(j.due):"","datetime-local")}
      <div class="savebar">${j.id?btn("tab","取消编辑","queue"):""}${submit("保存待审稿")}</div></div></form>`;
  }
  function card(j) {
    const s=j.status, can=["pending","failed","manual"].includes(s), id=j.id;
    const original=j.kind==="reply"?data.comments.find(c=>c.id===j.origin.local):null;
    return `<div class="soc-item"><div class="soc-row">${can?tick("selected","选择",false,id):""}${tag(states[s])}<h3>${e(j.title||kinds[j.kind])}</h3>
      <small class="soc-push">${kinds[j.kind]} · ${date(j.due)}</small></div>
      ${j.note?`<p class="soc-warn">${e(j.note)}</p>`:""}
      <div class="soc-sub">${j.automatic?"规则审批":"版本 "+j.revision} ${original?e(original.author+" · "+original.text):""}</div>
      <div class="soc-copy">${e(j.text)}</div><div class="soc-row">${files(j.assets)}</div>
      ${j.script||j.source?`<details><summary>分镜和资料</summary><div class="soc-copy">${e(j.script)}<br>${e(j.source)}</div></details>`:""}
      ${Object.keys(j.receipt).length?`<details><summary>平台回执</summary><div class="soc-copy">${e(JSON.stringify(j.receipt,null,2))}</div></details>`:""}
      <div class="soc-row" style="margin-top:10px">
      ${can?btn("approve","审核通过",id,true):""}
      ${can||s==="scheduled"?btn("edit","修改",id)+btn("cancel","取消任务",id):""}
      ${s==="scheduled"?btn("run","到期执行",id):""}
      ${s==="reviewing"&&(a.platform!=="douyin"||a.browser_mode||a.scopes.includes("ma.video.bind"))?btn("check","回查结果",id):""}
      ${["manual","reviewing","uncertain"].includes(s)?btn("yes","已核实成功",id)+btn("no","已核实失败",id):""}
      ${s==="published"&&j.kind==="post"?btn("metrics","录入数据",id):""}
      ${(j.campaign&&j.campaign!==id?btn("compare","跨账号预览",j.campaign):"")+btn("copy","复制文案",id)}</div></div>`;
  }
  async function compare(id) {
    const rows=(await req("GET","/campaigns/"+id)).jobs;
    if(!rows.length)throw Error("没有找到同组选题");
    versions=rows;
    tab="queue";render();
  }
  function comparison(){
    return `<section class="grp"><div class="grp-h"><h2>跨账号预览</h2>
      ${btn("back","返回单个账号")}${btn("batch","批量通过所选","",true)}</div>
      <div class="soc-cols">${versions.map(j=>{
        const x=data.accounts.find(r=>r.id===j.account);
        return `<article class="rows soc-item">
          <div class="soc-row">${j.status==="pending"?tick("selected","选择",false,j.id):""}
          ${tag(states[j.status])}${tag(platform[x.platform])}</div>
          <h3>${e(x.name)}</h3><small>${date(j.due)} · 版本 ${j.revision}</small>
          <h2>${e(j.title)}</h2><div class="soc-row">${files(j.assets)}</div>
          <div class="soc-copy">${e(j.text)}</div>
          ${j.script?`<details><summary>分镜和配图</summary><div class="soc-copy">${e(j.script)}</div></details>`:""}
          ${btn("one","查看该账号",j.id)}</article>`;
      }).join("")}</div></section>`;
  }
  function queue() {
    if(versions.length)return comparison();
    const anchor=new Date(); anchor.setDate(anchor.getDate()+week*7);
    const weekDays=Array.from({length:7},(_,i)=>{const d=new Date(anchor); d.setDate(d.getDate()+i); return localTime(+d/1000).slice(0,10)});
    const rows=data.jobs.filter(j=>(!filter||filter===j.status)&&(!day||localTime(j.due).startsWith(day))).sort((l,r)=>l.due-r.due);
    return `<section class="grp">${heading("发布日历")}<div class="soc-row">${btn("prev","上周")}${btn("all","全部日期")}${btn("next","下周")}
        <span class="soc-sub">按本机时区显示</span><select class="soc-push" id="socialStatus" aria-label="任务状态">${opt({"":"所有状态",...states},filter)}</select></div>
        <div class="rows soc-week">${weekDays.map(d=>`<button aria-pressed="${day===d}" data-op="day" data-id="${d}">${d.slice(5)}<b>${data.jobs.filter(j=>localTime(j.due).startsWith(d)&&j.status!=="cancelled").length}</b></button>`).join("")}</div>
        <div class="soc-row">${btn("batch","批量通过所选","",true)}${btn("tab","新建","create")}</div>
        <div class="rows">${rows.map(card).join("")||empty("该范围暂无内容")}</div></section>`;
  }

  function inbox() {
    const hint={xhs:"笔记链接（去掉 ? 后的参数）",douyin:a.browser_mode?"填 all 同步全部评论，或填作品链接 / item_id":"item_id",wechat:"msg_data_id"}[a.platform];
    return `<form data-form="watch" class="grp">${heading("跟踪作品")}
      <div class="rows">${field("post",hint,"","text","required")}${a.platform==="wechat"?field("index","文章序号，从 0 开始",0,"number","min=0"):""}</div>
      <details class="rows"><summary>无读取权限时可导入评论</summary>${area("rows","评论 JSON 数组","",3,"每项包含 comment_id、content、author。导入评论仅供人工处理。")}</details>
      <div>${submit("订阅作品 / 导入填写的评论")}</div>
      <div class="rows">${data.watches.map(w=>`<div class="soc-row soc-item">${e(w.post)} ${e(w.note)}${btn("sync","立即同步",w.id)}${btn("remove","停止跟踪",w.id)}</div>`).join("")}</div></form>
      <section class="grp">${heading("待处理评论")}<div class="rows">
      ${data.comments.filter(c=>c.status==="open").map(c=>`<form data-form="reply" data-id="${e(c.id)}" class="soc-item">
        <div class="soc-row">${tag(c.category)}${tag(c.synced?"已同步":"导入")}${e(c.author)}<small>${e(c.post)} · ${date(c.created_at)}</small></div>
        <div class="soc-copy">${e(c.text)}</div>${area("text","回复草稿",c.suggestion,2)}
        <div class="soc-row">${submit("提交审核")}${btn("suggest","AI 拟回复",c.id)}${btn("dismiss","忽略",c.id)}</div></form>`).join("")||empty("暂无待处理评论")}</div>
      <details><summary>已入队或已处理</summary>${data.comments.filter(c=>c.status!=="open").map(c=>`<p>${tag(({answered:"已回复",dismissed:"已忽略",queued:"已入队"})[c.status]||c.status)} ${e(c.text)}</p>`).join("")}</details></section>`;
  }
  function report() {
    const r=data.report;
    return `<section class="grp">${heading("近七天 · 已获取数据")}
      <div class="grp-d">${e(r.summary)}</div>
      <div class="rows"><div class="ops-meter">${Object.entries(labels).map(([k,t])=>metric(t,r.metrics[k]??"—")).join("")}</div></div>
      <small>已获视频数据授权的抖音账号在晚间复盘时同步。也可在发布日历录入累计数据，缺失时显示 —。</small></section>
      <section class="grp">${heading("候选选题")}<div class="rows">${r.ranking.map(x=>`<div class="soc-item soc-row">${e(x.topic)}<small class="soc-push">需求 ${x.requests} · 互动 ${x.interactions} · 得分 ${x.score}</small>${btn("topic","创作",x.topic)}</div>`).join("")||empty("在账号设置添加选题后生成推荐")}</div></section>
      <section class="grp">${heading("评论中的常见问题")}<div class="rows">${r.trends.map(([t,n])=>`<div class="soc-item soc-row">${tag(n)}${e(t)}${btn("topic","创作",t)}</div>`).join("")||empty("近期没有新问题")}</div></section>
      <section class="grp">${heading("每日记录")}<div class="rows">${data.runs.map(r=>`<div class="soc-item">${e(r.day)} · ${r.kind==="plan"?"创作":"复盘"}<p>${e(r.result)}</p></div>`).join("")||empty("暂无记录")}</div></section>`;
  }
  function render() {
    if(!a||fresh)tab="account";
    root.innerHTML=`<div class="set">
      <div class="ops-top">${btn("close","‹ 返回")}<h2>自媒体运营中心</h2>${btn("refresh","刷新")}</div>
      ${a?`<div class="grp">
        <div class="rows"><div class="rw"><label class="k" for="socialAccount">当前账号</label>
        <div class="v"><select id="socialAccount">${opt(Object.fromEntries(data.accounts.map(x=>[x.id,x.name+" · "+platform[x.platform]])),a.id)}</select></div>
        <div class="t">${btn("add","添加账号")}</div></div></div>
        <nav class="set-index" aria-label="运营栏目">${Object.entries(tabs).map(([k,t])=>`<a href="#social-${k}" class="${tab===k?"on":""}" ${tab===k?'aria-current="page"':""} data-op="tab" data-id="${k}">${t}</a>`).join("")}</nav></div>`:""}
      <div role="status"></div>${!data.scheduler?'<p class="soc-warn">后台调度未开启，排期不会自动执行。</p>':""}
      ${{home,account,create,queue,inbox,report}[tab]()}</div>`;
    root.scrollTop=0;
    const current=q("nav a.on");
    if(current)current.parentElement.scrollLeft=Math.max(0,current.offsetLeft-current.parentElement.clientWidth+current.offsetWidth+12);
  }
  async function reload(id=a?.id) {
    data=await req("GET",id?"?account="+encodeURIComponent(id):"");
    a=data.accounts.find(x=>x.id===data.account);
    fresh=false; edit="";versions=[];render();
  }
  const config=({id,version,bound,scopes,expires,authorized,browser_mode,guard_paused,guard_reason,...x})=>x;
  async function send(form) {
    const f=new FormData(form), v=Object.fromEntries(f), due=v.due?Date.parse(v.due)/1000:0;
    let msg="已保存";
    switch(form.dataset.form){
      case "account":{
        const x=fresh?null:a;
        const assets=await upload(f,x?.assets);
        const persona_photos=await upload(f,x?.persona_photos||[],"persona_files","keep_persona",3);
        delete v.keep;delete v.files;delete v.keep_persona;delete v.persona_files;
        for(const k of ["paused","publish","reply","read_comments","generate","render"]) v[k]=f.has(k);
        for(const k of ["target","post_cap","reply_cap","video_seconds"])v[k]=Number(v[k]||0);
        if(![10,15,30,45].includes(v.video_seconds))v.video_seconds=30;
        if((v.mode==="auto"||v.mode==="semi"||v.render)&&!confirm("确认启用所选自动操作和模型策略？自动回复、发布和付费生成将按勾选项执行。"))return;
        const saved=await req(x?"PUT":"POST","/accounts"+(x?"/"+x.id+"?version="+x.version:""),
          {...v,platform:x?.platform||v.platform,weekdays:f.getAll("weekdays").map(Number),assets,persona_photos});
        await reload(saved.id);notice("已保存账号");return;
      }
      case "mini":await req("POST","/accounts/"+a.id+"/mini-grant",v);break;
      case "bind":await req("POST","/accounts/"+a.id+"/bind",v);break;
      case "generate":{
        const targets=f.getAll("targets");if(!targets.length)throw Error("请选择账号");
        const btnEl=form.querySelector("button[type=submit]");
        const oldLabel=btnEl?btnEl.textContent:"";
        let sec=0;
        const tickMsg=()=>{
          sec+=1;
          notice("正在创作文案与素材（已等待 "+sec+" 秒，请勿重复点击）…",0);
          if(btnEl){btnEl.disabled=true;btnEl.textContent="生成中（"+sec+"s）…";}
        };
        notice("正在创作文案与素材，请等待模型返回…",0);
        if(btnEl){btnEl.disabled=true;btnEl.textContent="生成中…";}
        const iv=setInterval(tickMsg,1000);
        let r;
        try{
          r=await req("POST","/generate",{topic:v.topic,source:v.source,accounts:targets,due});
        }finally{
          clearInterval(iv);
          if(btnEl){btnEl.disabled=false;btnEl.textContent=oldLabel;}
        }
        const fail=r.results.filter(x=>x.error).map(x=>x.account+" · "+x.error);
        if(fail.length===r.results.length)throw Error(fail.join("，"));
        const notes=r.results.filter(x=>x.note).map(x=>x.note);
        tab="queue";day=filter="";
        await reload(targets[r.results.findIndex(x=>x.id)]);
        if(r.results.filter(x=>x.id).length>1)await compare(r.campaign);
        notice("已生成 "+(r.results.length-fail.length)+" 份待审稿。"+[...notes,...fail].join("；"), notes.length||fail.length?20000:7500);return;
      }
      case "write":{
        const j=job(edit);
        const content={title:v.title||"",text:v.text,script:v.script||"",assets:await upload(f,j?.assets),
                       source:j?.source||"",topic:j?.topic||"",due};
        if(j)await req("PUT","/jobs/"+j.id+"?revision="+j.revision,content);
        else await req("POST","/jobs",{account:a.id,kind:v.kind||"post",content});
        tab="queue";day=filter="";break;
      }
      case "watch":{
        const w={account:a.id,post:v.post,index:Number(v.index||0)};
        if(v.rows.trim())msg="导入 "+(await req("POST","/comments/import",{...w,rows:JSON.parse(v.rows)})).added+" 条";
        else await req("POST","/watches",w);
        break;
      }
      case "reply":await req("POST","/comments/"+form.dataset.id+"/reply",{text:v.text});msg="已加入待审核队列";break;
    }
    await reload();notice(msg);
  }

  async function click(b) {
    const {op,id}=b.dataset,j=job(id);
    switch(op){
      case "close":root.remove();return;
      case "refresh":return reload();
      case "compare":return compare(id);
      case "back":versions=[];return reload();
      case "one":day=filter="";return reload(j.account);
      case "tab":versions=[];tab=id;fresh=false;edit="";return render();
      case "add":fresh=true;return render();
      case "edit":edit=id;tab="create";return render();
      case "next":case "prev":week+=op==="next"?1:-1;day="";return render();
      case "all":week=0;day="";return render();
      case "day":day=day===id?"":id;return render();
      case "pause":
        if(!confirm(a.paused?"恢复此账号的运营策略？":"暂停并撤销尚未执行的排期授权？"))return;
        await req("PUT","/accounts/"+a.id+"?version="+a.version,{...config(a),paused:!a.paused});break;
      case "oauth":{
        const r=await req("POST","/accounts/"+a.id+"/authorize");
        location.assign(r.url);return;
      }
      case "probe":{
        notice("正在检测本地 VM 的 Chrome 登录态…");
        const r=await req("POST","/accounts/"+a.id+"/probe");
        const labels={ok:"已登录",login:"未登录（需要扫码）",no_tab:"Chrome 已运行，未打开抖音创作者中心",no_browser:"Chrome 未就绪或未开调试端口",captcha:"出现验证码",verify:"需要安全验证",rate_limit:"触发频繁限制",account_warning:"账号异常提示"};
        const who=[r.owner_name,r.owner].filter(Boolean).join(" / ");
        const match=r.state==="ok"?(r.matched?"，账号一致":"，⚠ 与已填账号标识不一致"):"";
        notice((labels[r.state]||r.state)+(who?"（"+who+"）":"")+match+(r.error?" · "+r.error:""));
        return;
      }
      case "open_login":{
        const r=await req("POST","/accounts/"+a.id+"/open-login");
        notice("已在本地 VM Chrome 打开创作者中心（"+(r.url||"creator.douyin.com")+"），请接管桌面扫码登录");
        return;
      }
      case "resume_guard":{
        await req("POST","/accounts/"+a.id+"/resume-guard");
        await reload();notice("已解除抖音浏览器风控暂停");return;
      }
      case "ideas":
        ideas=(await req("POST","/trends")).items;
        q("#socialTrends").innerHTML=ideas.map((x,i)=>btn("idea",x.title,i)).join("")||empty("暂无资讯");
        return;
      case "idea":
        q("[name=topic]").value=ideas[id].title;
        q("[name=source]").value=[ideas[id].source,ideas[id].line,ideas[id].url].filter(Boolean).join("\n");return;
      case "topic":case "pick":
        if(op==="topic"){tab="create";edit="";render()}
        q("[name=topic]").value=id||data.report.ranking[0]?.topic||"";
        if(!q("[name=topic]").value)notice("请先在账号设置中添加候选选题");return;
      case "approve":case "cancel":case "batch":{
        const items=(op==="batch"?Array.from(root.querySelectorAll("[name=selected]:checked"),x=>job(x.value)):[j])
          .map(({id,revision})=>({id,revision}));
        if(!items.length)throw Error("请选择待审核内容");
        const action=op==="cancel"?"cancel":"approve";
        if(!confirm((action==="cancel"?"取消":"授权按排期执行")+" "+items.length+" 条任务？"))return;
        const campaign=versions[0]?.campaign;
        await req("POST","/batch",{items,action});
        if(campaign){await reload();await compare(campaign);notice("已更新所选账号的排期");return}
        break;
      }
      case "run":case "check":await req("POST","/jobs/"+id+"/"+op);break;
      case "yes":case "no":{
        const evidence=prompt("已核实"+(op==="yes"?"成功":"失败")+"，填写回执链接、作品 ID 或核实依据");
        if(!evidence)return;
        await req("POST","/jobs/"+id+"/resolve",{revision:j.revision,published:op==="yes",evidence});break;
      }
      case "metrics":{
        const m={};
        for(const [k,t] of Object.entries(labels)){
          const v=prompt(t+"累计数（留空跳过）",j.metrics[k]??"");
          if(v===null)return;
          if(v.trim())m[k]=Number(v);
        }
        if(!Object.values(m).every(n=>Number.isSafeInteger(n)&&n>=0))throw Error("请输入非负整数");
        await req("PUT","/jobs/"+id+"/metrics",m);break;
      }
      case "copy":await navigator.clipboard.writeText([j.title,j.text].filter(Boolean).join("\n\n"));notice("已复制");return;
      case "remove":await req("DELETE","/watches/"+id);break;
      case "sync":await req("POST","/watches/"+id+"/sync");break;
      case "suggest":b.form.elements.text.value=(await req("POST","/comments/"+id+"/suggest")).suggestion;return;
      case "dismiss":await req("POST","/comments/"+id+"/dismiss");break;
    }
    await reload();
  }
  async function task(fn){
    if(busy)return;
    busy=true;root.setAttribute("aria-busy","true");
    try{await fn()}catch(err){notice(err.message||String(err),20000)}
    finally{busy=false;root.removeAttribute("aria-busy")}
  }
  return async(accountID="")=>{
    if(busy)return;
    if(root?.isConnected)root.remove();
    root=document.createElement("div");root.id="socialCenter";root.className="ops-overlay";
    root.innerHTML=`<div class="set"><div class="ops-top">${btn("close","‹ 返回")}<h2>自媒体运营中心</h2></div><div role="status">正在加载…</div></div>`;
    document.body.append(root);
    root.onclick=ev=>{const b=ev.target.closest("[data-op]");if(b){ev.preventDefault();task(()=>click(b))}};
    root.onsubmit=ev=>{ev.preventDefault();task(()=>send(ev.target))};
    root.onchange=ev=>{
      if(ev.target.name==="platform"){
        q("#socMachine").hidden=ev.target.value==="wechat";
        if(q("#socMachine").hidden)q("[name=machine]").value="";
        const dv=q("#socDouyinVideo");
        if(dv)dv.hidden=ev.target.value!=="douyin";
      }
      if(ev.target.id==="socialStatus"){filter=ev.target.value;render()}
      if(ev.target.id==="socialAccount")task(()=>{tab="home";filter=day="";return reload(ev.target.value)});
    };
    tab="home";edit=day=filter="";week=0; a=null;
    await task(()=>reload(accountID));
  };
})();
