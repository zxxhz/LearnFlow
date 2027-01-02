// 同步冲突处理面板（云端 Web 与桌面本机管理员共用）
// 展示冲突双方完整内容，支持采用左侧/右侧版本，或编辑合并正文后提交。
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { listSyncConflicts, resolveSyncConflict } from "../../lib/api";
import { apiErrorInfo } from "../../lib/apiError";
import type { SyncConflict, SyncConflictEntry } from "../../lib/types";
import { Button, Spinner, Textarea } from "../../components/ui";
import { showToast } from "../../lib/toast";
import { formatSyncTime } from "../../lib/format";

const DOMAIN_LABELS: Record<string, string> = {
  courses: "课程",
  documents: "章节正文",
  document_versions: "正文版本",
  annotations: "批注",
  knowledge_points: "知识点",
  quizzes: "小测",
  exercises: "课程练习",
  exercise_attempts: "练习作答",
  revisit_plans: "复做计划",
  revisit_events: "复做记录",
  bank_courses: "题库课程",
  question_banks: "题库",
  bank_questions: "题库题目",
  bank_attempts: "刷题作答",
  conversations: "会话",
  messages: "消息",
  learner_profiles: "学习者画像",
  learner_misconceptions: "认知误区",
};

const KIND_LABELS: Record<string, string> = {
  content: "正文内容冲突",
  fields: "字段冲突",
  delete_edit: "删除与编辑并发",
  first_no_base: "首次比对差异",
  delete: "删除状态差异",
  local_only: "仅本侧有内容",
  remote_only: "仅对侧有内容",
};

function domainLabel(domain: string): string {
  return DOMAIN_LABELS[domain] || domain;
}

function kindLabel(kind: string): string {
  return KIND_LABELS[kind] || kind;
}

function entryExists(entry?: SyncConflictEntry | null): boolean {
  return Boolean(entry && entry.exists && entry.payload);
}

function entryPayload(entry?: SyncConflictEntry | null): Record<string, unknown> {
  if (!entry || !entry.exists || !entry.payload || typeof entry.payload !== "object") return {};
  return entry.payload as Record<string, unknown>;
}

function isContentDomain(domain: string): boolean {
  return domain === "documents" || domain === "document_versions";
}

function contentOf(entry?: SyncConflictEntry | null): string | null {
  if (!entry || !entry.exists) return null;
  const payload = entryPayload(entry);
  if (typeof payload.content === "string") return payload.content;
  return null;
}

function prettyJson(value: unknown): string {
  try {
    return JSON.stringify(value ?? {}, null, 2);
  } catch {
    return String(value ?? "");
  }
}

function entryMeta(entry?: SyncConflictEntry | null): string[] {
  if (!entry || !entry.exists) return [];
  const payload = entryPayload(entry);
  const parts: string[] = [];
  const title = payload.title ?? payload.name ?? payload.topic;
  if (typeof title === "string" && title.trim()) parts.push(`标题：${title}`);
  if (payload.version !== undefined && payload.version !== null) {
    parts.push(`版本：v${String(payload.version)}`);
  }
  const updated = payload.updated_at ?? payload.created_at;
  if (typeof updated === "string" && updated.trim()) {
    parts.push(`更新：${formatSyncTime(updated)}`);
  }
  if (typeof entry.revision === "string" && entry.revision.trim()) {
    parts.push(`修订：${entry.revision}`);
  }
  return parts;
}

function buildMergedPayload(
  conflict: SyncConflict,
  draft: string,
  mode: "content" | "json"
): Record<string, unknown> {
  if (mode === "json") {
    let parsed: unknown;
    try {
      parsed = JSON.parse(draft);
    } catch {
      throw new Error("合并内容不是合法 JSON，请检查格式");
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("合并内容必须是 JSON 对象");
    }
    return parsed as Record<string, unknown>;
  }
  const base = entryExists(conflict.base) ? entryPayload(conflict.base) : {};
  const local = entryExists(conflict.local) ? entryPayload(conflict.local) : {};
  const remote = entryExists(conflict.remote) ? entryPayload(conflict.remote) : {};
  const merged: Record<string, unknown> = {
    ...base,
    ...local,
    ...remote,
  };
  merged.content = draft;
  return merged;
}

function EntryCard({
  title,
  entry,
  tone,
  label,
  actionLabel,
  onChoose,
  disabled,
}: {
  title: string;
  entry?: SyncConflictEntry | null;
  tone: "local" | "remote";
  label: string;
  actionLabel: string;
  onChoose: () => void;
  disabled?: boolean;
}) {
  const exists = entryExists(entry);
  const payload = entryPayload(entry);
  const content = isContentDomain("documents") && typeof payload.content === "string" ? payload.content : null;
  const meta = entryMeta(entry);
  const border =
    tone === "local"
      ? "border-brand-200 dark:border-brand-800 bg-brand-50/40 dark:bg-brand-950/20"
      : "border-amber-200 dark:border-amber-800 bg-amber-50/40 dark:bg-amber-950/20";
  return (
    <div className={`flex min-w-0 flex-col rounded-lg border p-3 ${border}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs font-semibold text-gray-900 dark:text-gray-100">
          {title} <span className="font-normal text-gray-500 dark:text-gray-400">· {label}</span>
        </div>
        {!exists && (
          <span className="rounded-full bg-red-100 px-2 py-0.5 text-[11px] font-medium text-red-700 dark:bg-red-950/50 dark:text-red-300">
            此侧已删除
          </span>
        )}
      </div>
      {exists ? (
        <>
          {meta.length > 0 && (
            <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-gray-500 dark:text-gray-400">
              {meta.map((m) => (
                <span key={m}>{m}</span>
              ))}
            </div>
          )}
          {typeof payload.content === "string" ? (
            <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border border-gray-200/70 bg-white/80 p-2.5 text-xs leading-relaxed text-gray-800 dark:border-gray-700 dark:bg-gray-900/60 dark:text-gray-200">
              {payload.content || "（空正文）"}
            </pre>
          ) : (
            <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border border-gray-200/70 bg-white/80 p-2.5 text-[11px] leading-relaxed text-gray-700 dark:border-gray-700 dark:bg-gray-900/60 dark:text-gray-300">
              {prettyJson(payload)}
            </pre>
          )}
        </>
      ) : (
        <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">
          {entry?.deleted_at
            ? `删除时间：${formatSyncTime(entry.deleted_at)}`
            : "该侧没有这份内容（缺失字段不代表删除，但本冲突记录为显式删除/缺失差异）。"}
        </p>
      )}
      <div className="mt-3">
        <Button variant="secondary" className="text-xs" disabled={disabled} onClick={onChoose}>
          {actionLabel}
        </Button>
      </div>
    </div>
  );
}

export default function SyncConflictPanel({
  localLabel,
  remoteLabel,
  onResolved,
  title = "同步冲突处理",
  description,
}: {
  localLabel: string;
  remoteLabel: string;
  onResolved?: () => void;
  title?: string;
  description?: string;
}) {
  const qc = useQueryClient();
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editMode, setEditMode] = useState<"content" | "json">("content");
  const [draft, setDraft] = useState("");
  const [localError, setLocalError] = useState("");

  const {
    data,
    isLoading,
    isFetching,
    refetch,
    error,
  } = useQuery({
    queryKey: ["sync-conflicts"],
    queryFn: () => listSyncConflicts(false),
    staleTime: 5_000,
    refetchInterval: 15_000,
    retry: 1,
  });

  const conflicts = useMemo<SyncConflict[]>(
    () => (Array.isArray(data?.conflicts) ? data.conflicts : []),
    [data]
  );
  const loadError = error ? apiErrorInfo(error) : null;

  const resolveMutation = useMutation({
    mutationFn: (vars: {
      id: string;
      choice: "local" | "remote" | "merged";
      payload?: Record<string, unknown>;
    }) => resolveSyncConflict(vars.id, vars.choice, vars.payload),
    onSuccess: (result, vars) => {
      setEditingId(null);
      setLocalError("");
      qc.invalidateQueries({ queryKey: ["sync-conflicts"] });
      const c = result.conflict;
      const action = c.resolved_action;
      showToast(
        action === "delete"
          ? "冲突已处理：选择删除该内容"
          : vars.choice === "merged"
          ? "冲突已处理：合并内容已提交"
          : `冲突已处理：采用${vars.choice === "local" ? localLabel : remoteLabel}`
      );
      onResolved?.();
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setLocalError(info.message);
      showToast(`❌ 冲突处理失败：${info.message}`);
    },
  });

  const startMerge = (conflict: SyncConflict) => {
    setLocalError("");
    const localContent = contentOf(conflict.local);
    const remoteContent = contentOf(conflict.remote);
    const contentMode = isContentDomain(conflict.domain) || localContent !== null || remoteContent !== null;
    setEditMode(contentMode ? "content" : "json");
    if (contentMode) {
      setDraft(localContent ?? remoteContent ?? "");
    } else {
      const base = entryExists(conflict.base) ? entryPayload(conflict.base) : {};
      const local = entryExists(conflict.local) ? entryPayload(conflict.local) : {};
      const remote = entryExists(conflict.remote) ? entryPayload(conflict.remote) : {};
      setDraft(prettyJson({ ...base, ...local, ...remote }));
    }
    setEditingId(conflict.id);
  };

  const submitMerged = (conflict: SyncConflict) => {
    setLocalError("");
    try {
      const payload = buildMergedPayload(conflict, draft, editMode);
      resolveMutation.mutate({ id: conflict.id, choice: "merged", payload });
    } catch (e) {
      setLocalError((e as Error).message);
    }
  };

  const choose = (conflict: SyncConflict, choice: "local" | "remote") => {
    setLocalError("");
    resolveMutation.mutate({ id: conflict.id, choice });
  };

  return (
    <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">{title}</h2>
          <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
            {description ||
              `冲突不会自动覆盖任一侧。请对照${localLabel}与${remoteLabel}两份内容，选择保留其中一份，或编辑合并正文后提交；处理前基准不会推进。`}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {isFetching && <Spinner className="h-3.5 w-3.5" />}
          <Button variant="secondary" className="text-xs" disabled={isFetching} onClick={() => void refetch()}>
            刷新冲突
          </Button>
        </div>
      </div>

      {isLoading ? (
        <div className="mt-4 flex items-center gap-2 text-sm text-gray-500 dark:text-gray-400">
          <Spinner className="h-4 w-4" /> 正在读取同步冲突…
        </div>
      ) : loadError ? (
        <div className="mt-4 rounded-lg border border-amber-200 dark:border-amber-900/60 bg-amber-50 dark:bg-amber-950/30 p-3 text-xs text-amber-800 dark:text-amber-300">
          {loadError.code === "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM"
            ? "同步账号或服务器已更换：请先回到原账号处理冲突，或在桌面设置中确认切换后同步。"
            : `读取冲突失败：${loadError.message}`}
        </div>
      ) : conflicts.length === 0 ? (
        <p className="mt-4 rounded-lg border border-dashed border-gray-200 dark:border-gray-700 p-4 text-xs text-gray-500 dark:text-gray-400">
          当前没有待处理的同步冲突。
        </p>
      ) : (
        <div className="mt-4 space-y-4">
          {conflicts.map((conflict) => {
            const isEditing = editingId === conflict.id;
            const pending = resolveMutation.isPending;
            return (
              <div
                key={conflict.id}
                className="rounded-xl border border-gray-200 dark:border-gray-700 bg-gray-50/60 dark:bg-gray-950/20 p-4"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="rounded-full bg-purple-100 px-2 py-0.5 text-xs font-medium text-purple-700 dark:bg-purple-950/50 dark:text-purple-300">
                      {domainLabel(conflict.domain)}
                    </span>
                    <span className="text-sm font-medium text-gray-900 dark:text-gray-100">
                      {kindLabel(conflict.kind)}
                    </span>
                    <span className="font-mono text-[11px] text-gray-500 dark:text-gray-400">
                      {conflict.entity_id}
                    </span>
                  </div>
                  <span className="text-[11px] text-gray-400 dark:text-gray-500">
                    {conflict.created_at ? `产生于 ${formatSyncTime(conflict.created_at)}` : ""}
                  </span>
                </div>
                {conflict.base && conflict.base.exists && (
                  <div className="mt-1 text-[11px] text-gray-400 dark:text-gray-500">
                    共同基准修订：{conflict.base.revision || conflict.base_revision || "—"}
                  </div>
                )}

                <div className="mt-3 grid grid-cols-1 gap-3 lg:grid-cols-2">
                  <EntryCard
                    title="左侧"
                    entry={conflict.local}
                    tone="local"
                    label={localLabel}
                    actionLabel={`采用${localLabel}`}
                    onChoose={() => choose(conflict, "local")}
                    disabled={pending}
                  />
                  <EntryCard
                    title="右侧"
                    entry={conflict.remote}
                    tone="remote"
                    label={remoteLabel}
                    actionLabel={`采用${remoteLabel}`}
                    onChoose={() => choose(conflict, "remote")}
                    disabled={pending}
                  />
                </div>

                <div className="mt-3 flex flex-wrap items-center gap-2">
                  <Button
                    variant="secondary"
                    className="text-xs"
                    disabled={pending}
                    onClick={() => (isEditing ? setEditingId(null) : startMerge(conflict))}
                  >
                    {isEditing ? "收起合并编辑" : "合并正文 / 内容并提交"}
                  </Button>
                  <span className="text-[11px] text-gray-400 dark:text-gray-500">
                    提交后生成新修订；冲突记录保留可追溯。
                  </span>
                </div>

                {isEditing && (
                  <div className="mt-3 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-3">
                    <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                      <span className="text-xs font-medium text-gray-700 dark:text-gray-300">
                        {editMode === "content" ? "合并正文（可自由编辑）" : "合并内容（JSON 对象）"}
                      </span>
                      {editMode === "content" && (
                        <div className="flex flex-wrap gap-1.5">
                          <Button
                            variant="secondary"
                            className="text-[11px] px-2 py-1"
                            disabled={!entryExists(conflict.local)}
                            onClick={() => setDraft(contentOf(conflict.local) ?? "")}
                          >
                            载入{localLabel}正文
                          </Button>
                          <Button
                            variant="secondary"
                            className="text-[11px] px-2 py-1"
                            disabled={!entryExists(conflict.remote)}
                            onClick={() => setDraft(contentOf(conflict.remote) ?? "")}
                          >
                            载入{remoteLabel}正文
                          </Button>
                        </div>
                      )}
                    </div>
                    <Textarea
                      value={draft}
                      onChange={(e) => setDraft(e.target.value)}
                      rows={editMode === "content" ? 12 : 14}
                      className="font-mono text-xs leading-relaxed"
                      placeholder={editMode === "content" ? "在此合并两侧正文…" : "{ }"}
                    />
                    {localError && (
                      <p className="mt-2 text-xs text-red-600 dark:text-red-400">{localError}</p>
                    )}
                    <div className="mt-2 flex flex-wrap items-center gap-2">
                      <Button
                        disabled={pending || !draft.trim()}
                        onClick={() => submitMerged(conflict)}
                      >
                        {pending ? (
                          <>
                            <Spinner className="h-3.5 w-3.5" /> 提交中…
                          </>
                        ) : (
                          "提交合并结果"
                        )}
                      </Button>
                      <Button
                        variant="secondary"
                        disabled={pending}
                        onClick={() => {
                          setEditingId(null);
                          setLocalError("");
                        }}
                      >
                        取消
                      </Button>
                    </div>
                  </div>
                )}

                {!isEditing && localError && (
                  <p className="mt-2 text-xs text-red-600 dark:text-red-400">{localError}</p>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
