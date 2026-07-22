"""_FrameQueue 是 asyncio 執行緒和 PortAudio callback 執行緒之間唯一的交接點，
錯了會讓 PortAudio callback 丟例外、整條音訊直接斷掉。不碰硬體，純邏輯測試。

    uv run test_local_call.py
"""
import os

os.environ.setdefault('TG_API_ID', '1')
os.environ.setdefault('TG_API_HASH', 'x')
os.environ.setdefault('GEMINI_API_KEY', 'x')  # local_call 經由 main 匯入，import 時就要有值

import local_call as lc  # noqa: E402


def test_empty_queue_falls_back_to_silence():
    """PortAudio callback 一定要在 blocksize 內回東西；沒資料時絕不能拋例外或回錯長度。"""
    silence = b'\x00' * 960
    fq = lc._FrameQueue(silence)
    assert fq.pull() == silence


def test_queued_frame_returned_once_then_silence():
    """資料只能被消費一次，消費完要立刻回到靜音，不能重播或卡住。"""
    fq = lc._FrameQueue(silence=b'\x00' * 4)
    fq.put(b'\x01\x02\x03\x04')
    assert fq.pull() == b'\x01\x02\x03\x04'
    assert fq.pull() == b'\x00' * 4


if __name__ == '__main__':
    test_empty_queue_falls_back_to_silence()
    test_queued_frame_returned_once_then_silence()
    print('OK')
