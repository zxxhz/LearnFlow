// 作答 attempt_id 生成与幂等复用工具（issue 07）
// 后端本地 /api/banks/attempts 与云端均要求 [A-Za-z0-9_-]{1,64}；
// 同 ID 重试幂等返回原结果，跨题复用由后端 409 拦截（前端按题隔离生成，不复用旧 ID）。

const ATTEMPT_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;

function randomHex(bytes: number): string {
  const out: string[] = [];
  if (
    typeof globalThis !== "undefined" &&
    globalThis.crypto &&
    typeof globalThis.crypto.getRandomValues === "function"
  ) {
    const arr = new Uint8Array(bytes);
    globalThis.crypto.getRandomValues(arr);
    for (let i = 0; i < arr.length; i += 1) {
      out.push(arr[i].toString(16).padStart(2, "0"));
    }
    return out.join("");
  }
  for (let i = 0; i < bytes * 2; i += 1) {
    out.push(Math.floor(Math.random() * 16).toString(16));
  }
  return out.join("");
}

/** 生成安全 attempt_id：优先 crypto.randomUUID，降级 getRandomValues/Math.random；长度 ≤ 64 */
export function newAttemptId(prefix = "att"): string {
  const safePrefix = String(prefix || "att").replace(/[^A-Za-z0-9_-]/g, "").slice(0, 16) || "att";
  let id = "";
  if (
    typeof globalThis !== "undefined" &&
    globalThis.crypto &&
    typeof globalThis.crypto.randomUUID === "function"
  ) {
    try {
      id = `${safePrefix}_${globalThis.crypto.randomUUID().replace(/-/g, "")}`;
    } catch {
      id = "";
    }
  }
  if (!id) {
    const ts = Date.now().toString(36);
    // 12 字节随机串（24 hex）足够降低碰撞概率，总长稳定在 64 以内
    id = `${safePrefix}_${ts}_${randomHex(12)}`;
  }
  id = id.replace(/[^A-Za-z0-9_-]/g, "").slice(0, 64);
  if (!id || !ATTEMPT_ID_RE.test(id)) {
    id = `att_${randomHex(12)}`.slice(0, 64);
  }
  return id;
}

/** 按题目 key 取已有 attempt_id；不存在时生成并存入映射（重试复用同一 ID） */
export function getOrCreateAttemptId(store: Record<string, string>, key: string): string {
  const existing = store[key];
  if (existing && ATTEMPT_ID_RE.test(existing)) return existing;
  const created = newAttemptId();
  store[key] = created;
  return created;
}

/** 成功拿到结果或撤回后清理该题 attempt_id（下次新作答生成新 ID） */
export function clearAttemptId(store: Record<string, string>, key: string): void {
  delete store[key];
}
