"""Xiaohongshu viral-post radar, structural blueprint extractor, and multi-format / multi-style creative planner."""
import asyncio
import json
import logging
import re
import time
import uuid

from .research import research_topic

log = logging.getLogger("aiw.social.viral")

XHS_FORMATS = {
    "auto": "智能多形式轮换（图文为主·偶尔视频）",
    "photo_story": "全图实景组图（3–4张沉浸摄影）",
    "text_card": "全文字大字报 / 备忘录（高冲击纯排版）",
    "carousel_guide": "多图干货卡片（封面+重点拆解）",
    "diary_note": "极简氛围单图 + 走心长文",
    "short_video": "偶尔口播短视频（20秒·低频穿插）",
}

XHS_STYLES = {
    "auto": "智能匹配（有爆款则真复刻原画风，否则多风格轮换）",
    "viral_clone": "真·复刻原爆款画风与结构（AI 看图直出同款）",
    "apple_memo": "苹果备忘录极简风",
    "magazine_ink": "静奢报刊杂志风",
    "obsidian_gold": "黑金高净值质感风",
    "cobalt_bauhaus": "克莱因蓝包豪斯风",
    "film_diary": "胶片电影日记风",
    "warm_editorial": "暖米手账画册风",
}

VALID_FORMATS = ("photo_story", "text_card", "carousel_guide", "diary_note", "short_video")
VALID_STYLES = ("apple_memo", "magazine_ink", "obsidian_gold", "cobalt_bauhaus", "film_diary", "warm_editorial")
ALL_XHS_STYLES = ("viral_clone",) + VALID_STYLES


def viral_tier_of(likes: int, collects: int = 0) -> str:
    score = max(int(likes or 0), int(collects or 0))
    if score >= 1000:
        return "千赞爆款"
    if score >= 300:
        return "高赞爆款"
    if score >= 100:
        return "百赞热帖"
    return "低赞参考（建议换更宽热词）"

# Style affinities per format so auto-selected combinations always look intentional and high-taste
FORMAT_STYLE_POOL: dict[str, tuple[str, ...]] = {
    "photo_story": ("film_diary", "magazine_ink", "obsidian_gold", "warm_editorial"),
    "text_card": ("apple_memo", "obsidian_gold", "magazine_ink", "cobalt_bauhaus"),
    "carousel_guide": ("cobalt_bauhaus", "magazine_ink", "obsidian_gold", "warm_editorial", "apple_memo"),
    "diary_note": ("film_diary", "magazine_ink", "warm_editorial", "obsidian_gold"),
    "short_video": ("editorial", "cinema", "magazine", "gallery", "minimal"),
}

_KV_PREFIX = "social_viral_refs:"


def list_viral_refs(store, aid: str) -> list[dict]:
    items = store.kv_get(_KV_PREFIX + aid) or []
    return items if isinstance(items, list) else []


def save_viral_refs(store, aid: str, refs: list[dict]) -> list[dict]:
    trimmed = refs[:15]
    store.kv_set(_KV_PREFIX + aid, trimmed)
    return trimmed


def get_viral_ref(store, aid: str, vid: str) -> dict | None:
    if not vid:
        return None
    for item in list_viral_refs(store, aid):
        if item.get("id") == vid:
            return item
    return None


def delete_viral_ref(store, aid: str, vid: str) -> bool:
    refs = list_viral_refs(store, aid)
    kept = [r for r in refs if r.get("id") != vid]
    if len(kept) == len(refs):
        return False
    save_viral_refs(store, aid, kept)
    return True


def mark_viral_used(store, aid: str, vid: str) -> None:
    if not vid:
        return
    refs = list_viral_refs(store, aid)
    changed = False
    now = time.time()
    for r in refs:
        if r.get("id") == vid:
            r["used_count"] = int(r.get("used_count") or 0) + 1
            r["last_used_at"] = now
            changed = True
            break
    if changed:
        save_viral_refs(store, aid, refs)


def pick_xhs_format(
    requested: str,
    *,
    topic: str = "",
    recent_formats: list[str] | None = None,
    has_video_studio: bool = False,
    viral_ref: dict | None = None,
) -> str:
    """Choose a diverse Xiaohongshu post format:
    - Never repeat the previous post's format in auto mode;
    - Keep `short_video` strictly low-frequency (never within 5 posts of a previous video, and only when studio is ready);
    - Respect viral_ref's format when remixing a viral post (subject to video throttle if not manually requested)."""
    if requested in VALID_FORMATS:
        return requested
    recent = [f for f in (recent_formats or []) if f in VALID_FORMATS]
    video_allowed = has_video_studio and ("short_video" not in recent[:5]) and len(recent) >= 3

    # If remixing a viral blueprint, adopt its proven format (unless it's video and throttled)
    if viral_ref and viral_ref.get("format") in VALID_FORMATS:
        vf = viral_ref["format"]
        if vf != "short_video" or video_allowed:
            return vf

    text = topic or ""
    # Topic-aware preference order: prioritize pure photo_story, unboxed text_card, and diary_note over checklists
    if re.search(r"清单|攻略|步骤|流程|时间线|避坑|怎么选|对比|开户|体检", text):
        pool = ["text_card", "photo_story", "carousel_guide", "diary_note"]
    elif re.search(r"随笔|故事|见闻|生活|成本|日常|双城|中环|体验|感受|聊聊|思考", text):
        pool = ["photo_story", "diary_note", "text_card", "carousel_guide"]
    elif re.search(r"风险|规划|长期|思路|误区|为什么|真话|底层|区别|逻辑|储蓄|多币种", text):
        pool = ["text_card", "diary_note", "photo_story", "carousel_guide"]
    else:
        pool = ["photo_story", "text_card", "diary_note", "carousel_guide"]

    # Occasionally weave in a short talking-head video (~1 in 6-7 posts) ONLY when video_allowed and topic suits speech
    if video_allowed and len(recent) >= 5 and re.search(r"避坑|为什么|真话|误区|对比|体验|故事|聊聊", text):
        # Place short_video as candidate only if the last 5 posts were all non-video
        if all(f != "short_video" for f in recent[:5]):
            return "short_video"

    # Strongly avoid repeating the last 2 posts' formats so the feed looks rich and organic
    for cand in pool:
        if cand not in recent[:2]:
            return cand
    for cand in pool:
        if cand != (recent[0] if recent else ""):
            return cand
    return pool[0]


def pick_xhs_style(
    requested: str,
    *,
    fmt: str = "carousel_guide",
    recent_styles: list[str] | None = None,
    viral_ref: dict | None = None,
) -> str:
    """Choose a distinct visual style:
    - When remixing a viral post with a real cover image (`ref_cover_asset`) and `requested` is auto/viral_clone,
      default to TRUE `viral_clone` (AI-native visual replication of the original viral post, NOT a hardcoded preset)!
    - Otherwise pick from the 6 unboxed preset styles without repeating recent posts."""
    if fmt == "short_video":
        from .content import pick_video_style
        return pick_video_style(requested if requested not in ("auto", "viral_clone") else "auto", recent_styles=recent_styles)
    if requested == "viral_clone":
        if viral_ref and viral_ref.get("ref_cover_asset"):
            return "viral_clone"
    if requested in VALID_STYLES:
        return requested
    if requested == "auto" and viral_ref and viral_ref.get("ref_cover_asset"):
        if (viral_ref.get("render_mode") or "ai_native_clone") != "pure_memo_clone":
            return "viral_clone"
    recent = [s for s in (recent_styles or []) if s in VALID_STYLES]
    if viral_ref and viral_ref.get("visual_style") in VALID_STYLES:
        vs = viral_ref["visual_style"]
        if vs != (recent[0] if recent else ""):
            return vs
    pool = list(FORMAT_STYLE_POOL.get(fmt) or VALID_STYLES)
    for cand in pool:
        if cand not in recent[:2]:
            return cand
    for cand in VALID_STYLES:
        if cand not in recent[:2]:
            return cand
    return pool[0]


def pick_unused_viral_ref(store, aid: str, *, topic: str = "", recent_formats: list[str] | None = None) -> dict | None:
    """Pick the freshest high-signal viral blueprint whose format wasn't just used, for automatic style learning."""
    refs = list_viral_refs(store, aid)
    if not refs:
        return None
    last_fmt = (recent_formats or [""])[0]
    topic_tokens = set(re.findall(r"[\u4e00-\u9fff]{2,4}", topic or ""))
    scored: list[tuple[float, dict]] = []
    for r in refs:
        used = int(r.get("used_count") or 0)
        if used >= 2:
            continue
        score = 10.0 - used * 5.0
        if r.get("format") and r.get("format") != last_fmt:
            score += 3.0
        if r.get("format") == "short_video":
            score -= 4.0  # keep video frequency low
        hay = f"{r.get('keyword', '')} {r.get('ref_title', '')} {r.get('suggested_topic', '')}"
        overlap = sum(1 for tok in topic_tokens if tok in hay)
        score += min(6.0, overlap * 2.0)
        score += min(3.0, (int(r.get("likes") or 0) / 500.0))
        scored.append((score, r))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[0][1]


def _pick_scan_keyword(store, a: dict, keyword: str = "", topic: str = "") -> str:
    from .. import xhs as _xhs
    if (keyword or "").strip():
        return keyword.strip()[:24]
    if (topic or "").strip():
        # Extract compact 4-10 char Chinese search phrase from topic
        parts = re.split(r"[｜|：:，,、？?！!\s]+", topic.strip())
        for p in parts:
            p = p.strip()
            if 3 <= len(p) <= 14 and not _xhs.OFF_TOPIC_KW_RE.search(p):
                return p
    xs = _xhs.settings(store)
    kws = [str(k).strip() for k in (xs.get("keywords") or []) if str(k).strip() and not _xhs.OFF_TOPIC_KW_RE.search(str(k))]
    if kws:
        # Rotate through account's hot vertical keywords based on existing viral refs
        existing_kws = [r.get("keyword") for r in list_viral_refs(store, a["id"])[:6]]
        for k in kws:
            if k not in existing_kws:
                return k
        return kws[0]
    first_topic = ((a.get("topics") or "").splitlines() or ["香港生活"])[0].strip()
    return first_topic[:14] or "香港生活"


async def _download_cover_image(url: str) -> bytes:
    """Download a Xiaohongshu cover image with proper Referer so we can save it locally and feed it to Vision/Nano Banana."""
    if not url or not url.startswith("http"):
        return b""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=True) as client:
            r = await client.get(url, headers={
                "Referer": "https://www.xiaohongshu.com/",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            })
            if r.status_code == 200 and len(r.content) > 1500:
                return r.content
    except Exception as e:
        log.warning("viral cover download failed (%s): %s", url[:60], type(e).__name__)
    return b""


async def _vision_analyze_cover(llm, cover_bytes: bytes, title: str) -> str:
    """Ask our Vision LLM to actually LOOK at the viral post's real cover image and describe its visual DNA."""
    if not cover_bytes:
        return ""
    import base64
    b64 = base64.b64encode(cover_bytes).decode("ascii")
    sys_prompt = (
        "你是资深小红书视觉总监。请仔细观察这张真实小红书爆款笔记的封面图，用 90–160 字精准描述它的真实视觉风格，"
        "供后续 AI 生图/排版忠实复刻其画风（不要抄文字，只描述视觉特征）：\n"
        "1. 画面类型（纯手机随手实拍 / 实景图+大字花字 / 苹果备忘录白底文字 / 纯色大字报 / 拼图对比 / 手绘流程图 / 表格截图）；\n"
        "2. 配色与光影氛围（底色、主色调、明暗、自然光还是高饱和撞色）；\n"
        "3. 文字排版位置与字体气质（居中大字、顶部色块、底部字幕、手写感还是粗黑体、有无荧光高亮或贴纸箭头）；\n"
        "4. 这张封面在信息流里第一眼抓人的核心视觉原因。"
    )
    try:
        desc = await asyncio.wait_for(
            llm("chat").describe(sys_prompt, f"这篇帖子的标题是《{title}》，请拆解这张封面图的真实视觉风格：", b64, 420),
            35,
        )
        return (desc or "").strip()[:360]
    except Exception as e:
        log.warning("viral vision describe skipped: %s", type(e).__name__)
        return ""


async def _scrape_live_xhs_top_notes(store, sessions, a: dict, kw: str, limit: int = 3) -> tuple[list[dict], str]:
    """Safely search Xiaohongshu Web via local VM 9222 Chrome CDP using `viral_feed` (sorted by 最多点赞!)
    and open top high-like viral notes. Gracefully returns ([], reason) when VM is busy, paused, or not logged in."""
    from .. import xhs as _xhs
    mid = a.get("machine") or _xhs.machine_of(store)
    if not mid:
        return [], "未绑定本地 VM 电脑，已改用全网热点检索"
    if _xhs.pause_state(store):
        return [], "小红书处于安全暂停期，已改用全网热点检索"
    if sessions.busy_session(mid):
        return [], "本地 VM 正在执行其他任务，已改用全网热点检索"
    computer = sessions.computer(mid)
    feed = await _xhs.probe(computer, "viral_feed", kw, timeout=40)
    st = feed.get("state") or _xhs.classify(feed)
    if st in _xhs.WARN_KINDS:
        await _xhs.trigger_pause(store, None, st, "viral scan warning", feed.get("url", ""), sessions=sessions)
        return [], f"小红书主站触发{st}，已立即停止抓取并改用全网检索"
    if not feed.get("ok") or st != "ok":
        return [], "小红书主站未登录或加载超时，已改用全网热点检索"
    sort_applied = feed.get("sort_applied") or "default"
    items = [it for it in (feed.get("items") or []) if it.get("title") and it.get("url")]
    if not items:
        return [], "小红书搜索暂未返回卡片，已改用全网热点检索"
    # Filter off-topic & rank strictly by real engagement (likes_num descending, keeping video ratio low)
    filtered = [it for it in items if not _xhs.OFF_TOPIC_KW_RE.search(it.get("title") or "")]
    candidates = filtered or items
    # Strongly prioritize true viral posts (likes_num >= 200), while keeping image notes ahead of video when likes are comparable
    candidates.sort(key=lambda x: (1 if int(x.get("likes_num") or 0) >= 200 else 0, int(x.get("likes_num") or 0)), reverse=True)
    picked: list[dict] = []
    vids = 0
    for it in candidates:
        if it.get("is_video"):
            if vids >= 1 or len(picked) < max(1, limit - 1):
                continue
            vids += 1
        picked.append(it)
        if len(picked) >= limit:
            break
    if len(picked) < limit:
        for it in candidates:
            if it not in picked:
                picked.append(it)
            if len(picked) >= limit:
                break

    detailed: list[dict] = []
    for it in picked[:limit]:
        try:
            snap = await _xhs.probe(computer, "nav_main", it["url"], timeout=22)
        except Exception:
            continue
        sst = snap.get("state") or _xhs.classify(snap)
        if sst in _xhs.WARN_KINDS:
            await _xhs.trigger_pause(store, None, sst, "viral open warning", snap.get("url", ""), sessions=sessions)
            break
        if not snap.get("ok") or sst != "ok":
            likes_v = int(it.get("likes_num") or 0)
            detailed.append({
                "title": it.get("title", ""),
                "author": it.get("author", ""),
                "url": it.get("url", ""),
                "likes": likes_v,
                "collects": 0,
                "comments_count": 0,
                "viral_tier": viral_tier_of(likes_v, 0),
                "sort_applied": sort_applied,
                "media_type": "video" if it.get("is_video") else "image",
                "image_count": 0,
                "cover_url": it.get("cover_url") or "",
                "slide_urls": [],
                "description": "",
                "top_comments": [],
            })
            continue
        likes_v = max(int(snap.get("note_likes") or 0), int(it.get("likes_num") or 0))
        coll_v = int(snap.get("note_collects") or 0)
        detailed.append({
            "title": (snap.get("note_title") or it.get("title") or "").strip()[:100],
            "author": (snap.get("author_name") or it.get("author") or "").strip()[:50],
            "url": snap.get("url") or it.get("url") or "",
            "likes": likes_v,
            "collects": coll_v,
            "comments_count": int(snap.get("note_comments_count") or 0),
            "viral_tier": viral_tier_of(likes_v, coll_v),
            "sort_applied": sort_applied,
            "media_type": snap.get("media_type") or ("video" if it.get("is_video") else "image"),
            "image_count": int(snap.get("image_count") or 0),
            "cover_url": snap.get("cover_url") or it.get("cover_url") or "",
            "slide_urls": list(snap.get("slide_urls") or [])[:4],
            "description": (snap.get("description") or "").strip()[:1500],
            "top_comments": [
                str(c.get("content") or "").strip()[:120]
                for c in (snap.get("visible_comments") or [])[:8]
                if str(c.get("content") or "").strip()
            ],
        })
        await asyncio.sleep(0.8)
    max_likes = max((d["likes"] for d in detailed), default=0)
    sort_tag = "（已按「最多点赞」排序）" if sort_applied == "最多点赞" else "（默认排序）"
    warn_low = "；该细分词最高赞偏低，建议下次换更宽泛的大词（如「香港体检」「香港银行卡」「香港留学」）抓千赞大爆款" if max_likes < 100 else ""
    return detailed, f"已从本地 VM 小红书主站抓取「{kw}」热帖 {len(detailed)} 篇{sort_tag}，最高 {max_likes} 赞{warn_low}"


async def scan_xhs_viral_notes(
    store,
    sessions,
    secrets,
    llm,
    a: dict,
    *,
    keyword: str = "",
    topic: str = "",
    limit: int = 3,
    lib=None,
) -> dict:
    """Scrape top trending Xiaohongshu posts (sorted by 最多点赞), download real cover images,
    analyze their REAL visual style via Vision LLM, and save reusable viral blueprints."""
    kw = _pick_scan_keyword(store, a, keyword=keyword, topic=topic)
    notes, source_note = await _scrape_live_xhs_top_notes(store, sessions, a, kw, limit=max(1, min(limit, 4)))
    source_kind = "xhs_live" if notes else "web_trend"
    web_summary = ""
    if not notes:
        try:
            res = await asyncio.wait_for(
                research_topic(llm, store, secrets, f"小红书 高赞 爆款 笔记 {kw} 标题 形式 评论痛点", "xhs", a.get("persona") or "", ""),
                30,
            )
            web_summary = res.get("summary") or ""
        except Exception as e:
            log.warning("viral web fallback failed: %s", type(e).__name__)
        if not web_summary:
            raise ValueError(f"未能抓取到「{kw}」的热门帖子（{source_note}），请确认本地 VM Chrome 已登录小红书主站或稍后重试")

    # Download each viral post's real cover image locally & inspect it with our Vision LLM!
    for n in notes:
        cov_url = n.get("cover_url") or ((n.get("slide_urls") or [""])[0])
        raw_img = await _download_cover_image(cov_url)
        n["ref_cover_asset"] = ""
        n["vision_cover_analysis"] = ""
        if raw_img:
            if lib is not None:
                try:
                    n["ref_cover_asset"] = await asyncio.to_thread(lib.save, raw_img, False)
                except Exception:
                    pass
            n["vision_cover_analysis"] = await _vision_analyze_cover(llm, raw_img, n.get("title") or kw)

    system = (
        "你是顶级小红书爆款内容拆解师兼视觉创意总监。你的核心任务是结合【原热帖真实文案】与【Vision 看图拆解出的原封面真实画风】，"
        "提炼成可忠实复刻的**爆款风格蓝图**，帮助账号做出「结构与视觉气质高度神似原爆款、但 100% 原创属于我们题材」的新帖。\n"
        "重要规则：\n"
        "1. 必须如实判断原爆款的真实视觉与内容形态，归类为 5 种形式之一：`photo_story`（全图实拍组图）、`text_card`（全文字备忘录/大字报）、"
        "`diary_note`（极简单图+长文）、`carousel_guide`（多图攻略/对比拆解）、`short_video`（口播短视频，克制低频）。\n"
        "2. 必须判断后续制作时应走哪种真实视觉渲染路线 `render_mode`：\n"
        "   - `ai_native_clone`（默认主力）：直接把原爆款封面图作为视觉参考喂给生图模型，让 AI 原生复刻原帖的真实构图、配色、质感与排版氛围（绝不套死固定模板！）；\n"
        "   - `pure_photo_clone`：原帖就是纯生活实拍图/单图无文字，直接生成同色调同氛围的纯实景摄影图（零文字遮挡）；\n"
        "   - `pure_memo_clone`：原帖本身就是苹果备忘录白底纯文字或纯色大字报，用高保真无框纯文字排版复刻。\n"
        "3. `visual_style` 仍给一个兜底预设标签（`apple_memo` / `magazine_ink` / `obsidian_gold` / `cobalt_bauhaus` / `film_diary` / `warm_editorial`），仅用于无参考图或用户手动切预设时兜底。\n"
        "4. `visual_blueprint` 必须基于 Vision 看到的真实封面特征，写出 50–110 字的具体视觉复刻指令。\n"
        "5. `adaptation_guide` 写出如何复刻原爆款的标题钩子、页面数与结构节奏、正文口吻与评论触发点，100% 原创套用到我方题材（双城生活/香港医疗教育/银行开户/家庭长期规划，正面合规、绝不抄袭、绝不生硬塞无关酒店或机场）。\n"
        '仅输出严格 JSON 对象：{"blueprints":[{"ref_title":"原热帖标题","ref_author":"作者","ref_url":"链接","likes":1200,"collects":400,'
        '"media_type":"image","image_count":4,"format":"photo_story","visual_style":"film_diary","render_mode":"ai_native_clone",'
        '"visual_blueprint":"基于真实封面的具体视觉复刻指令（50-110字）",'
        '"why_viral":"为什么爆（情绪/反差/信息密度/视觉特征）","hook_formula":"标题与首图钩子公式",'
        '"layout_structure":"原帖真实页数与逐页结构节奏","tone_rhythm":"正文口吻与评论触发点",'
        '"adaptation_guide":"套用到我们题材的原创复刻打法（80-160字）","suggested_topic":"推荐原创选题"}]}'
    )
    payload = {
        "搜索词": kw,
        "我方账号名称": a.get("name", ""),
        "我方账号定位": (a.get("persona") or "")[:400],
        "我方长期目标": (a.get("goal") or "")[:400],
        "抓取到的真实高赞热帖（含Vision看图结果）": [
            {
                "title": n.get("title", ""),
                "author": n.get("author", ""),
                "url": n.get("url", ""),
                "likes": n.get("likes", 0),
                "collects": n.get("collects", 0),
                "viral_tier": n.get("viral_tier", ""),
                "media_type": n.get("media_type", "image"),
                "image_count": n.get("image_count", 0),
                "vision_cover_analysis": (n.get("vision_cover_analysis") or "")[:240],
                "description": (n.get("description") or "")[:700],
                "top_comments": (n.get("top_comments") or [])[:5],
            }
            for n in notes
        ],
        "全网热点检索补充": web_summary[:2500],
    }
    log.info("viral_scan %s: %d notes scraped (%s), covers=%d, vision=%d",
             kw, len(notes), source_note,
             sum(1 for n in notes if n.get("ref_cover_asset")),
             sum(1 for n in notes if n.get("vision_cover_analysis")))
    raw = await asyncio.wait_for(llm("chat").complete(system, json.dumps(payload, ensure_ascii=False), 4800), 110)
    try:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip(), flags=re.I)
        start = cleaned.index("{")
        end = cleaned.rindex("}") + 1
        obj = json.loads(cleaned[start:end])
        raw_bps = obj.get("blueprints") or []
        if not isinstance(raw_bps, list) or not raw_bps:
            raise ValueError("empty blueprints")
    except Exception as e:
        log.warning("viral_scan JSON parse failed (%s): raw_len=%d tail=%r", e, len(raw or ""), (raw or "")[-220:])
        raise ValueError("爆款拆解模型输出格式异常，请稍后重试")

    now = time.time()
    new_refs: list[dict] = []
    for idx, bp in enumerate(raw_bps[:4]):
        if not isinstance(bp, dict):
            continue
        fmt = str(bp.get("format") or "").strip()
        if fmt not in VALID_FORMATS:
            fmt = "photo_story" if idx % 2 == 0 else "text_card"
        vst = str(bp.get("visual_style") or "").strip()
        if vst not in VALID_STYLES:
            vst = pick_xhs_style("auto", fmt=fmt)
        rmode = str(bp.get("render_mode") or "").strip()
        if rmode not in ("ai_native_clone", "pure_photo_clone", "pure_memo_clone"):
            rmode = "pure_memo_clone" if fmt == "text_card" else ("pure_photo_clone" if fmt in ("photo_story", "diary_note") else "ai_native_clone")
        src_note = notes[idx] if idx < len(notes) else {}
        likes_v = int(bp.get("likes") or src_note.get("likes") or 0)
        coll_v = int(bp.get("collects") or src_note.get("collects") or 0)
        ref = {
            "id": uuid.uuid4().hex[:12],
            "source": source_kind,
            "keyword": kw,
            "ref_title": str(bp.get("ref_title") or src_note.get("title") or kw).strip()[:90],
            "ref_author": str(bp.get("ref_author") or src_note.get("author") or "").strip()[:40],
            "ref_url": str(src_note.get("url") or bp.get("ref_url") or "").strip()[:400],
            "ref_cover_asset": str(src_note.get("ref_cover_asset") or "").strip(),
            "likes": likes_v,
            "collects": coll_v,
            "viral_tier": src_note.get("viral_tier") or viral_tier_of(likes_v, coll_v),
            "sort_applied": src_note.get("sort_applied") or "default",
            "media_type": str(bp.get("media_type") or src_note.get("media_type") or "image")[:12],
            "image_count": int(bp.get("image_count") or src_note.get("image_count") or 0),
            "format": fmt,
            "visual_style": vst,
            "render_mode": rmode,
            "vision_cover_analysis": str(src_note.get("vision_cover_analysis") or "").strip()[:360],
            "visual_blueprint": str(bp.get("visual_blueprint") or src_note.get("vision_cover_analysis") or "").strip()[:260],
            "why_viral": str(bp.get("why_viral") or "").strip()[:260],
            "hook_formula": str(bp.get("hook_formula") or "").strip()[:220],
            "layout_structure": str(bp.get("layout_structure") or "").strip()[:260],
            "tone_rhythm": str(bp.get("tone_rhythm") or "").strip()[:240],
            "adaptation_guide": str(bp.get("adaptation_guide") or "").strip()[:360],
            "suggested_topic": str(bp.get("suggested_topic") or "").strip()[:120],
            "created_at": now,
            "used_count": 0,
            "last_used_at": 0,
        }
        new_refs.append(ref)

    existing = list_viral_refs(store, a["id"])
    seen_titles = {"".join((r.get("ref_title") or "").split()).casefold() for r in new_refs}
    merged = new_refs + [
        r for r in existing
        if "".join((r.get("ref_title") or "").split()).casefold() not in seen_titles
    ]
    saved = save_viral_refs(store, a["id"], merged)
    return {
        "keyword": kw,
        "source": source_kind,
        "source_note": source_note,
        "added": new_refs,
        "total": len(saved),
        "refs": saved,
    }
