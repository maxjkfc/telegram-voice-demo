# voice-demo — TG 語音通話 × AI 即時語音

驗證一件事：**用 TG 個人帳號接一通語音通話，讓 AI 即時聽並即時講**。
中間不接 STT/TTS——Gemini Live 本身就是 audio-in / audio-out。

只是技術 demo：不共用任何正式服務的 session、不進 DB、一次一通。
**現況：TG 來電接聽、雙向音訊、多輪對話都已實際打通。**

排錯過程中踩到的坑（有幾個查了三輪才找到，而且都是「不會報錯」的那種）整理在
[docs/debugging-postmortem.md](docs/debugging-postmortem.md)——要動這份程式碼之前值得先看，
尤其是 frame 長度契約和 event loop 那兩節。

## 怎麼跑

```bash
cp .env.example .env   # 填 TG_API_ID / TG_API_HASH + 認證（見下）
```

第一次要登入 TG（會問手機號 + 驗證碼），登完會產生 `voice_demo.session`：

```bash
uv run main.py
```

然後從另一支手機打語音通話進來，會自動接聽並開始對話。反過來主動撥出：

```bash
uv run main.py call @someone
```

自檢（不需要 TG 帳號、不需要有人接電話）：

```bash
uv run test_wiring.py
```

### 認證：Vertex ADC 優先，API key 是備援

設了 `GOOGLE_CLOUD_PROJECT` 就走 Vertex（機器要先 `gcloud auth application-default login`），
沒設才退回 `GEMINI_API_KEY`（AI Studio）。啟動時會印出實際採用哪一種——**不印出來的話，
「連線卡住」根本分不出是走哪條路失敗的**，這是踩過坑才加的。

**model ID 兩邊不通用**，這是最容易卡住的地方：Vertex 和 AI Studio 各有各的清單，
名字互抄會得到 `Publisher model ... was not found`，而且症狀是**連線逾時**而不是明確錯誤。
Vertex 這邊用 `gcloud` 查權威清單，不要用猜的、也不要照抄舊文章：

```bash
gcloud ai model-garden models list --model-filter=gemini \
  --project=<你的 project> --billing-project=<你的 project> | grep -i live
```

寫 model 名稱時給**裸名**（`gemini-live-2.5-flash-native-audio`）就好，不要給
`publishers/google/models/...` 完整路徑——SDK 會依 Vertex/AI Studio 自動補不同前綴，
先補過的路徑再補一次會壞掉。

## 先測 AI，不碰 TG

`main.py` 疊了兩層風險：TG 登入/撥號（帳號、封號、session）疊在 AI 語音迴圈
（延遲、口氣、會不會鬼打牆）上面。兩層混在一起測，出問題不知道該怪誰。

`local_call.py` 只保留第二層 —— 音訊來源/去處換成本機麥克風/喇叭，中間的
`CallBridge`（Gemini 連線、逐字稿、延遲量測、插話偵測）是 `main.py` 那一份，
**一行都沒改**。`LocalSpeaker` 只是一個一樣有 `send_frame()` 的假通話，跟
`test_wiring.py` 的 `FakeCall` 是同一份合約，只是這次真的把聲音寫進喇叭。

```bash
uv run local_call.py            # 直接對著麥克風說話
uv run local_call.py --greet    # AI 先開口，模擬主動撥出接通的瞬間
```

**務必戴耳機。** 喇叭和麥克風同時開在同一台機器，AI 講話會被自己的麥克風錄進去，
Gemini 會把那個當成「對方在插話」而觸發 barge-in、清掉自己還沒播完的回覆 ——
這是聲學回授（acoustic echo），是這個測試方法本身的物理限制，不是程式的 bug，
換成真的通話（兩支不同裝置）就不會有這個問題。

延遲 log、逐字稿、報告格式全部沿用，不需要另外看。等這條迴圈本身聽起來對了、
延遲數字滿意了，再處理 `main.py` 那邊登入/撥號要擔的風險。

自檢（純邏輯，不開麥克風/喇叭）：

```bash
uv run test_local_call.py
```

### 瀏覽器版本：解決同機回授

`local_call.py` 用 PortAudio，沒有回音消除，才需要戴耳機繞開。`web_call.py` 換成
瀏覽器的 `getUserMedia`（`echoCancellation: true`）——這是 Zoom / Meet / Discord
用來解決「自己的聲音被自己麥克風錄回去」的同一套標準技術，PortAudio 完全沒有。

中間的 `CallBridge` 一樣是 `main.py`那一份，一行沒改；音訊改成走 WebSocket，
瀏覽器負責真的收發聲音，這支伺服器負責轉給 Gemini（API key 留在伺服器端，
不會進到瀏覽器頁面裡）。

```bash
uv run web_call.py
```

開瀏覽器到 http://localhost:8765，按「開始通話」，允許麥克風權限（不用戴耳機）。
延遲 log、逐字稿、`🎤`/`👂`/`🔇` 提示一樣印在**伺服器**的終端機，網頁本身只管收發聲音。

假設 Chrome 桌面版：取樣率靠 `new AudioContext({sampleRate: N})` 顯式指定成
輸入 16k / 輸出 24k 跟 Gemini 對齊，沒有做動態協商或重取樣（已用真的瀏覽器
驗證過這個假設在 Chrome 上成立，兩邊都精確拿到要求的值，沒有靜默 fallback）。
其他瀏覽器/OS 不保證這件事，出問題先看瀏覽器主控台印出的實際取樣率。

**按「開始通話」卡住沒反應**：`CallBridge.start()` 本身沒有 timeout，金鑰錯誤、
模型名稱過期、額度用完，這些狀況都只會讓連線卡住，網頁上看起來跟「什麼都沒發生」
一樣。`web_call.py` 對連 Gemini Live 這一步包了 timeout（預設 15 秒，
`GEMINI_CONNECT_TIMEOUT_S` 可調），逾時或連線失敗都會回一則文字錯誤到網頁上
（例如「連上 Gemini Live 逾時，檢查 GEMINI_API_KEY / GEMINI_MODEL 是否正確」），
不會再無聲卡住。看到這則訊息先檢查 `.env` 的 `GEMINI_API_KEY`/`GEMINI_MODEL`，
再看伺服器終端機的完整例外訊息。

## 架構

### 資料流

```mermaid
flowchart LR
    subgraph phone["對方手機"]
        mic["麥克風"]
        spk["聽筒"]
    end

    subgraph tg["Telegram"]
        mtproto["MTProto<br/>訊令：撥號 / 接聽 / 掛斷"]
        webrtc["WebRTC<br/>音訊通道（E2E 加密）"]
    end

    subgraph demo["voice-demo 行程"]
        pyro["Pyrogram<br/>持有 session"]
        ntg["NTgCalls (C++)<br/>編解碼 / 重取樣 / 抗抖動"]
        handler["on_frames handler<br/>+ RMS 止語偵測（量測用）"]
        writer["_writer<br/>切 10ms frame、monotonic 節拍"]
        queue(["待播佇列"])
    end

    gem["Gemini Live<br/>ASR + 推論 + TTS<br/>單一 websocket"]

    mic -->|"Opus"| webrtc
    webrtc -->|"16k PCM mono"| ntg
    ntg -->|"StreamFrames<br/>Direction.INCOMING"| handler
    handler -->|"send_realtime_input"| gem
    gem -->|"24k PCM mono"| queue
    queue --> writer
    writer -->|"send_frame<br/>Device.MICROPHONE<br/>480 bytes / 10ms"| ntg
    ntg -->|"Opus"| webrtc
    webrtc --> spk

    pyro -.->|"共用同一條連線"| mtproto
    pyro -.->|"PyTgCalls(app)"| ntg
    gem -.->|"interrupted<br/>（對方插話）"| queue

    classDef ours fill:#dbeafe,stroke:#2563eb
    classDef ext fill:#f1f5f9,stroke:#64748b
    class handler,writer,queue,pyro,ntg ours
    class mic,spk,mtproto,webrtc,gem ext
```

實線是聲音，虛線是控制訊號。藍色是我們自己的行程，灰色是外部。

### 一通通話的時序（延遲怎麼累加）

```mermaid
sequenceDiagram
    participant P as 對方
    participant TG as Telegram
    participant D as voice-demo
    participant G as Gemini Live

    P->>TG: 撥出語音通話
    TG->>D: INCOMING_CALL
    D->>G: 開 websocket（一通一個 session）
    D->>TG: play(ExternalMedia.AUDIO) 開上行
    D->>TG: record(RecordStream) 開下行
    Note over P,D: 通話建立

    loop 對方講話中
        P->>TG: 語音
        TG->>D: StreamFrames（16k PCM）
        D->>G: send_realtime_input
        Note right of D: RMS > 門檻 → 更新「止語時間」
    end

    Note over G: VAD 判定講完 → 開始生成
    G-->>D: 第一個音訊 byte
    Note right of D: gemini 段延遲結算
    D->>TG: send_frame（第一個 10ms）
    Note right of D: e2e 延遲結算 → log
    loop 剩餘回覆
        G-->>D: 音訊 chunk
        D->>TG: send_frame × N
    end
    TG->>P: AI 的聲音

    opt 對方中途插話
        G-->>D: interrupted
        Note right of D: 清空待播佇列，立刻噤聲
    end

    P->>TG: 掛斷
    TG->>D: LEFT_CALL
    Note right of D: 報本通 p50 / max / underrun
```

| 環節 | 做法 |
|---|---|
| 通話收發 | PyTgCalls + NTgCalls（WebRTC）。Pyrogram 只出 MTProto 訊令，音訊層它沒有 |
| 接聽 | `play(chat_id, MediaStream(ExternalMedia.AUDIO))` 開上行，`record(chat_id, RecordStream(audio=True))` 開下行 |
| 收音 | `stream_frame(directions=INCOMING)` handler，直接拿 raw PCM |
| 送音 | `send_frame(chat_id, Device.MICROPHONE, pcm)`，切 **10ms** frame 依 monotonic 節拍送。長度不是隨便挑的，見下方 |
| AI | Gemini Live（audio-in / audio-out 單一 websocket），不接 STT/TTS |
| 重取樣 | 沒有。錄音直接設 16k mono、上行直接設 24k mono，讓 ntgcalls 去對規格 |
| 插話 | Gemini 回 `interrupted` 就清掉待播佇列 |

### frame 長度是硬性契約，送錯不會報錯

`send_frame` 的長度**必須剛好等於** ntgcalls 的 `frameSize()`，也就是
`sampleRate × 16/8 / 100 × channels`（24kHz 單聲道 = 480 bytes，對應 10ms、100 fps）。

原因在 ntgcalls 的 C++ 實作：`AudioStreamer::sendData` **完全忽略呼叫端傳進去的長度**，
固定只讀 `frameSize()` 那麼多 bytes，而上游 `StreamManager::sendExternalFrame` 也不做切塊。
所以送 20ms（960 bytes）進去不會有任何錯誤或警告，只是**後面 10ms 被安靜丟棄**——
一半的語音從來沒離開過這台機器，對方聽到的是破音、斷斷續續。

改 `OUT_RATE` 就要一起改 `FRAME_MS`/`FRAME_BYTES`，`test_frame_size_matches_ntgcalls_contract`
會擋下不一致。這種「送錯不報錯」的 API 是這個專案最貴的坑，細節見 postmortem。

## 客製人設與聲音

三個獨立的旋鈕，分開調：

| 旋鈕 | 在哪 | 管什麼 |
|---|---|---|
| `SYSTEM_PROMPT` | `.env` | 人設、口氣、講話風格、遇到殺價/拒絕怎麼回 |
| `VOICE_NAME` | `.env` | 音色（男聲/女聲/年齡感）。留空=模型預設 |
| `VOICE_LANG` | `.env` | 語言與腔調（`cmn-CN` 中文、`yue-HK` 粵語、`en-US` 英文…） |

音色不要用猜的，先聽：

```bash
uv run voice_sample.py       # 預設 8 個（Live guide 點名的那批）
uv run voice_sample.py --all # 全部 30 個（TTS guide 的完整清單，含官方風格描述）
```

有兩份清單是因為 Google 官方文件本身不一致：Live（即時雙向）guide 只點名 8 個聲音，
TTS（非即時生成）guide 列了 30 個帶風格描述的完整清單，兩份文件沒有互相交叉引用
誰是誰的子集。與其猜，兩份都放進來，讓這支腳本對*目前設定的這個 `GEMINI_MODEL`*
實測出真正能用的集合 — 跑出來、印出「ok」的才算數。

每個聲音錄一段 `samples/<voice>.wav`（24k mono），聽一輪：

```bash
for f in samples/*.wav; do echo $f; afplay $f; done
```

換自己的台詞：`uv run voice_sample.py --text "您好，這裡是小林"`，只試特定幾個：
`uv run voice_sample.py Kore Puck`。

Google 官方**不標男女**，30 個聲音都只給風格形容詞（Firm / Bright / Warm / Gravelly…），
沒有 gender 欄位。想要男聲女聲得自己聽 — 一般聽感上 Puck / Fenrir / Orus / Charon
偏男聲，Kore / Leda / Aoede / Zephyr 偏女聲，但這是耳朵判斷不是官方分類，
`--all` 跑完自己聽一輪最準。

口氣是靠 `SYSTEM_PROMPT` 而不是靠音色 — 同一個音色寫「講話慢、有耐心、多用問句」跟
寫「乾脆俐落、直接報價」聽起來會是兩個人。已經有現成人設設定的話，把那段 persona
文字直接貼進 `SYSTEM_PROMPT` 即可，記得補一句「這是通話，不要條列清單」。

## 逐字稿

雙側都有，開箱即用 — Gemini Live 的 `input_audio_transcription` / `output_audio_transcription`
順手就給，不用另外接一套 ASR，也不會多一份延遲（逐字稿跟音訊是分開的訊息流，
不擋播放）。

每通一個檔：`transcripts/<日期時間>-<chat_id>.jsonl`，一行一句：

```json
{"ts": "2026-07-22T14:03:11", "chat_id": 12345678, "speaker": "customer", "text": "你們現在有什麼優惠？"}
{"ts": "2026-07-22T14:03:14", "chat_id": 12345678, "speaker": "ai", "text": "這個月方案打八折。"}
```

同時會 log 到終端機，邊聽邊看得到。

實作上要注意的兩件事，都有測試守著：逐字稿是**分段**送來的，湊到 `finished` 才算一句；
掛斷時殘句要補寫，否則最後一句會消失。

## 「我講話有沒有被聽到」提示

麥克風對著空氣講話，看不到反應會懷疑是不是根本沒收到音。終端機 log 有兩層獨立提示，
分別對應音訊路徑上的兩個位置，出問題時看哪一層有印、哪一層沒印就知道卡在哪：

```
🎤 偵測到聲音（本機端，尚未確認送達 Gemini）
👂 你們現在
👂 你們現在有什麼優惠
🔇 沒聲音了，等 AI 回應中…（這通目前 e2e p50≈810ms）
```

`🎤` 是**本機端**：對音量做 RMS 判斷，靜音轉有聲的那一刻印一次（不是每個 20ms frame
都印，不然洗版）。這一層完全不碰網路，連 Gemini session 都還在連線握手也會印 ——
純粹回答「麥克風本身有沒有收到聲音」。什麼都沒印，代表問題在麥克風/系統音量設定，
不用往下查程式碼。

`👂` 是**Gemini 端**：Live API 的 `interim_input_transcription`，講話講到一半就有、
不用等你講完整句（跟正式逐字稿那個要等 `finished` 的欄位是分開的）。這行印出來
代表音訊真的送達 Gemini 而且正在被辨識；內容就是它目前聽懂的文字，讀起來對不對
本身就是最直接的「輸入有沒有被正確理解」的答案。只有 `🎤` 印、`👂` 沒印，代表音訊
沒送達或網路斷了；兩個都印但辨識結果亂七八糟，是收音品質或口音的問題，不是管線斷了。

`🔇` 是「你剛剛講完了，現在輪到 AI 在處理」的邊界標記，專門對付「等待中不知道有沒有
被收進去」那種焦慮。判定「講完了」有做 debounce（`STOP_TALKING_DEBOUNCE_S`，預設
400ms）：句子中間正常換氣的短暫停頓不算，不然會在你話還沒說完時就印出「等 AI 回應」，
比不印還誤導。後面那段 `p50≈810ms` 是用**這通**已經量到的歷史數字幫你校準：知道
「這次等待落在平常範圍內」，比乾等一個沒有基準的數字安心。

這兩行 `🎤`/`👂` 只印在終端機，不寫進逐字稿檔——正式記錄仍然只採用 `finished` 之後
的版本，因為 Gemini 官方沒說 `interim_input_transcription` 是最終修正過的文字，
不能拿來當數據用。

## 量延遲

兩段分開量，因為兩段的解法完全不同。

**AI 那段**（不用 TG、不用有人接電話，填好 `GEMINI_API_KEY` 就能跑）：

```bash
uv run latency_probe.py
```

會跑 5 回合，報「首個音訊 byte」的 p50/max — 這個數字決定通話聽起來卡不卡。
有 16k mono wav 的話 `uv run latency_probe.py voice.wav`，會多量到語音辨識那段。

**端到端**：`main.py` 每個回合自動 log，通話結束報 p50/max：

```
延遲 e2e=842ms（止語→第一個回應 frame）｜gemini=780ms｜本地佇列=62ms｜underrun=0
本通統計 6 回合｜e2e p50=810ms max=1120ms｜gemini p50=750ms max=1040ms｜underrun=0
```

- `e2e` — 對方停止說話 → 第一個回應 frame 真的送進通話。這是使用者實際感受到的沉默長度。
- `gemini` — 其中屬於模型的部分（ASR + 推論 + TTS 首字）。通常佔九成以上。
- `本地佇列` — 我們自己的緩衝與 20ms 節拍開銷。這段大到有感就是我們寫壞了。
- `underrun` — 回合播到一半佇列見底的次數。不是 0 表示對方會聽到斷句。

「止語」是用 RMS 門檻（`SPEECH_RMS`，預設 500）土砲判的，**只**用來當量測基準點，
不拿來擋任何東西 — 真正的 VAD 在 Gemini 端。沒有它的話通話持續送靜音 frame，
「對方最後說話的時間」會永遠等於現在，延遲就假性歸零了。

判讀基準：**1 秒以內**堪用，**1.5 秒以上**對方會開始搶話。
數字爛的時候先看是 `gemini` 還是 `本地佇列` 大 — 前者只能換模型/換區域，後者是我們的 bug。

## 刻意沒做

- 沒有多通話併發測試 — demo 一次一通就夠。
- 沒有錄音存檔（逐字稿有，見下方章節；音檔本身沒存）。
- 沒有重連/斷線續播 — 掉線就重打。
- 沒有 function calling（查 KB、查優惠）— 先確認語音迴圈本身通不通。

## 已知風險（要移植到正式服務前必須先解）

1. **延遲**：Gemini Live 端到端要在 1 秒內才算能聽；實際數字要現場量。
2. **副本綁定**：通話是長連線，必須釘在持有 TG session 的那個副本上。多副本部署時，
   一般的「訊息可以任一副本處理」策略對通話不成立，要另外設計。
3. **封號**：主動撥打陌生號碼比發訊息更容易被檢舉。
4. **原生依賴**：NTgCalls 是原生 binary，wheel 只到 CPython 3.13，本專案固定 3.12。
5. **session 會被 Gemini 主動收線**：close code 1000（正常關閉，例如 session 到期）之後，
   這通後續的語音就不會再有回應。目前**沒有做自動重連**，掛掉就重打。

## 授權與相依

MIT。相依：[pytgcalls / NTgCalls](https://github.com/pytgcalls/ntgcalls)（WebRTC 通話層）、
[Pyrogram (pyrofork)](https://github.com/Mayuri-Chan/pyrofork)（MTProto）、
[google-genai](https://github.com/googleapis/python-genai)（Gemini Live）。

TG 帳號請自負風險：這是 user account 自動化（userbot），
[官方明說](https://core.telegram.org/api/obtaining_api_id)所有透過非官方 client 登入的帳號
都會被列入觀察。不要拿主要帳號測。
