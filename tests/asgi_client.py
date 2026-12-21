"""A minimal in-process HTTP client for FastAPI apps (no extra packages needed)."""
import asyncio
import json
from urllib.parse import urlsplit


class Response:
    def __init__(self, status_code, headers, body):
        self.status_code, self.headers, self.content = status_code, headers, body

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.content)


class AsgiClient:
    def __init__(self, app, headers=None):
        self.app, self.headers = app, dict(headers or {})

    def request(self, method, url, json_body=None, headers=None):
        return asyncio.run(self._request(method, url, json_body, headers or {}))

    async def _request(self, method, url, json_body, headers):
        parts = urlsplit(url)
        body = b"" if json_body is None else json.dumps(json_body).encode()
        all_headers = {"host": "test", **self.headers, **headers}
        if json_body is not None:
            all_headers["content-type"] = "application/json"
            all_headers["content-length"] = str(len(body))
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
            "scheme": "http", "path": parts.path, "raw_path": parts.path.encode(),
            "query_string": parts.query.encode(), "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in all_headers.items()],
            "client": ("127.0.0.1", 50000), "server": ("test", 80),
        }
        sent = False
        result = {"status": 500, "headers": {}, "body": b""}

        async def receive():
            nonlocal sent
            if sent:
                await asyncio.sleep(3600)
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                result["status"] = message["status"]
                result["headers"] = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
            elif message["type"] == "http.response.body":
                result["body"] += message.get("body", b"")

        await self.app(scope, receive, send)
        return Response(result["status"], result["headers"], result["body"])

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, json=None, **kw):
        return self.request("POST", url, json_body=json, **kw)

    def put(self, url, json=None, **kw):
        return self.request("PUT", url, json_body=json, **kw)

    def delete(self, url, **kw):
        return self.request("DELETE", url, **kw)
