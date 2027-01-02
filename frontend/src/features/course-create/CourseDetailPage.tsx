// 课程详情：草稿态=大纲编辑器；生成态=章节进度（SSE 实时刷新）（PRD FR-1.3）
import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api } from "../../lib/api";
import { subscribeSSE } from "../../lib/sse";
import type { ChapterProgress, ProgressSSEEvent } from "../../lib/types";
import { Badge, Button, ConfirmDialog, DropdownMenu, EmptyState, ErrorText, Input, Modal, Spinner, Textarea } from "../../components/ui";
import LlmSetupBanner from "../../components/LlmSetupBanner";
import OutlineEditor from "./OutlineEditor";
import CourseAskPanel from "./CourseAskPanel";
import { showToast } from "../../lib/toast";
import { useIsCloud } from "../../platform/CapabilitiesContext";
import { RequestKeyKeeper } from "../../lib/requestKey";

const DOC_STATUS: Record<string, { label: string; color: "gray" | "green" | "blue" | "red" | "amber" }> = {
  pending: { label: "待生成", color: "gray" },
  generating: { label: "生成中", color: "blue" },
  done: { label: "完成", color: "green" },
  failed: { label: "失败", color: "red" },
};

/** 生成思维导图弹窗：深度选择 + 是否包含章节摘要与知识点 */
function MindMapGenModal({
  open,
  courseId,
  courseTitle,
  doneCount,
  onClose,
}: {
  open: boolean;
  courseId: string;
  courseTitle: string;
  doneCount: number;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [depth, setDepth] = useState(3);
  const [includeDetails, setIncludeDetails] = useState(true);
  const [error, setError] = useState("");

  const gen = useMutation({
    mutationFn: () =>
      api.mindmaps.generate({ course_id: courseId, depth, prompt: "", include_details: includeDetails }),
    onSuccess: (res) => {
      queryClient.invalidateQueries({ queryKey: ["mindmaps"] });
      onClose();
      navigate(`/mindmap/${res.id}`);
    },
    onError: (e) => setError((e as Error).message),
  });

  // 生成中禁止关闭 Modal（取消按钮不显示、Esc/遮罩无效）：
  // 请求无 AbortSignal，关闭后成功仍会强制跳转、错误无人可见
  const handleClose = () => {
    if (!gen.isPending) onClose();
  };

  return (
    <Modal open={open} onClose={handleClose} title={`🧠 为「${courseTitle}」生成思维导图`}>
      <div className="space-y-4 text-xs">
        <LlmSetupBanner featureName="AI 生成思维导图" className="!py-2 !text-xs" />
        <div className="rounded-lg bg-brand-50/60 dark:bg-brand-950/30 p-3 border border-brand-200/80 dark:border-brand-900/60 text-brand-800 dark:text-brand-300 leading-relaxed">
          基于课程大纲{includeDetails && doneCount > 0 ? "、各章内容摘要与核心知识点" : ""}自动构建知识导图：
          一级分支对应章节，逐层展开要点与概念，生成后可继续用导图 Agent 对话式增删改。
        </div>

        <div>
          <div className="mb-1.5 font-medium text-gray-700 dark:text-gray-300">导图层级深度</div>
          <div className="flex items-center gap-2">
            {[2, 3, 4].map((d) => (
              <button
                key={d}
                type="button"
                onClick={() => setDepth(d)}
                className={`px-3 py-1.5 rounded-lg text-xs font-medium transition ${
                  depth === d
                    ? "bg-brand-600 text-white shadow-sm"
                    : "bg-white dark:bg-gray-800 text-gray-600 dark:text-gray-300 border border-gray-200 dark:border-gray-700 hover:border-brand-500"
                }`}
              >
                {d} 层{d === 2 ? "（章节→要点）" : d === 3 ? "（推荐）" : "（更细）"}
              </button>
            ))}
          </div>
        </div>

        <label className="flex items-start gap-2 cursor-pointer select-none">
          <input
            type="checkbox"
            checked={includeDetails}
            onChange={(e) => setIncludeDetails(e.target.checked)}
            disabled={doneCount === 0}
            className="mt-0.5 rounded text-brand-600 focus:ring-brand-500"
          />
          <span className="text-gray-600 dark:text-gray-300">
            包含各章内容摘要与核心知识点
            {doneCount === 0 ? (
              <span className="ml-1 text-gray-400">（暂无已生成章节，仅按大纲生成）</span>
            ) : (
              <span className="ml-1 text-gray-400">（{doneCount} 个已生成章节）</span>
            )}
          </span>
        </label>

        {error && <ErrorText>{error}</ErrorText>}

        <div className="flex items-center justify-end gap-2 pt-2 border-t border-gray-100 dark:border-gray-800">
          {!gen.isPending && (
            <Button variant="ghost" onClick={handleClose} className="text-xs">
              取消
            </Button>
          )}
          <Button
            variant="primary"
            disabled={gen.isPending}
            onClick={() => {
              setError("");
              gen.mutate();
            }}
            className="text-xs font-medium"
          >
            {gen.isPending ? (
              <>
                <Spinner className="h-3 w-3 inline mr-1.5" />
                AI 正在构建导图（约 10~40 秒）…
              </>
            ) : (
              "开始生成"
            )}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

export default function CourseDetailPage() {
  const { courseId } = useParams<{ courseId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const isCloud = useIsCloud();
  const { data: course, isLoading, error } = useQuery({
    queryKey: ["course", courseId],
    queryFn: () => api.courses.get(courseId!),
    enabled: !!courseId,
    // 生成中轮询兜底：SSE 断流后进度不再永久冻结（5s 一次，生成结束自动停止）
    refetchInterval: (query) => (query.state.data?.status === "generating" ? 5000 : false),
  });

  const [liveDocs, setLiveDocs] = useState<ChapterProgress[] | null>(null);
  const [doneBanner, setDoneBanner] = useState(false);
  const [confirmDel, setConfirmDel] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [titleDraft, setTitleDraft] = useState("");
  const [mindmapOpen, setMindmapOpen] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [addTitle, setAddTitle] = useState("");
  const [addMarkdown, setAddMarkdown] = useState("");
  const [addErr, setAddErr] = useState("");
  const addKeyKeeper = useRef(new RequestKeyKeeper());
  const retryKeyKeeper = useRef(new RequestKeyKeeper());
  const taskRetryKeyKeeper = useRef(new RequestKeyKeeper());
  const [confirmRetryOpen, setConfirmRetryOpen] = useState(false);
  const [retryDocId, setRetryDocId] = useState<string | null>(null);
  const [confirmTaskRetryOpen, setConfirmTaskRetryOpen] = useState(false);
  const [retryingTask, setRetryingTask] = useState(false);
  const { data: taskInfo } = useQuery({
    queryKey: ["course-task", courseId],
    queryFn: () => api.courses.task(courseId!),
    enabled: !!courseId && isCloud,
    refetchInterval: (query) => {
      const st = query.state.data?.task?.status;
      return course?.status === "generating" || st === "pending" || st === "running"
        ? 3000
        : false;
    },
  });
  const { data: linkedBankCourses } = useQuery({
    queryKey: ["bank-courses", "linked", courseId],
    queryFn: () => api.banks.listCourses(courseId!),
    enabled: !!courseId,
  });

  const addChapter = useMutation({
    mutationFn: () => {
      const payload = { title: addTitle.trim(), markdown: addMarkdown };
      const key = addKeyKeeper.current.keyFor({ courseId, payload });
      return api.courses.addDocument(courseId!, payload, key);
    },
    onSuccess: () => {
      setAddOpen(false);
      setAddTitle("");
      setAddMarkdown("");
      setAddErr("");
      addKeyKeeper.current.reset();
      queryClient.invalidateQueries({ queryKey: ["course", courseId] });
      queryClient.invalidateQueries({ queryKey: ["courses"] });
      showToast("✅ 章节已添加");
    },
    onError: (e) => setAddErr((e as Error).message),
  });

  const openAddChapter = () => {
    const nextIndex = (course?.documents?.length ?? 0) + 1;
    addKeyKeeper.current.reset();
    setAddTitle(`第 ${nextIndex} 章`);
    setAddMarkdown("");
    setAddErr("");
    setAddOpen(true);
  };

  const rename = useMutation({
    mutationFn: (title: string) => api.courses.rename(courseId!, title),
    onSuccess: () => {
      setRenaming(false);
      queryClient.invalidateQueries({ queryKey: ["course", courseId] });
      queryClient.invalidateQueries({ queryKey: ["courses"] });
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });
  const abortRef = useRef<AbortController | null>(null);

  // 卸载时中断进度 SSE 订阅（v0.5.9 体检 P3，与 ReaderPage 同模式）：
  // retry() 的单章重生成订阅只挂在 abortRef 上，此前组件卸载从不 abort，后台流会一直挂着
  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  // 生成中订阅进度 SSE（先快照后只消费更高序号）；断线/流结束自动重连并回查快照
  useEffect(() => {
    if (!course || course.status !== "generating" || !courseId) {
      setLiveDocs(null);
      return;
    }
    let disposed = false;
    let terminal = false;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let currentAc: AbortController | null = null;
    setLiveDocs(course.documents.length ? course.documents : null);
    const refresh = () => {
      queryClient.invalidateQueries({ queryKey: ["course", courseId] });
      queryClient.invalidateQueries({ queryKey: ["courses"] });
      queryClient.invalidateQueries({ queryKey: ["course-task", courseId] });
    };
    const connect = () => {
      if (disposed || terminal || !courseId) return;
      const ac = new AbortController();
      currentAc = ac;
      abortRef.current = ac;
      subscribeSSE<ProgressSSEEvent>(
        `/courses/${courseId}/progress`,
        (ev) => {
          if (disposed || terminal) return;
          if (ev.type === "snapshot" && ev.documents) {
            setLiveDocs(
              ev.documents.map((d) => ({
                document_id: d.document_id,
                chapter_index: d.chapter_index,
                title: d.title,
                status: d.status as ChapterProgress["status"],
                version: d.version,
                error: d.error ?? null,
                source: (d.source ?? "generated") as ChapterProgress["source"],
              }))
            );
          } else if (ev.type === "chapter_start" || ev.type === "chapter_done" || ev.type === "chapter_failed") {
            setLiveDocs((prev) =>
              (prev ?? []).map((d) =>
                d.chapter_index === ev.index
                  ? {
                      ...d,
                      status:
                        ev.type === "chapter_start"
                          ? "generating"
                          : ev.type === "chapter_done"
                            ? "done"
                            : "failed",
                      error: ev.type === "chapter_failed" ? ev.error ?? "生成失败" : null,
                    }
                  : d
              )
            );
          } else if (ev.type === "task_interrupted" || ev.type === "task_cancelled") {
            terminal = true;
            setDoneBanner(false);
            refresh();
            ac.abort();
          } else if (ev.type === "task_resumed") {
            refresh();
          } else if (ev.type === "course_done") {
            terminal = true;
            if (!ev.status || ev.status === "ready") setDoneBanner(true);
            refresh();
            ac.abort();
          }
        },
        ac.signal
      )
        .then(() => {
          if (disposed || terminal || ac.signal.aborted) return;
          retryTimer = setTimeout(connect, 1200);
        })
        .catch(() => {
          if (disposed || ac.signal.aborted) return;
          refresh();
          retryTimer = setTimeout(connect, 1500);
        });
    };
    connect();
    return () => {
      disposed = true;
      if (retryTimer) clearTimeout(retryTimer);
      currentAc?.abort();
      if (abortRef.current === currentAc) abortRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [course?.id, course?.status, courseId]);

  if (isLoading) {
    return (
      <div className="flex justify-center py-24">
        <Spinner className="h-6 w-6" />
      </div>
    );
  }
  if (error || !course) {
    return <EmptyState icon="😕" title={error ? error.message : "课程不存在"} action={<Link to="/" className="text-sm text-brand-600 underline">返回首页</Link>} />;
  }

  const docs = liveDocs ?? course.documents;
  const doneCount = docs.filter((d) => d.status === "done").length;
  const firstDone = docs.find((d) => d.status === "done");

  const retry = async (documentId: string, confirmRetry = false) => {
    try {
      const key = retryKeyKeeper.current.keyFor({ documentId, confirmRetry });
      await api.documents.regenerate(documentId, undefined, undefined, {
        ...(confirmRetry ? { confirm_retry: true } : {}),
        requestKey: key,
      });
      retryKeyKeeper.current.reset();
      // 乐观更新章节状态；云端的课程状态会随任务翻回 generating，由主 SSE 效果接管快照/重连
      setLiveDocs(
        (prev) =>
          prev ??
          course.documents.map((d) => ({
            document_id: d.document_id,
            chapter_index: d.chapter_index,
            title: d.title,
            status: d.status as ChapterProgress["status"],
            version: d.version,
            error: null,
            source: (d.source ?? "generated") as ChapterProgress["source"],
          }))
      );
      setLiveDocs((prev) =>
        (prev ?? []).map((d) => (d.document_id === documentId ? { ...d, status: "generating", error: null } : d))
      );
      setDoneBanner(false);
      queryClient.invalidateQueries({ queryKey: ["course", courseId] });
      queryClient.invalidateQueries({ queryKey: ["courses"] });
      queryClient.invalidateQueries({ queryKey: ["course-task", courseId] });
      if (isCloud) return;
      // 桌面单章重生成不把课程状态翻回 generating，须自行订阅进度流
      abortRef.current?.abort();
      const ac = new AbortController();
      abortRef.current = ac;
      subscribeSSE<ProgressSSEEvent>(
        `/courses/${courseId}/progress`,
        (ev) => {
          if (ev.document_id && ev.document_id !== documentId) return;
          if (ev.type === "chapter_start" || ev.type === "chapter_done" || ev.type === "chapter_failed") {
            setLiveDocs((prev) =>
              (prev ?? []).map((d) =>
                d.document_id === documentId
                  ? {
                      ...d,
                      status:
                        ev.type === "chapter_start"
                          ? "generating"
                          : ev.type === "chapter_done"
                            ? "done"
                            : "failed",
                      error: ev.type === "chapter_failed" ? ev.error ?? "生成失败" : null,
                    }
                  : d
              )
            );
            if (ev.type === "chapter_done" || ev.type === "chapter_failed") {
              ac.abort();
              queryClient.invalidateQueries({ queryKey: ["course", courseId] });
              queryClient.invalidateQueries({ queryKey: ["courses"] });
            }
          } else if (ev.type === "task_interrupted" || ev.type === "task_cancelled") {
            ac.abort();
            setDoneBanner(false);
            queryClient.invalidateQueries({ queryKey: ["course", courseId] });
            queryClient.invalidateQueries({ queryKey: ["course-task", courseId] });
          } else if (ev.type === "course_done") {
            ac.abort();
            setDoneBanner(true);
            queryClient.invalidateQueries({ queryKey: ["course", courseId] });
            queryClient.invalidateQueries({ queryKey: ["courses"] });
          }
        },
        ac.signal
      ).catch(() => {
        // 断流兜底：单章重生成中断后强制刷新查询，章节状态不再停在「生成中」
        if (!ac.signal.aborted && courseId) {
          queryClient.invalidateQueries({ queryKey: ["course", courseId] });
        }
      });
    } catch (e) {
      if (
        isCloud &&
        e instanceof ApiError &&
        e.status === 409 &&
        (e.data as { code?: string } | undefined)?.code === "CONFIRM_RETRY_REQUIRED"
      ) {
        setRetryDocId(documentId);
        setConfirmRetryOpen(true);
        return;
      }
      showToast(`❌ ${(e as Error).message}`);
    }
  };

  const confirmRetryInterruptedTask = async () => {
    if (!courseId || retryingTask) return;
    setRetryingTask(true);
    try {
      const payload = { confirm_retry: true };
      const key = taskRetryKeyKeeper.current.keyFor({ courseId, ...payload });
      await api.courses.generate(courseId, payload, key);
      taskRetryKeyKeeper.current.reset();
      setDoneBanner(false);
      queryClient.invalidateQueries({ queryKey: ["course", courseId] });
      queryClient.invalidateQueries({ queryKey: ["courses"] });
      queryClient.invalidateQueries({ queryKey: ["course-task", courseId] });
    } catch (e) {
      showToast(`❌ ${(e as Error).message}`);
    } finally {
      setRetryingTask(false);
      setConfirmTaskRetryOpen(false);
    }
  };

  const activeTask = taskInfo?.task ?? null;
  const interruptedTask =
    isCloud &&
    (activeTask?.status === "interrupted" ||
      (taskInfo?.steps ?? []).some((s) => s.status === "interrupted"));

  return (
    <div className="mx-auto max-w-5xl p-8">
      <Link to="/" className="text-sm text-gray-500 dark:text-gray-400 hover:text-brand-600">
        ← 返回首页
      </Link>
      <div className="mt-3 flex items-center justify-between gap-3">
        {renaming ? (
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <Input
              value={titleDraft}
              onChange={(e) => setTitleDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && titleDraft.trim()) rename.mutate(titleDraft.trim());
                // 输入法合成态的 Esc 是取消候选词，不退出重命名（体检 P2；React 18 合成事件
                // 类型未暴露 isComposing，从原生事件取）
                if (e.key === "Escape" && !(e.nativeEvent.isComposing || e.keyCode === 229)) setRenaming(false);
              }}
              autoFocus
              aria-label="课程名称"
            />
            <Button
              variant="secondary"
              className="shrink-0 text-xs"
              disabled={!titleDraft.trim() || rename.isPending}
              onClick={() => rename.mutate(titleDraft.trim())}
            >
              {rename.isPending ? <Spinner className="h-3.5 w-3.5" /> : "保存"}
            </Button>
            <Button variant="ghost" className="shrink-0 text-xs" onClick={() => setRenaming(false)}>
              取消
            </Button>
          </div>
        ) : (
          <h1 className="min-w-0 flex-1 truncate text-2xl font-bold text-gray-900 dark:text-gray-100">{course.title}</h1>
        )}
        <div className="flex items-center gap-2">
          {course.status !== "draft" && (
            <Button
              variant="ghost"
              className="text-xs text-brand-600 dark:text-brand-400"
              onClick={() => setMindmapOpen(true)}
              title="基于课程大纲与已生成章节的知识点，一键生成思维导图"
            >
              🧠 生成思维导图
            </Button>
          )}
          {course.status !== "draft" && (
            <DropdownMenu
              label="⬇ 导出 ▾"
              title="导出课程内容"
              triggerClassName="inline-flex items-center gap-1 rounded-lg px-3 py-1.5 text-xs font-medium text-gray-600 dark:text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-800 transition"
              items={[
                { label: "笔记汇编（含批注）", icon: "📝", onSelect: () => api.courses.exportNotesMd(course.id).catch((e) => showToast(`❌ ${e.message}`)) },
                { label: "教材 Markdown", icon: "📄", onSelect: () => api.courses.exportMd(course.id).catch((e) => showToast(`❌ ${e.message}`)) },
                { label: "教材 HTML", icon: "🌐", onSelect: () => api.courses.exportHtml(course.id).catch((e) => showToast(`❌ ${e.message}`)) },
              ]}
            />
          )}
          <DropdownMenu
            label="⋯"
            title="更多操作"
            triggerClassName="inline-flex h-8 w-8 items-center justify-center rounded-lg text-lg leading-none text-gray-500 dark:text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-800 transition"
            items={[
              {
                label: "重命名课程",
                icon: "✏️",
                onSelect: () => {
                  setTitleDraft(course.title);
                  setRenaming(true);
                },
              },
              { label: "删除课程", icon: "🗑️", danger: true, onSelect: () => setConfirmDel(true) },
            ]}
          />
        </div>
      </div>
      <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">{course.topic}</p>

      {linkedBankCourses && linkedBankCourses.length > 0 && (
        <div className="mt-4 rounded-xl border border-brand-200/80 bg-brand-50/40 p-3 dark:border-brand-900/60 dark:bg-brand-950/20">
          <div className="mb-2 flex items-center justify-between text-xs font-semibold text-brand-800 dark:text-brand-300">
            <span>🎯 关联题库</span>
            <Link to="/bank" className="font-normal text-brand-600 hover:underline dark:text-brand-400">
              前往题库刷题 →
            </Link>
          </div>
          <div className="flex flex-wrap gap-2">
            {linkedBankCourses.map((bc) => (
              <Link
                key={bc.id}
                to={`/bank/course/${bc.id}`}
                className="inline-flex flex-wrap items-center gap-2 rounded-lg border border-brand-200 bg-white px-3 py-1.5 text-xs text-gray-800 transition hover:border-brand-400 hover:text-brand-700 dark:border-brand-800 dark:bg-gray-900 dark:text-gray-200 dark:hover:text-brand-300"
              >
                <span className="font-medium">📚 {bc.name}</span>
                <Badge>{bc.chapter_count} 章</Badge>
                <Badge>{bc.stats.question_count} 题</Badge>
                {bc.stats.wrong_count > 0 && (
                  <Badge color="red">错题 {bc.stats.wrong_count}</Badge>
                )}
              </Link>
            ))}
          </div>
        </div>
      )}

      {interruptedTask && course.status !== "generating" && (
        <div className="mt-4 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-800 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-200">
          <div className="font-medium">
            ⚠️ 上次生成被中断，模型调用结果未知，可能已产生额外费用。
          </div>
          <div className="mt-1 text-xs">
            {activeTask?.error || "请确认后再重试中断或失败章节；未确认前不会自动重新调用模型。"}
          </div>
          <Button
            variant="secondary"
            className="mt-2 text-xs"
            disabled={retryingTask}
            onClick={() => setConfirmTaskRetryOpen(true)}
          >
            {retryingTask ? "提交中…" : "确认重试中断任务"}
          </Button>
        </div>
      )}

      {isCloud && course.status !== "generating" && docs.some(d => d.status === "failed") && (
        <div role="status" className="mb-4 text-sm text-amber-700 dark:text-amber-300">
          {doneCount ? `已生成 ${doneCount} 章，另有 ${docs.filter(d => d.status === "failed").length} 章失败。` : "章节生成失败。"}
          请查看失败原因，再选择要重试的章节。
        </div>
      )}
      {doneBanner && doneCount === docs.length && doneCount > 0 && course.status !== "generating" && (
        <div className="mt-4 rounded-lg bg-green-50 dark:bg-green-900/30 px-4 py-3 text-sm text-green-700 dark:text-green-400">
          生成完成，可以开始学习了。
          {firstDone && (
            <Link to={`/read/${firstDone.document_id}`} className="ml-2 underline">
              打开第一章 →
            </Link>
          )}
        </div>
      )}

      {course.status === "draft" ? (
        <div className="mt-6">
          <h2 className="mb-3 text-base font-semibold text-gray-900 dark:text-gray-100">课程大纲（可编辑）</h2>
          <OutlineEditor course={course} />
        </div>
      ) : (
        <div className="mt-6">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">章节</h2>
            <div className="flex items-center gap-4">
              <span className="text-sm text-gray-500 dark:text-gray-400">
                {doneCount}/{docs.length} 章
                {course.status === "generating" && (
                  <Badge color="blue">
                    生成中 <Spinner className="ml-1 h-3 w-3 border-white/60" />
                  </Badge>
                )}
              </span>
              {course.status !== "generating" && (
                <Button variant="secondary" className="text-xs" onClick={openAddChapter}>
                  ＋ 新增章节
                </Button>
              )}
            </div>
          </div>
          {docs.length > 0 && (
            <div className="mb-4 h-1.5 w-full overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800">
              <div
                className="h-full rounded-full bg-brand-500 transition-all"
                style={{ width: `${docs.length ? Math.round((doneCount / docs.length) * 100) : 0}%` }}
              />
            </div>
          )}
          <div className="space-y-2">
            {docs.length === 0 && <EmptyState icon="📄" title="暂无章节，请先保存大纲" />}
            {docs.map((d) => {
              const st = DOC_STATUS[d.status] ?? DOC_STATUS.pending;
              return (
                <div
                  key={d.document_id}
                  className="flex items-center justify-between gap-3 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-4 py-3"
                >
                  <div className="flex min-w-0 flex-1 items-center gap-3">
                    <span className="w-6 text-center text-sm font-semibold text-gray-400 dark:text-gray-500">{d.chapter_index}</span>
                    <span className="truncate text-sm font-medium text-gray-800 dark:text-gray-200">{d.title}</span>
                    {d.status === "failed" && (
                      <span className="truncate text-xs text-red-500 dark:text-red-400">{d.error}</span>
                    )}
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <Badge color={st.color}>{st.label}</Badge>
                    {d.source === "imported" && <Badge color="blue">导入·原文保留</Badge>}
                    {d.status === "done" && (
                      <Button onClick={() => navigate(`/read/${d.document_id}`)}>阅读</Button>
                    )}
                    {d.status === "failed" && (
                      <Button
                        variant="secondary"
                        onClick={() => {
                          if (isCloud) {
                            setRetryDocId(d.document_id);
                            setConfirmRetryOpen(true);
                          } else {
                            void retry(d.document_id, false);
                          }
                        }}
                      >
                        重试本章
                      </Button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
          {doneCount > 0 && (
            <div className="mt-4">
              <CourseAskPanel courseId={course.id} />
            </div>
          )}
        </div>
      )}
      <ConfirmDialog
        open={confirmRetryOpen}
        title="确认重试本章？"
        message="重试会重新调用云端模型，可能产生额外费用；若上次调用被中断，结果未知。确认后才会发起重试。"
        confirmText="确认重试"
        onCancel={() => {
          setConfirmRetryOpen(false);
          setRetryDocId(null);
        }}
        onConfirm={() => {
          const id = retryDocId;
          setConfirmRetryOpen(false);
          setRetryDocId(null);
          if (id) void retry(id, true);
        }}
      />
      <ConfirmDialog
        open={confirmTaskRetryOpen}
        title="确认重试中断的生成任务？"
        message="上次模型调用被中断，结果未知，重试可能再次调用模型并产生额外费用。只有确认后才会重试中断与失败章节，未确认前不会自动重试。"
        confirmText={retryingTask ? "提交中…" : "确认重试"}
        onCancel={() => setConfirmTaskRetryOpen(false)}
        onConfirm={() => {
          void confirmRetryInterruptedTask();
        }}
      />
      <ConfirmDialog
        open={confirmDel}
        title="删除课程"
        message={`确定删除课程「${course.title}」？全部文档、标注与对话将被删除，且无法恢复。`}
        onCancel={() => setConfirmDel(false)}
        onConfirm={async () => {
          setConfirmDel(false);
          try {
            await api.courses.delete(course.id);
            // 删除会连带清掉练习/标注/对话，课程列表、仪表盘等缓存全部失效；
            // 否则 15s staleTime 内返回首页会直接命中旧缓存，看起来像"没删掉"
            await queryClient.invalidateQueries();
            navigate("/");
          } catch (err) {
            showToast(`❌ ${(err as Error).message}`);
          }
        }}
      />
      <MindMapGenModal
        open={mindmapOpen}
        courseId={course.id}
        courseTitle={course.title}
        doneCount={doneCount}
        onClose={() => setMindmapOpen(false)}
      />
      <Modal
        open={addOpen}
        onClose={() => {
          if (!addChapter.isPending) setAddOpen(false);
        }}
        title="新增章节"
        width="max-w-2xl"
      >
        <div className="space-y-3">
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">章节标题</label>
            <Input
              value={addTitle}
              onChange={(e) => setAddTitle(e.target.value)}
              placeholder="如：第三章 进阶"
              autoFocus
            />
          </div>
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">Markdown 正文</label>
            <Textarea
              rows={12}
              className="font-mono text-xs"
              value={addMarkdown}
              onChange={(e) => setAddMarkdown(e.target.value)}
              placeholder={`# ${addTitle.trim() || "章节标题"}\n\n在这里编写本章正文…`}
            />
          </div>
          {addErr && <ErrorText>{addErr}</ErrorText>}
          <div className="flex justify-end gap-2 pt-2">
            <Button variant="secondary" disabled={addChapter.isPending} onClick={() => setAddOpen(false)}>
              取消
            </Button>
            <Button
              disabled={!addTitle.trim() || addChapter.isPending}
              onClick={() => {
                setAddErr("");
                addChapter.mutate();
              }}
            >
              {addChapter.isPending ? "保存中…" : "保存章节"}
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
