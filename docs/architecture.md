# 系統架構與檔案結構 (System Architecture & File Structure)

## 1. 目錄與檔案結構預覽
```
secretary/
├── CLAUDE.md                     # AI 協作規範與作業紅線
├── requirements.txt              # 直接依賴（固定版本；含 PyQt6-WebEngine 供 MLB 頁使用）
├── requirements-dev.txt          # 開發依賴（pytest，固定版本）
├── .gitignore
├── assets/                       # 圖示資源
│   ├── logo.svg                  # 品牌 logo 原稿（深藍 #042C53 圓角方底＋白色 S 字，S 上半圈為錶面，中間天空藍 #85B7EB 指針與軸心，原色渲染，不重新上色）；側邊欄、get_app_icon 後備、icon.png / icon.ico 皆由它而來
│   ├── icon.ico / icon.png       # 應用程式圖示（由 icon_generator 自 logo.svg 產生；ico 內含 16/24/32/48/64/128/256 七種尺寸）
│   └── icons/*.svg               # UI 線條圖示（專案自繪，24 格、stroke currentColor；風格參考 Lucide（ISC 授權），非複製 Lucide 原始檔）；含 baseball.svg（MLB 導覽圖示）
├── docs/
│   ├── dev_rules.md              # 技術規範與設計指南（含 UI 規範、視覺預覽）
│   ├── progress.md               # 任務進度清單與已知問題
│   ├── architecture.md           # 本系統架構文件
│   └── dev_logs/                 # 開工/收工日誌目錄 (YYYYMMDD_主題.md)
├── data/                         # 執行期資料 (不進版控，整個資料夾被 .gitignore 排除)
│   ├── config.json / credentials.json / token.json
│   ├── weight_log.json           # 體重紀錄（{"version":1,"records":[...]}）；損毀時備份為 weight_log.corrupt-時間戳.json
│   └── logs/                     # secretary.log，由 utils/logger.py 寫入，輪替 1MB x 3
├── main.py                       # 主程式入口：托盤、單一實例、喝水計時（WaterCountdown）、EventStore 建立與注入、toast 堆疊、套用全域樣式
├── scripts/                      # 開發/一次性工具腳本
│   ├── create_shortcut.py        # 建立桌面捷徑與啟動 .bat
│   ├── icon_generator.py         # 應用程式圖示產生器：QSvgRenderer 渲染 assets/logo.svg，輸出 icon.png（256）與多尺寸 icon.ico（各尺寸獨立渲染，手寫 PNG 內嵌 ICO）
│   ├── render_preview.py         # offscreen 視覺預覽：假資料（FakeStore / FakeConfig）渲染各畫面成 PNG，不連網、不讀 data/
│   └── scale_scan.py             # 藍牙體重計探測（bleak）：list／watch／explore，找出體重在廣播或 GATT 封包中的位置；探測用途，正式功能見 services/scale_reader.py
├── tests/                        # 自動化測試 (pytest；不連網、不開可見 GUI、不碰真實 data/)
│   ├── conftest.py               # 專案根加入 sys.path、日誌導向暫存目錄、session 範圍單一 offscreen QApplication
│   ├── task_fakes.py             # 待辦測試共用假物件：FakeAuth（假 EventStore，可手動控制 job）、FakeTasksClient、http_error、raw
│   ├── test_autostart.py         # autostart 同步邏輯（假 winreg，不碰真 Registry）
│   └── test_*.py
├── services/                     # Google 日曆同步層（不含 UI 繪製）
│   ├── event_mapping.py          # 純函式：色彩<->等級、Google event<->內部 dict、全天 end 換算、patch body、month_range、系統時區
│   ├── google_client.py          # Google Calendar／Tasks API 薄封裝（含 Tasks：list_tasks／insert_task／patch_task／delete_task、build_tasks_service、has_tasks_scope；同步阻塞，須在背景執行緒呼叫；httplib2 逾時 15 秒；OAuth 逾時 180 秒）
│   ├── event_store.py            # EventStore(QObject)：行程資料唯一來源、signals、ThreadPoolRunner / DaemonThreadRunner
│   ├── scale_reader.py           # 藍牙體重計讀取：parse_packet 純函式、ScaleReader(QObject)（背景 daemon thread + asyncio + BleakScanner，只有按「開始秤重」才掃描；session token 丟棄遲到訊號、啟動約 10 秒與整體 60 秒逾時、重複結果略過）
│   ├── task_store.py             # TaskStore(QObject)：待辦（Google Tasks，只顯示沒有 due 的項目）唯一來源；憑證與執行緒經 EventStore.run_tasks_job；session／generation 丟棄過期結果、同 id 寫入進行中忽略重複、clear_completed 逐筆刪除
│   └── weight_store.py           # 體重紀錄儲存（純 Python）：WeightRecord／WeightStore，原子寫入 data/weight_log.json、損毀備份、讀取失敗不覆蓋
├── ui/
│   ├── theme.py                  # 設計 token（顏色、字級、間距、圓角、版面尺寸、PRIORITY_*）與 qss() 範本替換；純資料，不依賴 PyQt6
│   ├── styles.py                 # 全域 QSS（依元件分段：按鈕、輸入、開關、選單、捲軸、導覽、工具列、面板、對話框、設定、toast…）、build_palette、apply_app_style、qcolor、make_font、fit_text、repolish
│   ├── icons.py                  # SVG 圖示載入與上色：icon()/pixmap()，處理高 DPI；QSS 用的上色圖示匯出
│   ├── components.py             # 共用元件：IconButton、SegmentedControl、SyncStatusBadge、LevelDot、level_color、level_bg、level_text、sync_state_presentation
│   ├── nav_sidebar.py            # 52px 圖示導覽列：Logo／日曆／待辦／喝水／MLB／體重／設定（checkable 互斥）＋底部喝水倒數（set_countdown、format_countdown）
│   ├── main_window.py            # 主視窗外框：NavSidebar + QStackedWidget(CalendarView, TodoView, WaterView, MlbView, WeightView, SettingsView)，首次顯示啟用深色標題列，closeEvent 縮到托盤
│   ├── calendar_view.py          # 日曆頁：工具列（標題、‹ ›、今天、月/週/日、同步徽章、新增）+ 視圖區 + 右側面板；串接 EventStore
│   ├── calendar_logic.py         # 日曆純邏輯（不 import Qt widgets）：月格日期、週日期、行程日期解析、即將到來規則、還有 N 天、時間軸重疊分欄
│   ├── month_grid.py             # 月視圖（QPainter 自繪）
│   ├── time_grid.py              # 週／日共用時間軸視圖（QPainter 自繪）
│   ├── side_panel.py             # 右側 300px 面板：即將到來、選取日清單、等級圖例
│   ├── calendar_dialog.py        # 行程新增/編輯對話框（2 欄排版、等級色點、全天開關、DatePopupButton；開始/結束連動：改開始時結束依「目前長度」跟著移，結束早於開始時標紅並停用儲存）；提醒時間選單尚未實作
│   ├── confirm_dialog.py         # 共用確認對話框 ConfirmDialog（刪除、登出）
│   ├── settings_view.py          # 設定頁：段落式清單（一般、Google 日曆）；喝水提醒已移至 water_view.py
│   ├── water_view.py             # 喝水提醒頁：大字倒數（set_countdown，None 顯示「已停用」）＋啟用開關、提醒間隔、測試按鈕
│   ├── mlb_view.py               # MLB 每日頁：頂部標題＋「重新整理」，QWebEngineView 內嵌 MLB_DAILY_URL（首次顯示才建立並載入）；載入失敗顯示提示 QLabel；新視窗請求交給系統瀏覽器
│   ├── todo_view.py              # 待辦頁：標題／同步狀態／橫幅（需要授權、離線）、新增輸入列、可捲動未完成清單（行內編輯、子工作縮排）、可摺疊已完成區（最近 30 天、清除已完成）
│   ├── weight_view.py            # 體重頁：摘要卡（最新體重／BMI／與上次差值／開始秤重）、趨勢卡（30 天／90 天／全部）、歷史卡（新到舊、刪除、分批顯示更多、手動新增）
│   ├── weight_chart.py           # 體重趨勢折線圖（QPainter 自繪）：X 依真實時間、Y 好看刻度、hover 提示；點很多時只畫線與最新點
│   ├── weight_dialog.py          # 手動新增體重對話框（日期時間不可晚於現在、體重 20–200 公斤）
│   ├── toast_window.py           # ToastWindow（info/water/danger、按鈕、關閉鈕、hover 暫停）與 ToastStack（多則堆疊與重排）
│   └── tray_menu.py              # 托盤右鍵選單建構（圖示、無 emoji）
└── utils/
    ├── autostart.py              # 開機自啟動登錄檔控制模組 (支援 --minimized 靜默啟動)；預設關閉，啟動時 `sync` 僅在 Registry 與設定不一致時才寫入／刪除（`plan_sync` 純函式決策，`get_registered_command` 唯讀）
    ├── config_manager.py         # 設定檔讀寫 (config.json)；save_config_or_warn 寫入失敗時提示使用者
    ├── logger.py                 # 日誌設定 (get_logger，RotatingFileHandler 寫入 data/logs/)
    ├── paths.py                  # 集中路徑定義
    ├── water_timer.py            # WaterCountdown：喝水倒數純邏輯（tick／snooze／reset，無 Qt）
    └── win_titlebar.py           # enable_dark_titlebar：DWM 深色標題列；set_cloak：DWMWA_CLOAK 暫時隱藏視窗（避免 RHI 啟動白閃）；失敗回傳 False 不 raise
```

## 2. 資料流與組件交互說明
1. **開機靜默啟動與托盤化**：系統開機啟動時 `main.py` 接收 `--minimized`，不呼叫 `window.show()`，直接隱藏於 `QSystemTrayIcon`。
2. **視窗關閉攔截 (`closeEvent`)**：`MainWindow.closeEvent` 依 config 的 `minimize_to_tray`（設定頁可切換）決定隱藏至托盤或結束。
3. **托盤右鍵選單**：`ui/tray_menu.py` 建構，含圖示的「顯示主視窗」「測試喝水提醒」「設定」「退出程式」，樣式由全域 QSS 的 QMenu 分段套用。
4. **Google 日曆與色彩標籤等級**：`services/event_mapping.py` 以 `extendedProperties.private.secretary_priority` 為主判斷等級，缺少或不合法時以 `colorId` 備援（11、4 大 30 天 / 5、6 中 7 天 / 2、10 小 3 天；未對應視為小事件），顯示為色條與圓點。
5. **喝水提醒**：`main.py` 每秒 tick `utils/water_timer.WaterCountdown`，到時以 `ToastStack` 顯示 water 樣式 toast（按鈕「延後 10 分鐘」「已喝」）；導覽列底部與喝水頁大字皆以 `set_countdown` 顯示剩餘時間（停用時餵 `None`）。喝水頁的測試按鈕只發 `test_toast_requested`，由 `main.py` 顯示 toast，確保仍走堆疊。
6. **Google 日曆原生多階段提醒 (reminders.overrides)**（Phase 4 規劃中，尚未實作）：透過 `services/event_mapping.py` 傳遞與讀取 API 原生 `reminders`。

### 2.1 設計系統（階段 C）
- `ui/theme.py` 為所有視覺數值的唯一來源；`ui/styles.py` 把 token 組成全域 QSS，由 `main.py` 以 `apply_app_style(app)` 一次套用（同時設定 palette 與全域字型，頂層視窗底色因此預設為 BG）。
- 元件以 objectName、動態屬性 `variant`（按鈕）與 `role`（語意 label）選擇樣式，切換屬性後呼叫 `repolish()`。
- 圖示：`assets/icons/*.svg` 為專案自繪的 24 格線條圖示，風格參考 Lucide（ISC 授權），非複製其原始檔；`ui/icons.py` 依 token 上色並處理高 DPI。
- 深色標題列：`utils/win_titlebar.py` 只呼叫 DWM 視窗屬性（不碰 Registry），主視窗與對話框 showEvent 時啟用。

### 2.2 日曆頁結構與設計取捨
- **導覽**：`NavSidebar` 為 52px 圖示列。頁面順序為 日曆(0)／待辦(1)／喝水(2)／MLB(3)／體重(4)／設定(5)，與側欄按鈕順序一致（`PAGE_CALENDAR`／`PAGE_TODO`／`PAGE_WATER`／`PAGE_MLB`／`PAGE_WEIGHT`／`PAGE_SETTINGS`），六顆按鈕都走 `set_active_page`。喝水為獨立頁面（`WaterView`）：頂部大字倒數，下方沿用設定頁的卡片列放開關、間隔、測試；`main.py` 每秒同時餵導覽列與喝水頁。
- **MLB 內嵌頁**：`MlbView` 以 `QWebEngineView` 內嵌 `https://haolun588.github.io/MLB-daily/index.html`（常數 `MLB_DAILY_URL`）。第一次顯示該頁才建立 view 並載入（延遲載入，不拖慢啟動）；`loadFinished(False)` 時顯示「無法載入 MLB 頁面，請檢查網路後按重新整理」；網頁開新視窗（`newWindowRequested`）改由 `QDesktopServices` 用系統瀏覽器開啟。QtWebEngine 要求在建立 `QApplication` 前先 `import PyQt6.QtWebEngineWidgets`，故 `main.py` 與 `tests/conftest.py` 都有此 import。`main.py` 另在匯入 PyQt6 前設定 `QT_WIDGETS_RHI=1`（可由環境變數覆寫），避免第一次顯示 MLB 頁時 Qt 重建主視窗而閃爍。
- **自繪而非現成元件**：月視圖、時間軸以 QPainter 自繪，不用 `QCalendarWidget` 或 `QTableView`+delegate。理由：格內色條 chip、「+N」、今天淡底需精細控制；命中測試是純幾何，可直接單元測試；時間軸的重疊並排分欄與現在時間線，標準元件無法表達。（`DatePopupButton` 彈出的小月曆仍是 `QCalendarWidget`，僅供挑日期。）
- **純邏輯分離**：`calendar_logic.py` 不依賴 Qt widgets，涵蓋月格 42 格、週日期、`parse_event_dates`、`upcoming`、`timed_layout` 等，有完整單元測試。
- **右側面板**：「即將到來」規則為明天以後依等級 30/7/3 天內、含進行中行程、排除已結束的定時行程、今天開始的只出現在選取日清單；另有選取日清單與等級圖例。

### 2.2.1 體重頁與藍牙體重計
- **只在按下「開始秤重」才掃描**：`ScaleReader` 平常不做任何藍牙動作；`start()` 才開背景 daemon thread，內部跑自己的 asyncio loop 與 `BleakScanner`（bleak 在執行緒內延遲 import，絕不阻塞 Qt 主執行緒）。被動接收 BLE 廣播，不連線，因此手機的 OKOK app 若先連上體重計會收不到。
- **封包格式**（manufacturer data 接回 little-endian 2 byte company id，共 15 byte）：`[0]=0xC0`、`[1]` 量測序號（定住時 +1）、`[2:4]` 體重 big-endian /100 公斤、`[8]` 0x25 已定住／0x24 未定住或待機、`[9:15]` 裝置 MAC。辨識條件為長度、`0xC0`、旗標與 MAC 同廣播位址，不寫死裝置位址；體重 20–200 公斤才算有效。
- **session 與取消**：每次 `start()` 是一個 session（token）；取消、逾時（60 秒）、新 session 開始後，舊 session 遲到的訊號一律丟棄，每個 session 最多一個終結訊號；取消以 `call_soon_threadsafe` 立即喚醒 asyncio 等待，任何結束路徑都停止 scanner；`shutdown()` 在 `quit_app` 呼叫並以約 2 秒為限 join。
- **重複結果**：體重計定住後約 15 秒仍重複廣播同一結果，`ScaleReader` 記住上次「確實送達」的 (address, seq, kg) 與時間，60 秒內相同者略過，繼續等新的量測。
- **儲存**：`WeightStore` 純 Python，原子寫入（同目錄 mkstemp + fsync + os.replace）；寫入失敗記憶體回滾並拋出例外，UI 以對話框提示並附上該次體重；檔案損毀先備份再從空開始（`corrupt_backup` 供頁面頂端提示）；讀取 OSError、備份失敗、版本較新時不當成空資料，寫入前必須重新成功讀取，否則拋 `WeightStoreError`。體重數值屬個資，不寫入日誌。
- **身高與 BMI**：身高存在 `config.json` 的 `height_cm`（0 為未設定，有效範圍 50–250，1–49 視為未設定，`utils/config_manager.get_height_cm` 負責安全處理壞值）；設定頁 SpinBox 關閉 keyboardTracking，變更走 signal → `main.py` → `save_config_or_warn`，並即時更新體重頁 BMI。
- **MainWindow 注入**：`MainWindow(weight_store=None, weight_reader=None)`；未注入時用只存在記憶體的 `WeightStore()`，確保測試與預覽不會碰真實的 `data/weight_log.json`。
- **不做體脂**：廣播裡的阻抗欄位為固定值，沒有可用資訊，故不估算體脂。

### 2.2.2 待辦頁與 Google Tasks
- **資料來源**：Google Tasks 預設清單（`@default`）為唯一來源，只顯示「沒有 `due`」的項目（有期限的留給日曆）。原始快取保留有 due 的項目（判斷子工作用），對外 `open_tasks()`／`completed_tasks()` 只回沒有 due 的複本；已完成只取最近 30 天。
- **憑證與執行緒由 `EventStore` 獨家持有**：`TaskStore(auth_store)` 不持有 creds，所有 API 呼叫走 `auth_store.run_tasks_job(op, on_success, on_error)`，與日曆在同一條單執行緒 runner 序列化，避免 token 續約競態。`EventStore.handle_credentials_error` 在 RefreshError 時清憑證並發 `auth_state_changed(False)`，但舊 job 的 RefreshError（憑證已被重新授權換掉）不會清掉新憑證。
- **權限（scope）**：OAuth 時請求日曆＋Tasks；但 `load_credentials` 不傳 SCOPES，使用 token 檔自己記錄的 scopes（沒有 scopes 欄位時只視為日曆），否則舊 token 帶新 scope 續約會 `invalid_scope`、連日曆也被登出。舊 token 沒有 Tasks 權限時待辦頁顯示「重新授權」橫幅。使用者在同意畫面取消勾選部分權限時（oauthlib 會 raise Warning，或回傳的 granted_scopes 缺漏），轉成 `AuthError`，且不覆寫原 token。
- **讀取**：`list_tasks` 查兩次並各自分頁（未完成；已完成加 `showHidden=True`＋`completedMin`，因為在 Google 官方 app 完成的項目是 hidden），以 id 去重、略過 deleted。頁面可見時立即 refresh，並每 5 分鐘輪詢；不可見（含縮到托盤）停止。同時最多一個進行中的 fetch，期間收到的重抓請求在結束後補抓一次。
- **寫入**：成功後才更新本地、使用 Google 回傳值；同一 id 有寫入進行中時忽略重複操作；404/410（手機上已刪）移除本地並重抓。`clear_completed` 逐筆刪除「目前顯示的」已完成項目，絕不用 `tasks.clear`（會連有期限的項目一起清）；仍有未完成子工作的已完成父項略過。
- **session**：登出或換帳號（`operation_succeeded("auth")`）時清空資料、session 與 generation 加一，舊 session 的寫入／拉取結果一律不套用。`check_connection` 也會發 `auth_state_changed(True)`，不會因此清資料。
- **UI**：`TodoView` 重建清單用 `deleteLater` 並保留捲動位置；行內編輯中收到 `tasks_changed` 不重建，結束編輯後再補建；儲存失敗時保留編輯框，失焦（含錯誤對話框造成）不會自動重送同一內容，只有再按 Enter 才重試（依賴 `main.py` 在 view 建立之後才連 `operation_failed`）。
- **授權失效（RefreshError）**：`EventStore` 在 tasks 路徑先呼叫 `on_error`（TaskStore 以目前 session 對該筆寫入恰好提示一次），再清憑證，並發 `credentials_invalid` → `auth_state_changed(False)` 與 `sync_state_changed("error")`（日曆徽章同步顯示錯誤）。排隊中的其他寫入在 job 開始時發現憑證已被清掉，各自回報一次「授權已失效」；使用者主動登出或重新授權取代排隊中的寫入（`_Superseded`，job 開始前被攔下）時，日曆 add/update/delete 與待辦寫入各提示一次「登入狀態已變更，這次操作未送出，請再試一次」（fetch/check 靜默，不改同步狀態）；已送出的舊 session 寫入不套用本地結果，失敗時照實回報。授權失效造成的重置不換 session（讓上述失敗仍能回報），並發 `TaskStore.session_reset(True)`，view 把未儲存的編輯文字移到新增輸入框；登出／換帳號則清除。
- **token 檔寫回**：`EventStore._save_if_current` 在 `_token_guard` 鎖內檢查「仍是目前憑證且不在授權中」才寫；登出刪檔與授權成功換憑證用同一把鎖，舊 job 不會把舊 token 寫回（`refresh_if_needed(..., save=)` 與 job 結尾兩處都走它）。
- **破壞性操作不信任快取**：`delete(id, known_children)` 與 `clear_completed(ids)` 的背景 op 先用 `list_all_tasks`（showCompleted+showHidden、不帶 completedMin、分頁）重抓完整清單再複核：只刪仍已完成、沒有期限、且所有子工作（含 30 天前、有期限）都在確認集合內者；先刪子再刪父；有使用者不知道的未完成／有期限子工作或項目被加上期限就中止、回報並重抓（已完成且無期限的舊子工作不阻擋；中止時把重抓到的子工作記入 `_extra_children`，`child_ids()` 併入，再按刪除會出現確認框）。清除時重抓後不存在的項目視為已移除，結束一律 `refresh()`。view 在開確認框前先取得 ids（`clearable_completed_ids()`）與已知子工作（`child_ids()`），對話框數量以此為準。
- **清單版面**：未完成與已完成各是一張卡片（`TodoCard`），項目以 1px 分隔線區隔；勾選鈕（`_CheckButton`）為自繪正圓，可點擊範圍大於圓。重建時卡片本身保留，只換列；編輯中的那一列（文字、游標）原封保留，其他列照常更新。編輯框忽略右鍵選單（PopupFocusReason）與切換視窗（ActiveWindowFocusReason）造成的失焦。
- **隱私**：待辦標題屬個資，日誌只記 id 與操作種類；`HttpError` 內容只用來分類，不記錄。

### 2.3 日曆資料流
`EventStore` signals → `CalendarView`（`events_changed`、`sync_state_changed`）／`SettingsView`（`sync_state_changed`、`auth_state_changed`）／`SyncStatusBadge`（經 `CalendarView` 轉入 `set_state`）。拉取範圍：月／日視圖以選取日所在月份、週視圖以該週第一天所在月份呼叫 `ensure_month`，`EventStore` 自帶前後各一個月。

## 3. 行程同步資料流（階段 B）
```
UI (CalendarView / SettingsView / CalendarDialog)
   │  呼叫 add_event / update_event / delete_event / ensure_month / authorize
   ▼
EventStore (主執行緒，單一實例，由 main.py 建立並注入各 view)
   │  把工作交給 runner
   ▼
ThreadPoolRunner（單執行緒 QThreadPool，API 呼叫依序執行）
OAuth 授權改用 DaemonThreadRunner（獨立 daemon 執行緒，不佔用 API pool）
   │  worker 內自建 service（每個 worker 一個，httplib2 非 thread-safe）
   ▼
services/google_client.py ──► Google Calendar API
   │  結果（成功值或例外）以 QueuedConnection signal 回主執行緒
   ▼
EventStore 更新本地清單（寫入成功才更新；fetch 失敗保留舊資料；過期世代的 fetch 結果丟棄）
   ├─► events_changed(list) ──► CalendarView 重繪月/週/日視圖、「即將到來」與選取日清單
   ├─► sync_state_changed / auth_state_changed ──► SettingsView 更新狀態
   ├─► operation_succeeded(action)
   └─► operation_failed(action, 訊息) ──► main.py：toast；寫入類（add/update/delete/auth）另跳 QMessageBox
                                          （fetch/check 相同訊息連續只提示一次）
```
- 內部 event dict 欄位：`id, title, all_day, start, end, priority, location, notes, color_id`；全天事件 `end` 為含當天（Google `end.date` 減 1 天）。
- 拉取範圍為 `ensure_month` 指定月份前後各一個月（`month_range`），切換月份／週自動拉取；錨點規則見 2.3。
- UI 不直接呼叫 `google_client`，一律經 `EventStore`。
