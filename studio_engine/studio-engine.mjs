import { accessSync, appendFileSync, chmodSync, closeSync, constants, copyFileSync, createReadStream, createWriteStream, existsSync, linkSync, lstatSync, mkdirSync, mkdtempSync, openSync, readFileSync, readSync, readdirSync, renameSync, rmSync, rmdirSync, statSync, unlinkSync, watch, writeFileSync, writeSync } from "node:fs";
import { basename, dirname, extname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { spawn } from "node:child_process";
import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { availableParallelism, homedir, platform, tmpdir } from "node:os";
import { copyFile, open, readFile, readdir, rename, rm, stat, writeFile } from "node:fs/promises";
import { Readable, Transform, pipeline } from "node:stream";
import { pipeline as pipeline$1 } from "node:stream/promises";
import { EventEmitter } from "node:events";
import { connect } from "node:net";
import { createServer } from "node:http";
import { createInterface } from "node:readline";
/** The frame rates a Cut can have: film, PAL, NTSC (as their exact fractions) and their doubles. */
var STUDIO_RATES = [
	24e3 / 1001,
	24,
	25,
	3e4 / 1001,
	30,
	48,
	50,
	6e4 / 1001,
	60
];
/** The exact rate for one written short (23.976 is 24000/1001); null for a rate a Cut can't have. */
function cutRate(n) {
	const v = Number(n);
	if (!Number.isFinite(v)) return null;
	return STUDIO_RATES.find((r) => Math.abs(r - v) < .01) ?? null;
}
/** The Cut's frame rate. */
var fpsOf = (plan) => cutRate(plan?.rate) ?? 30;
/** A time in seconds. */
var seconds = (t) => t.value / t.rate;
/** A time as whole frames at `fps`: exact when the rates agree, else the nearest frame. */
var framesAt = (t, fps) => Math.round(t.value * fps / t.rate + 1e-9);
/** How a keyed value moves from one key to the next (hold stays until the next key). */
var STUDIO_EASES = [
	"linear",
	"easeIn",
	"easeOut",
	"easeInOut",
	"hold"
];
var STUDIO_BLENDS = [
	"normal",
	"add",
	"screen",
	"multiply"
];
var TIMING_OPS = [
	"speed",
	"reverse",
	"freeze",
	"remap"
];
/** Whether a scene is made by Studio from its picture: moved, retimed, layered or a still (a picture file). */
var STILL = /\.(png|jpe?g|webp|bmp|tiff?)$/i;
var composes = (sc) => !!sc.ops?.length || !!sc.file && STILL.test(sc.file);
/** The Plan page every agent reads first when it joins: what the film is, where it stands, what's next. */
var START_HERE = "Start here";
/** The pages a film's Plan starts with, in the order they show. */
var PAGE_STARTERS = [
	START_HERE,
	"Script",
	"Characters and look",
	"Decisions"
];
/** Where a render's filmstrip is kept: beside it. */
var stripOf = (file) => `${file}.strip.jpg`;
/** The pass a batch was sent on: kept for it, or an earlier one of Studio's still showing then. */
var passBefore = (passes, batch) => passes.find((p) => p.auto === "before" && p.batch === batch || p.beforeFor?.includes(batch));
var MARK_TOOLS = [
	"point",
	"circle",
	"draw",
	"region"
];
/** A note's `seenIn` when it was made on a shelf version: where Go there takes it back to. */
var SEEN_ON_SHELF = "the shelf";
/** A mark as the window may send it: a known tool, finite points inside the frame, at most 400 of them. */
function cleanMark(m) {
	const x = m;
	if (!x || !MARK_TOOLS.includes(x.tool)) return null;
	const w = Math.round(Number(x.w));
	const h = Math.round(Number(x.h));
	if (!(w > 0 && h > 0 && w <= 16384 && h <= 16384) || !Array.isArray(x.pts)) return null;
	const pts = x.pts.slice(0, 400).filter((p) => Array.isArray(p) && p.length >= 2 && Number.isFinite(p[0]) && Number.isFinite(p[1])).map((p) => [Math.round(Math.max(0, Math.min(w, p[0]))), Math.round(Math.max(0, Math.min(h, p[1])))]);
	const need = x.tool === "point" ? 1 : 2;
	if (pts.length < need) return null;
	return {
		tool: x.tool,
		pts: x.tool === "point" ? pts.slice(0, 1) : x.tool === "draw" ? pts : pts.slice(0, 2),
		w,
		h
	};
}
/** A mark's bounding box, [x, y, w, h] in its frame's pixels. */
function markBox(m) {
	const xs = m.pts.map((p) => p[0]);
	const ys = m.pts.map((p) => p[1]);
	const x = Math.min(...xs);
	const y = Math.min(...ys);
	return [
		x,
		y,
		Math.max(...xs) - x,
		Math.max(...ys) - y
	];
}
/** A mark in words: what an agent reads beside the picture it is drawn on. */
function describeMark(m) {
	const [x, y, w, h] = markBox(m);
	if (m.tool === "point") return `a point at ${x},${y}`;
	if (m.tool === "circle") return `a circle around ${Math.round(x + w / 2)},${Math.round(y + h / 2)} (${w}×${h})`;
	if (m.tool === "region") return `the region ${w}×${h} at ${x},${y}`;
	return `a line drawn over ${w}×${h} at ${x},${y}`;
}
/** The fields of a plan change a suggestion may carry: the plan action's, but never a whole new plan. */
var SUGGEST_PLAN_KEYS = [
	"edit",
	"remove",
	"set",
	"audio",
	"music",
	"musicIn",
	"musicGain",
	"musicFadeIn",
	"musicFadeOut"
];
/** When the last line on a note was said: what the Room orders its threads by. */
var lastSaid = (n) => n.thread?.at(-1)?.t ?? n.created;
var EDITORIAL_ROLES = [
	"reference",
	"source",
	"overlay",
	"audio",
	"review",
	"master"
];
/** Roles a Cut uses as material (a reference, review export or master is never inserted). */
var MATERIAL_ROLES = [
	"source",
	"overlay",
	"audio"
];
/** Roles that are technical dependencies of the assembly, not requests for the person's review. */
var isTechnicalRole = (role) => role === "source" || role === "overlay" || role === "audio";
/** What can go on the shelf: stills, clips and sounds. */
var SHELF_FILE = /\.(png|jpe?g|webp|gif|mp4|mov|m4v|webm|mkv|avi|mp3|wav|m4a|aac|ogg|flac)$/i;
/** The files that fill a need of each kind. */
var NEED_FILE = {
	image: [
		"png",
		"jpg",
		"jpeg",
		"webp",
		"gif"
	],
	video: [
		"mp4",
		"mov",
		"m4v",
		"webm",
		"mkv",
		"avi"
	],
	audio: [
		"mp3",
		"wav",
		"m4a",
		"aac",
		"ogg",
		"flac"
	]
};
/** Most a file the person adds may weigh. */
var MAX_OWN_BYTES = 4 * 1024 ** 3;
/** The version of a shelf slot that stands for it: the approved one, else the newest. */
var slotVersion = (all) => all.find((e) => e.approved) ?? all.reduce((b, e) => !b || e.version > b.version ? e : b, void 0);
/** The title Studio gives a bot's chat for a film (Hermes keeps it when it compacts the chat into a new one). */
var filmChatTitle = (film) => `${film.slice(0, 80)} · Studio`;
var CHAT_LINE_CHARS = 8e3;
/**
* How the Room talks with an agent (Eric, 2026-12-12: one real chat per film, per agent, shown whole in the Room):
* a Hermes bot's chat for the film, docked (`docked`); the conversation of an agent Studio runs itself, Codex or a
* Claude Code it started (`stream`); or none, for a chat that reaches Studio over MCP (threads and the Talk box).
*/
function roomTalk(a) {
	if (a.kind === "hermes") return a.chat ? "docked" : null;
	if (a.kind === "codex" || a.kind === "claude-code" && !!a.sessionId?.startsWith("studio-claude-")) return "stream";
	return null;
}
/** Steps as an agent may send them: at most 12, each a line of words in a known state; anything else is left out. */
function cleanSteps(x) {
	if (!Array.isArray(x)) return void 0;
	return x.filter((s) => !!s && typeof s === "object" && typeof s.text === "string" && !!s.text.trim()).slice(0, 12).map((s) => {
		const state = s.state === "done" || s.state === "now" || s.state === "next" ? s.state : "next";
		const p = Number(s.progress);
		return {
			text: s.text.trim().slice(0, 140),
			state,
			...state === "now" && s.progress != null && Number.isFinite(p) ? { progress: Math.max(0, Math.min(1, p)) } : {}
		};
	});
}
/**
* Whether an agent is on a piece of work: calling Studio now, or with steps it hasn't finished (a long step goes
* minutes between calls, and its steps stay up until it says they're done or it leaves).
*/
var onWork = (a) => a.state === "working" || a.state !== "gone" && !!a.steps?.some((x) => x.state !== "done");
/** How an agent shows: working while it is on a piece of work (see onWork), else its own state. */
var shownState = (a) => onWork(a) ? "working" : a.state;
/** The `error` of an export the person stopped: no failure, so the Cut bar says nothing of it. */
var EXPORT_STOPPED = "Stopped";
/**
* The frame of a clip showing at `t` seconds, at the clip's own rate, counted from 0 (as a plan's { value, rate }
* counts): the Shelf's frame readout, a shelf note's frame and what the agent is told all use it.
*/
var clipFrame = (t, fps, seconds) => {
	const f = Math.max(0, Math.floor(t * fps + .001));
	return seconds && Number.isFinite(seconds) && seconds > 0 ? Math.min(f, lastFrame(seconds, fps)) : f;
};
/** The last frame of a clip `seconds` long at `fps`, counted from 0. */
var lastFrame = (seconds, fps) => Math.max(0, Math.round(seconds * fps) - 1);
/** Where to seek a clip so it shows frame `f`: the middle of the frame, so rounding never lands on its neighbour. */
var frameTime = (f, fps) => (Math.max(0, Math.round(f)) + .5) / fps;
/** Seconds as the Studio shows them, for a frame at `fps`. */
var secs = (frame, fps = 30) => (frame / fps).toFixed(2);
/** Which scene a Cut frame falls in: the last item that starts at or before it. */
function itemAt(cut, frame) {
	const starts = cut.starts ?? [];
	if (!starts.length || !cut.items.length) return null;
	let i = starts.length - 1;
	while (i > 0 && starts[i] > frame) i--;
	return {
		i,
		item: cut.items[i],
		offset: frame - starts[i]
	};
}
/**
* The plan's sounds under a Cut, each on the frames it plays (the one after its last), as the Cut assembles them: one
* on a scene starts with that scene, the rest count from the Cut's first frame. A sound plays its file from `in` to
* `out`, or to the file's end (`secondsOf`, null while unread). A sound with no `out` whose length isn't read yet waits,
* rather than seem to run to the Cut's end; one whose scene isn't in this Cut is left out, as the Cut leaves it out.
*/
function soundsIn(plan, cut, secondsOf) {
	const fps = cut.fps ?? 30;
	const end = cut.frames ?? 0;
	const out = [];
	(plan.audio ?? []).forEach((c, i) => {
		const k = c.scene ? cut.items.findIndex((x) => x.id === c.scene) : -1;
		if (c.scene && k < 0) return;
		const from = (k >= 0 ? cut.starts?.[k] ?? 0 : 0) + Math.round((c.at ?? 0) * fps);
		const until = c.out ?? secondsOf(c.file);
		if (until == null) return;
		const to = Math.min(end, from + Math.max(1, Math.round((until - (c.in ?? 0)) * fps)));
		if (from >= end || to <= from) return;
		out.push({
			i,
			...c.id ? { id: c.id } : {},
			file: c.file,
			from,
			to
		});
	});
	return out;
}
/** The scenes and scene frames a range of Cut frames covers (both ends included). */
function scenePartsOf(cut, f0, f1) {
	if (f1 < f0) [f0, f1] = [f1, f0];
	const parts = [];
	cut.items.forEach((it, i) => {
		const s = cut.starts?.[i] ?? 0;
		const e = s + (it.out - it.in);
		const a = Math.max(f0, s);
		const b = Math.min(f1, e - 1);
		if (b >= a) parts.push({
			scene: it.id,
			version: it.version,
			render: it.hash,
			from_frame: a - s + it.in,
			to_frame: b - s + it.in
		});
	});
	return parts;
}
/** One line on what a change or note points at, for people and agents alike. */
function describeAnchor(c) {
	if (c.beat) return `the beat “${c.beat.title}” (${c.beat.id}) on the Board${c.scene ? `, made by the scene ${c.scene}${c.sceneVersion ? ` v${c.sceneVersion}` : ""}` : ", not made yet"}`;
	if (c.source) {
		const s = c.source;
		const when = s.to_s > s.from_s ? `${s.from_s.toFixed(2)}–${s.to_s.toFixed(2)} s` : `${s.from_s.toFixed(2)} s`;
		const where = s.asset ? `${s.asset.slot} v${s.asset.version} on the shelf` : s.file;
		const used = s.in_cut?.length ? s.in_cut.map((u) => `used in ${u.scene}, at ${u.cut_s.toFixed(2)} s of the Working Cut`).join("; ") : s.used_by.length ? `used in ${s.used_by.join(", ")}` : "not in the Cut";
		return `${when} of the source ${s.name} (${where}; ${used})${s.scene ? `, for ${s.scene}` : ""}`;
	}
	if (c.asset) {
		const moment = (t) => `${t.toFixed(2)} s${c.fps ? ` (frame ${clipFrame(t, c.fps)} at ${c.fps} fps, from 0)` : ""}`;
		if (c.marks && c.marks.length > 1) {
			const each = c.marks.map((m) => `${m.n}: ${describeMark(m.mark)}${typeof m.t === "number" ? ` at ${moment(m.t)}` : ""}`).join("; ");
			return `${c.marks.length} numbered marks on ${c.asset.title} v${c.asset.version} from the shelf (${each})`;
		}
		return `${c.mark ? `${describeMark(c.mark)} on ` : ""}${typeof c.t === "number" ? `${moment(c.t)} of ` : ""}${c.asset.title} v${c.asset.version} from the shelf`;
	}
	const seenIn = `${c.seenIn ?? "the Cut"}${c.cutVersion ? `, version ${c.cutVersion}` : ""}`;
	if (c.film) return `the whole film (${seenIn})`;
	if (c.cutFrames) {
		const [a, b] = c.cutFrames;
		const named = c.sounds?.length ? `the sound${c.sounds.length > 1 ? "s" : ""} ${c.sounds.map((x) => x.id ?? x.file).join(", ")} at ` : "the sound at ";
		const track = c.track === "music" ? "the music at " : c.track === "sound" ? named : "";
		const fps = c.fps ?? 30;
		const when = a === b ? `${secs(a, fps)} s` : `${secs(a, fps)}–${secs(b + 1, fps)} s`;
		const parts = (c.sceneParts ?? []).map((p) => `${p.scene} v${p.version} frames ${p.from_frame}${p.to_frame > p.from_frame ? "–" + p.to_frame : ""}`).join(", ");
		return `${c.join ? `the join from ${c.join[0]} into ${c.join[1]}, ` : c.mark ? `${describeMark(c.mark)} on the frame at ` : ""}${track}${when} of ${seenIn}${parts ? ` (${parts})` : ""}`;
	}
	return `${c.object || (c.box ? "a region" : "the frame")} at ${(c.t ?? 0).toFixed(2)} s of ${c.scene} v${c.sceneVersion} on the Stage`;
}
/** A change's status for its kind: a pin is in force at once, a look is parked, a change waits to be sent. */
var statusFor = (kind) => kind === "keep" ? "kept" : kind === "look" ? "parked" : "draft";
/** A frame rate as FFmpeg reads it: NTSC's exactly (24000/1001), the rest as whole numbers. */
function rateArg(fps) {
	const ntsc = Math.round(fps * 1.001);
	return Number.isInteger(fps) ? String(fps) : Math.abs(fps - ntsc * 1e3 / 1001) < 1e-6 ? `${ntsc * 1e3}/1001` : fps.toFixed(6);
}
/**
* How every Studio render and Cut piece is encoded, at the Cut's frame rate: fixed GOP and no B-frames, so a Cut is
* whole GOPs copied byte for byte. x264 and NVENC keep that shape with their own options: x264 gets its CRF and
* keyframe controls, NVENC its constant-quality VBR and forced IDR keyframes, never the x264 flags it would reject.
*/
function encodeArgs(fps, encoder = "libx264") {
	if (encoder === "h264_nvenc") return [
		"-colorspace",
		"bt709",
		"-color_primaries",
		"bt709",
		"-color_trc",
		"bt709",
		"-c:v",
		"h264_nvenc",
		"-preset",
		"p4",
		"-tune",
		"hq",
		"-rc",
		"vbr",
		"-cq",
		"20",
		"-b:v",
		"0",
		"-pix_fmt",
		"yuv420p",
		"-r",
		rateArg(fps),
		"-g",
		String(15),
		"-bf",
		"0",
		"-no-scenecut",
		"1",
		"-forced-idr",
		"1"
	];
	return [
		"-colorspace",
		"bt709",
		"-color_primaries",
		"bt709",
		"-color_trc",
		"bt709",
		"-c:v",
		"libx264",
		"-preset",
		"veryfast",
		"-crf",
		"20",
		"-pix_fmt",
		"yuv420p",
		"-r",
		rateArg(fps),
		"-g",
		String(15),
		"-keyint_min",
		String(15),
		"-sc_threshold",
		"0",
		"-bf",
		"0"
	];
}
/** The encoder these tools encode with now; CPU until a hardware encoder was proven to work. */
function videoEncoder(tools) {
	return tools.video?.encoder ?? "libx264";
}
/** A one-line reason from an FFmpeg failure, short enough for Studio's status line. */
function shortReason(e) {
	const line = String(e?.message ?? e).replace(/^FFmpeg stopped \(\d+\):\s*/, "").split("\n").map((x) => x.trim()).find(Boolean) ?? "FFmpeg failed";
	return line.length > 180 ? line.slice(0, 177) + "…" : line;
}
var probes = /* @__PURE__ */ new Map();
/** The encoder changed while a run was under way: what it made would mix two encoders, so it is not kept. */
function encoderChanged() {
	return Object.assign(/* @__PURE__ */ new Error("The video encoder changed while this ran"), { code: "encoder_changed" });
}
/** Switches these tools to x264 after a hardware encode failed, so the rest of the session uses CPU and Studio shows why. */
function fallBackToCpu(tools, why) {
	const cur = tools.video ?? {
		preference: "auto",
		encoder: "libx264",
		reason: null
	};
	if (cur.encoder === "libx264") return;
	const reason = shortReason(why);
	tools.video = {
		preference: cur.preference,
		encoder: "libx264",
		reason
	};
	probes.set(tools.ffmpeg, {
		ok: false,
		reason
	});
}
/**
* How many FFmpeg runs (FFprobe's included, and a compose as one) go at once in this process, across every film it
* has open: each production renders one scene at a time, but the host's engine opens every film it keeps and each
* starts its own (notifier#1569). The rest wait their turn, first come first served.
*/
var FF_SLOTS = Math.max(2, Math.min(3, Math.floor(availableParallelism() / 2)));
var ffBusy = 0;
var ffWaiting = [];
/**
* Runs `run` in one of the FF_SLOTS. Whatever runs in a slot spawns FFmpeg itself and never waits on another slot,
* so a full set of slots always finishes.
*/
async function ffSlot(run) {
	if (ffBusy < FF_SLOTS) ffBusy++;
	else await new Promise((r) => ffWaiting.push(r));
	try {
		return await run();
	} finally {
		const next = ffWaiting.shift();
		if (next) next();
		else ffBusy--;
	}
}
/** Runs FFmpeg; `input` writes its stdin (frames), and the promise settles when FFmpeg exits. */
function ff(tools, args, input) {
	return ffSlot(() => ffNow(tools, args, input));
}
/**
* Runs an encode whose arguments depend on the encoder: if the hardware encoder fails, Studio switches to CPU
* (fallBackToCpu, so the status line says why) and runs the same work again with x264.
*
* `enc` pins the encoder for a run that must not change under it (a Cut's pieces, one encoder for the whole Cut).
* The error says which encoder actually failed, so a caller doesn't blame the hardware one for a CPU run.
* Returns the encoder that made the file: `enc` when it worked, x264 when the hardware run fell back to CPU.
*/
async function ffVideo(tools, build, enc = videoEncoder(tools)) {
	try {
		await ff(tools, build(enc));
		return enc;
	} catch (e) {
		if (enc === "libx264") throw Object.assign(e, { encoder: "libx264" });
		try {
			await ff(tools, build("libx264"));
		} catch (cpuError) {
			throw Object.assign(cpuError, { encoder: "libx264" });
		}
		fallBackToCpu(tools, e);
		return "libx264";
	}
}
function ffNow(tools, args, input) {
	return new Promise((resolve, reject) => {
		const p = spawn(tools.ffmpeg, [
			"-hide_banner",
			"-loglevel",
			"error",
			"-y",
			...args
		], {
			stdio: [
				input ? "pipe" : "ignore",
				"ignore",
				"pipe"
			],
			windowsHide: true
		});
		let err = "";
		p.stderr?.on("data", (d) => err += String(d));
		p.on("error", reject);
		p.on("close", (code) => code === 0 ? resolve() : reject(/* @__PURE__ */ new Error(`FFmpeg stopped (${code}): ${err.slice(-400).trim()}`)));
		if (input && p.stdin) input(p.stdin);
	});
}
function capture(cmd, args) {
	return ffSlot(() => captureNow(cmd, args));
}
function captureNow(cmd, args) {
	return new Promise((resolve, reject) => {
		const p = spawn(cmd, args, {
			stdio: [
				"ignore",
				"pipe",
				"pipe"
			],
			windowsHide: true
		});
		const out = [];
		let err = "";
		p.stdout.on("data", (d) => out.push(d));
		p.stderr.on("data", (d) => err += String(d));
		p.on("error", reject);
		p.on("close", (code) => code === 0 ? resolve(Buffer.concat(out)) : reject(new Error(err.slice(-300).trim() || `exit ${code}`)));
	});
}
/** A file's sound as mono 32-bit float samples at the rate given. */
async function decodeMono(tools, file, rate, span) {
	const window = span ? [
		"-ss",
		String(span.from),
		"-t",
		String(span.seconds)
	] : [];
	const b = await capture(tools.ffmpeg, [
		"-hide_banner",
		"-loglevel",
		"error",
		...window,
		"-i",
		file,
		"-vn",
		"-ac",
		"1",
		"-ar",
		String(rate),
		"-f",
		"f32le",
		"-"
	]);
	const out = new Float32Array(b.length >> 2);
	for (let i = 0; i < out.length; i++) out[i] = b.readFloatLE(i * 4);
	return out;
}
/** How many video frames a file has (counted, not estimated). */
async function probeFrames(tools, file) {
	const out = await capture(tools.ffprobe, [
		"-v",
		"error",
		"-select_streams",
		"v:0",
		"-count_packets",
		"-show_entries",
		"stream=nb_read_packets",
		"-of",
		"csv=p=0",
		file
	]);
	const n = parseInt(String(out), 10);
	if (!(n >= 0)) throw new Error("FFprobe could not count the frames");
	return n;
}
/** How long a file plays, in seconds. */
async function probeSeconds(tools, file) {
	const out = await capture(tools.ffprobe, [
		"-v",
		"error",
		"-show_entries",
		"format=duration",
		"-of",
		"csv=p=0",
		file
	]);
	const n = parseFloat(String(out));
	if (!(n > 0)) throw new Error("FFprobe could not read how long it is");
	return n;
}
/** A video's own frame rate (its first video stream's), or null for audio or a rate FFprobe can't tell. */
async function probeRate(tools, file) {
	const [n, d] = String(await capture(tools.ffprobe, [
		"-v",
		"error",
		"-select_streams",
		"v:0",
		"-show_entries",
		"stream=r_frame_rate",
		"-of",
		"csv=p=0",
		file
	])).trim().split("/").map(Number);
	const r = d ? n / d : n;
	return r > 0 && r < 1e3 ? Math.round(r * 1e6) / 1e6 : null;
}
/** How many frames a second a video really holds, on average (a variable-rate one's too), or null when FFprobe can't tell. */
async function averageRate(tools, file) {
	try {
		const [n, d] = String(await capture(tools.ffprobe, [
			"-v",
			"error",
			"-select_streams",
			"v:0",
			"-show_entries",
			"stream=avg_frame_rate",
			"-of",
			"csv=p=0",
			file
		])).trim().split("/").map(Number);
		return n > 0 && d > 0 ? n / d : null;
	} catch {
		return null;
	}
}
/** The version line of a tool, or null when it doesn't run. */
async function toolVersion(cmd) {
	try {
		return String(await capture(cmd, ["-version"])).split("\n")[0]?.trim() || null;
	} catch {
		return null;
	}
}
/** The size a preview render of a `size` frame is encoded at; `full` keeps the frame's own size (an export). */
function previewSize(size, full = false) {
	const w = Math.min(full ? size.w : 960, size.w) & -2;
	return {
		w,
		h: Math.round(size.h * w / size.w) & -2
	};
}
/** Fits any picture into a w×h frame, letterboxed, keeping its own timing. */
var fit = (w, h) => `scale=${w}:${h}:force_original_aspect_ratio=decrease:out_color_matrix=bt709,pad=${w}:${h}:(ow-iw)/2:(oh-ih)/2,setsar=1`;
/**
* A clip as a Cut can use it: the Cut's frame rate and GOP, the preview size,
* no sound. The fps filter keeps the clip's timing (a 24 fps shot stays as
* long in a 30 fps Cut), so a second on the Stage is a second on the Cut; at
* the clip's own rate every frame is kept as it is.
*/
async function conform(tools, src, out, size, fps, full = false, enc, until) {
	return (await conformVideo(tools, src, out, size, fps, full, enc, until)).frames;
}
/**
* The filters a clip is conformed with. The rate filter picks frames by their time and never touches a picture, so
* either order gives the same frames: it goes wherever fewer frames are left to scale. A 100 fps clip in a 30 fps Cut
* drops its extra frames first (half the work, #2680); a slower clip is scaled before its frames are repeated.
*/
function conformFilter(w, h, fps, sourceRate) {
	const rate = `fps=${rateArg(fps)}`;
	return sourceRate !== null && sourceRate > fps ? `${rate},${fit(w, h)}` : `${fit(w, h)},${rate}`;
}
/**
* Like conform, and says which encoder made the file: `enc` pinned at the start of the run, or x264 when the hardware
* run fell back to CPU. `until` stops after that many of its frames, for an export that uses no more of the clip.
*/
async function conformVideo(tools, src, out, size, fps, full = false, enc = videoEncoder(tools), until) {
	const p = previewSize(size, full);
	const tmp = out + ".part.mp4";
	const vf = conformFilter(p.w, p.h, fps, await averageRate(tools, src));
	let used;
	try {
		const args = (e) => [
			"-i",
			src,
			"-map",
			"0:v:0",
			"-vf",
			vf,
			...encodeArgs(fps, e),
			...until ? ["-frames:v", String(until)] : [],
			"-an",
			"-movflags",
			"+faststart",
			tmp
		];
		used = enc === "h264_nvenc" && await ff(tools, [
			"-hwaccel",
			"cuda",
			...args(enc)
		]).then(() => true, () => false) ? enc : await ffVideo(tools, args, enc);
		renameSync(tmp, out);
	} catch (e) {
		rmSync(tmp, { force: true });
		throw e;
	}
	return {
		frames: await probeFrames(tools, out),
		encoder: used
	};
}
/**
* The file `from` under a second name: a hard link, which takes no time or room, or a copy where the disk has none.
* Studio never writes into a finished render, it replaces it, so removing or remaking either name leaves the other.
*/
async function sameFile(from, to) {
	try {
		linkSync(from, to);
		return;
	} catch {}
	const tmp = to + ".part.mp4";
	try {
		await copyFile(from, tmp);
		renameSync(tmp, to);
	} catch (e) {
		rmSync(tmp, { force: true });
		throw e;
	}
}
/** Pictures of a clip at exact times (seconds), at the production's frame size, a region outlined in red. */
async function clipFrames(tools, src, times, o) {
	const w = Math.round(o.size.w * (o.scale ?? 1)) & -2;
	const h = Math.round(o.size.h * (o.scale ?? 1)) & -2;
	const k = w / o.size.w;
	const b = o.box?.map((x) => Math.round(x * k));
	const mark = b ? `,drawbox=x=${b[0]}:y=${b[1]}:w=${b[2]}:h=${b[3]}:color=0xff3b6b:t=${Math.max(2, Math.round(4 * k))}` : "";
	const out = [];
	for (const t of times) out.push(await capture(tools.ffmpeg, [
		"-hide_banner",
		"-loglevel",
		"error",
		"-ss",
		Math.max(0, t).toFixed(6),
		"-i",
		src,
		"-frames:v",
		"1",
		"-vf",
		fit(w, h) + mark,
		"-f",
		"image2pipe",
		"-c:v",
		o.jpeg ? "mjpeg" : "png",
		...o.jpeg ? ["-q:v", "3"] : [],
		"-"
	]));
	return out;
}
async function gops(tools, dir, src, enc) {
	const d = join(dir, basename(src, ".mp4") + "." + enc + ".gops");
	if (existsSync(join(d, "done"))) return d;
	mkdirSync(d, { recursive: true });
	const n = await probeFrames(tools, src);
	const at = [];
	for (let i = 15; i < n; i += 15) at.push(i);
	await ff(tools, [
		"-i",
		src,
		"-c",
		"copy",
		"-an",
		"-f",
		"segment",
		"-segment_format",
		"mp4",
		"-reset_timestamps",
		"1",
		...at.length ? ["-segment_frames", at.join(",")] : [],
		join(d, "%05d.mp4")
	]);
	writeFileSync(join(d, "done"), "");
	return d;
}
/** Frames [a, b) of src, exactly, re-encoded. */
async function reencode(tools, dir, src, a, b, fps, enc) {
	const name = (e) => `${basename(src, ".mp4")}_${e}_${a}_${b}.mp4`;
	const out = join(dir, name(enc));
	if (existsSync(out)) return out;
	const g0 = Math.floor(a / 15) * 15;
	let used;
	try {
		used = await ffVideo(tools, (e) => [
			"-ss",
			(g0 / fps).toFixed(6),
			"-i",
			src,
			"-vf",
			`trim=start_frame=${a - g0}:end_frame=${b - g0},setpts=PTS-STARTPTS`,
			...encodeArgs(fps, e),
			"-an",
			join(dir, name(e) + ".tmp.mp4")
		], enc);
	} catch (e) {
		for (const x of /* @__PURE__ */ new Set([enc, "libx264"])) rmSync(join(dir, name(x) + ".tmp.mp4"), { force: true });
		throw e;
	}
	if (used !== enc) rmSync(join(dir, name(enc) + ".tmp.mp4"), { force: true });
	const final = join(dir, name(used));
	renameSync(final + ".tmp.mp4", final);
	return final;
}
async function pieces(tools, dir, src, a, b, fps, enc, encoded) {
	if (b <= a) return [];
	if (encoded && encoded !== enc) return [await reencode(tools, dir, src, a, b, fps, enc)];
	const k0 = Math.ceil(a / 15) * 15;
	const k1 = Math.floor(b / 15) * 15;
	if (k0 >= k1) return [await reencode(tools, dir, src, a, b, fps, enc)];
	const d = await gops(tools, dir, src, enc);
	const out = [];
	if (a < k0) out.push(await reencode(tools, dir, src, a, k0, fps, enc));
	for (let i = k0 / 15; i < k1 / 15; i++) out.push(join(d, String(i).padStart(5, "0") + ".mp4"));
	if (k1 < b) out.push(await reencode(tools, dir, src, k1, b, fps, enc));
	return out;
}
async function crossfade(tools, dir, sx, bx, sy, cy, n, fps, enc) {
	const name = (e) => `x_${basename(sx, ".mp4")}_${bx}_${basename(sy, ".mp4")}_${cy}_${n}_${e}.mp4`;
	const out = join(dir, name(enc));
	if (existsSync(out)) return out;
	const ax = await reencode(tools, dir, sx, bx - n, bx, fps, enc);
	const ay = await reencode(tools, dir, sy, cy, cy + n, fps, enc);
	let used;
	try {
		used = await ffVideo(tools, (e) => [
			"-i",
			ax,
			"-i",
			ay,
			"-filter_complex",
			`[0:v][1:v]xfade=transition=fade:duration=${(n / fps).toFixed(6)}:offset=0,trim=end_frame=${n}`,
			...encodeArgs(fps, e),
			"-an",
			join(dir, name(e) + ".tmp.mp4")
		], enc);
	} catch (e) {
		for (const x of /* @__PURE__ */ new Set([enc, "libx264"])) rmSync(join(dir, name(x) + ".tmp.mp4"), { force: true });
		throw e;
	}
	if (used !== enc) rmSync(join(dir, name(enc) + ".tmp.mp4"), { force: true });
	const final = join(dir, name(used));
	renameSync(final + ".tmp.mp4", final);
	return final;
}
/** Where each item starts in the Cut, and how long the Cut is, in frames. */
function layout(items) {
	const starts = [];
	let f = 0;
	for (const it of items) {
		f -= it.xfadeIn || 0;
		starts.push(f);
		f += it.out - it.in;
	}
	return {
		starts,
		frames: f
	};
}
var mixed = (m) => !!m && (!!m.musicGain || !!m.musicFadeIn || !!m.musicFadeOut || !!m.clips?.length);
/** What a Cut is made of; the music by its file's size and time too, so a new mix at the same path is a new Cut. */
function cutKey(items, music, musicIn = 0, fps = 30, mix, audio, encoder = "libx264") {
	return createHash("sha1").update(JSON.stringify([
		items.map((i) => [
			basename(i.file),
			i.in,
			i.out,
			i.xfadeIn || 0
		]),
		music || "",
		musicStamp(music),
		...audio ? [audio] : [],
		...music && musicIn > 0 ? [musicIn] : [],
		...fps !== 30 ? [rateArg(fps)] : [],
		{ encoder },
		...mixed(mix) ? [{ render: "adelay-samples-1" }, {
			...mix,
			clips: mix.clips?.map((c) => ({
				...c,
				file: c.file,
				stamp: musicStamp(c.file)
			}))
		}] : []
	])).digest("hex").slice(0, 12);
}
/** An ease as an FFmpeg expression of u (0..1). */
function easeExpr(e, u) {
	switch (e) {
		case "hold": return "0";
		case "easeIn": return `pow(${u},3)`;
		case "easeOut": return `(1-pow(1-${u},3))`;
		case "easeInOut": return `if(lt(${u},0.5),4*pow(${u},3),1-pow(2-2*${u},3)/2)`;
		default: return u;
	}
}
/** A level in dB as FFmpeg's volume filter: a constant, or its keys eased frame by frame over the sound's own time. */
function volumeFilter(gain) {
	if (gain === void 0 || gain === 0) return "";
	if (typeof gain === "number") return `volume=${gain}dB`;
	const k = gain;
	const n = (x) => +x.toFixed(6);
	let expr = String(n(k[k.length - 1].v));
	for (let i = k.length - 1; i > 0; i--) {
		const a = k[i - 1];
		const b = k[i];
		const u = `((t-${n(a.t)})/${n(b.t - a.t)})`;
		expr = `if(lt(t,${n(b.t)}),${n(a.v)}+${n(b.v - a.v)}*${easeExpr(a.ease, u)},${expr})`;
	}
	expr = `if(lt(t,${n(k[0].t)}),${n(k[0].v)},${expr})`;
	return `volume=volume='pow(10,(${expr})/20)':eval=frame`;
}
/** The sample rate every sound under the Cut is mixed at; `aformat` brings each into it before its delay. */
var MIX_RATE = 48e3;
/** The filter that mixes the music and the sounds under a Cut `len` seconds long; the inputs from 1 on. */
function mixFilter(music, mix, len, fps) {
	const chains = [];
	const fmt = `aformat=sample_rates=${MIX_RATE}:channel_layouts=stereo`;
	const fades = (fi, fo, d) => [fi ? `afade=t=in:st=0:d=${fi.toFixed(3)}` : "", fo ? `afade=t=out:st=${Math.max(0, d - fo).toFixed(3)}:d=${fo.toFixed(3)}` : ""].filter(Boolean);
	let i = 1;
	if (music) {
		chains.push(`[${i}:a]${[
			fmt,
			volumeFilter(mix?.musicGain),
			...fades(mix?.musicFadeIn, mix?.musicFadeOut, len)
		].filter(Boolean).join(",")}[s${i}]`);
		i++;
	}
	for (const c of mix?.clips ?? []) {
		const at = c.start / fps;
		const d = c.out !== void 0 ? c.out - (c.in ?? 0) : Math.max(0, len - at);
		chains.push(`[${i}:a]${[
			`atrim=start=${(c.in ?? 0).toFixed(6)}${c.out !== void 0 ? `:end=${c.out.toFixed(6)}` : ""}`,
			"asetpts=PTS-STARTPTS",
			fmt,
			volumeFilter(c.gain),
			...fades(c.fadeIn, c.fadeOut, d),
			at > 0 ? `adelay=delays=${Math.round(c.start * MIX_RATE / fps)}S:all=1` : ""
		].filter(Boolean).join(",")}[s${i}]`);
		i++;
	}
	const n = i - 1;
	const ins = Array.from({ length: n }, (_, k) => `[s${k + 1}]`).join("");
	return `${chains.join(";")};${ins}amix=inputs=${n}:normalize=0:duration=longest:dropout_transition=0,atrim=end=${len.toFixed(6)}[mix]`;
}
function musicStamp(music) {
	if (!music) return "";
	try {
		const st = statSync(music);
		return `${st.size}:${st.mtimeMs}`;
	} catch {
		return "missing";
	}
}
/** A Cut from scene renders; the same items and music give the same file, made once. */
async function assemble(tools, partsDir, outDir, items, music, musicIn = 0, fps = 30, mix, audio, pinned) {
	const enc = pinned ?? videoEncoder(tools);
	const key = cutKey(items, music, musicIn, fps, mix, audio?.identity, enc);
	const out = join(outDir, `cut-${key}.mp4`);
	const { starts, frames } = layout(items);
	if (existsSync(out)) return {
		file: out,
		frames,
		starts,
		key,
		reused: true,
		parts: 0,
		reencoded: 0
	};
	mkdirSync(partsDir, { recursive: true });
	mkdirSync(outDir, { recursive: true });
	const parts = [];
	for (let i = 0; i < items.length; i++) {
		const s = items[i];
		const nIn = s.xfadeIn || 0;
		const nOut = items[i + 1]?.xfadeIn || 0;
		if (nIn) parts.push(await crossfade(tools, partsDir, items[i - 1].file, items[i - 1].out, s.file, s.in, nIn, fps, enc));
		parts.push(...await pieces(tools, partsDir, s.file, s.in + nIn, s.out - nOut, fps, enc, s.encoded));
	}
	if (videoEncoder(tools) !== enc) throw encoderChanged();
	const list = out + ".txt";
	writeFileSync(list, parts.map((p) => `file '${p.replace(/\\/g, "/").replace(/'/g, "'\\''")}'\n`).join(""));
	const sound = !!music || !!mix?.clips?.length;
	const video = sound ? out + ".v.mp4" : out + ".tmp.mp4";
	try {
		await ff(tools, [
			"-f",
			"concat",
			"-safe",
			"0",
			"-i",
			list,
			"-c",
			"copy",
			"-movflags",
			"+faststart",
			video
		]);
		const len = frames / fps;
		if (music && !mixed(mix)) await ff(tools, [
			"-i",
			video,
			...musicIn > 0 ? ["-ss", musicIn.toFixed(3)] : [],
			"-i",
			music,
			"-map",
			"0:v",
			"-map",
			"1:a",
			"-c:v",
			"copy",
			"-c:a",
			"aac",
			"-b:a",
			"192k",
			"-t",
			len.toFixed(6),
			"-movflags",
			"+faststart",
			out + ".tmp.mp4"
		]);
		else if (sound) await ff(tools, [
			"-i",
			video,
			...[...music ? [
				...musicIn > 0 ? ["-ss", musicIn.toFixed(3)] : [],
				"-i",
				music
			] : [], ...(mix?.clips ?? []).flatMap((c) => ["-i", c.file])],
			"-filter_complex",
			mixFilter(!!music, mix, len, fps),
			"-map",
			"0:v",
			"-map",
			"[mix]",
			"-c:v",
			"copy",
			"-c:a",
			"aac",
			"-b:a",
			"192k",
			"-t",
			len.toFixed(6),
			"-movflags",
			"+faststart",
			out + ".tmp.mp4"
		]);
		const drift = audio ? await audio.status() : "same";
		if (drift !== "same") {
			rmSync(out + ".tmp.mp4", { force: true });
			throw new Error(drift === "unavailable" ? "Sound sources became unavailable during assembly" : drift === "unstable" ? "Sound sources could not be read again during assembly. Try again." : "Sound sources changed during assembly");
		}
		renameSync(out + ".tmp.mp4", out);
	} finally {
		rmSync(list, { force: true });
		if (sound) rmSync(video, { force: true });
	}
	return {
		file: out,
		frames,
		starts,
		key,
		reused: false,
		parts: parts.length,
		reencoded: parts.filter((p) => !p.includes(".gops")).length
	};
}
/** One exact frame of a file, as a PNG. */
async function frameOf(tools, file, frame, out, fps = 30) {
	const g0 = Math.floor(frame / 15) * 15;
	await ff(tools, [
		"-ss",
		(g0 / fps).toFixed(6),
		"-i",
		file,
		"-vf",
		`select=eq(n\\,${frame - g0})`,
		"-frames:v",
		"1",
		out
	]);
	return out;
}
/** A still for Home's card: one frame of a file, 640 wide, as a JPEG (written beside, then moved in, so a reader never sees half of it). */
async function poster(tools, file, frame, out, fps = 30) {
	const tmp = `${out}.${process.pid}.${Date.now()}.jpg`;
	try {
		await ff(tools, [
			"-ss",
			(frame / fps).toFixed(6),
			"-i",
			file,
			"-frames:v",
			"1",
			"-vf",
			"scale=640:-2",
			"-q:v",
			"4",
			tmp
		]);
		renameSync(tmp, out);
	} finally {
		rmSync(tmp, { force: true });
	}
	return out;
}
/** A frame with a picture laid over it at its own size (what the person drew on it, transparent elsewhere), as a PNG. */
async function drawOver(tools, frame, over, out) {
	await ff(tools, [
		"-i",
		frame,
		"-i",
		over,
		"-filter_complex",
		"[1:v][0:v]scale2ref[o][f];[f][o]overlay=format=auto",
		"-frames:v",
		"1",
		out
	]);
	return out;
}
/**
* Frames of a file (by number, at the file's own rate) tiled into one JPEG, `cols` across, each `width` pixels
* wide: a contact sheet of a stretch of a Cut.
*/
async function contactSheet(tools, file, frames, o) {
	const cols = Math.max(1, Math.min(o.cols, frames.length));
	const rows = Math.ceil(frames.length / cols);
	const pick = frames.map((f) => `eq(n\\,${Math.max(0, Math.round(f))})`).join("+");
	return capture(tools.ffmpeg, [
		"-hide_banner",
		"-loglevel",
		"error",
		"-i",
		file,
		"-an",
		"-vf",
		`select=${pick},scale=${o.width & -2}:-2,tile=${cols}x${rows}:padding=4:color=0x111111`,
		"-frames:v",
		"1",
		"-fps_mode",
		"vfr",
		"-f",
		"image2pipe",
		"-c:v",
		"mjpeg",
		"-q:v",
		"3",
		"-"
	]);
}
/**
* A render's filmstrip, for the shot strips: every `every`th frame (at most four a second, at most 240 tiles) letterboxed
* into STRIP_W×STRIP_H tiles in one row of one JPEG. The strips draw from it instead of seeking the video, so an
* 80-shot Cut scrolls and zooms without a decoder per still.
*/
async function filmstrip(tools, file, out, frames, fps) {
	const every = Math.max(1, Math.round(fps / 4), Math.ceil(frames / 240));
	const count = Math.max(1, Math.ceil(Math.max(1, frames) / every));
	const tmp = `${out}.part`;
	await ff(tools, [
		"-i",
		file,
		"-an",
		"-vf",
		`select=not(mod(n\\,${every})),scale=128:72:force_original_aspect_ratio=decrease,pad=128:72:(ow-iw)/2:(oh-ih)/2:color=black,tile=${count}x1`,
		"-frames:v",
		"1",
		"-fps_mode",
		"vfr",
		"-q:v",
		"5",
		"-f",
		"image2",
		"-c:v",
		"mjpeg",
		tmp
	]).catch((e) => {
		try {
			rmSync(tmp, { force: true });
		} catch {}
		throw e;
	});
	renameSync(tmp, out);
	return {
		every,
		count
	};
}
/** Loudness per frame (0..1) of a file's audio, for the music lane. */
async function peaks(tools, file, frames, fps = 30) {
	const SR = 3e3;
	const b = await capture(tools.ffmpeg, [
		"-hide_banner",
		"-loglevel",
		"error",
		"-i",
		file,
		"-vn",
		"-ac",
		"1",
		"-ar",
		String(SR),
		"-f",
		"s16le",
		"-"
	]);
	const per = SR / fps;
	const out = new Array(frames).fill(0);
	for (let i = 0; i < b.length >> 1; i++) {
		const f = Math.floor(i / per);
		if (f >= frames) break;
		const v = Math.abs(b.readInt16LE(i * 2)) / 32768;
		if (v > out[f]) out[f] = v;
	}
	return out.map((v) => Math.round(v * 100) / 100);
}
var PROXY_EXT = {
	video: ".mp4",
	image: ".jpg",
	audio: ".m4a"
};
var PROXY_MIME = {
	video: "video/mp4",
	image: "image/jpeg",
	audio: "audio/mp4"
};
/** The FFmpeg arguments for a small copy: clips 960 wide (quality 28, AAC 96k, playable while it loads), stills a 1600-wide JPEG, sounds AAC 96k. */
function proxyArgs(kind, src, out, encoder = "libx264") {
	if (kind === "image") return [
		"-i",
		src,
		"-vf",
		"scale='min(1600,iw)':-2",
		"-frames:v",
		"1",
		"-q:v",
		"3",
		out
	];
	if (kind === "audio") return [
		"-i",
		src,
		"-vn",
		"-c:a",
		"aac",
		"-b:a",
		"96k",
		out
	];
	return [
		"-i",
		src,
		"-map",
		"0:v:0",
		"-map",
		"0:a:0?",
		"-vf",
		"scale='min(960,iw)':-2",
		...encoder === "h264_nvenc" ? [
			"-c:v",
			"h264_nvenc",
			"-preset",
			"p4",
			"-tune",
			"hq",
			"-rc",
			"vbr",
			"-cq",
			"28",
			"-b:v",
			"0",
			"-pix_fmt",
			"yuv420p"
		] : [
			"-c:v",
			"libx264",
			"-preset",
			"veryfast",
			"-crf",
			"28",
			"-pix_fmt",
			"yuv420p"
		],
		"-c:a",
		"aac",
		"-b:a",
		"96k",
		"-movflags",
		"+faststart",
		out
	];
}
/** A small copy of a file for the phone (never the master), written beside and then moved in so a reader never sees half of it. */
async function proxyOf(tools, src, out, kind) {
	const tmp = `${out}.${process.pid}.${Date.now()}${PROXY_EXT[kind]}`;
	try {
		if (kind === "video") await ffVideo(tools, (enc) => proxyArgs(kind, src, tmp, enc));
		else await ff(tools, proxyArgs(kind, src, tmp));
		renameSync(tmp, out);
	} finally {
		rmSync(tmp, { force: true });
	}
	return out;
}
// src/main/hostFiles.ts
/**
* Saving a file that lives on the Hermes host: its name for the save dialog,
* the dashboard path it's read from, a data URL's bytes for a Hermes
* without /api/fs/download, and the download written into place whole.
*/
/** How long a download may go without a byte before the save gives up. */
var DOWNLOAD_IDLE_MS = 6e4;
/**
* Streams a download to `destination` through a `.conduit-part` file beside
* it, renamed into place only once every byte is in. A transfer cut short, or
* one that sends nothing for `idleMs`, removes the part and throws, so the
* chosen path never holds a truncated file and a file already there is left
* as it was (desktop#206). Each save has its own part file (24 random bits),
* so two saves to the same path practically never write into one (about one
* in 16.7 million for two at once), and it's flushed to disk before the
* rename, so a crash can't leave an empty file in its place (desktop#216).
* Its name stays short (a Windows path near MAX_PATH), and part files of the
* same destination a crash left over a day ago are swept as a save starts.
* `abort` stops the request that feeds `body`.
*/
async function streamToFile(body, destination, abort, idleMs = DOWNLOAD_IDLE_MS) {
	const part = `${destination}.${randomBytes(3).toString("hex")}.conduit-part`;
	await sweepStaleParts(destination);
	let timer;
	const stalled = new Transform({ transform(chunk, _encoding, done) {
		arm();
		done(null, chunk);
	} });
	const arm = () => {
		clearTimeout(timer);
		timer = setTimeout(() => {
			abort?.();
			stalled.destroy(/* @__PURE__ */ new Error("The download stopped sending."));
		}, idleMs);
	};
	arm();
	try {
		await pipeline$1(Readable.fromWeb(body), stalled, createWriteStream(part));
		const written = await open(part, "r+");
		try {
			await written.sync();
		} finally {
			await written.close();
		}
		await rename(part, destination);
	} catch (error) {
		await rm(part, { force: true }).catch(() => void 0);
		throw error;
	} finally {
		clearTimeout(timer);
	}
}
/**
* A part file's name after its destination's, as each build named it:
* `.<6 hex>.conduit-part` now, `.<pid>-<8 hex>.conduit-part` and a bare
* `.conduit-part` before (desktop#238, desktop#213). So `foo.txt`'s sweep
* never takes `foo.txt.bak.<hex>.conduit-part`, another destination's.
*/
var PART_SUFFIX = /^(?:[0-9a-f]{6}\.|\d+-[0-9a-f]{8}\.)?conduit-part$/;
/**
* Whether `name` is one of `destination`'s part files. On Windows and the
* Mac, whose folders ignore case, `Report.png`'s save takes `report.png`'s
* leftovers too.
*/
function isPartOf(name, destination, caseless = process.platform === "win32" || process.platform === "darwin") {
	const prefix = `${basename(destination)}.`;
	const head = name.slice(0, prefix.length);
	return (caseless ? head.toLowerCase() === prefix.toLowerCase() : head === prefix) && PART_SUFFIX.test(name.slice(prefix.length));
}
/** Removes `destination`'s part files older than STALE_PART_MS, left by a save a crash cut off. */
async function sweepStaleParts(destination, now = Date.now()) {
	const dir = dirname(destination);
	try {
		for (const name of await readdir(dir)) {
			if (!isPartOf(name, destination)) continue;
			const path = join(dir, name);
			const info = await stat(path).catch(() => null);
			if (info && now - info.mtimeMs > 864e5) await rm(path, { force: true }).catch(() => void 0);
		}
	} catch {}
}
// src/main/studio/hermes.ts
/**
* Hermes bots in Conduit Studio. A bot calls the plugin's conduit_studio tool
* on its own Hermes; the plugin queues the call (hermes-conduit-notifier's
* studio_store.py) and this relay, one long poll per dashboard Conduit is
* connected to, takes it, runs it as the matching Studio tool for that bot
* and answers. A publish's file is downloaded before the call runs and a
* fetch's uploaded before it's answered, so the bot never moves files and the
* production never leaves this computer.
*
* It also reaches the bots: "changes are waiting" goes into the chat the bot
* last called from, as a hidden turn (or a steer when a turn is running), over
* the same connection.
*/
var BASE$2 = "/api/plugins/conduit_push";
/** A poll is held open this long by the plugin; the request waits a little longer. */
var WAIT_S = 25;
/** A plugin without Studio is asked again after this (it may be updated). */
var RECHECK_MS = 6e5;
var MAX_UPLOAD_BYTES$1 = 1073741824;
var TOOLS = {
	join: "studio_join",
	notes: "studio_notes",
	ack: "studio_ack",
	reply: "studio_reply",
	need: "studio_need",
	suggest: "studio_suggest",
	status: "studio_status",
	publish: "studio_publish",
	classify: "studio_classify",
	find: "studio_find",
	fetch: "studio_fetch",
	plan: "studio_plan",
	board: "studio_board",
	page: "studio_page",
	sources: "studio_sources",
	transcript: "studio_transcript",
	frames: "studio_frames",
	stage_state: "studio_stage_state",
	rhythm: "studio_rhythm"
};
var wait = (ms, signal) => new Promise((done) => {
	if (signal.aborted) return done();
	const stop = () => (clearTimeout(timer), done());
	const timer = setTimeout(() => (signal.removeEventListener("abort", stop), done()), ms);
	signal.addEventListener("abort", stop, { once: true });
});
var sizeWords = (bytes) => bytes >= 1024 ** 3 ? `${+(bytes / 1024 ** 3).toFixed(1)} GB` : bytes >= 1024 ** 2 ? `${+(bytes / 1024 ** 2).toFixed(1)} MB` : `${bytes} bytes`;
/**
* A bounded copy of a download: past `max` bytes the stream fails, so a runaway file can't fill the disk. `larger`
* words that for a person; a bot is told in English.
*/
function capped(body, max, larger) {
	let seen = 0;
	return body.pipeThrough(new TransformStream({ transform(chunk, out) {
		seen += chunk.byteLength;
		if (seen > max) out.error(new Error(larger ? larger(sizeWords(max)) : `that file is larger than ${sizeWords(max)}`));
		else out.enqueue(chunk);
	} }));
}
/** Strings that name this computer's files or loopback pages: a bot on another host gets the file's name only. */
var LOCAL_URL = /^(https?:\/\/(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(\/|$)|file:\/\/)/i;
var ABSOLUTE = /^(\/|[A-Za-z]:[\\/]|\\\\)/;
function forRemote(value, roots) {
	if (typeof value === "string") {
		if (LOCAL_URL.test(value)) return void 0;
		if (ABSOLUTE.test(value)) return basename(value.replace(/\\/g, "/"));
		let text = value;
		for (const root of roots) if (root.length > 3) text = text.split(root).join("…");
		return text;
	}
	if (Array.isArray(value)) return value.map((v) => forRemote(v, roots)).filter((v) => v !== void 0);
	if (value && typeof value === "object") {
		const out = {};
		for (const [k, v] of Object.entries(value)) {
			const kept = forRemote(v, roots);
			if (kept !== void 0) out[k] = kept;
		}
		return out;
	}
	return value;
}
/** The start of a path of this computer: /…, C:\… or C:/…, \\server\… (not //host, a web address without its scheme). */
var PATH_START = String.raw`(?:\/(?!\/)|[A-Za-z]:[\\/]|\\\\)`;
/** Quoted (Node's file errors): up to the quote that ends it, so a quote inside a folder's name doesn't cut it short. */
var QUOTED_PATH = new RegExp(String.raw`(['"\x60])(${PATH_START}[^\n]*?)\1(?=$|[\s,.;:)\]])`, "g");
/** At the start of a line up to ": " (FFmpeg's "path: message"), spaces and all. */
var LEAD_PATH = new RegExp(String.raw`^(${PATH_START}[^\n'"\x60]*?)(?=:\s)`, "gm");
/** Bare after a colon, to the end of the line ("no such file: <path>"), spaces and all. */
var TAIL_PATH = new RegExp(String.raw`(:\s+)(${PATH_START}[^\n'"\x60]*?)\s*$`, "gm");
/** Bare (FFmpeg's and others' "path: message"): a run with no spaces. */
var BARE_PATH = new RegExp(String.raw`(^|[\s(=\[])(${PATH_START}[^\s'"\x60,;)\]]+?)(?=:?(?:$|[\s,;)\]]))`, "g");
var fileName = (path) => basename(path.replace(/\\/g, "/"));
/** An error a bot reads: a path of this computer in it, quoted or not, becomes its file name. */
function remoteMessage(message, roots = [homedir(), tmpdir()]) {
	const named = message.replace(QUOTED_PATH, (_m, q, path) => `${q}${fileName(path)}${q}`).replace(LEAD_PATH, (_m, path) => fileName(path)).replace(TAIL_PATH, (_m, lead, path) => `${lead}${fileName(path)}`).replace(BARE_PATH, (_m, lead, path) => `${lead}${fileName(path)}`);
	return String(forRemote(named, roots) ?? "");
}
var HermesRelay = class {
	deps;
	loops = /* @__PURE__ */ new Map();
	timer = null;
	/** Dashboards whose plugin has no Studio, and when to ask again. */
	without = /* @__PURE__ */ new Map();
	/** Each Studio dashboard's capabilities, as it last listed them. */
	caps = /* @__PURE__ */ new Map();
	constructor(deps) {
		this.deps = deps;
	}
	start() {
		if (this.timer) return;
		this.sync();
		this.timer = setInterval(() => this.sync(), 5e3);
		this.timer.unref?.();
	}
	/** Stops polling and tells each plugin Studio is off here, so what waits is answered at once. */
	stop() {
		if (this.timer) clearInterval(this.timer);
		this.timer = null;
		const id = this.deps.computer().id;
		for (const [host, loop] of this.loops) {
			loop.abort();
			const link = this.deps.link(host);
			if (link?.isOpen()) link.http("DELETE", `${BASE$2}/studio/computer?computer=${encodeURIComponent(id)}`).catch(() => {});
		}
		this.loops.clear();
	}
	/** A poll for every connected dashboard, none for one that's gone. */
	sync() {
		const want = new Set(this.deps.hosts());
		for (const [host, loop] of this.loops) if (!want.has(host)) {
			loop.abort();
			this.loops.delete(host);
			this.caps.delete(host);
			this.without.delete(host);
			const link = this.deps.link(host);
			if (link?.isOpen()) link.http("DELETE", `${BASE$2}/studio/computer?computer=${encodeURIComponent(this.deps.computer().id)}`).catch(() => {});
		}
		for (const host of want) if (!this.loops.has(host)) {
			const loop = new AbortController();
			this.loops.set(host, loop);
			this.poll(host, loop.signal);
		}
	}
	/** Whether a dashboard Studio polls listed a capability (the plugin keeping films there: studio-films). */
	has(host, capability) {
		return this.loops.has(host) && !!this.caps.get(host)?.includes(capability);
	}
	/**
	* Whether a dashboard's plugin has Studio, read from its capabilities. `again` is the read every RECHECK_MS of one
	* that has it (a plugin updated in place, without a restart, lists what it gained): one that doesn't answer keeps
	* what it listed, so a blip never stops the poll.
	*/
	async serves(host, link, again = false, signal) {
		const until = this.without.get(host);
		if (!again && until && Date.now() < until) return false;
		let caps = [];
		try {
			const status = await link.http("GET", `${BASE$2}/capabilities`, void 0, 15e3, signal);
			caps = Array.isArray(status?.capabilities) ? status.capabilities : [];
		} catch {
			if (again || signal?.aborted) return again;
		}
		if (signal?.aborted) return false;
		if (caps.includes("studio")) {
			this.without.delete(host);
			const before = this.caps.get(host) ?? [];
			const now = caps.filter((c) => typeof c === "string");
			this.caps.set(host, now);
			try {
				this.deps.listed?.(host, now, before);
			} catch (e) {
				console.warn("Conduit Studio: a host’s capabilities listener failed:", e.message);
			}
			return true;
		}
		this.caps.delete(host);
		this.without.set(host, Date.now() + RECHECK_MS);
		return false;
	}
	async poll(host, signal) {
		let backoff = 2e3;
		let checked = false;
		let checkedAt = 0;
		while (!signal.aborted) {
			const link = this.deps.link(host);
			if (!link?.isOpen()) {
				checked = false;
				this.caps.delete(host);
				await wait(5e3, signal);
				continue;
			}
			if (!checked || Date.now() - checkedAt >= RECHECK_MS) {
				if (!await this.serves(host, link, checked, signal)) {
					checked = false;
					await wait(RECHECK_MS, signal);
					continue;
				}
				checked = true;
				checkedAt = Date.now();
			}
			const me = this.deps.computer();
			const q = new URLSearchParams({
				computer: me.id,
				name: me.name,
				platform: me.platform,
				wait: String(WAIT_S)
			});
			try {
				const got = await link.http("GET", `${BASE$2}/studio/next?${q}`, void 0, 4e4, signal);
				backoff = 2e3;
				for (const call of got?.requests ?? []) this.handle(host, link, call);
				const films = Array.isArray(got?.films) ? got.films.filter((f) => typeof f === "string") : [];
				if (films.length && this.deps.films) {
					this.deps.films(host, films);
					await wait(1e3, signal);
				}
			} catch (e) {
				if (signal.aborted) return;
				if (e.code === 404) checked = false;
				await wait(backoff, signal);
				backoff = Math.min(6e4, backoff * 2);
			}
		}
	}
	/** One call: runs it, and answers it whatever happens. */
	async handle(host, link, call) {
		const me = this.deps.computer();
		const answer = await this.run(host, link, call).catch((e) => ({
			ok: false,
			code: "refused",
			message: remoteMessage(String(e?.message ?? e))
		}));
		try {
			await link.http("POST", `${BASE$2}/studio/result`, {
				computer: me.id,
				id: call.id,
				result: answer
			}, 6e4);
		} catch (e) {
			console.warn("Conduit Studio: an answer to a bot did not arrive:", e.message);
		}
	}
	async run(host, link, call) {
		const tool = TOOLS[call.tool];
		if (!tool) return {
			ok: false,
			code: "bad_action",
			message: `Studio has no ${call.tool}`
		};
		const info = {
			kind: "hermes",
			name: (call.bot || call.profile || "Hermes").slice(0, 64),
			sessionId: call.session || void 0,
			host,
			profile: call.profile || "default",
			...call.chat ? { chatTitle: call.chat.slice(0, 200) } : {}
		};
		const args = { ...call.args ?? {} };
		const me = this.deps.computer();
		const q = `computer=${encodeURIComponent(me.id)}&id=${encodeURIComponent(call.id)}`;
		let incoming = null;
		try {
			if (call.tool === "publish") {
				const dir = this.deps.incoming();
				mkdirSync(dir, { recursive: true });
				const ext = extname(call.blob?.name ?? "").toLowerCase().replace(/[^.\w]/g, "").slice(0, 10);
				incoming = join(dir, `${randomBytes(8).toString("hex")}${ext}`);
				const response = await link.studioFile(`${BASE$2}/studio/blob?${q}`);
				if (!response.body) throw new Error("the file did not arrive");
				if (Number(response.headers.get("content-length") ?? 0) > MAX_UPLOAD_BYTES$1) throw new Error(`that file is larger than ${sizeWords(MAX_UPLOAD_BYTES$1)}`);
				await streamToFile(capped(response.body, MAX_UPLOAD_BYTES$1), incoming);
				args.path = incoming;
			}
			const { production, out } = await this.deps.call(tool, args, info);
			const { images, ...rest } = out;
			if (call.tool === "fetch" && typeof rest.upload === "string") {
				const file = rest.upload;
				delete rest.upload;
				if (statSync(file).size > MAX_UPLOAD_BYTES$1) throw new Error(`that file is larger than ${sizeWords(MAX_UPLOAD_BYTES$1)}`);
				const bytes = await readFile(file);
				await link.upload(`${BASE$2}/studio/blob?${q}`, new Uint8Array(bytes.buffer, bytes.byteOffset, bytes.byteLength));
			}
			const roots = [production.folder, homedir()].filter((r) => !!r);
			return {
				ok: true,
				production: production.title,
				data: forRemote(rest, roots),
				images: (images ?? []).map((i) => ({
					caption: forRemote(i.caption, roots),
					b64: i.b64,
					mime: i.mime
				}))
			};
		} finally {
			if (incoming) rmSync(incoming, { force: true });
		}
	}
	/** Whether a poke reaches a bot now: its dashboard is connected and it called from a chat. */
	capabilities(a) {
		if (!a.host || !a.sessionId) return {
			live: false,
			why: "it gets changes when it next checks"
		};
		if (!this.deps.link(a.host)?.isOpen()) return {
			live: false,
			why: "Conduit isn’t connected to its Hermes now; it gets changes when it next checks"
		};
		const host = a.host;
		const busy = [a.chat, a.sessionId].some((id) => !!id && !!this.deps.running?.(host, id));
		return {
			live: true,
			why: "",
			...busy ? { busy } : {}
		};
	}
	/** "Changes are waiting" in the bot's chat: a steer of a running turn, else a hidden turn of its own. */
	async poke(a, text) {
		const link = a.host ? this.deps.link(a.host) : null;
		if (!link?.isOpen() || !a.sessionId) return {
			ok: false,
			why: "its Hermes is not connected"
		};
		const profile = a.profile && a.profile !== "default" ? { profile: a.profile } : {};
		try {
			const snapshot = await link.rpc("session.resume", {
				session_id: a.sessionId,
				cols: 96,
				source: "desktop",
				omit_messages: true,
				...profile
			});
			if (snapshot?.running === true) {
				const generation = typeof snapshot.execution_generation === "number" ? { execution_generation: snapshot.execution_generation } : {};
				await link.rpc("session.steer", {
					session_id: a.sessionId,
					text,
					...profile,
					...generation
				});
				return { ok: true };
			}
			try {
				await link.rpc("prompt.submit", {
					session_id: a.sessionId,
					text,
					display_kind: "hidden",
					...profile
				});
			} catch (e) {
				if (!/display_kind/.test(e.message ?? "")) throw e;
				await link.rpc("prompt.submit", {
					session_id: a.sessionId,
					text,
					...profile
				});
			}
			return { ok: true };
		} catch (e) {
			return {
				ok: false,
				why: e.message || "Hermes refused it"
			};
		}
	}
};
function reachWith(local, relay, codex = () => null, claude = () => null) {
	const started = (a) => a.kind === "codex" ? codex() : a.kind === "claude-code" && a.sessionId?.startsWith("studio-claude-") ? claude() : null;
	return {
		capabilities(a) {
			if (a.kind === "hermes") return relay()?.capabilities(a) ?? {
				live: false,
				why: "it gets changes when it next checks"
			};
			const c = started(a);
			if (c) return c.capabilities(a);
			return local.capabilities(a);
		},
		poke(a, text) {
			if (a.kind === "hermes") return relay()?.poke(a, text) ?? Promise.resolve({
				ok: false,
				why: "Studio is off"
			});
			const c = started(a);
			if (c) return c.poke(a, text);
			return local.poke(a, text);
		}
	};
}
// src/main/studio/pages.ts
/**
* The Plan's pages: the film written down (Start here, the script, the characters and look, the decisions), so a new
* agent can walk in, read them and know what's going on. Each page is a Markdown file in the production's Plan
* folder, readable and editable outside Studio; Studio keeps earlier versions of each (who changed it, when) under
* .conduit-studio, and keeps a "where it stands" part of Start here up to date itself, between two markers.
*/
var PLAN_DIR = "Plan";
/** Most a page may hold, in characters. */
var MAX_PAGE = 1e5;
var MAX_PAGES = 60;
/** A save refused because the page changed since the writer read it (the window keeps their words). */
var PAGE_CHANGED = "This page changed while you were editing it.";
/** A film whose folder was removed outside Studio: writers refuse rather than make the folder again. */
var FOLDER_GONE = "This film’s folder is gone; nothing more can be saved in it.";
/** The lines around the part of Start here Studio writes; what's between them is replaced at each update. */
var FACTS_OPEN = "<!-- Studio keeps this part up to date from the production. Edits here are replaced. -->";
var FACTS_CLOSE = "<!-- end of the part Studio keeps -->";
/** Why a page name can't be a file name here, if it can't. */
function pageNameProblem(name) {
	if (!name) return "name the page, e.g. \"Script\"";
	if (name.length > 60) return "a page name is at most 60 characters";
	if (/[<>:"/\\|?*\u0000-\u001f]/.test(name) || /^\.|\.$|^\s|\s$/.test(name)) return "a page name can’t hold < > : \" / \\ | ? * or start or end with a dot or a space";
	if (/^(con|prn|aux|nul|com\d|lpt\d)$/i.test(name)) return `“${name}” can’t be a file name on Windows`;
	return null;
}
/** The page's text without the part Studio keeps (and the blank line after it); left whole unless both markers are there. */
function withoutFacts(text) {
	const a = text.indexOf(FACTS_OPEN);
	const z = a < 0 ? -1 : text.indexOf(FACTS_CLOSE, a);
	if (z < 0) return text;
	return (text.slice(0, a) + text.slice(z + 37).replace(/^\s*\n/, "")).replace(/^\s+/, "");
}
/** Start here as written to disk: the part Studio keeps on top, then the page. */
function withFacts(text, facts) {
	const body = withoutFacts(text);
	if (!facts.length) return body;
	return `${FACTS_OPEN}\n## Where it stands\n\n${facts.map((f) => `- ${f}`).join("\n")}\n${FACTS_CLOSE}\n\n${body}`;
}
var isStart = (name) => name.trim().toLowerCase() === START_HERE.toLowerCase();
var slug = (name) => createHash("sha1").update(name.toLowerCase()).digest("hex").slice(0, 12);
/** How a page's name is matched: trimmed, without a trailing .md, any case (Pages.find, and the mirror's local-page check). */
var pageNameKey = (name) => name.trim().replace(/\.md$/i, "").toLowerCase();
/** A production's Plan folder: its pages on disk and their versions. */
var Pages = class {
	data;
	now;
	dir;
	versionsDir;
	constructor(folder, data, now) {
		this.data = data;
		this.now = now;
		this.dir = join(folder, PLAN_DIR);
		this.versionsDir = join(data, "pages");
	}
	get folder() {
		return this.dir;
	}
	file(name) {
		return join(this.dir, `${name}.md`);
	}
	/** The page names there now, Start here first, then the starters, then the rest by name. */
	names() {
		let files = [];
		try {
			files = readdirSync(this.dir).filter((f) => f.toLowerCase().endsWith(".md") && !pageNameProblem(f.slice(0, -3)));
		} catch {
			return [];
		}
		const names = files.map((f) => f.slice(0, -3)).slice(0, MAX_PAGES);
		const rank = (n) => {
			const i = PAGE_STARTERS.findIndex((s) => s.toLowerCase() === n.toLowerCase());
			return i < 0 ? PAGE_STARTERS.length : i;
		};
		return names.sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));
	}
	/** The name a page goes by here, matched without regard to case ("start here" is Start here). */
	find(name) {
		const n = pageNameKey(name);
		return this.names().find((x) => x.toLowerCase() === n);
	}
	/** A page's text as it is on disk (the part Studio keeps left out), or null when there's no such page. */
	read(name) {
		try {
			const text = readFileSync(this.file(name), "utf8");
			return isStart(name) ? withoutFacts(text) : text;
		} catch {
			return null;
		}
	}
	edited(name) {
		try {
			return statSync(this.file(name)).mtimeMs;
		} catch {
			return 0;
		}
	}
	versions(name) {
		try {
			const j = JSON.parse(readFileSync(join(this.versionsDir, `${slug(name)}.json`), "utf8"));
			return Array.isArray(j.versions) ? j.versions.filter((v) => v && typeof v.text === "string" && typeof v.at === "number") : [];
		} catch {
			return [];
		}
	}
	keep(name, by, text) {
		if (!existsSync(this.data)) throw new Error(FOLDER_GONE);
		const all = this.versions(name);
		if (all[0]?.text === text) return;
		const next = [{
			at: this.now(),
			by,
			text
		}, ...all].slice(0, 40);
		mkdirSync(this.versionsDir, { recursive: true });
		const f = join(this.versionsDir, `${slug(name)}.json`);
		writeFileSync(f + ".tmp", JSON.stringify({
			name,
			versions: next
		}));
		renameSync(f + ".tmp", f);
	}
	/**
	* Writes a page (the whole text) and keeps it as the newest version. `base`, when given, is the text the writer
	* started from: a page that reads otherwise now is refused, so nobody's edit is lost under someone else's.
	*/
	write(rawName, text, by, o = {}) {
		if (!existsSync(this.data)) throw new Error(FOLDER_GONE);
		const name = this.find(rawName) ?? rawName.trim().replace(/\.md$/i, "");
		const problem = pageNameProblem(name);
		if (problem) throw new Error(problem);
		const body = isStart(name) ? withoutFacts(text.replace(/\r\n/g, "\n")) : text.replace(/\r\n/g, "\n");
		if (body.length > 1e5) throw new Error(`a page holds at most ${MAX_PAGE.toLocaleString("en")} characters; split it into pages`);
		const existed = existsSync(this.file(name));
		if (!existed && this.names().length >= MAX_PAGES) throw new Error(`the Plan holds at most ${MAX_PAGES} pages`);
		const before = this.read(name);
		if (o.base !== void 0 && (before ?? "") !== o.base) throw new Error(PAGE_CHANGED);
		if (before !== null && this.versions(name)[0]?.text !== before) this.keep(name, "edited in the folder", before);
		mkdirSync(this.dir, { recursive: true });
		const f = this.file(name);
		writeFileSync(f + ".tmp", isStart(name) && o.facts ? withFacts(body, o.facts) : body);
		renameSync(f + ".tmp", f);
		this.keep(name, by, body);
		return {
			name,
			created: !existed
		};
	}
	/** Adds to the end of a page (made when there's none), as a new version. */
	append(rawName, text, by, o = {}) {
		const name = this.find(rawName) ?? rawName.trim().replace(/\.md$/i, "");
		const now = this.read(name) ?? "";
		return this.write(name, now ? `${now.trimEnd()}\n\n${text.trim()}\n` : `${text.trim()}\n`, by, o);
	}
	/**
	* A page changed on disk outside Studio (an agent on this computer, or the person in an editor) becomes a version,
	* so the page's history holds it. Returns the pages it kept.
	*/
	notice() {
		const kept = [];
		for (const name of this.names()) {
			const now = this.read(name);
			if (now === null) continue;
			if (this.versions(name)[0]?.text !== now) {
				this.keep(name, "edited in the folder", now);
				kept.push(name);
			}
		}
		return kept;
	}
	/** Brings the part Studio keeps in Start here up to date, when there's a Start here and the part changed. */
	refreshFacts(facts) {
		const name = this.find(START_HERE);
		if (!name) return false;
		const f = this.file(name);
		let now;
		try {
			now = readFileSync(f, "utf8");
		} catch {
			return false;
		}
		const next = withFacts(now, facts);
		if (next === now) return false;
		writeFileSync(f + ".tmp", next);
		renameSync(f + ".tmp", f);
		return true;
	}
	/** What the window shows of each page. */
	view() {
		return this.names().map((name) => {
			const versions = this.versions(name);
			return {
				name,
				text: this.read(name) ?? "",
				edited: this.edited(name),
				by: versions[0]?.by,
				versions: versions.map((v) => ({
					at: v.at,
					by: v.by
				}))
			};
		});
	}
};
// src/main/studio/mirror.ts
/**
* A film's copy on the person's Hermes host, so Conduit on the phone can follow it while this computer is off (Conduit
* Studio on iPhone, stage 1). A film lives where its footage is made, on the person's computer or their own Hermes
* host, never on a service outside their machines (Eric, 2026-12-14); a film whose home is this computer keeps a copy
* on the host of its bot, else the first connected Hermes whose plugin keeps films (hermes-conduit-notifier's
* /studio/films routes):
*
* - its record as Studio shows it, without this computer's paths, logs or commands, a couple of seconds after a change;
* - small copies the phone plays: the Working and Approved Cuts, a poster per shot and a small copy of each Shelf
*   file, never the masters (made once and kept in the film's `.conduit-studio/proxies/`);
* - what the person did on the phone comes back as the film's inbox: each entry is done here as Studio's own window
*   does it, once (`.conduit-studio/mirror.json` keeps the ids done), and the host hears how it went.
*/
var BASE$1 = "/api/plugins/conduit_push";
var FILMS_CAPABILITY = "studio-films";
/** A film's record goes up at most this often while it keeps changing (a render's progress). */
var PUSH_EVERY_MS = 2e3;
/** A film's record that found no Hermes to take it, or whose PUT failed, is sent again after this. */
var RETRY_MS = 3e4;
/** A host that refused films (a hosted Hermes) is asked again after this. */
var REFUSED_MS = 6e5;
/**
* A host's refusals of one film that the next try wouldn't change: another computer keeps it (until that one has been
* gone a week), its record is too large, or the host can't read it.
*/
var REFUSES_FILM = /* @__PURE__ */ new Set([
	400,
	409,
	413
]);
var MAX_UPLOAD_BYTES = 1073741824;
/** The plugin's caps (studio_store.py): a preview larger than this is never sent. */
var MAX_PREVIEW_BYTES = 268435456;
/** What the phone may ask (the plugin refuses the rest too): what a person does in Watch, Your changes, Shelf, Plan, For you and Room. */
var PHONE_OPS = /* @__PURE__ */ new Set([
	"change",
	"change-edit",
	"change-remove",
	"submit",
	"approve-cut",
	"approve-asset",
	"decline-asset",
	"answer",
	"keep-suggestion",
	"dismiss-suggestion",
	"page-save",
	"chat-say",
	"add-own"
]);
/** Parts of the view only this computer's window uses: its log, the render commands it asks about, its server's addresses and its folder. */
var LOCAL_ONLY = [
	"log",
	"commands",
	"files",
	"folder",
	"page",
	"sceneUrl"
];
/** Of Home's list, the films a host that starts keeping films gets now: opened in the last CATCH_UP_DAYS, newest first, at most CATCH_UP_FILMS. */
function catchUpFilms(list, now) {
	const since = now - 2592e6;
	return list.filter((e) => e.opened >= since).sort((a, b) => b.opened - a.opened).slice(0, 5);
}
var norm = (p) => p.replace(/\\/g, "/");
/** A file in the film's Studio folder by its path there ('cuts/working-3f.mp4'), else null. */
function relOf(dataDir, file) {
	if (!file) return null;
	const root = norm(dataDir).replace(/\/$/, "") + "/";
	const f = norm(file);
	if (!(process.platform === "win32" ? f.toLowerCase().startsWith(root.toLowerCase()) : f.startsWith(root))) return null;
	const rel = f.slice(root.length);
	return rel && !rel.split("/").some((x) => x === "" || x === "." || x === "..") ? rel : null;
}
/** The record the host keeps: Studio's view with this computer's own parts left out, its files named by their path in the film's Studio folder, and no other path or loopback address of this computer. */
function mirrorView(v, dataDir, roots = [homedir()]) {
	const out = { ...v };
	for (const k of LOCAL_ONLY) delete out[k];
	if (v.plan && typeof v.plan === "object") {
		const { page: _page, ...plan } = v.plan;
		out.plan = plan;
	}
	delete out.pages;
	const named = (value) => {
		if (typeof value === "string") return relOf(dataDir, value) ?? value;
		if (Array.isArray(value)) return value.map(named);
		if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([k, x]) => [k, named(x)]));
		return value;
	};
	const hide = [v.folder, ...roots].filter((root) => typeof root === "string" && root.length > 3);
	const remote = forRemote(named(out), [v.folder, ...roots]);
	remote.pages = (v.pages ?? []).map((page) => {
		const text = hide.reduce((t, root) => t.split(root).join("…"), page.text);
		return text === page.text ? { ...page } : {
			...page,
			text,
			local: true
		};
	});
	return remote;
}
/** Whether a Plan page names one of this computer's folders, so the phone sees it `local` (read only). */
function pageIsLocal(film, name, roots = [homedir()]) {
	const wanted = pageNameKey(name);
	const page = film.view()?.pages?.find((p) => p.name.toLowerCase() === wanted);
	if (!page) return false;
	return [film.folder, ...roots].some((root) => typeof root === "string" && root.length > 3 && page.text.includes(root));
}
var SHELF_KIND = (kind, file) => {
	if (kind === "video" || kind === "image" || kind === "audio") return kind;
	const ext = file.split(".").pop()?.toLowerCase() ?? "";
	if ([
		"mp4",
		"mov",
		"webm",
		"m4v",
		"mkv"
	].includes(ext)) return "video";
	if ([
		"png",
		"jpg",
		"jpeg",
		"webp",
		"gif",
		"heic",
		"avif"
	].includes(ext)) return "image";
	if ([
		"mp3",
		"wav",
		"m4a",
		"aac",
		"ogg",
		"flac"
	].includes(ext)) return "audio";
	return null;
};
/** The small copies a film's phone view plays: both Cuts, a poster of each shot's shown render, and every Shelf file not turned down. */
function previewWants(v, dataDir) {
	const wants = /* @__PURE__ */ new Map();
	const add = (w) => wants.set(w.key, w);
	for (const cut of [v.cuts.working, v.cuts.approved]) {
		const rel = relOf(dataDir, cut?.file);
		if (rel && cut?.file) add({
			key: rel,
			src: cut.file,
			kind: "video"
		});
	}
	for (const sc of Object.values(v.scenes ?? {})) {
		const r = sc.renders.find((x) => x.hash === sc.approved) ?? sc.renders.at(-1);
		const rel = relOf(dataDir, r?.file);
		if (r && rel) add({
			key: `posters/${rel}.jpg`,
			src: r.file,
			kind: "poster",
			frame: Math.floor((r.frames || 0) / 2),
			fps: r.fps || fpsOf(v.plan)
		});
	}
	for (const item of v.shelf ?? []) {
		if (item.declined) continue;
		const rel = relOf(dataDir, item.file);
		const kind = SHELF_KIND(item.kind, item.file);
		if (rel && kind) add({
			key: rel,
			src: item.file,
			kind
		});
	}
	return [...wants.values()];
}
/** Removes the small copies in `dir` no file of the film has now (a render tidied, a Shelf file replaced), as Studio tidies its cuts. */
function pruneProxies(dir, current) {
	let names;
	try {
		names = readdirSync(dir);
	} catch {
		return;
	}
	for (const name of names) {
		if (current.has(name)) continue;
		try {
			rmSync(join(dir, name), { force: true });
		} catch (e) {
			const code = e.code;
			if (code !== "EBUSY" && code !== "EPERM" && code !== "EACCES") console.warn("Conduit Studio: a small copy could not be tidied:", e.message);
		}
	}
}
var RESERVED_NAME = /^(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)/i;
/** The name a file from the phone keeps on the computer: its own (composed, so an accent typed as a separate mark stays), less what a folder can't hold (a Windows device name gets a word after it). */
function phoneFileName(raw) {
	const name = basename(String(raw ?? "").normalize("NFC").replace(/\\/g, "/")).replace(/[^\p{L}\p{M}\p{N}_. -]+/gu, "-").replace(/^\.+/, "").replace(/[. ]+$/, "");
	if (!name) return "From the phone";
	return RESERVED_NAME.test(name) ? name.replace(/^[^.]+/, (device) => `${device} file`) : name;
}
/** Why a phone act Studio answered without doing is not done, else null: `{ok: false, why}` (a Room message that couldn't go), nothing to act on (the note, change or file is gone), nothing to send or approve. */
function actRefusal(op, answer) {
	if (answer && typeof answer === "object" && answer.ok === false) {
		const why = answer.why;
		return typeof why === "string" && why ? why : "Studio on the computer couldn’t do that.";
	}
	if (answer === null && (op === "answer" || op === "change-edit" || op === "decline-asset")) return "That’s no longer in the film.";
	if (answer === null && op === "submit") return "Nothing was waiting to be sent.";
	if (answer === false && op === "approve-asset") return "That’s no longer in the film.";
	if (answer === 0 && op === "approve-cut") return "Nothing in the Working Cut was left to approve.";
	return null;
}
function readMirror(dataDir) {
	try {
		const s = JSON.parse(readFileSync(join(dataDir, "mirror.json"), "utf8"));
		return {
			...typeof s.host === "string" ? { host: s.host } : {},
			done: Array.isArray(s.done) ? s.done.filter((d) => d && typeof d.id === "string") : [],
			previews: s.previews && typeof s.previews === "object" ? s.previews : {}
		};
	} catch {
		return {
			done: [],
			previews: {}
		};
	}
}
function writeMirror(dataDir, s) {
	if (!existsSync(dirname(dataDir))) return;
	mkdirSync(dataDir, { recursive: true });
	const tmp = join(dataDir, `.mirror.${process.pid}.json`);
	writeFileSync(tmp, JSON.stringify({
		...s,
		done: s.done.slice(-1e3)
	}));
	renameSync(tmp, join(dataDir, "mirror.json"));
}
var FilmMirror = class {
	deps;
	timers = /* @__PURE__ */ new Map();
	refused = /* @__PURE__ */ new Map();
	/** Films a host refused for themselves (another computer keeps it, its record too large), asked again after REFUSED_MS. */
	filmRefused = /* @__PURE__ */ new Map();
	refusedUntil(id) {
		return this.filmRefused.get(id)?.until ?? 0;
	}
	/** One small copy at a time, so FFmpeg never takes the computer from the person. */
	previewQueue = Promise.resolve();
	/** Films whose inbox is being done now. */
	applying = /* @__PURE__ */ new Set();
	stopped = false;
	/** Films forgotten here: nothing of theirs goes up again, and their copy goes from the host. */
	gone = /* @__PURE__ */ new Set();
	forgetRetry = null;
	constructor(deps) {
		this.deps = deps;
		for (const f of this.readForgotten()) this.gone.add(f.id);
	}
	readForgotten() {
		const file = this.deps.forgottenFile?.();
		if (!file) return [];
		try {
			const list = JSON.parse(readFileSync(file, "utf8"));
			return Array.isArray(list) ? list.filter((f) => !!f && typeof f.id === "string" && (f.host === void 0 || typeof f.host === "string")) : [];
		} catch {
			return [];
		}
	}
	writeForgotten(list) {
		const file = this.deps.forgottenFile?.();
		if (!file) return;
		try {
			const tmp = `${file}.${process.pid}.tmp`;
			writeFileSync(tmp, JSON.stringify(list.slice(-200)));
			renameSync(tmp, file);
		} catch (e) {
			console.warn("Conduit Studio: the films forgotten here were not kept:", e.message);
		}
	}
	/**
	* The person forgot the film in Studio: its copy goes from the host, so the phone stops showing it. A host that
	* can't be reached now is asked again (tryForgotten) when it next lists films, after a restart too.
	*/
	forget(id, data) {
		const t = this.timers.get(id);
		if (t?.timer) clearTimeout(t.timer);
		this.timers.delete(id);
		this.gone.add(id);
		const host = readMirror(data).host;
		this.writeForgotten([...this.readForgotten().filter((f) => f.id !== id), host ? {
			id,
			host
		} : { id }]);
		return this.tryForgotten();
	}
	/** The film is open in Studio again (the person opened its folder): its copy goes up as before. */
	unforget(id) {
		if (!this.gone.delete(id)) return;
		this.writeForgotten(this.readForgotten().filter((f) => f.id !== id));
	}
	/** Asks each host that keeps films to drop the copies of films forgotten here; those it took leave the list. */
	async tryForgotten() {
		const list = this.readForgotten();
		if (!list.length || this.stopped) return;
		const computer = encodeURIComponent(this.deps.computer().id);
		const left = [];
		for (const f of list) {
			if (!this.gone.has(f.id)) continue;
			const hosts = f.host ? [f.host] : this.deps.hosts();
			let done = false;
			for (const host of hosts) {
				const link = this.deps.link(host);
				if (!this.deps.serves(host) || !link?.isOpen()) continue;
				try {
					await link.http("DELETE", `${BASE$1}/studio/films/${encodeURIComponent(f.id)}?computer=${computer}`, void 0, 3e4);
					done = true;
				} catch (e) {
					const code = e.code;
					if (code === 403 || code === 404) done = true;
					else console.warn("Conduit Studio: a forgotten film’s copy on Hermes did not go:", e.message);
				}
				if (done && f.host) break;
			}
			if (!done) left.push(f);
		}
		const tried = new Set(list.map((f) => f.id));
		const kept = left.filter((f) => this.gone.has(f.id));
		this.writeForgotten([...kept, ...this.readForgotten().filter((f) => !tried.has(f.id))]);
		if (kept.length && !this.stopped && !this.forgetRetry) {
			this.forgetRetry = setTimeout(() => {
				this.forgetRetry = null;
				this.tryForgotten();
			}, RETRY_MS);
			this.forgetRetry.unref?.();
		}
	}
	now() {
		return this.deps.now?.() ?? Date.now();
	}
	stop() {
		this.stopped = true;
		for (const t of this.timers.values()) if (t.timer) clearTimeout(t.timer);
		this.timers.clear();
		if (this.forgetRetry) clearTimeout(this.forgetRetry);
		this.forgetRetry = null;
	}
	/** The film changed here: its record goes up within PUSH_EVERY_MS, and at most that often while it keeps changing. */
	changed(id) {
		if (this.stopped || this.gone.has(id)) return;
		const t = this.timers.get(id) ?? {
			timer: null,
			running: false,
			dirty: false,
			last: 0
		};
		this.timers.set(id, t);
		t.dirty = true;
		if (t.running) return;
		if (t.timer && (!t.retry || this.refusedUntil(id) > this.now())) return;
		if (t.timer) clearTimeout(t.timer);
		t.retry = false;
		const wait = Math.max(0, t.last + PUSH_EVERY_MS - this.now());
		t.timer = setTimeout(() => void this.flush(id), wait);
		t.timer.unref?.();
	}
	async flush(id) {
		const t = this.timers.get(id);
		if (!t || this.stopped) return;
		t.timer = null;
		t.retry = false;
		t.running = true;
		t.dirty = false;
		t.last = this.now();
		let placed = false;
		let refusedNow = false;
		try {
			placed = await this.push(id);
		} catch (e) {
			const code = e.code ?? 0;
			refusedNow = REFUSES_FILM.has(code);
			if (!refusedNow || this.filmRefused.get(id)?.code !== code) console.warn("Conduit Studio: a film’s copy on Hermes did not update:", e.message);
			if (refusedNow) this.filmRefused.set(id, {
				until: this.now() + REFUSED_MS,
				code
			});
		} finally {
			t.running = false;
			if (!refusedNow) this.filmRefused.delete(id);
			const refused = this.refusedUntil(id) > this.now();
			if (t.dirty && !refused) this.changed(id);
			else if (!placed && !this.stopped && this.deps.film(id)) {
				t.dirty = true;
				t.retry = true;
				t.timer = setTimeout(() => void this.flush(id), Math.max(RETRY_MS, this.refusedUntil(id) - this.now()));
				t.timer.unref?.();
			}
		}
	}
	/** The host a film's copy goes to: where it already is, else its bot's host, else the first that keeps films. */
	hostFor(film, state) {
		const ok = (h) => this.deps.serves(h) && (this.refused.get(h) ?? 0) <= this.now() && !!this.deps.link(h)?.isOpen();
		if (state.host) return ok(state.host) ? state.host : null;
		const connected = this.deps.hosts();
		return [...film.botHosts().filter((h) => connected.includes(h)), ...connected].find(ok) ?? null;
	}
	/** Sends the film's record, then brings its previews on the host in line; false when no Hermes takes it now. */
	async push(id) {
		const film = this.deps.film(id);
		const v = film?.view();
		if (!film || !v || this.gone.has(id)) return true;
		const state = readMirror(film.data);
		const host = this.hostFor(film, state);
		const link = host ? this.deps.link(host) : null;
		if (!host || !link) return false;
		const computer = encodeURIComponent(this.deps.computer().id);
		try {
			await link.http("PUT", `${BASE$1}/studio/films/${encodeURIComponent(film.id)}?computer=${computer}`, {
				title: film.title,
				view: mirrorView(v, film.data, [homedir()])
			}, 6e4);
		} catch (e) {
			const code = e.code;
			if (code === 403 || code === 404 || code === 501) this.refused.set(host, this.now() + REFUSED_MS);
			throw e;
		}
		if (this.gone.has(id)) {
			await link.http("DELETE", `${BASE$1}/studio/films/${encodeURIComponent(film.id)}?computer=${computer}`, void 0, 3e4).catch((e) => {
				console.warn("Conduit Studio: a forgotten film’s copy on Hermes did not go:", e.message);
				this.writeForgotten([...this.readForgotten().filter((f) => f.id !== id), {
					id,
					host
				}]);
				this.tryForgotten();
			});
			return true;
		}
		if (this.stopped) return true;
		if (state.host !== host) writeMirror(film.data, {
			...readMirror(film.data),
			host
		});
		const tools = this.deps.tools();
		if (tools) this.previewQueue = this.previewQueue.then(() => this.previews(film, v, link, tools)).catch((e) => console.warn("Conduit Studio: a preview for the phone did not go up:", e.message));
		return true;
	}
	async previews(film, v, link, tools) {
		if (this.stopped) return;
		const computer = encodeURIComponent(this.deps.computer().id);
		const at = `${BASE$1}/studio/films/${encodeURIComponent(film.id)}`;
		const there = (await link.http("GET", `${at}/previews?computer=${computer}`, void 0, 3e4))?.previews ?? {};
		const wants = previewWants(v, film.data);
		const want = new Set(wants.map((w) => w.key));
		let state = readMirror(film.data);
		for (const key of Object.keys(there)) if (!want.has(key)) {
			await link.http("DELETE", `${at}/preview?computer=${computer}&f=${encodeURIComponent(key)}`, void 0, 3e4).catch(() => {});
			delete state.previews[key];
		}
		const dir = join(film.data, "proxies");
		/** The small copies the film's files have now: the rest are of files changed or gone. */
		const current = /* @__PURE__ */ new Set();
		for (const w of wants) {
			if (this.stopped) return;
			let stamp;
			try {
				const st = statSync(w.src);
				stamp = `${st.size}:${Math.floor(st.mtimeMs)}`;
			} catch {
				continue;
			}
			const kind = w.kind === "poster" ? "image" : w.kind;
			const name = createHash("sha1").update(`${w.key}\n${stamp}`).digest("hex").slice(0, 20) + PROXY_EXT[kind];
			current.add(name);
			if (there[w.key] && state.previews[w.key] === stamp) continue;
			mkdirSync(dir, { recursive: true });
			const out = join(dir, name);
			try {
				if (!existsSync(out)) {
					if (w.kind === "poster") await poster(tools, w.src, w.frame ?? 0, out, w.fps ?? 30);
					else await proxyOf(tools, w.src, out, w.kind);
				}
				if (statSync(out).size > MAX_PREVIEW_BYTES) continue;
				const bytes = await readFile(out);
				await link.upload(`${at}/preview?computer=${computer}&f=${encodeURIComponent(w.key)}&mime=${encodeURIComponent(PROXY_MIME[kind])}`, new Uint8Array(bytes.buffer, bytes.byteOffset, bytes.byteLength));
			} catch (e) {
				console.warn(`Conduit Studio: no phone copy of ${basename(w.src)}:`, e.message);
				continue;
			}
			state = readMirror(film.data);
			state.previews[w.key] = stamp;
			writeMirror(film.data, state);
		}
		state = readMirror(film.data);
		writeMirror(film.data, {
			...state,
			previews: Object.fromEntries(Object.entries(state.previews).filter(([k]) => want.has(k)))
		});
		pruneProxies(dir, current);
	}
	/** The host says these films have something from the phone waiting (its /studio/next answer). */
	async inbox(host, films) {
		for (const id of films) {
			if (this.stopped || this.applying.has(id)) continue;
			this.applying.add(id);
			try {
				await this.apply(host, id);
			} catch (e) {
				console.warn("Conduit Studio: what the phone sent did not arrive:", e.message);
			} finally {
				this.applying.delete(id);
			}
		}
	}
	async apply(host, id) {
		const link = this.deps.link(host);
		if (!link?.isOpen()) return;
		const computer = encodeURIComponent(this.deps.computer().id);
		const at = `${BASE$1}/studio/films/${encodeURIComponent(id)}`;
		const entries = (await link.http("GET", `${at}/inbox?computer=${computer}`, void 0, 3e4))?.entries ?? [];
		const film = this.deps.film(id);
		for (const entry of entries) {
			if (this.stopped) return;
			let result;
			if (!film) result = {
				id: entry.id,
				ok: false,
				why: "That film isn’t in Studio on the computer any more."
			};
			else {
				result = readMirror(film.data).done.find((d) => d.id === entry.id);
				if (!result) {
					result = await this.run(film, link, at, computer, entry);
					const now = readMirror(film.data);
					writeMirror(film.data, {
						...now,
						host: now.host ?? host,
						done: [...now.done, result]
					});
				}
			}
			await link.http("POST", `${at}/inbox/${encodeURIComponent(entry.id)}?computer=${computer}`, {
				ok: result.ok,
				...result.why ? { why: result.why } : {}
			}, 3e4);
		}
		if (film && entries.length) this.changed(film.id);
	}
	/** One entry, done as Studio's window does it; whatever stops it is what the phone shows. */
	async run(film, link, at, computer, entry) {
		const act = entry.act;
		if (!act || typeof act.op !== "string" || !PHONE_OPS.has(act.op)) return {
			id: entry.id,
			ok: false,
			why: "Studio on the computer doesn’t take that from the phone."
		};
		let dir = null;
		try {
			if (act.op === "add-own") {
				dir = join(this.deps.incoming(), `phone-${entry.id.replace(/[^\w-]/g, "")}`);
				mkdirSync(dir, { recursive: true });
				const name = phoneFileName(act.name);
				const file = join(dir, name);
				const response = await link.studioFile(`${at}/upload/${encodeURIComponent(entry.id)}?computer=${computer}`);
				if (!response.body) throw new Error("The file did not arrive.");
				await streamToFile(capped(response.body, MAX_UPLOAD_BYTES), file);
				await film.act({
					op: "add-own",
					paths: [file],
					...typeof act.need === "string" && act.need ? { need: act.need } : {}
				});
			} else if (act.op === "page-save" && pageIsLocal(film, String(act.name ?? ""))) return {
				id: entry.id,
				ok: false,
				why: "That page names folders on this computer, so it’s changed in Studio there."
			};
			else {
				const why = actRefusal(act.op, await film.act(act));
				if (why) return {
					id: entry.id,
					ok: false,
					why: remoteMessage(why, [film.folder, homedir()]).slice(0, 500)
				};
			}
			return {
				id: entry.id,
				ok: true
			};
		} catch (e) {
			return {
				id: entry.id,
				ok: false,
				why: remoteMessage(String(e?.message ?? e), [film.folder, homedir()]).slice(0, 500)
			};
		} finally {
			if (dir) rmSync(dir, {
				recursive: true,
				force: true
			});
		}
	}
};
// src/main/studio/compose.ts
/**
* Studio's own editing operations (the tool compatibility ruling, Eric 2026-12-11): the few every editor has
* and no outside tool can do without a render of its own. A scene with operations (or a still) is made here,
* frame by frame, from its picture: FFmpeg decodes, this file draws, FFmpeg encodes. Each frame is worked out
* exactly (subpixel, never rounded to whole pixels), so a change of one number gives the same frames every time.
*
* Kept free of Electron so it is tested on its own.
*/
/** How far along a move is at u (0..1). */
function ease(e, u) {
	const x = Math.min(1, Math.max(0, u));
	switch (e) {
		case "hold": return x < 1 ? 0 : 1;
		case "easeIn": return x * x * x;
		case "easeOut": return 1 - (1 - x) ** 3;
		case "easeInOut": return x < .5 ? 4 * x * x * x : 1 - (-2 * x + 2) ** 3 / 2;
		default: return x;
	}
}
/** A value at t seconds: a constant, or between its keys (eased by the earlier one), holding outside them. */
function valueAt(p, t, dflt) {
	if (p === void 0) return dflt;
	if (typeof p === "number") return p;
	if (!p.length) return dflt;
	if (t <= p[0].t) return p[0].v;
	for (let i = 1; i < p.length; i++) {
		const b = p[i];
		if (t <= b.t) {
			const a = p[i - 1];
			return a.v + (b.v - a.v) * ease(a.ease, (t - a.t) / (b.t - a.t));
		}
	}
	return p[p.length - 1].v;
}
/** The last key's time of a value given as keys, else 0. */
var lastKey = (p) => Array.isArray(p) && p.length ? p[p.length - 1].t : 0;
/**
* Which source frame each of the scene's frames shows, the source counted in frames at the Cut's rate (its
* conformed picture): in to out, then the timing operations in their order (speed, reverse, freeze, remap). A
* still is frame 0 throughout.
*/
function frameMap(sc, fps, srcFrames) {
	const last = Math.max(0, srcFrames - 1);
	const frameOf = (s) => Math.min(last, Math.max(0, Math.floor(s * fps + 1e-6)));
	const still = !!sc.file && STILL.test(sc.file);
	let map;
	if (still) map = new Array(Math.max(1, sc.out ? framesAt(sc.out, fps) : Math.round(3 * fps))).fill(0);
	else {
		const a = sc.in ? framesAt(sc.in, fps) : 0;
		const b = sc.out ? framesAt(sc.out, fps) : srcFrames;
		map = Array.from({ length: Math.max(1, b - a) }, (_, i) => Math.min(last, a + i));
	}
	const MAX = 1e5;
	for (const op of sc.ops ?? []) {
		if (op.op === "speed") {
			const out = [];
			for (let pos = 0, i = 0; pos < map.length - 1e-6 && out.length < MAX; i++) {
				out.push(map[Math.floor(pos + 1e-6)]);
				pos += valueAt(op.rate, i / fps, 1);
			}
			map = out.length ? out : [map[0]];
		} else if (op.op === "reverse") map = map.reverse();
		else if (op.op === "freeze") {
			const f = still ? 0 : frameOf(op.at);
			let at = map.findIndex((v, i) => v === f || i > 0 && (map[i - 1] - f) * (v - f) < 0);
			if (at < 0) at = map.reduce((best, v, i) => Math.abs(v - f) < Math.abs(map[best] - f) ? i : best, 0);
			map.splice(at, 0, ...new Array(Math.max(1, Math.round(op.for * fps))).fill(map[at]));
		} else if (op.op === "remap") {
			const n = Math.max(1, Math.round(lastKey(op.src) * fps));
			map = Array.from({ length: n }, (_, i) => still ? 0 : frameOf(valueAt(op.src, i / fps, 0)));
		}
		if (map.length > MAX) map = map.slice(0, MAX);
	}
	return map;
}
var STILL_PLACE = {
	x: 0,
	y: 0,
	scale: 1,
	rotate: 0,
	anchorX: 0,
	anchorY: 0,
	opacity: 1
};
function mixInto(dst, i, r, g, b, a, blend) {
	if (blend === "add") {
		r = Math.min(255, dst[i] + r);
		g = Math.min(255, dst[i + 1] + g);
		b = Math.min(255, dst[i + 2] + b);
	} else if (blend === "screen") {
		r = 255 - (255 - dst[i]) * (255 - r) / 255;
		g = 255 - (255 - dst[i + 1]) * (255 - g) / 255;
		b = 255 - (255 - dst[i + 2]) * (255 - b) / 255;
	} else if (blend === "multiply") {
		r = dst[i] * r / 255;
		g = dst[i + 1] * g / 255;
		b = dst[i + 2] * b / 255;
	}
	if (a >= 1) {
		dst[i] = r + .5;
		dst[i + 1] = g + .5;
		dst[i + 2] = b + .5;
	} else {
		dst[i] = dst[i] + (r - dst[i]) * a + .5;
		dst[i + 1] = dst[i + 1] + (g - dst[i + 1]) * a + .5;
		dst[i + 2] = dst[i + 2] + (b - dst[i + 2]) * a + .5;
	}
}
/**
* Draws `src` onto the RGB frame `dst` (dw×dh): centred, moved by (x, y), scaled and turned about its anchor, sampled bilinearly at subpixel positions, its alpha (if any) times the opacity, blended.
*/
function draw(dst, dw, dh, src, m) {
	const op = m.opacity;
	if (op <= 0 || m.scale <= 0) return;
	const { w: sw, h: sh, ch, data: s } = src;
	if (ch === 3 && sw === dw && sh === dh && m.scale === 1 && m.x === 0 && m.y === 0 && m.rotate === 0 && !m.blend && op === 1) {
		dst.set(s.subarray(0, dw * dh * 3));
		return;
	}
	const th = m.rotate * Math.PI / 180;
	const cos = Math.cos(th);
	const sin = Math.sin(th);
	const ax = dw / 2 + m.x + m.anchorX;
	const ay = dh / 2 + m.y + m.anchorY;
	const k = 1 / m.scale;
	let x0 = Infinity;
	let x1 = -Infinity;
	let y0 = Infinity;
	let y1 = -Infinity;
	for (const [px, py] of [
		[-sw / 2, -sh / 2],
		[sw / 2, -sh / 2],
		[-sw / 2, sh / 2],
		[sw / 2, sh / 2]
	]) {
		const u = (px - m.anchorX) * m.scale;
		const v = (py - m.anchorY) * m.scale;
		const fx = ax + u * cos - v * sin;
		const fy = ay + u * sin + v * cos;
		x0 = Math.min(x0, fx);
		x1 = Math.max(x1, fx);
		y0 = Math.min(y0, fy);
		y1 = Math.max(y1, fy);
	}
	const X0 = Math.max(0, Math.floor(x0));
	const X1 = Math.min(dw, Math.ceil(x1));
	const Y0 = Math.max(0, Math.floor(y0));
	const Y1 = Math.min(dh, Math.ceil(y1));
	const pcx = sw / 2 - .5 + m.anchorX;
	const pcy = sh / 2 - .5 + m.anchorY;
	const a = cos * k;
	const b = sin * k;
	for (let y = Y0; y < Y1; y++) {
		const dy = y + .5 - ay;
		let row = (y * dw + X0) * 3;
		for (let x = X0; x < X1; x++, row += 3) {
			const dx = x + .5 - ax;
			const u = pcx + a * dx + b * dy;
			const v = pcy - b * dx + a * dy;
			if (u <= -1 || v <= -1 || u >= sw || v >= sh) continue;
			const iu = Math.floor(u);
			const iv = Math.floor(v);
			const fu = u - iu;
			const fv = v - iv;
			const w00 = iu >= 0 && iv >= 0 ? (1 - fu) * (1 - fv) : 0;
			const w10 = iu + 1 < sw && iv >= 0 ? fu * (1 - fv) : 0;
			const w01 = iu >= 0 && iv + 1 < sh ? (1 - fu) * fv : 0;
			const w11 = iu + 1 < sw && iv + 1 < sh ? fu * fv : 0;
			const p00 = (iv * sw + iu) * ch;
			const p10 = p00 + ch;
			const p01 = p00 + sw * ch;
			const p11 = p01 + ch;
			let c00 = w00;
			let c10 = w10;
			let c01 = w01;
			let c11 = w11;
			let cover = w00 + w10 + w01 + w11;
			if (ch === 4) {
				c00 = w00 && s[p00 + 3] * w00;
				c10 = w10 && s[p10 + 3] * w10;
				c01 = w01 && s[p01 + 3] * w01;
				c11 = w11 && s[p11 + 3] * w11;
				cover = (c00 + c10 + c01 + c11) / 255;
			}
			const sum = c00 + c10 + c01 + c11;
			if (sum <= 0) continue;
			const r = ((c00 && s[p00] * c00) + (c10 && s[p10] * c10) + (c01 && s[p01] * c01) + (c11 && s[p11] * c11)) / sum;
			const g = ((c00 && s[p00 + 1] * c00) + (c10 && s[p10 + 1] * c10) + (c01 && s[p01 + 1] * c01) + (c11 && s[p11 + 1] * c11)) / sum;
			const bl = ((c00 && s[p00 + 2] * c00) + (c10 && s[p10 + 2] * c10) + (c01 && s[p01 + 2] * c01) + (c11 && s[p11 + 2] * c11)) / sum;
			mixInto(dst, row, r, g, bl, Math.min(1, cover * op), m.blend);
		}
	}
}
/** Mirrors an RGB frame in place: left to right (h), upside down (v). */
function flip(f, w, h, hz, vt) {
	if (hz) for (let y = 0; y < h; y++) for (let x = 0, r = y * w * 3, e = r + (w - 1) * 3; x < w >> 1; x++, r += 3, e -= 3) for (let c = 0; c < 3; c++) {
		const t = f[r + c];
		f[r + c] = f[e + c];
		f[e + c] = t;
	}
	if (vt) {
		const row = w * 3;
		const tmp = new Uint8Array(row);
		for (let y = 0; y < h >> 1; y++) {
			const a = y * row;
			const b = (h - 1 - y) * row;
			tmp.set(f.subarray(a, a + row));
			f.copyWithin(a, b, b + row);
			f.set(tmp, b);
		}
	}
}
/** Blacks out the frame past each edge's crop, the pixel an edge falls in partly, so a moving crop is smooth. */
function crop(f, w, h, l, r, t, b) {
	const along = (i, lo, hi) => Math.max(0, Math.min(1, i + 1 - lo)) * Math.max(0, Math.min(1, hi - i));
	for (let y = 0; y < h; y++) {
		const cy = along(y, t, h - b);
		for (let x = 0; x < w; x++) {
			const c = cy * along(x, l, w - r);
			if (c >= 1) continue;
			const i = (y * w + x) * 3;
			f[i] *= c;
			f[i + 1] *= c;
			f[i + 2] *= c;
		}
	}
}
/** Mixes the frame toward a colour. */
function dip(f, rgb, amount) {
	if (amount <= 0) return;
	const a = Math.min(1, amount);
	for (let i = 0; i < f.length; i += 3) {
		f[i] += (rgb[0] - f[i]) * a;
		f[i + 1] += (rgb[1] - f[i + 1]) * a;
		f[i + 2] += (rgb[2] - f[i + 2]) * a;
	}
}
/** A shake's offset at t seconds for that moment's amount: the same every time for its seed. */
function shakeAt(amount, freq, seed, t) {
	if (amount <= 0) return {
		x: 0,
		y: 0,
		r: 0
	};
	const w = 2 * Math.PI * freq * t;
	const p = seed * 1.618;
	return {
		x: amount * (.6 * Math.sin(w + p) + .4 * Math.sin(2.31 * w + 1.3 + p)),
		y: amount * (.6 * Math.sin(1.37 * w + 2.1 + p) + .4 * Math.sin(2.83 * w + .4 + p)),
		r: amount / 40 * Math.sin(.91 * w + .7 + p)
	};
}
/** A placement's values at t seconds, its pixels scaled by k (the production's to the frame's). */
var placeAt = (o, t, k) => ({
	x: valueAt(o.x, t, 0) * k,
	y: valueAt(o.y, t, 0) * k,
	scale: valueAt(o.scale, t, 1),
	rotate: valueAt(o.rotate, t, 0),
	anchorX: valueAt(o.anchorX, t, 0) * k,
	anchorY: valueAt(o.anchorY, t, 0) * k,
	opacity: Math.min(1, Math.max(0, valueAt(o.opacity, t, 1)))
});
/** Raw frames from FFmpeg, one at a time; null once it has no more. */
var FrameReader = class {
	size;
	bufs = [];
	have = 0;
	ended = false;
	failed = null;
	wake = null;
	err = "";
	proc;
	constructor(tools, args, size) {
		this.size = size;
		this.proc = spawn(tools.ffmpeg, [
			"-hide_banner",
			"-loglevel",
			"error",
			...args
		], {
			stdio: [
				"ignore",
				"pipe",
				"pipe"
			],
			windowsHide: true
		});
		const out = this.proc.stdout;
		out.on("data", (d) => {
			this.bufs.push(d);
			this.have += d.length;
			if (this.have > size * 3) out.pause();
			this.poke();
		});
		out.on("end", () => {
			this.ended = true;
			this.poke();
		});
		this.proc.stderr?.on("data", (d) => this.err += String(d));
		this.proc.on("error", (e) => {
			this.failed = e;
			this.poke();
		});
		this.proc.on("close", (code) => {
			if (code && !this.have && !this.failed) this.failed = /* @__PURE__ */ new Error(`FFmpeg stopped (${code}): ${this.err.slice(-300).trim()}`);
			this.ended = true;
			this.poke();
		});
	}
	poke() {
		const w = this.wake;
		this.wake = null;
		w?.();
	}
	async next() {
		for (;;) {
			if (this.have >= this.size) {
				const out = Buffer.allocUnsafe(this.size);
				let off = 0;
				while (off < this.size) {
					const b = this.bufs[0];
					const n = Math.min(b.length, this.size - off);
					b.copy(out, off, 0, n);
					off += n;
					if (n === b.length) this.bufs.shift();
					else this.bufs[0] = b.subarray(n);
				}
				this.have -= this.size;
				if (this.have <= this.size * 3) this.proc.stdout.resume();
				return out;
			}
			if (this.failed) throw this.failed;
			if (this.ended) return null;
			await new Promise((r) => this.wake = r);
		}
	}
	stop() {
		this.proc.kill();
	}
};
/** An encoder taking RGB frames of `size`, at the Cut's rate, encoded as every Studio render is. */
function rawEncoder(tools, out, size, fps, enc = videoEncoder(tools)) {
	const p = spawn(tools.ffmpeg, [
		"-hide_banner",
		"-loglevel",
		"error",
		"-y",
		"-f",
		"rawvideo",
		"-pix_fmt",
		"rgb24",
		"-s",
		`${size.w}x${size.h}`,
		"-framerate",
		rateArg(fps),
		"-i",
		"-",
		"-vf",
		"scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
		...encodeArgs(fps, enc),
		"-an",
		"-movflags",
		"+faststart",
		out
	], {
		stdio: [
			"pipe",
			"ignore",
			"pipe"
		],
		windowsHide: true
	});
	let err = "";
	p.stderr?.on("data", (d) => err += String(d));
	const done = new Promise((resolve, reject) => {
		p.on("error", reject);
		p.on("close", (code) => code === 0 ? resolve() : reject(/* @__PURE__ */ new Error(`FFmpeg stopped (${code}): ${err.slice(-400).trim()}`)));
	}).catch((e) => {
		throw Object.assign(e, { encoder: enc });
	});
	done.catch(() => {});
	const stdin = p.stdin;
	stdin.on("error", () => {});
	return {
		async frame(b) {
			if (!stdin.write(b)) await Promise.race([new Promise((r) => stdin.once("drain", r)), done]);
		},
		async finish() {
			stdin.end();
			await done;
		},
		abort() {
			p.kill();
		}
	};
}
/** A picture's own size, and the decoder that keeps its alpha (FFmpeg's own VP8 and VP9 decoders drop it). */
async function probePicture(tools, file) {
	const out = await new Promise((resolve, reject) => {
		const p = spawn(tools.ffprobe, [
			"-v",
			"error",
			"-select_streams",
			"v:0",
			"-show_entries",
			"stream=width,height,codec_name",
			"-of",
			"json",
			file
		], {
			stdio: [
				"ignore",
				"pipe",
				"pipe"
			],
			windowsHide: true
		});
		let s = "";
		let e = "";
		p.stdout.on("data", (d) => s += String(d));
		p.stderr.on("data", (d) => e += String(d));
		p.on("error", reject);
		p.on("close", (code) => code === 0 ? resolve(s) : reject(new Error(e.slice(-300).trim() || `FFprobe stopped (${code})`)));
	});
	const st = (JSON.parse(out).streams ?? [])[0];
	if (!st?.width || !st.height) throw new Error("it has no picture FFprobe can read");
	const decoder = st.codec_name === "vp9" ? ["-c:v", "libvpx-vp9"] : st.codec_name === "vp8" ? ["-c:v", "libvpx"] : [];
	return {
		w: st.width,
		h: st.height,
		decoder
	};
}
/** The most frames a scene that plays its picture out of order (a reverse, a remap going back) may span. */
var MAX_BACKWARD = 1800;
/**
* The scene's picture, frame by frame in the order its map asks: read straight through while the map goes
* forward; written to a file and read back from it where it goes back.
*/
var Source = class Source {
	reader;
	at;
	size;
	cur = null;
	spill = null;
	constructor(reader, at, size) {
		this.reader = reader;
		this.at = at;
		this.size = size;
	}
	static async open(tools, base, map, fb, fps, still, fit, spillTo) {
		const lo = map.reduce((m, v) => Math.min(m, v), Infinity);
		const hi = map.reduce((m, v) => Math.max(m, v), -Infinity);
		const forward = map.every((v, i) => i === 0 || v >= map[i - 1]);
		const g0 = still ? 0 : Math.floor(lo / 15) * 15;
		const reader = new FrameReader(tools, still ? [
			"-i",
			base,
			"-frames:v",
			"1",
			"-vf",
			`${fit},format=rgb24`,
			"-f",
			"rawvideo",
			"-pix_fmt",
			"rgb24",
			"-"
		] : [
			...g0 ? ["-ss", ((g0 - .5) / fps).toFixed(6)] : [],
			"-i",
			base,
			"-map",
			"0:v:0",
			"-vf",
			"scale=in_color_matrix=bt709:in_range=tv,format=rgb24",
			"-f",
			"rawvideo",
			"-pix_fmt",
			"rgb24",
			"-"
		], fb);
		const src = new Source(reader, g0 - 1, fb);
		if (!forward && !still) {
			if (hi - lo + 1 > 1800) {
				reader.stop();
				throw new Error(`it plays ${((hi - lo + 1) / fps).toFixed(1)} s of its source out of order; ${(MAX_BACKWARD / fps).toFixed(0)} s is the most (render a reverse that long as a clip of its own)`);
			}
			await src.spillRange(lo, hi, spillTo);
		}
		return src;
	}
	async spillRange(lo, hi, file) {
		try {
			const fd = openSync(file, "w+");
			this.spill = {
				fd,
				file,
				from: lo,
				n: 0
			};
			while (this.at < hi) {
				const f = await this.reader.next();
				if (!f) break;
				this.at++;
				if (this.at >= lo) {
					writeSync(fd, f, 0, f.length, (this.at - lo) * this.size);
					this.spill.n = this.at - lo + 1;
				}
			}
			if (!this.spill.n) throw new Error("its picture has no frames");
		} catch (e) {
			this.close();
			throw e;
		} finally {
			this.reader.stop();
		}
		this.at = -1;
	}
	async frame(n) {
		if (this.spill) {
			const i = Math.min(this.spill.n - 1, Math.max(0, n - this.spill.from));
			if (!this.cur || this.at !== i) {
				this.cur = Buffer.allocUnsafe(this.size);
				readSync(this.spill.fd, this.cur, 0, this.size, i * this.size);
				this.at = i;
			}
			return this.cur;
		}
		while (this.at < n) {
			const f = await this.reader.next();
			if (!f) break;
			this.cur = f;
			this.at++;
		}
		if (!this.cur) throw new Error("its picture has no frames");
		return this.cur;
	}
	close() {
		this.reader.stop();
		if (this.spill) {
			closeSync(this.spill.fd);
			rmSync(this.spill.file, { force: true });
		}
	}
};
var hex = (c) => [
	parseInt(c.slice(1, 3), 16),
	parseInt(c.slice(3, 5), 16),
	parseInt(c.slice(5, 7), 16)
];
/** Makes a scene's frames from its picture and its operations; 'stale' when the scene changed meanwhile, else its frame count. */
async function compose(tools, out, o) {
	const srcFrames = STILL.test(o.base) ? 1 : await probeFrames(tools, o.base);
	return ffSlot(() => composeIn(tools, out, o, srcFrames));
}
/** In one FFmpeg slot: its source, layers and encoder spawn here directly, never through `ff` (which would wait on another). */
async function composeIn(tools, out, o, srcFrames) {
	const size = previewSize(o.stage, o.full);
	const W = size.w;
	const H = size.h;
	const k = W / o.stage.w;
	const fps = o.fps;
	const still = STILL.test(o.base);
	const map = frameMap(o.scene, fps, srcFrames);
	const n = map.length;
	const fb = W * H * 3;
	const fit = `scale=${W}:${H}:force_original_aspect_ratio=decrease,pad=${W}:${H}:(ow-iw)/2:(oh-ih)/2,setsar=1`;
	const ops = (o.scene.ops ?? []).filter((op) => op.op !== "speed" && op.op !== "reverse" && op.op !== "freeze" && op.op !== "remap");
	const source = await Source.open(tools, o.base, map, fb, fps, still, fit, out + ".frames");
	const layers = /* @__PURE__ */ new Map();
	const tmp = out + ".part.mp4";
	let enc = null;
	try {
		for (const op of ops) {
			if (op.op !== "layer") continue;
			const abs = o.files[op.id];
			if (!abs) throw new Error(`no picture for its layer ${op.id}`);
			const lstill = STILL.test(abs);
			const pic = await probePicture(tools, abs);
			let w = Math.max(2, Math.round(pic.w * k));
			let h = Math.max(2, Math.round(pic.h * k));
			if (op.fit === "contain" || op.fit === "cover") {
				const r = (op.fit === "contain" ? Math.min : Math.max)(W / pic.w, H / pic.h);
				w = Math.max(2, Math.round(pic.w * r));
				h = Math.max(2, Math.round(pic.h * r));
			}
			const from = Math.round((op.at ?? 0) * fps);
			const len = op.for ? Math.round(op.for * fps) : lstill ? n - from : Infinity;
			const vf = `${lstill ? "" : `fps=${rateArg(fps)},`}scale=${w}:${h},format=rgba`;
			const args = [
				...pic.decoder,
				...!lstill && op.in ? ["-ss", op.in.toFixed(6)] : [],
				"-i",
				abs,
				...lstill ? ["-frames:v", "1"] : [],
				"-map",
				"0:v:0",
				"-vf",
				vf,
				"-f",
				"rawvideo",
				"-pix_fmt",
				"rgba",
				"-"
			];
			layers.set(op.id, {
				w,
				h,
				from,
				to: from + len,
				still: lstill,
				args,
				reader: null,
				cur: null,
				done: false
			});
		}
		enc = rawEncoder(tools, tmp, size, fps, o.encoder);
		let frame = new Uint8Array(fb);
		let spare = new Uint8Array(fb);
		for (let i = 0; i < n; i++) {
			if (o.isStale?.()) {
				enc.abort();
				rmSync(tmp, { force: true });
				return "stale";
			}
			frame.set(await source.frame(map[i]));
			const t = i / fps;
			for (const op of ops) switch (op.op) {
				case "flip":
					flip(frame, W, H, !!op.h, !!op.v);
					break;
				case "crop":
					crop(frame, W, H, valueAt(op.left, t, 0) * k, valueAt(op.right, t, 0) * k, valueAt(op.top, t, 0) * k, valueAt(op.bottom, t, 0) * k);
					break;
				case "dip":
					dip(frame, hex(op.color), valueAt(op.amount, t, 0));
					break;
				case "transform":
				case "shake": {
					let p;
					if (op.op === "transform") p = placeAt(op, t, k);
					else {
						const s = shakeAt(valueAt(op.amount, t, 0) * k, valueAt(op.freq, t, 12), op.seed ?? 0, t);
						p = {
							...STILL_PLACE,
							x: s.x,
							y: s.y,
							rotate: s.r
						};
					}
					if (p.scale === 1 && p.x === 0 && p.y === 0 && p.rotate === 0 && p.opacity === 1) break;
					spare.fill(0);
					draw(spare, W, H, {
						w: W,
						h: H,
						ch: 3,
						data: frame
					}, p);
					[frame, spare] = [spare, frame];
					break;
				}
				case "layer": {
					const L = layers.get(op.id);
					if (i < L.from || i >= L.to || L.done) break;
					if (!L.reader) L.reader = new FrameReader(tools, L.args, L.w * L.h * 4);
					if (!L.still || !L.cur) {
						const f = await L.reader.next();
						if (!f) {
							L.done = true;
							break;
						}
						L.cur = f;
					}
					draw(frame, W, H, {
						w: L.w,
						h: L.h,
						ch: 4,
						data: L.cur
					}, {
						...placeAt(op, (i - L.from) / fps, k),
						blend: op.blend
					});
					break;
				}
			}
			await enc.frame(frame);
			o.onProgress?.((i + 1) / n);
			await new Promise((r) => setImmediate(r));
		}
		await enc.finish();
		renameSync(tmp, out);
		return n;
	} catch (e) {
		enc?.abort();
		rmSync(tmp, { force: true });
		throw e;
	} finally {
		source.close();
		for (const L of layers.values()) L.reader?.stop();
	}
}
// src/shared/i18n.ts
/**
* Conduit's words in the person's language: the same thirteen languages the
* iPhone app ships, with the iPhone app's own translations wherever the
* desktop says the same thing (scripts/import-ios-strings.mjs copies them
* in). The English text is the key; a word with no translation stays English.
*
*   t('Sign in')                         → "Anmelden"
*   t('Sign out of {host}', { host })    → "Von {host} abmelden", filled in
*
* `test/strings.test.ts` checks that every t() key in the code has every
* language, with the same {placeholders}.
*/
var strings = {};
var current = "en";
/**
* `key` in the current language, with each {name} filled from `vars`. A key may end in `@@context` when
* the same English word means something else elsewhere (Studio's `Cut@@studio`, the film, beside the
* Edit menu's Cut): English shows the word without it.
*/
function t(key, vars) {
	const english = key.includes("@@") ? key.slice(0, key.indexOf("@@")) : key;
	const text = current === "en" ? english : strings[key]?.[current] ?? english;
	if (!vars) return text;
	return text.replace(/\{(\w+)\}/g, (whole, name) => name in vars ? String(vars[name]) : whole);
}
// src/main/studio/edits.ts
/**
* A scene's operations and the Cut's sounds as an agent sends them and as cut.json keeps them: checked, with an
* error that says what to send instead (strict, for an agent's change), or the parts that don't hold up left
* out (lenient, for a cut.json edited by hand). The Studio window writes the same shapes.
*/
var LIMITS = {
	ops: 32,
	keys: 500,
	audio: 200
};
/** Thrown for an agent's field that doesn't hold up; the message says what it should be. */
var EditError = class extends Error {};
var PX = {
	lo: -2e4,
	hi: 2e4,
	what: "the production's pixels"
};
var EDGE = {
	lo: 0,
	hi: 2e4,
	what: "the production's pixels, 0 or more"
};
var PLACEMENT = {
	x: PX,
	y: PX,
	scale: {
		lo: .01,
		hi: 20,
		what: "0.01 to 20 (1 as it fits the frame)"
	},
	rotate: {
		lo: -3600,
		hi: 3600,
		what: "degrees, clockwise"
	},
	anchorX: PX,
	anchorY: PX,
	opacity: {
		lo: 0,
		hi: 1,
		what: "0 to 1"
	}
};
/** Each operation's numbers, and what each may be. */
var PARAMS = {
	speed: { rate: {
		lo: .05,
		hi: 20,
		what: "how many times as fast, 0.05 to 20 (1 as it is)"
	} },
	reverse: {},
	freeze: {},
	remap: { src: {
		lo: 0,
		hi: 1e6,
		what: "seconds in the source, 0 or more"
	} },
	flip: {},
	crop: {
		left: EDGE,
		right: EDGE,
		top: EDGE,
		bottom: EDGE
	},
	transform: PLACEMENT,
	shake: {
		amount: {
			lo: 0,
			hi: 500,
			what: "pixels, up to 500"
		},
		freq: {
			lo: .1,
			hi: 60,
			what: "shakes a second, 0.1 to 60"
		}
	},
	dip: { amount: {
		lo: 0,
		hi: 1,
		what: "0 (none) to 1 (all colour)"
	} },
	layer: PLACEMENT
};
/** The fields each operation takes that aren't numbers. */
var FIELDS = {
	speed: [],
	reverse: [],
	freeze: ["at", "for"],
	remap: [],
	flip: ["h", "v"],
	crop: [],
	transform: [],
	shake: ["seed"],
	dip: ["color"],
	layer: [
		"file",
		"asset",
		"version",
		"at",
		"in",
		"for",
		"fit",
		"blend"
	]
};
var OP_NAMES = Object.keys(PARAMS);
var Checker = class {
	strict;
	fileOf;
	constructor(strict, fileOf) {
		this.strict = strict;
		this.fileOf = fileOf;
	}
	fail(msg) {
		if (this.strict) throw new EditError(msg);
	}
	/** A constant or keys: [{ t, v, ease }], t in seconds, in time order, at most one key a moment. */
	param(v, label, r) {
		if (typeof v === "number") return Number.isFinite(v) && v >= r.lo && v <= r.hi ? v : this.fail(`${label} is ${r.what}`);
		if (!Array.isArray(v)) return this.fail(`${label} is a number (${r.what}) or keys: [{ "t": seconds, "v": value, "ease": "easeInOut" }]`);
		if (!v.length || v.length > LIMITS.keys) return this.fail(`${label}: 1 to ${LIMITS.keys} keys`);
		const out = [];
		for (const [i, k] of v.entries()) {
			const x = k && typeof k === "object" ? k : {};
			if (typeof x.t !== "number" || !Number.isFinite(x.t) || x.t < 0) return this.fail(`${label} key ${i + 1}: t is seconds, 0 or more`);
			if (typeof x.v !== "number" || !Number.isFinite(x.v) || x.v < r.lo || x.v > r.hi) return this.fail(`${label} key ${i + 1}: v is ${r.what}`);
			const key = {
				t: Math.round(x.t * 1e6) / 1e6,
				v: x.v
			};
			if (x.ease !== void 0 && x.ease !== null) {
				if (!STUDIO_EASES.includes(x.ease)) return this.fail(`${label} key ${i + 1}: ease is ${STUDIO_EASES.join(", ")}`);
				if (x.ease !== "linear") key.ease = x.ease;
			}
			out.push(key);
		}
		out.sort((a, b) => a.t - b.t);
		for (let i = 1; i < out.length; i++) if (out[i].t === out[i - 1].t) return this.fail(`${label}: two keys at ${out[i].t} s`);
		return out;
	}
	secs(x, k, label, required = false) {
		const v = x[k];
		if (v === void 0 || v === null) return required ? this.fail(`${label}: ${k} is needed (seconds)`) : void 0;
		return typeof v === "number" && Number.isFinite(v) && v >= 0 ? Math.round(v * 1e6) / 1e6 : this.fail(`${label}: ${k} is seconds, 0 or more`);
	}
	op(x, label) {
		const name = x.op;
		if (!OP_NAMES.includes(name)) return this.fail(`${label}: op is one of ${OP_NAMES.join(", ")}`);
		const out = { op: name };
		if (x.id !== void 0 && x.id !== null) {
			if (typeof x.id !== "string" || !/^[\w-]{1,40}$/.test(x.id)) return this.fail(`${label}: id is 1 to 40 letters, digits, - or _`);
			out.id = x.id;
		}
		for (const [k, r] of Object.entries(PARAMS[name])) {
			if (x[k] === void 0 || x[k] === null) continue;
			const p = this.param(x[k], `${label} ${k}`, r);
			if (p === void 0) return void 0;
			out[k] = p;
		}
		switch (name) {
			case "speed":
				if (out.rate === void 0) return this.fail(`${label}: speed needs rate`);
				break;
			case "remap":
				if (!Array.isArray(out.src) || out.src.length < 2) return this.fail(`${label}: a remap's src is keys, two or more (the last key is the scene's end)`);
				break;
			case "freeze": {
				const at = this.secs(x, "at", label, true);
				const len = this.secs(x, "for", label, true);
				if (at === void 0 || len === void 0) return void 0;
				if (!(len > 0)) return this.fail(`${label}: for is longer than 0`);
				Object.assign(out, {
					at,
					for: len
				});
				break;
			}
			case "flip":
				if (x.h === true) out.h = true;
				if (x.v === true) out.v = true;
				if (!out.h && !out.v) return this.fail(`${label}: flip h (left to right), v (upside down), or both`);
				break;
			case "shake":
				if (out.amount === void 0) return this.fail(`${label}: shake needs amount (pixels)`);
				if (x.seed !== void 0 && x.seed !== null) {
					if (typeof x.seed !== "number" || !Number.isInteger(x.seed)) return this.fail(`${label}: seed is a whole number`);
					out.seed = x.seed;
				}
				break;
			case "dip":
				if (typeof x.color !== "string" || !/^#[0-9a-fA-F]{6}$/.test(x.color)) return this.fail(`${label}: color is #rrggbb`);
				if (out.amount === void 0) return this.fail(`${label}: dip needs amount (0 to 1; keys make a flash or a dip)`);
				out.color = x.color.toLowerCase();
				break;
			case "layer": {
				const file = this.fileOf ? this.fileOf(x, "picture", label) : typeof x.file === "string" && x.file ? x.file : void 0;
				if (!file) return this.fail(`${label}: file (or asset) is the picture`);
				out.file = file;
				for (const k of [
					"at",
					"in",
					"for"
				]) {
					const v = this.secs(x, k, label);
					if (v === void 0) {
						if (x[k] !== void 0 && x[k] !== null) return void 0;
						continue;
					}
					if (k !== "for" || v > 0) out[k] = v;
				}
				if (x.fit !== void 0 && x.fit !== null && x.fit !== "none") {
					if (x.fit !== "contain" && x.fit !== "cover") return this.fail(`${label}: fit is none, contain or cover`);
					out.fit = x.fit;
				}
				if (x.blend !== void 0 && x.blend !== null && x.blend !== "normal") {
					if (!STUDIO_BLENDS.includes(x.blend)) return this.fail(`${label}: blend is ${STUDIO_BLENDS.join(", ")}`);
					out.blend = x.blend;
				}
				break;
			}
		}
		return out;
	}
	/** A stack of ops; each gets an id (its op and a number) if it has none, so a change can name it. */
	ops(v, label) {
		if (v === void 0 || v === null) return void 0;
		if (!Array.isArray(v) || v.length > LIMITS.ops) return this.fail(`${label}s are a list of at most ${LIMITS.ops}`);
		const out = [];
		for (const [i, x] of v.entries()) {
			const o = x && typeof x === "object" && !Array.isArray(x) ? this.op(x, `${label} ${i + 1}`) : this.fail(`${label} ${i + 1} is an object with op`);
			if (o) out.push(o);
		}
		const ids = /* @__PURE__ */ new Set();
		for (const o of out) {
			if (o.id && ids.has(o.id)) return this.fail(`${label}s: two called ${o.id}`);
			if (o.id) ids.add(o.id);
		}
		for (const o of out) {
			if (o.id) continue;
			let n = 1;
			while (ids.has(`${o.op}${n}`)) n++;
			o.id = `${o.op}${n}`;
			ids.add(o.id);
		}
		if (out.filter((o) => o.op === "remap").length > 1) return this.fail(`${label}s: one remap at most`);
		return out.length ? out : void 0;
	}
	audio(v, label, scenes) {
		if (v === void 0 || v === null) return void 0;
		if (!Array.isArray(v) || v.length > LIMITS.audio) return this.fail(`${label} is a list of at most ${LIMITS.audio}`);
		const out = [];
		for (const [i, raw] of v.entries()) {
			const l = `${label} ${i + 1}`;
			const x = raw && typeof raw === "object" ? raw : {};
			const file = this.fileOf ? this.fileOf(x, "sound", l) : typeof x.file === "string" && x.file ? x.file : void 0;
			if (!file) {
				this.fail(`${l}: file (or asset) is the sound`);
				continue;
			}
			const c = { file };
			if (x.id !== void 0 && x.id !== null) {
				if (typeof x.id !== "string" || !/^[\w-]{1,40}$/.test(x.id)) {
					this.fail(`${l}: id is 1 to 40 letters, digits, - or _`);
					continue;
				}
				c.id = x.id;
			}
			for (const k of [
				"at",
				"in",
				"out",
				"fadeIn",
				"fadeOut"
			]) {
				const t = this.secs(x, k, l);
				if (t !== void 0 && (t > 0 || k === "in" || k === "at")) c[k] = t;
			}
			if (c.in !== void 0 && c.out !== void 0 && c.out <= c.in) {
				this.fail(`${l}: out comes after in`);
				continue;
			}
			if (typeof x.scene === "string" && x.scene) {
				if (!scenes.includes(x.scene)) {
					this.fail(`${l}: there is no scene ${x.scene}; at counts from a scene's start in the Cut, or from the Cut's first frame without one`);
					continue;
				}
				c.scene = x.scene;
			}
			if (x.gain !== void 0 && x.gain !== null) {
				const g = this.param(x.gain, `${l} gain`, {
					lo: -60,
					hi: 24,
					what: "dB, -60 to 24 (0 as it is)"
				});
				if (g !== void 0 && g !== 0) c.gain = g;
			}
			out.push(c);
		}
		const ids = /* @__PURE__ */ new Set();
		for (const c of out) {
			if (c.id && ids.has(c.id)) return this.fail(`${label}: two sounds called ${c.id}`);
			if (c.id) ids.add(c.id);
		}
		let n = 1;
		for (const c of out) {
			if (c.id) continue;
			while (ids.has(`sound${n}`)) n++;
			c.id = `sound${n}`;
			ids.add(c.id);
		}
		return out.length ? out : void 0;
	}
};
/** A scene's ops from `x.ops` over `sc` (strict: an agent's, null taking them away; lenient: from cut.json). */
function sceneOps(sc, x, o) {
	if (x.ops === void 0) return sc;
	const out = { ...sc };
	const ops = new Checker(o.strict, o.fileOf).ops(x.ops, `scene ${sc.id} op`);
	if (ops) out.ops = ops;
	else delete out.ops;
	return out;
}
/** The plan's sound fields from `x` over `plan`. */
function planSound(plan, x, o) {
	const c = new Checker(o.strict, o.fileOf);
	const out = { ...plan };
	if (x.musicGain !== void 0) {
		const g = x.musicGain === null ? 0 : c.param(x.musicGain, "musicGain", {
			lo: -60,
			hi: 24,
			what: "dB, -60 to 24 (0 as it is)"
		});
		if (g) out.musicGain = g;
		else delete out.musicGain;
	}
	for (const k of ["musicFadeIn", "musicFadeOut"]) {
		if (x[k] === void 0) continue;
		const v = x[k] === null ? 0 : c.secs(x, k, "music");
		if (v) out[k] = v;
		else delete out[k];
	}
	if (x.audio !== void 0) {
		const a = x.audio === null ? void 0 : c.audio(x.audio, "audio", plan.scenes.map((s) => s.id));
		if (a) out.audio = a;
		else delete out.audio;
	}
	return out;
}
/**
* Values changed alone: `{ scene, op (its id), param, value }` for an operation's, `{ sound (its id), param, value }`
* for a sound's; value a constant, keys or (where it may be left out) null. Checked as the whole would be.
*/
function applySet(plan, sets, o) {
	const list = Array.isArray(sets) ? sets : [sets];
	if (!list.length || list.length > 200) throw new EditError("set is one change, or a list of at most 200");
	const out = {
		...plan,
		scenes: plan.scenes.map((s) => ({
			...s,
			...s.ops ? { ops: [...s.ops] } : {}
		})),
		...plan.audio ? { audio: [...plan.audio] } : {}
	};
	for (const [i, raw] of list.entries()) {
		const x = raw && typeof raw === "object" ? raw : {};
		const l = `set ${i + 1}`;
		const param = typeof x.param === "string" ? x.param : "";
		if (!param || param === "op" || param === "id") throw new EditError(`${l}: param names the value to change (scale, x, rate…)`);
		if (x.value === void 0) throw new EditError(`${l}: value is the new value (a number, keys, or null to take it away)`);
		const naming = param === "file" || param === "asset" || param === "version";
		if (typeof x.sound === "string") {
			const at = out.audio?.findIndex((s) => s.id === x.sound) ?? -1;
			if (at < 0) throw new EditError(`${l}: there is no sound ${x.sound}; plan lists them with their ids`);
			const cur = out.audio[at];
			const next = naming ? {
				...cur,
				file: void 0,
				[param]: x.value
			} : {
				...cur,
				[param]: x.value
			};
			if (x.value === null) delete next[param];
			out.audio[at] = new Checker(true, naming ? o.fileOf : void 0).audio([next], l, out.scenes.map((s) => s.id))[0];
			continue;
		}
		const sc = out.scenes.find((s) => s.id === x.scene);
		if (!sc) throw new EditError(`${l}: there is no scene ${String(x.scene)}; plan lists them`);
		const at = sc.ops?.findIndex((op) => op.id === x.op) ?? -1;
		if (at < 0) throw new EditError(`${l}: scene ${sc.id} has no operation ${String(x.op)}${sc.ops?.length ? ` (it has ${sc.ops.map((op) => op.id).join(", ")})` : ""}; add one with edit`);
		const cur = sc.ops[at];
		const name = cur.op;
		const known = [...Object.keys(PARAMS[name]), ...FIELDS[name]];
		if (!known.includes(param)) throw new EditError(`${l}: ${name} has no ${param}${known.length ? ` (it takes ${known.join(", ")})` : ""}`);
		const next = naming ? {
			...cur,
			file: void 0,
			[param]: x.value
		} : {
			...cur,
			[param]: x.value
		};
		if (x.value === null) delete next[param];
		sc.ops[at] = new Checker(true, naming ? o.fileOf : void 0).op(next, `${l} (${sc.id} ${String(cur.id)})`);
	}
	return out;
}
// src/main/studio/beats.ts
/**
* Beats and hits in a song, found by Studio itself (the libraries that usually do this are GPL, which Conduit can't
* ship). The method is the textbook one: an onset strength curve from spectral flux on a log spectrum, the tempo from
* its autocorrelation (weighted toward 120 BPM, an octave either side), then beats placed by dynamic programming so
* each lands on a strong onset while keeping close to that tempo (Ellis, "Beat Tracking by Dynamic Programming", 2007).
* Hits are the curve's clear peaks: drums, stabs, the moments a cut can land on.
*/
var BEAT_SR = 11025;
var N = 1024;
var HOP = 256;
/** In-place radix-2 FFT of re/im (length a power of two). */
function fft(re, im) {
	const n = re.length;
	for (let i = 1, j = 0; i < n; i++) {
		let bit = n >> 1;
		for (; j & bit; bit >>= 1) j ^= bit;
		j ^= bit;
		if (i < j) {
			[re[i], re[j]] = [re[j], re[i]];
			[im[i], im[j]] = [im[j], im[i]];
		}
	}
	for (let len = 2; len <= n; len <<= 1) {
		const ang = -2 * Math.PI / len;
		const wr = Math.cos(ang);
		const wi = Math.sin(ang);
		for (let i = 0; i < n; i += len) {
			let cr = 1;
			let ci = 0;
			for (let k = 0; k < len / 2; k++) {
				const a = i + k;
				const b = a + len / 2;
				const tr = re[b] * cr - im[b] * ci;
				const ti = re[b] * ci + im[b] * cr;
				re[b] = re[a] - tr;
				im[b] = im[a] - ti;
				re[a] += tr;
				im[a] += ti;
				const nr = cr * wr - ci * wi;
				ci = cr * wi + ci * wr;
				cr = nr;
			}
		}
	}
}
/** Onset strength per hop: the summed rise of a log-magnitude spectrum, its slow average taken away. */
function onsetCurve(samples) {
	const frames = Math.max(0, Math.floor((samples.length - N) / HOP) + 1);
	const bins = N / 2;
	const win = new Float64Array(N).map((_, i) => .5 - .5 * Math.cos(2 * Math.PI * i / N));
	const re = new Float64Array(N);
	const im = new Float64Array(N);
	let prev = new Float64Array(bins);
	const flux = new Float64Array(frames);
	for (let f = 0; f < frames; f++) {
		const o = f * HOP;
		for (let i = 0; i < N; i++) {
			re[i] = samples[o + i] * win[i];
			im[i] = 0;
		}
		fft(re, im);
		const cur = new Float64Array(bins);
		let sum = 0;
		for (let k = 3; k < bins; k++) {
			cur[k] = Math.log1p(1e3 * Math.hypot(re[k], im[k]));
			const d = cur[k] - prev[k];
			if (d > 0 && f > 0) sum += d;
		}
		flux[f] = sum;
		prev = cur;
	}
	const half = Math.round(.15 * BEAT_SR / HOP);
	const out = new Float64Array(frames);
	let run = 0;
	const pre = new Float64Array(frames + 1);
	for (let f = 0; f < frames; f++) pre[f + 1] = pre[f] + flux[f];
	for (let f = 0; f < frames; f++) {
		const a = Math.max(0, f - half);
		const b = Math.min(frames, f + half + 1);
		out[f] = Math.max(0, flux[f] - (pre[b] - pre[a]) / (b - a));
		run += out[f] * out[f];
	}
	const sd = Math.sqrt(run / Math.max(1, frames)) || 1;
	for (let f = 0; f < frames; f++) out[f] /= sd;
	return out;
}
/** The beat period in hops, from the curve's autocorrelation between 50 and 220 BPM, weighted toward 120. */
function period(env) {
	const fps = BEAT_SR / HOP;
	const lo = Math.floor(60 * fps / 220);
	const hi = Math.ceil(60 * fps / 50);
	const sm = env.map((_, i) => .25 * (env[i - 1] ?? 0) + .5 * env[i] + .25 * (env[i + 1] ?? 0));
	const score = /* @__PURE__ */ new Float64Array(54);
	for (let lag = lo; lag <= 53; lag++) {
		let s = 0;
		for (let i = lag; i < sm.length; i++) s += sm[i] * sm[i - lag];
		const bpm = 60 * fps / lag;
		const w = Math.exp(-.5 * (Math.log2(bpm / 120) / 1) ** 2);
		score[lag] = s / Math.max(1, env.length - lag) * w;
	}
	let best = lo;
	for (let lag = lo; lag <= hi; lag++) if (score[lag] > score[best]) best = lag;
	const a = score[best - 1] ?? 0;
	const b = score[best];
	const c = score[best + 1] ?? 0;
	const d = a - 2 * b + c;
	return d < 0 ? best + .5 * (a - c) / d : best;
}
/** Beats as hops: each lands near an onset, spaced close to the period (tightness as in Ellis 2007). */
function track(env, p, tightness = 100) {
	const n = env.length;
	if (n === 0 || !(p > 1)) return [];
	const score = new Float64Array(n);
	const back = new Int32Array(n).fill(-1);
	const lo = Math.max(1, Math.round(p / 2));
	const hi = Math.round(2 * p);
	for (let t = 0; t < n; t++) {
		let best = 0;
		let from = -1;
		for (let q = t - hi; q <= t - lo; q++) {
			if (q < 0) continue;
			const s = score[q] - tightness * Math.log((t - q) / p) ** 2;
			if (from < 0 || s > best) {
				best = s;
				from = q;
			}
		}
		score[t] = env[t] + (from >= 0 ? Math.max(0, best) : 0);
		back[t] = from >= 0 && best > 0 ? from : -1;
	}
	let end = n - 1;
	for (let t = Math.max(0, n - Math.round(p)); t < n; t++) if (score[t] > score[end]) end = t;
	const beats = [];
	for (let t = end; t >= 0; t = back[t]) beats.push(t);
	beats.reverse();
	const strong = beats.map((b) => Math.max(env[b - 1] ?? 0, env[b], env[b + 1] ?? 0));
	const mean = strong.reduce((x, y) => x + y, 0) / Math.max(1, strong.length);
	let a = 0;
	let z = beats.length;
	while (a < z && strong[a] < .25 * mean) a++;
	while (z > a && strong[z - 1] < .25 * mean) z--;
	return beats.slice(a, z);
}
/** Clear peaks of the curve: a local maximum over about 0.1 s and well above its neighbourhood. */
function hitsOf(env) {
	const w = Math.round(.1 * BEAT_SR / HOP);
	const avg = Math.round(.5 * BEAT_SR / HOP);
	const out = [];
	for (let i = 0; i < env.length; i++) {
		let max = true;
		for (let k = Math.max(0, i - w); k <= Math.min(env.length - 1, i + w); k++) if (env[k] > env[i] || env[k] === env[i] && k < i) max = false;
		if (!max) continue;
		let s = 0;
		let c = 0;
		for (let k = Math.max(0, i - avg); k <= Math.min(env.length - 1, i + avg); k++) s += env[k], c++;
		if (env[i] > 1.5 && env[i] > 2.5 * (s / c)) out.push(i);
	}
	return out;
}
/** How clearly the curve repeats at the period: its autocorrelation there against at no lag, 0 to 1. */
function clarity(env, p) {
	const mean = env.reduce((x, y) => x + y, 0) / Math.max(1, env.length);
	const at = (lag) => {
		let s = 0;
		for (let i = lag; i < env.length; i++) s += (env[i] - mean) * (env[i - lag] - mean);
		return s / Math.max(1, env.length - lag);
	};
	const zero = at(0);
	if (!(zero > 0)) return 0;
	const r = Math.max(at(Math.floor(p)), at(Math.ceil(p)));
	return +Math.max(0, Math.min(1, r / zero)).toFixed(2);
}
/** Twice or half the period, when the curve repeats there nearly as strongly (unweighted) as at the period. */
function otherCount(env, p) {
	const sm = env.map((_, i) => .25 * (env[i - 1] ?? 0) + .5 * env[i] + .25 * (env[i + 1] ?? 0));
	const at = (lag) => {
		const l = Math.round(lag);
		let s = 0;
		for (let i = l; i < sm.length; i++) s += sm[i] * sm[i - l];
		return s / Math.max(1, sm.length - l);
	};
	const here = at(p);
	const fps = BEAT_SR / HOP;
	for (const q of [p / 2, p * 2]) {
		const bpm = 60 * fps / q;
		if (bpm >= 40 && bpm <= 240 && at(q) >= .8 * here) return q;
	}
}
/** Beats, tempo and hits of mono samples at BEAT_SR. */
function findBeats(samples) {
	const env = onsetCurve(samples);
	const s = (hop) => +(((hop + 1) * HOP + N / 2) / BEAT_SR).toFixed(3);
	if (env.length < 16 || !env.some((v) => v > 0)) return {
		bpm: 0,
		beats: [],
		hits: [],
		steadiness: 0
	};
	const p = period(env);
	const beats = track(env, p);
	const q = otherCount(env, p);
	return {
		bpm: +(60 * BEAT_SR / HOP / p).toFixed(1),
		...q ? { alsoBpm: +(60 * BEAT_SR / HOP / q).toFixed(1) } : {},
		beats: beats.map(s),
		hits: hitsOf(env).map(s),
		steadiness: beats.length < 4 ? 0 : clarity(env, p)
	};
}
/** The nearest of sorted times to t, or undefined when none is within tolerance. */
function nearest(times, t, tolerance = Infinity) {
	let lo = 0;
	let hi = times.length;
	while (lo < hi) {
		const m = lo + hi >> 1;
		if (times[m] < t) lo = m + 1;
		else hi = m;
	}
	const best = [times[lo - 1], times[lo]].filter((x) => x !== void 0).sort((a, b) => Math.abs(a - t) - Math.abs(b - t))[0];
	return best !== void 0 && Math.abs(best - t) <= tolerance ? best : void 0;
}
// src/main/studio/saveCutCopy.ts
var target = (dest) => lstatSync(dest, {
	bigint: true,
	throwIfNoEntry: false
});
/** Remember even an absent destination as soon as the Save dialog returns, before rendering. */
function cutDestination(dest) {
	const before = target(dest);
	if (before) {
		if (!before.isFile()) throw new Error(t("Choose a regular file for the Cut."));
		accessSync(dest, constants.W_OK);
	}
	return {
		dest,
		before
	};
}
/** Publish a complete Cut with a single rename on the destination filesystem. Never remove the chosen file on failure. */
async function saveCutCopy(from, destination, checkSources, stopped) {
	const { dest, before } = typeof destination === "string" ? cutDestination(destination) : destination;
	const dir = mkdtempSync(join(dirname(dest), ".conduit-cut-"));
	const part = join(dir, "cut.mp4");
	let saved = false;
	try {
		await copyFile(from, part, constants.COPYFILE_EXCL);
		if (stopped?.()) throw new Error("stopped");
		await checkSources?.();
		if (before && process.platform !== "win32") chmodSync(part, Number(before.mode & 511n));
		const current = target(dest);
		if (current?.dev !== before?.dev || current?.ino !== before?.ino || current?.size !== before?.size || current?.mtimeNs !== before?.mtimeNs) throw new Error(t("The destination changed while saving the Cut. Try again."));
		if (stopped?.()) throw new Error("stopped");
		renameSync(part, dest);
		saved = true;
	} finally {
		if (!saved) try {
			unlinkSync(part);
		} catch {}
		try {
			rmdirSync(dir);
		} catch {}
	}
}
// src/main/studio/commands.ts
/**
* Render commands: a scene whose plan names a command that renders it
* (Remotion, HyperFrames, Blender, an FFmpeg script, a ComfyUI workflow).
* Studio fills in a few placeholders, runs the command in the production's
* folder, shows its progress and keeps its log, and takes the file it writes
* as the scene's next version. A tool only has to understand its own command
* line (Eric, 2026-12-11: "contracts, not integrations").
*
* A command runs code on the person's computer, so none runs until the
* person allows that exact command line for that production, in Studio's
* window (production.ts keeps the answers). Kept free of Electron.
*/
/** The placeholders a command line may use: the whole vocabulary. */
var PLACEHOLDERS = [
	"out",
	"fps",
	"w",
	"h",
	"from",
	"to",
	"scene"
];
var RENDER_EXTS = [
	"mp4",
	"mov",
	"webm",
	"mkv"
];
var MAX_ARGS = 200;
var MAX_ARG = 2e3;
var MAX_INPUTS = 200;
/** Inputs bigger than this are known by their size and time, not read whole at every scan. */
var READ_UP_TO = 32 << 20;
/** The log kept per render: once it passes four times this, it is cut back to this much, its newest part. */
var LOG_KEEP = 262144;
var LOG_ROLL = LOG_KEEP * 4;
/** Checks an agent's render block; throws with what's wrong. Paths in inputs stay inside the production's folder. */
function cleanRender(raw, folder) {
	if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new Error("render is { cmd, args, inputs }: the command that renders the scene");
	const r = raw;
	const cmd = typeof r.cmd === "string" ? r.cmd.trim() : "";
	if (!cmd || cmd.length > 300) throw new Error("render.cmd is the program to run, e.g. \"npx\" or \"blender\"");
	const args = r.args === void 0 ? [] : r.args;
	if (!Array.isArray(args) || args.length > MAX_ARGS || !args.every((a) => typeof a === "string" && a.length <= MAX_ARG)) throw new Error(`render.args is a list of at most ${MAX_ARGS} words, each a string`);
	if (!args.some((a) => a.includes("{out}"))) throw new Error("render.args must say where the file goes, with {out}");
	const unknown = [...new Set(args.flatMap((a) => [...a.matchAll(/\{(\w+)\}/g)].map((m) => m[1])))].filter((k) => !PLACEHOLDERS.includes(k));
	if (unknown.length) throw new Error(`render.args uses ${unknown.map((k) => `{${k}}`).join(", ")}; the placeholders are ${PLACEHOLDERS.map((k) => `{${k}}`).join(" ")}`);
	const inputs = r.inputs === void 0 ? [] : r.inputs;
	if (!Array.isArray(inputs) || inputs.length > MAX_INPUTS || !inputs.every((i) => typeof i === "string" && i.trim())) throw new Error(`render.inputs is a list of at most ${MAX_INPUTS} files the render reads`);
	const kept = inputs.map((i) => {
		const rel = relative(folder, resolve(folder, i));
		if (rel.startsWith("..") || isAbsolute(rel)) throw new Error(`render.inputs: ${i} is outside the production's folder`);
		return rel.split(sep).join("/");
	});
	const ext = r.ext === void 0 ? "mp4" : r.ext;
	if (!RENDER_EXTS.includes(ext)) throw new Error(`render.ext is one of ${RENDER_EXTS.join(", ")}`);
	return {
		cmd,
		args,
		...kept.length ? { inputs: kept } : {},
		...ext !== "mp4" ? { ext } : {}
	};
}
/** The command line as the person approves it: the program and its words, placeholders unfilled. */
function commandLine(r) {
	return [r.cmd, ...r.args ?? []].map((a) => /^[\w@%+=:,./{}-]+$/.test(a) ? a : JSON.stringify(a)).join(" ");
}
/** Which approval a render needs: one per command line in a production. */
function commandKey(r) {
	return createHash("sha1").update(JSON.stringify([r.cmd, r.args ?? []])).digest("hex").slice(0, 16);
}
/** Whether the command renders only the scene's used stretch ({from} or {to}), so its file starts at the scene's in. */
var rendersRange = (r) => (r.args ?? []).some((a) => /\{(from|to)\}/.test(a));
/** Every file an input names: itself, or for a folder what is in it. */
function filesOf(abs, out = [], depth = 0) {
	try {
		const st = statSync(abs);
		if (st.isFile()) out.push(abs);
		else if (st.isDirectory() && depth < 6) {
			for (const f of readdirSync(abs).sort()) if (!/^(node_modules|\.git|\.conduit-studio)$/.test(f)) filesOf(join(abs, f), out, depth + 1);
		}
	} catch {}
	return out;
}
/**
* What a render is made from: its command, the placeholders' values (but not {out}), and its inputs' contents,
* so the same command over the same files is the same render, made once. Null when an input is missing.
*/
function renderHash(r, folder, vars, sum) {
	const h = createHash("sha1").update(JSON.stringify([
		r.cmd,
		r.args,
		r.ext ?? "mp4",
		vars
	]));
	for (const i of r.inputs ?? []) {
		const abs = resolve(folder, i);
		if (!existsSync(abs)) return { missing: i };
		for (const f of filesOf(abs)) {
			const st = statSync(f);
			h.update(relative(folder, f) + "\0" + (st.size > READ_UP_TO ? `${st.size}:${st.mtimeMs}` : sum(f) ?? `${st.size}:${st.mtimeMs}`));
		}
	}
	return { hash: h.digest("hex").slice(0, 12) };
}
function fill(args, vars) {
	return args.map((a) => a.replace(/\{(\w+)\}/g, (m, k) => k in vars ? vars[k] : m));
}
/** How far along a tool says it is, from a line of its output: "42%", or "frame 12/96" and the like. */
function progressOf(line) {
	const pct = [...line.matchAll(/(\d{1,3}(?:\.\d+)?)\s?%/g)].at(-1);
	if (pct) {
		const p = Number(pct[1]) / 100;
		if (p >= 0 && p <= 1) return p;
	}
	const of = [...line.matchAll(/\b(\d+)\s*(?:\/|of)\s*(\d+)\b/g)].at(-1);
	if (of && Number(of[2]) > 0 && Number(of[1]) <= Number(of[2])) return Number(of[1]) / Number(of[2]);
	return null;
}
/** Quotes a word for cmd.exe, which Windows needs to start npx, pnpm and other .cmd programs. */
function winQuote(a) {
	return /^[\w@+=:,./\\-]+$/.test(a) ? a : `"${a.replace(/"/g, "\"\"")}"`;
}
function runCommand(cmd, args, o) {
	const head = `$ ${commandLine({
		cmd,
		args
	})}\n`;
	writeFileSync(o.log, head);
	const win = process.platform === "win32";
	const p = win ? spawn([cmd, ...args].map(winQuote).join(" "), {
		cwd: o.cwd,
		shell: true,
		windowsHide: true,
		stdio: [
			"ignore",
			"pipe",
			"pipe"
		]
	}) : spawn(cmd, args, {
		cwd: o.cwd,
		stdio: [
			"ignore",
			"pipe",
			"pipe"
		],
		detached: true
	});
	let written = Buffer.byteLength(head);
	let tail = "";
	let hung = false;
	/**
	* Adds output to the log, and once the log passes LOG_ROLL rewrites it with its newest LOG_KEEP instead, so the
	* file always ends with the latest output: a render that fails after megabytes of progress lines shows its
	* failure, not the middle of its run. Counted in bytes, and cut at a line's start, so a log of any script reads
	* as whole lines.
	*/
	const write = (s) => {
		const add = Buffer.from(s);
		if (written + add.length > LOG_ROLL) try {
			const kept = readFileSync(o.log);
			const from = Math.max(0, kept.length - LOG_KEEP);
			const next = firstBreak(kept, from);
			const at = next >= 0 && next < kept.length - 1 ? kept[next] === 13 && kept[next + 1] === 10 ? next + 2 : next + 1 : from;
			const note = Buffer.from("[... earlier output dropped]\n");
			writeFileSync(o.log, Buffer.concat([note, kept.subarray(at)]));
			written = note.length + kept.length - at;
		} catch {
			written = 0;
		}
		appendFileSync(o.log, add);
		written += add.length;
	};
	const quietMs = o.quietMs ?? 6e5;
	let quiet = null;
	const watch = () => {
		if (quiet) clearTimeout(quiet);
		quiet = setTimeout(() => {
			hung = true;
			stop();
		}, quietMs);
	};
	const take = (d) => {
		watch();
		const s = String(d);
		tail = (tail + s).slice(-4e3);
		write(s);
		for (const line of s.split(/[\r\n]+/)) {
			const at = progressOf(line);
			if (at !== null) o.onProgress(at);
		}
	};
	p.stdout?.on("data", take);
	p.stderr?.on("data", take);
	const done = new Promise((ok) => {
		p.on("error", (e) => {
			if (quiet) clearTimeout(quiet);
			ok({
				ok: false,
				why: `${cmd} didn't start: ${e.message}`
			});
		});
		p.on("close", (code, signal) => {
			if (quiet) clearTimeout(quiet);
			if (hung) return ok({
				ok: false,
				why: `${cmd} wrote nothing for ${Math.round(quietMs / 6e4) || 1} min, so Conduit stopped it`
			});
			if (code === 0) return ok({ ok: true });
			const last = tail.split(/\r?\n/).map((x) => x.trim()).filter(Boolean).slice(-8).join("\n");
			ok({
				ok: false,
				why: `${cmd} stopped (${signal ?? code})${last ? `:\n${last}` : ""}`
			});
		});
	});
	function stop() {
		if (p.exitCode !== null || !p.pid) return;
		try {
			if (win) spawn("taskkill", [
				"/pid",
				String(p.pid),
				"/T",
				"/F"
			], { windowsHide: true });
			else process.kill(-p.pid, "SIGTERM");
		} catch {
			p.kill();
		}
	}
	watch();
	return {
		done,
		stop
	};
}
/** The first line break in `buf` at or after `from`: a \n, or a \r, which tools' progress bars end their lines with. */
var firstBreak = (buf, from) => {
	const nl = buf.indexOf(10, from);
	const cr = buf.indexOf(13, from);
	return nl < 0 ? cr : cr < 0 ? nl : Math.min(nl, cr);
};
/** The last lines of a render's log, for the person and the agent. */
function logTail(log, lines = 20) {
	try {
		return readFileSync(log, "utf8").split(/\r?\n/).slice(-lines).join("\n").trim();
	} catch {
		return "";
	}
}
// src/main/studio/sources.ts
/**
* A production's sources: every footage and audio file it has (the plan's
* clips and music, the shelf's, and the ones in its folder), how long each
* is, which stretches the Cut uses and which it leaves out, and the
* transcripts agents write for them. Studio shows them so the person can see
* what was used and what wasn't, and point at a different stretch; it never
* cuts anything itself.
*/
var VIDEO_FILE = /\.(mp4|mov|m4v|webm|mkv|avi)$/i;
var AUDIO_FILE$1 = /\.(mp3|wav|m4a|aac|ogg|flac)$/i;
var MAX_SEGMENTS = 2e4;
var MAX_SEGMENT_CHARS = 2e3;
/** A whole transcript's words: reading it back through a bot's plugin fits one answer. */
var MAX_TRANSCRIPT_CHARS = 2e6;
/** A file as the plan writes it: relative to the folder when inside it, with forward slashes. */
function planPath(folder, abs) {
	const rel = relative(folder, abs);
	return rel.startsWith("..") || isAbsolute(rel) ? abs : rel.split(sep).join("/");
}
function absOf(folder, f) {
	return resolve(isAbsolute(f) ? f : join(folder, f));
}
/** The stretches of [0, seconds] no use covers, `min` seconds or longer. */
function unusedRanges(seconds, uses, min = 1) {
	const spans = uses.map((u) => [Math.max(0, u.from_s), Math.min(seconds, u.to_s)]).filter(([a, b]) => b > a).sort((x, y) => x[0] - y[0]);
	const out = [];
	let at = 0;
	for (const [a, b] of spans) {
		if (a - at >= min) out.push([round(at), round(a)]);
		at = Math.max(at, b);
	}
	if (seconds - at >= min) out.push([round(at), round(seconds)]);
	return out;
}
var round = (n) => Math.round(n * 1e3) / 1e3;
/** Windows' and the Mac's file systems don't tell Clip.MP4 from clip.mp4. */
var FOLDS_CASE = process.platform === "win32" || process.platform === "darwin";
/** Whether two paths name the same file: folded where the file system ignores case (tests set `fold`). */
var samePath = (a, b, fold = FOLDS_CASE) => fold ? a.toLowerCase() === b.toLowerCase() : a === b;
/** Every source, the plan's first (in its order), then the shelf's, then the rest of the folder's. */
function listSources(i) {
	const order = [];
	const fold = i.foldCase ?? FOLDS_CASE;
	const same = (a, b) => samePath(a, b, fold);
	const add = (abs) => {
		if (!order.some((x) => same(x, abs))) order.push(abs);
	};
	for (const sc of i.plan.scenes) if (sc.file && VIDEO_FILE.test(sc.file)) add(absOf(i.folder, sc.file));
	if (i.plan.music) add(absOf(i.folder, i.plan.music));
	for (const c of i.plan.audio ?? []) if (VIDEO_FILE.test(c.file) || AUDIO_FILE$1.test(c.file)) add(absOf(i.folder, c.file));
	for (const e of i.shelf) if (VIDEO_FILE.test(e.file) || AUDIO_FILE$1.test(e.file)) add(resolve(e.file));
	for (const f of [...i.folderFiles].sort()) if (VIDEO_FILE.test(f) || AUDIO_FILE$1.test(f)) add(resolve(f));
	const copyOf = (abs) => [...i.copies ?? []].find(([c]) => same(c, abs))?.[1];
	const inPlan = (abs) => i.plan.scenes.some((sc) => sc.file && same(absOf(i.folder, sc.file), abs)) || !!i.plan.music && same(absOf(i.folder, i.plan.music), abs) || !!i.plan.audio?.some((c) => same(absOf(i.folder, c.file), abs));
	return order.filter((abs) => existsSync(abs)).filter((abs) => {
		const of = copyOf(abs);
		return !of || !existsSync(of) || inPlan(abs);
	}).map((abs) => {
		const seconds$1 = i.seconds(abs);
		const uses = [];
		for (const sc of i.plan.scenes) {
			if (!sc.file || !same(absOf(i.folder, sc.file), abs)) continue;
			const remap = sc.ops?.find((o) => o.op === "remap");
			const src = remap && remap.op === "remap" ? typeof remap.src === "number" ? [remap.src] : remap.src.map((k) => k.v) : null;
			const from = src ? Math.min(...src) : sc.in ? seconds(sc.in) : 0;
			const to = src ? Math.max(...src) : sc.out ? seconds(sc.out) : seconds$1 ?? from;
			uses.push({
				scene: sc.id,
				from_s: round(from),
				to_s: round(to)
			});
		}
		for (const c of i.plan.audio ?? []) {
			if (!same(absOf(i.folder, c.file), abs)) continue;
			const from = c.in ?? 0;
			uses.push({
				scene: c.scene ? `${c.scene} (${c.id ?? "sound"})` : c.id ?? "sound",
				from_s: round(from),
				to_s: round(c.out ?? seconds$1 ?? from)
			});
		}
		if (i.plan.music && same(absOf(i.folder, i.plan.music), abs)) {
			const from = Math.max(0, i.plan.musicIn ?? 0);
			const to = from + i.cutFrames / (i.cutFps ?? fpsOf(i.plan));
			uses.push({
				scene: "music",
				from_s: round(from),
				to_s: round(seconds$1 != null ? Math.min(seconds$1, to) : to)
			});
		}
		const shelf = i.shelf.find((e) => same(resolve(e.file), abs));
		const rate = VIDEO_FILE.test(abs) ? i.rate?.(abs) : null;
		const copies = [...i.copies ?? []].filter(([c, of]) => same(of, abs) && existsSync(c) && !inPlan(c)).map(([c]) => planPath(i.folder, c));
		return {
			file: planPath(i.folder, abs),
			name: shelf ? shelf.title : basename(abs),
			kind: VIDEO_FILE.test(abs) ? "video" : "audio",
			seconds: seconds$1,
			...seconds$1 == null && i.lengthUnknown?.(abs) ? { lengthUnknown: true } : {},
			...rate ? { rate } : {},
			...copies.length ? { copies } : {},
			asset: shelf ? {
				slot: shelf.slot,
				version: shelf.version,
				title: shelf.title
			} : void 0,
			uses,
			unused: seconds$1 != null ? unusedRanges(seconds$1, uses) : [],
			transcript: i.hasTranscript(abs)
		};
	});
}
function transcriptFile(data, folder, abs) {
	return join(data, "transcripts", `${createHash("sha1").update(planPath(folder, abs)).digest("hex").slice(0, 16)}.json`);
}
function hasTranscript(data, folder, abs) {
	return existsSync(transcriptFile(data, folder, abs));
}
function readTranscript(data, folder, abs) {
	try {
		const t = JSON.parse(readFileSync(transcriptFile(data, folder, abs), "utf8"));
		if (!Array.isArray(t.segments)) return null;
		const segments = t.segments.filter((g) => !!g && typeof g === "object" && Number.isFinite(g.start) && Number.isFinite(g.end) && g.start <= g.end && typeof g.text === "string");
		if (!segments.length) return null;
		return {
			segments,
			by: t.by,
			at: t.at
		};
	} catch {
		return null;
	}
}
/** Checks an agent's segments and keeps them, in order. */
function writeTranscript(data, folder, abs, raw, by, now) {
	if (!Array.isArray(raw) || raw.length > MAX_SEGMENTS) throw new Error(`segments is a list of at most ${MAX_SEGMENTS} { start, end, text } in the source's seconds`);
	if (!raw.length) throw new Error("A transcript needs at least one segment. The existing transcript was not changed.");
	const segments = raw.map((x, n) => {
		const s = x && typeof x === "object" ? x : {};
		const start = Number(s.start);
		const end = Number(s.end);
		if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start) throw new Error(`segment ${n + 1}: start and end are seconds, end after start`);
		if (typeof s.text !== "string") throw new Error(`segment ${n + 1}: text is the words`);
		const from = round(start);
		const to = round(end);
		if (!Number.isFinite(from) || !Number.isFinite(to) || to <= from) throw new Error(`segment ${n + 1}: start and end must be finite and end after start at millisecond precision`);
		const seg = {
			start: from,
			end: to,
			text: s.text.slice(0, MAX_SEGMENT_CHARS)
		};
		if (typeof s.speaker === "string" && s.speaker.trim()) seg.speaker = s.speaker.trim().slice(0, 60);
		return seg;
	});
	if (segments.reduce((n, x) => n + x.text.length + (x.speaker?.length ?? 0), 0) > MAX_TRANSCRIPT_CHARS) throw new Error(`that transcript is longer than ${MAX_TRANSCRIPT_CHARS.toLocaleString("en")} characters in all; split the source or write the part being worked on`);
	segments.sort((a, b) => a.start - b.start);
	const f = transcriptFile(data, folder, abs);
	mkdirSync(join(data, "transcripts"), { recursive: true });
	writeFileSync(f, JSON.stringify({
		file: planPath(folder, abs),
		by,
		at: now,
		segments
	}));
	return segments;
}
function copiesFile(data) {
	return join(data, "sources.json");
}
/** The marked copies, as the plan writes their paths: copy to the file kept. A pointer that folds to itself is dropped. */
function readCopies(data, fold = FOLDS_CASE) {
	try {
		const j = JSON.parse(readFileSync(copiesFile(data), "utf8"));
		const out = {};
		for (const [k, v] of Object.entries(j.copies ?? {})) if (typeof v === "string" && v && !samePath(k, v, fold)) out[k] = v;
		return out;
	} catch {
		return {};
	}
}
function writeCopies(data, copies) {
	mkdirSync(data, { recursive: true });
	writeFileSync(copiesFile(data), JSON.stringify({ copies }, null, 1));
}
var DATA_DIR = ".conduit-studio";
/** Home's picture of a production, in its `.conduit-studio`. */
var POSTER = "poster.jpg";
/** An agent counts as working this long after its last call. */
var WORKING_MS = 8e3;
/** The longest line said on a note thread. */
var MAX_SAID = 2e3;
var IGNORED_DIR = /^(node_modules|dist|out|renders?|\.git|\.vite|\.conduit-studio|\.next|\.cache|Inbox|Plan)$/;
/** A folder in the production the person drops files into: each goes on the shelf as theirs, then moves to Added. */
var INBOX = "Inbox";
var INBOX_DONE = "Added";
var IGNORED_FILE = /\.(orig|log|jsonl|tmp|part\.mp4)$|\.bak|~$/;
var AUDIO = /^(mp3|wav|m4a|aac|ogg|flac)$/;
var PICTURE = /\.(png|jpe?g|webp|gif)$/i;
/** What a clip scene may be: a video file. */
var CLIP = /\.(mp4|mov|m4v|webm|mkv|avi)$/i;
/** What a scene that is a file, or a layer over one, may be: a video or a still. */
var SHOT = /\.(mp4|mov|m4v|webm|mkv|avi|png|jpe?g|webp|bmp|tiff?)$/i;
/** What a sound under the Cut may be: an audio file, or a video's sound. */
var SOUND = /\.(mp3|wav|m4a|aac|ogg|flac|mp4|mov|m4v|webm|mkv|avi)$/i;
/**
* Why a scene's command can't be filled in and run, if it can't: a {to} with no out would reach the tool as an
* empty argument, which it then reports as its own confusing failure. The one place the window and the agent read it.
*/
var cannotFill = (sc, r) => !sc.out && (r.args ?? []).some((a) => a.includes("{to}")) ? "its command uses {to}, but the scene has no out" : null;
/** How soon after the production changes Studio brings Start here's part it keeps up to date. */
var FACTS_EVERY_MS = 5e3;
/** Most of Start here studio_join hands over; the rest is a page read away. */
var HANDOVER_CHARS = 2e4;
var AUDIO_FILE = /\.(mp3|wav|m4a|aac|ogg|flac)$/i;
/** Why a poke failed when it threw: an Error's message, or what was thrown if it wasn't one. */
var pokeReason = (e) => e?.message || String(e);
/** What a scene page or a render command says on a Hermes host, where Studio runs no browser and no commands. */
var ON_A_COMPUTER = "renders only on a computer with Conduit Studio open";
/** Answers kept in memory, for a production opened without Conduit's data folder (tests). */
function memoryTrust() {
	const m = /* @__PURE__ */ new Map();
	return {
		get: (f, k) => m.get(`${f}\n${k}`),
		set: (f, k, a) => void m.set(`${f}\n${k}`, a)
	};
}
/**
* A film from before its Cuts were counted: the cuts it kept are numbered in the order they were kept, then the Working
* Cut, so the count goes on from there, and what was said on one of them says its number too.
*/
function numberCuts(s) {
	if (s.seq.cut !== void 0 && s.cutNumbers) return s;
	const numbers = /* @__PURE__ */ new Map();
	const counted = s.seq.cut !== void 0;
	for (const c of [...s.passes, s.cuts.working]) {
		if (!c?.key || numbers.has(c.key)) continue;
		const n = counted ? c.version : numbers.size + 1;
		if (n) numbers.set(c.key, n);
	}
	for (const c of [
		...s.passes,
		s.cuts.working,
		s.cuts.approved
	]) {
		const n = c?.key ? numbers.get(c.key) : void 0;
		if (c && n) c.version = n;
	}
	for (const n of [...s.notes, ...s.changes]) {
		const version = n.cutKey ? numbers.get(n.cutKey) : void 0;
		if (version) n.cutVersion ??= version;
	}
	if (!counted) s.seq = {
		...s.seq,
		cut: numbers.size
	};
	s.cutNumbers = Object.fromEntries(numbers);
	return s;
}
var Production = class extends EventEmitter {
	folder;
	data;
	s;
	deps;
	now;
	watcher = null;
	/** The Plan's pages, in the production's Plan folder. */
	pages;
	/** Start here's part Studio keeps, brought up to date a few seconds after the production last changed. */
	factsTimer = null;
	fileHash = /* @__PURE__ */ new Map();
	hashing = /* @__PURE__ */ new Set();
	/** Clip files whose read failed: how many times, when to try again, and which generation of the file failed. */
	unreadable = /* @__PURE__ */ new Map();
	/** Clip scenes whose plan names no video file there: the file last said to be missing, per scene id. */
	missingClips = /* @__PURE__ */ new Map();
	queue = [];
	job = null;
	building = {};
	peakCache = /* @__PURE__ */ new Map();
	pushTimer = null;
	/** Shows an agent no longer working once its last call is WORKING_MS old: nothing else would tell the window. */
	settleTimer = null;
	closed = false;
	musicSeen = null;
	/** The last thing board.json broke, so it is logged once. */
	boardProblem = null;
	/** Whether the film already said its folder went and its saves are skipped. */
	saidGone = false;
	/** Sources' lengths by path, read again when a file's size or time changes. */
	lengths = /* @__PURE__ */ new Map();
	/** For each scene Studio makes from its picture, that picture's version (the scene's version is it plus the edits). */
	bases = {};
	/** Layer files the plan names that aren't there, said once each. */
	missingLayers = /* @__PURE__ */ new Set();
	/** The folder's video and audio files, found at each rescan. */
	media = [];
	probing = null;
	probeAgain = false;
	probingRenders = null;
	/** The scenes the plan listed when it last changed (null until the production first reads it). */
	planIds = null;
	/** Every scene a plan has listed since the production opened: one dropped from it isn't a scene shown ahead of its plan. */
	listed = /* @__PURE__ */ new Set();
	/** Render files whose rate FFprobe couldn't tell: not asked again while this production is open. */
	rateUnknown = /* @__PURE__ */ new Set();
	stripping = null;
	stripAgain = false;
	stripFailed = /* @__PURE__ */ new Set();
	trust;
	/** Render commands running now, stopped when the production closes. */
	running = /* @__PURE__ */ new Set();
	constructor(deps) {
		super();
		this.deps = deps;
		this.trust = deps.trust ?? memoryTrust();
		this.now = deps.now ?? Date.now;
		this.folder = resolve(deps.folder);
		this.data = join(this.folder, DATA_DIR);
		for (const d of [
			"renders",
			"frames",
			"parts",
			"cuts",
			"shelf"
		]) mkdirSync(join(this.data, d), { recursive: true });
		this.s = this.load();
		this.pages = new Pages(this.folder, this.data, this.now);
		this.seedPlanWrote();
		if (deps.watch !== false) this.startWatch();
	}
	get id() {
		return this.s.id;
	}
	get title() {
		return this.s.title;
	}
	get person() {
		return this.deps.person || "the person directing";
	}
	/** Whether two paths name the same source, folded where the file system ignores case. */
	get folds() {
		return this.deps.foldCase ?? FOLDS_CASE;
	}
	load() {
		const f = join(this.data, "state.json");
		const fresh = {
			v: 1,
			id: createHash("sha1").update(this.folder + this.now()).digest("hex").slice(0, 10),
			title: basename(this.folder),
			sceneUrl: "http://127.0.0.1:5173/",
			stage: {
				w: 1920,
				h: 1080,
				dur: 0,
				scene: null
			},
			scenes: {},
			passes: [],
			cuts: {},
			notes: [],
			changes: [],
			shelf: [],
			agents: {},
			seq: {
				note: 0,
				change: 0,
				batch: 0,
				pass: 0
			},
			log: []
		};
		try {
			const { commands: _c, ...kept } = JSON.parse(readFileSync(f, "utf8"));
			const notes = (kept.notes ?? []).map((n) => n.thread || !n.reply ? n : {
				...n,
				thread: [{
					by: n.to ?? "",
					text: n.reply,
					t: n.closed ?? n.opened ?? n.created,
					...n.status === "done" ? { done: true } : {}
				}]
			});
			return numberCuts({
				...fresh,
				...kept,
				notes,
				sceneUrl: pageAddressOf(kept.sceneUrl) ?? fresh.sceneUrl
			});
		} catch {
			return fresh;
		}
	}
	/** The person's answer to a command line, from Conduit's own data folder. */
	answer(key) {
		const a = this.trust.get(this.folder, key);
		return a && typeof a.allowed === "boolean" ? a : void 0;
	}
	/** Whether the record was written: a folder removed outside Studio has none left to keep. */
	save() {
		if (!existsSync(this.data)) {
			if (!this.saidGone) {
				this.saidGone = true;
				this.log("The film’s folder is gone; changes aren’t being saved.");
			}
			return false;
		}
		const f = join(this.data, "state.json");
		const agents = Object.fromEntries(Object.entries(this.s.agents).map(([k, { token: _t, ...a }]) => [k, a]));
		try {
			writeFileSync(f + ".tmp", JSON.stringify({
				...this.s,
				agents
			}, null, 1));
			renameSync(f + ".tmp", f);
		} catch (e) {
			if (e.code === "ENOENT" && !existsSync(this.data)) return false;
			throw e;
		}
		this.saidGone = false;
		return true;
	}
	/** Saves and tells the window, at most every 30 ms. */
	push() {
		if (this.closed) return;
		if (this.pushTimer) clearTimeout(this.pushTimer);
		this.pushTimer = setTimeout(() => {
			this.pushTimer = null;
			if (this.save()) this.emit("change");
		}, 30);
		if (this.deps.watch !== false && !this.factsTimer) this.factsTimer = setTimeout(() => {
			this.factsTimer = null;
			if (!this.closed) this.syncFacts();
		}, FACTS_EVERY_MS);
	}
	/** Tells the window something changed (an agent's work, from outside a tool call). */
	changed() {
		this.push();
	}
	log(m) {
		this.s.log.unshift({
			t: this.now(),
			m
		});
		this.s.log = this.s.log.slice(0, 600);
	}
	plan() {
		try {
			const p = JSON.parse(this.cutText());
			const rate = cutRate(p.rate);
			const time = (v) => timeOf(v, rate ?? 30);
			return planSound({
				page: pageAddressOf(p.page) ?? null,
				scenes: Array.isArray(p.scenes) ? p.scenes.filter((x) => x && typeof x.id === "string").map((x) => {
					const sc = { id: x.id };
					if (typeof x.file === "string" && x.file) sc.file = x.file;
					else if (x.render) try {
						sc.render = cleanRender(x.render, this.folder);
					} catch {}
					for (const k of [
						"in",
						"out",
						"xfadeIn"
					]) {
						const t = time(x[k]);
						if (t) sc[k] = t;
					}
					return sceneOps(sc, x, { strict: false });
				}) : [],
				music: p.music ?? null,
				...typeof p.musicIn === "number" && p.musicIn > 0 ? { musicIn: p.musicIn } : {},
				...rate ? { rate } : {}
			}, p, { strict: false });
		} catch {
			return {
				page: null,
				scenes: [],
				music: null
			};
		}
	}
	/** The Cut's frame rate: every render and Cut is made at it. */
	fps(plan = this.plan()) {
		return fpsOf(plan);
	}
	/** The plan's version: its content's hash, so a change can say which plan it was made against. */
	planVersion() {
		try {
			const text = this.cutText();
			if (this.cutRead?.version) return this.cutRead.version;
			const version = createHash("sha1").update(text).digest("hex").slice(0, 10);
			if (this.cutRead) this.cutRead.version = version;
			return version;
		} catch {
			return "none";
		}
	}
	/**
	* cut.json as it is on disk, read again only when the file changed (a view reads it several times): its time, size,
	* inode and change time, and always after the watcher saw it written, so a same-size rewrite inside a coarse disk's
	* time tick is still read.
	*/
	cutRead = null;
	cutText() {
		const file = join(this.data, "cut.json");
		const st = statSync(file);
		const key = `${st.mtimeMs}:${st.size}:${st.ino}:${st.ctimeMs}`;
		if (this.cutRead?.key !== key) this.cutRead = {
			key,
			text: readFileSync(file, "utf8")
		};
		return this.cutRead.text;
	}
	setPlan(plan) {
		if (!existsSync(this.data)) throw new Error(FOLDER_GONE);
		writeFileSync(join(this.data, "cut.json"), JSON.stringify(plan, null, 1));
		this.cutRead = null;
		this.planChanged();
	}
	/** The plan changed (here, or an agent edited cut.json): follow its page, render what it lists, reassemble. */
	planChanged() {
		const plan = this.plan();
		const ids = new Set(plan.scenes.map((x) => x.id));
		const st = this.s.stage.scene;
		if (st && plan.scenes[0] && !ids.has(st) && (!this.planIds || this.listed.has(st))) {
			this.s.stage.scene = plan.scenes[0].id;
			if (!this.isClip(plan.scenes[0].id)) this.s.sceneUrl = this.sceneUrl(plan.scenes[0].id);
			this.log(`the Stage moved to ${plan.scenes[0].id}: ${st} isn't in the plan`);
		}
		this.planIds = ids;
		for (const id of ids) this.listed.add(id);
		if (plan.page && plan.page !== this.pageOf(this.s.sceneUrl)) {
			const first = this.s.stage.scene ?? plan.scenes[0]?.id ?? null;
			this.s.sceneUrl = plan.page;
			if (first && !this.isClip(first)) this.s.sceneUrl = this.sceneUrl(first);
			this.s.stage.scene = first;
		} else if (!this.s.stage.scene && plan.scenes[0]) {
			this.s.stage.scene = plan.scenes[0].id;
			if (!this.isClip(plan.scenes[0].id)) this.s.sceneUrl = this.sceneUrl(plan.scenes[0].id);
		}
		this.rescan();
		for (const p of plan.scenes) this.enqueue(p.id);
		this.rebuild("working").catch((e) => this.log("Working Cut failed: " + e.message));
		this.push();
	}
	pageOf(url) {
		try {
			const u = new URL(url);
			u.searchParams.delete("s");
			u.searchParams.delete("scene");
			return u.toString();
		} catch {
			return url;
		}
	}
	musicFile(plan = this.plan()) {
		const m = plan.music;
		if (!m) return null;
		const f = isAbsolute(m) ? m : join(this.folder, m);
		return existsSync(f) ? f : null;
	}
	/** The video (or still) file a scene that is a file shows, or null for a scene written in code. */
	clipFile(id, plan = this.plan()) {
		const f = plan.scenes.find((x) => x.id === id)?.file;
		if (!f || !SHOT.test(f)) return null;
		const abs = isAbsolute(f) ? f : join(this.folder, f);
		return existsSync(abs) ? abs : null;
	}
	isClip(id, plan = this.plan()) {
		return !!id && !!plan.scenes.find((x) => x.id === id)?.file;
	}
	/** The command that renders a scene from another tool, if it is one. */
	renderOf(id, plan = this.plan()) {
		const sc = id ? plan.scenes.find((x) => x.id === id) : void 0;
		return sc && !sc.file && sc.render ? sc.render : null;
	}
	/** The file the Stage plays for a scene that is a file: a clip, or the newest file a scene's command wrote. */
	mediaFile(id, plan = this.plan()) {
		const p = plan.scenes.find((x) => x.id === id);
		if (p && composes(p)) {
			const r = this.s.scenes[id]?.renders.at(-1);
			return r && existsSync(r.file) ? r.file : null;
		}
		if (this.isClip(id, plan)) return this.clipFile(id, plan);
		const spec = this.renderOf(id, plan);
		if (!spec) return null;
		const r = this.s.scenes[id]?.renders.at(-1);
		if (!r) return null;
		const raw = this.rawFile(id, r.hash, spec);
		return existsSync(raw) ? raw : existsSync(r.file) ? r.file : null;
	}
	/** The placeholders' values for a scene's command (all but {out}): the production's full size and the Cut's rate. */
	varsFor(sc, plan) {
		const range = sc.render && rendersRange(sc.render);
		const fps = this.fps(plan);
		return {
			fps: String(+fps.toFixed(3)),
			w: String(this.s.stage.w),
			h: String(this.s.stage.h),
			scene: sc.id,
			from: range && sc.in ? String(+seconds(sc.in).toFixed(6)) : range ? "0" : "",
			to: range && sc.out ? String(+seconds(sc.out).toFixed(6)) : ""
		};
	}
	/** How a scene's command stands, as an agent reads it. */
	renderState(scene, spec) {
		const id = scene.id;
		const sc = this.s.scenes[id];
		const unrun = cannotFill(scene, spec);
		if (unrun) return unrun;
		const said = this.answer(commandKey(spec));
		const missing = this.missingClips.get(id);
		if (said?.allowed === true && this.job?.id === id) return `rendering (${Math.round(this.job.progress * 100)}%)`;
		if (missing) return `waiting for ${missing}, which isn't there`;
		if (this.deps.onHost) return `waiting: its command ${ON_A_COMPUTER}`;
		if (!said) return `waiting for ${this.person} to allow the command`;
		if (!said.allowed) return `${this.person} didn't allow the command`;
		if (sc?.error) return `failed: ${sc.error}`;
		if (sc?.renders.some((r) => r.hash === sc.hash)) return `rendered (v${sc.version})`;
		return this.queue.includes(id) ? "queued" : "not rendered yet";
	}
	/** The render commands the plan names, each with the person's answer, for the window. */
	commandAsks(plan = this.plan()) {
		const out = /* @__PURE__ */ new Map();
		for (const sc of plan.scenes) {
			const r = this.renderOf(sc.id, plan);
			if (!r) continue;
			const key = commandKey(r);
			const a = out.get(key) ?? {
				key,
				line: commandLine(r),
				allowed: this.answer(key)?.allowed ?? null,
				scenes: []
			};
			a.scenes.push(sc.id);
			out.set(key, a);
		}
		return [...out.values()];
	}
	/** The person runs a command line (or doesn't), for this production only; its scenes render, or say why not. */
	answerCommand(key, allowed) {
		const ask = this.commandAsks().find((a) => a.key === key);
		if (!ask) return false;
		this.trust.set(this.folder, key, {
			line: ask.line,
			allowed,
			at: this.now()
		});
		this.log(`${allowed ? "allowed" : "didn't allow"}: ${ask.line}`);
		for (const id of ask.scenes) {
			const sc = this.s.scenes[id];
			if (sc) sc.error = allowed ? null : `${this.person} didn't allow its command`;
			if (allowed) this.enqueue(id);
		}
		this.push();
		return true;
	}
	/** What the Stage loads for a scene: its player page for a clip, the agent's page for code. */
	stageUrl(id = this.s.stage.scene) {
		if (id && (this.isClip(id) || this.renderOf(id)) && this.deps.clipPage) return `${this.deps.clipPage(this.s.id, id)}&v=${this.s.scenes[id]?.hash ?? ""}`;
		return id ? this.sceneUrl(id) : this.s.sceneUrl;
	}
	stageSize() {
		return {
			w: this.s.stage.w,
			h: this.s.stage.h
		};
	}
	/**
	* What the Stage has selected, as Studio keeps it on disk (read-only): the scene, its version and URL, the frame
	* size and duration. The Stage's playhead is not persisted, so a moment is located with scene-local frames.
	*/
	stageState() {
		const plan = this.plan();
		const scene = this.s.stage.scene;
		const sc = scene ? this.s.scenes[scene] : void 0;
		return {
			read_only: true,
			scene: scene ?? null,
			version: sc?.version ?? 0,
			url: this.stageUrl(),
			page: this.s.sceneUrl,
			fps: this.fps(plan),
			size: this.stageSize(),
			dur: this.s.stage.dur,
			scenes: plan.scenes.map((x) => ({
				id: x.id,
				version: this.s.scenes[x.id]?.version ?? 0,
				...x.id === scene ? { on_stage: true } : {}
			})),
			note: "Read-only: the Stage's selected scene, size and duration as Studio keeps them. The playhead is not kept; look at scene-local frames with studio_frames scene=<id> at_s or frame."
		};
	}
	/** Pictures of a scene at exact times: from the clip itself, or from the live scene page. */
	async shots(id, times, o) {
		const made = id ? this.plan().scenes.find((x) => x.id === id) : void 0;
		if (this.isClip(id) || this.renderOf(id) || made && composes(made)) {
			const tools = this.deps.tools();
			const f = this.mediaFile(id);
			if (!tools || !f) throw new Error(tools ? this.isClip(id) ? "the clip file is missing" : "its command has made no file yet" : "Studio needs FFmpeg for that");
			return clipFrames(tools, f, times, {
				...o,
				size: this.s.stage
			});
		}
		return this.deps.renderer.frames(id ? this.sceneUrl(id) : this.s.sceneUrl, times, {
			...o,
			size: this.s.stage
		});
	}
	/** The plan as an agent reads it: each clip from the shelf named by its slot and version, others by their file. */
	planView() {
		const plan = this.plan();
		const s4 = (t) => t ? Math.round(seconds(t) * 1e4) / 1e4 : void 0;
		const shelfOf = (f) => {
			if (!f) return null;
			const abs = resolve(isAbsolute(f) ? f : join(this.folder, f));
			return this.s.shelf.find((e) => resolve(e.file) === abs) ?? null;
		};
		const named = (f) => {
			const e = shelfOf(f);
			return e ? {
				asset: e.slot,
				version: e.version,
				approved: e.approved,
				title: e.title
			} : { file: f };
		};
		return {
			page: plan.page ?? null,
			rate: this.fps(plan),
			musicIn: plan.musicIn ?? 0,
			scenes: plan.scenes.map((x) => ({
				id: x.id,
				...x.file ? named(x.file) : {},
				...x.render ? {
					render: x.render,
					render_state: this.renderState(x, x.render)
				} : {},
				in: x.in,
				out: x.out,
				xfadeIn: x.xfadeIn,
				in_s: s4(x.in),
				out_s: s4(x.out),
				xfade_s: s4(x.xfadeIn),
				...x.ops ? { ops: x.ops.map((op) => op.op === "layer" ? (({ file, ...l }) => ({
					...l,
					...named(file)
				}))(op) : op) } : {},
				...composes(x) ? { made_by_studio: true } : {}
			})),
			music: plan.music ? named(plan.music) : null,
			version: this.planVersion(),
			...plan.musicGain ? { musicGain: plan.musicGain } : {},
			...plan.musicFadeIn ? { musicFadeIn: plan.musicFadeIn } : {},
			...plan.musicFadeOut ? { musicFadeOut: plan.musicFadeOut } : {},
			...plan.audio ? { audio: plan.audio.map(({ file, ...c }) => ({
				...c,
				...named(file)
			})) } : {}
		};
	}
	stampOf(abs) {
		try {
			const st = statSync(abs);
			return `${st.size}:${st.mtimeMs}`;
		} catch {
			return "";
		}
	}
	/** Reads the length of every source not known yet (one FFprobe at a time), then shows them. */
	probeSources() {
		if (this.probing) return this.probeAgain = true, this.probing;
		this.probing = (async () => {
			this.probeAgain = false;
			const tools = this.deps.tools();
			if (!tools) return;
			let found = false;
			for (let again = true; again;) {
				this.probeAgain = false;
				for (const src of this.sources()) {
					const abs = absOf(this.folder, src.file);
					const stamp = this.stampOf(abs);
					if (!stamp || this.lengths.get(abs)?.stamp === stamp) continue;
					try {
						const len = await probeSeconds(tools, abs);
						this.lengths.set(abs, {
							stamp,
							s: len,
							rate: VIDEO_FILE.test(abs) ? await probeRate(tools, abs).catch(() => null) : null
						});
						found = true;
					} catch {
						this.lengths.set(abs, {
							stamp,
							s: 0
						});
					}
				}
				again = this.probeAgain;
			}
			if (found) this.push();
		})().finally(() => {
			this.probing = null;
			if (this.probeAgain && !this.closed) this.probeSources();
		});
		return this.probing;
	}
	/**
	* Reads the rate of every render that records none (made before renders recorded theirs, at whatever rate the plan
	* had then) from its file, once, so a Cut never takes it at a rate it wasn't made at; then makes the Cuts again.
	*/
	probeRenders() {
		if (this.probingRenders) return this.probingRenders;
		this.probingRenders = (async () => {
			const tools = this.deps.tools();
			if (!tools) return;
			let found = false;
			for (const sc of Object.values(this.s.scenes)) for (const r of sc.renders) {
				if (r.fps !== void 0 || this.rateUnknown.has(r.file)) continue;
				const rate = await probeRate(tools, r.file).catch(() => null);
				const near = rate ? STUDIO_RATES.find((x) => Math.abs(x - rate) < .01) : void 0;
				if (near === void 0) {
					this.rateUnknown.add(r.file);
					continue;
				}
				const now = this.s.scenes[sc.id]?.renders;
				const i = now?.findIndex((x) => x.file === r.file && x.fps === void 0) ?? -1;
				if (!now || i < 0) continue;
				now[i] = {
					...now[i],
					fps: near
				};
				found = true;
			}
			if (!found || this.closed) return;
			this.save();
			this.rebuild("working").catch((e) => this.log("Working Cut failed: " + e.message));
			this.rebuild("approved").catch((e) => this.log("Approved Cut failed: " + e.message));
		})().finally(() => this.probingRenders = null);
		return this.probingRenders;
	}
	/**
	* Makes the filmstrip of every render that has none, one at a time beside the renders (renders from before
	* filmstrips existed, and each new one): the shot strips draw their stills from it.
	*/
	/** A file's length as read, while the file is still the one read (null while unread or replaced since). */
	secondsOf(abs) {
		const l = this.lengths.get(abs);
		return l && l.s > 0 && l.stamp === this.stampOf(abs) ? l.s : null;
	}
	stripRenders() {
		if (this.stripping) {
			this.stripAgain = true;
			return this.stripping;
		}
		this.stripping = (async () => {
			this.stripAgain = false;
			const tools = this.deps.tools();
			if (!tools) return;
			const tried = /* @__PURE__ */ new Set();
			for (;;) {
				this.stripAgain = false;
				const next = Object.values(this.s.scenes).flatMap((sc) => sc.renders.map((r) => ({
					id: sc.id,
					r
				}))).find(({ r }) => !r.strip && !tried.has(r.file) && !this.stripFailed.has(r.file) && existsSync(r.file));
				if (!next || this.closed) return;
				const { id, r } = next;
				tried.add(r.file);
				const out = stripOf(r.file);
				try {
					const strip = await filmstrip(tools, r.file, out, r.frames, r.fps ?? 30);
					if (this.closed) return;
					let used = false;
					for (const sc of Object.values(this.s.scenes)) sc.renders = sc.renders.map((x) => x.file === r.file ? (used = true, {
						...x,
						strip
					}) : x);
					if (!used) rmSync(out, { force: true });
					else this.push();
				} catch (e) {
					this.stripFailed.add(r.file);
					this.log(`no filmstrip for ${id} v${r.version}: ${e.message.slice(0, 160)}`);
				}
			}
		})().finally(() => {
			this.stripping = null;
			if (this.stripAgain && !this.closed) this.stripRenders();
		});
		return this.stripping;
	}
	/** A video's own frame rate, once FFprobe has read it (probeSources reads every source, the shelf's clips too). */
	rateOf(abs) {
		return this.probed(abs)?.rate ?? null;
	}
	/** What FFprobe read of a file still as it is (its length, a video's rate), or null. */
	probed(abs) {
		const key = this.lengths.has(abs) ? abs : [...this.lengths.keys()].find((k) => samePath(k, abs, this.folds)) ?? abs;
		const l = this.lengths.get(key);
		return l && l.stamp === this.stampOf(key) ? l : null;
	}
	/** The shelf as Studio and the agents see it: each clip with its own frame rate, once known; each slot's role resolved. */
	shelfView() {
		const plan = this.plan();
		const board = this.board();
		return this.s.shelf.map((e) => {
			const fps = VIDEO_FILE.test(e.file) ? this.rateOf(absOf(this.folder, e.file)) : null;
			const role = this.roleOfSlot(e.slot, plan, board);
			return {
				...e,
				...fps ? { fps } : {},
				...role ? { role } : {}
			};
		});
	}
	/** The role of a shelf slot: its explicit role, else how the plan uses it, else a beat ref or its kind. */
	roleOfSlot(slot, plan = this.plan(), board = this.board()) {
		const all = this.s.shelf.filter((e) => e.slot === slot);
		if (!all.length) return void 0;
		const explicit = [...all].sort((a, b) => b.version - a.version).find((e) => e.role)?.role;
		if (explicit) return explicit;
		const used = (f) => {
			if (!f) return false;
			const abs = resolve(isAbsolute(f) ? f : join(this.folder, f));
			return this.s.shelf.find((x) => samePath(resolve(x.file), abs, this.folds))?.slot === slot;
		};
		for (const sc of plan.scenes) {
			if (used(sc.file)) return "source";
			for (const op of sc.ops ?? []) if (used(op.op === "layer" ? op.file : void 0)) return "overlay";
		}
		if (used(plan.music)) return "audio";
		for (const a of plan.audio ?? []) if (used(a.file)) return "audio";
		if (board.some((b) => b.refs?.includes(slot))) return "reference";
		const e = [...all].sort((a, b) => b.version - a.version)[0];
		if (NEED_FILE.audio.includes(e.kind)) return "audio";
		if (NEED_FILE.image.includes(e.kind)) return "reference";
	}
	/** An explicit editorial role, checked. */
	cleanRole(raw) {
		if (typeof raw !== "string" || !EDITORIAL_ROLES.includes(raw)) throw new Error(`role is one of ${EDITORIAL_ROLES.join(", ")} (reference, source, overlay, audio, review or master)`);
		return raw;
	}
	cleanSourceCut(raw) {
		if (typeof raw !== "string" || !raw.trim() || raw.length > 64) throw new Error("source_cut is the Working Cut key a master was exported from, at most 64 characters");
		return raw.trim();
	}
	/** Gives a slot its editorial role (and a master version the Cut key it was exported from). */
	classify(slot, role, o = {}) {
		const all = this.s.shelf.filter((e) => e.slot === slot);
		if (!all.length) throw new Error(`nothing on the shelf called “${slot}”`);
		const r = this.cleanRole(role);
		const cut = o.sourceCut !== void 0 && o.sourceCut !== null && o.sourceCut !== "" ? this.cleanSourceCut(o.sourceCut) : void 0;
		if (cut !== void 0 && r !== "master") throw new Error("source_cut belongs to a master: classify it as master");
		const v = typeof o.version === "number" && Number.isFinite(o.version) ? o.version : void 0;
		if (v !== void 0 && !all.some((e) => e.version === v)) throw new Error(`“${slot}” has no version ${v}`);
		for (const e of all) {
			e.role = r;
			if (r !== "master") delete e.sourceCut;
		}
		if (cut !== void 0) {
			const target = v !== void 0 ? all.find((e) => e.version === v) : all.find((e) => e.approved) ?? [...all].sort((a, b) => b.version - a.version)[0];
			target.sourceCut = cut;
		}
		this.push();
		return {
			slot,
			role: r,
			...cut !== void 0 ? { sourceCut: cut } : {},
			versions: all.map((e) => e.version).sort((a, b) => a - b)
		};
	}
	sources() {
		return listSources({
			folder: this.folder,
			plan: this.plan(),
			shelf: this.s.shelf,
			folderFiles: this.media,
			seconds: (abs) => this.secondsOf(abs),
			lengthUnknown: (abs) => {
				if (!this.deps.tools()) return true;
				const l = this.lengths.get(abs);
				return !!l && l.s === 0 && l.stamp === this.stampOf(abs);
			},
			cutFrames: this.s.cuts.working?.frames ?? 0,
			cutFps: this.s.cuts.working?.frames ? this.s.cuts.working.fps ?? 30 : void 0,
			hasTranscript: (abs) => hasTranscript(this.data, this.folder, abs),
			rate: (abs) => this.rateOf(abs),
			copies: new Map(Object.entries(readCopies(this.data, this.folds)).map(([c, of]) => [absOf(this.folder, c), absOf(this.folder, of)])),
			foldCase: this.folds
		});
	}
	/**
	* Marks files as copies of another (an upscale, a second export of the same clip): the sources list shows the
	* one kept, with its copies under it. `of` null unmarks a file.
	*/
	markCopies(marks, o) {
		if (!Array.isArray(marks) || !marks.length || marks.length > 500) throw new Error("copies is a list of { file, of } (at most 500): file is a copy of of; of null unmarks it");
		if (!existsSync(this.data)) throw new Error(FOLDER_GONE);
		const fold = this.folds;
		const copies = readCopies(this.data, fold);
		/** The key a path is kept under, however its case is spelled. */
		const keyOf = (p) => Object.keys(copies).find((k) => samePath(k, p, fold));
		const name = (v, what) => {
			if (typeof v !== "string" || !v.trim()) throw new Error(`${what} names a source as sources lists it`);
			return planPath(this.folder, this.sourceFile(v, o.files));
		};
		for (const [n, raw] of marks.entries()) {
			const m = raw && typeof raw === "object" ? raw : {};
			const file = name(m.file, `copy ${n + 1}: file`);
			if (m.of === null) {
				const k = keyOf(file);
				if (k !== void 0) delete copies[k];
				continue;
			}
			let of = name(m.of, `copy ${n + 1}: of`);
			for (let i = 0; i < 20; i++) {
				const k = keyOf(of);
				if (k === void 0) break;
				of = copies[k];
			}
			if (samePath(of, file, fold)) throw new Error(`copy ${n + 1}: ${file} can't be a copy of itself`);
			const old = keyOf(file);
			if (old !== void 0) delete copies[old];
			copies[file] = of;
			for (const [k, v] of Object.entries(copies)) if (samePath(v, file, fold)) copies[k] = of;
		}
		writeCopies(this.data, copies);
		this.log(`${o.by} marked ${marks.length} source${marks.length === 1 ? "" : "s"} as copies`);
		this.push();
	}
	/**
	* The source an agent or the window names: a shelf slot or title, a path as the sources list writes it, or
	* (with `files`, an agent on this computer) any video or audio file it can name.
	*/
	sourceFile(name, files) {
		const want = name.trim();
		const shelf = this.pickAsset(want);
		if (shelf && (VIDEO_FILE.test(shelf.file) || AUDIO_FILE$1.test(shelf.file))) return resolve(shelf.file);
		const listed = this.sources().find((x) => x.file === want || x.name === want);
		if (listed) return absOf(this.folder, listed.file);
		if (files) {
			const abs = absOf(this.folder, want);
			if (existsSync(abs) && (VIDEO_FILE.test(abs) || AUDIO_FILE$1.test(abs))) return abs;
		}
		throw new Error(`no source called "${want}"; sources lists them`);
	}
	beatCache = /* @__PURE__ */ new Map();
	/**
	* A song's beats from `from` seconds on, at most BEAT_SPAN_S of it, found once per file version and kept in the
	* beats folder of `.conduit-studio`; times are seconds into the file. The span keeps a long clip from holding the
	* main process.
	*/
	async beatsIn(file, from = 0) {
		const st = statSync(file);
		const key = createHash("sha1").update(`${resolve(file)}|${st.size}|${st.mtimeMs}|${from}|600`).digest("hex").slice(0, 16);
		let found = this.beatCache.get(key);
		if (!found) {
			found = (async () => {
				const kept = join(this.data, "beats", key + ".json");
				try {
					return JSON.parse(readFileSync(kept, "utf8"));
				} catch {}
				const tools = this.deps.tools();
				if (!tools) throw new Error("finding beats needs FFmpeg");
				const found = findBeats(await decodeMono(tools, file, BEAT_SR, {
					from,
					seconds: 600
				}));
				const at = (ts) => ts.map((t) => +(t + from).toFixed(4));
				const b = {
					...found,
					beats: at(found.beats),
					hits: at(found.hits)
				};
				mkdirSync(join(this.data, "beats"), { recursive: true });
				writeFileSync(kept, JSON.stringify(b));
				return b;
			})();
			found.catch(() => this.beatCache.delete(key));
			this.beatCache.set(key, found);
		}
		return found;
	}
	/**
	* Beats and hits of the Cut's music (or of a source an agent names, in its own seconds), and for the Cut each
	* cut between scenes with the beat nearest it, so a cut can be put on the beat by moving a scene's out.
	*/
	async rhythmView(a, o) {
		const num = (x) => typeof x === "number" && Number.isFinite(x) ? x : void 0;
		const plan = this.plan();
		const named = typeof a.source === "string" && a.source.trim() ? a.source.trim() : null;
		const file = named ? this.sourceFile(named, o.files) : this.musicFile(plan);
		if (!file) throw new Error("the Cut has no music; name a source to find the beats of a song or clip");
		const round = (x) => +x.toFixed(3);
		const pulseOf = (b) => b.steadiness < .2 ? "no steady pulse: cut on its hits rather than its beats" : void 0;
		if (named) {
			const from = Math.max(0, num(a.from_s) ?? 0);
			const asked = num(a.to_s) ?? Infinity;
			const to = Math.min(asked, from + 600);
			const b = await this.beatsIn(file, from);
			const inside = (t) => t >= from && t <= to;
			const notes = b.bpm === 0 && b.beats.length === 0 && b.hits.length === 0 ? [`nothing to read from ${from} s: the file may end before that`] : [pulseOf(b), asked > to ? `only 10 minutes at a time: ask again with from_s ${to}` : void 0].filter(Boolean);
			return {
				source: named,
				bpm: b.bpm,
				...b.alsoBpm ? { also_bpm: b.alsoBpm } : {},
				steadiness: b.steadiness,
				...notes.length ? { note: notes.join("; ") } : {},
				beats_s: b.beats.filter(inside),
				hits_s: b.hits.filter(inside)
			};
		}
		const b = await this.beatsIn(file);
		const fps = this.fps();
		const cut = this.s.cuts.working;
		const len = cut?.frames ? cut.frames / (cut.fps ?? fps) : Infinity;
		const offset = plan.musicIn ?? 0;
		const from = Math.max(0, num(a.from_s) ?? 0);
		const to = Math.min(len, num(a.to_s) ?? len);
		const inCut = (song) => song.map((t) => round(t - offset)).filter((t) => t >= from && t <= to);
		const read = 600 - offset;
		const pulse = [pulseOf(b), to > read ? `beats are found in the song's first 10 minutes, so none after ${round(read)} s of the Cut` : void 0].filter(Boolean).join("; ") || void 0;
		const beats = inCut(b.beats);
		const cuts = cut?.items && cut.starts ? cut.items.slice(1).flatMap((it, k) => {
			const at = cut.starts[k + 1] / (cut.fps ?? fps);
			if (at < from || at > to) return [];
			const beat = nearest(beats, at);
			const off = beat === void 0 ? void 0 : round(beat - at);
			return [{
				before: cut.items[k].id,
				after: it.id,
				at_s: round(at),
				...beat !== void 0 ? {
					beat_s: beat,
					off_s: off,
					off_frames: Math.round(off * fps)
				} : {}
			}];
		}) : [];
		return {
			music: plan.music,
			musicIn: offset,
			bpm: b.bpm,
			...b.alsoBpm ? { also_bpm: b.alsoBpm } : {},
			steadiness: b.steadiness,
			...pulse ? { note: pulse } : {},
			rate: fps,
			beats_s: beats,
			hits_s: inCut(b.hits),
			cuts
		};
	}
	/**
	* The music's beats and hits as frames of one Cut (the Working Cut, the Approved Cut or a pass), counted at the
	* rate it was assembled at and from the song and cut-in point it was assembled with, for the window's music lane;
	* none while it has no music or there is no FFmpeg.
	*/
	async rhythmFrames(cutId) {
		const plan = this.plan();
		const c = this.cutById(cutId ?? "working");
		const music = c?.music ?? plan.music ?? null;
		const musicIn = c?.musicIn ?? plan.musicIn ?? 0;
		const file = music ? this.musicFile({
			...plan,
			music
		}) : null;
		if (!file) return {
			music,
			beats: [],
			hits: []
		};
		try {
			const b = await this.beatsIn(file);
			const fps = c?.fps ?? (c?.key ? 30 : this.fps());
			const at = (song) => song.map((t) => Math.round((t - musicIn) * fps)).filter((f) => f >= 0);
			return {
				music,
				beats: at(b.beats),
				hits: at(b.hits)
			};
		} catch {
			return {
				music,
				beats: [],
				hits: []
			};
		}
	}
	board() {
		try {
			const { beats, problem } = cleanBeats(JSON.parse(readFileSync(join(this.data, "board.json"), "utf8")).beats, null);
			if (problem && problem !== this.boardProblem) this.log(`board.json: part of it was left out (${problem})`);
			this.boardProblem = problem ?? null;
			return beats;
		} catch {
			return [];
		}
	}
	/** The Board as an agent reads it: each beat with how far its scene got. */
	/** The film in a sentence or two, as an agent put it on the Board: what happens, its look, its length. */
	idea() {
		try {
			const j = JSON.parse(readFileSync(join(this.data, "board.json"), "utf8"));
			return typeof j.idea === "string" ? j.idea.trim().slice(0, 600) : "";
		} catch {
			return "";
		}
	}
	boardView() {
		const plan = this.plan();
		const idea = this.idea();
		return {
			...idea ? { idea } : {},
			beats: this.board().map((b) => {
				const sc = b.scene ? this.s.scenes[b.scene] : void 0;
				const inPlan = !!b.scene && plan.scenes.some((x) => x.id === b.scene);
				const made = sc ? {
					version: sc.version,
					rendered: sc.renders.some((r) => r.hash === sc.hash),
					approved: !!sc.approved && sc.approved === sc.hash
				} : null;
				return {
					...b,
					...b.scene ? {
						in_cut: inPlan,
						scene_state: made ?? "not made yet"
					} : {}
				};
			})
		};
	}
	/**
	* An agent lays out the Board (the whole list, in order), or says the idea, or both; what it leaves out stays.
	* Refs name shelf slots; a beat's scene names a plan scene.
	*/
	setBoardFrom(beats, by, idea) {
		if (idea !== void 0 && idea !== null && typeof idea !== "string") throw new Error("idea is the film in a sentence or two, as text");
		const said = typeof idea === "string" ? idea.trim() : idea === null ? "" : this.idea();
		if (said.length > 600) throw new Error(`idea is at most 600 characters`);
		const { beats: next, problem } = beats === void 0 ? {
			beats: this.board(),
			problem: null
		} : cleanBeats(beats, by);
		if (problem) throw new Error(problem);
		const slots = new Set(this.s.shelf.map((x) => x.slot));
		const unknown = [...new Set(next.flatMap((b) => b.refs ?? []).filter((r) => !slots.has(r)))];
		if (unknown.length) throw new Error(`no shelf slot named ${unknown.map((x) => `“${x}”`).join(", ")}: publish it first, or leave it out of refs`);
		if (!existsSync(this.data)) throw new Error(FOLDER_GONE);
		mkdirSync(this.data, { recursive: true });
		writeFileSync(join(this.data, "board.json"), JSON.stringify({
			...said ? { idea: said } : {},
			beats: next
		}, null, 1));
		this.log(beats === void 0 ? `${by} said the idea on the Board` : `${by} laid out the Board (${next.length} beat${next.length === 1 ? "" : "s"})`);
		this.push();
		return this.boardView();
	}
	/**
	* Where the film stands, in plain lines, from what Studio holds: the top of Start here, and what every agent is
	* handed when it joins. Nothing in it depends on the clock, so it only changes when the production does.
	*/
	facts() {
		const out = [];
		const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
		const mmss = (sec) => ((all) => `${Math.floor(all / 60)}:${String(all % 60).padStart(2, "0")}`)(Math.round(sec));
		const plan = this.plan();
		const c = this.s.cuts.working;
		const items = c?.items ?? [];
		const fps = c?.fps ?? 30;
		if (items.length) {
			const approved = items.filter((x) => this.s.scenes[x.id]?.approved === x.hash).length;
			const len = c?.frames ? `, ${mmss(c.frames / fps)} long at ${fps} fps` : "";
			out.push(`The Working Cut${c?.version ? ` is version ${c.version}: it` : ""} has ${plural(items.length, "shot")}${len}; ${approved} approved by ${this.person}, ${items.length - approved} not yet.`);
		} else if (plan.scenes.length) out.push(`The plan lists ${plural(plan.scenes.length, "scene")}; none is in the Working Cut yet.`);
		else if (!this.s.shelf.some((e) => e.approved && !e.declined)) out.push("Nothing is made yet: the plan has no scenes.");
		const ap = this.s.cuts.approved;
		if (ap?.items.length) out.push(`${cap(this.person)} approved a Cut of ${plural(ap.items.length, "shot")} on ${new Date(ap.at).toISOString().slice(0, 10)}.`);
		const musicItem = (() => {
			if (!plan.music) return void 0;
			const abs = resolve(isAbsolute(plan.music) ? plan.music : join(this.folder, plan.music));
			return this.s.shelf.find((e) => samePath(resolve(e.file), abs, this.folds));
		})();
		out.push(plan.music ? `Music: ${musicItem ? `“${musicItem.slot}” v${musicItem.version}` : basename(plan.music)}.` : "No music yet.");
		const beats = this.board();
		if (beats.length) {
			const planned = beats.filter((b) => !b.scene || !plan.scenes.some((x) => x.id === b.scene)).length;
			out.push(`The shot list has ${plural(beats.length, "shot")}${planned ? `, ${planned} not made yet` : ""}.`);
		}
		const name = (id) => id && this.s.agents[id]?.name || "nobody yet";
		const open = this.s.notes.filter((n) => n.status !== "done" && !n.by && !n.suggest);
		if (open.length) {
			const by = /* @__PURE__ */ new Map();
			for (const n of open) by.set(name(n.to), (by.get(name(n.to)) ?? 0) + 1);
			out.push(`Open notes from ${this.person}: ${[...by].map(([who, n]) => `${n} for ${who}`).join(", ")}.`);
		}
		const suggested = this.s.notes.filter((n) => n.suggest && (n.suggest.state === "open" || n.suggest.state === "trying")).length;
		if (suggested) out.push(`${plural(suggested, "suggestion")} waiting for ${this.person} to try, keep or dismiss.`);
		const needs = this.needs().filter((n) => !n.filled && !n.dropped);
		if (needs.length) out.push(`Waiting for ${this.person} to make: ${needs.slice(0, 8).map((n) => n.slot).join(", ")}${needs.length > 8 ? ` and ${needs.length - 8} more` : ""}.`);
		const slots = /* @__PURE__ */ new Map();
		for (const e of this.s.shelf) slots.set(e.slot, [...slots.get(e.slot) ?? [], e]);
		const pendingSlots = [...slots.values()].filter((all) => {
			const e = slotVersion(all);
			return e && !e.approved && !e.declined;
		});
		const reviewPending = pendingSlots.filter((all) => !isTechnicalRole(this.roleOfSlot(all[0].slot, plan, beats)));
		const technicalPending = pendingSlots.length - reviewPending.length;
		if (reviewPending.length) out.push(`${plural(reviewPending.length, "shelf asset")} waiting for ${this.person}’s review.`);
		if (technicalPending) out.push(`${plural(technicalPending, "technical input")} not approved yet (sources, overlays and sounds); they can be planned without a review.`);
		out.push(...this.outOfStep(beats));
		const agents = Object.values(this.s.agents).map((a) => a.name);
		if (agents.length) out.push(`Agents on this film: ${[...new Set(agents)].join(", ")}.`);
		const others = this.pages.names().filter((n) => n.toLowerCase() !== START_HERE.toLowerCase());
		if (others.length) out.push(`Other pages in the Plan: ${others.join(", ")}.`);
		return out;
	}
	/**
	* Where the Cut lags behind what was approved (Eric, 2026-12-16: nothing told the agent to keep the Stage and the Cut
	* up to date): a shot or sound that plays an older version of a slot than one approved, and approved footage, sound
	* or a still given for a shot that nothing in the plan plays; or no Cut at all while something is approved. Each a
	* plain line; none when the Cut is in step. A still nobody asked for on a shot, or one a beat leans on, is a
	* reference, not a shot, so it's never counted as unplayed (but it does count as approved work with no Cut).
	*/
	outOfStep(beats = this.board()) {
		const plan = this.plan();
		const shelfOf = (f) => {
			if (!f) return void 0;
			const abs = resolve(isAbsolute(f) ? f : join(this.folder, f));
			return this.s.shelf.find((e) => samePath(resolve(e.file), abs, this.folds));
		};
		const uses = [];
		for (const sc of plan.scenes) {
			const e = shelfOf(sc.file);
			if (e) uses.push({
				what: `Shot ${sc.id}`,
				e
			});
			for (const op of sc.ops ?? []) {
				const l = op.op === "layer" ? shelfOf(op.file) : void 0;
				if (l) uses.push({
					what: `The layer on shot ${sc.id}`,
					e: l
				});
			}
		}
		const music = shelfOf(plan.music);
		if (music) uses.push({
			what: "The music",
			e: music
		});
		for (const a of plan.audio ?? []) {
			const e = shelfOf(a.file);
			if (e) uses.push({
				what: `The sound ${a.id ?? basename(a.file)}`,
				e
			});
		}
		const out = [];
		const newest = (slot) => this.s.shelf.filter((e) => e.slot === slot && e.approved && !e.declined).sort((a, b) => b.version - a.version)[0];
		for (const u of uses) {
			const n = newest(u.e.slot);
			if (n && n.version > u.e.version) out.push(`${u.what} plays version ${u.e.version} of “${u.e.slot}”; ${this.person} approved version ${n.version}.`);
		}
		const used = new Set(uses.map((u) => u.e.slot));
		const plural = (n, one) => `${n} ${n === 1 ? one : `${one}s`}`;
		const named = (slots) => `${slots.slice(0, 8).map((x) => `“${x}”`).join(", ")}${slots.length > 8 ? ` and ${slots.length - 8} more` : ""}`;
		const approvedSlots = [...new Set(this.s.shelf.filter((e) => e.approved && !e.declined).map((e) => e.slot))];
		const idle = [];
		const masters = [];
		const unknown = [];
		for (const slot of approvedSlots) {
			if (used.has(slot)) continue;
			const e = newest(slot);
			const role = this.roleOfSlot(slot, plan, beats);
			if (role === "reference" || role === "review") continue;
			if (role === "master") {
				const key = this.s.cuts.working?.key;
				if (e.sourceCut && key && e.sourceCut === key) continue;
				masters.push(e);
				continue;
			}
			if (MATERIAL_ROLES.includes(role ?? "")) idle.push(slot);
			else unknown.push(slot);
		}
		if (!plan.scenes.length) {
			const sources = idle.filter((slot) => this.roleOfSlot(slot, plan, beats) === "source");
			if (sources.length) {
				out.push(`There's no Cut yet: the plan has no shots, though ${this.person} approved source ${named(sources)}${beats.length ? ` and the shot list has ${plural(beats.length, "shot")}` : ""}. Offer ${this.person} “Build editable draft” from chosen beats and source ranges, or “Shelf comparison only”; don't add every approved file to a timeline.`);
				for (const s of sources) idle.splice(idle.indexOf(s), 1);
			}
		}
		if (idle.length) out.push(`Approved and not in the Cut: ${named(idle)}.`);
		for (const e of masters) {
			const key = this.s.cuts.working?.key;
			const where = e.sourceCut ? key && key !== e.sourceCut ? ` (exported from Cut ${e.sourceCut}; the Working Cut is ${key} now)` : ` (exported from Cut ${e.sourceCut})` : "";
			out.push(`Approved master “${e.slot}” v${e.version}${where} is a finished cut, not footage to insert. Compare it with the Working Cut, or reconstruct the Cut from its inputs; don't append the master.`);
		}
		if (unknown.length) out.push(`Approved, not classified: ${named(unknown)}. Ask ${this.person} to classify each slot (reference, source, overlay, audio, review or master) before anything is put in the Cut.`);
		return out;
	}
	/** At the first review with footage and no Cut: the two ways to start, never a timeline made of every approved file. */
	noCutOffer() {
		const plan = this.plan();
		if (plan.scenes.length) return void 0;
		const board = this.board();
		if (!(this.media.some((f) => VIDEO_FILE.test(f)) || this.s.shelf.some((e) => VIDEO_FILE.test(e.file) && [
			"source",
			"overlay",
			void 0
		].includes(this.roleOfSlot(e.slot, plan, board))))) return void 0;
		return {
			choices: ["Build editable draft", "Shelf comparison only"],
			note: `There's footage and no Cut yet. Ask ${this.person} to choose “Build editable draft” from chosen beats and their source ranges, or “Shelf comparison only”. Never derive a timeline by adding every approved file; once they authorize a draft, work by scene edits and Stage review, and offer suggest for changes that are their call.`
		};
	}
	/** Start here's part Studio keeps, brought up to date when it changed (written only when there's a Start here). */
	syncFacts() {
		try {
			this.pages.refreshFacts(this.facts());
		} catch (e) {
			this.log(`Couldn't bring Start here up to date: ${e.message}`);
		}
	}
	/** A page changed in the Plan folder: kept as a version, and the window shows it. */
	pagesChanged() {
		try {
			const kept = this.pages.notice();
			for (const name of kept) this.log(`${name} was changed in the Plan folder`);
		} catch {}
		this.push();
	}
	/** The Plan as an agent reads it: one page whole (an earlier version by its number, 1 the newest), or the list of pages. */
	pageFor(name, version) {
		const who = (by) => by === "you" ? this.person : by;
		if (!name) {
			const start = this.pages.find(START_HERE);
			return {
				pages: this.pages.names().map((n) => ({
					name: n,
					edited: new Date(this.pages.edited(n)).toISOString(),
					by: who(this.pages.versions(n)[0]?.by),
					chars: (this.pages.read(n) ?? "").length
				})),
				where_it_stands: this.facts(),
				...start ? {} : { no_start_here: `There's no ${START_HERE} page yet. Write one when you know the film: what it is, where it stands, what's next, and the rules a newcomer must keep.` },
				folder: this.pages.folder
			};
		}
		const found = this.pages.find(name);
		if (!found) throw new Error(`no page called “${name}”; the Plan has ${this.pages.names().map((n) => `“${n}”`).join(", ") || "no pages yet"}. Writing text makes it.`);
		const versions = this.pages.versions(found);
		if (version !== void 0) {
			const v = versions[version - 1];
			if (!v) throw new Error(`${found} has ${versions.length} version${versions.length === 1 ? "" : "s"}; 1 is the newest`);
			return {
				page: found,
				version,
				of: versions.length,
				at: new Date(v.at).toISOString(),
				by: who(v.by),
				text: v.text
			};
		}
		return {
			page: found,
			text: this.pages.read(found) ?? "",
			...found.toLowerCase() === "Start here".toLowerCase() ? { where_it_stands: this.facts() } : {},
			edited: new Date(this.pages.edited(found)).toISOString(),
			versions: versions.slice(0, 10).map((v, i) => ({
				version: i + 1,
				at: new Date(v.at).toISOString(),
				by: who(v.by)
			}))
		};
	}
	/**
	* What studio_join hands every agent: Start here whole (the film, where it stands, what's next, its rules), where it
	* stands as Studio knows it, and the other pages to read when it needs them.
	*/
	handover(remote = false) {
		const tool = remote ? "page" : "studio_page";
		const facts = this.facts();
		const start = this.pages.find(START_HERE);
		const plan_pages = this.pages.names().filter((n) => n !== start);
		if (!start) return {
			where_it_stands: facts,
			plan_pages,
			no_start_here: `This film has no ${START_HERE} page yet. Once you know the film, write one with ${tool} (what it is, where it stands, what's next, the rules a newcomer must keep), so the next agent knows it too.`
		};
		const text = this.pages.read(start) ?? "";
		return {
			start_here: text.length > HANDOVER_CHARS ? `${text.slice(0, HANDOVER_CHARS)}\n\n[…the rest of ${START_HERE}: read it with ${tool}]` : text,
			where_it_stands: facts,
			plan_pages
		};
	}
	/** Someone writes a page: an agent (by its name) or the person ('you', with the text they started from). */
	writePage(by, name, text, o = {}) {
		const facts = this.facts();
		const r = o.append ? this.pages.append(name, text, by, { facts }) : this.pages.write(name, text, by, {
			facts,
			base: o.base
		});
		const writer = o.agent ? this.s.agents[o.agent] : void 0;
		if (writer) {
			writer.planSaid = 0;
			writer.planWrote = true;
			this.planDeliveredAt(writer.id, this.planTurn(writer.id));
		}
		this.log(`${by === "you" ? cap(this.person) : by} ${r.created ? "started" : o.append ? "added to" : "changed"} ${r.name}`);
		this.push();
		return {
			page: r.name,
			created: r.created
		};
	}
	/** The person brings an earlier version of a page back (as a new version, so going back is never lost). */
	restorePage(name, at) {
		const found = this.pages.find(name);
		const v = found ? this.pages.versions(found).find((x) => x.at === at) : void 0;
		if (!found || !v) throw new Error("That version is no longer kept.");
		return { page: this.writePage("you", found, v.text).page };
	}
	/** An earlier version's text, for the window to show. */
	pageVersion(name, at) {
		const found = this.pages.find(name);
		return (found && this.pages.versions(found).find((x) => x.at === at)?.text) ?? null;
	}
	/** A source's transcript, or with `segments` a new one. */
	transcript(name, segments, o) {
		const abs = this.sourceFile(name, o.files);
		const source = planPath(this.folder, abs);
		if (segments !== void 0) {
			const kept = writeTranscript(this.data, this.folder, abs, segments, o.by, this.now());
			this.log(`${o.by} wrote the transcript of ${basename(abs)}`);
			this.push();
			return {
				source,
				segments: kept,
				by: o.by
			};
		}
		const t = readTranscript(this.data, this.folder, abs);
		if (!t) throw new Error(hasTranscript(this.data, this.folder, abs) ? `the transcript of ${basename(abs)} isn’t readable; write it again` : `${basename(abs)} has no transcript yet`);
		return {
			source,
			segments: t.segments,
			by: t.by
		};
	}
	/** The window may play a source the production lists, and nothing else of the person's disk. */
	sourceForWindow(file) {
		const src = this.sources().find((x) => x.file === file);
		return src ? absOf(this.folder, src.file) : null;
	}
	/**
	* An agent's new plan: scenes (shelf clips by slot and version, code scenes by id, and with `files` a clip in
	* this folder) and music. A shelf name is turned into the file of the exact version it picks, so a newer
	* version never replaces it behind the person's back.
	*/
	setPlanFrom(a, o) {
		const info = {};
		const before = this.plan();
		const beforeBeats = this.board();
		const plan = this.planFrom(a, o, info);
		if (!existsSync(this.data)) throw new Error(FOLDER_GONE);
		const links = info.links ?? [];
		const planChanged = JSON.stringify(plan) !== JSON.stringify(before);
		if (planChanged) this.setPlan(plan);
		if (links.length) {
			const linked = links.filter((l) => beforeBeats.find((b) => b.id === l.beat)?.scene !== l.scene);
			if (linked.length) {
				const idea = this.idea();
				writeFileSync(join(this.data, "board.json"), JSON.stringify({
					...idea ? { idea } : {},
					beats: this.linkedBeats(beforeBeats, links)
				}, null, 1));
				this.log(`linked ${linked.length} beat${linked.length === 1 ? "" : "s"} to scene${linked.length === 1 ? "" : "s"}: ${linked.map((l) => `${l.beat}→${l.scene}`).join(", ")}`);
			}
		}
		if (!planChanged) this.push();
		this.log(`${o.by} changed the Cut's plan`);
		return links.length ? { linked: links } : {};
	}
	linkedBeats(beats, links) {
		const last = /* @__PURE__ */ new Map();
		for (const l of links) last.set(l.beat, l.scene);
		return beats.map((b) => last.has(b.id) ? {
			...b,
			scene: last.get(b.id)
		} : b);
	}
	/** What a plan change would do, scene by scene and beat by beat, without writing anything (dry_run). */
	dryRunPlan(a, o) {
		const info = {};
		const before = this.plan();
		const beforeBeats = this.board();
		const after = this.planFrom(a, o, info);
		const afterBeats = info.links?.length ? this.linkedBeats(beforeBeats, info.links) : beforeBeats;
		return {
			dry_run: true,
			...this.planDiff(before, after, beforeBeats, afterBeats),
			...info.links?.length ? { links: info.links } : {}
		};
	}
	planDiff(before, after, beforeBeats, afterBeats) {
		const was = new Map(before.scenes.map((sc) => [sc.id, sc]));
		const now = new Map(after.scenes.map((sc) => [sc.id, sc]));
		const added = after.scenes.filter((sc) => !was.has(sc.id)).map((sc) => sc.id);
		const removed = before.scenes.filter((sc) => !now.has(sc.id)).map((sc) => sc.id);
		const changed = after.scenes.filter((sc) => was.has(sc.id) && JSON.stringify(was.get(sc.id)) !== JSON.stringify(sc)).map((sc) => sc.id);
		const repeated = (p) => {
			const seen = /* @__PURE__ */ new Set();
			const dup = /* @__PURE__ */ new Set();
			for (const sc of p.scenes) {
				if (seen.has(sc.id)) dup.add(sc.id);
				seen.add(sc.id);
			}
			return dup;
		};
		const duplicate_ids = [.../* @__PURE__ */ new Set([...repeated(before), ...repeated(after)])];
		const beats = afterBeats.flatMap((b) => {
			const from = beforeBeats.find((x) => x.id === b.id)?.scene ?? null;
			const to = b.scene ?? null;
			return from !== to ? [{
				beat: b.id,
				before: from,
				after: to
			}] : [];
		});
		const rest = (p) => JSON.stringify({
			...p,
			scenes: void 0
		});
		return {
			scenes: {
				added,
				removed,
				changed,
				...before.scenes.length === after.scenes.length && before.scenes.some((sc, i) => after.scenes[i]?.id !== sc.id) && !added.length && !removed.length ? { reordered: true } : {},
				...duplicate_ids.length ? { duplicate_ids } : {}
			},
			...beats.length ? { beats } : {},
			...rest(before) !== rest(after) ? { settings_changed: true } : {}
		};
	}
	/** The plan an agent's change makes, checked whole, without writing it (a suggestion is checked so before it waits). */
	planFrom(a, o, info) {
		if (a.base_version !== void 0 && a.base_version !== null && a.base_version !== this.planVersion()) throw new EditError(`the plan changed since version ${String(a.base_version)} (it is ${this.planVersion()} now); read it again and make the change on that`);
		let plan = this.plan();
		const num = (v) => typeof v === "number" && Number.isFinite(v) && v >= 0 ? Math.round(v) : void 0;
		const relOf = (abs) => {
			const rel = relative(this.folder, abs);
			return rel.startsWith("..") || isAbsolute(rel) ? abs : rel.split(sep).join("/");
		};
		const asset = (slot, version, kinds, what) => {
			const e = this.pickAsset(slot, num(version));
			if (!e) throw new Error(`nothing on the shelf called "${slot}"${num(version) ? ` in version ${num(version)}` : ""}; find lists what is there`);
			if (!kinds.test(e.file)) throw new Error(`"${slot}" is ${e.kind}, not ${what}`);
			return relOf(e.file);
		};
		const local = (f, kinds, what) => {
			if (!o.files) throw new Error("name shelf assets by slot; files on your host are not on this computer: publish them first");
			const abs = isAbsolute(f) ? f : join(this.folder, f);
			if (!existsSync(abs) || !kinds.test(abs)) throw new Error(`${f} is not ${what} in this folder`);
			return relOf(abs);
		};
		/** A picture or a sound a layer or a sound under the Cut names: a shelf slot, or (here) a file. */
		const fileOf = (x, what, label) => {
			const kinds = what === "picture" ? SHOT : SOUND;
			const word = what === "picture" ? "a video or a still" : "a sound (or a video with one)";
			if (typeof x.asset === "string" && x.asset) return asset(x.asset, x.version, kinds, word);
			if (typeof x.file === "string" && x.file) return local(x.file, kinds, word);
			throw new EditError(`${label}: name the ${what} with ${o.files ? "file or " : ""}asset (a shelf slot)`);
		};
		if (a.rate !== void 0) {
			const r = cutRate(a.rate);
			if (!r) throw new Error("rate is the Cut’s frames a second: 23.976, 24, 25, 29.97, 30, 48, 50, 59.94 or 60");
			if (r === 30) delete plan.rate;
			else plan.rate = r;
		}
		const fps = this.fps(plan);
		/** One scene from an agent's fields, over `base` (the scene as it is, for an edit). */
		const sceneFrom = (x, label, base) => {
			const id = base?.id ?? (typeof x.id === "string" ? x.id.trim() : "");
			if (!/^[\w-]{1,64}$/.test(id)) throw new Error(`${label}: id is 1 to 64 letters, digits, - or _`);
			const sc = {
				...base,
				id
			};
			if (typeof x.asset === "string" && x.asset || typeof x.file === "string" && x.file) sc.file = typeof x.asset === "string" && x.asset ? asset(x.asset, x.version, SHOT, "a clip or a still") : local(x.file, SHOT, "a clip or a still");
			else if (x.file === null || x.asset === null) delete sc.file;
			if (x.render !== void 0) {
				if (!o.files) throw new Error(`scene ${id}: a render command runs on ${this.person}'s computer; publish the clip instead`);
				if (x.render === null) delete sc.render;
				else sc.render = cleanRender(x.render, this.folder);
			}
			if (sc.file && sc.render) {
				if (x.render !== void 0 && x.render !== null && x.file === void 0 && x.asset === void 0) delete sc.file;
				else if (x.render === void 0) delete sc.render;
				else throw new Error(`scene ${id}: a scene is a clip (file or asset) or rendered by a command (render), not both`);
			}
			if (!sc.file && !o.files) throw new Error(`scene ${id}: name its clip with asset (a shelf slot)`);
			for (const [k, ks] of [
				["in", "in_s"],
				["out", "out_s"],
				["xfadeIn", "xfade_s"]
			]) {
				if (x[k] !== void 0 && x[ks] !== void 0) throw new Error(`scene ${id}: give ${k} or ${ks}, not both`);
				const v = x[ks] !== void 0 ? x[ks] : x[k];
				if (v === void 0) continue;
				if (v === null) {
					delete sc[k];
					continue;
				}
				const t = x[ks] !== void 0 ? typeof v === "number" && Number.isFinite(v) && v >= 0 ? {
					value: Math.round(v * 1e6) / 1e6,
					rate: 1
				} : void 0 : timeOf(v, fps);
				if (!t) throw new Error(`scene ${id}: ${x[ks] !== void 0 ? `${ks} is seconds, 0 or more` : `${k} is frames at the Cut’s ${fps} fps, or { value, rate } (a clip’s own frames, e.g. { "value": 37, "rate": 24 })`}`);
				if (k === "xfadeIn" && t.value === 0) delete sc.xfadeIn;
				else sc[k] = t;
			}
			if (sc.in && sc.out && seconds(sc.out) <= seconds(sc.in)) throw new Error(`scene ${id}: out must come after in`);
			const made = sceneOps(sc, x, {
				strict: true,
				fileOf
			});
			if (made.file && STILL.test(made.file) && !made.out) throw new Error(`scene ${id}: a still shows for as long as its out says (out_s: seconds)`);
			return made;
		};
		const fields = (raw) => raw && typeof raw === "object" && !Array.isArray(raw) ? raw : {};
		if (a.scenes !== void 0 && (a.edit !== void 0 || a.remove !== void 0)) throw new Error("send the whole plan in scenes, or change it with edit and remove, not both");
		for (const k of ["scenes", "edit"]) if (typeof a[k] === "string") throw new EditError(`${k} came as text; send it as a list of scene objects like [{ "id": "c2", "out_s": 4.8 }], not a string of JSON`);
		if (a.scenes !== void 0) {
			if (!Array.isArray(a.scenes) || a.scenes.length > 400) throw new Error(`scenes is a list of at most 400 scenes`);
			const seen = /* @__PURE__ */ new Set();
			plan.scenes = a.scenes.map((raw, i) => {
				if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new EditError(`scene ${i + 1} is ${typeof raw === "string" ? "text" : "not an object"}; each scene is an object like { "id": "c2", "file": "Clips/c2.mp4" }`);
				const sc = sceneFrom(fields(raw), `scene ${i + 1}`);
				if (seen.has(sc.id)) throw new Error(`scene ${sc.id} is in the plan twice`);
				seen.add(sc.id);
				return sc;
			});
		}
		if (a.remove !== void 0) {
			const ids = Array.isArray(a.remove) ? a.remove : [a.remove];
			for (const id of ids) {
				if (typeof id !== "string" || !plan.scenes.some((x) => x.id === id)) throw new Error(`there is no scene ${String(id)} to remove; plan lists them`);
				plan.scenes = plan.scenes.filter((x) => x.id !== id);
			}
		}
		if (a.edit !== void 0) {
			const edits = Array.isArray(a.edit) ? a.edit : [a.edit];
			if (edits.length > 400) throw new Error(`edit is at most 400 scenes`);
			for (const [n, raw] of edits.entries()) {
				if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new EditError(`edit ${n + 1} is ${typeof raw === "string" ? "text" : "not an object"}; each edit is an object like { "id": "c2", "out_s": 4.8 }`);
				const x = fields(raw);
				const id = typeof x.id === "string" ? x.id.trim() : "";
				const at = plan.scenes.findIndex((sc) => sc.id === id);
				const sc = sceneFrom(x, `edit ${n + 1}`, at >= 0 ? plan.scenes[at] : void 0);
				if (at >= 0 && x.after === void 0) {
					plan.scenes[at] = sc;
					continue;
				}
				if (at >= 0) plan.scenes.splice(at, 1);
				if (x.after === void 0) plan.scenes.push(sc);
				else if (x.after === null || x.after === "") plan.scenes.unshift(sc);
				else {
					const i = plan.scenes.findIndex((y) => y.id === x.after);
					if (i < 0) throw new Error(`edit ${n + 1}: there is no scene ${String(x.after)} to put ${id} after`);
					plan.scenes.splice(i + 1, 0, sc);
				}
			}
			if (plan.scenes.length > 400) throw new Error(`the plan holds at most 400 scenes`);
		}
		if (a.music !== void 0) {
			const m = a.music;
			if (m === null || m === "") plan.music = null;
			else if (typeof m !== "string") throw new Error("music is a shelf slot, a file, or null");
			else {
				const byShelf = this.s.shelf.some((e) => e.slot === m || e.title === m);
				plan.music = byShelf || !o.files ? asset(m, void 0, AUDIO_FILE, "audio") : local(m, AUDIO_FILE, "audio");
			}
		}
		if (a.musicIn !== void 0) {
			const n = Number(a.musicIn);
			if (!Number.isFinite(n) || n < 0) throw new Error("musicIn is seconds into the song, 0 or more");
			if (n > 0) plan.musicIn = Math.round(n * 1e3) / 1e3;
			else delete plan.musicIn;
		}
		if (a.set !== void 0) plan = applySet(plan, a.set, { fileOf });
		if (a.page !== void 0 && o.files) {
			if (a.page !== null && typeof a.page !== "string") throw new Error("page is the scene page’s address, or null for none");
			plan.page = pageAddressOf(a.page) ?? null;
		}
		if (a.link !== void 0) {
			if (!Array.isArray(a.link) || a.link.length > 400) throw new Error(`link is a list of at most 400 beats, each { beat, scene, ...like a plan scene }`);
			const board = this.board();
			const links = [];
			for (const [n, raw] of a.link.entries()) {
				if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new EditError(`link ${n + 1} is an object like { "beat": "b3", "scene": "s3", "asset": "Shoreline", "in_s": 2, "out_s": 5 }`);
				const x = fields(raw);
				const beat = typeof x.beat === "string" ? x.beat.trim() : "";
				if (!beat) throw new Error(`link ${n + 1}: beat is a Board beat's id`);
				if (!board.some((b) => b.id === beat)) throw new Error(`link ${n + 1}: there is no beat ${beat} on the Board; read it with studio_board`);
				const sceneId = typeof x.scene === "string" ? x.scene.trim() : "";
				if (!sceneId) throw new Error(`link ${n + 1}: scene is the scene it makes or links to`);
				if (!/^[\w-]{1,64}$/.test(sceneId)) throw new Error(`link ${n + 1}: scene id is 1 to 64 letters, digits, - or _`);
				const { beat: _b, scene: _s, ...rest } = x;
				const at = plan.scenes.findIndex((sc) => sc.id === sceneId);
				const sc = sceneFrom({
					...rest,
					id: sceneId
				}, `link ${n + 1}`, at >= 0 ? plan.scenes[at] : void 0);
				if (at >= 0) plan.scenes[at] = sc;
				else plan.scenes.push(sc);
				links.push({
					beat,
					scene: sceneId
				});
			}
			if (plan.scenes.length > 400) throw new Error(`the plan holds at most 400 scenes`);
			if (info) info.links = links;
		}
		return planSound(plan, a, {
			strict: true,
			fileOf
		});
	}
	sourceAnchor(abs, from, to, scene) {
		const file = planPath(this.folder, abs);
		const src = this.sources().find((x) => x.file === file);
		const r = (n) => Math.round(Math.max(0, n) * 1e3) / 1e3;
		const uses = (src?.uses ?? []).filter((u) => u.from_s < Math.max(to, from + .001) && u.to_s > from);
		const w = this.s.cuts.working;
		const fps = w?.fps ?? 30;
		const plan = this.plan();
		const inCut = uses.flatMap((u) => {
			const i = w?.items.findIndex((it) => it.id === u.scene) ?? -1;
			if (!w?.starts || i < 0 || from < u.from_s || from > u.to_s) return [];
			if (plan.scenes.find((x) => x.id === u.scene)?.ops?.some((o) => TIMING_OPS.includes(o.op))) return [];
			const len = w.items[i].out - w.items[i].in;
			const f = Math.min(Math.max(0, len - 1), Math.round((from - u.from_s) * fps));
			return [{
				scene: u.scene,
				cut_s: r((w.starts[i] + f) / fps)
			}];
		});
		return {
			file,
			name: src?.name ?? basename(abs),
			...src?.asset ? { asset: {
				slot: src.asset.slot,
				version: src.asset.version
			} } : {},
			from_s: r(from),
			to_s: r(to),
			used_by: uses.map((u) => u.scene),
			...inCut.length ? { in_cut: inCut } : {},
			...scene ? { scene } : {}
		};
	}
	/** Puts clips at the end of the Cut's plan, in the order given, one scene each. */
	addClips(files) {
		const plan = this.plan();
		const taken = new Set(plan.scenes.map((x) => x.id));
		const added = [];
		for (const f of files.filter((x) => CLIP.test(x))) {
			const base = basename(f).replace(/\.[^.]+$/, "").replace(/[^\w-]+/g, "-").replace(/^-+|-+$/g, "").toLowerCase() || "clip";
			let id = base;
			for (let i = 2; taken.has(id); i++) id = `${base}-${i}`;
			taken.add(id);
			const rel = relative(this.folder, f);
			plan.scenes.push({
				id,
				file: rel.startsWith("..") || isAbsolute(rel) ? f : rel.split(sep).join("/")
			});
			added.push(id);
		}
		if (added.length) {
			this.setPlan(plan);
			this.log(`added ${added.length} clip${added.length > 1 ? "s" : ""} to the Cut`);
		}
		return added;
	}
	setMusic(file) {
		const plan = this.plan();
		const rel = file ? relative(this.folder, file) : null;
		plan.music = file && rel ? rel.startsWith("..") || isAbsolute(rel) ? file : rel.split(sep).join("/") : null;
		this.setPlan(plan);
		this.log(plan.music ? `music: ${basename(file)}` : "no music");
	}
	configure(o) {
		if (o.title) this.s.title = o.title;
		const page = pageAddressOf(o.sceneUrl);
		if (page) {
			this.s.sceneUrl = page;
			this.s.stage.scene = sceneOf(page) ?? this.s.stage.scene;
		}
		this.rescan();
		this.push();
	}
	/**
	* Resolves once the background work under way has ended (a render, a Cut build, a probe, a strip, a still, the poster, an export), at most `ms`
	* later: after close() nothing new starts, so then the production's folder can go without FFmpeg still writing in it.
	*/
	async settled(ms = 15e3) {
		const end = Date.now() + ms;
		const busy = () => this.job || this.probing || this.probingRenders || this.stripping || this.stills.size || this.posterRun || this.exportBusy() || Object.values(this.building).some((b) => b.run);
		while (busy() && Date.now() < end) await new Promise((r) => setTimeout(r, 20));
	}
	close() {
		this.closed = true;
		for (const run of this.running) run.stop();
		this.watcher?.close();
		if (this.settleTimer) clearTimeout(this.settleTimer);
		if (this.factsTimer) clearTimeout(this.factsTimer);
		if (this.pushTimer) {
			clearTimeout(this.pushTimer);
			this.save();
		}
	}
	sceneUrl(id) {
		try {
			const u = new URL(this.s.sceneUrl);
			if (u.searchParams.has("scene") && !u.searchParams.has("s")) u.searchParams.set("scene", id);
			else u.searchParams.set("s", id);
			return u.toString();
		} catch {
			return this.s.sceneUrl;
		}
	}
	walk(dir, out = []) {
		let entries;
		try {
			entries = readdirSync(dir, { withFileTypes: true });
		} catch {
			return out;
		}
		for (const e of entries) {
			if (e.isDirectory() ? IGNORED_DIR.test(e.name) : IGNORED_FILE.test(e.name)) continue;
			const p = join(dir, e.name);
			if (e.isDirectory()) this.walk(p, out);
			else if (e.isFile()) out.push(p);
		}
		return out;
	}
	/** A file's content hash, read again only when its time or size changed. */
	sum(f) {
		try {
			const st = statSync(f);
			const c = this.fileHash.get(f);
			if (c && c[0] === st.mtimeMs && c[1] === st.size) return c[2];
			const h = createHash("sha1").update(readFileSync(f)).digest("hex");
			this.fileHash.set(f, [
				st.mtimeMs,
				st.size,
				h
			]);
			return h;
		} catch {
			return null;
		}
	}
	/**
	* A clip's content hash, read in chunks off the main thread's way: a generated shot or footage file can be
	* hundreds of MB. Null until it's read; the read finishing scans again, and that gives the clip its version.
	*/
	clipSum(f) {
		let st;
		try {
			st = statSync(f);
		} catch {
			return null;
		}
		const c = this.fileHash.get(f);
		if (c && c[0] === st.mtimeMs && c[1] === st.size) return c[2];
		if (this.hashing.has(f)) return null;
		const gen = `${st.mtimeMs}:${st.size}:${st.ino}`;
		const u = this.unreadable.get(f);
		if (u && u.gen === gen && Date.now() < u.at) return null;
		this.hashing.add(f);
		const h = createHash("sha1");
		createReadStream(f).on("data", (b) => h.update(b)).on("error", (e) => {
			this.hashing.delete(f);
			if (this.closed) return;
			const prev = this.unreadable.get(f);
			const n = prev && prev.gen === gen ? prev.n + 1 : 1;
			if (n === 1) this.log(`can't read ${basename(f)} yet: ${e.message}`);
			const wait = Math.min(6e4, 3e3 * 2 ** (n - 1));
			const next = {
				n,
				at: Date.now() + wait,
				gen
			};
			this.unreadable.set(f, next);
			setTimeout(() => {
				if (this.closed) return;
				next.at = Date.now();
				this.rescan();
			}, wait).unref?.();
		}).on("end", () => {
			this.hashing.delete(f);
			this.unreadable.delete(f);
			if (this.closed) return;
			this.fileHash.set(f, [
				st.mtimeMs,
				st.size,
				h.digest("hex")
			]);
			this.rescan();
		});
		return null;
	}
	/** A clip's version: its content at the production's frame size. */
	clipVersion(sum) {
		return createHash("sha1").update(`${this.s.stage.w}x${this.s.stage.h}${this.rateTag()} clip ${sum}`).digest("hex").slice(0, 12);
	}
	/** The Cut's rate as part of what a render shows; nothing at 30 fps, so renders from before rates were a setting stay. */
	rateTag(plan = this.plan()) {
		const fps = this.fps(plan);
		return fps === 30 ? "" : ` @${fps}`;
	}
	/** The version of the file a clip scene names now, if it has been read; null while it's read or missing. */
	clipNow(id) {
		const f = this.clipFile(id);
		const c = f ? this.fileHash.get(f) : void 0;
		if (!f || !c) return null;
		try {
			const st = statSync(f);
			return c[0] === st.mtimeMs && c[1] === st.size ? this.clipVersion(c[2]) : null;
		} catch {
			return null;
		}
	}
	hashes(plan = this.plan()) {
		const all = [...new Set([...plan.scenes.map((s) => s.id), this.s.stage.scene].filter((x) => !!x))];
		const out = {};
		for (const id of [...this.missingClips.keys()]) if (!all.includes(id) || !this.isClip(id, plan) && !this.renderOf(id, plan)) this.missingClips.delete(id);
		for (const id of all.filter((x) => this.isClip(x, plan))) {
			const f = this.clipFile(id, plan);
			const named = plan.scenes.find((x) => x.id === id)?.file ?? "";
			if (!f) {
				if (this.missingClips.get(id) !== named) {
					this.log(`${id}: no video file at ${named}`);
					this.missingClips.set(id, named);
				}
			} else this.missingClips.delete(id);
			const h = f && this.clipSum(f);
			if (h) out[id] = this.clipVersion(h);
		}
		for (const id of all.filter((x) => this.renderOf(x, plan))) {
			const sc = plan.scenes.find((x) => x.id === id);
			const r = renderHash(sc.render, this.folder, this.varsFor(sc, plan), (f) => this.sum(f));
			if ("missing" in r) {
				if (this.missingClips.get(id) !== r.missing) {
					this.log(`${id}: its command reads ${r.missing}, which isn't there`);
					this.missingClips.set(id, r.missing);
				}
				continue;
			}
			this.missingClips.delete(id);
			out[id] = createHash("sha1").update(`${this.s.stage.w}x${this.s.stage.h}${this.rateTag(plan)} cmd ${r.hash}`).digest("hex").slice(0, 12);
		}
		const ids = all.filter((x) => !this.isClip(x, plan) && !this.renderOf(x, plan));
		if (!ids.length) return this.madeHashes(out, plan);
		const files = this.walk(this.folder).filter((f) => !CLIP.test(f) && !AUDIO.test(extname(f).slice(1).toLowerCase())).sort();
		const sums = {};
		for (const f of files) {
			const h = this.sum(f);
			if (h) sums[f] = h;
		}
		const own = (id) => files.find((f) => (f.includes(`${sep}scenes${sep}`) || f.includes("/scenes/")) && basename(f).replace(/\.[jt]sx?$/, "") === id);
		const owned = new Set(ids.map(own).filter(Boolean));
		for (const id of ids) {
			const h = createHash("sha1").update(`${this.s.stage.w}x${this.s.stage.h}${this.rateTag(plan)}`);
			for (const f of files) if (sums[f] && (!owned.has(f) || f === own(id))) h.update(relative(this.folder, f) + sums[f]);
			out[id] = h.digest("hex").slice(0, 12);
		}
		return this.madeHashes(out, plan);
	}
	/**
	* A scene Studio makes from its picture is a version of its own: the picture's version and what is done to it
	* (its stretch, timing, moves and the layers' contents), so changing one number makes a version, and an
	* approval keeps the version it was given.
	*/
	madeHashes(out, plan) {
		this.bases = {};
		for (const p of plan.scenes) {
			if (!composes(p) || !out[p.id]) continue;
			const layers = [];
			let ready = true;
			for (const l of p.ops ?? []) {
				if (l.op !== "layer") continue;
				const abs = absOf(this.folder, l.file);
				if (!existsSync(abs)) {
					if (!this.missingLayers.has(`${p.id} ${l.file}`)) this.log(`${p.id}: no picture at ${l.file} for its layer`);
					this.missingLayers.add(`${p.id} ${l.file}`);
					ready = false;
					continue;
				}
				this.missingLayers.delete(`${p.id} ${l.file}`);
				const sum = STILL.test(abs) ? this.sum(abs) : this.clipSum(abs);
				if (!sum) ready = false;
				layers.push({
					...l,
					file: sum
				});
			}
			if (!ready) {
				delete out[p.id];
				continue;
			}
			this.bases[p.id] = out[p.id];
			out[p.id] = this.madeHash(out[p.id], p, layers);
		}
		return out;
	}
	madeHash(base, p, layers) {
		const what = JSON.stringify([
			p.in,
			p.out,
			(p.ops ?? []).map((op) => op.op === "layer" ? layers.shift() : op)
		]);
		return createHash("sha1").update(`${base} made ${what}`).digest("hex").slice(0, 12);
	}
	/** The version of a scene's picture: what a render command or a scene page renders (the scene's own, unless Studio makes it). */
	baseOf(id) {
		return this.bases[id] ?? this.s.scenes[id]?.hash;
	}
	rescan() {
		this.importInbox();
		let changed = false;
		this.stripFailed.clear();
		this.media = this.walk(this.folder).filter((f) => VIDEO_FILE.test(f) || AUDIO_FILE$1.test(f));
		this.probeSources();
		this.probeRenders().catch((e) => this.log("can't read a render's rate: " + e.message));
		this.stripRenders();
		const plan = this.plan();
		const music = this.musicStamps(plan);
		if (this.musicSeen !== null && music !== this.musicSeen) {
			this.log("the music changed");
			this.rebuild("working").catch((e) => this.log("Working Cut failed: " + e.message));
		}
		this.musicSeen = music;
		for (const [id, h] of Object.entries(this.hashes(plan))) {
			const sc = this.s.scenes[id] ||= {
				id,
				hash: "",
				version: 0,
				renders: [],
				approved: null,
				error: null,
				versionAt: 0
			};
			if (sc.hash !== h) {
				const unseen = sc.version === 1 && !sc.renders.length;
				sc.hash = h;
				if (!unseen) sc.version++;
				sc.error = null;
				sc.versionAt = this.now();
				changed = true;
				if (sc.version > 1 && !unseen) this.log(`${id}: version ${sc.version}`);
				this.enqueue(id);
			}
		}
		for (const p of plan.scenes) {
			const sc = this.s.scenes[p.id];
			if (this.isClip(p.id, plan) && sc?.hash && !sc.error && !sc.renders.some((r) => r.hash === sc.hash) && this.job?.id !== p.id && !this.queue.includes(p.id)) {
				this.enqueue(p.id);
				changed = true;
			}
		}
		if (changed) this.push();
	}
	startWatch() {
		let t = null;
		try {
			let p = null;
			let b = null;
			let g = null;
			this.watcher = watch(this.folder, { recursive: true }, (_ev, f) => {
				const name = String(f ?? "");
				if (name.replace(/\\/g, "/") === `.conduit-studio/cut.json`) {
					if (p) clearTimeout(p);
					p = setTimeout(() => {
						this.cutRead = null;
						this.planChanged();
					}, 150);
					return;
				}
				if (name.replace(/\\/g, "/") === `.conduit-studio/board.json`) {
					if (b) clearTimeout(b);
					b = setTimeout(() => this.push(), 150);
					return;
				}
				if (name.replace(/\\/g, "/").startsWith(`Plan/`) || name === "Plan") {
					if (g) clearTimeout(g);
					g = setTimeout(() => this.pagesChanged(), 300);
					return;
				}
				if (/node_modules|[\\/]\.git|\.vite|\.conduit-studio|\.(log|jsonl|tmp)$/.test(name) || name.startsWith(".conduit-studio")) return;
				if (t) clearTimeout(t);
				t = setTimeout(() => this.rescan(), 150);
			});
		} catch (e) {
			this.log(`can't watch the folder: ${e.message}`);
		}
	}
	enqueue(id) {
		if (!this.plan().scenes.some((s) => s.id === id)) return;
		if (!this.s.scenes[id]?.hash) return;
		if (this.isClip(id) && this.clipNow(id) !== this.baseOf(id)) return;
		if (!this.queue.includes(id)) this.queue.push(id);
		const st = this.s.stage.scene;
		this.queue.sort((a, b) => Number(b === st) - Number(a === st));
		this.kick();
	}
	/** Starts rendering everything in the plan that has no render of its current files. */
	start() {
		this.planChanged();
		this.rebuild("approved").catch(() => {});
	}
	async kick() {
		if (this.job || !this.queue.length || this.closed) return;
		const tools = this.deps.tools();
		if (!tools) return;
		const id = this.queue.shift();
		if (!this.s.scenes[id]?.hash || this.isClip(id) && this.clipNow(id) !== this.baseOf(id)) return void this.kick();
		const job = this.job = {
			id,
			progress: 0
		};
		const sc = this.s.scenes[id];
		const hash = sc.hash;
		const fps = this.fps();
		const t0 = this.now();
		const out = join(this.data, "renders", `${id}-${hash}.mp4`);
		const url = this.sceneUrl(id);
		const enc = videoEncoder(tools);
		let used = enc;
		let baseEncoder;
		let strip;
		this.push();
		try {
			const had = sc.renders.find((r) => r.hash === hash);
			const atFps = (r) => ({
				...r,
				version: sc.version
			});
			if (had && had === sc.renders.at(-1)) sc.renders = [...sc.renders.slice(0, -1), atFps(had)];
			else if (had) {
				sc.renders = [...sc.renders.filter((r) => r !== had), atFps(had)];
				sc.error = null;
				this.log(`${id} v${sc.version} is the same as an earlier render, reused`);
			} else {
				const p = this.plan().scenes.find((x) => x.id === id);
				const made = !!p && composes(p);
				const base = made ? this.bases[id] : hash;
				if (!base) throw new Error("its picture has no version yet");
				const baseOut = made ? join(this.data, "renders", `base-${id}-${base}.mp4`) : out;
				const clip = this.isClip(id) ? this.clipFile(id) : null;
				if (this.isClip(id) && !clip) throw new Error(`no clip file at ${p?.file}`);
				const still = !!clip && STILL.test(clip);
				const spec = this.renderOf(id);
				if (existsSync(out) && !this.remove(out)) throw new Error("its earlier render file is still in use and could not be replaced");
				if (spec && !existsSync(out) && !existsSync(baseOut)) {
					const ran = await this.runRender(id, spec, base, job);
					if (ran === "stale") {
						this.log(`${id}: its inputs changed while rendering, starting again`);
						this.enqueue(id);
					}
					if (ran !== "made") {
						this.job = null;
						this.push();
						this.kick();
						return;
					}
				}
				const raw = spec ? this.rawFile(id, base, spec) : null;
				let shared = null;
				let r;
				if (still) r = { frames: 1 };
				else if (existsSync(baseOut)) {
					r = { frames: await probeFrames(tools, baseOut) };
					baseEncoder = sc.renders.find((x) => x.base === base)?.baseEncoder;
				} else if (clip && (shared = await this.sharedClip(base, baseOut, fps, made ? null : enc))) {
					r = { frames: shared.frames };
					baseEncoder = shared.encoder;
					strip = shared.strip;
				} else if (clip || raw) {
					const base0 = await conformVideo(tools, clip ?? raw, baseOut, this.s.stage, fps, false, enc);
					used = baseEncoder = base0.encoder;
					r = { frames: base0.frames };
				} else r = await this.deps.renderer.render(url, baseOut, {
					tools,
					size: this.s.stage,
					fps,
					encoder: enc,
					isStale: () => this.baseOf(id) !== base || this.sceneUrl(id) !== url || this.closed,
					onProgress: (p) => {
						job.progress = p;
						this.push();
					}
				});
				if ("size" in r) {
					this.setStage(r.size);
					this.enqueue(id);
				} else if ("stale" in r && r.stale) {
					this.log(`${id}: newer save while rendering, starting again`);
					this.enqueue(id);
				} else {
					const baseFrames = r.frames;
					let frames = baseFrames;
					if (made) frames = await compose(tools, out, {
						base: still ? clip : baseOut,
						scene: rangeOf(p, spec),
						files: Object.fromEntries((p.ops ?? []).flatMap((op) => op.op === "layer" ? [[op.id, absOf(this.folder, op.file)]] : [])),
						stage: this.s.stage,
						fps,
						encoder: used,
						isStale: () => this.s.scenes[id]?.hash !== hash || this.closed,
						onProgress: (x) => {
							job.progress = x;
							this.push();
						}
					});
					if (frames === "stale") {
						this.log(`${id}: changed while Studio made it, starting again`);
						this.enqueue(id);
					} else {
						sc.renders = [...sc.renders.filter((r) => r.hash !== hash), {
							hash,
							version: sc.version,
							file: out,
							frames,
							fps,
							at: this.now(),
							encoder: used,
							...made ? {
								base,
								baseFrames,
								...baseEncoder ? { baseEncoder } : {}
							} : strip ? { strip } : {}
						}];
						sc.error = null;
						this.log(`${id} v${sc.version} ${made ? "made" : shared ? "shares a clip already prepared" : clip ? "prepared" : spec ? "rendered by its command" : "rendered"} in ${((this.now() - t0) / 1e3).toFixed(1)} s`);
						this.prune(sc);
						this.stripRenders();
					}
				}
			}
		} catch (e) {
			if (this.sceneUrl(id) !== url) this.enqueue(id);
			else if (this.s.scenes[id].hash === hash) {
				const why = String(e.message || e);
				if (e.encoder === "h264_nvenc" && /FFmpeg/.test(why) && !this.closed) {
					fallBackToCpu(tools, e);
					this.log(`${id} v${sc.version}: hardware encoding failed, retrying with CPU (${tools.video?.reason})`);
					this.enqueue(id);
				} else {
					sc.error = why.slice(0, 300);
					this.log(`${id} v${sc.version} did not render: ${sc.error}`);
				}
			}
		}
		this.job = null;
		this.push();
		this.kick();
		this.rebuild("working").catch((e) => this.log("Working Cut failed: " + e.message));
	}
	/**
	* A clip conformed once serves every scene that shows it: `version` is its content at this frame size and rate, so
	* another scene's file of it is this one's too, put at `out` (#2680). A plain shot takes only a file made with
	* `enc`, since a Cut copies its bytes; a picture Studio makes a scene from (`enc` null) is decoded, so any does.
	* Null when no scene has it, or its file can't be read.
	*/
	async sharedClip(version, out, fps, enc) {
		for (const sc of Object.values(this.s.scenes)) for (const r of sc.renders) {
			if (r.fps !== fps) continue;
			const plain = !r.base && r.hash === version;
			if (!plain && r.base !== version) continue;
			const file = plain ? r.file : join(this.data, "renders", `base-${sc.id}-${version}.mp4`);
			const frames = plain ? r.frames : r.baseFrames;
			const encoder = plain ? r.encoder ?? "libx264" : r.baseEncoder;
			if (!frames || enc && encoder !== enc || !existsSync(file)) continue;
			try {
				await sameFile(file, out);
			} catch {
				continue;
			}
			let strip;
			if (enc && plain && r.strip) try {
				this.remove(stripOf(out));
				await sameFile(stripOf(file), stripOf(out));
				strip = r.strip;
			} catch {}
			return {
				frames,
				encoder,
				strip
			};
		}
		return null;
	}
	/** Keeps the last four renders of a scene, its approved one and any a saved pass uses. */
	unremoved = /* @__PURE__ */ new Set();
	remove(f) {
		try {
			rmSync(f, {
				force: true,
				retryDelay: 0
			});
			return true;
		} catch {
			return false;
		}
	}
	prune(sc) {
		const cuts = [
			this.s.cuts.working,
			...this.earlier,
			...this.s.passes
		];
		const keep = /* @__PURE__ */ new Set([sc.approved, ...cuts.flatMap((c) => (c?.items ?? []).filter((i) => i.id === sc.id).map((i) => i.hash))]);
		const drop = sc.renders.slice(0, -4).filter((r) => !keep.has(r.hash));
		sc.renders = sc.renders.filter((r) => !drop.includes(r));
		const inUse = new Set(Object.values(this.s.scenes).flatMap((x) => x.renders.flatMap((r) => [r.file, stripOf(r.file)])));
		for (const f of [...this.unremoved]) if (inUse.has(f) || this.remove(f)) this.unremoved.delete(f);
		for (const r of drop) {
			for (const f of [r.file, stripOf(r.file)]) if (!this.remove(f)) this.unremoved.add(f);
			for (const f of safeList(join(this.data, "renders"))) if (f.startsWith(`cmd-${sc.id}-${r.hash}.`)) this.remove(join(this.data, "renders", f));
		}
		const bases = new Set([...sc.renders.map((r) => r.base), this.bases[sc.id]].filter(Boolean));
		for (const r of drop) {
			if (!r.base || bases.has(r.base)) continue;
			this.remove(join(this.data, "renders", `base-${sc.id}-${r.base}.mp4`));
			for (const f of safeList(join(this.data, "renders"))) if (f.startsWith(`cmd-${sc.id}-${r.base}.`)) this.remove(join(this.data, "renders", f));
		}
	}
	/** The file a scene's command writes for a version (kept: Studio's full-size copy of it), and its log beside it. */
	rawFile(id, hash, spec) {
		return join(this.data, "renders", `cmd-${id}-${hash}.${spec.ext ?? "mp4"}`);
	}
	/**
	* Runs a scene's command, once the person has allowed it: 'made' when it wrote its file, 'stale' when the
	* scene changed meanwhile, 'held' when it waits for the person or failed (the scene's error says which).
	*/
	async runRender(id, spec, hash, job) {
		const sc = this.s.scenes[id];
		const plan = this.plan();
		const scene = plan.scenes.find((x) => x.id === id);
		if (!scene) return "held";
		const unrun = cannotFill(scene, spec);
		if (unrun) {
			if (sc.error !== unrun) this.log(`${id}: ${unrun}`);
			sc.error = unrun;
			return "held";
		}
		if (this.deps.onHost) {
			const why = `its command ${ON_A_COMPUTER}`;
			if (sc.error !== why) this.log(`${id}: ${why}`);
			sc.error = why;
			return "held";
		}
		const key = commandKey(spec);
		const said = this.answer(key);
		if (said?.allowed !== true) {
			const first = !said && sc.error === null;
			sc.error = said?.allowed === false ? `${this.person} didn't allow its command` : `waiting for ${this.person} to allow its command: ${commandLine(spec)}`;
			if (first) this.log(`${id} waits for ${this.person} to allow ${commandLine(spec)}`);
			return "held";
		}
		const raw = this.rawFile(id, hash, spec);
		if (existsSync(raw)) return "made";
		const ext = spec.ext ?? "mp4";
		const part = raw.slice(0, -ext.length) + "part." + ext;
		rmSync(part, { force: true });
		const log = raw.slice(0, -ext.length) + "log";
		const run = runCommand(spec.cmd, fill(spec.args, {
			...this.varsFor(scene, plan),
			out: part
		}), {
			cwd: this.folder,
			log,
			onProgress: (p) => {
				job.progress = p;
				this.push();
			}
		});
		this.running.add(run);
		const watch = setInterval(() => {
			if (this.closed || this.baseOf(id) !== hash || !this.renderOf(id)) run.stop();
		}, 500);
		const res = await run.done.finally(() => {
			clearInterval(watch);
			this.running.delete(run);
		});
		if (this.closed) return "held";
		if (this.baseOf(id) !== hash) {
			rmSync(part, { force: true });
			return "stale";
		}
		if (!res.ok || !existsSync(part)) {
			rmSync(part, { force: true });
			sc.error = (res.ok ? `its command finished without writing ${ext.toUpperCase()} file at {out}` + (logTail(log, 6) ? `:\n${logTail(log, 6)}` : "") : res.why).slice(0, 1200);
			this.log(`${id} v${sc.version}: its command failed`);
			return "held";
		}
		renameSync(part, raw);
		return "made";
	}
	items(kind) {
		const out = [];
		const missing = [];
		const otherRate = [];
		const plan = this.plan();
		const fps = this.fps(plan);
		const atRate = (r) => r.fps === fps;
		for (const p of plan.scenes) {
			const sc = this.s.scenes[p.id];
			const mine = kind === "working" ? sc?.renders : sc?.renders.filter((x) => x.hash === sc.approved);
			const r = mine?.filter(atRate).at(-1);
			if (!r) {
				missing.push(p.id);
				if (mine?.length) otherRate.push(p.id);
				continue;
			}
			const whole = wholeScene(p);
			const a = whole ? 0 : Math.min(Math.max(0, p.in ? framesAt(p.in, fps) : 0), Math.max(0, r.frames - 1));
			const b = whole ? r.frames : Math.max(a + 1, Math.min(r.frames, p.out ? framesAt(p.out, fps) : r.frames));
			const behind = kind === "working" && sc.hash !== r.hash;
			const x = out.length && p.xfadeIn ? framesAt(p.xfadeIn, fps) : 0;
			out.push({
				id: p.id,
				hash: r.hash,
				version: r.version,
				file: r.file,
				in: a,
				out: b,
				xfadeIn: x,
				behind,
				broken: behind && !!sc.error,
				encoded: r.encoder ?? "libx264"
			});
		}
		return {
			out,
			missing,
			otherRate
		};
	}
	/** The music's level and fades and the sounds under a Cut, each placed on its frames (one on a scene moves with it). */
	mixOf(plan, items) {
		const fps = this.fps(plan);
		const { starts } = layout(items);
		const clips = [];
		for (const c of plan.audio ?? []) {
			const abs = absOf(this.folder, c.file);
			if (!existsSync(abs)) continue;
			const i = c.scene ? items.findIndex((x) => x.id === c.scene) : -1;
			if (c.scene && i < 0) continue;
			const start = (i >= 0 ? starts[i] : 0) + Math.round((c.at ?? 0) * fps);
			clips.push({
				file: abs,
				start,
				...c.in !== void 0 ? { in: c.in } : {},
				...c.out !== void 0 ? { out: c.out } : {},
				...c.gain !== void 0 ? { gain: c.gain } : {},
				...c.fadeIn ? { fadeIn: c.fadeIn } : {},
				...c.fadeOut ? { fadeOut: c.fadeOut } : {}
			});
		}
		return {
			...plan.musicGain ? { musicGain: plan.musicGain } : {},
			...plan.musicFadeIn ? { musicFadeIn: plan.musicFadeIn } : {},
			...plan.musicFadeOut ? { musicFadeOut: plan.musicFadeOut } : {},
			...clips.length ? { clips } : {}
		};
	}
	/** One rebuild per Cut at a time; a request while one runs reruns it after, so the newest state always wins. */
	rebuild(kind) {
		const b = this.building[kind] ||= {
			run: null,
			again: false
		};
		if (b.run) {
			b.again = true;
			return b.run;
		}
		b.run = (async () => {
			try {
				let retried = false;
				do {
					b.again = false;
					try {
						await this.rebuildOnce(kind);
						retried = false;
					} catch (e) {
						if (!retried && !this.closed && e.code === "encoder_changed") {
							retried = true;
							b.again = true;
							this.log(`${kind === "working" ? "Working" : "Approved"} Cut retrying with the new encoder`);
						} else if (b.again && !this.closed) this.log(`${kind === "working" ? "Working" : "Approved"} Cut started again: ${e.message.slice(0, 160)}`);
						else throw e;
					}
				} while (b.again);
			} finally {
				b.run = null;
				if (kind === "working") this.passAfter();
			}
		})();
		return b.run;
	}
	async rebuildOnce(kind) {
		const tools = this.deps.tools();
		const { out, missing, otherRate } = this.items(kind);
		if (otherRate.length && this.s.cuts[kind]?.key) return this.push();
		if (!out.length || !tools) {
			const was = this.s.cuts[kind];
			if (kind === "working" && was?.key && was.file) this.remember(was);
			this.s.cuts[kind] = {
				items: [],
				missing,
				at: this.now()
			};
			return this.push();
		}
		const t0 = this.now();
		const plan = this.plan();
		const fps = this.fps(plan);
		const mix = this.mixOf(plan, out);
		const music = this.musicFile(plan);
		const audio = music || mix.clips?.length ? await this.audioIdentity(music, plan.musicIn ?? 0, mix, fps) : void 0;
		if (audio === "unstable") throw new Error("Sound sources changed while they were read. Try again.");
		if (audio === null) throw new Error("Could not verify sound sources");
		const a = await assemble(tools, join(this.data, "parts"), join(this.data, "cuts"), out, music, plan.musicIn ?? 0, fps, mix, audio);
		const prev = this.s.cuts[kind];
		if (kind === "working" && prev?.key && prev.file && prev.key !== a.key) this.remember(prev);
		const cutVersion = this.versionOf(kind, a.key);
		this.s.cuts[kind] = {
			key: a.key,
			...cutVersion ? { version: cutVersion } : {},
			file: a.file,
			frames: a.frames,
			...fps !== 30 ? { fps } : {},
			...plan.music && music ? {
				music: plan.music,
				musicIn: plan.musicIn ?? 0
			} : {},
			mix,
			...audio ? { audio: audio.identity } : {},
			starts: a.starts,
			items: out.map(({ file: _f, encoded: _e, ...i }) => i),
			missing,
			at: prev?.key === a.key ? prev.at : this.now()
		};
		if (!a.reused) this.log(`${kind === "working" ? "Working" : "Approved"} Cut assembled in ${((this.now() - t0) / 1e3).toFixed(1)} s (${a.reencoded} of ${a.parts} pieces re-encoded)`);
		if (kind === "working" && (prev?.key !== a.key || !existsSync(join(this.data, "poster.jpg")))) this.writePoster(tools, a.file, a.starts, a.frames, fps);
		this.tidy();
		this.push();
	}
	/** Home's picture of the film: the middle of its first shot, made after the Working Cut changes (one at a time; the newest asked wins). */
	posterRun = null;
	posterNext = null;
	writePoster(tools, file, starts, frames, fps) {
		const end = starts.length > 1 ? starts[1] : frames;
		const frame = Math.max(0, Math.min(frames - 1, Math.floor(((starts[0] ?? 0) + end) / 2)));
		this.posterNext = () => poster(tools, file, frame, join(this.data, POSTER), fps).then(() => void this.emit("change"), () => void 0);
		if (this.posterRun) return;
		this.posterRun = (async () => {
			while (this.posterNext && !this.closed) {
				const next = this.posterNext;
				this.posterNext = null;
				await next();
			}
		})().finally(() => this.posterRun = null);
	}
	/** The Cut file the Studio window plays, which tidy leaves while it is held there (a newer one only offers itself). */
	watched = null;
	showing(file) {
		this.watched = file ? basename(file) : null;
		return true;
	}
	/** The full-quality export under way, or the last one's outcome (until the next starts). */
	exporting = null;
	exportStop = false;
	exportTries = 0;
	/** Stops the export under way, if any; its files are taken away. */
	cancelExport() {
		if (this.exporting && !this.exporting.done && !this.exporting.error) {
			this.exportStop = true;
			this.exporting.stopping = true;
			this.push();
		}
	}
	/**
	* The Working or Approved Cut at full quality, saved to `dest`: each shot made again at the stage's own size from
	* its source (its clip, its command's full-size file, its scene page, then its edits), cut and mixed exactly as the
	* Cut is. A shot whose files changed since the Cut was made can't be made again as it was: it comes from its
	* preview, scaled, and the outcome names it. Its files go once it's saved, or stopped.
	*/
	exportCut(kind, dest, key) {
		return this.exportAttempt(kind, dest, key);
	}
	async exportAttempt(kind, dest, key, destination) {
		if (this.exportBusy()) throw new Error(t("An export is already under way."));
		const failed = (error) => {
			this.exporting = {
				cut: kind,
				attempt: ++this.exportTries,
				progress: 0,
				error
			};
			this.push();
			return this.exporting;
		};
		const refused = this.exportRefusal(kind, key);
		if (refused) return failed(refused);
		const tools = this.deps.tools();
		const enc = videoEncoder(tools);
		const cut = this.exportSelection(kind, key);
		const fps = cut.fps ?? 30;
		const out = this.cutShots(cut, key !== void 0);
		const root = join(this.data, "export");
		let dir;
		const fold = (x) => this.folds ? x.toLowerCase() : x;
		const rel = relative(fold(root), fold(resolve(dest)));
		if (!rel || rel !== ".." && !rel.startsWith(".." + sep) && !isAbsolute(rel)) return failed(t("Pick a place outside Studio’s own folder."));
		const state = this.exporting = {
			cut: kind,
			attempt: ++this.exportTries,
			progress: 0
		};
		this.exportStop = false;
		const stopped = () => this.exportStop || this.closed || this.exporting !== state;
		const fromPreview = [];
		let retryEncoding = false;
		this.push();
		try {
			destination ??= cutDestination(dest);
			mkdirSync(root, { recursive: true });
			if (!lstatSync(root).isDirectory()) throw new Error("Studio needs an export folder.");
			dir = mkdtempSync(join(root, "run-"));
			mkdirSync(join(dir, "renders"));
			const music = cut.music ? this.musicFile({ music: cut.music }) : null;
			const mix = cut.mix ?? this.mixOf(this.plan(), out);
			const changed = () => new Error(t("The audio in that Cut changed. Show the new Cut, or save a copy of the one on screen."));
			const unstable = () => new Error(t("The sound in that Cut changed while it was being read. Try again."));
			const unavailable = () => new Error(t("That Cut is no longer available. Save a copy of the Cut instead."));
			if (key !== void 0 && cut.music && !music) throw unavailable();
			const audio = key !== void 0 && (music || mix.clips?.length) ? await this.audioIdentity(music, cut.musicIn ?? 0, mix, fps) : void 0;
			if (audio === "unstable") throw unstable();
			if (audio === null) throw unavailable();
			if (audio && audio.identity !== cut.audio) throw changed();
			const checkSources = async () => {
				const status = audio ? await audio.status() : void 0;
				if (status === "unavailable") throw unavailable();
				if (status === "unstable") throw unstable();
				if (status === "changed") throw changed();
			};
			const full = [];
			const clips = {
				until: /* @__PURE__ */ new Map(),
				made: /* @__PURE__ */ new Map()
			};
			for (const { hash, out: end, render } of out) {
				const v = render.base ?? hash;
				clips.until.set(v, render.base ? Infinity : Math.max(end, clips.until.get(v) ?? 0));
			}
			for (let i = 0; i < out.length; i++) {
				if (stopped()) throw new Error("stopped");
				const item = out[i];
				const step = (x) => {
					state.progress = Math.min(.95, (i + Math.max(0, Math.min(1, x))) / out.length) * .95;
					this.push();
				};
				const file = join(dir, "renders", `${item.id}-${item.hash}.mp4`);
				step(0);
				const make = () => this.fullShot(tools, item, item.render, file, fps, step, stopped, enc, clips).catch(() => false);
				let made = await make();
				if (made === "touched" && !stopped()) made = await make();
				if (stopped()) throw new Error("stopped");
				if (made !== true) {
					await conform(tools, item.file, file, this.s.stage, fps, true, enc);
					fromPreview.push(item.id);
				}
				step(1);
				full.push({
					...item,
					file,
					encoded: enc
				});
			}
			if (stopped()) throw new Error("stopped");
			if (videoEncoder(tools) !== enc) throw encoderChanged();
			state.progress = .96;
			this.push();
			await checkSources();
			const a = await assemble(tools, join(dir, "parts"), join(dir, "cuts"), full.map(({ render: _r, ...x }) => x), music, cut.musicIn ?? 0, fps, mix, void 0, enc);
			if (stopped()) throw new Error("stopped");
			await saveCutCopy(a.file, destination, async () => {
				await checkSources();
				if (key !== void 0 && (!cut.file || !existsSync(cut.file))) throw unavailable();
			}, stopped);
			Object.assign(state, {
				progress: 1,
				done: true,
				file: dest,
				...fromPreview.length ? { fromPreview } : {}
			});
			this.log(`${kind === "working" ? "Working" : "Approved"} Cut exported at ${this.s.stage.w}×${this.s.stage.h} to ${dest}${fromPreview.length ? ` (${fromPreview.join(", ")} from ${fromPreview.length > 1 ? "their previews" : "its preview"})` : ""}`);
		} catch (e) {
			const why = stopped() ? EXPORT_STOPPED : String(e.message || e).slice(0, 300);
			Object.assign(state, { error: why });
			if (this.exporting === state && !this.exportStop) this.log(`Export failed: ${why}`);
			const used = e.encoder;
			if (!stopped() && used === "h264_nvenc" && /FFmpeg/.test(why)) {
				fallBackToCpu(tools, e);
				this.log(`Export retrying with CPU encoding (${tools.video?.reason})`);
				retryEncoding = true;
			} else if (!stopped() && e.code === "encoder_changed") {
				this.log("Export retrying with the new encoder");
				retryEncoding = true;
			}
		} finally {
			delete state.stopping;
			if (dir) {
				try {
					rmSync(dir, {
						recursive: true,
						force: true
					});
				} catch {}
				try {
					rmdirSync(root);
				} catch {}
			}
			if (this.exporting === state) {
				this.exportStop = false;
				this.push();
			}
		}
		return retryEncoding ? this.exportAttempt(kind, dest, key, destination) : state;
	}
	exportBusy() {
		return !!this.exporting && !this.exporting.done && !this.exporting.error;
	}
	exportSelection(kind, key) {
		if (key === void 0) return this.s.cuts[kind];
		const cut = this.cutSeen(kind, key);
		return cut?.key === key && cut.file && existsSync(cut.file) ? cut : void 0;
	}
	/** Why the exact Cut can't be exported now (checked before and after the destination picker), or null. */
	exportRefusal(kind, key) {
		if (this.exportBusy()) return t("An export is already under way.");
		if (!this.deps.tools()) return t("Exporting needs FFmpeg.");
		const cut = this.exportSelection(kind, key);
		if (!cut && key !== void 0) return t("That Cut is no longer available. Save a copy of the Cut instead.");
		if (!cut?.file || !cut.items.length) return t("That Cut has no shots yet.");
		const exact = key !== void 0;
		if (exact && !cut.mix) return t("This older Cut has no saved audio mix. Save a copy of the Cut instead.");
		if (exact && (cut.music || cut.mix?.clips?.length) && !cut.audio) return t("That Cut is no longer available. Save a copy of the Cut instead.");
		if (!this.cutShots(cut, exact)) return t("Some shots aren’t made yet: {shots}", { shots: cut.items.filter((i) => !this.renderFor(cut, i, exact)).map((i) => i.id).join(", ") });
		const gone = [...cut.music && !this.musicFile({ music: cut.music }) ? [cut.music] : [], ...(cut.mix?.clips ?? []).map((c) => c.file).filter((f) => !existsSync(f))];
		if (gone.length) return t("A sound in that Cut is gone: {files}", { files: [...new Set(gone.map((f) => basename(f)))].join(", ") });
		return null;
	}
	/** The render a Cut used for a shot (by its hash, version and the Cut's rate), while its file is there. */
	renderFor(cut, item, exact = false) {
		const fps = cut.fps ?? 30;
		const rs = (this.s.scenes[item.id]?.renders ?? []).filter((r) => r.hash === item.hash && (r.fps ?? 30) === fps && existsSync(r.file));
		return rs.find((r) => r.version === item.version) ?? (exact ? void 0 : rs.at(-1));
	}
	/** A Cut's shots as it was assembled, each with its render; null when one's render is gone. */
	cutShots(cut, exact = false) {
		const out = [];
		for (const { behind: _b, broken: _x, ...i } of cut.items) {
			const r = this.renderFor(cut, i, exact);
			if (!r) return null;
			out.push({
				...i,
				file: r.file,
				render: r
			});
		}
		return out;
	}
	/**
	* One shot made again at full size, as its render was: false when it can't be (its files changed since that
	* render, or it has no source Studio can read at full size), so the export takes its preview instead. 'touched'
	* when a file it read was changed meanwhile: the picture can't be trusted, though the file may hold the same bytes
	* (a chmod, a backup's hard link), so it's worth making once more. Comparing the bytes afterwards isn't enough:
	* a file swapped and put back would pass, with the other picture already in the shot.
	*/
	async fullShot(tools, item, r, out, fps, step, stopped, enc, clips) {
		const sc = this.s.scenes[item.id];
		const p = this.plan().scenes.find((x) => x.id === item.id);
		if (!sc || !p || sc.hash !== item.hash) return false;
		if (this.isClip(item.id) && this.clipNow(item.id) !== this.baseOf(item.id)) return false;
		const made = composes(p);
		const base = made ? this.bases[item.id] : item.hash;
		if (!base || r.base !== (made ? base : void 0)) return false;
		const clip = this.isClip(item.id) ? this.clipFile(item.id) : null;
		const clipStamp = clip && this.sourceVersion(clip)?.stamp;
		if (p.file && !clipStamp) return false;
		if (clip) {
			const sum = await this.sourceDigest(clip, stopped);
			if (stopped()) return false;
			if (this.sourceVersion(clip)?.stamp !== clipStamp) return "touched";
			if (this.clipVersion(sum) !== base) return false;
		}
		const still = !!clip && STILL.test(clip);
		const spec = this.renderOf(item.id);
		const raw = spec ? this.rawFile(item.id, base, spec) : null;
		if (spec && (!raw || !existsSync(raw))) return false;
		let baseOut = made ? out.replace(/\.mp4$/, ".base.mp4") : out;
		const end = clips.until.get(base) ?? Infinity;
		const until = !made && end < r.frames ? end : void 0;
		let frames;
		let fresh;
		const ready = clip ? clips.made.get(base) : void 0;
		if (still) frames = 1;
		else if (ready && ready.stamp === clipStamp) {
			if (made) baseOut = ready.file;
			else await sameFile(ready.file, out);
			frames = ready.frames;
		} else if (clip || raw) {
			frames = await conform(tools, clip ?? raw, baseOut, this.s.stage, fps, true, enc, until);
			fresh = frames;
		} else {
			const res = await this.deps.renderer.render(this.sceneUrl(item.id), baseOut, {
				tools,
				size: this.s.stage,
				fps,
				full: true,
				encoder: enc,
				isStale: () => stopped() || this.s.scenes[item.id]?.hash !== item.hash,
				onProgress: (x) => step(made ? x / 2 : x)
			});
			if (!("frames" in res)) return false;
			frames = res.frames;
		}
		if (made) {
			const files = {};
			const inputs = /* @__PURE__ */ new Map();
			const layers = [];
			for (const op of p.ops ?? []) {
				if (op.op !== "layer") continue;
				const file = absOf(this.folder, op.file);
				files[op.id] = file;
				let input = inputs.get(file);
				if (!input) {
					const before = this.sourceVersion(file);
					if (!before) return false;
					input = {
						stamp: before.stamp,
						sum: await this.sourceDigest(file, stopped)
					};
					inputs.set(file, input);
				}
				layers.push({
					...op,
					file: input.sum
				});
			}
			const changed = () => [...inputs].some(([file, input]) => this.sourceVersion(file)?.stamp !== input.stamp);
			if (changed()) return "touched";
			if (this.madeHash(base, p, layers) !== item.hash) return false;
			const n = await compose(tools, out, {
				base: still ? clip : baseOut,
				scene: rangeOf(p, spec),
				files,
				stage: this.s.stage,
				fps,
				full: true,
				encoder: enc,
				isStale: () => stopped() || this.s.scenes[item.id]?.hash !== item.hash,
				onProgress: (x) => step(.5 + x / 2)
			});
			if (n === "stale") return false;
			if (changed()) return "touched";
			frames = n;
		}
		if (clip && this.sourceVersion(clip)?.stamp !== clipStamp) return "touched";
		if (clip && clipStamp && fresh !== void 0) clips.made.set(base, {
			file: baseOut,
			frames: fresh,
			stamp: clipStamp
		});
		return frames === (until ?? r.frames);
	}
	/**
	* A Cut's file, for a copy the person saves: one in this production's cuts folder (a Working Cut held on screen
	* while a newer one waits too, for as long as it's there). Null for anything else.
	*/
	cutFileFor(file) {
		const name = basename(String(file));
		if (!/^cut-\w+\.mp4$/.test(name)) return null;
		const f = join(this.data, "cuts", name);
		return existsSync(f) ? f : null;
	}
	/**
	* Takes away Cuts nothing shows any more (a plan's every change made one: a production of 62 clips had about
	* 1 GB of them after one plan) and the pieces of renders that are gone. A file a minute old or newer is left,
	* since a rebuild of the other Cut may have just made it, and so is the one the window is still playing.
	*/
	tidy() {
		const old = (f) => {
			try {
				return Date.now() - statSync(f).mtimeMs > 6e4;
			} catch {
				return false;
			}
		};
		const shown = new Set([
			this.s.cuts.working?.file,
			this.s.cuts.approved?.file,
			...this.s.passes.map((p) => p.file)
		].filter((x) => !!x).map((f) => basename(f)));
		if (this.watched) shown.add(this.watched);
		const cuts = join(this.data, "cuts");
		const remove = (f, recursive = false) => {
			try {
				rmSync(f, {
					force: true,
					recursive,
					retryDelay: 0
				});
			} catch {}
		};
		for (const f of safeList(cuts)) if (/^cut-\w+\.mp4$/.test(f) && !shown.has(f) && old(join(cuts, f))) remove(join(cuts, f));
		const renders = new Set(Object.values(this.s.scenes).flatMap((sc) => sc.renders.map((r) => basename(r.file, ".mp4"))));
		for (const p of this.s.passes) for (const i of p.items) renders.add(`${i.id}-${i.hash}`);
		const parts = join(this.data, "parts");
		for (const f of safeList(parts)) if (![...renders].some((r) => f.startsWith(r + "_") || f.startsWith(r + ".") || f.startsWith(`x_${r}_`) || f.includes(`_${r}_`)) && old(join(parts, f))) remove(join(parts, f), true);
	}
	/**
	* The Working Cuts made before this one, newest last (a few, in memory): a window may still be showing one while
	* a newer one waits, and what the person does there applies to what they saw, not to the newer Cut.
	*/
	earlier = [];
	remember(c) {
		const kept = [...this.earlier.filter((x) => x.key !== c.key), c];
		const shown = (x) => !!this.watched && !!x.file && basename(x.file) === this.watched;
		while (kept.length > 6) {
			const i = kept.findIndex((x) => !shown(x));
			if (i < 0) break;
			kept.splice(i, 1);
		}
		this.earlier = kept;
	}
	sourceVersion(file) {
		try {
			const s = statSync(file, { bigint: true });
			return s.isFile() ? {
				same: `${s.dev}:${s.ino}:${s.size}`,
				stamp: `${s.dev}:${s.ino}:${s.size}:${s.mtimeNs}:${s.ctimeNs}`
			} : null;
		} catch {
			return null;
		}
	}
	async sourceDigest(file, stopped) {
		const hash = createHash("sha1");
		for await (const chunk of createReadStream(file)) {
			if (stopped?.()) throw new Error("stopped");
			hash.update(chunk);
		}
		return hash.digest("hex");
	}
	/**
	* What a Cut's sound is, by the content of every file it mixes and every mix setting, never their paths nor the
	* packets an FFmpeg build encoded them into: a moved folder or an upgraded FFmpeg keeps it, a changed or missing
	* sound file does not. Null when a source file is gone; 'unstable' when a source was being replaced while it
	* was read, or is there but can no longer be read (both retryable, unlike a missing file).
	*/
	async audioIdentity(music, musicIn, mix, fps) {
		const sums = /* @__PURE__ */ new Map();
		const versions = /* @__PURE__ */ new Map();
		for (const file of /* @__PURE__ */ new Set([music, ...(mix.clips ?? []).map((c) => c.file)])) {
			if (file === null) continue;
			const before = this.sourceVersion(file);
			if (!before) return null;
			versions.set(file, before);
			let sum;
			try {
				sum = await this.sourceDigest(file);
			} catch {
				return "unstable";
			}
			sums.set(file, sum);
		}
		const status = async () => {
			for (const [file, before] of versions) {
				const current = this.sourceVersion(file);
				if (!current) return "unavailable";
				if (current.stamp === before.stamp) continue;
				if (current.same !== before.same) return "changed";
				let sum;
				try {
					sum = await this.sourceDigest(file);
				} catch {
					return "unstable";
				}
				if (sum !== sums.get(file)) return "changed";
				versions.set(file, current);
			}
			return "same";
		};
		const drift = await status();
		if (drift === "unavailable") return null;
		if (drift === "changed" || drift === "unstable") return "unstable";
		const clips = (mix.clips ?? []).map((c) => [
			sums.get(c.file),
			c.start,
			c.in ?? null,
			c.out ?? null,
			c.gain ?? null,
			c.fadeIn ?? null,
			c.fadeOut ?? null
		]);
		return {
			identity: createHash("sha1").update(JSON.stringify([
				!!music,
				music ? sums.get(music) : "",
				music ? musicIn : 0,
				fps,
				mix.musicGain ?? null,
				mix.musicFadeIn ?? null,
				mix.musicFadeOut ?? null,
				clips
			])).digest("hex"),
			status
		};
	}
	/**
	* The number of the Cut `key`: the one it was given before (an undo brings the same cut back under its own number),
	* else the next for a Working Cut. An Approved Cut no Working Cut was has none.
	*/
	versionOf(kind, key) {
		const known = this.s.cutNumbers?.[key];
		if (known || kind === "approved") return known;
		const next = this.s.seq.cut = (this.s.seq.cut ?? 0) + 1;
		this.s.cutNumbers = Object.fromEntries([...Object.entries(this.s.cutNumbers ?? {}), [key, next]].slice(-500));
		const { approved } = this.s.cuts;
		if (approved?.key === key) approved.version = next;
		return next;
	}
	/** The Cut a window shows: by id, or a Working Cut that was replaced while the window kept showing it (by its key). */
	cutSeen(id, key) {
		const c = this.cutById(id);
		if (id !== "working" || !key || c?.key === key) return c;
		const old = this.earlier.find((x) => x.key === key);
		return old?.file && existsSync(old.file) ? old : void 0;
	}
	cutById(id) {
		return id === "working" || id === "approved" ? this.s.cuts[id] : this.s.passes.find((p) => p.id === id);
	}
	cutName(id) {
		return id === "working" ? "the Working Cut" : id === "approved" ? "the Approved Cut" : this.s.passes.find((p) => p.id === id)?.name ?? id;
	}
	approveScene(id, hash) {
		const sc = this.s.scenes[id];
		const r = sc?.renders.find((x) => x.hash === hash);
		if (!r) return false;
		sc.approved = hash;
		this.log(`approved ${id} v${r.version}`);
		this.push();
		this.rebuild("approved").catch((e) => this.log("Approved Cut failed: " + e.message));
		return true;
	}
	/**
	* Approves the Working Cut as it plays now: every shot's render in it becomes that shot's approved one, so the
	* Approved Cut is this cut. Shots the cut shows from an older render (their files moved on) are approved as shown.
	*/
	/**
	* Approves every shot as the window shows the Working Cut: `key` names the one the person watched, which may be one
	* a newer Working Cut replaced while it played (that one waits behind Load), never the unseen newer one.
	*/
	approveCut(key) {
		const seen = this.cutSeen("working", key);
		if (!seen) throw new EditError(t("That cut is gone now. Show the newer cut, then approve it."));
		const items = seen.items ?? [];
		let n = 0;
		for (const it of items) {
			const sc = this.s.scenes[it.id];
			if (!sc || it.broken || !sc.renders.some((r) => r.hash === it.hash) || sc.approved === it.hash) continue;
			sc.approved = it.hash;
			n++;
		}
		if (!n) return 0;
		this.log(n === 1 ? "approved the Working Cut (1 shot changed)" : `approved the Working Cut (${n} shots changed)`);
		this.push();
		this.rebuild("approved").catch((e) => this.log("Approved Cut failed: " + e.message));
		return n;
	}
	savePass(name, auto, cut) {
		const w = cut ?? this.s.cuts.working;
		if (!w?.items?.length || !w.key) return null;
		const id = `P-${++this.s.seq.pass}`;
		const p = {
			...w,
			id,
			name: name || `Pass ${this.s.seq.pass}`,
			at: this.now(),
			...auto ? {
				auto: auto.when,
				batch: auto.batch
			} : {}
		};
		this.s.passes.push(p);
		if (auto) {
			const autos = this.s.passes.filter((x) => x.auto);
			const drop = new Set(autos.slice(0, Math.max(0, autos.length - 20)).map((x) => x.id));
			if (drop.size) this.s.passes = this.s.passes.filter((x) => !drop.has(x.id));
		}
		this.log(auto ? `kept the cut ${auto.when} ${auto.batch} as a pass` : `saved ${p.name}`);
		this.push();
		return p;
	}
	/**
	* The cut the person was watching when a batch went out (the one its changes were made on, which a newer Working
	* Cut may have replaced since), kept to compare with what comes back; once per cut: two batches sent on one cut
	* share it. One no longer kept is never stood in for by the newest.
	*/
	passBefore(batch, seenKey) {
		const w = seenKey ? this.cutSeen("working", seenKey) : this.s.cuts.working;
		const key = w?.key ?? (seenKey && this.s.passes.some((x) => x.key === seenKey) ? seenKey : void 0);
		if (!key) return;
		this.awaitAfter(batch);
		const last = [...this.s.passes].reverse().find((x) => x.key === key);
		if (last) (last.beforeFor ??= []).push(batch);
		else if (w) this.savePass(`Before ${batch}`, {
			when: "before",
			batch
		}, w);
	}
	/**
	* A batch now waits for its "after", from what the film is made of now: the plan and every scene's source, not the
	* cut on screen, which may still be rendering an earlier change.
	*/
	awaitAfter(batch) {
		if (!this.s.after?.includes(batch)) (this.s.after ??= []).push(batch);
		(this.s.afterFrom ??= {})[batch] = this.madeOf();
	}
	madeOf() {
		const scenes = Object.values(this.s.scenes).map((sc) => `${sc.id}:${sc.hash}`).sort().join(",");
		return createHash("sha1").update(`${this.planVersion()}|${scenes}|${this.musicStamps(this.plan())}`).digest("hex").slice(0, 12);
	}
	/** The music's and every sound's file as it is now: a new mix saved over one is a new Working Cut. */
	musicStamps(plan) {
		return [musicStamp(this.musicFile(plan)), ...(plan.audio ?? []).map((c) => musicStamp(absOf(this.folder, c.file)))].join(" ");
	}
	/**
	* Once every note of a batch is closed and the Working Cut has settled (nothing rendering, nothing waiting), that
	* cut is kept as the batch's "after" pass, unless the agent changed nothing on the picture.
	*/
	passAfter() {
		if (!this.s.after?.length || this.job || this.queue.length || this.building.working?.run) return;
		const w = this.s.cuts.working;
		let changed = false;
		for (const batch of [...this.s.after]) {
			if (this.s.notes.filter((n) => n.batch === batch).some((n) => n.status !== "done")) continue;
			this.s.after = this.s.after.filter((x) => x !== batch);
			const from = this.s.afterFrom?.[batch];
			if (this.s.afterFrom) delete this.s.afterFrom[batch];
			changed = true;
			if (!w?.key) continue;
			if (passBefore(this.s.passes, batch)?.key === w.key || from === this.madeOf()) continue;
			const kept = [...this.s.passes].reverse().find((x) => x.key === w.key);
			if (kept) {
				if (!kept.afterFor?.includes(batch)) (kept.afterFor ??= []).push(batch);
			} else this.savePass(`After ${batch}`, {
				when: "after",
				batch
			});
		}
		if (!this.s.after.length) delete this.s.afterFrom;
		if (changed) this.push();
	}
	async peaksOf(cutId) {
		const c = this.cutById(cutId);
		const tools = this.deps.tools();
		if (!c?.file || !c.key || !tools) return [];
		if (!this.peakCache.has(c.key)) this.peakCache.set(c.key, peaks(tools, c.file, c.frames ?? 0, c.fps ?? 30).catch(() => []));
		return this.peakCache.get(c.key);
	}
	keepFrame(buf, ext = ".png") {
		const sha = createHash("sha1").update(buf).digest("hex").slice(0, 12);
		const f = join(this.data, "frames", sha + ext);
		if (!existsSync(f)) writeFileSync(f, buf);
		return f;
	}
	async holdFrame(t) {
		const [buf] = await this.shots(this.s.stage.scene, [t], {});
		return {
			frame: this.keepFrame(buf),
			version: this.s.scenes[this.s.stage.scene ?? ""]?.version
		};
	}
	/** A shelf picture, or a clip's frame at `t` seconds, kept in the production with what the person drew laid over it. */
	async assetFrame(e, t, tag, overlay, size) {
		const tools = this.deps.tools();
		if (!tools) return null;
		const tmp = join(this.data, "frames", `tmp-${tag}.png`);
		try {
			if (t !== void 0) {
				const [buf] = await clipFrames(tools, e.file, [t], { size: size ?? this.s.stage });
				if (!buf) return null;
				writeFileSync(tmp, buf);
			} else copyFileSync(e.file, tmp);
			return await this.withOverlay(tools, tmp, tag, overlay);
		} finally {
			rmSync(tmp, { force: true });
		}
	}
	/** A frame on disk kept in the production, with a drawing (a PNG, base64) laid over it when there's one. */
	async withOverlay(tools, frame, tag, overlay) {
		const over = typeof overlay === "string" && overlay.length < 12e6 ? Buffer.from(overlay, "base64") : null;
		const png = over && over.subarray(0, 8).equals(Buffer.from([
			137,
			80,
			78,
			71,
			13,
			10,
			26,
			10
		]));
		const tmpOver = join(this.data, "frames", `tmp-${tag}-over.png`);
		const tmpOut = join(this.data, "frames", `tmp-${tag}-marked.png`);
		try {
			if (png) {
				writeFileSync(tmpOver, over);
				const marked = await drawOver(tools, frame, tmpOver, tmpOut).catch(() => null);
				if (marked) return this.keepFrame(readFileSync(marked));
			}
			return this.keepFrame(readFileSync(frame));
		} finally {
			for (const x of [tmpOver, tmpOut]) rmSync(x, { force: true });
		}
	}
	/** A Cut's frame kept in the production, with what the person drew laid over it when there's a drawing (a PNG, base64). */
	async cutFrame(c, f, tag, overlay) {
		const tools = this.deps.tools();
		if (!tools || !c.file) throw new Error("that Cut is not ready");
		const tmp = join(this.data, "frames", `tmp-${tag}.png`);
		await frameOf(tools, c.file, f, tmp, c.fps ?? 30);
		try {
			return await this.withOverlay(tools, tmp, tag, overlay);
		} finally {
			rmSync(tmp, { force: true });
		}
	}
	/**
	* Scene-local frames for an agent to look at: a scene's own frames at scene-local seconds (`at_s`) or 0-based frames
	* (`frame`) at the Cut's rate, from its own clip or page at the production's full size. Read-only: never moves the Stage.
	*/
	async sceneFrames(a) {
		const id = typeof a.scene === "string" ? a.scene.trim() : "";
		if (!id) throw new Error("scene is a scene id from the plan");
		const plan = this.plan();
		const sc = plan.scenes.find((x) => x.id === id);
		if (!sc) throw new Error(`no scene ${id} in the plan; studio_plan lists the scenes`);
		if (a.frame !== void 0 && a.at_s !== void 0) throw new Error("give at_s or frame, not both");
		const nums = (v, what, whole = false) => {
			const list = Array.isArray(v) ? v : [v];
			if (!list.length || list.length > 12 || list.some((x) => typeof x !== "number" || !Number.isFinite(x) || x < 0 || whole && !Number.isInteger(x))) throw new Error(`${what} is ${whole ? "a whole frame number" : "seconds into the scene"}, 0 or more${Array.isArray(v) ? ", up to 12" : ""}`);
			return list;
		};
		const fps = this.fps(plan);
		let reqs;
		if (a.frame !== void 0) reqs = nums(a.frame, "frame", true).map((f) => ({
			frame: f,
			t: +(f / fps).toFixed(6)
		}));
		else if (a.at_s !== void 0) reqs = nums(a.at_s, "at_s").map((t) => ({
			frame: Math.floor(t * fps + 1e-6),
			t
		}));
		else throw new Error("scene frames: give at_s (seconds into the scene) or frame (0-based frame in the scene)");
		const version = this.s.scenes[id]?.version ?? 0;
		const whole = wholeScene(sc);
		const offset = whole ? 0 : seconds(sc.in ?? {
			value: 0,
			rate: 1
		});
		const cur = this.s.scenes[id];
		const r = cur?.renders.at(-1);
		const renderDur = r && r.frames && r.hash === cur?.hash ? r.frames / (r.fps ?? fps) : void 0;
		const length = (() => {
			if (whole) return renderDur ?? (sc.out ? seconds(sc.out) - seconds(sc.in ?? {
				value: 0,
				rate: 1
			}) : void 0);
			const sourceDur = renderDur ?? (this.isClip(id, plan) ? this.secondsOf(this.clipFile(id, plan) ?? "") ?? void 0 : void 0);
			const out = sc.out ? seconds(sc.out) : void 0;
			const inS = seconds(sc.in ?? {
				value: 0,
				rate: 1
			});
			return sourceDur !== void 0 ? Math.min(sourceDur, out ?? sourceDur) - inS : out !== void 0 ? out - inS : void 0;
		})();
		if (length !== void 0 && length > 0 && reqs.some((x) => x.t > length - 1e-6)) throw new Error(`scene ${id} is ${+length.toFixed(2)} s long; at_s and frame must be inside it`);
		const shots = await this.shots(id, reqs.map((x) => offset + x.t), { jpeg: true });
		return {
			scene: id,
			version,
			fps,
			...renderDur !== void 0 ? { seconds: +(length !== void 0 && length > 0 ? length : renderDur).toFixed(4) } : {},
			frames: reqs.map((x) => ({
				scene: id,
				version,
				frame: x.frame,
				time_s: +x.t.toFixed(4)
			})),
			images: shots.map((buf, i) => ({
				caption: `scene ${id} v${version} at ${reqs[i].t.toFixed(2)} s (frame ${reqs[i].frame} at ${+fps.toFixed(3)} fps)`,
				b64: buf.toString("base64"),
				mime: "image/jpeg"
			}))
		};
	}
	/**
	* Frames of a Cut for an agent to look at: at given seconds, each from its scene's own files at the
	* production's full size where those are what the Cut shows (else the Cut's own frame), or a contact sheet of
	* a stretch, from the Cut itself.
	*/
	async framesFor(a) {
		if (a.scene !== void 0) return this.sceneFrames(a);
		if (a.frame !== void 0) throw new Error("frame needs scene: give scene with frame, or at_s/from_s for the Cut");
		const id = typeof a.cut === "string" && a.cut.trim() ? a.cut.trim() : "working";
		const pass = this.s.passes.find((p) => p.id === id || p.name === id);
		const c = pass ?? this.cutById(id);
		const name = this.cutName(pass ? pass.id : id);
		if (!c && (id === "working" || id === "approved")) {
			if (!this.deps.tools()) throw new Error("Studio needs FFmpeg for that");
			throw new Error(`${name} isn't assembled yet`);
		}
		if (!c) throw new Error(`no Cut called ${id}: working, approved, or a saved pass by its name`);
		const tools = this.deps.tools();
		if (!tools) throw new Error("Studio needs FFmpeg for that");
		if (!c.file || !c.frames || !c.starts) throw new Error(`${name} isn't assembled yet`);
		const fps = c.fps ?? 30;
		const len = c.frames / fps;
		const frameAt = (t) => Math.max(0, Math.min(c.frames - 1, Math.floor(t * fps + 1e-6)));
		const where = (f) => {
			const at = itemAt(c, f);
			if (!at) return {
				frame: f,
				time_s: +(f / fps).toFixed(4)
			};
			const { item, offset } = at;
			return {
				frame: f,
				time_s: +(f / fps).toFixed(4),
				scene: item.id,
				version: item.version,
				scene_s: +((item.in + offset) / fps).toFixed(4),
				...offset < item.xfadeIn ? { crossfade: true } : {}
			};
		};
		const num = (v) => typeof v === "number" && Number.isFinite(v) ? v : void 0;
		if (a.at_s !== void 0) {
			const times = (Array.isArray(a.at_s) ? a.at_s : [a.at_s]).map(num);
			if (!times.length || times.length > 12 || times.some((t) => t === void 0 || t < 0)) throw new Error("at_s is a time in the Cut in seconds, or a list of at most 12");
			const frames = [];
			const images = [];
			for (const t of times) {
				const f = frameAt(t);
				const w = where(f);
				const at = itemAt(c, f);
				const sc = at ? this.s.scenes[at.item.id] : void 0;
				const planned = at ? this.plan().scenes.find((x) => x.id === at.item.id) : void 0;
				const own = a.full !== false && at && !("crossfade" in w) && sc?.hash === at.item.hash && !(planned && composes(planned));
				let buf;
				if (own) buf = (await this.shots(at.item.id, [(at.item.in + at.offset) / fps], { jpeg: true }).catch(() => []))[0];
				const shot = !!buf;
				const from = shot ? `from ${at.item.id}'s own ${this.isClip(at.item.id) ? "clip" : "scene"} at ${this.s.stage.w}×${this.s.stage.h}` : `from the Cut at its preview size`;
				if (!buf) {
					const tmp = join(this.data, "frames", `tmp-look-${f}.png`);
					buf = readFileSync(await frameOf(tools, c.file, f, tmp, fps));
					rmSync(tmp, { force: true });
				}
				frames.push({
					...w,
					picture: from
				});
				images.push({
					caption: `${name} at ${w.time_s.toFixed(2)} s (frame ${f} at ${+fps.toFixed(3)} fps)${"scene" in w ? `: ${w.scene} v${w.version}, ${w.scene_s.toFixed(2)} s into it${"crossfade" in w ? ", in the crossfade" : ""}` : ""}, ${from}`,
					b64: buf.toString("base64"),
					mime: shot ? "image/jpeg" : "image/png"
				});
			}
			return {
				cut: name,
				cut_version: c.version,
				fps,
				seconds: +len.toFixed(4),
				frames,
				images
			};
		}
		const from = Math.max(0, num(a.from_s) ?? 0);
		const to = Math.min(len, num(a.to_s) ?? len);
		if (!(to > from)) throw new Error(`from_s and to_s are a stretch of ${name} in seconds (it is ${len.toFixed(2)} s long)`);
		const count = Math.round(num(a.count) ?? 12);
		if (count < 1 || count > 48) throw new Error("count is how many frames the contact sheet holds, 1 to 48");
		const fs = [...new Set(Array.from({ length: count }, (_, k) => frameAt(from + (k + .5) * (to - from) / count)))];
		const cols = fs.length <= 4 ? fs.length : fs.length <= 16 ? 4 : 6;
		const sheet = await contactSheet(tools, c.file, fs, {
			cols,
			width: 320
		});
		const frames = fs.map(where);
		return {
			cut: name,
			cut_version: c.version,
			fps,
			seconds: +len.toFixed(4),
			frames,
			images: [{
				caption: `${name}, ${from.toFixed(2)}–${to.toFixed(2)} s: ${fs.length} frames, ${cols} across, left to right then down, at ${frames.map((x) => x.time_s.toFixed(2)).join(", ")} s`,
				b64: sheet.toString("base64"),
				mime: "image/jpeg"
			}]
		};
	}
	/** After a fix: the note's moment, the edges of the tweens near it and a few frames either side, as they look now. */
	async checkFrames(n) {
		if (n.t == null || !n.scene) return [];
		const r = this.s.scenes[n.scene]?.renders.at(-1);
		const fps = r?.fps ?? this.fps();
		const dur = r?.frames ? r.frames / fps : this.s.stage.scene === n.scene && this.s.stage.dur ? this.s.stage.dur : 1e9;
		const snap = (x) => Math.max(0, Math.min(dur - 1 / fps, Math.round(x * fps) / fps));
		const ts = [n.t];
		for (const [a, b] of n.moves || n.inside?.flatMap((i) => i.moves) || []) if (b >= n.t - 1.5 && a <= n.t + 1.5) ts.push(a, b);
		ts.push(n.t - 10 / fps, n.t + 10 / fps);
		const uniq = [...new Set(ts.map(snap))].sort((x, y) => x - y).slice(0, 5);
		const shots = await this.shots(n.scene, uniq, {
			box: n.box,
			scale: .5,
			jpeg: true
		});
		return uniq.map((t, i) => ({
			caption: `now, ${n.scene} at ${t.toFixed(2)} s (frame ${Math.round(t * fps)})${t === snap(n.t) ? " = the frame of the note" : ""}`,
			b64: shots[i].toString("base64"),
			mime: "image/jpeg"
		}));
	}
	image(file, caption) {
		if (!file) return [];
		try {
			return [{
				caption,
				b64: readFileSync(file).toString("base64"),
				mime: /\.jpe?g$/i.test(file) ? "image/jpeg" : "image/png"
			}];
		} catch {
			return [];
		}
	}
	noteImages(n) {
		if (n.marks && n.marks.length > 1) {
			const seen = /* @__PURE__ */ new Map();
			for (const m of n.marks) if (m.frame) seen.set(m.frame, [...seen.get(m.frame) ?? [], m.n]);
			return [...seen].flatMap(([file, ns]) => {
				const m = n.marks.find((x) => x.n === ns[0]);
				const at = typeof m.t === "number" ? ` at ${m.t.toFixed(2)} s${n.fps ? ` (frame ${clipFrame(m.t, n.fps)}, from 0)` : ""}` : "";
				return this.image(file, `${n.id}: the frame ${this.person} saw${at}, with mark${ns.length > 1 ? "s" : ""} ${ns.join(", ")} drawn in gold and numbered`);
			});
		}
		return [...this.image(n.frame, `${n.id}: the frame ${this.person} saw (${describeAnchor(n)})${n.frame2 ? ", first frame of the range" : ""}${n.box ? ", the region outlined in red" : ""}${n.mark ? `, what ${this.person} marked drawn in gold` : ""}`), ...this.image(n.frame2, `${n.id}: last frame of the range`)];
	}
	pins() {
		return this.s.changes.filter((c) => c.kind === "keep" && c.status === "kept");
	}
	async addChange(b) {
		const ch = await this.anchorFor(b);
		this.s.changes.unshift(ch);
		this.log(ch.kind === "keep" ? `pinned ${describeAnchor(ch)}` : ch.kind === "look" ? `parked ${describeAnchor(ch)}` : `change ${ch.id} added: ${describeAnchor(ch)}`);
		if (b.now && ch.kind === "change" && ch.text) await this.submit([ch.id], b.to ?? null);
		this.push();
		return ch;
	}
	/** A change anchored where it points (its frame drawn as it was seen), not yet among Your changes. */
	async anchorFor(b) {
		const kind = b.kind ?? "change";
		const ch = {
			id: `C-${++this.s.seq.change}`,
			kind,
			text: (b.text ?? "").trim(),
			created: this.now(),
			status: statusFor(kind),
			track: b.track ?? "picture"
		};
		if (b.where === "film") {
			const c = b.cutKey ? this.cutSeen("working", b.cutKey) : this.cutById("working");
			Object.assign(ch, {
				seenIn: this.cutName("working"),
				cut: "working",
				cutKey: c?.key ?? b.cutKey,
				...c?.version ? { cutVersion: c.version } : {},
				film: true
			});
		} else if (b.where === "cut") {
			const c = this.cutSeen(b.cut, b.cutKey);
			if (!c?.starts || !c.file) throw new Error("that Cut is not ready");
			let f0 = b.range?.[0] ?? b.frame ?? 0;
			let f1 = b.range?.[1] ?? f0;
			if (f1 < f0) [f0, f1] = [f1, f0];
			const j = b.join != null && b.join > 0 && b.join < c.items.length ? b.join : null;
			if (j != null) {
				const at = c.starts[j];
				const reach = Math.max(3, c.items[j].xfadeIn);
				f0 = Math.max(0, at - reach);
				f1 = Math.min((c.frames ?? at + reach + 1) - 1, at + reach);
				ch.join = [c.items[j - 1].id, c.items[j].id];
			}
			const mark = j == null && f1 === f0 ? cleanMark(b.mark) : null;
			if (mark) ch.mark = mark;
			const parts = scenePartsOf(c, f0, f1);
			const first = parts.reduce((m, p) => !m || p.to_frame - p.from_frame > m.to_frame - m.from_frame ? p : m, void 0);
			const fps = c.fps ?? 30;
			Object.assign(ch, {
				seenIn: this.cutName(b.cut),
				cut: b.cut,
				cutKey: c.key,
				...c.version ? { cutVersion: c.version } : {},
				cutFrames: [f0, f1],
				...fps !== 30 ? { fps } : {},
				sceneParts: parts,
				scene: first?.scene,
				sceneVersion: first?.version,
				t: (first?.from_frame ?? 0) / fps
			});
			ch.frame = await this.cutFrame(c, f0, ch.id + "a", mark ? b.overlay : void 0);
			if (f1 > f0) ch.frame2 = await this.cutFrame(c, f1, ch.id + "b");
			if (ch.track === "sound") {
				const hit = soundsIn(this.plan(), c, (file) => this.secondsOf(absOf(this.folder, file))).filter((x) => x.to > f0 && x.from <= f1);
				if (hit.length) ch.sounds = hit.map((x) => ({
					...x.id ? { id: x.id } : {},
					file: x.file,
					from_s: +(x.from / fps).toFixed(3),
					to_s: +(x.to / fps).toFixed(3)
				}));
			}
			if (ch.track === "music") {
				ch.musicRange = [+(f0 / fps).toFixed(3), +((f1 + 1) / fps).toFixed(3)];
				ch.musicFile = this.musicFile();
				const plan = this.plan();
				if (plan.music) {
					const at = plan.musicIn ?? 0;
					ch.source = this.sourceAnchor(absOf(this.folder, plan.music), at + ch.musicRange[0], at + ch.musicRange[1]);
				}
			}
		} else if (b.where === "source") {
			const abs = b.source ? this.sourceForWindow(b.source) : null;
			if (!abs) throw new Error("that source is no longer in the production");
			let [s0, s1] = b.seconds ?? [b.t ?? 0, b.t ?? 0];
			if (s1 < s0) [s0, s1] = [s1, s0];
			const scene = b.scene && this.plan().scenes.some((x) => x.id === b.scene) ? b.scene : void 0;
			Object.assign(ch, {
				seenIn: "the sources",
				track: VIDEO_FILE.test(abs) ? "picture" : "music",
				source: this.sourceAnchor(abs, s0, s1, scene),
				scene
			});
			const tools = this.deps.tools();
			if (tools && VIDEO_FILE.test(abs)) {
				const shots = await clipFrames(tools, abs, s1 > s0 ? [s0, s1] : [s0], {
					size: this.s.stage,
					jpeg: true
				}).catch(() => []);
				ch.frame = shots[0] ? this.keepFrame(shots[0], ".jpg") : null;
				if (shots[1]) ch.frame2 = this.keepFrame(shots[1], ".jpg");
			}
		} else if (b.where === "board") {
			const beat = this.board().find((x) => x.id === b.beat);
			if (!beat) throw new Error("that beat is no longer on the Board");
			const sc = beat.scene ? this.s.scenes[beat.scene] : void 0;
			Object.assign(ch, {
				seenIn: "the Board",
				beat: {
					id: beat.id,
					title: beat.title
				},
				scene: sc ? beat.scene : void 0,
				sceneVersion: sc?.version
			});
			const r = sc?.renders.at(-1);
			const tools = this.deps.tools();
			if (r && tools) {
				const [shot] = await clipFrames(tools, r.file, [r.frames / this.fps() / 2], {
					size: this.s.stage,
					jpeg: true
				}).catch(() => []);
				if (shot) ch.frame = this.keepFrame(shot, ".jpg");
			}
			if (!ch.frame) {
				const ref = beat.refs?.map((slot) => slotVersion(this.s.shelf.filter((x) => x.slot === slot))).find((x) => x && PICTURE.test(x.file));
				if (ref) ch.frame = ref.file;
			}
		} else if (b.where === "shelf") {
			const e = this.s.shelf.find((x) => x.id === b.asset);
			if (!e) throw new Error("no such asset on the shelf");
			const timed = !PICTURE.test(e.file) && !AUDIO.test(e.kind);
			const read = timed && VIDEO_FILE.test(e.file) ? this.probed(absOf(this.folder, e.file)) : null;
			const rate = read?.rate ?? null;
			const moment = (t) => {
				if (!timed || typeof t !== "number" || !(t >= 0)) return void 0;
				return rate && read && read.s > 0 ? Math.min(t, frameTime(lastFrame(read.s, rate), rate)) : t;
			};
			const grab = (t) => t === void 0 || !rate ? t : Math.max(0, (clipFrame(t, rate) - .25) / rate);
			const many = (Array.isArray(b.marks) ? b.marks : []).slice(0, 20).map((x) => ({
				n: x?.n,
				mark: cleanMark(x?.mark),
				t: moment(x?.t),
				overlay: x?.overlay
			})).filter((x) => !!x.mark);
			if (many.length > 1) {
				const frameOfMark = (t) => t === void 0 ? "still" : rate ? String(clipFrame(t, rate)) : t.toFixed(3);
				const pictures = /* @__PURE__ */ new Map();
				const marks = [];
				for (const [i, m] of many.entries()) {
					const key = frameOfMark(m.t);
					if (!pictures.has(key)) {
						const overlay = typeof m.overlay === "string" ? m.overlay : void 0;
						const pic = await this.assetFrame(e, grab(m.t), `${ch.id}-${pictures.size + 1}`, overlay, {
							w: m.mark.w,
							h: m.mark.h
						}).catch(() => null);
						pictures.set(key, pic ?? (PICTURE.test(e.file) ? e.file : null));
					}
					const n = Number.isInteger(m.n) && m.n >= 1 && m.n <= 99 && !marks.some((x) => x.n === m.n) ? m.n : i + 1;
					marks.push({
						n: marks.some((x) => x.n === n) ? Math.max(...marks.map((x) => x.n)) + 1 : n,
						mark: m.mark,
						...m.t !== void 0 ? { t: m.t } : {},
						frame: pictures.get(key) ?? null
					});
				}
				Object.assign(ch, {
					seenIn: SEEN_ON_SHELF,
					track: b.track ?? "picture",
					asset: {
						id: e.id,
						slot: e.slot,
						title: e.title,
						version: e.version,
						kind: e.kind,
						by: e.by
					},
					frame: marks[0].frame ?? null,
					mark: marks[0].mark,
					marks,
					...marks[0].t !== void 0 ? { t: marks[0].t } : {},
					...rate ? { fps: rate } : {}
				});
				return ch;
			}
			const one = many[0];
			const mark = one ? one.mark : cleanMark(b.mark);
			if (one && typeof one.overlay === "string") b = {
				...b,
				overlay: one.overlay
			};
			const at = one ? one.t : moment(b.t);
			Object.assign(ch, {
				seenIn: SEEN_ON_SHELF,
				track: b.track ?? (AUDIO.test(e.kind) ? "music" : "picture"),
				asset: {
					id: e.id,
					slot: e.slot,
					title: e.title,
					version: e.version,
					kind: e.kind,
					by: e.by
				},
				frame: PICTURE.test(e.file) ? e.file : null,
				...at !== void 0 ? { t: at } : {},
				...rate ? { fps: rate } : {},
				...mark ? { mark } : {}
			});
			if (mark || at !== void 0) ch.frame = await this.assetFrame(e, grab(at), ch.id, mark ? b.overlay : void 0, mark ? {
				w: mark.w,
				h: mark.h
			} : void 0).catch(() => null) ?? ch.frame;
		} else {
			const sc = this.s.stage.scene ?? void 0;
			const [buf] = await this.shots(sc, [b.t ?? 0], { box: b.box });
			Object.assign(ch, {
				seenIn: "the live Stage",
				scene: sc,
				sceneVersion: sc ? this.s.scenes[sc]?.version : void 0,
				sceneHash: sc ? this.s.scenes[sc]?.hash : void 0,
				t: b.t ?? 0,
				box: b.box ?? null,
				object: b.object ?? null,
				moves: b.moves ?? null,
				inside: b.inside ?? null,
				frame: this.keepFrame(buf)
			});
		}
		return ch;
	}
	editChange(id, o) {
		const c = this.s.changes.find((x) => x.id === id);
		if (!c || c.status === "sent") return null;
		if (o.text !== void 0) c.text = o.text;
		if (o.kind) {
			c.kind = o.kind;
			c.status = statusFor(o.kind);
		}
		this.push();
		return c;
	}
	removeChange(id) {
		const c = this.s.changes.find((x) => x.id === id);
		if (!c || c.status === "sent") return;
		this.s.changes = this.s.changes.filter((x) => x !== c);
		if (c.kind === "keep") this.log(`unpinned ${describeAnchor(c)}`);
		this.push();
	}
	/**
	* Who a batch that names nobody can go to (a phone's Send all), the best first: the agents Studio can wake, else the
	* ones still here, the one heard from last before the others (a bot that joined again under a new id, say).
	*/
	agentsToSendTo() {
		const here = Object.values(this.s.agents).sort((a, b) => b.lastCall - a.lastCall).map((a) => ({
			id: a.id,
			c: this.deps.reach.capabilities(a)
		})).filter((x) => !x.c.gone);
		const live = here.filter((x) => x.c.live);
		return (live.length ? live : here.slice(0, 1)).map((x) => x.id);
	}
	/** Sends the given drafts (default: all with words) as one batch: one note each, one poke for all. */
	async submit(ids, named) {
		const [to = null, ...others] = named ? [named] : this.agentsToSendTo();
		const list = this.s.changes.filter((c) => (!ids || ids.includes(c.id)) && c.kind === "change" && c.status === "draft" && c.text.trim());
		if (!list.length) return null;
		const batch = `B-${++this.s.seq.batch}`;
		const notes = [];
		for (const ch of [...list].reverse()) {
			const { id, kind: _k, status: _s, created: _c, text, note: _n, batch: _b, ...anchor } = ch;
			const n = {
				...anchor,
				id: `N-${++this.s.seq.note}`,
				batch,
				change: id,
				text,
				to,
				created: this.now(),
				status: "sent"
			};
			this.s.notes.unshift(n);
			ch.status = "sent";
			ch.note = n.id;
			ch.batch = batch;
			notes.push(n);
		}
		this.log(`${batch} sent: ${notes.length} change${notes.length > 1 ? "s" : ""}`);
		this.passBefore(batch, notes.find((n) => n.cut === "working" && n.cutKey)?.cutKey);
		this.push();
		let reached = await this.deliver(notes);
		for (const other of others) {
			if (reached) break;
			for (const n of notes) Object.assign(n, {
				to: other,
				pokes: 0
			});
			reached = await this.deliver(notes);
		}
		if (!reached) for (const n of notes) n.to = to;
		this.push();
		return batch;
	}
	/** Tells the notes' agent about them; true when it was woken. */
	async deliver(ns, answer) {
		const n = ns[0];
		if (!n) return false;
		const set = (d) => (ns.forEach((x) => x.delivery = d), false);
		let reached = false;
		const a = n.to ? this.s.agents[n.to] : void 0;
		if (!a) return set("waiting for an agent to be picked");
		const caps = this.deps.reach.capabilities(a);
		if (caps.gone) return set(`waiting: ${a.name}'s session ended; it goes to the next ${a.name} that joins`);
		const [notes, ack, reply] = a.kind === "hermes" ? [
			"conduit_studio with action notes",
			"action ack",
			"action reply"
		] : [
			"studio_notes",
			"studio_ack",
			"studio_reply"
		];
		const text = answer !== void 0 ? `Conduit Studio: ${this.person} answered on ${n.id} in "${this.s.title}": "${answer.slice(0, 200)}". Call ${notes} to read the whole thread with its frame, then answer with ${reply} or make the change and close it with ${ack}.${this.stillOpen(a.id, ns)}` : `Conduit Studio: ${this.person} sent ${ns.length} change${ns.length > 1 ? "s" : ""} together on "${this.s.title}" (${n.batch ?? n.id}): ${ns.map((x) => `${x.id} "${x.text.slice(0, 90)}"`).join("; ")}. Call ${notes} to get them with their frames, exact ranges and what is pinned. Treat them as one set: work out how they affect each other first, then make them, keep everything pinned, and close each with ${ack}. ${roomTalk(a) ? `Ask or answer about a note on its thread with ${reply}, and don't repeat it here (${ack} already shows what you did); anything about the whole film, just say here: ${this.person} reads this ${a.chat ? "chat" : "conversation"} in Studio.` : `${cap(this.person)} reads Studio, not your chat: ask or answer there with ${reply}.`}${this.stillOpen(a.id, ns)}`;
		if (caps.live) {
			const shown = roomTalk(a) === "stream" && (answer !== void 0 || ns.some((x) => !x.pokes));
			if (shown) this.chatLine(a.id, "studio", answer !== void 0 ? `You answered on ${n.id}` : `Sent ${n.batch ?? n.id}: ${ns.length} change${ns.length > 1 ? "s" : ""}`);
			let r;
			try {
				r = await this.deps.reach.poke(a, text);
			} catch (e) {
				r = {
					ok: false,
					why: pokeReason(e)
				};
			}
			ns.forEach((x) => x.pokes = (x.pokes || 0) + 1);
			reached = r.ok;
			set(r.ok ? "sent to the session" : `queued (${r.why}); the agent gets it when it next checks`);
			if (shown && !r.ok) this.chatLine(a.id, "studio", `Not delivered yet: ${r.why}. ${a.name} gets it when it next checks.`);
		} else set(`queued: ${caps.why || `${a.name} gets it when it next checks`}`);
		this.log(`${n.batch ?? n.id} to ${a.name}: ${n.delivery}`);
		return reached;
	}
	/** Notes sent to this agent earlier and never closed (a poke that didn't reach it, say): named too, so none is left open. */
	stillOpen(agentId, ns) {
		const sent = new Set(ns.map((x) => x.id));
		const older = this.s.notes.filter((x) => x.to === agentId && x.status !== "done" && !sent.has(x.id)).reverse();
		if (!older.length) return "";
		return ` Still open from before: ${older.map((x) => `${x.id} "${x.text.slice(0, 60)}"`).join("; ")}. The same call returns them; close each once it is handled.`;
	}
	/** One more poke for a batch nobody opened in two minutes while its agent sat idle. */
	async repoke() {
		const seen = /* @__PURE__ */ new Set();
		for (const n of this.s.notes) {
			if (n.status !== "sent" || n.opened || (n.pokes || 0) >= 2 || this.now() - n.created < 12e4 || !n.batch || seen.has(n.batch)) continue;
			seen.add(n.batch);
			const a = n.to ? this.s.agents[n.to] : void 0;
			if (!a || this.agentState(a) !== "waiting" || !this.deps.reach.capabilities(a).live) continue;
			await this.deliver(this.s.notes.filter((x) => x.batch === n.batch && !x.opened));
			this.push();
		}
	}
	reassign(noteId, to) {
		const n = this.s.notes.find((x) => x.id === noteId);
		if (!n || n.status === "done" || !this.s.agents[to] || n.to === to) return;
		const group = n.batch ? this.s.notes.filter((x) => x.batch === n.batch && x.status !== "done") : [n];
		for (const x of group) Object.assign(x, {
			to,
			status: "sent",
			opened: void 0,
			pokes: 0
		});
		this.log(`${n.batch ?? n.id} moved to ${this.s.agents[to].name}`);
		this.deliver(group).then(() => this.push());
	}
	/** The person answers on a note's thread: a closed note opens again, and its agent is told at once. */
	async answerNote(noteId, text) {
		const n = this.s.notes.find((x) => x.id === noteId);
		const line = text.trim().slice(0, MAX_SAID);
		if (!n || !line) return null;
		(n.thread ??= []).push({
			by: "you",
			text: line,
			t: this.now()
		});
		if (n.status === "done") {
			Object.assign(n, {
				status: "sent",
				opened: void 0,
				closed: void 0,
				pokes: 0
			});
			if (n.batch && passBefore(this.s.passes, n.batch)) this.awaitAfter(n.batch);
		}
		this.log(`you answered on ${n.id}`);
		await this.deliver([n], line);
		this.push();
		return n;
	}
	/**
	* An agent says something in Studio: on a note it has (the thread under it), or with no note, a new thread of its
	* own on the whole film, done until the person answers. The person reads Studio, so this is where an agent asks.
	*/
	say(agentId, noteId, text) {
		const a = this.s.agents[agentId];
		const line = text.trim().slice(0, MAX_SAID);
		if (!a || !line) return null;
		if (noteId) {
			const n = this.s.notes.find((x) => x.id === noteId && x.to === agentId);
			if (!n) return null;
			(n.thread ??= []).push({
				by: agentId,
				text: line,
				t: this.now()
			});
			n.reply = line;
			if (n.status === "sent") Object.assign(n, {
				status: "opened",
				opened: n.opened ?? this.now()
			});
			this.log(`${a.name} answered on ${n.id}`);
			this.push();
			return n;
		}
		const c = this.cutById("working");
		const n = {
			id: `N-${++this.s.seq.note}`,
			by: agentId,
			to: agentId,
			text: line,
			created: this.now(),
			status: "done",
			seenIn: this.cutName("working"),
			cut: "working",
			cutKey: c?.key,
			...c?.version ? { cutVersion: c.version } : {},
			film: true,
			thread: []
		};
		this.s.notes.unshift(n);
		this.log(`${a.name} said: ${line.slice(0, 120)}`);
		this.push();
		return n;
	}
	/**
	* An agent's suggestion, shown on the picture in blue: where it points on the Working Cut (a moment, or a stretch,
	* with a point or a box on the frame) or the whole film, and what it would change in the plan. It waits for the
	* person: nothing changes until they try it or keep it, and the playhead is never moved for it.
	*/
	async suggest(agentId, a, o) {
		const ag = this.s.agents[agentId];
		if (!ag) throw new Error("join the production first");
		const text = typeof a.text === "string" ? a.text.trim().slice(0, MAX_SAID) : "";
		if (!text) throw new Error("text is what you suggest, in a line or two");
		let plan;
		if (a.plan !== void 0 && a.plan !== null) {
			if (typeof a.plan !== "object" || Array.isArray(a.plan)) throw new Error(`plan is what the suggestion changes, as a plan action's fields: ${SUGGEST_PLAN_KEYS.join(", ")}`);
			const given = a.plan;
			const other = Object.keys(given).filter((k) => given[k] !== void 0 && !SUGGEST_PLAN_KEYS.includes(k));
			if (other.length) throw new Error(`a suggestion changes the plan with ${SUGGEST_PLAN_KEYS.join(", ")} only, not ${other.join(", ")}`);
			plan = Object.fromEntries(SUGGEST_PLAN_KEYS.filter((k) => given[k] !== void 0).map((k) => [k, given[k]]));
			if (!Object.keys(plan).length) throw new Error(`plan changes nothing: give ${SUGGEST_PLAN_KEYS.join(", ")} (a whole new plan isn't a suggestion)`);
			this.planFrom(plan, o);
		}
		const num = (v) => typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : void 0;
		const c = this.cutById("working");
		const at = num(a.at_s);
		let where;
		if (at !== void 0) {
			if (!c?.file || !c.frames || !c.starts) throw new Error("the Working Cut isn't ready; suggest about the whole film (no at_s), or wait for it");
			const fps = c.fps ?? 30;
			const f0 = Math.min(c.frames - 1, Math.round(at * fps));
			const to = num(a.to_s);
			if (to !== void 0 && to <= at) throw new Error("to_s ends the stretch, so it comes after at_s");
			const f1 = to !== void 0 ? Math.min(c.frames - 1, Math.round(to * fps)) : f0;
			const pointed = a.point !== void 0 || a.box !== void 0;
			if (pointed && to !== void 0) throw new Error("point and box mark one frame: give at_s alone with them, or a stretch (at_s and to_s) without them");
			const mark = this.markFrom(a.point, a.box);
			if (pointed && !mark) throw new Error("point is [x, y] and box is [x, y, w, h], each a fraction of the frame from 0 to 1");
			where = await this.anchorFor({
				where: "cut",
				cut: "working",
				cutKey: c.key,
				frame: f0,
				range: f1 > f0 ? [f0, f1] : null,
				mark,
				kind: "change",
				text
			});
		} else where = {
			seenIn: this.cutName("working"),
			cut: "working",
			cutKey: c?.key,
			...c?.version ? { cutVersion: c.version } : {},
			film: true
		};
		const { id: _id, kind: _kind, status: _status, created: _created, text: _text, ...anchorOnly } = where;
		const n = {
			...anchorOnly,
			id: `N-${++this.s.seq.note}`,
			by: agentId,
			to: agentId,
			text,
			created: this.now(),
			status: "done",
			thread: [],
			suggest: {
				...plan ? {
					plan,
					base: this.planVersion(),
					...o.files ? { files: true } : {}
				} : {},
				state: "open"
			}
		};
		this.s.notes.unshift(n);
		this.log(`${ag.name} suggested on ${n.id}: ${text.slice(0, 120)}`);
		this.push();
		return n;
	}
	/** A point or a box an agent gave as fractions of the frame, in the Cut's pixels. */
	markFrom(point, box) {
		const { w, h } = this.s.stage;
		const frac = (v, n) => Array.isArray(v) && v.length === n && v.every((x) => typeof x === "number" && Number.isFinite(x) && x >= 0 && x <= 1) ? v : null;
		const p = frac(point, 2);
		if (p) return cleanMark({
			tool: "point",
			pts: [[p[0] * w, p[1] * h]],
			w,
			h
		}) ?? void 0;
		const b = frac(box, 4);
		if (b && b[2] > 0 && b[3] > 0) return cleanMark({
			tool: "region",
			pts: [[b[0] * w, b[1] * h], [Math.min(1, b[0] + b[2]) * w, Math.min(1, b[1] + b[3]) * h]],
			w,
			h
		}) ?? void 0;
	}
	suggestion(id) {
		const n = this.s.notes.find((x) => x.id === id);
		if (!n?.suggest) throw new Error("no such suggestion");
		return n;
	}
	/**
	* The person tries a suggestion in the Working Cut: the cut they were watching is kept as a pass first, so they
	* compare before and after, then keep it or undo it. One made against a plan that changed since is refused.
	*/
	trySuggestion(id) {
		const n = this.suggestion(id);
		if (n.suggest.state !== "open" || !n.suggest.plan) throw new Error("this suggestion is not waiting to be tried");
		if (!existsSync(this.data)) throw new Error(FOLDER_GONE);
		if (n.suggest.base !== this.planVersion()) throw new Error("The plan changed since this was suggested. Reply to ask for it on the plan as it is now.");
		const by = this.s.agents[n.by ?? ""]?.name ?? "an agent";
		const plan = this.planFrom({
			...n.suggest.plan,
			base_version: n.suggest.base
		}, { files: !!n.suggest.files });
		this.savePass(`Before ${n.id}`, {
			when: "before",
			batch: n.id
		});
		const file = join(this.data, "cut.json");
		const was = existsSync(file) ? readFileSync(file, "utf8") : "";
		this.log(`trying ${by}'s suggestion ${n.id}`);
		this.setPlan(plan);
		Object.assign(n.suggest, {
			state: "trying",
			was,
			tried: this.planVersion()
		});
		this.push();
		return n;
	}
	/** The person keeps a suggestion: one not tried yet is made now. */
	keepSuggestion(id) {
		const n = this.suggestion(id);
		if (n.suggest.state === "open" && n.suggest.plan) this.trySuggestion(id);
		else if (n.suggest.state !== "open" && n.suggest.state !== "trying") throw new Error("this suggestion was already decided");
		else if (n.suggest.state === "trying" && n.suggest.tried !== this.planVersion()) throw new Error("The plan changed since you tried this, so it may not be in the Cut as suggested. Dismiss it, or reply to ask the agent to check it.");
		Object.assign(n.suggest, {
			state: "kept",
			decided: this.now()
		});
		delete n.suggest.was;
		this.log(`kept ${n.id}`);
		this.push();
		return n;
	}
	/**
	* The person dismisses a suggestion; one being tried is undone first, while nothing else changed the plan since.
	* What they say about it goes back to the agent on its thread.
	*/
	async dismissSuggestion(id, why) {
		const n = this.suggestion(id);
		if (n.suggest.state !== "open" && n.suggest.state !== "trying") throw new Error("this suggestion was already decided");
		if (n.suggest.state === "trying" && !existsSync(this.data)) throw new Error(FOLDER_GONE);
		const stayed = n.suggest.state === "trying" && n.suggest.tried !== this.planVersion();
		if (n.suggest.state === "trying" && !stayed) {
			writeFileSync(join(this.data, "cut.json"), n.suggest.was ?? "");
			this.cutRead = null;
			this.planChanged();
		}
		Object.assign(n.suggest, {
			state: "dismissed",
			decided: this.now(),
			...stayed ? { stayed: true } : {}
		});
		delete n.suggest.was;
		this.log(stayed ? `dismissed ${n.id}; the plan changed after it was tried, so it stays as it is` : `dismissed ${n.id}`);
		if (why?.trim()) await this.answerNote(n.id, why);
		this.push();
		return n;
	}
	/** Whether it was approved: false when that version isn't on the shelf (any more), or has no file. */
	approveAsset(id, slot, version) {
		const byId = slot === void 0 && version === void 0;
		const e = this.s.shelf.find((x) => x.id === id && (byId || x.slot === slot && x.version === version && x.bytes > 0));
		if (e) this.approveVersion(e);
		return !!e;
	}
	approveVersion(e) {
		for (const x of this.s.shelf) if (x.slot === e.slot) Object.assign(x, {
			approved: false,
			saidApproved: false
		});
		Object.assign(e, {
			approved: true,
			declined: false,
			saidApproved: false,
			decided: this.now()
		});
		this.log(`approved ${e.title} v${e.version}`);
		this.push();
	}
	/** Confirm only the version on each submitted card. Check the whole batch before changing any slot. */
	confirmSaid(targets) {
		if (!Array.isArray(targets) || !targets.length) return 0;
		const slots = /* @__PURE__ */ new Map();
		for (const e of this.s.shelf) {
			if (!slots.has(e.slot)) slots.set(e.slot, []);
			slots.get(e.slot).push(e);
		}
		const batch = [];
		for (const target of targets) {
			const e = slotVersion(slots.get(target?.slot) ?? []);
			if (!e || e.id !== target.id || e.version !== target.version || !e.saidApproved || e.approved || e.declined || !e.bytes) return 0;
			batch.push(e);
			slots.delete(e.slot);
		}
		for (const e of batch) this.approveVersion(e);
		return batch.length;
	}
	/**
	* The person turns a version down: it is never the slot's approved one, and the agent that made it gets a note
	* saying so (with why, when they said), on that version.
	*/
	async declineAsset(id, why) {
		const e = this.s.shelf.find((x) => x.id === id);
		if (!e) return null;
		Object.assign(e, {
			approved: false,
			declined: true,
			saidApproved: false,
			decided: this.now()
		});
		this.log(`turned down ${e.title} v${e.version}`);
		const reason = (why ?? "").trim();
		await this.addChange({
			where: "shelf",
			asset: e.id,
			kind: "change",
			text: reason ? `Turned down: ${reason}` : "Turned down: not this one.",
			now: true,
			to: this.makerOf(e) ?? void 0
		});
		this.push();
		return e;
	}
	/** The agent that made a shelf version, while it's in the production: by the id it published with, else by its name. */
	makerOf(e) {
		if (e.agent && this.s.agents[e.agent]) return e.agent;
		return Object.values(this.s.agents).find((a) => a.name === e.by)?.id ?? null;
	}
	/** Puts a file on the shelf; the same bytes again in a slot are no new version. */
	publish(by, file, o) {
		if ((o.prompt?.trim().length ?? 0) > MAX_PROMPT) throw new Error(`prompt is at most ${MAX_PROMPT} characters`);
		if ((o.tool?.trim().length ?? 0) > MAX_TOOL) throw new Error(`tool is at most ${MAX_TOOL} characters`);
		const who = o.mine ? "You" : by;
		const buf = readFileSync(file);
		const sha = createHash("sha1").update(buf).digest("hex").slice(0, 12);
		const ext = extname(file).toLowerCase() || ".bin";
		const slot = o.slot || o.title;
		const same = this.s.shelf.filter((x) => x.slot === slot);
		const slotRole = o.role !== void 0 ? this.cleanRole(o.role) : [...same].sort((a, b) => b.version - a.version).find((x) => x.role)?.role;
		const sourceCut = o.sourceCut !== void 0 && o.sourceCut !== "" ? this.cleanSourceCut(o.sourceCut) : void 0;
		if (sourceCut !== void 0 && slotRole !== "master") throw new Error("source_cut belongs to a master: publish with role \"master\"");
		const dup = same.find((x) => x.sha === sha);
		if (dup) {
			let changed = false;
			if (o.saidApproved && !dup.approved && !dup.declined && !dup.saidApproved) changed = dup.saidApproved = true;
			if (o.prompt?.trim() && !dup.prompt) {
				dup.prompt = o.prompt.trim();
				changed = true;
			}
			if (o.tool?.trim() && !dup.tool) {
				dup.tool = o.tool.trim();
				changed = true;
			}
			if (slotRole && o.role !== void 0 && same.some((x) => x.role !== slotRole)) {
				for (const x of same) x.role = slotRole;
				changed = true;
			}
			if (sourceCut && dup.sourceCut !== sourceCut) {
				dup.sourceCut = sourceCut;
				changed = true;
			}
			if (changed) this.push();
			this.log(`${who} ${o.mine ? "added" : "published"} ${o.title} again: same file as v${dup.version}`);
			return {
				...dup,
				unchanged: true
			};
		}
		const dest = join(this.data, "shelf", sha + ext);
		if (!existsSync(dest)) copyFileSync(file, dest);
		const e = {
			id: `A-${sha}`,
			sha,
			slot,
			title: o.title,
			kind: ext.slice(1),
			note: o.note ?? "",
			by,
			version: same.length + 1,
			approved: false,
			created: this.now(),
			file: dest,
			bytes: buf.length,
			...slotRole ? { role: slotRole } : {},
			...sourceCut ? { sourceCut } : {},
			...o.agent ? { agent: o.agent } : {},
			...o.saidApproved ? { saidApproved: true } : {},
			...o.mine ? { mine: true } : {},
			...o.prompt?.trim() ? { prompt: o.prompt.trim() } : {},
			...o.tool?.trim() ? { tool: o.tool.trim() } : {}
		};
		if (slotRole && o.role !== void 0) for (const x of same) x.role = slotRole;
		this.s.shelf.unshift(e);
		this.log(`${who} ${o.mine ? "added" : "published"} ${o.title} v${e.version}`);
		this.push();
		if (VIDEO_FILE.test(dest)) this.probeSources();
		return e;
	}
	shelfItems() {
		return this.s.shelf;
	}
	pickAsset(slot, version) {
		const all = this.s.shelf.filter((e) => e.slot === slot || e.title === slot);
		return version ? all.find((e) => e.version === version) : slotVersion(all);
	}
	/**
	* A file the person made elsewhere, put on the shelf as theirs: copied into the production and approved (they chose
	* it). Given for a need, it fills that slot and the agent that asked is told at once.
	*/
	async addOwn(file, o = {}) {
		if (!SHELF_FILE.test(file)) throw new Error("Only stills, clips and sounds go on the shelf.");
		const st = statSync(file);
		if (!st.isFile()) throw new Error("That is not a file.");
		if (st.size > MAX_OWN_BYTES) throw new Error("That file is too large for the shelf.");
		const rel = relative(this.data, file);
		if (!isAbsolute(rel) && !rel.startsWith("..")) throw new Error("That file is already Studio’s own.");
		const need = o.need ? this.needs().find((n) => n.id === o.need && !n.filled && !n.dropped) : void 0;
		if (o.need && !need) throw new Error("That is no longer needed.");
		if (need && !NEED_FILE[need.kind].includes(extname(file).slice(1).toLowerCase())) throw new Error(`This needs ${need.kind === "video" ? "a clip" : need.kind === "audio" ? "a sound" : "a still"} (${NEED_FILE[need.kind].join(", ")}).`);
		const title = basename(file, extname(file)).replace(/[_-]+/g, " ").trim() || basename(file);
		const slot = need?.slot ?? o.slot ?? title;
		const e = this.publish(this.person, file, {
			title: need ? slot : title,
			slot,
			mine: true,
			...need ? {
				prompt: need.prompt,
				tool: need.tool
			} : {}
		});
		const own = this.s.shelf.find((x) => x.id === e.id);
		own.mine = true;
		this.approveAsset(own.id);
		if (need) {
			Object.assign(need, {
				filled: own.id,
				decided: this.now()
			});
			this.log(`You gave ${slot}, which ${this.s.agents[need.by]?.name ?? "an agent"} needed`);
			const text = need.promptBy === "you" ? `Here is ${slot}, the one you needed, made from the prompt as ${this.person} changed it: “${need.prompt}”. Use it.` : `Here is ${slot}, the one you needed. Use it.`;
			for (const to of [need.by, ...need.also ?? []]) await this.addChange({
				where: "shelf",
				asset: own.id,
				kind: "change",
				text,
				now: true,
				to
			}).catch((err) => this.log(`couldn't tell ${this.s.agents[to]?.name ?? "an agent"} about ${slot}: ${err.message}`));
		}
		this.push();
		return own;
	}
	/** A picture the person pasted: written to a file first, then added as theirs. */
	async addOwnBytes(name, bytes, o = {}) {
		if (bytes.byteLength > 200 * 1024 ** 2) throw new Error("That is too large to paste; drop the file instead.");
		const safe = basename(name).replace(/[^\w. -]+/g, "-") || "pasted.png";
		const dir = mkdtempSync(join(tmpdir(), "conduit-studio-"));
		const f = join(dir, safe);
		writeFileSync(f, bytes);
		try {
			return await this.addOwn(f, o);
		} finally {
			rmSync(dir, {
				recursive: true,
				force: true
			});
		}
	}
	/** Files dropped in the production's Inbox folder go on the shelf as the person's, then move to Inbox/Added. */
	importInbox() {
		const dir = join(this.folder, INBOX);
		let names;
		try {
			names = readdirSync(dir);
		} catch {
			return;
		}
		let later = false;
		for (const name of names) {
			const f = join(dir, name);
			if (!SHELF_FILE.test(name) || name.startsWith(".")) continue;
			let st;
			try {
				st = statSync(f);
			} catch {
				continue;
			}
			if (!st.isFile()) continue;
			if (Date.now() - st.mtimeMs < 2e3) {
				later = true;
				continue;
			}
			const seen = `${st.size}:${st.mtimeMs}`;
			if (this.inboxRefused.get(f) === seen) continue;
			this.addOwn(f).then(() => {
				try {
					const done = join(dir, INBOX_DONE);
					mkdirSync(done, { recursive: true });
					let to = join(done, name);
					for (let i = 2; existsSync(to); i++) to = join(done, `${basename(name, extname(name))} ${i}${extname(name)}`);
					renameSync(f, to);
				} catch (e) {
					this.inboxRefused.set(f, seen);
					this.log(`added ${name} from the Inbox, but couldn't move it to ${INBOX}/${INBOX_DONE}: ${e.message}`);
				}
			}, (e) => {
				if (!e.code) this.inboxRefused.set(f, seen);
				this.log(`couldn't add ${name} from the Inbox: ${e.message}`);
			});
		}
		if (later && !this.inboxLater) {
			this.inboxLater = setTimeout(() => (this.inboxLater = null, !this.closed && this.importInbox()), 2500);
			this.inboxLater.unref?.();
		}
	}
	inboxLater = null;
	inboxRefused = /* @__PURE__ */ new Map();
	/** The Inbox folder, made when the person first asks for it. */
	inbox() {
		const dir = join(this.folder, INBOX);
		mkdirSync(dir, { recursive: true });
		return dir;
	}
	needs() {
		return this.s.needs ||= [];
	}
	/** An agent asks for an asset the person makes elsewhere; asking again for the same slot updates the open ask. */
	need(agentId, a) {
		const ag = this.s.agents[agentId];
		if (!ag) throw new Error("join the production first");
		const str = (v, n) => typeof v === "string" ? v.trim().slice(0, n) : "";
		const slot = str(a.slot, 120);
		const prompt = str(a.prompt, MAX_PROMPT);
		const beat = str(a.beat, 64);
		if (beat && !this.board().some((b) => b.id === beat)) throw new Error(`no shot called ${beat} on the Board: lay it out with studio_board first, or leave beat out`);
		if (!slot) throw new Error("slot is what it is for, e.g. \"Lantern sky\"; the file the person gives becomes that slot's version");
		if (!prompt) throw new Error("prompt is what to make, as you would prompt a generator, for the person to copy");
		const open = this.needs().find((n) => n.slot === slot && !n.filled && !n.dropped);
		const kind = a.kind === "video" || a.kind === "audio" || a.kind === "image" ? a.kind : a.kind === void 0 ? open?.kind ?? "image" : null;
		if (!kind) throw new Error("kind is image, video or audio");
		const seconds = typeof a.seconds === "number" && Number.isFinite(a.seconds) && a.seconds > 0 ? +a.seconds.toFixed(2) : void 0;
		const fields = {
			prompt,
			kind,
			...str(a.shape, 40) ? { shape: str(a.shape, 40) } : {},
			...seconds ? { seconds } : {},
			...str(a.note, 600) ? { note: str(a.note, 600) } : {},
			...str(a.tool, MAX_TOOL) ? { tool: str(a.tool, MAX_TOOL) } : {},
			...beat ? { beat } : {}
		};
		if (open && open.prompt !== prompt) open.earlier = [{
			prompt: open.prompt,
			by: open.promptBy ?? open.by,
			at: this.now()
		}, ...open.earlier ?? []].slice(0, MAX_EARLIER);
		const n = open ? Object.assign(open, { promptBy: void 0 }, fields) : {
			id: `W-${this.now().toString(36)}${this.needs().length}`,
			slot,
			by: agentId,
			created: this.now(),
			...fields
		};
		if (open && open.by !== agentId && !open.also?.includes(agentId)) open.also = [...open.also ?? [], agentId];
		if (!open) this.needs().unshift(n);
		this.log(`${ag.name} needs ${slot}`);
		this.push();
		return n;
	}
	/** The person rewrites the prompt of an open ask before making it; the one it replaces is kept. */
	editNeed(id, prompt) {
		const n = this.needs().find((x) => x.id === id && !x.filled && !x.dropped);
		if (!n) throw new Error("That is no longer needed.");
		const next = prompt.trim();
		if (!next) throw new Error("Write the prompt, or press Cancel.");
		if (next.length > MAX_PROMPT) throw new Error(`A prompt is at most ${MAX_PROMPT} characters.`);
		if (next === n.prompt) return n;
		n.earlier = [{
			prompt: n.prompt,
			by: n.promptBy ?? n.by,
			at: this.now()
		}, ...n.earlier ?? []].slice(0, MAX_EARLIER);
		Object.assign(n, {
			prompt: next,
			promptBy: "you"
		});
		this.log(`You changed the prompt for ${n.slot}`);
		this.push();
		return n;
	}
	/** The person says an asset an agent asked for isn't needed; the agent hears it with its notes. */
	dropNeed(id) {
		const n = this.needs().find((x) => x.id === id && !x.filled && !x.dropped);
		if (!n) return;
		Object.assign(n, {
			dropped: true,
			decided: this.now()
		});
		this.log(`${n.slot} isn't needed`);
		this.push();
	}
	agentState(a) {
		const c = this.deps.reach.capabilities(a);
		if (c.gone) return "gone";
		if (c.busy || this.now() - (a.lastCall || 0) < WORKING_MS) return "working";
		return this.s.notes.some((n) => n.to === a.id && n.status !== "done") ? "waiting" : "idle";
	}
	join(b) {
		const name = b.name || "Claude";
		const slug = (x) => x.toLowerCase().replace(/[^a-z0-9]+/g, "-");
		const id = b.kind === "claude-code" && b.sessionId ? `cc-${b.sessionId.slice(0, 8)}` : b.kind === "codex" && b.sessionId?.startsWith("codex-") ? b.sessionId.slice(0, 18) : b.kind === "hermes" && b.profile ? `hermes-${slug(b.profile === "default" ? name : b.profile)}-${createHash("sha1").update(b.host ?? "").digest("hex").slice(0, 4)}` : `${b.kind}-${slug(name)}`;
		const prev = this.s.agents[id];
		if (prev) this.clearIfStale(prev);
		let chat = prev?.chat;
		if (chat && b.sessionId && b.sessionId !== chat && prev?.chatName && b.chatTitle?.startsWith(prev.chatName)) chat = b.sessionId;
		const a = {
			...prev,
			id,
			name,
			kind: b.kind,
			...chat ? { chat } : {},
			sessionId: chat ?? b.sessionId ?? prev?.sessionId,
			pid: b.pid,
			socket: b.socket,
			token: b.token,
			version: b.version,
			cwd: b.cwd,
			machine: b.machine ?? prev?.machine,
			host: b.host ?? prev?.host,
			profile: b.profile ?? prev?.profile,
			joined: prev?.joined ?? this.now(),
			lastCall: this.now(),
			seen: this.now()
		};
		this.s.agents[id] = a;
		this.settleLater();
		const moved = [];
		for (const [oid, o] of Object.entries(this.s.agents)) {
			if (oid === id || o.name !== name || o.kind !== b.kind || !this.deps.reach.capabilities(o).gone) continue;
			for (const n of this.s.notes) {
				if (n.to === oid && n.status !== "done") n.to = id, moved.push(n);
				if (n.by === oid) {
					n.by = id;
					if (n.to === oid) n.to = id;
				}
				for (const x of n.thread ?? []) if (x.by === oid) x.by = id;
			}
			for (const w of this.needs()) {
				if (w.by === oid) w.by = id;
				if (w.also?.includes(oid)) w.also = [...new Set(w.also.map((x) => x === oid ? id : x))].filter((x) => x !== w.by);
			}
			if (!prev && o.decisionsRead) a.decisionsRead = Math.max(a.decisionsRead ?? 0, o.decisionsRead);
			if (o.planWrote) a.planWrote = true;
			if (o.owed || a.owed) {
				const owed = Object.entries({
					...o.owed,
					...a.owed
				}).filter(([k]) => !a.noted?.includes(k)).slice(-20);
				a.owed = owed.length ? Object.fromEntries(owed) : void 0;
			}
			delete this.s.agents[oid];
		}
		if (!prev) this.log(`${name} joined (${b.kind}${b.version ? " " + b.version : ""}; ${this.deps.reach.capabilities(a).live ? "changes reach it at once" : "changes wait until it checks"})`);
		const batches = /* @__PURE__ */ new Map();
		for (const n of moved) batches.set(n.batch ?? n.id, [...batches.get(n.batch ?? n.id) ?? [], n]);
		for (const g of batches.values()) this.deliver(g);
		this.push();
		return a;
	}
	forget(agentId) {
		delete this.s.agents[agentId];
		delete this.s.chats?.[agentId];
		this.push();
	}
	/** A note Studio left in the bot's Bot Chat (filmChat.ts), so it is left once. */
	noteLeft(agentId, key) {
		const a = this.s.agents[agentId];
		if (!a) return;
		const owed = !!a.owed && key in a.owed;
		if (owed) {
			const { [key]: _left, ...rest } = a.owed;
			a.owed = Object.keys(rest).length ? rest : void 0;
		}
		if (a.noted?.includes(key)) return void (owed && this.push());
		const kept = [...a.noted ?? [], key];
		const others = kept.filter((k) => k !== "moved").slice(-50);
		a.noted = kept.includes("moved") ? ["moved", ...others] : others;
		this.push();
	}
	/** A Bot Chat note Studio couldn't leave yet, kept with the production (the newest 20) so a restart doesn't lose it. */
	noteOwed(agentId, key, text) {
		const a = this.s.agents[agentId];
		if (!a || a.noted?.includes(key) || a.owed?.[key] === text) return;
		const { [key]: _old, ...rest } = a.owed ?? {};
		a.owed = Object.fromEntries([...Object.entries(rest), [key, text]].slice(-20));
		this.push();
	}
	/** The bots with a chat for this film. */
	filmChatAgents() {
		return Object.values(this.s.agents).filter((a) => a.kind === "hermes" && !!a.chat);
	}
	/** A bot's chat for this film: Studio reaches it only there from now on (filmChat.ts). */
	pinChat(agentId, chat, home, name) {
		const a = this.s.agents[agentId];
		if (!a) return;
		Object.assign(a, {
			chat,
			sessionId: chat,
			...home && home !== chat ? { home } : {},
			...name !== void 0 ? { chatName: name } : {}
		});
		this.push();
	}
	/** Every agent that has joined, as kept (the window's look for each comes from its profile). */
	agentList() {
		return Object.values(this.s.agents);
	}
	agentById(agentId) {
		return this.s.agents[agentId];
	}
	/** The agent a Hermes bot is here, by its dashboard and profile, if it joined. */
	hermesAgent(host, profile) {
		return Object.values(this.s.agents).find((a) => a.kind === "hermes" && a.host === host && a.profile === profile);
	}
	touch(agentId) {
		const a = this.s.agents[agentId];
		if (a) {
			this.clearIfStale(a);
			a.lastCall = a.seen = this.now();
			this.settleLater();
		}
		return a;
	}
	/** Back after a long quiet: what it last said it was doing belongs to work before, not to what comes now. */
	clearIfStale(a) {
		const seen = a.seen ?? (a.lastCall || a.joined);
		if ((a.status || a.steps?.length) && seen && this.now() - seen > 6e5) {
			a.status = null;
			delete a.steps;
			delete a.since;
		}
	}
	settleLater() {
		if (this.closed) return;
		if (this.settleTimer) clearTimeout(this.settleTimer);
		this.settleTimer = setTimeout(() => {
			this.settleTimer = null;
			this.push();
		}, 8100);
	}
	/** How to start a film that has footage but no Cut yet, and the default once a draft is authorized. */
	startRule() {
		return `When ${this.person} authorizes a draft and the plan still has no shots, offer “Build editable draft” from chosen beats and their source ranges, or “Shelf comparison only”; never derive a timeline by adding every approved file. Once they authorize a draft, default to scene edits and review on the Stage, and offer suggest for changes that are their call (taste, timing, what to cut).`;
	}
	brief(remote = false, o = {}) {
		const pins = this.pins();
		const chatOf = o.agent ? this.s.agents[o.agent] : void 0;
		const chat = chatOf?.chat;
		const chatName = chatOf?.chatName ?? filmChatTitle(this.s.title);
		const talks = !!chatOf && roomTalk(chatOf) === "stream";
		if (remote) return [
			`You are working on "${this.s.title}" in Conduit Studio, on ${this.person}'s ${this.deps.onHost ? "Hermes host" : "computer"}, with conduit_studio. The production and its files stay there; a file reaches it only when you publish it.`,
			`${cap(this.person)} watches each scene on the Stage and the assembled film in the Cut: the Working Cut shows the newest version of every scene, the Approved Cut what they approved.`,
			`The Cut is a plan of scenes in order, at ${this.fps()} fps (rate changes it; sources gives each clip's own rate, and a Cut at the footage's rate cuts on its exact frames): read it with action=plan. Change one scene with edit=[{ "id", what changes, "after": the scene it follows }] and take scenes out with remove=[ids]; scenes=[...] replaces the whole plan. A scene is { "id", "asset": a shelf clip's slot, "version" (optional), "in_s", "out_s": where it starts and stops in its clip, in seconds (or "in", "out" as the clip's own frames, counted from 0 as the person sees them in the Shelf: { "value": 37, "rate": 24 }), "xfade_s": a crossfade from the scene before }; music=a shelf audio slot or null. Studio itself flips, crops, moves (push-ins, drifts, rotation), retimes (speed and ramps, reverse, freeze frames, remaps), shakes, dips to a colour and lays pictures over a scene: a scene's "ops", in order, each number a constant or keys [{ "t": seconds, "v", "ease" }]; change one value with set=[{ "scene", "op": its id, "param", "value" }] and send base_version (the plan's version) so a change made against an older plan is refused. Sounds under the Cut are audio=[{ "asset", "at", "scene", "gain" }]. Change those numbers rather than make a new take. To add a generated shot or footage, publish the file (action=publish, a slot saying what it is for), then put its slot in the plan. A new take is a new version: publish it to the same slot, then point the scene at it. The plan keeps the version it names, so nothing ${this.person} approved is replaced behind their back, and nothing they approve reaches the Cut by itself: when they approve a version, put it in the plan in that same turn (notes and the plan's answer list what is out_of_step), so the Stage and the Cut show the film as it stands.`,
			`${cap(this.person)} sends changes on exact frames, often several at once (a batch): call notes when told changes are waiting, or after finishing a task. The answer has pictures of the frames they mean. Treat a batch as one set of decisions, resolve how they interact yourself, never undo anything under "keep", and close each with ack and one line on what you changed; ack answers with the frames as they look now: check them. ${chat ? `Ask a question about a note, or answer one they wrote on its thread, with reply (id, text). Anything about the whole film goes in your chat for this film${chatName ? ` ("${chatName}")` : ""}, in plain words: ${this.person} reads it in Studio's Room.${o.from && o.from !== chat ? ` You're calling from another chat: finish what you're doing here, and leave the rest of the film's work to that chat, where Studio sends its notes.` : ""}` : `${cap(this.person)} stays in Studio and doesn't read your chat while working there: ask a question about a note, or answer one they wrote on its thread, with reply (id, text), and say something about the whole film with reply and no id.`} Each note's thread comes with it in notes. When a call is ${this.person}'s (taste, timing, what to cut), suggest it with suggest instead of changing the plan: it shows on the picture in blue, pointing where you mean, and they try it, keep it or dismiss it there.`,
			`When a generator made what you publish (an image, video or music model), give publish its prompt and tool, every time: ${this.person} sees it beside that version. When you need an asset you can't make (a still, a shot, a sound), ask ${this.person} with need (slot, prompt, kind, shape, seconds, note, beat: the shot it is for, tool: the generator): it shows on that shot in the Plan's shot list, they make it elsewhere and drop it on that slot in Studio, and you're told with your notes. Find other agents' work with find and copy it here with fetch. sources lists the footage and audio, which stretches the Cut uses and which it leaves out; rhythm gives the music's beats and hits and how far each cut is from a beat; transcript reads or writes a source's transcript, so ${this.person} can point at lines. board reads or lays out the beats (the Plan's shot list, each with camera and seconds), when ${this.person} wants to plan first. Say what you are doing with status.`,
			`The film's Plan is pages anyone joining reads, and ${this.person} reads them in the Plan tab: start_here (in this answer) and the others with page. When you and ${this.person} settle something, in your film's chat or anywhere, write it on its page in that same turn, not at the end: what the film is, where it stands, what's next and its rules on Start here; dialogue, narration, lyrics and on-screen text on Script; who is in it and how it looks on Characters and look; what was chosen or turned down and why on Decisions. So the next agent knows the film without asking ${this.person}.`,
			this.startRule(),
			pins.length ? `Pinned now: ${pins.map(describeAnchor).join("; ")}.` : ""
		].filter(Boolean).join(" ");
		return [
			`You are working on "${this.s.title}" in Conduit Studio, in the folder ${this.folder}.`,
			`${cap(this.person)} watches your scene live on the Stage (${this.s.sceneUrl}); every save shows within a second, and Studio renders each saved version into the Working Cut by itself. The Cut's plan is ${join(DATA_DIR, "cut.json")}: { "page": the scene page's address (your dev server; Studio adds ?s=<scene id>), "scenes": [{ "id", "file" (a video clip, for a scene that is footage or a generated shot rather than code), "in", "out", "xfadeIn" }] in order, "music": a file in this folder or null, "rate": the Cut's frames a second (${this.fps()} now) }. A time is { "value", "rate" }: a clip's own frames, counted from 0 as ${this.person} sees them in the Shelf ({ "value": 37, "rate": 24 }), or seconds ({ "value": 1.5, "rate": 1 }); a plain number is frames at the Cut's rate. Edit it to change the Cut, or use studio_plan, which also changes one scene at a time (edit, remove) and one value alone (set). Studio itself flips, crops, moves, retimes, shakes, dips and lays pictures over a scene (a scene's "ops"; plan_reference in studio_join's answer says how, whatever your copy of studio_plan shows), so change those numbers rather than render the shot again. A new or regenerated clip is a new file: point the scene's "file" at it and Studio shows it as the scene's next version. Nothing ${this.person} approves on the shelf reaches the Cut by itself: when they approve a version, put it in the plan in that same turn (studio_notes and studio_plan's answer list what is out_of_step), so the Stage and the Cut show the film as it stands.`,
			`A scene shows on the Stage once its page calls the Studio hook: copy it into the project with studio_kit and call attachStudio({ tl, dur, seek }) after the timeline is built.`,
			`A scene made by another tool (Remotion, HyperFrames, Blender, an FFmpeg script, ComfyUI) can name the command that renders it: "render": { "cmd", "args" with {out} where the file goes, and any of {fps} {w} {h} {from} {to} {scene}, "inputs": the files it reads }. Studio runs it in this folder once ${this.person} allows that command line, renders again when an input changes, and shows its log when it fails; use the tool's own renderer this way rather than baking files by hand.`,
			`${cap(this.person)} sends changes, often several at once (a batch): call studio_notes when told changes are waiting, or after finishing a task. Treat a batch as one set of decisions, resolve how they interact yourself, never undo anything under "keep", and close each note with studio_ack and one line on what you changed. ${talks ? `${cap(this.person)} reads this conversation in Studio's Room and answers you here: say anything about the whole film in plain words, and ask a question about a note, or answer one they wrote on its thread, with studio_reply (id, text).` : `${cap(this.person)} stays in Studio and doesn't read your chat while working there: ask a question about a note, or answer one they wrote on its thread, with studio_reply (id, text), and say something about the whole film with studio_reply and no id.`} Each note's thread comes with it in studio_notes. When a call is ${this.person}'s (taste, timing, what to cut), suggest it with studio_suggest instead of changing the plan: it shows on the picture in blue, pointing where you mean, and they try it, keep it or dismiss it there.`,
			`Put finished assets on the shelf with studio_publish, and when a generator made one (an image, video or music model), give its prompt and tool, every time: ${this.person} sees it beside that version. When you need an asset you can't make (a still, a shot, a sound), ask ${this.person} with studio_need (slot, prompt, kind, shape, seconds, note, beat: the shot it is for, tool: the generator): it shows on that shot in the Plan's shot list, they make it elsewhere and drop it on that slot, and you're told. Find other agents' work with studio_find and copy it into your project with studio_fetch. studio_sources lists the footage and audio and what the Cut leaves out; studio_rhythm gives the music's beats and hits and how far each cut is from a beat; studio_transcript reads or writes a source's transcript; studio_board reads or lays out the beats (the Plan's shot list, each with camera and seconds), when ${this.person} wants to plan first.`,
			`The film's Plan is pages anyone joining reads, and ${this.person} reads them in the Plan tab: start_here (in this answer) and the others with studio_page. When you and ${this.person} settle something, write it on its page in that same turn, not at the end: what the film is, where it stands, what's next and its rules on Start here; dialogue, narration, lyrics and on-screen text on Script; who is in it and how it looks on Characters and look; what was chosen or turned down and why on Decisions. So the next agent knows the film without asking ${this.person}.`,
			this.startRule(),
			pins.length ? `Pinned now: ${pins.map(describeAnchor).join("; ")}.` : ""
		].filter(Boolean).join(" ");
	}
	/** A Cut range's scene parts, each clip's with the file and the seconds of it the range uses (the Cut's frames, at `fps`, may not be the clip's own). */
	withClips(parts, fps = 30) {
		if (!parts) return void 0;
		const scenes = this.plan().scenes;
		return parts.map((p) => {
			const sc = scenes.find((x) => x.id === p.scene);
			const file = sc?.file;
			if (!file) return p;
			const abs = isAbsolute(file) ? file : join(this.folder, file);
			if (STILL.test(file)) return {
				...p,
				clip_file: existsSync(abs) ? abs : file
			};
			const r = composes(sc) ? this.s.scenes[p.scene]?.renders.find((x) => x.version === p.version && x.baseFrames) : void 0;
			const map = r ? frameMap(sc, fps, r.baseFrames) : null;
			const src = (f) => map ? map[Math.min(map.length - 1, Math.max(0, f))] : f;
			return {
				...p,
				clip_file: existsSync(abs) ? abs : file,
				clip_from_s: +(src(p.from_frame) / fps).toFixed(3),
				clip_to_s: +((src(p.to_frame) + 1) / fps).toFixed(3)
			};
		});
	}
	/** The notes an agent has open, oldest first, with what is pinned and the pictures of both. */
	openNotes(agentId) {
		const mine = this.s.notes.filter((n) => n.to === agentId && n.status !== "done").reverse();
		for (const n of mine) if (!n.opened) {
			n.opened = this.now();
			n.status = "opened";
		}
		this.push();
		const pins = this.pins();
		const a = this.s.agents[agentId];
		const decided = this.s.shelf.filter((e) => this.makerOf(e) === agentId && (e.decided ?? 0) > (a?.decisionsRead ?? 0));
		const suggested = this.s.notes.filter((n) => n.by === agentId && n.suggest && (n.suggest.decided ?? 0) > (a?.decisionsRead ?? 0));
		const answered = this.needs().filter((n) => (n.by === agentId || n.also?.includes(agentId)) && (n.decided ?? 0) > (a?.decisionsRead ?? 0));
		if (a) a.decisionsRead = this.now();
		return {
			...answered.length ? { needs_answered: answered.map((n) => ({
				slot: n.slot,
				answer: n.filled ? `${this.person} gave it: shelf version ${this.s.shelf.find((e) => e.id === n.filled)?.version ?? 1}, approved${n.promptBy === "you" ? `, made from the prompt as ${this.person} changed it: “${n.prompt}”` : ""}` : "not needed"
			})) } : {},
			...suggested.length ? { suggestion_decisions: suggested.map((n) => ({
				id: n.id,
				text: n.text,
				decision: n.suggest.state === "kept" ? "kept" : "dismissed",
				...n.suggest.stayed ? { still_in_plan: "the plan changed after the person tried it, so its change was not taken back out; check the plan" } : {}
			})) } : {},
			...decided.length ? { shelf_decisions: decided.map((e) => ({
				slot: e.slot,
				version: e.version,
				title: e.title,
				decision: e.approved ? "approved" : e.declined ? "turned down" : "undecided"
			})) } : {},
			...((lag) => lag.length ? { out_of_step: {
				lines: lag,
				what_to_do: `Nothing is added to the Cut automatically. Update a scene that plays an older approved version with ${a?.kind === "hermes" ? "conduit_studio, action plan" : "studio_plan"}; for approved material, a master or an unclassified slot, ask ${this.person} where it belongs (classify a slot first when its role is unknown), or tell them why it stays out.`
			} } : {})(this.outOfStep()),
			...((offer) => offer ? { no_cut: offer } : {})(this.noCutOffer()),
			read_first: mine.some((n) => n.batch) ? `Notes that share a batch were sent together: ${this.person} decided them as one set. Work out how they affect each other (new music can change where cuts belong; taking out a range moves everything after it) before you change anything, then make them all. Never undo anything under keep.` : void 0,
			working_cut_version: this.s.cuts.working?.version,
			notes: mine.map((n) => ({
				id: n.id,
				batch: n.batch,
				what: describeAnchor(n),
				...n.by ? { started_by: "you" } : {},
				...n.suggest ? { your_suggestion: {
					changes_plan: !!n.suggest.plan,
					state: n.suggest.state
				} } : {},
				text: n.text,
				...n.thread?.length ? { thread: n.thread.map((x) => ({
					by: x.by === "you" ? this.person : x.by === agentId ? "you" : this.s.agents[x.by]?.name ?? "an agent",
					text: x.text,
					...x.done ? { closed_it: true } : {}
				})) } : {},
				seen_in: n.seenIn ?? "the live Stage",
				scene: n.scene,
				scene_version_seen: n.sceneVersion,
				time_s: n.t,
				frame: n.t == null ? void 0 : n.asset ? n.fps ? clipFrame(n.t, n.fps) : void 0 : Math.round(n.t * (n.fps ?? (n.cutFrames ? 30 : this.fps()))),
				...n.asset && n.fps && n.t != null ? { clip_fps: n.fps } : {},
				track: n.track,
				cut_version: n.cutVersion,
				cut_frames: n.cutFrames,
				...n.cutFrames ? { cut_fps: n.fps ?? 30 } : {},
				scene_ranges: this.withClips(n.sceneParts, n.fps),
				music_range_s: n.musicRange,
				sounds: n.sounds,
				music_file: n.musicFile ?? void 0,
				source: n.source ?? void 0,
				asset: n.asset ? {
					...n.asset,
					file: this.s.shelf.find((e) => e.id === n.asset.id)?.file
				} : void 0,
				object: n.object ?? void 0,
				object_moves_at_s: n.moves ?? void 0,
				region_px: n.box ?? void 0,
				objects_in_region: n.inside ?? void 0,
				marked_px: n.mark && !(n.marks && n.marks.length > 1) ? {
					tool: n.mark.tool,
					points: n.mark.pts,
					frame_size: [n.mark.w, n.mark.h]
				} : void 0,
				marks: n.marks && n.marks.length > 1 ? n.marks.map((m) => ({
					n: m.n,
					tool: m.mark.tool,
					points: m.mark.pts,
					frame_size: [m.mark.w, m.mark.h],
					at_s: m.t,
					frame: typeof m.t === "number" && n.fps ? clipFrame(m.t, n.fps) : void 0
				})) : void 0,
				join: n.join ? {
					from: n.join[0],
					into: n.join[1]
				} : void 0,
				whole_film: n.film || void 0,
				...this.isClip(n.scene) ? {
					clip_file: this.clipFile(n.scene) ?? this.plan().scenes.find((x) => x.id === n.scene)?.file,
					clip_time_s: n.t
				} : { scene_url: n.scene ? this.sceneUrl(n.scene) : this.s.sceneUrl }
			})),
			keep: pins.map((c) => ({
				id: c.id,
				what: describeAnchor(c),
				why: c.text || void 0,
				scene_ranges: this.withClips(c.sceneParts, c.fps),
				track: c.track,
				sounds: c.sounds,
				object: c.object ?? void 0,
				region_px: c.box ?? void 0,
				marked_px: c.mark ? {
					tool: c.mark.tool,
					points: c.mark.pts,
					frame_size: [c.mark.w, c.mark.h]
				} : void 0,
				asset: c.asset,
				source: c.source ?? void 0
			})),
			images: [...mine.flatMap((n) => this.noteImages(n)), ...pins.flatMap((c) => this.image(c.frame, `${c.id} (keep, do not change): ${describeAnchor(c)}${c.box ? ", the part to keep outlined in red" : ""}${c.mark ? ", the part to keep marked in gold" : ""}`))]
		};
	}
	/** Closes (or with done=false keeps open) a note, and answers with the frames around the change as they look now. */
	async ack(agentId, id, summary, done = true) {
		const n = this.s.notes.find((x) => x.id === id && x.to === agentId);
		if (!n) return null;
		if (n.status === "done" && done) return {
			ok: true,
			already: true,
			images: []
		};
		n.status = done ? "done" : "opened";
		n.reply = summary;
		n.closed = this.now();
		(n.thread ??= []).push({
			by: agentId,
			text: summary.slice(0, MAX_SAID),
			t: n.closed,
			...done ? { done: true } : {}
		});
		const a = this.s.agents[agentId];
		if (a && done) a.lastCall = 0;
		this.log(`${a?.name ?? "agent"} answered ${n.id}: ${summary}`);
		if (done) this.passAfter();
		this.push();
		let images = [];
		try {
			images = [...this.noteImages(n).map((i) => ({
				...i,
				caption: "before: " + i.caption
			})), ...await this.checkFrames(n)];
		} catch (e) {
			this.log(`could not grab check frames for ${n.id}: ${e.message}`);
		}
		return {
			ok: true,
			look: images.length ? `Compare the frames below with the note. If they don't show the change asked for, say so with studio_ack done=false and fix it; the note reopens.` : void 0,
			images
		};
	}
	/**
	* What an agent says it's doing: a line, and its steps for this piece of work when it gives them (left as they
	* were when it doesn't; an empty list clears them). A piece of work starts when steps arrive after none or all
	* were done, or arrive with none done as a new list (no step in common with the last, or after some were done).
	*/
	setStatus(agentId, text, steps) {
		const a = this.s.agents[agentId];
		if (!a) return;
		const changed = a.status !== text;
		a.status = text;
		if (steps) {
			const before = a.steps ?? [];
			const restart = !steps.some((x) => x.state === "done") && (before.some((x) => x.state === "done") || !steps.some((x) => before.some((y) => y.text === x.text)));
			const fresh = !before.length || before.every((x) => x.state === "done") || restart;
			if (!steps.length) delete a.steps;
			else a.steps = steps;
			if (steps.length && (fresh || !a.since)) a.since = this.now();
			if (!steps.length) delete a.since;
		} else if (!a.steps?.length && (changed || !a.since)) a.since = this.now();
		this.push();
	}
	/** What an agent just did that the person would see: the Room shows it, with its time, while the agent is idle. */
	did(agentId, d) {
		const a = this.s.agents[agentId];
		if (!a) return;
		a.did = {
			kind: d.kind,
			...d.what?.trim() ? { what: d.what.trim().slice(0, 80) } : {},
			at: this.now()
		};
		this.push();
	}
	/** A line of the Room's conversation with an agent Studio runs. */
	chatLine(agentId, by, text) {
		const words = text.trim();
		if (!words) return;
		const chats = this.s.chats ??= {};
		const lines = chats[agentId] ??= [];
		lines.push({
			by,
			text: words.length > 8e3 ? `${words.slice(0, CHAT_LINE_CHARS - 1)}…` : words,
			t: this.now()
		});
		if (lines.length > 200) lines.splice(0, lines.length - 200);
		this.push();
	}
	/** What an agent Studio runs (by the key it gave it) said in its conversation: it shows in the Room. */
	said(key, text) {
		const a = Object.values(this.s.agents).find((x) => x.sessionId === key);
		if (a) this.chatLine(a.id, "agent", text);
	}
	/** The person's words to an agent in the Room's conversation; the agent gets them as its next turn. */
	async chatSay(agentId, text) {
		const a = this.s.agents[agentId];
		if (!a || roomTalk(a) !== "stream") return {
			ok: false,
			why: "That agent has no conversation in the Room."
		};
		const words = text.trim().slice(0, CHAT_LINE_CHARS);
		if (!words) return {
			ok: false,
			why: "Nothing to send."
		};
		this.chatLine(a.id, "you", words);
		const said = (a.planSaid ?? 0) + 1;
		a.planSaid = said;
		const turn = this.planTurn(a.id);
		const lag = this.outOfStep();
		const told = lag.join(" ");
		const before = a.stepTold;
		const behind = told && told !== before ? this.stepNote(lag) : null;
		a.stepTold = told || void 0;
		const nudge = [this.planNudge(a, said), behind].filter(Boolean).join("\n\n");
		let r;
		try {
			r = await this.deps.reach.poke(a, nudge ? `${words}\n\n${nudge}` : words);
		} catch (e) {
			r = {
				ok: false,
				why: pokeReason(e)
			};
		}
		if (!r.ok) {
			const now = this.s.agents[agentId];
			if (now && (this.planDelivered.get(agentId) ?? 0) < turn && (now.planSaid ?? 0) > 0) now.planSaid = (now.planSaid ?? 0) - 1;
			if (now && now.stepTold === (told || void 0)) now.stepTold = before;
			this.chatLine(agentId, "studio", `Not delivered: ${r.why ?? "the agent didn’t take it"}`);
		} else {
			this.planDeliveredAt(a.id, turn);
			this.push();
		}
		return r;
	}
	/** Each agent's sends and Plan writes, numbered in order, so a failed send can tell whether anything came after it. */
	planTurns = /* @__PURE__ */ new Map();
	planTurn(agentId) {
		const n = (this.planTurns.get(agentId) ?? 0) + 1;
		this.planTurns.set(agentId, n);
		return n;
	}
	/** The turn of each agent's latest delivered send or written page: a failed send before it was counted on from. */
	planDelivered = /* @__PURE__ */ new Map();
	planDeliveredAt(agentId, turn) {
		this.planDelivered.set(agentId, Math.max(this.planDelivered.get(agentId) ?? 0, turn));
	}
	/** An agent kept from before Studio noted who wrote the Plan learns whether it did, from the pages' versions by its name. */
	seedPlanWrote() {
		const unknown = Object.values(this.s.agents).filter((a) => a.planWrote === void 0);
		if (!unknown.length) return;
		try {
			const writers = new Set(this.pages.names().flatMap((n) => this.pages.versions(n).map((v) => v.by)));
			const named = /* @__PURE__ */ new Map();
			for (const a of Object.values(this.s.agents)) named.set(a.name, (named.get(a.name) ?? 0) + 1);
			for (const a of unknown) a.planWrote = named.get(a.name) === 1 && writers.has(a.name);
		} catch {}
	}
	/** What the Room tells an agent Studio runs when the Cut lags behind what the person approved (outOfStep). */
	stepNote(lag) {
		const update = lag.some((l) => / plays version \d+ of “/.test(l) && /; .* approved version \d+\.$/.test(l)) ? " Update a scene that plays an older approved version with studio_plan." : "";
		const ask = `For approved material, a master or an unclassified slot, ask ${this.person} where it belongs (classify it first when its role is unknown), or tell them why it stays out.`;
		return `[Studio: the Cut is behind what ${this.person} approved. ${lag.join(" ")} Nothing is added to the Cut automatically.${update} ${ask}]`;
	}
	/**
	* What the Room adds to the person's words every PLAN_NUDGE_EVERY of them since the agent last wrote a page of the
	* Plan, so what they settle in the conversation lands on the Plan as they go (Eric, 2026-12-16: nothing reminded the
	* agent to fill in the pages); null on the words between. The person's line in the Room shows their words alone.
	*/
	planNudge(a, since) {
		if (since < 3 || since % 3) return null;
		const unwritten = PAGE_STARTERS.filter((n) => {
			const found = this.pages.find(n);
			return !found || !(this.pages.read(found) ?? "").trim();
		});
		const names = unwritten.length > 1 ? `${unwritten.slice(0, -1).join(", ")} and ${unwritten.at(-1)}` : unwritten[0] ?? "";
		const when = a.planWrote ? "since you last wrote a page of the Plan" : "and you haven’t written a page of the Plan yet";
		return `[Studio: ${this.person} has said ${since} things in this conversation ${when}.${names ? ` ${names} ${unwritten.length === 1 ? "is" : "are"} not written yet.` : ""} If anything was settled (a line of the script, a look, a decision), write it on its page with studio_page now; if nothing was, carry on.]`;
	}
	/**
	* A turn of an agent Studio runs ended with nothing after it: the process is idle, so what it last said it was doing
	* (and steps it left unfinished) is over, not still underway.
	*/
	turnEnded(key) {
		const a = Object.values(this.s.agents).find((x) => x.sessionId === key);
		if (!a || !a.status && !a.steps?.length) return;
		a.status = null;
		delete a.steps;
		delete a.since;
		this.push();
	}
	setStage(o) {
		if (o.scene && o.scene !== this.s.stage.scene) {
			this.s.stage.scene = o.scene;
			if (!this.isClip(o.scene)) this.s.sceneUrl = this.sceneUrl(o.scene);
			this.rescan();
		}
		const resized = !!o.w && o.w !== this.s.stage.w || !!o.h && o.h !== this.s.stage.h;
		if (o.w) this.s.stage.w = o.w;
		if (o.h) this.s.stage.h = o.h;
		if (o.dur) this.s.stage.dur = o.dur;
		if (resized) {
			this.log(`frame size ${this.s.stage.w}×${this.s.stage.h}`);
			this.rescan();
		}
		this.push();
	}
	/** What Home's card shows of an open production: its render and the agents at work, without building its view. */
	glance() {
		return {
			rendering: this.job ? { ...this.job } : null,
			working: Object.values(this.s.agents).filter((a) => shownState({
				state: this.agentState(a),
				steps: a.steps
			}) === "working").map((a) => ({
				id: a.id,
				name: a.name,
				...a.status ? { doing: a.status } : {}
			}))
		};
	}
	view(files, problem) {
		const version = this.planVersion();
		const encoding = this.deps.tools()?.video;
		return {
			id: this.s.id,
			title: this.s.title,
			folder: this.folder,
			sceneUrl: this.stageUrl(),
			page: this.s.sceneUrl,
			stageScene: this.s.stage.scene,
			scenes: this.s.scenes,
			plan: this.plan(),
			cuts: this.s.cuts,
			passes: this.s.passes,
			notes: [...this.s.notes].sort((a, b) => lastSaid(b) - lastSaid(a)).slice(0, 60).map((n) => n.suggest?.state === "trying" && n.suggest.tried !== version ? {
				...n,
				suggest: {
					...n.suggest,
					stale: true
				}
			} : n),
			changes: this.s.changes,
			shelf: this.shelfView(),
			needs: [...this.needs().filter((n) => !n.filled && !n.dropped), ...this.needs().filter((n) => n.filled || n.dropped).slice(0, 10)],
			sources: this.sources(),
			board: this.board(),
			idea: this.idea(),
			pages: this.pages.view(),
			facts: this.facts(),
			outOfStep: this.outOfStep(),
			agents: Object.values(this.s.agents).map((full) => {
				const c = this.deps.reach.capabilities(full);
				const { token: _t, ...a } = full;
				return {
					...a,
					state: this.agentState(full),
					live: c.live,
					why: c.why
				};
			}),
			chats: Object.fromEntries(Object.entries(this.s.chats ?? {}).filter(([id]) => this.s.agents[id]).map(([id, lines]) => [id, lines.slice(-100)])),
			log: this.s.log.slice(0, 200),
			queue: [...this.queue],
			rendering: this.job ? { ...this.job } : null,
			exporting: this.exporting ? { ...this.exporting } : null,
			files,
			problem,
			...encoding ? { encoding } : {},
			commands: this.commandAsks()
		};
	}
	/** A file of this production the window may load: only under `.conduit-studio`. */
	fileFor(rel) {
		const f = resolve(this.data, rel);
		return f.startsWith(this.data + sep) && existsSync(f) ? f : null;
	}
	stills = /* @__PURE__ */ new Map();
	stillRun = Promise.resolve();
	/**
	* A still of a shelf clip for its card (half a second in, or its first frame when it's shorter), made once and kept
	* in stills/ by the file's size and time: the Shelf and the Room draw these rather than a player for every clip, so
	* the clip the person plays never waits behind a dozen others loading. One at a time; null when there's none.
	*/
	shelfStill(rel) {
		const f = this.fileFor(rel);
		const tools = this.deps.tools();
		if (!f || !VIDEO_FILE.test(f) || !this.s.shelf.some((e) => samePath(e.file, f)) || !tools) return Promise.resolve(null);
		let stamp;
		try {
			const st = statSync(f);
			stamp = `${st.size}:${Math.floor(st.mtimeMs)}`;
		} catch {
			return Promise.resolve(null);
		}
		const out = join(this.data, STILLS_DIR, createHash("sha1").update(`${rel}\n${stamp}`).digest("hex").slice(0, 20) + ".jpg");
		if (existsSync(out)) return Promise.resolve(out);
		const running = this.stills.get(out);
		if (running) return running;
		const made = this.stillRun.then(async () => {
			if (this.closed) return null;
			mkdirSync(join(this.data, STILLS_DIR), { recursive: true });
			await poster(tools, f, 15, out, 30).catch(() => poster(tools, f, 0, out, 30));
			return out;
		}).catch((e) => (this.log(`no still of ${rel}: ${e.message.slice(0, 160)}`), null)).finally(() => this.stills.delete(out));
		this.stills.set(out, made);
		this.stillRun = made;
		return made;
	}
};
/** Where a production keeps its shelf clips' stills (Production.shelfStill): made again from the clips, so they never move with the film. */
var STILLS_DIR = "stills";
/** A plan's page address: none for null, blank or the text "null" (what a client sends for null when its copy of the tool only takes text). */
var pageAddressOf = (v) => typeof v === "string" && v.trim() && v.trim() !== "null" ? v.trim() : void 0;
var sceneOf = (url) => {
	try {
		const u = new URL(url);
		return u.searchParams.get("s") || u.searchParams.get("scene");
	} catch {
		return null;
	}
};
var cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
/** A time as the plan keeps it: { value, rate } as given, or a plain number of frames at `fps`; undefined for anything else. */
/**
* A scene as its picture's frames count it: a command that rendered just the scene's stretch wrote a file that
* starts at its in, so in, out and the freezes move back by in.
*/
function rangeOf(p, spec) {
	if (!spec || !rendersRange(spec) || p.file) return p;
	const by = p.in ? seconds(p.in) : 0;
	const back = (s) => Math.max(0, s - by);
	const ops = p.ops?.map((op) => op.op === "freeze" ? {
		...op,
		at: back(op.at)
	} : op.op === "remap" ? {
		...op,
		src: typeof op.src === "number" ? back(op.src) : op.src.map((k) => ({
			...k,
			v: back(k.v)
		}))
	} : op);
	return {
		...p,
		in: void 0,
		out: p.out ? {
			value: back(seconds(p.out)),
			rate: 1
		} : void 0,
		...ops ? { ops } : {}
	};
}
/**
* Whether a scene's source already starts at its first used frame: a scene Studio composes, or a range render
* command over a file-less scene. Everything else (a clip, a code page, a whole-timeline command) starts at 0,
* so its in, out and frame times move back by in.
*/
function wholeScene(p, spec = p.file ? null : p.render ?? null) {
	return composes(p) || !p.file && !!spec && rendersRange(spec);
}
function timeOf(v, fps) {
	if (typeof v === "number") return Number.isFinite(v) && v >= 0 ? {
		value: v,
		rate: fps
	} : void 0;
	if (!v || typeof v !== "object") return void 0;
	const t = v;
	const value = Number(t.value);
	const rate = Number(t.rate);
	return Number.isFinite(value) && value >= 0 && Number.isFinite(rate) && rate > 0 && rate < 1e6 ? {
		value,
		rate
	} : void 0;
}
function safeList(dir) {
	try {
		return readdirSync(dir);
	} catch {
		return [];
	}
}
var MAX_BEATS = 200;
/** A generator prompt, an agent's or the person's. */
var MAX_PROMPT = 4e3;
/** A generator's name. */
var MAX_TOOL = 60;
/** Earlier prompts kept with an ask. */
var MAX_EARLIER = 10;
var BEAT_REFS = 12;
var BEAT_ID_CHARS = 64;
var BEAT_TITLE_CHARS = 120;
var BEAT_WHAT_CHARS = 2e3;
var BEAT_CAMERA_CHARS = 120;
/** Longest a planned shot may run: an hour. */
var BEAT_SECONDS = 3600;
/**
* Beats as an agent or the file gives them: ids unique, text bounded, refs as slot names. An agent's
* beats that break a limit are refused, saying which; the file's (by === null) keep every beat that
* is still good, so one bad beat written by hand doesn't empty the Board.
*/
function cleanBeats(raw, by) {
	if (!Array.isArray(raw)) return {
		beats: [],
		problem: "beats is a list of { id, title, what?, camera?, seconds?, refs?, scene? }"
	};
	if (raw.length > MAX_BEATS && by !== null) return {
		beats: [],
		problem: `at most ${MAX_BEATS} beats`
	};
	const seen = /* @__PURE__ */ new Set();
	const beats = [];
	let skipped;
	for (const x of raw.slice(0, MAX_BEATS)) {
		const id = typeof x?.id === "string" ? x.id.trim() : "";
		const title = typeof x?.title === "string" ? x.title.trim() : "";
		const scene = typeof x?.scene === "string" ? x.scene.trim() : "";
		const what = typeof x?.what === "string" ? x.what.trim() : "";
		const camera = typeof x?.camera === "string" ? x.camera.trim() : "";
		const secs = x?.seconds;
		const named = Array.isArray(x?.refs) ? x.refs.filter((r) => typeof r === "string" && !!r.trim()).map((r) => r.trim()) : [];
		const problem = !id || !title ? "each beat needs an id and a title" : id.length > BEAT_ID_CHARS ? `${id.slice(0, BEAT_ID_CHARS)}: a beat's id at most ${BEAT_ID_CHARS} characters` : title.length > BEAT_TITLE_CHARS ? `${id}: a beat's title at most ${BEAT_TITLE_CHARS} characters` : scene.length > BEAT_ID_CHARS ? `${id}: a beat's scene at most ${BEAT_ID_CHARS} characters` : what.length > BEAT_WHAT_CHARS ? `${id}: a beat's what at most ${BEAT_WHAT_CHARS} characters` : camera.length > BEAT_CAMERA_CHARS ? `${id}: a beat's camera at most ${BEAT_CAMERA_CHARS} characters` : secs !== void 0 && secs !== null && !(typeof secs === "number" && Number.isFinite(secs) && secs > 0 && secs <= BEAT_SECONDS) ? `${id}: a beat's seconds is how long it runs, more than 0 and at most ${BEAT_SECONDS}` : named.length > BEAT_REFS || named.some((r) => r.length > BEAT_TITLE_CHARS) ? `${id}: a beat follows at most ${BEAT_REFS} shelf slots, each named in at most ${BEAT_TITLE_CHARS} characters` : seen.has(id) ? `two beats are called ${id}` : "";
		if (problem) {
			if (by !== null) return {
				beats: [],
				problem
			};
			skipped ??= problem;
			continue;
		}
		seen.add(id);
		const refs = Array.isArray(x.refs) ? named : void 0;
		const prev = by === null && typeof x.by === "string" ? x.by.slice(0, 64) : void 0;
		beats.push({
			id,
			title,
			...what ? { what } : {},
			...camera ? { camera } : {},
			...typeof secs === "number" ? { seconds: +secs.toFixed(2) } : {},
			...refs?.length ? { refs } : {},
			...scene ? { scene } : {},
			...by ? { by } : prev ? { by: prev } : {}
		});
	}
	const problem = [raw.length > MAX_BEATS ? `kept the first ${MAX_BEATS} of ${raw.length} beats` : void 0, skipped].filter(Boolean).join("; ");
	return problem ? {
		beats,
		problem
	} : { beats };
}
// src/main/studio/filmChat.ts
/**
* A Hermes bot's chat for one film (Eric, 2026-12-12: one real chat per film, per agent, shown whole in the Room).
*
* The first time Studio reaches a bot about a film (a note to deliver, or the Room opening on it), it opens a new
* chat under the bot's profile, titled "<Film> · Studio", seeded with a hidden handoff: what the chat it worked from
* before said about the film. From then on the bot is pinned to that chat: Studio's notes go there, and the Room
* shows it as Conduit's own chat (its messages and composer, docked in Studio's window). It is an ordinary chat of
* the bot's (listed on the phone and in Conduit's Chats), made with no parent, so it is never a workstream and never
* counts toward the bot's workstream limit.
*/
var BASE = "/api/plugins/conduit_push";
/** A note's key as the plugin takes it: letters, digits and :._-, at most 160. */
var noteKey = (production, key) => `${production}:${key}`.replace(/[^A-Za-z0-9:._-]/g, "-").replace(/^[^A-Za-z0-9]+/, "").slice(0, 160);
/** The most of the earlier chat the handoff carries. */
var HANDOFF_CHARS = 6e3;
var textOf = (m) => (typeof m.text === "string" ? m.text : typeof m.content === "string" ? m.content : "").trim();
/** What a chat said about a film, for the handoff: lines naming it or Studio, and the last few, newest last, within `max` characters. */
function handoffFrom(messages, title, max = HANDOFF_CHARS) {
	const said = messages.filter((m) => m.display_kind !== "hidden" && (m.role === "user" || m.role === "assistant") && textOf(m));
	const want = title.trim().toLowerCase();
	const keep = /* @__PURE__ */ new Set();
	said.forEach((m, i) => {
		const text = textOf(m).toLowerCase();
		if (want && text.includes(want) || /\bstudio\b/.test(text)) keep.add(i);
	});
	for (let i = Math.max(0, said.length - 6); i < said.length; i++) keep.add(i);
	const lines = [];
	let left = max;
	for (const i of [...keep].sort((a, b) => b - a)) {
		const m = said[i];
		const line = `${m.role === "user" ? "They said" : "You said"}: ${textOf(m).slice(0, 1200)}`;
		if (line.length > left) break;
		lines.unshift(line);
		left -= line.length + 1;
	}
	return lines.join("\n");
}
var FilmChats = class {
	deps;
	/** Chats being made, so a note and the Room opening at once make one. */
	making = /* @__PURE__ */ new Map();
	constructor(deps) {
		this.deps = deps;
	}
	now() {
		return this.deps.now?.() ?? Date.now();
	}
	person() {
		return this.deps.person?.() || "the person directing";
	}
	scoped(profile) {
		return profile && profile !== "default" ? { profile } : {};
	}
	/** The bot's film chat, made (with its handoff) the first time; `first` is a hidden turn that starts it. */
	async ensure(p, a, first) {
		if (a.chat) {
			this.resend(p, a);
			return {
				chat: a.chat,
				started: false
			};
		}
		if (a.kind !== "hermes" || !a.host) throw new Error("Only a Hermes bot has a film chat here.");
		const k = `${p.id}\n${a.id}`;
		const making = this.making.get(k);
		if (making) return {
			chat: await making,
			started: false
		};
		const made = this.make(p, a, first).finally(() => this.making.delete(k));
		this.making.set(k, made);
		return {
			chat: await made,
			started: true
		};
	}
	async make(p, a, first) {
		const link = a.host ? this.deps.link(a.host) : null;
		if (!link?.isOpen()) throw new Error("its Hermes is not connected");
		const profile = this.scoped(a.profile);
		const home = a.sessionId;
		let earlier = "";
		if (home) try {
			const r = await link.rpc("session.history", {
				session_id: home,
				...profile
			});
			earlier = handoffFrom(Array.isArray(r?.messages) ? r.messages : [], p.title);
		} catch {}
		const who = this.person();
		const handoff = [
			`[Conduit Studio] This is your chat for the film "${p.title}" in Conduit Studio. ${who.charAt(0).toUpperCase() + who.slice(1)} talks to you here from Studio's Room, beside the film, and reads every reply you write here, so talk about the film in plain words.`,
			`It is a chat of its own for this film: it isn't a workstream and never counts toward your workstream limit. Studio sends you its notes and changes here. Use conduit_studio as before, joining with production "${p.title}" first. Notes pinned to a frame, a clip, a sound or an asset have threads of their own: answer one with conduit_studio action reply and its id.`,
			home ? earlier ? `Before this you worked on the film from another chat. What was said there about it, newest last:\n${earlier}` : "Before this you worked on the film from another chat; nothing about it was found there. Search your past chats if you need more." : ""
		].filter(Boolean).join("\n\n");
		const owned = link.current?.().sessionAuthority === true;
		const seed = [{
			role: "user",
			content: handoff,
			display_kind: "hidden"
		}, {
			role: "assistant",
			content: `Understood. I'll work on "${p.title}" here.`,
			display_kind: "hidden"
		}];
		const create = (title) => link.rpc("session.create", {
			...owned ? { source: "gui" } : {
				cols: 96,
				source: "desktop",
				messages: seed
			},
			...profile,
			...title ? { title } : {}
		});
		let made;
		let name;
		for (const title of [
			filmChatTitle(p.title),
			`${filmChatTitle(p.title)} · ${a.name.slice(0, 40)}`,
			void 0
		]) try {
			made = await create(title);
			name = title;
			break;
		} catch (e) {
			if (!title || !/title/i.test(e.message ?? "")) throw e;
		}
		const stored = made?.stored_session_id || made?.session_id;
		if (!made || !stored) throw new Error("Hermes made no chat");
		const session = made.session_id || stored;
		if (owned) await this.hidden(link, session, a.profile, [handoff, first?.trim() || `Join "${p.title}" with conduit_studio now, then answer once, in one short line, that you're ready to work on it here.`].join("\n\n"));
		p.pinChat(a.id, stored, home, name ?? "");
		p.log(`${a.name} has a chat for this film now`);
		this.moved(p, p.agentById(a.id) ?? a);
		if (!owned && first?.trim()) await this.hidden(link, session, a.profile, first);
		return stored;
	}
	/** Notes being left, so two callers at once leave one. */
	noting = /* @__PURE__ */ new Set();
	/** When a note was last refused for good (a plugin without the route, a Hermes that can't write notes): tried again only after a while. */
	refused = /* @__PURE__ */ new Map();
	/** Notes logged as not left, so each is logged once (for as long as the app runs: a few keys per bot and film). */
	logged = /* @__PURE__ */ new Set();
	/**
	* A note in the bot's Bot Chat, with no turn (the plugin's POST /studio/note): what Studio tells the person and the
	* bot there, so the Bot Chat says where the film stands. Left once per key; false when it wasn't. A note not left
	* (the host away, a dropped request) is sent again the next time Studio reaches the bot; one refused for good (a
	* plugin without the route) waits `NOTE_RETRY_MS` first. Each is logged once, so Activity isn't filled.
	*/
	async botChatNote(p, a, key, text) {
		if (a.kind !== "hermes" || !a.host || a.noted?.includes(key)) return false;
		const k = `${p.id}\n${a.id}\n${key}`;
		const wait = () => {
			try {
				p.noteOwed(a.id, key, text);
			} catch {}
		};
		const link = this.deps.link(a.host);
		if (!link?.isOpen()) {
			wait();
			return false;
		}
		const now = this.now();
		const last = this.refused.get(k);
		if (this.noting.has(k) || last !== void 0 && now - last < 18e5) return false;
		this.noting.add(k);
		try {
			wait();
			const q = a.profile && a.profile !== "default" ? `?profile=${encodeURIComponent(a.profile)}` : "";
			await link.http("POST", `${BASE}/studio/note${q}`, {
				key: noteKey(p.id, key),
				text
			}, 3e4);
			this.refused.delete(k);
			p.noteLeft(a.id, key);
			return true;
		} catch (e) {
			const why = e.message || "refused";
			if (!this.logged.has(k)) p.log(`${a.name}'s Bot Chat didn't get Studio's note: ${why}`);
			this.logged.add(k);
			const code = e.code;
			if (code === 404 || code === 405 || code === 501) this.refused.set(k, now);
			return false;
		} finally {
			this.noting.delete(k);
		}
	}
	/** Notes not left yet, sent again now that Studio reaches the bot (with the moved note, if that one is still owed). */
	async resend(p, a) {
		await this.moved(p, a);
		for (const [key, text] of Object.entries(a.owed ?? {})) if (key !== "moved") await this.botChatNote(p, a, key, text);
	}
	/** The Bot Chat hears that work on the film moved to the bot's chat for it. */
	moved(p, a) {
		const name = a.chatName ?? filmChatTitle(p.title);
		return this.botChatNote(p, a, "moved", `Conduit Studio: work on the film "${p.title}" moved to its own chat${name ? `, "${name}"` : ""}. Studio's notes and changes for the film go there now.`);
	}
	/** Each bot's Bot Chat hears that the person approved a cut of the film. */
	async approved(p, cut, shots) {
		const text = `Conduit Studio: the cut of "${p.title}" was approved in Studio (${shots === 1 ? "1 shot" : `${shots} shots`} newly approved).`;
		await Promise.all(p.filmChatAgents().map((a) => this.botChatNote(p, a, `approved:${cut}`, text)));
	}
	async hidden(link, session_id, profile, text) {
		try {
			await link.rpc("prompt.submit", {
				session_id,
				text,
				display_kind: "hidden",
				...this.scoped(profile)
			});
		} catch (e) {
			if (!/display_kind/.test(e.message ?? "")) throw e;
			await link.rpc("prompt.submit", {
				session_id,
				text,
				...this.scoped(profile)
			});
		}
	}
	/**
	* Studio's poke in the bot's film chat, hidden: a running turn is steered, otherwise it starts one. The chat is
	* made first when the bot has none yet. `poke` is the relay's, which reaches the chat the agent is pinned to.
	*/
	async poke(p, a, text, poke) {
		const line = text.trim();
		if (!line) return {
			ok: false,
			why: "nothing to say"
		};
		try {
			const { started } = await this.ensure(p, a, line);
			return started ? { ok: true } : poke(p.agentById(a.id) ?? a, line);
		} catch (e) {
			return {
				ok: false,
				why: e.message || "Hermes refused it"
			};
		}
	}
};
/** A folder name made from a film's title: what a folder can't hold left out, at most 80 letters. */
function folderNameOf(title) {
	return title.replace(/[<>:"/\\|?*\x00-\x1f]+/g, " ").replace(/\s+/g, " ").trim().replace(/[. ]+$/, "").slice(0, 80) || "Production";
}
var Films = class {
	deps;
	/** The productions open now, by id. */
	open = /* @__PURE__ */ new Map();
	/** The production the person or an agent used last. */
	lastUsed = null;
	constructor(deps) {
		this.deps = deps;
	}
	list() {
		try {
			const r = JSON.parse(readFileSync(this.deps.registryFile(), "utf8"));
			if (!Array.isArray(r)) return [];
			return r.filter((e) => !!e && typeof e === "object" && typeof e.id === "string" && typeof e.folder === "string").map((e) => ({
				...e,
				title: typeof e.title === "string" ? e.title : "",
				opened: typeof e.opened === "number" ? e.opened : 0
			}));
		} catch {
			return [];
		}
	}
	write(list) {
		const file = this.deps.registryFile();
		mkdirSync(dirname(file), { recursive: true });
		const part = `${file}.${process.pid}.part`;
		writeFileSync(part, JSON.stringify(list, null, 1));
		renameSync(part, file);
	}
	/** The production goes to the top of Home's list. */
	remember(p) {
		const list = this.list().filter((e) => e.id !== p.id && e.folder !== p.folder);
		const next = [{
			id: p.id,
			title: p.title,
			folder: p.folder,
			opened: Date.now()
		}, ...list];
		this.write(this.deps.keepAll ? next : next.slice(0, 50));
	}
	/** A renamed production keeps its place in the list, under its new name. */
	retitle(p) {
		const list = this.list();
		if (!list.some((e) => e.id === p.id && e.title !== p.title)) return;
		this.write(list.map((e) => e.id === p.id ? {
			...e,
			title: p.title
		} : e));
	}
	/** Opens a production; `keep` false leaves its place in Home's list alone (opened only to bring its copy on Hermes up to date). */
	openFolder(folder, keep = true) {
		for (const p of this.open.values()) if (p.folder === folder) return p;
		const p = this.deps.create(folder);
		this.open.set(p.id, p);
		if (keep) this.remember(p);
		this.deps.opened?.(p, keep);
		return p;
	}
	/** Whether Home's list has the film and its folder is still there. */
	known(id) {
		const e = this.list().find((x) => x.id === id);
		return e && existsSync(join(e.folder, ".conduit-studio")) ? e : void 0;
	}
	byId(id) {
		if (this.open.has(id)) return this.open.get(id);
		const e = this.known(id);
		return e ? this.openFolder(e.folder) : void 0;
	}
	forAgent(info) {
		const open = [...this.open.values()];
		if (info.kind === "hermes") {
			const filmOf = info.sessionId ? open.find((p) => p.hermesAgent(info.host ?? "", info.profile ?? "")?.chat === info.sessionId) : void 0;
			if (filmOf) return filmOf;
			return open.map((p) => ({
				p,
				a: p.hermesAgent(info.host ?? "", info.profile ?? "")
			})).filter((x) => x.a).sort((x, y) => (y.a.lastCall || 0) - (x.a.lastCall || 0))[0]?.p ?? (this.lastUsed ? this.open.get(this.lastUsed) : void 0);
		}
		const norm = (f) => (process.platform === "win32" ? f.toLowerCase() : f).replace(/[\\/]+$/, "");
		const sep = process.platform === "win32" ? "\\" : "/";
		const cwd = info.cwd ? norm(info.cwd) : null;
		if (cwd) {
			const inside = (folder) => cwd === norm(folder) || cwd.startsWith(norm(folder) + sep);
			const here = open.find((p) => inside(p.folder));
			if (here) return here;
			const known = this.list().find((e) => inside(e.folder));
			if (known) return this.byId(known.id);
		}
		return this.lastUsed ? this.open.get(this.lastUsed) : void 0;
	}
	byTitle(title) {
		const want = title.trim().toLowerCase();
		for (const p of this.open.values()) if (p.title.trim().toLowerCase() === want) return p;
		const e = this.list().find((x) => x.title.trim().toLowerCase() === want && existsSync(join(x.folder, ".conduit-studio")));
		return e ? this.byId(e.id) : void 0;
	}
	start(folder, title) {
		const p = this.openFolder(folder);
		if (title) p.configure({ title });
		this.remember(p);
		this.lastUsed = p.id;
		this.deps.started?.(p);
		return p;
	}
	/** A folder of its own in Studio's home, named after the production; numbered when the name is taken. */
	startRemote(title) {
		const base = folderNameOf(title);
		let folder = join(this.deps.home(), base);
		for (let i = 2; existsSync(folder); i++) folder = join(this.deps.home(), `${base} ${i}`);
		mkdirSync(folder, { recursive: true });
		return this.start(folder, title.slice(0, 120));
	}
	/** The film leaves Home's list and closes; what it was (its folder stays where it is). */
	forget(id) {
		this.open.get(id)?.close();
		this.open.delete(id);
		const all = this.list();
		this.write(all.filter((x) => x.id !== id));
		if (this.lastUsed === id) this.lastUsed = null;
		return all.filter((x) => x.id === id);
	}
	/**
	* A host started keeping films (Studio started, the link came back, its plugin was updated): the films opened lately
	* (catchUpFilms) go up now through `changed`, not only when one next changes, so the phone isn't left with an old copy,
	* or none. One film a tick, so a start with several never holds the process; it stops once `still` turns false, and a
	* film forgotten meanwhile stays closed.
	*/
	catchUp(changed, still) {
		const next = (left) => {
			const [e, ...rest] = left;
			if (!e || !still()) return;
			try {
				const kept = this.open.get(e.id) ?? (this.list().some((x) => x.id === e.id) && existsSync(join(e.folder, ".conduit-studio")) ? this.openFolder(e.folder, false) : void 0);
				if (kept) changed(kept.id);
			} catch (err) {
				console.warn("Conduit Studio: a film’s copy on Hermes was not brought up to date:", err.message);
			}
			setImmediate(() => next(rest));
		};
		next(this.deps.keepAll ? [...this.list()].sort((a, b) => b.opened - a.opened) : catchUpFilms(this.list(), Date.now()));
	}
	/** Every open production closes (Studio turned off). */
	closeAll() {
		for (const p of this.open.values()) p.close();
		this.open.clear();
	}
};
// src/main/studio/acts.ts
/** An act only the window can do (a dialog, the folder, Codex or Claude Code). */
var NOT_HERE = Symbol("not here");
async function actOn(p, a, hooks = {}) {
	switch (a.op) {
		case "configure": {
			const done = p.configure(a);
			hooks.retitled?.(p);
			return done;
		}
		case "approve-cut": {
			const key = typeof a.key === "string" ? a.key : void 0;
			const n = p.approveCut(key);
			if (n) hooks.cutApproved?.(p, key ?? String(Date.now()), n);
			return n;
		}
		case "forget-agent":
			hooks.agentForgotten?.(p, a.agent);
			return p.forget(a.agent);
		case "add-own": {
			const paths = Array.isArray(a.paths) ? a.paths.filter((x) => typeof x === "string") : null;
			if (!paths) return NOT_HERE;
			const added = [];
			const failed = [];
			if (!a.need && paths.length > 50) failed.push(t("{n} more were left out; add up to 50 at a time.", { n: paths.length - 50 }));
			for (const f of paths.slice(0, 50)) {
				try {
					added.push((await p.addOwn(f, { need: typeof a.need === "string" ? a.need : void 0 })).id);
				} catch (e) {
					failed.push(`${basename(f)}: ${e.message}`);
				}
				if (a.need) break;
			}
			if (!added.length && failed.length) throw new Error(failed.join("\n"));
			return {
				added,
				...failed.length ? { failed } : {}
			};
		}
		case "plan": return p.setPlan(a.plan);
		case "stage": return p.setStage(a);
		case "change": {
			const { op: _op, ...b } = a;
			return p.addChange(b);
		}
		case "change-edit": return p.editChange(a.id, a);
		case "change-remove": return p.removeChange(a.id);
		case "submit": return p.submit(a.ids, a.to);
		case "approve-scene": return p.approveScene(a.id, a.hash);
		case "save-pass": return p.savePass(a.name);
		case "approve-asset": return p.approveAsset(a.id, a.slot, a.version);
		case "command": return p.answerCommand(String(a.key), a.allow === true);
		case "reassign": return p.reassign(a.note, a.to);
		case "decline-asset": return p.declineAsset(String(a.id), typeof a.why === "string" ? a.why.slice(0, 2e3) : void 0);
		case "try-suggestion": return p.trySuggestion(String(a.note));
		case "keep-suggestion": return p.keepSuggestion(String(a.note));
		case "dismiss-suggestion": return p.dismissSuggestion(String(a.note), typeof a.why === "string" ? a.why.slice(0, 2e3) : void 0);
		case "confirm-said": return p.confirmSaid(a.targets);
		case "answer": return p.answerNote(String(a.note), String(a.text ?? ""));
		case "chat-say": return p.chatSay(String(a.agent), String(a.text ?? ""));
		case "page-save": return p.writePage("you", String(a.name ?? ""), String(a.text ?? ""), { base: typeof a.base === "string" ? a.base : void 0 });
		case "page-restore": return p.restorePage(String(a.name ?? ""), Number(a.at));
		case "page-version": return p.pageVersion(String(a.name ?? ""), Number(a.at));
		case "peaks": return p.peaksOf(a.cut);
		case "hold": return p.holdFrame(a.t);
		case "showing": return p.showing(a.file);
		case "rhythm": return p.rhythmFrames(a.cut);
		case "export-stop": return p.cancelExport();
		case "add-own-bytes": return { added: [(await p.addOwnBytes(String(a.name), a.bytes, { need: typeof a.need === "string" ? a.need : void 0 })).id] };
		case "drop-need": return p.dropNeed(String(a.id));
		case "need-edit": return p.editNeed(String(a.id), String(a.prompt ?? ""));
		case "no-music": return p.setMusic(null);
		case "transcript": return p.transcript(a.source, void 0, {
			files: true,
			by: ""
		}).segments;
		default: return NOT_HERE;
	}
}
// src/main/studio/reach.ts
/**
* How Studio reaches an agent that joined a production.
*
* Every agent gets its notes when it calls studio_notes (plain MCP, always
* works). A poke on top of that, "changes are waiting", lands in a session
* at once only where the agent offers a way in:
*
* - Claude Code: its cross-session inbox. The session's MCP servers inherit
*   CLAUDE_CODE_MESSAGING_SOCKET and CLAUDE_CODE_MESSAGING_TOKEN, and the
*   session is listed in ~/.claude/sessions/<pid>.json. This is not a
*   documented interface, so it is detected at every use, checked against
*   the session file, and a failure only means the note waits.
* - Everything else (a Claude Desktop chat, another MCP client): queued.
*
* The poke only says which notes wait; the notes themselves are handed over
* once by studio_notes and closed by studio_ack, so a repeated poke never
* repeats a change.
*/
var sessionsDir = () => join(homedir(), ".claude", "sessions");
function sessionFile(pid) {
	try {
		return JSON.parse(readFileSync(join(sessionsDir(), `${pid}.json`), "utf8"));
	} catch {
		return null;
	}
}
function alive(pid) {
	try {
		process.kill(pid, 0);
		return true;
	} catch (e) {
		return e.code === "EPERM";
	}
}
function claudeCodeCapabilities(a) {
	if (a.pid && !alive(a.pid)) return {
		live: false,
		why: "its session ended",
		gone: true
	};
	if (!a.socket || !a.token) return {
		live: false,
		why: "this Claude Code has no inbox; it gets changes when it checks"
	};
	const info = a.pid ? sessionFile(a.pid) : null;
	if (info?.messagingSocketPath && info.messagingSocketPath !== a.socket) return {
		live: false,
		why: "another session now owns that process",
		gone: true
	};
	const sid = info?.sessionId ?? info?.id;
	if (sid && a.sessionId && sid !== a.sessionId) return {
		live: false,
		why: "the session changed",
		gone: true
	};
	return {
		live: true,
		why: ""
	};
}
function inboxPoke(a, text) {
	return new Promise((done) => {
		const sock = connect(a.socket);
		let over = false;
		const finish = (ok, why) => {
			if (over) return;
			over = true;
			sock.destroy();
			done({
				ok,
				why
			});
		};
		sock.setTimeout(3e3, () => finish(false, "the inbox did not answer"));
		sock.on("error", (e) => finish(false, `inbox: ${e.code ?? e.message}`));
		sock.on("connect", () => {
			sock.write(JSON.stringify({
				type: "auth",
				token: a.token
			}) + "\n");
			sock.write(JSON.stringify({
				type: "user",
				message: {
					role: "user",
					content: text
				},
				from: "conduit-studio"
			}) + "\n", () => setTimeout(() => finish(true), 150));
		});
	});
}
/** Reaches agents on this computer. */
var localReach = {
	capabilities(a) {
		if (a.kind === "claude-code") return claudeCodeCapabilities(a);
		if (a.pid && !alive(a.pid)) return {
			live: false,
			why: "its session ended",
			gone: true
		};
		return {
			live: false,
			why: "it gets changes when it next checks"
		};
	},
	async poke(a, text) {
		const c = this.capabilities(a);
		if (!c.live) return {
			ok: false,
			why: c.why
		};
		return inboxPoke(a, text);
	}
};
// src/main/studio/kit.ts
/**
* The Studio hook a scene page calls, written into the agent's project by
* studio_kit. Plain TypeScript with no imports, so it fits any page: GSAP,
* Motion Canvas, CSS animations, a canvas loop. The scene hands over how to
* seek and how long it is; the Stage (an iframe in Studio's window) drives it
* with postMessage, and Studio's renderer drives it through window.__studio.
*/
var KIT_FILE = "studio-kit.ts";
var KIT_SOURCE = `// Conduit Studio scene hook. Written by Conduit (studio_kit); safe to commit.
// Call once the scene's timeline exists:
//   attachStudio({ dur: 12, seek: t => { tl.pause().time(t, false) }, tl, w: 1920, h: 1080 })
// dur: seconds. seek(t) must draw the frame at t seconds exactly, every time (no wall clock); return
// nothing, or a Promise when drawing is async. tl: a GSAP timeline, optional. w, h: the frame's
// size in pixels (default 1920×1080); the Stage and the renders use it.
// Things the person can point at: elements the GSAP timeline animates that have an id or a
// data-studio="name" attribute, or with no timeline, every [data-studio] element.
type StudioOpts = { dur: number; seek: (t: number) => unknown; tl?: any; w?: number; h?: number }

export function attachStudio(o: StudioOpts) {
  const w = window as any
  const inStage = parent !== window
  const tell = (type: string, d: Record<string, unknown> = {}) => { if (inStage) parent.postMessage({ studio: type, ...d }, '*') }
  const frames = () => new Promise<void>(r => requestAnimationFrame(() => requestAnimationFrame(() => r())))
  let t = 0, playing = false, t0 = 0, w0 = 0, busy = false
  // only a real Promise is waited for: a GSAP timeline is thenable and settles when it completes
  const show = async (x: number) => { const r = o.seek(x); if (r instanceof Promise) await r }
  const seek = async (x: number) => { t = Math.max(0, Math.min(o.dur, x)); await show(t); await frames(); return t }
  const loop = async () => {
    if (!playing) return
    if (!busy) {
      busy = true
      const x = t0 + (performance.now() - w0) / 1000
      if (x >= o.dur) { playing = false; await seek(o.dur); tell('time', { t, playing: false, ended: true }) }
      else { t = x; await show(t); tell('time', { t, playing: true }) }
      busy = false
    }
    requestAnimationFrame(loop)
  }
  const objects = () => {
    const m = new Map<Element, { sel: string; moves: number[][] }>()
    const key = (el: Element) => el.id ? '#' + el.id : '[data-studio="' + el.getAttribute('data-studio') + '"]'
    if (o.tl && o.tl.getChildren) {
      for (const tw of o.tl.getChildren(true, true, false)) for (const el of tw.targets())
        if (el instanceof Element && (el.id || el.getAttribute('data-studio'))) {
          const k = m.get(el) || { sel: key(el), moves: [] }
          k.moves.push([+tw.startTime().toFixed(2), +(tw.startTime() + tw.duration()).toFixed(2)])
          m.set(el, k)
        }
    } else for (const el of document.querySelectorAll('[data-studio]')) m.set(el, { sel: key(el), moves: [] })
    return [...m.entries()].map(([el, k]) => { const b = el.getBoundingClientRect(); return { ...k, shown: shown(el, b), box: [b.x, b.y, b.width, b.height].map(Math.round) } })
      .filter(k => k.box[2] > 2 && k.box[3] > 2 && k.shown)
  }
  if (w.__studioOff) w.__studioOff()
  const onMessage = async (e: MessageEvent) => {
    const m = e.data || {}
    if (!m.studioCmd) return
    if (m.studioCmd === 'seek') { playing = false; await seek(m.t); tell('time', { t, playing: false, id: m.id }) }
    if (m.studioCmd === 'play') { if (t >= o.dur) t = 0; playing = true; t0 = t; w0 = performance.now(); requestAnimationFrame(loop) }
    if (m.studioCmd === 'pause') { playing = false; tell('time', { t, playing: false }) }
    if (m.studioCmd === 'objects') { playing = false; await seek(m.t ?? t); tell('objects', { list: objects(), t, id: m.id }) }
  }
  const onError = (e: ErrorEvent) => tell('error', { message: String(e.message) })
  addEventListener('message', onMessage)
  addEventListener('error', onError)
  w.__studioOff = () => { removeEventListener('message', onMessage); removeEventListener('error', onError) }
  w.__studio = { dur: o.dur, w: o.w || 1920, h: o.h || 1080, seek, time: () => t }
  tell('ready', { dur: o.dur, w: o.w || 1920, h: o.h || 1080 })
}

// Only what the person can see at this moment: on screen and not faded out.
function shown(el: Element, b: DOMRect) {
  if (b.right < 0 || b.bottom < 0 || b.left > innerWidth || b.top > innerHeight) return false
  let a = 1
  for (let e: Element | null = el; e; e = e.parentElement) {
    const cs = getComputedStyle(e)
    if (cs.visibility === 'hidden' || cs.display === 'none') return false
    a *= parseFloat(cs.opacity || '1')
  }
  return a > 0.08
}
`;
// src/main/studio/server.ts
/**
* Studio's local server, on 127.0.0.1 only, behind a key written to a file
* only this user can read (endpoint.json in Conduit's data folder):
*
* - POST /mcp: the Studio MCP tools, as JSON-RPC. Agents reach it through
*   resources/studio-mcp.js, a stdio bridge any MCP client can start with
*   Conduit's own executable (no Node install). The bridge says who the
*   agent is in the x-studio-agent header; Studio joins it to the
*   production its folder is in.
* - GET /p/<id>/file/<path>: a production's renders, Cuts, frames and shelf
*   files, for the Studio window's players (with byte ranges, for seeking).
* - GET /h/<id>/file/<path>: the same for a film that lives on the Hermes
*   host, fetched from there once and kept (hostFilms.ts).
* - GET /p/<id>/still/<path>: a still of a shelf clip, for its card.
*
* Everything an agent can do goes through the tools: get the person's
* changes, close them, publish to the shelf and fetch from it, write the
* scene hook into its project.
*/
var PROTOCOL = "2025-06-18";
var MIME = {
	".mp4": "video/mp4",
	".png": "image/png",
	".jpg": "image/jpeg",
	".jpeg": "image/jpeg",
	".webp": "image/webp",
	".gif": "image/gif",
	".mp3": "audio/mpeg",
	".wav": "audio/wav",
	".m4a": "audio/mp4",
	".ogg": "audio/ogg",
	".flac": "audio/flac",
	".aac": "audio/aac",
	".json": "application/json",
	".mov": "video/quicktime",
	".m4v": "video/mp4",
	".webm": "video/webm",
	".mkv": "video/x-matroska",
	".avi": "video/x-msvideo"
};
var STUDIO_INSTRUCTIONS = "Conduit Studio: the person directing watches your scene live and sends changes on exact frames, often several at once. When told Studio changes are waiting, call studio_notes. Close each with studio_ack; ask or answer on a note with studio_reply. Use studio_kit once to add the scene hook, studio_publish and studio_fetch for the shared shelf.";
/** A time in a scene: the clip's own frames as { value, rate }, or a number of frames at the Cut's rate. */
var TIME = {
	type: ["number", "object"],
	properties: {
		value: { type: "number" },
		rate: { type: "number" }
	}
};
/** A scene another tool renders: the command, run in the production's folder once the person allows it. */
var RENDER = {
	type: ["object", "null"],
	description: "a command that renders this scene (Remotion, HyperFrames, Blender, FFmpeg, ComfyUI…), run in the production’s folder once the person allows that command line: { cmd, args (with {out}, and any of {fps} {w} {h} {from} {to} {scene}), inputs (files it reads; a change renders it again), ext (mov, webm or mkv when not mp4) }. With {from} or {to} the file covers just the scene’s in to out. null makes it a scene written in code again",
	properties: {
		cmd: { type: "string" },
		args: {
			type: "array",
			items: { type: "string" }
		},
		inputs: {
			type: "array",
			items: { type: "string" }
		},
		ext: {
			type: "string",
			enum: [
				"mp4",
				"mov",
				"webm",
				"mkv"
			]
		}
	}
};
/** A number an operation takes: a constant, or keys of { t (seconds), v, ease }. */
var PARAM = {
	type: ["number", "array"],
	items: {
		type: "object",
		properties: {
			t: { type: "number" },
			v: { type: "number" },
			ease: {
				type: "string",
				enum: [
					"linear",
					"easeIn",
					"easeOut",
					"easeInOut",
					"hold"
				]
			}
		},
		required: ["t", "v"]
	}
};
/** A scene's stack of Studio's own operations; every field any op takes, op saying which apply. */
var OPS = {
	type: ["array", "null"],
	description: "Studio's own operations on the scene, in order, replacing its list (null for none; change one value with set). Every number is a constant or keys [{t, v, ease}], t in seconds into the scene (into the layer, for a layer's placement); ease linear (unless set), easeIn, easeOut, easeInOut or hold. Timing ops pick which source frame each frame shows, in their order: speed {rate} (2 is twice as fast; keys ramp it), reverse, freeze {at: seconds in the clip, for: seconds}, remap {src: keys of seconds in the clip, the last key the scene's end; may go back}. Picture ops then work on the frame in their order: flip {h, v}, crop {left, right, top, bottom: pixels}, transform {x, y (pixels from the centre, right and down), scale (1 as it fits), rotate (degrees, clockwise), anchorX, anchorY (the point it scales and turns about, pixels from the picture's centre), opacity}, shake {amount: pixels, freq: a second, seed}, dip {color: #rrggbb, amount 0 to 1: key it for a flash or a dip to black}, layer {asset or file: a video with alpha or a still; at: seconds into the scene; in: into its own file; for: how long; fit none, contain or cover; blend normal, add, screen or multiply; and a transform's placement}. Pixels are the production's. freeze and a speed under 1 lengthen the scene, so they also hold a clip shorter than its slot: freeze {at: its last moment, for: 0.17} takes a 0.5 s card to 0.67 s. Each op has an id (given, or its name and a number) for set. Colour, keying, text and effects belong to the tools that render scenes",
	items: {
		type: "object",
		properties: {
			op: {
				type: "string",
				enum: [
					"speed",
					"reverse",
					"freeze",
					"remap",
					"flip",
					"crop",
					"transform",
					"shake",
					"dip",
					"layer"
				]
			},
			id: { type: "string" },
			rate: PARAM,
			at: { type: "number" },
			for: { type: "number" },
			in: { type: "number" },
			src: PARAM,
			h: { type: "boolean" },
			v: { type: "boolean" },
			left: PARAM,
			right: PARAM,
			top: PARAM,
			bottom: PARAM,
			x: PARAM,
			y: PARAM,
			scale: PARAM,
			rotate: PARAM,
			anchorX: PARAM,
			anchorY: PARAM,
			opacity: PARAM,
			amount: PARAM,
			freq: PARAM,
			seed: { type: "number" },
			color: { type: "string" },
			asset: { type: "string" },
			version: { type: "number" },
			file: { type: "string" },
			fit: {
				type: "string",
				enum: [
					"none",
					"contain",
					"cover"
				]
			},
			blend: {
				type: "string",
				enum: [
					"normal",
					"add",
					"screen",
					"multiply"
				]
			}
		},
		required: ["op"]
	}
};
var STUDIO_TOOLS = [
	{
		name: "studio_join",
		description: "Join a Conduit Studio production (done by the first Studio call; call again after a restart): the one named by production, else the one this folder belongs to, else the one open in Studio. Your later calls stay with it. Returns the brief: what the production is, how the person sees your work, and the rules. When the person asks you to make a video here and no production is open for this folder, call it with start=true to start one; it shows in their Studio at once.",
		inputSchema: {
			type: "object",
			properties: {
				production: {
					type: "string",
					description: "the name of the production to join, as Studio shows it"
				},
				start: {
					type: "boolean",
					description: "start a production in your working folder if there is none"
				},
				title: {
					type: "string",
					description: "the production’s name, when starting one"
				}
			}
		}
	},
	{
		name: "studio_notes",
		description: "Get the person's open changes for you, oldest first, plus what they pinned (keep: never undo these). Notes that share a batch were decided together: read them all and work out how they affect each other before changing anything. Each has the exact time and frame, the text, the scene ranges or music range it covers (or the sounds under the Cut a range of the sound lane covers: sounds, by id or file), the object pointed at (a CSS selector, with the times the timeline moves it), a pixel region, or what they marked on the frame (marked_px: a point, a circle, a drawn line or a region, in that frame's pixels; on a shelf asset, several numbered marks: marks, each with its n, its frame and at_s on a clip, read with the note's words, which may name them by number), a join between two shots, or the whole film, and the picture of that frame (inline, a region outlined in red, a mark drawn in gold; numbered marks drawn on a picture per frame).",
		inputSchema: {
			type: "object",
			properties: {}
		}
	},
	{
		name: "studio_ack",
		description: "Close a note after handling it, with one line on what you changed. Studio answers with the frames around the change as they look now next to the frame the person saw: check them. done=false says you are still on it, or reopens a note the frames show is not fixed.",
		inputSchema: {
			type: "object",
			properties: {
				id: { type: "string" },
				summary: { type: "string" },
				done: { type: "boolean" }
			},
			required: ["id", "summary"]
		}
	},
	{
		name: "studio_reply",
		description: "Say something to the person in Studio, where they work: on a note's thread (id from studio_notes: ask what they meant, say what you're trying, answer what they wrote there) without closing it, or with no id, a thread of your own about the whole film. They read Studio, not your chat, and their answer comes back on the same thread with the note. An agent Studio started (its Room shows your conversation) says whole-film things in plain words in that conversation instead, and gives an id here.",
		inputSchema: {
			type: "object",
			properties: {
				id: {
					type: "string",
					description: "the note it answers; leave out for a new thread on the whole film"
				},
				text: { type: "string" }
			},
			required: ["text"]
		}
	},
	{
		name: "studio_suggest",
		description: "Suggest a change to the person in Studio, on the picture: at a moment of the Working Cut (at_s, or at_s to to_s for a stretch), pointing at something on that frame (point or box, fractions of the frame), or about the whole film (no at_s). Give plan when the suggestion is a change to the Cut's plan (the fields plan takes: edit, remove, set, audio, music…): Studio checks it now, and the person can try it in the Working Cut, compare before and after, then keep it or dismiss it. Nothing changes until they do, so suggest instead of changing the plan yourself when the call is theirs (taste, timing, what to cut). Their answer comes back on the suggestion's thread, and notes lists what they kept or dismissed.",
		inputSchema: {
			type: "object",
			properties: {
				text: {
					type: "string",
					description: "what you suggest and why, in a line or two"
				},
				at_s: {
					type: "number",
					description: "seconds of the Working Cut it is about"
				},
				to_s: {
					type: "number",
					description: "the end of the stretch it is about, seconds of the Working Cut"
				},
				point: {
					type: "array",
					items: { type: "number" },
					description: "[x, y] on the frame at at_s, each 0 to 1 from the top left"
				},
				box: {
					type: "array",
					items: { type: "number" },
					description: "[x, y, w, h] on the frame at at_s, each 0 to 1 from the top left"
				},
				plan: {
					type: "object",
					description: "what it changes: the plan fields edit, remove, set, audio, music, musicIn, musicGain, musicFadeIn, musicFadeOut"
				}
			},
			required: ["text"]
		}
	},
	{
		name: "studio_publish",
		description: "Put an asset you made for the production (image, clip, audio) on its shelf as soon as it exists, before asking the person about it: they review it in Studio, large and beside its other versions, and approve it, ask for changes (a note to you, on that version) or turn it down. A new version in the same slot never replaces an approved one. When a generator made it (an image, video or music model), always give prompt and tool: the person sees what it was made from beside it. Give the slot its editorial role when you know it, independent of the file type: reference (a look or basis for shots), source (footage or a still meant as a shot), overlay (a picture layered over shots), audio (music or a sound under the Cut), review (a review-only export) or master (a finished cut; give source_cut, the Working Cut key it was exported from). Approved references, reviews and masters are never treated as footage to insert.",
		inputSchema: {
			type: "object",
			properties: {
				path: {
					type: "string",
					description: "the file, absolute or relative to your working folder"
				},
				title: { type: "string" },
				slot: {
					type: "string",
					description: "what it is for, e.g. \"Closing card background\"; versions share a slot"
				},
				note: { type: "string" },
				approved_in_chat: {
					type: "boolean",
					description: "true only when the person told you in your chat that they approve this exact file; Studio shows it as approved in chat until they confirm it there"
				},
				prompt: {
					type: "string",
					description: "the prompt a generator made it from, at most 4000 characters, given every time one did; the person sees it beside the version and in the shot list"
				},
				tool: {
					type: "string",
					description: "the generator that prompt was for, e.g. Midjourney or Kling"
				},
				role: {
					type: "string",
					enum: [
						"reference",
						"source",
						"overlay",
						"audio",
						"review",
						"master"
					],
					description: "what the slot is for editorially, independent of the file type; shared by every version of the slot"
				},
				source_cut: {
					type: "string",
					description: "for a master: the Working Cut key it was exported from, tracked apart from approval"
				}
			},
			required: ["path", "title"]
		}
	},
	{
		name: "studio_classify",
		description: "Give a shelf slot its editorial role, when its intent was missing or changed: reference (look/basis, never inserted), source (footage or a still meant as a shot), overlay (laid over shots), audio (music or sounds under the Cut), review (review-only export) or master (a finished cut, with source_cut: the Working Cut key it was exported from). Roles are independent of file extensions and shared by every version of the slot. Classifying changes no approval and inserts nothing into the Cut.",
		inputSchema: {
			type: "object",
			properties: {
				slot: {
					type: "string",
					description: "the shelf slot to classify"
				},
				role: {
					type: "string",
					enum: [
						"reference",
						"source",
						"overlay",
						"audio",
						"review",
						"master"
					]
				},
				source_cut: {
					type: "string",
					description: "for role master: the Working Cut key it was exported from"
				},
				version: {
					type: "number",
					description: "for role master with source_cut: the version it belongs to (default the approved version, else the newest)"
				}
			},
			required: ["slot", "role"]
		}
	},
	{
		name: "studio_need",
		description: "Ask the person for an asset you can't make yourself (a still, a shot, a sound) that they will make elsewhere: give the slot it fills and the prompt you would give a generator. Studio shows it on the shelf as needed and, with beat, on that shot in the Plan's shot list and under For you to generate, with the prompt to copy; the person may rewrite the prompt before making it. The file they drop on it becomes that slot's version, approved, and you're told at once, with the prompt it was made from when they changed it (and in studio_notes, needs_answered). Asking again for the same slot changes what you give and keeps the rest (kind, shape, seconds, note, beat, tool), and keeps the prompt it replaces.",
		inputSchema: {
			type: "object",
			properties: {
				slot: {
					type: "string",
					description: "what it is for, e.g. \"Lantern sky\"; the plan names it by this slot once it is given"
				},
				prompt: {
					type: "string",
					description: "what to make, as you would prompt an image, video or music generator"
				},
				kind: {
					type: "string",
					enum: [
						"image",
						"video",
						"audio"
					]
				},
				shape: {
					type: "string",
					description: "its shape or size, e.g. 16:9 or 1920x1080"
				},
				seconds: {
					type: "number",
					description: "for a clip or a sound, how long"
				},
				note: {
					type: "string",
					description: "anything else they should know, in a line"
				},
				beat: {
					type: "string",
					description: "the shot it is for: a beat's id on the Board (left out when asking again, it stays)"
				},
				tool: {
					type: "string",
					description: "the generator the prompt is written for, e.g. Midjourney or Kling"
				}
			},
			required: ["slot", "prompt"]
		}
	},
	{
		name: "studio_find",
		description: "Look for assets on the shelf (anyone's): title, slot, version, whether the person approved it, who made it, and a clip's own frame rate (fps). The person sees a clip's frames in the Shelf counted from 0 at that rate: name frames that way.",
		inputSchema: {
			type: "object",
			properties: { query: { type: "string" } }
		}
	},
	{
		name: "studio_fetch",
		description: "Copy a shelf asset into your project. Defaults to the approved version, else the newest. Returns the path written.",
		inputSchema: {
			type: "object",
			properties: {
				slot: {
					type: "string",
					description: "the slot or title from studio_find"
				},
				version: { type: "number" },
				dest: {
					type: "string",
					description: "where in your project, e.g. public/card.png (default: public/<file> when there is a public folder)"
				}
			},
			required: ["slot"]
		}
	},
	{
		name: "studio_status",
		description: "Tell the person what you are doing now: text, one line. For work with several steps, steps is your plan for it in order, each done, now (the one you're on, with progress 0 to 1 when you know it) or next; send it again as you move, and they watch it live in the Room and on the Stage. Leave steps out to change only the line; an empty list clears them. The person sees the line only while you work; when you go quiet, Studio shows the last thing you did instead, and a call after ten minutes quiet clears the line, so set it again when you start new work.",
		inputSchema: {
			type: "object",
			properties: {
				text: { type: "string" },
				steps: {
					type: "array",
					maxItems: 12,
					items: {
						type: "object",
						properties: {
							text: { type: "string" },
							state: {
								type: "string",
								enum: [
									"done",
									"now",
									"next"
								]
							},
							progress: {
								type: "number",
								minimum: 0,
								maximum: 1
							}
						},
						required: ["text", "state"]
					}
				}
			},
			required: ["text"]
		}
	},
	{
		name: "studio_plan",
		description: "Read the Cut's plan, or change it. Scenes play in order, each a scene written in code (just its id), a clip or a still (from the shelf, asset: its slot, optionally version, or a file in this folder; a still shows for out_s seconds), or a scene another tool renders (render: its command, which the person allows once per production; the plan answers how each stands). A scene's in and out are where it starts and stops in its clip: in_s and out_s in seconds, or in and out as the clip's own frames, counted from 0 as the person sees them in the Shelf, { value: 37, rate: 24 } (a plain number is frames at the Cut's rate). xfade_s crossfades it over the scene before. Studio itself flips, crops, moves, retimes, shakes, dips and lays pictures over a scene (ops), so change those numbers here rather than render the shot again; colour, keying, text animation and effects belong to the tools that render scenes. The Cut runs at rate frames a second (30 unless set; set it to the footage's rate, which studio_sources gives, so cuts land on its exact frames). Change one or a few scenes with edit (each scene's id and only what changes; after places it, or a new scene) and take scenes out with remove; scenes replaces the whole plan. music is a shelf audio slot or a file, or null, at musicGain dB with musicFadeIn and musicFadeOut seconds; audio is the sounds under the Cut (effects, a voice), each placed at seconds into the Cut, or into a scene so it moves with it. The plan keeps the exact version it names, so a newer version on the shelf never replaces one silently. Answers with the plan, each time as given and in seconds, and its version: send it back as base_version so a change made against an older plan is refused. link connects Board beats to scenes in one transaction with this change: each { beat, scene, ...the scene's fields } makes or changes that scene (a source range: asset, in_s, out_s, xfade_s...) and sets the beat's scene, validated whole before anything is written. dry_run=true checks the same change and returns the diff (scenes added, removed, reordered or changed; duplicate_ids when the plan lists a scene id more than once; beats linked; settings_changed) without writing the plan or the Board.",
		inputSchema: {
			type: "object",
			properties: {
				edit: {
					type: "array",
					description: "scenes to change or add, by id: only the fields given change (null clears one); after: the scene it follows (\"\" or null for first); a new scene without after goes at the end",
					items: {
						type: "object",
						properties: {
							id: { type: "string" },
							after: { type: ["string", "null"] },
							asset: { type: "string" },
							version: { type: "number" },
							file: { type: "string" },
							in_s: { type: ["number", "null"] },
							out_s: { type: ["number", "null"] },
							xfade_s: { type: ["number", "null"] },
							in: TIME,
							out: TIME,
							xfadeIn: TIME,
							render: RENDER,
							ops: OPS
						},
						required: ["id"]
					}
				},
				remove: {
					type: "array",
					items: { type: "string" },
					description: "ids of scenes to take out of the plan"
				},
				scenes: {
					type: "array",
					description: "the whole plan, replacing it",
					items: {
						type: "object",
						properties: {
							id: { type: "string" },
							asset: {
								type: "string",
								description: "a shelf clip, by slot"
							},
							version: { type: "number" },
							file: {
								type: "string",
								description: "a clip in this folder"
							},
							in_s: {
								type: "number",
								description: "where it starts in its clip, in seconds"
							},
							out_s: {
								type: "number",
								description: "where it stops in its clip, in seconds"
							},
							xfade_s: {
								type: "number",
								description: "crossfade from the scene before, in seconds"
							},
							in: {
								...TIME,
								description: "first frame: the clip’s own, counted from 0, { value, rate }, or a number at the Cut’s rate"
							},
							out: {
								...TIME,
								description: "the frame after the last"
							},
							xfadeIn: {
								...TIME,
								description: "crossfade from the scene before"
							},
							render: RENDER,
							ops: OPS
						},
						required: ["id"]
					}
				},
				rate: {
					type: "number",
					description: "the Cut's frames a second: 23.976, 24, 25, 29.97, 30, 48, 50, 59.94 or 60"
				},
				music: {
					type: ["string", "null"],
					description: "a shelf audio slot or a file in this folder; null for none"
				},
				musicIn: {
					type: "number",
					description: "seconds into the song the Cut's first frame plays (where the song is cut in)"
				},
				musicGain: {
					...PARAM,
					type: [
						"number",
						"array",
						"null"
					],
					description: "the music's level in dB, -60 to 24 (0 as it is), or keys [{t: seconds into the Cut, v: dB}] to duck it under a line"
				},
				musicFadeIn: {
					type: ["number", "null"],
					description: "seconds the music fades in over from the first frame"
				},
				musicFadeOut: {
					type: ["number", "null"],
					description: "seconds the music fades out over before the last frame"
				},
				audio: {
					type: ["array", "null"],
					description: "the sounds under the Cut, replacing the list (null for none; change one value with set): each a shelf asset or a file (audio, or a video's sound), at seconds into the Cut, or into scene (its id) so it moves with it; in and out seconds in its own file; gain dB, or keys [{t: seconds into the sound, v: dB}]; fadeIn and fadeOut seconds; an id (given, or sound1, sound2…). Mixed as they are, never made quieter to fit",
					items: {
						type: "object",
						properties: {
							id: { type: "string" },
							asset: { type: "string" },
							version: { type: "number" },
							file: { type: "string" },
							scene: { type: "string" },
							at: { type: "number" },
							in: { type: "number" },
							out: { type: "number" },
							gain: PARAM,
							fadeIn: { type: "number" },
							fadeOut: { type: "number" }
						}
					}
				},
				set: {
					type: "array",
					description: "values changed alone, each { scene, op (the operation's id), param, value } or { sound (its id), param, value }; value a number, keys [{t, v, ease}], or null to take it away. E.g. { \"scene\": \"s12\", \"op\": \"transform1\", \"param\": \"scale\", \"value\": [{\"t\":0,\"v\":1},{\"t\":3,\"v\":1.1,\"ease\":\"easeInOut\"}] }",
					items: {
						type: "object",
						properties: {
							scene: { type: "string" },
							op: { type: "string" },
							sound: { type: "string" },
							param: { type: "string" },
							value: { type: [
								"number",
								"array",
								"string",
								"boolean",
								"null"
							] }
						},
						required: ["param"]
					}
				},
				link: {
					type: "array",
					description: "beats linked to scenes in the same transaction: each names a Board beat (beat) and the scene it makes or changes (scene), plus any scene fields (asset, version, file, in_s, out_s, xfade_s, in, out, xfadeIn, ops, render); validated whole with the rest of the change before anything is written",
					items: {
						type: "object",
						properties: {
							beat: {
								type: "string",
								description: "the Board beat id"
							},
							scene: {
								type: "string",
								description: "the scene id to make or change"
							},
							asset: { type: "string" },
							version: { type: "number" },
							file: { type: "string" },
							in_s: { type: ["number", "null"] },
							out_s: { type: ["number", "null"] },
							xfade_s: { type: ["number", "null"] },
							in: TIME,
							out: TIME,
							xfadeIn: TIME,
							render: RENDER,
							ops: OPS
						},
						required: ["beat", "scene"]
					}
				},
				dry_run: {
					type: "boolean",
					description: "true: check the change and return its diff without writing the plan or the Board"
				},
				base_version: {
					type: "string",
					description: "the plan version (from the last answer) this change is made against: refused if the plan changed since, so two agents never undo each other"
				},
				page: {
					type: ["string", "null"],
					description: "the scene page's address (your dev server); null for none"
				}
			}
		}
	},
	{
		name: "studio_frames",
		description: "Look at a Cut: its frames at given seconds (at_s, up to 12), each from its scene's own clip or page at the production's full size when that is what the Cut shows, or a contact sheet of a stretch (from_s, to_s, count up to 48) from the Cut itself. Each picture says which scene and how far into it. Check a trim, a crossfade or a whole pass without copying the Cut anywhere. With scene, look at that scene's own frames instead, at scene-local seconds (at_s) or 0-based frames (frame, at the Cut's rate; frame needs scene): read-only, it never moves the Stage's playhead. Read the Stage's selected scene with studio_stage_state.",
		inputSchema: {
			type: "object",
			properties: {
				cut: {
					type: "string",
					description: "working (default), approved, or a saved pass by its name"
				},
				scene: {
					type: "string",
					description: "a scene id from the plan: return that scene's own frames at scene-local at_s or frame"
				},
				at_s: {
					type: ["number", "array"],
					items: { type: "number" },
					description: "seconds in the Cut, or with scene, seconds into that scene"
				},
				frame: {
					type: ["number", "array"],
					items: { type: "number" },
					description: "with scene (required for frame): a 0-based frame in that scene at the Cut's rate, or a list (up to 12)"
				},
				full: {
					type: "boolean",
					description: "false: the Cut’s own frames at its preview size, as assembled"
				},
				from_s: { type: "number" },
				to_s: { type: "number" },
				count: {
					type: "number",
					description: "frames on the contact sheet (default 12)"
				}
			}
		}
	},
	{
		name: "studio_stage_state",
		description: "Read what the Stage has selected, without changing it: the scene id and its version, the Stage URL, the scene page address, the frame size, duration and Cut rate, and every scene in the plan with the one on the Stage marked. The playhead is not persisted: to look at a scene-local moment use studio_frames with scene and at_s or frame; use studio_notes for the person's changes pinned to the live Stage.",
		inputSchema: {
			type: "object",
			properties: {}
		}
	},
	{
		name: "studio_rhythm",
		description: "The rhythm of the Cut's music, apart from the Board's story beats: the beats and hits of the Cut's music, in seconds into the Cut (the song's own seconds less musicIn), with its tempo, and each cut between scenes in the Working Cut with the beat nearest it: off_s and off_frames say how far the beat is from the cut, so moving the scene before's out by that much puts the cut on the beat (the cuts after it move with it). hits_s are the song's clear accents (drums, stabs), for a cut that should land on one. steadiness, 0 to 1, says how clearly the song keeps a pulse; under about 0.2 cut on hits. also_bpm, when given, is twice or half bpm, which the song counts nearly as well (a fast song felt in half time): for twice, add the midpoints of beats_s; for half, keep every other beat. source finds them in another song or clip instead, in its own seconds. Studio finds them itself, once per file.",
		inputSchema: {
			type: "object",
			properties: {
				source: {
					type: "string",
					description: "a song or clip as studio_sources names it, or a shelf slot (default: the Cut's music)"
				},
				from_s: {
					type: "number",
					description: "only from here, seconds"
				},
				to_s: {
					type: "number",
					description: "only up to here, seconds"
				}
			}
		}
	},
	{
		name: "studio_sources",
		description: "The production's footage and audio: every clip and song in the plan, on the shelf and in the folder, how long each is, a video's own frame rate, which stretches the Cut uses (by scene, or the music) and which it leaves out, and whether it has a transcript. Use it to find a better take or an unused moment, and to read what the person means when a change points at a source. query and kind narrow the list. copies marks files that are the same clip as another (an upscale, a second export): the list then shows only the one kept, with its copies, unless the plan uses a copy.",
		inputSchema: {
			type: "object",
			properties: {
				query: {
					type: "string",
					description: "only sources whose name or file has these words"
				},
				kind: {
					type: "string",
					enum: ["video", "audio"]
				},
				copies: {
					type: "array",
					description: "file is a copy of of (of null unmarks it)",
					items: {
						type: "object",
						properties: {
							file: { type: "string" },
							of: { type: ["string", "null"] }
						},
						required: ["file", "of"]
					}
				}
			}
		}
	},
	{
		name: "studio_transcript",
		description: "Read a source's transcript, or write it: segments of { start, end (the source's seconds), text, speaker }. Write one for footage with speech (from your own transcription), so the person can read along, see which words the Cut keeps and point at lines.",
		inputSchema: {
			type: "object",
			properties: {
				source: {
					type: "string",
					description: "the source as studio_sources names it (its file, or a shelf slot)"
				},
				segments: {
					type: "array",
					minItems: 1,
					items: {
						type: "object",
						properties: {
							start: { type: "number" },
							end: { type: "number" },
							text: { type: "string" },
							speaker: { type: "string" }
						},
						required: [
							"start",
							"end",
							"text"
						]
					}
				}
			},
			required: ["source"]
		}
	},
	{
		name: "studio_board",
		description: "Read the Board, or lay it out: the idea (the film in a sentence or two: what happens, its look, its length; the Board shows it first) and the film's beats in order, which the person sees as the Plan's shot list: each { id, title, what (what happens, or the line said), camera (how it's shot: framing, lens, move), seconds (how long it should run), refs (shelf slots it follows: a reference, a product photo, a style frame), scene (the plan's scene that makes it, once there is one) }, at most 200 beats, each id and scene at most 64 characters, title and camera 120, what 2000, refs 12. Useful, never required: lay it out when the person wants to plan before making, keep each beat's scene in step as you build, and name a beat in studio_need so its prompts show on that shot.",
		inputSchema: {
			type: "object",
			properties: {
				idea: {
					type: ["string", "null"],
					description: "the film in a sentence or two, at most 600 characters; null clears it; left out, it stays"
				},
				beats: {
					type: "array",
					description: "the whole Board, in order; it replaces the one there (left out, the beats stay)",
					items: {
						type: "object",
						properties: {
							id: { type: "string" },
							title: { type: "string" },
							what: { type: "string" },
							camera: { type: "string" },
							seconds: { type: "number" },
							refs: {
								type: "array",
								items: { type: "string" }
							},
							scene: { type: "string" }
						},
						required: ["id", "title"]
					}
				}
			}
		}
	},
	{
		name: "studio_page",
		description: "Read or write the film's Plan: pages of Markdown in the production's Plan folder that hold the film written down, so anyone who joins knows what's going on. Start here (what the film is, where it stands, what's next, the rules a newcomer must keep) is handed whole to every agent that joins; others: Script (dialogue, narration, lyrics with their times, on-screen text, each under the shot it belongs to), Characters and look, Decisions (what was chosen, what was turned down and why), and any page you name. Studio keeps a where-it-stands part of Start here up to date itself; don't write it. No page: lists the pages and where the film stands. page alone: reads it (version: an earlier one, 1 the newest). page with text: replaces it whole; with append=true adds text at its end (a decision as it's made). The person reads and edits these pages in Studio, and every version is kept. Keep them true as the film changes, writing a thing down in the turn it's settled with the person, not at the end: they are how the next agent learns the film, and how the person sees you understood.",
		inputSchema: {
			type: "object",
			properties: {
				page: {
					type: "string",
					description: "the page, e.g. \"Start here\", \"Script\", \"Decisions\""
				},
				text: {
					type: "string",
					description: "the page in Markdown, at most 100,000 characters (or, with append, what to add)"
				},
				append: {
					type: "boolean",
					description: "add text at the end of the page instead of replacing it"
				},
				version: {
					type: "number",
					description: "read an earlier version: 1 is the newest"
				}
			}
		}
	},
	{
		name: "studio_kit",
		description: `Write the Studio scene hook (${KIT_FILE}) into your project, so the Stage can play, seek and point at your scene and Studio can render it. Call attachStudio({ dur, seek, tl }) once the timeline exists; seek(t) must draw exactly the frame at t seconds.`,
		inputSchema: {
			type: "object",
			properties: { dest: {
				type: "string",
				description: `default: src/${KIT_FILE}`
			} }
		}
	}
];
/**
* An older copy of a tool (a chat keeps the definitions it started with) sends a field it doesn't know, or knows
* by an older shape, as text: a list or object written as JSON is taken as that, "null" as null where null is one of
* its kinds, and anything else is refused saying it came as text, never as a complaint about what's inside. Where
* text is one of its kinds too, only "null" and a JSON list (where a list is) are taken; other text stays text.
*/
function argsFromText(schema, args) {
	const fix = (s, v, path) => {
		if (!s) return v;
		const kinds = Array.isArray(s.type) ? s.type : typeof s.type === "string" ? [s.type] : [];
		const list = kinds.includes("array");
		const obj = kinds.includes("object");
		if (typeof v === "string" && kinds.includes("string")) {
			if (v.trim() === "null" && kinds.includes("null")) return null;
			if (list && v.trim().startsWith("[")) try {
				const parsed = JSON.parse(v);
				if (Array.isArray(parsed)) v = parsed;
			} catch {}
		} else if (typeof v === "string") {
			if (v.trim() === "null" && kinds.includes("null")) return null;
			if (list || obj) {
				const what = list ? "a list" : "an object";
				let parsed;
				try {
					parsed = JSON.parse(v);
				} catch {
					throw new EditError(`${path} arrived as text, not ${what}; send ${what} itself`);
				}
				if (!(list && Array.isArray(parsed) || obj && !!parsed && typeof parsed === "object" && !Array.isArray(parsed))) throw new EditError(`${path} arrived as text, not ${what}; send ${what} itself`);
				v = parsed;
			}
		}
		if (Array.isArray(v) && s.items) return v.map((x, i) => fix(s.items, x, `${path} ${i + 1}`));
		if (v && typeof v === "object" && !Array.isArray(v) && s.properties) {
			const o = { ...v };
			for (const [k, sub] of Object.entries(s.properties)) if (k in o) o[k] = fix(sub, o[k], path ? `${path} ${k}` : k);
			return o;
		}
		return v;
	};
	return fix(schema, args, "");
}
/**
* studio_plan's fields as Studio takes them now, in words. A chat can keep the tool definitions it started with
* (claude.ai does: a restart brings new tools, not changed ones), so the join answer carries this, where any
* client reaches it.
*/
function planReference() {
	const plan = STUDIO_TOOLS.find((t) => t.name === "studio_plan").inputSchema.properties;
	const line = (k, v) => `${k}${v.description ? `: ${v.description}` : ""}`;
	const scene = plan.scenes?.items?.properties ?? {};
	const edit = plan.edit?.items?.properties ?? {};
	return [
		"studio_plan as Studio takes it now. Your copy of the tool may be older; these fields work whatever it shows. Send lists as lists and null as null, never as text.",
		"Fields: " + Object.entries(plan).map(([k, v]) => line(k, v)).join(" | "),
		"A scene (in scenes, or in edit, which also takes after): " + Object.entries({
			...scene,
			...edit
		}).filter(([k]) => k !== "ops").map(([k, v]) => line(k, scene[k] ?? v)).join(" | "),
		`ops: ${OPS.description}`
	].join("\n");
}
var StudioServer = class {
	hub;
	key = randomBytes(24).toString("hex");
	server = null;
	port = 0;
	joined = /* @__PURE__ */ new Map();
	/** The production a local agent joined, so its later calls stay there wherever its folder is. */
	chose = /* @__PURE__ */ new Map();
	/** A file of a film that lives on the Hermes host, fetched to this computer (hostFilms.ts), else null. */
	hostFile = null;
	/** A host film's video or sound, streamed from the host as the player asks for it (hostFilms.ts), else null. */
	hostStream = null;
	constructor(hub) {
		this.hub = hub;
	}
	/** Listens on a free port; `endpointFiles` get its address and key (only this user can read them). */
	async start(endpointFiles = []) {
		const server = createServer((req, res) => void this.handle(req, res).catch((e) => send(res, 500, { error: String(e.message) })));
		await new Promise((ok, fail) => {
			server.once("error", fail);
			server.listen(0, "127.0.0.1", () => ok());
		});
		this.server = server;
		this.port = server.address().port;
		const said = JSON.stringify({
			url: `http://127.0.0.1:${this.port}`,
			key: this.key,
			pid: process.pid
		});
		endpointFiles.forEach((file, i) => {
			try {
				mkdirSync(dirname(file), {
					recursive: true,
					mode: 448
				});
				writeFileSync(file, said, { mode: 384 });
			} catch (e) {
				if (i === 0) {
					server.close();
					this.server = null;
					throw e;
				}
				console.warn(`Conduit Studio: couldn't write its address to ${file}:`, e.message);
			}
		});
		return this.port;
	}
	stop() {
		this.server?.close();
		this.server = null;
	}
	/** The base address of a production's files, key included, for the window's players. */
	filesBase(id) {
		return `http://127.0.0.1:${this.port}/p/${encodeURIComponent(id)}/file?k=${this.key}`;
	}
	/** The same for a film that lives on the Hermes host: its files come from there (hostFilms.ts). */
	hostFilesBase(id) {
		return `http://127.0.0.1:${this.port}/h/${encodeURIComponent(id)}/file?k=${this.key}`;
	}
	authorized(req, url) {
		const given = (req.headers.authorization ?? "").replace(/^Bearer\s+/i, "") || url.searchParams.get("k") || "";
		const a = Buffer.from(given);
		const b = Buffer.from(this.key);
		return a.length === b.length && timingSafeEqual(a, b);
	}
	async handle(req, res) {
		const url = new URL(req.url ?? "/", "http://127.0.0.1");
		if (req.headers.origin && req.headers.origin !== "null") return send(res, 403, { error: "no" });
		if (!this.authorized(req, url)) return send(res, 401, { error: "Studio needs its key" });
		const file = /^\/p\/([^/]+)\/file\/(.+)$/.exec(url.pathname);
		if (req.method === "GET" && file) return this.serveFile(req, res, decodeURIComponent(file[1]), file[2].split("/").map(decodeURIComponent).join("/"));
		const still = /^\/p\/([^/]+)\/still\/(.+)$/.exec(url.pathname);
		if (req.method === "GET" && still) {
			const f = await this.hub.byId(decodeURIComponent(still[1]))?.shelfStill(still[2].split("/").map(decodeURIComponent).join("/"));
			if (!f) return send(res, 404, { error: "no still of that clip" });
			return this.serveAbs(req, res, f);
		}
		const hosted = /^\/h\/([^/]+)\/file\/(.+)$/.exec(url.pathname);
		if (req.method === "GET" && hosted) {
			const id = decodeURIComponent(hosted[1]);
			const rel = hosted[2].split("/").map(decodeURIComponent).join("/");
			const stop = new AbortController();
			res.on("close", () => stop.abort());
			let streamed = null;
			try {
				streamed = await this.hostStream?.(id, rel, String(req.headers.range ?? ""), stop.signal) ?? null;
			} catch (e) {
				const code = e.code;
				if (code === 404) return send(res, 404, { error: "no such file" });
				if (code === 416) return send(res, 416, { error: "range not satisfiable" });
				return send(res, 502, { error: e.message });
			}
			if (streamed && "file" in streamed) return this.serveAbs(req, res, streamed.file);
			if (streamed) return relay(res, streamed.response, MIME[extname(rel).toLowerCase()] ?? "application/octet-stream");
			let f = null;
			try {
				f = await this.hostFile?.(id, rel) ?? null;
			} catch (e) {
				return send(res, 502, { error: e.message });
			}
			if (!f) return send(res, 404, { error: "no such file" });
			return this.serveAbs(req, res, f);
		}
		const source = /^\/p\/([^/]+)\/source$/.exec(url.pathname);
		if (req.method === "GET" && source) {
			const f = this.hub.byId(decodeURIComponent(source[1]))?.sourceForWindow(url.searchParams.get("f") ?? "");
			if (!f) return send(res, 404, { error: "no such source" });
			return this.serveAbs(req, res, f);
		}
		const clip = /^\/p\/([^/]+)\/(clip|src)\/([^/]+)$/.exec(url.pathname);
		if (req.method === "GET" && clip) {
			const p = this.hub.byId(decodeURIComponent(clip[1]));
			const scene = decodeURIComponent(clip[3]);
			const f = p?.mediaFile(scene);
			if (!p || !f) return send(res, 404, { error: "no such clip" });
			if (clip[2] === "src") return this.serveAbs(req, res, f);
			res.writeHead(200, {
				"content-type": "text/html; charset=utf-8",
				"cache-control": "no-store",
				"content-security-policy": "default-src 'none'; media-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
			});
			res.end(clipPage(`/p/${encodeURIComponent(p.id)}/src/${encodeURIComponent(scene)}?k=${this.key}&v=${encodeURIComponent(url.searchParams.get("v") ?? "")}`, p.stageSize()));
			return;
		}
		if (req.method === "POST" && url.pathname === "/mcp") {
			const msg = JSON.parse(await body(req) || "{}");
			let info = {};
			try {
				info = JSON.parse(String(req.headers["x-studio-agent"] ?? "{}"));
			} catch {}
			const reply = await this.rpc(msg, info);
			if (reply === null) {
				res.writeHead(202).end();
				return;
			}
			return send(res, 200, reply);
		}
		send(res, 404, { error: "not found" });
	}
	/** The Stage's player page for a clip scene: a production's address with the key. */
	clipPage(id, scene) {
		return `http://127.0.0.1:${this.port}/p/${encodeURIComponent(id)}/clip/${encodeURIComponent(scene)}?k=${this.key}`;
	}
	serveFile(req, res, id, rel) {
		const f = this.hub.byId(id)?.fileFor(rel);
		if (!f) return send(res, 404, { error: "no such file" });
		this.serveAbs(req, res, f);
	}
	serveAbs(req, res, f) {
		const size = statSync(f).size;
		const type = MIME[extname(f).toLowerCase()] ?? "application/octet-stream";
		const range = /^bytes=(\d*)-(\d*)$/.exec(String(req.headers.range ?? ""));
		if (range && (range[1] || range[2])) {
			const a = range[1] ? Number(range[1]) : Math.max(0, size - Number(range[2]));
			const b = range[1] && range[2] ? Math.min(size - 1, Number(range[2])) : size - 1;
			if (a > b || a >= size) {
				res.writeHead(416, { "content-range": `bytes */${size}` }).end();
				return;
			}
			res.writeHead(206, {
				"content-type": type,
				"content-length": b - a + 1,
				"content-range": `bytes ${a}-${b}/${size}`,
				"accept-ranges": "bytes",
				"cache-control": "no-cache"
			});
			answer(res, f, a, b);
			return;
		}
		res.writeHead(200, {
			"content-type": type,
			"content-length": size,
			"accept-ranges": "bytes",
			"cache-control": "no-cache"
		});
		answer(res, f);
	}
	/** One JSON-RPC message; null for a notification. */
	async rpc(m, info) {
		const ok = (result) => ({
			jsonrpc: "2.0",
			id: m.id,
			result
		});
		if (m.id === void 0) return null;
		switch (m.method) {
			case "initialize": return ok({
				protocolVersion: m.params?.protocolVersion || PROTOCOL,
				capabilities: { tools: {} },
				serverInfo: {
					name: "conduit-studio",
					version: "1"
				},
				instructions: STUDIO_INSTRUCTIONS
			});
			case "ping": return ok({});
			case "tools/list": return ok({ tools: STUDIO_TOOLS });
			case "tools/call": {
				const name = m.params?.name ?? "";
				try {
					const out = await this.call(name, m.params?.arguments ?? {}, info);
					const images = out.images ?? [];
					const { images: _i, ...rest } = out;
					return ok({ content: [{
						type: "text",
						text: JSON.stringify(rest, null, 1)
					}, ...images.flatMap((i) => [{
						type: "text",
						text: i.caption
					}, {
						type: "image",
						data: i.b64,
						mimeType: i.mime
					}])] });
				} catch (e) {
					return ok({
						isError: true,
						content: [{
							type: "text",
							text: String(e.message)
						}]
					});
				}
			}
			default: return {
				jsonrpc: "2.0",
				id: m.id,
				error: {
					code: -32601,
					message: `unknown method ${m.method}`
				}
			};
		}
	}
	agentKey(p, info) {
		if (info.kind === "hermes") return `${p.id}:hermes:${info.host ?? ""}:${info.profile ?? ""}`;
		return `${p.id}:${info.sessionId ?? `${info.pid ?? ""}:${info.cwd ?? ""}:${info.name ?? ""}`}`;
	}
	/** Joins the agent on its first call, and after Conduit restarted. */
	ensure(p, info, force = false) {
		const k = this.agentKey(p, info);
		let id = this.joined.get(k);
		const was = id ? p.agentById(id) : void 0;
		if (force || !id || !p.touch(id) || info.kind === "hermes" && info.sessionId && was?.sessionId !== info.sessionId && (!was?.chat || !!was.chatName && !!info.chatTitle?.startsWith(was.chatName))) {
			const kind = info.kind ?? (info.socket || info.sessionId ? "claude-code" : "mcp");
			id = p.join({
				...info,
				kind,
				name: info.name || (kind === "claude-code" ? "Claude" : "Agent")
			}).id;
			this.joined.set(k, id);
		}
		return id;
	}
	async call(name, a, info) {
		return (await this.callFor(name, a, info)).out;
	}
	/** The production an agent's call went to, a Hermes bot's (no folder here: it names one or starts one) or a local agent's (by its folder). */
	productionFor(name, a, info) {
		const str = (k) => typeof a[k] === "string" && a[k].trim() ? a[k].trim() : void 0;
		if (info.kind === "hermes") {
			const named = str("production") ?? (a.start === true ? str("title") : void 0);
			let p = named ? this.hub.byTitle(named) : this.hub.forAgent(info);
			if (!p && name === "studio_join" && a.start === true) p = this.hub.startRemote(str("title") ?? named ?? "New production");
			if (!p) throw new Error(named ? `No Conduit Studio production is called "${named}". Join with start=true and that title to start it, or ask the person which one.` : "No Conduit Studio production is open. Join with start=true and a title to start one when the person asks you to, or ask them to open one in Studio.");
			return p;
		}
		const cwd0 = info.cwd && isAbsolute(info.cwd) ? info.cwd : null;
		const named = name === "studio_join" ? str("production") ?? (a.start === true ? str("title") : void 0) : void 0;
		const who = info.sessionId ?? `${info.pid ?? ""}:${info.cwd ?? ""}:${info.name ?? ""}`;
		const kept = this.chose.get(who);
		const byName = named ? this.hub.byTitle(named) : void 0;
		let p = byName ?? (info.production ? this.hub.byId(info.production) : (kept && name !== "studio_join" ? this.hub.byId(kept) : void 0) ?? this.hub.forAgent(info));
		if (named && !byName && a.start !== true) throw new Error(`No Conduit Studio production is called "${named}". Ask the person which one, or join without a name for the one open in Studio.`);
		const near = p && cwd0 && !relative(p.folder, cwd0).startsWith("..");
		if (name === "studio_join" && a.start === true && !byName && cwd0 && !near) p = this.hub.start(cwd0, str("title") ?? named);
		else if (named && !byName && str("production")) throw new Error(near ? `No Conduit Studio production is called "${named}", and this folder already belongs to "${p.title}". Join that one by its name, or start yours from a folder of its own.` : `No Conduit Studio production is called "${named}", and there's no folder to start it in. Ask the person which one, or start it from the folder it should live in.`);
		if (!p) throw new Error("No Conduit Studio production is open for this folder. Call studio_join with start=true to start one here, or ask the person to open the folder in Conduit Studio.");
		if (name === "studio_join") this.chose.set(who, p.id);
		return p;
	}
	async callFor(name, a, info) {
		const p = this.productionFor(name, a, info);
		return {
			production: p,
			out: await this.run(p, name, a, info)
		};
	}
	async run(p, name, raw, info) {
		const tool = STUDIO_TOOLS.find((t) => t.name === name);
		const a = tool ? argsFromText(tool.inputSchema, raw) : raw;
		const remote = info.kind === "hermes";
		const agent = this.ensure(p, info, name === "studio_join");
		const cwd = !remote && info.cwd && isAbsolute(info.cwd) ? info.cwd : p.folder;
		const str = (k) => typeof a[k] === "string" ? a[k] : void 0;
		const out = await (async () => {
			switch (name) {
				case "studio_join": return remote ? {
					production: p.title,
					you: agent,
					brief: p.brief(true, {
						agent,
						from: info.sessionId
					}),
					...p.handover(true),
					plan_reference: planReference()
				} : {
					production: p.title,
					folder: p.folder,
					you: agent,
					brief: p.brief(false, { agent }),
					...p.handover(),
					plan_reference: planReference()
				};
				case "studio_page": {
					const page = str("page")?.trim();
					if (a.text !== void 0 && typeof a.text !== "string") throw new Error("text is the page in Markdown, as text");
					if (page && typeof a.text === "string") {
						const writer = p.touch(agent);
						return {
							ok: true,
							...p.writePage(writer?.name ?? "an agent", page, a.text, {
								append: a.append === true,
								agent: writer?.id
							})
						};
					}
					if (!page && typeof a.text === "string") throw new Error("page is the page to write, e.g. \"Start here\"");
					return p.pageFor(page || void 0, typeof a.version === "number" ? Math.floor(a.version) : void 0);
				}
				case "studio_notes": return p.openNotes(agent);
				case "studio_ack": {
					const r = await p.ack(agent, str("id") ?? "", str("summary") ?? "", a.done !== false);
					if (!r) throw new Error(`no open note ${str("id")} for you; studio_notes lists yours`);
					return r;
				}
				case "studio_reply": {
					const id = str("id")?.trim() || void 0;
					const pinned = !id ? p.agentById(agent) : void 0;
					if (pinned?.chat) throw new Error(`id is the note you answer. Say anything about the whole film in your chat for this film${pinned.chatName ?? filmChatTitle(p.title) ? ` ("${pinned.chatName ?? filmChatTitle(p.title)}")` : ""}: the person reads it in Studio's Room.`);
					if (pinned && roomTalk(pinned) === "stream") throw new Error("id is the note you answer. Say anything about the whole film in plain words in this conversation: the person reads it in Studio's Room and answers you here.");
					const n = p.say(agent, id, str("text") ?? "");
					if (!n) throw new Error(id ? `no note ${id} for you; ${remote ? "notes" : "studio_notes"} lists yours` : "text is what you want to say");
					return {
						ok: true,
						note: n.id
					};
				}
				case "studio_suggest": {
					p.touch(agent);
					const n = await p.suggest(agent, a, { files: !remote });
					return {
						ok: true,
						note: n.id,
						what: describeAnchor(n),
						...n.suggest?.plan ? { checked: "the plan change holds; the person can try it" } : {}
					};
				}
				case "studio_publish": {
					const f = resolve(cwd, str("path") ?? "");
					if (!existsSync(f) || !statSync(f).isFile()) throw new Error(`no such file: ${f}`);
					const by = p.touch(agent)?.name ?? "an agent";
					const e = p.publish(by, f, {
						title: str("title") || basename(f),
						slot: str("slot"),
						note: str("note"),
						agent,
						saidApproved: a.approved_in_chat === true,
						prompt: str("prompt"),
						tool: str("tool"),
						role: str("role"),
						sourceCut: str("source_cut")
					});
					return {
						id: e.id,
						slot: e.slot,
						title: e.title,
						version: e.version,
						unchanged: e.unchanged ?? false,
						approved: e.approved,
						...e.role ? { role: e.role } : {},
						...e.sourceCut ? { source_cut: e.sourceCut } : {},
						...e.mine ? {} : !e.prompt ? { prompt_missing: "No prompt given. If a generator made this, publish the same file again with prompt (and tool): it is kept on this version, and the person sees it beside it." } : !e.tool ? { prompt_missing: "No tool given. Publish the same file again with tool, the generator the prompt was for: it is kept on this version, beside the prompt." } : {}
					};
				}
				case "studio_classify": {
					const by = p.touch(agent)?.name ?? "an agent";
					const c = p.classify(str("slot") ?? "", str("role"), {
						sourceCut: str("source_cut"),
						version: a.version
					});
					p.log(`${by} classified “${c.slot}” as ${c.role}${c.sourceCut ? ` (from Cut ${c.sourceCut})` : ""}`);
					const { sourceCut, ...rest } = c;
					return {
						ok: true,
						...rest,
						...sourceCut ? { source_cut: sourceCut } : {}
					};
				}
				case "studio_need":
					p.touch(agent);
					return {
						ok: true,
						slot: p.need(agent, a).slot,
						waiting: "the person makes it elsewhere and drops it on that slot in Studio; you are told when they do"
					};
				case "studio_find": {
					const q = (str("query") ?? "").toLowerCase();
					return { assets: p.shelfView().filter((e) => !q || `${e.title} ${e.slot} ${e.note} ${e.by} ${e.prompt ?? ""}`.toLowerCase().includes(q)).map((e) => ({
						title: e.title,
						slot: e.slot,
						version: e.version,
						approved: e.approved,
						by: e.by,
						kind: e.kind,
						note: e.note || void 0,
						...e.prompt ? { prompt: e.prompt } : {},
						...e.tool ? { tool: e.tool } : {},
						...e.fps ? { fps: e.fps } : {},
						...e.role ? { role: e.role } : {},
						...e.sourceCut ? { source_cut: e.sourceCut } : {}
					})) };
				}
				case "studio_fetch": {
					const e = p.pickAsset(str("slot") ?? "", typeof a.version === "number" ? a.version : void 0);
					if (!e) throw new Error(`nothing on the shelf called ${str("slot")}; ${remote ? "find" : "studio_find"} lists what is there`);
					const fileName = `${(e.slot || e.title).replace(/[^\w.-]+/g, "-").toLowerCase()}${extname(e.file)}`;
					if (remote) return {
						upload: e.file,
						file: fileName,
						title: e.title,
						version: e.version,
						approved: e.approved
					};
					const dest = resolve(cwd, str("dest") ?? (existsSync(join(cwd, "public")) ? join("public", fileName) : fileName));
					const inside = relative(cwd, dest);
					if (inside.startsWith("..") || isAbsolute(inside)) throw new Error("dest must be inside your project folder");
					mkdirSync(dirname(dest), { recursive: true });
					copyFileSync(e.file, dest);
					return {
						wrote: dest,
						title: e.title,
						version: e.version,
						approved: e.approved
					};
				}
				case "studio_status":
					p.setStatus(agent, (str("text") ?? "").slice(0, 200), cleanSteps(a.steps));
					return { ok: true };
				case "studio_sources": {
					if (a.copies !== void 0) p.markCopies(a.copies, {
						files: !remote,
						by: p.touch(agent)?.name ?? "an agent"
					});
					const words = (str("query") ?? "").toLowerCase().split(/\s+/).filter(Boolean);
					const kind = str("kind");
					const all = p.sources();
					const shown = all.filter((x) => (!kind || x.kind === kind) && words.every((w) => `${x.name} ${x.file}`.toLowerCase().includes(w)));
					const hidden = all.reduce((n, x) => n + (x.copies?.length ?? 0), 0);
					const local = (f) => remote && isAbsolute(f) ? basename(f) : f;
					return {
						sources: shown.map((x) => ({
							...x,
							file: local(x.file),
							...x.copies ? { copies: x.copies.map(local) } : {}
						})),
						...shown.length < all.length ? { left_out: `${all.length - shown.length} of ${all.length} sources don't match` } : {},
						...hidden ? { copies_hidden: hidden } : {}
					};
				}
				case "studio_transcript": return p.transcript(str("source") ?? "", a.segments, {
					files: !remote,
					by: p.touch(agent)?.name ?? "an agent"
				});
				case "studio_board":
					if (a.beats !== void 0 || a.idea !== void 0) return p.setBoardFrom(a.beats, p.touch(agent)?.name ?? "an agent", a.idea);
					return p.boardView();
				case "studio_plan": {
					const by = p.touch(agent)?.name ?? "an agent";
					if (a.dry_run === true) return p.dryRunPlan(a, { files: !remote });
					const before = p.plan().scenes.map((x) => x.id);
					const linked = changesPlan(a, remote) ? p.setPlanFrom(a, {
						files: !remote,
						by
					}) : {};
					const now = new Set(p.plan().scenes.map((x) => x.id));
					const dropped = before.filter((id) => !now.has(id));
					const lag = p.outOfStep();
					return {
						...p.planView(),
						...dropped.length ? { dropped } : {},
						...lag.length ? { out_of_step: lag } : {},
						..."linked" in linked && linked.linked ? { linked: linked.linked } : {}
					};
				}
				case "studio_rhythm": return await p.rhythmView(a, { files: !remote });
				case "studio_frames": return await p.framesFor(a);
				case "studio_stage_state": return p.stageState();
				case "studio_kit": {
					if (remote) throw new Error("Scenes written in code need an agent on the person's computer for now: publish clips and lay them out with plan.");
					const dest = resolve(cwd, str("dest") ?? join("src", "studio-kit.ts"));
					const inside = relative(cwd, dest);
					if (inside.startsWith("..") || isAbsolute(inside)) throw new Error("dest must be inside your project folder");
					mkdirSync(dirname(dest), { recursive: true });
					writeFileSync(dest, KIT_SOURCE);
					return {
						wrote: dest,
						next: `Import attachStudio from it in the scene's entry and call it once the timeline exists, e.g. attachStudio({ dur: tl.duration(), seek: t => { tl.pause().time(t, false) }, tl, w: 1920, h: 1080 }) (w and h: the frame's size). Give each scene its own file under a scenes${sep} folder and read the scene id from the page's ?s= parameter, so Studio can show and render each scene by itself. List the scenes in .conduit-studio${sep}cut.json, with the dev server's address: { "page": "http://127.0.0.1:5173/", "scenes": [{ "id": "intro" }], "music": null }.`
					};
				}
				default: throw new Error(`unknown tool ${name}`);
			}
		})();
		const did = didOf(name, a, out, remote);
		if (did) p.did(agent, did);
		return out;
	}
};
/** The studio_plan keys that change the plan; a call with none of them only reads it. */
var PLAN_KEYS = [
	"scenes",
	"edit",
	"remove",
	"link",
	"rate",
	"music",
	"page",
	"musicIn",
	"musicGain",
	"musicFadeIn",
	"musicFadeOut",
	"audio",
	"set"
];
/** A bot on another computer can't give a scene a page (a file), so `page` alone from it changes nothing. */
var changesPlan = (a, remote) => PLAN_KEYS.some((k) => a[k] !== void 0 && !(remote && k === "page"));
/** What a tool call did that the person would see, when it did something (a read does nothing). */
function didOf(name, a, out, remote = false) {
	const s = (v) => typeof v === "string" ? v : void 0;
	switch (name) {
		case "studio_ack": return out.already ? null : a.done === false ? { kind: "reply" } : { kind: "ack" };
		case "studio_reply": return { kind: typeof a.id === "string" && a.id.trim() ? "reply" : "film" };
		case "studio_suggest": return {
			kind: "suggest",
			what: s(a.text)
		};
		case "studio_publish": return out.unchanged ? null : {
			kind: "publish",
			what: `${s(out.title) ?? ""} v${String(out.version ?? 1)}`
		};
		case "studio_need": return {
			kind: "need",
			what: s(a.slot)
		};
		case "studio_plan": return out.dry_run === true ? null : changesPlan(a, remote) ? { kind: "plan" } : null;
		case "studio_classify": return {
			kind: "plan",
			what: `classified ${s(a.slot) ?? ""} as ${s(a.role) ?? ""}`
		};
		case "studio_board": return a.beats !== void 0 || a.idea !== void 0 ? { kind: "board" } : null;
		case "studio_page": return s(a.text) !== void 0 ? {
			kind: "page",
			what: s(a.page)
		} : null;
		case "studio_transcript": return a.segments !== void 0 ? {
			kind: "transcript",
			what: s(a.source)
		} : null;
		default: return null;
	}
}
/**
* A clip on the Stage: a video that answers the Stage's messages as a scene
* page with the Studio hook does (ready, time, seek, play, pause; no objects),
* shown in the production's frame, letterboxed.
*/
function clipPage(src, size) {
	return `<!doctype html><meta charset="utf-8"><style>html,body{margin:0;height:100%;background:#000;overflow:hidden}video{width:100vw;height:100vh;object-fit:contain;display:block}</style>
<video id="v" src="${src}" preload="auto" playsinline muted></video>
<script>
const v = document.getElementById('v'), W = ${size.w}, H = ${size.h}
const say = m => parent.postMessage(Object.assign({ studio: '' }, m), '*')
const time = () => say({ studio: 'time', t: v.currentTime, playing: !v.paused, ended: v.ended })
v.addEventListener('loadedmetadata', () => say({ studio: 'ready', w: W, h: H, dur: v.duration }))
v.addEventListener('seeked', time)
v.addEventListener('pause', time)
v.addEventListener('ended', time)
v.addEventListener('error', () => say({ studio: 'error', message: 'This clip doesn’t play here (' + ((v.error && v.error.message) || 'unsupported format') + ').' }))
const tick = () => { if (!v.paused) { time(); requestAnimationFrame(tick) } }
v.addEventListener('play', () => requestAnimationFrame(tick))
addEventListener('message', e => {
  if (e.source !== parent) return
  const m = e.data || {}
  if (m.studioCmd === 'seek') { v.pause(); v.currentTime = Math.max(0, Math.min(v.duration || 0, +m.t || 0)) }
  if (m.studioCmd === 'play') v.play().catch(() => {})
  if (m.studioCmd === 'pause') v.pause()
  if (m.studioCmd === 'objects') say({ studio: 'objects', list: [] })
})
<\/script>`;
}
/**
* Sends a file (or a stretch of it), and closes it once the answer ends or the player leaves partway, as it does at
* each seek and clip change. A file left open can't be deleted on Windows, where the Cuts tidied away piled up.
*/
function answer(res, file, start = 0, end = Infinity) {
	pipeline(createReadStream(file, {
		start,
		end
	}), res, (e) => {
		if (e && e.code !== "ERR_STREAM_PREMATURE_CLOSE") console.warn(`Conduit Studio: ${basename(file)} stopped partway:`, e.message);
	});
}
/** The host's answer to a streamed stretch, passed on to the window's player as it arrives. */
function relay(res, response, type) {
	const headers = {
		"content-type": response.headers.get("content-type") ?? type,
		"accept-ranges": "bytes",
		"cache-control": "no-cache"
	};
	for (const name of ["content-length", "content-range"]) {
		const value = response.headers.get(name);
		if (value) headers[name] = value;
	}
	res.writeHead(response.status, headers);
	if (!response.body) {
		res.end();
		return;
	}
	const body = Readable.fromWeb(response.body);
	body.on("error", () => res.destroy());
	res.on("close", () => body.destroy());
	body.pipe(res);
}
function send(res, status, b) {
	if (res.headersSent) return void res.end();
	res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(b));
}
function body(req) {
	return new Promise((ok, fail) => {
		const chunks = [];
		let n = 0;
		req.on("data", (c) => {
			n += c.length;
			if (n > 4 << 20) {
				fail(/* @__PURE__ */ new Error("too big"));
				req.destroy();
			} else chunks.push(c);
		});
		req.on("end", () => ok(Buffer.concat(chunks).toString("utf8")));
		req.on("error", fail);
	});
}
// src/main/studio/move.ts
/**
* Moving a film between the person's computer and their Hermes host (Conduit Studio on iPhone, stage 4): a copy of
* its folder the person asks for, never automatic (hermes-conduit-notifier's studio_move.py has the routes). What both
* ends share: which of the folder's files go, and the film's record made to fit its new place (its paths, and the
* Hermes its bots are reached on), so it opens there as it was.
*/
var isWindowsPath = (p) => /^[A-Za-z]:[\\/]/.test(p) || p.startsWith("\\\\");
/**
* A film's record (state.json's text) fit for its new place: every path in the folder it left (`from`) names the
* same file in `to`, with `to`'s separators; its Hermes bots are reached on `hermes` there. Takes the text or what it
* parses to (left as it is).
*/
function movedState(text, from, to, hermes) {
	const fold = isWindowsPath(from);
	const fromN = from.replace(/\\/g, "/").replace(/\/+$/, "");
	const toSep = isWindowsPath(to) ? "\\" : "/";
	const toRoot = to.replace(/[\\/]+$/, "");
	const moved = (s) => {
		const n = s.replace(/\\/g, "/");
		if (!(fold ? n.toLowerCase().startsWith(fromN.toLowerCase()) : n.startsWith(fromN))) return s;
		const rest = n.slice(fromN.length);
		if (rest && !rest.startsWith("/")) return s;
		return toRoot + rest.split("/").join(toSep);
	};
	const walk = (v, key) => {
		if (typeof v === "string") return moved(v);
		if (Array.isArray(v)) return v.map((x) => walk(x, key));
		if (v && typeof v === "object") return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, walk(x, k)]));
		return v;
	};
	const s = walk(typeof text === "string" ? JSON.parse(text) : text, "");
	if (hermes) {
		for (const a of Object.values(s.agents ?? {})) if (a && a.kind === "hermes") a.host = hermes;
	}
	return JSON.stringify(s, null, 1);
}
/**
* `file` written whole or left as it was. No part file stays after a failure, and one a crash leaves is named as every
* part file is (`.conduit-part`), so a film's files never list it.
*/
function writeWhole(file, text) {
	const part = `${file}.${randomBytes(3).toString("hex")}.conduit-part`;
	try {
		writeFileSync(part, text);
		renameSync(part, file);
	} catch (e) {
		try {
			rmSync(part, { force: true });
		} catch {}
		throw e;
	}
}
/**
* A moved film's records fit for its new place: state.json always (one that can't be read stops the move), and the
* plan in cut.json when it names a path in the old folder (written only then, so its version stays the same otherwise).
*/
function moveRecords(data, from, to, hermes) {
	const state = join(data, "state.json");
	if (existsSync(state)) {
		let fitted;
		try {
			fitted = movedState(readFileSync(state, "utf8"), from, to, hermes);
		} catch (e) {
			console.warn("Conduit Studio: a moved film’s record couldn’t be read:", e.message);
			throw new Error(t("Studio couldn’t read the film’s record. Try again in a moment."));
		}
		writeWhole(state, fitted);
	}
	const cut = join(data, "cut.json");
	if (!existsSync(cut)) return;
	let text;
	try {
		text = readFileSync(cut, "utf8");
	} catch (e) {
		console.warn("Conduit Studio: a moved film’s plan couldn’t be read:", e.message);
		throw new Error(t("Studio couldn’t read the film’s plan. Try again in a moment."));
	}
	let moved = null;
	try {
		const plan = JSON.parse(text);
		const fitted = movedState(plan, from, to);
		if (fitted !== JSON.stringify(plan, null, 1)) moved = fitted;
	} catch {}
	if (moved !== null) writeWhole(cut, moved);
}
/** A free folder for a film in `home`, by its name ("Anime", "Anime 2", …). */
function freeFolder(home, name) {
	const clean = name.replace(/[^\p{L}\p{M}\p{N}_ .()-]+/gu, "-").replace(/^[. ]+|[. ]+$/g, "") || "Film";
	for (let i = 1;; i++) {
		const f = join(home, i === 1 ? clean : `${clean} ${i}`);
		if (!existsSync(f)) return f;
	}
}
/**
* The moves the plugin finished for the engine: each one's folder put among the engine's films and its record made
* to fit there; the engine opens it and says so (adopted.json), or why not (failed.json).
*/
function takeArrivals(moves, films, hermes, here = () => false) {
	const out = [];
	const taken = /* @__PURE__ */ new Set();
	let names;
	try {
		names = readdirSync(moves);
	} catch {
		return out;
	}
	const placedFirst = new Map(names.map((m) => [m, existsSync(join(moves, m, "target.json")) && !existsSync(join(moves, m, "staging")) ? 0 : 1]));
	names.sort((a, b) => placedFirst.get(a) - placedFirst.get(b));
	for (const move of names) {
		const dir = join(moves, move);
		if (existsSync(join(dir, "adopted.json")) || existsSync(join(dir, "failed.json"))) continue;
		const claim = join(dir, "taken.json");
		if (existsSync(join(dir, "ready.json"))) try {
			renameSync(join(dir, "ready.json"), claim);
		} catch {
			continue;
		}
		else if (!existsSync(claim)) continue;
		try {
			const manifest = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
			const { from } = JSON.parse(readFileSync(claim, "utf8"));
			const placed = join(dir, "target.json");
			if (!existsSync(join(dir, "staging")) && existsSync(placed)) {
				const folder = JSON.parse(readFileSync(placed, "utf8"))?.folder;
				if (taken.has(manifest.film)) settleMove(moves, move, { why: t("Studio on your Hermes host has this film already, from an earlier send. Bring it here first, then send it again.") });
				else if (here(manifest.film)) {
					taken.add(manifest.film);
					settleMove(moves, move, { film: manifest.film });
				} else if (typeof folder === "string" && existsSync(folder)) {
					taken.add(manifest.film);
					out.push({
						move,
						film: manifest.film,
						folder
					});
				} else settleMove(moves, move, { why: t("Studio on your Hermes host couldn’t take that film.") });
				continue;
			}
			if (here(manifest.film) || taken.has(manifest.film)) {
				settleMove(moves, move, { why: t("Studio on your Hermes host has this film already, from an earlier send. Bring it here first, then send it again.") });
				continue;
			}
			mkdirSync(films, { recursive: true });
			const target = freeFolder(films, manifest.folder || "Film");
			moveRecords(join(dir, "staging", ".conduit-studio"), from, target, hermes);
			writeWhole(placed, JSON.stringify({ folder: target }));
			renameSync(join(dir, "staging"), target);
			taken.add(manifest.film);
			out.push({
				move,
				film: manifest.film,
				folder: target
			});
		} catch (e) {
			settleMove(moves, move, { why: e.message });
		}
	}
	return out;
}
/** How a move went, for the plugin to tell the computer that sent it. */
function settleMove(moves, move, r) {
	try {
		writeWhole(join(moves, move, "film" in r ? "adopted.json" : "failed.json"), JSON.stringify(r));
	} catch (e) {
		if (e.code !== "ENOENT") console.warn("Conduit Studio engine: a move’s answer couldn’t be written:", e.message);
		return;
	}
	try {
		rmSync(join(moves, move, "staging"), {
			recursive: true,
			force: true
		});
	} catch (e) {
		console.warn("Conduit Studio engine: a move’s copy couldn’t be removed:", e.message);
	}
}
// src/host/engine.ts
/**
* Conduit Studio's engine on the person's own Hermes host (Conduit Studio on iPhone, stage 3): the films a bot makes
* there live there, so the phone directs them, and new cuts get made, with the person's computer off. A film lives where
* its footage is made, on the person's computer or their own host, never a service outside their machines (Eric,
* 2026-12-14).
*
* It is the desktop's own engine (src/main/studio), run under Node by the Conduit plugin, with nothing of Electron:
* the same films (films.ts), the same acts (acts.ts), the same relay for bots' calls (hermes.ts) and the same copy for
* the phone (mirror.ts). To the plugin it is one more computer, `hermes-host`, reached over stdio (stdioLink.ts):
*
* - FFmpeg does every render; a scene page or a render command waits for a computer, saying so (Production.onHost);
* - Codex and Claude Code are the computer's, and a docked chat is the window's: what only the window does is refused;
* - the one Hermes it reaches is the one that started it, whatever address a film's bots were seen at elsewhere.
*/
/** The engine as a computer to the plugin. */
var HOST_COMPUTER = {
	id: "hermes-host",
	name: "Hermes host"
};
/** The one Hermes the engine reaches, as its relay and mirror name it. */
var HOST_KEY = "hermes-host";
/** Passes in a row a film's folder must be missing before the engine lets the film go. */
var GONE_PASSES = 3;
/** No browser here: a scene page renders on a computer. */
var hostRenderer = {
	render: async () => {
		throw new Error(`a scene page ${ON_A_COMPUTER}`);
	},
	frames: async () => {
		throw new Error(`a scene page ${ON_A_COMPUTER}`);
	}
};
/** The plugin's words for a platform (studio_store.py's PLATFORMS), from Node's. */
function platformWord(p) {
	return p === "win32" ? "windows" : p === "darwin" ? "mac" : "linux";
}
var HostEngine = class {
	deps;
	films;
	server;
	relay;
	mirror;
	chats;
	hooks;
	timer = null;
	movesTimer = null;
	/** How many passes in a row each open film's folder has been missing. */
	goneMisses = /* @__PURE__ */ new Map();
	/** How many passes in a row each listed (not open) film's folder has been missing. */
	listedMisses = /* @__PURE__ */ new Map();
	/** Whether two paths name the same folder, folded where the file system ignores case. */
	get folds() {
		return this.deps.foldCase ?? FOLDS_CASE;
	}
	constructor(deps) {
		this.deps = deps;
		const { root, link } = deps;
		const engineDir = join(root, "engine");
		this.chats = new FilmChats({ link: () => link });
		const holderOf = (a) => [...this.films.open.values()].find((p) => p.agentById(a.id) === a);
		const reach = reachWith(localReach, () => ({
			capabilities: (a) => this.relay.capabilities(a),
			poke: (a, text) => {
				const p = holderOf(a);
				return p ? this.chats.poke(p, a, text, (b, t) => this.relay.poke(b, t)) : this.relay.poke(a, text);
			}
		}));
		this.films = new Films({
			registryFile: () => join(root, "registry.json"),
			keepAll: true,
			home: () => join(root, "films"),
			create: (folder) => {
				const p = new Production({
					folder,
					tools: () => deps.tools,
					renderer: hostRenderer,
					reach,
					onHost: true,
					watch: deps.watch,
					clipPage: () => "about:blank"
				});
				p.on("change", () => this.mirror.changed(p.id));
				return p;
			},
			opened: (p, keep) => {
				if (keep) this.mirror.unforget(p.id);
				if (deps.tools) p.start();
				this.mirror.changed(p.id);
			}
		});
		this.hooks = {
			retitled: (p) => this.films.retitle(p),
			cutApproved: (p, key, n) => void this.chats.approved(p, key, n)
		};
		this.server = new StudioServer(this.films);
		const hosts = () => link.isOpen() ? [HOST_KEY] : [];
		this.relay = new HermesRelay({
			hosts,
			link: () => link,
			computer: () => ({
				...HOST_COMPUTER,
				platform: platformWord(platform())
			}),
			call: (name, args, info) => this.server.callFor(name, args, info),
			incoming: () => join(engineDir, "incoming"),
			films: (host, ids) => void this.mirror.inbox(host, ids),
			listed: (_host, caps, before) => {
				if (caps.includes("studio-films") && !before.includes("studio-films")) {
					this.catchUp();
					this.mirror.tryForgotten();
				}
			}
		});
		this.mirror = new FilmMirror({
			hosts,
			link: () => link,
			computer: () => ({ id: HOST_COMPUTER.id }),
			serves: (host) => this.relay.has(host, FILMS_CAPABILITY),
			film: (id) => {
				const p = this.films.byId(id);
				return p && this.mirrorFilm(p);
			},
			tools: () => deps.tools,
			incoming: () => join(engineDir, "incoming"),
			forgottenFile: () => join(engineDir, "forgotten-films.json")
		});
	}
	start() {
		this.relay.start();
		this.timer = setInterval(() => {
			for (const p of this.films.open.values()) p.repoke().catch(() => {});
		}, 3e4);
		this.timer.unref?.();
		this.movesTimer = setInterval(() => void this.moves(), 3e3);
		this.movesTimer.unref?.();
	}
	/** Lets an open film whose folder went close, with no copy for the phone left behind. */
	letGo(p) {
		this.goneMisses.delete(p.id);
		this.listedMisses.delete(p.id);
		this.films.forget(p.id);
		this.mirror.forget(p.id, join(p.folder, DATA_DIR)).catch(() => {});
	}
	/** The moves waiting in the engine's moves folder (ready, or taken by an engine that stopped before its answer):
	*  which film each is for and the folder it asks for. */
	pendingArrivals(movesDir) {
		let names = [];
		try {
			names = readdirSync(movesDir);
		} catch {
			return [];
		}
		const out = [];
		for (const name of names) {
			const dir = join(movesDir, name);
			if (!(existsSync(join(dir, "ready.json")) || existsSync(join(dir, "taken.json"))) || existsSync(join(dir, "adopted.json")) || existsSync(join(dir, "failed.json"))) continue;
			try {
				const m = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
				if (typeof m.film === "string") out.push({
					film: m.film,
					folder: typeof m.folder === "string" && m.folder ? m.folder : "Film"
				});
			} catch {}
		}
		return out;
	}
	/**
	* A film that arrived whole opens as one of the engine's films, its record already fit for here (move.ts); one the
	* computer took has its copy for the phone dropped and its folder set aside, never deleted, so it has one home again.
	*/
	moves() {
		const engineDir = join(this.deps.root, "engine");
		const movesDir = join(engineDir, "moves");
		for (const id of [...this.goneMisses.keys()]) if (!this.films.open.has(id)) this.goneMisses.delete(id);
		/** Open films whose folder was missing when this pass began (an arrival may make the folder again). */
		const goneOpen = /* @__PURE__ */ new Set();
		for (const p of [...this.films.open.values()]) {
			if (existsSync(join(p.folder, ".conduit-studio"))) {
				this.goneMisses.delete(p.id);
				continue;
			}
			goneOpen.add(p.id);
			const misses = (this.goneMisses.get(p.id) ?? 0) + 1;
			if (misses < GONE_PASSES) {
				this.goneMisses.set(p.id, misses);
				continue;
			}
			this.letGo(p);
		}
		const listed = new Set(this.films.list().map((e) => e.id));
		for (const id of [...this.listedMisses.keys()]) if (!listed.has(id) || this.films.open.has(id)) this.listedMisses.delete(id);
		for (const e of this.films.list()) {
			if (this.films.open.has(e.id) || existsSync(join(e.folder, ".conduit-studio"))) {
				this.listedMisses.delete(e.id);
				continue;
			}
			const misses = (this.listedMisses.get(e.id) ?? 0) + 1;
			if (misses < GONE_PASSES) {
				this.listedMisses.set(e.id, misses);
				continue;
			}
			this.letGo(e);
		}
		const filmsDir = join(this.deps.root, "films");
		const waiting = this.pendingArrivals(movesDir);
		if (waiting.length) {
			for (const p of [...this.films.open.values()]) {
				if (!goneOpen.has(p.id)) continue;
				if (waiting.some((a) => a.film === p.id || samePath(freeFolder(filmsDir, a.folder), resolve(p.folder), this.folds))) this.letGo(p);
			}
			for (const e of [...this.films.list()]) {
				if (this.films.open.has(e.id) || !this.listedMisses.has(e.id)) continue;
				if (waiting.some((a) => a.film === e.id || samePath(freeFolder(filmsDir, a.folder), resolve(e.folder), this.folds))) this.letGo(e);
			}
		}
		const here = (film) => {
			const open = this.films.open.get(film);
			if (open) return existsSync(join(open.folder, DATA_DIR));
			return this.films.known(film) !== void 0;
		};
		for (const a of takeArrivals(movesDir, filmsDir, HOST_KEY, here)) try {
			const p = this.films.openFolder(a.folder);
			settleMove(movesDir, a.move, { film: p.id });
		} catch (e) {
			settleMove(movesDir, a.move, { why: e.message });
		}
		const releases = join(engineDir, "releases");
		let names = [];
		try {
			names = readdirSync(releases);
		} catch {
			return;
		}
		for (const name of names.filter((n) => n.endsWith(".json"))) {
			const id = basename(name, ".json");
			const file = join(releases, name);
			let pending;
			try {
				const r = JSON.parse(readFileSync(file, "utf8"));
				if (typeof r.folder === "string" && dirname(resolve(r.folder)) === resolve(filmsDir)) pending = r.folder;
			} catch {}
			const entry = this.films.known(id);
			const folders = pending ? [pending] : this.films.forget(id).map((r) => {
				this.mirror.forget(id, join(r.folder, ".conduit-studio")).catch(() => {});
				return r.folder;
			});
			let left;
			for (const folder of folders) try {
				const aside = join(engineDir, "released");
				mkdirSync(aside, { recursive: true });
				if (existsSync(folder)) renameSync(folder, join(aside, `${basename(folder)}-${Date.now()}`));
			} catch (e) {
				if (!pending) console.warn(`Conduit Studio engine: ${entry?.title ?? id} moved away, but its folder stayed for now:`, e.message);
				left = folder;
			}
			try {
				if (left) writeFileSync(file, JSON.stringify({
					film: id,
					folder: left
				}));
				else rmSync(file, { force: true });
			} catch (e) {
				console.warn(`Conduit Studio engine: the release of ${entry?.title ?? id} couldn’t be noted:`, e.message);
			}
		}
	}
	stop() {
		if (this.timer) clearInterval(this.timer);
		if (this.movesTimer) clearInterval(this.movesTimer);
		this.timer = this.movesTimer = null;
		this.mirror.stop();
		this.relay.stop();
		this.films.closeAll();
	}
	/** What the person did to a film (from the phone), as Studio's window does it; what only the window does is refused. */
	async act(p, a) {
		this.films.lastUsed = p.id;
		const done = await actOn(p, a, this.hooks);
		if (done === NOT_HERE) throw new Error(`Only Studio on a computer does that (${a.op}).`);
		return done;
	}
	catchUp() {
		const owner = this.mirror;
		this.films.catchUp((id) => owner.changed(id), () => this.mirror === owner && this.deps.link.isOpen());
	}
	mirrorFilm(p) {
		return {
			id: p.id,
			title: p.title,
			folder: p.folder,
			data: p.data,
			view: () => p.view("", this.deps.tools ? null : "Studio on the Hermes host needs FFmpeg to render."),
			botHosts: () => [HOST_KEY],
			act: (a) => this.act(p, a)
		};
	}
};
/** Past this a route or a call that never answered is taken as failed, as a dashboard connection's own wait is. */
var RPC_MS = 12e4;
var FILE_MS = 6e5;
var StdioLink = class {
	o;
	next = 1;
	waiting = /* @__PURE__ */ new Map();
	open = true;
	constructor(o) {
		this.o = o;
		mkdirSync(o.exchange, { recursive: true });
		const lines = createInterface({
			input: o.input,
			crlfDelay: Infinity
		});
		lines.on("line", (line) => this.heard(line));
		lines.on("close", () => this.closed());
	}
	/** The engine's first line: which wire it speaks and what it is. */
	hello(info) {
		this.write({
			t: "hello",
			v: 1,
			...info
		});
	}
	isOpen() {
		return this.open;
	}
	current() {
		return { sessionAuthority: !!this.o.authority };
	}
	async http(method, path, body, timeoutMs = 6e4, signal) {
		return (await this.ask({
			t: "http",
			method,
			path,
			...body === void 0 ? {} : { body },
			timeout: timeoutMs
		}, timeoutMs + 5e3, signal)).value;
	}
	async rpc(method, params = {}) {
		return (await this.ask({
			t: "rpc",
			method,
			params
		}, RPC_MS)).value;
	}
	async studioFile(path, signal) {
		const file = this.spare();
		let r;
		try {
			r = await this.ask({
				t: "get",
				path,
				file
			}, FILE_MS, signal);
		} catch (e) {
			rm(file, { force: true });
			throw e;
		}
		const stream = createReadStream(file);
		stream.on("close", () => void rm(file, { force: true }));
		return new Response(Readable.toWeb(stream), { headers: {
			"content-type": r.type || "application/octet-stream",
			...typeof r.size === "number" ? { "content-length": String(r.size) } : {}
		} });
	}
	async upload(path, bytes, timeoutMs = FILE_MS) {
		const file = this.spare();
		try {
			await writeFile(file, bytes);
			return (await this.ask({
				t: "send",
				path,
				file,
				timeout: timeoutMs
			}, timeoutMs + 5e3)).value;
		} finally {
			rm(file, { force: true });
		}
	}
	/** Ends the link: every ask still out fails. */
	close() {
		this.closed();
	}
	spare() {
		return join(this.o.exchange, randomBytes(12).toString("hex"));
	}
	ask(a, timeoutMs, signal) {
		if (!this.open) return Promise.reject(/* @__PURE__ */ new Error("Conduit’s plugin stopped Studio’s engine"));
		if (signal?.aborted) return Promise.reject(Object.assign(/* @__PURE__ */ new Error("aborted"), { name: "AbortError" }));
		const id = this.next++;
		return new Promise((ok, no) => {
			const end = () => {
				clearTimeout(timer);
				signal?.removeEventListener("abort", aborted);
				this.waiting.delete(id);
			};
			const aborted = () => {
				end();
				no(Object.assign(/* @__PURE__ */ new Error("aborted"), { name: "AbortError" }));
			};
			const timer = setTimeout(() => {
				end();
				no(/* @__PURE__ */ new Error(`Conduit’s plugin didn’t answer within ${Math.round(timeoutMs / 1e3)} s`));
			}, timeoutMs);
			timer.unref?.();
			signal?.addEventListener("abort", aborted, { once: true });
			this.waiting.set(id, {
				done: (r) => {
					end();
					if (r.ok) ok(r);
					else no(Object.assign(new Error(String(r.error || "refused").slice(0, 500)), typeof r.status === "number" ? { code: r.status } : {}));
				},
				fail: (e) => {
					end();
					no(e);
				}
			});
			this.write({
				id,
				...a
			});
		});
	}
	write(msg) {
		if (!this.open) return;
		this.o.output.write(JSON.stringify(msg) + "\n");
	}
	heard(line) {
		let msg;
		try {
			msg = JSON.parse(line);
		} catch {
			return;
		}
		if (!msg || typeof msg !== "object") return;
		const m = msg;
		if (m.t === "stop") {
			this.o.onStop?.();
			return;
		}
		if (typeof m.id === "number") this.waiting.get(m.id)?.done(m);
	}
	closed() {
		if (!this.open) return;
		this.open = false;
		for (const w of [...this.waiting.values()]) w.fail(/* @__PURE__ */ new Error("Conduit’s plugin stopped Studio’s engine"));
		this.waiting.clear();
		this.o.onClose?.();
	}
};
// src/host/main.ts
/**
* Studio's engine on a Hermes host, as the Conduit plugin starts it (`node studio-engine.mjs`, engine.ts):
*
* - STUDIO_ROOT: Studio's folder in the Hermes home, where films and the engine's own files go;
* - STUDIO_FFMPEG and STUDIO_FFPROBE: the tools the plugin found (each checked again here);
* - STUDIO_AUTHORITY=1 when Hermes' gateway owns its sessions.
*
* Stdout is the wire to the plugin (stdioLink.ts), so whatever the engine logs goes to stderr, which the plugin keeps
* in its log. It stops when the plugin says so or its stdin closes.
*/
async function toolsFrom(env) {
	const ffmpeg = env.STUDIO_FFMPEG || "ffmpeg";
	const ffprobe = env.STUDIO_FFPROBE || "ffprobe";
	return await toolVersion(ffmpeg) && await toolVersion(ffprobe) ? {
		ffmpeg,
		ffprobe
	} : null;
}
async function main() {
	const root = process.env.STUDIO_ROOT;
	if (!root) {
		console.error("Conduit Studio engine: STUDIO_ROOT names no folder");
		process.exit(2);
	}
	console.log = console.error;
	console.info = console.error;
	const exchange = join(root, "engine", "exchange");
	rmSync(exchange, {
		recursive: true,
		force: true
	});
	let engine = null;
	const end = () => {
		engine?.stop();
		engine = null;
		setTimeout(() => process.exit(0), 200).unref();
	};
	const link = new StdioLink({
		input: process.stdin,
		output: process.stdout,
		exchange,
		authority: process.env.STUDIO_AUTHORITY === "1",
		onStop: end,
		onClose: end
	});
	const tools = await toolsFrom(process.env);
	engine = new HostEngine({
		root,
		link,
		tools
	});
	link.hello({
		computer: HOST_COMPUTER.id,
		version: "1.2.6",
		ffmpeg: !!tools
	});
	engine.start();
	process.on("SIGTERM", end);
	process.on("SIGINT", end);
}
main().catch((e) => {
	console.error("Conduit Studio engine failed to start:", e.stack ?? e);
	process.exit(1);
});
export {};
