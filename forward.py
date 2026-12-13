#!/usr/bin/env python3
"""
Forward mail from Zoho Mail (free plan) into Gmail.

Zoho's free plan blocks POP/IMAP and forwarding, but the REST API still works.
This polls each Zoho mailbox, pulls new messages as raw RFC822, and imports
them into Gmail with users.messages.import -- which preserves the original
From/Date/To headers instead of re-sending them as you.

Stdlib only. No pip install.
"""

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


# --------------------------------------------------------------------------
# tiny http helper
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
            # 429/5xx are worth retrying with backoff; everything else is fatal.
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
# oauth
# --------------------------------------------------------------------------

def zoho_access_token(acct):
    """acct['region'] is the Zoho accounts domain, e.g. zoho.com / zoho.eu"""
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
        raise RuntimeError(f"Zoho token refresh failed for {acct['label']}: {out}")
    return out["access_token"]


def google_access_token(cfg):
    out = http_json(
        "POST", "https://oauth2.googleapis.com/token",
        form={
            "refresh_token": cfg["refresh_token"],
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "grant_type": "refresh_token",
        },
    )
    if "access_token" not in out:
        raise RuntimeError(f"Google token refresh failed: {out}")
    return out["access_token"]


# --------------------------------------------------------------------------
# zoho
# --------------------------------------------------------------------------

def zoho_api_host(acct):
    # mail.zoho.com, mail.zoho.eu, ...
    return f"mail.{acct.get('region', 'zoho.com')}"


def list_messages(acct, token, limit):
    host = zoho_api_host(acct)
    qs = urllib.parse.urlencode({
        "limit": limit,
        "sortBy": "time",
        "sortOrder": "false",   # newest first
        "includeSent": "false",
    })
    url = f"https://{host}/api/accounts/{acct['account_id']}/messages/view?{qs}"
    out = http_json("GET", url,
                    headers={"Authorization": f"Zoho-oauthtoken {token}"})
    return out.get("data", []) or []


def fetch_raw(acct, token, message_id):
    host = zoho_api_host(acct)
    url = (f"https://{host}/api/accounts/{acct['account_id']}"
           f"/messages/{message_id}/originalmessage")
    out = http_json("GET", url,
                    headers={"Authorization": f"Zoho-oauthtoken {token}"})
    raw = (out.get("data") or {}).get("originalContent")
    if not raw:
        raise RuntimeError(f"no originalContent for message {message_id}")
    return raw.encode("utf-8", "replace")


# --------------------------------------------------------------------------
# gmail
# --------------------------------------------------------------------------

def gmail_import(token, raw_bytes, label_ids):
    qs = urllib.parse.urlencode({
        "uploadType": "media",
        "internalDateSource": "dateHeader",
        "neverMarkSpam": "true",
        "processForCalendar": "false",
    })
    url = f"https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/import?{qs}"
    status, body = http("POST", url, data=raw_bytes, headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "message/rfc822",
    })
    msg = json.loads(body)
    if label_ids:
        apply_labels(token, msg["id"], label_ids)
    return msg["id"]


def apply_labels(token, msg_id, label_ids):
    url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_id}/modify"
    http("POST", url,
         data=json.dumps({"addLabelIds": label_ids}).encode(),
         headers={"Authorization": f"Bearer {token}",
                  "Content-Type": "application/json"})


def ensure_label(token, name):
    """Return the Gmail label id for `name`, creating it if needed."""
    out = http_json("GET", "https://gmail.googleapis.com/gmail/v1/users/me/labels",
                    headers={"Authorization": f"Bearer {token}"})
    for lbl in out.get("labels", []):
        if lbl["name"].lower() == name.lower():
            return lbl["id"]
    out = http_json(
        "POST", "https://gmail.googleapis.com/gmail/v1/users/me/labels",
        data=json.dumps({
            "name": name,
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
        }).encode(),
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json"},
    )
    return out["id"]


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
    try:
        zoho_accounts = json.loads(os.environ["ZOHO_ACCOUNTS"])
        gmail_cfg = json.loads(os.environ["GMAIL_CONFIG"])
    except KeyError as e:
        sys.exit(f"missing env var: {e}")

    gtoken = google_access_token(gmail_cfg)
    state = load_state()
    cutoff_default = int(time.time() * 1000) - FIRST_RUN_LOOKBACK_HOURS * 3600_000
    total = 0
    failed = False

    for acct in zoho_accounts:
        label = acct["label"]
        acct_state = state.setdefault(label, {})
        last_seen = int(acct_state.get("last_received_time", cutoff_default))
        done_ids = set(acct_state.get("recent_ids", []))

        try:
            ztoken = zoho_access_token(acct)
            messages = list_messages(acct, ztoken, BATCH_LIMIT)
        except Exception as e:
            print(f"[{label}] FAILED to read mailbox: {e}", file=sys.stderr)
            failed = True
            continue

        label_id = None
        if acct.get("gmail_label"):
            label_id = ensure_label(gtoken, acct["gmail_label"])

        # oldest first, so a crash mid-batch leaves a sane high-water mark
        new = [m for m in messages
               if int(m["receivedTime"]) > last_seen
               and m["messageId"] not in done_ids]
        new.sort(key=lambda m: int(m["receivedTime"]))

        for m in new:
            try:
                raw = fetch_raw(acct, ztoken, m["messageId"])
                gmail_import(gtoken, raw, [label_id] if label_id else [])
            except Exception as e:
                print(f"[{label}] skip {m['messageId']}: {e}", file=sys.stderr)
                failed = True
                continue

            total += 1
            last_seen = max(last_seen, int(m["receivedTime"]))
            done_ids.add(m["messageId"])
            print(f"[{label}] {m.get('subject', '(no subject)')[:70]}")

        acct_state["last_received_time"] = last_seen
        # keep a short tail of ids to guard against equal-timestamp duplicates
        acct_state["recent_ids"] = sorted(done_ids)[-200:]

    save_state(state)
    print(f"forwarded {total} message(s)")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    run()
