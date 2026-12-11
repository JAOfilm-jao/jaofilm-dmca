# DMCA 策略 v1（2026-12-11，Wilson 定案：B 自建精簡版）

Claude 擬草案 → 與 Gemini 4 Carbon（開 Google 搜尋查證）討論兩輪 → Claude 查證後整合 → Wilson 選 B（2026-12-11）。實作狀態見最後「實作進度」。

<!-- next 10m 確認 v2 u1 @工具 :: 開 DataForSEO 帳號 :: 到 https://app.dataforseo.com/register 註冊並儲值最低額度，然後跟 Claude 說「DMCA 帳號好了」，Claude 會跳出輸入框讓你貼帳密 -->
<!-- next 10m 確認 v2 u0 @工具 :: Google 處理結果信轉寄 :: 在 jaochihwei@gmail.com 設篩選：寄件者 removals@google.com 轉寄到 jao@jaofilm.com（跟 X 的轉寄同一種做法），DMCA 工具才收得到 Google 移除或拒絕的通知 -->

## 現況（資料）

- 84 件全部建於 2026-05 到 06；6/14 之後零件。工具沒壞，是沒人餵網址。
- 26 件下架：X 線上表單 16 件、主機商收信刪除 5 件（MojoHost 3、Razblade 2）、其餘整站掛掉或 404。
- 22 件「已送出」停半年：全是只躲 Cloudflare 的站（igay69、gayforit、boyfriendtv、pornone）或 DataWeb 系主機（4gay、gayvd、gayck）。都有送 Google，但 Google 有沒有從搜尋移除，工具從來沒查過。
- 同站重複：igay69 21 件、x.com 17、yblogs 11、gayforit 6。

## 目標

1. 搜片名、代號、品牌名時，Google 前 30 名看不到盜版（保護 OF／FansOne 收入的真正指標，不是案件數）。
2. Wilson 每週 10 分鐘以內，多數在手機。
3. 不錯發法律聲明，本名不再多曝光（已在 Lumen 的撤不掉）。
4. 出國照樣運作。

## 痛點

| # | 痛點 | 根因 |
|---|---|---|
| P1 | 盜版要自己找，一停整套就停 | 沒有自動發現，整條流程的起點靠人 |
| P2 | 送出前置太多：Chrome 除錯模式、獨立設定檔、複製登入、reCAPTCHA，只能在 M5 | 為了每月幾十條網址做了全自動填表 |
| P3 | 一次一網址，實際是同幾個站反覆 | 資料模型以網址為單位，不是以站 |
| P4 | 送出後沒有結案 | 沒有「Google 已移除」的判斷，也沒有升級或放棄規則 |
| P5 | 介面用系統語言（CF、host、report ID），每案多個按鈕，該自動的還要手按 | 介面照程式模組排，不是照 Wilson 要做的決定排 |
| P6 | Google、X 改版就壞 | Playwright 依賴對方前端 |
| P7 | 看不到成效 | 沒有搜尋結果的量測 |

## 和 Gemini 討論的結論

採用 Gemini 的：
- **SERP 查詢必帶 `safe=off`**，否則成人結果被藏起來，會誤判「很乾淨」。也要查 Google 影片、圖片分頁。
- **不要再維護 Google 表單的自動填寫。** 工具產出整理好的網址清單（依片分組），Wilson 每週貼一次 Google 表單、過一次 reCAPTCHA，約 1 分鐘。表單改版也不會壞。
- **同一批也貼 Bing 版權表單**（連帶 DuckDuckGo、Yahoo）。
- **發現改用：已知盜版站的站內搜尋／最新上傳／sitemap（免費）＋ 每週少量 Google 查詢**（片名 OR 代號合併成一次查詢，每週約 30 次）。DataForSEO 一類按量計費，每月不到 1 美元。
- **判斷「是不是我的片」用縮圖感知雜湊（pHash）**，不靠 AI 看成人畫面。
- **主指標**＝各片查詢 Google 前 30 名中非白名單網址數；「單一網址還在不在索引」只當輔助（`site:` 查詢會有假陰性）。
- **網址還在搜尋結果不要直接重送**：審核中的重送會拖慢；被拒的原樣重送只會再被拒。
- 盜版站換網址、換子網域，所以要量「片名搜尋結果」，不是「舊網址消失」。
- Google 移除後頁尾會出現 Lumen 提示，等於給盜版者一份清單；能從源頭刪檔的（檔案站、X）一定要真的刪，不能只靠 Google 除名。
- 以站分組是為了加快分流，不要期待自己的通知量能讓大站被 Google 降權（分母差太多）。

Claude 反駁、Gemini 同意修正的：
- Gemini 原本說「對成人主機一律停止寄信」。我們的資料顯示 MojoHost、Razblade 會刪。改為**依主機商過去回應紀錄分流**：有回應的繼續自動寄，DataWeb 系與純 Cloudflare 站只送搜尋引擎。
- Gemini 原本說公開表單一張 1,000 網址、有逐網址狀態儀表板：那是 TCRP 會員功能。公開表單官方建議一張 10 到 100 網址；個人案件頁有沒有、準不準要實測。
- Gemini 原本說 Rulta 40 到 69 美元：實際 109 美元起，對每年約百條網址不划算。
- 「Duet 一定會拒絕瀏覽成人站」沒有實測依據，標為未驗證風險。
- TCRP 自己申請：門檻是大量提交需求，我們的量不可能過，**從策略中移除**。

## 兩條路

**A. 付費代辦試一個月**（Gemini 推薦）
- Bruqi 約 29 美元／月起，或 BranditScan 69 美元／月（首月常半價）；兩家都自稱 Google TCRP 夥伴（只有評測站資料，Google 官方沒查到）。
- 好處：今天就開始自動掃描與送件；以代辦公司名義送，本名不再上 Lumen；TCRP 通道不用 reCAPTCHA；第一個月就看清盜版真實分布。
- 代價：每年約 350 到 830 美元；要把片單與授權交給第三方；它們對 X、主機商信件的處理品質要試了才知道。
- 本地工具同時縮小：只留主機商自動寄信＋回信監控＋X 表單，其他暫停。

**B. 自建精簡版**
- 發現：盜版站站內巡查＋每週 30 次 Google 查詢（`safe=off`）＋ pHash 比對 → 候選清單。
- 確認：Telegram 一則訊息列出本週候選，Wilson 在手機一鍵確認（確認即簽署，法律核准點保留在人）。
- 執行：主機商依回應紀錄自動寄；產出 Google／Bing 貼上用清單；X 批次表單。
- 結案：每週量「片名前 30 名盜版數」；Google 已處理且 30 天主機無回應 → 自動結案「搜尋已清除」；被拒的列給 Wilson。
- 代價：開發約 2 到 3 個工作 session，佔用 2027-01-15 前的工具衝刺時間；之後每月維護。
- 巡查排程可放 VPS，出國不受 M5 休眠影響（要另外評估 Gmail 憑證放哪）。

**Claude 建議：先 A 一個月，同時把本地工具縮小。** 理由：工具停擺半年的主因是發現與前置摩擦，付費服務一次解掉這兩個加上本名曝光，試錯成本約台幣一千元；一個月後看它找到多少、送掉多少，再決定續訂或做 B（B 的設計已在上面，屆時不用重談）。

## Claude Duet 分工

- 不讓它看成人頁面、不送表單、不寄信（法律身分與既有決定：AUTOMATION_MAP、SYSTEM_AUDIT #25）。
- 適合它的只有文字工作：每月讀 DMCA 回信與案件狀態，寫一段「哪些站有效、哪些該放棄、下個月做什麼」。
- 但它讀不到 M5 本機儀表板、會吃額度、資料量很小。**現階段不值得接**；選 B 且案件量變大時再評估。

## 不論選哪條都會做

1. **介面重排成三塊**：「要你決定」（確認候選、被拒的案件）、「本週要貼的清單」（一鍵複製 Google／Bing 網址）、「成績」（各片盜版數趨勢）。技術細節收進案件詳情。拿掉「掃描回信」「檢查所有連結」按鈕，全排程。
2. **22 件舊案清掉**：查 Google 是否已移除，依新規則結案或列給你。
3. **刪除**：已棄用的 `browser_filler.py`、`form_filler.py`、`gen_js_filler.py`、`playwright_filler.py`、空的 `dmca.db`；Google 自動填表 `google_dmca.py` 改為產生清單（A 路線時整支停用）。
4. **新的失敗方式與驗證**：清單漏網址（驗證：清單數＝確認數）；主機分流把會回應的主機誤判成不回應（驗證：每月列出各主機回應率）；SERP 沒帶 `safe=off`（驗證：用一部已知有盜版的片查，結果不能是 0）。

## 待你決定

1. 走 A（付費代辦試一個月）還是 B（自建精簡版）？
2. 痛點表有沒有漏掉你實際卡住的地方？
3. 另一個 Gemini 提的點，要不要另開題：不同平台出片加差異化暗記，從源頭查是誰外流（這是剪輯流程的事，不在這個工具）。

## 參考
- Gemini 兩輪原文：本次 session 暫存，未入庫（判斷已整合在上面）。
- Google TCRP 說明：https://support.google.com/legal/answer/7421674 ；FAQ：https://services.google.com/fh/files/misc/tcrp-faq.pdf
- Custom Search JSON API 2027-01-01 停用：https://developers.google.com/custom-search/v1/overview
- Rulta 價格：https://help.rulta.com/en/article/whats-your-pricing-how-it-works-how-much-does-it-cost-stw4fc/
- Bruqi 價格（評測站）：https://dmca-rated.pages.dev/compare/bruqi

## 實作進度（2026-12-11）

已完成：
- 站政策（sites 表）：依實際結果自動分「寄信／只送搜尋引擎」，每週重算；你在「站政策」改過的不再自動改。首次結果：MojoHost 系、Razblade 系、streamtape 等 9 站寄信；igay69、gayforit、boyfriendtv、4gay、filemoon 等 10 站只送搜尋引擎。
- 建案統一走 `filing.py`：只送搜尋引擎的站不寄信；X 不再寄已知無效的 copyright@twitter.com。
- Google 不再自動填表（`google_dmca.py` 等 5 支刪除）。改為「本週要貼」清單：依片分組，三個欄位一鍵複製，Google 與 Bing 各一份，送出後按「已送出」。
- 每週一 10:00 `weekly()`：重算站政策 → 檢查已送網址是否下線 → `discover.py` 查 Google（safe=off）→ 候選與成績 → Telegram 一則摘要。M5 睡著錯過會在 3 天內補跑，重開機後超過 7 天沒跑也會補。
- 結案規則：貼了 Google 14 天後，連續兩週在查詢結果看不到 → 送出滿 30 天就結案「搜尋已清除」；巡查有任何錯誤就不判斷。Google 寄來的移除／拒絕信由 `monitor.py` 逐網址對回案件（移除＝結案，拒絕＝列給你決定）。
- 22 件舊案：已標「6 月已送 Google」，Bing 沒送過，這週清單一次補上（58 條）；等巡查接上後依結案規則處理。
- 介面三塊：要你決定／本週要貼／成績；其他收起來（手動新增、處理中、完成、站政策）。

等 Wilson：DataForSEO 帳號（巡查才會動）、Google 處理結果信轉寄、第一次貼清單。

第二輪（2026-12-11 同日）：
- 站內巡查 `sitecrawl.py`：9 個盜版站的站內搜尋（igay69、4gay、gayvd、gaydudesfucking、gayck、2bgay、gayvids、gayhub、pornone），每週跟 Google 巡查一起跑，不用 API。boyfriendtv、gayforit、gaymaletube 擋機器人（403），只能靠 Google 那一路。
- 縮圖比對 `fingerprint.py`：WORK_MAIN 25 部作品、447 支輸出影片（正片、預告、社群片段），每秒 4 格、每格 4 種裁切存 pHash。站內搜尋結果標題沒寫 JAOfilm 時，縮圖跟母檔差 8 位元以內也列候選，介面會寫「縮圖對到 JF_No6（差 3 位元）」。
- 比對兩道關：指紋差 10 位元內入圍，再回母檔抓那一格比像素相關度，0.75 以上才算對到（母檔要接著）。
- 實測（2026-12-11，9 站真實縮圖）：150 張不相干縮圖零誤判（只用指紋時有 1 張誤判）；16 張確定是 JAOfilm 的縮圖對到 5 張（相關度 0.80 到 0.98）。對不到的 11 張是盜版站自己做的封面，不是片中畫面，拿官網海報比也對不上。所以縮圖比對只抓「直接截片中畫面當縮圖」的盜版，主力仍是標題。
- 新片的輸出檔每週巡查時自動補進參考庫（WORK_MAIN 要接著）。

還沒做：
- 手機確認：現在儀表板只在 M5（localhost）。出國時 M5 也帶著，週報到 Telegram 後開 M5 處理；要不要做手機版另議。
