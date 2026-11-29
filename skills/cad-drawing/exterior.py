#!/usr/bin/env python3
"""exterior: 室外装修施工图 (v3.9.98) - routing helpers and the dispatch sitework.py calls.

Two parametric job kinds live in their own modules (sitework.py only calls the functions below, so the interior
work on sitework.py merges cleanly):

  facade.py  外立面及门头装修 (route type "facade", prefix WL): frontage, storeys, parapet, finish zones (真石漆/外墙涂料/
             外墙砖/石材干挂/铝板/铝塑板/玻璃幕墙), doors and windows, 雨棚, 招牌/店招, entrance steps, demolition.
  yard.py    院子/庭院/车道/停车位/园路/围墙/花池 paving jobs WITHOUT a plaza (route type "site"): the plaza path
             (sitework._SiteGeom) is untouched for plaza jobs.

Pure stdlib, shared by the server (routing, brief) and the computer (spec generation) like sitework.py.
"""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

VERSION = "1.0"

# ============================================================================================ routing

# words that only a facade / shopfront job uses
FACADE_STRONG = re.compile(r"外立面|立面改造|立面翻新|外墙|门头|门脸|门楣|招牌|店招|幕墙|真石漆|氟碳漆|质感涂料|铝单板|铝板|铝塑板|"
                           r"干挂|发光字|灯箱|门窗改造|门窗更换|亮化")
# words a facade job uses but other jobs share (雨棚 is also a 车棚/构筑物 word, 台阶 a site word)
FACADE_WEAK = re.compile(r"雨棚|雨篷|地弹|玻璃门|卷帘门|推拉窗|平开窗|橱窗|落地窗|窗户|坡道|层高|女儿墙|沿街|商铺|门面")
# interior words that also appear in a facade brief (外立面 contains 立面, 门头装修 contains 装修 ...)
_SHARED_INTERIOR = re.compile(r"装修|门店|店面|立面|墙面")
_FLOOR_STRONG = re.compile(r"户型|房屋平面|原始结构图|室内平面|售楼")

# yard / courtyard words that sitework._SITE does not have (it already has 围墙/挡土墙/树池/路缘石/铺装/透水砖 ...)
YARD_ROUTE = re.compile(r"院子|庭院|院落|前院|后院|小院|车道|停车位|车位|园路|花池|花坛|汀步")
YARD_WORDS = re.compile(r"院子|庭院|院落|前院|后院|小院|入户|车道|停车位|车位|园路|花池|花坛|汀步|围墙|矮墙|挡土墙|树池|路缘石|侧石|"
                        r"透水砖|植草砖|透水铺装")
_PLAZA_WORDS = re.compile(r"广场|升旗台|旗台|旗杆|篮球场|球场")


def facade_vote(prompt: str, s: dict, floor: bool = False) -> bool:
    """True when a prompt is a 外立面/门头 job: at least one facade-only word, and the facade words outweigh the
    interior-only, site and structure words. s = sitework's per-type counts."""
    p = prompt or ""
    strong = len(FACADE_STRONG.findall(p))
    if not strong:
        return False
    if floor and (strong < 2 or _FLOOR_STRONG.search(p)):
        return False
    f = strong + 0.5 * len(FACADE_WEAK.findall(p))
    inner = s.get("interior", 0) - len(_SHARED_INTERIOR.findall(p))      # interior words about the inside only
    struct = s.get("structure", 0) - len(re.findall(r"雨棚|雨篷|钢结构", p))   # a canopy is part of a shopfront
    site = s.get("site", 0)
    return f >= max(1, inner + 0.5) and f >= struct and f + 1 >= site and not (site >= 3 and YARD_WORDS.search(p))


def yard_count(prompt: str) -> int:
    """extra site-route weight for yard words sitework._SITE does not list."""
    return len(YARD_ROUTE.findall(prompt or ""))


def is_yard(prompt: str, site: dict | None = None) -> bool:
    """a site job that is a yard / courtyard / driveway / path job and not a plaza job."""
    p = prompt or ""
    return bool(YARD_WORDS.search(p)) and not _PLAZA_WORDS.search(p)


def handles(job_type: str, site: dict, prompt: str) -> str | None:
    if job_type == "facade":
        return "facade"
    if job_type == "site" and is_yard(prompt, site):
        return "yard"
    return None


def _mod(kind):
    return importlib.import_module("facade" if kind == "facade" else "yard")


def kind_of(brief_or_site: dict) -> str | None:
    site = brief_or_site.get("site") if "site" in brief_or_site and isinstance(brief_or_site.get("site"), dict) else brief_or_site
    site = site or {}
    if site.get("facade"):
        return "facade"
    if site.get("yard"):
        return "yard"
    return None


# ============================================================================================ brief

def defaults(job_type: str, prompt: str, site: dict, facts: list, unknowns: list, derived: list, conflicts: list,
             project: str = "") -> str:
    """parse the user's words for the facade / yard model (site["facade"] / site["yard"]), fill every number the
    sheets need, list each assumption as a 待确认 unknown. -> the project name."""
    kind = handles(job_type, site, prompt)
    if not kind:
        return project

    def unknown(key, topic, q, assume, blocking=False, value=None):
        unknowns.append({"key": key, "topic": topic, "question": q, "assumption": assume, "blocking": blocking, "value": value})
    M = _mod(kind)
    model, fx = M.parse(prompt)
    facts.extend(fx)
    site[kind] = model
    M.defaults(model, unknown, derived, conflicts, site)
    return project or model.get("project") or ""


def quantities(brief: dict):
    kind = kind_of(brief)
    if not kind:
        return None
    return _mod(kind).quantities((brief.get("site") or {})[kind])


def plan_sheets(brief: dict):
    kind = kind_of(brief)
    if not kind:
        return None
    site = brief.get("site") or {}
    out = [dict(s) for s in _mod(kind).plan(site[kind])]
    prefix = "WL" if kind == "facade" else "JS"
    for i, s in enumerate(out):
        s["no"] = f"{prefix}-{i:02d}"
    return out


def requirements(brief: dict):
    kind = kind_of(brief)
    if not kind:
        return None
    req = _mod(kind).requirements((brief.get("site") or {})[kind])
    req.append({"sheet": "qty", "tag": "table", "min": 1, "what": "工程量表"})
    req.append({"sheet": "cover", "tag": "table", "min": 1, "what": "图纸目录表"})
    return req


def spec_from_brief(brief: dict):
    """the whole sheet_set for a facade / yard brief (None for every other brief: sitework draws those)."""
    kind = kind_of(brief)
    if not kind:
        return None
    M = _mod(kind)
    site = brief.get("site") or {}
    model = site[kind]
    sheets = plan_sheets(brief)
    G = M.Geom(model)
    qty = brief.get("quantities") or M.quantities(model)
    out = []
    for s in sheets:
        if s["key"] == "cover":
            body = cover(brief, sheets, M.cover_notes(model, brief))
        elif s["key"] == "qty":
            body = qty_sheet(brief, qty, M.qty_notes(model, brief))
        else:
            fn = getattr(G, "sheet_" + s["key"], None)
            body = fn() if fn else {"views": [], "todo": f"{s['title']}：按资料补画视图"}
        for v in body.get("views") or []:
            v["entities"] = split_holes(v.get("entities") or [])
        out.append({"no": s["no"], "key": s["key"], "title": s["title"], "paper": body.pop("paper", "A3"), **body})
    project = brief.get("project") if brief.get("project") not in (None, "", "施工图") else (model.get("project") or "施工图")
    return {"schema": "aiw-drawing/1", "kind": "sheet_set", "project": project,
            "source_note": brief.get("sources") or "", "job_type": brief.get("type"), "job_kind": kind, "brief": "cad/brief.json",
            "sheets": out, "requirements": requirements(brief), "quantities": qty,
            "assumptions": [f"{u.get('topic') or u['key']}：{u['assumption']}" for u in brief.get("unknowns") or [] if not u.get("blocking")],
            "conflicts": [c["what"] for c in brief.get("conflicts") or []]}


# ============================================================================================ shared sheets

_SPLIT_PATS = ("tile", "mortar", "earth", "concrete", "gravel", "stone", "grass", "solid")


def split_box(box, holes):
    """box minus hole boxes -> hole-free rectangles (vertical strips)."""
    xs = sorted({box[0], box[2]} | {min(max(v, box[0]), box[2]) for h in holes for v in (h[0], h[2])})
    out = []
    for a, b in zip(xs, xs[1:]):
        if b - a < 1:
            continue
        cuts = sorted((max(h[1], box[1]), min(h[3], box[3])) for h in holes
                      if h[0] < b - 0.5 and h[2] > a + 0.5 and h[3] > box[1] and h[1] < box[3])
        y = box[1]
        for c0, c1 in cuts:
            if c0 - y > 1:
                out.append([a, y, b, c0])
            y = max(y, c1)
        if box[3] - y > 1:
            out.append([a, y, b, box[3]])
    return out


def split_holes(ents):
    """a boxed hatch with holes -> one hatch per hole-free strip: the 精排 tint fills a hatch's whole outline, so a
    hole (a window in a wall finish, a foundation in the earth) would be tinted over. Tile grids keep their origin."""
    out = []
    for e in ents:
        if e.get("type") == "hatch" and e.get("box") and e.get("holes") and e.get("pattern") in _SPLIT_PATS:
            parts = split_box(e["box"], e["holes"])
            for k, b in enumerate(parts):
                d = dict(e, box=b)
                d.pop("holes", None)
                if e.get("pattern") == "tile" and "origin" not in e:
                    d["origin"] = [e["box"][0], e["box"][1]]
                if k:
                    d.pop("tag", None)
                out.append(d)
        else:
            out.append(e)
    return out

def cover(brief, sheets, notes) -> dict:
    rows = [[str(i + 1), s["no"], s["title"], "A3", ""] for i, s in enumerate(sheets)]
    if brief.get("conflicts"):
        notes = list(notes) + ["资料矛盾：" + "；".join(c["what"] for c in brief["conflicts"]) + "。"]
    assume = [f"{u.get('topic') or u['key']}：{u['assumption']}" for u in brief.get("unknowns") or [] if not u.get("blocking")]
    return {"table": {"title": "图纸目录", "cols": ["序号", "图号", "图名", "图幅", "备注"], "widths": [14, 26, 70, 16, 24], "rows": rows,
                      "at": "left"},
            "notes_title": "设计说明", "notes": notes, "notes2_title": "假定及待确认（施工前确认）", "notes2": assume,
            "layout": "cover"}


def r2(x):
    return round(float(x) + 1e-9, 2)


def qty_sheet(brief, qty, notes) -> dict:
    rows = []
    for i, r in enumerate(qty or [], 1):
        q = r.get("quote_qty")
        diff = "" if q is None else ("一致" if abs(q - r["qty"]) <= max(0.05 * r["qty"], 0.5) else f"差 {r2(q - r['qty'])}")
        rows.append([str(i), r["name"], r.get("spec", ""), r["unit"], r.get("calc", ""), f"{r['qty']:g}",
                     "—" if q is None else f"{q:g}", diff or ("未提供报价" if q is None else "")])
    return {"table": {"title": "工程量表（图纸计算，与报价对照）", "cols": ["序号", "项目", "做法/规格", "单位", "计算式", "工程量", "报价量", "对照"],
                      "widths": [12, 34, 92, 12, 68, 20, 18, 24], "rows": rows, "at": "left", "tag": "table"},
            "notes": list(notes) + (["未提供报价/清单：报价量一栏留空，供报价核对。"] if not brief.get("quote") else [])}


# ============================================================================================ text helpers (shared)

CN = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
NUM = r"(\d+(?:\.\d+)?)"
UNIT = r"\s*(mm|毫米|cm|厘米|m|米)?"
DIMS = re.compile(NUM + UNIT + r"\s*[×xX*＊]\s*" + NUM + UNIT)


def cnum(s) -> float | None:
    if s is None:
        return None
    s = str(s).strip()
    try:
        return float(s)
    except ValueError:
        pass
    if s and all(ch in CN for ch in s):
        if s == "十":
            return 10.0
        if s.startswith("十"):
            return 10.0 + CN.get(s[1:], 0)
        if "十" in s:
            a, b = s.split("十", 1)
            return CN[a] * 10 + (CN.get(b, 0) if b else 0)
        return float(CN[s[0]])
    return None


def mm(v, unit=None) -> float:
    v = float(v)
    u = (unit or "").lower()
    if u in ("mm", "毫米"):
        return v
    if u in ("cm", "厘米"):
        return v * 10
    if u in ("m", "米"):
        return v * 1000
    return v * 1000 if v < 100 else v      # bare numbers: < 100 are metres, otherwise millimetres


def dims_in(s: str):
    """first W×H in s -> (W, H) mm or None."""
    m = DIMS.search(s or "")
    if not m:
        return None
    a, ua, b, ub = m.group(1), m.group(2), m.group(3), m.group(4)
    u = ua or ub
    return round(mm(a, ua or u)), round(mm(b, ub or u)), m


def clean(prompt: str) -> str:
    t = re.sub(r"【[^】]*】", " ", prompt or "")
    return t.split("附件（", 1)[0]


def window(t: str, start: int, stop_words: str, span: int = 60) -> str:
    """the text after a keyword, up to the next element keyword / sentence end (the clause about that element)."""
    seg = t[start:start + span]
    m = re.search(stop_words, seg[2:])
    if m:
        seg = seg[:m.start() + 2]
    m = re.search(r"[。；;\n]", seg)
    if m:
        seg = seg[:m.start()]
    return seg


def length_after(s: str, words: str):
    """'出挑 1.2 米' -> 1200 (the number right after one of the words)."""
    m = re.search(r"(?:" + words + r")\s*(?:约|为|是|：|:)?\s*" + NUM + UNIT, s or "")
    if not m:
        return None, None
    return round(mm(m.group(1), m.group(2))), m
