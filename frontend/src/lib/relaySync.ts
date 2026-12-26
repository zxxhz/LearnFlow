// 云端同步结果未同步项/冲突数整理（issue 13）
// 后端 push 带 unsupported_sync，pull 带 unsupported + conflicts，both 合并为 unsupported + conflicts。
import type { RelaySyncResult, RelaySyncUnsupportedItem } from "./types";

const SYNC_ENTITY_LABELS: Record<string, string> = {
  exercises: "课程练习",
  exercise_attempts: "练习作答",
  learner_misconceptions: "认知盲区",
};

export interface RelaySyncNotes {
  unsupportedText?: string;
  conflictsText?: string;
  lines: string[];
  unsupportedCount: number;
  conflictCount: number;
}

function normalizeUnsupported(result: RelaySyncResult): RelaySyncUnsupportedItem[] {
  const raw: Array<RelaySyncUnsupportedItem | string> = [];
  if (Array.isArray(result.unsupported)) raw.push(...result.unsupported);
  if (Array.isArray(result.unsupported_sync)) raw.push(...result.unsupported_sync);
  const byEntity = new Map<string, RelaySyncUnsupportedItem>();
  for (const item of raw) {
    const entity = typeof item === "string" ? item : String((item && item.entity) || "").trim();
    if (!entity) continue;
    const count =
      typeof item === "object" && typeof item.count === "number" && Number.isFinite(item.count)
        ? item.count
        : undefined;
    const reason = typeof item === "object" && typeof item.reason === "string" ? item.reason : undefined;
    const prev = byEntity.get(entity);
    if (prev) {
      // 双向同步时 pull 与 push 会返回同一实体：合并计数，避免重复列出
      byEntity.set(entity, {
        ...prev,
        count: prev.count != null && count != null ? Math.max(prev.count, count) : prev.count ?? count,
        reason: prev.reason || reason,
      });
    } else {
      byEntity.set(entity, { entity, count, reason });
    }
  }
  return Array.from(byEntity.values());
}

export function describeRelaySync(result: RelaySyncResult): RelaySyncNotes {
  const items = normalizeUnsupported(result);
  const conflicts = Array.isArray(result.conflicts) ? result.conflicts : [];
  const unsupportedCount = items.length;
  const conflictCount = conflicts.length;

  const labels = items.map((it) => {
    const label = SYNC_ENTITY_LABELS[it.entity] || it.entity;
    return it.count != null && it.count > 0 ? `${label}（${it.count} 条）` : label;
  });
  const hasExercises = items.some(
    (it) => it.entity === "exercises" || it.entity === "exercise_attempts"
  );

  const lines: string[] = [];
  let unsupportedText: string | undefined;
  if (labels.length > 0) {
    unsupportedText = `以下内容暂未同步到云端：${labels.join("、")}`;
    if (hasExercises) unsupportedText += "；每日学习时长已同步";
    lines.push(unsupportedText);
  }
  let conflictsText: string | undefined;
  if (conflictCount > 0) {
    conflictsText = `同步冲突 ${conflictCount} 条（已保留本地较新版本，待下次推送）`;
    lines.push(conflictsText);
  }
  return { unsupportedText, conflictsText, lines, unsupportedCount, conflictCount };
}
