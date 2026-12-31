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

  function ZoomTranscriptControl() {
    var React=SDK.React,path="/api/plugins/conduit_push/zoom-rtms";
    var openState=useState(false),open=openState[0],setOpen=openState[1];
    var state=useState(null),receipt=state[0],setReceipt=state[1];
    var err=useState(""),error=err[0],setError=err[1];
    var busyState=useState(false),busy=busyState[0],setBusy=busyState[1];
    var ref=React.useRef(null),alive=React.useRef(true),lock=React.useRef(false);
    function set(r){ref.current=r;if(alive.current)setReceipt(r);}
    function act(action,body){
      if(lock.current)return Promise.resolve();lock.current=true;setBusy(true);
      var opts=action?{method:"POST",headers:{"Content-Type":"application/json","X-Conduit-Zoom-Intent":"owner"},body:JSON.stringify(body)}:undefined;
      return Promise.resolve().then(function(){return SDK.fetchJSON(path+(action?"/control/"+action:""),opts);})
        .then(function(r){if(alive.current){set(r);setError("");}})
        .catch(function(){if(alive.current){set(null);setError("Cannot verify the Zoom transcript viewer. Local viewing lease will expire.");}})
        .finally(function(){lock.current=false;if(alive.current)setBusy(false);});
    }
    function active(r){return r&&["connecting","waiting","live"].indexOf(r.state)!==-1;}
    useEffect(function(){alive.current=true;act();return function(){alive.current=false;};},[]);
    useEffect(function(){if(!open)return;var timer=setInterval(function(){
      if(active(ref.current))act("pulse",{review:ref.current.review});else act();
    },3500);return function(){clearInterval(timer);};},[open]);
    if(!receipt&&!error)return null;
    if(receipt&&!receipt.enabled)return null;
    function btn(title,action){return h("button",{type:"button",className:"underline mr-3",disabled:busy,onClick:action},title);}
    if(!open)return receipt&&receipt.enabled?btn("Zoom live transcript viewer",function(){setOpen(true);act();}):null;
    var labels={idle:"Waiting for verified host start event.",pending:"Zoom reported an approved host started this stream. Nothing is being received.",connecting:"Connecting to Zoom. No transcript yet.",waiting:"Zoom accepted the transcript-only handshake; waiting for text.",live:"Receiving Zoom-generated transcript text.",stopping:"Disconnect requested; waiting for provider confirmation.",stopped:"Zoom confirmed the stream closed, or the pending local review was canceled.",ended:"Zoom reported this stream ended.",disconnected:"Connection closed or failed. Stop sharing in Zoom if needed.",unknown:"Status uncertain. Local viewing is cleared. Check Zoom's sharing controls.",expired:"Pending review expired."};
    return h("section",{"aria-label":"Zoom live transcript viewer",className:"grid gap-2 border border-border p-3"},
      h("strong",null,"Zoom live transcript viewer"),
      h("p",null,"The host must explicitly start a disclosed Zoom RTMS transcript-only stream. No audio/video/chat or recording, no AI analysis or saved files. The local viewing lease expires if you leave this view."),
      receipt?h("div",null,h("p",{role:"status"},labels[receipt.state]||labels.unknown),receipt.meeting?h("small",null,"Exact meeting occurrence "+receipt.meeting+" · "+receipt.remaining+"s remaining"):null,
        receipt.state==="pending"?btn("I have permission; start viewing this stream",function(){act("approve",{review:receipt.review,consent:true});}):null,
        receipt.state==="pending"||active(receipt)?btn("Stop / discard",function(){act("stop",{review:receipt.review});}):null,
        receipt.state==="live"?h("div",{"aria-label":"Temporary transcript",className:"max-h-48 overflow-y-auto"},(receipt.lines||[]).map(function(l,i){return h("p",{key:i},h("strong",null,l.speaker+": "),l.text);})):null):h("p",{role:"alert"},error),
      btn("Close viewer",function(){if(active(ref.current)||ref.current&&ref.current.state==="pending")act("stop",{review:ref.current.review});setOpen(false);setReceipt(null);ref.current=null;}));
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
        h(ZoomTranscriptControl,{key:"zoom-rtms"})
      ]))
    );
  }

  plugins.registerSlot("conduit_push", "sessions:top", ConduitCard);
})();
