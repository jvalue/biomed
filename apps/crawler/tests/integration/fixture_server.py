"""Tiny deterministic WikiPathways mirror for the opt-in local Compose stack.

Large data is never generated: attempting its GET is a test failure. The control
endpoint changes small file contents to exercise versioning under the same URL.
"""

import hashlib
import io
import json
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

VERSION = 1
REQUESTS = []
PREFIX = "wikipathways-20260910"


def content(product):
    if product == "gmt":
        return (
            f"Example Pathway%{VERSION}%WP1%Small species\tfixture\t101\t{200 + VERSION}\n"
            "Second Pathway%1%WP2%Small species\tfixture\t102\n"
        ).encode()
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        entry = zipfile.ZipInfo("WP1.gpml", (2026, 9, 10, 0, 0, 0))
        archive.writestr(entry, f'<Pathway Name="Example {VERSION}"/>'.encode())
    return output.getvalue()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_HEAD(self):
        self.respond(head=True)

    def do_GET(self):
        self.respond(head=False)

    def do_POST(self):
        global VERSION
        if self.path == "/_version/2":
            VERSION = 2
        elif self.path == "/_version/1":
            VERSION = 1
        else:
            self.send_error(404)
            return
        self.send_response(204)
        self.end_headers()

    def respond(self, head):
        path = urlsplit(self.path).path
        if path == "/_requests":
            self.send_body(json.dumps(REQUESTS).encode(), head, "application/json")
            return
        REQUESTS.append({"method": "HEAD" if head else "GET", "path": path})
        for product, extension in (("gpml", "zip"), ("gmt", "gmt")):
            directory = f"/current/{product}/"
            small = f"{PREFIX}-{product}-Small_species.{extension}"
            large = f"{PREFIX}-{product}-Large_species.{extension}"
            if path == directory:
                listing = f'<a href="{small}">{small}</a> 1K'
                if product == "gpml":
                    listing += f'<a href="{large}">{large}</a> 64M'
                self.send_body(listing.encode(), head, "text/html")
                return
            if path == directory + small:
                data = content(product)
                self.send_body(
                    data, head, "application/zip" if product == "gpml" else "text/plain"
                )
                return
            if path == directory + large and product == "gpml":
                if not head:
                    self.send_error(500, "Large fixture must never be downloaded")
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(64 * 1024 * 1024))
                self.end_headers()
                return
        self.send_error(404)

    def send_body(self, body, head, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"' + hashlib.sha256(body).hexdigest() + '"')
        self.end_headers()
        if not head:
            self.wfile.write(body)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
