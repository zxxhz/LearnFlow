// 题库列表：题库卡片 / 章节挂靠与筛选 / 两步导入（预览→确认，支持多题库备份 JSON）/ 删除
import { useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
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
} from "../../components/ui";
import type { Bank, BankAnalysis, BankChapterOption } from "../../lib/types";
import BankPromptModal from "./BankPromptModal";
import PasteImportModal from "./PasteImportModal";
import ReplaceBankModal from "./ReplaceBankModal";
import { BANK_FILE_ACCEPT, BANK_FILE_SUPPORT_TEXT, TYPE_LABEL } from "./bankUtils";
import { showToast } from "../../lib/toast";

/** 章节挂靠下拉：选项按课程分组（课程 → 章节） */
export function ChapterSelect({
  options,
  value,
  onChange,
  disabled,
  placeholder = "不挂靠（独立题库）",
}: {
  options: BankChapterOption[];
  value: string;
  onChange: (documentId: string) => void;
  disabled?: boolean;
  placeholder?: string;
}) {
  const groups = useMemo(() => {
    const m = new Map<string, { title: string; items: BankChapterOption[] }>();
    for (const opt of options) {
      const g = m.get(opt.course_id) ?? { title: opt.course_title, items: [] };
      g.items.push(opt);
      m.set(opt.course_id, g);
    }
    return Array.from(m.entries());
  }, [options]);
  return (
    <Select
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
      className="text-xs"
      aria-label="挂靠章节"
    >
      <option value="">{placeholder}</option>
      {groups.map(([cid, g]) => (
        <optgroup key={cid} label={g.title}>
          {g.items.map((opt) => (
            <option key={opt.document_id} value={opt.document_id}>
              第 {opt.chapter_index} 章 · {opt.document_title}
            </option>
          ))}
        </optgroup>
      ))}
    </Select>
  );
}

export default function BankListPage() {
  const qc = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const documentFilter = searchParams.get("document_id") || "";
  const { data: data, isLoading, error } = useQuery({ queryKey: ["banks"], queryFn: () => api.banks.list() });
  const { data: chapterOptions } = useQuery({
    queryKey: ["bank-chapter-options"],
    queryFn: api.banks.chapterOptions,
    staleTime: 30_000,
  });
  const [importOpen, setImportOpen] = useState(false);
  const [pasteImportOpen, setPasteImportOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<Bank | null>(null);
  const [renameTarget, setRenameTarget] = useState<Bank | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [promptTarget, setPromptTarget] = useState<Bank | null>(null);
  const [replaceTarget, setReplaceTarget] = useState<Bank | null>(null);
  const [bindTarget, setBindTarget] = useState<Bank | null>(null);

  const rename = useMutation({
    mutationFn: ({ id, name }: { id: string; name: string }) => api.banks.rename(id, name),
    onSuccess: () => {
      setRenameTarget(null);
      qc.invalidateQueries({ queryKey: ["banks"] });
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const bindChapter = useMutation({
    mutationFn: ({ id, documentId }: { id: string; documentId: string }) =>
      api.banks.update(id, { document_id: documentId }),
    onSuccess: (updated) => {
      setBindTarget(null);
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["banks", "chapter"] });
      showToast(updated.document_id ? "✅ 已挂靠到章节" : "✅ 已解除章节挂靠");
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const remove = useMutation({
    mutationFn: (id: string) => api.banks.remove(id),
    onSuccess: () => {
      setDeleteTarget(null);
      qc.invalidateQueries({ queryKey: ["banks"] });
    },
    onError: (e) => {
      setDeleteTarget(null);
      showToast(`❌ ${(e as Error).message}`);
    },
  });

  const options = chapterOptions ?? [];
  const filtered = useMemo(() => {
    const list = data ?? [];
    if (!documentFilter) return list;
    return list.filter((b) => (b.document_id || "") === documentFilter);
  }, [data, documentFilter]);
  const activeChapter = options.find((o) => o.document_id === documentFilter);

  return (
    <div className="mx-auto max-w-5xl p-8">
      <div className="flex items-center justify-between">
        <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">🎯 题库刷题</h1>
        <div className="flex items-center gap-2">
          <Button variant="secondary" onClick={() => setPasteImportOpen(true)} className="text-xs">
            📋 粘贴文本切题
          </Button>
          <Button onClick={() => setImportOpen(true)} className="text-xs">
            📥 导入题库文件
          </Button>
        </div>
      </div>
      <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
        支持粘贴任意杂乱试题文本一键智能切题，或导入 {BANK_FILE_SUPPORT_TEXT} 题库文件（表格 / JSON / 多题库备份 JSON / Markdown / 文本 / PDF 文字层），随机组轮作答，错题自动入池。可把题库挂靠到课程章节，在课程详情/阅读页直达「章节刷题」。
      </p>

      {activeChapter && (
        <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-brand-200 dark:border-brand-800 bg-brand-50/60 dark:bg-brand-950/30 px-3 py-2 text-xs text-brand-800 dark:text-brand-300">
          <span>
            📖 当前筛选：{activeChapter.course_title} / 第 {activeChapter.chapter_index} 章 · {activeChapter.document_title}
          </span>
          <button
            type="button"
            onClick={() => {
              const next = new URLSearchParams(searchParams.toString());
              next.delete("document_id");
              setSearchParams(next, { replace: true });
            }}
            className="ml-auto rounded border border-brand-300 bg-white px-2 py-0.5 text-brand-700 hover:bg-brand-100 dark:border-brand-700 dark:bg-gray-900 dark:text-brand-300"
          >
            显示全部题库
          </button>
        </div>
      )}

      {isLoading ? (
        <div className="mt-10 flex justify-center">
          <Spinner />
        </div>
      ) : error ? (
        <ErrorText>{(error as Error).message}</ErrorText>
      ) : !data || data.length === 0 ? (
        <EmptyState
          icon="🗂️"
          title="还没有题库"
          hint={`把题库文件拖进来或点击导入即可开刷：支持 ${BANK_FILE_SUPPORT_TEXT}（表格第一行为表头；PDF 仅支持文字层）。`}
          action={
            <Button className="mt-3" onClick={() => setImportOpen(true)}>
              📥 导入第一个题库
            </Button>
          }
        />
      ) : filtered.length === 0 ? (
        <EmptyState
          icon="📖"
          title="本章节还没有挂靠题库"
          hint="把已有题库的 ⋯ 菜单里选「挂靠到章节」，或点击导入题库（可统一挂靠到本章）。"
          action={
            <Button className="mt-3" onClick={() => setImportOpen(true)}>
              📥 导入并挂靠到本章
            </Button>
          }
        />
      ) : (
        <div className="mt-4 space-y-3">
          {filtered.map((b) => (
            <div
              key={b.id}
              className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4 transition hover:border-brand-300 dark:hover:border-brand-700"
            >
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <Link
                    to={`/bank/${b.id}`}
                    className="truncate text-sm font-semibold text-gray-900 dark:text-gray-100 hover:text-brand-600 dark:hover:text-brand-400"
                  >
                    {b.name}
                  </Link>
                  <p className="mt-0.5 truncate text-xs text-gray-400 dark:text-gray-500">
                    {b.source_file} · 导入于 {b.created_at.slice(0, 10)}
                    {b.document_id && (
                      <>
                        {" "}·{" "}
                        <span className="text-brand-600 dark:text-brand-400">
                          📖 {b.course_title} / {b.chapter_label || b.document_title}
                        </span>
                      </>
                    )}
                  </p>
                </div>
                <DropdownMenu
                  label="⋯"
                  title="更多操作"
                  triggerClassName="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-lg leading-none text-gray-500 dark:text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-800 transition"
                  items={[
                    {
                      label: b.document_id ? "更换挂靠章节" : "挂靠到章节",
                      icon: "📖",
                      onSelect: () => setBindTarget(b),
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
                    { label: "删除题库", icon: "🗑️", danger: true, onSelect: () => setDeleteTarget(b) },
                  ]}
                />
              </div>
              <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                <Badge>{b.stats.question_count} 题</Badge>
                <Badge color={b.stats.answered > 0 ? "blue" : "gray"}>已答 {b.stats.answered}</Badge>
                {b.stats.attempts > 0 && <Badge color="green">正确率 {b.stats.accuracy}%</Badge>}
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
                  className="ml-auto text-brand-600 dark:text-brand-400 hover:underline"
                >
                  开始刷题 →
                </Link>
              </div>
            </div>
          ))}
        </div>
      )}

      <BankPromptModal
        open={!!promptTarget}
        bank={promptTarget}
        onClose={() => setPromptTarget(null)}
      />
      <ImportModal open={importOpen} onClose={() => setImportOpen(false)} defaultDocumentId={documentFilter} />
      <ConfirmDialog
        open={!!deleteTarget}
        title="删除题库"
        message={`确定删除「${deleteTarget?.name}」？题目与全部作答记录将一并清除。`}
        onConfirm={() => deleteTarget && remove.mutate(deleteTarget.id)}
        onCancel={() => setDeleteTarget(null)}
      />
      <Modal
        open={!!bindTarget}
        onClose={() => setBindTarget(null)}
        title={`📖 挂靠章节 · ${bindTarget?.name ?? ""}`}
        width="max-w-md"
      >
        <p className="mb-3 text-xs text-gray-500 dark:text-gray-400">
          挂靠后，该题库会在对应课程的章节详情与阅读页出现「章节刷题」入口；选择「不挂靠」则恢复为独立题库。
        </p>
        <ChapterSelect
          options={options}
          value={bindTarget?.document_id ?? ""}
          disabled={bindChapter.isPending}
          onChange={(docId) => bindTarget && bindChapter.mutate({ id: bindTarget.id, documentId: docId })}
        />
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="secondary" onClick={() => setBindTarget(null)}>
            取消
          </Button>
        </div>
      </Modal>
      <Modal open={!!renameTarget} onClose={() => setRenameTarget(null)} title="✏️ 重命名题库" width="max-w-sm">
        <Input
          value={renameValue}
          onChange={(e) => setRenameValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && renameValue.trim()) rename.mutate({ id: renameTarget!.id, name: renameValue.trim() });
            // 输入法合成态的 Esc 是取消候选词，不退出重命名（体检 P2；React 18 合成事件
            // 类型未暴露 isComposing，从原生事件取）
            if (e.key === "Escape" && !(e.nativeEvent.isComposing || e.keyCode === 229)) setRenameTarget(null);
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
            setReplaceTarget(null);
          }}
        />
      )}
    </div>
  );
}

function ImportModal({
  open,
  onClose,
  defaultDocumentId,
}: {
  open: boolean;
  onClose: () => void;
  defaultDocumentId?: string;
}) {
  const qc = useQueryClient();
  const fileRef = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [analysis, setAnalysis] = useState<BankAnalysis | null>(null);
  const [error, setError] = useState("");
  const [docId, setDocId] = useState(defaultDocumentId || "");
  const { data: chapterOptions } = useQuery({
    queryKey: ["bank-chapter-options"],
    queryFn: api.banks.chapterOptions,
    staleTime: 30_000,
    enabled: open,
  });

  const reset = () => {
    setFile(null);
    setAnalysis(null);
    setError("");
  };
  const close = () => {
    reset();
    onClose();
  };

  const analyze = useMutation({
    mutationFn: (f: File) => api.banks.analyze(f),
    onSuccess: (a) => {
      setAnalysis(a);
      setError("");
    },
    onError: (e) => setError((e as Error).message),
  });
  const importBank = useMutation({
    mutationFn: (f: File) => api.banks.import(f, analysis?.name, docId || undefined),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["banks"] });
      close();
    },
    onError: (e) => setError((e as Error).message),
  });
  const importBundles = useMutation({
    mutationFn: (f: File) => api.banks.importBundles(f, docId || undefined),
    onSuccess: (res) => {
      qc.invalidateQueries({ queryKey: ["banks"] });
      showToast(`✅ 已导入 ${res.banks.length} 个题库（共 ${res.banks.reduce((n, b) => n + b.question_count, 0)} 题）`);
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
    <Modal open={open} onClose={close} title="📥 导入题库" width={isBackupBundle ? "max-w-xl" : "max-w-lg"}>
      <input
        ref={fileRef}
        type="file"
        accept={BANK_FILE_ACCEPT}
        className="hidden"
        onChange={(e) => {
          pick(e.target.files?.[0]);
          // 清空 value：否则"重选同一个文件"不触发 change 事件，静默无反应
          e.target.value = "";
        }}
      />

      <div className="mb-3">
        <label className="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">
          挂靠到章节（可选）
        </label>
        <ChapterSelect
          options={chapterOptions ?? []}
          value={docId}
          onChange={setDocId}
          placeholder="不挂靠（导入为独立题库）"
        />
      </div>

      {!file ? (
        <button
          onClick={() => fileRef.current?.click()}
          className="flex w-full flex-col items-center gap-2 rounded-xl border-2 border-dashed border-gray-300 dark:border-gray-600 py-10 text-gray-500 dark:text-gray-400 hover:border-brand-400 hover:text-brand-600 dark:hover:text-brand-400"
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
            <div className="rounded-lg bg-gray-50 dark:bg-gray-800/60 p-3 text-sm">
              <div className="font-medium text-gray-900 dark:text-gray-100">
                📦 识别为多题库备份：共 {analysis.bundles!.length} 个题库、{totalQuestions} 道题
              </div>
              <div className="mt-2 max-h-56 space-y-1.5 overflow-y-auto border-t border-gray-200 dark:border-gray-700 pt-2">
                {analysis.bundles!.map((b) => (
                  <div
                    key={b.key}
                    className="flex items-start justify-between gap-2 rounded-md bg-white dark:bg-gray-900/60 px-2 py-1.5 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="truncate font-medium text-gray-800 dark:text-gray-200">{b.name}</div>
                      <div className="mt-0.5 flex flex-wrap gap-1">
                        {Object.entries(b.by_type).map(([t, n]) => (
                          <Badge key={t}>
                            {TYPE_LABEL[t] ?? t} {n}
                          </Badge>
                        ))}
                        {b.skipped_total > 0 && <Badge color="amber">跳过 {b.skipped_total}</Badge>}
                      </div>
                    </div>
                    <span className="shrink-0 text-gray-500 dark:text-gray-400">{b.question_count} 题</span>
                  </div>
                ))}
              </div>
              <p className="mt-2 text-[11px] text-gray-500 dark:text-gray-400">
                确认后每个题库分别创建，可统一挂靠到上方选择的章节（不选则为独立题库）。
              </p>
            </div>
          ) : (
            <div className="rounded-lg bg-gray-50 dark:bg-gray-800/60 p-3 text-sm">
              <div className="font-medium text-gray-900 dark:text-gray-100">{analysis.name}</div>
              <div className="mt-1 text-xs text-gray-500 dark:text-gray-400">
                共 <span className="font-bold">{analysis.question_count}</span> 道题
                {analysis.skipped_total > 0 && (
                  <>，跳过 {analysis.skipped_total} 行（空行/格式不符）</>
                )}
              </div>
              <div className="mt-2 flex flex-wrap gap-1.5">
                {Object.entries(analysis.by_type).map(([t, n]) => (
                  <Badge key={t}>
                    {TYPE_LABEL[t] ?? t} {n}
                  </Badge>
                ))}
              </div>
              <div className="mt-3 space-y-1.5 border-t border-gray-200 dark:border-gray-700 pt-2">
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
            <Button variant="secondary" onClick={() => { reset(); }}>
              重选文件
            </Button>
            {isBackupBundle ? (
              <Button disabled={importBundles.isPending} onClick={() => file && importBundles.mutate(file)}>
                {importBundles.isPending ? (
                  <>
                    <Spinner className="h-3.5 w-3.5" /> 导入中…
                  </>
                ) : (
                  `导入全部 ${analysis.bundles!.length} 个题库（${totalQuestions} 题）`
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
