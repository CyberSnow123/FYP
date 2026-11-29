"""The last line of defence: any exception no handler in ``core/errors.py`` claimed.

A plain ASGI middleware, added inside ``CORSMiddleware``, so the 500 keeps its CORS headers.
It answers and does not re-raise, so the traceback is logged once (here), not again by uvicorn.
If the response had already started, a new one cannot be sent: the exception is re-raised and
the server closes the connection and logs it.
"""

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.errors import internal_error_response


class UnhandledErrorMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            if started:
                raise
            await internal_error_response(Request(scope), exc)(scope, receive, send)
