import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const root = path.resolve(import.meta.dirname, "..");

test("useLlmStatus uses strict ready semantics and avoids relay/config on non-admin local", () => {
  const src = fs.readFileSync(path.join(root, "src/lib/useLlmStatus.ts"), "utf8");
  assert.doesNotMatch(src, /getRelayConfig|getRelayStatus|isRelayServer\s*=\s*Boolean/);
  assert.match(src, /isConfigured:\s*state === "ready"/);
  assert.doesNotMatch(src, /state === "needs_model"/);
  assert.match(src, /isLocalAdmin/);
  assert.match(src, /isLocalNonAdmin/);
});

test("BlockView decouples plot rendering from code execution", () => {
  const src = fs.readFileSync(path.join(root, "src/features/reader/BlockView.tsx"), "utf8");
  assert.match(src, /canPlot\?: boolean/);
  assert.match(src, /plottable = canPlot && isCode && PLOT_LANGS\.has\(langKey\)/);
  assert.match(src, /!interactive && RUNNABLE_LANGS\.has\(langKey\)/);
});

test("private browser storages use scopedStorageKey and AuthGate checks api_version", () => {
  const files = [
    "src/features/mindmap/MindMapAgentPanel.tsx",
    "src/features/bank/BankDrillPage.tsx",
    "src/features/bank/BankCourseDetailPage.tsx",
    "src/features/bank/bankExamDraft.ts",
    "src/features/bank/bankExamMedia.ts",
  ];
  for (const rel of files) {
    const src = fs.readFileSync(path.join(root, rel), "utf8");
    assert.match(src, /scopedStorageKey/, `${rel} should use scopedStorageKey`);
  }
  const authGate = fs.readFileSync(path.join(root, "src/components/AuthGate.tsx"), "utf8");
  assert.match(authGate, /isApiVersionCompatible/);
  assert.match(authGate, /clearAllUserBrowserStorage/);
});
