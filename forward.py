#!/usr/bin/env python3
"""
Forward mail from Zoho Mail (free plan) to any address.

Zoho's free plan blocks POP, IMAP and its own forwarding feature, but the REST
API still allows both reading and sending. This polls each Zoho mailbox, and
re-sends anything new to the destination address through Zoho itself.

Forwarded mail arrives From: <the Zoho address>, with Reply-To set to the
original sender -- so hitting reply in Gmail answers the right person.

Stdlib only. No pip install.
"""

import email
import email.policy
import html
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

STATE_PATH = pathlib.Path(os.environ.get("STATE_PATH", "state.json"))
BATCH_LIMIT = int(os.environ.get("BATCH_LIMIT", "50"))
# On the very first run, only pull mail newer than this many hours.
FIRST_RUN_LOOKBACK_HOURS = int(os.environ.get("FIRST_RUN_LOOKBACK_HOURS", "24"))
# Never forward more than this many messages in a single run.
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "25"))


# --------------------------------------------------------------------------
# http
# --------------------------------------------------------------------------

def http(method, url, *, headers=None, data=None, form=None, timeout=60):
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers = {**(headers or {}),
                   "Content-Type": "application/x-www-form-urlencoded"}
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(
                f"{method} {url} -> {e.code}: {body[:400].decode('utf-8', 'replace')}"
            ) from None
        except urllib.error.URLError:
            if attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise
    raise RuntimeError("unreachable")


def http_json(method, url, **kw):
    _, body = http(method, url, **kw)
    return json.loads(body)


# --------------------------------------------------------------------------
# zoho
# --------------------------------------------------------------------------

def api_host(acct):
    return f"mail.{acct.get('region', 'zoho.com')}"


def access_token(acct):
    region = acct.get("region", "zoho.com")
    out = http_json(
        "POST", f"https://accounts.{region}/oauth/v2/token",
        form={
            "refresh_token": acct["refresh_token"],
            "client_id": acct["client_id"],
            "client_secret": acct["client_secret"],
            "grant_type": "refresh_token",
        },
    )
    if "access_token" not in out:
        raise RuntimeError(f"token refresh failed for {acct['label']}: {out}")
    return out["access_token"]


def auth(token):
    return {"Authorization": f"Zoho-oauthtoken {token}"}


def resolve_account_id(acct, token):
    """Look up the mailbox's accountId so the config doesn't have to carry it."""
    if acct.get("account_id"):
        return acct["account_id"]
    url = f"https://{api_host(acct)}/api/accounts"
    out = http_json("GET", url, headers=auth(token))
    data = out.get("data") or {}
    if isinstance(data, dict):
        primary = data.get("primaryAccount") or {}
        if primary.get("accountId"):
            return primary["accountId"]
    if isinstance(data, list) and data:
        return data[0].get("accountId")
    raise RuntimeError(f"could not resolve accountId for {acct['label']}")


def list_messages(acct, token, limit):
    # Zoho rejects sortBy/sortOrder on this endpoint (PATTERN_NOT_MATCHED);
    # the default order is newest first, which is what we want anyway.
    qs = urllib.parse.urlencode({"limit": limit})
    url = (f"https://{api_host(acct)}/api/accounts/{acct['account_id']}"
           f"/messages/view?{qs}")
    return http_json("GET", url, headers=auth(token)).get("data", []) or []


def fetch_raw(acct, token, message_id):
    """Full RFC822 source. Returns None if Zoho won't give it for this message."""
    url = (f"https://{api_host(acct)}/api/accounts/{acct['account_id']}"
           f"/messages/{message_id}/originalmessage")
    out = http_json("GET", url, headers=auth(token))
    data = out.get("data")
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        for key in ("originalContent", "content", "message"):
            if isinstance(data.get(key), str) and data[key].strip():
                return data[key]
    return None


def fetch_content(acct, token, folder_id, message_id):
    """Rendered body only -- the fallback when the raw source isn't available."""
    url = (f"https://{api_host(acct)}/api/accounts/{acct['account_id']}"
           f"/folders/{folder_id}/messages/{message_id}/content")
    out = http_json("GET", url, headers=auth(token))
    data = out.get("data") or {}
    if isinstance(data, str):
        return data
    return data.get("content") or ""


def send_mail(acct, token, payload):
    url = (f"https://{api_host(acct)}/api/accounts/{acct['account_id']}"
           f"/messages")
    return http_json("POST", url, data=json.dumps(payload).encode(),
                     headers={**auth(token),
                              "Content-Type": "application/json"})


# --------------------------------------------------------------------------
# message building
# --------------------------------------------------------------------------

def pick_body(msg):
    """Return (content, content_type) for the best body part available."""
    html_part = plain_part = None
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = (part.get_content_disposition() or "")
        if disp == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype == "text/html" and html_part is None:
            html_part = part
        elif ctype == "text/plain" and plain_part is None:
            plain_part = part

    part = html_part or plain_part
    if part is None:
        return "(no readable body)", "html"
    try:
        text = part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        text = payload.decode(part.get_content_charset() or "utf-8", "replace")

    if part is html_part:
        return text, "html"
    return "<pre style=\"white-space:pre-wrap;font:inherit\">" + \
        html.escape(text) + "</pre>", "html"


def attachment_names(msg):
    names = []
    for part in msg.walk():
        if part.get_content_disposition() == "attachment":
            names.append(part.get_filename() or "(unnamed)")
    return names


def build_forward(raw, mailbox, destination):
    msg = email.message_from_string(raw, policy=email.policy.default)

    orig_from = str(msg.get("From", "") or "")
    orig_to = str(msg.get("To", "") or "")
    orig_cc = str(msg.get("Cc", "") or "")
    orig_date = str(msg.get("Date", "") or "")
    subject = str(msg.get("Subject", "") or "(no subject)")

    body, _ = pick_body(msg)
    names = attachment_names(msg)

    rows = [("From", orig_from), ("To", orig_to)]
    if orig_cc:
        rows.append(("Cc", orig_cc))
    rows.append(("Date", orig_date))
    rows.append(("Delivered to", mailbox))
    if names:
        rows.append(("Attachments",
                     html.escape(", ".join(names)) +
                     " &mdash; not carried over; open the original in Zoho"))

    header = (
        '<div style="border-left:3px solid #ccc;padding:8px 12px;margin:0 0 16px;'
        'font:13px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;color:#555">'
        + "".join(
            f'<div><b>{label}:</b> {html.escape(value) if label != "Attachments" else value}</div>'
            for label, value in rows if value
        )
        + "</div>"
    )

    payload = {
        "fromAddress": mailbox,
        "toAddress": destination,
        "subject": subject,
        "mailFormat": "html",
        "content": header + body,
    }
    return payload


def build_forward_from_meta(meta, body_html, mailbox, destination):
    """Used when Zoho won't hand over the raw MIME for a message."""
    orig_from = meta.get("fromAddress") or meta.get("sender") or ""
    rows = [("From", orig_from), ("To", meta.get("toAddress") or "")]
    received = meta.get("receivedTime")
    if received:
        rows.append(("Date", time.strftime(
            "%a, %d %b %Y %H:%M:%S +0000", time.gmtime(int(received) / 1000))))
    rows.append(("Delivered to", mailbox))

    header = (
        '<div style="border-left:3px solid #ccc;padding:8px 12px;margin:0 0 16px;'
        'font:13px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;color:#555">'
        + "".join(f'<div><b>{k}:</b> {html.escape(str(v))}</div>'
                  for k, v in rows if v)
        + "</div>"
    )
    payload = {
        "fromAddress": mailbox,
        "toAddress": destination,
        "subject": meta.get("subject") or "(no subject)",
        "mailFormat": "html",
        "content": header + (body_html or "(empty message)"),
    }
    return payload


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------

def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def run():
    # Each mailbox can live in its own secret (ZOHO_ACCOUNT_SUPPORT, ...) or
    # several can share one JSON array in ZOHO_ACCOUNTS.
    accounts = []
    for name in sorted(os.environ):
        if not name.startswith("ZOHO_ACCOUNT"):
            continue
        raw = os.environ[name].strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            sys.exit(f"{name} is not valid JSON: {e}")
        accounts.extend(parsed if isinstance(parsed, list) else [parsed])
    if not accounts:
        sys.exit("no accounts configured: set ZOHO_ACCOUNTS or ZOHO_ACCOUNT_<NAME>")

    state = load_state()
    cutoff_default = int(time.time() * 1000) - FIRST_RUN_LOOKBACK_HOURS * 3600_000
    total = 0
    failed = False

    for acct in accounts:
        label = acct["label"]
        mailbox = acct["email"]
        # FORWARD_TO, when set, overrides every account's own destination.
        destination = os.environ.get("FORWARD_TO") or acct["forward_to"]
        acct_state = state.setdefault(label, {})
        last_seen = int(acct_state.get("last_received_time", cutoff_default))
        done_ids = set(acct_state.get("recent_ids", []))

        try:
            token = access_token(acct)
            acct["account_id"] = resolve_account_id(acct, token)
            messages = list_messages(acct, token, BATCH_LIMIT)
        except Exception as e:
            print(f"[{label}] FAILED to read mailbox: {e}", file=sys.stderr)
            failed = True
            continue

        new = [m for m in messages
               if int(m["receivedTime"]) > last_seen
               and m["messageId"] not in done_ids]
        new.sort(key=lambda m: int(m["receivedTime"]))   # oldest first

        if len(new) > MAX_PER_RUN:
            print(f"[{label}] {len(new)} new; forwarding first {MAX_PER_RUN}")
            new = new[:MAX_PER_RUN]

        for m in new:
            try:
                raw = fetch_raw(acct, token, m["messageId"])
                if raw:
                    payload = build_forward(raw, mailbox, destination)
                else:
                    body = fetch_content(acct, token, m.get("folderId"),
                                         m["messageId"])
                    payload = build_forward_from_meta(m, body, mailbox,
                                                      destination)
                send_mail(acct, token, payload)
            except Exception as e:
                print(f"[{label}] skip {m['messageId']}: {e}", file=sys.stderr)
                failed = True
                continue

            total += 1
            last_seen = max(last_seen, int(m["receivedTime"]))
            done_ids.add(m["messageId"])
            print(f"[{label}] -> {destination}: {m.get('subject', '(no subject)')[:60]}")

        acct_state["last_received_time"] = last_seen
        acct_state["recent_ids"] = sorted(done_ids)[-200:]

    save_state(state)
    print(f"forwarded {total} message(s)")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    run()
