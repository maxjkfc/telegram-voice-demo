# voice-demo 排錯記錄與事後檢討

> 2026-07-23 ～ 07-25，把 TG 語音通話 × Gemini Live 從零串到能通話的過程。
> 這份文件的重點不是「修好了什麼」（那些在 git log 和程式碼註解裡），而是**每一次判斷錯在哪、
> 為什麼會錯、下次靠什麼提早抓到**。所有「本來以為」都保留原樣，因為那才是教訓所在。

---

## 一、最貴的三個誤判

### 1. event loop 錯置 —— 誤判成「Telegram 不推送給我們」

| | |
|---|---|
| **症狀** | 登入成功、能發訊息、能查對話列表，但**任何**入站事件（訊息、來電）都收不到。手機撥打永遠停在「正在請求」。 |
| **我的判斷** | 伺服器把這條 session 靜音了。理由：`updates.GetState` 的 `pts` 有前進（264→267），代表伺服器有記帳，但 handler 一則都沒收到 → 「有記帳但不推送」。 |
| **真因** | `main.py` 在 module 層建 `Client()`，`Client.__init__` 當場用 `asyncio.get_event_loop()` 記住一條 loop；`asyncio.run(main())` 又開了另一條。Pyrogram 的 Dispatcher 把 16 個 handler worker 建在**前者**——一條永遠不會運轉的 loop 上。更新一路收進佇列，**沒有任何 worker 在跑**。 |
| **怎麼抓到的** | 對照實驗：同帳號、同 session、同網路、同探測腳本，唯一差別是把 `Client()` 建在 running loop 內 → 立刻收到推送。 |
| **修法** | `asyncio.run(main())` → `app.run(main())`，並在 `main()` 開頭加 loop 一致性守衛，不一致直接 `SystemExit`。 |

**代價**：請使用者登出重新登入一次、掛了 30 分鐘觀測、準備等 24 小時、研究 api_id 反濫用風控——全部白做。

**錯在哪（兩層）**：

1. **把唯一的線索當雜訊濾掉。** 每次 Ctrl-C 關機都會噴 `RuntimeError: Task ... attached to a different loop`，出現至少三次，我不但沒看，還在 `grep` 裡主動把它過濾掉，理由是「Pyrogram 收尾的已知雜訊」。那行就是指紋。
2. **推論跳過了中間層。** 「pts 前進 + handler 沒反應」只能推出「伺服器記了帳、而我沒收到」。我直接跳到「所以伺服器沒發」，但「發了、收到了、只是沒人派發」這個中間狀態我從沒去驗。**「我沒收到」≠「對方沒發」。**

---

### 2. frame 長度 —— 查了三輪才發現一半的語音從沒送出去

| | |
|---|---|
| **症狀** | 通話接通了，但 AI 的聲音破音、斷斷續續、含糊。 |
| **我的判斷（依序）** | ①取樣率不對 → 查過，宣告路徑正確。②節拍飄移 → 量到確實慢 4.9%，修好了，**但症狀還在**。③`capture_time` 沒傳 → 正要動它。 |
| **真因** | ntgcalls 的 frame 契約是 **10ms**：`AudioSink::frameTime()` 寫死 10ms、`frameRate()`=100、`frameSize()` = `sampleRate*16/8/100*channels`（24kHz 單聲道 = 480 bytes）。而 `AudioStreamer::sendData` **完全忽略呼叫端傳入的 `size`**，固定只讀 `frameSize()` 那麼多；上游 `StreamManager::sendExternalFrame` 也不切塊。我們送 960 bytes/20ms → **只有前 480 bytes 被採用，後面 10ms 無聲丟棄，整整一半的語音從沒離開這台機器**。 |
| **怎麼抓到的** | 放棄猜測，直接去 GitHub 讀 ntgcalls 的 C++ 原始碼，從 `send_frame` 一路追到 `sendData`。 |
| **修法** | `FRAME_MS` 20 → 10（`FRAME_BYTES` 隨之 960 → 480）。 |

**錯在哪**：`test_stream_shapes` 裡有一行 `assert main.FRAME_BYTES == 960`，那個 960 是我自己用「24kHz × 20ms」推導的，不是查來的。它一路顯示綠燈，讓「frame 長度沒問題」看起來像**已驗證事實**，於是我把注意力全放到取樣率、節拍、時間戳上。**錯誤的斷言比沒有斷言更貴**——它會主動誤導。

順帶一提，這個 API 送太長不會報錯、不會警告，只是安靜地丟掉尾巴。這類「靜默成功」的 API 要自己加守衛。

---

### 3. 幽靈 GEMINI_API_KEY —— 在錯誤的 process 環境做測試

| | |
|---|---|
| **症狀** | `.env` 裡沒有 API key，但服務跑起來卻顯示用 API key 認證成功。 |
| **我的判斷** | 使用者自己設過。→ **被當面否定**：「從來都沒有寫入 api key」。 |
| **真因** | 那些「成功」的測試全是透過 Browser pane 的 `preview_start` 跑的，那是 Electron（User-Agent 有 `Electron/42.7.0`）開的子行程，**環境變數跟我的 Bash 工具、跟使用者的終端機都不同**。用我自己的 Bash 直接跑 `load_dotenv()` + `os.getenv()`，結果是空的。 |
| **教訓** | 認證、環境變數這類問題，**必須在真正會跑的那個 process 環境裡驗**。換一個殼跑出來的結論可能整個相反。也因此後續所有認證相關測試都改回終端機。 |

---

## 二、其他修掉的問題（較快收斂，但都同一家族）

| 問題 | 症狀 | 真因 | 教訓 |
|---|---|---|---|
| Vertex model 名稱錯 | 連線 15 秒逾時，訊息完全不透明 | `gemini-3.1-flash-live-preview` 在 Vertex 不存在 | 開 `websockets` DEBUG log，Google 其實 1.7 秒就回了 `CLOSE 1008: Publisher model ... was not found`。**逾時是我們自己蓋掉了對方的清楚錯誤。** 正確 model 用 `gcloud ai model-garden models list` 查權威清單，不用猜 |
| `start()` 蓋掉快速失敗 | 已知 1.7 秒的錯誤被硬拖到 15 秒 | 只等 `_ready`，沒有同時盯 `_pump` 是否已經死了 | 等待「成功訊號」時，必須同時等「失敗訊號」 |
| `_pump` 只迭代一輪 | AI 開場講完，之後麥克風完全沒反應 | SDK 的 `session.receive()` 是**單一回合**的 iterator（`live.py` 收到 `turn_complete` 就 `break`），我們迭代完就走出 `async with`、**自己把 session 關掉** | 一開始誤判成 `send_client_content` 的語意問題。真相來自讀 SDK 原始碼。舊 AI Studio model 不送 `turn_complete` 所以僥倖沒事，換 Vertex 才爆——**「之前能跑」不代表寫法正確** |
| `feed()` 未接 `ConnectionClosed` | 整個 aiohttp handler 爆掉 | Gemini 先收線、麥克風還在送 | 正常會發生的競態要接住，但**接住之後必須 log**，不能靜默 |
| 背景 task 靜默死亡 | AI 突然不回話，log 一片乾淨 | `_pump`/`_writer` 在 `start()` 後沒人 await，例外被 GC 吃掉 | 加 done callback 大聲喊。這是本次兩隻最貴 bug 的共同形狀 |
| 送出節拍飄移 | 聲音斷續 | 「送完 sleep 20ms」每輪多花掉 send 的時間，實測 21.1ms/frame、慢 4.9%（5 秒少送 243ms） | 改用 monotonic 絕對 deadline。**用量測取代體感** |
| `underrun` 統計在說謊 | 數字大得嚇人但無意義 | 檢查點放在內層迴圈外，而該迴圈的離開條件本來就是「不足一個 frame」→ 每輪必定成立 | 它在數迴圈圈數，不是數斷音。**會誤導的指標比沒有指標更糟** |

---

## 三、反覆出現的失誤模式

這一節才是這份文件的重點。上面每個 bug 都是一次性的，下面這幾條會一犯再犯。

### A. 把「收尾時的例外」當雜訊

關機、Ctrl-C、teardown 時噴的 traceback，本能上會被歸類成「已知雜訊」。但那往往是**唯一一個會漏出來的訊號**——因為執行期的失敗是靜默的，只有物件被銷毀時才會抱怨。

**下次**：任何 traceback 在歸類成雜訊之前，至少讀完它在講哪個物件、哪個生命週期。`attached to a different loop`、`Task exception was never retrieved`、`unclosed session` 這三種尤其不能跳過。

### B. 「我沒收到」≠「對方沒發」

中間永遠有第三種狀態：**收到了但沒被處理**。這次是 handler worker 在死 loop 上；同樣的形狀也可能是佇列滿了、filter 擋掉了、handler 註冊在錯的 group、例外被吞了。

**下次**：把鏈路畫出來（對方送出 → 傳輸層 → 接收層 → 派發層 → 我的 handler），確認自己的證據在哪一段，不要從頭跳到尾。

### C. 測試把「我以為的規格」寫死

`assert FRAME_BYTES == 960` 是自行推導的數字，卻讓錯誤假設頂著綠燈存活。

**下次**：外部函式庫的契約（frame 長度、取樣率、單位、呼叫順序）寫進斷言時，docstring 要標明出處（哪個 repo、哪個檔案、哪個函式）。查不到就別把數字寫死，改成量測或執行期檢查。

### D. 在不同的 process 環境做測試

**下次**：報告「環境變數／認證」相關結論前，先確認那個結論是從哪個 process 撈出來的。

### E. 靜默成功的 API

`send_frame` 送太長不報錯、只丟掉尾巴；Pyrogram 更新沒派發也不報錯。這類 API 的失敗完全不可見。

**下次**：串接新的外部 API 時，主動問一句「如果我傳錯了，它會告訴我嗎？」不會的話，自己加守衛或斷言。

### F. 理論推演打不過差異化實驗

24 小時安全期、api_id 反濫用、region 不對——這些理論都自洽、都有社群佐證的碎片，但全錯。真正終結問題的每一次都是**只改一個變數的對照組**。

**下次**：有兩個以上競爭假說時，先想「有沒有一個只改一個變數的實驗能一次砍掉一半」，而不是繼續蒐集佐證。

---

## 四、下次遇到「明明應該會動卻沒動」的檢查清單

1. **先看有沒有被我濾掉的訊號**：完整讀 traceback（含關機時的）、把 log level 開到 DEBUG、確認自己的 `grep` 沒有把關鍵字擋掉。
2. **確認證據落在鏈路的哪一段**：對方發了嗎 → 傳輸層收了嗎 → 我的程式派發了嗎 → handler 執行了嗎。不要從第一段跳到最後一段。
3. **確認測試環境等於真實環境**：同一個 process？同一組環境變數？同一條 event loop？
4. **外部契約去讀原始碼**，不要從文件推導、更不要從自己的假設推導。編譯過的函式庫就去讀它的 GitHub source。
5. **設計一個只改一個變數的對照實驗**，而不是累積更多間接證據。
6. **背景 task、被吞的例外、靜默 API** —— 在動手查之前先把這三處的可見度補上，否則等於矇著眼睛查。
7. **量測，不要靠感覺**：`_pace_probe.py` 那種二十行的探測腳本，比三輪猜測便宜太多。
8. **確認新加的測試紅得起來**：把舊實作接回去跑一次，確認它真的會失敗（本次 `test_writer_keeps_realtime_pace_without_drift` 有做這步，量到舊寫法慢 5.5%、確實會紅）。

---

## 五、目前狀態

**已驗證可用**：Vertex ADC 認證、Gemini Live 多輪語音對話（web 版 e2e 最快量到 63ms）、TG 登入與來電接聽、通話雙向音訊。

**未驗證／已知取捨**：
- `send_frame` 的 `capture_time` 一直傳 0，官方無文件，尚未確認影響。
- `_writer` 的節拍沒有補償長時間的時鐘飄移（monotonic deadline 只修累積誤差）。
- `main.py` 的 `_debug_raw` 是診斷用的暫時 handler，任務已完成，可刪。
- 私人通話（相對於群組語音）在 pytgcalls 生態裡案例較少，可參考的前人經驗偏薄。
