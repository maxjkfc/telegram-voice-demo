"""最小自檢：型別/API 名稱接得起來，且 writer 會把音訊切成 20ms frame 送出。

真的通話要人接電話，這裡只驗證不需要人的部分。
    uv run test_wiring.py
"""
import asyncio
import os
import time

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
    # frame 長度的正確性交給 test_frame_size_matches_ntgcalls_contract（那條有對過 C++ 原始碼）。
    # 這裡原本寫死 960（20ms）——那是錯的假設，而且看起來像通過了，反而幫倒忙。


async def _writer_run():
    fake = FakeCall()
    bridge = main.CallBridge(fake, gemini=None, chat_id=42)
    task = asyncio.create_task(bridge._writer())
    await bridge._out.put(b'\x00\x01' * (main.OUT_RATE // 10))  # 100ms 音訊
    await asyncio.sleep(0.35)
    task.cancel()
    return fake, bridge


def test_writer_frames():
    """100ms 音訊要切成 10 個 10ms frame，長度剛好，且尾巴不留殘料。"""
    fake, bridge = asyncio.run(_writer_run())
    assert len(fake.frames) == 10, f'應送出 10 個 frame，實際 {len(fake.frames)}'
    assert all(len(f[2]) == main.FRAME_BYTES for f in fake.frames), 'frame 大小不對'
    assert len(bridge._buf) == 0, '緩衝區應清空'


def test_frame_size_matches_ntgcalls_contract():
    """frame 長度必須等於 ntgcalls 的 frameSize()，多送的部分會被無聲丟掉。

    ntgcalls/src/media/audio_sink.cpp：frameSize() = sampleRate*16/8/100*channels、
    frameTime() = 10ms；ntgcalls/src/media/audio_streamer.cpp 的 sendData 忽略呼叫端
    傳入的 size，固定讀 frameSize() 那麼多。所以送太長不會報錯，只會靜靜少掉後半段
    ——實際症狀是對方聽到破音、斷斷續續。這條把那份契約釘在測試裡。
    """
    ntgcalls_frame_size = main.OUT_RATE * 16 // 8 // 100 * 1  # 單聲道
    assert main.FRAME_BYTES == ntgcalls_frame_size, (
        f'frame 應為 {ntgcalls_frame_size} bytes（ntgcalls frameSize()），'
        f'實際 {main.FRAME_BYTES}；超過的部分會被丟棄'
    )
    assert main.FRAME_MS == 10, 'ntgcalls 的 frameTime() 是 10ms，節拍必須跟著它'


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


def test_pump_gets_fresh_receive_iterator_each_turn():
    """SDK 的 session.receive() 是「單一回合」的 iterator——turn_complete 就 break。
    _pump 必須每回合重新呼叫 receive()，否則第一輪結束就走出 async with、自己把
    session 關掉：實測症狀是「AI 開場講完後，麥克風音訊全部無聲蒸發」（Vertex
    native-audio 會送 turn_complete，AI Studio 舊模型不送所以僥倖沒事）。
    """
    class _TurnSC:
        interrupted = False
        input_transcription = None
        output_transcription = None
        interim_input_transcription = None
        turn_complete = True
        generation_complete = False

    class _AudioMsg:
        server_content = None
        data = b'\x00' * 10

    class _TurnEndMsg:
        server_content = _TurnSC()
        data = None

    class _Session:
        calls = 0

        async def receive(self):
            type(self).calls += 1
            if type(self).calls <= 2:  # 兩個完整回合，第三次空手而回=串流結束
                yield _AudioMsg()
                yield _TurnEndMsg()

        async def send_realtime_input(self, **kwargs):
            pass

    class _Ctx:
        async def __aenter__(self):
            return _Session()

        async def __aexit__(self, *exc):
            return False

    class _Gemini:
        class aio:
            class live:
                @staticmethod
                def connect(model, config):
                    return _Ctx()

    async def run():
        bridge = main.CallBridge(FakeCall(), _Gemini(), chat_id=1)
        # 只跑 _pump、不開 _writer，佇列內容才不會被抽走，能直接驗證兩回合都有音訊
        await asyncio.wait_for(bridge._pump(), timeout=2)  # _pump 應自行收尾，不會吊死
        assert _Session.calls == 3, \
            f'應該每回合重新拿 receive() iterator（2 回合+1 次空手收尾），實際呼叫 {_Session.calls} 次'
        assert bridge._out.qsize() == 2, f'兩回合的音訊都要進佇列，實際 {bridge._out.qsize()}'
        assert bridge._session is None, 'session 結束後要清掉，讓 feed() 停止送音訊'

    asyncio.run(run())


def test_writer_keeps_realtime_pace_without_drift():
    """送出速度必須貼齊實時，否則對方聽到的是缺音。

    播放端以固定速率消耗音訊，所以送得比實時慢多少，就缺多少音。舊寫法是「送完
    sleep(20ms)」，每輪多花掉 send_frame 的時間，實測慢 4.9%（5 秒少送 243ms），
    使用者的回報就是「AI 的聲音不清楚」。門檻取 2.5%：足以擋掉那種系統性飄移，
    又不會被單機負載的抖動誤殺。
    """
    audio_s = 1.5
    total = int(main.OUT_RATE * 2 * audio_s)

    class _TimedCall:
        def __init__(self):
            self.n = 0

        async def send_frame(self, chat_id, device, data):
            self.n += 1

    async def run():
        call = _TimedCall()
        bridge = main.CallBridge(call, None, chat_id=0)
        for i in range(0, total, 4800):  # 100ms 一塊，來源不缺料
            bridge._out.put_nowait(bytes(min(4800, total - i)))
        want = total // main.FRAME_BYTES
        t0 = time.monotonic()
        task = asyncio.create_task(bridge._writer())
        while call.n < want and time.monotonic() - t0 < audio_s * 3:
            await asyncio.sleep(0.02)
        elapsed = time.monotonic() - t0
        task.cancel()
        assert call.n == want, f'應送 {want} 個 frame，實送 {call.n}'
        slower = elapsed / audio_s - 1
        assert slower < 0.025, (
            f'送出比實時慢 {slower * 100:.1f}%（{(elapsed - audio_s) * 1000:.0f}ms 缺音），'
            f'節拍必須用 monotonic deadline，不能用「送完 sleep 一個 frame」'
        )

    asyncio.run(run())


def test_normal_close_is_not_reported_as_failure():
    """Gemini 正常收線（close 1000）不能被當成故障，真故障也不能被吞掉。

    SDK 的 _receive 把 ConnectionClosed 轉成 APIError（live.py），所以 _pump 原本那個
    except ConnectionClosed 對 receive() 是死碼——正常結束會一路逃到 _watch_task，
    印成「異常結束，這通之後不會正常運作」，把例行的 session 到期講成系統壞掉。
    分類錯的告警會訓練人忽略告警，跟不告警一樣糟。
    """
    from google.genai.errors import APIError

    class _ClosingSession:
        def __init__(self, code):
            self.code = code

        async def receive(self):
            raise APIError(self.code, {'message': 'The operation was cancelled.'}, None)
            yield  # 讓它是 async generator

        async def send_realtime_input(self, **kwargs):
            pass

    class _Gemini:
        def __init__(self, code):
            self.code = code

        class _Ctx:
            def __init__(self, code):
                self.code = code

            async def __aenter__(self):
                return _ClosingSession(self.code)

            async def __aexit__(self, *exc):
                return False

        @property
        def aio(self):
            outer = self

            class _aio:
                class live:
                    @staticmethod
                    def connect(model, config):
                        return _Gemini._Ctx(outer.code)
            return _aio

    async def run(code):
        bridge = main.CallBridge(FakeCall(), _Gemini(code), chat_id=7)
        await bridge._pump()

    asyncio.run(run(1000))  # 正常收線：不該拋

    raised = None
    try:
        asyncio.run(run(1006))  # 異常斷線：必須拋出去讓 _watch_task 喊
    except APIError as e:
        raised = e
    assert raised is not None and raised.code == 1006, \
        '非 1000 的關閉是真故障，必須往上拋，不能跟正常結束混為一談'


def test_dying_background_task_is_logged_loudly():
    """_pump/_writer 在 start() 之後沒人 await，死掉必須自己喊。

    這條是安全網的安全網：整個 session 最貴的兩隻 bug（event loop 錯置、receive()
    只迭代一輪）症狀都是「背景 task 靜靜死掉，log 一片乾淨」。監看機制自己壞掉的話
    我們會再次瞎猜，所以直接釘住「例外要出現在 log.error」這件事。
    """
    seen = []
    orig = main.log.error
    main.log.error = lambda msg, *a, **kw: seen.append(msg % a if a else msg)

    async def boom():
        raise RuntimeError('假裝 Gemini 端拋 APIError')

    async def run():
        task = asyncio.create_task(boom())
        main._watch_task(task, '_pump（測試）')
        await asyncio.sleep(0.05)  # 讓 done callback 有機會跑

    try:
        asyncio.run(run())
    finally:
        main.log.error = orig
    assert seen, '背景 task 拋例外時必須 log.error，否則失敗是靜默的'
    assert 'APIError' in seen[0], f'訊息要帶上原始例外內容，實際：{seen[0]}'


if __name__ == '__main__':
    test_transcript_joins_chunks_and_labels_both_sides()
    test_stream_shapes()
    test_writer_frames()
    test_frame_size_matches_ntgcalls_contract()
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
    test_pump_gets_fresh_receive_iterator_each_turn()
    test_normal_close_is_not_reported_as_failure()
    test_writer_keeps_realtime_pace_without_drift()
    test_dying_background_task_is_logged_loudly()
    print('OK')
