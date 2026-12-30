// 题库列表页：统一展示全部题库，归属课程的题库以课程标题外框包裹其章节题库
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../lib/api";
import {
  Badge,
  Button,
  ConfirmDialog,
  DropdownMenu,
  EmptyState,
  ErrorText,
  Input,
  Modal,
  Select,
  Spinner,
  Textarea,
} from "../../components/ui";
import type { Bank, BankAnalysis, BankCourse, BankLinkedCourseOption } from "../../lib/types";
import BankPromptModal from "./BankPromptModal";
import PasteImportModal from "./PasteImportModal";
import ReplaceBankModal from "./ReplaceBankModal";
import { BANK_FILE_ACCEPT, BANK_FILE_SUPPORT_TEXT, TYPE_LABEL } from "./bankUtils";
import { showToast } from "../../lib/toast";

/** 阻止卡片整行点击误触内部链接、按钮或菜单 */
function isInteractiveTarget(target: EventTarget | null): boolean {
  return (
    target instanceof HTMLElement &&
    !!target.closest('a, button, input, select, textarea, [role="menu"], [role="menuitem"]')
  );
}

/** 题库课程选择下拉（空串 = 不归入课程） */
export function BankCourseSelect({
  courses,
  value,
  onChange,
  disabled,
  placeholder = "不归入课程",
}: {
  courses: BankCourse[];
  value: string;
  onChange: (courseId: string) => void;
  disabled?: boolean;
  placeholder?: string;
}) {
  return (
    <Select
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
      className="text-xs"
      aria-label="归属题库课程"
    >
      <option value="">{placeholder}</option>
      {courses.map((c) => (
        <option key={c.id} value={c.id}>
          📚 {c.name}（{c.chapter_count} 章）
        </option>
      ))}
    </Select>
  );
}

/** 新建 / 编辑题库课程弹窗 */
export function BankCourseFormModal({
  open,
  course,
  onClose,
  onSaved,
}: {
  open: boolean;
  course?: BankCourse | null;
  onClose: () => void;
  onSaved?: (saved: BankCourse) => void;
}) {
  const qc = useQueryClient();
  const isEdit = !!course;
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [linkedCourseId, setLinkedCourseId] = useState("");
  const [error, setError] = useState("");

  const { data: courseOptions } = useQuery({
    queryKey: ["bank-course-options"],
    queryFn: api.banks.courseOptions,
    staleTime: 30_000,
    enabled: open,
  });

  useEffect(() => {
    if (!open) return;
    setName(course?.name ?? "");
    setDescription(course?.description ?? "");
    setLinkedCourseId(course?.linked_course_id ?? "");
    setError("");
  }, [open, course]);

  const save = useMutation({
    mutationFn: () =>
      isEdit
        ? api.banks.updateCourse(course!.id, {
            name: name.trim(),
            description: description.trim(),
            linked_course_id: linkedCourseId,
          })
        : api.banks.createCourse({
            name: name.trim(),
            description: description.trim(),
            linked_course_id: linkedCourseId,
          }),
    onSuccess: (saved) => {
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      qc.invalidateQueries({ queryKey: ["bank-course", saved.id] });
      qc.invalidateQueries({ queryKey: ["banks"] });
      showToast(isEdit ? "✅ 题库课程已更新" : "✅ 已新建题库课程");
      onSaved?.(saved);
      onClose();
    },
    onError: (e) => setError((e as Error).message),
  });

  const options: BankLinkedCourseOption[] = courseOptions ?? [];

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={isEdit ? `✏️ 编辑题库课程` : "📚 新建题库课程"}
      width="max-w-md"
    >
      <div className="space-y-3 text-xs">
        <div>
          <label className="mb-1 block font-medium text-gray-700 dark:text-gray-300">
            课程名称
          </label>
          <Input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="例如：计算机网络、操作系统、C++ 进阶"
            autoFocus
            onKeyDown={(e) => {
              if (e.key === "Enter" && name.trim() && !save.isPending) save.mutate();
            }}
          />
        </div>
        <div>
          <label className="mb-1 block font-medium text-gray-700 dark:text-gray-300">
            简介（可选）
          </label>
          <Textarea
            rows={2}
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="例如：期末复习 / 考研真题分章题库"
            className="text-xs"
          />
        </div>
        <div>
          <label className="mb-1 block font-medium text-gray-700 dark:text-gray-300">
            关联学习课程（可选）
          </label>
          <Select
            value={linkedCourseId}
            onChange={(e) => setLinkedCourseId(e.target.value)}
            className="text-xs"
            aria-label="关联学习课程"
          >
            <option value="">不关联学习课程（纯独立题库）</option>
            {options.map((opt) => (
              <option key={opt.course_id} value={opt.course_id}>
                🎓 {opt.course_title}
              </option>
            ))}
          </Select>
          <p className="mt-1 text-[11px] text-gray-400 dark:text-gray-500">
            关联后，可为题目选择该学习课程的知识点，学习课程详情页也会显示本套题库入口。
          </p>
        </div>
        {error && <ErrorText>{error}</ErrorText>}
        <div className="flex justify-end gap-2 pt-2">
          <Button variant="secondary" onClick={onClose}>
            取消
          </Button>
          <Button
            disabled={!name.trim() || save.isPending}
            onClick={() => save.mutate()}
          >
            {save.isPending ? <Spinner className="h-3.5 w-3.5" /> : isEdit ? "保存" : "创建"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

/** 删除题库课程确认弹窗：默认保留章节为独立题库，也可勾选连同章节删除 */
export function DeleteBankCourseModal({
  course,
  onClose,
  onDeleted,
}: {
  course: BankCourse | null;
  onClose: () => void;
  onDeleted?: () => void;
}) {
  const qc = useQueryClient();
  const [deleteBanks, setDeleteBanks] = useState(false);

  useEffect(() => {
    if (course) setDeleteBanks(false);
  }, [course]);

  const remove = useMutation({
    mutationFn: ({ id, delBanks }: { id: string; delBanks: boolean }) =>
      api.banks.deleteCourse(id, delBanks),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      qc.invalidateQueries({ queryKey: ["banks"] });
      showToast(deleteBanks ? "✅ 已删除题库课程及下属章节" : "✅ 已删除题库课程（章节已保留在题库列表中）");
      onClose();
      onDeleted?.();
    },
    onError: (e) => {
      showToast(`❌ ${(e as Error).message}`);
      onClose();
    },
  });

  return (
    <Modal
      open={!!course}
      onClose={onClose}
      title="删除题库课程"
      width="max-w-sm"
    >
      <p className="text-xs leading-relaxed text-gray-600 dark:text-gray-300">
        确定删除题库课程「<span className="font-semibold">{course?.name}</span>」？
      </p>
      {(course?.chapter_count ?? 0) > 0 && (
        <label className="mt-3 flex cursor-pointer items-start gap-2 rounded-lg border border-gray-200 bg-gray-50/70 p-2.5 text-xs dark:border-gray-700 dark:bg-gray-800/50">
          <input
            type="checkbox"
            checked={deleteBanks}
            onChange={(e) => setDeleteBanks(e.target.checked)}
            className="mt-0.5 rounded text-red-600 focus:ring-red-500"
          />
          <span className="text-gray-700 dark:text-gray-300">
            同时删除下属 <span className="font-semibold">{course?.chapter_count}</span> 个章节题库及全部作答记录
            <span className="mt-0.5 block text-[11px] text-gray-400">
              不勾选时，这些章节题库会保留在题库列表中。
            </span>
          </span>
        </label>
      )}
      <div className="mt-4 flex justify-end gap-2">
        <Button variant="secondary" onClick={onClose}>
          取消
        </Button>
        <Button
          variant={deleteBanks ? "danger" : "primary"}
          disabled={remove.isPending}
          onClick={() => course && remove.mutate({ id: course.id, delBanks: deleteBanks })}
        >
          {remove.isPending ? <Spinner className="h-3.5 w-3.5" /> : "确认删除"}
        </Button>
      </div>
    </Modal>
  );
}

export default function BankListPage() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const documentIdFilter = (searchParams.get("document_id") || "").trim();
  const qc = useQueryClient();
  const { data: coursesData, isLoading: loadingCourses, error: coursesError } = useQuery({
    queryKey: ["bank-courses"],
    queryFn: () => api.banks.listCourses(),
    enabled: !documentIdFilter,
  });
  const { data: banksData, isLoading: loadingBanks, error: banksError } = useQuery({
    queryKey: ["banks", documentIdFilter],
    queryFn: () => api.banks.list(documentIdFilter ? { document_id: documentIdFilter } : undefined),
  });

  const [courseFormOpen, setCourseFormOpen] = useState(false);
  const [editCourseTarget, setEditCourseTarget] = useState<BankCourse | null>(null);
  const [deleteCourseTarget, setDeleteCourseTarget] = useState<BankCourse | null>(null);

  const [importOpen, setImportOpen] = useState(false);
  const [importDefaultCourseId, setImportDefaultCourseId] = useState("");
  const [collapsedCourses, setCollapsedCourses] = useState<Record<string, boolean>>({});
  const [reordering, setReordering] = useState(false);
  const [draftTopOrder, setDraftTopOrder] = useState<{ kind: "course" | "bank"; id: string }[]>([]);
  const [draftChapterOrder, setDraftChapterOrder] = useState<Record<string, string[]>>({});
  const [pasteImportOpen, setPasteImportOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<Bank | null>(null);
  const [renameTarget, setRenameTarget] = useState<Bank | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [promptTarget, setPromptTarget] = useState<Bank | null>(null);
  const [replaceTarget, setReplaceTarget] = useState<Bank | null>(null);
  const [moveTarget, setMoveTarget] = useState<Bank | null>(null);

  const toggleCourse = (courseId: string) => {
    setCollapsedCourses((prev) => ({ ...prev, [courseId]: !prev[courseId] }));
  };

  const rename = useMutation({
    mutationFn: ({ id, name }: { id: string; name: string }) => api.banks.rename(id, name),
    onSuccess: () => {
      setRenameTarget(null);
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      qc.invalidateQueries({ queryKey: ["bank-course"] });
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const moveBank = useMutation({
    mutationFn: ({ id, bankCourseId }: { id: string; bankCourseId: string }) =>
      api.banks.update(id, { bank_course_id: bankCourseId }),
    onSuccess: (updated) => {
      setMoveTarget(null);
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      qc.invalidateQueries({ queryKey: ["bank-course"] });
      showToast(updated.bank_course_id ? `✅ 已归入「${updated.bank_course_name || "题库课程"}」` : "✅ 已移出课程");
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const remove = useMutation({
    mutationFn: (id: string) => api.banks.remove(id),
    onSuccess: () => {
      setDeleteTarget(null);
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      qc.invalidateQueries({ queryKey: ["bank-course"] });
    },
    onError: (e) => {
      setDeleteTarget(null);
      showToast(`❌ ${(e as Error).message}`);
    },
  });

  const courses = documentIdFilter ? [] : coursesData ?? [];
  const courseIdSet = useMemo(() => new Set(courses.map((c) => c.id)), [courses]);
  const standaloneBanks = useMemo(
    () => (banksData ?? []).filter((b) => !b.bank_course_id || !courseIdSet.has(b.bank_course_id)),
    [banksData, courseIdSet],
  );
  const unifiedItems = useMemo(() => {
    type UnifiedItem =
      | { kind: "course"; sortOrder: number; createdAt: string; course: BankCourse }
      | { kind: "bank"; sortOrder: number; createdAt: string; bank: Bank };
    const normOrder = (v?: number) => (typeof v === "number" && v > 0 ? v : 0);
    const items: UnifiedItem[] = [
      ...courses.map(
        (course): UnifiedItem => ({
          kind: "course",
          sortOrder: normOrder(course.sort_order),
          createdAt: course.created_at || "",
          course,
        }),
      ),
      ...standaloneBanks.map(
        (bank): UnifiedItem => ({
          kind: "bank",
          sortOrder: normOrder(bank.sort_order),
          createdAt: bank.created_at || "",
          bank,
        }),
      ),
    ];
    items.sort((a, b) => {
      if (a.sortOrder !== b.sortOrder) return a.sortOrder - b.sortOrder;
      return (b.createdAt || "").localeCompare(a.createdAt || "");
    });
    return items;
  }, [courses, standaloneBanks]);

  const canReorder = unifiedItems.length >= 2 || courses.some((c) => c.chapters.length >= 2);

  const enterReorderMode = () => {
    setDraftTopOrder(
      unifiedItems.map((it) =>
        it.kind === "course"
          ? { kind: "course" as const, id: it.course.id }
          : { kind: "bank" as const, id: it.bank.id },
      ),
    );
    const chMap: Record<string, string[]> = {};
    for (const c of courses) {
      chMap[c.id] = c.chapters.map((ch) => ch.id);
    }
    setDraftChapterOrder(chMap);
    setReordering(true);
  };

  const moveTopItem = (idx: number, delta: -1 | 1) => {
    setDraftTopOrder((prev) => {
      const nextIdx = idx + delta;
      if (nextIdx < 0 || nextIdx >= prev.length) return prev;
      const copy = [...prev];
      [copy[idx], copy[nextIdx]] = [copy[nextIdx], copy[idx]];
      return copy;
    });
  };

  const moveChapterItem = (courseId: string, idx: number, delta: -1 | 1) => {
    setDraftChapterOrder((prev) => {
      const cur = prev[courseId] ?? [];
      const nextIdx = idx + delta;
      if (nextIdx < 0 || nextIdx >= cur.length) return prev;
      const copy = [...cur];
      [copy[idx], copy[nextIdx]] = [copy[nextIdx], copy[idx]];
      return { ...prev, [courseId]: copy };
    });
  };

  const saveOrder = useMutation({
    mutationFn: () =>
      api.banks.reorder({
        items: draftTopOrder,
        course_chapters: draftChapterOrder,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-course"] });
      setReordering(false);
      showToast("✅ 顺序已保存");
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const displayItems = useMemo(() => {
    if (!reordering) return unifiedItems;
    const courseById = new Map(courses.map((c) => [c.id, c]));
    const bankById = new Map(standaloneBanks.map((b) => [b.id, b]));
    const seen = new Set<string>();
    const out: typeof unifiedItems = [];

    const mapCourseWithDraft = (c: BankCourse): BankCourse => {
      const draftIds = draftChapterOrder[c.id];
      if (!draftIds) return c;
      const chById = new Map(c.chapters.map((ch) => [ch.id, ch]));
      const orderedCh: Bank[] = [];
      const seenCh = new Set<string>();
      for (const id of draftIds) {
        const ch = chById.get(id);
        if (ch && !seenCh.has(id)) {
          seenCh.add(id);
          orderedCh.push(ch);
        }
      }
      for (const ch of c.chapters) {
        if (!seenCh.has(ch.id)) orderedCh.push(ch);
      }
      return { ...c, chapters: orderedCh };
    };

    for (const ref of draftTopOrder) {
      const key = `${ref.kind}:${ref.id}`;
      if (seen.has(key)) continue;
      if (ref.kind === "course") {
        const c = courseById.get(ref.id);
        if (c) {
          seen.add(key);
          out.push({
            kind: "course",
            sortOrder: c.sort_order ?? 0,
            createdAt: c.created_at || "",
            course: mapCourseWithDraft(c),
          });
        }
      } else {
        const b = bankById.get(ref.id);
        if (b) {
          seen.add(key);
          out.push({
            kind: "bank",
            sortOrder: b.sort_order ?? 0,
            createdAt: b.created_at || "",
            bank: b,
          });
        }
      }
    }
    for (const it of unifiedItems) {
      const key = it.kind === "course" ? `course:${it.course.id}` : `bank:${it.bank.id}`;
      if (!seen.has(key)) {
        out.push(
          it.kind === "course"
            ? { ...it, course: mapCourseWithDraft(it.course) }
            : it,
        );
      }
    }
    return out;
  }, [reordering, unifiedItems, courses, standaloneBanks, draftTopOrder, draftChapterOrder]);

  const isLoading = (!documentIdFilter && loadingCourses) || loadingBanks;
  const error = (!documentIdFilter && coursesError) || banksError;
  const matchedChapterLabel = documentIdFilter
    ? (banksData ?? []).find((b) => b.chapter_label || b.document_title)?.chapter_label ||
      (banksData ?? []).find((b) => b.document_title)?.document_title ||
      documentIdFilter
    : "";

  return (
    <div className="mx-auto max-w-5xl p-8">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">🎯 题库刷题</h1>
        <div className="flex flex-wrap items-center gap-2">
          {reordering ? (
            <>
              <Button
                variant="secondary"
                disabled={saveOrder.isPending}
                onClick={() => setReordering(false)}
                className="text-xs"
              >
                取消
              </Button>
              <Button
                disabled={saveOrder.isPending}
                onClick={() => saveOrder.mutate()}
                className="text-xs"
              >
                {saveOrder.isPending ? <Spinner className="h-3.5 w-3.5" /> : "✓ 完成"}
              </Button>
            </>
          ) : (
            <>
              {canReorder && (
                <Button variant="secondary" onClick={enterReorderMode} className="text-xs">
                  ↕ 调整顺序
                </Button>
              )}
              <Button
                variant="secondary"
                onClick={() => {
                  setEditCourseTarget(null);
                  setCourseFormOpen(true);
                }}
                className="text-xs"
              >
                + 新建题库课程
              </Button>
              <Button variant="secondary" onClick={() => setPasteImportOpen(true)} className="text-xs">
                📋 粘贴切题
              </Button>
              <Button
                onClick={() => {
                  setImportDefaultCourseId("");
                  setImportOpen(true);
                }}
                className="text-xs"
              >
                📥 导入题库
              </Button>
            </>
          )}
        </div>
      </div>

      {documentIdFilter && (
        <div className="mt-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-brand-200 bg-brand-50/60 px-3.5 py-2.5 text-xs text-brand-800 dark:border-brand-800 dark:bg-brand-950/30 dark:text-brand-200">
          <span>
            🔎 当前按课程章节筛选：<span className="font-semibold">{matchedChapterLabel}</span>
            （共 {banksData?.length ?? 0} 个关联题库）
          </span>
          <button
            type="button"
            onClick={() => {
              const next = new URLSearchParams(searchParams.toString());
              next.delete("document_id");
              setSearchParams(next, { replace: true });
            }}
            className="font-medium underline hover:text-brand-600 dark:hover:text-brand-100"
          >
            清除筛选
          </button>
        </div>
      )}

      {isLoading ? (
        <div className="mt-6 space-y-3" aria-label="正在加载题库列表">
          {[0, 1, 2].map((i) => (
            <div
              key={i}
              className="animate-pulse rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-900"
            >
              <div className="h-4 w-48 rounded bg-gray-200 dark:bg-gray-700" />
              <div className="mt-2.5 h-3 w-64 rounded bg-gray-100 dark:bg-gray-800" />
            </div>
          ))}
        </div>
      ) : error ? (
        <ErrorText>{(error as Error).message}</ErrorText>
      ) : unifiedItems.length === 0 ? (
        <EmptyState
          icon="🗂️"
          title={documentIdFilter ? "该章节暂无关联题库" : "还没有题库"}
          hint={
            documentIdFilter
              ? "可清除筛选查看全部题库，或新建/导入题库。"
              : `支持导入 ${BANK_FILE_SUPPORT_TEXT}，或直接粘贴文本自动切题。`
          }
          action={
            <div className="mt-3 flex flex-wrap justify-center gap-2">
              {documentIdFilter && (
                <Button
                  variant="secondary"
                  onClick={() => {
                    const next = new URLSearchParams(searchParams.toString());
                    next.delete("document_id");
                    setSearchParams(next, { replace: true });
                  }}
                >
                  清除筛选
                </Button>
              )}
              <Button variant="secondary" onClick={() => setPasteImportOpen(true)}>
                📋 粘贴切题
              </Button>
              <Button
                onClick={() => {
                  setImportDefaultCourseId("");
                  setImportOpen(true);
                }}
              >
                📥 导入题库
              </Button>
            </div>
          }
        />
      ) : (
        <div className="mt-6 space-y-3">
          {displayItems.map((item, topIdx) => {
            if (item.kind === "course") {
              const c = item.course;
              const collapsed = !!collapsedCourses[c.id];
              return (
                <div
                  key={`course-${c.id}`}
                  className="rounded-xl border border-gray-200 bg-white dark:border-gray-700 dark:bg-gray-900"
                >
                  <div
                    onClick={(e) => {
                      if (reordering) return;
                      if (!isInteractiveTarget(e.target)) navigate(`/bank/course/${c.id}`);
                    }}
                    className={`flex items-center justify-between gap-3 bg-gray-50/80 px-4 py-3 transition dark:bg-gray-800/50 ${
                      reordering ? "" : "cursor-pointer hover:bg-gray-100/70 dark:hover:bg-gray-800/80"
                    } ${
                      collapsed
                        ? "rounded-xl"
                        : "rounded-t-xl border-b border-gray-100 dark:border-gray-800"
                    }`}
                  >
                    <div className="flex min-w-0 flex-1 items-center gap-2">
                      <button
                        type="button"
                        aria-label={collapsed ? "展开章节" : "收起章节"}
                        aria-expanded={!collapsed}
                        onClick={() => toggleCourse(c.id)}
                        className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-xs text-gray-500 transition hover:bg-gray-200/70 hover:text-gray-800 dark:text-gray-400 dark:hover:bg-gray-700 dark:hover:text-gray-200"
                      >
                        {collapsed ? "▸" : "▾"}
                      </button>
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                          {reordering ? (
                            <span className="truncate text-sm font-semibold text-gray-900 dark:text-gray-100">
                              📚 {c.name}
                            </span>
                          ) : (
                            <Link
                              to={`/bank/course/${c.id}`}
                              className="truncate text-sm font-semibold text-gray-900 hover:text-brand-600 dark:text-gray-100 dark:hover:text-brand-400"
                            >
                              📚 {c.name}
                            </Link>
                          )}
                          {!reordering && c.linked_course_id && c.linked_course_title && (
                            <Link
                              to={`/courses/${c.linked_course_id}`}
                              className="truncate text-[11px] text-brand-600 hover:underline dark:text-brand-400"
                            >
                              🎓 {c.linked_course_title}
                            </Link>
                          )}
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-xs text-gray-500 dark:text-gray-400">
                          <span>
                            {c.chapter_count} 章 · {c.stats.question_count} 题 · 已答 {c.stats.answered}
                            {c.stats.attempts > 0 ? ` · 正确率 ${c.stats.accuracy}%` : ""}
                          </span>
                          {c.description && (
                            <span className="truncate text-gray-400 dark:text-gray-500">
                              · {c.description}
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      {reordering ? (
                        <div className="flex items-center gap-1">
                          <button
                            type="button"
                            disabled={topIdx === 0 || saveOrder.isPending}
                            onClick={() => moveTopItem(topIdx, -1)}
                            title="上移"
                            aria-label="上移"
                            className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-200 bg-white text-xs text-gray-600 transition hover:border-brand-400 hover:text-brand-600 disabled:opacity-30 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                          >
                            ↑
                          </button>
                          <button
                            type="button"
                            disabled={topIdx === displayItems.length - 1 || saveOrder.isPending}
                            onClick={() => moveTopItem(topIdx, 1)}
                            title="下移"
                            aria-label="下移"
                            className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-200 bg-white text-xs text-gray-600 transition hover:border-brand-400 hover:text-brand-600 disabled:opacity-30 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                          >
                            ↓
                          </button>
                        </div>
                      ) : (
                        <>
                          {c.stats.wrong_count > 0 && (
                            <Badge color="red">错题 {c.stats.wrong_count}</Badge>
                          )}
                          <Link
                            to={`/bank/course/${c.id}`}
                            className="whitespace-nowrap text-xs font-medium text-brand-600 hover:underline dark:text-brand-400"
                          >
                            全课刷题 →
                          </Link>
                          <DropdownMenu
                            label="⋯"
                            title="课程操作"
                            triggerClassName="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-lg leading-none text-gray-500 hover:bg-gray-200/70 dark:text-gray-400 dark:hover:bg-gray-700 transition"
                            items={[
                              {
                                label: "进入课程管理",
                                icon: "📑",
                                onSelect: () => navigate(`/bank/course/${c.id}`),
                              },
                              {
                                label: "导入章节",
                                icon: "📥",
                                onSelect: () => {
                                  setImportDefaultCourseId(c.id);
                                  setImportOpen(true);
                                },
                              },
                              {
                                label: "编辑课程",
                                icon: "✏️",
                                onSelect: () => {
                                  setEditCourseTarget(c);
                                  setCourseFormOpen(true);
                                },
                              },
                              {
                                label: "删除课程",
                                icon: "🗑️",
                                danger: true,
                                onSelect: () => setDeleteCourseTarget(c),
                              },
                            ]}
                          />
                        </>
                      )}
                    </div>
                  </div>

                  {!collapsed &&
                    (c.chapters.length === 0 ? (
                      <div className="flex items-center justify-between gap-2 rounded-b-xl px-4 py-3 text-xs text-gray-400 dark:text-gray-500">
                        <span>暂无章节题库</span>
                        {!reordering && (
                          <button
                            type="button"
                            onClick={() => {
                              setImportDefaultCourseId(c.id);
                              setImportOpen(true);
                            }}
                            className="font-medium text-brand-600 hover:underline dark:text-brand-400"
                          >
                            + 导入章节
                          </button>
                        )}
                      </div>
                    ) : (
                      <div className="divide-y divide-gray-100 dark:divide-gray-800">
                        {c.chapters.map((ch, idx) => (
                          <div
                            key={ch.id}
                            onClick={(e) => {
                              if (reordering) return;
                              if (!isInteractiveTarget(e.target)) navigate(`/bank/${ch.id}`);
                            }}
                            className={`flex items-center justify-between gap-3 px-4 py-2.5 pl-6 transition last:rounded-b-xl sm:pl-10 ${
                              reordering ? "" : "cursor-pointer hover:bg-gray-50/80 dark:hover:bg-gray-800/40"
                            }`}
                          >
                            <div className="flex min-w-0 flex-1 items-center gap-2.5">
                              <span className="w-5 shrink-0 text-right text-xs tabular-nums text-gray-400 dark:text-gray-500">
                                {idx + 1}.
                              </span>
                              <div className="min-w-0 flex-1">
                                {reordering ? (
                                  <span className="block truncate text-sm font-medium text-gray-800 dark:text-gray-200">
                                    {ch.name}
                                  </span>
                                ) : (
                                  <Link
                                    to={`/bank/${ch.id}`}
                                    className="block truncate text-sm font-medium text-gray-800 hover:text-brand-600 dark:text-gray-200 dark:hover:text-brand-400"
                                  >
                                    {ch.name}
                                  </Link>
                                )}
                                <p className="mt-0.5 truncate text-xs text-gray-400 dark:text-gray-500">
                                  {ch.stats.question_count} 题 · 已答 {ch.stats.answered}
                                  {ch.stats.attempts > 0 ? ` · 正确率 ${ch.stats.accuracy}%` : ""}
                                </p>
                              </div>
                            </div>
                            <div className="flex shrink-0 items-center gap-2">
                              {reordering ? (
                                c.chapters.length >= 2 && (
                                  <div className="flex items-center gap-1">
                                    <button
                                      type="button"
                                      disabled={idx === 0 || saveOrder.isPending}
                                      onClick={() => moveChapterItem(c.id, idx, -1)}
                                      title="上移章节"
                                      aria-label="上移章节"
                                      className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-200 bg-white text-xs text-gray-600 transition hover:border-brand-400 hover:text-brand-600 disabled:opacity-30 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                                    >
                                      ↑
                                    </button>
                                    <button
                                      type="button"
                                      disabled={idx === c.chapters.length - 1 || saveOrder.isPending}
                                      onClick={() => moveChapterItem(c.id, idx, 1)}
                                      title="下移章节"
                                      aria-label="下移章节"
                                      className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-200 bg-white text-xs text-gray-600 transition hover:border-brand-400 hover:text-brand-600 disabled:opacity-30 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                                    >
                                      ↓
                                    </button>
                                  </div>
                                )
                              ) : (
                                <>
                                  {ch.stats.wrong_count > 0 && (
                                    <Badge color="red">错题 {ch.stats.wrong_count}</Badge>
                                  )}
                                  {ch.ai_prompt && (
                                    <Badge color="gray" title="已设置专属 AI 提示词">
                                      专属提示词
                                    </Badge>
                                  )}
                                  <DropdownMenu
                                    label="⋯"
                                    title="更多操作"
                                    triggerClassName="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-lg leading-none text-gray-500 hover:bg-gray-100 dark:text-gray-400 dark:hover:bg-gray-800 transition"
                                    items={[
                                      {
                                        label: "更换 / 移出课程",
                                        icon: "📚",
                                        onSelect: () => setMoveTarget(ch),
                                      },
                                      {
                                        label: "AI 提示词",
                                        icon: "⚙️",
                                        onSelect: () => setPromptTarget(ch),
                                      },
                                      {
                                        label: "重命名",
                                        icon: "✏️",
                                        onSelect: () => {
                                          setRenameTarget(ch);
                                          setRenameValue(ch.name);
                                        },
                                      },
                                      {
                                        label: "替换表格",
                                        icon: "🔄",
                                        onSelect: () => setReplaceTarget(ch),
                                      },
                                      {
                                        label: "删除题库",
                                        icon: "🗑️",
                                        danger: true,
                                        onSelect: () => setDeleteTarget(ch),
                                      },
                                    ]}
                                  />
                                </>
                              )}
                            </div>
                          </div>
                        ))}
                      </div>
                    ))}
                </div>
              );
            }

            const b = item.bank;
            return (
              <div
                key={`bank-${b.id}`}
                onClick={(e) => {
                  if (reordering) return;
                  if (!isInteractiveTarget(e.target)) navigate(`/bank/${b.id}`);
                }}
                className={`flex items-center justify-between gap-3 rounded-xl border border-gray-200 bg-white px-4 py-3.5 transition dark:border-gray-700 dark:bg-gray-900 ${
                  reordering ? "" : "cursor-pointer hover:border-brand-300 dark:hover:border-brand-700"
                }`}
              >
                <div className="min-w-0 flex-1">
                  {reordering ? (
                    <span className="block truncate text-sm font-semibold text-gray-900 dark:text-gray-100">
                      {b.name}
                    </span>
                  ) : (
                    <Link
                      to={`/bank/${b.id}`}
                      className="block truncate text-sm font-semibold text-gray-900 hover:text-brand-600 dark:text-gray-100 dark:hover:text-brand-400"
                    >
                      {b.name}
                    </Link>
                  )}
                  <p className="mt-0.5 truncate text-xs text-gray-400 dark:text-gray-500">
                    {b.stats.question_count} 题 · 已答 {b.stats.answered}
                    {b.stats.attempts > 0 ? ` · 正确率 ${b.stats.accuracy}%` : ""}
                    {b.source_file ? ` · ${b.source_file}` : ""}
                  </p>
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  {reordering ? (
                    <div className="flex items-center gap-1">
                      <button
                        type="button"
                        disabled={topIdx === 0 || saveOrder.isPending}
                        onClick={() => moveTopItem(topIdx, -1)}
                        title="上移"
                        aria-label="上移"
                        className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-200 bg-white text-xs text-gray-600 transition hover:border-brand-400 hover:text-brand-600 disabled:opacity-30 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                      >
                        ↑
                      </button>
                      <button
                        type="button"
                        disabled={topIdx === displayItems.length - 1 || saveOrder.isPending}
                        onClick={() => moveTopItem(topIdx, 1)}
                        title="下移"
                        aria-label="下移"
                        className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-200 bg-white text-xs text-gray-600 transition hover:border-brand-400 hover:text-brand-600 disabled:opacity-30 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                      >
                        ↓
                      </button>
                    </div>
                  ) : (
                    <>
                      {b.stats.wrong_count > 0 && (
                        <Badge color="red">错题 {b.stats.wrong_count}</Badge>
                      )}
                      {b.ai_prompt && (
                        <Badge color="gray" title="已设置专属 AI 提示词">
                          专属提示词
                        </Badge>
                      )}
                      <DropdownMenu
                        label="⋯"
                        title="更多操作"
                        triggerClassName="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-lg leading-none text-gray-500 hover:bg-gray-100 dark:text-gray-400 dark:hover:bg-gray-800 transition"
                        items={[
                          {
                            label: "归入课程",
                            icon: "📚",
                            onSelect: () => setMoveTarget(b),
                          },
                          {
                            label: "AI 提示词",
                            icon: "⚙️",
                            onSelect: () => setPromptTarget(b),
                          },
                          {
                            label: "重命名",
                            icon: "✏️",
                            onSelect: () => {
                              setRenameTarget(b);
                              setRenameValue(b.name);
                            },
                          },
                          {
                            label: "替换表格",
                            icon: "🔄",
                            onSelect: () => setReplaceTarget(b),
                          },
                          {
                            label: "删除题库",
                            icon: "🗑️",
                            danger: true,
                            onSelect: () => setDeleteTarget(b),
                          },
                        ]}
                      />
                    </>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      <BankCourseFormModal
        open={courseFormOpen}
        course={editCourseTarget}
        onClose={() => {
          setCourseFormOpen(false);
          setEditCourseTarget(null);
        }}
      />
      <DeleteBankCourseModal
        course={deleteCourseTarget}
        onClose={() => setDeleteCourseTarget(null)}
      />

      <BankPromptModal
        open={!!promptTarget}
        bank={promptTarget}
        onClose={() => setPromptTarget(null)}
      />
      <ImportBankModal
        open={importOpen}
        defaultBankCourseId={importDefaultCourseId}
        onClose={() => {
          setImportOpen(false);
          setImportDefaultCourseId("");
        }}
      />
      <ConfirmDialog
        open={!!deleteTarget}
        title="删除题库"
        message={`确定删除「${deleteTarget?.name}」？题目与全部作答记录将一并清除。`}
        onConfirm={() => deleteTarget && remove.mutate(deleteTarget.id)}
        onCancel={() => setDeleteTarget(null)}
      />
      <Modal
        open={!!moveTarget}
        onClose={() => setMoveTarget(null)}
        title={
          moveTarget?.bank_course_id
            ? `📚 更换 / 移出课程 · ${moveTarget.name}`
            : `📚 归入题库课程 · ${moveTarget?.name ?? ""}`
        }
        width="max-w-md"
      >
        {courses.length === 0 && !moveTarget?.bank_course_id ? (
          <div className="space-y-3">
            <p className="text-xs text-gray-500 dark:text-gray-400">
              还没有题库课程，请先新建一门题库课程后再归入。
            </p>
            <div className="flex justify-end gap-2">
              <Button variant="secondary" onClick={() => setMoveTarget(null)}>
                取消
              </Button>
              <Button
                onClick={() => {
                  setMoveTarget(null);
                  setEditCourseTarget(null);
                  setCourseFormOpen(true);
                }}
              >
                新建题库课程
              </Button>
            </div>
          </div>
        ) : (
          <>
            <p className="mb-3 text-xs text-gray-500 dark:text-gray-400">
              选择要归入的题库课程，或选「不归入课程」直接显示在题库列表中。
            </p>
            <BankCourseSelect
              courses={courses}
              value={moveTarget?.bank_course_id ?? ""}
              disabled={moveBank.isPending}
              onChange={(cid) => moveTarget && moveBank.mutate({ id: moveTarget.id, bankCourseId: cid })}
            />
            <div className="mt-4 flex justify-end gap-2">
              <Button variant="secondary" onClick={() => setMoveTarget(null)}>
                取消
              </Button>
            </div>
          </>
        )}
      </Modal>
      <Modal
        open={!!renameTarget}
        onClose={() => setRenameTarget(null)}
        title="✏️ 重命名题库"
        width="max-w-sm"
      >
        <Input
          value={renameValue}
          onChange={(e) => setRenameValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && renameValue.trim())
              rename.mutate({ id: renameTarget!.id, name: renameValue.trim() });
            if (e.key === "Escape" && !(e.nativeEvent.isComposing || e.keyCode === 229))
              setRenameTarget(null);
          }}
          autoFocus
          aria-label="题库名称"
        />
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="secondary" onClick={() => setRenameTarget(null)}>
            取消
          </Button>
          <Button
            disabled={!renameValue.trim() || rename.isPending}
            onClick={() => renameTarget && rename.mutate({ id: renameTarget.id, name: renameValue.trim() })}
          >
            {rename.isPending ? <Spinner className="h-3.5 w-3.5" /> : "保存"}
          </Button>
        </div>
      </Modal>

      <PasteImportModal
        open={pasteImportOpen}
        onClose={() => setPasteImportOpen(false)}
        onSuccess={() => {
          qc.invalidateQueries({ queryKey: ["banks"] });
          qc.invalidateQueries({ queryKey: ["bank-courses"] });
        }}
      />

      {replaceTarget && (
        <ReplaceBankModal
          open={!!replaceTarget}
          bankId={replaceTarget.id}
          bankName={replaceTarget.name}
          currentCount={replaceTarget.question_count}
          onClose={() => setReplaceTarget(null)}
          onSuccess={() => {
            qc.invalidateQueries({ queryKey: ["banks"] });
            qc.invalidateQueries({ queryKey: ["bank-courses"] });
            setReplaceTarget(null);
          }}
        />
      )}
    </div>
  );
}

/** 题库导入弹窗（供列表页与题库课程详情页复用） */
export function ImportBankModal({
  open,
  onClose,
  defaultBankCourseId = "",
}: {
  open: boolean;
  onClose: () => void;
  defaultBankCourseId?: string;
}) {
  const qc = useQueryClient();
  const fileRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [analysis, setAnalysis] = useState<BankAnalysis | null>(null);
  const [error, setError] = useState("");
  const [courseId, setCourseId] = useState(defaultBankCourseId);
  const [bundleMode, setBundleMode] = useState<"new" | "existing">(
    defaultBankCourseId ? "existing" : "new",
  );
  const [newCourseName, setNewCourseName] = useState("");

  const { data: coursesData } = useQuery({
    queryKey: ["bank-courses"],
    queryFn: () => api.banks.listCourses(),
    staleTime: 30_000,
    enabled: open,
  });
  const courses = coursesData ?? [];

  useEffect(() => {
    if (open) {
      setCourseId(defaultBankCourseId);
      setBundleMode(defaultBankCourseId ? "existing" : "new");
    }
  }, [open, defaultBankCourseId]);

  const reset = () => {
    setFile(null);
    setAnalysis(null);
    setError("");
    setNewCourseName("");
  };
  const close = () => {
    reset();
    onClose();
  };

  const analyze = useMutation({
    mutationFn: (f: File) => api.banks.analyze(f),
    onSuccess: (a, f) => {
      setAnalysis(a);
      setError("");
      if (a.bundles && a.bundles.length > 0) {
        const base = f.name.replace(/\.[^.]+$/, "").trim();
        setNewCourseName(base || "导入题库课程");
        setBundleMode(defaultBankCourseId ? "existing" : "new");
      }
    },
    onError: (e) => setError((e as Error).message),
  });
  const importBank = useMutation({
    mutationFn: (f: File) => api.banks.import(f, analysis?.name, undefined, courseId || undefined),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      if (courseId) qc.invalidateQueries({ queryKey: ["bank-course", courseId] });
      close();
    },
    onError: (e) => setError((e as Error).message),
  });
  const importBundles = useMutation({
    mutationFn: (f: File) =>
      bundleMode === "new"
        ? api.banks.importBundles(f, undefined, undefined, newCourseName.trim() || "导入题库课程")
        : api.banks.importBundles(f, undefined, courseId || undefined),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      const targetCid = res.bank_course_id || courseId;
      if (targetCid) qc.invalidateQueries({ queryKey: ["bank-course", targetCid] });
      showToast(
        `✅ 已导入 ${res.banks.length} 个章节题库（共 ${res.banks.reduce((n, b) => n + b.question_count, 0)} 题）`,
      );
      close();
    },
    onError: (e) => setError((e as Error).message),
  });

  function pick(f: File | undefined) {
    if (!f) return;
    reset();
    setFile(f);
    analyze.mutate(f);
  }

  const isBackupBundle = !!analysis?.bundles && analysis.bundles.length > 0;
  const totalQuestions = isBackupBundle
    ? (analysis?.bundles ?? []).reduce((n, b) => n + b.question_count, 0)
    : analysis?.question_count ?? 0;

  return (
    <Modal
      open={open}
      onClose={close}
      title="📥 导入题库"
      width={isBackupBundle ? "max-w-xl" : "max-w-lg"}
    >
      <input
        ref={fileRef}
        type="file"
        accept={BANK_FILE_ACCEPT}
        className="hidden"
        onChange={(e) => {
          pick(e.target.files?.[0]);
          e.target.value = "";
        }}
      />

      {!isBackupBundle && (
        <div className="mb-3">
          <label className="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">
            归属题库课程（可选）
          </label>
          <BankCourseSelect
            courses={courses}
            value={courseId}
            onChange={setCourseId}
            placeholder="不归入课程"
          />
        </div>
      )}

      {!file ? (
        <button
          onClick={() => fileRef.current?.click()}
          className="flex w-full flex-col items-center gap-2 rounded-xl border-2 border-dashed border-gray-300 py-10 text-gray-500 hover:border-brand-400 hover:text-brand-600 dark:border-gray-600 dark:text-gray-400 dark:hover:text-brand-400"
        >
          <span className="text-3xl">📄</span>
          <span className="text-sm">点击选择题库文件（{BANK_FILE_SUPPORT_TEXT}）</span>
          <span className="text-xs text-gray-400 dark:text-gray-500">
            表格列布局：题型 / 题干 / 选项A-H / 正确答案 / … / 解析 / 难度；也支持 CSV / JSON / 多题库备份 JSON / Markdown / 文本 / PDF（文字层）
          </span>
        </button>
      ) : analyze.isPending ? (
        <div className="flex items-center justify-center gap-2 py-10 text-sm text-gray-500 dark:text-gray-400">
          <Spinner /> 正在解析「{file.name}」…
        </div>
      ) : analysis ? (
        <div>
          {isBackupBundle ? (
            <div className="space-y-3">
              <div className="rounded-lg border border-gray-200 bg-gray-50/70 p-3 text-xs dark:border-gray-700 dark:bg-gray-800/50">
                <div className="mb-2 font-medium text-gray-700 dark:text-gray-300">
                  导入归属方式
                </div>
                <div className="space-y-2">
                  <label className="flex cursor-pointer items-center gap-2">
                    <input
                      type="radio"
                      name="bundleMode"
                      checked={bundleMode === "new"}
                      onChange={() => setBundleMode("new")}
                    />
                    <span>新建题库课程并导入全部 {analysis.bundles!.length} 个章节</span>
                  </label>
                  {bundleMode === "new" && (
                    <Input
                      value={newCourseName}
                      onChange={(e) => setNewCourseName(e.target.value)}
                      placeholder="输入新题库课程名称"
                      className="text-xs"
                    />
                  )}
                  <label className="flex cursor-pointer items-center gap-2">
                    <input
                      type="radio"
                      name="bundleMode"
                      checked={bundleMode === "existing"}
                      onChange={() => setBundleMode("existing")}
                    />
                    <span>导入到已有题库课程（或不归入课程）</span>
                  </label>
                  {bundleMode === "existing" && (
                    <BankCourseSelect
                      courses={courses}
                      value={courseId}
                      onChange={setCourseId}
                      placeholder="不归入课程（直接导入为单个题库）"
                    />
                  )}
                </div>
              </div>

              <div className="rounded-lg bg-gray-50 p-3 text-sm dark:bg-gray-800/60">
                <div className="font-medium text-gray-900 dark:text-gray-100">
                  📦 识别为多题库备份：共 {analysis.bundles!.length} 个章节、{totalQuestions} 道题
                </div>
                <div className="mt-2 max-h-52 space-y-1.5 overflow-y-auto border-t border-gray-200 pt-2 dark:border-gray-700">
                  {analysis.bundles!.map((b) => (
                    <div
                      key={b.key}
                      className="flex items-start justify-between gap-2 rounded-md bg-white px-2 py-1.5 text-xs dark:bg-gray-900/60"
                    >
                      <div className="min-w-0">
                        <div className="truncate font-medium text-gray-800 dark:text-gray-200">
                          {b.name}
                        </div>
                        <div className="mt-0.5 flex flex-wrap gap-1">
                          {Object.entries(b.by_type).map(([t, n]) => (
                            <Badge key={t}>
                              {TYPE_LABEL[t] ?? t} {n}
                            </Badge>
                          ))}
                          {b.skipped_total > 0 && (
                            <Badge color="amber">跳过 {b.skipped_total}</Badge>
                          )}
                        </div>
                      </div>
                      <span className="shrink-0 text-gray-500 dark:text-gray-400">
                        {b.question_count} 题
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            </div>
          ) : (
            <div className="rounded-lg bg-gray-50 p-3 text-sm dark:bg-gray-800/60">
              <div className="font-medium text-gray-900 dark:text-gray-100">{analysis.name}</div>
              <div className="mt-1 text-xs text-gray-500 dark:text-gray-400">
                共 <span className="font-bold">{analysis.question_count}</span> 道题
                {analysis.skipped_total > 0 && (
                  <>
                    ，跳过 {analysis.skipped_total} 行
                    {analysis.skipped && analysis.skipped.length > 0 && (
                      <ul className="mt-1 list-disc pl-4 space-y-0.5 text-[11px] text-amber-600 dark:text-amber-400">
                        {analysis.skipped.slice(0, 5).map((sk, idx) => (
                          <li key={`${sk.row}-${idx}`}>第 {sk.row} 行：{sk.reason}</li>
                        ))}
                        {analysis.skipped.length > 5 && (
                          <li>等共 {analysis.skipped.length} 条跳过记录</li>
                        )}
                      </ul>
                    )}
                  </>
                )}
              </div>
              <div className="mt-2 flex flex-wrap gap-1.5">
                {Object.entries(analysis.by_type).map(([t, n]) => (
                  <Badge key={t}>
                    {TYPE_LABEL[t] ?? t} {n}
                  </Badge>
                ))}
              </div>
              <div className="mt-3 space-y-1.5 border-t border-gray-200 pt-2 dark:border-gray-700">
                {analysis.samples.map((s) => (
                  <div key={s.seq} className="truncate text-xs text-gray-500 dark:text-gray-400">
                    <span className="text-gray-400 dark:text-gray-500">{s.seq}. </span>
                    {s.title}
                  </div>
                ))}
              </div>
            </div>
          )}
          <ErrorText>{error}</ErrorText>
          <div className="mt-4 flex justify-end gap-2">
            <Button variant="secondary" onClick={reset}>
              重选文件
            </Button>
            {isBackupBundle ? (
              <Button
                disabled={importBundles.isPending || (bundleMode === "new" && !newCourseName.trim())}
                onClick={() => file && importBundles.mutate(file)}
              >
                {importBundles.isPending ? (
                  <>
                    <Spinner className="h-3.5 w-3.5" /> 导入中…
                  </>
                ) : (
                  `导入全部 ${analysis.bundles!.length} 个章节（${totalQuestions} 题）`
                )}
              </Button>
            ) : (
              <Button disabled={importBank.isPending} onClick={() => file && importBank.mutate(file)}>
                {importBank.isPending ? (
                  <>
                    <Spinner className="h-3.5 w-3.5" /> 导入中…
                  </>
                ) : (
                  `导入 ${analysis.question_count} 题`
                )}
              </Button>
            )}
          </div>
        </div>
      ) : (
        <div>
          <p className="text-sm text-gray-600 dark:text-gray-400">「{file.name}」解析失败</p>
          <ErrorText>{error}</ErrorText>
          <div className="mt-4 flex justify-end">
            <Button variant="secondary" onClick={() => fileRef.current?.click()}>
              重选文件
            </Button>
          </div>
        </div>
      )}
    </Modal>
  );
}
