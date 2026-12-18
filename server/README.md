# Estimate form endpoint

The estimate form on `index.html` posts to `/api/estimate`. This folder holds the small
service that receives those requests, emails them to the crew and keeps a copy of every
request on the server. It uses only the Python standard library, so there is nothing to
install.

If the endpoint is down or not set up yet, the form falls back to its old behaviour:
it opens a pre-filled text message to (904) 418-0831, with Messenger as the second
option. No request is lost either way.

## Files

| File | What it is |
|---|---|
| `estimate_server.py` | The endpoint. Listens on 127.0.0.1:8787 behind nginx. |
| `.env.example` | Settings template. The real settings live in `/etc/fca-estimate.env`, never in Git. |
| `fca-estimate.service` | systemd unit. |
| `nginx-estimate.conf` | The two `location` blocks to add to the site's HTTPS server block. |

## Deploy on the VPS

1. Pull this branch onto the server as usual.
2. Keep this folder out of the public site. If nginx serves the repo folder directly,
   add this inside the site's server block:

       location /server/ { deny all; return 404; }

3. Install the service:

       sudo mkdir -p /opt/fca-estimate && sudo cp server/estimate_server.py /opt/fca-estimate/
       sudo cp server/.env.example /etc/fca-estimate.env && sudo chmod 600 /etc/fca-estimate.env
       sudo nano /etc/fca-estimate.env      # inbox + SMTP login; start with FCA_DRY_RUN=1
       sudo cp server/fca-estimate.service /etc/systemd/system/
       sudo systemctl daemon-reload && sudo systemctl enable --now fca-estimate

4. Add the blocks from `nginx-estimate.conf`, then `sudo nginx -t && sudo systemctl reload nginx`.
5. Check it: `curl https://floridaconcretealliance.com/api/health` should return `{"ok": true}`.
6. Send a test request from the site. With `FCA_DRY_RUN=1` the email is printed to
   `journalctl -u fca-estimate`. When it looks right, set `FCA_DRY_RUN=0` and
   `sudo systemctl restart fca-estimate`.

Every request is also saved to `/var/lib/fca-estimate/leads.jsonl` (photos beside it),
so nothing is lost if email fails.

## What it does

- Accepts the form as multipart (with one photo up to 8 MB) or urlencoded.
- Requires a name and a phone number; returns a plain-English error otherwise.
- Drops spam that fills the hidden `website` field, and allows 5 requests per IP per 10 minutes.
- Emails the request with the photo attached, with Reply-To set to the customer's email when given.
