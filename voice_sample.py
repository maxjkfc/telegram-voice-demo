"""每個內建聲音各錄一段樣本，讓你用耳朵選，順便驗證哪些名字這個模型真的吃。

    uv run voice_sample.py                    # 預設 8 個（Live API 文件列的那批）
    uv run voice_sample.py --all              # 全部 30 個（TTS 文件列的完整清單）
    uv run voice_sample.py Kore Puck          # 只試這幾個
    uv run voice_sample.py --text "你好，我是小林"

輸出到 samples/<voice>.wav（24kHz mono），用什麼播都行：
    afplay samples/Kore.wav

為什麼有兩份清單：Gemini 官方文件對「Live（即時雙向）」和「TTS（非即時生成）」
兩種 API 列的聲音數量不一致 —— Live guide 只點名 8 個，TTS guide 列了 30 個帶風格
描述的完整清單，兩份文件互相沒有交叉引用對方是不是子集。與其猜，不如兩份都放
進來，讓這支腳本對「目前設定的這個 MODEL」實測出真正能用的集合。
"""
import asyncio
import os
import sys
import wave
from pathlib import Path

from dotenv import load_dotenv
from google.genai import types as gt

load_dotenv()
os.environ.setdefault('TG_API_ID', '1')
os.environ.setdefault('TG_API_HASH', 'x')
import main as m  # noqa: E402

OUT_DIR = Path('samples')

# Live guide 明確點名的 8 個（預設跑這份，較快）
CANDIDATES = ['Zephyr', 'Puck', 'Charon', 'Kore', 'Fenrir', 'Leda', 'Orus', 'Aoede']

# TTS guide 的完整 30 個，含官方風格描述（--all 才跑；能不能用以這支跑出來的結果為準）
ALL_VOICES = {
    'Zephyr': 'Bright', 'Puck': 'Upbeat', 'Charon': 'Informative', 'Kore': 'Firm',
    'Fenrir': 'Excitable', 'Leda': 'Youthful', 'Orus': 'Firm', 'Aoede': 'Breezy',
    'Callirrhoe': 'Easy-going', 'Autonoe': 'Bright', 'Enceladus': 'Breathy',
    'Iapetus': 'Clear', 'Umbriel': 'Easy-going', 'Algieba': 'Smooth',
    'Despina': 'Smooth', 'Erinome': 'Clear', 'Algenib': 'Gravelly',
    'Rasalgethi': 'Informative', 'Laomedeia': 'Upbeat', 'Achernar': 'Soft',
    'Alnilam': 'Firm', 'Schedar': 'Even', 'Gacrux': 'Mature',
    'Pulcherrima': 'Forward', 'Achird': 'Friendly', 'Zubenelgenubi': 'Casual',
    'Vindemiatrix': 'Gentle', 'Sadachbia': 'Lively', 'Sadaltager': 'Knowledgeable',
    'Sulafat': 'Warm',
}
DEFAULT_LINE = '您好，這裡是客服中心，請問有什麼可以幫您的嗎？'


def write_wav(path: Path, pcm: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24_000)
        w.writeframes(pcm)


async def sample(client, voice: str, line: str) -> int:
    config = dict(m.LIVE_CONFIG)
    config['speech_config'] = gt.SpeechConfig(
        language_code=os.getenv('VOICE_LANG', 'cmn-CN'),
        voice_config=gt.VoiceConfig(
            prebuilt_voice_config=gt.PrebuiltVoiceConfig(voice_name=voice)),
    )
    pcm = b''
    async with client.aio.live.connect(model=m.MODEL, config=config) as session:
        await session.send_client_content(
            turns=gt.Content(role='user', parts=[gt.Part(text=f'請一字不差地說出這句話：{line}')]),
            turn_complete=True)
        async for msg in session.receive():
            if data := msg.data:
                pcm += data
            sc = msg.server_content
            if sc and (sc.turn_complete or sc.generation_complete):
                break
    write_wav(OUT_DIR / f'{voice}.wav', pcm)
    return len(pcm)


async def main():
    args = sys.argv[1:]
    line = DEFAULT_LINE
    if '--text' in args:
        i = args.index('--text')
        line = args[i + 1]
        args = args[:i] + args[i + 2:]
    use_all = '--all' in args
    args = [a for a in args if a != '--all']
    voices = args or (list(ALL_VOICES) if use_all else CANDIDATES)

    client = m.build_gemini_client()
    ok, bad = [], []
    for v in voices:
        try:
            n = await sample(client, v, line)
            ok.append(v)
            style = f'（{ALL_VOICES[v]}）' if v in ALL_VOICES else ''
            print(f'{v:14}{style:14} ok  {n / 2 / 24_000:.1f}s  → samples/{v}.wav')
        except Exception as e:  # noqa: BLE001 — 目的就是分辨哪些名字不被接受
            bad.append(v)
            print(f'{v:10} 失敗  {type(e).__name__}: {str(e)[:90]}')

    print(f'\n可用 {len(ok)}/{len(voices)}：{" ".join(ok) or "（無）"}')
    if bad:
        print(f'不可用：{" ".join(bad)}')
    if ok:
        print(f'\n聽一輪：for f in samples/*.wav; do echo $f; afplay $f; done')
        print(f'選定後寫進 .env：VOICE_NAME={ok[0]}')


if __name__ == '__main__':
    asyncio.run(main())
