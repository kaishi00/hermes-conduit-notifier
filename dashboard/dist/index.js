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

  // Existing provider transcript export, not a recorder or a chat message.
  function TeamsTranscriptExport() {
    var React=SDK.React;
    var config=useState(null), choices=config[0], setChoices=config[1];
    var review=useState(null), picked=review[0], setPicked=review[1];
    var data=useState(null), file=data[0], setFile=data[1];
    var work=useState(false), busy=work[0], setBusy=work[1];
    var problem=useState(""), error=problem[0], setError=problem[1];
    var openState=useState(false), open=openState[0], setOpen=openState[1];
    var seq=React.useRef(0), lock=React.useRef(false);
    var path="/api/plugins/conduit_push/teams-transcript";
    useEffect(function(){
      var live=true;
      SDK.fetchJSON(path).then(function(r){if(live)setChoices(r&&r.enabled?r.choices:null);})
        .catch(function(){if(live)setChoices(null);});
      return function(){live=false;seq.current++;};
    },[]);
    if(!choices||!choices.length)return null;
    function clear(){seq.current++;lock.current=false;setBusy(false);setPicked(null);setFile(null);setError("");}
    function get(){
      if(lock.current||!picked)return;
      var n=++seq.current;lock.current=true;setBusy(true);setError("");
      SDK.fetchJSON(path+"/export",{method:"POST",headers:{"Content-Type":"application/json","X-Conduit-Transcript-Intent":"export"},body:JSON.stringify({alias:picked.alias,review:picked.review,consent:true})})
        .then(function(r){if(seq.current===n){if(!r||r.alias!==picked.alias||typeof r.webvtt!=="string"||!/^[\w-]+\.vtt$/.test(r.filename)||!r.sha256||!r.source_receipt)throw Error("Unexpected transcript receipt");setFile(r);}})
        .catch(function(){if(seq.current===n)setError("The authorized transcript was not retrieved. Check the organization’s permissions, meeting and transcript availability. Nothing was saved.");})
        .finally(function(){if(seq.current===n){lock.current=false;setBusy(false);}});
    }
    function download(receipt){
      if(!file)return;
      var blob=receipt?new Blob([JSON.stringify(file.source_receipt,null,2)],{type:"application/json"}):new Blob([file.webvtt],{type:"text/vtt;charset=utf-8"});
      var url=URL.createObjectURL(blob);
      var anchor=document.createElement("a");anchor.href=url;anchor.download=receipt?file.filename.replace(/\.vtt$/,".source.json"):file.filename;
      document.body.appendChild(anchor);anchor.click();anchor.remove();setTimeout(function(){URL.revokeObjectURL(url);},0);
    }
    function button(label,action,disabled){return h("button",{type:"button",className:"underline mr-3",disabled:!!disabled,onClick:action},label);}
    if(!open)return button("Export a Teams transcript",function(){
      // Renew the short-lived owner review. This does not contact Microsoft.
      var n=++seq.current;
      setBusy(true);setOpen(true);
      SDK.fetchJSON(path).then(function(r){if(seq.current===n)setChoices(r&&r.enabled?r.choices:null);})
        .catch(function(){if(seq.current===n){setChoices(null);setOpen(false);}})
        .finally(function(){if(seq.current===n)setBusy(false);});
    });
    return h("section",{"aria-label":"Export a Teams transcript",className:"grid gap-2 border border-border p-3"},
      h("strong",null,"Export a Teams transcript"),
      h("p",null,"Only existing transcripts approved by your host administrator. No voice capture, automatic retrieval, Bot Chat or upload to a model."),
      !picked?h("div",null,choices.map(function(c){return h("div",{key:c.alias},button(c.alias,function(){clear();setPicked(c);},busy));})):null,
      picked&&!file?h("div",null,h("p",null,"Export the recorded transcript for "+picked.alias+" only after confirming the organizer and participants have authorized this use. Microsoft’s access rules still apply."),button("Retrieve this approved transcript",get,busy),button(busy?"Discard pending result":"Cancel",clear),error?h("p",{role:"alert"},error):null):null,
      file?h("div",null,h("p",{role:"status"},"Microsoft Graph · "+file.alias+" · "+file.bytes+" bytes. The original WebVTT is preserved. This transcript may contain confidential information."),h("small",null,"SHA-256: "+file.sha256),
        h("small",null,"Host meeting reference: "+file.source_receipt.meeting_ref),
        h("small",null,"Host transcript reference: "+file.source_receipt.transcript_ref),
        h("p",null,"Optional source receipt: compare the above refs directly with the trusted host before importing. The receipt is host-claimed, not provider-signed or proof of current permission."),
        h("p",null,"Save the file, then use Desktop Artifacts → Review meeting transcript to review it locally if available. Some provider cues may not be supported by the review parser."),
        button("Save original WebVTT",function(){download(false);}),button("Save source receipt JSON",function(){download(true);}),button("Done / discard transcript",clear)):null,
      button("Close transcript controls",function(){clear();setOpen(false);}));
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
    if (!status || (status.app.state === "never" && status.push.state === "not_paired")) return null;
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
        h(TeamsTranscriptExport, {key:"teams-transcript"})
      ]))
    );
  }

  plugins.registerSlot("conduit_push", "sessions:top", ConduitCard);
})();
