"""Read-only web page showing the camera image on a phone or PC (local network).

No password: anyone on the network can see the image. The page only shows an
image the app already has in memory: it cannot command anything.
"""

from __future__ import annotations

import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from typing import Callable

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage

LOGGER = logging.getLogger(__name__)
PORT = 8080

PAGE = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Microplaite camera</title>
<style>
body { margin: 0; padding: 12px; background: #111; color: #eee;
       font: 18px system-ui, sans-serif; text-align: center; }
img { width: 100%; max-width: 960px; }
</style></head><body>
<p id="label">Loading...</p>
<img id="image" alt="Camera image" hidden>
<script>
const image = document.getElementById("image"), label = document.getElementById("label");
async function refresh() {
  let text = "No image", delay = 2000, url = "";
  try {
    const reply = await fetch(location.origin + "/image.jpg", {cache: "no-store", signal: AbortSignal.timeout(5000)});
    if (reply.status === 200) {
      url = URL.createObjectURL(await reply.blob());
      text = reply.headers.get("X-Label");
      if (text.startsWith("Live")) delay = 200;
    } else if (reply.status !== 204) throw new Error(reply.status);
  } catch (error) { text = "Connection lost"; }
  URL.revokeObjectURL(image.src);
  image.hidden = !url;
  if (url) image.src = url;
  label.textContent = text;
  setTimeout(refresh, delay);
}
refresh();
</script></body></html>
"""


def to_jpeg(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "JPG", 80)
    return bytes(buffer.data())


class WebView(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, get_image: Callable[[], tuple[str, QImage]], port: int = PORT) -> None:
        self.get_image = get_image
        super().__init__(("0.0.0.0", port), _Handler)
        threading.Thread(target=self.serve_forever, name="web-view", daemon=True).start()

    def server_bind(self) -> None:
        # HTTPServer looks up the host name here, which can block the GUI thread.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address) -> None:
        # A phone leaving the page is normal; anything else is worth a trace.
        LOGGER.info("Web view request from %s failed", client_address[0], exc_info=True)  # noqa: LOG014

    @classmethod
    def start(cls, get_image: Callable[[], tuple[str, QImage]], port: int = PORT) -> WebView | None:
        """A page that cannot start must never stop the bench application."""
        try:
            view = cls(get_image, port)
        except OSError as exc:
            LOGGER.error("Web view off: %s", exc)
            return None
        LOGGER.info("Web view on port %d", view.server_port)
        return view


class _Handler(BaseHTTPRequestHandler):
    server: WebView
    timeout = 10

    def do_GET(self) -> None:
        if self.path == "/":
            self._reply(200, PAGE, "text/html; charset=utf-8")
        elif self.path == "/image.jpg":
            label, image = self.server.get_image()
            if image.isNull():
                self._reply(204)
            else:
                self._reply(200, to_jpeg(image), "image/jpeg", {"X-Label": label})
        else:
            self._reply(404)

    def _reply(
        self, status: int, body: bytes = b"", content_type: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args) -> None:
        """Several requests per second: keep them out of the journal."""
