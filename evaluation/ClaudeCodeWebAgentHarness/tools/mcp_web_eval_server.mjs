#!/usr/bin/env node
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { chromium } from "playwright-core";
import { z } from "zod/v4";
import { spawnSync } from "node:child_process";
import { appendFile, mkdir, mkdtemp, readFile, readdir, rm, stat } from "node:fs/promises";
import { existsSync, readFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";

const DEFAULT_CHROME = os.platform() === "darwin"
  ? "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
  : "/usr/bin/chromium";
const DEFAULT_GPU_MODE = os.platform() === "darwin" ? "metal" : "swiftshader";
const CHROME = process.env.WEB_EVAL_CHROME || DEFAULT_CHROME;
const RUN_DIR = path.resolve(process.env.WEB_EVAL_RUN_DIR || path.join(process.cwd(), "AgentRuns", "mcp_web_eval_manual"));
const PAGE_URL = process.env.WEB_EVAL_URL || "";
const WIDTH = Number(process.env.WEB_EVAL_WIDTH || "1440");
const HEIGHT = Number(process.env.WEB_EVAL_HEIGHT || "1000");
const WAIT = Number(process.env.WEB_EVAL_WAIT || "4");
const GPU_MODE = process.env.WEB_EVAL_GPU_MODE || DEFAULT_GPU_MODE;
if (GPU_MODE === "nvidia") {
  process.env.DISPLAY ||= process.env.WEB_EVAL_NVIDIA_DISPLAY || ":99";
  process.env.__NV_PRIME_RENDER_OFFLOAD ||= "1";
  process.env.__GLX_VENDOR_LIBRARY_NAME ||= "nvidia";
}
const BROWSER_PORT_BASE = Number(process.env.WEB_EVAL_BROWSER_PORT_BASE || "9911");
const MAX_RECORD_FPS = Math.max(4, Math.min(30, Number(process.env.WEB_EVAL_MAX_RECORD_FPS || "30")));
const DEFAULT_RECORD_FPS = Math.max(4, Math.min(MAX_RECORD_FPS, Number(process.env.WEB_EVAL_DEFAULT_RECORD_FPS || "4")));
const MAX_RECORDINGS = Math.max(0, Number(process.env.WEB_EVAL_MAX_RECORDINGS || "0"));
const SHOW_RECORD_CURSOR = process.env.WEB_EVAL_SHOW_CURSOR === "1";
const NATIVE_VIDEO_UPLOAD = process.env.WEB_EVAL_NATIVE_VIDEO_UPLOAD === "1";
const FALLBACK_FRAME_HEIGHT = 480;
const PROFILE_ROOT = path.resolve(
  process.env.WEB_EVAL_PROFILE_ROOT || path.join(os.tmpdir(), "wme-browser")
);
const NATIVE_VIDEO_MARKER = "WEB_META_EVAL_NATIVE_VIDEO_V1";
const NATIVE_VIDEO_MANIFEST = process.env.WEB_EVAL_NATIVE_VIDEO_MANIFEST || path.join(RUN_DIR, "native_video_manifest.jsonl");
const DOWNLOAD_DIR = path.resolve(process.env.WEB_EVAL_DOWNLOAD_DIR || path.join(RUN_DIR, "downloads"));
const DOWNLOAD_MAX_BYTES = Math.max(1, Number(process.env.WEB_EVAL_DOWNLOAD_MAX_BYTES || String(50 * 1024 * 1024)));
const DOWNLOAD_TOTAL_MAX_BYTES = Math.max(DOWNLOAD_MAX_BYTES, Number(process.env.WEB_EVAL_DOWNLOAD_TOTAL_MAX_BYTES || String(200 * 1024 * 1024)));
const NETWORK_POLICY = process.env.WEB_EVAL_NETWORK_POLICY || "task-isolated";
const TEXT_ONLY_MODE = process.env.WEB_EVAL_TEXT_ONLY === "1";
const SCREENSHOT_PREVIEW_MAX_WIDTH = Math.max(
  0,
  Number(process.env.WEB_EVAL_SCREENSHOT_PREVIEW_MAX_WIDTH || "0"),
);
const BLOCKED_NETWORK_LOG = path.join(RUN_DIR, "blocked_network_requests.jsonl");

const PLAYWRIGHT_KEYS = {
  KeyW: "w",
  KeyA: "a",
  KeyS: "s",
  KeyD: "d",
  ShiftLeft: "Shift",
  ShiftRight: "Shift",
  Space: " ",
  Enter: "Enter",
  Escape: "Escape",
  Tab: "Tab",
  ArrowUp: "ArrowUp",
  ArrowDown: "ArrowDown",
  ArrowLeft: "ArrowLeft",
  ArrowRight: "ArrowRight",
};

const EventSchema = z.object({
  at: z.number().min(0).optional().describe("Seconds after the start of a recording at which to execute this event."),
  action: z.enum(["click", "move", "mouseDown", "mouseUp", "keyDown", "keyUp", "insertText", "scroll", "clickText", "wait"]),
  x: z.number().min(0).max(1).optional().describe("Normalized horizontal viewport coordinate: 0 is the left edge and 1 is the right edge. Never pass CSS pixel coordinates."),
  y: z.number().min(0).max(1).optional().describe("Normalized vertical viewport coordinate: 0 is the top edge and 1 is the bottom edge. Never pass CSS pixel coordinates."),
  code: z.string().optional(),
  text: z.string().optional(),
  dx: z.number().optional().describe("Horizontal Playwright mouse-wheel delta in CSS pixels; used only by scroll."),
  dy: z.number().optional().describe("Vertical Playwright mouse-wheel delta in CSS pixels; positive scrolls down and negative scrolls up."),
  seconds: z.number().min(0).optional().describe("Duration in seconds; used only by wait."),
});
const PlaywrightTargetSchema = z.object({
  ref: z.string().optional(),
  selector: z.string().optional(),
  text: z.string().optional(),
  nth: z.number().int().min(0).optional(),
  x: z.number().min(0).max(1).optional().describe("Normalized horizontal viewport coordinate from 0 to 1, not a CSS pixel coordinate."),
  y: z.number().min(0).max(1).optional().describe("Normalized vertical viewport coordinate from 0 to 1, not a CSS pixel coordinate."),
  timeout: z.number().min(0).max(30000).optional(),
}).optional();

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function imageContent(filePath, mimeType = "image/png") {
  return {
    type: "image",
    data: readFileSync(filePath).toString("base64"),
    mimeType,
  };
}

function previewImage(filePath, maxWidth = 800) {
  const parsed = path.parse(filePath);
  const previewPath = path.join(parsed.dir, `${parsed.name}_preview_${maxWidth}.jpg`);
  if (existsSync(previewPath)) return previewPath;
  const result = spawnSync("ffmpeg", [
    "-y",
    "-hide_banner",
    "-loglevel",
    "error",
    "-i",
    filePath,
    "-vf",
    `scale='min(${maxWidth},iw)':-1`,
    "-q:v",
    "6",
    previewPath,
  ], { stdio: "inherit" });
  if (result.status !== 0 || !existsSync(previewPath)) return filePath;
  return previewPath;
}

function screenshotContent(filePath) {
  if (SCREENSHOT_PREVIEW_MAX_WIDTH <= 0) return imageContent(filePath, "image/png");
  const previewPath = previewImage(filePath, SCREENSHOT_PREVIEW_MAX_WIDTH);
  return previewPath === filePath
    ? imageContent(filePath, "image/png")
    : imageContent(previewPath, "image/jpeg");
}

function textContent(text) {
  return { type: "text", text };
}

function normalizedPort(url) {
  if (url.port) return url.port;
  if (url.protocol === "https:" || url.protocol === "wss:") return "443";
  return "80";
}

function canonicalNetworkProtocol(protocol) {
  if (protocol === "ws:") return "http:";
  if (protocol === "wss:") return "https:";
  return protocol;
}

function sameEndpoint(candidate, target) {
  return candidate.hostname.toLowerCase() === target.hostname.toLowerCase()
    && normalizedPort(candidate) === normalizedPort(target)
    && canonicalNetworkProtocol(candidate.protocol) === canonicalNetworkProtocol(target.protocol);
}

function isRestrictedHostname(hostname) {
  const host = hostname.toLowerCase().replace(/^\[|\]$/g, "");
  if (host === "localhost" || host === "::1" || host === "0.0.0.0" || host.endsWith(".localhost") || host.endsWith(".local")) return true;
  if (host === "metadata.google.internal" || host === "169.254.169.254") return true;
  const parts = host.split(".").map((item) => Number(item));
  if (parts.length !== 4 || parts.some((item) => !Number.isInteger(item) || item < 0 || item > 255)) return false;
  const [a, b] = parts;
  return a === 10
    || a === 127
    || a === 0
    || (a === 100 && b >= 64 && b <= 127)
    || (a === 169 && b === 254)
    || (a === 172 && b >= 16 && b <= 31)
    || (a === 192 && b === 168);
}

function networkDecision(rawUrl) {
  if (NETWORK_POLICY === "open") return { allowed: true, reason: "open-policy" };
  let candidate;
  let target;
  try {
    candidate = new URL(rawUrl);
    target = new URL(PAGE_URL);
  } catch {
    return { allowed: false, reason: "invalid-url" };
  }
  if (["about:", "blob:", "data:"].includes(candidate.protocol)) return { allowed: true, reason: "browser-internal" };
  if (!["http:", "https:", "ws:", "wss:"].includes(candidate.protocol)) {
    return { allowed: false, reason: `blocked-protocol:${candidate.protocol}` };
  }
  if (sameEndpoint(candidate, target)) return { allowed: true, reason: "assigned-sample" };
  if (isRestrictedHostname(candidate.hostname)) return { allowed: false, reason: "other-private-endpoint" };
  return { allowed: true, reason: "public-network" };
}

async function logBlockedNetwork(rawUrl, reason) {
  await mkdir(RUN_DIR, { recursive: true });
  await appendFile(BLOCKED_NETWORK_LOG, `${JSON.stringify({
    createdAt: new Date().toISOString(),
    reason,
    url: rawUrl,
  })}\n`, "utf8");
}

function safeDownloadFilename(value) {
  const cleaned = path.basename(String(value || "download.bin"))
    .replace(/[\u0000-\u001f\u007f/\\:]/g, "_")
    .slice(0, 180);
  return cleaned || "download.bin";
}

function mimeTypeForDownload(filePath) {
  const ext = path.extname(filePath).toLowerCase();
  return {
    ".bmp": "image/bmp",
    ".csv": "text/csv",
    ".gif": "image/gif",
    ".htm": "text/html",
    ".html": "text/html",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".json": "application/json",
    ".md": "text/markdown",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".webp": "image/webp",
    ".xml": "application/xml",
    ".zip": "application/zip",
  }[ext] || "application/octet-stream";
}

function publicDownloadRecord(record) {
  return {
    downloadId: record.downloadId,
    filename: record.filename,
    mimeType: record.mimeType,
    size: record.size,
    status: record.status,
    error: record.error || null,
    createdAt: record.createdAt,
  };
}

async function writeNativeVideoManifest(entry) {
  if (!NATIVE_VIDEO_UPLOAD) return;
  await mkdir(path.dirname(NATIVE_VIDEO_MANIFEST), { recursive: true });
  await appendFile(NATIVE_VIDEO_MANIFEST, `${JSON.stringify(entry)}\n`, "utf8");
}

function nativeVideoMarkerContent(entry) {
  return textContent(`${NATIVE_VIDEO_MARKER} ${JSON.stringify({
    marker: NATIVE_VIDEO_MARKER,
    artifactId: entry.artifactId,
    page: entry.page,
    mimeType: entry.mimeType,
  })}`);
}

function playwrightChromeArgs(gpuMode) {
  const args = [
    "--no-first-run",
    "--disable-background-networking",
    "--disable-dev-shm-usage",
    "--ignore-gpu-blocklist",
  ];
  if (process.env.WEB_EVAL_CHROME_NO_SANDBOX === "1" || process.getuid?.() === 0) {
    args.push("--no-sandbox", "--disable-setuid-sandbox");
  }
  if (gpuMode === "metal") args.push("--use-angle=metal", "--enable-gpu-rasterization");
  if (gpuMode === "nvidia") {
    args.push(
      "--use-gl=angle",
      "--use-angle=gl",
      "--enable-gpu-rasterization",
      "--enable-zero-copy",
      "--disable-software-rasterizer",
    );
  }
  if (gpuMode === "swiftshader") args.push("--use-gl=swiftshader", "--use-angle=swiftshader");
  if (gpuMode === "disabled") args.push("--disable-gpu");
  return args;
}

async function clickTextOnPage(page, text) {
  const escaped = JSON.stringify(text);
  const box = await page.evaluate(`
(() => {
  const wanted = ${escaped}.trim().toLowerCase();
  const nodes = Array.from(document.querySelectorAll('button,a,input,textarea,select,[role="button"],[role="tab"],[role="menuitem"],[aria-label]'));
  const visible = nodes.filter((node) => {
    const rect = node.getBoundingClientRect();
    const style = getComputedStyle(node);
    return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  });
  const labelOf = (node) => (node.innerText || node.value || node.placeholder || node.getAttribute('aria-label') || node.textContent || '').trim();
  const node = visible.find((item) => labelOf(item).toLowerCase() === wanted) ||
    visible.find((item) => labelOf(item).toLowerCase().includes(wanted));
  if (!node) return null;
  const rect = node.getBoundingClientRect();
  return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2, label: labelOf(node) };
})()
`);
  if (!box) throw new Error(`clickText target not found: ${text}`);
  await page.mouse.click(box.x, box.y);
  return box;
}

async function updateRecordingCursor(page, mouseState, x, y, { down = false, pulse = false } = {}) {
  if (!mouseState?.visualCursor) return;
  mouseState.x = x;
  mouseState.y = y;
  mouseState.down = down;
  await page.evaluate(({ x, y, down, pulse }) => {
    const id = "__web_meta_eval_record_cursor__";
    let cursor = document.getElementById(id);
    if (!cursor) {
      cursor = document.createElement("div");
      cursor.id = id;
      cursor.setAttribute("aria-hidden", "true");
      Object.assign(cursor.style, {
        position: "fixed",
        left: "0px",
        top: "0px",
        width: "18px",
        height: "18px",
        boxSizing: "border-box",
        border: "3px solid #ffffff",
        borderRadius: "50%",
        background: "rgba(20, 20, 20, 0.42)",
        boxShadow: "0 0 0 2px #111111, 0 2px 8px rgba(0,0,0,0.75)",
        pointerEvents: "none",
        zIndex: "2147483647",
        transform: "translate(-50%, -50%)",
        transition: "width 70ms linear, height 70ms linear, background 70ms linear",
      });
      (document.documentElement || document.body).appendChild(cursor);
    }
    cursor.style.left = `${x}px`;
    cursor.style.top = `${y}px`;
    cursor.style.width = down ? "24px" : "18px";
    cursor.style.height = down ? "24px" : "18px";
    cursor.style.background = down ? "rgba(255, 210, 0, 0.72)" : "rgba(20, 20, 20, 0.42)";
    cursor.style.display = "block";
    if (pulse && typeof cursor.animate === "function") {
      cursor.animate(
        [
          { boxShadow: "0 0 0 2px #111111, 0 0 0 2px rgba(255,210,0,0.85)" },
          { boxShadow: "0 0 0 2px #111111, 0 0 0 14px rgba(255,210,0,0)" },
        ],
        { duration: 320, easing: "ease-out" },
      );
    }
  }, { x, y, down, pulse });
}

async function removeRecordingCursor(page) {
  await page.evaluate(() => document.getElementById("__web_meta_eval_record_cursor__")?.remove());
}

async function replayEventOnPage(page, event, viewport, mouseState) {
  const action = event.action;
  const x = event.x === undefined ? Number(mouseState.x || 0) : viewport.width * Number(event.x);
  const y = event.y === undefined ? Number(mouseState.y || 0) : viewport.height * Number(event.y);
  const key = PLAYWRIGHT_KEYS[event.code] || event.code;
  if (action === "click") {
    await updateRecordingCursor(page, mouseState, x, y, { pulse: true });
    await page.mouse.click(x, y);
  } else if (action === "move") {
    await page.mouse.move(x, y);
    await updateRecordingCursor(page, mouseState, x, y, { down: Boolean(mouseState.down) });
  }
  else if (action === "mouseDown") {
    await page.mouse.move(x, y);
    await updateRecordingCursor(page, mouseState, x, y, { down: true, pulse: true });
    mouseState.down = true;
    await page.mouse.down();
  } else if (action === "mouseUp") {
    await page.mouse.move(x, y);
    await page.mouse.up();
    mouseState.down = false;
    await updateRecordingCursor(page, mouseState, x, y, { down: false });
  } else if (action === "keyDown") await page.keyboard.down(key);
  else if (action === "keyUp") await page.keyboard.up(key);
  else if (action === "insertText") await page.keyboard.insertText(event.text || "");
  else if (action === "scroll") {
    if (event.x !== undefined && event.y !== undefined) {
      await page.mouse.move(x, y);
      await updateRecordingCursor(page, mouseState, x, y, { down: Boolean(mouseState.down) });
    }
    await page.mouse.wheel(Number(event.dx || 0), Number(event.dy || 0));
  } else if (action === "clickText") {
    const box = await clickTextOnPage(page, event.text || "");
    await updateRecordingCursor(page, mouseState, box.x, box.y, { pulse: true });
  }
  else if (action === "wait") await page.waitForTimeout(Math.max(0, Number(event.seconds || 0)) * 1000);
  else throw new Error(`Unsupported event action: ${action}`);
}

class BrowserSession {
  constructor(pageId, url, port, width, height, wait, gpuMode) {
    this.pageId = pageId;
    this.url = url;
    this.port = port;
    this.width = width;
    this.height = height;
    this.wait = wait;
    this.gpuMode = gpuMode;
    this.profileDir = null;
    this.context = null;
    this.page = null;
    this.mouseState = { down: false };
    this.refs = new Map();
    this.attachedPages = new WeakSet();
    this.downloads = new Map();
    this.pendingDownloads = new Set();
    this.downloadCount = 0;
    this.downloadTotalBytes = 0;
  }

  async start() {
    await mkdir(PROFILE_ROOT, { recursive: true });
    this.profileDir = await mkdtemp(path.join(PROFILE_ROOT, `we-${this.pageId.toLowerCase()}-`));
    await mkdir(DOWNLOAD_DIR, { recursive: true });
    this.context = await chromium.launchPersistentContext(this.profileDir, {
      executablePath: CHROME,
      headless: true,
      viewport: { width: this.width, height: this.height },
      deviceScaleFactor: 1,
      ignoreHTTPSErrors: true,
      acceptDownloads: true,
      downloadsPath: DOWNLOAD_DIR,
      args: playwrightChromeArgs(this.gpuMode),
    });
    await this.context.route("**/*", async (route) => {
      const rawUrl = route.request().url();
      const decision = networkDecision(rawUrl);
      if (decision.allowed) {
        await route.continue();
        return;
      }
      await logBlockedNetwork(rawUrl, decision.reason);
      await route.abort("blockedbyclient");
    });
    if (typeof this.context.routeWebSocket === "function") {
      await this.context.routeWebSocket("**/*", async (webSocketRoute) => {
        const rawUrl = webSocketRoute.url();
        const decision = networkDecision(rawUrl);
        if (decision.allowed) {
          webSocketRoute.connectToServer();
          return;
        }
        await logBlockedNetwork(rawUrl, decision.reason);
        webSocketRoute.close();
      });
    }
    this.context.on("page", (page) => {
      this.attachPage(page);
      this.page = page;
    });
    this.page = this.context.pages()[0] || await this.context.newPage();
    this.attachPage(this.page);
    await this.navigate(this.wait);
  }

  attachPage(page) {
    if (this.attachedPages.has(page)) return;
    this.attachedPages.add(page);
    page.on("download", (download) => {
      const pending = this.captureDownload(download)
        .catch(() => undefined)
        .finally(() => this.pendingDownloads.delete(pending));
      this.pendingDownloads.add(pending);
    });
    page.on("close", () => {
      if (this.page !== page) return;
      const remaining = this.context?.pages().filter((item) => !item.isClosed()) || [];
      if (remaining.length) this.page = remaining[remaining.length - 1];
    });
  }

  async captureDownload(download) {
    this.downloadCount += 1;
    const downloadId = `download_${String(this.downloadCount).padStart(3, "0")}`;
    const filename = safeDownloadFilename(download.suggestedFilename());
    const savedPath = path.join(DOWNLOAD_DIR, `${downloadId}_${filename}`);
    const record = {
      downloadId,
      filename,
      mimeType: mimeTypeForDownload(filename),
      size: 0,
      status: "saving",
      error: null,
      createdAt: new Date().toISOString(),
      path: savedPath,
    };
    this.downloads.set(downloadId, record);
    try {
      await download.saveAs(savedPath);
      const info = await stat(savedPath);
      record.size = info.size;
      if (info.size > DOWNLOAD_MAX_BYTES) {
        record.status = "rejected";
        record.error = `file exceeds per-download limit (${DOWNLOAD_MAX_BYTES} bytes)`;
        await rm(savedPath, { force: true });
      } else if (this.downloadTotalBytes + info.size > DOWNLOAD_TOTAL_MAX_BYTES) {
        record.status = "rejected";
        record.error = `task download quota exceeded (${DOWNLOAD_TOTAL_MAX_BYTES} bytes)`;
        await rm(savedPath, { force: true });
      } else {
        this.downloadTotalBytes += info.size;
        record.status = "ready";
      }
    } catch (error) {
      record.status = "failed";
      record.error = String(error?.message || error);
      await rm(savedPath, { force: true });
    }
    return record;
  }

  async waitForDownloads() {
    if (this.pendingDownloads.size) await Promise.allSettled([...this.pendingDownloads]);
  }

  async listDownloads() {
    await this.waitForDownloads();
    return [...this.downloads.values()].map(publicDownloadRecord);
  }

  async inspectDownload(downloadId) {
    await this.waitForDownloads();
    const record = this.downloads.get(downloadId);
    if (!record) throw new Error(`Unknown download_id: ${downloadId}`);
    if (record.status !== "ready") throw new Error(`Download ${downloadId} is not available: ${record.error || record.status}`);
    const metadata = textContent(`Downloaded artifact:\n${JSON.stringify(publicDownloadRecord(record), null, 2)}`);
    if (record.mimeType.startsWith("image/") && record.mimeType !== "image/svg+xml") {
      const previewPath = previewImage(record.path, 1200);
      const previewMimeType = previewPath === record.path ? record.mimeType : "image/jpeg";
      return [metadata, imageContent(previewPath, previewMimeType)];
    }
    if (record.mimeType === "application/pdf") {
      const previewDir = path.join(RUN_DIR, "download_previews");
      await mkdir(previewDir, { recursive: true });
      const prefix = path.join(previewDir, downloadId);
      const previewPath = `${prefix}.png`;
      spawnSync("pdftoppm", ["-f", "1", "-singlefile", "-png", "-scale-to", "1600", record.path, prefix], {
        stdio: "ignore",
      });
      const textResult = spawnSync("pdftotext", [record.path, "-"], {
        encoding: "utf8",
        maxBuffer: 1024 * 1024,
      });
      const content = [metadata];
      if (textResult.status === 0 && textResult.stdout) {
        content.push(textContent(`PDF text preview:\n${textResult.stdout.slice(0, 12000)}`));
      }
      if (existsSync(previewPath)) content.push(imageContent(previewImage(previewPath, 1200), "image/jpeg"));
      return content;
    }
    if (record.mimeType === "application/zip") {
      const listing = spawnSync("unzip", ["-l", record.path], {
        encoding: "utf8",
        maxBuffer: 1024 * 1024,
      });
      return [metadata, textContent(`Archive listing:\n${String(listing.stdout || listing.stderr || "").slice(0, 12000)}`)];
    }
    if (
      record.mimeType.startsWith("text/")
      || ["application/json", "application/xml", "image/svg+xml"].includes(record.mimeType)
    ) {
      const data = await readFile(record.path, "utf8");
      return [metadata, textContent(`File preview:\n${data.slice(0, 20000)}`)];
    }
    return [metadata, textContent("Binary content is retained for audit but is not rendered or executed.")];
  }

  async navigate(wait = this.wait) {
    await this.page.goto(this.url, { waitUntil: "domcontentloaded", timeout: 30000 });
    await this.page.waitForTimeout(Math.max(0, wait) * 1000);
    await this.page.evaluate(() => document.body && document.body.focus());
  }

  async viewport() {
    return this.page.evaluate(() => ({ width: window.innerWidth, height: window.innerHeight }));
  }

  async observe(screenshotPath) {
    await mkdir(path.dirname(screenshotPath), { recursive: true });
    await this.page.screenshot({ path: screenshotPath, type: "png" });
    const observation = await this.page.evaluate(`
(() => {
  const canvases = Array.from(document.querySelectorAll('canvas'));
  let webgl = 0;
  for (const canvas of canvases) {
    try { if (canvas.getContext('webgl') || canvas.getContext('webgl2')) webgl += 1; } catch {}
  }
  const text = document.body ? document.body.innerText : '';
  const selector = 'button,a,input,textarea,select,[role],[aria-label],[data-testid],canvas,svg';
  const elements = Array.from(document.querySelectorAll(selector)).slice(0, 240).map((node, index) => {
    const rect = node.getBoundingClientRect();
    const style = getComputedStyle(node);
    const label = (node.innerText || node.value || node.placeholder || node.getAttribute('aria-label') || node.getAttribute('data-testid') || node.textContent || '')
      .trim().replace(/\\s+/g, ' ').slice(0, 120);
    return {
      index,
      tag: node.tagName.toLowerCase(),
      role: node.getAttribute('role') || '',
      label,
      testid: node.getAttribute('data-testid') || '',
      aria: node.getAttribute('aria-label') || '',
      visible: rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' && style.display !== 'none',
      rect: { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) }
    };
  }).filter((item) => item.visible).slice(0, 90);
  return {
    title: document.title,
    readyState: document.readyState,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    visibleTextSample: text.replace(/\\s+/g, ' ').slice(0, 1600),
    textLength: text.length,
    canvasCount: canvases.length,
    webglCanvasCount: webgl,
    errorText: text.includes('Application error: a client-side exception has occurred'),
    elements
  };
})()
`, 15000);
    return { screenshotPath, observation };
  }

  selectorForRef(ref) {
    const selector = this.refs.get(ref);
    if (!selector) throw new Error(`Unknown or stale Playwright snapshot ref: ${ref}`);
    return selector;
  }

  locatorForTarget(target = {}) {
    const nth = Number(target.nth || 0);
    if (target.text) return this.page.getByText(target.text, { exact: false }).nth(nth);
    const selector = target.selector || (target.ref ? this.selectorForRef(target.ref) : null);
    if (!selector) throw new Error("Playwright target requires one of: ref, selector, text.");
    return this.page.locator(selector).nth(nth);
  }

  async playwrightSnapshot() {
    const raw = await this.page.evaluate(() => {
      const cssEscape = (value) => {
        if (window.CSS?.escape) return window.CSS.escape(value);
        return String(value).replace(/[^a-zA-Z0-9_-]/g, "\\$&");
      };
      const cssPath = (node) => {
        if (!(node instanceof Element)) return "";
        if (node.id) return `#${cssEscape(node.id)}`;
        const parts = [];
        let el = node;
        while (el && el.nodeType === Node.ELEMENT_NODE && parts.length < 6) {
          let part = el.tagName.toLowerCase();
          const classes = Array.from(el.classList || []).filter(Boolean).slice(0, 3);
          if (classes.length) part += classes.map((item) => `.${cssEscape(item)}`).join("");
          const parent = el.parentElement;
          if (parent) {
            const sameTag = Array.from(parent.children).filter((child) => child.tagName === el.tagName);
            if (sameTag.length > 1) part += `:nth-of-type(${sameTag.indexOf(el) + 1})`;
          }
          parts.unshift(part);
          el = parent;
        }
        return parts.join(" > ");
      };
      const labelOf = (node) => (node.innerText || node.value || node.placeholder || node.getAttribute("aria-label") || node.getAttribute("data-testid") || node.textContent || "")
        .trim().replace(/\s+/g, " ").slice(0, 160);
      const selector = "button,a,input,textarea,select,[role],[aria-label],[data-testid],canvas,svg,[contenteditable='true']";
      const elements = Array.from(document.querySelectorAll(selector)).map((node, index) => {
        const rect = node.getBoundingClientRect();
        const style = getComputedStyle(node);
        return {
          index,
          selector: cssPath(node),
          tag: node.tagName.toLowerCase(),
          role: node.getAttribute("role") || "",
          label: labelOf(node),
          testid: node.getAttribute("data-testid") || "",
          aria: node.getAttribute("aria-label") || "",
          visible: rect.width > 0 && rect.height > 0 && style.visibility !== "hidden" && style.display !== "none",
          enabled: !node.disabled && node.getAttribute("aria-disabled") !== "true",
          rect: { x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height) },
        };
      }).filter((item) => item.visible && item.selector).slice(0, 180);
      return {
        url: location.href,
        title: document.title,
        readyState: document.readyState,
        viewport: { width: window.innerWidth, height: window.innerHeight },
        visibleTextSample: (document.body?.innerText || "").replace(/\s+/g, " ").slice(0, 2000),
        elements,
      };
    });
    this.refs.clear();
    raw.elements = raw.elements.map((item, index) => {
      const ref = `p${index + 1}`;
      this.refs.set(ref, item.selector);
      return { ref, ...item };
    });
    return raw;
  }

  async playwrightLocatorAction({ target, action, value, key, wait = 0.5, timeout = 10000 }) {
    const locator = this.locatorForTarget(target);
    if (action !== "press") await locator.waitFor({ state: "visible", timeout });
    if (action === "click") await locator.click({ timeout });
    else if (action === "dblclick") await locator.dblclick({ timeout });
    else if (action === "hover") await locator.hover({ timeout });
    else if (action === "fill") await locator.fill(value || "", { timeout });
    else if (action === "press") await locator.press(key || value || "Enter", { timeout });
    else if (action === "focus") await locator.focus({ timeout });
    else if (action === "check") await locator.check({ timeout });
    else if (action === "uncheck") await locator.uncheck({ timeout });
    else if (action === "selectOption") await locator.selectOption(value, { timeout });
    else throw new Error(`Unsupported Playwright locator action: ${action}`);
    const pages = this.context.pages().filter((item) => !item.isClosed());
    if (pages.length) this.page = pages[pages.length - 1];
    await this.waitForSeconds(wait);
  }

  async pointForTarget(target = {}) {
    if (target.x !== undefined && target.y !== undefined) {
      const viewport = await this.viewport();
      return { x: viewport.width * Number(target.x), y: viewport.height * Number(target.y) };
    }
    const locator = this.locatorForTarget(target);
    await locator.waitFor({ state: "visible", timeout: Number(target.timeout || 10000) });
    const box = await locator.boundingBox();
    if (!box) throw new Error("Target has no visible bounding box.");
    return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
  }

  async playwrightDrag({ from, to, steps = 20, wait = 0.5 }) {
    const start = await this.pointForTarget(from || {});
    const end = await this.pointForTarget(to || {});
    await this.page.mouse.move(start.x, start.y);
    await this.page.mouse.down();
    await this.page.mouse.move(end.x, end.y, { steps });
    await this.page.mouse.up();
    await this.waitForSeconds(wait);
  }

  async interact(events = [], wait = 0.5) {
    const viewport = await this.viewport();
    for (const event of events) {
      await replayEventOnPage(this.page, event, viewport, this.mouseState);
    }
    await this.page.waitForTimeout(Math.max(0, wait) * 1000);
  }

  async waitForSeconds(seconds = 0) {
    await this.page.waitForTimeout(Math.max(0, Number(seconds || 0)) * 1000);
  }

  async record(events = [], duration = 6, fps = DEFAULT_RECORD_FPS, outDir, videoPath) {
    await mkdir(outDir, { recursive: true });
    const framesDir = path.join(outDir, "frames");
    await rm(framesDir, { recursive: true, force: true });
    await mkdir(framesDir, { recursive: true });
    const viewport = await this.viewport();
    const sortedEvents = [...events].sort((a, b) => Number(a.at || 0) - Number(b.at || 0));
    const frameCount = Math.max(1, Math.floor(duration * fps));
    const intervalMs = 1000 / fps;
    let eventIndex = 0;
    const mouseState = { down: false, x: 0, y: 0, visualCursor: SHOW_RECORD_CURSOR };
    const frames = new Array(frameCount);
    const initialFrame = await this.page.screenshot({ type: "jpeg", quality: 90 });
    let lastFrame = initialFrame.toString("base64");
    frames[0] = lastFrame;
    let nextFrameIndex = 1;
    const cdp = await this.context.newCDPSession(this.page);
    const start = Date.now();
    const onScreencastFrame = ({ data, sessionId }) => {
      const elapsedMs = Math.max(0, Date.now() - start);
      const targetIndex = Math.min(frameCount - 1, Math.floor(elapsedMs / intervalMs));
      if (targetIndex >= nextFrameIndex) {
        while (nextFrameIndex < targetIndex) {
          frames[nextFrameIndex] = lastFrame;
          nextFrameIndex += 1;
        }
        frames[nextFrameIndex] = data;
        nextFrameIndex += 1;
      }
      lastFrame = data;
      void cdp.send("Page.screencastFrameAck", { sessionId }).catch(() => {});
    };
    cdp.on("Page.screencastFrame", onScreencastFrame);
    await cdp.send("Page.startScreencast", {
      format: "jpeg",
      quality: 90,
      maxWidth: viewport.width,
      maxHeight: viewport.height,
      everyNthFrame: 1,
    });
    const replayEvents = (async () => {
      while (eventIndex < sortedEvents.length) {
        const eventAt = Math.max(0, Number(sortedEvents[eventIndex].at || 0));
        if (eventAt > duration) break;
        const delayMs = start + eventAt * 1000 - Date.now();
        if (delayMs > 0) await sleep(delayMs);
        await replayEventOnPage(this.page, sortedEvents[eventIndex], viewport, mouseState);
        eventIndex += 1;
      }
    })();
    try {
      const remainingMs = start + duration * 1000 - Date.now();
      if (remainingMs > 0) await sleep(remainingMs);
      await replayEvents;
    } finally {
      try { await cdp.send("Page.stopScreencast"); } catch {}
      cdp.off("Page.screencastFrame", onScreencastFrame);
      try { await cdp.detach(); } catch {}
      if (mouseState.visualCursor) {
        try { await removeRecordingCursor(this.page); } catch {}
        mouseState.visualCursor = false;
      }
    }
    const captureWallDuration = (Date.now() - start) / 1000;
    while (nextFrameIndex < frameCount) {
      frames[nextFrameIndex] = lastFrame;
      nextFrameIndex += 1;
    }
    while (eventIndex < sortedEvents.length) {
      await replayEventOnPage(this.page, sortedEvents[eventIndex], viewport, mouseState);
      eventIndex += 1;
    }
    const { writeFile } = await import("node:fs/promises");
    for (let offset = 0; offset < frameCount; offset += 32) {
      await Promise.all(
        frames.slice(offset, offset + 32).map((data, index) =>
          writeFile(
            path.join(framesDir, `frame-${String(offset + index).padStart(4, "0")}.jpg`),
            Buffer.from(data, "base64"),
          )
        )
      );
    }
    const encoded = spawnSync("ffmpeg", [
      "-y", "-hide_banner", "-loglevel", "error",
      "-framerate", String(fps),
      "-i", path.join(framesDir, "frame-%04d.jpg"),
      "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
      "-c:v", "libx264",
      "-preset", "veryfast",
      "-pix_fmt", "yuv420p",
      "-movflags", "+faststart",
      videoPath,
    ], { stdio: "inherit" });
    if (encoded.status !== 0) {
      throw new Error(`ffmpeg failed to encode recording (status ${encoded.status}).`);
    }
    return { videoPath, framesDir, frameCount, fps, duration, captureWallDuration };
  }

  async close() {
    try { await this.context?.close(); } catch {}
    if (this.profileDir) await rm(this.profileDir, { recursive: true, force: true });
  }
}

const sessions = {};
let step = 0;
let recordingCount = 0;

function targetPages() {
  return ["page"];
}

async function ensureStarted() {
  if (!PAGE_URL) {
    throw new Error("WEB_EVAL_URL must be set in the MCP server environment.");
  }
  await mkdir(RUN_DIR, { recursive: true });
  if (!sessions.page) {
    sessions.page = new BrowserSession("page", PAGE_URL, BROWSER_PORT_BASE, WIDTH, HEIGHT, WAIT, GPU_MODE);
    await sessions.page.start();
  }
}

function compactObservation(observation) {
  return JSON.stringify({
    title: observation.title,
    readyState: observation.readyState,
    viewport: observation.viewport,
    visibleTextSample: observation.visibleTextSample,
    textLength: observation.textLength,
    canvasCount: observation.canvasCount,
    webglCanvasCount: observation.webglCanvasCount,
    errorText: observation.errorText,
    visibleElements: observation.elements,
  }, null, 2);
}

async function observePage(pageKey, label) {
  const screenshotPath = path.join(RUN_DIR, `step_${String(step).padStart(2, "0")}_${pageKey}_${label}.png`);
  const result = await sessions[pageKey].observe(screenshotPath);
  const content = [
    textContent(`Observation for current page:\n${compactObservation(result.observation)}`),
  ];
  if (!TEXT_ONLY_MODE) content.push(screenshotContent(result.screenshotPath));
  return content;
}

async function recordedFramePaths(frameDir) {
  const framePaths = (await readdir(frameDir))
    .filter((name) => /^frame-\d+\.(?:jpg|png)$/.test(name))
    .sort()
    .map((name) => path.join(frameDir, name));
  if (!framePaths.length) {
    throw new Error(`No captured recording frames were found in ${frameDir}`);
  }
  return framePaths;
}

async function create480pUploadFrames(sourceFrameDir, uploadFrameDir) {
  const sourceFrames = await recordedFramePaths(sourceFrameDir);
  const sourceExtension = path.extname(sourceFrames[0]).toLowerCase();
  await rm(uploadFrameDir, { recursive: true, force: true });
  await mkdir(uploadFrameDir, { recursive: true });
  const result = spawnSync("ffmpeg", [
    "-y", "-hide_banner", "-loglevel", "error",
    "-i", path.join(sourceFrameDir, `frame-%04d${sourceExtension}`),
    "-vf", `scale=-2:${FALLBACK_FRAME_HEIGHT}:flags=lanczos`,
    "-q:v", "2",
    path.join(uploadFrameDir, "frame-%04d.jpg"),
  ], { stdio: "inherit" });
  if (result.status !== 0) {
    throw new Error(`ffmpeg failed to create ${FALLBACK_FRAME_HEIGHT}p upload frames`);
  }
  return recordedFramePaths(uploadFrameDir);
}

function frameMimeType(framePath) {
  return path.extname(framePath).toLowerCase() === ".png" ? "image/png" : "image/jpeg";
}

const server = new McpServer({ name: "web-meta-eval-browser", version: "0.4.0-independent-video-frames" });

server.registerTool("web_eval_observe", {
  description: TEXT_ONLY_MODE
    ? "Observe the current Playwright-controlled browser page. Returns visible text, compact DOM/element outline, and canvas/WebGL metrics without visual media."
    : "Observe the current Playwright-controlled browser page. Returns screenshot, visible text sample, compact DOM/element outline, and canvas/WebGL metrics.",
  inputSchema: {},
}, async () => {
  await ensureStarted();
  step += 1;
  const content = [];
  for (const item of targetPages()) {
    content.push(...await observePage(item, "observe"));
  }
  return { content };
});

server.registerTool("web_eval_interact", {
  description: "Interact with the current page using Playwright mouse, wheel, keyboard, and text input events, then return an updated observation. Mouse x/y values are normalized viewport coordinates in the inclusive range 0..1, never CSS pixels.",
  inputSchema: {
    events: z.array(EventSchema).default([]),
    wait: z.number().min(0).max(10).default(0.5),
  },
}, async ({ events, wait }) => {
  await ensureStarted();
  step += 1;
  const content = [];
  for (const item of targetPages()) {
    await sessions[item].interact(events, wait);
    content.push(...await observePage(item, "after_interact"));
  }
  return { content };
});

if (!TEXT_ONLY_MODE) server.registerTool("web_eval_record", {
  description: `Record the current Playwright browser page at the configured default of ${DEFAULT_RECORD_FPS} fps. Archives mp4 locally. When provider-native video upload is enabled, uploads the mp4 as native video; otherwise returns independent high-quality JPEG frames at the requested recording fps, scaled to 480px height with aspect ratio preserved.`,
  inputSchema: {
    duration: z.number().min(1).max(20).default(6),
    fps: z.number().min(1).max(30).default(DEFAULT_RECORD_FPS),
    events: z.array(EventSchema).default([]),
    wait: z.number().min(0).max(10).default(0),
  },
}, async ({ duration, fps, events, wait }) => {
  if (MAX_RECORDINGS > 0 && recordingCount >= MAX_RECORDINGS) {
    throw new Error(`Recording limit reached: WEB_EVAL_MAX_RECORDINGS=${MAX_RECORDINGS}`);
  }
  await ensureStarted();
  step += 1;
  const effectiveFps = Math.min(fps, MAX_RECORD_FPS);
  const content = [textContent(
    NATIVE_VIDEO_UPLOAD
      ? `Recording current page; duration=${duration}s fps=${effectiveFps}. Native mp4 video upload is enabled; the recorded mp4 will be attached without frame conversion.`
      : `Recording current page; duration=${duration}s fps=${effectiveFps}. Native mp4 video upload is disabled; independent 480p frames will be attached at the same fps.`
  )];
  if (effectiveFps !== fps) {
    content.push(textContent(`Requested fps=${fps} was capped to ${effectiveFps} by WEB_EVAL_MAX_RECORD_FPS.`));
  }
  for (const item of targetPages()) {
    if (wait) await sessions[item].waitForSeconds(wait);
    const outDir = path.join(RUN_DIR, `step_${String(step).padStart(2, "0")}_${item}_recording`);
    const artifactId = `step_${String(step).padStart(2, "0")}_${item}`;
    const videoPath = path.join(RUN_DIR, `${artifactId}.mp4`);
    const record = await sessions[item].record(events, duration, effectiveFps, outDir, videoPath);
    const obs = await sessions[item].observe(path.join(RUN_DIR, `step_${String(step).padStart(2, "0")}_${item}_after_record.png`));
    const nativeVideoEntry = {
      marker: NATIVE_VIDEO_MARKER,
      artifactId,
      page: item,
      path: videoPath,
      mimeType: "video/mp4",
      fps: record.fps,
      createdAt: new Date().toISOString(),
    };
    await writeNativeVideoManifest(nativeVideoEntry);
    content.push(textContent(JSON.stringify({
      page: item,
      artifactId,
      frameCount: record.frameCount,
      fps: record.fps,
      duration: record.duration,
      metrics: {
        canvasCount: obs.observation.canvasCount,
        webglCanvasCount: obs.observation.webglCanvasCount,
        textLength: obs.observation.textLength,
        errorText: obs.observation.errorText,
      },
    }, null, 2)));
    if (NATIVE_VIDEO_UPLOAD) {
      content.push(nativeVideoMarkerContent(nativeVideoEntry));
    } else {
      const uploadFrameDir = path.join(outDir, "upload_frames_480p");
      const framePaths = await create480pUploadFrames(record.framesDir, uploadFrameDir);
      content.push(textContent(JSON.stringify({
        fallbackTransport: "independent_frames_v2",
        attachmentMode: "one_image_block_per_frame",
        requestedFps: fps,
        effectiveFps: record.fps,
        frameCount: framePaths.length,
        sourceWidth: obs.observation.viewport.width,
        sourceHeight: obs.observation.viewport.height,
        uploadHeight: FALLBACK_FRAME_HEIGHT,
        preservesAspectRatio: true,
        uploadFrameFormat: "jpeg",
        uploadFrameQuality: 2,
      }, null, 2)));
      content.push(...framePaths.map((framePath) => imageContent(framePath, frameMimeType(framePath))));
    }
  }
  recordingCount += 1;
  return { content };
});

server.registerTool("web_eval_reload", {
  description: "Reload the current page to the original URL and return a fresh observation.",
  inputSchema: {
    wait: z.number().min(0).max(15).default(WAIT),
  },
}, async ({ wait }) => {
  await ensureStarted();
  step += 1;
  const content = [];
  for (const item of targetPages()) {
    await sessions[item].navigate(wait);
    content.push(...await observePage(item, "reload"));
  }
  return { content };
});

server.registerTool("web_eval_playwright_snapshot", {
  description: "Return a Playwright-style page snapshot for the current page. The snapshot includes visible text plus actionable element refs that can be used by web_eval_playwright_locator or web_eval_playwright_drag.",
  inputSchema: {},
}, async () => {
  await ensureStarted();
  step += 1;
  const content = [];
  for (const item of targetPages()) {
    const snapshot = await sessions[item].playwrightSnapshot();
    content.push(textContent(`Playwright snapshot for current page:\n${JSON.stringify(snapshot, null, 2)}`));
  }
  return { content };
});

server.registerTool("web_eval_playwright_locator", {
  description: "Run a Playwright locator action on the current page. Target by snapshot ref, CSS selector, or visible text. Actions: click, dblclick, hover, fill, press, focus, check, uncheck, selectOption. Returns an updated observation.",
  inputSchema: {
    target: PlaywrightTargetSchema,
    action: z.enum(["click", "dblclick", "hover", "fill", "press", "focus", "check", "uncheck", "selectOption"]),
    value: z.string().optional(),
    key: z.string().optional(),
    wait: z.number().min(0).max(10).default(0.5),
    timeout: z.number().min(0).max(30000).default(10000),
  },
}, async ({ target, action, value, key, wait, timeout }) => {
  await ensureStarted();
  step += 1;
  const content = [];
  for (const item of targetPages()) {
    await sessions[item].playwrightLocatorAction({ target, action, value, key, wait, timeout });
    content.push(...await observePage(item, "after_playwright_locator"));
  }
  return { content };
});

server.registerTool("web_eval_playwright_drag", {
  description: "Drag in the current page using Playwright mouse actions. from/to can be snapshot refs, CSS selectors, visible text, or normalized viewport coordinates x/y. Returns an updated observation.",
  inputSchema: {
    from: PlaywrightTargetSchema,
    to: PlaywrightTargetSchema,
    steps: z.number().int().min(1).max(200).default(20),
    wait: z.number().min(0).max(10).default(0.5),
  },
}, async ({ from, to, steps, wait }) => {
  await ensureStarted();
  step += 1;
  const content = [];
  for (const item of targetPages()) {
    await sessions[item].playwrightDrag({ from, to, steps, wait });
    content.push(...await observePage(item, "after_playwright_drag"));
  }
  return { content };
});

server.registerTool("web_eval_playwright_viewport", {
  description: "Set the current page viewport size using Playwright, in CSS pixels, then return an updated observation. Use this to inspect responsive behavior at different viewport sizes.",
  inputSchema: {
    width: z.number().int().min(320).max(3840),
    height: z.number().int().min(240).max(2160),
    wait: z.number().min(0).max(10).default(0.5),
  },
}, async ({ width, height, wait }) => {
  await ensureStarted();
  step += 1;
  const content = [];
  for (const item of targetPages()) {
    await sessions[item].page.setViewportSize({ width, height });
    if (wait) await sessions[item].waitForSeconds(wait);
    content.push(...await observePage(item, "after_playwright_viewport"));
  }
  return { content };
});

server.registerTool("web_eval_downloads", {
  description: "List files downloaded by the current page in this isolated browser task. Returns opaque download IDs and metadata, never filesystem paths.",
  inputSchema: {},
}, async () => {
  await ensureStarted();
  const downloads = await sessions.page.listDownloads();
  return {
    content: [
      textContent(`Downloads for the current task:\n${JSON.stringify(downloads, null, 2)}`),
    ],
  };
});

server.registerTool("web_eval_download_open", {
  description: "Inspect one file downloaded by the current page using its opaque download ID. Supports safe previews for text, images, PDF files, and archive listings; downloaded content is never executed.",
  inputSchema: {
    download_id: z.string().regex(/^download_[0-9]{3,}$/),
  },
}, async ({ download_id }) => {
  await ensureStarted();
  step += 1;
  const content = await sessions.page.inspectDownload(download_id);
  return {
    content: TEXT_ONLY_MODE
      ? content.filter((item) => item?.type !== "image" && item?.type !== "audio")
      : content,
  };
});

process.on("SIGINT", async () => {
  await Promise.all(Object.values(sessions).map((session) => session.close()));
  process.exit(0);
});
process.on("SIGTERM", async () => {
  await Promise.all(Object.values(sessions).map((session) => session.close()));
  process.exit(0);
});
process.on("exit", () => {
  for (const session of Object.values(sessions)) {
    try { session.context?.close(); } catch {}
  }
});

const transport = new StdioServerTransport();
await server.connect(transport);
