import os
import re
from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import PlainTextResponse

from .config.settings import load_config
from .audio.engine import MainAudioEngine
from .api.routes import router as api_router
from .api.websocket import websocket_monitor_endpoint

# Initialize global audio engine
app_config = load_config()
recordings_dir = os.environ.get("RECORDINGS_DIR", "recordings")
os.makedirs(recordings_dir, exist_ok=True)

audio_engine = MainAudioEngine(config=app_config, recordings_dir=recordings_dir)

app = FastAPI(
    title="Auto Voice Recorder Backend",
    description="Minimalist automated voice-activated audio recorder for Kali Linux with RMS and Silero VAD detection.",
    version="1.0.0",
)

LOCAL_HOSTS = ("localhost", "127.0.0.1")
LOCAL_BROWSER_ORIGIN = re.compile(r"http://(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?")


class LocalBrowserOriginMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = Headers(scope=scope)
            origin = headers.get("origin")
            if ((origin is not None and not LOCAL_BROWSER_ORIGIN.fullmatch(origin))
                    or headers.get("sec-fetch-site") == "cross-site"):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await PlainTextResponse("Origin not allowed", status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=LOCAL_BROWSER_ORIGIN.pattern,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(LocalBrowserOriginMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=LOCAL_HOSTS)

# Include REST routes
app.include_router(api_router)


# WebSocket endpoint for real-time monitoring
@app.websocket("/ws/monitor")
async def ws_monitor(websocket: WebSocket):
    await websocket_monitor_endpoint(websocket, audio_engine)


@app.websocket("/ws/audio")
async def ws_audio(websocket: WebSocket):
    await websocket_monitor_endpoint(websocket, audio_engine, audio=True)


@app.on_event("shutdown")
def on_shutdown():
    print("[Main] Shutting down audio engine...")
    audio_engine.stop()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.app.main:app", host="127.0.0.1", port=8000, reload=True)
