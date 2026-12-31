"""One explicitly invited, service-hosted Teams participant per Conduit host.

The remote call is never a recording. Only a provider-confirmed state is
called established. An uncertain POST is never replayed; the administrator
can use the registered bot callback and the Teams roster to reconcile it.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

GUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
ROOM = re.compile(r"[0-9]{7,20}")
FREE = {"idle", "left", "rejected", "ended", "absence_attested"}
STATES = {"established": "active", "establishing": "requested", "incoming": "requested",
          "ringing": "requested", "connecting": "requested", "hold": "on_hold",
          "transferring": "unknown", "transferAccepted": "unknown", "redirecting": "unknown",
          "terminating": "leaving", "terminated": "ended"}
NO_MEDIA = "presence_only"


class Refusal(Exception):
    def __init__(self, detail, status=400):
        super().__init__(detail)
        self.status = status


@dataclass(frozen=True)
class Config:
    tenant: str
    app: str
    secret: str = field(repr=False)
    callback: str

    @classmethod
    def load(cls, env):
        if env.get("CONDUIT_TEAMS_MEETING_ENABLED") != "1":
            return None
        fields = [env.get("CONDUIT_TEAMS_" + key, "") for key in
                  ("TENANT_ID", "CLIENT_ID", "CLIENT_SECRET", "CALLBACK_URL")]
        tenant, app, secret, callback = fields
        try:
            p = urlsplit(callback)
            valid = (p.scheme == "https" and p.hostname and not p.username and not p.password
                     and p.port in (None, 443) and not p.query and not p.fragment)
        except ValueError:
            valid = False
        if not (valid and GUID.fullmatch(tenant) and GUID.fullmatch(app) and secret):
            raise Refusal("Teams bot setup is incomplete on this host.", 503)
        return cls(tenant.lower(), app.lower(), secret, callback)


def exchange(host, method, path, body, headers):
    # No redirections, ambient proxy credentials, cookies, or caller-controlled
    # destinations. Reading the provider's error text can leak meeting secrets.
    with closing(http.client.HTTPSConnection(host, timeout=8)) as connection:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status >= 300:
            return response.status, {}
        data = response.read(262145)
        if len(data) > 262144:
            raise ValueError("Large provider response")
        return response.status, json.loads(data) if data else {}


class Graph:
    def __init__(self, cfg, request=None):
        self.cfg, self.request = cfg, request or exchange

    def token(self):
        body = urlencode({"client_id": self.cfg.app, "client_secret": self.cfg.secret,
                          "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"})
        try:
            status, data = self.request("login.microsoftonline.com", "POST",
                "/" + self.cfg.tenant + "/oauth2/v2.0/token", body,
                {"Content-Type": "application/x-www-form-urlencoded"})
            token = data.get("access_token") if isinstance(data, dict) else None
            if status != 200 or not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
                raise ValueError
            return token
        except (ValueError, OSError, http.client.HTTPException):
            raise Refusal("The registered Teams bot could not sign in. No call action was sent.", 503) from None

    def call(self, token, method, call_id="", payload=None):
        return self.request("graph.microsoft.com", method,
            "/v1.0/communications/calls" + ("/" + quote(call_id, safe="") if call_id else ""),
            json.dumps(payload) if payload is not None else None,
            {"Authorization": "Bearer " + token, "Content-Type": "application/json"})

    def join(self, token, room, passcode):
        # The organization's registered bot identity supplies its roster name;
        # no device stream, pre-fetched sound, call recording, calendar access,
        # invitation to another person, or transcription operation is requested.
        return self.call(token, "POST", payload={"@odata.type": "#microsoft.graph.call",
            "callbackUri": self.cfg.callback, "requestedModalities": ["audio"],
            "mediaConfig": {"@odata.type": "#microsoft.graph.serviceHostedMediaConfig"},
            "meetingInfo": {"@odata.type": "#microsoft.graph.joinMeetingIdMeetingInfo",
                            "joinMeetingId": room, "passcode": passcode or None},
            "tenantId": self.cfg.tenant})


class Meeting:
    def __init__(self, root: Path, cfg: Config, graph=None):
        self.root, self.cfg, self.graph = root, cfg, graph or Graph(cfg)

    def conn(self):
        # Host-scoped across windows, dashboard processes, and restarts.
        path = self.root / "conduit-teams-participant.sqlite"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        db = sqlite3.connect(path, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE IF NOT EXISTS current (slot INTEGER PRIMARY KEY CHECK (slot=1), rev TEXT, "
                   "identity TEXT, state TEXT, target TEXT, call_id TEXT, checked INTEGER)")
        db.execute("INSERT OR IGNORE INTO current VALUES(1,?,'','idle','','',0)", (uuid4().hex,))
        db.commit()
        return db

    def raw(self):
        with closing(self.conn()) as db:
            return dict(db.execute("SELECT * FROM current WHERE slot=1").fetchone())

    def public(self, row):
        match = not row["identity"] or row["identity"] == self.cfg.tenant + "/" + self.cfg.app
        state = row["state"]
        pending = state == "leave_pending" and time.time() - row["checked"] < 60
        manage = bool(match and row["call_id"] and state not in FREE and not pending)
        if state == "submitting" and time.time() - row["checked"] >= 60:
            state = "unknown"
        if state == "leave_pending" and not pending:
            state = "unknown"
        return {"enabled": True, "provider": "teams", "mode": NO_MEDIA, "state": state if match else ("idle" if state in FREE else "config_changed"),
                "expected": "/".join((self.cfg.tenant, self.cfg.app, row["rev"])), "tenant": self.cfg.tenant,
                "app": self.cfg.app, "target": row["target"] if match else "", "checked": row["checked"],
                "can_reconcile": bool(match and state == "unknown" and row["target"] and not row["call_id"]),
                "can_join": row["state"] in FREE, "can_manage": manage, "can_leave": manage and row["state"] != "leave_pending"}

    def change(self, rev, state, target, call_id):
        next_rev = uuid4().hex
        if state in FREE:
            target, call_id = "", ""  # a settled receipt no longer needs either identifier
        with closing(self.conn()) as db, db:
            count = db.execute("UPDATE current SET rev=?,identity=?,state=?,target=?,call_id=?,checked=? "
                               "WHERE slot=1 AND rev=?", (next_rev, self.cfg.tenant+"/"+self.cfg.app,
                               state, target, call_id, int(time.time()), rev)).rowcount
        if count != 1:
            raise Refusal("The meeting changed. Refresh before choosing again.", 409)
        return next_rev

    def run(self, action, body):
        row = self.raw()
        if action == "status":
            return self.public(row)
        if not isinstance(body, dict) or body.get("expected") != self.public(row)["expected"]:
            raise Refusal("The meeting changed. Refresh before choosing again.", 409)
        if action == "join":
            room, pwd = body.get("meeting_id"), body.get("passcode", "")
            if (set(body) - {"expected", "provider", "meeting_id", "passcode", "consent", "mode"} or
                body.get("provider") != "teams" or body.get("consent") is not True or body.get("mode") != NO_MEDIA or
                not isinstance(room, str) or not ROOM.fullmatch(room) or not isinstance(pwd, str)
                or len(pwd) > 64 or (pwd and not re.fullmatch(r"[A-Za-z0-9]+", pwd))):
                raise Refusal("Review a Teams meeting ID and confirm presence only. Recording is not supported.")
            if row["state"] not in FREE:
                raise Refusal("A meeting is already pending or active.", 409)
            token = self.graph.token()  # no side effect when credentials fail
            rev = self.change(row["rev"], "submitting", room, "")
            try:
                status, data = self.graph.join(token, room, pwd)
                call_id = data.get("id") if isinstance(data, dict) else None
                if status == 201 and isinstance(call_id, str) and GUID.fullmatch(call_id):
                    # 201 means accepted. Active requires an actual established state.
                    state = STATES.get(str(data.get("state", "")), "requested")
                    if not self.matches(data, room):
                        state, call_id = "unknown", ""
                    self.change(rev, state, room, call_id)
                elif status in (400, 401, 403, 404, 422):
                    self.change(rev, "rejected", room, "")
                else:
                    self.change(rev, "unknown", room, "")
            except (ValueError, OSError, http.client.HTTPException):
                self.change(rev, "unknown", room, "")
        elif action == "reconcile":
            # This forgets an ambiguous local receipt only. It does not claim
            # that Microsoft ended a call, nor cause a provider-side action.
            if (set(body) != {"expected", "meeting_id", "verified_absent"} or
                body.get("verified_absent") is not True or body.get("meeting_id") != row["target"]):
                raise Refusal("Check the organizer's roster and callback before clearing this receipt.")
            if not self.public(row)["can_reconcile"]:
                raise Refusal("This receipt cannot be reconciled here.", 409)
            self.change(row["rev"], "absence_attested", "", "")
        elif action in ("refresh", "leave"):
            if set(body) != {"expected"}:
                raise Refusal("Unexpected meeting fields.")
            if not self.public(row)["can_leave" if action == "leave" else "can_manage"]:
                raise Refusal("There is no known call leg for this bot to manage.", 409)
            token = self.graph.token()
            cid, room = row["call_id"], row["target"]
            # Fence against an in-flight refresh overwriting a confirmed leave.
            rev = self.change(row["rev"], "leave_pending", room, cid) if action == "leave" else row["rev"]
            try:
                status, data = self.graph.call(token, "DELETE" if action == "leave" else "GET", cid)
                if action == "leave":
                    state = "left" if status == 204 else "unknown"
                elif status == 200 and isinstance(data, dict) and (data.get("id") != cid or not self.matches(data, room)):
                    cid, state = "", "unknown"
                elif status == 404:
                    # This credential cannot see the resource. That is not
                    # proof the bot left; don't offer DELETE against it.
                    state, cid = "unknown", ""
                else:
                    state = (STATES.get(str(data.get("state", "")), "unknown") if status == 200
                             and isinstance(data, dict) and data.get("id") == cid and self.matches(data, room) else "unknown")
            except (ValueError, OSError, http.client.HTTPException):
                state = "unknown"
            self.change(rev, state, room, cid)
        else:
            raise Refusal("Unsupported meeting action.")
        return self.public(self.raw())

    def matches(self, data, room):
        info = data.get("meetingInfo")
        return (("tenantId" not in data or data["tenantId"] == self.cfg.tenant)
                and (info is None or isinstance(info, dict) and ("joinMeetingId" not in info or info["joinMeetingId"] == room)))
