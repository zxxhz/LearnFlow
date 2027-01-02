// 统一解析后端错误：兼容字符串 detail 与结构化 {code,message,retryable} detail。
import { ApiError } from "./api";

export interface ApiErrorInfo {
  message: string;
  code?: string;
  status?: number;
  retryable?: boolean;
  detail?: unknown;
}

export function apiErrorInfo(err: unknown): ApiErrorInfo {
  if (err instanceof ApiError) {
    const payload = err.data as { detail?: unknown } | undefined;
    const detail = payload?.detail;
    if (detail && typeof detail === "object") {
      const obj = detail as Record<string, unknown>;
      const message =
        typeof obj.message === "string" && obj.message.trim()
          ? obj.message
          : typeof obj.code === "string" && obj.code.trim()
          ? obj.code
          : err.message;
      return {
        message,
        code: typeof obj.code === "string" ? obj.code : undefined,
        status: err.status,
        retryable: typeof obj.retryable === "boolean" ? obj.retryable : undefined,
        detail,
      };
    }
    return {
      message: typeof detail === "string" && detail.trim() ? detail : err.message,
      status: err.status,
      detail,
    };
  }
  if (err instanceof Error) {
    // 旧 request 可能把对象 detail 序列化为 JSON 字符串，尽量提取可读 message。
    const raw = err.message || "";
    try {
      const parsed = JSON.parse(raw) as { code?: unknown; message?: unknown };
      if (parsed && typeof parsed === "object") {
        const message = typeof parsed.message === "string" ? parsed.message : raw;
        return {
          message,
          code: typeof parsed.code === "string" ? parsed.code : undefined,
        };
      }
    } catch {
      /* 非 JSON 错误消息 */
    }
    return { message: raw || "请求失败" };
  }
  return { message: "请求失败" };
}
