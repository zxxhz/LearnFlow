// 模考题目配图独立持久化：data URL 体积大，不塞进 localStorage 草稿；有 IndexedDB 时按题库缓存配图，
// 恢复草稿时优先从缓存取回，未命中时按题目 ID 请求配图。
import { scopedStorageKey } from "../../lib/userStorage";

const DB_NAME = "learnflow-bank-exam-media";
const STORE_NAME = "media";
const DB_VERSION = 1;

function mediaKey(bankId: string): string | null {
  return scopedStorageKey("exam-media:", bankId);
}

function openMediaDb(): Promise<IDBDatabase | null> {
  return new Promise((resolve) => {
    if (typeof indexedDB === "undefined") {
      resolve(null);
      return;
    }
    try {
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME);
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => resolve(null);
      req.onblocked = () => resolve(null);
    } catch {
      resolve(null);
    }
  });
}

export async function saveExamMedia(
  bankId: string,
  media: Record<string, string[]>,
): Promise<boolean> {
  const key = mediaKey(bankId);
  if (!key) return false;
  const db = await openMediaDb();
  if (!db) return false;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).put(media, key);
      tx.oncomplete = () => {
        db.close();
        resolve(true);
      };
      tx.onerror = () => {
        db.close();
        resolve(false);
      };
      tx.onabort = () => {
        db.close();
        resolve(false);
      };
    } catch {
      db.close();
      resolve(false);
    }
  });
}

export async function loadExamMedia(
  bankId: string,
): Promise<Record<string, string[]> | null> {
  const key = mediaKey(bankId);
  if (!key) return null;
  const db = await openMediaDb();
  if (!db) return null;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).get(key);
      req.onsuccess = () => {
        const value = req.result;
        db.close();
        resolve(value && typeof value === "object" ? (value as Record<string, string[]>) : null);
      };
      req.onerror = () => {
        db.close();
        resolve(null);
      };
    } catch {
      db.close();
      resolve(null);
    }
  });
}
