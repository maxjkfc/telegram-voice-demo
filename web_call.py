"""瀏覽器版本：麥克風/喇叭換成瀏覽器的 getUserMedia + Web Audio API。

換掉本機 PortAudio 的唯一目的：拿瀏覽器內建的回音消除（echoCancellation）。
local_call.py 用同一台機器的喇叭+麥克風測試時，AI 自己的聲音會被麥克風錄回去，
這是 PortAudio 完全沒有處理的東西；瀏覽器的 getUserMedia 有。

中間的 CallBridge 還是 main.py 那一份，一行沒改——只是這次音訊的來源/去處換成
一個 WebSocket，兩端分別是瀏覽器（收發真的聲音）跟這支伺服器（轉給 Gemini）。
跟 local_call.py 的 LocalSpeaker 是同一個角色，只是傳輸方式從 PortAudio 換成 WS。

    uv run web_call.py
    瀏覽器開 http://localhost:8765，按「開始通話」，允許麥克風權限。

延遲 log、逐字稿、🎤/👂/🔇 提示全部印在這支伺服器的終端機——瀏覽器頁面只負責
收發聲音，不重複顯示這些，統一看終端機就好。

假設 Chrome 桌面版。取樣率靠 AudioContext({sampleRate: N}) 顯式指定跟 Gemini
需要的規格對齊（輸入 16k、輸出 24k），沒有做動態協商或重取樣；其他瀏覽器/
作業系統不保證真的給你要求的取樣率，聲音怪怪的話先看瀏覽器主控台印出的實際值。
"""
import os
from pathlib import Path

from aiohttp import WSMsgType, web
from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault('TG_API_ID', '1')
os.environ.setdefault('TG_API_HASH', 'x')
import main as m  # noqa: E402

PORT = int(os.getenv('WEB_CALL_PORT', '8765'))
STATIC_DIR = Path(__file__).parent / 'web'


class WsSpeaker:
    """CallBridge 只需要 send_frame() 這一個方法，跟 PyTgCalls / LocalSpeaker 同一份合約。"""

    def __init__(self, ws: web.WebSocketResponse):
        self.ws = ws

    async def send_frame(self, chat_id, device, data: bytes):
        if not self.ws.closed:
            await self.ws.send_bytes(data)


async def index_handler(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / 'index.html')


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    bridge = m.CallBridge(WsSpeaker(ws), m.build_gemini_client(), chat_id=0)
    await bridge.start()
    m.log.info('瀏覽器已連線，Gemini session 就緒')

    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                await bridge.feed(msg.data)
            elif msg.type == WSMsgType.TEXT and msg.data == 'greet':
                await bridge.greet()
            elif msg.type == WSMsgType.ERROR:
                m.log.warning('WebSocket 錯誤: %s', ws.exception())
    finally:
        await bridge.close()
        m.log.info('瀏覽器已斷線')

    return ws


def build_app() -> web.Application:
    app = web.Application()
    app.router.add_get('/', index_handler)
    app.router.add_get('/ws', ws_handler)
    return app


if __name__ == '__main__':
    m.log.info('http://localhost:%d 開瀏覽器，按「開始通話」', PORT)
    web.run_app(build_app(), host='localhost', port=PORT, print=None)
