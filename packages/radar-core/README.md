# radar-core

遊戲雷達後端共用的純規則、工作結果契約、資料庫儲存及發布流程。版本 `0.2.0`，支援 Python 3.12 以上，沒有執行期第三方套件依賴。匯入套件不會查詢 API 或啟動收集工作；資料庫操作必須明確呼叫。保留既有收錄規則及 `JobResult` 行為。

## 資料庫

所有來源的資料只存在資料庫（Turso 主庫，D1 備援）。`radar_core.storage.primary` 讀寫已啟用的
Turso namespace；缺少憑證、來源未啟用或讀取失敗均中止，沒有 Git 或本機檔案的替代路徑。
所有外部收集應在租約之外完成，CAS 重播只合併已凍結觀測。

`primary.read_files/read_json` 提供固定版本讀取；`write_files` 只修改明確指定的檔案，
需要 `base_generation` 與固定 `operation_id`。Twitch evidence 使用 namespace、generation 與
manifest digest；切換前用 Git SHA 記錄的舊證據，仍由資料庫裡保存的歷史對映解析。

儲存使用 SQLite-compatible schema v2；主庫權限、過期 writer fencing、待備援及證據保留均存於 DB。
D1、可攜式 SQL 匯出與 GC 共用相同完整性檢查。

## 安裝

在主後端 repository 中開發：

```sh
python -m pip install -e packages/radar-core --no-build-isolation
python -m unittest discover -s packages/radar-core/tests -v
```

其他 repository 應在 requirements 固定不可變的完整 commit SHA，並指向套件子目錄：

```text
radar-core @ git+https://github.com/danielet087/game-trend-radar-backend.git@<40-character-commit-sha>#subdirectory=packages/radar-core
```

升級核心時，在同一個 PR 中更新固定 SHA 並跑 consumer 的規則測試；請勿依賴會移動的 `main`。既有 `scripts/twitch_steam_admission.py` 入口由各 consumer 保留作為相容轉接，以免需要一次修改全部 importer。收錄門檻與日期政策保持既有行為。

## 純收錄規則

`radar_core.domain.twitch_admission` 提供原有 Twitch 入選證據驗證、Steam 台灣日期判斷及既有證據保留函式；網路請求與資料保存由各後端負責。

## 工作結果

```python
from radar_core.jobs import JobResult, JobStatus

result = JobResult(
    job="steam_growth",
    status=JobStatus.COMPLETE,
    collection_complete=True,
    state_persisted=True,
    requires_publication=True,
    published=True,
    target_slot="2026-10-08",
    input_revision="source-revision",
)
assert result.successful
receipt = result.to_dict()
```

只有確認收集涵蓋範圍完整且狀態已保存，才能標記 `COMPLETE`。需要公開資料的工作另外要求 `published=True` 才算成功。發布失敗可以保留已完成的收集證據，但 `successful` 必須是 `False`。

`PARTIAL`、`COOLING_DOWN`、`SKIPPED`、`FAILED` 分別表示部分完成、等待冷卻、這次略過與執行失敗；皆不等於本次成功。已成功過而略過的工作應沿用外部保存的成功回條，不能把略過結果製造成新的成功紀錄。

所有布林欄位只接受真正的 `bool`，不接受 `0`、`1` 或文字。`to_dict()` 包含 `schema_version: 1`，供 workflow、排程控制器與測試使用相同契約。`JobResult.from_dict()` 會檢查版本、必填證據與型別，重新計算成功狀態；如回條中的 `successful` 與證據不一致，會拒絕讀取。已存在但格式損壞的新版回條不能回退舊版成功判斷。

## 凍結輸入與發布

`radar_core.publication` 提供三個版本識別及同一個有界發布流程。收集器先把資料與觀測時間凍結到工作目錄外，再進入發布；重試不重新查詢 API，也不把重試時間改成新的觀測時間。

| 欄位 | 意義 |
| --- | --- |
| `input_revision` | 呼叫者提供的來源 commit、來源 bundle 或其他非空版本識別 |
| `payload_revision` | `snapshot_revision(frozen_payload)`，識別這次固定的輸入資料 |
| `target_snapshot_revision` | 實際提交中，允許發布的 JSON 檔案之內容雜湊，包括保留的較新資料 |
| `published_revision` | 資料庫已提交的 manifest 摘要（64 位十六進位） |

`snapshot_revision()` 使用 UTF-8、物件 key 排序及緊縮 JSON 計算 SHA-256；陣列順序保留。非 JSON 型別、非字串 key、NaN 及 Infinity 都會被拒絕。實際公開檔案再以 `{path: {"present": true, "payload": ...}}` 計算 `target_snapshot_revision`；明確指定且已刪除的檔案使用 `{"present": false}`。資料集合本身另有不包含 manifest 的雜湊時，請命名為 `dataset_revision`，避免混淆。

```python
from pathlib import Path
from radar_core.publication import publish_with_retry, snapshot_revision
from radar_core.storage.workspace import DatabaseWorkspace

# frozen_payload 已從收集結果深複製，觀測時間不再變動。
def apply(latest: Path) -> None:
    # 重新讀取最新版 JSON，保留較新的紀錄，再套用 frozen_payload。
    # 只可寫入 paths 宣告的檔案；不可在這裡重新收集。
    ...

repository = DatabaseWorkspace(directory, "danielet087/game-trend-radar@main", disposable_workspace=True)
receipt = publish_with_retry(
    repository, apply,
    paths=("data/twitch_live.json", "data/twitch_history/"),
    message="Publish frozen Twitch observation",
    input_revision=source_revision,
    payload_revision=snapshot_revision(frozen_payload),
    max_attempts=5,
)
# 此時才能寫 runner artifact 或更新既有工作報告。
publication_report = receipt.to_dict()
```

每次嘗試都先把資料庫最新快照寫進目錄，再呼叫同一個 `apply`，用檔案指紋確認只改了 owned 路徑，最後算出差異，對讀到的世代做 compare-and-swap 寫進資料庫。別人先寫入（`STALE_GENERATION`）最多重試 `max_attempts` 次（1 至 20）；讀取、內容驗證、callback、scope 或其他資料庫錯誤則立即停止。

允許的範圍是明確 `data/<file>.json`、`data/<specified-directory>/`，以及明確 `experiments/<...>/checkpoint.json`。scope 內的更動仍限定 JSON；根目錄、絕對路徑、路徑穿越、`.git` 與 symlink 都會被拒絕。callback 執行前會先驗證所有 owned 路徑及其祖先，避免沿連結寫出 scope。callback 不能寫入 scope 外的檔案；需要啟動 Python 時，請使用 `-B` 及 `PYTHONDONTWRITEBYTECODE=1`，避免在目錄內產生 bytecode cache。

目錄用 `.radar-workspace.json` 記下上次寫入的快照：

- 不是從資料庫寫入的檔（例如 checkout 裡的程式、工作先放進去的輸入）會保留，`apply` 不能改，快照也不能覆蓋（`PublicationScopeError`）。
- 上次寫入、但這次不 owned 的檔如果被改過，也會拒絕。
- 一個目錄只放一個來源。
- 只需要讀輸入的工作，用 `hydrate_directory(directory, source)` 或 `python -m radar_core.storage.workspace hydrate --root DIR --source SRC`。它把最新快照寫進目錄（目錄不存在會建立），之後的發布就從這份開始。

`PublicationReceipt.from_dict()` 嚴格檢查 schema、欄位、型別與 hash；未知欄位或缺少證據都會拒絕。只有 `publish_with_retry()` 真正提交後才產生回條，所有失敗均丟出例外且沒有成功回條。`changed` 表示這次提交讓來源快照改變；重跑或空的 `apply` 都是 `false`。收集是否完整仍由既有 `JobResult` 判定，發布成功不會把 partial 收集變成 complete。

本套件測試使用本機暫存 SQLite，涵蓋競爭更新、空 diff、固定輸入重放及 scope 防護，不會收集 live API。

### `data/publication/data_home.json`

資料從 Git 搬到資料庫時用的開關，現在固定是 `{"schema_version": 1, "site": "database", "git_projection": false}`。
本版核心不再依它決定怎麼發布；這份文件留在資料庫，因為其他程式庫固定的舊版核心與網站部署還會讀。
發布不能改它（`DATA_HOME_READ_ONLY`）。
