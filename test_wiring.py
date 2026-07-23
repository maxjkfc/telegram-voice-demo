"""最小自檢：型別/API 名稱接得起來，且 writer 會把音訊切成 20ms frame 送出。

真的通話要人接電話，這裡只驗證不需要人的部分。
    uv run test_wiring.py
"""
import asyncio
import os

os.environ.setdefault('TG_API_ID', '1')
os.environ.setdefault('TG_API_HASH', 'x')
os.environ.setdefault('GEMINI_API_KEY', 'x')

import main  # noqa: E402


class FakeCall:
    def __init__(self):
        self.frames = []

    async def send_frame(self, chat_id, device, data):
        self.frames.append((chat_id, device, data))


class FakeSession:
    """只給 feed() 測試用；不需要真的回應什麼。"""

    def __init__(self):
        self.sent = []

    async def send_realtime_input(self, **kwargs):
        self.sent.append(kwargs)


class _FailingConnectSession:
    async def __aenter__(self):
        raise RuntimeError('boom: model not found')

    async def __aexit__(self, *exc):
        return False


class FakeGeminiConnectFails:
    """假的 gemini client：aio.live.connect() 一進 async with 就拋例外，
    模擬 Vertex 用錯 model 名稱時 Google 很快回 CLOSE 1008 的情況。
    """
    class aio:
        class live:
            @staticmethod
            def connect(model, config):
                return _FailingConnectSession()


class _capture_log:
    """暫時接管 main.log.info，收集訊息文字，離開時還原。"""

    def __enter__(self):
        self.messages = []
        self._orig = main.log.info
        main.log.info = lambda msg, *a: self.messages.append(msg % a if a else msg)
        return self.messages

    def __exit__(self, *exc):
        main.log.info = self._orig


def test_stream_shapes():
    """play/record 用的 stream 物件建得起來 = pytgcalls 型別簽名沒接錯。"""
    from pytgcalls.types import ExternalMedia, MediaStream, RecordStream
    from pytgcalls.types.raw import AudioParameters

    out = MediaStream(ExternalMedia.AUDIO, audio_parameters=AudioParameters(main.OUT_RATE, 1))
    rec = RecordStream(audio=True, audio_parameters=AudioParameters(main.IN_RATE, 1))
    assert out.microphone is not None, '上行音訊沒接上'
    assert rec.microphone is not None, '下行錄音沒接上'
    assert main.FRAME_BYTES == 960, f'24kHz mono 20ms 應為 960 bytes，得到 {main.FRAME_BYTES}'


async def _writer_run():
    fake = FakeCall()
    bridge = main.CallBridge(fake, gemini=None, chat_id=42)
    task = asyncio.create_task(bridge._writer())
    await bridge._out.put(b'\x00\x01' * (main.OUT_RATE // 10))  # 100ms 音訊
    await asyncio.sleep(0.35)
    task.cancel()
    return fake, bridge


def test_writer_frames():
    """100ms 音訊要切成 5 個 20ms frame，長度剛好，且尾巴不留殘料。"""
    fake, bridge = asyncio.run(_writer_run())
    assert len(fake.frames) == 5, f'應送出 5 個 frame，實際 {len(fake.frames)}'
    assert all(len(f[2]) == main.FRAME_BYTES for f in fake.frames), 'frame 大小不對'
    assert len(bridge._buf) == 0, '緩衝區應清空'


def test_barge_in_drops_pending():
    """插話時待播音訊必須丟掉，否則舊回覆會蓋在新回覆前面。"""
    bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)
    bridge._buf += b'\x00' * 100
    bridge._out.put_nowait(b'\x00' * 100)
    bridge._drain()
    assert len(bridge._buf) == 0 and bridge._out.empty(), 'barge-in 沒清乾淨'


def test_rms_separates_speech_from_silence():
    """止語偵測是延遲數字的基準點；分不出靜音的話 e2e 會假性歸零。"""
    silence = b'\x00\x00' * 800
    speech = b'\x00\x20' * 800  # 8192 amplitude
    assert main._rms(silence) < main.SPEECH_RMS < main._rms(speech)


def test_latency_only_counted_after_real_speech():
    """AI 主動開場（沒人講過話）不該記進延遲統計，否則數字被灌水。"""
    import time

    bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)
    bridge._t_llm_first = time.monotonic()
    bridge._record_latency()
    assert bridge.samples == [], '沒有止語基準也記了一筆'

    bridge._t_speech_end = time.monotonic() - 0.8
    bridge._t_llm_first = time.monotonic() - 0.1
    bridge._record_latency()
    assert len(bridge.samples) == 1
    e2e, gemini = bridge.samples[0]
    assert 0.75 < e2e < 0.95 and 0.65 < gemini < 0.75, f'算錯：{e2e=} {gemini=}'
    assert bridge._t_llm_first == 0.0, '沒歸零的話同一回合會重複記'


def test_transcript_joins_chunks_and_labels_both_sides(tmp='transcripts/_test'):
    """逐字稿是分段來的：湊到 finished 才算一句，兩側要分得開，殘句不能丟。"""
    import json
    import shutil
    from pathlib import Path

    class Tr:
        def __init__(self, text, finished=False):
            self.text, self.finished = text, finished

    shutil.rmtree(tmp, ignore_errors=True)
    main.TRANSCRIPT_DIR = Path(tmp)
    bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)
    bridge.transcript_path = Path(tmp) / 'x.jsonl'

    bridge._on_transcript('customer', Tr('你們現在'))
    bridge._on_transcript('customer', Tr('有什麼優惠？', finished=True))
    bridge._on_transcript('ai', Tr('這個月方案打八折。', finished=True))
    bridge._on_transcript('customer', Tr('那我再想想'))  # 沒 finished，掛斷時要補寫
    bridge._flush_transcript()

    rows = [json.loads(x) for x in bridge.transcript_path.read_text('utf-8').splitlines()]
    assert [r['speaker'] for r in rows] == ['customer', 'ai', 'customer'], rows
    assert rows[0]['text'] == '你們現在有什麼優惠？', f'分段沒接起來：{rows[0]["text"]}'
    assert rows[2]['text'] == '那我再想想', '殘句被吃掉了'
    shutil.rmtree(tmp, ignore_errors=True)


def test_mic_indicator_fires_once_on_speech_start():
    """『聽到你講話了』的提示在靜音→有聲的邊緣印一次，不是每個 20ms frame 都印
    （不然洗版反而看不出是不是真的有訊號），且不必等 Gemini session 就緒。
    """
    speech = b'\x00\x20' * 800

    async def run():
        bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)
        bridge._session = FakeSession()
        with _capture_log() as logged:
            for _ in range(3):  # 連續講話，不該連印三次
                await bridge.feed(speech)
        return logged

    logged = asyncio.run(run())
    mic_logs = [m for m in logged if '🎤' in m]
    assert len(mic_logs) == 1, f'連續講話只該印一次：{logged}'


def test_stop_indicator_debounces_brief_pause_but_not_real_stop():
    """句子中間換氣的短暫停頓不該被當成『講完了』——那樣會在使用者還在講的時候
    印出『等 AI 回應中』，比不印還誤導。真的停夠久才印🔇，且下次開口要能重印🎤。
    """
    silence = b'\x00\x00' * 800
    speech = b'\x00\x20' * 800

    async def run():
        bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)
        bridge._session = FakeSession()

        with _capture_log() as brief:
            await bridge.feed(speech)     # 開始講話 → 🎤
            await bridge.feed(silence)    # 換氣，時間上遠低於 debounce 門檻
            await bridge.feed(speech)     # 馬上接著講 → 不該再印 🎤，也不該印 🔇

        with _capture_log() as real_stop:
            bridge._t_speech_end -= main.STOP_TALKING_DEBOUNCE_S + 0.05  # 模擬真的停久了
            await bridge.feed(silence)    # 這次要判定「真的講完了」→ 🔇
            await bridge.feed(speech)     # 再開口 → 重新印 🎤

        return brief, real_stop

    brief, real_stop = asyncio.run(run())
    assert sum('🎤' in m for m in brief) == 1, f'短暫停頓不該重新觸發 🎤：{brief}'
    assert not any('🔇' in m for m in brief), f'短暫停頓不該印 🔇：{brief}'
    assert sum('🔇' in m for m in real_stop) == 1, f'真的停了要印一次 🔇：{real_stop}'
    assert sum('🎤' in m for m in real_stop) == 1, f'再開口要重新印 🎤：{real_stop}'


def test_expected_wait_hint_uses_historical_p50_and_stays_honest_when_empty():
    """沒有歷史數字就不要瞎掰；有的話用中位數幫使用者校準這次等待正不正常。"""
    bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)
    assert bridge._expected_wait_hint() == ''
    bridge.samples = [(0.8, 0.7), (1.0, 0.9)]
    hint = bridge._expected_wait_hint()
    assert '900ms' in hint, f'p50 應為 900ms：{hint}'


def test_greet_uses_realtime_input_not_client_content():
    """greet() 曾經用 send_client_content()——實測發現開場講完之後，麥克風的
    realtime audio 完全沒有任何回應（連 interim transcription 都沒有）。改用
    send_realtime_input(text=...) 才跟麥克風音訊走同一種語意，不會卡住 session。
    這條測試釘住這個選擇，避免以後又改回去。
    """
    bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)
    bridge._session = FakeSession()
    assert not hasattr(bridge._session, 'send_client_content'), (
        'FakeSession 故意不實作 send_client_content：如果 greet() 又呼叫它，這裡會用'
        ' AttributeError 炸掉，比呼叫到真的存在但語意錯誤的方法更早抓到問題'
    )
    asyncio.run(bridge.greet('你好'))
    assert bridge._session.sent == [{'text': '你好'}], bridge._session.sent


def test_build_gemini_client_prefers_vertex_adc_over_api_key():
    """兩者都設的時候要選 Vertex ADC，不是撿到 API key 就走——這正是上次搞混
    「明明沒設 API key，連線卻走了 API key」的那個順序問題，釘住避免又改回去。
    """
    orig_project = os.environ.get('GOOGLE_CLOUD_PROJECT')
    os.environ['GOOGLE_CLOUD_PROJECT'] = 'test-project'  # GEMINI_API_KEY 已在檔案開頭設好
    try:
        with _capture_log() as logged:
            main.build_gemini_client()
    finally:
        if orig_project is None:
            del os.environ['GOOGLE_CLOUD_PROJECT']
        else:
            os.environ['GOOGLE_CLOUD_PROJECT'] = orig_project

    assert any('Vertex ADC' in m for m in logged), f'兩者都有時應該選 Vertex：{logged}'
    assert not any('AI Studio' in m for m in logged), f'不該選到 API key：{logged}'


def test_feed_survives_gemini_closing_session_first():
    """實測抓到的真 bug：Gemini 自己把 session 關了（一輪對話結束、閒置逾時）之後，
    麥克風還在送下一塊音訊過來，之前這會讓整個 aiohttp WebSocket handler 直接爆
    未接住的例外當掉。feed() 要吞掉這個競態，不能讓呼叫端看到例外。
    """
    from websockets.exceptions import ConnectionClosedOK

    class ClosedSession:
        async def send_realtime_input(self, **kwargs):
            raise ConnectionClosedOK(None, None)

    bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)
    bridge._session = ClosedSession()
    asyncio.run(bridge.feed(b'\x00\x20' * 800))  # 不該拋例外
    assert bridge._session is None, 'session 已關閉，該清掉避免下一塊音訊重複踩雷'


def test_start_surfaces_connect_failure_quickly_instead_of_hanging():
    """實測抓到的真 bug：Vertex 用錯 model 名稱時 Google 1.7 秒就回了清楚的
    CLOSE 1008 錯誤，但 start() 原本只會傻等 _ready，把這個快速錯誤硬拖到呼叫端
    自己包的 timeout（例如 web_call.py 的 15 秒）才顯現。這裡用 1 秒的外層
    wait_for 當安全網：如果 start() 沒把 _pump 的例外重新拋出、只顧著等 _ready，
    這條測試會因為 wait_for 逾時而失敗，訊息會是 TimeoutError 不是 RuntimeError。
    """
    bridge = main.CallBridge(FakeCall(), gemini=FakeGeminiConnectFails(), chat_id=42)

    async def run():
        await asyncio.wait_for(bridge.start(), timeout=1)

    try:
        asyncio.run(run())
        raised = None
    except Exception as e:  # noqa: BLE001 — 就是要看拋出來的是哪一種例外
        raised = e

    assert isinstance(raised, RuntimeError), (
        f'應該立刻拋出 _pump 的原始例外，實際是 {type(raised).__name__}: {raised}'
    )
    assert str(raised) == 'boom: model not found'


def test_interim_indicator_dedupes_and_resets_on_turn_boundary():
    """『Gemini 聽到什麼』：內容沒變不重印（避免洗版），但新一輪要能重新印——
    即使新一輪的內容剛好跟上一輪相同，也不該被舊的去重狀態卡住。
    """
    class Tr:
        def __init__(self, text):
            self.text = text

    bridge = main.CallBridge(FakeCall(), gemini=None, chat_id=42)

    with _capture_log() as logged:
        bridge._on_interim(Tr('你好'))
        bridge._on_interim(Tr('你好'))    # 內容沒變，不該重印
        bridge._on_interim(Tr('你好嗎'))  # 變了，要印
    assert len(logged) == 2, f'去重沒生效：{logged}'
    assert bridge._last_interim == '你好嗎'

    bridge._last_interim = ''  # main.py 在 turn_complete 時會做這件事
    with _capture_log() as logged:
        bridge._on_interim(Tr('你好嗎'))  # 跟上一輪巧合相同，但重置過了要能再印
    assert len(logged) == 1, '重置後應該能再印一次，不能被上一輪的內容卡住'


if __name__ == '__main__':
    test_transcript_joins_chunks_and_labels_both_sides()
    test_stream_shapes()
    test_writer_frames()
    test_barge_in_drops_pending()
    test_rms_separates_speech_from_silence()
    test_latency_only_counted_after_real_speech()
    test_mic_indicator_fires_once_on_speech_start()
    test_stop_indicator_debounces_brief_pause_but_not_real_stop()
    test_expected_wait_hint_uses_historical_p50_and_stays_honest_when_empty()
    test_greet_uses_realtime_input_not_client_content()
    test_build_gemini_client_prefers_vertex_adc_over_api_key()
    test_feed_survives_gemini_closing_session_first()
    test_start_surfaces_connect_failure_quickly_instead_of_hanging()
    test_interim_indicator_dedupes_and_resets_on_turn_boundary()
    print('OK')
