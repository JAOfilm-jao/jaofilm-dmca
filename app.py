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
import search_removal as sr
import progress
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
    label = sr.case_label(case["id"])
    return {"type": "auto", "label": label or f"已送出（第 {days} 天）", "color": "yellow"}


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


_OK_ORIGINS = {"http://127.0.0.1:5002", "http://localhost:5002"}


@app.before_request
def _same_origin_only():
    """別的網頁不能偷偷對儀表板發 POST（例如替你確認成案、把網址標成已送）。
    瀏覽器跨站 POST 一定帶 Origin；本機程式（curl）不帶 Origin 的照常可用。"""
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if origin and origin not in _OK_ORIGINS:
            return jsonify({"error": "不接受別的網站送來的請求"}), 403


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
    link_cards, link_counts = progress.cards(human=lambda c: next_action(c)["type"] == "human")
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
        search=sr.summary(), google_todo=sr.groups("google"),
        bing_stuck=[g for g in sr.groups("bing") if any(r["last_error"] for r in sr.rows("bing", ("queued",))
                                                         if r["id"] in g["ids"])],
        overdue=len(sr.google_overdue()), google_status=_google_status(),
        google_form=GOOGLE_FORM, bing_form=BING_FORM,
        scores=scores, score_date=score_date, totals=totals, last_run=last_run,
        cards=link_cards, counts=link_counts,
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
                                       film_slug=film.get("id") or cand.get("film_slug"), source="巡查",
                                       verified=bool(cand.get("fp_code") and film.get("code") == cand.get("fp_code")))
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
    """代填清單送出後按「已送出」：這些網址（filings id）記成已送，之後由回信／案件頁追結果"""
    data = request.get_json(force=True)
    ids = [int(i) for i in data.get("ids") or []]
    if not ids:
        return jsonify({"error": "參數不對"}), 400
    sr.mark_sent(ids, (data.get("ticket") or "").strip() or None)
    return jsonify({"ok": True, "count": len(ids)})


GOOGLE_STATUS = Path(__file__).parent / "logs" / "google_status.json"


def _google_status():
    try:
        return json.loads(GOOGLE_STATUS.read_text())
    except Exception:
        return {}


@app.route("/google-login", methods=["POST"])
def google_login():
    """開專用 Chrome 到 Google 登入頁（固定指令、不吃參數）。登入完不用關，工具會直接接上這個視窗。"""
    subprocess.Popen([sr.CHROME, f"--remote-debugging-port={sr.GOOGLE_PORT}", f"--user-data-dir={sr.PROFILE}",
                      "--profile-directory=Default", "--no-first-run", "https://accounts.google.com/"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return jsonify({"ok": True})


@app.route("/site-policy", methods=["POST"])
def site_policy_route():
    data = request.get_json(force=True)
    domain, policy = (data.get("domain") or "").strip(), data.get("policy")
    if not domain or policy not in ("email", "search_only", "benign"):
        return jsonify({"error": "參數不對"}), 400
    filing.set_site_policy(domain, policy, f"你手動設定 {date.today().isoformat()}", auto=0)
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
            filing.file_case(url, film_title, film_url=film_url, film_slug=film_slug,
                             verified=bool(film_slug))   # Wilson 在表單選了片才算確認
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


@app.route("/film-ok/<int:case_id>", methods=["POST"])
def film_ok(case_id):
    """Wilson 看過影片，確認片名對（12-12）：之後的信和搜尋引擎申訴才寫片名"""
    tracker.execute("UPDATE cases SET film_verified='1' WHERE id=?", (case_id,))
    title = (tracker.query("SELECT film_title FROM cases WHERE id=?", (case_id,)) or [{"film_title": ""}])[0]["film_title"]
    tracker.add_event(case_id, "case", f"Wilson 確認片名：{title}")
    return jsonify({"ok": True})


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
        sr.init()
        tracker.execute("UPDATE filings SET state='queued', attempts=0, last_error=NULL WHERE case_id=?", (case_id,))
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
                filing.file_case(url, film_title, film_url=film_url, film_slug=film_slug, batch_id=batch_id,
                                 verified=bool(film_slug))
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
        if resp.status_code == 200 and _soft_removed(url, resp):
            return 299   # 12-12：回 200 但頁面寫已移除，或被導回首頁／別頁（盜版站刪片常這樣）
        return resp.status_code
    except _req.exceptions.SSLError:
        return -1
    except _req.exceptions.Timeout:
        return -2
    except _req.exceptions.ConnectionError:
        return -3
    except Exception:
        return -9

_REMOVED_TEXT = re.compile(
    r"video (has been|was) (removed|deleted|disabled)|this video (is no longer available|has been removed|was removed|does not exist)|"
    r"video not found|video is not available|removed (due to|for) (a )?(copyright|dmca)|content (has been|was) removed|"
    r"page not found|no longer available|has been deleted|影片已被刪除|影片不存在|视频已被删除|视频不存在", re.I)

def _soft_removed(url, resp):
    """200 的頁面其實已刪除：內文寫已移除，或影片編號不在最後網址裡（被導去首頁或別頁）"""
    from urllib.parse import urlparse
    vid = re.search(r"/(\d{3,})(?:/|$)", urlparse(url).path)
    if vid and vid.group(1) not in resp.url:
        return True
    head = resp.text[:200000]
    title = re.search(r"<title[^>]*>(.*?)</title>", head, re.I | re.S)
    if title and _REMOVED_TEXT.search(title.group(1)):
        return True
    body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", head, flags=re.I | re.S)
    body = re.sub(r"<[^>]+>", " ", body)
    return bool(_REMOVED_TEXT.search(body)) and not re.search(r"<video|og:video", head, re.I)

def _code_to_verdict(code: int):
    """(verdict, label) from HTTP status code"""
    if code == 299:
        return "removed", "頁面已移除（顯示已刪除或被導走）"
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
    row = (tracker.query("SELECT url FROM cases WHERE id=?", (case_id,)) or [None])[0]
    text = candidates[0].read_text(encoding="utf-8", errors="ignore")
    if row and row["url"].split("?")[0].rstrip("/") not in text:
        return []   # 12-12：同網域的舊 notice 不一定是這個案件的（案 86/87 曾被塞進案 47 的網址）
    urls = _re.findall(r'https?://[^\s)>\]]+', text)
    return [u.rstrip('.,;\n') for u in urls
            if "google.com" not in u.lower() and "support.google" not in u.lower() and "jaofilm.com" not in u.lower()]


def check_all():
    """ping 所有 submitted 案件的全部 URL（主 URL + extra_urls）。每週排程跑。"""
    rows = tracker.list_all()
    results = []
    prev = tracker.url_verdicts()               # 只有狀態變了才進時間軸，每週照舊的不洗版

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
        if verdict != "removed" and prev.get(r["url"]) != verdict:
            tracker.add_event(r["id"], "page", {"up": "每週檢查：網頁還在",
                                                "unknown": "每週檢查：無法確認（網站擋自動檢查）"}.get(verdict, label))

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
    """每週一，全自動（12-11 流程重做）：
    找（巡站＋縮圖，明顯的直接成案）→ 查已送網址 → 追結果（Bing 案件頁；Google 回信由每小時 monitor 讀）
    → 被拒換說法重送一次 → 送 Bing（程式填）→ 送 Google（專用瀏覽器，要登入）→ Telegram 只講結果。"""
    start_id = max((e["id"] for e in tracker.events()), default=0)   # 這次跑之前最後一筆，之後的才算「這週有變化」
    _, counts0 = progress.cards()
    changes = filing.relearn_policies()
    try:
        import fingerprint
        if fingerprint.ROOT.exists():
            fingerprint.build(verbose=False)
    except Exception as e:
        print(f"[weekly] fingerprint build: {e}")
    try:
        r = discover.run()
    except SystemExit as e:
        r = {"errors": [str(e)], "new_candidates": 0, "closed": []}
    except Exception as e:
        r = {"errors": [f"{type(e).__name__}: {e}"], "new_candidates": 0, "closed": []}
    pings = check_all()

    errs = []
    def step(name, fn, default):
        try:
            return fn()
        except Exception as e:
            errs.append(f"{name}：{type(e).__name__}: {e}"[:200])
            return default
    step("Bing 查狀態", sr.bing_check, {})
    resent, gave_up = step("被拒處理", sr.handle_rejections, (0, 0))
    step("排入待送", sr.sync_queue, 0)
    bing = step("Bing 送出", sr.bing_submit, {"sent": 0, "failed": 0, "errors": []})
    google = step("Google 送出", sr.google_submit, {"status": "error", "sent": 0})
    overdue = len(sr.google_overdue())
    GOOGLE_STATUS.parent.mkdir(exist_ok=True)
    GOOGLE_STATUS.write_text(json.dumps({"date": date.today().isoformat(), **google}, ensure_ascii=False))
    # 週報跟儀表板同一套說法（12-11）：三個數字 → 有變化的連結各一行 → 要你處理的事
    cards1, counts1 = progress.cards(human=lambda c: next_action(c)["type"] == "human")
    by_case = {}
    for e in tracker.events(after_id=start_id):
        by_case.setdefault(e["case_id"], []).append(e)
    name = {c["id"]: f"{c['domain']} {c['film']}".strip() for c in cards1}
    lane_name = {"page": "網頁", "google": "Google", "bing": "Bing"}
    lines = [f"・{name.get(cid, f'案 {cid}')}：" + "；".join(
        (e["text"] if lane_name.get(e["lane"], "") in e["text"] else f"{lane_name.get(e['lane'], '')} {e['text']}").strip()
        for e in evs[-3:]) for cid, evs in by_case.items()]
    need = []                       # 只有這些要 Wilson 動手
    gst = google.get("status")
    if gst == "login_needed":
        need.append(f"Google 登入過期：待送 {google.get('pending', 0)} 組沒送。儀表板「開 Google 登入視窗」登入一次")
    elif gst == "captcha":
        need.append("Google 送出時要人工驗證，這次沒送。跟 Claude 說「代填 Google」")
    elif gst == "error":
        need.append(f"Google 自動送出錯（{google.get('error', '')[:80]}），待送的留在儀表板代填清單")
    elif gst == "browser_busy":
        need.append("Google 專用 Chrome 開不起來（可能有視窗開著），這次沒送")
    if overdue:
        need.append(f"Google {overdue} 條送出超過 30 天，報表記錄頁還沒結果")
    if r.get("new_candidates"):
        need.append(f"{r['new_candidates']} 個對不上片名的候選要你看是不是盜版")
    if counts1["me"]:
        need.append(f"{counts1['me']} 條連結卡在要你決定")
    if bing.get("failed"):
        need.append(f"Bing {bing['failed']} 張送不出去（{bing['errors'][0][:80]}）")
    if r.get("errors"):
        need.append(f"Google 巡查 {len(r['errors'])} 個錯誤（logs/discover.log）")
    if r.get("site_errors") and len(r["site_errors"]) >= 2 * len(sitecrawl.SITE_SEARCH):
        need.append("站內巡查全部失敗（logs/discover.log）")
    need += errs
    d = counts1["done"] - counts0["done"]
    head = (f"已解決 {counts1['done']}{f'（+{d}）' if d > 0 else ''}・自動進行中 {counts1['auto']}"
            f"・要你處理 {len(need)}")
    if lines or need:
        msg = head
        if lines:
            msg += "\n這週有變化：\n" + "\n".join(lines[:10])
            if len(lines) > 10:
                msg += f"\n還有 {len(lines) - 10} 條，看儀表板"
        if need:
            msg += "\n要你處理：\n" + "\n".join(f"・{x}" for x in need)
        _notify("JAOfilm DMCA 週報", msg + "\nlocalhost:5002", phone="warn" if need else "info")
    print(f"[weekly] {head} lines={len(lines)} need={need}")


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
