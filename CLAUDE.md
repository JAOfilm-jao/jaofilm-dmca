# JAOfilm DMCA Tool：CLAUDE.md

## 專案概要

版權侵權自動化執法工具。偵測盜版 → 生成 DMCA notice → 自動寄信 → 填寫 Google 表單 → 監控回信 → 自動確認下架。

本地路徑：`~/Projects/tools/jaofilm-dmca/`
GitHub：`github.com/JAOfilm-jao/jaofilm-dmca`（private）
Dashboard：`http://localhost:5002`（launchd 常駐，開機自動啟動）

---

## 日常使用（2026-12-11 流程重做；全文 `STRATEGY.md`「流程重做」）

原則：每條盜版網址從找到到結案都由工具自己追，Wilson 只在「Google 登入過期」「自動送失敗」「對不上的候選」時被叫。
儀表板 `http://localhost:5002` 由上往下：
1. **狀態列**：要你處理／已解決／自動進行中。
2. **要你決定**：對不上片名或不在已知盜版站的候選；X 表單、主機商補件。
3. **搜尋引擎要你處理**：只有 Google 登入過期、要人工驗證、自動送失敗時才出現（含代填清單）。
4. **每條連結的進度**（12-11，`progress.py`）：每個案件一張卡，固定三格「網頁本身／Google／Bing」，各自的步驟（綠＝做完、框＝自動在等、橘＝要你、灰＝還沒到）和「下一步、哪天」；點開是時間軸。要你的排最上面，已解決的收在最下面。
5. **成績**：每部片在 Google 前 30 名還看得到幾個盜版，目標 0。

時間軸 `events` 表（`tracker.add_event`）：案件備註會被覆蓋，處理經過只靠這張表。會寫入的地方：`tracker.update`（建案、寄信、下架、不追）、`search_removal._set`（Google／Bing 狀態變動）與 `mark_sent`（送出、重送）、`check_all`（網頁檢查結果有變才記）。同一案有多條網址時，每行前面標 `…/videos/665` 這種短網址。`progress.backfill()` 從舊資料補（可重跑，不會重複）。
跟 Wilson 回報也用卡片的說法：幾條已解決、幾條自動進行中、幾條要你處理，有變化的連結各一行；不要一下主機商一下 Cloudflare 地講。週報（`weekly()`）同一個格式。

## 片名要確認過才寫進信裡（12-12）

12-11、12-12 寄給 Cloudflare 和 TubeTraffic 的信把「The Men／Fellows No.6」（盜版站把 TheBoys No.6 改的名）寫成 JAOfilm No.6，巴塞隆納那條 Wilson 也說對錯。原因：只看盜版站標題就認片。
- `cases.film_verified`：'1'＝確認過（縮圖對到同一部母檔，或 Wilson 在表單自己選片，或卡片上按「片名正確」）。
- 沒確認的：主機商／Cloudflare／平台信只寫「an original JAOfilm film」＋片庫網址；Google／Bing 用片庫通稱。不再從盜版網址猜片名（`search_removal._film_for`）。
- 卡片標「（片名未確認）」；手寫的信（像 gaymaletube 那封）也照這條：沒確認的寫盜版站原標題＋「JAOfilm 原創作品」，不要自己對片名。

## 寄信走哪裡（12-12 Wilson 定）

DMCA 信一律從 jao@jaofilm.com 的 Gmail 寄：Wilson 在寄件備份看得到，回信接在同一串。
- **程式寄**（`mailer.send_email`，含每週自動）：Gmail SMTP，`.env` 的 `GMAIL_APP_PASSWORD`（應用程式密碼，程式只取 16 個字母）。寄件人是 info@jaofilm.com（12-12 已設成 jao@ 的 Gmail 寄件別名；別名被刪的話 Gmail 會自動改成 jao@）。沒有這個密碼時才退回 Mailgun，並密件副本給 jao@ 留底。
- **對話裡寄**：可以用 Claude 的 Gmail 連接器，或照樣存 `notices/` 檔再呼叫 `mailer.send_email`。寄出前要 Wilson 說好；寄出後 `tracker.add_event(案號, "page", "寄 DMCA 給…")`，需要時更新 `sites.reason`（連接器寄的還要 `mailer.mark_sent(路徑)`）。

## 自動執行的事

| 排程 | 動作 |
|------|------|
| 建案時 | 查主機 → 站政策是「寄信」才寄主機商／CF；X 走線上表單；其餘標待送搜尋引擎 |
| 每小時 | monitor.py 掃 DMCA 回信（不限天數、翻完所有頁）；Google 回信用 `search_removal.parse_google_reply` 拆「核准」「不處理」兩段，逐條網址寫回 `filings`。核准只代表搜尋結果拿掉，案件不結案（網頁還在就繼續走主機商） |
| 每 8 小時 | 需要你的新案件才傳 Telegram（`logs/.human_notified.json`） |
| 每週一 10:00 | `weekly()`：重算站政策 → 縮圖參考庫 → `discover.run()`（站內巡查＋縮圖；已知盜版站且對得到片名或縮圖的**直接成案** `discover.auto_file`，其餘列候選）→ `check_all()` 查網頁在不在（結果寫 `url_checks`；filemoon 問 API）→ `sr.bing_check()` 開 Bing 案件頁看狀態 → `sr.handle_rejections()`（被拒第一次換說法重送，第二次 gave_up）→ `sr.sync_queue()` → `sr.bing_submit()`（Playwright 填表，每張間隔 35 秒，失敗重試 3 次，欄位核對不過就停）→ `sr.google_submit()`（專用 Chrome；沒登入回 login_needed）→ Telegram：已解決／自動進行中／要你處理三個數字＋有變化的連結各一行＋要你處理的事。錯過 3 天內補跑；重開機後超過 7 天沒跑會補 |

`filings` 表（`search_removal.py`）：每條網址 × 每個搜尋引擎一筆，state＝queued／sent／approved／rejected／gave_up／gone，ticket＝Google 檢舉編號或 Bing 案件編號。**網頁還在不在不拿來判斷搜尋引擎有沒有處理**（12-11 教訓）。Google 送出 30 天沒回＝逾期。
Google 專用瀏覽器：`~/.jaofilm-dmca-chrome` 的 Default 設定檔（跟 X 共用），jao@jaofilm.com 已登入（12-11）。`GoogleBrowser` 用真的 Chrome 開（`--remote-debugging-port=9223`，無畫面）再用 CDP 接上；Playwright 自己開的讀不到登入。登入視窗開著就直接接那個視窗。儀表板「開 Google 登入視窗」也開 9223。
`google_submit()` 每週：先讀報表記錄頁（`google_reports`，背後資料 `legalremovalsintake-pa .../v1/inquiries/<報表ID>`：每條網址第 4 欄 1＝核准、2＝拒絕，第 5 欄 1＝未編入索引）逐條寫回；報表編號對得上、報表裡卻沒有該網址＝當初填錯，排回重送。再填表（`_google_fill`，欄位靠 aria-label，填完核對，提交鈕 `data-test-id=submit-button`），遇 reCAPTCHA 回 captcha 不碰。名字用 `GOOGLE_NAME`＝本名 CHIH WEI / JAO（Wilson 12-11 定；Google 規定姓氏必填、簽名＝「名字 姓氏」；Bing 仍署名 JAO）。送出只認 Google 回傳的報表編號（`_google_send`，右下 reCAPTCHA 標示蓋住按鈕，用 focus＋Enter）；送出 3 天後記錄頁還找不到該編號就排回重送。
儀表板所有 POST 只接受本站 Origin（`_same_origin_only`）。

站政策（`sites` 表）：`email`＝主機商有回應、`search_only`＝寄 30 天沒下架、`benign`＝不是盜版站。`auto=1` 每週依結果重算，介面改過的 `auto=0` 不動。

## 工具檔案

| 檔案 | 用途 |
|------|------|
| `app.py` | **Flask Dashboard**（port 5002，主入口）|
| `templates/index.html` | Dashboard UI（要你決定／本週要貼／成績）|
| `progress.py` | 每條連結一張卡：三格進度、下一步日期、時間軸；`backfill()` 補舊資料 |
| `search_removal.py` | 搜尋引擎下架：`filings` 狀態表、Bing 自動填表與查案件頁、Google 回信解析、被拒重送、Google 專用瀏覽器 |
| `filing.py` | 建案＋站政策（`file_case`、`relearn_policies`），儀表板與巡查都走這裡 |
| `discover.py` | 每週 Google 巡查（DataForSEO）→ 候選、成績、搜尋側結案；再跑站內巡查；`--dry-run` 只印查詢 |
| `sitecrawl.py` | 已知盜版站站內搜尋（`SITE_SEARCH`，不用 API、不登入）；標題像 JAOfilm 的列候選 |
| `fingerprint.py` | 縮圖 pHash：`build` 從 WORK_MAIN 各作品輸出資料夾每秒 4 格建參考庫（`fingerprints.db`，只補新檔）；站內搜尋結果的縮圖先比指紋（≤10 位元）、再回母檔比像素（相關度 ≥0.75）才算對到，對到就列候選 |
| `STRATEGY.md` | 策略 v1 與實作進度 |
| `main.py` | 舊 CLI（調查 + 生成 notice），儀表板不再用 |
| `mailer.py` | Email 批次寄出（含 `--auto-send` 全自動模式）|
| `monitor.py` | Gmail API 掃描**所有** DMCA 回信 → URL 驗證 → 自動標 removed |
| `reinvestigate.py` | RDAP 重查 abuse email（找不到時用）|
| `investigate.py` | WHOIS / IP / Cloudflare 偵測 |
| `generate.py` | 生成 host / cloudflare / google notice |
| `tracker.py` | SQLite CRUD（含 `google_report_id` 欄位）|
| `config.py` | 常數、白名單、平台聯絡方式 |
| `open_chrome_debug.sh` | 開啟 Chrome CDP debug mode |
| `tracker.db` | SQLite：`cases`、`sites`、`candidates`、`scores`（不入 git；改版前備份在 `backups/`）|
| `notices/` | 已生成的 notice 文字檔 |
| `.env` | SMTP 密碼 + API key（不入 git）|
| `.gmail_credentials.json` | Gmail OAuth（不入 git）|
| `.gmail_token.json` | Gmail token（不入 git）|
| `.processed_cf_emails.log` | 已處理信件 ID 記錄（不入 git）|

---

## launchd 管理

```bash
# 重啟 Dashboard
launchctl unload ~/Library/LaunchAgents/com.jaofilm.dmca.plist
launchctl load   ~/Library/LaunchAgents/com.jaofilm.dmca.plist

# 查看 log
tail -f ~/Projects/tools/jaofilm-dmca/logs/app.log
```

---

## Chrome Debug Mode（只剩 Twitter/X 填表需要）

```bash
bash open_chrome_debug.sh
# 驗證：curl -s http://127.0.0.1:9222/json/version
```

- **user-data-dir**：`~/.jaofilm-dmca-chrome`（獨立 profile，與主 Chrome 互不干擾）
- CDP port：`http://127.0.0.1:9222`
- **Twitter/X**：必須登入 **@jaofilm_DMCA**（dmca@jaofilm.com）
  - Google 帳號可用 jaochihwei@gmail.com（dmca@ 是別名，同一帳號）
- **必須在點「填表」前確認開著**

### 首次設定（只需做一次）

```bash
bash open_chrome_debug.sh   # 開啟獨立 Chrome
# → 在開啟的 Chrome 視窗：
#   1. 前往 x.com → 登入 @jaofilm_DMCA
#   2. 關閉 Chrome（登入狀態會保存在 ~/.jaofilm-dmca-chrome）
# → 之後每次執行 open_chrome_debug.sh，@jaofilm_DMCA 就已登入
```

### 為何帳號是關鍵

推特 DMCA 表單的 email 欄位由登入帳號自動帶入且鎖定。
@jaofilm_DMCA 用 dmca@jaofilm.com 註冊 → email domain = jaofilm.com = 被侵權網站 domain → 推特確認版權所有人身分。
（2026-06-12 實測：使用此帳號手動填表後隔天成功下架）

---

## 申請人固定資料

| 欄位 | 值 |
|------|-----|
| First name | CHIH WEI |
| Last name | JAO |
| Company | JAOfilm（品牌名，無需登記）|
| Signature | CHIH WEI JAO（必須完全符合 First + Last）|
| Email | dmca@jaofilm.com（由 @jaofilm_DMCA 帳號自動帶入，不需手動填）|
| Country | Taiwan |
| Copyright URL | https://jaofilm.com/films/{slug}（具體影片頁，從網站 API 帶入：`/films-data` 讀 `wp-json/wp/v2/film`，失敗用 `films.cache.json`；2026-10-24 起 `films.json` 退場，片單 SoT = 網站 film 頁）|

---

## 平台優先順序

1. **Google／Bing** → 斷搜尋流量，每週貼一次清單（2026-12-11 起不再自動填表）
2. **Cloudflare** → email 寄 `abuse@cloudflare.com`（回信會揭露主機商）
3. **主機商** → `mailer.py` 自動寄
4. **PH / XV / Telegram** → `mailer.py` 自動寄

---

## 重要技術注意（2026-06-03 更新）

### Google DMCA 表單

2026-12-11 起不自動填表（Playwright 跟著 Google 改版一直壞）。表單：`https://reportcontent.google.com/forms/dmca_search`，每部片一組（著作說明、授權範例網址、侵權網址），官方建議一張 10 到 100 條。Bing：`https://www.bing.com/webmaster/tools/contentremovalform/ShowContentRemovalForm`（不用登入；Bing 規定一部作品一張）。

### monitor.py 分類邏輯

| 分類 | 判斷條件 | 動作 |
|------|---------|------|
| `cf_receipt` | from: cloudflare.com，不含主機商 | 跳過 |
| `cf_info` | from: cloudflare.com，含「host for the reported domain is」| 解析主機商 → 補寄 |
| `removed` | 任意寄件人，含移除關鍵字 | ping URL → 確認才標 removed |
| `denied` | 任意寄件人，含拒絕關鍵字 | 記備註 |
| `unknown` | 其他 | 記備註 |

- **CF sender**：`abuse@cloudflare.com`（非 `abuse@notify.cloudflare.com`）
- **Gmail query**：`to:jao@jaofilm.com DMCA newer_than:60d`

### 其他注意

- **Cloudflare form 封鎖 bot** → 改用 email，不用填表單
- **簽名驗證**：Google 要求完全符合 First + Last（CHIH WEI JAO）
- **主機商補件**（如 Razorblade）：需提供法人全名 + 偽證聲明
- **Gmail API**：jao@jaofilm.com 帳號，JAOfilm Autoposter GCP 專案
- **subprocess 無 stdin**：twitter_dmca.py 等子程式不可用 `input()`，否則 EOFError crash

---

## .env 格式

```
JAO_SMTP_HOST=smtp.mailgun.org
JAO_SMTP_PORT=587
JAO_SMTP_USER=postmaster@mg.jaofilm.com
JAO_SMTP_PASS=<Mailgun SMTP 密碼>
JAO_ANTHROPIC_API_KEY=<備用>
```

---

## 尚未建立

- 手機確認（見 `STRATEGY.md` 實作進度）
- **自動回覆**：設計決策保持人工確認，避免發出錯誤法律聲明
