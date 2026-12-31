(function () {
  "use strict";
  // conduit_push's backend routes serve the Conduit iOS app. The dashboard
  // gets one thing from it: a Conduit card at the top of the Sessions page
  // (slot sessions:top), beside Hermes' own Connected Platforms card, which
  // lists only the gateway's messaging adapters. It reads /link-status: is
  // the app reaching this host, and do its pushes get through the relay?
  // Once an app that names itself has connected, it also lists Conduit on
  // iPhone and Conduit for desktop, with where to get the one not seen here.
  // The tab component stays empty (the manifest hides the tab); registering
  // it keeps the dashboard from reporting the plugin as failing to load.
  var plugins = window.__HERMES_PLUGINS__;
  if (!plugins) return;
  plugins.register("conduit_push", function () {
    return null;
  });

  var SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || typeof plugins.registerSlot !== "function") return;
  var React = SDK.React;
  var h = React.createElement;
  var useState = SDK.hooks.useState;
  var useEffect = SDK.hooks.useEffect;
  var ui = SDK.components || {};
  var POLL_MS = 30000;

  function ago(seconds) {
    if (typeof seconds !== "number") return null;
    try {
      return SDK.utils.timeAgo(seconds * 1000);
    } catch (error) {
      return null;
    }
  }

  function appRow(app) {
    var seen = ago(app.seen_at);
    if (app.state === "connected") {
      return {
        tone: "success",
        badge: "Connected",
        detail: app.open_sockets > 0 ? "The app is open on this host" : "Last seen " + (seen || "just now"),
      };
    }
    if (app.state === "idle") return { tone: "warning", badge: "Idle", detail: "Last seen " + seen };
    return { tone: "outline", badge: "Not seen", detail: "The app hasn't reached this host yet" };
  }

  var GET_APP = {
    ios: { label: "Conduit on iPhone", url: "https://apps.apple.com/us/app/hermes-conduit/id6790977764", where: "the App Store" },
    desktop: { label: "Conduit for desktop", url: "https://hermesconduit.app/desktop/", where: "hermesconduit.app" },
  };

  function clientRow(platform, client) {
    if (client.open_sockets > 0) return { tone: "success", badge: "Connected", detail: "Open on this host" };
    if (typeof client.seen_at === "number") {
      return { tone: "outline", badge: "Seen", detail: "Last seen " + (ago(client.seen_at) || "just now") };
    }
    var app = GET_APP[platform];
    return { tone: "outline", badge: "Not seen", detail: "Not used on this host yet. Get it from " + app.where + ".", url: app.url };
  }

  function pushRow(push) {
    switch (push.state) {
      case "ok":
        return { tone: "success", badge: "Delivering", detail: "Last push " + ago(push.ok_at) };
      case "failing":
        return {
          tone: "destructive",
          badge: "Failing",
          detail: [push.failed_reason || "The last push failed.", ago(push.failed_at)].filter(Boolean).join(" · "),
        };
      case "refused":
        return { tone: "destructive", badge: "Refused", detail: "The relay no longer knows this host. Pair Conduit again." };
      case "blocked":
        return { tone: "destructive", badge: "Blocked", detail: "Something in front of the relay is blocking this host." };
      case "waiting":
        return { tone: "outline", badge: "Paired", detail: "No push sent yet" };
      default:
        return { tone: "outline", badge: "Not paired", detail: "Pair from Conduit's Settings to get notifications" };
    }
  }

  function Row(props) {
    var row = props.row;
    var dot =
      row.tone === "success"
        ? "text-success"
        : row.tone === "destructive"
          ? "text-destructive"
          : row.tone === "warning"
            ? "text-warning"
            : "text-muted-foreground";
    return h(
      "div",
      {
        className:
          "flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 border border-border p-3 w-full",
      },
      h(
        "div",
        { className: "flex items-center gap-3 min-w-0 w-full" },
        h("span", { className: "h-4 w-4 shrink-0 text-center leading-4 " + dot, "aria-hidden": true }, "●"),
        h(
          "div",
          { className: "flex flex-col gap-0.5 min-w-0" },
          h("span", { className: "font-mondwest normal-case text-sm font-medium truncate" }, props.label),
          h("span", { className: "font-mondwest normal-case text-xs text-muted-foreground" }, row.detail,
            row.url ? " " : null,
            row.url ? h("a", { href: row.url, target: "_blank", rel: "noopener noreferrer", className: "underline" }, "Get it") : null)
        )
      ),
      ui.Badge ? h(ui.Badge, { tone: row.tone, className: "shrink-0 self-start sm:self-center" }, row.badge) : null
    );
  }

  // Only once an app that names itself has been seen: before that, every
  // Conduit here may be an older build that doesn't say which it is.
  function clientRows(clients) {
    if (!clients || !clients.ios || !clients.desktop) return [];
    var named = ["ios", "desktop"].some(function (platform) {
      return clients[platform].open_sockets > 0 || typeof clients[platform].seen_at === "number";
    });
    if (!named) return [];
    return ["ios", "desktop"].map(function (platform) {
      return h(Row, { key: platform, label: GET_APP[platform].label, row: clientRow(platform, clients[platform]) });
    });
  }

  // Not Bot Chat and not a calendar link: this admits the registered Teams
  // participant. Nothing contacts Microsoft as a result of rendering the UI.
  function MeetingControl() {
    var React = SDK.React, h = React.createElement;
    var state = useState(null), receipt = state[0], setReceipt = state[1];
    var expanded = useState(false), open = expanded[0], setOpen = expanded[1];
    var id = useState(""), room = id[0], setRoom = id[1];
    var pass = useState(""), code = pass[0], setCode = pass[1];
    var draft = useState(null), preview = draft[0], setPreview = draft[1];
    var recover = useState(false), recovery = recover[0], setRecovery = recover[1];
    var reid = useState(""), checkedRoom = reid[0], setCheckedRoom = reid[1];
    var err = useState(""), error = err[0], setError = err[1];
    var lock = React.useRef(false), mounted = React.useRef(true);
    var work = useState(false), busy = work[0], setBusy = work[1];
    useEffect(function () { mounted.current = true; return function () { mounted.current = false; }; }, []);
    var path = "/api/plugins/conduit_push/meeting-participant";
    var words = {
      idle: "Not in a meeting.", submitting: "Join requested. Admission is not confirmed.",
      requested: "Teams accepted the request. Admission is not confirmed.", active: "Teams reports the bot is in the meeting.",
      on_hold: "Teams reports the participant is on hold.", leave_pending: "Leave requested. The bot may still be present.",
      leaving: "Teams is disconnecting the participant.", left: "Teams accepted the hang-up. Its roster may take a moment to update.",
      absence_attested: "You confirmed the bot was absent. The local receipt was cleared; no call action was sent.",
      ended: "Teams reports the call ended.", rejected: "Teams refused the join request.",
      unknown: "Status unknown. Check the Teams roster or ask the organizer; do not invite the bot again.",
      config_changed: "The registered bot changed. Restore the original configuration to manage its call."
    };
    function request(action, body) {
      if (lock.current) return;
      lock.current = true; setBusy(true); setError("");
      var options = action ? { method: "POST", headers: {"Content-Type":"application/json","X-Conduit-Meeting-Intent":"owner"},
                               body: JSON.stringify(body) } : undefined;
      return Promise.resolve().then(function () { return SDK.fetchJSON(path + (action ? "/"+action : ""), options); })
        .then(function (reply) {
          if (mounted.current) { setReceipt(reply); setPreview(null); setRecovery(false); setCheckedRoom(""); if (action === "join") { setRoom(""); setCode(""); } }
        }).catch(function () {
          if (mounted.current) {
            setReceipt(null); setPreview(null); setCode("");
            setError("Couldn't confirm the meeting state. Reload the host receipt before doing anything else.");
          }
        }).finally(function () { lock.current = false; if (mounted.current) setBusy(false); });
    }
    function button(title, click, disabled) {
      return h("button", {type:"button", className:"underline mr-3", onClick:click, disabled:!!disabled || busy}, title);
    }
    if (!open) return button("Teams meeting participant", function () {setOpen(true); request();});
    if (!receipt) return h("div", null, h("p", {role:"status"}, error || "Reading the host receipt…"),
                             button("Reload host receipt", function () {request();}));
    if (!receipt.enabled) return h("p", null, "Meeting participation is unavailable on this host.");
    var manage = receipt.can_manage, clean = room.replace(/ /g, "");
    return h("section", {"aria-label":"Teams meeting participant",className:"grid gap-2 border border-border p-3"},
      h("strong", null, "Teams meeting participant"),
      h("small", null, "Registered app " + receipt.app + " · Tenant " + receipt.tenant),
      h("p", null, "Presence only. The registered bot appears on the Teams roster. Conduit cannot hear, speak, record or transcribe."),
      h("p", {role:"status"}, (words[receipt.state] || words.unknown) + (receipt.target ? " Meeting " + receipt.target + "." : "")),
      receipt.checked ? h("small", null, "Last receipt: " + new Date(receipt.checked*1000).toLocaleString()) : null,
      receipt.can_join && !preview ? h("div", null,
        h("label", null, "Meeting ID ", h("input",{value:room,inputMode:"numeric",maxLength:36,autoComplete:"off",onChange:function(e){setRoom(e.target.value);}})),
        h("label", null, " Passcode (if required) ",h("input",{type:"password",value:code,maxLength:64,autoComplete:"off",onChange:function(e){setCode(e.target.value);}})),
        button("Review invitation",function(){setPreview({room:clean,expected:receipt.expected});},!/^[0-9]{7,20}$/.test(clean) || !/^[A-Za-z0-9]{0,64}$/.test(code))) : null,
      preview ? h("div", null,
        h("p", null, "Is the organizer expecting the bot in Teams meeting " + preview.room + "? Joining identifies the bot to everyone. Closing this screen does not remove it."),
        button("Invite bot to this meeting",function(){request("join",{expected:preview.expected,provider:"teams",meeting_id:preview.room,passcode:code,consent:true,mode:"presence_only"});}),
        button("Cancel",function(){setPreview(null);setCode("");})) : null,
      manage ? button("Check with Teams",function(){request("refresh",{expected:receipt.expected});}) : null,
      receipt.can_leave ? button("Leave this meeting",function(){request("leave",{expected:receipt.expected});}) : null,
      receipt.can_reconcile && !recovery ? button("Resolve unknown invitation",function(){setRecovery(true);}) : null,
      receipt.can_reconcile && recovery ? h("div", null,
        h("p", null, "First verify with the organizer and the registered bot’s callback that the bot is absent and no admission is still pending. If you cannot verify both, stop here. This only clears the host receipt. It does not disconnect a bot. Type the meeting ID to confirm."),
        h("label", null,"Verified meeting ID ",h("input",{value:checkedRoom,inputMode:"numeric",autoComplete:"off",onChange:function(e){setCheckedRoom(e.target.value);}})),
        button("I verified absence; clear receipt only",function(){request("reconcile",{expected:receipt.expected,meeting_id:checkedRoom,verified_absent:true});},checkedRoom!==receipt.target),
        button("Keep receipt",function(){setRecovery(false);setCheckedRoom("");})) : null,
      !preview ? button("Reload host receipt",function(){request();}) : null,
      !preview ? button("Close controls",function(){setOpen(false);setReceipt(null);setRoom("");setCode("");setRecovery(false);setCheckedRoom("");}) : null);
  }

  function ConduitCard() {
    var pair = useState(null);
    var status = pair[0];
    var setStatus = pair[1];

    useEffect(function () {
      var stopped = false;
      function load() {
        SDK.fetchJSON("/api/plugins/conduit_push/link-status")
          .then(function (body) {
            if (!stopped) setStatus(body && body.ok ? body : null);
          })
          .catch(function () {
            if (!stopped) setStatus(null);
          });
      }
      load();
      var timer = setInterval(load, POLL_MS);
      return function () {
        stopped = true;
        clearInterval(timer);
      };
    }, []);

    // Nothing to say on a host no Conduit has used.
    if (!status || (status.app.state === "never" && status.push.state === "not_paired" && !status.teams_meeting_available)) return null;
    if (!ui.Card || !ui.CardHeader || !ui.CardTitle || !ui.CardContent) return null;
    var title = status.push.gateway_name ? "Conduit · " + status.push.gateway_name : "Conduit";
    return h(
      ui.Card,
      null,
      h(ui.CardHeader, null, h(ui.CardTitle, { className: "text-base" }, title)),
      h.apply(null, [
        ui.CardContent,
        { className: "grid gap-3" },
        h(Row, { key: "app", label: "App", row: appRow(status.app) })
      ].concat(clientRows(status.clients), [
        h(Row, { key: "push", label: "Push notifications", row: pushRow(status.push) }),
        status.teams_meeting_available ? h(MeetingControl, {key:"teams-meeting"}) : null
      ]))
    );
  }

  plugins.registerSlot("conduit_push", "sessions:top", ConduitCard);
})();
