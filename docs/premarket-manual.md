# 台股盤前風險卡｜Windows 手動操作

GitHub Actions 負責蒐集、定稿與查核。早上先在本機傳給自己，確認手機上的卡片，再決定是否廣播。晚報沿用原來的命令。所有時刻均為台北時間。

## 1. 第一次準備

請在專案根目錄開啟 Windows PowerShell 5.1 或 PowerShell 7。若已套用更新，從這裡開始。

```powershell
Set-Location C:\taiwan-stock-lab-python
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pytest -q tests/test_premarket_push.py tests/test_premarket_runner.py tests/test_premarket_v22.py
python -m pytest -q
git status --short
```

- 使用現有 Python 3.12 環境。Windows 需要時區資料，安裝相依套件時會補上 tzdata。
- 保留 premarket-shadow 啟用、PREMARKET_SHADOW=true。推播程式不讀 PREMARKET_PUSH，也不讀晚報的 LINE_DELIVERY_MODE。這份盤前 workflow 沒有取得 LINE 憑證的步驟。
- 附件顯示 daily-limit-up-ranking 為 Disabled。要維持手動晚報，請保持它停用。其原始排程啟用後可自行廣播，這次沒有改動它。
- 本機與排程要連到同一個資料庫及 schema。沿用 market_premarket_frozen、market_premarket_observations、message_deliveries。前兩張表由原有盤前流程使用，最後一張由既有晚報發送流程使用。新版發送指令不自動建表。
- 本機安裝後可立即重播舊卡。讓 GitHub 的 main 取得更新後，之後新定稿才會用「測試版」頁尾。已保存的 v2 卡片保持「影子試算」。評分邏輯不變。

## 2. 每次開兩個視窗

視窗 A 啟動原來的 Cloud SQL Auth Proxy。已在執行時直接沿用，避免重複占用 5432。

```powershell
C:\cloud-sql-proxy.exe --address 127.0.0.1 --port 5432 travel-audio-guide-508205:asia-east1:travel-db
```

視窗 B 建議使用新的 PowerShell 視窗。依提示貼入資料庫連線字串、LINE 頻道權杖及你自己的 LINE User ID，輸入時不回顯。不要輸入引號。連線字串沿用晚報指向 127.0.0.1:5432 的設定。如有不同資料庫或 LINE 官方帳號，請勿混用。

```powershell
Set-Location C:\taiwan-stock-lab-python
.\.venv\Scripts\Activate.ps1
.\scripts\premarket-env.ps1
```

上面只設定目前 PowerShell 行程的環境變數。若已自行設定 DATABASE_URL、LINE_CHANNEL_ACCESS_TOKEN、LINE_TARGET_ID，可以省略最後一行。ID 必須是 U 加 32 個十六進位字元，程式只能檢查格式，請確認屬於你本人。明確設定 REPORT_DRY_RUN=true 時，所有實際發送都會被擋下。沒有設定時，可執行以下手動命令。請勿把權杖或連線字串寫入 Git、貼到聊天或截圖。

## 3. 休市日也能先測版面

```powershell
python -m app.premarket.push test
$LASTEXITCODE
```

每次執行都會真的向 LINE 請求推送一張給指定個人。程式取不晚於今天的最新影子定稿，在通知與卡面加上「【測試】」和原日期，輸出 TEST_CARD_ACCEPTED。實際日期取決於資料庫。這個操作不寫入正式發送紀錄，也無法解鎖廣播。請勿連續執行來檢查狀態。

## 4. 交易日的正常流程

| 時間 | 操作 |
|---|---|
| 07:35、07:47、08:09 | 雲端預定啟動主流程及備援。實際啟動時間可能延後。提早啟動的主流程等到 08:00:30 開始。 |
| 08:02–08:15 | 建議先執行下方的個人推送。若尚未定稿，等幾分鐘再查。 |
| 08:25 起 | 資料有缺口時，原有規則可能允許 DEGRADED。必要資料不齊仍可能沒有定稿。 |
| 08:30 起 | 停止建立新定稿。今天已有定稿仍可在 09:00 前手動發送。 |
| 08:37 | 預定稽核資料庫有無當日定稿，不檢查 LINE 發送。 |
| 09:00 起 | 不再發起當日正式發送或重試。已發出的網路請求仍可能稍後完成。查詢及個人測試卡不受這個時間限制。 |

### 先傳自己

```powershell
python -m app.premarket.push send --to self
$LASTEXITCODE
```

看到 PUSH SUCCESS 後，在手機查看日期、時間、分數、資料來源、缺漏及休市提示。這一步傳送原始定稿，不加歷史重播標籤。若手機沒收到，先確認自己的 ID、好友關係、頻道及網路，暫停廣播。

### 檢查完成後才執行廣播

```powershell
python -m app.premarket.push send --to broadcast
$LASTEXITCODE
```

程式確認同一天、同一版本、同一份內容且相同個人 ID 已有成功紀錄，才會要求輸入確認文字。當天狀態 READY 時，照畫面輸入完整日期，例如 `2027-01-04`。若為 DEGRADED，先查清缺口或正常休市原因。確定要發時需輸入日期加空格及 DEGRADED，例如 `2027-01-04 DEGRADED`。直接按 Enter 即取消。不要預先貼入下一條命令。

廣播會送往官方帳號全體可接收好友，你也可能再次收到。請先查看 LINE 額度，並確認行情資料使用及公開轉發條件。這組測試沒有驗證風險評分的預測能力。

### 只查紀錄

```powershell
python -m app.premarket.runner audit
python -m app.premarket.push check --to self
python -m app.premarket.push check --to broadcast
```

第一條只查定稿，後兩條只讀當日的發送紀錄。查個人紀錄需要 LINE_TARGET_ID，查廣播只需 DATABASE_URL，兩者都不需要 LINE 權杖。每一條都可單獨執行，緊接著用 `$LASTEXITCODE` 看該條結果。

## 5. 出錯時怎麼辦

| 結果 | 意義與操作 |
|---|---|
| NO_FROZEN_CARD 或 NO_FROZEN_RESULT | 先確認本機連到正確的資料庫。08:30 前可等雲端備援，或在確認交易日與休市覆寫一致後，執行下方補跑。 |
| FROZEN_CONFIRMED | 已查到當日定稿。仍需自行執行 send。 |
| NO_STORED_CARD | 沒有可重播的影子卡，檢查資料庫及以往定稿。 |
| OUTSIDE_WINDOW、MARKET_CLOSED | 當天或時段不允許正式發送。勿改系統時間或用昨天的卡代替。 |
| PUSH SUCCESS、SUCCESS_ALREADY_ACCEPTED、PUSH_CONFIRMED | 平台受理或資料庫已有受理紀錄。是否在手機顯示，仍須實機確認。 |
| PUSH SKIPPED_ALREADY_SENT | 同一日期、規則、版型與發送對象已有成功紀錄，沒有再次推送。 |
| NOT_CONFIRMED | 查不到該對象的成功紀錄。若先前逾時，先檢查原指令結果。不要刪除發送紀錄。 |
| SELF_PREVIEW_REQUIRED、BROADCAST_CANCELLED | 沒有符合條件的個人預覽，或手動確認取消。先核對手機，不會自動改成廣播。 |
| DELIVERY_CONTENT_CONFLICT、INVALID_*、OBSERVATION_TEMPLATE_MISMATCH | 凍結內容、來源或版本不一致。停止發送並查資料庫，勿自行改版本或刪資料來繞過。 |
| LINE HTTP 400 | 卡片格式被 LINE 退回，後面會列出有問題的欄位。停止發送，保留這一行輸出。 |
| HTTP 429 | 先檢查額度和限流。程式不對 429 自動連續重試。 |
| PUSH_FAILED OperationalError / ProgrammingError | 檢查代理、連線、schema、資料表與權限。錯誤輸出刻意省略連線字串。 |

僅在今天確實尚未定稿且還有時間時才補跑。這會蒐集資料並寫入資料庫，沒有推播動作。若有 PREMARKET_TW_CLOSED、PREMARKET_US_CLOSED、PREMARKET_NIGHT_CLOSED 等 GitHub 額外日期設定，記得在本機同步。請避免與雲端同時反覆抓資料。

```powershell
python -m app.premarket.runner am
```

看到 FROZEN_CONFIRMED 再單獨執行個人推送。08:30 仍無定稿就跳過當天。正式發送遇到網路錯誤時，在時限內重跑相同指令會沿用資料庫的重試鍵。避免同時開兩個發送視窗。歷史重播 test 每次是新請求，沒有這層跨執行防重。

## 6. 收尾與晚報

```powershell
.\scripts\premarket-env.ps1 -Clear
```

這會清除目前視窗的三個環境變數。可關閉視窗 B，再在視窗 A 按 Ctrl+C 結束本次啟動的 Proxy。

晚報繼續使用原本的 `python -m app.jobs.daily_ranking` 與晚報設定。只推給自己時使用 LINE_DELIVERY_MODE=push，廣播用 broadcast，實際推送需 REPORT_DRY_RUN=false。晚報會重新執行報表流程，盤前的自推核對與手動日期確認只適用於盤前。不要在打算推送給自己時沿用上一次的 broadcast 設定。

LINE 的[重試說明](https://developers.line.biz/en/docs/messaging-api/retrying-api-request/)解釋了平台受理、重試鍵及實際送達之間的差異。
