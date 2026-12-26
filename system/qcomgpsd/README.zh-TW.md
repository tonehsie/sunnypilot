# comma 3X（tizi）EG25 定位輔助與診斷

僅適用於使用內建 Quectel 的 3X，不替換定位座標、不更改 `hasFix` 判定。以下秒數為本分支的設定，並非原廠定位時間保證。

1. **校時**：優先使用已同步的系統時間，或用有效 GPS 時間核對。尚未確認時，背景經 Wi-Fi 比對兩個 XTRA 站點的 HTTPS 日期；任一站連線或憑證失敗、兩站差距過大就放棄。只有確認已退出行車且系統日期無效時，才會請原生校時函式套用網路時間。行車中不由此功能改系統時鐘。
2. **啟動前檢查**：不等網路。只對 GPS 已停、XTRA 已啟用的 EG25 載入資料。優先採用已核對的 UTC；缺少可信時間時，僅允許符合下方分級的 RTC 提示與已確認星曆。啟動前不重啟接收器，不改啟用開關，輔助失敗仍走原本的 GPS 啟動流程。
3. **衛星紀錄**：有量測時約每分鐘記錄 GPS、GLONASS 追蹤數／列出數、訊號峰值原始值、累計位置數和無效筆數。首次有效定位另記開機及接收器啟動後的秒數。新增紀錄不含座標。
4. **異常偵測**：持續有衛星追蹤卻 180 秒沒有有效定位時，標記是未收到位置或收到無效位置。完全沒量測不觸發；量測中斷超過 5 秒重新計時。連續 3 筆有效定位且間隔各不超過 5 秒會撤銷待處理標記。
5. **待機處理**：等原生流程關閉 GPS，確認待機、時間可信、模組回報已關閉，才補送時間或載入合格快取。埠忙或仍在關閉時，10 秒後可再查一次，之後退避。沒有強制重啟、清除星曆或變更 XTRA 開關。待處理標記只在本次開機有效。

## 診斷通訊埠就緒檢查

`/dev/modem_at0` 回應只表示 AT 通訊埠可用。接著 qcomgpsd 會直接嘗試以原本的獨占模式開啟 `/dev/ttyUSB0`，成功即沿用該連線，不必額外等待。若裝置尚未出現（ENOENT）或權限遭拒（EACCES、EPERM），每 0.5 秒重試，重試時限 30 秒，從第一次嘗試開啟診斷埠開始計算。這不是整個開機或定位的時限。

只有開埠會重試，不重複設定數據機或載入 XTRA。收到停止訊號可中止等待；其他錯誤或逾時仍向管理程序回報失敗。不修改 USB 權限、群組、車控或程序安全檢查。

## 冷開機日期下限與 RTC 補償（3X）

第一次更新後，請先讓車機完成一次可信校時並看到 `floor saved ... rtc=paired`。待本次開機已核對系統時間，背景程序才會保存 `/data/sunnypilot-gnss/last-verified.utc`，另用同目錄的 `last-verified.rtc` 保存同一時間的 UTC 和 RTC 秒數。兩檔各有校驗碼，不含座標。此後約每 15 分鐘及偵測到行車轉待機時更新。只讀取 `/sys/class/rtc/rtc0/since_epoch`，不改寫硬體時鐘。

下次冷開機的前 180 秒，僅當 `IsOffroad=1` 且 `IsOnroad=0`、系統日期無效、比保存值落後至少 24 小時且原生 NTP 尚未同步，才會嘗試一次向前恢復。日期正常、資料損壞、尚未確認停車狀態時不會套用。若直接進入行車狀態，可能跳過此次恢復。

配對完整且 RTC 在兩次背景檢查間正常走動時，暫估時間為「上次已核對的 UTC ＋ 兩次 RTC 讀數差」。只有舊版 UTC 檔、讀數歸零、倒退、停走、間隔超過 7 天或不合理時，只用原有 UTC 日期下限。RTC 在斷電期間是否持續走動仍要實測。

`floor restored ... provisional source=rtc` 表示使用了補償；`source=floor` 表示只用日期下限。**兩者都還需要本次校時**，暫估時間不作為已驗證 UTC，不用來建立或延長星曆有效期。校時成功後，若有上次配對，`RTC compared error_s=... elapsed_s=...` 顯示 RTC 推算與核對時間的秒差，正值表示推算較快，負值表示較慢。這是比較紀錄，不代表開機時一定有採用。原生 NTP、GPS 校時與雙站 HTTPS 驗證保留；不改 Wi-Fi 啟動順序、不提前啟動 GPS、不跳過憑證驗證。

GPS 啟動前若缺可信時間或新鮮快取，嘗試唯讀查詢 `AT+QGPSXTRADATA?`（回覆等待設定 0.25 秒，不含開埠等開銷），同時再確認一次有無已核對的時間。埠忙或讀取失敗仍可繼續原本的啟動流程，不等網路。未校時時的 `modem_start` 是模組原始日期，可能有週數回繞，不能據此斷定已過期。

### RTC 分級：只供接收器在啟動前參考

兩次可信 UTC 配對相隔 60 秒至 7 天、RTC 增量誤差不超過 2 秒，才有基本檢查標記。舊版已檢查標記亦可用於前兩級；要跨越 24 小時，需在新版另累積連續誤差不超過 1 秒的紀錄。間隔不到 60 秒的正常停車存檔不另計次。下表是本分支的保守門檻，不是硬體精度保證。

| 距上次可信配對 | 連續誤差 ≤1 秒 | 暫估後最少觀察 | RTC 增量與開機計時差上限 | 估時與系統時間差上限 |
|---|---:|---:|---:|---:|
| 0～12 小時 | 基本標記即可 | 2 秒 | 1.5 秒 | 2 秒 |
| >12～24 小時 | 基本標記即可 | 4 秒 | 1.5 秒 | 2 秒 |
| >24～48 小時 | 2 次 | 6 秒 | 1.25 秒 | 1.5 秒 |
| >48～72 小時 | 3 次 | 10 秒 | 1.1 秒 | 1 秒 |
| >72 小時 | 不送 RTC 提示；仍可用已核對 UTC | — | — | — |

`receiver hint eligible=True tier_h=24 gap_s=47732` 表示初步符合 12～24 小時級距。送出前用當下經過時間再判定一次。必須已完成 RTC 補償、開機不超過 180 秒、補償後不超過 120 秒、XTRA 狀態查詢有回覆，且沒有更可靠的時間來源。觀察時間不足就跳過，不額外等待。RTC 斷電期間是否持續走動仍須實測。

`prestart rtc_hint time_inject=OK` 只代表時間指令獲確認。RTC 提示使用 UTC、force=0、不確定度 5000 毫秒；同次開機最多一次，拒絕或逾時都不重送。暫估不提升為可信 UTC，網路校時完成即取消尚未執行的 RTC 步驟。

### 啟動時統一選擇時間與模組狀態

- `prestart source=verified`：優先採用已同步的 NTP，或 timed 近期核對過的 GPS／雙站 HTTPS 時間。原生 GPS 仍是唯一的位置來源，網路只輔助校時與下載。
- `source=rtc_hint`：只有符合分級的暫估可用於 RTC 輔助。`source=wall` 是原生允許的系統時間，未核對時只可提供時間，不可用來載入檔案。沒有合格時間就跳過輔助。
- `handoff=rtc_hint->verified` 或 `handoff=wall->verified` 代表唯讀檢查期間有可信時間接手。最多切換一次，重新取得共用鎖並檢查模組，不延長原本的期限。已開始清理模組暫存、上傳或送時間後不重新發送；必要時只清理本功能的暫存。
- 所有輔助寫入在共用通訊鎖內確認 EG25、GPS 已關閉且 XTRA 已開啟。送時間、重試及載入星曆前再查 GPS；狀態不明或回覆矛盾即跳過。啟動失敗不會改走另一條未檢查的時間注入路徑，原生 GPS 照常嘗試啟動。
- 背景補載須同時符合 `IsOffroad=1`、`IsOnroad=0` 及時間已核對；行車中不為補載重啟 GPS。

### 冷開機自動重載 XTRA

- `/data/sunnypilot-gnss/xtra2.cache`：下載暫存，原有 23 小時限制不變。只有已核對 UTC 可用這類未確認檔案；`cache updated` 只代表下載成功。
- 同目錄 `xtra2.confirmed`：在已核對 UTC 下傳送成功、模組回讀確認有效期延長後，將內容、檔案日期、起迄時間和校驗碼一起保存。看到 `cache confirmed expires=...` 才表示已建立。更新前的舊下載檔不自動取得確認資格，模組只回報 `current` 也不建立。新檔下載或驗證失敗不覆蓋此份快取。
- 有效期依模組回讀，最長 7 天，重開機不重新起算。啟動時優先保留仍有效的模組資料，其次為已確認快取，最後才在可信 UTC 下考慮未確認的新下載。RTC 路徑限已確認檔案，起迄兩端各避開 5 分鐘，模組非空就不重傳。沒有合格檔案時只考慮時間提示。模組尚有星曆但剩餘不超過 6 小時的主動更新，留待停車後處理。
- 原生 GPS 啟動前，通過檢查才會上傳到模組暫存區、送時間、載入資料。載入後至多立刻回讀一次（回覆等待設定 0.25 秒），清理暫存後繼續原生啟動，不等待待機排程。重用已確認檔案時，回讀起迄必須相符。`prestart rtc_hint loaded` 表示 RTC 路徑重載成功，`prestart loaded` 表示已核對 UTC 路徑載入成功。定位仍須看 `first fix`。
- 單送 RTC 提示的操作啟動期限為 0.65 秒，帶檔案時為 1.5 秒；不含先前唯讀探測，已開始的傳輸、等待回覆與清理可能超時。流程遵循 [Quectel GNSS 應用說明 §3.3](https://quectel.com/content/uploads/2024/02/Quectel_EC2xEG2xEG9xEM05_Series_GNSS_Application_Note_V1.4-4.pdf#page=44)。

### XTRA 狀態查詢與回讀

**載入前**：初查為 0 或收到明確拒絕，條件仍允許時多查一次（`query_retry=1`）。只有待機初查被明確拒絕會等 0.05 秒。逾時、格式不符或狀態改變就停止該次初查。這與載入後的確認分開。

**載入後**：模組接受檔案不等於星曆可用。待機載入成功後先清理模組暫存並釋放鎖，背景程式依序間隔 2、5、15、30、60 秒回讀，至多五次。這是各次等候時間，不是開機秒數。啟動前即時回讀被拒或有效期未延長，也可交給相同排程。回讀只查狀態，不重送時間或檔案。

- `pending readback`：同次開機以 `/dev/shm/eg25-xtra.pending` 保存此次傳送的確切檔案及查詢進度，並核對 `eg25-xtra.sent` 的檔案指紋；背景程序重啟可續查。待確認資料不是可重用的快取，超過 180 秒或重開機即失效。更新前的 `already sent` 不能追認。
- `modem busy; retry_s=...`：鎖忙時另等 1、2、4、8、15 秒，之後每次最多等 15 秒；不佔回讀次數。僅在待機、時間可信且與送出時一致、GPS 已關閉時回讀。行車中不做背景回讀。
- `deferred retry`：有效期未延長、1980 年占位日期（`invalid_epoch`）、回讀被拒等都不能當成已確認。`window_min=10080` 並不保證還剩七天。
- `deferred confirmed`：待機回讀確認；新檔成功寫入另有 `cache confirmed`。重載舊檔必須吻合原起迄，不能延長既有證明。`deferred exhausted` 代表已用完五次，保留原有已確認檔。

模組指令參考：[Quectel EG2x 系列 GNSS 應用說明 §2.11–2.12](https://quectel.com/content/uploads/2024/02/Quectel_EC2xEG2xEG9xEM05_Series_GNSS_Application_Note_V1.4-4.pdf#page=40)。本文的時間門檻為分支設定。

## Wi-Fi 校時：逾時和重試

只在系統時間尚未核對且預設網路是 Wi-Fi 時嘗試。開機前 180 秒內，失敗後重試間隔由 30 秒縮為 10 秒；之後維持 300 秒。已核對就停止網路校時。這些設定不改變星曆下載，也不讓 GPS 啟動等待網路。

每站的連線上限 2 秒、整次請求上限 3 秒，Python 最多等該次 curl 4 秒。三者不相加。**每站實測耗時仍須在 2 秒內**，兩站的時間也必須相符；單站 HTTP 200 不等於已校時。

## 校時回覆與首次定位（EG25）

`prestart current` 表示已保留模組有效星曆並確認時間回覆，`prestart time only` 表示只送時間；`active`、`disabled`、`unsupported` 代表模組狀態不允許輔助。啟動、待機與復原分別記為 `prestart`、`offroad`、`recovery`。

- `time_inject=OK`：收到時間指令的 OK，不代表定位成功，也不能證明定位引擎已使用星曆。
- `rejected`：收到 ERROR 或 +CME ERROR。只有非 RTC 的時間指令才等待 0.1 秒並重新檢查時間、期限等條件，符合才重試一次。每次校時最多送兩筆；不為重試而重傳星曆、重啟 GNSS 或改寫系統時間。
- `unconfirmed`：通訊錯誤或回覆逾時（回覆等待設定 0.4 秒），不把不明結果當成功，也不立即重送。`busy`、`unavailable`、`no_time`、`skipped` 分別表示通訊埠忙、無法使用、無可用時間或條件不再符合。校時失敗不阻止原本的 GPS 啟動。

新增診斷只觀察原始報告，不改寫定位資料或發送座標。每分鐘及首次有效定位時，查看以下欄位：

- `src=0:...,1:...,2:...,3:...,4:...,8:...,other:...`：各來源累計筆數，包含被過濾的報告。來源 8 只計數，不推定其用途。`first2_s` 是接收器啟動監測至第一筆來源 2 的秒數，未必已有有效定位。與首次定位的 `receiver` 比較。
- `raw_code_counts` 和 `raw_code2_counts`（原 `failure_counts`、`failure2_counts`）：全部及僅來源 2 的 `u_FailureCode` 原始位元組分布，含 0，各列最多 8 種。尚未核實這版韌體中 64 的定義，不將非零值視為故障。
- `code64_valid`、`code64_invalid`、`code64_filtered`：原始值等於 64 時，分別累計已送出且有定位、已送出但無定位、被原生來源或週數檢查過濾的筆數。前兩者依原本的 `gpsLocation.hasFix` 分類，不改判定。
- `raw_code`、`used`、`age_s`：最新報告的原始碼、模組回報用於解算的 GPS/GLONASS/北斗衛星數及報告距今秒數。`raw_code2`、`used2`、`age2_s` 只看來源 2。用於解算的數量不等於追蹤數。`?` 表示無法判定。
- `rx_week_raw`、`tow_ms`、`clock_src`：OEMDRE v2 原始 GPS 週、週內毫秒及時鐘來源碼。`raw_delta_ms` 為接收器時間扣除回報的閏秒後減去車機時間，含傳輸延遲。欄位無效或閏秒不確定時不換算。報告超過 5 秒或尚未收到時顯示 `rx_clock=unavailable`。
- `rx_week`、`week_shift`、`gps_minus_wall_ms`：僅供顯示的週數、週數增減和時間差。只有最近 5 秒內最新一筆已發布的位置有效、其來源 2 週數與原始值正好相差 1024 週、補正後時間差在 ±5000 毫秒內，才補正顯示。例：1426 → 2450，−619315199864 → +136 毫秒。不能交叉確認時保留原始週數，標示 `week_shift=?`；此時若原始差距超過 5 秒，顯示差值也標為 `?`。不校時、不更動送出的 GPS 時間。
- `unc_u32`、`unc_f32`：同一組 4 位元組分別用無號整數與單精度浮點數解讀，不是單位換算。未確認韌體格式與單位；全 1 或非有限浮點數以 `?` 表示浮點解讀。

首次有效定位之後才統計中斷，使用開機後經過的秒數，不受系統校時影響。只寫紀錄，不改變上述 180 秒處理機制：

- `fix lost`：收到首筆無效位置時記 `reason=invalid`；超過 5 秒沒有位置時記 `reason=no_position`，此時 `boot` 是最後位置後 5 秒的門檻，並非實際斷訊時刻。`detected_boot` 是下次收到位置或衛星量測而發現中斷的時刻。完全沒有報告時不額外喚醒接收器。
- `fix restored`：首筆恢復有效的定位。`duration_s` 從中斷起算點算到恢復，`valid_gap_s` 是前後兩筆有效定位的間隔，`invalid_run` 是期間無效位置的筆數。每次中斷只計一次，`losses` 計算這次監測啟動以來的中斷次數。

## 衛星狀態及快慢定位比較

停妥後在 WebSSH 的 `/data/openpilot` 執行（唯讀，不啟動定位、不輸出座標）：

```sh
python3 -B -m system.qcomgpsd.compare_fixes
grep -hoE 'EG25 sv: [^"]+' /data/log/swaglog.* | tail -n 6
```

比較工具讀取 `swaglog.*`，保留檔名順序最後 20 筆首次定位。若有至少兩筆含快照，優先在這些紀錄中比較接收至定位最快、最慢兩次。舊資料缺欄位顯示 `?`，未成功定位的行程沒有首次定位紀錄，不納入。開機秒數不是日期；其他時間以開始監測為零點。

每分鐘與首次有效定位記錄最近 2.5 秒內 GPS、GLONASS 各自最新一次量測。`EG25 sv` 中每顆衛星以編號及七個狀態位表示，例如 `12:TK-----`。從左至右：T 追蹤、K 衛星時間已知、X 量測不可用、P 暫定、M 多路徑、I 互調干擾、L LTE B13 發射干擾；橫線表示該旗標未設。旗標不是干擾源的確診。

`track_s` 是首次追蹤，`known_s` 是首次追蹤到時間已知的衛星，`four_s` 是首次同時觀察到至少四顆候選。候選指 T、K 皆有且沒有 X、P；不代表模組實際採用，也不保證能定位。快照中 `sv_blocked` 為有 X 或 P 的追蹤數，`sv_flagged` 為有 M、I 或 L 的追蹤數。這些統計不會傳給定位或車控。

新增診斷（不含座標，不更動 `hasFix`）：

- `position_state`：`no_position` 尚未收到或超過 5 秒沒有位置報告，`invalid` 有報告但無效，`first_fix` 首次有效，`fixed` 已定位，`restored` 恢復。
- `sv_stage`：`unavailable` 無近期可判讀快照、`searching` 未追蹤、`waiting_sv_time` 尚無時間已知的追蹤衛星、`few_candidates` 未滿四顆、`four_or_more` 至少四顆。這是觀測狀態，不代表失去定位的確切原因。
- `since_four_s`：第一次達四顆候選後到該筆紀錄的秒數，只記到首次定位；中途候選數可能減少，並非連續可用時間。`?` 表示無資料或不適用。

## 停妥後，用 WebSSH 看紀錄

```sh
grep -hoE 'EG25 (DIAG|health|clock|XTRA): [^"]+' /data/log/swaglog.* | tail -n 35
```

- `DIAG: opened` 表示診斷埠已開啟，不代表已定位。`attempts=1` 是首次成功；`waiting` 接著 `opened` 表示重試後成功。`timeout` 或 `failed` 表示未成功，請保留完整錯誤，勿依賴輔助駕駛。
- `wait` 是開埠經過秒數；`errno`、`reason` 是失敗原因。`mode`、`uid`、`gid` 是當時讀到的裝置權限及擁有者，`euid`、`group_member` 表示程序有效使用者及是否屬於該裝置群組。若無法查詢，會顯示 `stat_errno`。
- `clock: ... verified=True`：系統時間已核對。開機日期不正確時，請用 `boot=` 的秒數比較。
- `site=1`、`site=2`：兩個站點。`dns`、`tcp`、`tls`、`total` 是從請求開始的累計秒數，不相加。`elapsed` 是背景程式用來判斷 2 秒門檻的實測時間，包含啟動 curl 的開銷。
- `curl=28` 表示逾時，`curl=60` 表示憑證驗證失敗，`python_timeout` 表示外層等待超時。`rejected=slow` 表示有回應但太慢，`rejected=sites_disagree` 表示兩站時間不一致。
- `cache updated` 只代表下載，`prestart loaded` 或 `deferred confirmed` 分別代表啟動前或待機回讀確認。都不代表已定位。
- `window_min` 是整段有效期（分鐘），`expires` 是 UTC 到期時間，`remaining_s` 是剩餘秒數；`rtc_hint` 使用暫估時間，其餘尚無可信時間時為 `unknown`。若模組明確回報空資料則為 0。`week_rollover=True` 表示計算有效期時已補正一次 1024 週回繞。
- `maintenance deferred (ValueError: ...)`：會附上失敗階段，例如 `AT+QGPS?`、`QGPSXTRADATA: invalid timestamp` 或回讀異常。未知錯誤只記類別與程式位置，不輸出原始數據。
- `health: first fix boot=...`：首次有效定位。只有 `waiting for measurements` 時，還沒看到標準衛星量測報告。
- 每分鐘及首次定位列出本次接收器工作階段的累計數：`raw` 是原始位置報告數（不是衛星量測數）。依原生順序，先計算來源非 2 的 `drop_src`，其餘再計算週數為 65535 的 `drop_week`，剩下才是 `pos`。其中 `invalid` 是已發出但沒有有效定位的筆數，仍保留垂直精度值 500 的無效判定。
- `bad_week` 包含已因來源而捨棄的無效週數報告，不能再加進捨棄總數。`last_src`、`last_week` 是最後一筆原始報告的來源和週數，`last_drop_src` 是最後被來源過濾的值。這些統計不記錄經緯度。
- `queue offroad assistance` 表示先記錄，`offroad service` 才是待機時的檢查結果。重新啟動車機後須重新觀察。

若已有 `/data/disable_eg25_xtra`，重啟後不啟用這些輔助功能。原生 GPS 不受這個開關停用。

## NMEA 與原生 DIAG 首次定位比較（僅監測）

在 3X 的 WebSSH 停妥後，於 `/data/openpilot` 執行：

```sh
python3 -B -m system.qcomgpsd.compare_fixes --boots
```

這是讀取已記下的結果，不會啟動 GPS。原本不帶參數的指令仍列出舊日誌最快／最慢的比較，再附上新表。安裝前的行程無法補出 NMEA 時間。

- 每次啟動 EG25 診斷就建立一列，記錄里程碑時更新同一列。最近 40 趟自動保存在 `/data/sunnypilot-gnss/first-fixes.tsv`，畫面列出最近 10 趟，最下面是最新一列。沒有原始句子、日期、座標或軌跡。舊版只看完成定位的行程，新表也保留沒完成的行程。
- 開機欄為這次 Linux 開機代號摘要的末四碼。首＝同一次開機第一次觀察到的接收器工作階段，續＝同一開機中又重啟接收器，?＝無法辨識。這可區別整機重啟與僅 GPS 再啟動，不能證明接收器的星曆已清空或屬於嚴格的冷啟動。
- `start_s` 是開機到原生監測開始的秒數。其他時間從該次監測開始算，用單調時鐘，不受系統校時跳動影響。`open_s` 是監測開始至 NMEA 埠就緒時間。記錄的是程式首次觀察到，不是晶片內部解算時刻；開埠前可能漏掉資料。兩路的啟動時間、傳輸與約 0.1 秒的輪詢間隔都可能造成小幅差異。
- `nmea_s`＝先出現的有效 GGA 或 RMC。只檢查格式、校驗碼、有效狀態及座標範圍；GGA 要求品質 1～5 且採用顆數大於零，RMC 要求 A 且拒絕已知的推算、模擬、手動及無效模式。`gga_s`、`rmc_s` 分別記錄；`gga_q`、`gga_used` 屬於第一筆有效 GGA，不是衛星追蹤數。即使只有 RMC 也能記錄，沒有有效 GGA 就顯示 ?。
- `src1_s`、`src2_s` 為首次原始來源 1／2 報告（在原生過濾前，並非一定有效）；`diag_s` 為首次原生已發布且 `hasFix` 為真的位置。`lead_s`＝原生首次有效定位減 NMEA 首次有效定位；正值表示 NMEA 較早，負值代表原生較早。? 代表未觀察到，不當成 0，也不替代原生判定。
- `listening` 等訊息，`no_nmea` 30 秒仍無可解析訊息（繼續監測），`searching` 有訊息但未有效，`valid` NMEA 有效，`complete` 兩路皆有效。兩路都有結果後再觀察約 5 秒，最長監測 30 分鐘（`timeout`）。若車機先停止，保留最後一次快照。
- `no_port`、`wrong_device`、`permission`、`busy`、`open_error`、`disconnected` 是診斷埠問題，不等於原生定位失敗。僅嘗試以唯讀非阻塞方式開啟同一 Quectel USB 裝置（2c7c:0125，介面 00/01）的 `/dev/ttyUSB1`。不改序列埠設定、不發 AT、不開 DIAG 或 AT 埠，不建立位置發布者。若已有其他讀取此 NMEA 埠的程式，請停用本監測，避免兩個讀取端瓜分資料。
- 診斷執行緒不參與車控、校時或星曆流程，可用獨立停用標記 `/data/disable_eg25_nmea`。已有 `/data/disable_eg25_xtra` 時本分支也不會啟動 EG25 健康監測。日誌篩選：`grep -hsoE 'EG25 NMEA: [^"]+' /data/log/swaglog.* | tail -n 10`。

參考：[Quectel EG25-G USB 介面](https://forums.quectel.com/uploads/short-url/pSWY9JoNAkQ0p7rZLLAewQPXtf5.pdf#page=10)、[GNSS 輸出](https://forums.quectel.com/uploads/short-url/zjzsqfCXEVzM5utCpHYw5sQ3OVG.pdf#page=7)、[GGA 欄位](https://help.fieldsystems.trimble.com/r10/nmea0183-messages-gga.htm)、[RMC 欄位](https://help.fieldsystems.trimble.com/r980/nmea0183-messages-rmc.htm)。
