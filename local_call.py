"""不用 TG、不用登入、不用真的打電話，先測 AI 語音迴圈本身聽起來對不對。

跟真的通話唯一的差別是音訊來源/去處換成本機麥克風/喇叭。中間的 CallBridge
（Gemini 連線、逐字稿、延遲量測、插話偵測）是 main.py 那一份，一行都沒改 ——
LocalSpeaker 只是把 PyTgCalls 換成一個一樣有 send_frame() 的假通話，跟
test_wiring.py 的 FakeCall 是同一份合約。等這條迴圈本身聽起來沒問題，
再去處理 TG 那邊登入/撥號要擔的風險。

    uv run local_call.py            # 直接對著麥克風說話
    uv run local_call.py --greet    # AI 先開口（模擬主動撥出接通的瞬間）

務必戴耳機。喇叭和麥克風同時開在同一台機器上，AI 講話會被自己的麥克風錄進去，
Gemini 會把那個當成「對方在講話」而觸發插話 —— 這是聲學回授，不是 bug。
"""
import asyncio
import os
import queue
import sys

from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault('TG_API_ID', '1')
os.environ.setdefault('TG_API_HASH', 'x')
import main as m  # noqa: E402

import sounddevice as sd  # noqa: E402

LOCAL_CHAT_ID = 0


class _FrameQueue:
    """asyncio（send_frame 寫入）與 PortAudio callback（另一條執行緒讀出）的交接處。"""

    def __init__(self, silence: bytes):
        self._q: queue.Queue[bytes] = queue.Queue()
        self._silence = silence

    def put(self, data: bytes):
        self._q.put_nowait(data)

    def pull(self) -> bytes:
        try:
            return self._q.get_nowait()
        except queue.Empty:
            return self._silence  # 沒趕上：放靜音，別讓 PortAudio callback 掛掉


class LocalSpeaker:
    """CallBridge 只需要 send_frame() 這一個方法，跟 PyTgCalls 是同一份合約。"""

    def __init__(self):
        frame_bytes = m.OUT_RATE * m.FRAME_MS // 1000 * 2
        self._queue = _FrameQueue(silence=b'\x00' * frame_bytes)
        self._stream = sd.RawOutputStream(
            samplerate=m.OUT_RATE, channels=1, dtype='int16',
            blocksize=frame_bytes // 2,
            callback=lambda outdata, *_: outdata.__setitem__(slice(None), self._queue.pull()),
        )
        self._stream.start()

    async def send_frame(self, chat_id, device, data: bytes):
        self._queue.put(data)

    def close(self):
        self._stream.stop()
        self._stream.close()


def start_mic(bridge: 'm.CallBridge', loop: asyncio.AbstractEventLoop) -> sd.RawInputStream:
    frames = m.IN_RATE * m.FRAME_MS // 1000

    def on_audio(indata, _frame_count, _time_info, status):
        if status:
            m.log.warning('麥克風 overrun/underrun: %s', status)
        asyncio.run_coroutine_threadsafe(bridge.feed(bytes(indata)), loop)

    stream = sd.RawInputStream(
        samplerate=m.IN_RATE, channels=1, dtype='int16', blocksize=frames, callback=on_audio,
    )
    stream.start()
    return stream


async def main():
    speaker = LocalSpeaker()
    bridge = m.CallBridge(speaker, m.build_gemini_client(), LOCAL_CHAT_ID)
    await bridge.start()
    mic = start_mic(bridge, asyncio.get_running_loop())

    m.log.info(
        '本機通話已開始（戴耳機！）。%s Ctrl-C 結束。',
        'AI 先開口。' if '--greet' in sys.argv else '請直接說話。',
    )
    if '--greet' in sys.argv:
        await bridge.greet()

    try:
        await asyncio.Event().wait()
    finally:
        mic.stop()
        mic.close()
        speaker.close()
        await bridge.close()


if __name__ == '__main__':
    asyncio.run(main())
