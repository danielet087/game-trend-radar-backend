# Game Trend Radar — 主後端

本 Repo 負責 Steam 候選、資格與官方 Followers；內容補充由 `game-trend-radar-content-backend` 負責，網站位於 `game-trend-radar`。直播收集器另拆為獨立 Repo。

## 現行流程

1. 台灣時間每日 00:00：`steam-two-phase.yml` 更新未來 365 天候選，檢查商店確切日期與成人內容，再做第三方初篩。
2. 台灣時間 03:00–23:00 的每小時排程：`steam-official-daily-catchup-250.yml` 從持久化佇列查官方 Followers，每輪最多 8 次、每個台灣日最多 168 次（2026-12-22 起）、至少間隔 30 秒，收集限時 35 分鐘、整個工作上限 60 分鐘以預留收尾時間；遇限流停止並保存冷卻與斷點。Cloudflare 觸發與 GitHub runner 開始執行仍可能延遲。
   佇列順序（2026-12-22 擁有者改）：Twitch 優先之後，先查優先的，剩下的次數才查冷門的，兩邊都從最快上市的開始查；同一天上市的先查願望清單名次前面的，過了上市日的排在同一邊最後。查詢失敗過的當天排在全部最後，隔天起排在自己那一邊的最後輪替；同一款在兩個不同日子都被 Steam 拒絕（401／403）就一直排在全部最後，因為每次拒絕都會讓整個佇列停 24 小時；這些遊戲列在佇列狀態檔的 `refused_games`（哪幾天、代碼、Steam 回了什麼），看門狗會通知，要查出那款是什麼問題（擁有者 2026-12-22）。冷門是不在 Steam 熱門願望清單排名裡、官方和第三方人數也都不到 3,000 的，其餘都是優先。排名缺少或超過 48 小時就不分冷門，先查可能過 5,000 的（官方或第三方人數 3,000 以上：第三方 ≥4,000 的第一次查詢、接近門檻與已收錄的複查），再查第三方查不到人數的第一次查詢，最後才是 90 天保底複查，同一層內上市日近的先。當天的確切日期候選名單不再列出的每日候選（已上市、日期改掉、未通過篩選）不送請求，之後名單再列出就回到佇列。
3. 官方 Followers 達 5,000 後，再確認 Steam 商店的確切日期，寫入 `data/steam_upcoming_master.json` 並送內容事件。
4. 內容後端取得正式大圖／2x 圖、語言、中文名稱、TAG，合併 AppID 檔與公開索引；事件送達不等於完成發布。
5. 內容後端每日 07:30／19:30 對帳：檢查已接受的主清單是否已發布，並補齊缺漏內容。每輪最多 60 款，保留未完成與失敗清單。
6. 公開網站從精簡 `data/catalog.json` 讀清單；詳細頁先讀單款 `data/games/{appid}.json`，相似遊戲另外載入。

### Twitch 新作補入 Steam

Twitch 正式收錄的新作是獨立入口：Twitch ID → Helix 的 IGDB ID → IGDB 官方 Steam 外部 ID，並驗證原始收錄觀眾至少 7,000 人。Steam 身分、正式遊戲類型、台灣完整上市日與成人內容規則仍須通過。可用的真實官方 Followers 直接沿用；缺少 GroupID 或官方 Followers 不再阻擋收錄，`followers`、`follower_checked_at`、`follower_source` 保存為 `null`，前端顯示「未取得／收錄依據 Twitch」。不以 0 代替未知，也不修改一般 Steam 來源的 5,000 Followers 門檻。IGDB 沒有 Steam 連結仍保留待確認，每日重查。

每輪既有 hourly 工作先以不可變 Git／資料庫快照驗證 Twitch 身分鏈，再查 Steam 商店 metadata。收錄後同步保存主清單、匯入狀態與 checkpoint 的 `twitch_admitted_candidates` 回條，移除待查群組及其一般來源副本。重建 frozen／每日佇列會讀取這份獨立收錄證據，避免同一款因缺少 GroupID 被重新加入；官方數值、請求歷史與 Community 冷卻均保留。舊版因 metadata 暫時失敗而未完成收錄的候選仍可續跑。

若 Steam 台灣商店的完整上市日與 Store Browse 時間戳日期不同，已驗證 Twitch 身分的遊戲可採用同 AppID 的 `appdetails cc=TW l=tchinese` 完整日期進月曆。保存日期來源、查證時間與 `steam_taiwan_store_date_authoritative` 政策，同時保留真實 UTC、換算後台灣日期及衝突診斷，不改寫原始時間戳。

主清單的日期只在遊戲重新排到 Followers 查證時才會更新，Steam 之後延期或提前上市的遊戲會留在舊日期。每日流程整理主清單時讀內容後端發布的 `data/store_facts.json`（Store Browse 台灣商店，一天 4 次），主清單時間和 Steam 目前的上市時間差超過 12 小時就改用 Steam 的（兩個時間都還沒到、也就是還沒上市的遊戲，2026-12-06 起 Steam 時間一改就跟，擁有者：「還沒上市的遊戲 Steam 時間一改就跟」）：已上市（時間已過、Steam 沒說還在即將推出；Store Browse 對已上市的遊戲不給這個旗標）或商店顯示完整日期的算已查證、照常進月曆；改成只標月份、季、年或文字的先移出月曆，等每日查證重新確認完整日期；被這一步移出的遊戲，Steam 日期一變回確定就補回（時間相同也補）。以台灣商店日期為準的遊戲、新舊時間都在 60 天前的歷史資料、超過一天沒更新的商店資料都不動，讀不到商店資料時主清單照舊。改動記在 `MASTER_STORE_FACT_RELEASE` 日誌。

Twitch 沒在追蹤的待查列（2026-12-07）：Steam 台灣區讀不到、但同一個 AppID 在美國區讀得到的，算「台灣買不到」（`taiwan_store_unavailable`），不再當暫時錯誤每小時重試，改成一天查一次；Twitch 停止追蹤後也用收進時存下的 Twitch 證據照查，台灣重新開放就照一般流程收。上市滿 30 天（美國商店的上市日，沒有就用 IGDB 的確切日）還買不到就停止，狀態標 `ended`、`taiwan_unavailable_month_after_release`，`note` 寫「已上市超過一個月、未在台灣上市」。Twitch 追蹤已經結束（不是等上市的暫停）的待查列直接收尾（`ended`、`twitch_tracking_ended`，原本在等的理由留在 `waiting_reason`），不留在等待中；版本升級時，舊版留下的待查列不論理由都重新判斷一次。手動執行時填 `recheck_appids`（逗號分隔的 AppID），可以不等 Twitch 恢復追蹤、現在就用存下的證據重查這幾款（只在準備那一步有效）。

主清單及 `data/twitch_steam_import_state.json` 持久化後，送 `steam_game_twitch_discovered` 內容事件；未知 Followers 隨事件保留未知，內容後端重新核對不可變 Twitch 證據與 Steam metadata 後發布。事件失敗保留重試。來源證據 `twitch_admission` 隨清單、內容、索引與成長紀錄保存，正常更新不能移除已接受的來源；後來取得的真實官方數值不能被未知值覆蓋。沿用既有 `CONTENT_BACKEND_TOKEN`，不新增 Secrets。

Community 一回 429，官方 worker 和成長追蹤都停到隔天 03:00（`Retry-After` 更長就照它），之後每天先只查 1 款，Steam 真的給了數字才恢復，下一輪起用低一級的量（每小時 8、7、6 款，最低 6 款；2026-12-23 起，擁有者同意），不自動換查詢身分。成長追蹤被擋也一樣停，但不降佇列的級數，也不能替佇列解除。退到哪一級、被擋的紀錄存在 checkpoint 的 `community_limit`，公開在狀態快照的 `follower_limit`；5xx 與連線、XML 錯誤另計次數，15 分鐘開始、每次加倍、最長 24 小時（2026-11-26 起；之前 5xx 一律 24 小時，Steam 週三例行維護的一次 503 就停了一整天）；401／403 冷卻 24 小時；成功一次才重設。唯一的 Community 冷卻保存在官方 worker checkpoint。Twitch importer 只查商店 metadata、讀官方快取及建立候選，不能自行查 Community，也不另存 Community 冷卻副本。商店 metadata 按 5／10／20／30 分鐘退避；一般 metadata 網路或解析失敗按 5 分鐘開始、最長 1 小時逐次退避。期限只決定何時可再查，實際執行仍依原排程與共用鎖。Community 冷卻期間仍可用真實官方 Followers 快取完成核對。日期衝突與資格排除仍每日核對；來源失效或不再合格的未收錄候選撤回 Twitch 優先資格，原一般候選恢復，不重設已查進度與官方結果。

手動測試可在 Actions → `Steam official Followers - hourly bounded queue` → Run workflow，選 `main`、`trigger_source=manual`、`target_slot` 留空，勾選 `skip_cooldown`。此選項預設關閉，只略過這次 Followers 的冷卻檢查，依目前輪替順序測試最多 1 款；群組 API 與商店 metadata 的重試不受影響。CLI 同時要求 `GITHUB_EVENT_NAME=workflow_dispatch` 與 `SCHEDULE_TRIGGER_SOURCE=manual`，Cloudflare／其他事件不能啟用。測試前不清除持久化冷卻；有效且群組吻合的 XML 成功才依原規則清除現行冷卻。若再次 429 或查詢失敗，立即停止，保存結果與退避，且不縮短原現行／舊佇列尚未到期的期限。這個選項只對本輪有效，不改自動排程或後續政策。同一頁的 `after_block` 要擁有者同意才用：`switch-identity` 換另一個身分查（還在被擋時先查 1 款），`raise-level` 把退下來的款數加回一級。

官方 Followers 工作現在先準備群組 ID：沿用合法的既有 `group_id64`，缺少者透過 Steam 官方 `ResolveVanityURL`（`vanityurl=AppID`、`url_type=3`）解析。沿用既有 `STEAM_WEB_API_KEY` Secret，以 `x-webapi-key` header 傳送，不把 key 放進 URL、紀錄或狀態 JSON；禁止轉址。一般與 Twitch 共用既有工作，Twitch 優先，每輪至多 20 次、每次至少隔 1 秒、準備時間至多 120 秒，每個 AppID 不在同輪重試，不新增 Cron。API 回應 `success=42` 才代表本次無符合群組；Twitch 優先候選隔 3 小時再確認，一般候選隔 24 小時；缺 key、429、403、網路錯誤與格式錯誤各自記錄，不能宣稱遊戲沒有群組。群組 API 有獨立冷卻，準備可在 Community 冷卻期間執行，但不清除原 Community 冷卻、不取得或捏造 Followers。更新群組對應後，官方 XML 只查已解析的合法群組 ID；未知者保留待解析，不能改查 `/games/{appid}/memberslistxml` 迴避限制。apply 每次以最新正式候選來源重新核對，保留並行完成數值、已解析 ID 與較新解析紀錄，不從舊批次重建已撤回的 Twitch 候選。

2026-10-02 已確認七筆舊六小時冷卻紀錄全部完成遷移，清除其失效欄位並移除持續執行的遷移程式及舊查詢模式。原始紀錄與遷移證據保留在 Git 歷史；現行測試只驗證仍使用的商店重試、官方佇列及收錄／發布行為。

### Cloudflare 定時觸發

2026-10-03 起，以下三項定時工作由既有 [Cloudflare 排程控制器](https://github.com/danielet087/game-trend-radar-twitch-backend/tree/main/scheduler/cloudflare) 透過 `workflow_dispatch` 觸發。原 GitHub `schedule` 已移除，保留手動與必要的 push/CI 入口；執行時間、共用鎖、冷卻和查詢流程維持原樣。Twitch 新作繼續進入既有官方 Followers 佇列，優先處理，不另設查詢排程。

| Workflow | 台灣定時工作 | 外部 `workflow_dispatch` 輸入 |
|---|---|---|
| `steam-two-phase.yml` | 每日 00:00 | `trigger_source=cloudflare`、`target_slot`、`refresh_today=true` |
| `steam-official-daily-catchup-250.yml` | 03:00–23:00 每小時 | `trigger_source=cloudflare`、`target_slot` |
| `steam-public-growth.yml` | 每日 01:15 | `trigger_source=cloudflare`、`target_slot` |

`target_slot` 使用原訂分鐘的 UTC ISO timestamp，例如台灣 2026-10-03 03:00 是 `2026-10-02T19:00:00Z`。run-name 包含原樣的 `slot=`，讓觸發器查證同一時段是否已送出。Followers 定時工作若開始時已跨入下一個台灣小時，就跳過該舊時段；準備 Twitch 候選後、查詢 Community 前再檢查一次。daily discovery 與 growth 的外部時段必須仍屬本日，錯誤時段或缺少 timezone 會停止。

每日重建在 collection 前持久化 `daily_refresh_slot` 與 `last_reset_date_taipei`，且核對候選 `anchor_date`。相同定時 slot 重送會沿用候選與初篩斷點；遷移當天已存在同日候選、但尚無 marker 時，只補 marker 並續跑，不清空斷點。人工 `refresh_today=true` 仍可強制重建。已落地的 pipeline 進度也在後續步驟失敗時保存。原 Followers 共用鎖、冷卻、Twitch 優先佇列與內容事件保持相同流程。

### 排程與佇列狀態快照

發布流程（`jobs/publish_steam.py`）會呼叫 `adapters/scheduler_status.py`，只讀正式來源並產生 `data/scheduler_queue_status.json`，不發任何查詢、不消耗佇列、不改 checkpoint 或快取。剩餘數量與排序沿用官方 collector 的 `make_queue()`：已有新鮮數值者剔除，到期回查者重新列入，Twitch 保留優先輪替，缺少群組 ID 且 XML 回傳 HTML 者另列暫停。JSON 同時保留官方請求時間軸、來源更新時間、今日官方佇列成功／429 次數、冷卻與下一個可嘗試的排程時段；時段只代表機會，不保證觸發或查詢成功。昨日初篩不能標成今日完成。

狀態隨既有 hourly 工作的 Twitch 準備／收錄、每 10 筆成功或中斷 checkpoint，以及每日 discovery 重建／結束儲存；沒有新增 Cron 或 Steam 查詢。新的 batch／attempt 會記錄執行 ID，舊資料沒有 ID 時不臆造連結。`generated_at` 是狀態快照產生時間，來源各自的時間列於 `source`。前端須搭配 GitHub Actions 真實狀態判斷被取消或強制中斷的執行，不能將舊 `active` 快照當成仍在查詢。若每日與 hourly 同時寫快照，僅快照衝突可從合併後來源重新產生；checkpoint／主清單衝突仍停下，不能為了顯示狀態覆蓋進度。

## 資料責任

| 資料 | 負責方 | 用途 |
|---|---|---|
| `steam_candidates*.json`、`steam_prefilter_state.json` | 主後端 | 候選、日期／內容篩選與第三方初篩進度 |
| `steam_upcoming_master.json` | 主後端 | 已接受的官方 Followers 與日期 |
| `twitch_steam_import_state.json` | 主後端 | Twitch 反查的收錄、待查與內容事件重試 |
| `experiments/steam_official_daily_catchup/checkpoint.json` | 主後端 | 動態補漏、官方結果、事件送出與冷卻 |
| `scheduler_queue_status.json` | 主後端唯讀匯出器 | 官方佇列排序、暫停原因、時間軸與來源新鮮度 |
| 公開 `data/games/{appid}.json` | 發布器＋內容後端 | 可公開的單款完整紀錄，保留已上市歷史 |
| 公開 `catalog.json`、月份檔、清單檔、舊格式檔 | 同次發布產生 | 同一份資料的各種讀取格式 |
| 公開 `content_refresh_status.json` | 內容後端 | 補齊完成數、待補欄位、失敗與重試時間 |

主後端的 `radar_backend/adapters/public_catalog.py` 與內容後端的同名模組定義相同前端投影。新增前端欄位時需同步兩份投影契約，避免其中一個發布器漏欄位。

## 發布保護

- 來源 JSON 格式錯誤或權威清單空白時停止，避免批次刪除既有遊戲。
- 發布衝突時重新讀取最新前端、合併單款內容並重建索引；不直接把舊版整份 JSON rebase 回去。
- 資料筆數沒變但 Followers／TAG／圖片變更，仍會更新內容版本指紋。
- 已上市遊戲保留；明確的日期／成人排除仍由既有資格規則處理。
- 不將「已送內容事件」「工作成功結束」當成「全年候選完整覆蓋」。

## 已知覆蓋限制

第三方初篩可能低估關注人數；未查得資料與官方限流仍可能造成延遲。2026-11-09 起，今日日期與內容篩選合格、未來一年內的既有候選，依最新實際官方量測判斷回查期限：≥5,000 每 1 天、3,000～4,999 每 3 天、<3,000 每 30 天。今日第三方初篩達 4,000 時加快為每日官方回查；第三方數字只用於排程，收錄仍須通過官方數字及原本商店日期／內容門檻。

到期回查與初次補漏共用既有 hourly 工作、請求上限及冷卻鎖，未失敗的初次查詢優先於定期回查。已上市並收錄的遊戲仍由成長追蹤工作追至上市後第 30 天。回查採用 hourly、舊快取及成長追蹤中最新的真實時間；失敗或 429 不覆蓋舊數字、不更新量測時間，也不將舊結果誤算成本次完成。退出今日合格候選集的作品不會僅憑歷史斷點重新入列。

即將上市頁只顯示未來 45 天；完整公開待上市資料可由月曆與 TAG 探索瀏覽。這個顯示範圍差異不是發布缺漏。

## 驗證

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

早期 CM、第三方來源與初次補漏實驗保留於 [歷史研究](docs/steam-research-history.md)，其中舊排程／私人 Repo 說明不代表現況。

## 獨立直播後端

- [YouTube 後端](https://github.com/danielet087/game-trend-radar-youtube-backend)：自己的程式、測試與 Secrets，只更新前端 `data/youtube_live.json`。
- [Twitch 後端](https://github.com/danielet087/game-trend-radar-twitch-backend)：自己的程式、測試與 Secrets，每小時更新 Twitch 快照、追蹤、歷史、Steam 對照與反查佇列。

本 Repo 已移除直播收集器與對應 workflows，避免重複執行；既有 Git 歷史、Actions 紀錄及前端直播 JSON 保留。Steam 流程及 Secrets 維持原有設定。Twitch 每小時收集由獨立後端與 Cloudflare 排程負責。

## 代跑的工作

`collect.yml`、`pages-deploy.yml`、`radar-insights.yml`、`radar-watchdog.yml`、`collect-nintendo.yml`、`watch-nintendo-launches.yml` 執行的是同專案其他 Repo 的程式。目前只能手動執行，正式排程還沒有切換過來。這裡的執行紀錄是公開的，前三支網站工作的程式一律經過 `scripts/quiet.sh`，每小時收集只跑一支自己不印內容的腳本；規則由 `tests/test_site_jobs.py` 檢查。

## 後端架構

共用核心、工作結果契約與分批遷移範圍，見 [後端架構文件](docs/backend-architecture.md)。執行 Python 工作前請安裝 `requirements.txt`；執行離線測試請安裝 `requirements-dev.txt`。

## 一般限制級作品的通用內容判斷

收集與內容發布共用 `radar_core.domain.mature_content`，依當前官方介紹判斷主要內容，所有 AppID 使用相同規則。
Descriptor 3（Adult Only Sexual Content）直接排除；descriptor 4 不單獨當成色情判決，會補查同一 AppID 的官方介紹。
一般暴力、裸露、戀愛與分級警語不直接排除；明確以色情為主要內容的介紹／H 場景等遊戲特徵仍排除。
缺少資料、遇限流、身分不符或題材證據衝突時標記 `content_review`，保留完整候選，下次每日收集自動重查。
補查有單次請求數上限並沿用間隔，不因一款資料不足而阻止其他遊戲。
舊清單中僅有 descriptor 4 的排除會重新判斷；歷史 AppID 更正不再作為收錄白名單。
