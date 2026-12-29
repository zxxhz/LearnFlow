// 题库列表页：第一区「题库课程 → 多章节题库」，第二区「独立题库」；支持新建/编辑/删除课程与两步导入
import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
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

/** 题库课程选择下拉（空串 = 独立题库） */
export function BankCourseSelect({
  courses,
  value,
  onChange,
  disabled,
  placeholder = "不归入课程（独立题库）",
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
            关联后，会在对应学习课程详情页显示本套题库入口；不会与讲义章节绑定。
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
      showToast(deleteBanks ? "✅ 已删除题库课程及下属章节" : "✅ 已删除题库课程（章节已转为独立题库）");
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
              不勾选时，这些章节题库会安全保留在「独立题库」列表中。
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
  const qc = useQueryClient();
  const { data: coursesData, isLoading: loadingCourses, error: coursesError } = useQuery({
    queryKey: ["bank-courses"],
    queryFn: () => api.banks.listCourses(),
  });
  const { data: banksData, isLoading: loadingBanks, error: banksError } = useQuery({
    queryKey: ["banks"],
    queryFn: () => api.banks.list(),
  });

  const [courseFormOpen, setCourseFormOpen] = useState(false);
  const [editCourseTarget, setEditCourseTarget] = useState<BankCourse | null>(null);
  const [deleteCourseTarget, setDeleteCourseTarget] = useState<BankCourse | null>(null);

  const [importOpen, setImportOpen] = useState(false);
  const [pasteImportOpen, setPasteImportOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<Bank | null>(null);
  const [renameTarget, setRenameTarget] = useState<Bank | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [promptTarget, setPromptTarget] = useState<Bank | null>(null);
  const [replaceTarget, setReplaceTarget] = useState<Bank | null>(null);
  const [moveTarget, setMoveTarget] = useState<Bank | null>(null);

  const rename = useMutation({
    mutationFn: ({ id, name }: { id: string; name: string }) => api.banks.rename(id, name),
    onSuccess: () => {
      setRenameTarget(null);
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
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
      showToast(updated.bank_course_id ? `✅ 已移入「${updated.bank_course_name || "题库课程"}」` : "✅ 已移出为独立题库");
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const remove = useMutation({
    mutationFn: (id: string) => api.banks.remove(id),
    onSuccess: () => {
      setDeleteTarget(null);
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
    },
    onError: (e) => {
      setDeleteTarget(null);
      showToast(`❌ ${(e as Error).message}`);
    },
  });

  const courses = coursesData ?? [];
  const standaloneBanks = useMemo(
    () => (banksData ?? []).filter((b) => !b.bank_course_id),
    [banksData],
  );
  const isLoading = loadingCourses || loadingBanks;
  const error = coursesError || banksError;

  return (
    <div className="mx-auto max-w-5xl p-8">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">🎯 题库刷题</h1>
        <div className="flex flex-wrap items-center gap-2">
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
            📋 粘贴文本切题
          </Button>
          <Button onClick={() => setImportOpen(true)} className="text-xs">
            📥 导入题库文件
          </Button>
        </div>
      </div>
      <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
        在刷题模块按「题库课程 → 多个章节题库」自由组织，不依赖学习课程的讲义章节；支持跨章节全课刷题、错题汇总与模考，也可导入 {BANK_FILE_SUPPORT_TEXT} 或多题库备份 JSON。
      </p>

      {isLoading ? (
        <div className="mt-10 flex justify-center">
          <Spinner />
        </div>
      ) : error ? (
        <ErrorText>{(error as Error).message}</ErrorText>
      ) : courses.length === 0 && standaloneBanks.length === 0 ? (
        <EmptyState
          icon="🗂️"
          title="还没有题库课程或题库"
          hint={`可以先建一门「题库课程」再分章导入，或直接导入 ${BANK_FILE_SUPPORT_TEXT} / 多题库备份 JSON。`}
          action={
            <div className="mt-3 flex flex-wrap justify-center gap-2">
              <Button
                variant="secondary"
                onClick={() => {
                  setEditCourseTarget(null);
                  setCourseFormOpen(true);
                }}
              >
                📚 新建题库课程
              </Button>
              <Button onClick={() => setImportOpen(true)}>📥 导入第一个题库</Button>
            </div>
          }
        />
      ) : (
        <div className="mt-6 space-y-8">
          {/* 第一区：题库课程 */}
          <section>
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-sm font-semibold text-gray-800 dark:text-gray-200">
                📚 题库课程
                <span className="ml-1.5 text-xs font-normal text-gray-400">
                  {courses.length} 门
                </span>
              </h2>
            </div>
            {courses.length === 0 ? (
              <div className="rounded-xl border border-dashed border-gray-200 px-4 py-6 text-center text-xs text-gray-400 dark:border-gray-700 dark:text-gray-500">
                暂无题库课程。点击右上角「+ 新建题库课程」，或导入多题库备份 JSON 自动创建多章节课程。
              </div>
            ) : (
              <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                {courses.map((c) => (
                  <div
                    key={c.id}
                    className="flex flex-col rounded-xl border border-gray-200 bg-white p-4 transition hover:border-brand-300 dark:border-gray-700 dark:bg-gray-900 dark:hover:border-brand-700"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <Link
                          to={`/bank/course/${c.id}`}
                          className="block truncate text-sm font-semibold text-gray-900 hover:text-brand-600 dark:text-gray-100 dark:hover:text-brand-400"
                        >
                          📚 {c.name}
                        </Link>
                        {c.description && (
                          <p className="mt-0.5 line-clamp-1 text-xs text-gray-500 dark:text-gray-400">
                            {c.description}
                          </p>
                        )}
                        {c.linked_course_id && c.linked_course_title && (
                          <Link
                            to={`/courses/${c.linked_course_id}`}
                            className="mt-1 inline-flex items-center gap-1 text-[11px] text-brand-600 hover:underline dark:text-brand-400"
                          >
                            🎓 关联学习课程：{c.linked_course_title}
                          </Link>
                        )}
                      </div>
                      <DropdownMenu
                        label="⋯"
                        title="课程操作"
                        triggerClassName="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-lg leading-none text-gray-500 hover:bg-gray-100 dark:text-gray-400 dark:hover:bg-gray-800 transition"
                        items={[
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
                    </div>

                    <div className="mt-3 flex flex-wrap items-center gap-1.5 text-xs">
                      <Badge>{c.chapter_count} 章</Badge>
                      <Badge>{c.stats.question_count} 题</Badge>
                      <Badge color={c.stats.answered > 0 ? "blue" : "gray"}>
                        已答 {c.stats.answered}
                      </Badge>
                      {c.stats.attempts > 0 && (
                        <Badge color="green">正确率 {c.stats.accuracy}%</Badge>
                      )}
                      {c.stats.wrong_count > 0 && (
                        <Badge color="red">错题 {c.stats.wrong_count}</Badge>
                      )}
                    </div>

                    {c.chapters.length > 0 && (
                      <div className="mt-3 flex flex-wrap gap-1.5">
                        {c.chapters.slice(0, 5).map((ch, idx) => (
                          <Link
                            key={ch.id}
                            to={`/bank/${ch.id}`}
                            className="max-w-[160px] truncate rounded-md border border-gray-200 bg-gray-50 px-2 py-0.5 text-[11px] text-gray-600 transition hover:border-brand-400 hover:text-brand-600 dark:border-gray-700 dark:bg-gray-800/70 dark:text-gray-300 dark:hover:text-brand-400"
                            title={`${ch.name}（${ch.stats.question_count} 题）`}
                          >
                            {idx + 1}. {ch.name}
                          </Link>
                        ))}
                        {c.chapters.length > 5 && (
                          <span className="px-1 py-0.5 text-[11px] text-gray-400">
                            +{c.chapters.length - 5} 章
                          </span>
                        )}
                      </div>
                    )}

                    <div className="mt-3 flex items-center justify-end border-t border-gray-100 pt-2.5 text-xs dark:border-gray-800">
                      <Link
                        to={`/bank/course/${c.id}`}
                        className="font-medium text-brand-600 hover:underline dark:text-brand-400"
                      >
                        进入课程 / 全课刷题 →
                      </Link>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>

          {/* 第二区：独立题库 */}
          {standaloneBanks.length > 0 && (
            <section>
              <div className="mb-3 flex items-center justify-between">
                <h2 className="text-sm font-semibold text-gray-800 dark:text-gray-200">
                  🗂️ 独立题库
                  <span className="ml-1.5 text-xs font-normal text-gray-400">
                    {standaloneBanks.length} 个（未归入题库课程）
                  </span>
                </h2>
              </div>
              <div className="space-y-3">
                {standaloneBanks.map((b) => (
                  <div
                    key={b.id}
                    className="rounded-xl border border-gray-200 bg-white p-4 transition hover:border-brand-300 dark:border-gray-700 dark:bg-gray-900 dark:hover:border-brand-700"
                  >
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <Link
                          to={`/bank/${b.id}`}
                          className="truncate text-sm font-semibold text-gray-900 hover:text-brand-600 dark:text-gray-100 dark:hover:text-brand-400"
                        >
                          {b.name}
                        </Link>
                        <p className="mt-0.5 truncate text-xs text-gray-400 dark:text-gray-500">
                          {b.source_file} · 导入于 {b.created_at.slice(0, 10)}
                        </p>
                      </div>
                      <DropdownMenu
                        label="⋯"
                        title="更多操作"
                        triggerClassName="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-lg leading-none text-gray-500 hover:bg-gray-100 dark:text-gray-400 dark:hover:bg-gray-800 transition"
                        items={[
                          {
                            label: "移入题库课程",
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
                    </div>
                    <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                      <Badge>{b.stats.question_count} 题</Badge>
                      <Badge color={b.stats.answered > 0 ? "blue" : "gray"}>
                        已答 {b.stats.answered}
                      </Badge>
                      {b.stats.attempts > 0 && (
                        <Badge color="green">正确率 {b.stats.accuracy}%</Badge>
                      )}
                      {b.stats.wrong_count > 0 && (
                        <Badge color="red">错题 {b.stats.wrong_count}</Badge>
                      )}
                      {b.ai_prompt && (
                        <Badge color="purple" title="已设置专属 AI 提示词">
                          ✨ 专属提示词
                        </Badge>
                      )}
                      <Link
                        to={`/bank/${b.id}`}
                        className="ml-auto text-brand-600 hover:underline dark:text-brand-400"
                      >
                        开始刷题 →
                      </Link>
                    </div>
                  </div>
                ))}
              </div>
            </section>
          )}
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
        onClose={() => setImportOpen(false)}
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
        title={`📚 移入题库课程 · ${moveTarget?.name ?? ""}`}
        width="max-w-md"
      >
        <p className="mb-3 text-xs text-gray-500 dark:text-gray-400">
          移入课程后，该题库会作为课程的一个章节出现，并参与全课汇总统计与跨章节刷题/模考。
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
            placeholder="不归入课程（导入为独立题库）"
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
                    <span>导入到已有题库课程（或独立题库）</span>
                  </label>
                  {bundleMode === "existing" && (
                    <BankCourseSelect
                      courses={courses}
                      value={courseId}
                      onChange={setCourseId}
                      placeholder="不归入课程（全部导入为独立题库）"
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
