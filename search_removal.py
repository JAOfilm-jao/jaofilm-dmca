"""搜尋引擎下架（Google／Bing）：每條網址 × 每個搜尋引擎一筆狀態，工具自己送、自己追。

狀態（filings.state）：
  queued    待送（新網址，或被拒後換說法重送）
  sent      已送，等結果（ticket＝Google 檢舉編號／Bing 案件編號）
  approved  搜尋引擎核准，已從搜尋結果拿掉（網頁本身可能還在，那是主機商那條線的事）
  rejected  被拒（短暫狀態：handle_rejections() 會轉成 queued 重送或 gave_up）
  gave_up   被拒兩次，不再送
  gone      還沒送網頁就已下線，不用送

規則（2026-12-11 重做，見 STRATEGY.md「流程重做」）：
  - 網頁還在不在，不拿來判斷搜尋引擎有沒有處理；只看搜尋引擎自己的回覆（Google 回信、Bing 案件頁）。
  - Google 送出 30 天沒回覆＝逾期：有登入的專用瀏覽器就去報表記錄頁查，沒有就請 Wilson 登入一次。
  - Bing 不用登入：程式直接填表、每週開案件頁看狀態。
"""
import re
import time
from datetime import date, timedelta
from pathlib import Path

import tracker

HERE = Path(__file__).parent
ENGINES = ("google", "bing")
CATALOG_URL = "https://jaofilm.com/films/"
BING_FORM = "https://www.bing.com/webmaster/tools/contentremovalform/ShowContentRemovalForm"
BING_TICKET = "https://www.bing.com/webmaster/tools/contentremovalform/TicketDetails?ticketId="
GOOGLE_FORM = "https://reportcontent.google.com/forms/dmca_search"
BING_MAX_URLS = 10          # Bing 一張最多 10 條，且一張只能一部作品
GOOGLE_OVERDUE_DAYS = 30
MAX_ATTEMPTS = 2            # 被拒後換說法再送一次；再被拒就放棄
BING_PAUSE = 35             # 送太快 Bing 會回 Forbidden（12-11 實測），每張間隔
CONTACT = {"first": "JAO", "last": "JAOfilm", "org": "JAOfilm", "owner": "JAOfilm",
           "country": "Taiwan", "email": "jao@jaofilm.com", "signature": "JAO"}


# ── 資料 ─────────────────────────────────────────────────────────────────────

def init():
    tracker.init()
    with tracker._conn() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS filings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            engine TEXT NOT NULL, url TEXT NOT NULL, case_id INTEGER,
            film_url TEXT, film_title TEXT,
            state TEXT NOT NULL DEFAULT 'queued', ticket TEXT, sent_date TEXT,
            attempts INTEGER DEFAULT 0, state_date TEXT, last_error TEXT, note TEXT,
            UNIQUE(engine, url))""")


def rows(engine=None, states=None):
    init()
    sql, args = "SELECT * FROM filings WHERE 1=1", []
    if engine:
        sql += " AND engine=?"; args.append(engine)
    if states:
        sql += f" AND state IN ({','.join('?' * len(states))})"; args += list(states)
    return [dict(r) for r in tracker.query(sql + " ORDER BY id", args)]


def _set(ids, **fields):
    if not ids:
        return
    fields.setdefault("state_date", date.today().isoformat())
    cols = ", ".join(f"{k}=?" for k in fields)
    with tracker._conn() as conn:
        for i in ids:
            conn.execute(f"UPDATE filings SET {cols} WHERE id=?", (*fields.values(), i))


def _clean(u):
    return u.strip().rstrip(".,;)>]\"'")


def _film_for(url, case_film, films):
    import discover
    f = discover.match_film(url.replace("_", " ").replace("-", " "), films) or case_film
    if f:
        return f["url"], f["title"]
    return CATALOG_URL, "JAOfilm series (multiple episodes)"


def sync_queue():
    """把所有該送搜尋引擎的網址補進 filings（每個搜尋引擎一筆）。已在表上的不動。回傳新增筆數。"""
    import discover, filing
    init()
    films = discover.load_films()
    by_slug = {f["id"]: f for f in films}
    by_title = {f["title"]: f for f in films}
    gone = {u for u, v in tracker.url_verdicts().items() if v == "removed"}
    have = {(r["engine"], r["url"]) for r in rows()}
    added = 0
    for r in tracker.list_all():
        c = dict(r)
        if c["status"] != "submitted" or not c.get("search_state") or filing.is_x(c.get("platform")):
            continue
        case_film = by_slug.get(c.get("film_slug")) or by_title.get(c.get("film_title"))
        for u in tracker.get_all_urls(c):
            u = _clean(u)
            if not u.startswith("http") or filing.is_legitimate(u):
                continue
            film_url, film_title = _film_for(u, case_film, films)
            for e in ENGINES:
                if (e, u) in have:
                    continue
                tracker.execute(
                    "INSERT OR IGNORE INTO filings (engine, url, case_id, film_url, film_title, state, state_date) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (e, u, c["id"], film_url, film_title, "gone" if u in gone else "queued", date.today().isoformat()))
                have.add((e, u)); added += 1
    # 送出前網頁就下線了：不用送
    gone_ids = [r["id"] for r in rows(states=("queued",)) if r["url"] in gone]
    _set(gone_ids, state="gone", note="送出前網頁已下線")
    return added


def description(title, film_url, attempt=0):
    if film_url == CATALOG_URL:
        base = (f"Original adult films produced and owned by JAOfilm (catalog: {CATALOG_URL}). "
                "The listed pages host unauthorized copies of these films.")
    else:
        base = (f'Original adult film "{title}" produced and exclusively owned by JAOfilm, '
                f"available officially at {film_url}. "
                "The listed pages host or link to unauthorized copies of this film.")
    if attempt >= 1:   # 被拒後重送：講清楚是整部片的完整拷貝、沒有授權
        base += (" Each listed page streams or offers for download a full copy of the film itself, "
                 "not a review, excerpt or link to the official site. JAOfilm is the sole copyright owner "
                 "and has never licensed this film to these sites.")
    return base


def groups(engine, states=("queued",)):
    """一部片一組；Bing 每組最多 10 條。給自動填表與儀表板代填清單用。"""
    out, by = [], {}
    for r in rows(engine, states):
        key = (r["film_url"], min(r["attempts"], 1))
        g = by.setdefault(key, {"title": r["film_title"], "film_url": r["film_url"],
                                "attempt": min(r["attempts"], 1), "ids": [], "urls": []})
        g["ids"].append(r["id"]); g["urls"].append(r["url"])
    for g in by.values():
        size = BING_MAX_URLS if engine == "bing" else max(len(g["urls"]), 1)
        n = (len(g["urls"]) + size - 1) // size
        for i in range(n):
            part = dict(g, ids=g["ids"][i * size:(i + 1) * size], urls=g["urls"][i * size:(i + 1) * size],
                        work=g["title"])      # 表單上的作品名不帶（1/3）
            if n > 1:
                part["title"] = f"{g['title']}（{i + 1}/{n}）"
            part["description"] = description(g["title"], g["film_url"], g["attempt"])
            out.append(part)
    return sorted(out, key=lambda g: -len(g["urls"]))


def mark_sent(ids, ticket=None, when=None):
    with tracker._conn() as conn:
        for i in ids:
            conn.execute("UPDATE filings SET state='sent', ticket=?, sent_date=?, state_date=?, "
                         "attempts=attempts+1, last_error=NULL WHERE id=?",
                         (ticket, when or date.today().isoformat(), date.today().isoformat(), i))


# ── 結果 ─────────────────────────────────────────────────────────────────────

def set_result(engine, urls, state, note):
    """搜尋引擎的回覆逐條對回。回傳對到的筆數。"""
    norm = {tracker.normalize_url(_clean(u)) for u in urls}
    hit = [r["id"] for r in rows(engine) if tracker.normalize_url(r["url"]) in norm
           and r["state"] in ("queued", "sent", "rejected")]
    _set(hit, state=state, note=note)
    return len(hit)


def parse_google_reply(body):
    """Google 回信：先列核准的網址，再列「decided not to take action」的。回傳 (approved, rejected)。"""
    def urls(text):
        out = []
        for u in re.findall(r"https?://[^\s<>\"']+", text):
            u = _clean(u)
            low = u.lower()
            if any(s in low for s in ("google.com", "g.co/", "lumendatabase")):
                continue
            out.append(u)
        return list(dict.fromkeys(out))
    low = body.lower()
    cut = min([i for i in (low.find("decided not to take action"), low.find("不採取任何行動")) if i >= 0] or [len(body)])
    head, tail = body[:cut], body[cut:]
    flat = re.sub(r"\s+", " ", head)      # 信件會在句子中間斷行（"remove these\nURLs"）
    approved = urls(head) if re.search(r"remove these urls|remove the following|will be removed|移除", flat, re.I) else []
    return approved, urls(tail)


def handle_rejections():
    """被拒：第一次換說法重送，第二次放棄。回傳 (重送筆數, 放棄筆數)。"""
    again, quit_ = [], []
    for r in rows(states=("rejected",)):
        (again if r["attempts"] < MAX_ATTEMPTS else quit_).append(r["id"])
    _set(again, state="queued", note="被拒，換說法重送")
    _set(quit_, state="gave_up", note=f"被拒 {MAX_ATTEMPTS} 次，不再送")
    return len(again), len(quit_)


def google_overdue(today=None):
    cut = ((today or date.today()) - timedelta(days=GOOGLE_OVERDUE_DAYS)).isoformat()
    return [r for r in rows("google", ("sent",)) if (r["sent_date"] or "9999") <= cut]


def summary():
    s = {e: {} for e in ENGINES}
    for r in rows():
        s[r["engine"]][r["state"]] = s[r["engine"]].get(r["state"], 0) + 1
    return s


def case_label(case_id):
    """儀表板案件列的一句話：這件在搜尋引擎那邊走到哪。"""
    rs = [r for r in rows() if r["case_id"] == case_id]
    if not rs:
        return None
    parts = []
    names = {"queued": "待送", "sent": "已送等結果", "approved": "已核准", "gave_up": "放棄",
             "gone": "網頁已下線", "rejected": "被拒"}
    for e in ENGINES:
        mine = [r["state"] for r in rs if r["engine"] == e]
        if mine:
            top = max(set(mine), key=mine.count)
            parts.append(f"{'Google' if e == 'google' else 'Bing'} {names.get(top, top)}")
    return "、".join(parts)


# ── Bing：不用登入，程式直接填 ─────────────────────────────────────────────────

def _bing_fill(page, g):
    page.goto(BING_FORM, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector("form textarea", timeout=30000)
    sel = page.locator("form select")
    txt = page.locator("form input[type=text]")
    area = page.locator("form textarea")
    sel.nth(0).select_option(label="Web")
    txt.nth(0).fill(CONTACT["first"])
    txt.nth(1).fill(CONTACT["last"])
    txt.nth(2).fill(CONTACT["org"])
    txt.nth(3).fill(CONTACT["owner"])
    sel.nth(1).select_option(label=CONTACT["country"])
    txt.nth(4).fill(CONTACT["email"])
    sel.nth(2).select_option(label="Film/TV")
    txt.nth(5).fill(g["work"])
    txt.nth(6).fill(g["film_url"])
    area.nth(0).fill(g["description"])
    area.nth(1).fill("\n".join(g["urls"]))
    for i in range(3):
        page.locator("form input[type=checkbox]").nth(i).check()
    txt.nth(9).fill(CONTACT["signature"])
    # 填完逐欄核對（欄位沒有 name，靠順序；Bing 改版順序變了就停，不送錯的表）
    got = page.evaluate("""() => ({
        sel: [...document.querySelectorAll('form select')].map(e => e.value),
        txt: [...document.querySelectorAll('form input[type=text]')].map(e => e.value),
        area: [...document.querySelectorAll('form textarea')].map(e => e.value),
        box: [...document.querySelectorAll('form input[type=checkbox]')].map(e => e.checked)})""")
    want_txt = [CONTACT["first"], CONTACT["last"], CONTACT["org"], CONTACT["owner"], CONTACT["email"],
                g["work"], g["film_url"]]
    ok = (got["sel"][:3] == ["Web", CONTACT["country"], "FilmTv"] and got["txt"][:7] == want_txt
          and got["txt"][9] == CONTACT["signature"] and got["txt"][10] == ""      # [10] 是防機器的陷阱欄，要空著
          and got["area"][1].split("\n") == g["urls"] and all(got["box"][:3]))
    if not ok:
        raise RuntimeError(f"Bing 表單欄位對不上，可能改版了：{got}")


def bing_submit(dry_run=False, pause=BING_PAUSE, log=print):
    """把 Bing 待送的全部送出。dry_run＝填好核對完就停，不按送出。回傳 {sent, failed, tickets, errors}。"""
    from playwright.sync_api import sync_playwright
    todo = groups("bing")
    res = {"sent": 0, "failed": 0, "tickets": [], "errors": []}
    if not todo:
        return res
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"))
        for n, g in enumerate(todo):
            if n:
                time.sleep(pause)
            ticket, err = None, None
            for attempt in range(3):
                try:
                    _bing_fill(page, g)
                    if dry_run:
                        ticket = "DRY-RUN"; break
                    page.locator("form input[type=submit]").first.click()
                    page.wait_for_url(re.compile(r"TicketDetails\?ticketId="), timeout=60000)
                    ticket = re.search(r"ticketId=([\w-]+)", page.url).group(1)
                    break
                except Exception as e:
                    shown = ""
                    try:
                        shown = page.locator(".submiterror").inner_text(timeout=2000)
                    except Exception:
                        pass
                    err = (shown or f"{type(e).__name__}: {e}")[:300]
                    if "對不上" in str(e):
                        break                       # 欄位對不上不重試
                    time.sleep(pause)
            if ticket and not dry_run:
                mark_sent(g["ids"], ticket)
                res["sent"] += 1; res["tickets"].append((g["title"], ticket))
                log(f"[bing] {g['title']} {len(g['urls'])} 條 → {ticket}")
            elif ticket:
                res["sent"] += 1; log(f"[bing 試填] {g['title']} {len(g['urls'])} 條 欄位核對通過")
            else:
                _set(g["ids"], last_error=err, state="queued")
                res["failed"] += 1; res["errors"].append(f"{g['title']}：{err}")
                log(f"[bing] {g['title']} 失敗：{err}")
        browser.close()
    return res


def bing_check(log=print):
    """每週開 Bing 案件頁看狀態。回傳 {ticket: 狀態原文}。"""
    from playwright.sync_api import sync_playwright
    tickets = {}
    for r in rows("bing", ("sent",)):
        if r["ticket"]:
            tickets.setdefault(r["ticket"], []).append(r["id"])
    out = {}
    if not tickets:
        return out
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        for t, ids in tickets.items():
            try:
                page.goto(BING_TICKET + t, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_selector("text=Status", timeout=30000)
                text = page.inner_text("body")
                m = re.search(r"Status\s*\n+\s*([^\n]+)", text)
                status = (m.group(1).strip() if m else "?")
            except Exception as e:
                status = f"查詢失敗 {type(e).__name__}"
            out[t] = status
            low = status.lower()
            if re.search(r"approv|complet|accept|removed|resolved", low):
                _set(ids, state="approved", note=f"Bing：{status}")
            elif re.search(r"reject|declin|denied|invalid", low):
                _set(ids, state="rejected", note=f"Bing：{status}")
            else:
                _set(ids, note=f"Bing：{status}", state="sent")
            time.sleep(3)
        browser.close()
    return out


# ── Google：要登入，用專用瀏覽器 ──────────────────────────────────────────────

PROFILE = Path.home() / ".jaofilm-dmca-chrome"


def _google_context(p):
    return p.chromium.launch_persistent_context(
        str(PROFILE), channel="chrome", headless=True,
        ignore_default_args=["--enable-automation"])


def google_logged_in():
    """專用瀏覽器有沒有登入 Google。專用 Chrome 正開著（Wilson 在登入）時回 None。"""
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as p:
            ctx = _google_context(p)
            page = ctx.new_page()
            page.goto("https://reportcontent.google.com/dashboard", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(4000)
            out = "accounts.google.com" not in page.url and page.locator('a[href*="ServiceLogin"]').count() == 0
            ctx.close()
            return out
    except Exception:
        return None


def google_submit(dry_run=False, log=print):
    """Google：送待送的、查逾期的。兩件都要登入專用瀏覽器。
    表單與報表記錄頁要登入後才看得到結構，登入後補上自動填與自動查（STRATEGY.md「流程重做」）；
    在那之前回傳 not_ready，待送的留在儀表板代填清單，週報會說。"""
    todo, overdue = groups("google"), google_overdue()
    if not todo and not overdue:
        return {"status": "nothing", "sent": 0}
    li = google_logged_in()
    base = {"sent": 0, "pending": len(todo), "overdue": len(overdue)}
    if li is not True:
        return {"status": "login_needed" if li is False else "browser_busy", **base}
    return {"status": "not_ready", **base}


# ── 搬舊資料（一次性）─────────────────────────────────────────────────────────

def migrate(bing_forms_json=None, bing_tickets_txt=None):
    """6 月送過的 Google（案件上的檢舉編號）與 12-11 送的 Bing（17 張案件編號）搬進 filings。"""
    import json
    sync_queue()
    # Google：有 google_pasted 的案件，那些網址都算 6 月已送
    for c in tracker.list_all():
        c = dict(c)
        if not c.get("google_pasted"):
            continue
        rid = c.get("google_report_id")
        if not rid:
            m = re.search(r"檢舉 ID[：:]\s*([\d-]+)", c.get("notes") or "")
            rid = m.group(1) if m else None
        urls = {tracker.normalize_url(_clean(u)) for u in tracker.get_all_urls(c)}
        ids = [r["id"] for r in rows("google", ("queued",)) if tracker.normalize_url(r["url"]) in urls]
        with tracker._conn() as conn:
            for i in ids:
                conn.execute("UPDATE filings SET state='sent', ticket=?, sent_date=?, attempts=1, state_date=? "
                             "WHERE id=?", (rid, c["google_pasted"], date.today().isoformat(), i))
    # Bing：17 張的網址與案件編號
    if bing_forms_json and bing_tickets_txt:
        forms = json.loads(Path(bing_forms_json).read_text())
        tickets = [l.split("\t") for l in Path(bing_tickets_txt).read_text().splitlines() if l.strip()]
        for (n, title, t), f in zip(tickets, forms):
            norm = {tracker.normalize_url(u) for u in f["urls"]}
            ids = [r["id"] for r in rows("bing", ("queued",)) if tracker.normalize_url(r["url"]) in norm]
            mark_sent(ids, t.strip(), when="2026-12-11")
