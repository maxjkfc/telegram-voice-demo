"""TG 一對一語音通話 × Gemini Live 即時語音對話 demo。

流程：TG 通話音訊 (16k PCM) → Gemini Live → 回覆音訊 (24k PCM) → 打回通話。
中間不做 STT/TTS，Gemini Live 本身就是 audio-in/audio-out。

用法：
    uv run main.py                # 待機，有人打進來就自動接
    uv run main.py call @someone  # 主動撥出，AI 先開口
"""
import asyncio
import json
import logging
import os
import statistics
import sys
import time
from array import array
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from google import genai
from google.genai import types as gt
from pyrogram import Client
from pytgcalls import PyTgCalls
from pytgcalls import filters as fl
from pytgcalls.types import CallConfig
from pytgcalls.types import ChatUpdate
from pytgcalls.types import Device
from pytgcalls.types import Direction
from pytgcalls.types import ExternalMedia
from pytgcalls.types import MediaStream
from pytgcalls.types import RecordStream
from pytgcalls.types import StreamFrames
from pytgcalls.types.raw import AudioParameters
from websockets.exceptions import ConnectionClosed

load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('voice-demo')

IN_RATE = 16_000    # Gemini Live 吃的取樣率；直接叫 ntgcalls 錄成這個規格，省掉重取樣
OUT_RATE = 24_000   # Gemini Live 吐出來的取樣率；通話上行也設成一樣，同上
FRAME_MS = 20
FRAME_BYTES = OUT_RATE * FRAME_MS // 1000 * 2  # 16-bit mono

# 只給「量延遲」用的土砲止語偵測：真正的 VAD 在 Gemini 那邊，我們不拿這個門檻擋任何東西。
# 沒有它的話，通話持續送靜音 frame，「對方最後說話的時間」會永遠等於現在，延遲會假性歸零。
SPEECH_RMS = int(os.getenv('SPEECH_RMS', '500'))  # 16-bit PCM，靜音約 < 500
# 「停止說話」提示的 debounce：講話中間正常換氣的停頓通常 <400ms，久一點才算真的講完
STOP_TALKING_DEBOUNCE_S = float(os.getenv('STOP_TALKING_DEBOUNCE_S', '0.4'))

MODEL = os.getenv('GEMINI_MODEL', 'gemini-live-2.5-flash-native-audio')
SYSTEM_PROMPT = os.getenv(
    'SYSTEM_PROMPT',
    '你是一個親切的業務助理，正在跟客戶講電話。用口語的繁體中文，簡短回應，一次不要超過三句話。',
)
VOICE_NAME = os.getenv('VOICE_NAME', '')  # 空字串 = 用模型預設；哪些名字能用跑 voice_sample.py

LIVE_CONFIG = {
    'response_modalities': ['AUDIO'],
    'system_instruction': SYSTEM_PROMPT,
    'speech_config': gt.SpeechConfig(
        language_code=os.getenv('VOICE_LANG', 'cmn-CN'),
        voice_config=gt.VoiceConfig(
            prebuilt_voice_config=gt.PrebuiltVoiceConfig(voice_name=VOICE_NAME),
        ) if VOICE_NAME else None,
    ),
    # 雙側逐字稿：對方講的（input）與 AI 講的（output）都要，Gemini 順手就給，不用另外接 ASR
    'input_audio_transcription': gt.AudioTranscriptionConfig(),
    'output_audio_transcription': gt.AudioTranscriptionConfig(),
}
TRANSCRIPT_DIR = Path(os.getenv('TRANSCRIPT_DIR', 'transcripts'))


class CallBridge:
    """一通通話 ↔ 一個 Gemini Live session。"""

    def __init__(self, call_py: PyTgCalls, gemini: genai.Client, chat_id: int):
        self.call_py = call_py
        self.gemini = gemini
        self.chat_id = chat_id
        self._out: asyncio.Queue[bytes] = asyncio.Queue()
        self._buf = bytearray()
        self._session = None
        self._ready = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        # 延遲量測狀態
        self._t_speech_end = 0.0   # 對方最後一個「有聲」frame 的時間
        self._t_llm_first = 0.0    # 這回合收到的第一個音訊 byte
        self._turn_live = False    # 這回合是否已經記過（避免整段回覆每個 chunk 都記）
        self._underruns = 0        # 回合中佇列見底次數 = 播出去會斷斷續續
        self.samples: list[tuple[float, float]] = []  # (e2e, gemini) 每回合一筆
        # 逐字稿：Gemini 是一小段一小段回，湊到 finished 才算一句
        self._say: dict[str, str] = {'customer': '', 'ai': ''}
        # 「有沒有輸入進去」的即時提示：本機偵測到聲音、Gemini 即時聽到的內容，兩層各自獨立
        self._mic_active = False
        self._last_interim = ''
        self.transcript_path = TRANSCRIPT_DIR / (
            f'{datetime.now():%Y%m%d-%H%M%S}-{chat_id}.jsonl'
        )

    async def start(self):
        """等連上 Gemini，或連線在中途就失敗——實測過 Vertex 用錯 model 名稱時，
        Google 1.7 秒就回了清楚的錯誤，但只傻等 _ready 的話會被硬拖到呼叫端自己
        包的 timeout（例如 web_call.py 的 15 秒）才發現，白白多等十幾秒看不出原因。
        """
        pump_task = asyncio.create_task(self._pump())
        self._tasks = [pump_task, asyncio.create_task(self._writer())]
        ready_task = asyncio.create_task(self._ready.wait())
        try:
            done, _ = await asyncio.wait(
                {ready_task, pump_task}, return_when=asyncio.FIRST_COMPLETED,
            )
            if pump_task in done and not self._ready.is_set():
                pump_task.result()  # _pump 提前結束：多半是例外，這裡讓它重新拋出
        finally:
            if not ready_task.done():
                ready_task.cancel()

    async def greet(self, text: str = '（通話已接通）請先跟對方打招呼。'):
        """讓 AI 先開口。

        故意用 send_realtime_input(text=...) 而不是 send_client_content()：後者官方文件
        對 gemini-live-2.5-flash-native-audio 這代模型明講是拿來 seed 對話開場的歷史脈絡，
        不是拿來觸發「現在講一句話」；混用曾經觀察到「AI 開場講完之後，後續麥克風的
        realtime audio 完全沒有任何回應」——連 interim transcription 都沒有，不是慢，
        是整條沒動。send_realtime_input 跟麥克風音訊走同一種「即時輸入」語意，不會
        讓 session 的 turn 狀態卡住。
        """
        await self._session.send_realtime_input(text=text)

    async def feed(self, pcm: bytes):
        """通話收到的音訊丟給 Gemini。VAD 由 Gemini 端做，我們不判斷靜音、不擋任何東西。

        RMS 檢查刻意放在 session-ready 檢查之前：純本機事實，跟 Gemini 連上了沒無關，
        這樣連線握手期間開口講話也看得到「有偵測到聲音」，不用等 session 才有回饋。

        「停止說話」那個提示有做 debounce（STOP_TALKING_DEBOUNCE_S）：句子中間正常
        換氣的短暫停頓不該被當成「講完了」，不然會在使用者根本還在講的時候印出
        「等 AI 回應中」，比不印還誤導。這個 debounce 只影響 log 要不要印，
        不影響 _t_speech_end（延遲計算的基準點）——那個仍然是最後一個有聲 frame。
        """
        if _rms(pcm) > SPEECH_RMS:
            self._t_speech_end = time.monotonic()
            if not self._mic_active:
                self._mic_active = True
                log.info('🎤 偵測到聲音（本機端，尚未確認送達 Gemini）')
        elif self._mic_active and time.monotonic() - self._t_speech_end > STOP_TALKING_DEBOUNCE_S:
            self._mic_active = False
            log.info('🔇 沒聲音了，等 AI 回應中…%s', self._expected_wait_hint())
        if self._session is None:
            return
        try:
            await self._session.send_realtime_input(
                audio=gt.Blob(data=pcm, mime_type=f'audio/pcm;rate={IN_RATE}'),
            )
        except ConnectionClosed:
            # Gemini 那端自己把 session 關了（例如一輪對話結束、閒置逾時），麥克風還在送
            # 下一塊音訊過來——這是正常會發生的競態，不是我們自己的錯，不該讓整個
            # WebSocket handler 因為一個未接住的例外而當掉（之前實測真的會讓 aiohttp
            # 的 request handler 直接爆例外）。
            self._session = None

    def _expected_wait_hint(self) -> str:
        """用這通已經量到的歷史數字幫使用者校準「這個等待正不正常」，而不是讓他純猜。"""
        if not self.samples:
            return ''
        p50 = statistics.median(s[0] for s in self.samples) * 1000
        return f'（這通目前 e2e p50≈{p50:.0f}ms）'

    async def _pump(self):
        """Gemini → 佇列。"""
        async with self.gemini.aio.live.connect(model=MODEL, config=LIVE_CONFIG) as session:
            self._session = session
            self._ready.set()
            log.info('Gemini Live 已連線 chat_id=%s', self.chat_id)
            async for msg in session.receive():
                sc = msg.server_content
                if sc and sc.interrupted:
                    self._drain()  # 對方插話：丟掉還沒播出去的舊回覆
                    self._turn_live = False
                    log.info('barge-in，清空待播音訊')
                if sc:
                    self._on_transcript('customer', sc.input_transcription)
                    self._on_transcript('ai', sc.output_transcription)
                    self._on_interim(sc.interim_input_transcription)
                if data := msg.data:
                    if not self._turn_live:
                        self._turn_live = True
                        self._t_llm_first = time.monotonic()
                    await self._out.put(data)
                if sc and (sc.turn_complete or sc.generation_complete):
                    self._turn_live = False
                    self._last_interim = ''  # 下一輪重新開始，不跟上一輪的內容比對去重
                    self._flush_transcript()

    def _on_transcript(self, speaker: str, tr):
        """逐字稿分段累積；Gemini 標 finished 才落一句。"""
        if tr is None or not tr.text:
            return
        self._say[speaker] += tr.text
        if tr.finished:
            self._write_line(speaker)

    def _on_interim(self, tr):
        """即時顯示「Gemini 現在聽到什麼」——證明音訊真的送達且正在被辨識，只印不落檔。

        這是跟 input_transcription 分開的欄位，官方沒說是累加 delta 還是每次给目前
        最佳猜測（會被之後的音訊修正），所以原樣印，不嘗試累加；只用內容變了沒去重，
        避免同一句沒進展時洗版。正式逐字稿以 _on_transcript 的 finished 版本為準。
        """
        if tr is None or not tr.text or tr.text == self._last_interim:
            return
        self._last_interim = tr.text
        log.info('👂 %s', tr.text)

    def _flush_transcript(self):
        """回合結束（或掛斷）時把還沒收尾的殘句寫掉，避免最後一句消失。"""
        for speaker in self._say:
            self._write_line(speaker)

    def _write_line(self, speaker: str):
        text = self._say[speaker].strip()
        self._say[speaker] = ''
        if not text:
            return
        row = {
            'ts': datetime.now().isoformat(timespec='seconds'),
            'chat_id': self.chat_id,
            'speaker': speaker,
            'text': text,
        }
        # ponytail: 同步寫檔。一通通話一秒鐘寫不到幾行，不值得為它拉 aiofiles。
        self.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        with self.transcript_path.open('a', encoding='utf-8') as f:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
        log.info('[%s] %s', '客戶' if speaker == 'customer' else 'AI', text)

    def _drain(self):
        self._buf.clear()
        while not self._out.empty():
            self._out.get_nowait()

    async def _writer(self):
        """佇列 → 通話，切成 20ms frame 依實時節奏送出。

        ponytail: 用 sleep 做土法節拍，沒有補償 drift。真的聽出飄移再換 monotonic 排程。
        """
        while True:
            try:
                self._buf += await asyncio.wait_for(self._out.get(), timeout=FRAME_MS / 1000)
            except (asyncio.TimeoutError, TimeoutError):
                pass
            while len(self._buf) >= FRAME_BYTES:
                frame = bytes(self._buf[:FRAME_BYTES])
                del self._buf[:FRAME_BYTES]
                await self.call_py.send_frame(self.chat_id, Device.MICROPHONE, frame)
                if self._t_llm_first:
                    self._record_latency()
                await asyncio.sleep(FRAME_MS / 1000)
            if self._turn_live and len(self._buf) < FRAME_BYTES:
                self._underruns += 1  # Gemini 供音跟不上播放 → 對方會聽到斷句

    def _record_latency(self):
        """這回合第一個 frame 真的送進通話了，結算一次端到端延遲。"""
        now = time.monotonic()
        gemini = self._t_llm_first - self._t_speech_end
        e2e = now - self._t_speech_end
        self._t_llm_first = 0.0
        if not self._t_speech_end or gemini < 0:
            return  # 沒偵測到對方講話（例如 AI 主動開場），這回合不計
        self.samples.append((e2e, gemini))
        log.info(
            '延遲 e2e=%.0fms（止語→第一個回應 frame）｜gemini=%.0fms｜本地佇列=%.0fms｜underrun=%d',
            e2e * 1000, gemini * 1000, (e2e - gemini) * 1000, self._underruns,
        )

    def report(self):
        if not self.samples:
            log.info('這通沒有可統計的回合')
            return
        e2e = [s[0] * 1000 for s in self.samples]
        gem = [s[1] * 1000 for s in self.samples]
        log.info(
            '本通統計 %d 回合｜e2e p50=%.0fms max=%.0fms｜gemini p50=%.0fms max=%.0fms｜underrun=%d',
            len(e2e), statistics.median(e2e), max(e2e),
            statistics.median(gem), max(gem), self._underruns,
        )

    async def close(self):
        self._flush_transcript()
        if self.transcript_path.exists():
            log.info('逐字稿：%s', self.transcript_path)
        self.report()
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()


def build_gemini_client() -> genai.Client:
    """優先走 Vertex（吃 GOOGLE_CLOUD_PROJECT + ADC）；沒設才退回 GEMINI_API_KEY（AI Studio）。

    ai-agent 那邊以 ADC 為主，這裡跟著一致，避免不小心撿到環境裡殘留的 API key
    而走錯認證路徑（曾經因此誤判過一次）。挑了哪一種印出來，不然「連線卡住/失敗」
    時完全看不出是照 ADC 還是 API key 在跑，會查錯方向。
    """
    if project := os.getenv('GOOGLE_CLOUD_PROJECT'):
        location = os.getenv('GOOGLE_CLOUD_LOCATION', '(未設定，用 SDK 預設)')
        log.info('Gemini 認證：Vertex ADC，project=%s location=%s', project, location)
        return genai.Client(vertexai=True)
    if key := os.getenv('GEMINI_API_KEY'):
        log.info('Gemini 認證：AI Studio API key')
        return genai.Client(api_key=key)
    raise SystemExit('缺 GOOGLE_CLOUD_PROJECT（Vertex ADC）或 GEMINI_API_KEY（AI Studio），見 README')


def _rms(pcm: bytes) -> float:
    """16-bit mono PCM 的音量。ponytail: 沒有做 DC offset 補償，量測用途夠了。"""
    samples = array('h')
    samples.frombytes(pcm[:len(pcm) // 2 * 2])
    if not samples:
        return 0.0
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


bridges: dict[int, CallBridge] = {}
app = Client(
    os.getenv('TG_SESSION_NAME', 'voice_demo'),
    api_id=int(os.getenv('TG_API_ID', '0')),
    api_hash=os.getenv('TG_API_HASH', ''),
)
call_py = PyTgCalls(app)
gemini = build_gemini_client()


async def open_call(chat_id: int) -> CallBridge:
    """接聽或撥出：上行走 external audio，下行錄成 external frame 給我們接。"""
    bridge = CallBridge(call_py, gemini, chat_id)
    await bridge.start()
    bridges[chat_id] = bridge
    await call_py.play(
        chat_id,
        MediaStream(ExternalMedia.AUDIO, audio_parameters=AudioParameters(OUT_RATE, 1)),
        config=CallConfig(timeout=60),
    )
    await call_py.record(
        chat_id,
        RecordStream(audio=True, audio_parameters=AudioParameters(IN_RATE, 1)),
    )
    log.info('通話已建立 chat_id=%s', chat_id)
    return bridge


@call_py.on_update(fl.chat_update(ChatUpdate.Status.INCOMING_CALL))
async def on_incoming(_, update: ChatUpdate):
    log.info('來電 chat_id=%s，接聽中', update.chat_id)
    await open_call(update.chat_id)


@call_py.on_update(fl.chat_update(ChatUpdate.Status.LEFT_CALL))
async def on_left(_, update: ChatUpdate):
    log.info('通話結束 chat_id=%s', update.chat_id)
    if bridge := bridges.pop(update.chat_id, None):
        await bridge.close()


@call_py.on_update(fl.stream_frame(directions=Direction.INCOMING))
async def on_frames(_, update: StreamFrames):
    if bridge := bridges.get(update.chat_id):
        for frame in update.frames:
            await bridge.feed(frame.frame)


async def main():
    await call_py.start()
    if len(sys.argv) > 2 and sys.argv[1] == 'call':
        user = await app.get_users(sys.argv[2])
        log.info('撥出給 %s (%s)', sys.argv[2], user.id)
        bridge = await open_call(user.id)
        await bridge.greet()
    else:
        log.info('待機中，等來電…（Ctrl-C 結束）')
    await asyncio.Event().wait()


if __name__ == '__main__':
    asyncio.run(main())
