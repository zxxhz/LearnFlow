// 题库课程详情页：章节列表管理（排序/导入/移入移出/重命名/删除）+ 跨章节全课刷题/错题/模考
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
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
  Toast,
} from "../../components/ui";
import { FontSizeControl } from "../../components/FontSizeControl";
import { useFontSize } from "../../lib/fontSize";
import AssistantPanel from "../../components/AssistantPanel";
import { markPageAssistantOpen } from "../../lib/pageAssistant";
import BankQuestionCard from "./BankQuestionCard";
import { WrongQuestionItem } from "./BankDrillPage";
import BankReciteView from "./BankReciteView";
import BankExamView from "./BankExamView";
import BankWrongPanel from "./BankWrongPanel";
import BankPromptModal from "./BankPromptModal";
import PasteImportModal from "./PasteImportModal";
import ReplaceBankModal from "./ReplaceBankModal";
import {
  BankCourseFormModal,
  BankCourseSelect,
  DeleteBankCourseModal,
  ImportBankModal,
} from "./BankListPage";
import {
  clearExamDraft,
  loadExamDraft,
  type ExamDraft,
} from "./bankExamDraft";
import {
  clockText,
  getExamMinutes,
  getExamSize,
  getShuffleEnabled,
  getSpeedDelay,
  setExamMinutes,
  setExamSize,
  setShuffleEnabled,
  setSpeedDelay,
} from "./bankUtils";
import type {
  AssistantSceneContext,
  Bank,
  BankAttemptResult,
  BankQuestion,
  BankRound,
  BankRoundMode,
  BankWrongQuestion,
} from "../../lib/types";

const SIZES = [10, 20, 50];

function roundModeLabel(mode: BankRoundMode): string {
  if (mode === "wrong") return "📕 全课错题重刷";
  if (mode === "today_wrong") return "📅 今日错题";
  if (mode === "new") return "🆕 全课做新题";
  if (mode === "speed") return "⚡ 全课速刷";
  if (mode === "recite") return "📖 全课背题";
  if (mode === "exam") return "📝 全课模考";
  if (mode === "essay") return "✍️ 全课主观题";
  return "🎯 全课综合做题";
}

interface CourseDrillDraft {
  round: BankRound;
  idx: number;
  results: Record<string, BankAttemptResult>;
  aiExplains?: Record<string, string>;
}

import { scopedStorageKey } from "../../lib/userStorage";

const courseDraftKey = (courseId: string) => scopedStorageKey("learnflow.bank-course-drill.", courseId);
const examScopeOf = (courseId: string) => `course:${courseId}`;

function loadCourseDraft(courseId: string): CourseDrillDraft | null {
  try {
    const key = courseDraftKey(courseId);
    if (!key) return null;
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    const d = JSON.parse(raw) as CourseDrillDraft;
    if (d.round?.bank_id !== `course:${courseId}` || !d.round.questions.length) return null;
    if (typeof d.idx !== "number" || d.idx < 0) return null;
    return d;
  } catch {
    return null;
  }
}

function saveCourseDraft(courseId: string, d: CourseDrillDraft | null) {
  try {
    const key = courseDraftKey(courseId);
    if (!key) return;
    if (!d) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify(d));
  } catch {
    // 忽略存储配额限制
  }
}

function initExamCfg() {
  const size = getExamSize();
  const minutes = getExamMinutes();
  const sizeMode = ["20", "50", "100"].includes(String(size)) ? String(size) : "custom";
  const durationMode =
    minutes === 0
      ? "auto"
      : ["30", "60", "90", "120"].includes(String(minutes))
      ? String(minutes)
      : "custom";
  return {
    sizeMode,
    sizeCustom: sizeMode === "custom" ? String(size) : "50",
    durationMode,
    durationCustom: durationMode === "custom" ? String(minutes) : "60",
  };
}

export default function BankCourseDetailPage() {
  const { courseId } = useParams<{ courseId: string }>();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const cid = courseId ?? "";
  const examScope = examScopeOf(cid);
  const { fontSize: drillFontSize, setFontSize: setDrillFontSize } = useFontSize("drill");

  const { data: course, isLoading, error } = useQuery({
    queryKey: ["bank-course", cid],
    queryFn: () => api.banks.getCourse(cid),
    enabled: !!cid,
  });
  const { data: allCourses } = useQuery({
    queryKey: ["bank-courses"],
    queryFn: () => api.banks.listCourses(),
  });
  const { data: allBanks } = useQuery({
    queryKey: ["banks"],
    queryFn: () => api.banks.list(),
  });

  const [tab, setTab] = useState<"chapters" | "drill">("chapters");
  const [reorderingChapters, setReorderingChapters] = useState(false);
  const [draftChapterIds, setDraftChapterIds] = useState<string[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[] | null>(null);
  const [toastMsg, setToastMsg] = useState("");
  const [editCourseOpen, setEditCourseOpen] = useState(false);
  const [deleteCourseOpen, setDeleteCourseOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [pasteOpen, setPasteOpen] = useState(false);
  const [pullInOpen, setPullInOpen] = useState(false);
  const [newBlankOpen, setNewBlankOpen] = useState(false);
  const [newBlankName, setNewBlankName] = useState("");
  const [newBlankErr, setNewBlankErr] = useState("");
  const [renameTarget, setRenameTarget] = useState<Bank | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [promptTarget, setPromptTarget] = useState<Bank | null>(null);
  const [replaceTarget, setReplaceTarget] = useState<Bank | null>(null);
  const [moveTarget, setMoveTarget] = useState<Bank | null>(null);
  const [deleteBankTarget, setDeleteBankTarget] = useState<Bank | null>(null);

  // 全课刷题状态
  const [draft, setDraft] = useState<CourseDrillDraft | null>(() => loadCourseDraft(cid));
  const draftFinished = !!draft && draft.idx >= draft.round.questions.length;
  const [round, setRound] = useState<BankRound | null>(() => (draftFinished ? draft!.round : null));
  const [idx, setIdx] = useState(() => (draftFinished ? draft!.idx : 0));
  const [results, setResults] = useState<Record<string, BankAttemptResult>>(() =>
    draftFinished ? { ...draft!.results } : {},
  );
  const [aiExplains, setAiExplains] = useState<Record<string, string>>(() => {
    const out: Record<string, string> = { ...(draft?.aiExplains ?? {}) };
    if (draft?.round?.questions) {
      for (const q of draft.round.questions) {
        if (q.ai_explanation && !out[q.id]) out[q.id] = q.ai_explanation;
      }
    }
    return out;
  });
  const prevCidRef = useRef(cid);
  const [size, setSize] = useState(20);
  const [startError, setStartError] = useState("");
  const [shuffle, setShuffleState] = useState(() => getShuffleEnabled(examScope));
  const [speedDelay, setSpeedDelayState] = useState(() => getSpeedDelay());
  const [reciteRound, setReciteRound] = useState<BankRound | null>(null);
  const [examDraft, setExamDraft] = useState<ExamDraft | null>(() => loadExamDraft(examScope));
  const [examState, setExamState] = useState<{
    round: BankRound;
    durationSec: number;
    shuffle: boolean;
    initialDraft: ExamDraft | null;
  } | null>(null);
  const [examCfg, setExamCfg] = useState(() => initExamCfg());
  const [overlayOpen, setOverlayOpen] = useState(false);
  const [speedRemaining, setSpeedRemaining] = useState<number | null>(null);
  const [speedCancelled, setSpeedCancelled] = useState(false);
  const [speedPaused, setSpeedPaused] = useState(false);
  const handleOverlayChange = useCallback((open: boolean) => setOverlayOpen(open), []);

  const [assistant, setAssistant] = useState<{ scene: AssistantSceneContext; label: string } | null>(null);
  const [assistantClosing, setAssistantClosing] = useState(false);
  const assistantTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const closeAssistant = () => {
    setAssistantClosing(true);
    if (assistantTimerRef.current) clearTimeout(assistantTimerRef.current);
    assistantTimerRef.current = setTimeout(() => {
      assistantTimerRef.current = null;
      setAssistant(null);
      markPageAssistantOpen(false);
      setAssistantClosing(false);
    }, 300);
  };
  const openAssistant = (scene: AssistantSceneContext, label: string) => {
    if (assistantTimerRef.current) {
      clearTimeout(assistantTimerRef.current);
      assistantTimerRef.current = null;
    }
    setAssistantClosing(false);
    setAssistant({ scene, label });
    markPageAssistantOpen(true);
  };
  useEffect(() => () => markPageAssistantOpen(false), []);

  const invalidateAll = useCallback(() => {
    qc.invalidateQueries({ queryKey: ["bank-course", cid] });
    qc.invalidateQueries({ queryKey: ["bank-courses"] });
    qc.invalidateQueries({ queryKey: ["banks"] });
    qc.invalidateQueries({ queryKey: ["bank-course-wrong", cid] });
  }, [qc, cid]);

  const handleQuestionUpdated = useCallback(
    (updatedQ: BankQuestion, updatedRes?: BankAttemptResult | null) => {
      const q = updatedQ as BankQuestion & Partial<BankWrongQuestion>;
      setRound((prev) =>
        prev
          ? {
              ...prev,
              questions: prev.questions.map((item) =>
                item.id === updatedQ.id
                  ? { ...updatedQ, bank_name: updatedQ.bank_name || item.bank_name }
                  : item,
              ),
            }
          : prev,
      );
      if (updatedRes) {
        setResults((prev) => ({ ...prev, [updatedQ.id]: updatedRes }));
      } else {
        setResults((prev) => {
          const old = prev[updatedQ.id];
          if (!old) return prev;
          return {
            ...prev,
            [updatedQ.id]: {
              ...old,
              answer: q.answer ?? old.answer,
              correct_answer:
                q.answer_raw ||
                (q.qtype === "judge"
                  ? q.answer === "A"
                    ? "正确"
                    : "错误"
                  : (q.answer ?? old.answer).replace(/,/g, "、")),
              answer_raw: q.answer_raw ?? old.answer_raw,
              explanation: q.explanation ?? old.explanation,
            },
          };
        });
      }
      invalidateAll();
      setToastMsg(
        updatedRes?.passed
          ? "题目已修正！作答已重新校准为「回答正确」，自动移出错题池"
          : "题目内容与选项已成功更新！",
      );
    },
    [invalidateAll],
  );

  const chapters = course?.chapters ?? [];
  const standaloneBanks = useMemo(
    () => (allBanks ?? []).filter((b) => !b.bank_course_id),
    [allBanks],
  );

  // 有效选中的章节 ID（默认全选）
  const activeChapterIds = useMemo(() => {
    const allIds = chapters.map((ch) => ch.id);
    if (selectedIds === null) return allIds;
    const valid = new Set(allIds);
    return selectedIds.filter((id) => valid.has(id));
  }, [chapters, selectedIds]);

  const selectedQuestionTotal = useMemo(() => {
    const set = new Set(activeChapterIds);
    return chapters
      .filter((ch) => set.has(ch.id))
      .reduce((acc, ch) => acc + (ch.stats.question_count || ch.question_count || 0), 0);
  }, [chapters, activeChapterIds]);

  const reorder = useMutation({
    mutationFn: (bankIds: string[]) => api.banks.reorderCourse(cid, bankIds),
    onSuccess: () => {
      invalidateAll();
      setReorderingChapters(false);
      setToastMsg("✅ 章节顺序已保存");
    },
    onError: (e) => setToastMsg(`❌ ${(e as Error).message}`),
  });

  const createBlankBank = useMutation({
    mutationFn: (name: string) => api.banks.create({ name, bank_course_id: cid }),
    onSuccess: (created) => {
      setNewBlankOpen(false);
      setNewBlankName("");
      setNewBlankErr("");
      invalidateAll();
      setToastMsg(`✅ 已新建空白章节「${created.name}」`);
      navigate(`/bank/${created.id}`);
    },
    onError: (e) => setNewBlankErr((e as Error).message || "创建失败"),
  });

  const renameBank = useMutation({
    mutationFn: ({ id, name }: { id: string; name: string }) => api.banks.rename(id, name),
    onSuccess: () => {
      setRenameTarget(null);
      invalidateAll();
      setToastMsg("✅ 章节已重命名");
    },
    onError: (e) => setToastMsg(`❌ ${(e as Error).message}`),
  });

  const moveBank = useMutation({
    mutationFn: ({ id, bankCourseId }: { id: string; bankCourseId: string }) =>
      api.banks.update(id, { bank_course_id: bankCourseId }),
    onSuccess: (updated) => {
      setMoveTarget(null);
      invalidateAll();
      setToastMsg(
        updated.bank_course_id === cid
          ? "✅ 已移入本课程"
          : updated.bank_course_id
          ? `✅ 已移至「${updated.bank_course_name || "其他课程"}」`
          : "✅ 已移出为独立题库",
      );
    },
    onError: (e) => setToastMsg(`❌ ${(e as Error).message}`),
  });

  const removeBank = useMutation({
    mutationFn: (id: string) => api.banks.remove(id),
    onSuccess: () => {
      setDeleteBankTarget(null);
      invalidateAll();
      setToastMsg("✅ 已删除章节题库");
    },
    onError: (e) => {
      setDeleteBankTarget(null);
      setToastMsg(`❌ ${(e as Error).message}`);
    },
  });

  const start = useMutation({
    mutationFn: (payload: { mode: BankRoundMode; size?: number; durationSec?: number }) => {
      const bankIds =
        activeChapterIds.length > 0 && activeChapterIds.length < chapters.length
          ? activeChapterIds
          : undefined;
      return api.banks.courseRound(cid, payload.mode, payload.size ?? size, bankIds);
    },
    onSuccess: (r, payload) => {
      setStartError("");
      invalidateAll();
      if (r.mode === "recite") {
        setReciteRound(r);
        return;
      }
      if (r.mode === "exam") {
        clearExamDraft(examScope);
        setExamDraft(null);
        setExamState({
          round: r,
          durationSec: payload.durationSec ?? Math.max(60, r.questions.length * 60),
          shuffle,
          initialDraft: null,
        });
        return;
      }
      setRound(r);
      setIdx(0);
      setResults({});
      const initAi: Record<string, string> = {};
      for (const q of r.questions) {
        if (q.ai_explanation) initAi[q.id] = q.ai_explanation;
      }
      setAiExplains(initAi);
    },
    onError: (e) => setStartError((e as Error).message),
  });

  useEffect(() => {
    if (!round || round.bank_id !== `course:${cid}`) return;
    const nextDraft: CourseDrillDraft = { round, idx, results, aiExplains };
    saveCourseDraft(cid, nextDraft);
    setDraft(nextDraft);
  }, [cid, round, idx, results, aiExplains]);

  // 路由复用组件切换 courseId 时，重载新课程的刷题/模考草稿与状态
  useEffect(() => {
    if (prevCidRef.current === cid) return;
    prevCidRef.current = cid;
    const nextScope = examScopeOf(cid);
    const nextDraft = cid ? loadCourseDraft(cid) : null;
    const nextFinished = !!nextDraft && nextDraft.idx >= nextDraft.round.questions.length;
    setDraft(nextDraft);
    setRound(nextFinished ? nextDraft!.round : null);
    setIdx(nextFinished ? nextDraft!.idx : 0);
    setResults(nextFinished ? { ...nextDraft!.results } : {});
    const out: Record<string, string> = { ...(nextDraft?.aiExplains ?? {}) };
    if (nextDraft?.round?.questions) {
      for (const q of nextDraft.round.questions) {
        if (q.ai_explanation && !out[q.id]) out[q.id] = q.ai_explanation;
      }
    }
    setAiExplains(out);
    setExamDraft(cid ? loadExamDraft(nextScope) : null);
    setShuffleState(getShuffleEnabled(nextScope));
    setReciteRound(null);
    setExamState(null);
    setStartError("");
    setSelectedIds(null);
    setAssistant(null);
    setAssistantClosing(false);
    markPageAssistantOpen(false);
  }, [cid]);

  const exitRound = () => {
    if (round && round.bank_id === `course:${cid}`) {
      const latest: CourseDrillDraft = { round, idx, results, aiExplains };
      saveCourseDraft(cid, latest);
      setDraft(latest);
    } else if (cid) {
      setDraft(loadCourseDraft(cid));
    }
    setRound(null);
  };

  const discardRound = () => {
    setDraft(null);
    saveCourseDraft(cid, null);
    setRound(null);
    setAiExplains({});
  };

  const questions = round?.questions ?? [];
  const current = questions[idx];
  const speedMode = round?.mode === "speed";
  const currentAnswered = !!current && !!results[current.id];
  const speedPausedByOverlay = overlayOpen || !!assistant;

  useEffect(() => {
    if (speedMode && current && currentAnswered && speedDelay > 0) {
      setSpeedRemaining(speedDelay);
      setSpeedCancelled(false);
      setSpeedPaused(false);
    } else {
      setSpeedRemaining(null);
      setSpeedCancelled(false);
      setSpeedPaused(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [speedMode, current?.id, currentAnswered, speedDelay]);

  useEffect(() => {
    if (!speedMode || !current || !currentAnswered || speedCancelled) return;
    if (speedRemaining == null || speedPaused || speedPausedByOverlay) return;
    if (speedRemaining <= 0) {
      setSpeedRemaining(null);
      setIdx((i) => i + 1);
      return;
    }
    const t = setTimeout(() => setSpeedRemaining((r) => (r == null ? null : r - 1)), 1000);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [speedMode, current?.id, currentAnswered, speedCancelled, speedRemaining, speedPaused, speedPausedByOverlay]);

  const fetchCourseImages = useCallback(
    (ids: string[]) => api.banks.courseQuestionImages(cid, ids),
    [cid],
  );
  const fetchCourseAllAnswers = useCallback(
    () => api.banks.courseWrong(cid, "all"),
    [cid],
  );

  const displayChapters = useMemo(() => {
    if (!reorderingChapters) return chapters;
    const byId = new Map(chapters.map((ch) => [ch.id, ch]));
    const seen = new Set<string>();
    const out: Bank[] = [];
    for (const id of draftChapterIds) {
      const ch = byId.get(id);
      if (ch && !seen.has(id)) {
        seen.add(id);
        out.push(ch);
      }
    }
    for (const ch of chapters) {
      if (!seen.has(ch.id)) out.push(ch);
    }
    return out;
  }, [reorderingChapters, chapters, draftChapterIds]);

  const enterChapterReorder = () => {
    setDraftChapterIds(chapters.map((ch) => ch.id));
    setReorderingChapters(true);
  };

  const moveChapterOrder = (index: number, delta: -1 | 1) => {
    setDraftChapterIds((prev) => {
      const nextIdx = index + delta;
      if (nextIdx < 0 || nextIdx >= prev.length) return prev;
      const copy = [...prev];
      [copy[index], copy[nextIdx]] = [copy[nextIdx], copy[index]];
      return copy;
    });
  };

  if (isLoading) {
    return (
      <div className="flex justify-center p-16">
        <Spinner />
      </div>
    );
  }
  if (!course) {
    return (
      <div className="mx-auto max-w-5xl p-8">
        <ErrorText>{error ? (error as Error).message : "题库课程不存在"}</ErrorText>
        <Button variant="secondary" className="mt-3" onClick={() => navigate("/bank")}>
          ← 返回题库列表
        </Button>
      </div>
    );
  }

  // 给共用组件提供课程级伪 Bank 对象
  const syntheticBank: Bank = {
    id: examScope,
    name: course.name,
    source_file: "",
    question_count: course.stats.question_count,
    ai_prompt: "",
    created_at: course.created_at,
    stats: course.stats,
  };

  if (reciteRound) {
    return (
      <BankReciteView
        bank={syntheticBank}
        round={reciteRound}
        shuffle={shuffle}
        fontSize={drillFontSize}
        onExit={() => {
          setReciteRound(null);
          invalidateAll();
        }}
      />
    );
  }

  if (examState) {
    return (
      <BankExamView
        key={`${examScope}:${examState.round.questions[0]?.id ?? ""}:${examState.round.questions.length}:${examState.durationSec}:${examState.initialDraft?.savedAt ?? "new"}`}
        bank={syntheticBank}
        round={examState.round}
        durationSec={examState.durationSec}
        shuffle={examState.shuffle}
        initialDraft={examState.initialDraft}
        draftScopeId={examScope}
        fetchQuestionImages={fetchCourseImages}
        fetchAllAnswers={fetchCourseAllAnswers}
        extraInvalidateKeys={[
          ["bank-course", cid],
          ["bank-courses"],
          ["bank-course-wrong", cid],
        ]}
        fontSize={drillFontSize}
        onFontSizeChange={setDrillFontSize}
        onExit={() => {
          setExamState(null);
          setExamDraft(loadExamDraft(examScope));
          invalidateAll();
        }}
        onRetake={() => {
          const durationSec = examState.durationSec;
          setExamState(null);
          setExamDraft(null);
          start.mutate({
            mode: "exam",
            size: Math.max(1, examState.round.questions.length),
            durationSec,
          });
        }}
      />
    );
  }

  // 全课轮末小结
  if (round && idx >= questions.length && questions.length > 0) {
    const roundCorrect = questions.filter((q) => results[q.id]?.passed).length;
    const roundWrong = questions.filter((q) => results[q.id] && !results[q.id].passed);
    return (
      <div className="mx-auto max-w-5xl p-8">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">
            {roundModeLabel(round.mode)} · 小结
          </h1>
          <FontSizeControl value={drillFontSize} onChange={setDrillFontSize} defaultValue={15} label="字号" />
        </div>
        <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
          本轮 {questions.length} 题，答对 <span className="font-bold text-green-600 dark:text-green-400">{roundCorrect}</span> 题，
          答错 <span className="font-bold text-red-600 dark:text-red-400">{roundWrong.length}</span> 题。
        </p>
        {roundWrong.length > 0 && (
          <div
            className="mt-4 space-y-3 drill-content-root"
            style={{ "--drill-font-size": `${drillFontSize}px` } as React.CSSProperties}
          >
            <h2 className="text-sm font-semibold text-gray-700 dark:text-gray-300">本轮错题（已自动入池）</h2>
            {roundWrong.map((q) => (
              <WrongQuestionItem
                key={q.id}
                question={q}
                result={results[q.id]}
                initialAiExplain={aiExplains[q.id] || q.ai_explanation}
                bankId={q.bank_id || examScope}
                shuffle={shuffle}
                onAiExplained={(text) => setAiExplains((prev) => ({ ...prev, [q.id]: text }))}
                onQuestionUpdated={handleQuestionUpdated}
                onMarked={(qId, updated) => {
                  setRound((prev) =>
                    prev
                      ? {
                          ...prev,
                          questions: prev.questions.map((item) =>
                            item.id === qId
                              ? {
                                  ...item,
                                  is_favorite: updated.is_favorite,
                                  is_key: updated.is_key,
                                  is_slain: updated.is_slain,
                                  mastered: updated.mastered,
                                }
                              : item,
                          ),
                        }
                      : prev,
                  );
                  invalidateAll();
                }}
                onRegraded={(qId, r) => {
                  setResults((prev) => ({ ...prev, [qId]: r }));
                  invalidateAll();
                }}
              />
            ))}
          </div>
        )}
        <Toast message={toastMsg} onDone={() => setToastMsg("")} />
        <div className="mt-6 flex flex-wrap items-center gap-2">
          <Button
            disabled={start.isPending}
            onClick={() => start.mutate({ mode: round.mode })}
          >
            {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null}
            再来一轮
          </Button>
          <Button variant="secondary" onClick={discardRound}>
            返回课程
          </Button>
          {startError && <ErrorText>{startError}</ErrorText>}
        </div>
      </div>
    );
  }

  // 全课轮中作答
  if (round && current) {
    return (
      <div className="mx-auto max-w-5xl p-8">
        <div className="mb-3 flex items-center gap-2">
          <Button variant="secondary" onClick={exitRound}>
            ← 退出本轮
          </Button>
          <h1 className="min-w-0 flex-1 truncate text-base font-bold text-gray-900 dark:text-gray-100">
            {roundModeLabel(round.mode)} · {course.name}
          </h1>
          <FontSizeControl value={drillFontSize} onChange={setDrillFontSize} defaultValue={15} label="字号" />
          <span className="shrink-0 text-xs text-gray-400 dark:text-gray-500">
            {idx + 1} / {questions.length}
          </span>
        </div>
        <div className="mb-4 h-1.5 w-full overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800">
          <div
            className="h-full rounded-full bg-brand-500 transition-all"
            style={{ width: `${((idx + (results[current.id] ? 1 : 0)) / questions.length) * 100}%` }}
          />
        </div>
        <div className="drill-content-root" style={{ "--drill-font-size": `${drillFontSize}px` } as React.CSSProperties}>
          <BankQuestionCard
            key={current.id}
            question={current}
            initialAiExplain={aiExplains[current.id] || current.ai_explanation}
            initialResult={results[current.id] ?? null}
            bankId={current.bank_id || examScope}
            shuffle={shuffle}
            shortcutsDisabled={!!assistant}
            onOverlayOpenChange={handleOverlayChange}
            onMarked={(updated) => {
              setRound((prev) =>
                prev
                  ? {
                      ...prev,
                      questions: prev.questions.map((item) =>
                        item.id === current.id
                          ? {
                              ...item,
                              is_favorite: updated.is_favorite,
                              is_key: updated.is_key,
                              is_slain: updated.is_slain,
                              mastered: updated.mastered,
                            }
                          : item,
                      ),
                    }
                  : prev,
              );
              invalidateAll();
            }}
            onRevoked={(qId) => {
              setResults((prev) => {
                const next = { ...prev };
                delete next[qId];
                return next;
              });
              invalidateAll();
            }}
            onAiExplained={(text) => setAiExplains((prev) => ({ ...prev, [current.id]: text }))}
            onAnswered={(_r) => {
              setResults((prev) => ({ ...prev, [current.id]: _r }));
              invalidateAll();
            }}
            onQuestionUpdated={handleQuestionUpdated}
            onNext={() => setIdx((i) => i + 1)}
            onAskAssistant={(userAnswer, judgeStatus) =>
              openAssistant(
                {
                  kind: "bank",
                  bank_question_id: current.id,
                  user_answer: userAnswer.join(",") || undefined,
                  judge_status: judgeStatus,
                },
                `📑 ${current.bank_name ? `${current.bank_name} · ` : ""}第 ${current.seq} 题`,
              )
            }
          />
        </div>
        {speedMode && currentAnswered && (
          <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-brand-200 bg-brand-50/60 px-3 py-2 text-xs text-brand-800 dark:border-brand-800 dark:bg-brand-950/30 dark:text-brand-300">
            {speedCancelled ? (
              <span>⏹ 已取消自动下一题。</span>
            ) : speedPausedByOverlay ? (
              <span>⏸ 浮层打开中，已暂停自动跳题。</span>
            ) : speedPaused ? (
              <span>⏸ 已手动暂停：剩余 {speedRemaining ?? 0} 秒。</span>
            ) : (
              <span>⚡ {speedRemaining ?? 0} 秒后自动{idx < questions.length - 1 ? "下一题" : "看小结"}…</span>
            )}
            {!speedCancelled && !speedPausedByOverlay && (
              <button
                type="button"
                onClick={() => setSpeedPaused((p) => !p)}
                className="rounded border border-brand-300 bg-white px-2 py-0.5 text-[11px] text-brand-700 dark:border-brand-700 dark:bg-gray-900 dark:text-brand-300"
              >
                {speedPaused ? "▶ 继续" : "⏸ 暂停"}
              </button>
            )}
            {!speedCancelled && (
              <button
                type="button"
                onClick={() => {
                  setSpeedCancelled(true);
                  setSpeedRemaining(null);
                }}
                className="rounded border border-gray-300 bg-white px-2 py-0.5 text-[11px] text-gray-600 dark:border-gray-600 dark:bg-gray-900 dark:text-gray-300"
              >
                ✕ 取消
              </button>
            )}
          </div>
        )}
        <div className="mt-4 flex justify-end">
          <Button disabled={!results[current.id]} onClick={() => setIdx(idx + 1)}>
            {idx < questions.length - 1 ? "下一题 →" : "查看小结"}
          </Button>
        </div>
        {assistant && (
          <AssistantPanel
            open
            closing={assistantClosing}
            contextType="bank_question"
            contextId={assistant.scene.bank_question_id ?? ""}
            contextLabel={assistant.label}
            scene={assistant.scene}
            onClose={closeAssistant}
          />
        )}
      </div>
    );
  }

  const s = course.stats;
  const newCount = s.new_count ?? Math.max(0, s.question_count - s.answered);
  const examSizeVal =
    examCfg.sizeMode === "custom" ? parseInt(examCfg.sizeCustom, 10) : Number(examCfg.sizeMode);
  const examSizeValid = Number.isFinite(examSizeVal) && examSizeVal >= 1 && examSizeVal <= 500;
  const examMinutesVal =
    examCfg.durationMode === "auto"
      ? 0
      : examCfg.durationMode === "custom"
      ? parseInt(examCfg.durationCustom, 10)
      : Number(examCfg.durationMode);
  const examMinutesValid =
    examCfg.durationMode === "auto" ||
    (Number.isFinite(examMinutesVal) && examMinutesVal >= 1 && examMinutesVal <= 600);
  const examDurationSecComputed =
    examMinutesVal > 0 ? examMinutesVal * 60 : Math.max(1, examSizeVal || 50) * 60;

  return (
    <div className="mx-auto max-w-5xl p-8">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Link to="/bank" className="text-xs text-gray-400 hover:text-gray-600 dark:text-gray-500 dark:hover:text-gray-300">
          ← 题库列表
        </Link>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            className="text-xs"
            onClick={() => {
              setNewBlankName("");
              setNewBlankErr("");
              setNewBlankOpen(true);
            }}
          >
            ✍️ 新建空白章节
          </Button>
          <Button variant="secondary" className="text-xs" onClick={() => setImportOpen(true)}>
            📥 导入章节
          </Button>
          <Button variant="secondary" className="text-xs" onClick={() => setPasteOpen(true)}>
            📋 粘贴切题
          </Button>
          <Button variant="secondary" className="text-xs" onClick={() => setPullInOpen(true)}>
            ➕ 移入已有题库
          </Button>
          <DropdownMenu
            label="⋯"
            title="课程操作"
            triggerClassName="inline-flex h-8 w-8 items-center justify-center rounded-lg text-lg leading-none text-gray-500 hover:bg-gray-100 dark:text-gray-400 dark:hover:bg-gray-800 transition"
            items={[
              { label: "编辑课程信息", icon: "✏️", onSelect: () => setEditCourseOpen(true) },
              { label: "删除题库课程", icon: "🗑️", danger: true, onSelect: () => setDeleteCourseOpen(true) },
            ]}
          />
        </div>
      </div>

      <h1 className="mt-2 text-2xl font-bold text-gray-900 dark:text-gray-100">
        📚 {course.name}
      </h1>
      <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-gray-500 dark:text-gray-400">
        {course.description && <span>{course.description}</span>}
        {course.linked_course_id && course.linked_course_title && (
          <Link
            to={`/courses/${course.linked_course_id}`}
            className="inline-flex items-center gap-1 rounded-full border border-brand-200 bg-brand-50 px-2 py-0.5 text-brand-700 hover:underline dark:border-brand-800 dark:bg-brand-950/40 dark:text-brand-300"
          >
            🎓 关联学习课程：{course.linked_course_title}
          </Link>
        )}
      </div>

      {/* 5 格汇总统计卡 */}
      <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-5">
        <CourseStatCard label="章节数" value={String(course.chapter_count)} />
        <CourseStatCard label="全课总题数" value={String(s.question_count)} />
        <CourseStatCard label="未做新题" value={String(newCount)} tone={newCount > 0 ? "brand" : undefined} />
        <CourseStatCard label="累计正确率" value={`${s.accuracy}%`} />
        <CourseStatCard label="错题池" value={String(s.wrong_count)} tone={s.wrong_count > 0 ? "red" : undefined} />
      </div>

      {/* Tab 切换 */}
      <div className="mt-6 flex items-center justify-between gap-2 border-b border-gray-200 dark:border-gray-700">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setTab("chapters")}
            className={`border-b-2 px-3 py-2 text-sm font-medium transition ${
              tab === "chapters"
                ? "border-brand-600 text-brand-700 dark:border-brand-400 dark:text-brand-300"
                : "border-transparent text-gray-500 hover:text-gray-700 dark:text-gray-400 dark:hover:text-gray-200"
            }`}
          >
            📑 章节列表（{chapters.length}）
          </button>
          <button
            type="button"
            onClick={() => {
              setReorderingChapters(false);
              setTab("drill");
            }}
            className={`border-b-2 px-3 py-2 text-sm font-medium transition ${
              tab === "drill"
                ? "border-brand-600 text-brand-700 dark:border-brand-400 dark:text-brand-300"
                : "border-transparent text-gray-500 hover:text-gray-700 dark:text-gray-400 dark:hover:text-gray-200"
            }`}
          >
            🚀 全课综合刷题
          </button>
        </div>
        {tab === "chapters" && chapters.length >= 2 && (
          <div className="flex items-center gap-2 pb-1">
            {reorderingChapters ? (
              <>
                <Button
                  variant="secondary"
                  className="text-xs"
                  disabled={reorder.isPending}
                  onClick={() => setReorderingChapters(false)}
                >
                  取消
                </Button>
                <Button
                  className="text-xs"
                  disabled={reorder.isPending}
                  onClick={() => reorder.mutate(draftChapterIds)}
                >
                  {reorder.isPending ? <Spinner className="h-3.5 w-3.5" /> : "✓ 完成"}
                </Button>
              </>
            ) : (
              <Button variant="secondary" className="text-xs" onClick={enterChapterReorder}>
                ↕ 调整顺序
              </Button>
            )}
          </div>
        )}
      </div>

      {tab === "chapters" ? (
        <div className="mt-4 space-y-2.5">
          {chapters.length === 0 ? (
            <EmptyState
              icon="📑"
              title="这门题库课程还没有章节"
              hint="点击上方「📥 导入章节」、「📋 粘贴切题」或「➕ 移入已有题库」来添加章节。"
              action={
                <Button className="mt-3" onClick={() => setImportOpen(true)}>
                  📥 导入第一章
                </Button>
              }
            />
          ) : (
            displayChapters.map((ch, idx) => (
              <div
                key={ch.id}
                className={`flex flex-wrap items-center justify-between gap-3 rounded-xl border border-gray-200 bg-white p-4 transition dark:border-gray-700 dark:bg-gray-900 ${
                  reorderingChapters ? "" : "hover:border-brand-300 dark:hover:border-brand-700"
                }`}
              >
                <div className="flex min-w-0 flex-1 items-center gap-3">
                  <span className="w-6 shrink-0 text-center text-xs font-bold tabular-nums text-gray-400">
                    {idx + 1}
                  </span>
                  <div className="min-w-0 flex-1">
                    {reorderingChapters ? (
                      <span className="block truncate text-sm font-semibold text-gray-900 dark:text-gray-100">
                        {ch.name}
                      </span>
                    ) : (
                      <Link
                        to={`/bank/${ch.id}`}
                        className="block truncate text-sm font-semibold text-gray-900 hover:text-brand-600 dark:text-gray-100 dark:hover:text-brand-400"
                      >
                        {ch.name}
                      </Link>
                    )}
                    <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-xs">
                      <Badge>{ch.stats.question_count} 题</Badge>
                      <Badge color={ch.stats.answered > 0 ? "blue" : "gray"}>
                        已答 {ch.stats.answered}
                      </Badge>
                      {ch.stats.attempts > 0 && (
                        <Badge color="green">正确率 {ch.stats.accuracy}%</Badge>
                      )}
                      {ch.stats.wrong_count > 0 && (
                        <Badge color="red">错题 {ch.stats.wrong_count}</Badge>
                      )}
                    </div>
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  {reorderingChapters ? (
                    <div className="flex items-center gap-1">
                      <button
                        type="button"
                        disabled={idx === 0 || reorder.isPending}
                        onClick={() => moveChapterOrder(idx, -1)}
                        className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-200 bg-white text-xs text-gray-600 transition hover:border-brand-400 hover:text-brand-600 disabled:opacity-30 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                        title="上移"
                        aria-label="上移"
                      >
                        ↑
                      </button>
                      <button
                        type="button"
                        disabled={idx === displayChapters.length - 1 || reorder.isPending}
                        onClick={() => moveChapterOrder(idx, 1)}
                        className="inline-flex h-7 w-7 items-center justify-center rounded-md border border-gray-200 bg-white text-xs text-gray-600 transition hover:border-brand-400 hover:text-brand-600 disabled:opacity-30 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                        title="下移"
                        aria-label="下移"
                      >
                        ↓
                      </button>
                    </div>
                  ) : (
                    <>
                      <Link to={`/bank/${ch.id}`}>
                        <Button variant="secondary" className="text-xs">
                          刷本章 →
                        </Button>
                      </Link>
                      <DropdownMenu
                        label="⋯"
                        title="章节操作"
                        triggerClassName="inline-flex h-8 w-8 items-center justify-center rounded-lg text-lg leading-none text-gray-500 hover:bg-gray-100 dark:text-gray-400 dark:hover:bg-gray-800 transition"
                        items={[
                          {
                            label: "重命名",
                            icon: "✏️",
                            onSelect: () => {
                              setRenameTarget(ch);
                              setRenameValue(ch.name);
                            },
                          },
                          { label: "AI 提示词", icon: "⚙️", onSelect: () => setPromptTarget(ch) },
                          { label: "替换表格", icon: "🔄", onSelect: () => setReplaceTarget(ch) },
                          { label: "移出课程 / 移至其他课程", icon: "📦", onSelect: () => setMoveTarget(ch) },
                          {
                            label: "删除章节",
                            icon: "🗑️",
                            danger: true,
                            onSelect: () => setDeleteBankTarget(ch),
                          },
                        ]}
                      />
                    </>
                  )}
                </div>
              </div>
            ))
          )}
        </div>
      ) : (
        <div className="mt-4 space-y-4">
          {chapters.length === 0 ? (
            <EmptyState
              icon="🚀"
              title="请先添加至少一个章节题库"
              hint="添加章节后即可在此跨章节综合刷题、重刷错题或组织模考。"
            />
          ) : (
            <>
              {/* 章节范围多选条 */}
              <div className="rounded-xl border border-gray-200 bg-white p-3 dark:border-gray-700 dark:bg-gray-900">
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span className="font-semibold text-gray-700 dark:text-gray-300">
                    抽题章节范围（已选 {activeChapterIds.length} / {chapters.length} 章，共 {selectedQuestionTotal} 题）
                  </span>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      className="text-brand-600 hover:underline dark:text-brand-400"
                      onClick={() => setSelectedIds(null)}
                    >
                      全选
                    </button>
                    <button
                      type="button"
                      className="text-gray-500 hover:underline dark:text-gray-400"
                      onClick={() => setSelectedIds([])}
                    >
                      清空
                    </button>
                  </div>
                </div>
                <div className="mt-2 flex flex-wrap gap-1.5">
                  {chapters.map((ch, i) => {
                    const checked = activeChapterIds.includes(ch.id);
                    return (
                      <button
                        key={ch.id}
                        type="button"
                        onClick={() => {
                          const cur = new Set(activeChapterIds);
                          if (cur.has(ch.id)) cur.delete(ch.id);
                          else cur.add(ch.id);
                          setSelectedIds(Array.from(cur));
                        }}
                        className={`rounded-full border px-2.5 py-1 text-xs transition ${
                          checked
                            ? "border-brand-400 bg-brand-50 font-medium text-brand-700 dark:border-brand-600 dark:bg-brand-950/40 dark:text-brand-300"
                            : "border-gray-200 bg-white text-gray-500 hover:border-gray-300 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-400"
                        }`}
                      >
                        {checked ? "✓ " : ""}{i + 1}. {ch.name} ({ch.stats.question_count})
                      </button>
                    );
                  })}
                </div>
              </div>

              {draft && !draftFinished && (
                <div className="rounded-xl border border-brand-200 bg-brand-50/60 p-4 dark:border-brand-800 dark:bg-brand-900/20">
                  <div className="flex flex-wrap items-center gap-3">
                    <div className="flex-1 text-xs">
                      <div className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        ↩ 上次全课刷到第 {Math.min(draft.idx + 1, draft.round.questions.length)} / {draft.round.questions.length} 题
                      </div>
                    </div>
                    <Button
                      onClick={() => {
                        setRound(draft.round);
                        setIdx(draft.idx);
                        setResults({ ...draft.results });
                        if (draft.aiExplains) setAiExplains({ ...draft.aiExplains });
                      }}
                    >
                      继续刷题 →
                    </Button>
                  </div>
                </div>
              )}

              {examDraft && (
                <div className="rounded-xl border border-indigo-200 bg-indigo-50/60 p-4 dark:border-indigo-800 dark:bg-indigo-950/20">
                  <div className="flex flex-wrap items-center gap-3">
                    <div className="flex-1">
                      <div className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        📝 继续上次全课模考
                      </div>
                      <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                        已答 {Object.values(examDraft.answers).filter((a) => a && a.length > 0).length} / {examDraft.round.questions.length} 题 · 剩余 {clockText(examDraft.remaining)}
                      </p>
                    </div>
                    <Button
                      variant="secondary"
                      onClick={() => {
                        clearExamDraft(examScope);
                        setExamDraft(null);
                      }}
                    >
                      放弃草稿
                    </Button>
                    <Button
                      onClick={() =>
                        setExamState({
                          round: examDraft.round,
                          durationSec: examDraft.durationSec,
                          shuffle: examDraft.shuffle,
                          initialDraft: examDraft,
                        })
                      }
                    >
                      继续模考 →
                    </Button>
                  </div>
                </div>
              )}

              {/* 选项乱序开关 */}
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-gray-200 bg-white px-3 py-2 dark:border-gray-700 dark:bg-gray-900">
                <label className="inline-flex cursor-pointer select-none items-center gap-2 text-xs font-medium text-gray-700 dark:text-gray-300">
                  <input
                    type="checkbox"
                    checked={shuffle}
                    onChange={(e) => {
                      setShuffleState(e.target.checked);
                      setShuffleEnabled(examScope, e.target.checked);
                    }}
                    className="rounded text-brand-600 focus:ring-brand-500"
                  />
                  <span>🔀 选项乱序（仅单选 / 多选）</span>
                </label>
                <FontSizeControl value={drillFontSize} onChange={setDrillFontSize} defaultValue={15} label="字号" />
              </div>

              {/* 模式选择 */}
              <div className="space-y-3">
                <div className="flex flex-wrap items-center gap-3 rounded-xl border border-brand-200/80 bg-brand-50/20 p-4 dark:border-brand-900/60 dark:bg-brand-950/20">
                  <div className="flex-1">
                    <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">🆕 全课做新题</h2>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      跨所选章节抽取未作答的新题，按内容指纹严格去重。
                    </p>
                  </div>
                  <Select value={size} onChange={(e) => setSize(Number(e.target.value))} className="!w-28">
                    {SIZES.map((n) => (
                      <option key={n} value={n}>每轮 {n} 题</option>
                    ))}
                  </Select>
                  <Button
                    disabled={start.isPending || activeChapterIds.length === 0 || newCount === 0}
                    onClick={() => start.mutate({ mode: "new" })}
                  >
                    开始做新题
                  </Button>
                </div>

                <div className="flex flex-wrap items-center gap-3 rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-900">
                  <div className="flex-1">
                    <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">🎯 全课综合做题</h2>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      从所选章节全部题目中随机抽取复习。
                    </p>
                  </div>
                  <Select value={size} onChange={(e) => setSize(Number(e.target.value))} className="!w-28">
                    {SIZES.map((n) => (
                      <option key={n} value={n}>每轮 {n} 题</option>
                    ))}
                  </Select>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || activeChapterIds.length === 0 || selectedQuestionTotal === 0}
                    onClick={() => start.mutate({ mode: "all" })}
                  >
                    开始做题
                  </Button>
                </div>

                <div className="flex flex-wrap items-center gap-3 rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-900">
                  <div className="flex-1">
                    <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">📕 全课错题重刷</h2>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      汇总所选章节错题（当前全课错题池 {s.wrong_count} 题）。
                    </p>
                  </div>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || activeChapterIds.length === 0 || (s.today_wrong_count ?? s.wrong_count ?? 0) === 0}
                    title={(s.today_wrong_count ?? s.wrong_count ?? 0) === 0 ? "今日暂无错题" : undefined}
                    onClick={() => start.mutate({ mode: "today_wrong" })}
                  >
                    {(s.today_wrong_count ?? s.wrong_count ?? 0) === 0 ? "今日无错题" : "今日错题"}
                  </Button>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || activeChapterIds.length === 0 || s.wrong_count === 0}
                    onClick={() => start.mutate({ mode: "wrong" })}
                  >
                    重刷错题
                  </Button>
                </div>

                <div className="flex flex-wrap items-center gap-3 rounded-xl border border-amber-200 bg-amber-50/30 p-4 dark:border-amber-900/60 dark:bg-amber-950/10">
                  <div className="flex-1">
                    <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">⚡ 全课速刷 / 📖 背题 / ✍️ 主观题</h2>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      快速过题、直接看解析，或专项自评主观题。
                    </p>
                  </div>
                  <Select
                    value={speedDelay}
                    onChange={(e) => {
                      const v = Math.max(1, Math.min(10, Number(e.target.value)));
                      setSpeedDelayState(v);
                      setSpeedDelay(v);
                    }}
                    className="!w-32"
                  >
                    {[1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map((n) => (
                      <option key={n} value={n}>{n} 秒自动下一题</option>
                    ))}
                  </Select>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || activeChapterIds.length === 0 || selectedQuestionTotal === 0}
                    onClick={() => start.mutate({ mode: "speed" })}
                  >
                    速刷
                  </Button>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || activeChapterIds.length === 0 || selectedQuestionTotal === 0}
                    onClick={() =>
                      start.mutate({
                        mode: "recite",
                        size: Math.min(100, Math.max(1, selectedQuestionTotal)),
                      })
                    }
                  >
                    背题
                  </Button>
                  {(s.by_type?.essay?.total ?? 0) > 0 && (
                    <Button
                      variant="secondary"
                      disabled={start.isPending || activeChapterIds.length === 0}
                      onClick={() => start.mutate({ mode: "essay" })}
                    >
                      主观题
                    </Button>
                  )}
                </div>

                <div className="flex flex-wrap items-start gap-3 rounded-xl border border-indigo-200 bg-indigo-50/30 p-4 dark:border-indigo-900/60 dark:bg-indigo-950/10">
                  <div className="min-w-[220px] flex-1">
                    <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">📝 全课模考</h2>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      跨所选章节随机组卷（1–500 题），倒计时交卷后出全课报告。
                    </p>
                    <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                      <span className="text-gray-500">题量</span>
                      <Select
                        value={examCfg.sizeMode}
                        onChange={(e) => setExamCfg((prev) => ({ ...prev, sizeMode: e.target.value }))}
                        className="!w-24 !py-1 text-xs"
                      >
                        <option value="20">20 题</option>
                        <option value="50">50 题</option>
                        <option value="100">100 题</option>
                        <option value="custom">自定义</option>
                      </Select>
                      {examCfg.sizeMode === "custom" && (
                        <Input
                          type="number"
                          min={1}
                          max={500}
                          value={examCfg.sizeCustom}
                          onChange={(e) => setExamCfg((prev) => ({ ...prev, sizeCustom: e.target.value }))}
                          className="!w-20 !py-1 text-xs"
                        />
                      )}
                      <span className="text-gray-500">时长</span>
                      <Select
                        value={examCfg.durationMode}
                        onChange={(e) => setExamCfg((prev) => ({ ...prev, durationMode: e.target.value }))}
                        className="!w-auto !py-1 text-xs"
                      >
                        <option value="auto">每题 1 分钟</option>
                        <option value="30">30 分钟</option>
                        <option value="60">60 分钟</option>
                        <option value="90">90 分钟</option>
                        <option value="120">120 分钟</option>
                        <option value="custom">自定义</option>
                      </Select>
                      {examCfg.durationMode === "custom" && (
                        <Input
                          type="number"
                          min={1}
                          max={600}
                          value={examCfg.durationCustom}
                          onChange={(e) => setExamCfg((prev) => ({ ...prev, durationCustom: e.target.value }))}
                          className="!w-20 !py-1 text-xs"
                        />
                      )}
                    </div>
                  </div>
                  <Button
                    variant="secondary"
                    disabled={
                      start.isPending ||
                      activeChapterIds.length === 0 ||
                      selectedQuestionTotal === 0 ||
                      !examSizeValid ||
                      !examMinutesValid
                    }
                    onClick={() => {
                      setExamSize(examSizeVal);
                      setExamMinutes(examMinutesVal);
                      start.mutate({
                        mode: "exam",
                        size: examSizeVal,
                        durationSec: examDurationSecComputed,
                      });
                    }}
                  >
                    开始全课模考
                  </Button>
                </div>

                {startError && <ErrorText>{startError}</ErrorText>}
              </div>

              <BankWrongPanel
                bank={syntheticBank}
                courseId={cid}
                shuffle={shuffle}
                wrongBusy={start.isPending}
                onStartWrong={() => start.mutate({ mode: "wrong" })}
                onStartTodayWrong={() => start.mutate({ mode: "today_wrong" })}
              />
            </>
          )}
        </div>
      )}

      <BankCourseFormModal
        open={editCourseOpen}
        course={course}
        onClose={() => setEditCourseOpen(false)}
      />
      <DeleteBankCourseModal
        course={deleteCourseOpen ? course : null}
        onClose={() => setDeleteCourseOpen(false)}
        onDeleted={() => navigate("/bank")}
      />
      <ImportBankModal
        open={importOpen}
        defaultBankCourseId={cid}
        onClose={() => setImportOpen(false)}
      />
      <PasteImportModal
        open={pasteOpen}
        defaultBankCourseId={cid}
        onClose={() => setPasteOpen(false)}
        onSuccess={() => invalidateAll()}
      />
      <Modal
        open={pullInOpen}
        onClose={() => setPullInOpen(false)}
        title="➕ 移入已有独立题库"
        width="max-w-md"
      >
        {standaloneBanks.length === 0 ? (
          <p className="text-xs text-gray-500 dark:text-gray-400">
            目前没有独立题库可移入。你可以直接点击「📥 导入章节」或「📋 粘贴切题」。
          </p>
        ) : (
          <div className="max-h-72 space-y-2 overflow-y-auto">
            {standaloneBanks.map((b) => (
              <div
                key={b.id}
                className="flex items-center justify-between gap-2 rounded-lg border border-gray-200 p-2.5 text-xs dark:border-gray-700"
              >
                <div className="min-w-0">
                  <div className="truncate font-medium text-gray-800 dark:text-gray-200">{b.name}</div>
                  <div className="text-[11px] text-gray-400">{b.stats.question_count} 题</div>
                </div>
                <Button
                  variant="secondary"
                  className="!py-1 text-xs shrink-0"
                  disabled={moveBank.isPending}
                  onClick={() => moveBank.mutate({ id: b.id, bankCourseId: cid })}
                >
                  移入
                </Button>
              </div>
            ))}
          </div>
        )}
        <div className="mt-4 flex justify-end">
          <Button variant="secondary" onClick={() => setPullInOpen(false)}>
            关闭
          </Button>
        </div>
      </Modal>

      <BankPromptModal
        open={!!promptTarget}
        bank={promptTarget}
        onClose={() => setPromptTarget(null)}
      />
      <Modal
        open={!!renameTarget}
        onClose={() => setRenameTarget(null)}
        title="✏️ 重命名章节"
        width="max-w-sm"
      >
        <Input
          value={renameValue}
          onChange={(e) => setRenameValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && renameValue.trim())
              renameBank.mutate({ id: renameTarget!.id, name: renameValue.trim() });
          }}
          autoFocus
        />
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="secondary" onClick={() => setRenameTarget(null)}>取消</Button>
          <Button
            disabled={!renameValue.trim() || renameBank.isPending}
            onClick={() => renameTarget && renameBank.mutate({ id: renameTarget.id, name: renameValue.trim() })}
          >
            保存
          </Button>
        </div>
      </Modal>
      <Modal
        open={!!moveTarget}
        onClose={() => setMoveTarget(null)}
        title={`📦 移动章节 · ${moveTarget?.name ?? ""}`}
        width="max-w-md"
      >
        <p className="mb-3 text-xs text-gray-500 dark:text-gray-400">
          选择目标题库课程，或选择「不归入课程」将其移出为独立题库。
        </p>
        <BankCourseSelect
          courses={allCourses ?? []}
          value={moveTarget?.bank_course_id ?? ""}
          disabled={moveBank.isPending}
          onChange={(targetCid) => moveTarget && moveBank.mutate({ id: moveTarget.id, bankCourseId: targetCid })}
        />
        <div className="mt-4 flex justify-end">
          <Button variant="secondary" onClick={() => setMoveTarget(null)}>取消</Button>
        </div>
      </Modal>
      {replaceTarget && (
        <ReplaceBankModal
          open={!!replaceTarget}
          bankId={replaceTarget.id}
          bankName={replaceTarget.name}
          currentCount={replaceTarget.question_count}
          onClose={() => setReplaceTarget(null)}
          onSuccess={() => {
            invalidateAll();
            setReplaceTarget(null);
          }}
        />
      )}
      <Modal
        open={newBlankOpen}
        title="新建空白章节"
        onClose={() => setNewBlankOpen(false)}
      >
        <p className="text-xs text-gray-500 dark:text-gray-400">
          无需上传文件或调用 AI，创建后即可直接进入章节「手动添加单题」。
        </p>
        <Input
          className="mt-3"
          placeholder="例如：第 1 章 栈与队列"
          value={newBlankName}
          onChange={(e) => {
            setNewBlankName(e.target.value);
            if (newBlankErr) setNewBlankErr("");
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && newBlankName.trim() && !createBlankBank.isPending) {
              createBlankBank.mutate(newBlankName.trim());
            }
          }}
          autoFocus
        />
        {newBlankErr && <div className="mt-2"><ErrorText>{newBlankErr}</ErrorText></div>}
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="secondary" onClick={() => setNewBlankOpen(false)}>取消</Button>
          <Button
            disabled={!newBlankName.trim() || createBlankBank.isPending}
            onClick={() => createBlankBank.mutate(newBlankName.trim())}
          >
            {createBlankBank.isPending ? "创建中…" : "创建并去加题"}
          </Button>
        </div>
      </Modal>
      <ConfirmDialog
        open={!!deleteBankTarget}
        title="删除章节题库"
        message={`确定删除「${deleteBankTarget?.name}」？题目与全部作答记录将一并清除。`}
        onConfirm={() => deleteBankTarget && removeBank.mutate(deleteBankTarget.id)}
        onCancel={() => setDeleteBankTarget(null)}
      />
      <Toast message={toastMsg} onDone={() => setToastMsg("")} />
    </div>
  );
}

function CourseStatCard({
  label,
  value,
  tone,
}: {
  label: string;
  value: string;
  tone?: "red" | "brand";
}) {
  const toneClass =
    tone === "red"
      ? "text-red-600 dark:text-red-400"
      : tone === "brand"
      ? "text-brand-600 dark:text-brand-400"
      : "text-gray-900 dark:text-gray-100";
  return (
    <div className="rounded-xl border border-gray-200 bg-white p-3 dark:border-gray-700 dark:bg-gray-900">
      <div className="text-[11px] text-gray-500 dark:text-gray-400">{label}</div>
      <div className={`mt-1 text-lg font-bold tabular-nums ${toneClass}`}>{value}</div>
    </div>
  );
}
