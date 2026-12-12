"""每週巡查（策略 v1，見 STRATEGY.md）：查 Google → 產生候選 → 記成績 → 搜尋側結案；
再到已知盜版站站內搜尋（sitecrawl.py），標題像或縮圖對到母檔（fingerprint.py）就列候選。

用法：
  python3 discover.py            跑一次（app.py 每週一 10:00 自動跑）
  python3 discover.py --dry-run  只印查詢，不打 API、不寫資料庫

Google 結果用 DataForSEO（Google 自家 Custom Search API 2027-01-01 停用）。
憑證 DATAFORSEO_LOGIN／DATAFORSEO_PASSWORD 在本 repo .env（jao-secret set jaofilm-dmca …）。
一定帶 safe=off：成人結果在安全搜尋下會被藏起來，會誤判「很乾淨」。
成本：每週約 50 次 live 查詢，每月不到 1 美元。
"""
import base64
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import requests

import tracker
from filing import is_legitimate, site_policy

HERE = Path(__file__).parent
API = "https://api.dataforseo.com/v3/serp/google/organic/live/regular"
DEPTH = 30
# 台灣（繁中）＋美國（英文）；受眾以亞洲為主
LOCATIONS = [(2158, "zh-TW"), (2840, "en")]
BRAND_QUERIES = ["jaofilm", "jao film", "人良土兀", "jaofilm video", "jaofilm free"]
# 自己的帳號頁（不是盜版）；別人轉貼的 x.com/xxx/status 仍會列候選
OWN_PREFIXES = [
    "x.com/jaofilm", "x.com/jao_film", "twitter.com/jaofilm", "twitter.com/jao_film",
    "instagram.com/jao.film", "instagram.com/wilson.jao", "bsky.app/profile/jaofilm",
    "t.me/jaofilm", "threads.net/@jao.film", "threads.com/@jao.film",
]
PASTE_GRACE_DAYS = 14          # 貼了 Google 14 天後還出現在結果，才算「還在」
CLOSE_AFTER_DAYS = 30          # 送出 30 天、搜尋已看不到、主機沒下架 → 結案「搜尋已清除」


def load_env():
    env = {}
    p = HERE / ".env"
    if p.exists():
        for line in p.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"\'')
    return env


def load_films():
    try:
        return json.loads((HERE / "films.cache.json").read_text(encoding="utf-8"))
    except Exception:
        return []


def film_queries(f):
    """一部片的查詢字串。盜版標題常寫成 jaofilm-02、JAOfilm No1、jaofilm the boys 3。"""
    t = f["title"]
    m = re.match(r"(?i)jaofilm no\.?\s*(\d+)", t)
    if m:
        return [f"jaofilm no {m.group(1)}"]
    m = re.match(r"(?i)the ?boys no\.?\s*(\d+)(.*)", t)
    if m:
        return [f"jaofilm theboys {m.group(1)}{m.group(2).lower()}".strip()]
    return [f"jaofilm {t.lower()}"]


def film_patterns(f):
    """判斷一筆結果屬於哪部片（標題或網址）。"""
    t = f["title"]
    m = re.match(r"(?i)jaofilm no\.?\s*(\d+)", t)
    if m:
        n = int(m.group(1))
        return [rf"(?i)jao\W*film\W*(no\W*)?0*{n}(?!\d)"]
    m = re.match(r"(?i)the ?boys no\.?\s*(\d+)", t)
    if m:
        n = int(m.group(1))
        return [rf"(?i)the\W*boys\W*(no\W*)?0*{n}(?!\d)"]
    return ["(?i)" + re.escape(t).replace(r"\ ", r"\W*")]   # 12-11：原本分大小寫，小寫網址的 Burning Barcelona 漏掉


def match_film(text, films):
    for f in films:
        if any(re.search(p, text or "") for p in film_patterns(f)):
            return f
    return None


def serp(keyword, loc, lang, auth):
    task = [{"keyword": keyword, "location_code": loc, "language_code": lang,
             "depth": DEPTH, "search_param": "&safe=off"}]
    r = requests.post(API, json=task, timeout=120,
                      headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
    r.raise_for_status()
    data = r.json()
    t = (data.get("tasks") or [{}])[0]
    if t.get("status_code") != 20000:
        raise RuntimeError(f"DataForSEO {t.get('status_code')} {t.get('status_message')}")
    items = []
    for res in t.get("result") or []:
        for it in res.get("items") or []:
            if it.get("type") == "organic" and it.get("url"):
                items.append({"url": it["url"], "title": it.get("title") or "",
                              "snippet": it.get("description") or "", "rank": it.get("rank_absolute")})
    return items, t.get("cost", 0)


def is_own(url):
    u = re.sub(r"^https?://(www\.)?", "", url.lower())
    return any(u.startswith(p) for p in OWN_PREFIXES)


def pirate_sites():
    """已知盜版站：站政策不是 benign 的，或已經有案件（沒被忽略）的站。"""
    out = {r["domain"] for r in tracker.query("SELECT domain FROM sites WHERE policy!='benign'")}
    out |= {r["domain"] for r in tracker.query("SELECT DISTINCT domain FROM cases WHERE status!='ignored'")}
    return out


def auto_file(cand_url, film, why, verified=False):
    """明顯的盜版直接成案，不問 Wilson（12-11 流程重做）：已知盜版站＋對得到是哪部片。
    回傳 case_id；失敗留在候選給 Wilson 看。"""
    import filing
    try:
        if filing.find_duplicate(cand_url):
            return None
        cid = filing.file_case(cand_url, film["title"], film_url=film.get("url"), film_slug=film.get("id"),
                               source=f"自動（{why}）", verified=verified)
        tracker.execute("UPDATE candidates SET status='confirmed', decided_date=?, case_id=? WHERE url=?",
                        (date.today().isoformat(), cid, cand_url))
        return cid
    except Exception as e:
        print(f"[auto_file] {cand_url}: {e}")
        return None


def google_run(films, plan, auth):
    """Google 那一半：候選、成績、搜尋側結案。回傳摘要（不寫 log）。"""
    today = date.today().isoformat()
    known_cases = {tracker.normalize_url(r["url"]): r for r in tracker.list_all()}
    known_cands = {tracker.normalize_url(r["url"]): r for r in tracker.query("SELECT * FROM candidates")}
    benign = {r["domain"] for r in tracker.query("SELECT domain FROM sites WHERE policy='benign'")}
    pirate_sites_ = pirate_sites()
    auto = 0

    seen = set()            # 這週出現在任何結果裡的網址（正規化）
    per_film = {}           # film_slug → {n_results, pirate urls}
    new_cands = 0
    cost = 0.0
    errors = []
    for f, q in plan:
        for loc, lang in LOCATIONS:
            try:
                items, c = serp(q, loc, lang, auth)
                cost += c or 0
            except Exception as e:
                errors.append(f"{q} [{lang}]: {e}")
                continue
            for it in items:
                url = it["url"]
                norm = tracker.normalize_url(url)
                seen.add(norm)
                domain = tracker.domain_of(url)
                if is_legitimate(url) or is_own(url) or domain in benign:
                    continue
                matched = match_film(f"{it['title']} {url}", films)
                text = f"{it['title']} {it['snippet']} {url}".lower()
                # 相關與否看結果本身，不看是哪個查詢查到的（片名查詢也會帶出無關結果）
                if not ("jao" in text or "人良土兀" in text or matched):
                    continue
                film = matched or f
                if film:
                    slot = per_film.setdefault(film["id"], {"title": film["title"], "urls": set()})
                    is_pirate = domain in pirate_sites_ or norm in known_cases or \
                        (norm in known_cands and known_cands[norm]["status"] != "rejected")
                    if is_pirate or norm not in known_cands:
                        slot["urls"].add(url)
                if norm in known_cases or norm in known_cands:
                    continue
                tracker.execute(
                    "INSERT OR IGNORE INTO candidates (url, domain, film_slug, film_title, film_url, query, source, "
                    "title, snippet, rank, found_date) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (url, domain, (film or {}).get("id"), (film or {}).get("title"), (film or {}).get("url"),
                     f"{q} [{lang}]", "google", it["title"][:300], it["snippet"][:500], it["rank"], today))
                known_cands[norm] = {"status": "new"}
                if matched and domain in pirate_sites_ and auto_file(url, matched, "Google 搜尋，已知盜版站，標題對到片名"):
                    auto += 1
                else:
                    new_cands += 1

    # 成績：每部片一列（沒出現就是 0，也要記，才看得出趨勢）
    if not errors:
        for f in films:
            slot = per_film.get(f["id"], {"urls": set()})
            tracker.execute("INSERT OR REPLACE INTO scores (date, film_slug, film_title, n_pirate, n_results, urls) "
                            "VALUES (?,?,?,?,?,?)", (today, f["id"], f["title"], len(slot["urls"]), None,
                                                     json.dumps(sorted(slot["urls"]))))

    # 搜尋側結案：查詢都成功才判斷「看不到」，避免 API 失敗被當成已清除
    closed, gone = [], []
    if not errors:
        grace = (date.today() - timedelta(days=PASTE_GRACE_DAYS)).isoformat()
        close_cut = (date.today() - timedelta(days=CLOSE_AFTER_DAYS)).isoformat()
        for c in tracker.query("SELECT * FROM cases WHERE status='submitted' AND search_state IN ('pasted','gone')"):
            norm = tracker.normalize_url(c["url"])
            if norm in seen:
                tracker.set_fields(c["id"], serp_last_seen=today)
                if c["search_state"] == "gone":
                    tracker.set_fields(c["id"], search_state="pasted")
                continue
            if (c["google_pasted"] or "9999") > grace:
                continue
            if c["search_state"] != "gone":
                # 第一次沒看到：先標 gone，下週再確認一次（避免單次結果波動就結案）
                tracker.set_fields(c["id"], search_state="gone")
                gone.append(c["id"])
            elif (c["date_submitted"] or "9999") <= close_cut:
                tracker.update(c["id"], "closed", (c["notes"] or "") + f" | 連續兩週搜尋看不到，結案 {today}")
                closed.append(c["id"])

    return {"queries": len(plan) * len(LOCATIONS), "errors": errors, "new_candidates": new_cands,
            "gone": gone, "closed": closed, "cost_usd": round(cost, 4), "auto_filed": auto}


def _film_by_code(films, code):
    return next((f for f in films if f.get("code") == code), None)


def site_run(films):
    """已知盜版站站內搜尋（不用 API）：標題像 JAOfilm 的，或縮圖對到母檔的，列候選。"""
    import fingerprint
    import sitecrawl
    fingerprint._cache = None          # app 常駐，參考庫可能這週才補過，重新載入
    today = date.today().isoformat()
    known = {tracker.normalize_url(r["url"]) for r in tracker.list_all()}
    known |= {tracker.normalize_url(r["url"]) for r in tracker.query("SELECT url FROM candidates")}
    results, errors = sitecrawl.crawl()
    new_cands, fp_hits, auto = 0, 0, 0
    sites = pirate_sites() | set(sitecrawl.SITE_SEARCH)
    for it in results:
        url = it["url"]
        if tracker.normalize_url(url) in known or is_legitimate(url):
            continue
        titled = bool(sitecrawl.LOOKS_LIKE_US.search(f"{it['title']} {url}"))
        fp = fingerprint.match_image_url(it["thumb"]) if it.get("thumb") else None
        fp_ok = bool(fp and fp["match"])
        if not (titled or fp_ok):
            continue
        film = match_film(f"{it['title']} {url}", films) or (_film_by_code(films, fp["code"]) if fp_ok else None)
        note = f"縮圖對到 {fp['code']}（像素相關 {fp['ncc']}）" if fp_ok else ""
        fp_hits += fp_ok
        tracker.execute(
            "INSERT OR IGNORE INTO candidates (url, domain, film_slug, film_title, film_url, query, source, "
            "title, snippet, found_date, thumb, fp_code, fp_dist) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (url, it["domain"], (film or {}).get("id"), (film or {}).get("title"), (film or {}).get("url"),
             it["query"], "site", it["title"][:300], note, today, it.get("thumb"),
             fp["code"] if fp_ok else None, fp["dist"] if fp_ok else None))
        known.add(tracker.normalize_url(url))
        named = match_film(f"{it['title']} {url}", films)
        why = "已知盜版站，" + ("標題對到片名" if named else "縮圖對到母檔")
        if film and it["domain"] in sites and (named or fp_ok) and auto_file(url, film, why,
                                                                              verified=bool(fp_ok and _film_by_code(films, fp["code"]) is film)):
            auto += 1
        else:
            new_cands += 1
    return {"site_results": len(results), "site_new_candidates": new_cands, "site_fp_hits": fp_hits,
            "site_errors": errors, "site_auto_filed": auto}


def run(dry_run=False):
    films = load_films()
    plan = [(f, q) for f in films for q in film_queries(f)] + [(None, q) for q in BRAND_QUERIES]
    if dry_run:
        for f, q in plan:
            print(f"{(f or {}).get('title', '（品牌）'):24} {q}")
        print(f"{len(plan)} 組 × {len(LOCATIONS)} 地區 = {len(plan) * len(LOCATIONS)} 次查詢")
        return {}
    today = date.today().isoformat()
    env = load_env()
    login, pw = env.get("DATAFORSEO_LOGIN"), env.get("DATAFORSEO_PASSWORD")
    if login and pw:
        summary = google_run(films, plan, base64.b64encode(f"{login}:{pw}".encode()).decode())
    else:
        summary = {"queries": 0, "errors": [], "new_candidates": 0, "gone": [], "closed": [], "google": "未設定"}
    try:
        site = site_run(films)
    except Exception as e:
        site = {"site_errors": [f"站內巡查失敗：{type(e).__name__}: {e}"], "site_new_candidates": 0}
    summary.update(site)
    summary["new_candidates"] = summary.get("new_candidates", 0) + site.get("site_new_candidates", 0)
    summary["auto_filed"] = summary.get("auto_filed", 0) + site.get("site_auto_filed", 0)
    (HERE / "logs").mkdir(exist_ok=True)
    with open(HERE / "logs" / "discover.log", "a") as fh:
        fh.write(json.dumps({"date": today, **summary}, ensure_ascii=False) + "\n")
    return summary


if __name__ == "__main__":
    print(json.dumps(run(dry_run="--dry-run" in sys.argv), ensure_ascii=False, indent=1))
