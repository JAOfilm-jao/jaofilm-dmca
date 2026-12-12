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


STATE_TEXT = {"queued": "排入待送", "sent": "已送出", "approved": "已核准", "rejected": "被拒",
              "gave_up": "被拒兩次，放棄", "gone": "網頁已不在，不用送"}


def url_tag(case_id, url):
    """同一案有好幾條網址時，時間軸每行前面標是哪條（例：「…/videos/665 」）"""
    rows_ = tracker.query("SELECT extra_urls FROM cases WHERE id=?", (case_id,))
    if not rows_ or not tracker.get_all_urls({"url": url, "extra_urls": rows_[0]["extra_urls"]})[1:]:
        return ""
    from urllib.parse import urlparse
    parts = [x for x in urlparse(url).path.split("/") if x]
    return "…/" + "/".join(parts[:2])[:28] + " "


def _event_for(row, text, day=None):
    tracker.add_event(row["case_id"], row["engine"], url_tag(row["case_id"], row["url"]) + text, day)


def _set(ids, **fields):
    if not ids:
        return
    fields.setdefault("state_date", date.today().isoformat())
    cols = ", ".join(f"{k}=?" for k in fields)
    with tracker._conn() as conn:
        before = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT * FROM filings WHERE id IN ({','.join('?' * len(ids))})", list(ids))}
        for i in ids:
            conn.execute(f"UPDATE filings SET {cols} WHERE id=?", (*fields.values(), i))
    st = fields.get("state")
    for i, r in before.items():                   # 狀態有變才進時間軸
        if st and r["state"] != st:
            _event_for(r, fields.get("note") or STATE_TEXT.get(st, st))


def _clean(u):
    return u.strip().rstrip(".,;)>]\"'")


def _film_for(url, case_film, films, verified=False):
    # 12-12：不再從盜版網址猜片名（會亂標）；案件片名確認過才寫片名，否則用片庫通稱
    if case_film and verified:
        return case_film["url"], case_film["title"]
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
            film_url, film_title = _film_for(u, case_film, films, verified=c.get("film_verified") == "1")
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
        before = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT * FROM filings WHERE id IN ({','.join('?' * len(ids))})", list(ids))} if ids else {}
        for i in ids:
            conn.execute("UPDATE filings SET state='sent', ticket=?, sent_date=?, state_date=?, "
                         "attempts=attempts+1, last_error=NULL WHERE id=?",
                         (ticket, when or date.today().isoformat(), date.today().isoformat(), i))
    for r in before.values():
        what = "換說法重送" if r["attempts"] else "送出"
        _event_for(r, f"{what}{'（編號 ' + ticket + '）' if ticket else ''}", when)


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
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
GOOGLE_PORT = 9223          # X 的填表用 9222；Google 用 9223，不互相關
GOOGLE_DASH = "https://reportcontent.google.com/dashboard?product=1"
GOOGLE_DETAIL = "https://reportcontent.google.com/details/{}?product=1"


class GoogleBrowser:
    """專用 Chrome（~/.jaofilm-dmca-chrome 的 Default 設定檔）。
    用真的 Chrome 開（不是 Playwright 自帶的），登入資料才解得開（12-11 試過：Playwright 開的讀不到登入）。
    Wilson 的登入視窗正開著就直接接上它；沒開就在背景開一個無畫面的，用完關掉。"""

    def __enter__(self):
        import subprocess, urllib.request
        from playwright.sync_api import sync_playwright
        self.proc = None
        def up():
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{GOOGLE_PORT}/json/version", timeout=2)
                return True
            except Exception:
                return False
        if not up():
            self.proc = subprocess.Popen(
                [CHROME, f"--remote-debugging-port={GOOGLE_PORT}", f"--user-data-dir={PROFILE}",
                 "--profile-directory=Default", "--headless=new", "--no-first-run", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(30):
                if up():
                    break
                time.sleep(1)
            else:
                self.proc.kill()
                raise RuntimeError("專用 Chrome 開不起來（可能別的 Chrome 正用同一個設定檔）")
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.connect_over_cdp(f"http://127.0.0.1:{GOOGLE_PORT}")
        self.ctx = self.browser.contexts[0]
        return self

    def page(self):
        return self.ctx.new_page()

    def __exit__(self, *a):
        try:
            self.browser.close()
        finally:
            self.pw.stop()
            if self.proc:
                self.proc.terminate()
                try:
                    self.proc.wait(10)
                except Exception:
                    self.proc.kill()


def _is_logged_in(pg):
    pg.goto("https://myaccount.google.com/", wait_until="domcontentloaded", timeout=60000)
    pg.wait_for_timeout(2500)
    return pg.url.startswith("https://myaccount.google.com")


def google_logged_in():
    """專用瀏覽器有沒有登入 Google；開不起來回 None"""
    try:
        with GoogleBrowser() as gb:
            pg = gb.page()
            ok = _is_logged_in(pg)
            pg.close()
            return ok
    except Exception:
        return None


def _parse_detail(data):
    """報表詳細頁背後的資料：[_, [id, _, 建立, 更新, _, 狀態, 計數...], [[網址, _, 原因, 結果, 未編入索引, 序號, _], ...], ...]
    結果 1＝核准、2＝拒絕；未編入索引＝1 代表 Google 本來就沒收錄（搜尋上本來就看不到，等同處理完）"""
    out = []
    for u in data[2] or []:
        res = u[3] if len(u) > 3 else None
        ni = len(u) > 4 and u[4] == 1
        if res == 1:
            out.append((u[0], "approved", "未編入索引" if ni else "核准"))
        elif res == 2:
            out.append((u[0], "rejected", u[2] or "拒絕"))
    return out


def google_reports(gb, log=print):
    """讀報表記錄頁（不限時間、全部分頁），回傳 {報表ID: [(網址, approved|rejected, 說明), ...]}"""
    import json as _json
    got = {}
    pg = gb.page()
    def on(r):
        m = re.search(r"legalremovalsintake-pa\.clients6\.google\.com/v1/inquiries/([0-9-]+)\?", r.url)
        if m:
            try:
                got[m.group(1)] = _parse_detail(_json.loads(r.text()))
            except Exception as e:
                log(f"[google] 報表 {m.group(1)} 讀不懂：{e}")
    pg.on("response", on)
    pg.goto(GOOGLE_DASH, wait_until="networkidle", timeout=60000)
    if "accounts.google.com" in pg.url:
        pg.close()
        raise PermissionError("Google 沒登入")
    pg.get_by_text("不限時間", exact=True).first.click()
    pg.wait_for_timeout(4000)
    ids, seen = set(), None
    for _ in range(50):                                   # 一頁 20 張，翻到沒有新的
        found = set(re.findall(r"\b\d-\d{13}\b", pg.inner_text("body")))
        if found == seen:
            break
        ids |= found
        seen = found
        nxt = pg.get_by_text("chevron_right").first
        try:
            nxt.click(timeout=3000)
        except Exception:
            break
        pg.wait_for_timeout(3000)
    for rid in sorted(ids):
        pg.goto(GOOGLE_DETAIL.format(rid), wait_until="networkidle", timeout=60000)
        pg.wait_for_timeout(1200)
    pg.close()
    missing = ids - set(got)
    if missing:
        log(f"[google] {len(missing)} 張報表沒讀到細節：{sorted(missing)[:3]}")
    return got


def google_apply(reports, log=print):
    """把報表結果逐條寫回 filings。同一網址在不同報表有核准也有拒絕（重複檢舉），以核准為準。
    回傳 {"approved": n, "rejected": n}（這次狀態有變的）。"""
    best = {}
    for rid, items in reports.items():
        for url, st, why in items:
            k = _clean(url)
            if k not in best or (best[k][0] != "approved" and st == "approved"):
                best[k] = (st, rid, why)
    changed = {"approved": 0, "rejected": 0}
    lost_cut = (date.today() - timedelta(days=3)).isoformat()
    for r in rows("google", ("sent",)):
        if r["ticket"] and r["ticket"] not in reports and (r["sent_date"] or "9999") <= lost_cut:
            # 送出拿到編號，3 天後記錄頁還沒有這張＝Google 沒真的收，重送
            _set([r["id"]], state="queued", attempts=0, sent_date=None, ticket=None,
                 note=f"報表 {r['ticket']} 送出 3 天後記錄頁找不到，重送")
            changed["refile"] = changed.get("refile", 0) + 1
    for r in rows("google", ("sent", "rejected", "queued")):
        hit = best.get(_clean(r["url"]))
        if not hit:
            if r["state"] == "sent" and r["ticket"] in reports:
                # 報表找得到、裡面卻沒有這條網址＝當初填錯網址（12-11 查到 6 月 10 條），從沒真的檢舉過
                _set([r["id"]], state="queued", attempts=0, sent_date=None, ticket=None,
                     note=f"報表 {r['ticket']} 裡檢舉的是別的網址（當初填錯），重送")
                changed["refile"] = changed.get("refile", 0) + 1
            continue
        st, rid, why = hit
        if r["state"] == "queued" and r["attempts"]:
            continue                                      # 被拒後已排回重送，等新報表
        if r["state"] != st or not r["ticket"]:
            _set([r["id"]], state=st, ticket=r["ticket"] or rid,
                 note=f"Google 報表 {rid}：{why}")
            changed[st] += 1
    return changed


def google_check(log=print):
    """每週：讀 Google 報表記錄頁，更新每條網址的結果（不靠回信）"""
    with GoogleBrowser() as gb:
        reps = google_reports(gb, log)
    return google_apply(reps, log)


# Google 規定姓氏必填、簽名要和「名字 姓氏」完全一樣，所以不能只寫 JAO
GOOGLE_NAME = {"first": "CHIH WEI", "last": "JAO"}   # Wilson 12-11 定：Google 用本名，6 月也是
GOOGLE_MAX_GROUPS = 10      # 一張表單最多放幾組（每部片一組）


def _google_fill(pg, groups_):
    """填 Google DMCA 表單（網頁搜尋）。欄位靠 aria-label；填完逐欄核對，對不上就丟錯不送。
    名字、姓氏用 GOOGLE_NAME，簽名＝「名字 姓氏」（Google 規定要完全一致），公司 JAOfilm。"""
    pg.goto(GOOGLE_FORM, wait_until="networkidle", timeout=60000)
    pg.wait_for_timeout(2500)
    if "accounts.google.com" in pg.url:
        raise PermissionError("Google 沒登入")
    pg.get_by_label("名字", exact=True).fill(GOOGLE_NAME["first"])
    pg.get_by_label("姓氏", exact=True).fill(GOOGLE_NAME["last"])
    pg.get_by_label("公司名稱", exact=True).fill(CONTACT["org"])
    pg.get_by_role("radio", name="我自己").click()
    owner = pg.locator("material-checkbox").nth(0)
    if owner.get_attribute("aria-checked") != "true":
        owner.click()
    if "台灣" not in pg.get_by_role("button", name=re.compile("所在國家")).first.inner_text():
        raise RuntimeError("國家不是台灣，表單可能改版")
    pg.get_by_role("radio", name="否").click()
    for i, g in enumerate(groups_):
        if i:
            pg.get_by_role("button", name="新增群組").click()
            pg.wait_for_timeout(800)
        pg.get_by_label("在這裡輸入說明").nth(i).fill(g["description"])
        pg.get_by_label("在這裡輸入範例").nth(i).fill(g["film_url"])
        pg.get_by_label("在這裡輸入網址").nth(i).fill("\n".join(g["urls"]))
    boxes = pg.locator("material-checkbox")
    for k in range(1, boxes.count()):              # 第 0 個是「我是著作權人」，其餘是三條宣誓
        if boxes.nth(k).get_attribute("aria-checked") != "true":
            boxes.nth(k).click()
    d = date.today()
    pg.get_by_role("button", name=re.compile("簽署日期")).click()
    pg.wait_for_timeout(800)
    cell = pg.locator(f'[role=gridcell][aria-label^="{d.day} {d.month}月 {d.year}"]').first
    cell.scroll_into_view_if_needed()
    cell.click()
    pg.get_by_label("簽名", exact=True).fill(GOOGLE_NAME["first"] + " " + GOOGLE_NAME["last"])
    pg.keyboard.press("Tab")                        # 讓表單跑驗證
    pg.wait_for_timeout(1200)
    # 核對
    got = pg.evaluate("""() => ({
        ta: [...document.querySelectorAll('textarea[aria-label]')].map(t => t.value),
        boxes: [...document.querySelectorAll('material-checkbox')].map(b => b.getAttribute('aria-checked')),
        date: (document.querySelector('[aria-label^="簽署日期"]') || {}).innerText || ''})""")
    want = []
    for g in groups_:
        want += [g["description"], g["film_url"], "\n".join(g["urls"])]
    problems = []
    if got["ta"] != want:
        problems.append("說明／範例／網址沒填對")
    if not all(x == "true" for x in got["boxes"]):
        problems.append("勾選框沒勾滿")
    if "請選取日期" in got["date"]:
        problems.append("簽署日期沒選到")
    if pg.locator('[data-test-id="submit-button"]').is_disabled():
        problems.append("提交按鈕按不下去（有欄位沒過驗證）")
    if problems:
        raise RuntimeError("Google 表單核對不過：" + "、".join(problems))


def _google_send(pg, log=print):
    """送出並回傳 Google 給的報表 ID。只認 Google 送出 API 的回應或頁面上的報表 ID（12-11 教訓：
    用「感謝您」之類字樣判斷會誤判）。跳出要人作答的驗證就回 'captcha'，不碰它。拿不到 ID 就丟錯。"""
    posts = []
    def on(r):
        if r.request.method == "POST" and "legalremovalsintake" in r.url:
            try:
                posts.append((r.status, r.text()[:4000]))
            except Exception:
                posts.append((r.status, ""))
    pg.on("response", on)
    btn = pg.locator('[data-test-id="submit-button"]')
    btn.scroll_into_view_if_needed()
    btn.focus()                                       # 右下角 reCAPTCHA 標示會蓋住按鈕，用鍵盤按
    pg.keyboard.press("Enter")
    for _ in range(40):
        pg.wait_for_timeout(1500)
        if any(f for f in pg.frames if "recaptcha" in f.url and "bframe" in f.url and f.is_detached() is False) and \
                pg.locator('iframe[src*="bframe"]').first.is_visible() if pg.locator('iframe[src*="bframe"]').count() else False:
            return "captcha"
        for st, body in posts:
            m = re.search(r"\b\d-\d{13}\b", body)
            if st == 200 and m:
                return m.group(0)
        m = re.search(r"\b\d-\d{13}\b", pg.inner_text("body"))
        if m:
            return m.group(0)
    log(f"[google] 送出回應：{[(st, b[:200]) for st, b in posts]}")
    raise RuntimeError(f"按了提交但沒拿到報表編號（POST {len(posts)} 次：{[st for st, _ in posts]}）")


def google_submit(dry_run=False, log=print, shot=None):
    """Google：先讀報表記錄頁更新結果（含逾期與填錯網址），再送待送的。
    回傳 {"status": nothing|login_needed|browser_busy|captcha|ok|error, "sent": 張數, ...}"""
    out = {"sent": 0, "checked": {}}
    try:
        with GoogleBrowser() as gb:
            pg = gb.page()
            if not _is_logged_in(pg):
                pg.close()
                return {"status": "login_needed", "sent": 0, "pending": len(groups("google")),
                        "overdue": len(google_overdue())}
            pg.close()
            out["checked"] = google_apply(google_reports(gb, log), log)
            todo = groups("google")
            out["pending"] = len(todo)
            if not todo:
                out["status"] = "ok" if out["checked"] else "nothing"
                return out
            for i in range(0, len(todo), GOOGLE_MAX_GROUPS):
                batch = todo[i:i + GOOGLE_MAX_GROUPS]
                pg = gb.page()
                _google_fill(pg, batch)
                if shot:
                    pg.screenshot(path=shot, full_page=True)
                if dry_run:
                    log(f"[google] 試填 {len(batch)} 組通過（沒送出）")
                    pg.close()
                    continue
                rid = _google_send(pg, log)
                pg.close()
                if rid == "captcha":
                    out["status"] = "captcha"
                    return out
                ids = [x for g in batch for x in g["ids"]]
                mark_sent(ids, rid)
                out["sent"] += 1
                log(f"[google] 送出 {len(batch)} 組、{len(ids)} 條，報表 {rid}")
                time.sleep(20)
    except PermissionError:
        return {"status": "login_needed", "sent": out["sent"]}
    except Exception as e:                         # 表單改版、逾時：停下來，週報會說，留代填清單
        out.update(status="error", error=f"{type(e).__name__}: {e}"[:200])
        return out
    out["status"] = "ok"
    out["overdue"] = len(google_overdue())
    return out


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
