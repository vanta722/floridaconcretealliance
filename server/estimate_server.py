#!/usr/bin/env python3
"""Florida Concrete Alliance estimate-request endpoint.

Receives the website's estimate form (POST /api/estimate), saves every
request to a log file on the server, and emails it to the crew.
Python 3.9+ standard library only: nothing to install.

All settings come from environment variables (see .env.example).
No passwords or keys belong in this file.

Run behind nginx, which forwards /api/estimate to 127.0.0.1:8787.
"""
import json
import os
import re
import smtplib
import ssl
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from email.message import EmailMessage
from email.parser import BytesParser
from email import policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("FCA_BIND_HOST", "127.0.0.1")
PORT = int(os.environ.get("FCA_BIND_PORT", "8787"))
LEAD_TO = os.environ.get("FCA_LEAD_TO", "")          # where requests are emailed
LEAD_FROM = os.environ.get("FCA_LEAD_FROM", "")      # sending address (usually the SMTP user)
SMTP_HOST = os.environ.get("FCA_SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("FCA_SMTP_PORT", "587"))
SMTP_USER = os.environ.get("FCA_SMTP_USER", "")
SMTP_PASS = os.environ.get("FCA_SMTP_PASS", "")
SMTP_SSL = os.environ.get("FCA_SMTP_SSL", "0") == "1"  # 1 for port 465
DATA_DIR = os.environ.get("FCA_DATA_DIR", "/var/lib/fca-estimate")
DRY_RUN = os.environ.get("FCA_DRY_RUN", "0") == "1"    # print emails instead of sending

MAX_BODY = 9 * 1024 * 1024      # whole request
MAX_PHOTO = 8 * 1024 * 1024
RATE_WINDOW = 600               # seconds
RATE_MAX = 5                    # requests per IP per window

FIELDS = {"name": 100, "phone": 30, "email": 150, "town": 100, "service": 60,
          "size": 100, "company": 150, "details": 2000, "website": 200}
ALIASES = {"description": "details", "message": "details"}  # other names the site's forms use
SERVICES = {"Patio", "Walkway", "Pool deck", "Pad", "Repair or replace old concrete",
            "Builder / HOA project", "Other", "Driveway"}

_hits = {}
_lock = threading.Lock()


def rate_limited(ip):
    now = time.time()
    with _lock:
        recent = [t for t in _hits.get(ip, []) if now - t < RATE_WINDOW]
        limited = len(recent) >= RATE_MAX
        if not limited:
            recent.append(now)
        _hits[ip] = recent
        return limited


def clean(value, limit):
    value = (value or "").replace("\r", "").strip()
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value)
    return value[:limit]


def parse_form(content_type, body):
    """Return (fields, photo) where photo is (filename, mime, bytes) or None."""
    fields, photo = {}, None
    if content_type.startswith("multipart/form-data"):
        msg = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body)
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if not name:
                continue
            filename = part.get_filename()
            if name == "photo":
                data = part.get_payload(decode=True) or b""
                if filename and data:
                    photo = (filename, part.get_content_type(), data)
            elif ALIASES.get(name, name) in FIELDS:
                raw = part.get_payload(decode=True) or b""
                fields[ALIASES.get(name, name)] = raw.decode("utf-8", "replace")
    elif content_type.startswith("application/x-www-form-urlencoded"):
        from urllib.parse import parse_qs
        for k, v in parse_qs(body.decode("utf-8", "replace")).items():
            k = ALIASES.get(k, k)
            if k in FIELDS:
                fields[k] = v[0]
    return fields, photo


def build_email(lead, photo):
    msg = EmailMessage()
    who = lead.get("company") or lead["name"]
    msg["Subject"] = f"New estimate request: {lead['service']} - {who} ({lead.get('town') or 'town not given'})"
    msg["From"] = LEAD_FROM or LEAD_TO
    msg["To"] = LEAD_TO
    if lead.get("email"):
        msg["Reply-To"] = lead["email"]
    lines = [
        "New free-estimate request from floridaconcretealliance.com",
        "",
        f"Name:     {lead['name']}",
        f"Phone:    {lead['phone']}",
        f"Email:    {lead.get('email') or '-'}",
        f"Town:     {lead.get('town') or '-'}",
        f"Project:  {lead['service']}",
        f"Company:  {lead.get('company') or '-'}",
        f"Size:     {lead.get('size') or '-'}",
        "",
        "Details:",
        lead.get("details") or "-",
        "",
        f"Received: {lead['received']}  (request id {lead['id']})",
        f"Photo:    {'attached' if photo else 'none'}",
    ]
    msg.set_content("\n".join(lines))
    if photo:
        filename, mime, data = photo
        maintype, _, subtype = (mime if "/" in mime else "application/octet-stream").partition("/")
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[:80] or "photo.jpg"
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=safe_name)
    return msg


def send_email(msg):
    if DRY_RUN:
        print("----- DRY RUN EMAIL -----", file=sys.stderr)
        print(msg.as_string()[:4000], file=sys.stderr)
        return
    if not (SMTP_HOST and LEAD_TO):
        raise RuntimeError("FCA_SMTP_HOST and FCA_LEAD_TO must be set")
    ctx = ssl.create_default_context()
    if SMTP_SSL:
        server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=20)
    else:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20)
        server.starttls(context=ctx)
    try:
        if SMTP_USER:
            server.login(SMTP_USER, SMTP_PASS)
        server.send_message(msg)
    finally:
        server.quit()


def save_lead(lead, photo):
    os.makedirs(DATA_DIR, exist_ok=True)
    if photo:
        photos = os.path.join(DATA_DIR, "photos")
        os.makedirs(photos, exist_ok=True)
        ext = os.path.splitext(photo[0])[1].lower()
        ext = ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext or "") else ".img"
        path = os.path.join(photos, lead["id"] + ext)
        with open(path, "wb") as f:
            f.write(photo[2])
        lead = dict(lead, photo_file=path)
    with open(os.path.join(DATA_DIR, "leads.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(lead, ensure_ascii=False) + "\n")


class Handler(BaseHTTPRequestHandler):
    server_version = "fca-estimate"

    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.client_ip(), fmt % args))

    def client_ip(self):
        # nginx sets X-Real-IP; the server only listens on localhost.
        return self.headers.get("X-Real-IP") or self.client_address[0]

    def do_GET(self):
        if self.path.rstrip("/") == "/api/health":
            return self._json(200, {"ok": True})
        self._json(404, {"ok": False})

    def do_POST(self):
        if self.path.split("?")[0].rstrip("/") != "/api/estimate":
            return self._json(404, {"ok": False})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._json(413, {"ok": False, "error": "That request is too large. Please use a smaller photo, or text it to us."})
        body = self.rfile.read(length)
        try:
            raw, photo = parse_form(self.headers.get("Content-Type", ""), body)
        except Exception:
            return self._json(400, {"ok": False})

        lead = {k: clean(raw.get(k), n) for k, n in FIELDS.items()}
        if lead.pop("website"):                      # spam trap filled: pretend success
            return self._json(200, {"ok": True})
        if rate_limited(self.client_ip()):
            return self._json(429, {"ok": False, "error": "We got several requests from you already. Please call or text (904) 418-0831."})
        if not lead["name"]:
            return self._json(400, {"ok": False, "error": "Please add your name."})
        if len(re.sub(r"\D", "", lead["phone"])) < 10:
            return self._json(400, {"ok": False, "error": "Please add a phone number we can call or text."})
        if lead["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", lead["email"]):
            lead["email"] = ""
        if lead["service"] not in SERVICES:
            lead["service"] = "Other"
        if photo and (len(photo[2]) > MAX_PHOTO or not photo[1].startswith("image/")):
            photo = None

        lead["id"] = uuid.uuid4().hex[:12]
        lead["received"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

        try:
            save_lead(lead, photo)
        except Exception as exc:
            sys.stderr.write(f"save failed: {exc}\n")
        try:
            send_email(build_email(lead, photo))
        except Exception as exc:
            # The lead is still saved in leads.jsonl. Answer with an error so
            # the page offers the visitor the text-message fallback as well.
            sys.stderr.write(f"email failed for {lead['id']}: {exc}\n")
            return self._json(502, {"ok": False})
        self._json(200, {"ok": True, "id": lead["id"]})


def main():
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    sys.stderr.write(f"fca-estimate listening on {HOST}:{PORT} (dry run: {DRY_RUN})\n")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
