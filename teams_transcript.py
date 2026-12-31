"""Explicit one-transcript Graph download. Not a recorder or a meeting crawler."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import re
import secrets
import time
import threading
from collections import OrderedDict
from contextlib import closing
from urllib.parse import quote, urlencode

LIMIT = 1_000_000  # Desktop meeting-review's documented import byte cap.
GUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
OPAQUE = re.compile(r"[A-Za-z0-9_+/=:@*-]{1,1500}")
ALIAS = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_KEY = secrets.token_bytes(32)  # Never reused across host process lifetimes.
_refs = OrderedDict()
_refs_lock = threading.Lock()


def _reference(prefix, identity):
    # Opaque random references, never raw IDs or reversible ID-derived tokens.
    # Process-local bounded cache, stable until reconfiguration/restart/eviction.
    # Scope equality uses a keyed, ephemeral digest. In particular, do not
    # retain the raw tuple (it contains rotated credentials and provider IDs).
    # The reference itself remains an independently random value.
    scope_key = hmac.new(_KEY, b"reference-scope:" + json.dumps(identity).encode(),
                         hashlib.sha256).digest()
    with _refs_lock:
        key = (prefix, scope_key)
        if key not in _refs:
            _refs[key] = prefix + secrets.token_hex(16)
        _refs.move_to_end(key)
        while len(_refs) > 256:
            _refs.popitem(last=False)
        return _refs[key]


class Refusal(Exception):
    def __init__(self, detail, status=400):
        super().__init__(detail)
        self.status = status


class Config:
    def __init__(self, env):
        self.tenant = env.get("CONDUIT_TEAMS_TRANSCRIPT_TENANT_ID", "")
        self.app = env.get("CONDUIT_TEAMS_TRANSCRIPT_CLIENT_ID", "")
        self.secret = env.get("CONDUIT_TEAMS_TRANSCRIPT_CLIENT_SECRET", "")
        if not (GUID.fullmatch(self.tenant) and GUID.fullmatch(self.app) and self.secret):
            raise Refusal("The transcript-only integration is not configured.", 503)
        # Separate explicit app registration: no joining credential fallback.
        if self.app.lower() == env.get("CONDUIT_TEAMS_CLIENT_ID", "").lower():
            raise Refusal("Use a separate, meeting-consented transcript application.", 503)
        try:
            raw = env.get("CONDUIT_TEAMS_TRANSCRIPT_ALLOWED", "")
            if len(raw) > 65536:
                raise ValueError
            data = json.loads(raw)
            if not isinstance(data, list) or not (1 <= len(data) <= 20):
                raise ValueError
            self.allowed = {}
            for item in data:
                if not isinstance(item, dict) or set(item) != {"alias", "organizer", "meeting", "transcript"}:
                    raise ValueError
                a, o, m, t = (item[k] for k in ("alias", "organizer", "meeting", "transcript"))
                if not (isinstance(a, str) and ALIAS.fullmatch(a) and a not in self.allowed and
                        isinstance(o, str) and GUID.fullmatch(o) and isinstance(m, str) and OPAQUE.fullmatch(m) and
                        isinstance(t, str) and OPAQUE.fullmatch(t)):
                    raise ValueError
                self.allowed[a] = (o.lower(), m, t)
        except (ValueError, TypeError):
            raise Refusal("The administrator's exact meeting/transcript access list is invalid.", 503) from None

    def permit(self, alias, root, expires):
        v = [str(root), self.tenant, self.app, self.secret, alias, self.allowed[alias], expires]
        return str(expires) + "." + hmac.new(_KEY, json.dumps(v).encode(), hashlib.sha256).hexdigest()

    def receipt_refs(self, alias, root):
        organizer, meeting, transcript = self.allowed[alias]
        scope = (str(root), self.tenant, self.app, self.secret, organizer, meeting)
        return (_reference("m_", scope), _reference("t_", scope + (transcript,)))

    def choices(self, root):
        return {"enabled": True, "choices": [{"alias": a, "review": self.permit(a, root, int(time.monotonic())+300)}
                                           for a in self.allowed]}


def exchange(host, method, path, body, headers):
    # Fixed official HTTPS hosts, no redirects, no proxy, never log the payload.
    with closing(http.client.HTTPSConnection(host, timeout=8)) as c:
        c.request(method, path, body=body, headers=headers)
        reply = c.getresponse()
        if reply.status != 200:
            return reply.status, "", b""
        mime = reply.headers.get("Content-Type", "").split(";")[0].lower().strip()
        return reply.status, mime, reply.read(LIMIT + 1)


def _json(status, mime, body):
    if status != 200 or mime != "application/json" or len(body) > 262144:
        raise ValueError
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError
    return result


def check_review(config,root,args):
    if not isinstance(args, dict) or set(args) != {"alias", "review", "consent"} or args["consent"] is not True:
        raise Refusal("Select one approved transcript and explicitly confirm consent.")
    alias = args.get("alias")
    if not isinstance(alias, str) or alias not in config.allowed or not isinstance(args["review"], str):
        raise Refusal("This transcript is not approved for this host.", 403)
    token_format = re.fullmatch(r"([0-9]{1,15})\.[0-9a-f]{64}", args["review"])
    expires = int(token_format.group(1)) if token_format else 0
    if (expires <= time.monotonic() or expires > time.monotonic()+300 or
        not hmac.compare_digest(args["review"].encode(), config.permit(alias, root, expires).encode())):
        raise Refusal("The host or access list changed. Select and review again.", 409)
    return alias


def retrieve(config, root, args, request=None, recheck=None):
    request = request or exchange
    def authorize():
        current = recheck() if recheck else config
        return check_review(current,root,args)
    alias = authorize()
    organizer, meeting, transcript = config.allowed[alias]
    try:
        auth = _json(*request("login.microsoftonline.com", "POST",
            "/" + config.tenant + "/oauth2/v2.0/token",
            urlencode({"client_id":config.app,"client_secret":config.secret,
                       "scope":"https://graph.microsoft.com/.default","grant_type":"client_credentials"}),
            {"Content-Type":"application/x-www-form-urlencoded"}))
        token = auth.get("access_token")
        if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable():
            raise ValueError
    except (ValueError, OSError, http.client.HTTPException):
        raise Refusal("The approved transcript app could not sign in. No transcript requested.", 503) from None
    path = "/v1.0/users/" + organizer + "/onlineMeetings/" + quote(meeting, safe="") + "/transcripts/" + quote(transcript, safe="")
    def read(suffix, accept):
        try:
            reply = request("graph.microsoft.com", "GET", path + suffix, None,
                            {"Authorization":"Bearer "+token,"Accept":accept})
        except (ValueError, OSError, http.client.HTTPException):
            raise Refusal("Microsoft did not provide the transcript. No data retained.", 503) from None
        status = reply[0]
        if status in (401, 403):
            # No fallback if the organization disallows this request/attribution.
            raise Refusal("Microsoft denied this transcript or speaker attribution. Ask the organizer for an approved export.", 403)
        if status == 404:
            raise Refusal("The selected transcript is not available.", 404)
        if status != 200:
            raise Refusal("Microsoft could not return this transcript.", 503)
        return reply
    authorize()
    try:
        meta = _json(*read("", "application/json"))
        if (meta.get("id") != transcript or meta.get("meetingId") != meeting or
                ("tenantId" in meta and meta["tenantId"] != config.tenant.lower())):
            raise ValueError
        om = meta.get("meetingOrganizer")
        if om is not None:
            u = om.get("user") if isinstance(om,dict) else None
            if not isinstance(u,dict) or not isinstance(u.get("id"),str) or u["id"].lower()!=organizer:
                raise ValueError
            if "tenantId" in u and u["tenantId"]!=config.tenant.lower():
                raise ValueError
        authorize()
        status, mime, content = read("/content", "text/vtt")
        if mime != "text/vtt" or not 0 < len(content) < LIMIT:
            raise ValueError
        # Preserve UTF-8 and the original transcript exactly, even when Desktop's
        # more restrictive review parser would reject it. Never rewrite speakers.
        text = content.decode("utf-8")
        if not re.match(r"^\ufeff?WEBVTT(?:\r?\n|[ \t])", text) or "\x00" in text:
            raise ValueError
    except (ValueError, TypeError):
        raise Refusal("Microsoft did not return the exact selected WebVTT transcript in a supported format.", 422) from None
    authorize()
    fingerprint = hashlib.sha256(content).hexdigest()
    meeting_ref, transcript_ref = config.receipt_refs(alias,root)
    receipt = {"kind":"conduit.meeting-source","version":1,"provider":"microsoft_graph",
               "meeting_ref":meeting_ref,"transcript_ref":transcript_ref,"sha256":fingerprint,"bytes":len(content)}
    return {"alias":alias, "filename":"teams-"+alias+"-"+fingerprint[:12]+".vtt",
            "sha256":fingerprint, "provider":"microsoft_graph", "format":"text/vtt",
            "bytes":len(content), "webvtt":text,"source_receipt":receipt}
