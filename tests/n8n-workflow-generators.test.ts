import assert from "node:assert/strict";
import test from "node:test";
import { spawnSync } from "node:child_process";
import { mkdtemp, readFile, readdir, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// Live n8n is the source of truth, and the committed JSON mirrors it. Rerunning a
// generator as documented must reproduce the committed bytes exactly; otherwise a
// regeneration silently changes production schedules or retry wiring.
const repo = fileURLToPath(new URL("../", import.meta.url));
const committedDirectory = new URL("../automation/n8n/", import.meta.url);

const generators: Array<{ command: string[]; outputs: string[] }> = [
  { command: ["tools/generate-jackyun-export-first-workflow.mjs"], outputs: ["jackyun-five-dataset-daily.workflow.json"] },
  { command: ["tools/generate-jackyun-export-first-workflow.mjs", "--direct-http"], outputs: ["jackyun-five-dataset-http.workflow.json"] },
  { command: ["tools/generate-jackyun-export-first-workflow.mjs", "--api-only"], outputs: ["jackyun-five-dataset-api.workflow.json"] },
];

for (const { command, outputs } of generators) {
  test(`${command.filter(arg => arg !== "--import" && arg !== "tsx").join(" ")} reproduces the committed workflow JSON`, async () => {
    const outDir = await mkdtemp(join(tmpdir(), "teruisi-n8n-generator-"));
    try {
      const result = spawnSync(process.execPath, command, {
        cwd: repo, encoding: "utf8", env: { ...process.env, N8N_WORKFLOW_OUT_DIR: outDir }, timeout: 60000,
      });
      assert.equal(result.status, 0, `generator failed:\n${result.stderr}`);
      assert.deepEqual((await readdir(outDir)).sort(), [...outputs].sort());
      for (const fileName of outputs) {
        const generated = await readFile(join(outDir, fileName));
        const committed = await readFile(new URL(fileName, committedDirectory));
        assert.equal(generated.toString("utf8"), committed.toString("utf8"), `${fileName} drifted from its generator`);
        assert.ok(generated.equals(committed), `${fileName} differs at the byte level`);
      }
    } finally {
      await rm(outDir, { recursive: true, force: true });
    }
  });
}

