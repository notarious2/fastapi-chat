from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

from src.dependencies import get_allowed_origins

SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}


def _host_of(url: str) -> str:
    return urlsplit(url).netloc.lower()


class CrossSiteRequestMiddleware:
    """
    Rejects state-changing requests (POST, PUT, PATCH, DELETE) sent by other websites (CSRF).

    Auth cookies are SameSite=None (the frontend is on another site), so a browser attaches them to requests that
    any website triggers, e.g. a hidden form posting to /login/ or /chat/direct/. CORS only stops such a page from
    reading the response, not the request itself. Browsers send Origin (or at least Referer) with these requests,
    so a request is accepted when it comes from an allowed frontend origin or from the API's own origin
    (Swagger UI, admin panel). Requests without either header do not come from a browser page and cannot carry a
    victim's cookies cross-site, so they are allowed.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS:
            await self.app(scope, receive, send)
            return

        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope["headers"]}
        source = headers.get("origin") or headers.get("referer")
        if source and source != "null":
            same_origin = _host_of(source) == headers.get("host", "").lower()
            allowed_origin = f"{urlsplit(source).scheme}://{_host_of(source)}" in get_allowed_origins()
            if not (same_origin or allowed_origin):
                await self._reject(send)
                return
        elif source == "null":
            # opaque origins (sandboxed iframes, file://) are never a trusted frontend
            await self._reject(send)
            return

        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send: Send) -> None:
        body = b'{"detail":"Cross-site request blocked"}'
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": body})
