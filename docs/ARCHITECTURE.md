# 架構與效能設計

## 依賴方向

單向朝內：`ui/` → 領域模組 → 無依賴的葉節點。領域層不知道 Qt 或 VLC 的存在。

```text
src/cctv_wall/
  vendors.py      舊版各廠牌 RTSP 路徑樣板，只供載入舊設定時轉成網址（無依賴）
  layout.py       格子與分頁算術                              （無依賴）
  resources.py    CPU／記憶體取樣（ctypes 直呼 Windows API，無第三方依賴）
  models.py       Camera（name/url/user/password）/ Site / Workspace，建構即驗證，全部不可變；舊格式在此轉換
  i18n.py         zh_TW／en 翻譯目錄與 Translator（只依賴 models 的語言常數）
  urls.py         Camera → 可播放的網址（播放時才把帳密組進網址）、串流標記替換、日誌遮罩
  performance.py  唯一一組 libvlc 調校：INSTANCE_ARGS（Instance 參數）與 media_options_for（每路選項）
  player.py       Player／PlayerFactory 協定、libvlc 實作與測試用假實作；VLC 參數由播放器自己套用
  credentials.py  密碼存檔時以 Windows DPAPI 加密／解密
  repository.py   workspace.json 讀寫（唯一讀寫設定檔的模組）
  event_log.py    輪替式診斷日誌（1 MB × 4），寫在設定檔旁邊；不依賴 Qt，程式內檢視以 add_listener 訂閱
  vlc_runtime.py  打包後把 python-vlc 指向包內的 libvlc
  gst_sync.py     GStreamer 後端：嚴格時間戳同步，或各格獨立播放；frame_lag() 讀畫面的 NTP 拍攝時間供 AI 結果對齊
  sync_probe.py   逐台攝影機探測 RTCP Sender Report 可用性
  camera_table.py 攝影機清單 ↔ 試算表（.xlsx 用 openpyxl、.csv）：讀檔、猜欄位、逐列轉攝影機、合併到工作區（不碰 Qt）
  ai_feed.py      AI 結果 TCP 來源：NDJSON 解析、攝影機對照／略過規則／代碼文字、顯示延遲、斷線重連（不碰 Qt）
  build.py        版本化單一 EXE 發行包建置（build cctv-wall）
  ui/theme.py         全站 Qt 視覺主題，明／暗兩套與調色盤；apply_theme 向 Qt 指定深淺色（連標題列一起變）；painted_icon
  ui/flat_tree.py     兩層樹狀清單，在列內自繪縮排與展開箭頭（避開 Windows 11 樣式的選取破圖）；側欄與設定視窗共用
  ui/navigation.py    左側地點／攝影機樹狀導覽：切換、排序、Ctrl＋點選多台、右鍵選單，決策全部往上委派
  ui/view_mode.py     全螢幕／放大單格／填滿畫面等顯示狀態，不可變值，可脫離 Qt 測試
  ui/frameless.py     無邊框視窗的拖曳與縮放邊條
  ui/wall.py          Qt 影像牆：每列一個 QSplitter 疊成可拖曳的格子；只維持可見格數的播放器與原生 VLC surface、畫格下方的 AI 結果條、斷線重連
  ui/control_bar.py   頂部列：顯示地點／播放路數／資源用量，按鈕只回報給主視窗
  ui/camera_form.py   攝影機欄位表單（設定視窗與單台攝影機對話框共用）
  ui/editor.py        Qt 設定視窗：所有修改都在工作副本，套用／確認才交給主視窗、取消即捨棄；
                      多選、Del／Alt+↑↓／F2／Ctrl+N 快捷鍵；關閉時影像牆重載一次
  ui/site_commands.py 側欄的地點與攝影機指令（複製／改名／刪除／AI 連線／新增或編輯攝影機）：回傳新的 Workspace 或 None
  ui/logs.py          事件紀錄與同步診斷對話框（唯讀）
  ui/ai_panel.py      AI 結果側欄：把 socket 執行緒的事件轉回 GUI、到顯示時刻才分派到畫格
  ui/ai_feed_editor.py AI 辨識連線對話框：連線與對齊、攝影機對照與單台篩選、畫格下方分行、訊息格式
                      （表單↔設定的轉換可單獨測試）
  ui/table_import.py  匯入對話框（每欄指認欄位、預覽與錯誤列）、匯出、剪貼簿貼上；介面同 site_commands
  ui/startup.py       啟動進度畫面
  ui/app.py           Qt 主視窗：組裝上述元件、持有 Workspace 並負責記憶
  __main__.py     進入點：唯一知道真實實作的地方（--check / --dry-run）
tests/
  test_domain.py       模型驗證、URL 組裝、帳密不外露、舊設定轉換、攝影機置換
  test_persistence.py  workspace.json 讀寫、打包後的設定檔路徑、啟動畫面容錯
  test_playback.py     格子分頁、libvlc 選項、打包後的 libvlc 定位
  test_resources.py    CPU 用量換算
  test_i18n.py         翻譯目錄守門：兩語言鍵對齊、無死鍵、佔位符一致
  test_reconnect.py    斷線重連的退避節奏、AI 結果條不重複套用樣式（offscreen Qt）
  test_keyboard.py     主視窗鍵盤瀏覽：方向鍵選取／切換放大、Enter、Tab 切地點（offscreen Qt）
  test_widgets.py      AI 對話框橫排的種類不被截斷（offscreen Qt）
  test_sync.py         GStreamer 管線元件與凍結環境的 PATH 行為
  test_build.py        發行名稱清理與建置流程
  test_camera_table.py 試算表讀寫（UTF-8／Big5 CSV、xlsx）、猜欄位、逐列轉換與錯誤列、合併去重、匯出再匯回
  test_ai_feed.py      AI 結果解析、時間格式、延遲釋放、本機 loopback 連線與重連
cctv_wall.spec    PyInstaller 打包設定
```

換掉任何一層都只動一個檔案：

| 想改的事 | 要動的檔案 |
| --- | --- |
| 改存 SQLite 或雲端 | `repository.py` |
| 換播放後端（mpv、ffmpeg） | `player.py` |
| 調整 libvlc 解碼／快取參數 | `performance.py` |
| 加地點層級的操作 | `ui/site_commands.py` 加一個函式，並在 `app.SITE_COMMANDS` 加一列 |
| 加介面語言 | `models.SUPPORTED_LANGUAGES` 與 `i18n._MESSAGES` 各加一項（測試會強制鍵對齊） |
| 改 AI 結果的訊息格式 | `ai_feed.parse_line`（連線與顯示不用動） |
| 改視覺樣式 | `ui/theme.py`（明暗各一份明碼 CSS，刻意不抽模板以便一眼掃完） |

---

## 效能設計（低階電腦）

每頁格數由操作員在頂部列設定（`Workspace.tiles_per_page`，固定上限 36，
`models.TILES_LIMIT`），libvlc 只有 `performance.py` 這一組調校。

省 CPU 的手段，依實際效果排序：

1. **只播當前地點的當前頁** —— 40 路的 workspace 也永遠只有一頁的解碼器在跑。
   切換地點或翻頁前會先 `release()` 所有播放器。放大單台超過 `focus_saving_seconds` 後，其餘格
   `Player.set_paused`（RTSP PAUSE，連線保持、解碼器保留）。關掉影像軌在 libvlc 3 會讓整個輸入結束，所以不採用。
2. **網址指向子碼流（如 `/stream2`）** —— 從源頭少送像素，比任何本地優化都有效。
3. **`--avcodec-hw=any`** —— 把 H.264/H.265 解碼丟給 GPU。
4. **`:avcodec-skiploopfilter=nonref`** —— 只對非參考畫格關 deblocking，省下大量 CPU。
5. **`--no-audio`** —— 監視器不需要聲音，一律不解碼音訊。
6. **`--drop-late-frames`** —— 來不及就丟，不要讓延遲累積；快取 1000 ms。
   RTSP 另設 `:rtsp-frame-buffer-size=2000000`：live555 預設 250 000 bytes 裝不下高解析度關鍵影格，會截掉畫面後段。
7. **共用一個 libvlc Instance** —— 每個 Instance 都要掃一次外掛並佔記憶體。
8. **錯開建立連線** —— 每頁格數越少間隔越長（≤4 格 650 ms、≤9 格 350 ms、其餘 175 ms），嚴格同步模式不錯開。
9. **CPU 只每 2 秒取樣一次** —— 頂部列的資源顯示不跟著每次重繪取樣；頂部列看不到（填滿畫面、
   全螢幕）或視窗最小化時不取樣。

介面這邊刻意避開的成本（遠端桌面上每次重繪都要傳畫面）：

- **AI 結果條**：同色連續亮著時只重啟計時器，不重設樣式表（每次 `setStyleSheet` 都會重新解析
  全站 QSS）；寬度不隨文字變，長結果不會撐寬畫格、連帶讓旁邊的原生影像視窗重排。
- **AI 側欄**：釋放計時器只在有待顯示的結果時才跑；每批結果只捲動一次；攝影機顏色查表。
- **AI 解析**：攝影機對照與代碼文字表依連線快取（`ai_feed._lookup_tables`），不必每行在接收執行緒重建；
  沒設 labels 就不走遍訊息。
- **播放確認**：250 ms 的快速確認最多跑 30 秒，之後交給 5 秒稽核；播放路數有變才更新頂部列。
- **錯誤狀態條**：稽核每 5 秒重複同一則訊息時不重新套用樣式。
- **事件紀錄視窗**：新紀錄逐行附加，不整份重設。

其他有感的細節：

- 預設打包成單一 EXE，解壓完成後顯示程式內的進度小畫面（解壓期間 Python 還沒執行，無法顯示畫面）。
- 不打包 `plugins.dat`，避免 libvlc 每次啟動都因快取失效而重掃並噴錯誤。

還想更省：攝影機網址改用子碼流、每頁格數調小。

> **libvlc 調校對嚴格同步無效**：嚴格同步走 GStreamer，`performance.py` 的選項
> 全是 libvlc 專屬。開啟嚴格同步後只剩「每頁格數」有作用。介面上目前看不出來。

---

## 已知的技術債

### `MainWindow` 仍持有檢視狀態

頂部列已抽成 `ui/control_bar.py`。`MainWindow` 仍負責：視窗外框與檢視模式、地點／分頁／放大／
多選的狀態、工廠替換、側欄寬度、快捷鍵、語言切換與關閉流程。放大與多選的狀態和影像牆呼叫綁在
一起，目前沒有出錯的跡象，所以不另外抽出；出現相關 bug 時再比照 `ui/view_mode.py` 收成不可變值。

### 註解語言

每個檔案的註解只用一種語言，沿用該檔原本的主要語言（`models.py`、`ai_feed.py`、`layout.py`、
`vendors.py`、`vlc_runtime.py` 與 `tests/test_reconnect.py` 為中文，其餘英文）。守門測試用正則讀
原始碼，改註解不影響它們，但別動到 `t("…")`、`_element("…")`、`REQUIRED_ELEMENTS` 裡的字面值。

### 重連的後續強化（目前版本已可用，以下屬加分）

- 沒有「連續失敗 N 次就標記為長期離線」的狀態，會一直每 30 秒重試下去。
- 重連成功後要等下一次稽核（最多 5 秒），頂部列的播放路數才更新。

### GUI 介面改善

- **字級**：`ui/theme.py` 直接寫死多種 pt 尺寸，沒有統一級距，也不能調整。低階電腦常配小螢幕或
  高 DPI，可考慮抽成級距常數加一個全域縮放設定。
