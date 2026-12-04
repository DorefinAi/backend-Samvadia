"""A mock llama-server for brain tests: /v1/chat/completions, /lora-adapters (GET / POST), /health. No model.

    with MockLlama(answer=lambda messages: {...}) as server:   # server.url, server.requests, server.lora_posts
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MockLlama:
    def __init__(self, answer=None, adapters=(0, 1)):
        self.answer = answer or (lambda messages: {})
        self.adapters = [{"id": i, "path": f"adapter{i}.gguf", "scale": 0.0} for i in adapters]
        self.requests: list[dict] = []
        self.lora_posts: list[list] = []
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body):
                data = json.dumps(body, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/health":
                    return self._send(200, {"status": "ok"})
                if self.path == "/lora-adapters":
                    return self._send(200, mock.adapters)
                self._send(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
                if self.path == "/lora-adapters":
                    mock.lora_posts.append(body)
                    return self._send(200, {"success": True})
                if self.path == "/v1/chat/completions":
                    mock.requests.append(body)
                    out = mock.answer(body["messages"])
                    content = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
                    return self._send(200, {"choices": [{"message": {"content": content}}]})
                self._send(404, {})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
