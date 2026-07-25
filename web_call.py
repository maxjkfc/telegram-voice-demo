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
import asyncio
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
# CallBridge.start() 本身沒有 timeout：金鑰錯誤、額度用完、模型名稱過期，這些狀況
# 都只會讓 _ready 永遠不 set，網頁那端「按開始通話就卡住」看起來一模一樣，卻分不出
# 是哪個原因。這裡補一個 timeout，把「卡住」轉成一則看得懂的錯誤訊息送回瀏覽器。
CONNECT_TIMEOUT_S = float(os.getenv('GEMINI_CONNECT_TIMEOUT_S', '15'))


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

    # build_gemini_client()/CallBridge() 建構也放進 try：認證設定本身有問題
    # （例如 ADC 沒登入、GOOGLE_CLOUD_PROJECT 打錯）可能在這裡就直接拋例外，
    # 放在 try 外面的話整個 handler 會沒告知瀏覽器就當掉，跟「卡住」看起來一樣。
    bridge = None
    try:
        client = m.build_gemini_client()
        bridge = m.CallBridge(WsSpeaker(ws), client, chat_id=0)
        await asyncio.wait_for(bridge.start(), timeout=CONNECT_TIMEOUT_S)
    except TimeoutError:
        m.log.exception('連上 Gemini Live 逾時')
        if bridge:
            await bridge.close()  # wait_for 逾時只取消外層 await，內部 _pump/_writer
            # 這兩個 task 是另外用 create_task 開的，不會跟著自動取消，要手動關掉。
        if not ws.closed:
            await ws.send_str(
                f'error:連上 Gemini Live 逾時（{CONNECT_TIMEOUT_S:.0f} 秒內沒回應）。'
                f'看伺服器終端機開頭那行「Gemini 認證：...」是走 API key 還是 Vertex '
                f'ADC，再對應檢查金鑰/GOOGLE_CLOUD_PROJECT/ADC 有沒有問題，'
                f'或 GEMINI_MODEL 是否還有效',
            )
        return ws
    except Exception as exc:
        m.log.exception('連上 Gemini Live 失敗')
        if bridge:
            await bridge.close()
        if not ws.closed:
            await ws.send_str(f'error:連上 Gemini Live 失敗：{exc}')
        return ws
    m.log.info('瀏覽器已連線，Gemini session 就緒')

    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                await bridge.feed(msg.data)
            elif msg.type == WSMsgType.TEXT and msg.data == 'greet':
                await bridge.greet()
            elif msg.type == WSMsgType.TEXT:
                # 瀏覽器回報的診斷資訊（例如實際取樣率）；印在終端機跟其他訊號放一起看
                m.log.info('瀏覽器回報：%s', msg.data)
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
