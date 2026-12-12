import json as _json
import sqlite3
from datetime import date
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse

DB = str(Path(__file__).parent / "tracker.db")

# UTM 及追蹤參數白名單（這些不影響頁面內容，比對時忽略）
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "ref", "referrer", "fbclid", "gclid", "mc_cid", "mc_eid",
}

def normalize_url(url: str) -> str:
    """移除 UTM / 追蹤參數，回傳正規化 URL 供重複比對用"""
    try:
        p = urlparse(url)
        qs = {k: v for k, v in parse_qs(p.query, keep_blank_values=True).items()
              if k.lower() not in _TRACKING_PARAMS}
        clean = p._replace(query=urlencode(qs, doseq=True))
        return urlunparse(clean).rstrip("/")
    except Exception:
        return url.rstrip("/")

def _conn():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn

def init():
    with _conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS cases (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                url             TEXT NOT NULL,
                domain          TEXT,
                film_title      TEXT,
                ip              TEXT,
                hosting_org     TEXT,
                hosting_country TEXT,
                is_cloudflare   INTEGER DEFAULT 0,
                platform        TEXT,
                abuse_emails    TEXT,
                status          TEXT DEFAULT 'pending',
                date_found      TEXT,
                date_submitted  TEXT,
                date_removed    TEXT,
                notes           TEXT,
                google_report_id TEXT
            )
        """)
        # migrations
        cols = [r[1] for r in conn.execute("PRAGMA table_info(cases)").fetchall()]
        if "google_report_id" not in cols:
            conn.execute("ALTER TABLE cases ADD COLUMN google_report_id TEXT")
        if "pending_action" not in cols:
            conn.execute("ALTER TABLE cases ADD COLUMN pending_action TEXT")
        if "extra_urls" not in cols:
            conn.execute("ALTER TABLE cases ADD COLUMN extra_urls TEXT")
        if "twitter_report_id" not in cols:
            conn.execute("ALTER TABLE cases ADD COLUMN twitter_report_id TEXT")
        if "batch_id" not in cols:
            conn.execute("ALTER TABLE cases ADD COLUMN batch_id TEXT")
        if "film_url" not in cols:
            conn.execute("ALTER TABLE cases ADD COLUMN film_url TEXT")
        # 2026-12-11 策略 v1（STRATEGY.md）：搜尋引擎這一側的狀態
        #   search_state: to_paste（待貼 Google／Bing）→ pasted → gone（搜尋結果已看不到）
        #                 rejected（Google 拒絕）；X 案件為 NULL（不送搜尋引擎）
        # film_verified（12-12）：片名是否確認過（縮圖對到母檔或 Wilson 確認）；沒確認的信裡不寫片名
        for col in ("search_state", "google_pasted", "bing_pasted", "serp_last_seen", "film_slug", "film_verified"):
            if col not in cols:
                conn.execute(f"ALTER TABLE cases ADD COLUMN {col} TEXT")
        # 站：policy = email（主機商有回應，照寄）／search_only（寄了沒用，只送搜尋引擎）／benign（不是盜版站）
        conn.execute("""CREATE TABLE IF NOT EXISTS sites (
            domain TEXT PRIMARY KEY, policy TEXT NOT NULL, reason TEXT, auto INTEGER DEFAULT 1, updated TEXT)""")
        # 候選：每週發現的可疑網址，等 Wilson 確認
        conn.execute("""CREATE TABLE IF NOT EXISTS candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL UNIQUE, domain TEXT,
            film_slug TEXT, film_title TEXT, film_url TEXT, query TEXT, source TEXT,
            title TEXT, snippet TEXT, rank INTEGER, found_date TEXT,
            status TEXT DEFAULT 'new', decided_date TEXT, case_id INTEGER)""")
        ccols = [r[1] for r in conn.execute("PRAGMA table_info(candidates)").fetchall()]
        for col, typ in (("thumb", "TEXT"), ("fp_code", "TEXT"), ("fp_dist", "INTEGER")):
            if col not in ccols:
                conn.execute(f"ALTER TABLE candidates ADD COLUMN {col} {typ}")
        # 成績：每週每部片的 Google 前 30 名中，盜版（已知盜版站＋待確認候選）有幾條
        conn.execute("""CREATE TABLE IF NOT EXISTS scores (
            date TEXT, film_slug TEXT, film_title TEXT, n_pirate INTEGER, n_results INTEGER, urls TEXT,
            PRIMARY KEY (date, film_slug))""")
        # 每條已送網址最近一次檢查的結果（每週 check_all 寫入）：removed／up／unknown／check
        conn.execute("""CREATE TABLE IF NOT EXISTS url_checks (
            url TEXT PRIMARY KEY, verdict TEXT, code INTEGER, checked TEXT)""")

EVENTS_SQL = """CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, lane TEXT NOT NULL,
    day TEXT NOT NULL, text TEXT NOT NULL, ts TEXT NOT NULL,
    UNIQUE(case_id, lane, day, text))"""


def add_event(case_id, lane, text, day=None):
    """時間軸一行（12-11）：lane＝page（網頁本身）／google／bing／case。同一天同一句只記一次。
    案件備註會被覆蓋，處理經過只靠這張表留下來。"""
    if not case_id or not text:
        return
    from datetime import datetime
    with _conn() as conn:
        conn.execute(EVENTS_SQL)
        conn.execute("INSERT OR IGNORE INTO events (case_id, lane, day, text, ts) VALUES (?,?,?,?,?)",
                     (case_id, lane, day or date.today().isoformat(), text.strip()[:300],
                      datetime.now().isoformat(timespec="seconds")))


def events(case_id=None, since_ts=None, after_id=None):
    with _conn() as conn:
        conn.execute(EVENTS_SQL)
        conn.row_factory = sqlite3.Row
        sql, args = "SELECT * FROM events WHERE 1=1", []
        if case_id is not None:
            sql += " AND case_id=?"; args.append(case_id)
        if since_ts:
            sql += " AND ts>=?"; args.append(since_ts)
        if after_id is not None:
            sql += " AND id>?"; args.append(after_id)
        return [dict(r) for r in conn.execute(sql + " ORDER BY day, id", args)]


def add(url, film_title, inv, extra_urls=None, batch_id=None, film_url=None):
    init()
    extra_json = _json.dumps(extra_urls) if extra_urls else None
    with _conn() as conn:
        cur = conn.execute("""
            INSERT INTO cases
              (url, domain, film_title, ip, hosting_org, hosting_country,
               is_cloudflare, platform, abuse_emails, status, date_found, extra_urls, batch_id, film_url)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            url,
            inv.get("domain"),
            film_title,
            inv.get("ip"),
            inv.get("hosting_org"),
            inv.get("hosting_country"),
            1 if inv.get("is_cloudflare") else 0,
            inv.get("platform", {}).get("name") if inv.get("platform") else None,
            ", ".join(inv.get("abuse_emails", [])),
            "pending",
            date.today().isoformat(),
            extra_json,
            batch_id,
            film_url or None,
        ))
        return cur.lastrowid

def set_extra_urls(case_id, urls):
    """存額外侵權 URL 清單（不含主 URL）"""
    init()
    with _conn() as conn:
        conn.execute("UPDATE cases SET extra_urls=? WHERE id=?",
                     (_json.dumps(urls), case_id))

def get_all_urls(row) -> list:
    """回傳該案件全部 URL（主 URL + extra_urls）"""
    urls = [row["url"]]
    if row["extra_urls"]:
        try:
            extras = _json.loads(row["extra_urls"])
            urls += [u for u in extras if u != row["url"]]
        except Exception:
            pass
    return urls

def update(case_id, status, notes=None):
    init()
    today = date.today().isoformat()
    with _conn() as conn:
        prev = (conn.execute("SELECT notes FROM cases WHERE id=?", (case_id,)).fetchone() or [""])[0] or ""
        if status == "submitted":
            conn.execute("UPDATE cases SET status=?, date_submitted=? WHERE id=?", (status, today, case_id))
        elif status == "removed":
            conn.execute("UPDATE cases SET status=?, date_removed=? WHERE id=?", (status, today, case_id))
        else:
            conn.execute("UPDATE cases SET status=? WHERE id=?", (status, case_id))
        if notes:
            conn.execute("UPDATE cases SET notes=? WHERE id=?", (notes, case_id))
    new = notes[len(prev):].lstrip(" |") if notes and prev and notes.startswith(prev) else notes   # 時間軸只記新加的那句
    add_event(case_id, "page", new or {"removed": "確認下架", "ignored": "不追了",
                                        "closed": "結案"}.get(status, ""))

def set_pending_action(case_id, action_dict):
    """存待確認動作（JSON），action_dict = {type, to, subject, body}"""
    init()
    import json as _json
    with _conn() as conn:
        conn.execute("UPDATE cases SET pending_action=? WHERE id=?",
                     (_json.dumps(action_dict, ensure_ascii=False), case_id))

def clear_pending_action(case_id):
    init()
    with _conn() as conn:
        conn.execute("UPDATE cases SET pending_action=NULL WHERE id=?", (case_id,))

def set_google_report_id(case_id, report_id):
    init()
    with _conn() as conn:
        conn.execute(
            "UPDATE cases SET google_report_id=? WHERE id=?",
            (report_id, case_id)
        )

def set_twitter_report_id(case_id, report_id):
    init()
    with _conn() as conn:
        conn.execute(
            "UPDATE cases SET twitter_report_id=? WHERE id=?",
            (report_id, case_id)
        )

def get_twitter_submitted_urls():
    """回傳所有已送 Twitter/X DMCA 的 URL → {url: (case_id, report_id)}"""
    init()
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, url, twitter_report_id FROM cases "
            "WHERE twitter_report_id IS NOT NULL AND twitter_report_id != ''"
        ).fetchall()
    result = {}
    for r in rows:
        result[r["url"]] = (r["id"], r["twitter_report_id"])
        norm = normalize_url(r["url"])
        if norm != r["url"]:
            result[norm] = (r["id"], r["twitter_report_id"])
    return result

def get_google_submitted_urls():
    """
    回傳所有已送 Google DMCA 的 URL → {url: (case_id, report_id)}
    同時收錄原始 URL 和正規化 URL（去除 UTM 參數），確保 UTM 不同的同一頁面也能被偵測。
    """
    init()
    with _conn() as conn:
        rows = conn.execute(
            "SELECT id, url, google_report_id FROM cases "
            "WHERE google_report_id IS NOT NULL AND google_report_id != ''"
        ).fetchall()
    result = {}
    for r in rows:
        result[r["url"]] = (r["id"], r["google_report_id"])
        norm = normalize_url(r["url"])
        if norm != r["url"]:
            result[norm] = (r["id"], r["google_report_id"])
    return result

def domain_of(url: str) -> str:
    """網址 → 網域（去掉 www.）。舊程式用 lstrip("www.") 會誤刪開頭的 w 與點。"""
    d = urlparse(url if "//" in url else "//" + url).netloc.lower().split("@")[-1].split(":")[0]
    return d.removeprefix("www.")


def set_fields(case_id, **fields):
    init()
    with _conn() as conn:
        for k, v in fields.items():
            conn.execute(f"UPDATE cases SET {k}=? WHERE id=?", (v, case_id))


def query(sql, args=()):
    init()
    with _conn() as conn:
        return conn.execute(sql, args).fetchall()


def execute(sql, args=()):
    init()
    with _conn() as conn:
        return conn.execute(sql, args).lastrowid


def list_all(status=None):
    init()
    with _conn() as conn:
        if status:
            return conn.execute("SELECT * FROM cases WHERE status=? ORDER BY id DESC", (status,)).fetchall()
        return conn.execute("SELECT * FROM cases ORDER BY id DESC").fetchall()

STATUS_EMOJI = {
    "pending":   "⏳",
    "submitted": "📤",
    "removed":   "✅",
    "ignored":   "🚫",
}

def print_cases(rows):
    if not rows:
        print("  （無案件）")
        return
    print(f"  {'ID':>4}  {'狀態':6}  {'發現日期':10}  {'片名':20}  URL")
    print("  " + "-" * 80)
    for r in rows:
        emoji = STATUS_EMOJI.get(r["status"], "?")
        film = (r["film_title"] or "")[:18]
        url  = (r["url"] or "")[:50]
        print(f"  {r['id']:>4}  {emoji} {r['status']:<6}  {r['date_found']:10}  {film:<20}  {url}")


def record_url_check(url, verdict, code, checked):
    init()
    with _conn() as conn:
        conn.execute("INSERT OR REPLACE INTO url_checks (url, verdict, code, checked) VALUES (?,?,?,?)",
                     (url, verdict, code, checked))


def url_verdicts() -> dict:
    """{url: verdict}，最近一次檢查結果"""
    init()
    with _conn() as conn:
        return {r["url"]: r["verdict"] for r in conn.execute("SELECT url, verdict FROM url_checks")}
