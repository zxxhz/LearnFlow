// 稳定请求重试键：同一逻辑请求（参数不变）重试复用同一个 Idempotency-Key，
// 参数变化才生成新键，避免网络抖动重试导致重复建课/重复增章/重复批注。

export function newRequestKey(): string {
  try {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
  } catch {
    /* ignore */
  }
  return `req-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}

export class RequestKeyKeeper {
  private lastPayload = "";
  private key = "";

  keyFor(payload: unknown): string {
    let serialized = "";
    try {
      serialized = JSON.stringify(payload);
    } catch {
      serialized = String(payload);
    }
    if (!this.key || serialized !== this.lastPayload) {
      this.lastPayload = serialized;
      this.key = newRequestKey();
    }
    return this.key;
  }

  reset(): void {
    this.lastPayload = "";
    this.key = "";
  }
}
