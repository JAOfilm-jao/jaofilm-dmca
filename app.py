#!/usr/bin/env python3
"""
JAOfilm DMCA Web App
執行：python3 app.py
開啟：http://localhost:5002
"""

import os
import re
import sys
import json
import uuid
import subprocess
from datetime import date, datetime
from pathlib import Path
from flask import Flask, render_template, request, jsonify, redirect, url_for
from apscheduler.schedulers.background import BackgroundScheduler

sys.path.insert(0, str(Path(__file__).parent))
import tracker
import mailer
from investigate import investigate
import filing
import discover
import sitecrawl
from config import LEGITIMATE_SOURCES

app = Flask(__name__)
scheduler = BackgroundScheduler()

# ── 輔助：判斷案件的「下一步行動」 ─────────────────────────────────────────
# type：human＝要你決定、paste＝在本週貼上清單裡、auto＝系統在等、done＝結束

def next_action(case):
    import json as _json
    status = case["status"]
    notes  = case["notes"] or ""
    state  = case.get("search_state")

    if case.get("pending_action"):
        try:
            action = _json.loads(case["pending_action"])
            label  = {"x_reply": "X 要求補件，草稿待你確認送出"}.get(action.get("type"), "待確認動作")
            return {"type": "human", "label": label, "color": "red", "pending": action}
        except Exception:
            pass

    if status == "removed":
        return {"type": "done", "label": "已下架", "color": "green"}
    if status == "closed":
        return {"type": "done", "label": "搜尋已清除", "color": "green"}
    if status == "ignored":
        return {"type": "done", "label": "已忽略", "color": "grey"}
    if status == "pending":
        return {"type": "auto", "label": "調查中", "color": "yellow"}

    days = (date.today() - date.fromisoformat(case["date_submitted"] or date.today().isoformat())).days
    if filing.is_x(case.get("platform")):
        if not case.get("twitter_report_id"):
            return {"type": "human", "label": "X 表單待送出", "color": "red"}
        return {"type": "auto", "label": f"X 已收件，等審查（第 {days} 天）", "color": "yellow"}
    if "補件" in notes or "missing" in notes.lower():
        return {"type": "human", "label": "主機商要求補件", "color": "red"}
    if state == "rejected":
        return {"type": "human", "label": "Google 拒絕，要不要申訴", "color": "orange"}
    if state == "to_paste" or not case.get("google_pasted"):
        return {"type": "paste", "label": "在本週 Google 清單", "color": "yellow"}
    if state == "gone":
        return {"type": "auto", "label": "搜尋已看不到，滿 30 天自動結案", "color": "yellow"}
    return {"type": "auto", "label": f"已送 Google，等搜尋結果消失（第 {days} 天）", "color": "yellow"}


def enrich_cases(rows):
    flat = []
    for r in rows:
        c = dict(r)
        c["action"] = next_action(c)
        c["is_batch"] = False
        c["days_since"] = ""
        if c["date_found"]:
            days = (date.today() - date.fromisoformat(c["date_found"])).days
            c["days_since"] = f"{days}天前"
        flat.append(c)

    # 依 batch_id 群組；無 batch_id 的維持單筆
    singles = [c for c in flat if not c.get("batch_id")]
    batched: dict = {}
    for c in flat:
        if c.get("batch_id"):
            batched.setdefault(c["batch_id"], []).append(c)

    # 建立 batch group 物件
    _priority = {"red": 0, "yellow": 1, "orange": 2, "green": 3, "grey": 4}
    batch_groups = []
    for bid, members in batched.items():
        primary = min(members, key=lambda c: _priority.get(c["action"]["color"], 5))
        group = {
            "is_batch":        True,
            "batch_id":        bid,
            "domain":          members[0]["domain"],
            "film_title":      members[0]["film_title"],
            "days_since":      members[0]["days_since"],
            "action":          primary["action"],
            "batch_cases":     members,
            # 以最急迫的 case 作為按鈕觸發 ID
            "id":              primary["id"],
            "twitter_report_id": primary.get("twitter_report_id"),
            "google_report_id":  primary.get("google_report_id"),
            "pending_action":    primary.get("pending_action"),
            "url":             primary["url"],
        }
        batch_groups.append(group)

    return singles + batch_groups

# ── 路由 ──────────────────────────────────────────────────────────────────────

FILMS_API = "https://jaofilm.com/wp-json/wp/v2"
FILMS_CACHE = Path(__file__).parent / "films.cache.json"   # 衍生快取（gitignored），網站連不上時用
SERIES_BY_COLLECTION = {"original": "original", "the-boys": "theboys"}   # 其餘（collections、bts）歸 collections


def _fetch_films():
    """片單 SoT = 網站 film 頁（作品代號／演員／發行日，見 jaofilm-child CLAUDE.md「作品身分」）。
    回傳前端既有格式：id(slug)、title、url、series、year、cast，另加 code。"""
    import html
    import json as _json
    import urllib.request

    def get(path):
        req = urllib.request.Request(f"{FILMS_API}{path}", headers={"User-Agent": "jaofilm-dmca"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return _json.load(r)

    collections = {c["id"]: c["slug"] for c in get("/collection?per_page=100&_fields=id,slug")}
    films = []
    for f in get("/film?per_page=100&_fields=slug,link,title,collection,work"):
        slugs = [collections.get(i, "") for i in f.get("collection") or []]
        series = next((SERIES_BY_COLLECTION[s] for s in slugs if s in SERIES_BY_COLLECTION), "collections")
        work = f.get("work") or {}
        date = work.get("release_date") or ""
        films.append({
            "id": f["slug"],
            "code": work.get("code", ""),
            "title": html.unescape(f["title"]["rendered"]),
            "url": f["link"],
            "series": series,
            "year": int(date[:4]) if date[:4].isdigit() else None,
            "cast": work.get("cast", []),
        })
    films.sort(key=lambda x: (x["year"] or 0, x["title"]), reverse=True)
    return films


@app.route("/films-data")
def films_data():
    """片單（供前端 dropdown 用）：讀網站 API，失敗時用上次成功的快取"""
    import json as _json
    try:
        films = _fetch_films()
        FILMS_CACHE.write_text(_json.dumps(films, ensure_ascii=False, indent=2), encoding="utf-8")
        return jsonify(films)
    except Exception as e:
        app.logger.warning(f"films API failed ({type(e).__name__}); using cache")
        if FILMS_CACHE.exists():
            return app.response_class(response=FILMS_CACHE.read_text(encoding="utf-8"),
                                      mimetype="application/json")
        return jsonify([])


GOOGLE_FORM = "https://reportcontent.google.com/forms/dmca_search"
CATALOG_URL = "https://jaofilm.com/films/"
BING_FORM = "https://www.bing.com/webmaster/tools/contentremovalform/ShowContentRemovalForm"   # 不用登入的那一頁（2026-12-11）


def _films_by(key):
    try:
        return {f[key]: f for f in json.loads(FILMS_CACHE.read_text(encoding="utf-8"))}
    except Exception:
        return {}


BING_MAX_URLS = 10   # Bing 一張表單最多 10 條網址，而且一張只能一部作品


def paste_groups(cases, engine):
    """本週要貼的清單：一部片一組（表單每組要「著作說明＋授權範例網址＋侵權網址」）。
    哪部片先看網址本身（盜版站網址常寫 the-boys-10、jaofilm-02），對不到才用案件記的片，
    再對不到就歸「JAOfilm 系列」配片庫頁。已確認下線的網址不放。"""
    col = "google_pasted" if engine == "google" else "bing_pasted"
    by_slug, by_title = _films_by("id"), _films_by("title")
    films = discover.load_films()
    gone = {u for u, v in tracker.url_verdicts().items() if v == "removed"}
    groups = {}
    for c in cases:
        if c["status"] not in ("submitted", "closed") or not c.get("search_state") or c.get(col):
            continue
        if filing.is_x(c.get("platform")):
            continue
        case_film = by_slug.get(c.get("film_slug")) or by_title.get(c.get("film_title"))
        for u in tracker.get_all_urls(c):
            u = u.strip().rstrip(".,;)>]\"'")
            if not u.startswith("http") or filing.is_legitimate(u) or u in gone:
                continue
            film = discover.match_film(u.replace("_", " ").replace("-", " "), films) or case_film
            if film:
                key, title, url = film["url"], film["title"], film["url"]
            elif c.get("film_url"):
                key, title, url = c["film_url"], c.get("film_title"), c["film_url"]
            else:
                key, title, url = CATALOG_URL, "JAOfilm series (multiple episodes)", CATALOG_URL
            g = groups.setdefault(key, {"title": title, "film_url": url, "ids": [], "urls": []})
            if c["id"] not in g["ids"]:
                g["ids"].append(c["id"])
            if u not in g["urls"]:
                g["urls"].append(u)
    out = []
    for g in groups.values():
        if g["film_url"] == CATALOG_URL:
            g["description"] = (f"Original adult films produced and owned by JAOfilm (catalog: {CATALOG_URL}). "
                                "The listed pages host unauthorized copies of these films.")
        else:
            g["description"] = (f'Original adult film "{g["title"]}" produced and exclusively owned by JAOfilm, '
                                f'available officially at {g["film_url"]}. '
                                "The listed pages host or link to unauthorized copies of this film.")
        size = BING_MAX_URLS if engine == "bing" else len(g["urls"]) or 1
        chunks = [g["urls"][i:i + size] for i in range(0, len(g["urls"]), size)]
        for i, chunk in enumerate(chunks):
            part = dict(g, urls=chunk)
            if len(chunks) > 1:
                part["title"] = f'{g["title"]}（{i + 1}/{len(chunks)}）'
            out.append(part)
    return sorted(out, key=lambda g: -len(g["urls"]))


def score_rows():
    rows = tracker.query("SELECT date, film_slug, film_title, n_pirate FROM scores ORDER BY date")
    if not rows:
        return [], None
    dates = sorted({r["date"] for r in rows})
    latest, prev = dates[-1], (dates[-2] if len(dates) > 1 else None)
    cur = {r["film_slug"]: r for r in rows if r["date"] == latest}
    old = {r["film_slug"]: r["n_pirate"] for r in rows if r["date"] == prev} if prev else {}
    out = [{"title": r["film_title"], "n": r["n_pirate"], "prev": old.get(slug)} for slug, r in cur.items()]
    return sorted(out, key=lambda x: (-x["n"], x["title"])), latest


@app.context_processor
def _asset_version():
    """靜態檔用修改時間當 ?v=，改了 CSS 不用手動改版本號"""
    st = Path(__file__).parent / "static"
    return {"v": int(max(f.stat().st_mtime for f in st.glob("*.*")))}


@app.route("/")
def index():
    rows  = tracker.list_all()
    cases = enrich_cases(rows)
    flat  = [dict(r) for r in rows]

    decide_cases = [c for c in cases if c["action"]["type"] == "human"]
    candidates = [dict(r) for r in tracker.query(
        "SELECT * FROM candidates WHERE status='new' ORDER BY film_title IS NULL, film_title, domain, rank")]
    in_progress = [c for c in cases if c["action"]["type"] in ("auto", "paste")]
    done = [c for c in cases if c["action"]["type"] == "done"]
    scores, score_date = score_rows()
    totals = {
        "removed": sum(1 for r in flat if r["status"] == "removed"),
        "closed":  sum(1 for r in flat if r["status"] == "closed"),
        "open":    sum(1 for r in flat if r["status"] in ("pending", "submitted")),
    }
    last_run = None
    log = Path(__file__).parent / "logs" / "discover.log"
    if log.exists() and log.read_text().strip():
        last_run = json.loads(log.read_text().strip().splitlines()[-1])

    return render_template("index.html",
        candidates=candidates, decide_cases=decide_cases,
        google_groups=paste_groups(flat, "google"), bing_groups=paste_groups(flat, "bing"),
        google_form=GOOGLE_FORM, bing_form=BING_FORM,
        scores=scores, score_date=score_date, totals=totals, last_run=last_run,
        in_progress=in_progress, done=done,
        sites=[dict(r) for r in tracker.query("SELECT * FROM sites ORDER BY policy, domain")],
        serp_ready=bool(discover.load_env().get("DATAFORSEO_LOGIN")),
    )


@app.route("/candidate/<int:cand_id>", methods=["POST"])
def decide_candidate(cand_id):
    """候選處理：confirm＝是盜版（建案，等同簽署侵權聲明）、reject＝不是、benign＝整站都不是盜版站"""
    data = request.get_json(force=True)
    decision = data.get("decision")
    rows = tracker.query("SELECT * FROM candidates WHERE id=?", (cand_id,))
    if not rows:
        return jsonify({"error": "找不到候選"}), 404
    cand = dict(rows[0])
    today = date.today().isoformat()
    if decision == "confirm":
        film = _films_by("id").get(data.get("film_slug") or cand.get("film_slug")) or {}
        if filing.find_duplicate(cand["url"]):
            tracker.execute("UPDATE candidates SET status='confirmed', decided_date=? WHERE id=?", (today, cand_id))
            return jsonify({"ok": True, "message": "已有案件"})
        tracker.execute("UPDATE candidates SET status='filing', decided_date=? WHERE id=?", (today, cand_id))

        def work():
            try:
                cid = filing.file_case(cand["url"], film.get("title") or cand.get("film_title") or "JAOfilm series",
                                       film_url=film.get("url") or cand.get("film_url"),
                                       film_slug=film.get("id") or cand.get("film_slug"), source="巡查")
                tracker.execute("UPDATE candidates SET status='confirmed', case_id=? WHERE id=?", (cid, cand_id))
            except Exception as e:
                tracker.execute("UPDATE candidates SET status='new' WHERE id=?", (cand_id,))
                print(f"[candidate error] {cand['url']}: {e}")

        import threading
        threading.Thread(target=work, daemon=True).start()
        return jsonify({"ok": True})
    if decision in ("reject", "benign"):
        tracker.execute("UPDATE candidates SET status='rejected', decided_date=? WHERE id=?", (today, cand_id))
        if decision == "benign":
            filing.set_site_policy(cand["domain"], "benign", f"你標記整站不是盜版 {today}", auto=0)
            tracker.execute("UPDATE candidates SET status='rejected', decided_date=? WHERE domain=? AND status='new'",
                            (today, cand["domain"]))
        return jsonify({"ok": True})
    return jsonify({"error": "decision 不對"}), 400


@app.route("/pasted", methods=["POST"])
def mark_pasted():
    """你在 Google／Bing 表單送出後按「已送出」：這批案件記上日期"""
    data = request.get_json(force=True)
    engine = data.get("engine")
    ids = [int(i) for i in data.get("ids") or []]
    if engine not in ("google", "bing") or not ids:
        return jsonify({"error": "參數不對"}), 400
    today = date.today().isoformat()
    for cid in ids:
        if engine == "google":
            tracker.set_fields(cid, google_pasted=today, search_state="pasted")
        else:
            tracker.set_fields(cid, bing_pasted=today)
    return jsonify({"ok": True, "count": len(ids)})


@app.route("/site-policy", methods=["POST"])
def site_policy_route():
    data = request.get_json(force=True)
    domain, policy = (data.get("domain") or "").strip(), data.get("policy")
    if not domain or policy not in ("email", "search_only", "benign"):
        return jsonify({"error": "參數不對"}), 400
    filing.set_site_policy(domain, policy, f"你手動設定 {date.today().isoformat()}", auto=0)
    return jsonify({"ok": True})


@app.route("/google-rejected/<int:case_id>", methods=["POST"])
def google_rejected(case_id):
    """Google 拒絕後你的決定：resend＝放回下週清單、drop＝不追了（忽略）"""
    choice = request.get_json(force=True).get("choice")
    if choice == "resend":
        tracker.set_fields(case_id, search_state="to_paste", google_pasted=None)
    elif choice == "drop":
        tracker.update(case_id, "ignored")
    else:
        return jsonify({"error": "choice 不對"}), 400
    return jsonify({"ok": True})


@app.route("/add", methods=["POST"])
def add_case():
    url        = request.form.get("url", "").strip()
    film_title = request.form.get("film_title", "JAOfilm series").strip()
    film_url   = request.form.get("film_url", "").strip() or None
    film_slug  = request.form.get("film_slug", "").strip() or None

    if not url:
        return jsonify({"error": "URL 不能為空"}), 400

    dup = filing.find_duplicate(url)
    if dup:
        return jsonify({"error": f"此網址已有案件 #{dup['id']}（{dup['status']}）", "duplicate": True,
                        "case_id": dup["id"]}), 409
    if filing.is_legitimate(url):
        return jsonify({"error": "這是合法來源，不需要申訴"}), 400

    def work():
        try:
            filing.file_case(url, film_title, film_url=film_url, film_slug=film_slug)
        except Exception as e:
            print(f"[file_case error] {url}: {e}")

    import threading
    threading.Thread(target=work, daemon=True).start()
    return jsonify({"ok": True, "message": f"正在調查 {url}，稍後重新整理查看結果"})


@app.route("/update/<int:case_id>", methods=["POST"])
def update_case(case_id):
    status = request.form.get("status")
    notes  = request.form.get("notes", "")
    if status:
        tracker.update(case_id, status, notes or None)
    return redirect(url_for("index"))


@app.route("/fill-twitter/<int:case_id>", methods=["POST"])
def fill_twitter(case_id):
    """觸發 twitter_dmca.py 填表（自動合併所有待送 Twitter cases）"""
    rows = tracker.list_all()

    # 找觸發的 case
    _row = next((r for r in rows if r["id"] == case_id), None)
    if not _row:
        return jsonify({"error": "案件不存在"}), 404
    trigger = dict(_row)

    if trigger.get("twitter_report_id"):
        return jsonify({
            "error": "duplicate_twitter",
            "report_id": trigger["twitter_report_id"],
        }), 409

    # 收集待送 Twitter cases：若觸發 case 有 batch_id，只取同 batch；否則只取這一筆
    trigger_batch = trigger.get("batch_id")

    def _is_pending_twitter(r):
        d = dict(r)
        platform  = (d.get("platform") or "").lower()
        is_tw     = platform in ("twitter/x", "twitter", "x")
        status_ok = d.get("status") in ("submitted",)
        no_report = not d.get("twitter_report_id")
        same_batch = (d.get("batch_id") == trigger_batch) if trigger_batch else (d["id"] == case_id)
        return is_tw and status_ok and no_report and same_batch

    pending = sorted(
        [dict(r) for r in rows if _is_pending_twitter(r)],
        key=lambda x: x["id"]
    )

    if not pending:
        pending = [trigger]

    cases_payload = [
        {
            "id": c["id"],
            "url": c["url"],
            "title": c["film_title"] or "JAOfilm series",
            **({"original_url": c["film_url"]} if c.get("film_url") else {}),
        }
        for c in pending
    ]

    subprocess.Popen(
        ["/opt/homebrew/bin/python3.11", "-u", "twitter_dmca.py",
         json.dumps(cases_payload)],
        cwd=str(Path(__file__).parent)
    )

    urls_preview = ", ".join(f"#{c['id']}" for c in pending)
    return jsonify({
        "ok": True,
        "message": f"已啟動 Twitter/X DMCA 填表，共 {len(pending)} 個案件（{urls_preview}），請查看 Chrome",
        "case_count": len(pending),
    })


@app.route("/set-twitter-report/<int:case_id>", methods=["POST"])
def set_twitter_report(case_id):
    """手動設定 twitter_report_id"""
    data      = request.get_json(force=True)
    report_id = (data.get("report_id") or "").strip()
    if not report_id:
        return jsonify({"error": "report_id 不能為空"}), 400
    tracker.set_twitter_report_id(case_id, report_id)
    rows = tracker.list_all()
    case = next((r for r in rows if r["id"] == case_id), None)
    if case:
        notes_add = f" | Twitter/X DMCA submitted {date.today().isoformat()}"
        tracker.update(case_id, case["status"], (case["notes"] or "") + notes_add)
    return jsonify({"ok": True})


@app.route("/twitter-dmca-reported", methods=["POST"])
def twitter_dmca_reported():
    """twitter_dmca.py 自動回報案件編號（支援單一 case_id 或多個 case_ids）"""
    data      = request.get_json(force=True)
    report_id = data.get("report_id")
    if not report_id:
        return jsonify({"error": "缺少 report_id"}), 400

    # 支援 case_ids（list）或舊版 case_id（單一）
    case_ids = data.get("case_ids") or ([int(data["case_id"])] if data.get("case_id") else None)
    if not case_ids:
        return jsonify({"error": "缺少 case_id 或 case_ids"}), 400

    for cid in case_ids:
        tracker.set_twitter_report_id(int(cid), report_id)

    return jsonify({"ok": True, "report_id": report_id, "updated": case_ids})


@app.route("/reopen/<int:case_id>", methods=["POST"])
def reopen_case(case_id):
    """重新開啟被誤標 removed 的案件，清除所有「已完成」標記讓流程重跑"""
    rows = tracker.list_all()
    case = next((dict(r) for r in rows if r["id"] == case_id), None)
    if not case:
        return jsonify({"error": "案件不存在"}), 404
    note = (case.get("notes") or "") + f" | 手動重開 {date.today().isoformat()}（重新送出）"
    tracker.update(case_id, "submitted", note)
    try:
        import sqlite3
        db_path = Path(__file__).parent / "tracker.db"
        con = sqlite3.connect(db_path)
        # 清除 date_removed + twitter_report_id，讓填表按鈕重新出現
        con.execute("UPDATE cases SET date_removed=NULL, twitter_report_id=NULL WHERE id=?", (case_id,))
        # 非 X 案件：重新放進本週貼上清單
        con.execute("UPDATE cases SET search_state='to_paste', google_pasted=NULL, bing_pasted=NULL "
                    "WHERE id=? AND lower(coalesce(platform,'')) NOT IN ('twitter/x','twitter','x')", (case_id,))
        con.commit(); con.close()
    except Exception as e:
        print(f"[reopen] DB 清除失敗: {e}")
    return jsonify({"ok": True, "new_status": "submitted"})


@app.route("/send-pending/<int:case_id>", methods=["POST"])
def send_pending(case_id):
    """確認送出 pending_action（目前支援 x_reply）"""
    import json as _json
    rows = tracker.list_all()
    case = next((r for r in rows if r["id"] == case_id), None)
    if not case or not case["pending_action"]:
        return jsonify({"error": "找不到待送出草稿"}), 404

    action = _json.loads(case["pending_action"])
    notice = {
        "subject": action["subject"],
        "to":      action["to"],
        "body":    action["body"],
        "path":    None,
    }
    ok = mailer.send_email(notice)
    if ok:
        tracker.clear_pending_action(case_id)
        notes = (case["notes"] or "") + f" | {action.get('type','reply')} 已送出 {date.today().isoformat()}"
        tracker.update(case_id, case["status"], notes)
        return jsonify({"ok": True, "message": f"已送出至 {action['to']}"})
    return jsonify({"error": "寄信失敗"}), 500


@app.route("/add-bulk", methods=["POST"])
def add_bulk():
    """批量新增侵權 URL（一次最多 20 個）"""
    data       = request.get_json(force=True)
    urls       = [u.strip() for u in (data.get("urls") or []) if u.strip()][:20]
    film_title = data.get("film_title", "JAOfilm series").strip() or "JAOfilm series"
    film_url   = data.get("film_url", "").strip() or None
    film_slug  = (data.get("film_slug") or "").strip() or None

    if not urls:
        return jsonify({"error": "沒有 URL"}), 400

    # 只有 > 1 個 URL 時才賦予 batch_id（單一 URL 不需要群組）
    batch_id = f"b{date.today().strftime('%Y%m%d')}{uuid.uuid4().hex[:6]}" if len(urls) > 1 else None

    def process_all():
        for url in urls:
            try:
                if filing.find_duplicate(url) or filing.is_legitimate(url):
                    print(f"[bulk skip] {url}")
                    continue
                filing.file_case(url, film_title, film_url=film_url, film_slug=film_slug, batch_id=batch_id)
            except Exception as e:
                print(f"[bulk error] {url}: {e}")

    import threading
    threading.Thread(target=process_all, daemon=True).start()
    return jsonify({"ok": True, "message": f"正在處理 {len(urls)} 個網址，稍後重新整理查看結果"})


_FILEMOON = re.compile(r"^https?://(?:www\.)?(filemoon\.[a-z]+)/[de]/([a-z0-9]+)", re.I)


def _ping_url(url: str) -> int:
    """回傳 HTTP status code；連線失敗回傳負數"""
    import requests as _req
    m = _FILEMOON.match(url)
    if m:   # 頁面永遠 200（前端殼），影片刪了只有 API 會回 404（2026-12-11 實測）
        url = f"https://{m.group(1)}/api/videos/{m.group(2)}/details"
    try:
        resp = _req.get(
            url, timeout=12, allow_redirects=True,
            headers={"User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )},
            verify=True,
        )
        return resp.status_code
    except _req.exceptions.SSLError:
        return -1
    except _req.exceptions.Timeout:
        return -2
    except _req.exceptions.ConnectionError:
        return -3
    except Exception:
        return -9

def _code_to_verdict(code: int):
    """(verdict, label) from HTTP status code"""
    if code == 404:
        return "removed", "404：已刪除"
    if code == 410:
        return "removed", "410：永久移除"
    if code == 200:
        return "up", "200：仍在線"
    if code in (301, 302, 307, 308):
        return "up", f"{code}：重新導向（仍活著）"
    if code == 403:
        return "unknown", "403：拒絕存取（無法確認）"
    if code == -1:
        return "unknown", "SSL 錯誤（無法確認）"
    if code == -2:
        return "unknown", "連線逾時（無法確認）"
    if code == -3:
        return "check", "連線拒絕（可能下架，請手動確認）"
    return "unknown", f"HTTP {code}（無法確認）"

def _get_extra_urls_from_notice(case_id: int, domain: str) -> list:
    """從 notice 檔案解析 extra URLs（DB 無記錄時的 fallback）"""
    import re as _re
    notices_dir = Path(__file__).parent / "notices"
    domain_safe = (domain or "").replace(".", "_")
    # 優先找 case-ID 命名的檔案
    candidates = list(notices_dir.glob(f"*_c{case_id}_google.txt"))
    if not candidates:
        candidates = list(notices_dir.glob(f"*_{domain_safe}_google.txt"))
    if not candidates:
        return []
    text = candidates[0].read_text(encoding="utf-8", errors="ignore")
    urls = _re.findall(r'https?://\S+', text)
    return [u.rstrip('.,;\n') for u in urls
            if "google.com" not in u.lower() and "support.google" not in u.lower()]


def check_all():
    """ping 所有 submitted 案件的全部 URL（主 URL + extra_urls）。每週排程跑。"""
    rows = tracker.list_all()
    results = []

    for r in rows:
        if r["status"] not in ("submitted", "pending"):
            continue
        domain = r["domain"] or ""

        # 收集全部 URL（DB extra_urls → fallback 解析 notice 檔案）
        all_urls = tracker.get_all_urls(r)
        if len(all_urls) == 1:
            extras_from_notice = _get_extra_urls_from_notice(r["id"], domain)
            if extras_from_notice:
                # 寫入 DB 供下次使用
                extras_new = [u for u in extras_from_notice if u != r["url"]]
                if extras_new and not r["extra_urls"]:
                    tracker.set_extra_urls(r["id"], extras_new)
                all_urls = list(dict.fromkeys([r["url"]] + extras_from_notice))

        # 逐一 ping
        url_results = []
        for u in all_urls:
            code = _ping_url(u)
            v, lbl = _code_to_verdict(code)
            url_results.append((u, code, v, lbl))
            tracker.record_url_check(u, v, code, date.today().isoformat())

        # 主 URL 決定整體 verdict（其餘 URL 僅統計）
        primary_code    = next((code for u, code, v, lbl in url_results if u == r["url"]), -9)
        verdict, label  = _code_to_verdict(primary_code)

        n_total = len(url_results)
        n_down  = sum(1 for _, _, v, _ in url_results if v == "removed")

        if n_total > 1:
            label = f"{label}（{n_down}/{n_total} URL 已下線）"

        # 只有主 URL 404/410 才自動標記 removed
        if verdict == "removed":
            tracker.update(r["id"], "removed",
                           f"自動偵測 {label} ({date.today().isoformat()})")
            _notify("JAOfilm DMCA ✅", f"{domain} 已確認下架（{n_down}/{n_total}）", phone="info")

        results.append({
            "id": r["id"], "domain": domain, "url": r["url"],
            "code": primary_code, "verdict": verdict, "label": label,
            "n_total": n_total, "n_down": n_down,
        })

    confirmed = sum(1 for r in results if r["verdict"] == "removed")
    up        = sum(1 for r in results if r["verdict"] == "up")
    need_check = sum(1 for r in results if r["verdict"] == "check")
    return {"results": results, "confirmed": confirmed, "up": up, "need_check": need_check}


REPASTE_DAYS = 60   # Google／Bing 通常幾週內處理完；滿 60 天網址還在就再送一次


def requeue_still_live(today=None):
    """送過 Google／Bing 滿 REPASTE_DAYS 天、網址還沒全部確認下線的案件，排回本週待貼。
    擋機器的站（403／429）算「還在」：重送一條已下線的網址沒有壞處，漏掉一條還在的才有。"""
    today = today or date.today()
    verdicts = tracker.url_verdicts()
    out = {"google": [], "bing": []}
    for r in tracker.list_all():
        c = dict(r)
        if c["status"] != "submitted" or not c.get("search_state") or filing.is_x(c.get("platform")):
            continue
        urls = [u for u in tracker.get_all_urls(c) if u.startswith("http") and not filing.is_legitimate(u)]
        if not urls or all(verdicts.get(u) == "removed" for u in urls):
            continue
        for engine, col in (("google", "google_pasted"), ("bing", "bing_pasted")):
            sent = c.get(col)
            if sent and (today - date.fromisoformat(sent)).days >= REPASTE_DAYS:
                fields = {col: None}
                if engine == "google":
                    fields["search_state"] = "to_paste"
                tracker.set_fields(c["id"], **fields)
                out[engine].append(c["id"])
    return out


@app.route("/api/cases")
def api_cases():
    rows  = tracker.list_all()
    cases = enrich_cases(rows)
    return jsonify(cases)

# ── macOS 通知 ────────────────────────────────────────────────────────────────

def _notify(title, message, phone=None):
    """Mac 通知；phone='info'/'warn' 時也送 Telegram（共用通知層 jao-notify，見 mac-workflow CLAUDE.md）。
    只有背景發生、Wilson 不在電腦前也該知道的事才送手機。"""
    try:
        subprocess.run([
            "osascript", "-e",
            f'display notification "{message}" with title "{title}"'
        ], check=False)
    except Exception:
        pass
    if phone:
        try:
            subprocess.run(["/opt/homebrew/bin/jao-notify", phone, "dmca", message],
                           capture_output=True, timeout=40, check=False)
        except Exception:
            pass

# ── 背景排程 ──────────────────────────────────────────────────────────────────

def scheduled_monitor():
    """每小時自動跑 monitor.py"""
    result = subprocess.run(
        [sys.executable, "monitor.py"],
        capture_output=True, text=True,
        cwd=str(Path(__file__).parent)
    )
    if "處理了" in result.stdout and "0 封" not in result.stdout:
        _notify("JAOfilm DMCA", "✅ 自動處理了新的 Cloudflare 回信")
    print(f"[scheduler] monitor ran: {result.stdout.strip()[-200:]}")


HUMAN_NOTIFIED = Path(__file__).parent / "logs" / ".human_notified.json"   # 已傳過 Telegram 的案件 id


def check_human_actions():
    """每 8 小時檢查需要人工處理的案件：Mac 通知顯示總數；
    Telegram 只在出現「還沒通知過的」案件時傳，避免同一批舊案件每 8 小時洗版。"""
    rows = tracker.list_all()
    cases = enrich_cases(rows)
    human_needed = [c for c in cases if c["action"]["type"] == "human"]
    try:
        notified = set(json.loads(HUMAN_NOTIFIED.read_text()))
    except Exception:
        notified = None   # 第一次執行：現有案件當作已知，不補發
    current = {c["id"] for c in human_needed}
    new = [c for c in human_needed if notified is not None and c["id"] not in notified]
    if human_needed and not new:
        labels = ", ".join(c["domain"] for c in human_needed[:3])
        _notify("JAOfilm DMCA ⚠️", f"{len(human_needed)} 個案件需要你處理：{labels}")
    if new:
        labels = ", ".join(c["domain"] for c in new[:5])
        _notify("JAOfilm DMCA ⚠️", f"{len(new)} 個新案件需要你處理：{labels}（共 {len(human_needed)} 件待處理，見 localhost:5002）",
                phone="warn")
    HUMAN_NOTIFIED.parent.mkdir(exist_ok=True)
    HUMAN_NOTIFIED.write_text(json.dumps(sorted(current)))   # 處理掉的會移出，日後再變回需要處理會再通知

# ── 啟動 ──────────────────────────────────────────────────────────────────────

def weekly():
    """每週一：重算站政策 → 檢查已送網址是否下線 → 巡查 Google → Telegram 一則摘要"""
    changes = filing.relearn_policies()
    pings = check_all()
    # 12-11 暫停：網頁還在不代表 Google 沒處理（Google 只管搜尋結果），重送要看 Google／Bing 自己的回覆。等流程重做
    requeued = {"google": [], "bing": []}
    # 縮圖參考庫：WORK_MAIN 有接上才補（只算新輸出的檔，新片自動進來）
    try:
        import fingerprint
        if fingerprint.ROOT.exists():
            fingerprint.build(verbose=False)
    except Exception as e:
        print(f"[weekly] fingerprint build: {e}")
    try:
        # 還沒接 DataForSEO：不跑巡查、不當錯誤通知（儀表板上方有提示）
        r = discover.run()   # 沒設 DataForSEO 時只跑站內巡查
    except SystemExit as e:
        r = {"errors": [str(e)], "new_candidates": 0, "closed": []}
    except Exception as e:
        r = {"errors": [f"{type(e).__name__}: {e}"], "new_candidates": 0, "closed": []}
    flat = [dict(x) for x in tracker.list_all()]
    n_paste = sum(len(g["urls"]) for e in ("google", "bing") for g in paste_groups(flat, e))
    parts = []
    if r.get("new_candidates"):
        parts.append(f"{r['new_candidates']} 個新候選待確認")
    if n_paste:
        parts.append(f"{n_paste} 條網址待貼 Google／Bing")
    n_re = len(set(requeued["google"]) | set(requeued["bing"]))
    if n_re:
        parts.append(f"{n_re} 件送過 {REPASTE_DAYS} 天網址還在，已排回待貼")
    if pings.get("confirmed"):
        parts.append(f"{pings['confirmed']} 件確認下架")
    if r.get("closed"):
        parts.append(f"{len(r['closed'])} 件搜尋已清除結案")
    if changes:
        parts.append("站政策變動：" + "、".join(f"{d}→{n}" for d, o, n, w in changes))
    if r.get("errors"):
        parts.append(f"Google 巡查有 {len(r['errors'])} 個錯誤（看 logs/discover.log）")
    if r.get("site_errors") and len(r["site_errors"]) >= 2 * len(sitecrawl.SITE_SEARCH):
        parts.append("站內巡查全部失敗（看 logs/discover.log）")
    if parts:
        _notify("JAOfilm DMCA 週報", "；".join(parts) + "。開 localhost:5002", phone="warn" if r.get("errors") else "info")
    print(f"[weekly] {parts}")


if __name__ == "__main__":
    # 加 mailer.py --auto-send 支援
    scheduler.add_job(scheduled_monitor,   "interval", hours=1,   id="monitor")
    scheduler.add_job(check_human_actions, "interval", hours=8,   id="human_check")
    # M5 睡著錯過時，醒來 3 天內補跑一次
    scheduler.add_job(weekly, "cron", day_of_week="mon", hour=10, id="weekly",
                      misfire_grace_time=3 * 24 * 3600, coalesce=True)
    # 重開機後排程在記憶體裡會遺失：上次巡查超過 7 天就 5 分鐘後補跑
    try:
        _log = Path(__file__).parent / "logs" / "discover.log"
        _last = json.loads(_log.read_text().strip().splitlines()[-1])["date"] if _log.exists() else "2000-01-01"
        if (date.today() - date.fromisoformat(_last)).days > 7:
            from datetime import timedelta as _td
            scheduler.add_job(weekly, "date", run_date=datetime.now() + _td(minutes=5), id="weekly_catchup")
    except Exception as e:
        print(f"[weekly catchup] {e}")
    scheduler.start()

    print("\n🚀  JAOfilm DMCA Dashboard")
    print("    http://localhost:5002\n")
    app.run(host="127.0.0.1", port=5002, debug=False)
