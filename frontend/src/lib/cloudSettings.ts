// 云端/本地共用模型设置表单的纯函数：密钥脱敏、空值不覆盖与换地址防凭据外泄。
import type { LLMConfig, SceneLLMConfig, SceneName } from "./types";

/** 提取可提交的密钥草稿：空白或回显掩码（****）一律视为未修改。 */
export function cleanSecretDraft(value?: string | null): string | undefined {
  const trimmed = (value ?? "").trim();
  if (!trimmed || trimmed.includes("****")) return undefined;
  return trimmed;
}

/** 更换 Base URL 且已保存密钥时，必须重新输入新密钥，禁止静默沿用旧服务商密钥。 */
export function baseUrlChangeRequiresKey(
  savedBaseUrl: string | undefined,
  savedMaskedKey: string | undefined,
  nextBaseUrl: string | undefined,
  nextKeyDraft: string | undefined
): boolean {
  const oldBase = (savedBaseUrl ?? "").trim().replace(/\/+$/, "");
  const nextBase = (nextBaseUrl ?? "").trim().replace(/\/+$/, "");
  const hadSavedKey = Boolean((savedMaskedKey ?? "").trim());
  return Boolean(
    oldBase && nextBase && oldBase !== nextBase && hadSavedKey && !cleanSecretDraft(nextKeyDraft)
  );
}

export function buildLlmSettingsPayload(
  llm: LLMConfig,
  scenes: Record<SceneName, SceneLLMConfig>
): {
  llm: Partial<LLMConfig>;
  scenes: Partial<Record<SceneName, Partial<SceneLLMConfig>>>;
} {
  const llmPayload: Partial<LLMConfig> = {
    base_url: (llm.base_url ?? "").trim(),
    model: (llm.model ?? "").trim(),
    reasoning_effort: llm.reasoning_effort || "",
  };
  const llmKey = cleanSecretDraft(llm.api_key);
  if (llmKey) llmPayload.api_key = llmKey;

  const scenesPayload: Partial<Record<SceneName, Partial<SceneLLMConfig>>> = {};
  (Object.keys(scenes) as SceneName[]).forEach((name) => {
    const scene = scenes[name];
    const entry: Partial<SceneLLMConfig> = {
      base_url: (scene.base_url ?? "").trim(),
      model: (scene.model ?? "").trim(),
      reasoning_effort: scene.reasoning_effort || "",
    };
    const sceneKey = cleanSecretDraft(scene.api_key);
    if (sceneKey) entry.api_key = sceneKey;
    scenesPayload[name] = entry;
  });
  return { llm: llmPayload, scenes: scenesPayload };
}
