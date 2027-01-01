"""An explicit Pulse action in Work. No prompt, delivery or wake to the Bot Chat."""
from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path


# A review from another host process (including a restart) is stale. The
# durable reservation is independent of this transient review binding.
_REVIEW = secrets.token_hex(32)


def _stamp(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _prompt(card):
    look = card.get("look") or {}
    if (card.get("done_at") or card.get("dismissed_at") or card.get("kind") == "proposal"
            or look.get("reminder")):
        return ""
    # Only Ask replaces Do it. Open and share/copy drafts never authorize a turn.
    ask = next((a for a in look.get("actions", []) if isinstance(a, dict) and a.get("does") == "ask"), None)
    reminder = card.get("news") or card.get("title")
    if ask:
        words = ask.get("say")
        if not isinstance(words, str) or not words.strip():
            return ""
    elif card["kind"] in ("noticed", "followup") and reminder:
        topic = "promise" if card["kind"] == "followup" else card.get("topic")
        lead = "Pulse brought this up"
        if "kanban_task" in card:
            lead = "Pulse reminded me"
            task = card["kanban_task"]
            step = (f"It came up in the work on Kanban task {task}. Check the task on the board, and if it's stuck, get it going again."
                    if task else "It came up in the work on a Kanban task. Find the task on the board, and if it's stuck, get it going again.")
        elif topic in ("promise", "commitment", "reminder", "intention", "follow-up", "next"):
            lead = "Pulse reminded me"
            step = "Go ahead with it now." if topic == "promise" else "Let's take care of it now."
        else:
            step = {"date": "Help me get ready for it.", "deadline": "Help me take care of it before then.",
                    "watch": "Where does that stand now?", "interest": "Tell me more."}.get(topic, "Let's look into it.")
        words = f"{lead}: {reminder}\n\n{step}"
    else:
        return ""
    if card.get("chat_id") and "kanban_task" not in card:
        source = (card["profile"] + "/" if card.get("profile") else "") + card["chat_id"]
        where = f'my chat “{card["chat_title"]}”' if card.get("chat_title") else "another chat of mine"
        words += f"\n\nThis came up in {where} (session {source}). Look there if you need more of what was said."
    return words


def offer(card, profile):
    text = _prompt(card)
    if not text:
        return None
    target = card.get("profile") or profile
    # Exclude volatile fields such as seen_at. Recompute from the feed on both reads.
    revision = _stamp(profile, target, text, [card.get(k) for k in (
        "id", "kind", "created_at", "updated_at", "item_id", "subject", "chat_id",
        "message_id", "title", "news", "back_acted_at")], (card.get("look") or {}).get("actions"))
    return {"profile": target, "revision": revision}


def prepare(source, card, profile, body):
    """Only the server's current entry can supply a prompt or work identity."""
    spec = offer(card, source)
    if not spec or spec != {"profile": profile, "revision": body.get("revision")}:
        return None
    return dict(key="pulse-task:" + _stamp(source, card["id"], card["created_at"]),
                revision=spec["revision"], text=_prompt(card), title="Pulse · " + (card["title"] or card["news"])[:70],
                card=card["id"], profile=profile, source=source, chat=card.get("chat_id") or "")


def run(home, tool, task, confirm):
    """Review first. Only the confirmed fingerprint can reserve one work row."""
    home = Path(home)
    if not task or task["profile"] != tool.work_broker.profile_of(home):
        return {"ok": False, "error": "changed"}
    bot = tool._bot_chat_of(home)
    if not bot:
        return {"ok": False, "error": "missing_bot"}
    store = tool.work_store.Store(home)
    policy = store.policy(raise_unreadable=True)
    if tool.policy(home) == "off" or policy == "off":
        return {"ok": False, "error": "off"}
    # Show the same approval instruction that will accompany the request.
    # No coordinator instruction counts as the user's approval.
    rule = tool.APPROVAL_RULES[tool.workstream_rule(home)].format(bot=tool._bot_name(home))
    prompt = task["text"] + ("\n" + rule if rule else "")
    model = store.workstream_model()
    token = _stamp(_REVIEW, str(home.resolve()), bot, task, prompt, model, policy, store.max_running())
    key = task["key"]

    def existing():
        work = store.get(store.get_meta(key))
        if not work or work.requested_by.get("by") != "pulse" or work.requested_by.get("bot_chat") != bot:
            return {"ok": False, "error": "changed"}
        return {"ref": work.ref, "status": work.status, "existing": True}

    if store.get_meta(key):
        return existing()
    if confirm is None:
        return {"confirm": token, "text": prompt, "profile": task["profile"]}
    if confirm != token:
        return {"ok": False, "error": "changed"}
    if tool.work_broker.unavailable_reason():
        return {"ok": False, "error": "unavailable"}
    broker = tool.work_broker.Broker(home)
    # The coordinator is deliberately empty. Like a standalone job this reports in
    # Work only. It counts toward capacity, with no automatic restart or handoff.
    work = store.add("workstream", title=task["title"], goal=task["text"], pulse_key=key,
                     requested_by=dict(by="pulse", card=task["card"], source=task["source"],
                                       chat=task["chat"], bot_chat=bot),
                     executor={"bot": task["profile"]}, reply_to={"to": "user"},
                     running_limit=store.max_running())
    if work is None:
        return existing() if store.get_meta(key) else {"ok": False, "error": "busy"}
    # Never release the reservation after an ambiguous RPC, even across restart.
    def created(sid):
        if sid in (bot, task["chat"]) or not store.update(work.ref, session_id=sid, only_if=("starting",)):
            raise ValueError("The task no longer has a separate session")

    try:
        store.update(work.ref, host=tool._host_stamp())
        broker.start(title=work.title, prompt=prompt, idempotency_key=work.idempotency_key,
                     created=created, model=model, separate_from=(bot, task["chat"]))
    except Exception:
        store.update(work.ref, only_if=("starting",), status="failed",
                     error="Pulse could not confirm the start. Check the task before doing it again.")
        return existing()
    store.update(work.ref, only_if=("starting",), status="running")
    return {"ref": work.ref, "status": store.get(work.ref).status, "existing": False}
