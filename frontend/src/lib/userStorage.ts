// 浏览器私有学习存储的账号作用域隔离与登出/切号集中清理（方案 §3.1）
// 私有键统一拼接 [instance_id, user.id] 作用域前缀，拒绝认领旧版无主数据。
import { clearOfflineCache } from "./offlineCache";

const MEDIA_DB_NAME = "learnflow-bank-exam-media";
const PRIVATE_LS_PREFIXES = [
  "learnflow_mindmap_agent_msgs_",
  "learnflow.bank-drill.",
  "learnflow.bank-course-drill.",
  "learnflow.bank-exam-draft.",
];

let activeUserStorageScope: string | null = null;
let cloudModeEnabled = false;

export function configureUserStorageMode(isCloud: boolean): void {
  cloudModeEnabled = isCloud;
  if (!isCloud && !activeUserStorageScope) {
    activeUserStorageScope = "local";
  }
}

export function setUserStorageScope(scope: string | null): void {
  activeUserStorageScope = scope && scope.trim() ? scope.trim() : null;
}

export function getUserStorageScope(): string | null {
  if (activeUserStorageScope) return activeUserStorageScope;
  return cloudModeEnabled ? null : "local";
}

function encodeScope(scope: string): string {
  return encodeURIComponent(scope);
}

/** 构造带账号作用域的存储键；云端未确认身份时返回 null（拒绝读写无主旧键）。 */
export function scopedStorageKey(prefix: string, id: string): string | null {
  const scope = getUserStorageScope();
  if (!scope || !id) return null;
  return `${prefix}${encodeScope(scope)}:${id}`;
}

/** 仅清理模考配图 IndexedDB（避免切号残留上一账号的题干配图 data URL）。 */
export async function clearAllExamMedia(): Promise<void> {
  if (typeof indexedDB === "undefined") return;
  await new Promise<void>((resolve) => {
    try {
      const req = indexedDB.deleteDatabase(MEDIA_DB_NAME);
      req.onsuccess = () => resolve();
      req.onerror = () => resolve();
      req.onblocked = () => resolve();
    } catch {
      resolve();
    }
  });
}

/** 清理全部私有学习存储（含旧版无主前缀键、离线缓存 IDB 与模考配图 IDB）。 */
export async function clearAllUserBrowserStorage(): Promise<void> {
  try {
    const keysToRemove: string[] = [];
    for (let i = 0; i < localStorage.length; i += 1) {
      const k = localStorage.key(i);
      if (k && PRIVATE_LS_PREFIXES.some((p) => k.startsWith(p))) {
        keysToRemove.push(k);
      }
    }
    for (const k of keysToRemove) {
      localStorage.removeItem(k);
    }
  } catch {
    /* ignore storage errors */
  }
  await Promise.all([clearOfflineCache(), clearAllExamMedia()]);
}

export const USER_STORAGE_PREFIXES = PRIVATE_LS_PREFIXES;
