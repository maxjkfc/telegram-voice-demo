"""只量 Gemini Live 這一段的延遲，不需要 TG 帳號、不需要有人接電話。

通話那段的延遲要真的打一通才算數（main.py 會逐回合 log）；這支先把 AI 這段的
數字釘住，判斷「值不值得繼續往正式服務移植」通常看這個就夠。

    uv run latency_probe.py            # 用文字 prompt 觸發，量 LLM+TTS
    uv run latency_probe.py voice.wav  # 餵 16k mono wav，多量到 ASR 那段
                                       # wav 尾端要留 ~1.5s 靜音，VAD 才判得出講完，否則會卡住
"""
import asyncio
import os
import statistics
import sys
import time
import wave

from dotenv import load_dotenv
from google.genai import types as gt

load_dotenv()
# main.py 在 import 時就會建 Pyrogram client；這支不碰 TG，給假值讓它建得起來就好
os.environ.setdefault('TG_API_ID', '1')
os.environ.setdefault('TG_API_HASH', 'x')
import main as main_mod  # noqa: E402

IN_RATE = 16_000
ROUNDS = int(os.getenv('PROBE_ROUNDS', '5'))
MODEL = os.getenv('GEMINI_MODEL', 'gemini-live-2.5-flash-native-audio')
CONFIG = {
    'response_modalities': ['AUDIO'],
    'system_instruction': os.getenv(
        'SYSTEM_PROMPT', '你是一個親切的業務助理，正在跟客戶講電話。用口語的繁體中文，簡短回應。',
    ),
    'speech_config': gt.SpeechConfig(language_code=os.getenv('VOICE_LANG', 'cmn-CN')),
}
PROMPTS = ['你好，請問你們現在有什麼優惠？', '那個方案多少錢？', '可以幫我保留嗎？',
           '我再想想，晚點回你', '你們營業時間到幾點？']


def load_wav(path: str) -> bytes:
    with wave.open(path, 'rb') as w:
        assert w.getframerate() == IN_RATE and w.getnchannels() == 1 and w.getsampwidth() == 2, \
            f'需要 {IN_RATE}Hz 16-bit mono wav，實際 {w.getframerate()}Hz/{w.getnchannels()}ch'
        return w.readframes(w.getnframes())


async def one_round(session, audio: bytes | None, prompt: str) -> tuple[float, float, int]:
    """回傳 (首個音訊 byte 延遲, 整段回覆生成完的延遲, 回覆音訊 bytes)。"""
    if audio is not None:
        # 依實時節奏餵，模擬通話；一次全塞進去量出來的數字會比真實好看
        for i in range(0, len(audio), IN_RATE // 50 * 2):  # 20ms
            await session.send_realtime_input(
                audio=gt.Blob(data=audio[i:i + IN_RATE // 50 * 2],
                              mime_type=f'audio/pcm;rate={IN_RATE}'))
            await asyncio.sleep(0.02)
        await session.send_realtime_input(audio_stream_end=True)
    else:
        await session.send_client_content(
            turns=gt.Content(role='user', parts=[gt.Part(text=prompt)]), turn_complete=True)

    t0 = time.monotonic()
    first = 0.0
    total = 0
    async for msg in session.receive():
        if data := msg.data:
            first = first or time.monotonic() - t0
            total += len(data)
        sc = msg.server_content
        if sc and (sc.turn_complete or sc.generation_complete):
            break
    return first, time.monotonic() - t0, total


async def main():
    audio = load_wav(sys.argv[1]) if len(sys.argv) > 1 else None
    client = main_mod.build_gemini_client()

    firsts, totals = [], []
    async with client.aio.live.connect(model=MODEL, config=CONFIG) as session:
        for i in range(ROUNDS):
            first, done, nbytes = await one_round(session, audio, PROMPTS[i % len(PROMPTS)])
            secs = nbytes / 2 / 24_000  # 24k mono 16-bit
            firsts.append(first * 1000)
            totals.append(done * 1000)
            print(f'#{i + 1} 首個音訊 {first * 1000:.0f}ms｜生成完 {done * 1000:.0f}ms｜'
                  f'回覆長度 {secs:.1f}s')

    print(f'\n模型 {MODEL}｜{ROUNDS} 回合')
    print(f'首個音訊 p50={statistics.median(firsts):.0f}ms  max={max(firsts):.0f}ms  '
          f'← 決定通話聽起來卡不卡')
    print(f'整段生成 p50={statistics.median(totals):.0f}ms  max={max(totals):.0f}ms')
    print('通話端還要加上 TG↔WebRTC 單程約 50-150ms（跨國更高），以及本地 20ms 節拍。')


if __name__ == '__main__':
    asyncio.run(main())
