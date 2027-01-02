// 轻量只读离线缓存（纯原生 IndexedDB，零外部依赖）
// 仅在网络断开时回落读取已打开过的课程、讲义、题库与错题本。

const DB_NAME = "learnflow-offline-cache";
const STORE_NAME = "entries";
const DB_VERSION = 1;
const DEFAULT_MAX_ENTRIES = 60;

interface CacheEntry<T = unknown> {
  key: string;
  scope: string;
  data: T;
  updatedAt: number;
}

let activeScope = "default";
let generation = 0;

export function cacheGeneration(): number {
  return generation;
}

export function invalidateCacheRequests(): void {
  generation++;
}

export function setOfflineCacheScope(scope: string | null | undefined): void {
  const next = (scope || "").trim();
  if (next && next !== activeScope) {
    invalidateCacheRequests();
    activeScope = next;
  }
}

function scopedKey(key: string): string {
  return `${activeScope}::${key}`;
}

function hasIdb(): boolean {
  return typeof window !== "undefined" && typeof window.indexedDB !== "undefined";
}

function openDb(): Promise<IDBDatabase | null> {
  if (!hasIdb()) return Promise.resolve(null);
  return new Promise((resolve) => {
    try {
      const req = window.indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME, { keyPath: "key" });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => resolve(null);
    } catch {
      resolve(null);
    }
  });
}

export async function getCachedJson<T>(key: string): Promise<T | null> {
  const started = generation;
  const db = await openDb();
  if (!db) return null;
  if (started !== generation) { db.close(); return null; }
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, "readonly");
      const store = tx.objectStore(STORE_NAME);
      const req = store.get(scopedKey(key));
      req.onsuccess = () => {
        const entry = req.result as CacheEntry<T> | undefined;
        resolve(started === generation && entry ? entry.data : null);
      };
      req.onerror = () => resolve(null);
      tx.oncomplete = () => db.close();
      tx.onerror = () => db.close();
    } catch {
      db.close();
      resolve(null);
    }
  });
}

export async function setCachedJson<T>(
  key: string,
  data: T,
  maxEntries: number = DEFAULT_MAX_ENTRIES
): Promise<void> {
  const started = generation;
  const db = await openDb();
  if (!db) return;
  if (started !== generation) { db.close(); return; }
  await new Promise<void>((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, "readwrite");
      const store = tx.objectStore(STORE_NAME);
      const entry: CacheEntry<T> = {
        key: scopedKey(key),
        scope: activeScope,
        data,
        updatedAt: Date.now(),
      };
      store.put(entry);

      const allReq = store.getAll();
      allReq.onsuccess = () => {
        const entries = (allReq.result as CacheEntry[]) || [];
        if (entries.length > maxEntries) {
          entries.sort((a, b) => a.updatedAt - b.updatedAt);
          const removeCount = entries.length - maxEntries;
          for (let i = 0; i < removeCount; i++) {
            store.delete(entries[i].key);
          }
        }
      };

      tx.oncomplete = () => {
        db.close();
        resolve();
      };
      tx.onerror = () => {
        db.close();
        resolve();
      };
    } catch {
      db.close();
      resolve();
    }
  });
}

export async function clearOfflineCache(): Promise<void> {
  invalidateCacheRequests();
  const db = await openDb();
  if (!db) return;
  await new Promise<void>((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).clear();
      tx.oncomplete = () => {
        db.close();
        resolve();
      };
      tx.onerror = () => {
        db.close();
        resolve();
      };
    } catch {
      db.close();
      resolve();
    }
  });
}
