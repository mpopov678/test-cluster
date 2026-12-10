"""Alertmanager webhook -> HolmesGPT /api/chat -> ntfy.

Forwards each Alertmanager notification to Holmes as-is (the alert-investigation
skill in values.yaml tells Holmes what to do) and posts the answer to NTFY_URL.
Replies to Alertmanager at once; each investigation runs in its own thread.
Standard library only.
"""

import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOLMES_URL = os.environ["HOLMES_URL"]
HOLMES_MODEL = os.environ.get("HOLMES_MODEL", "")
HOLMES_API_KEY = os.environ["HOLMES_API_KEY"]
HOLMES_TIMEOUT = int(os.environ.get("HOLMES_TIMEOUT", "900"))
NTFY_URL = os.environ["NTFY_URL"]


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), msg, flush=True)


def post(url, body, headers, timeout):
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def notify(title, text):
    post(NTFY_URL, text.encode("utf-8"), {
        "Title": title.encode("latin-1", "replace").decode("latin-1"),  # headers are latin-1
        "Markdown": "yes",
        "Tags": "mag",
    }, timeout=30)


def investigate(notification):
    labels = notification.get("commonLabels", {})
    title = f"Holmes: {labels.get('alertname', 'alert')}"
    if labels.get("namespace"):
        title += f" ({labels['namespace']})"
    request = {"ask": "Alertmanager alert received:\n" + json.dumps(notification, indent=1)}
    if HOLMES_MODEL:
        request["model"] = HOLMES_MODEL
    started = time.time()
    try:
        answer = json.loads(post(HOLMES_URL, json.dumps(request).encode(), {
            "Content-Type": "application/json",
            "X-API-Key": HOLMES_API_KEY,
        }, timeout=HOLMES_TIMEOUT))["analysis"]
    except Exception as e:
        log(f"{title}: Holmes request failed after {int(time.time() - started)}s: {e!r}")
        notify(title, f"Investigation failed: `{type(e).__name__}`. Check `kubectl -n holmes logs deploy/holmes-relay`.")
        return
    log(f"{title}: answered in {int(time.time() - started)}s, {len(answer)} chars")
    notify(title, answer)


def run(notification):
    try:
        investigate(notification)
    except Exception as e:  # e.g. ntfy unreachable
        log(f"error: {e!r}")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/healthz" else 404)
        self.end_headers()

    def do_POST(self):
        try:
            notification = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        except (ValueError, TypeError):
            self.send_response(400)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        log(f"forwarding {notification.get('commonLabels', {}).get('alertname')} "
            f"({len(notification.get('alerts', []))} alerts)")
        threading.Thread(target=run, args=(notification,), daemon=True).start()

    def log_message(self, *args):  # silence per-request access logs
        pass


if __name__ == "__main__":
    log("listening on :8080")
    ThreadingHTTPServer(("", 8080), Handler).serve_forever()
