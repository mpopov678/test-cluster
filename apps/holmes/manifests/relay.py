"""Alertmanager webhook -> HolmesGPT /api/chat -> ntfy.

Alertmanager posts notifications here; Holmes gets only firing alerts, each
alert instance (fingerprint + startsAt) at most once:

- If no new alert arrived in the last QUIET_SECONDS, the new alert(s) go to
  Holmes immediately.
- Otherwise a batch window of BATCH_SECONDS opens (fixed, not extended). New
  alerts arriving meanwhile join it. When it closes, the relay asks
  Alertmanager which of them are still firing and sends only those, in one
  request; if none are, nothing is sent.

The alert-investigation skill (values.yaml) tells Holmes what to do; the answer
goes to NTFY_URL. MAX_PER_HOUR caps Holmes requests per rolling hour (0 = off).
State is in memory and resets when the relay restarts. Standard library only.
"""

import collections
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
ALERTMANAGER_URL = os.environ["ALERTMANAGER_URL"]
MAX_PER_HOUR = int(os.environ.get("MAX_PER_HOUR", "5"))
QUIET_SECONDS = int(os.environ.get("QUIET_SECONDS", "3600"))
BATCH_SECONDS = int(os.environ.get("BATCH_SECONDS", "1200"))
SEEN_SECONDS = 24 * 3600  # how long an alert instance is remembered for dedup

lock = threading.Lock()
seen = {}            # alert instance id -> time first received
last_new = None      # time the last new alert was received
batch = None         # {id: alert} while a batch window is open
sent_times = collections.deque()  # Holmes requests in the last hour


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S"), msg, flush=True)


def alert_id(alert):
    return f"{alert.get('fingerprint')}@{alert.get('startsAt')}"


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


def take_slot():
    """True if another Holmes request fits in the rolling hour (and count it)."""
    now = time.time()
    with lock:
        while sent_times and now - sent_times[0] >= 3600:
            sent_times.popleft()
        if len(sent_times) >= MAX_PER_HOUR:
            return False
        sent_times.append(now)
        return True


def still_firing(alerts):
    """Keep the alerts Alertmanager still reports as active (all of them if it can't be asked)."""
    try:
        url = ALERTMANAGER_URL + "/api/v2/alerts?active=true&silenced=false&inhibited=false"
        with urllib.request.urlopen(url, timeout=30) as resp:
            # fingerprint only: the API formats startsAt differently from the webhook
            active = {a.get("fingerprint") for a in json.load(resp)}
    except Exception as e:
        log(f"Alertmanager query failed, sending the whole batch: {e!r}")
        return alerts
    return [a for a in alerts if a.get("fingerprint") in active]


def title_for(alerts):
    names = sorted({a.get("labels", {}).get("alertname", "?") for a in alerts})
    if len(alerts) == 1:
        ns = alerts[0].get("labels", {}).get("namespace")
        return f"Holmes: {names[0]}" + (f" ({ns})" if ns else "")
    return f"Holmes: {len(alerts)} alerts ({', '.join(names)})"[:200]


def investigate(alerts, kind):
    title = title_for(alerts)
    if not take_slot():
        log(f"{kind}: skipping {len(alerts)} alerts, limit of {MAX_PER_HOUR} per hour reached")
        return
    slim = [{k: a.get(k) for k in ("status", "labels", "annotations", "startsAt")} for a in alerts]
    ask = f"Alertmanager alerts received ({len(slim)} firing):\n" + json.dumps(slim, indent=1)
    request = {"ask": ask}
    if HOLMES_MODEL:
        request["model"] = HOLMES_MODEL
    log(f"{kind}: sending {len(alerts)} alerts to Holmes")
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


def run(alerts, kind):
    try:
        investigate(alerts, kind)
    except Exception as e:  # e.g. ntfy unreachable
        log(f"error: {e!r}")


def close_batch():
    global batch
    with lock:
        alerts = list(batch.values())
        batch = None
    firing = still_firing(alerts)
    log(f"batch closed: {len(alerts)} alerts collected, {len(firing)} still firing")
    if firing:
        run(firing, "batch")


def receive(notification):
    """Dedup, then send immediately or add to the batch window."""
    global last_new, batch
    now = time.time()
    with lock:
        for k in [k for k, t in seen.items() if now - t > SEEN_SECONDS]:
            del seen[k]
        new = [a for a in notification.get("alerts", [])
               if a.get("status") == "firing" and alert_id(a) not in seen]
        if not new:
            return
        for a in new:
            seen[alert_id(a)] = now
        quiet = last_new is None or now - last_new >= QUIET_SECONDS
        last_new = now
        names = ", ".join(sorted({a.get("labels", {}).get("alertname", "?") for a in new}))
        if batch is None and quiet:
            log(f"immediate: {len(new)} new ({names})")
            mode = "immediate"
        else:
            if batch is None:
                batch = {}
                threading.Timer(BATCH_SECONDS, close_batch).start()
                log(f"batch opened for {BATCH_SECONDS}s")
            batch.update({alert_id(a): a for a in new})
            log(f"batched: {len(new)} new ({names}), {len(batch)} in window")
            return
    threading.Thread(target=run, args=(new, mode), daemon=True).start()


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
        receive(notification)

    def log_message(self, *args):  # silence per-request access logs
        pass


if __name__ == "__main__":
    log(f"listening on :8080 (quiet {QUIET_SECONDS}s, batch {BATCH_SECONDS}s, max {MAX_PER_HOUR}/h)")
    ThreadingHTTPServer(("", 8080), Handler).serve_forever()
