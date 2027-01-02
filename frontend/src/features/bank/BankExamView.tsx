// 模考模式：随机整卷 + 整卷倒计时 + 答题卡 + 交卷二次确认 → 顺序提交已答题 → 模考报告
// 交卷前绝不调用 attempt、绝不展示答案/解析；未作答题目不提交 attempt
import { useEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Badge, Button, ConfirmDialog, ErrorText, Modal, Spinner } from "../../components/ui";
import { FontSizeControl } from "../../components/FontSizeControl";
import MarkdownLite from "../../components/MarkdownLite";
import { api } from "../../lib/api";
import { getOrCreateAttemptId, clearAttemptId } from "../../lib/attemptId";
import type {
  Bank,
  BankAttemptResult,
  BankQuestion,
  BankRound,
  BankWrongQuestion,
} from "../../lib/types";
import BankMarkButtons from "./BankMarkButtons";
import BankQuestionImages from "./BankQuestionImages";
import MathText from "./MathText";
import {
  buildExamDraft,
  clearExamDraft,
  saveExamDraft,
  type ExamDraft,
} from "./bankExamDraft";
import {
  TYPE_LABEL,
  answerLetters,
  blurMouseFocusedControl,
  clockText,
  correctAnswerLabel,
  exportQuestionFor,
  formatDuration,
  isInsideModal,
  isKeyboardFocusedAction,
  isTextEditingTarget,
  orderedOptions,
} from "./bankUtils";
import { loadExamMedia, saveExamMedia } from "./bankExamMedia";

interface AnswerInfo {
  answer: string;
  answer_raw: string;
  explanation: string;
}

const EXAM_TYPE_ORDER = ["single", "multi", "judge", "essay"];

/** 作答展示拆解：客观题按逗号拆字母大写；主观题整段原文（不拆不转大写） */
function splitUserPicked(q: BankQuestion, userAnswer?: string): string[] {
  if (!userAnswer) return [];
  if (q.qtype === "essay") return [userAnswer];
  return userAnswer
    .split(",")
    .map((s) => s.trim().toUpperCase())
    .filter(Boolean);
}

export default function BankExamView({
  bank,
  round,
  durationSec,
  shuffle,
  fontSize,
  onFontSizeChange,
  initialDraft = null,
  draftScopeId,
  fetchQuestionImages,
  fetchAllAnswers,
  extraInvalidateKeys,
  onExit,
  onRetake,
}: {
  bank: Bank;
  round: BankRound;
  durationSec: number;
  shuffle: boolean;
  fontSize: number;
  onFontSizeChange?: (n: number) => void;
  initialDraft?: ExamDraft | null;
  draftScopeId?: string;
  fetchQuestionImages?: (ids: string[]) => Promise<{ images: Record<string, string[]> }>;
  fetchAllAnswers?: () => Promise<BankWrongQuestion[]>;
  extraInvalidateKeys?: unknown[][];
  onExit: () => void;
  onRetake?: () => void;
}) {
  const scopeId = draftScopeId || bank.id;
  const qc = useQueryClient();
  const effectiveShuffle = initialDraft?.shuffle ?? shuffle;
  const [localFontSize, setLocalFontSize] = useState(fontSize);
  useEffect(() => {
    setLocalFontSize(fontSize);
  }, [fontSize]);
  const handleFontSizeChange = (n: number) => {
    setLocalFontSize(n);
    onFontSizeChange?.(n);
  };
  const [questions, setQuestions] = useState<BankQuestion[]>(round.questions);
  const [idx, setIdx] = useState(() => {
    const n = round.questions.length;
    const rawIdx = Number(initialDraft?.idx ?? 0);
    if (!Number.isFinite(rawIdx)) return 0;
    return Math.max(0, Math.min(Math.max(0, n - 1), Math.floor(rawIdx)));
  });
  const [answers, setAnswers] = useState<Record<string, string[]>>(() =>
    initialDraft?.answers ? { ...initialDraft.answers } : {},
  );
  // 草稿带有已成功结果或未完成 attempt_id：说明上次在交卷过程中中断，恢复后直接继续交卷，
  // 不允许重新编辑已提交题目，避免换新 ID 重复计分
  const hasSubmitProgress =
    !!initialDraft &&
    (Object.keys(initialDraft.results ?? {}).length > 0 ||
      Object.keys(initialDraft.attemptIds ?? {}).length > 0);
  const [phase, setPhase] = useState<"taking" | "submitting" | "report">(
    hasSubmitProgress ? "submitting" : "taking",
  );
  const [remaining, setRemaining] = useState(() => {
    const r = Number(initialDraft?.remaining ?? durationSec);
    return Number.isFinite(r) ? Math.max(0, Math.floor(r)) : durationSec;
  });
  const [elapsed, setElapsed] = useState(() =>
    Math.max(0, Math.floor(Number(initialDraft?.elapsed ?? 0)) || 0),
  );
  const elapsedRef = useRef(Math.max(0, Math.floor(Number(initialDraft?.elapsed ?? 0)) || 0));
  const [confirmSubmitOpen, setConfirmSubmitOpen] = useState(false);
  const [exitConfirmOpen, setExitConfirmOpen] = useState(false);
  const [results, setResults] = useState<Record<string, BankAttemptResult>>(() =>
    initialDraft?.results ? { ...initialDraft.results } : {},
  );
  const [submitErrors, setSubmitErrors] = useState<Record<string, string>>(() =>
    initialDraft?.submitErrors ? { ...initialDraft.submitErrors } : {},
  );
  const [answerLookup, setAnswerLookup] = useState<Record<string, AnswerInfo>>({});
  const [autoSubmitted, setAutoSubmitted] = useState(!!initialDraft?.autoSubmit);
  const [usedSeconds, setUsedSeconds] = useState(0);
  const [retrying, setRetrying] = useState(false);
  const [submitFatalError, setSubmitFatalError] = useState("");
  // 自动交卷保存失败后冻结 0 秒作答：只允许重试当时快照，不再接受改答案
  const [frozen, setFrozen] = useState<{
    answers: Record<string, string[]>;
    auto: boolean;
  } | null>(null);
  // 配图恢复完成标志：避免恢复前把空配图写回缓存覆盖 IndexedDB 里的旧配图
  const [mediaHydrated, setMediaHydrated] = useState(false);
  const submittingRef = useRef(false);
  // 每道题本次考试提交的 attempt_id（按 question id 记录）：失败重试复用，整卷完成/退出清理；
  // 从草稿恢复时沿用草稿中保存的 ID（提交中断恢复后同 ID 幂等，不重复落库）
  const attemptIdsRef = useRef<Record<string, string>>(
    initialDraft?.attemptIds ? { ...initialDraft.attemptIds } : {},
  );
  const resultsRef = useRef(results);
  const submitErrorsRef = useRef(submitErrors);
  useEffect(() => {
    resultsRef.current = results;
    submitErrorsRef.current = submitErrors;
  }, [results, submitErrors]);

  const total = questions.length;
  const current = questions[idx];
  const answeredCount = Object.values(answers).filter((a) => a && a.length > 0).length;

  // 整卷倒计时（仅作答阶段走表；自动交卷冻结后停止走表）
  useEffect(() => {
    if (phase !== "taking" || frozen) return;
    const t = setInterval(() => {
      elapsedRef.current += 1;
      setElapsed(elapsedRef.current);
      setRemaining((r) => Math.max(0, r - 1));
    }, 1000);
    return () => clearInterval(t);
  }, [phase, frozen]);

  // 题目配图 data URL 单独存 IndexedDB（不占 localStorage 草稿配额）
  useEffect(() => {
    if (!mediaHydrated) return;
    const media: Record<string, string[]> = {};
    for (const q of questions) {
      if (Array.isArray(q.images) && q.images.length > 0) media[q.id] = q.images;
    }
    if (Object.keys(media).length === 0) return;
    void saveExamMedia(scopeId, media);
  }, [scopeId, questions, mediaHydrated]);

  // 新卷已随抽题取得全部配图。只有恢复草稿时才补图，且不请求答案、解析。
  useEffect(() => {
    const wanted = new Set(initialDraft?.imageQuestionIds);
    const missing = round.questions.filter((q) => wanted.has(q.id) && !q.images?.length);
    if (missing.length === 0) {
      setMediaHydrated(true);
      return;
    }
    let cancelled = false;
    const applyMedia = (media: Record<string, string[]>) => {
      setQuestions((prev) =>
        prev.map((q) => {
          if (!wanted.has(q.id) || q.images?.length) return q;
          const imgs = Array.isArray(media[q.id])
            ? media[q.id].filter(
                (s): s is string => typeof s === "string" && s.startsWith("data:image/"),
              )
            : [];
          return imgs.length > 0 ? { ...q, images: imgs } : q;
        }),
      );
    };
    void (async () => {
      try {
        const cached = await loadExamMedia(scopeId);
        if (cancelled) return;
        if (cached) applyMedia(cached);
        const ids = missing.filter((q) => !cached?.[q.id]?.length).map((q) => q.id);
        for (let i = 0; i < ids.length && !cancelled; i += 50) {
          try {
            const batch = ids.slice(i, i + 50);
            const { images } = fetchQuestionImages
              ? await fetchQuestionImages(batch)
              : await api.banks.questionImages(bank.id, batch);
            if (!cancelled) applyMedia(images);
          } catch {
            // 离线时保留已恢复的图片，其他题目仍可作答。
          }
        }
      } finally {
        if (!cancelled) setMediaHydrated(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bank.id, scopeId, initialDraft, round.questions, fetchQuestionImages]);

  // 时间到自动交卷
  useEffect(() => {
    if (phase === "taking" && remaining <= 0 && !submittingRef.current && !frozen) {
      void submitExam(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [remaining, phase, frozen]);

  // 提交中刷新恢复：继续提交剩余题目（已成功题目跳过，失败题复用原 attempt_id 幂等重试）
  useEffect(() => {
    if (hasSubmitProgress && !submittingRef.current) {
      void submitExam(!!initialDraft?.autoSubmit);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // ---------- 模考草稿持久化（独立 key；仅 taking 阶段写盘，submitting 保留草稿以便恢复重试） ----------
  const phaseRef = useRef(phase);
  const questionsRef = useRef(questions);
  const draftStateRef = useRef({ answers, idx, remaining, elapsed });
  useEffect(() => {
    phaseRef.current = phase;
    questionsRef.current = questions;
    draftStateRef.current = { answers, idx, remaining, elapsed };
  }, [phase, questions, answers, idx, remaining, elapsed]);

  function persistTakingDraft(overrides?: Partial<{
    answers: Record<string, string[]>;
    idx: number;
    remaining: number;
    elapsed: number;
    results: Record<string, BankAttemptResult>;
    submitErrors: Record<string, string>;
    autoSubmit: boolean;
  }>) {
    // taking 及 submitting（提交中断后可恢复同一批结果与 ID 继续提交）都落盘；report 阶段不写
    if (phaseRef.current !== "taking" && phaseRef.current !== "submitting") return;
    const s = draftStateRef.current;
    saveExamDraft(
      scopeId,
      buildExamDraft({
        round: { ...round, questions: questionsRef.current },
        imageQuestionIds: initialDraft?.imageQuestionIds,
        answers: overrides?.answers ?? s.answers,
        idx: overrides?.idx ?? s.idx,
        remaining: overrides?.remaining ?? s.remaining,
        elapsed: overrides?.elapsed ?? s.elapsed,
        durationSec,
        shuffle: effectiveShuffle,
        attemptIds: attemptIdsRef.current,
        results: overrides?.results ?? resultsRef.current,
        submitErrors: overrides?.submitErrors ?? submitErrorsRef.current,
        autoSubmit: overrides?.autoSubmit ?? autoSubmitted,
      }),
    );
  }

  // 首次进入即保存草稿；每题选择 / 切题时立即落盘（自动交卷冻结后不再改写快照）
  useEffect(() => {
    if (phase !== "taking" || frozen) return;
    persistTakingDraft();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [phase, answers, idx, frozen]);

  // 提交阶段随时落盘已成功结果与失败 attempt_id，防止「提交中断 → 草稿恢复」丢失结果、
  // 换新 ID 重复计分；全部成功并进入报告时再统一清理草稿与 attempt_id
  useEffect(() => {
    if (phase !== "submitting") return;
    if (
      Object.keys(attemptIdsRef.current).length === 0 &&
      Object.keys(results).length === 0 &&
      Object.keys(submitErrors).length === 0
    ) {
      return;
    }
    persistTakingDraft();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [phase, submitErrors, results, autoSubmitted]);

  // 倒计时/用时按 5 秒节流落盘，同时页面隐藏/关闭前冲刷（冻结后不再覆盖快照）
  useEffect(() => {
    if (phase !== "taking" || frozen) return;
    const t = setInterval(() => persistTakingDraft(), 5000);
    const flush = () => persistTakingDraft();
    window.addEventListener("beforeunload", flush);
    document.addEventListener("visibilitychange", flush);
    return () => {
      clearInterval(t);
      window.removeEventListener("beforeunload", flush);
      document.removeEventListener("visibilitychange", flush);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [phase, frozen]);

  const handleReportExit = () => {
    attemptIdsRef.current = {};
    clearExamDraft(scopeId);
    onExit();
  };

  // 统一模考提交参数：主观题交卷默认「自评未通过」落库，重试与首次提交保持一致
  async function submitQuestionAttempt(
    q: BankQuestion,
    attemptId: string,
    sourceAnswers: Record<string, string[]>,
  ): Promise<BankAttemptResult> {
    const r = await api.banks.attempt(
      q.id,
      sourceAnswers[q.id],
      false,
      attemptId,
      q.qtype === "essay" ? false : undefined,
    );
    // 防御：若后端返回待自评（未写库），必须按失败处理，不能当作提交成功
    if (r.grade_pending) {
      throw new Error("主观题尚未完成自评，未写入作答记录");
    }
    return r;
  }
  async function submitExam(auto: boolean) {
    if (submittingRef.current) return;
    submittingRef.current = true;
    setConfirmSubmitOpen(false);
    setSubmitFatalError("");
    // 自动交卷冻结后只重试冻结时的快照，不接受 0 秒后继续修改的答案
    const effectiveAnswers = frozen?.answers ?? answers;
    const effectiveAuto = frozen?.auto ?? auto;
    // 发送前一次性生成全部已答题目的 attempt_id：即使含长解析的完整草稿超出
    // localStorage 配额，恢复提交中断时仍能复用原 ID 幂等续交，不会换新 ID 重复计分。
    const candidateAttemptIds: Record<string, string> = { ...attemptIdsRef.current };
    for (const q of questions) {
      const answered = (effectiveAnswers[q.id]?.length ?? 0) > 0;
      if (!answered) continue;
      if (resultsRef.current[q.id]?.attempt_id) {
        candidateAttemptIds[q.id] = resultsRef.current[q.id].attempt_id;
      } else {
        getOrCreateAttemptId(candidateAttemptIds, q.id);
      }
    }
    const draftSaved = saveExamDraft(
      scopeId,
      buildExamDraft({
        round: { ...round, questions },
        imageQuestionIds: initialDraft?.imageQuestionIds,
        answers: effectiveAnswers,
        idx,
        remaining,
        elapsed: elapsedRef.current,
        durationSec,
        shuffle: effectiveShuffle,
        attemptIds: candidateAttemptIds,
        results: resultsRef.current,
        submitErrors: submitErrorsRef.current,
        autoSubmit: effectiveAuto,
      }),
    );
    if (!draftSaved) {
      submittingRef.current = false;
      if (effectiveAuto) {
        setFrozen({ answers: { ...effectiveAnswers }, auto: true });
        setSubmitFatalError(
          "无法保存最新作答与交卷进度（浏览器本地存储空间不足或被禁用）。考试时间已到，作答已冻结；请清理浏览器存储后点击「重试交卷」。",
        );
      } else {
        setSubmitFatalError(
          "无法保存最新作答与交卷进度（浏览器本地存储空间不足或被禁用）。本次交卷尚未发送任何作答，请清理浏览器存储后重试。",
        );
      }
      return;
    }
    attemptIdsRef.current = candidateAttemptIds;
    if (frozen) {
      setAnswers(frozen.answers);
    }
    setAutoSubmitted(effectiveAuto);
    setPhase("submitting");

    // 顺序提交已答题（未答题不提交），逐题收集结果与失败信息
    const nextResults: Record<string, BankAttemptResult> = { ...results };
    const nextErrors: Record<string, string> = {};
    const toSubmit = questions.filter(
      (q) => (effectiveAnswers[q.id]?.length ?? 0) > 0 && !nextResults[q.id],
    );
    for (const q of toSubmit) {
      try {
        const attemptId = getOrCreateAttemptId(attemptIdsRef.current, q.id);
        // 请求发出前尽力落盘已提交进度；轻量 submit state 已先行保存全部 ID，兜底防重复
        persistTakingDraft({ results: nextResults, submitErrors: nextErrors, autoSubmit: effectiveAuto });
        const r = await submitQuestionAttempt(q, attemptId, effectiveAnswers);
        // 不逐题清除 attempt_id：整卷提交完成后再统一清理，防止提交中刷新丢失结果后换新 ID 重复计分
        nextResults[q.id] = r;
        setResults({ ...nextResults });
        persistTakingDraft({ results: nextResults, submitErrors: nextErrors, autoSubmit: auto });
      } catch (e) {
        nextErrors[q.id] = (e as Error).message || "提交失败";
        setSubmitErrors({ ...nextErrors });
        persistTakingDraft({ results: nextResults, submitErrors: nextErrors, autoSubmit: auto });
      }
    }
    // 整卷提交完成后再清理已成功题目的 attempt_id；失败题保留 ID 供报告页幂等重试
    for (const q of questions) {
      if (nextResults[q.id]) clearAttemptId(attemptIdsRef.current, q.id);
    }

    // 为未答/提交失败题目补全答案与解析（优先 group=all，缺失时回退导出 JSON 按原序号匹配）
    const missing = questions.filter((q) => !nextResults[q.id]);
    const lookup: Record<string, AnswerInfo> = {};
    if (missing.length > 0) {
      try {
        const all = fetchAllAnswers
          ? await fetchAllAnswers()
          : await api.banks.wrong(bank.id, "all");
        for (const item of all as BankWrongQuestion[]) {
          lookup[item.id] = {
            answer: item.answer,
            answer_raw: item.answer_raw,
            explanation: item.explanation,
          };
        }
      } catch {
        /* 回退导出数据 */
      }
      if (!fetchAllAnswers && missing.some((q) => !lookup[q.id])) {
        try {
          const exp = await api.banks.getExportData(bank.id);
          for (const q of missing) {
            if (lookup[q.id]) continue;
            const eq = exportQuestionFor(exp, q);
            if (eq) {
              lookup[q.id] = {
                answer: eq.answer,
                answer_raw: eq.answer_raw,
                explanation: eq.explanation,
              };
            }
          }
        } catch {
          /* 报告仍可显示已答题解析与未答题正确答案缺失提示 */
        }
      }
    }
    setAnswerLookup(lookup);
    setUsedSeconds(auto ? durationSec : elapsedRef.current);
    // 进入报告前用本轮最终错误表覆盖状态，清除自动续交恢复带来的陈旧 submitErrors
    setSubmitErrors({ ...nextErrors });
    setSubmitFatalError("");
    // 进入报告阶段才清理草稿（含轻量交卷进度）；提交中关闭页面时草稿仍保留未提交状态，可恢复重试
    clearExamDraft(scopeId);
    setPhase("report");
    submittingRef.current = false;
    qc.invalidateQueries({ queryKey: ["banks"] });
    qc.invalidateQueries({ queryKey: ["bank-wrong", bank.id] });
    for (const k of extraInvalidateKeys ?? []) qc.invalidateQueries({ queryKey: k });
  }

  async function retryFailed() {
    if (retrying) return;
    const failedQs = questions.filter(
      (q) => submitErrors[q.id] && (answers[q.id]?.length ?? 0) > 0 && !results[q.id],
    );
    if (failedQs.length === 0) return;
    setRetrying(true);
    const nextResults = { ...results };
    const nextErrors = { ...submitErrors };
    for (const q of failedQs) {
      try {
        // 复用首次提交失败时保存的 attempt_id：同 ID 幂等，不产生重复作答记录
        const attemptId = getOrCreateAttemptId(attemptIdsRef.current, q.id);
        const r = await submitQuestionAttempt(q, attemptId, frozen?.answers ?? answers);
        nextResults[q.id] = r;
        delete nextErrors[q.id];
        setResults({ ...nextResults });
        setSubmitErrors({ ...nextErrors });
      } catch (e) {
        nextErrors[q.id] = (e as Error).message || "提交失败";
        setSubmitErrors({ ...nextErrors });
      }
    }
    for (const q of failedQs) {
      if (nextResults[q.id]) clearAttemptId(attemptIdsRef.current, q.id);
    }
    setRetrying(false);
    qc.invalidateQueries({ queryKey: ["banks"] });
    qc.invalidateQueries({ queryKey: ["bank-wrong", bank.id] });
    for (const k of extraInvalidateKeys ?? []) qc.invalidateQueries({ queryKey: k });
  }

  function toggleOption(letter: string) {
    if (phase !== "taking" || !current || frozen) return;
    setAnswers((prev) => {
      const cur = prev[current.id] ?? [];
      if (current.qtype === "multi") {
        return {
          ...prev,
          [current.id]: cur.includes(letter)
            ? cur.filter((x) => x !== letter)
            : [...cur, letter],
        };
      }
      return { ...prev, [current.id]: [letter] };
    });
  }

  const handleMarked = (updated: BankQuestion) => {
    setQuestions((prev) =>
      prev.map((item) =>
        item.id === updated.id
          ? {
              ...item,
              is_favorite: updated.is_favorite,
              is_key: updated.is_key,
              is_slain: updated.is_slain,
              mastered: updated.mastered,
            }
          : item,
      ),
    );
  };

  const rootStyle = { "--drill-font-size": `${localFontSize}px` } as CSSProperties;

  // 模考作答快捷键：1-8/A-H 选选项，←/→/Enter 切题（避开输入框与确认弹窗）
  useEffect(() => {
    if (phase !== "taking" || frozen || confirmSubmitOpen || exitConfirmOpen || !current) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229 || e.ctrlKey || e.metaKey || e.altKey) return;
      const target = e.target;
      if (isInsideModal(target) || isTextEditingTarget(target)) return;
      const key = e.key.toUpperCase();
      if (current.qtype !== "essay") {
        const curOpts = orderedOptions(current, bank.id, effectiveShuffle);
        let letter: string | null = null;
        if (/^[1-8]$/.test(key)) {
          const optIdx = Number(key) - 1;
          if (optIdx >= 0 && optIdx < curOpts.length) letter = curOpts[optIdx].letter;
        } else if (/^[A-H]$/.test(key)) {
          if (curOpts.some((o) => o.letter === key)) letter = key;
        }
        if (letter) {
          e.preventDefault();
          toggleOption(letter);
          return;
        }
      }
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        blurMouseFocusedControl();
        setIdx((i) => Math.max(0, i - 1));
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        blurMouseFocusedControl();
        setIdx((i) => Math.min(total - 1, i + 1));
      } else if (e.key === "Enter") {
        if (isKeyboardFocusedAction(target)) return;
        e.preventDefault();
        blurMouseFocusedControl();
        setIdx((i) => Math.min(total - 1, i + 1));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [phase, frozen, confirmSubmitOpen, exitConfirmOpen, current, bank.id, effectiveShuffle, total]);

  // ---------- 提交中 ----------
  if (phase === "submitting") {
    return (
      <div className="mx-auto max-w-5xl p-8">
        <div className="rounded-xl border border-gray-200 bg-white p-10 text-center dark:border-gray-700 dark:bg-gray-900">
          {submitFatalError ? (
            <div role="alert" className="mx-auto max-w-xl text-left">
              <p className="text-sm font-semibold text-red-700 dark:text-red-300">⚠️ 无法继续交卷</p>
              <p className="mt-2 text-xs leading-relaxed text-red-700 dark:text-red-300">
                {submitFatalError}
              </p>
              <div className="mt-4 flex justify-center">
                <Button
                  onClick={() => void submitExam(!!initialDraft?.autoSubmit || autoSubmitted)}
                >
                  ↻ 重试交卷
                </Button>
              </div>
            </div>
          ) : (
            <>
              <div className="flex items-center justify-center gap-2 text-sm text-gray-600 dark:text-gray-300">
                <Spinner /> 正在提交已作答题目并生成模考报告…
              </div>
              <p className="mt-2 text-xs text-gray-400 dark:text-gray-500">
                正在顺序提交已答题目（共 {answeredCount} 题），未作答题目不会提交，请稍候。
              </p>
            </>
          )}
        </div>
      </div>
    );
  }

  // ---------- 模考报告 ----------
  if (phase === "report") {
    const submittedCount = Object.keys(results).length;
    const correctCount = questions.filter((q) => results[q.id]?.passed).length;
    const wrongAnswered = questions.filter((q) => results[q.id] && !results[q.id].passed);
    const unsubmitted = questions.filter((q) => !results[q.id]);
    const failedCount = Object.keys(submitErrors).length;
    const score = total > 0 ? Math.round((correctCount / total) * 1000) / 10 : 0;
    const accuracy =
      submittedCount > 0 ? Math.round((correctCount / submittedCount) * 1000) / 10 : 0;

    const types = Array.from(new Set([...EXAM_TYPE_ORDER, ...questions.map((q) => q.qtype)]));
    const byType = types
      .map((t) => {
        const qs = questions.filter((q) => q.qtype === t);
        const submitted = qs.filter((q) => results[q.id]);
        const correct = qs.filter((q) => results[q.id]?.passed);
        return {
          type: t,
          total: qs.length,
          answered: submitted.length,
          correct: correct.length,
          wrong: submitted.length - correct.length,
          accuracy:
            submitted.length > 0
              ? Math.round((correct.length / submitted.length) * 1000) / 10
              : 0,
        };
      })
      .filter((r) => r.total > 0);

    const infoFor = (q: BankQuestion): AnswerInfo | null => {
      const r = results[q.id];
      if (r) {
        return {
          answer: r.answer,
          answer_raw: r.answer_raw || r.correct_answer,
          explanation: r.explanation,
        };
      }
      return answerLookup[q.id] ?? null;
    };

    return (
      <div className="mx-auto max-w-5xl p-8" style={rootStyle}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">
            📊 模考报告 · {bank.name}
          </h1>
          <Button variant="secondary" onClick={handleReportExit}>
            ← 返回模式选择
          </Button>
        </div>

        {autoSubmitted && (
          <div className="mt-3 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-800 dark:border-amber-700 dark:bg-amber-950/30 dark:text-amber-300">
            ⏰ 考试时间到，已自动交卷（未作答题目未提交）。
          </div>
        )}

        <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
          <ReportStat label="得分（满分 100）" value={`${score} 分`} tone="brand" />
          <ReportStat label="正确率（按已提交计）" value={`${accuracy}%`} />
          <ReportStat
            label="答对 / 总题数"
            value={`${correctCount} / ${total}`}
            tone={correctCount === total && total > 0 ? "green" : undefined}
          />
          <ReportStat label="用时" value={formatDuration(usedSeconds)} />
          <ReportStat
            label="已答 / 未答"
            value={`${submittedCount} / ${total - submittedCount}`}
            tone={total - submittedCount > 0 ? "red" : undefined}
          />
        </div>
        {failedCount > 0 && (
          <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-red-200 bg-red-50/70 px-3 py-2 text-xs text-red-700 dark:border-red-800 dark:bg-red-950/30 dark:text-red-300">
            <span>⚠️ 有 {failedCount} 题提交失败，未计入作答记录（不影响已提交题目的报告）。</span>
            <Button
              variant="secondary"
              className="!py-1 text-xs"
              disabled={retrying}
              onClick={() => void retryFailed()}
            >
              {retrying ? <Spinner className="h-3 w-3" /> : "↻"} 重试提交失败题
            </Button>
          </div>
        )}

        {/* 按题型统计 */}
        <div className="mt-6">
          <h2 className="mb-2 text-sm font-semibold text-gray-700 dark:text-gray-300">📈 按题型统计</h2>
          <div className="overflow-x-auto rounded-xl border border-gray-200 bg-white dark:border-gray-700 dark:bg-gray-900">
            <table className="w-full border-collapse text-xs">
              <thead>
                <tr className="bg-gray-50 text-gray-600 dark:bg-gray-800/60 dark:text-gray-300">
                  <th className="border-b border-gray-200 px-3 py-2 text-left font-medium dark:border-gray-700">题型</th>
                  <th className="border-b border-gray-200 px-3 py-2 text-right font-medium dark:border-gray-700">题量</th>
                  <th className="border-b border-gray-200 px-3 py-2 text-right font-medium dark:border-gray-700">已答</th>
                  <th className="border-b border-gray-200 px-3 py-2 text-right font-medium dark:border-gray-700">答对</th>
                  <th className="border-b border-gray-200 px-3 py-2 text-right font-medium dark:border-gray-700">答错</th>
                  <th className="border-b border-gray-200 px-3 py-2 text-right font-medium dark:border-gray-700">正确率</th>
                </tr>
              </thead>
              <tbody>
                {byType.map((r) => (
                  <tr key={r.type} className="text-gray-700 dark:text-gray-300">
                    <td className="border-b border-gray-100 px-3 py-2 font-medium dark:border-gray-800">
                      {TYPE_LABEL[r.type] ?? r.type}
                    </td>
                    <td className="border-b border-gray-100 px-3 py-2 text-right dark:border-gray-800">{r.total}</td>
                    <td className="border-b border-gray-100 px-3 py-2 text-right dark:border-gray-800">{r.answered}</td>
                    <td className="border-b border-gray-100 px-3 py-2 text-right text-green-700 dark:border-gray-800 dark:text-green-400">{r.correct}</td>
                    <td className="border-b border-gray-100 px-3 py-2 text-right text-red-600 dark:border-gray-800 dark:text-red-400">{r.wrong}</td>
                    <td className="border-b border-gray-100 px-3 py-2 text-right dark:border-gray-800">{r.accuracy}%</td>
                  </tr>
                ))}
                {byType.length === 0 && (
                  <tr>
                    <td colSpan={6} className="px-3 py-4 text-center text-gray-400">
                      暂无数据
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* 错题清单 */}
        <div className="mt-6">
          <h2 className="mb-2 text-sm font-semibold text-gray-700 dark:text-gray-300">
            ❌ 错题清单（{wrongAnswered.length} 题）
          </h2>
          {wrongAnswered.length === 0 ? (
            <div className="rounded-xl border border-dashed border-gray-200 py-5 text-center text-xs text-gray-500 dark:border-gray-700 dark:text-gray-400">
              本次模考没有做错的题 🎉
            </div>
          ) : (
            <div className="space-y-3">
              {wrongAnswered.map((q) => (
                <ReportQuestionCard
                  key={q.id}
                  q={q}
                  bankId={bank.id}
                  shuffle={effectiveShuffle}
                  status="wrong"
                  userPicked={splitUserPicked(q, results[q.id]?.user_answer)}
                  info={infoFor(q)}
                  result={results[q.id]}
                />
              ))}
            </div>
          )}
        </div>

        {/* 未作答 / 提交失败 */}
        {unsubmitted.length > 0 && (
          <div className="mt-6">
            <h2 className="mb-2 text-sm font-semibold text-gray-700 dark:text-gray-300">
              ⚪ 未作答 / 未提交（{unsubmitted.length} 题）
            </h2>
            <div className="space-y-3">
              {unsubmitted.map((q) => (
                <ReportQuestionCard
                  key={q.id}
                  q={q}
                  bankId={bank.id}
                  shuffle={effectiveShuffle}
                  status={submitErrors[q.id] ? "failed" : "unanswered"}
                  error={submitErrors[q.id]}
                  info={infoFor(q)}
                />
              ))}
            </div>
          </div>
        )}

        {/* 逐题解析（含答对题） */}
        <div className="mt-6">
          <h2 className="mb-2 text-sm font-semibold text-gray-700 dark:text-gray-300">
            📖 逐题答案解析（全部 {total} 题）
          </h2>
          <div className="space-y-2">
            {questions.map((q, i) => {
              const r = results[q.id];
              const status = r ? (r.passed ? "pass" : "wrong") : "unanswered";
              const statusText = r ? (r.passed ? "✅ 答对" : "❌ 答错") : submitErrors[q.id] ? "⚠️ 提交失败" : "⚪ 未作答";
              return (
                <details
                  key={q.id}
                  className="rounded-xl border border-gray-200 bg-white dark:border-gray-700 dark:bg-gray-900"
                >
                  <summary className="cursor-pointer select-none px-3 py-2 text-xs text-gray-700 dark:text-gray-300">
                    <span className="font-semibold">第 {i + 1} 题</span>
                    <span className="ml-2 text-gray-400 dark:text-gray-500">
                      [{TYPE_LABEL[q.qtype] ?? q.qtype}]
                    </span>
                    <span className="ml-2">{q.title.length > 48 ? `${q.title.slice(0, 48)}…` : q.title}</span>
                    <span className="ml-2">{statusText}</span>
                  </summary>
                  <div className="border-t border-gray-100 p-3 dark:border-gray-800">
                    <ReportQuestionCard
                      q={q}
                      bankId={bank.id}
                      shuffle={effectiveShuffle}
                      status={status}
                      userPicked={splitUserPicked(q, r?.user_answer)}
                      info={infoFor(q)}
                      result={r}
                      embedded
                    />
                  </div>
                </details>
              );
            })}
          </div>
        </div>

        <div className="mt-6 flex flex-wrap items-center gap-2">
          <Button onClick={handleReportExit}>← 返回模式选择</Button>
          {onRetake && (
            <Button
              variant="secondary"
              onClick={() => {
                clearExamDraft(scopeId);
                onRetake();
              }}
            >
              🔄 再次重考
            </Button>
          )}
        </div>
      </div>
    );
  }

  // ---------- 作答中 ----------
  if (!current) {
    return (
      <div className="mx-auto max-w-5xl p-8">
        <p className="text-sm text-gray-500 dark:text-gray-400">本轮没有题目。</p>
        <Button variant="secondary" className="mt-3" onClick={onExit}>
          ← 返回模式选择
        </Button>
      </div>
    );
  }

  const opts = orderedOptions(current, bank.id, effectiveShuffle);
  const picked = answers[current.id] ?? [];
  const isEssay = current.qtype === "essay";

  return (
    <div className="mx-auto max-w-5xl p-8" style={rootStyle}>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <Button
          variant="secondary"
          onClick={() => setExitConfirmOpen(true)}
          title="退出可保存草稿稍后继续，或放弃本次作答"
        >
          ← 退出模考
        </Button>
        <h1 className="min-w-0 flex-1 truncate text-base font-bold text-gray-900 dark:text-gray-100">
          📝 模考模式 · {bank.name}
        </h1>
        <FontSizeControl
          value={localFontSize}
          onChange={handleFontSizeChange}
          defaultValue={15}
          label="字号"
        />
        <span
          className={`shrink-0 rounded-lg px-2.5 py-1 text-sm font-bold tabular-nums ${
            remaining <= 60
              ? "bg-red-100 text-red-700 dark:bg-red-950/60 dark:text-red-300"
              : "bg-gray-100 text-gray-700 dark:bg-gray-800 dark:text-gray-200"
          }`}
          title="整卷剩余时间"
        >
          ⏱ {clockText(remaining)}
        </span>
        <span className="shrink-0 text-xs text-gray-400 dark:text-gray-500">
          已答 {answeredCount} / {total}
        </span>
      </div>
      {submitFatalError && (
        <div
          role="alert"
          className="mb-3 flex flex-wrap items-center gap-2 rounded-lg border border-red-200 bg-red-50/70 px-3 py-2 text-xs text-red-700 dark:border-red-800 dark:bg-red-950/30 dark:text-red-300"
        >
          <span>⚠️ {submitFatalError}</span>
          {frozen ? (
            <Button
              variant="secondary"
              className="!py-1 text-xs"
              onClick={() => void submitExam(true)}
            >
              ↻ 重试交卷
            </Button>
          ) : (
            <Button
              variant="secondary"
              className="!py-1 text-xs"
              onClick={() => setSubmitFatalError("")}
            >
              我知道了
            </Button>
          )}
        </div>
      )}
      <div className="mb-4 h-1.5 w-full overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800">
        <div
          className="h-full rounded-full bg-brand-500 transition-all"
          style={{ width: `${(answeredCount / Math.max(1, total)) * 100}%` }}
        />
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,1fr)_260px]">
        <div className="drill-content-root">
          <div className="rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-900">
            <div className="flex flex-wrap items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
              <Badge
                color={current.qtype === "multi" ? "amber" : current.qtype === "judge" ? "blue" : "gray"}
              >
                {TYPE_LABEL[current.qtype] ?? current.qtype}
              </Badge>
              {current.bank_name && <Badge color="blue">📑 {current.bank_name}</Badge>}
              {current.difficulty && <span>难度：{current.difficulty}</span>}
              <span className="ml-1 text-gray-500 dark:text-gray-400">
                第 {idx + 1} / {total} 题
              </span>
              <span className="ml-auto flex flex-wrap items-center justify-end gap-2">
                <BankMarkButtons question={current} onUpdated={handleMarked} />
                <span>原题号 {current.seq}</span>
              </span>
            </div>

            <div className="drill-question-title mt-2 font-medium leading-relaxed text-gray-900 dark:text-gray-100">
              <MathText text={current.title} />
            </div>
            <BankQuestionImages images={current.images} />

            {isEssay ? (
              <div className="mt-3">
                <textarea
                  rows={4}
                  value={picked.join("\n")}
                  disabled={!!frozen}
                  onChange={(e) =>
                    setAnswers((prev) => ({
                      ...prev,
                      [current.id]: e.target.value ? [e.target.value] : [],
                    }))
                  }
                  placeholder="在这里写下你的思路或完整答案…"
                  className="w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900 outline-none focus:border-brand-500 focus:ring-1 focus:ring-brand-500 disabled:bg-gray-50 disabled:text-gray-600 dark:border-gray-600 dark:bg-gray-900 dark:text-gray-100 dark:disabled:bg-gray-800/60 dark:disabled:text-gray-400"
                />
              </div>
            ) : (
              <div className="mt-3 space-y-1.5">
                {opts.map((opt) => {
                  const isPicked = picked.includes(opt.letter);
                  return (
                    <button
                      key={opt.letter}
                      type="button"
                      onClick={() => toggleOption(opt.letter)}
                      disabled={!!frozen}
                      className={`drill-option-btn flex w-full items-start gap-2.5 rounded-lg border px-3 py-2 text-left transition disabled:cursor-not-allowed ${
                        isPicked
                          ? "border-brand-500 bg-brand-50 font-medium text-brand-800 dark:border-brand-400 dark:bg-brand-900/30 dark:text-brand-300"
                          : "border-gray-200 bg-white text-gray-700 hover:border-gray-300 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300 dark:hover:border-gray-600"
                      }`}
                    >
                      <span
                        className={`drill-option-badge flex shrink-0 items-center justify-center font-bold ${
                          current.qtype === "multi" ? "rounded-md" : "rounded-full"
                        } ${
                          isPicked
                            ? "bg-brand-600 text-white"
                            : "bg-gray-100 text-gray-500 dark:bg-gray-800 dark:text-gray-400"
                        }`}
                      >
                        {opt.letter}
                      </span>
                      <MathText text={opt.text} className="flex-1 leading-relaxed" />
                    </button>
                  );
                })}
              </div>
            )}

            <p className="mt-2 text-[11px] text-gray-400 dark:text-gray-500">
              {frozen
                ? "考试时间已到，作答已冻结；请清理浏览器存储后点击「重试交卷」。"
                : isEssay
                ? "简答题：交卷后展示参考答案，主观题按自评为未通过暂存错题池，可在错题本中重新自评。"
                : current.qtype === "multi"
                ? "多选题：可选择多个选项，点击已选项可取消；交卷前可随时修改。"
                : "交卷前可随时修改作答；交卷后才会显示答案与解析。"}
            </p>
          </div>

          <div className="mt-3 flex items-center justify-between gap-2">
            <Button
              variant="secondary"
              disabled={idx <= 0}
              onClick={() => setIdx((i) => Math.max(0, i - 1))}
            >
              ← 上一题
            </Button>
            <span className="hidden text-[11px] text-gray-400 sm:inline dark:text-gray-500">
              快捷键：1–8/A–H 选答案 · ←/→ 切题
            </span>
            <Button
              disabled={idx >= total - 1}
              onClick={() => setIdx((i) => Math.min(total - 1, i + 1))}
            >
              下一题 →
            </Button>
          </div>
        </div>

        {/* 答题卡 */}
        <aside className="h-fit rounded-xl border border-gray-200 bg-white p-3 lg:sticky lg:top-4 dark:border-gray-700 dark:bg-gray-900">
          <div className="flex items-center justify-between text-xs font-semibold text-gray-800 dark:text-gray-200">
            <span>📋 答题卡</span>
            <span className="font-normal text-gray-400 dark:text-gray-500">
              {answeredCount} / {total}
            </span>
          </div>
          <div className="mt-2 grid grid-cols-5 gap-1.5">
            {questions.map((q, i) => {
              const isCurrent = i === idx;
              const isAnswered = (answers[q.id]?.length ?? 0) > 0;
              return (
                <button
                  key={q.id}
                  type="button"
                  onClick={() => setIdx(i)}
                  title={`第 ${i + 1} 题${isAnswered ? `（已答：${answers[q.id].join("、")}）` : "（未答）"}`}
                  className={`flex h-8 items-center justify-center rounded-md border text-xs font-semibold transition ${
                    isCurrent
                      ? "border-brand-600 ring-2 ring-brand-400 text-brand-700 dark:border-brand-400 dark:text-brand-300"
                      : ""
                  } ${
                    isAnswered
                      ? "bg-brand-600 text-white " + (isCurrent ? "" : "border-brand-600")
                      : "border-gray-200 bg-white text-gray-500 hover:border-gray-300 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-400"
                  } ${isCurrent && isAnswered ? "bg-brand-600 text-white" : ""}`}
                >
                  {i + 1}
                </button>
              );
            })}
          </div>
          <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 text-[10px] text-gray-500 dark:text-gray-400">
            <span className="inline-flex items-center gap-1">
              <span className="h-2.5 w-2.5 rounded-sm bg-brand-600" /> 已答
            </span>
            <span className="inline-flex items-center gap-1">
              <span className="h-2.5 w-2.5 rounded-sm border border-gray-300 bg-white dark:border-gray-600 dark:bg-gray-900" /> 未答
            </span>
            <span className="inline-flex items-center gap-1">
              <span className="h-2.5 w-2.5 rounded-sm border-2 border-brand-500" /> 当前
            </span>
          </div>
          <Button
            variant="danger"
            className="mt-3 w-full"
            disabled={!!frozen}
            onClick={() => setConfirmSubmitOpen(true)}
          >
            📤 交卷
          </Button>
          <p className="mt-2 text-[10px] leading-relaxed text-gray-400 dark:text-gray-500">
            交卷前不会显示答案与解析，也不会提交任何作答记录；未作答题目不提交、不计入已答。
          </p>
        </aside>
      </div>

      <ConfirmDialog
        open={confirmSubmitOpen}
        title="确认交卷？"
        message={`已答 ${answeredCount} 题，未答 ${total - answeredCount} 题。交卷后将顺序提交已作答题目（未答题不提交），并立即生成模考报告；交卷后不可再修改作答。`}
        confirmText="确认交卷"
        onCancel={() => setConfirmSubmitOpen(false)}
        onConfirm={() => void submitExam(false)}
      />
      <Modal
        open={exitConfirmOpen}
        onClose={() => setExitConfirmOpen(false)}
        title="退出模考"
        width="max-w-md"
      >
        <p className="text-sm text-gray-600 dark:text-gray-400">
          当前已答 {answeredCount} / {total} 题，剩余 {clockText(remaining)}。
          可以保存草稿稍后继续（作答与倒计时进度都会保留），或放弃本次作答直接退出。
        </p>
        <div className="mt-4 flex flex-wrap justify-end gap-2">
          <Button variant="secondary" onClick={() => setExitConfirmOpen(false)}>
            取消
          </Button>
          <Button
            variant="danger"
            onClick={() => {
              clearExamDraft(scopeId);
              setExitConfirmOpen(false);
              onExit();
            }}
          >
            放弃退出
          </Button>
          <Button
            variant="primary"
            onClick={() => {
              persistTakingDraft();
              setExitConfirmOpen(false);
              onExit();
            }}
          >
            保存草稿并退出
          </Button>
        </div>
      </Modal>
    </div>
  );
}

function ReportStat({
  label,
  value,
  tone,
}: {
  label: string;
  value: string;
  tone?: "brand" | "red" | "green";
}) {
  const toneClass =
    tone === "red"
      ? "text-red-600 dark:text-red-400"
      : tone === "green"
      ? "text-green-600 dark:text-green-400"
      : tone === "brand"
      ? "text-brand-600 dark:text-brand-400"
      : "text-gray-900 dark:text-gray-100";
  return (
    <div className="rounded-xl border border-gray-200 bg-white p-3 dark:border-gray-700 dark:bg-gray-900">
      <div className={`text-lg font-bold ${toneClass}`}>{value}</div>
      <div className="mt-0.5 text-[11px] text-gray-400 dark:text-gray-500">{label}</div>
    </div>
  );
}

function ReportQuestionCard({
  q,
  bankId,
  shuffle,
  status,
  userPicked = [],
  info,
  result,
  error,
  embedded = false,
}: {
  q: BankQuestion;
  bankId: string;
  shuffle: boolean;
  status: "pass" | "wrong" | "unanswered" | "failed";
  userPicked?: string[];
  info?: AnswerInfo | null;
  result?: BankAttemptResult | null;
  error?: string;
  embedded?: boolean;
}) {
  const opts = orderedOptions(q, bankId, shuffle);
  const answerLettersStr = result?.answer ?? info?.answer ?? "";
  const correctLetters = answerLetters(answerLettersStr);
  const answerLabel = result
    ? result.correct_answer || correctAnswerLabel(q.qtype, result.answer, result.answer_raw)
    : correctAnswerLabel(q.qtype, info?.answer, info?.answer_raw);
  const explanation = result?.explanation || info?.explanation || "";

  const picked = userPicked;
  const userAnswerLabel =
    picked.length === 0
      ? "—"
      : q.qtype === "judge"
      ? picked.includes("A")
        ? "正确"
        : picked.includes("B")
        ? "错误"
        : picked.join("、")
      : q.qtype === "essay"
      ? picked.join("\n")
      : picked.join("、");

  const statusBadge =
    status === "wrong" ? (
      <Badge color="red">答错</Badge>
    ) : status === "pass" ? (
      <Badge color="green">答对</Badge>
    ) : status === "failed" ? (
      <Badge color="amber">提交失败</Badge>
    ) : (
      <Badge>未作答</Badge>
    );

  const body = (
    <>
      <div className="flex flex-wrap items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
        {!embedded && <span className="text-gray-500 dark:text-gray-400">第 {q.seq} 题</span>}
        <Badge color={q.qtype === "multi" ? "amber" : q.qtype === "judge" ? "blue" : "gray"}>
          {TYPE_LABEL[q.qtype] ?? q.qtype}
        </Badge>
        {q.difficulty && <span>难度：{q.difficulty}</span>}
        {statusBadge}
        {!embedded && (
          <span className="ml-auto">
            <BankMarkButtons question={q} />
          </span>
        )}
      </div>

      <div className="mt-2 text-sm font-medium text-gray-900 dark:text-gray-100">
        <MathText text={q.title} className="drill-question-title" />
      </div>
      <BankQuestionImages images={q.images} />

      <div className="mt-2 space-y-1">
        {opts.map((opt) => {
          const isCorrect = correctLetters.includes(opt.letter);
          const isPicked = picked.includes(opt.letter);
          return (
            <div
              key={opt.letter}
              className={`flex items-start gap-2 rounded-lg border px-2.5 py-1.5 text-xs ${
                isCorrect
                  ? "border-green-400 bg-green-50/70 font-medium text-green-800 dark:border-green-600 dark:bg-green-950/30 dark:text-green-300"
                  : isPicked
                  ? "border-red-400 bg-red-50/70 font-medium text-red-800 dark:border-red-600 dark:bg-red-950/30 dark:text-red-300"
                  : "border-gray-200 bg-white text-gray-600 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-400"
              }`}
            >
              <span
                className={`flex h-5 w-5 shrink-0 items-center justify-center rounded text-[11px] font-bold ${
                  isCorrect
                    ? "bg-green-600 text-white"
                    : isPicked
                    ? "bg-red-500 text-white"
                    : "bg-gray-100 text-gray-500 dark:bg-gray-800 dark:text-gray-400"
                }`}
              >
                {opt.letter}
              </span>
              <MathText text={opt.text} className="flex-1 leading-relaxed" />
              {isCorrect && <span className="shrink-0 text-[10px] font-semibold">✓ 正确答案</span>}
              {!isCorrect && isPicked && <span className="shrink-0 text-[10px] font-semibold">✗ 你的选择</span>}
            </div>
          );
        })}
      </div>

      <div className="mt-2.5 rounded-lg border border-gray-200 bg-gray-50/60 p-2.5 text-xs dark:border-gray-700 dark:bg-gray-800/40">
        {status !== "unanswered" && status !== "failed" && (
          <div className={status === "wrong" ? "text-red-700 dark:text-red-400" : "text-green-700 dark:text-green-400"}>
            <span className="font-semibold">你的作答：</span>
            {userAnswerLabel}
          </div>
        )}
        {status === "failed" && error && (
          <div className="mb-1 text-red-600 dark:text-red-400">
            提交失败：{error}
          </div>
        )}
        <div className="mt-0.5 font-semibold text-green-700 dark:text-green-400">
          {q.qtype === "essay" ? "✅ 参考答案：" : "✅ 正确答案："}
          {answerLabel || "—"}
        </div>
        <div className="mt-1 text-gray-700 dark:text-gray-300">
          <span className="font-semibold">📖 解析：</span>
          {explanation && explanation.trim() ? (
            <div className="mt-1">
              <MarkdownLite
                text={explanation}
                className="msg-md prose prose-sm max-w-none dark:prose-invert"
              />
            </div>
          ) : (
            <span className="text-gray-400 dark:text-gray-500">（暂无解析）</span>
          )}
        </div>
      </div>
    </>
  );

  if (embedded) {
    return <div>{body}</div>;
  }
  return (
    <div className="rounded-xl border border-gray-200 bg-white p-3 dark:border-gray-700 dark:bg-gray-900">
      {body}
    </div>
  );
}
