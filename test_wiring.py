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


if __name__ == '__main__':
    test_stream_shapes()
    test_writer_frames()
    test_barge_in_drops_pending()
    test_rms_separates_speech_from_silence()
    test_latency_only_counted_after_real_speech()
    print('OK')
