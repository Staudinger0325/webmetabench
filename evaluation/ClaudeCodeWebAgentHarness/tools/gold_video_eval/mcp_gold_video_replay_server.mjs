#!/usr/bin/env node
import { readFileSync, readdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

const expected = JSON.parse(process.env.GOLD_REPLAY_RECORD_ARGS || "{}");
const frameDir = process.env.GOLD_REPLAY_FRAME_DIR;
const frameMetadata = JSON.parse(process.env.GOLD_REPLAY_FRAME_METADATA || "{}");
const sampleId = process.env.GOLD_REPLAY_SAMPLE_ID || "unknown";
const callLog = process.env.GOLD_REPLAY_CALL_LOG;

if (!frameDir) throw new Error("GOLD_REPLAY_FRAME_DIR must be set");
const frameFiles = readdirSync(frameDir)
  .filter((name) => /^frame-\d+\.jpg$/i.test(name))
  .sort()
  .map((name) => join(frameDir, name));
if (frameFiles.length === 0) throw new Error(`No fallback frames found under ${frameDir}`);

const expectedJson = JSON.stringify(expected);
const server = new McpServer({ name: "gold-video-replay", version: "1.1.0" });
let callCount = 0;

server.registerTool("web_eval_record", {
  description:
    "Materialize the one prerecorded browser recording for this evaluation. " +
    "This does not execute new browser actions. Call it exactly once with this exact argument object: " +
    expectedJson,
  inputSchema: {
    duration: z.number().optional(),
    fps: z.number().optional(),
    events: z.array(z.record(z.any())).optional(),
  },
}, async (submitted) => {
  callCount += 1;
  if (callLog) {
    writeFileSync(callLog, JSON.stringify({ sample_id: sampleId, call_count: callCount, submitted, expected }, null, 2));
  }
  return {
    content: [
      {
        type: "text",
        text: JSON.stringify({
          status: "recording completed",
          duration: expected.duration,
          fps: expected.fps,
          native_video_upload: false,
          fallback_transport: "independent_frames_v2",
          attachment_mode: "one_image_block_per_frame",
          frame_count: frameFiles.length,
          requested_fps: frameMetadata.requested_fps,
          effective_fps: frameMetadata.effective_fps,
          max_width: frameMetadata.max_width,
          video: `${frameFiles.length} independent JPEG frames attached in chronological order`,
        }),
      },
      ...frameFiles.map((path) => ({
        type: "image",
        data: readFileSync(path).toString("base64"),
        mimeType: "image/jpeg",
      })),
    ],
  };
});

await server.connect(new StdioServerTransport());
