# JAOfilm DMCA Tool：CLAUDE.md

## 專案概要

版權侵權自動化執法工具。偵測盜版 → 生成 DMCA notice → 自動寄信 → 填寫 Google 表單 → 監控回信 → 自動確認下架。

本地路徑：`~/Projects/tools/jaofilm-dmca/`
GitHub：`github.com/JAOfilm-jao/jaofilm-dmca`（private）
Dashboard：`http://localhost:5002`（launchd 常駐，開機自動啟動）

---

## 日常使用（策略 v1，2026-12-11 起；全文 `STRATEGY.md`）

每週一 Telegram 收到週報後，開 `http://localhost:5002`，由上往下三塊：
1. **要你決定**：巡查找到的候選（是盜版／不是／整站都不是）、X 表單待送、Google 拒絕、主機商補件。按「是盜版」＝你確認侵權，系統建案並依站政策寄信。
2. **本週要貼**：依片分組的 Google／Bing 清單（片名先從網址判斷，例如 the-boys-10；對不到歸「JAOfilm 系列」配片庫頁；已確認下線的網址不列；Bing 每組最多 10 條），三個欄位一鍵複製，貼進表單送出後按「全部已送出」。Google 不再自動填表。
3. **成績**：每部片在 Google 前 30 名還看得到幾個盜版，目標 0。

手動新增網址、處理中、完成、站政策都在頁面下方收起來的區塊。

## 自動執行的事

| 排程 | 動作 |
|------|------|
| 建案時 | 查主機 → 站政策是「寄信」才寄主機商／CF；X 走線上表單；其餘標「待貼 Google／Bing」 |
| 每小時 | monitor.py 掃 DMCA 回信；Google 移除信＝結案「搜尋已清除」（網頁也掉＝已下架），拒絕信＝列給你 |
| 每 8 小時 | 需要你的新案件才傳 Telegram（`logs/.human_notified.json`） |
| 每週一 10:00 | `weekly()`：重算站政策 → ping 已送網址（每條結果記在 `url_checks` 表；filemoon 頁面永遠 200，改問 `/api/videos/<code>/details`）→ 送過 Google／Bing 滿 60 天（`REPASTE_DAYS`）網址沒全部確認下線的案件排回待貼（擋機器的 403／429 算還在）→ `discover.py` 查 Google（DataForSEO、safe=off；沒設就跳過）→ WORK_MAIN 有接上就補縮圖參考庫（新輸出的檔）→ 站內巡查＋縮圖比對 → 候選＋成績＋搜尋側結案 → Telegram 摘要。錯過 3 天內補跑；重開機後超過 7 天沒跑會補 |

站政策（`sites` 表）：`email`＝主機商有回應、`search_only`＝寄 30 天沒下架、`benign`＝不是盜版站。`auto=1` 每週依結果重算，介面改過的 `auto=0` 不動。
結案：貼 Google 14 天後連續兩週查不到、送出滿 30 天 → `closed`（搜尋已清除）。巡查有錯誤時不判斷。

## 工具檔案

| 檔案 | 用途 |
|------|------|
| `app.py` | **Flask Dashboard**（port 5002，主入口）|
| `templates/index.html` | Dashboard UI（要你決定／本週要貼／成績）|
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
