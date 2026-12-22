# Standards candidates

| 分類 | 一句話 | 出處 |
|---|---|---|
| 規則 | 停用清理（patch `shutil.rmtree` 等）或模擬清理失敗的測試，暫存目錄一律經注入點（如 `mkdtemp_fn`）建在 `tmp_path` 下；建在真實 `%TEMP%` 會殘留，讓 WeChat smoke 的 no-leftovers 檢查失敗 | PR #51（`ea3117b`） |
| 規則 | 帶 `finally` 清理的函式，提早 `return` 失敗結果時要沿用同一個 `failures` 清單；另建新清單（`failures=[err]`）會讓 `finally` 追加的項目遺失，只輸出 `error` 的路徑也要把它帶上 | PR #70（`8dd5f0b`） |
| 規則 | 「資料新到何時」一律取複製快照之前的時間；讀完才取，會把刷新途中才到、副本裡沒有的訊息也算成已讀 | PR #74（`3b6dc83`） |
| 規則 | 新增或沿用 `_load_latest_records` 的呼叫都要傳 `failed_keys` 並處置；只傳 `failures` 時，損壞的對話紀錄被略過，狀態仍是 `ok` | PR #74（`3b6dc83`） |
| 測試 | Teams／WeChat smoke 的殘留檢查掃共用的 `%TEMP%`，同時有別的 reader 在跑就誤紅；改成讓子行程用測試自己的暫存資料夾，只檢查那裡 | PR #74 收尾時誤紅一次 |
| 測試 | 對真實資料跑的 smoke 測試，失敗訊息只能帶計數、布林與代碼：用 `pytest.fail(..., pytrace=False)`，不用裸 `assert`，未預期的例外也只報類別與行號；否則 pytest 會把真實內容印進 transcript | PR #83（`5cc2fe5`）；LINE、Teams 的還沒改，見 #85 |
