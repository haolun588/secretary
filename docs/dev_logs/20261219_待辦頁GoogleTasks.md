# 收工日誌 (Dev Log) - 2026-12-19 (待辦頁 Google Tasks)

## 目標
- 側欄新增「待辦」分頁，與 Google Tasks 雙向同步，只放「沒有期限」的提醒（有期限的留給日曆）。

## 設計與決定
- **舊 token 的 scope 陷阱**：舊 token 只授權日曆。若 `load_credentials` 仍把含 tasks 的 `SCOPES` 傳給 google-auth，續約請求會帶新 scope，Google 回 `invalid_scope`，連日曆也被登出。查 google-auth 2.56.3 原始碼確認：`from_authorized_user_info(info, scopes=None)` 在 scopes 為 None 時才使用 token 檔內的 `scopes`；續約（`_perform_refresh_token`）使用 `self._scopes`。因此改為不傳 scopes，檔內沒有 scopes 時只視為日曆權限；`to_json` 寫回的 scopes 也維持原狀。是否有 Tasks 權限由 `has_tasks_scope`（優先看 `granted_scopes`）判斷，沒有就在待辦頁顯示「重新授權」。
- **部分授權**：oauthlib 在回傳 scope 與請求不同時（例如使用者在同意畫面取消勾選 Tasks）會 raise `Warning`（帶 `new_scope`）。轉成 `AuthError`「未授予全部權限，請重新授權並勾選日曆與 Tasks」，並且在寫入 token 之前就中止，不覆寫原 token；另檢查回傳憑證的 `granted_scopes` 缺漏（涵蓋設了 relax 環境變數的情況）。
- **憑證與執行緒由 EventStore 獨家持有**：`TaskStore` 不持有 creds，API 呼叫經 `EventStore.run_tasks_job`，與日曆共用同一條單執行緒 runner，避免 token 續約競態。`_make_job` 把 service builder 參數化；RefreshError 發生時標記是哪份憑證失效（`e._secretary_creds`），`handle_credentials_error` 只在該憑證仍是目前憑證時才清除，避免舊 job 清掉剛重新授權的新憑證（日曆路徑一併受惠）。
- **讀取**：`list_tasks` 查兩次（未完成；已完成加 `showHidden=True`＋`completedMin`，因為在 Google 官方 app 完成的項目是 hidden），各自分頁（maxResults=100），以 id 去重、略過 deleted。`build_tasks_service` 使用套件內附的 static discovery（已驗證 `build("tasks","v1")` 不連網）。
- **TaskStore**：只有一個進行中的 fetch，期間的重抓請求以旗標記住、結束後補抓（手動操作後的重抓不遺失）；fetch 用 generation、寫入用 session 丟棄過期結果；登出或換帳號後 pending、adding、clearing 全部清空。`check_connection` 也會發 `auth_state_changed(True)`，因此 True 只更新狀態，不清資料。
- **清除已完成**：逐筆 `tasks.delete`（在同一個背景 job 內迴圈），不用 `tasks.clear`（會連有期限的項目一起清）；已完成但仍有未完成子工作的父項略過；部分失敗時移除已成功的並回報「已清除 N 項，其餘失敗」；遇到網路／授權類（非 HttpError）錯誤就中止，不逐筆等逾時。
- **UI**：版面比照體重／喝水頁。清單重建用 `deleteLater` 並保留捲動位置；行內編輯中收到 `tasks_changed` 只標記 dirty，結束編輯後補建。儲存失敗時保留編輯框，失焦（含錯誤對話框造成）不再自動送出同一內容，只有再按 Enter 才重試；這依賴 view 的 `operation_failed` slot 先於 `main.py` 跳對話框的 slot，所以 `main.py` 在 `MainWindow` 建立之後才連 `task_store.operation_failed`。備註 tooltip 以 `html.escape` 並包成富文字（避免 Qt 把跳脫字元當純文字顯示）；長連續字串每 24 字插入零寬空白讓 QLabel 可換行。
- **隱私**：待辦標題不寫日誌；`HttpError` 內容只用來分類（reason），不記錄；測試驗證日誌不含標題。

## 與規格的取捨／不確定
- 已完成區預設摺疊。
- 離線時寫入失敗會把狀態設為 offline（顯示橫幅），成功後回 ok。
- 預覽使用 `FakeTaskStore`（假資料）；實機畫面未驗證。

## 測試
- 新增 `tests/test_task_store.py`、`tests/test_todo_view.py`、`tests/task_fakes.py`；擴充 `test_google_client.py`（舊 token scope、分頁與去重、部分授權）、`test_event_store.py`（run_tasks_job、舊 RefreshError）、`test_nav_sidebar.py`、`test_icons.py`。

## 驗證狀態／注意事項
- **實機驗證**：2026-12-20 使用者實機試用（重新授權、雙向同步、修改／完成／刪除）回報正常。**仍未實機驗證**：離線、授權失效等少見情境；403 錯誤 reason 的實際格式（`accessNotConfigured`／`SERVICE_DISABLED`／`insufficientPermissions`）依官方文件假設。
- 使用者第一次使用需要重新授權一次（舊 token 只有日曆權限）。

## 審查後修正（2026-12-20）
- **RefreshError**：`run_tasks_job` 改為先 `on_error` 再清憑證，並發 `credentials_invalid`（讓 TaskStore 知道這次 auth False 是授權失效而非登出）；授權失效重置不換 session，排隊中的寫入各回報一次；日曆徽章同步 `sync_state_changed("error")`。
- **token 寫回競態**：`_token_guard`＋`_save_if_current`；`refresh_if_needed` 新增可選 `save` 參數（舊 client 沒有此參數時退回舊呼叫）。授權成功後在鎖內再存一次，確保檔案是新憑證。
- **破壞性操作**：新增 `list_all_tasks`；`delete(id, known_children)`、`clear_completed(ids)` 先重抓複核；`clearable_completed_ids()`、`child_ids()` 供 view 在確認前取得。
- **UI**：單張卡片＋分隔線、自繪正圓勾選鈕；編輯列在重建時保留；`session_reset` signal；焦點原因過濾；新增不搶編輯焦點；項目被別處刪除時保留編輯框並每次 Enter 提示；編輯儲存中的勾選延後套用；N 項在 needs_auth／首次載入時隱藏。
- **未處理／限制**：OAuth 額外 scope（見 progress.md）。
- 測試：新增 `tests/test_task_integration.py`；`task_fakes.py` 的假 client 改為會更新 remote、list_tasks 依 completedMin 過濾。

## 第三輪複審修正（2026-12-20）
- **單筆刪除**：重抓到的未知子工作若都是「已完成且無期限」（例如 30 天前完成、快取看不到）不再阻擋；有未完成或有期限的才中止，並把重抓到的子工作 id 記進 `_extra_children`，`child_ids()` 會併入，使用者再按刪除時出現「連同子工作刪除」確認框，確認後可刪。刪除成功或 session 重置時清除記錄。清除已完成的略過訊息改為「有未完成、有期限或較早完成的子工作」。
- **授權失敗時的編輯框**：`_finish_edit` 在非明確送出且編輯框唯讀（送出中／失敗未處理）時直接返回，不自動重送；需要授權／授權中時 `_stash_edit_to_input()` 把編輯文字移到新增輸入框（RefreshError 與 403 insufficientPermissions 都只會提示一次、只送一次 patch、文字不遺失）。
- **排隊寫入被取代**（登出／重新授權）：日曆 add/update/delete 發 `operation_failed`「登入狀態已變更，這次操作未送出，請再試一次」，fetch/check 靜默，且不把同步狀態改成 error。待辦寫入亦同；舊 session 已送出的寫入不套用本地結果，失敗時照實回報一次（不說「未送出」）。
- **清除已完成**：重抓後不存在的項目視為已移除並從本地清單刪除；結束一律 `refresh()`。
- 測試：`test_task_integration.py` 新增 A（含第二次確認後刪除成功）、B、C（日曆與待辦）、D 情境。原「主動登出時排隊寫入靜默」測試改為提示一次。
- 注意：B 的守衛（唯讀時不自動重送）與 needs_auth 時的文字搬移互為備援，目前單獨關掉守衛測試仍通過；另整合測試不能抽事件迴圈（會觸發其他測試遺留的 queued lambda 造成 access violation），改用 sendEvent 模擬失焦。

## 第三輪補充：編輯文字搬到輸入框的細節（2026-12-20）
- 編輯文字正規化後等於原標題（沒改過）時不搬到輸入框；`_stash_edit_to_input` 與 `_on_session_reset` 共用 `_move_edit_text_to_input`。
- 已送出的改名在等待回應時進入 authorizing：搬移時記下 `_moved`（前後文字），該 id 的 update 成功後，若輸入框內容仍等於搬移後的文字就還原；使用者改過則不動。
- 新增等待回應時又有文字移入：`_adding_text` 記下送出的文字，新增成功只移除這段，不再整個清空。
- 測試（`test_task_integration.py` 四項）已以變異方式確認修正前會失敗。
