// 闯关练习抽屉：按知识点分组的关卡链 + 随堂小测（跨知识点组卷）（PRD §5.10）
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../lib/api";
import type { Course, Exercise, KnowledgePoint } from "../../lib/types";
import { Button, ConfirmDialog, Select, Spinner } from "../../components/ui";
import ExerciseCard from "./ExerciseCard";
import FontSizeControl from "../../components/FontSizeControl";
import { useFontSize } from "../../lib/fontSize";
import { showToast } from "../../lib/toast";
import { useIsCloud } from "../../platform/CapabilitiesContext";

interface Props {
  documentId: string;
  course?: Course | null;
  kps: KnowledgePoint[];
  exercises: Exercise[];
  focusKpId: string | null;
  /** 从首页复做入口进入时高亮的关卡 id（v0.6.4 §5.6.1） */
  focusExerciseId?: string | null;
  closing?: boolean;
  onClose: () => void;
  fontSize?: number;
  onFontSizeChange?: (size: number) => void;
  onFullscreenChange?: (isFullscreen: boolean) => void;
}

function checkIsCodingCourse(course?: Course | null): boolean {
  if (!course) return false;
  if (course.discipline) {
    return course.discipline === "coding";
  }
  // 与后端 detect_course_discipline 同口径：先剥掉括号补充说明（"数学实验（Python）"不算编程课）
  const text = `${course.topic || ""} ${course.title || ""}`
    .toLowerCase()
    .replace(/（[^）]*）|\([^)]*\)/g, "");
  const codingKws = [
    "c++", "cpp", "python", "java", "golang", "go", "rust",
    "javascript", "typescript", "vue", "react", "算法", "leetcode",
    "编程", "代码", "程序设计", "开发", "前端", "后端",
  ];
  return codingKws.some((k) => text.includes(k));
}

export default function ExerciseDrawer({
  documentId,
  course,
  kps,
  exercises,
  focusKpId,
  focusExerciseId,
  closing = false,
  onClose,
  fontSize: propFontSize,
  onFontSizeChange,
  onFullscreenChange,
}: Props) {
  const queryClient = useQueryClient();
  const isCloud = useIsCloud();
  const [mounted, setMounted] = useState(false);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const isCoding = checkIsCodingCourse(course);

  const { fontSize: fallbackFontSize, setFontSize: fallbackSetFontSize } = useFontSize("course");
  const currentFontSize = propFontSize ?? fallbackFontSize;
  const handleFontSizeChange = onFontSizeChange ?? fallbackSetFontSize;

  useEffect(() => {
    onFullscreenChange?.(isFullscreen);
  }, [isFullscreen, onFullscreenChange]);

  // Esc 键由 ReaderPage 统一处理（全屏时退出全屏、非全屏时关闭抽屉），此处不再重复监听

  useEffect(() => {
    const timer = setTimeout(() => {
      setMounted(true);
    }, 20);
    return () => clearTimeout(timer);
  }, []);

  const [langByKp, setLangByKp] = useState<Record<string, "python" | "cpp">>({});
  const [quizMode, setQuizMode] = useState(false);
  const [quizLang, setQuizLang] = useState<"python" | "cpp">("python");
  const [quizKpIds, setQuizKpIds] = useState<string[] | null>(null); // null = 全选
  const [confirmDeleteQuiz, setConfirmDeleteQuiz] = useState(false);
  const listRef = useRef<HTMLDivElement>(null);

  const { data: quizzes } = useQuery({
    queryKey: ["quizzes", documentId],
    queryFn: () => api.quizzes.list(documentId),
  });
  const activeQuiz = quizzes?.[0] ?? null;
  const selectedKpIds = quizKpIds ?? kps.map((k) => k.id);

  const byKp = useMemo(() => {
    const m = new Map<string, Exercise[]>();
    for (const e of exercises) {
      const list = m.get(e.knowledge_point_id) ?? [];
      list.push(e);
      m.set(e.knowledge_point_id, list);
    }
    // 每个知识点内：代码关按闯关顺序在前，其余题型按时间在后
    for (const list of m.values()) {
      list.sort((a, b) => {
        const aLadder = a.kind === "code" && !a.quiz_id ? 0 : 1;
        const bLadder = b.kind === "code" && !b.quiz_id ? 0 : 1;
        if (aLadder !== bLadder) return aLadder - bLadder;
        return (
          a.order_index - b.order_index ||
          a.created_at.localeCompare(b.created_at) ||
          a.id.localeCompare(b.id)
        );
      });
    }
    return m;
  }, [exercises]);

  // 代码关在各自知识点链内的关卡序号（1 起）
  const levelById = useMemo(() => {
    const m = new Map<string, number>();
    for (const list of byKp.values()) {
      let n = 0;
      for (const e of list) {
        if (e.kind === "code" && !e.quiz_id) m.set(e.id, ++n);
      }
    }
    return m;
  }, [byKp]);

  // 从知识点浮层进入时滚到对应分组
  useEffect(() => {
    if (!focusKpId) return;
    const t = setTimeout(() => {
      listRef.current?.querySelector(`[data-kp="${focusKpId}"]`)?.scrollIntoView({ block: "start" });
    }, 100);
    return () => clearTimeout(t);
  }, [focusKpId]);

  // 从首页复做入口进入时滚到目标关卡卡片（v0.6.4 §5.6.1）
  useEffect(() => {
    if (!focusExerciseId) return;
    const t = setTimeout(() => {
      listRef.current?.querySelector(`[data-exercise-id="${focusExerciseId}"]`)?.scrollIntoView({ block: "center" });
    }, 150);
    return () => clearTimeout(t);
  }, [focusExerciseId, exercises]);

  // 正在出题的知识点（跨 mutation 存活：不同知识点允许并发出题，同一知识点按钮禁用防重复触发）
  const [pendingKpIds, setPendingKpIds] = useState<string[]>([]);
  // 重新生成二次确认（v0.5.3 体检 P3：原生 confirm → ConfirmDialog）
  const [regenConfirm, setRegenConfirm] = useState<{ kpId: string; language: "python" | "cpp" } | null>(null);

  const generate = useMutation({
    mutationFn: async (body: { kpId: string; language: "python" | "cpp" }) => {
      setPendingKpIds((p) => (p.includes(body.kpId) ? p : [...p, body.kpId]));
      try {
        return await api.exercises.generate({ knowledge_point_id: body.kpId, language: body.language });
      } finally {
        setPendingKpIds((p) => p.filter((x) => x !== body.kpId));
      }
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["exercises", documentId] });
      queryClient.invalidateQueries({ queryKey: ["exercises-wrongbook"] });
    },
    onError: (e) => {
      if ((e as Error).message !== "cancelled") showToast(`❌ ${(e as Error).message}`);
    },
  });

  const generateQuiz = useMutation({
    mutationFn: (body: { kpIds: string[]; language: "python" | "cpp" }) =>
      api.quizzes.generate({ document_id: documentId, kp_ids: body.kpIds, language: body.language }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["quizzes", documentId] });
      queryClient.invalidateQueries({ queryKey: ["exercises-wrongbook"] });
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const removeQuiz = useMutation({
    mutationFn: (id: string) => api.quizzes.remove(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["quizzes", documentId] });
      queryClient.invalidateQueries({ queryKey: ["exercises-wrongbook"] });
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const totalCleared = exercises.filter((e) => e.ever_passed).length;
  const total = exercises.length;

  const isVisible = mounted && !closing;

  return (
    <div
      className={`fixed right-0 top-0 z-40 flex h-full flex-col border-l border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 shadow-2xl transition-all duration-300 ease-in-out transform exercise-drawer-root drawer-content-root ${
        isFullscreen
          ? "w-full left-0 right-0 sm:w-full"
          : "w-full sm:w-[480px] md:w-[500px]"
      } ${
        isVisible ? "translate-x-0" : "translate-x-full"
      }`}
      style={{
        "--course-font-size": `${currentFontSize}px`,
      } as React.CSSProperties}
    >
      <div className="flex items-center justify-between border-b border-gray-100 dark:border-gray-800 px-4 py-3 shrink-0">
        <div className="flex items-center gap-2 flex-wrap">
          <span className="text-sm font-semibold text-gray-900 dark:text-gray-100">
            🎮 闯关练习{total > 0 && `（${total}）`}
          </span>
          <span className="text-[11px] rounded bg-amber-50 dark:bg-amber-950/40 border border-amber-200 dark:border-amber-800/60 px-1.5 py-0.5 text-amber-700 dark:text-amber-300 font-medium">
            {isCloud ? "🌐 云端练习" : "💡 助教伴学"}
          </span>
          {total > 0 && (
            <span
              className={`text-xs font-medium ${
                totalCleared === total
                  ? "text-green-600 dark:text-green-400"
                  : "text-gray-400 dark:text-gray-500"
              }`}
            >
              已通关 {totalCleared}/{total} 关
            </span>
          )}
          {kps.length > 0 && (
            <Button
              variant="ghost"
              className="!px-2 !py-0.5 text-xs"
              onClick={() => setQuizMode((v) => !v)}
            >
              📋 随堂小测
            </Button>
          )}
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          <FontSizeControl
            value={currentFontSize}
            onChange={handleFontSizeChange}
            defaultValue={16}
            label="字号"
          />
          <button
            type="button"
            onClick={() => setIsFullscreen((v) => !v)}
            className="flex items-center gap-1 rounded-md px-2 py-1 text-xs text-gray-500 hover:bg-gray-100 dark:text-gray-400 dark:hover:bg-gray-800 hover:text-gray-700 dark:hover:text-gray-200 transition"
            title={isFullscreen ? "还原侧边抽屉 (Esc)" : "全屏展开做题 (Esc退出)"}
          >
            <span className="text-sm">{isFullscreen ? "⤡" : "⤢"}</span>
            <span className="hidden sm:inline font-medium">{isFullscreen ? "还原" : "全屏"}</span>
          </button>
          <button
            className="ml-1 flex h-7 w-7 items-center justify-center rounded-md text-gray-400 dark:text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-800 hover:text-gray-600 dark:hover:text-gray-300 transition"
            onClick={onClose}
            title="关闭"
          >
            ✕
          </button>
        </div>
      </div>
      <div ref={listRef} className="flex-1 overflow-y-auto">
        <div
          className={`mx-auto transition-all duration-300 ${
            isFullscreen ? "max-w-4xl px-6 py-6 space-y-6" : "w-full p-3.5 space-y-4"
          }`}
        >
        {quizMode && kps.length > 0 && (
          <div className="space-y-3 rounded-xl border border-brand-200 dark:border-brand-700 bg-brand-50 dark:bg-brand-900/40 p-3">
            <div className="flex items-center justify-between">
              <span className="text-sm font-semibold text-brand-800">📋 随堂小测</span>
              {activeQuiz && (
                <Button variant="ghost" className="!px-2 !py-0.5 text-xs text-red-500 dark:text-red-400" onClick={() => setConfirmDeleteQuiz(true)}>
                  删除当前小测
                </Button>
              )}
            </div>
            {generateQuiz.isPending ? (
              <div className="flex items-center gap-2 text-xs text-gray-500 dark:text-gray-400">
                <Spinner className="h-3.5 w-3.5" /> 正在出卷（单选/填空/代码各一部分）…
              </div>
            ) : activeQuiz ? (
              <>
                <div className="flex items-center justify-between text-xs text-gray-500 dark:text-gray-400">
                  <span>
                    {activeQuiz.title} · 共 {activeQuiz.total} 题
                  </span>
                  <span className={activeQuiz.correct === activeQuiz.total && activeQuiz.total > 0 ? "font-bold text-green-600 dark:text-green-400" : ""}>
                    已通过 {activeQuiz.correct} / {activeQuiz.total}
                  </span>
                </div>
                <div className="space-y-2">
                  {activeQuiz.items.map((e) => (
                    <ExerciseCard key={e.id} exercise={e} documentId={documentId} />
                  ))}
                </div>
                <p className="text-[10px] text-gray-400 dark:text-gray-500">全部通过后可删除本卷重新生成；错题自动进错题本。</p>
              </>
            ) : (
              <>
                <div className="space-y-1">
                  {kps.map((kp) => (
                    <label key={kp.id} className="flex items-center gap-2 text-xs text-gray-600 dark:text-gray-400">
                      <input
                        type="checkbox"
                        checked={selectedKpIds.includes(kp.id)}
                        onChange={(e) =>
                          setQuizKpIds((p) => {
                            const cur = p ?? kps.map((k) => k.id);
                            return e.target.checked ? [...cur, kp.id] : cur.filter((x) => x !== kp.id);
                          })
                        }
                      />
                      {kp.title}
                    </label>
                  ))}
                </div>
                <div className="flex items-center gap-1.5">
                  {isCoding && (
                    <Select className="w-28 py-1 text-xs" value={quizLang} onChange={(e) => setQuizLang(e.target.value as "python" | "cpp")}>
                      <option value="python">Python</option>
                      <option value="cpp">C++</option>
                    </Select>
                  )}
                  <Button
                    variant="secondary"
                    className="text-xs"
                    disabled={selectedKpIds.length === 0}
                    onClick={() => generateQuiz.mutate({ kpIds: selectedKpIds, language: isCoding ? quizLang : "python" })}
                  >
                    出卷（每知识点 1 题）
                  </Button>
                </div>
                <p className="text-[10px] text-gray-400 dark:text-gray-500">
                  {isCoding ? "单选 + 填空 + 代码混合，全部自动判定；重新出卷会替换当前小测。" : "单选 + 填空题自动判定；重新出卷会替换当前小测。"}
                </p>
              </>
            )}
          </div>
        )}
        {kps.length === 0 && (
          <p className="mt-8 text-center text-xs text-gray-400 dark:text-gray-500">本章还没有知识点，生成文档后即可闯关</p>
        )}
        {kps.map((kp) => {
          const list = byKp.get(kp.id) ?? [];
          const lang = langByKp[kp.id] ?? "python";
          const busy = pendingKpIds.includes(kp.id);
          return (
            <div key={kp.id} data-kp={kp.id} className="scroll-mt-2 space-y-2 rounded-xl border border-gray-100 dark:border-gray-800 p-2.5">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="text-sm font-medium text-gray-800 dark:text-gray-200">{kp.title}</div>
                  <p className="mt-0.5 line-clamp-2 text-xs text-gray-400 dark:text-gray-500">{kp.summary}</p>
                </div>
              </div>
              <div className="flex items-center gap-1.5">
                {isCoding && (
                  <Select
                    className="w-28 py-1 text-xs"
                    value={lang}
                    onChange={(e) => setLangByKp((p) => ({ ...p, [kp.id]: e.target.value as "python" | "cpp" }))}
                    aria-label="练习语言"
                  >
                    <option value="python">Python</option>
                    <option value="cpp">C++</option>
                  </Select>
                )}
                <Button
                  variant="secondary"
                  className="text-xs"
                  disabled={busy}
                  onClick={() => {
                    const kpId = kp.id;
                    const language = (isCoding ? lang : "python") as "python" | "cpp";
                    const has = (byKp.get(kpId) ?? []).length > 0;
                    if (has) setRegenConfirm({ kpId, language });
                    else generate.mutate({ kpId, language });
                  }}
                >
                  {busy ? (
                    <>
                      <Spinner className="h-3.5 w-3.5" /> 出题中…
                    </>
                  ) : list.length > 0 ? (
                    "↻ 重新生成关卡"
                  ) : (
                    "＋ 生成关卡"
                  )}
                </Button>
              </div>
              {list.length > 0 && (
                <div className="space-y-2">
                  {list.map((e) => (
                    <div key={e.id} data-exercise-id={e.id}>
                      <ExerciseCard
                        exercise={e}
                        documentId={documentId}
                        level={levelById.get(e.id)}
                        revisitMode={focusExerciseId === e.id}
                      />
                    </div>
                  ))}
                </div>
              )}
            </div>
          );
        })}
        </div>
        <ConfirmDialog
        open={confirmDeleteQuiz}
        title="删除随堂小测"
        message={`将删除「${activeQuiz?.title ?? ""}」及其全部题目与作答记录，且不可恢复。确定删除？`}
        onConfirm={() => {
          setConfirmDeleteQuiz(false);
          if (activeQuiz) removeQuiz.mutate(activeQuiz.id);
        }}
        onCancel={() => setConfirmDeleteQuiz(false)}
      />
    </div>
      <ConfirmDialog
        open={regenConfirm !== null}
        title="重新生成本知识点练习"
        message="重新生成将替换该知识点现有的普通练习题和作答记录（不影响随堂小测），继续？"
        confirmText="继续重新生成"
        onCancel={() => setRegenConfirm(null)}
        onConfirm={() => {
          if (regenConfirm) generate.mutate(regenConfirm);
          setRegenConfirm(null);
        }}
      />
    </div>
  );
}