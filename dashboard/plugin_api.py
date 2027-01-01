"""Conduit routes on the Hermes dashboard, mounted at /api/plugins/conduit_push/.

Hermes loads this file by path (manifest.json's "api"). The routes and the
tools behind them are in dashboard/api/, one module per feature, in the order
they run:

    core                  What three or more features share: errors, rate
                          limits, request bodies, the profile a request acts
                          for, and the plugin's own files
    gemini_qwen_live      Gemini Live and Qwen Live tokens, and the web search
                          their lookups use
    memory                Memory and Personality: what this host's Hermes
                          remembers, and the profile's SOUL.md
    gpt_live              GPT-Live on a ChatGPT/Codex subscription, or on this
                          host's OpenAI key
    grok_live             Grok Live: Conduit's realtime socket relayed to xAI
    speech_server         Your own speech server: its settings, its test and
                          its relay
    local_live            Local Live: a live call through the user's own voice
                          server
    local_live_read_back  Local Live on a read-back speech server
    local_live_agent      Local Live agent mode: a fast front model in front of
                          Hermes
    local_live_own_model  Local Live on a speech server whose own model answers
    local_live_omni       Local Live omni front model: direct audio soft
                          tokens, live video frames and HTTP speech synthesis
    local_live_minicpm    Local Live on a MiniCPM-o 5.5 map.realtime speech
                          server
    voice_calls           Voice transcripts and call end: a live call's turns
                          saved into its chat
    chats                 Chat takeover, where in Conduit a message was sent,
                          and predictions
    history               Chat history pages without the rows Conduit already
                          has
    session_usage         Chat usage: one chat's tokens and cost
    context_baseline      Context baseline: a new chat's context before its first
                          message
    chat_tasks            A chat's Kanban tasks: the cards it handed to the
                          board, on every board
    chat_marks            Done chats: the chats the user or their agent marked
                          done
    chat_sync             Composer drafts and starred chats synced across
                          every device signed in to this profile
    chat_unread           Unread chats: when each chat last got a row the chat
                          shows
    bots_read             Read Bot Chats and group chats: how far the user has
                          read each one, for every Conduit's unread dots
    chat_previews         Chat list previews: each chat's newest message the
                          chat shows
    new_chat              /new: tells Hermes' plugins that a chat was left for a
                          new one
    review_changes        What a self-improvement review changed in memory
                          and skills, file by file
    pairing               End-to-end encrypted notifications and pairing from
                          Conduit
    notifications         Cron and reply notifications, the chat Conduit has on
                          screen, and confirm prompts
    hermes_calls          Hermes calls you
    settings              Conduit settings Hermes may change, and preferences
                          synced across devices
    linked_rooms          Linked Rooms: your agent's choices in each room,
                          links, invites, drafts, approvals and room setup
    link_asks             Asks between linked agents: each Link's rules and
                          the asks waiting for their owner
    pulse                 Pulse settings
    phone_data            What Conduit shares: health data and the voice tools
                          that read it, location, the Shortcuts inbox,
                          calendar, reminders, Focus and phone status
    watch_memory          One-way consent for one Watch call
    watch_tools           Watch tools (wrist-down lookups for a Watch call) and
                          Watch chats
    watch_jobs            Watch jobs through the relay
    watch_audio           Watch audio: GPT-Live and Grok on a Watch call, the
                          helper's Python, the sessions and the bridge
    watch_local_live      Local Live on the Watch
    link_status           Link status: the dashboard's Conduit card
    desktop_views         Desktop views: the chats Hermes Desktop or the web
                          dashboard has open
    session_route         Session route: a chat's model pick keeps the route
                          Hermes rebuilds it on (gateway_runtime)
    bot_toolsets          A bot's Tools switches: the toolsets its runtime
                          gives it, a bundle like hermes-cli expanded
    rooms                 Room files, room pictures and the room planner
    guests                Guests: family and friends who reach your bots
                          without a Hermes of their own; invites, the list,
                          changes, revoke, and the guest lane's loop
    guest_watch_live      The sound of a guest's Live call on their Watch
    guest_live            Guests' Live calls: this host's OpenAI key, and the
                          bots an owner allows them on
    workspace             Artifacts and workspace files
    source_control        Source control: Git in a chat's folder, for the
                          coding workspace's Changes view
    terminals             Terminals: shells on the Hermes host in a chat's
                          folder, for the coding workspace
    workspace_preview     Pages from the host: a dev server on the Hermes
                          host, for the coding workspace's Browser tabs
    pages                 Pages: the HTML documents Hermes published with
                          conduit_page_publish, their versions and each page's data
    workstreams           Bot workstreams: the Work panel, and Reply, Stop,
                          Continue and Check first on a workstream, and
                          the bot's work settings (Edit Bot > Work)
    waiting               Hermes is waiting on you: every chat with an
                          approval or a question waiting, and the bot's
                          workstreams that wait on the user, for the Needs
                          you list
    live_steps            Live steps: what each running chat is doing now,
                          for the bots lists
    pets                  Pets: the line a bot said through its pet, for
                          Conduit's pet bubble
    live_work             A chat's turn running in the gateway: its step, its
                          delegate agents and the messages queued behind it
    boards                Boards: the ticks on conduit_show's checklist cards,
                          the boards agents showed in group rooms, and the
                          boards Hermes Desktop draws
    capabilities          Capabilities: the features this plugin serves, as
                          Conduit reads them
    plugin_channel        Which plugin versions this Hermes installs: the one
                          that came with the person's Conduit, or every one
    self_update           Self restart and self update
    dashboards            The dashboards of this Hermes: the plugin version each
                          one runs, so an update reaches every one
    bot_plugin            A bot's Conduit plugin: whether a profile has it on,
                          and turning it on there
    bot_pictures          Bots' pictures: a revision for each bot's picture
                          file, so Conduit reads one again once it changes
    helper_models         Helper models: the slots Hermes uses that its
                          dashboard doesn't list (Background review,
                          Group router)
    hermes_update         Update Hermes: hermes update runs in a systemd
                          scope of its own, so it outlives the dashboard
    config_unset          Clearing a Hermes speech setting: keys taken out of
                          a profile's config.yaml, which Hermes' own save
                          can't do
    media_models          Image and video generation models: the active
                          backend's models, and a pick saved where the
                          backend reads it
    pc_control            Control from Hermes: Conduit on the user's computer
                          runs a bot's conduit_user_computer actions
    plugin_catalog        The plugin catalog, built once through Hermes' own
                          functions and kept, with only the fields the apps read
    directory             The bot directory: each bot's Holds list and the
                          category policy table (who may discover what)
    desktop_plugins       The host's Hermes Desktop plugins, listed and read
                          for Conduit for desktop to run
    studio                Conduit Studio: Conduit for desktop runs a bot's
                          conduit_studio calls against a production there,
                          and keeps each film's copy here for the phone
    studio_engine         Studio's engine on this host: films a bot makes
                          here get their cuts with the computer off
    studio_move           Moving a Studio film between the person's computer
                          and this host, a copy the person asks for
    feeds                 Inbox feeds: the streams the user's scripts post
                          reports to, their read state and settings, and
                          the feed listener they post through
    event_routes          Connector event rules: which incoming messages (an
                          email, a Slack message) also reach the bot's Bot
                          Chat, as a notice or a turn, and what matched
    dictation             Dictation words: the names, terms and corrections
                          speech to text and Conduit's calls expect, one list
                          per Hermes
    voice_messages        Voice messages handed over as one upload: written out
                          by Hermes' speech to text, then sent into their chat
    project_pins          The project pinboard: notes, files and links pinned
                          to a project's folder, for every chat working in it
    config_profile        Provider Configuration Profile: host-supplied
                          defaults and enforced settings for Conduit, plus
                          client profile version reporting for observability

A module takes what it uses from another by module (``core.TokenError``), never
by name, so a test that replaces ``plugin_api.core._calls_home`` replaces it
for every module. CONTRIBUTING.md has the rest of the layout's rules.

Routes sit behind the dashboard's own auth, the same as /api/audio/*.
The API key is never returned, logged, or written anywhere.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
import types


def _load_api():
    """dashboard/api/ as the package ``<this module>.api``. Hermes loads this
    file as a plain module, outside any package, so the package is loaded by
    path too. Loading it again (a test, or Hermes loading the plugin anew)
    gets fresh modules.

    Runs of this file that overlap share one load. A profile's plugin host
    loads the file on the first request it gets, on that request's thread,
    and holds nothing while it does (Hermes ``plugin_host_child.op_asgi``):
    Conduit's first requests arrive together, so the file ran several times
    at once under one name, each run threw out the package the others were
    halfway through, and those requests came back 502 after every gateway
    start. So one run loads at a time, and a run that waited for another's
    load takes the package that load made."""
    name = f"{__name__}.api"
    # Every run of this file has its own globals, so the lock and the count of finished loads are kept
    # outside it, one pair for the process. Made whole before it is shared: setdefault keeps the first.
    made = types.ModuleType("conduit_push_dashboard_api_loads")
    made.lock, made.finished = threading.RLock(), {}
    loads = sys.modules.setdefault(made.__name__, made)
    seen = loads.finished.get(name, (0, None))[0]

    def forget() -> None:
        for key in [key for key in sys.modules if key == name or key.startswith(f"{name}.")]:
            del sys.modules[key]

    with loads.lock:
        count, package = loads.finished.get(name, (0, None))
        if count != seen and sys.modules.get(name) is package:
            return package  # loaded while this run waited for the lock: the same files, for the same reason
        forget()
        folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "api")
        spec = importlib.util.spec_from_file_location(name, os.path.join(folder, "__init__.py"),
                                                      submodule_search_locations=[folder])
        package = importlib.util.module_from_spec(spec)
        sys.modules[name] = package
        try:
            spec.loader.exec_module(package)
        except BaseException:
            forget()
            raise
        loads.finished[name] = (count + 1, package)
        return package


_api = _load_api()
router = _api.router
# Each module, for the tests and probes: plugin_api.watch_jobs.WATCH_JOB_TOOLS.
for _name in _api.MODULES:
    globals()[_name] = getattr(_api, _name)
