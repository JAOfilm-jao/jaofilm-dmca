"""建案與站的寄信政策（策略 v1，見 STRATEGY.md）。

file_case()：一條確認過的盜版網址 → 查主機 → 依站政策決定寄不寄主機商／Cloudflare 信
→ 非 X 案件標成「待貼 Google／Bing」。Google 不再自動填表，改由每週貼上清單。

站政策（sites 表）：
  email        主機商收信會處理（例：MojoHost、Razblade）→ 照寄
  search_only  寄了 30 天以上都沒結果 → 不寄，只送搜尋引擎
  benign       不是盜版站（評論站等），發現時不再列候選
沒在表上的新站預設 email：先寄一次，Cloudflare 回信會揭露真主機。
auto=1 的政策每次 relearn_policies() 依實際結果重算；Wilson 手動設的（auto=0）不動。
"""
import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import tracker
from config import LEGITIMATE_SOURCES
from generate import generate_host, generate_cloudflare, generate_platform
from investigate import investigate

HERE = Path(__file__).parent
SEARCH_ONLY_AFTER_DAYS = 30


def is_legitimate(url: str) -> bool:
    d = tracker.domain_of(url)
    return any(d == s or d.endswith("." + s) for s in LEGITIMATE_SOURCES)


def is_x(platform_name) -> bool:
    return (platform_name or "").lower() in ("twitter/x", "twitter", "x")


def site_policy(domain: str) -> str:
    rows = tracker.query("SELECT policy FROM sites WHERE domain=?", (domain,))
    return rows[0]["policy"] if rows else "email"


def set_site_policy(domain, policy, reason, auto=0):
    tracker.execute(
        "INSERT INTO sites (domain, policy, reason, auto, updated) VALUES (?,?,?,?,?) "
        "ON CONFLICT(domain) DO UPDATE SET policy=excluded.policy, reason=excluded.reason, "
        "auto=excluded.auto, updated=excluded.updated",
        (domain, policy, reason, auto, date.today().isoformat()))


def relearn_policies():
    """依案件結果重算 auto 站政策。回傳 [(domain, 舊, 新, 理由)]。"""
    manual = {r["domain"] for r in tracker.query("SELECT domain FROM sites WHERE auto=0")}
    current = {r["domain"]: r["policy"] for r in tracker.query("SELECT domain, policy FROM sites")}
    by_domain = {}
    for c in tracker.query("SELECT * FROM cases WHERE platform IS NULL OR platform=''"):
        by_domain.setdefault(c["domain"], []).append(c)
    cutoff = (date.today() - timedelta(days=SEARCH_ONLY_AFTER_DAYS)).isoformat()
    changes = []
    for domain, cases in by_domain.items():
        if not domain or domain in manual:
            continue
        removed = [c for c in cases if c["status"] == "removed"]
        stale = [c for c in cases if c["status"] in ("submitted", "closed")
                 and (c["date_submitted"] or "9999") <= cutoff]
        if removed:
            new, why = "email", f"{len(removed)} 件寄信後下架"
        elif stale:
            new, why = "search_only", f"{len(stale)} 件寄信超過 {SEARCH_ONLY_AFTER_DAYS} 天沒下架"
        else:
            continue
        if current.get(domain) != new:
            changes.append((domain, current.get(domain), new, why))
        set_site_policy(domain, new, why, auto=1)
    return changes


def file_case(url, film_title, film_url=None, film_slug=None, batch_id=None, source="手動", verified=False):
    """建案＋依政策寄信。回傳 case_id。呼叫前要先查重與排除合法來源。
    verified（12-12）：片名確認過（縮圖對到母檔，或 Wilson 自己選的片）才寫進信裡；
    只靠盜版站標題對到的不算（盜版站會亂標，曾把 TheBoys No.6 對成 JAOfilm No.6）。"""
    inv = investigate(url)
    inv["domain"] = tracker.domain_of(url)
    case_id = tracker.add(url, film_title, inv, batch_id=batch_id, film_url=film_url)
    tracker.execute("UPDATE cases SET film_verified=? WHERE id=?", ("1" if verified else "0", case_id))
    tracker.add_event(case_id, "case", f"片名 {film_title}：" + ("已確認" if verified else "只看盜版站標題，信裡不寫片名"))
    named, named_url = (film_title, film_url) if verified else (None, None)
    today = date.today().strftime("%Y-%m-%d")
    safe = inv["domain"].replace(".", "_").replace("/", "_")
    notices = HERE / "notices"
    os.makedirs(notices, exist_ok=True)

    platform = inv.get("platform") or {}
    policy = site_policy(inv["domain"])
    sent = "未寄信"
    if platform:
        if platform.get("email") and not is_x(platform.get("name")):
            (notices / f"{today}_{safe}_platform.txt").write_text(
                generate_platform(url, inv["domain"], named, platform["name"], film_url=named_url))
            sent = "平台 email"
        elif is_x(platform.get("name")):
            sent = "X 走線上表單"
    elif policy == "email":
        if inv["abuse_emails"]:
            (notices / f"{today}_{safe}_host.txt").write_text(generate_host(
                url, inv["domain"], named, inv["hosting_org"], inv["abuse_emails"][0], film_url=named_url))
        if inv["is_cloudflare"]:
            (notices / f"{today}_{safe}_cloudflare.txt").write_text(
                generate_cloudflare(url, inv["domain"], named, film_url=named_url))
        sent = "主機商／CF email"
    else:
        sent = "此站只送搜尋引擎（主機商不回應）"

    if sent not in ("未寄信", "X 走線上表單", "此站只送搜尋引擎（主機商不回應）"):
        subprocess.run([sys.executable, "mailer.py", "--auto-send"],
                       capture_output=True, text=True, cwd=str(HERE))

    tracker.update(case_id, "submitted", f"{source}建案 {date.today().isoformat()}：{sent}")
    fields = {"film_slug": film_slug}
    if not is_x(platform.get("name")):
        fields["search_state"] = "to_paste"
    tracker.set_fields(case_id, **fields)
    return case_id


def find_duplicate(url):
    norm = tracker.normalize_url(url)
    for r in tracker.list_all():
        if r["url"] == url or tracker.normalize_url(r["url"]) == norm:
            return r
    return None
