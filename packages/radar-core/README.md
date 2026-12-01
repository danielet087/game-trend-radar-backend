# radar-core

遊戲雷達後端共用的純規則、工作結果契約、資料庫儲存及 Git 發布流程。版本 `0.2.0`，支援 Python 3.12 以上，沒有執行期第三方套件依賴。匯入套件不會查詢 API 或啟動收集工作；資料庫操作必須明確呼叫。保留既有收錄規則及 `JobResult` 行為。

## 資料庫主庫模式

`RADAR_DATABASE_PRIMARY=1` 時，`SubprocessGitRepository` 透過
`radar_core.storage.primary` 讀取已啟用的 Turso namespace。發布先做增量 CAS，
再將已提交的完整資料投影至 Git；Git 失敗保留 pending operation，成功後才記錄真實 Git SHA。
`0` 保留遷移前行為，無效開關值拒絕執行。主庫模式缺少憑證、來源未啟用或讀取失敗均中止，
不退回 Git。所有外部收集應在租約之外完成，CAS 重播只合併已凍結觀測。

`primary.read_files/read_json` 提供固定版本讀取；`write_files` 只修改明確指定的檔案，
需要 `base_generation` 與固定 `operation_id`。`hydrate` 是 runner 的資料快取，
不是權威來源。Twitch evidence 使用 namespace、generation 與 manifest digest，
既有 Git proof 必須有真實歷史對映，不能用現在的資料假冒。

儲存使用 SQLite-compatible schema v2；主庫權限、過期 writer fencing、待備援、
待發布及證據保留均存於 DB。D1、可攜式 SQL 匯出與 GC 共用相同完整性檢查。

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

## 凍結輸入與 Git 發布

`radar_core.publication` 提供三個版本識別及同一個有界發布流程。收集器先把資料與觀測時間凍結到 checkout 外的暫存目錄，再進入發布；重試不重新查詢 API，也不把重試時間改成新的觀測時間。

| 欄位 | 意義 |
| --- | --- |
| `input_revision` | 呼叫者提供的來源 commit、來源 bundle 或其他非空版本識別 |
| `payload_revision` | `snapshot_revision(frozen_payload)`，識別這次固定的輸入資料 |
| `target_snapshot_revision` | 實際提交中，允許發布的 JSON 檔案之內容雜湊，包括保留的較新資料 |
| `published_revision` | 遠端 push 已確認的不可變 Git commit SHA；來源關掉 Git 投影時（見下方「資料存放位置開關」）改為資料庫已提交的 manifest 摘要 |

`snapshot_revision()` 使用 UTF-8、物件 key 排序及緊縮 JSON 計算 SHA-256；陣列順序保留。非 JSON 型別、非字串 key、NaN 及 Infinity 都會被拒絕。實際公開檔案再以 `{path: {"present": true, "payload": ...}}` 計算 `target_snapshot_revision`；明確指定且已刪除的檔案使用 `{"present": false}`。資料集合本身另有不包含 manifest 的雜湊時，請命名為 `dataset_revision`，避免混淆。

```python
from pathlib import Path
from radar_core.publication import (
    SubprocessGitRepository, publish_with_retry, snapshot_revision,
)

# frozen_payload 已從收集結果深複製，觀測時間不再變動。
def apply(latest_checkout: Path) -> None:
    # 重新讀取最新版 JSON，保留較新的紀錄，再套用 frozen_payload。
    # 只可寫入 paths 宣告的檔案；不可在這裡重新收集。
    ...

repository = SubprocessGitRepository(
    frontend_checkout, disposable_checkout=True,
    push_command_prefix=("bash", "/absolute/scripts/git_frontend_auth.sh"),
)
receipt = publish_with_retry(
    repository, apply,
    paths=("data/twitch_live.json", "data/twitch_history/"),
    message="Publish frozen Twitch observation",
    input_revision=source_commit,
    payload_revision=snapshot_revision(frozen_payload),
    max_attempts=5,
)
# 此時才能寫 runner artifact 或更新既有工作報告。
publication_report = receipt.to_dict()
```

每次嘗試都先 fetch 最新遠端版本、reset disposable checkout，再呼叫同一個 `apply`。Git 只 stage 明確允許的 JSON 檔案，commit 後以不可變 SHA 推送；不 force push。push 失敗最多重試 `max_attempts` 次（1 至 20），fetch、內容驗證、callback、scope 或 commit 錯誤則立即停止。沒有檔案差異也必須真正 push 並獲得確認；如果遠端已前進，會重新取得最新版再嘗試，不能只因空 diff 宣稱發布完成。

允許的範圍是明確 `data/<file>.json`、`data/<specified-directory>/`，以及明確 `experiments/<...>/checkpoint.json`。scope 內的更動仍限定 JSON；根目錄、絕對路徑、路徑穿越、`.git`、symlink、未授權的 tracked/index 更動都會被拒絕。每次 reset 完成後、callback 執行前，會先驗證所有 owned 路徑及其祖先；owned 目錄下的任何巢狀 symlink 也會拒絕，包含 tracked／untracked、指向 checkout 內部或外部、名稱不含 `.json` 的目錄連結，避免 callback 先沿連結寫出 scope。收集階段已更動的 owned JSON 可以在輸入凍結後 reset；其他已存在的 untracked/ignored 輸出會保留，而且遠端更新不得覆蓋它們。callback 不能寫入 scope 外的輸出，連 ignored 檔案也會檢查。callback 需要啟動 Python 時，請使用 `-B` 及 `PYTHONDONTWRITEBYTECODE=1`，避免產生 checkout 內的 bytecode cache。

`push_command_prefix` 取代 push 時的 `git` 執行檔；範例中的腳本本身會執行 Git，後面直接接 `push` 參數。token 由既有 askpass 環境提供，不放入 URL、命令列或錯誤訊息。可用 `environment` 傳入環境覆寫；預設使用 GitHub Actions bot 身分建立 commit，並透過單次命令的 `-c` 指定，無須更改 checkout 設定。

`PublicationReceipt.from_dict()` 嚴格檢查 schema、欄位、型別與 hash；未知欄位或缺少證據都會拒絕。只有 `publish_with_retry()` 真正完成 push 後才產生回條，所有失敗均丟出例外且沒有成功回條。實際 `published_revision` 只能在成功後寫入 runner artifact／既有工作報告，不能寫入正在發布的 commit 形成自身 SHA 引用。Git 內的 manifest 可以包含 `input_revision`、`payload_revision`、`dataset_revision`，但不能預先宣稱 `published=true`。收集是否完整仍由既有 `JobResult` 判定，發布成功不會把 partial 收集變成 complete。

本套件測試使用本機暫存 bare Git repository，涵蓋競爭更新、拒絕 push、空 diff、固定輸入重放及 scope 防護，不會收集 live API。

### 資料存放位置開關

來源裡的 `data/publication/data_home.json`（以資料庫那份為準）決定網站資料從哪裡組、發布要不要寫進 Git：

```json
{"schema_version": 1, "site": "git" | "database", "git_projection": true | false}
```

- 沒有這個檔：跟以前一樣，網站用 Git 那份，發布會 push。
- `site: "database"`：部署時用資料庫最新版組網站資料。
- `git_projection: false`：發布只寫資料庫（`projection_required=False`），不 push、不確認投影，回條的 `published_revision` 是資料庫 manifest 摘要（資料庫讀取接受它當版本）。必須搭配 `site: "database"`。同時寫入時改由資料庫世代檢查（`STALE_GENERATION`）重試。
- 發布不能改這個檔（`DATA_HOME_READ_ONLY`）；格式錯誤時，發布在寫資料庫之前就停止（`INVALID_DATA_HOME`）。
- 只用指令切換，寫入時對讀到的世代做 compare-and-swap：

```bash
python -m radar_core.storage.data_home show
python -m radar_core.storage.data_home set --site database --git-projection false
```

改回 `git_projection: true` 就是退回：下一次發布會把資料庫最新版整份 push 回 Git。

### 不用 Git 的工作目錄

`radar_core.storage.workspace.DatabaseWorkspace` 可以直接交給 `publish_with_retry`，取代 `SubprocessGitRepository`。只給不再投影到 Git 的來源用：`data_home.json` 是 `git_projection: false`，或 `sources.py` 標成 database-only。還在投影的來源，在動任何檔案之前就拒絕（`GIT_PROJECTION_ON`）。

```python
from radar_core.storage.workspace import DatabaseWorkspace

repository = DatabaseWorkspace(directory, "danielet087/game-trend-radar@main", disposable_workspace=True)
receipt = publish_with_retry(repository, apply, paths=..., message=..., input_revision=..., payload_revision=...)
```

- 每次嘗試都先把資料庫最新快照寫進目錄，再跑同一個 `apply`，用檔案指紋確認只改了 owned 路徑，最後算出差異，對讀到的世代做 compare-and-swap 寫進資料庫。別人先寫入時就 `STALE_GENERATION` 重試。全程不 clone、不 fetch、不 push，不需要 Git token。
- operation ID 跟 Git 發布器一樣，所以同一批資料換寫法重跑，會被認成同一個 operation。兩種寫法寫進資料庫的內容一模一樣，測試有比對。
- 回條：`published_revision` 和 `head_revision()` 都是資料庫 manifest 摘要。`changed` 表示這次提交讓來源快照改變；重跑或空的 `apply` 都是 `false`。
- 目錄用 `.radar-workspace.json` 記下上次寫入的快照。
  - 不是從資料庫寫入的檔（例如工作先放進去的輸入）會保留，`apply` 不能改，快照也不能覆蓋（`PublicationScopeError`）。
  - 上次寫入、但這次不 owned 的檔如果被改過，也會拒絕。
  - symlink 的規則跟 Git 版相同。
  - 一個目錄只放一個來源。
- 只需要讀輸入的工作，用 `hydrate_directory(directory, source)` 或 `python -m radar_core.storage.workspace hydrate --root DIR --source SRC`。它把最新快照寫進目錄（目錄不存在會建立），之後的發布就從這份開始。
