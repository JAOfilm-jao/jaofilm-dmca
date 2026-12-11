"""已知盜版站的站內搜尋巡查（策略 v1 第二輪，不經 Google，抓剛上傳、還沒被 Google 收錄的）。

做法：對 SITE_SEARCH 裡每個站打它的站內搜尋頁，抓出「連結＋標題＋縮圖」，
標題或網址像 JAOfilm 作品的就是候選；縮圖交給 fingerprint.py 比對母檔（改了標題也抓得到）。
只讀公開搜尋頁（GET），不登入、不下載影片。站擋機器人（403）就跳過，記在結果裡。

站內搜尋網址格式是 2026-12-11 實測可用的；站改版抓不到時，在 SITE_SEARCH 改或刪。
"""
import re
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, quote_plus

import requests

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}

# 網域 → 搜尋網址（{q} 會換成查詢字）。2026-12-11 實測 200；boyfriendtv、gayforit、gaymaletube 回 403 沒列。
SITE_SEARCH = {
    "igay69.com":           "https://igay69.com/?s={q}",
    "4gay.com":             "https://www.4gay.com/search/{q}/",
    "gayvd.com":            "https://www.gayvd.com/search/{q}/",
    "gaydudesfucking.com":  "https://www.gaydudesfucking.com/search/{q}/",
    "gayck.com":            "https://www.gayck.com/search/{q}/",
    "2bgay.com":            "https://www.2bgay.com/search/{q}/",
    "gayvids.tv":           "https://www.gayvids.tv/search/{q}/",
    "gayhub.com":           "https://www.gayhub.com/search/{q}/",
    "pornone.com":          "https://pornone.com/search?q={q}",
}
QUERIES = ["jaofilm", "jao film"]
LOOKS_LIKE_US = re.compile(r"(?i)jao\W*film|人良土兀")


class _Links(HTMLParser):
    """收集 <a> 的 href、title、裡面的 <img>（含 lazy-load 屬性）與文字。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items, self._cur = [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self._cur = {"href": a["href"], "title": a.get("title") or "", "img": None, "alt": "", "text": []}
        elif tag == "img" and self._cur is not None and not self._cur["img"]:
            src = a.get("data-src") or a.get("data-original") or a.get("data-lazy-src") or a.get("data-thumb") or a.get("src")
            if src and not src.startswith("data:"):
                self._cur["img"] = src
                self._cur["alt"] = a.get("alt") or ""

    def handle_data(self, data):
        if self._cur is not None:
            self._cur["text"].append(data.strip())

    def handle_endtag(self, tag):
        if tag == "a" and self._cur is not None:
            self.items.append(self._cur)
            self._cur = None


NAV = re.compile(r"(?i)[?&](q|s|query|kt_lang)=|/(search|suche|zoeken|buscar|recherche|ricerca|pesquisa|sok|tansaku)(/|\?|$)|href=")


def _is_nav(url, img):
    """搜尋頁本身、換語言、分頁這類連結，或縮圖是 svg 圖示的，都不是影片。"""
    return bool(NAV.search(url)) or img.lower().split("?")[0].endswith(".svg")


def parse_results(html, base):
    p = _Links()
    p.feed(html)
    seen, out = set(), []
    for it in p.items:
        if not it["img"]:
            continue                        # 搜尋結果卡片都有縮圖；沒縮圖的多半是選單、分類
        url = urljoin(base, it["href"]).split("#")[0]
        if url in seen or url.rstrip("/") == base.rstrip("/") or _is_nav(url, it["img"]):
            continue
        seen.add(url)
        title = it["title"] or it["alt"] or " ".join(t for t in it["text"] if t)
        out.append({"url": url, "title": title.strip()[:300], "thumb": urljoin(base, it["img"])})
    return out


def crawl(sites=None, queries=QUERIES, pause=2.0):
    """回傳 (結果清單, 錯誤清單)。結果每筆：url、title、thumb、domain、query。"""
    results, errors = [], []
    for domain, tmpl in (sites or SITE_SEARCH).items():
        for q in queries:
            url = tmpl.format(q=quote_plus(q))
            try:
                r = requests.get(url, headers=UA, timeout=20)
                if r.status_code != 200:
                    errors.append(f"{domain} [{q}]: HTTP {r.status_code}")
                    continue
                for it in parse_results(r.text, r.url):
                    it.update(domain=domain, query=f"{domain} 站內搜尋：{q}")
                    results.append(it)
            except Exception as e:
                errors.append(f"{domain} [{q}]: {type(e).__name__}")
            time.sleep(pause)
    # 同網址只留一筆
    uniq = {}
    for it in results:
        uniq.setdefault(it["url"], it)
    return list(uniq.values()), errors


if __name__ == "__main__":
    res, errs = crawl(queries=["jaofilm"])
    hits = [r for r in res if LOOKS_LIKE_US.search(r["title"] + " " + r["url"])]
    for h in hits[:40]:
        print(h["domain"], "|", h["title"][:60], "|", h["url"][:80])
    print(len(res), "results,", len(hits), "look like JAOfilm; errors:", errs)
