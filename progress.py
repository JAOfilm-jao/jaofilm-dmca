"""每條盜版連結一張卡（2026-12-11，Wilson：「一下主機商一下 Cloudflare 一下 Google，搞得我很混亂」）。

一張卡固定三格：
  網頁本身  寄給誰（主機商／平台／Cloudflare／X）由工具決定，這裡只看走到哪、在等什麼
  Google    filings 表（search_removal）
  Bing      filings 表
每格算出「步驟」和「下一步、哪一天」，規則跟工具本身一樣，只是攤開：
  寄信 30 天沒下架 → 改只送搜尋；Google 每週一讀報表、30 天沒結果算逾期；Bing 每週一查案件頁；
  被拒一次換說法重送、兩次放棄。
時間軸來自 tracker.events；backfill() 把舊資料補進去（可重跑，不會重複）。
"""
import re
from datetime import date, timedelta
from pathlib import Path

import tracker
import filing

HERE = Path(__file__).parent
WAIT_DAYS = filing.SEARCH_ONLY_AFTER_DAYS          # 寄信等幾天沒下架就改只送搜尋（30）
GOOGLE_OVERDUE = 30
TERMINAL = ("approved", "gone", "gave_up")
OK, NOW, ME, TODO, OFF = "ok", "now", "me", "todo", "off"   # 綠：做完／框：自動在等／橘：要你／灰：還沒到／淡：不適用


def next_monday(today=None):
    t = today or date.today()
    return t + timedelta(days=(7 - t.weekday()) % 7 or 7)


def md(d):
    if isinstance(d, str):
        d = date.fromisoformat(d[:10])
    return f"{d.month}/{d.day}"


# ── 舊資料補回時間軸 ────────────────────────────────────────────────────────────

NOTICE_KIND = {"host": "寄信給主機商", "cloudflare": "寄信給 Cloudflare", "platform": "寄信給平台"}


def backfill():
    """從案件、filings、寄信紀錄補時間軸。重跑不會重複（同案同格同天同句只記一次）。"""
    import mailer
    cases = [dict(r) for r in tracker.query("SELECT * FROM cases")]
    n0 = len(tracker.events())
    for c in cases:
        cid = c["id"]
        if c["date_found"]:
            tracker.add_event(cid, "page", "發現", c["date_found"][:10])
        note = (c["notes"] or "").strip()
        if note:
            m = re.search(r"(20\d\d-\d\d-\d\d)", note)
            tracker.add_event(cid, "page", note, (m.group(1) if m else c["date_submitted"] or c["date_found"] or "")[:10] or None)
        if c["twitter_report_id"]:
            tracker.add_event(cid, "page", f"X 表單已送（編號 {c['twitter_report_id']}）", (c["date_submitted"] or "")[:10] or None)
        if c["status"] == "removed" and c["date_removed"]:
            tracker.add_event(cid, "page", "確認下架", c["date_removed"][:10])
    # 寄信紀錄：notices/日期_網域_種類.txt，寄過的才算
    by_domain = {}
    for c in cases:
        by_domain.setdefault(c["domain"], []).append(c)
    for f in sorted((HERE / "notices").glob("*.txt")):
        m = re.match(r"(20\d\d-\d\d-\d\d)_(.+?)_(host|cloudflare|platform)", f.stem)
        if not m or not mailer.already_sent(f):
            continue
        day, dom, kind = m.group(1), m.group(2).replace("_", "."), m.group(3)
        for c in by_domain.get(dom, []):
            if c["status"] == "ignored" or (c["date_found"] or "")[:10] > day:
                continue
            same_day = [e for e in tracker.events(c["id"]) if e["day"] == day and e["lane"] == "page"]
            if kind == "cloudflare" and any("Cloudflare" in e["text"] for e in same_day):
                continue
            tracker.add_event(c["id"], "page", NOTICE_KIND[kind], day)
    # 搜尋引擎
    case_by_id = {c["id"]: c for c in cases}
    for r in tracker.query("SELECT * FROM filings"):
        r = dict(r)
        c = case_by_id.get(r["case_id"]) or {}
        lane = r["engine"]
        old = c.get("google_report_id")
        import search_removal as sr
        tag = sr.url_tag(r["case_id"], r["url"])
        if lane == "google" and c.get("google_pasted") and old and r["ticket"] != old:
            tracker.add_event(r["case_id"], lane, f"{tag}6 月送了報表 {old}，但報表裡沒有這條網址，等於沒送到", c["google_pasted"][:10])
        if r["sent_date"]:
            tracker.add_event(r["case_id"], lane, f"{tag}送出{'（編號 ' + r['ticket'] + '）' if r['ticket'] else ''}", r["sent_date"])
        if r["state"] != "sent" and r["state_date"] and (r["state"] != "queued" or r["note"]):
            tracker.add_event(r["case_id"], lane, tag + (r["note"] or sr.STATE_TEXT.get(r["state"], r["state"])), r["state_date"])
    return len(tracker.events()) - n0


# ── 卡片 ──────────────────────────────────────────────────────────────────────

def _page_lane(c, evs, verdicts, today):
    status, plat = c["status"], (c["platform"] or "")
    if status == "removed":
        return {"steps": [("已處理", OK), ("下架", OK)], "next": "完成", "done": True}
    if status == "closed":
        return {"steps": [("搜尋已清除", OK)], "next": "完成", "done": True}
    if filing.is_x(plat):
        if not c["twitter_report_id"]:
            return {"steps": [("送 X 表單", ME), ("等審查", TODO), ("下架", TODO)], "next": "要你送 X 表單", "done": False}
        return {"steps": [("送 X 表單", OK), ("等審查", NOW), ("下架", TODO)], "next": "X 回信每小時自動讀", "done": False,
                "wait": today + timedelta(days=1)}
    sent = [e for e in evs if e["lane"] == "page" and re.search(r"寄|email|Email", e["text"])
            and "未寄" not in e["text"] and "只送搜尋" not in e["text"]]
    seen = verdicts.get(c["url"])
    tail = "；網站擋自動檢查，看不到在不在" if seen == "unknown" else ""
    nm = next_monday(today)
    if sent:
        start = date.fromisoformat(max(e["day"] for e in sent))   # 重寄就從最近一封重新算
        due = start + timedelta(days=WAIT_DAYS)
        last = max(sent, key=lambda e: (e["day"], e.get("id", 0)))["text"]
        who = ("寄信給平台" if plat else "寄信給網站" if "給網站" in last
               else "寄 Cloudflare" if all("Cloudflare" in e["text"] for e in sent) else "寄信")
        if today < due:
            return {"steps": [(who, OK), ("等回覆", NOW), ("下架", TODO)],
                    "next": f"{md(due)} 判斷：沒下架就改只送搜尋{tail}", "done": False, "wait": due}
        return {"steps": [(who, OK), (f"{WAIT_DAYS} 天沒下架", OFF), ("改只送搜尋", OK)],
                "next": f"每週一確認網頁還在不在（{md(nm)}）{tail}", "done": True}
    why = "這站寄信從沒回應，只走搜尋" if filing.site_policy(c["domain"] or "") == "search_only" else "找不到可以寄的信箱，只走搜尋"
    return {"steps": [("不寄信", OFF)], "next": why + tail, "done": True}


def _search_lane(engine, frs, today):
    if not frs:
        return {"steps": [("不需要", OFF)], "next": "", "done": True}
    nm = next_monday(today)
    states = [r["state"] for r in frs]
    n = len(frs)
    cnt = lambda st: sum(1 for x in states if x == st)
    if any(r["state"] == "queued" and r["last_error"] for r in frs):
        return {"steps": [("送不出去", ME)], "next": "儀表板下方有代填清單", "done": False}
    if "queued" in states:
        retry = any(r["attempts"] for r in frs if r["state"] == "queued")
        steps = [("被拒", OFF), ("換說法重送", NOW)] if retry else [("待送", NOW)]
        return {"steps": steps, "next": f"{md(nm)} 自動送", "done": False, "wait": nm}
    if "rejected" in states:
        return {"steps": [("已送", OK), ("被拒", OFF), ("換說法重送", NOW)], "next": f"{md(nm)} 自動重送", "done": False, "wait": nm}
    if "sent" in states:
        first = min(date.fromisoformat(r["sent_date"]) for r in frs if r["state"] == "sent" and r["sent_date"])
        part = f"（{n - cnt('sent')}/{n} 有結果）" if n > 1 and cnt("sent") < n else ""
        if engine == "google":
            due = first + timedelta(days=GOOGLE_OVERDUE)
            nxt = (f"已過 30 天沒結果，{md(nm)} 再讀報表" if today >= due
                   else f"{md(nm)} 讀報表；{md(due)} 沒結果算逾期")
        else:
            nxt = f"{md(nm)} 查案件頁"
        return {"steps": [("已送", OK), ("等結果" + part, NOW)], "next": nxt, "done": False, "wait": nm}
    if cnt("gave_up") == n:
        return {"steps": [("被拒兩次", OFF), ("放棄", OFF)], "next": "不再送", "done": True}
    if cnt("gone") == n:
        return {"steps": [("網頁已不在", OK)], "next": "完成", "done": True}
    label = "已核准" if cnt("approved") == n else f"{cnt('approved')}/{n} 核准"
    return {"steps": [("已送", OK), (label, OK)], "next": "完成", "done": True}


def cards(human=lambda c: False, today=None):
    """回傳 (卡片清單, 計數)。human(case) 為 True 的算「要你處理」（沿用儀表板原本的判斷）。"""
    today = today or date.today()
    verdicts = tracker.url_verdicts()
    allev = tracker.events()
    ev_by = {}
    for e in allev:
        ev_by.setdefault(e["case_id"], []).append(e)
    fr_by = {}                                   # 用網址對，不只看案件編號（有些掛在已忽略的重複案件上）
    for r in tracker.query("SELECT * FROM filings"):
        fr_by.setdefault((tracker.normalize_url(r["url"]), r["engine"]), {})[r["id"]] = dict(r)
    out = []
    for c in tracker.query("SELECT * FROM cases WHERE status != 'ignored'"):
        c = dict(c)
        evs = ev_by.get(c["id"], [])
        page = _page_lane(c, evs, verdicts, today)
        keys = {tracker.normalize_url(u) for u in tracker.get_all_urls(c)}
        mine = lambda e: list({i: r for k in keys for i, r in fr_by.get((k, e), {}).items()}.values())
        g = _search_lane("google", mine("google"), today)
        b = _search_lane("bing", mine("bing"), today)
        lanes = [("網頁本身", page), ("Google", g), ("Bing", b)]
        if human(c) or any(st == ME for _, l in lanes for _, st in l["steps"]):
            overall = "me"
        elif c["status"] in ("removed", "closed") or all(l["done"] for _, l in lanes):
            overall = "done"
        else:
            overall = "auto"
        waits = [l["wait"] for _, l in lanes if l.get("wait")]
        out.append({"id": c["id"], "domain": c["domain"] or tracker.domain_of(c["url"]), "url": c["url"],
                    "film": c["film_title"] or "", "overall": overall, "lanes": lanes,
                    "film_unsure": bool(c["film_title"]) and "series" not in c["film_title"].lower()
                                   and c["film_title"] != "JAOfilm" and (dict(c).get("film_verified") != "1"),
                    "next_day": min(waits) if waits else None,
                    "events": sorted(evs, key=lambda e: (e["day"], e["id"]), reverse=True)})
    rank = {"me": 0, "auto": 1, "done": 2}
    out.sort(key=lambda x: (rank[x["overall"]], x["next_day"] or date.max, x["domain"]))
    counts = {k: sum(1 for x in out if x["overall"] == k) for k in rank}
    return out, counts
