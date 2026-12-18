"""Connector event rules for Conduit's Edit Bot > Events: which incoming
messages (an email from a sender, a Slack message in a channel) also reach
the bot's Bot Chat, as a notice or a turn, and what happened to the ones
that matched (event_routes_store, event_routes; hermes-conduit FEATURE_MAP
"Connector events in a Bot Chat").

The rules live in the bot's profile, beside its cron choices; Hermes'
platform config is never touched. The gateway fires them, on a Hermes whose
gateway has the ``post_gateway_admission`` hook (``supported``)."""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from fastapi import HTTPException, Request, Response

from . import core

router = core.router

NO_STORE = {"Cache-Control": "no-store"}
MAX_BODY_BYTES = 16 * 1024
MAX_SAMPLE_FIELD_CHARS = 4_000
_limiter = core._MintLimiter(120, 60.0, message="Too many event rule requests; try again shortly")
# Platforms Conduit offers first in its picker; any other a gateway serves can be typed.
# "webhook" is a webhook route's deliveries, MCP event subscriptions' included.
SOURCES = ("email", "slack", "telegram", "discord", "whatsapp", "signal", "sms", "matrix", "mattermost", "teams",
           "webhook")


def _store_module() -> Any:
    return core._plugin_package_module("event_routes_store")


def supported() -> bool:
    try:
        from hermes_cli.plugins import VALID_HOOKS

        return "post_gateway_admission" in VALID_HOOKS
    except Exception:  # noqa: BLE001 - an older Hermes, or none here (tests)
        return False


def _run(action: Callable[[Any], Dict[str, Any]]) -> Dict[str, Any]:
    module = _store_module()
    try:
        return action(module.EventRoutesStore(core._calls_home()))
    except module.RuleError as exc:
        raise core.TokenError(exc.status, str(exc), code=exc.code)
    except OSError:
        raise core.TokenError(503, "The event rules can't be read or saved on this host right now")


def _refresh(store: Any) -> None:
    """Queued wakes take their turns' outcomes before the log is shown."""
    try:
        core._plugin_package_module("event_routes").refresh(store.home, store)
    except Exception:  # noqa: BLE001 — the log as it stands
        pass


def _webhook_routes() -> list:
    """The gateway's webhook routes and MCP event subscriptions that serve
    this bot's profile and start an agent run (webhook_routes.listed): what
    a webhook rule can name. Empty for a home the listener can't name."""
    try:
        routes = core._plugin_package_module("webhook_routes")
        return routes.listed(routes.profile_for(core._calls_home()))
    except Exception:  # noqa: BLE001 — a route can still be typed
        return []


def _state(store: Any) -> Dict[str, Any]:
    _refresh(store)
    return {"supported": supported(), "rules": store.rules(), "log": store.log(), "sources": list(SOURCES),
            "webhook_routes": _webhook_routes(), "supports_preview": True,
            "limits": {"rules": _store_module().MAX_RULES, "per_hour": _store_module().RATE_LIMIT}}


def list_rules() -> Dict[str, Any]:
    return _run(_state)


def add_rule(body: Any) -> Dict[str, Any]:
    def act(store: Any) -> Dict[str, Any]:
        rule = store.add(body)
        return {"rule": rule, **_state(store)}
    return _run(act)


def update_rule(rule_id: str, body: Any) -> Dict[str, Any]:
    def act(store: Any) -> Dict[str, Any]:
        rule = store.update(rule_id, body)
        return {"rule": rule, **_state(store)}
    return _run(act)


def remove_rule(rule_id: str) -> Dict[str, Any]:
    def act(store: Any) -> Dict[str, Any]:
        store.remove(rule_id)
        return _state(store)
    return _run(act)


def preview_rule(body: Any) -> Dict[str, Any]:
    """Dry-run one form against a typed sample. No admission, store writes,
    pending-receipt refresh, notification, or Bot Chat call is reachable."""
    module = _store_module()

    def act(store: Any) -> Dict[str, Any]:
        if not isinstance(body, dict) or set(body) - {"rule", "rule_id", "sample"}:
            raise module.RuleError("malformed", "Send a rule and a sample event")
        rule = module.preview_fields(body.get("rule"))
        sample = body.get("sample")
        platform = rule["source"]
        # Only fields consumed by this adapter can describe a sample. Otherwise
        # a route alone, for example, could yield a match on an empty email.
        supplied = {"headline", "text"}
        supplied.update({"route", "event_type", "action"} if platform == "webhook" else {"sender", "place"})
        if (not isinstance(sample, dict) or set(sample) - supplied
                or not any(isinstance(value, str) and value.strip() for value in sample.values())
                or any(not isinstance(value, str) or len(value) > MAX_SAMPLE_FIELD_CHARS
                       for value in sample.values())):
            raise module.RuleError("malformed", "Send a sample event with text fields")
        rule_id = body.get("rule_id")
        if rule_id is not None and (not isinstance(rule_id, str) or not rule_id):
            raise module.RuleError("malformed", "Invalid saved rule id")

        event_routes = core._plugin_package_module("event_routes")
        headline = sample.get("headline", "").strip()
        text = sample.get("text", "")
        if platform == "email" and headline:
            subject = " ".join(headline.split())
            text = f"[Subject: {subject}]\n\n{text}"
        mcp = None
        if platform == "webhook":
            route = sample.get("route", "").strip()
            origin = {"user_name": route}
            if route.startswith("mcp-"):
                # Admission uses the subscription name ahead of the payload type.
                # A dashboard sample may only consult this profile's routes.
                hooks = core._plugin_package_module("webhook_routes")
                profile = hooks.profile_for(core._calls_home())
                if profile:
                    mcp = hooks.mcp_route_event(route, profile=profile)
            facts = {"title": headline, "type": sample.get("event_type", "").strip(),
                     "action": sample.get("action", "").strip()}
        else:
            origin = {"user_name": sample.get("sender", ""), "chat_name": sample.get("place", "")}
            facts = None
            if platform == "email":
                # The email adapter supplies the address as the chat id, even
                # when the sender name is just a display name.
                address = origin["chat_name"].strip()
                if not address and "@" in origin["user_name"]:
                    address = origin["user_name"]
                origin["chat_id"] = address
            if platform != "email" and headline:
                text = f"{headline}\n{text}"
        event = event_routes.Event(platform, origin, None, text, facts=facts, mcp=mcp)

        earlier = store.rules()
        if rule_id is not None:
            index = next((i for i, saved in enumerate(earlier) if saved["id"] == rule_id), None)
            if index is None:
                raise module.RuleError("not_found", "No rule by that id", 404)
            earlier = earlier[:index]
        if not rule["enabled"]:
            return {"outcome": "off"}
        if not event_routes.matches(rule, event):
            return {"outcome": "no_match"}
        if event_routes.first_match(earlier, event) is not None:
            return {"outcome": "shadowed"}
        return {"outcome": "match"}

    return _run(act)


def _refusal(exc: core.TokenError) -> Any:
    if not exc.code:
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=NO_STORE)
    from fastapi.responses import JSONResponse

    return JSONResponse({"detail": str(exc), "code": exc.code}, status_code=exc.status, headers=NO_STORE)


async def _route(request: Request, response: Response, profile: Optional[str],
                 run: Callable[[], Dict[str, Any]]) -> Any:
    response.headers["Cache-Control"] = "no-store"
    profile = await core._conduit_route_profile_no_store(request, profile)
    try:
        return {"ok": True, **(await core._run_scoped(profile, core._limited(_limiter, profile, run)))}
    except core.TokenError as exc:
        return _refusal(exc)
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), **NO_STORE}
        raise
    except Exception as exc:
        raise core._unexpected("event-routes", exc, feature="Connector event rules")


@router.get("/event-routes")
async def get_event_routes(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    return await _route(request, response, profile, list_rules)


@router.post("/event-routes")
async def post_event_route(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    body = await core._read_json_body(request, MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: add_rule(body))


@router.post("/event-routes/preview")
async def post_event_route_preview(request: Request, response: Response, profile: Optional[str] = None) -> Any:
    body = await core._read_json_body(request, MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: preview_rule(body))


@router.patch("/event-routes/{rule_id}")
async def patch_event_route(rule_id: str, request: Request, response: Response,
                            profile: Optional[str] = None) -> Any:
    body = await core._read_json_body(request, MAX_BODY_BYTES)
    return await _route(request, response, profile, lambda: update_rule(rule_id, body))


@router.delete("/event-routes/{rule_id}")
async def delete_event_route(rule_id: str, request: Request, response: Response,
                             profile: Optional[str] = None) -> Any:
    return await _route(request, response, profile, lambda: remove_rule(rule_id))
