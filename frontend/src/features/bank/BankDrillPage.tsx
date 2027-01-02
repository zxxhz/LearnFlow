// 题库刷题页：随机练习 / 错题重刷两种模式，一轮抽 N 题，答完出小结；
// 轮中进度（轮 / 位置 / 作答）即时持久化 localStorage，中途退出可从「继续上次」恢复
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import MarkdownIt from "markdown-it";
import renderMathInElement from "katex/contrib/auto-render";
import { ApiError, api } from "../../lib/api";
import { Badge, Button, ErrorText, Input, Modal, Select, Spinner, Toast } from "../../components/ui";
import { FontSizeControl } from "../../components/FontSizeControl";
import { useFontSize } from "../../lib/fontSize";
import BankQuestionCard from "./BankQuestionCard";
import BankMarkButtons from "./BankMarkButtons";
import BankPromptModal from "./BankPromptModal";
import AddQuestionModal from "./AddQuestionModal";
import EditQuestionModal from "./EditQuestionModal";
import ReplaceBankModal from "./ReplaceBankModal";
import BankWrongPanel from "./BankWrongPanel";
import BankReciteView from "./BankReciteView";
import BankExamView from "./BankExamView";
import BankAiFillModal from "./BankAiFillModal";
import BankPrintView from "./BankPrintView";
import BankQuestionImages from "./BankQuestionImages";
import { BankCourseSelect } from "./BankListPage";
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
  orderedOptions,
  setExamMinutes,
  setExamSize,
  setShuffleEnabled,
  setSpeedDelay,
} from "./bankUtils";
import MarkdownLite from "../../components/MarkdownLite";
import AssistantPanel from "../../components/AssistantPanel";
import { createStreamFlusher } from "../../lib/streamFlusher";
import { markPageAssistantOpen } from "../../lib/pageAssistant";
import { getOrCreateAttemptId, clearAttemptId } from "../../lib/attemptId";
import type {
  AssistantSceneContext,
  Bank,
  BankAttemptResult,
  BankQuestion,
  BankRound,
  BankRoundMode,
  BankWrongQuestion,
} from "../../lib/types";

const md = new MarkdownIt({ html: false, linkify: true, breaks: false });
const KATEX_DELIMITERS = [
  { left: "$$", right: "$$", display: true },
  { left: "$", right: "$", display: false },
];

const SIZES = [10, 20, 50];
const TYPE_LABEL: Record<string, string> = { single: "单选", multi: "多选", judge: "判断", essay: "简答" };

function roundModeLabel(mode: BankRoundMode): string {
  if (mode === "wrong") return "📕 错题重刷";
  if (mode === "today_wrong") return "📅 今日错题";
  if (mode === "new") return "🆕 做新题";
  if (mode === "speed") return "⚡ 速刷模式";
  if (mode === "recite") return "📖 背题模式";
  if (mode === "exam") return "📝 模考模式";
  if (mode === "essay") return "✍️ 主观题";
  return "🎯 做题模式";
}

interface ExamConfigState {
  sizeMode: string;
  sizeCustom: string;
  durationMode: string;
  durationCustom: string;
}

function initExamConfig(): ExamConfigState {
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

// 未完成轮的存档：按题库分 key，退出刷题后进度保留，重进可继续
interface DrillDraft {
  round: BankRound;
  idx: number;
  results: Record<string, BankAttemptResult>;
  aiExplains?: Record<string, string>;
}

import { scopedStorageKey } from "../../lib/userStorage";

const draftKey = (bankId: string) => scopedStorageKey("learnflow.bank-drill.", bankId);

function loadDraft(bankId: string): DrillDraft | null {
  try {
    const key = draftKey(bankId);
    if (!key) return null;
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    const d = JSON.parse(raw) as DrillDraft;
    if (d.round?.bank_id !== bankId || d.round.questions.length === 0) return null;
    if (typeof d.idx !== "number" || d.idx < 0) return null;
    return d;
  } catch {
    return null;
  }
}

function saveDraft(bankId: string, d: DrillDraft | null) {
  try {
    const key = draftKey(bankId);
    if (!key) return;
    if (!d) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify(d));
  } catch {
    // 存储不可用（隐私模式 / 配额满）：进度持久化失败不影响作答
  }
}

export default function BankDrillPage() {
  const { bankId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const qc = useQueryClient();
  const { fontSize: drillFontSize, setFontSize: setDrillFontSize } = useFontSize("drill");
  const wantsTodayWrong = searchParams.get("mode") === "today_wrong";
  const wantsWrongTab = searchParams.get("tab") === "wrong";
  // URL ?mode=today_wrong / ?tab=wrong 直达意图只消费一次：防重复触发
  const todayWrongAutoRef = useRef<string | null>(null);
  const wrongTabAutoRef = useRef<string | null>(null);

  const { data: banks, isLoading, error: loadError } = useQuery({
    queryKey: ["banks"],
    queryFn: () => api.banks.list(),
  });
  const bank = banks?.find((b) => b.id === bankId);
  const { data: bankCourses } = useQuery({
    queryKey: ["bank-courses"],
    queryFn: () => api.banks.listCourses(),
    staleTime: 30_000,
  });
  const [bindOpen, setBindOpen] = useState(false);
  const moveCourse = useMutation({
    mutationFn: (bankCourseId: string) =>
      api.banks.update(bankId!, { bank_course_id: bankCourseId }),
    onSuccess: (updated) => {
      setBindOpen(false);
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
      if (bank?.bank_course_id) qc.invalidateQueries({ queryKey: ["bank-course", bank.bank_course_id] });
      if (updated.bank_course_id) qc.invalidateQueries({ queryKey: ["bank-course", updated.bank_course_id] });
      setToastMsg(
        updated.bank_course_id
          ? `已移入「${updated.bank_course_name || "题库课程"}」`
          : "已移出为独立题库",
      );
    },
    onError: (e) => setToastMsg(`❌ ${(e as Error).message}`),
  });

  // 存档恢复：答完的轮（小结态）直接回看；未答完的不自动跳，经模式选择页「继续上次」恢复
  const [draft, setDraft] = useState<DrillDraft | null>(() => loadDraft(bankId!));
  const draftFinished = !!draft && draft.idx >= draft.round.questions.length;
  const [round, setRound] = useState<BankRound | null>(() => (draftFinished ? draft!.round : null));
  const [idx, setIdx] = useState(() => (draftFinished ? draft!.idx : 0));
  const [results, setResults] = useState<Record<string, BankAttemptResult>>(() =>
    draftFinished ? { ...draft!.results } : {},
  );
  const [aiExplains, setAiExplains] = useState<Record<string, string>>(() => {
    const fromDraft = draft?.aiExplains || {};
    const fromQuestions: Record<string, string> = {};
    if (draft?.round?.questions) {
      for (const q of draft.round.questions) {
        if (q.ai_explanation) fromQuestions[q.id] = q.ai_explanation;
      }
    }
    return { ...fromQuestions, ...fromDraft };
  });
  const prevBankIdRef = useRef(bankId);
  const [size, setSize] = useState(20);
  const [startError, setStartError] = useState("");
  const [promptOpen, setPromptOpen] = useState(false);
  const [addModalOpen, setAddModalOpen] = useState(false);
  const [toastMsg, setToastMsg] = useState("");
  // ===== 题库扩展：选项乱序 / 速刷 / 背题 / 模考 / 错题分组 / 导出 =====
  const [shuffle, setShuffleState] = useState(() => getShuffleEnabled(bankId ?? ""));
  useEffect(() => {
    setShuffleState(getShuffleEnabled(bankId ?? ""));
  }, [bankId]);
  const toggleShuffle = (enabled: boolean) => {
    if (!bankId) return;
    setShuffleState(enabled);
    setShuffleEnabled(bankId, enabled);
  };
  const [speedDelay, setSpeedDelayState] = useState(() => getSpeedDelay());
  const updateSpeedDelay = (sec: number) => {
    const clamped = Math.max(1, Math.min(10, sec));
    setSpeedDelayState(clamped);
    setSpeedDelay(clamped);
  };
  const [reciteRound, setReciteRound] = useState<BankRound | null>(null);
  // 模考轮次与限时打包为一个状态，避免两次 setState 之间以 duration=0 挂载触发立刻自动交卷
  // v0.6.0 模考草稿：initialDraft 非空时从存档恢复（含作答/倒计时/shuffle）
  const [examDraft, setExamDraft] = useState<ExamDraft | null>(() =>
    bankId ? loadExamDraft(bankId) : null,
  );
  useEffect(() => {
    if (bankId) setExamDraft(loadExamDraft(bankId));
  }, [bankId]);
  const [examState, setExamState] = useState<{
    round: BankRound;
    durationSec: number;
    shuffle: boolean;
    initialDraft: ExamDraft | null;
  } | null>(null);
  const [examCfg, setExamCfg] = useState<ExamConfigState>(() => initExamConfig());
  const [aiFillOpen, setAiFillOpen] = useState(false);
  const [printOpen, setPrintOpen] = useState(false);
  const [exportingJson, setExportingJson] = useState(false);
  const [exportError, setExportError] = useState("");
  const [overlayOpen, setOverlayOpen] = useState(false);
  const [speedRemaining, setSpeedRemaining] = useState<number | null>(null);
  const [speedCancelled, setSpeedCancelled] = useState(false);
  const [speedPaused, setSpeedPaused] = useState(false);
  const handleOverlayChange = useCallback((open: boolean) => setOverlayOpen(open), []);
  // v0.5.0 统一 AI 助教（bank_question 会话：单题连续追问，支持画导图/关联已学课程）
  const [assistant, setAssistant] = useState<{ scene: AssistantSceneContext; label: string } | null>(null);
  const [assistantClosing, setAssistantClosing] = useState(false);
  // 关闭动画定时器须可取消：关后 300ms 内再开时陈旧回调会把面板再次关掉（v0.5.1 体检 P2）
  const assistantCloseTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const closeAssistant = () => {
    setAssistantClosing(true);
    if (assistantCloseTimerRef.current) clearTimeout(assistantCloseTimerRef.current);
    assistantCloseTimerRef.current = setTimeout(() => {
      assistantCloseTimerRef.current = null;
      setAssistant(null);
      // 页内面板已收起：解除标记，全局 Ctrl+J 恢复可用（v0.5.9 体检 P3）
      markPageAssistantOpen(false);
      setAssistantClosing(false);
    }, 300);
  };
  const openAssistant = (scene: AssistantSceneContext, label: string) => {
    if (assistantCloseTimerRef.current) {
      clearTimeout(assistantCloseTimerRef.current);
      assistantCloseTimerRef.current = null;
    }
    setAssistantClosing(false);
    setAssistant({ scene, label });
    // 标记页内面板打开：Layout 的全局 Ctrl+J 据此避让，不再叠开双层面板（体检 P3）
    markPageAssistantOpen(true);
  };

  // 页内助教面板 Esc 关闭出口（v0.5.9 体检 P3）：全局面板有 Esc 出口，页内面板此前
  // 只能点 ✕ 关闭；输入法合成态的 Esc 是取消候选词，不关闭
  useEffect(() => {
    if (!assistant) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || e.keyCode === 229) return;
      if (assistantClosing) return;
      closeAssistant();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [assistant, assistantClosing]);

  // 卸载时清除页内助教标记：离开页面后全局 Ctrl+J 不再被误判避让（v0.5.9 体检 P3）
  useEffect(() => {
    return () => markPageAssistantOpen(false);
  }, []);

  const handleAddSuccess = (addedCount: number) => {
    qc.invalidateQueries({ queryKey: ["banks"] });
    setToastMsg(`已成功添加 ${addedCount} 道题目！`);
  };

  const handleQuestionUpdated = (updatedQ: BankQuestion, updatedRes?: BankAttemptResult | null) => {
    // 后端返回的是含答案/解析的完整题目（BankWrongQuestion 形态），仅类型上以 BankQuestion 传递
    const q = updatedQ as BankQuestion & Partial<BankWrongQuestion>;
    // 1. 更新当前轮次中的题目对象
    if (round) {
      const nextQuestions = round.questions.map((item) => (item.id === updatedQ.id ? updatedQ : item));
      setRound({ ...round, questions: nextQuestions });
    }
    // 2. 重判结果优先；无重判时同步 result 答案字段（保证高亮/回填用新答案）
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
    // 3. 刷新题库统计缓存
    qc.invalidateQueries({ queryKey: ["banks"] });
    // 4. Toast 提示
    setToastMsg(
      updatedRes?.passed
        ? `题目已修正！作答已重新校准为「回答正确」，自动移出错题池`
        : `题目内容与选项已成功更新！`
    );
  };

  const [replaceModalOpen, setReplaceModalOpen] = useState(false);

  // 标记（收藏/重点/已斩）更新：只同步标记字段，避免把 mark 响应里的答案带进普通模式轮次
  const handleMarked = (qId: string, updatedQ: BankQuestion) => {
    setRound((prev) => {
      if (!prev) return prev;
      return {
        ...prev,
        questions: prev.questions.map((item) =>
          item.id === qId
            ? {
                ...item,
                is_favorite: updatedQ.is_favorite,
                is_key: updatedQ.is_key,
                is_slain: updatedQ.is_slain,
                mastered: updatedQ.mastered,
              }
            : item,
        ),
      };
    });
    qc.invalidateQueries({ queryKey: ["banks"] });
    qc.invalidateQueries({ queryKey: ["bank-wrong", bankId] });
  };

  const handleReplaceSuccess = (updatedBank: Bank) => {
    aiExplainsDirtyRef.current = false;
    aiExplainsDebouncedRef.current = {};
    setDraft(null);
    setRound(null);
    setIdx(0);
    setResults({});
    setAiExplains({});
    qc.invalidateQueries({ queryKey: ["banks"] });
    setToastMsg(`题库已成功替换更新为「${updatedBank.source_file}」，已做题作答状态完好继承！`);
  };

  // 轮中任何变化落盘；round 为空（无轮）时不写，round 归属不符（路由复用残留）也不写。
  // aiExplains 用防抖快照：AI 解析流式期间每个 token 都会更新它，直接进依赖
  // 会导致整轮草稿 JSON 每秒写 localStorage 几十次（长题库明显卡顿）
  const aiExplainsDebouncedRef = useRef<typeof aiExplains>({});
  const aiExplainsDirtyRef = useRef(false);
  useEffect(() => {
    aiExplainsDebouncedRef.current = aiExplains;
    aiExplainsDirtyRef.current = true;
  }, [aiExplains]);
  useEffect(() => {
    if (!round || round.bank_id !== bankId) return;
    const nextDraft: DrillDraft = { round, idx, results, aiExplains };
    saveDraft(bankId!, nextDraft);
    setDraft(nextDraft);
    aiExplainsDirtyRef.current = false;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bankId, round, idx, results]);
  useEffect(() => {
    const t = setInterval(() => {
      if (!aiExplainsDirtyRef.current) return;
      const r = round;
      if (!r || r.bank_id !== bankId) return;
      const nextDraft: DrillDraft = {
        round: r,
        idx,
        results,
        aiExplains: aiExplainsDebouncedRef.current,
      };
      saveDraft(bankId!, nextDraft);
      setDraft(nextDraft);
      aiExplainsDirtyRef.current = false;
    }, 3000);
    return () => {
      clearInterval(t);
      // 卸载时冲刷：流式解析最后一截不因离开页面丢失
      if (aiExplainsDirtyRef.current && round && round.bank_id === bankId) {
        saveDraft(bankId!, { round, idx, results, aiExplains: aiExplainsDebouncedRef.current });
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bankId, round, idx, results]);

  // 路由复用同一组件实例切换 bankId 时，重载新题库的草稿与视图状态
  useEffect(() => {
    if (prevBankIdRef.current === bankId) return;
    prevBankIdRef.current = bankId;
    aiExplainsDirtyRef.current = false;
    aiExplainsDebouncedRef.current = {};
    const nextDraft = bankId ? loadDraft(bankId) : null;
    const nextFinished = !!nextDraft && nextDraft.idx >= nextDraft.round.questions.length;
    setDraft(nextDraft);
    setRound(nextFinished ? nextDraft!.round : null);
    setIdx(nextFinished ? nextDraft!.idx : 0);
    setResults(nextFinished ? { ...nextDraft!.results } : {});
    const fromDraft = nextDraft?.aiExplains || {};
    const fromQuestions: Record<string, string> = {};
    if (nextDraft?.round?.questions) {
      for (const q of nextDraft.round.questions) {
        if (q.ai_explanation) fromQuestions[q.id] = q.ai_explanation;
      }
    }
    setAiExplains({ ...fromQuestions, ...fromDraft });
    setReciteRound(null);
    setExamState(null);
    setStartError("");
    setAssistant(null);
    setAssistantClosing(false);
    markPageAssistantOpen(false);
  }, [bankId]);

  const handleAiExplained = (qId: string, text: string) => {
    setAiExplains((prev) => ({ ...prev, [qId]: text }));
  };

  const exitRound = () => {
    if (round && round.bank_id === bankId) {
      const latest: DrillDraft = {
        round,
        idx,
        results,
        aiExplains: aiExplainsDebouncedRef.current,
      };
      saveDraft(bankId!, latest);
      setDraft(latest);
      aiExplainsDirtyRef.current = false;
    } else if (bankId) {
      setDraft(loadDraft(bankId));
    }
    setRound(null);
  };

  const resumeDraft = () => {
    if (!draft) return;
    setRound(draft.round);
    setIdx(draft.idx);
    setResults({ ...draft.results });
    if (draft.aiExplains) setAiExplains({ ...draft.aiExplains });
  };

  const discardRound = () => {
    // 先清脏标记再置空 round：防止紧随其后的 effect cleanup 用旧 round 把已删草稿写回 localStorage
    aiExplainsDirtyRef.current = false;
    aiExplainsDebouncedRef.current = {};
    setDraft(null);
    saveDraft(bankId!, null);
    setRound(null);
    setAiExplains({});
  };

  type StartPayload = { mode: BankRoundMode; size?: number; durationSec?: number };
  const start = useMutation({
    mutationFn: (payload: StartPayload) =>
      api.banks.round(bankId!, payload.mode, payload.size ?? size),
    onSuccess: (r, payload) => {
      setStartError("");
      qc.invalidateQueries({ queryKey: ["banks"] });
      if (r.mode === "recite") {
        setReciteRound(r);
        return;
      }
      if (r.mode === "exam") {
        // 开始新模考覆盖旧草稿
        if (bankId) clearExamDraft(bankId);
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
      const initialAi: Record<string, string> = {};
      for (const q of r.questions) {
        if (q.ai_explanation) initialAi[q.id] = q.ai_explanation;
      }
      setAiExplains(initialAi);
    },
    onError: (e) => setStartError((e as Error).message),
  });

  // 仪表盘「今日错题一键重刷」直达：/bank/:bankId?mode=today_wrong
  // 题库加载完成且不在作答/小结/背题/模考态时自动发起一次；清理 URL 用 replace 不新增历史。
  // ref 记录已消费的 bankId：StrictMode 双跑 / 重渲染不重复请求；bankId 变化自然视为新意图。
  useEffect(() => {
    if (!wantsTodayWrong) {
      todayWrongAutoRef.current = null;
      return;
    }
    if (!bankId || !bank || isLoading) return;
    if (todayWrongAutoRef.current === bankId) return;
    todayWrongAutoRef.current = bankId;
    const next = new URLSearchParams(searchParams.toString());
    next.delete("mode");
    setSearchParams(next, { replace: true });
    if (round || reciteRound || examState || start.isPending) return;
    start.mutate({ mode: "today_wrong" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    wantsTodayWrong,
    bankId,
    bank,
    isLoading,
    round,
    reciteRound,
    examState,
    start.isPending,
    searchParams,
    setSearchParams,
  ]);

  // 错题本「题库胶囊」直达：/bank/:bankId?tab=wrong 自动展开并滚动至错题分组区
  useEffect(() => {
    if (!wantsWrongTab) {
      wrongTabAutoRef.current = null;
      return;
    }
    if (!bankId || !bank || isLoading) return;
    if (wrongTabAutoRef.current === bankId) return;
    wrongTabAutoRef.current = bankId;
    const next = new URLSearchParams(searchParams.toString());
    next.delete("tab");
    setSearchParams(next, { replace: true });
    // 若在轮中则先切回模式选择页，才能看到错题分组面板
    if (round) exitRound();
    if (reciteRound) setReciteRound(null);
    if (examState) setExamState(null);
    const timer = setTimeout(() => {
      document.getElementById("bank-wrong-panel")?.scrollIntoView({
        behavior: "smooth",
        block: "start",
      });
    }, 120);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wantsWrongTab, bankId, bank, isLoading, searchParams, setSearchParams]);

  const onAnswered = (qId: string, r: BankAttemptResult) => {
    setResults((prev) => ({ ...prev, [qId]: r }));
    if (r.ai_explanation) {
      setAiExplains((prev) => ({ ...prev, [qId]: prev[qId] || r.ai_explanation! }));
    }
    qc.invalidateQueries({ queryKey: ["banks"] });
    qc.invalidateQueries({ queryKey: ["bank-wrong", bankId] });
  };

  const questions = round?.questions ?? [];
  const current = questions[idx];
  const answeredCount = Object.keys(results).length;
  const roundCorrect = questions.filter((q) => results[q.id]?.passed).length;
  const roundWrong = useMemo(
    () => questions.filter((q) => results[q.id] && !results[q.id].passed),
    [questions, results],
  );

  // ---------- 速刷模式倒计时（所有 hooks 必须在早退 return 之前） ----------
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
    if (speedRemaining == null) return;
    // 打开 AI 解析 / 纠错弹窗 / AI 助教，或手动暂停时不自动跳题
    if (speedPaused || speedPausedByOverlay) return;
    if (speedRemaining <= 0) {
      setSpeedRemaining(null);
      setIdx((i) => i + 1);
      return;
    }
    const t = setTimeout(() => {
      setSpeedRemaining((r) => (r == null ? null : r - 1));
    }, 1000);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    speedMode,
    current?.id,
    currentAnswered,
    speedCancelled,
    speedRemaining,
    speedPaused,
    speedPausedByOverlay,
  ]);

  // ---------- 模考配置校验 ----------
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

  async function handleExportJson() {
    if (!bank || exportingJson) return;
    setExportingJson(true);
    setExportError("");
    try {
      await api.banks.exportJson(bank.id);
    } catch (e) {
      setExportError((e as Error).message || "导出失败");
    } finally {
      setExportingJson(false);
    }
  }

  if (isLoading) {
    return (
      <div className="flex justify-center p-16">
        <Spinner />
      </div>
    );
  }
  if (!bank) {
    return (
      <div className="mx-auto max-w-5xl p-8">
        <ErrorText>{loadError ? (loadError as Error).message : "题库不存在"}</ErrorText>
        <Button variant="secondary" className="mt-3" onClick={() => navigate("/bank")}>
          ← 返回题库列表
        </Button>
      </div>
    );
  }

  // ---------- 背题模式（直接看答案与解析，不提交作答） ----------
  if (reciteRound) {
    return (
      <BankReciteView
        bank={bank}
        round={reciteRound}
        shuffle={shuffle}
        fontSize={drillFontSize}
        onExit={() => {
          setReciteRound(null);
          qc.invalidateQueries({ queryKey: ["banks"] });
          qc.invalidateQueries({ queryKey: ["bank-wrong", bank.id] });
        }}
      />
    );
  }

  // ---------- 模考模式（整卷倒计时 + 交卷后报告 + 草稿持久化） ----------
  if (examState) {
    return (
      <BankExamView
        key={`${examState.round.bank_id}:${examState.round.questions[0]?.id ?? ""}:${examState.round.questions.length}:${examState.durationSec}:${examState.initialDraft?.savedAt ?? "new"}`}
        bank={bank}
        round={examState.round}
        durationSec={examState.durationSec}
        shuffle={examState.shuffle}
        initialDraft={examState.initialDraft}
        fontSize={drillFontSize}
        onFontSizeChange={setDrillFontSize}
        onExit={() => {
          setExamState(null);
          setExamDraft(bank.id ? loadExamDraft(bank.id) : null);
          qc.invalidateQueries({ queryKey: ["banks"] });
          qc.invalidateQueries({ queryKey: ["bank-wrong", bank.id] });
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

  // ---------- 轮末小结（答完最后一题后手动进入，避免跳过判分反馈） ----------
  if (round && idx >= questions.length && questions.length > 0) {
    return (
      <div className="mx-auto max-w-5xl p-8">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">
            {roundModeLabel(round.mode)} · 小结
          </h1>
          <FontSizeControl
            value={drillFontSize}
            onChange={setDrillFontSize}
            defaultValue={15}
            label="字号"
          />
        </div>
        <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
          本轮 {questions.length} 题，答对 <span className="font-bold text-green-600 dark:text-green-400">{roundCorrect}</span> 题，
          答错 <span className="font-bold text-red-600 dark:text-red-400">{roundWrong.length}</span> 题。
          {round.mode === "new" && " 做对的题已计入已答，答错的已自动进入错题池。"}
          {round.mode !== "wrong" && round.mode !== "new" && roundWrong.length > 0 && " 答错的题已进入错题池，可在错题重刷里巩固。"}
        </p>

        {roundWrong.length > 0 && (
          <div
            className="mt-4 space-y-3 drill-content-root"
            style={{ "--drill-font-size": `${drillFontSize}px` } as React.CSSProperties}
          >
            <h2 className="text-sm font-semibold text-gray-700 dark:text-gray-300">本轮错题</h2>
            {roundWrong.map((q) => (
              <WrongQuestionItem
                key={q.id}
                question={q}
                result={results[q.id]}
                initialAiExplain={aiExplains[q.id] || q.ai_explanation}
                bankId={bank.id}
                shuffle={shuffle}
                onAiExplained={(text) => handleAiExplained(q.id, text)}
                onQuestionUpdated={handleQuestionUpdated}
                onMarked={handleMarked}
                onRegraded={(qId, r) => setResults((prev) => ({ ...prev, [qId]: r }))}
              />
            ))}
          </div>
        )}

        <div className="mt-6 flex flex-wrap items-center gap-2">
          <Button
            onClick={() => {
              // 错题池以最新 stats 为准（本轮答对后池可能已清空，抽卷时的 pool_size 是旧值）
              const wrongLeft = bank.stats?.wrong_count ?? round.wrong_pool_size;
              start.mutate({
                mode: round.mode === "wrong" && wrongLeft === 0 ? "random" : round.mode,
              });
            }}
            disabled={start.isPending}
          >
            {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null}
            {round.mode === "wrong"
              ? "再刷一轮错题"
              : round.mode === "today_wrong"
              ? "再刷一轮今日错题"
              : "再来一轮"}
          </Button>
          <Button variant="secondary" onClick={discardRound}>
            返回模式选择
          </Button>
          <Link to="/bank" className="inline-flex items-center px-3 text-sm text-gray-500 dark:text-gray-400 hover:text-gray-700 dark:hover:text-gray-300">
            ← 题库列表
          </Link>
          {/* 后端 400 的友好文案（新题刷完/错题池空）必须可见，否则按钮点了像没反应 */}
          {startError && <ErrorText>{startError}</ErrorText>}
        </div>

        <Toast message={toastMsg} onDone={() => setToastMsg("")} />
      </div>
    );
  }

  // ---------- 轮中作答 ----------
  if (round && current) {
    return (
      <div className="mx-auto max-w-5xl p-8">
        <div className="mb-3 flex items-center gap-2">
          <Button
            variant="secondary"
            onClick={exitRound}
            title="返回本套题库的模式选择页，本轮进度已保留，可从「继续上次」恢复"
          >
            ← 退出本轮
          </Button>
          <h1 className="min-w-0 flex-1 truncate text-base font-bold text-gray-900 dark:text-gray-100">
            {roundModeLabel(round.mode)} · {bank.name}
          </h1>
          <FontSizeControl
            value={drillFontSize}
            onChange={setDrillFontSize}
            defaultValue={15}
            label="字号"
          />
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
        <div
          className="drill-content-root"
          style={{ "--drill-font-size": `${drillFontSize}px` } as React.CSSProperties}
        >
          <BankQuestionCard
            key={current.id}
            question={current}
            initialAiExplain={aiExplains[current.id] || current.ai_explanation}
            initialResult={results[current.id] ?? null}
            bankId={bank.id}
            shuffle={shuffle}
            shortcutsDisabled={!!assistant}
            onOverlayOpenChange={handleOverlayChange}
            onMarked={(updated) => handleMarked(current.id, updated)}
            onRevoked={(qId) => {
              // 撤回后清掉本轮结果：下一题重新锁定，草稿随 results 变化自动落盘
              setResults((prev) => {
                const next = { ...prev };
                delete next[qId];
                return next;
              });
              qc.invalidateQueries({ queryKey: ["banks"] });
              qc.invalidateQueries({ queryKey: ["bank-wrong", bankId] });
            }}
            onAiExplained={(text) => handleAiExplained(current.id, text)}
            onAnswered={(r) => onAnswered(current.id, r)}
            onQuestionUpdated={handleQuestionUpdated}
            onNext={() => setIdx((i) => i + 1)}
            onAskAssistant={(userAnswer, judgeStatus) => {
              openAssistant(
                {
                  kind: "bank",
                  bank_question_id: current.id,
                  user_answer: userAnswer.join(",") || undefined,
                  judge_status: judgeStatus,
                },
                `📝 题库第 ${current.seq} 题`
              );
            }}
          />
        </div>

        {/* 速刷模式：答完自动切题倒计时（可暂停/取消；打开 AI 解析/编辑/助教时自动暂停） */}
        {speedMode && currentAnswered && (
          <div className="mt-3 flex flex-wrap items-center gap-2 rounded-lg border border-brand-200 bg-brand-50/60 px-3 py-2 text-xs text-brand-800 dark:border-brand-800 dark:bg-brand-950/30 dark:text-brand-300">
            {speedCancelled ? (
              <span>⏹ 已取消自动下一题，可点击下方按钮手动继续。</span>
            ) : speedPausedByOverlay ? (
              <span>
                ⏸ 已暂停自动跳题（
                {assistant ? "AI 助教打开中" : overlayOpen ? "AI 解析/编辑中" : "手动暂停"}），结束后继续倒计时。
              </span>
            ) : speedPaused ? (
              <span>⏸ 已手动暂停：剩余 {speedRemaining ?? 0} 秒。</span>
            ) : (
              <span>
                ⚡ <span className="font-bold tabular-nums">{speedRemaining ?? 0}</span> 秒后自动
                {idx < questions.length - 1 ? "进入下一题" : "查看小结"}…
              </span>
            )}
            {!speedCancelled && !speedPausedByOverlay && (
              <button
                type="button"
                onClick={() => setSpeedPaused((p) => !p)}
                className="rounded-md border border-brand-300 bg-white px-2 py-0.5 text-[11px] font-medium text-brand-700 hover:bg-brand-50 dark:border-brand-700 dark:bg-gray-900 dark:text-brand-300"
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
                className="rounded-md border border-gray-300 bg-white px-2 py-0.5 text-[11px] font-medium text-gray-600 hover:bg-gray-50 dark:border-gray-600 dark:bg-gray-900 dark:text-gray-300"
              >
                ✕ 取消自动下一题
              </button>
            )}
          </div>
        )}

        <div className="mt-4 flex justify-end">
          {idx < questions.length - 1 ? (
            <Button disabled={!results[current.id]} onClick={() => setIdx(idx + 1)}>
              下一题 →
            </Button>
          ) : (
            <Button disabled={!results[current.id]} onClick={() => setIdx(idx + 1)}>
              查看小结
            </Button>
          )}
        </div>

        <Toast message={toastMsg} onDone={() => setToastMsg("")} />

        {/* 统一 AI 助教面板：单题会话，浮于刷题视图之上（本地与云端共用） */}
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

  // ---------- 模式选择 ----------
  const s = bank.stats;
  return (
    <div className="mx-auto max-w-5xl p-8">
      <div className="flex items-center justify-between">
        <div className="flex flex-wrap items-center gap-1.5 text-xs text-gray-400 dark:text-gray-500">
          <Link to="/bank" className="hover:text-gray-600 dark:hover:text-gray-300">
            ← 题库列表
          </Link>
          {bank.bank_course_id && (
            <>
              <span>/</span>
              <Link
                to={`/bank/course/${bank.bank_course_id}`}
                className="font-medium text-brand-600 hover:underline dark:text-brand-400"
              >
                📚 {bank.bank_course_name || "所属课程"}
              </Link>
            </>
          )}
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setAddModalOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-brand-200 dark:border-brand-800 bg-brand-50/70 dark:bg-brand-950/40 px-2.5 py-1 text-xs font-semibold text-brand-700 dark:text-brand-300 hover:bg-brand-100 dark:hover:bg-brand-900/60 transition"
            title="向此题库增加题目（支持表格导入、手动添加与智能切题）"
          >
            <span>➕</span>
            <span>增加题目</span>
          </button>
          <button
            type="button"
            onClick={() => setReplaceModalOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 px-2.5 py-1 text-xs font-semibold text-gray-700 dark:text-gray-300 hover:border-brand-500 hover:text-brand-600 dark:hover:text-brand-400 transition"
            title="用新表格全量替换当前题库（支持精简题目、保留已有作答记录与错题池状态）"
          >
            <span>🔄</span>
            <span>替换/精简表格</span>
          </button>
          <FontSizeControl
            value={drillFontSize}
            onChange={setDrillFontSize}
            defaultValue={15}
            label="刷题字号"
          />
          <button
            type="button"
            onClick={() => setPromptOpen(true)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 px-2.5 py-1 text-xs text-gray-700 dark:text-gray-300 hover:border-brand-500 hover:text-brand-600 dark:hover:text-brand-400 transition"
            title="自定义此题库的 AI 错题解答提示词与润色"
          >
            <span>⚙️</span>
            <span>AI 提示词设置</span>
            {bank.ai_prompt?.trim() && (
              <span className="h-1.5 w-1.5 rounded-full bg-brand-500" title="已自定义" />
            )}
          </button>
        </div>
      </div>
      <h1 className="mt-1 text-2xl font-bold text-gray-900 dark:text-gray-100">🎯 {bank.name}</h1>
      <p className="mt-1 flex flex-wrap items-center gap-2 text-xs text-gray-500 dark:text-gray-400">
        <span>来源：{bank.source_file}</span>
        {bank.bank_course_id ? (
          <span className="inline-flex items-center gap-1 rounded-full border border-brand-200 bg-brand-50 px-2 py-0.5 text-brand-700 dark:border-brand-800 dark:bg-brand-950/40 dark:text-brand-300">
            <Link to={`/bank/course/${bank.bank_course_id}`} className="hover:underline">
              📚 {bank.bank_course_name || "所属课程"}
            </Link>
            <button
              type="button"
              onClick={() => setBindOpen(true)}
              className="ml-1 text-[11px] underline hover:text-brand-500"
            >
              移动
            </button>
          </span>
        ) : (
          <button
            type="button"
            onClick={() => setBindOpen(true)}
            className="inline-flex items-center gap-1 rounded-full border border-gray-200 bg-white px-2 py-0.5 text-gray-500 hover:border-brand-400 hover:text-brand-600 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-400"
          >
            📚 独立题库 · 点击归入课程
          </button>
        )}
      </p>

      {/* 题库扩展操作：AI 补答案 / 导出 JSON / 打印存 PDF */}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <button
          type="button"
          onClick={() => setAiFillOpen(true)}
          className="inline-flex items-center gap-1.5 rounded-lg border border-purple-200 bg-purple-50/70 px-2.5 py-1 text-xs font-semibold text-purple-700 transition hover:bg-purple-100 dark:border-purple-800 dark:bg-purple-950/40 dark:text-purple-300 dark:hover:bg-purple-900/50"
          title="批量 AI 补全答案与解析（仅补缺 / 全部重写，极简 / 常规解析）"
        >
          <span>✨</span>
          <span>AI 补答案</span>
        </button>
        <button
          type="button"
          disabled={exportingJson}
          onClick={() => void handleExportJson()}
          className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 bg-white px-2.5 py-1 text-xs font-semibold text-gray-700 transition hover:border-brand-500 hover:text-brand-600 disabled:opacity-50 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-300 dark:hover:text-brand-400"
          title="导出题库 JSON 文件（含题干、选项、答案、解析、难度）"
        >
          <span>📤</span>
          <span>{exportingJson ? "导出中…" : "导出 JSON"}</span>
        </button>
        <button
          type="button"
          onClick={() => setPrintOpen(true)}
          className="inline-flex items-center gap-1.5 rounded-lg border border-gray-200 bg-white px-2.5 py-1 text-xs font-semibold text-gray-700 transition hover:border-brand-500 hover:text-brand-600 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-300 dark:hover:text-brand-400"
          title="A4 打印视图，可直接打印或另存为 PDF"
        >
          <span>🖨</span>
          <span>打印 / 存为 PDF</span>
        </button>
        {exportError && <ErrorText>导出失败：{exportError}</ErrorText>}
      </div>

      {draft && !draftFinished && (
        <div className="mt-4 rounded-xl border border-brand-200 dark:border-brand-800 bg-brand-50/60 dark:bg-brand-900/20 p-4">
          <div className="flex flex-wrap items-center gap-3">
            <div className="flex-1">
              <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                ↩ 上次刷到第 {Math.min(draft.idx + 1, draft.round.questions.length)} /{" "}
                {draft.round.questions.length} 题
              </h2>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                已作答 {Object.keys(draft.results).length} 题，进度已保留；开始新一轮会覆盖它。
              </p>
            </div>
            <Button onClick={resumeDraft}>继续刷题 →</Button>
          </div>
        </div>
      )}

      {examDraft && (
        <div className="mt-4 rounded-xl border border-indigo-200 dark:border-indigo-800 bg-indigo-50/60 dark:bg-indigo-950/20 p-4">
          <div className="flex flex-wrap items-center gap-3">
            <div className="flex-1">
              <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                📝 继续上次模考
              </h2>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                已答{" "}
                {Object.values(examDraft.answers).filter((a) => a && a.length > 0).length} /{" "}
                {examDraft.round.questions.length} 题 · 剩余 {clockText(examDraft.remaining)}
                {examDraft.remaining <= 0 ? "（时间已到，继续后立即自动交卷）" : ""}
                ；开始新模考会覆盖它。
              </p>
            </div>
            <Button
              variant="secondary"
              onClick={() => {
                if (bankId) clearExamDraft(bankId);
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
              继续上次模考 →
            </Button>
          </div>
        </div>
      )}

      {(() => {
        const newCount = s.new_count ?? Math.max(0, s.question_count - s.answered);
        return (
          <>
            <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-5">
              <StatCard label="题库总题数" value={String(s.question_count)} />
              <StatCard
                label="未做新题"
                value={String(newCount)}
                tone={newCount > 0 ? "brand" : undefined}
              />
              <StatCard label="已答题数" value={String(s.answered)} />
              <StatCard label="累计正确率" value={`${s.accuracy}%`} />
              <StatCard
                label="错题池"
                value={String(s.wrong_count)}
                tone={s.wrong_count > 0 ? "red" : undefined}
              />
            </div>

            {/* 选项乱序（按题库持久化） */}
            <div className="mt-4 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-gray-200 bg-white px-3 py-2 dark:border-gray-700 dark:bg-gray-900">
              <label className="inline-flex cursor-pointer select-none items-center gap-2 text-xs font-medium text-gray-700 dark:text-gray-300">
                <input
                  type="checkbox"
                  checked={shuffle}
                  onChange={(e) => toggleShuffle(e.target.checked)}
                  className="rounded text-brand-600 focus:ring-brand-500"
                />
                <span>🔀 选项乱序（仅单选 / 多选）</span>
              </label>
              <span className="text-[11px] text-gray-400 dark:text-gray-500">
                仅打乱展示顺序，字母与原选项对应关系不变（提交仍按原字母判分）；判断题不乱序，按题库记住设置。
              </span>
            </div>

            <div className="mt-3 space-y-3">
              {/* 做新题模式 */}
              <div className="rounded-xl border border-brand-200/80 dark:border-brand-900/60 bg-brand-50/20 dark:bg-brand-950/20 p-4">
                <div className="flex flex-wrap items-center gap-3">
                  <div className="flex-1">
                    <div className="flex items-center gap-2">
                      <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        🆕 做新题模式
                      </h2>
                      <span className="rounded-full bg-brand-100 dark:bg-brand-900/60 px-2 py-0.5 text-[11px] font-medium text-brand-700 dark:text-brand-300">
                        仅全新题 · 题题不重
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      {newCount === 0
                        ? "🎉 全库新题已刷穿！可切换「做题模式」综合复习巩固。"
                        : `只从剩余 ${newCount} 道未作答的新题中抽取，同一套题内绝无重复题目，做一题少一题。`}
                    </p>
                  </div>
                  <Select
                    value={size}
                    onChange={(e) => setSize(Number(e.target.value))}
                    className="!w-28"
                  >
                    {SIZES.map((n) => (
                      <option key={n} value={n}>
                        每轮 {n} 题
                      </option>
                    ))}
                  </Select>
                  <Button
                    disabled={start.isPending || newCount === 0}
                    onClick={() => start.mutate({ mode: "new" })}
                  >
                    {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null} 开始做新题
                  </Button>
                </div>
              </div>

              {/* 做题模式（全量题库） */}
              <div className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
                <div className="flex flex-wrap items-center gap-3">
                  <div className="flex-1">
                    <div className="flex items-center gap-2">
                      <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        🎯 做题模式
                      </h2>
                      <span className="rounded-full bg-gray-100 dark:bg-gray-800 px-2 py-0.5 text-[11px] font-medium text-gray-600 dark:text-gray-400">
                        全量综合 · 严格去重
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      从全部 {s.question_count} 题中随机抽取（新题与做过的题均有），同一套题内严格去重绝不重复。
                    </p>
                  </div>
                  <Select
                    value={size}
                    onChange={(e) => setSize(Number(e.target.value))}
                    className="!w-28"
                  >
                    {SIZES.map((n) => (
                      <option key={n} value={n}>
                        每轮 {n} 题
                      </option>
                    ))}
                  </Select>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || s.question_count === 0}
                    onClick={() => start.mutate({ mode: "all" })}
                  >
                    {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null} 开始做题
                  </Button>
                </div>
              </div>

              {/* 错题重刷 */}
              <div className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
                <div className="flex flex-wrap items-center gap-3">
                  <div className="flex-1">
                    <div className="flex items-center gap-2">
                      <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        📕 错题重刷
                      </h2>
                      <span className="rounded-full bg-red-50 dark:bg-red-950/60 px-2 py-0.5 text-[11px] font-medium text-red-600 dark:text-red-400">
                        专项攻坚
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      错题池 {s.wrong_count} 题；重刷答对即刻移出活跃错题池。
                    </p>
                  </div>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || s.wrong_count === 0}
                    onClick={() => start.mutate({ mode: "wrong" })}
                  >
                    开始重刷
                  </Button>
                </div>
              </div>

              {/* 今日错题（只抽今天做错的题） */}
              <div className="rounded-xl border border-rose-200 bg-rose-50/30 p-4 dark:border-rose-900/60 dark:bg-rose-950/10">
                <div className="flex flex-wrap items-center gap-3">
                  <div className="flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        📅 今日错题
                      </h2>
                      <span className="rounded-full bg-rose-100 px-2 py-0.5 text-[11px] font-medium text-rose-700 dark:bg-rose-900/60 dark:text-rose-300">
                        只抽今天做错的题
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      仅抽今天做错（最近一次未撤回作答失败或存疑）的题，答对即移出活跃错题池；可以和错题重刷一起清零。
                    </p>
                  </div>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || (s.today_wrong_count ?? s.wrong_count ?? 0) === 0}
                    title={(s.today_wrong_count ?? s.wrong_count ?? 0) === 0 ? "今日暂无错题" : undefined}
                    onClick={() => start.mutate({ mode: "today_wrong" })}
                  >
                    {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null}{" "}
                    {(s.today_wrong_count ?? s.wrong_count ?? 0) === 0 ? "今日无错题" : "开始重刷今日错题"}
                  </Button>
                </div>
              </div>

              {/* 速刷模式 */}
              <div className="rounded-xl border border-amber-200 bg-amber-50/30 p-4 dark:border-amber-900/60 dark:bg-amber-950/10">
                <div className="flex flex-wrap items-center gap-3">
                  <div className="flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        ⚡ 速刷模式
                      </h2>
                      <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-medium text-amber-700 dark:bg-amber-900/60 dark:text-amber-300">
                        全库随机 · 自动切题
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      全库随机抽题，答完一题后按设定倒计时自动进入下一题（1–10 秒可调）；可随时暂停/取消，打开 AI 解析、纠错或 AI 助教时自动暂停，不会在阅读解析时跳题。
                    </p>
                  </div>
                  <Select
                    value={size}
                    onChange={(e) => setSize(Number(e.target.value))}
                    className="!w-28"
                  >
                    {SIZES.map((n) => (
                      <option key={n} value={n}>
                        每轮 {n} 题
                      </option>
                    ))}
                  </Select>
                  <Select
                    value={speedDelay}
                    onChange={(e) => updateSpeedDelay(Number(e.target.value))}
                    className="!w-auto min-w-[11rem]"
                    title="答完一题后自动进入下一题的倒计时秒数"
                  >
                    {[1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map((n) => (
                      <option key={n} value={n}>
                        答完 {n} 秒后自动下一题
                      </option>
                    ))}
                  </Select>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || s.question_count === 0}
                    onClick={() => start.mutate({ mode: "speed" })}
                  >
                    {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null} 开始速刷
                  </Button>
                </div>
              </div>

              {/* 背题模式 */}
              <div className="rounded-xl border border-sky-200 bg-sky-50/30 p-4 dark:border-sky-900/60 dark:bg-sky-950/10">
                <div className="flex flex-wrap items-center gap-3">
                  <div className="flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        📖 背题模式
                      </h2>
                      <span className="rounded-full bg-sky-100 px-2 py-0.5 text-[11px] font-medium text-sky-700 dark:bg-sky-900/60 dark:text-sky-300">
                        直接看答案 · 不记作答
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      全库随机抽题（单次最多 100 题），进入后直接展示题目、选项、正确答案与解析，不提交作答、不影响统计与错题池；支持上一题 / 下一题逐题浏览。
                    </p>
                  </div>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || s.question_count === 0}
                    onClick={() =>
                      start.mutate({
                        mode: "recite",
                        size: Math.min(100, Math.max(1, s.question_count)),
                      })
                    }
                  >
                    {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null} 开始背题
                    {s.question_count > 0 && (
                      <span className="text-[11px] font-normal opacity-70">
                        （{Math.min(100, s.question_count)} 题）
                      </span>
                    )}
                  </Button>
                </div>
              </div>

              {/* 简答 / 主观题（参考答案自查） */}
              {(s.by_type?.essay?.total ?? 0) > 0 && (
                <div className="rounded-xl border border-emerald-200 bg-emerald-50/30 p-4 dark:border-emerald-900/60 dark:bg-emerald-950/10">
                  <div className="flex flex-wrap items-center gap-3">
                    <div className="flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                          ✍️ 简答题
                        </h2>
                        <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-[11px] font-medium text-emerald-700 dark:bg-emerald-900/60 dark:text-emerald-300">
                          参考答案自查 · 自评落库
                        </span>
                      </div>
                      <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                        共 {s.by_type.essay.total} 道简答/主观题（含原「不确定」题）：先自己作答，再对照参考答案点「我答对了 / 我答错了」，自评结果计入统计与错题池。
                      </p>
                    </div>
                    <Button
                      variant="secondary"
                      disabled={start.isPending}
                      onClick={() => start.mutate({ mode: "essay" })}
                    >
                      {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null} 开始刷简答题
                    </Button>
                  </div>
                </div>
              )}

              {/* 模考模式 */}
              <div className="rounded-xl border border-indigo-200 bg-indigo-50/30 p-4 dark:border-indigo-900/60 dark:bg-indigo-950/10">
                <div className="flex flex-wrap items-start gap-3">
                  <div className="min-w-[220px] flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                        📝 模考模式
                      </h2>
                      <span className="rounded-full bg-indigo-100 px-2 py-0.5 text-[11px] font-medium text-indigo-700 dark:bg-indigo-900/60 dark:text-indigo-300">
                        随机整卷 · 限时交卷
                      </span>
                    </div>
                    <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                      从全库随机抽取组成整卷（1–500 题），整卷倒计时，答题卡可自由跳题；交卷二次确认后仅顺序提交已作答题目（未答不提交），生成得分 / 正确率 / 用时 / 按题型统计 / 错题清单并查看每题答案解析。交卷前不显示答案、不提交作答。
                    </p>

                    <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                      <span className="text-gray-500 dark:text-gray-400">题量</span>
                      <Select
                        value={examCfg.sizeMode}
                        onChange={(e) =>
                          setExamCfg((prev) => ({ ...prev, sizeMode: e.target.value }))
                        }
                        className="!w-28 !py-1 text-xs"
                        aria-label="模考题量"
                      >
                        <option value="20">20 题</option>
                        <option value="50">50 题</option>
                        <option value="100">100 题</option>
                        <option value="custom">自定义…</option>
                      </Select>
                      {examCfg.sizeMode === "custom" && (
                        <Input
                          type="number"
                          min={1}
                          max={500}
                          value={examCfg.sizeCustom}
                          onChange={(e) =>
                            setExamCfg((prev) => ({ ...prev, sizeCustom: e.target.value }))
                          }
                          className="!w-24 !py-1 text-xs"
                          aria-label="自定义模考题量（1-500）"
                          placeholder="1-500"
                        />
                      )}
                      <span className="text-gray-500 dark:text-gray-400">时长</span>
                      <Select
                        value={examCfg.durationMode}
                        onChange={(e) =>
                          setExamCfg((prev) => ({ ...prev, durationMode: e.target.value }))
                        }
                        className="!w-auto !py-1 text-xs"
                        aria-label="模考时长"
                      >
                        <option value="auto">按题量估算（每题 1 分钟）</option>
                        <option value="30">30 分钟</option>
                        <option value="60">60 分钟</option>
                        <option value="90">90 分钟</option>
                        <option value="120">120 分钟</option>
                        <option value="custom">自定义…</option>
                      </Select>
                      {examCfg.durationMode === "custom" && (
                        <Input
                          type="number"
                          min={1}
                          max={600}
                          value={examCfg.durationCustom}
                          onChange={(e) =>
                            setExamCfg((prev) => ({ ...prev, durationCustom: e.target.value }))
                          }
                          className="!w-24 !py-1 text-xs"
                          aria-label="自定义模考时长（分钟）"
                          placeholder="分钟"
                        />
                      )}
                    </div>
                    <div className="mt-1.5 text-[11px] text-gray-500 dark:text-gray-400">
                      {!examSizeValid ? (
                        <span className="text-red-600 dark:text-red-400">题量需为 1–500 的整数</span>
                      ) : !examMinutesValid ? (
                        <span className="text-red-600 dark:text-red-400">时长需为 1–600 分钟的整数</span>
                      ) : (
                        <>
                          整卷 {examSizeVal} 题 · 限时 {Math.round(examDurationSecComputed / 60)} 分钟
                          {s.question_count > 0 && examSizeVal > s.question_count && (
                            <span className="text-amber-600 dark:text-amber-400">
                              （题库仅 {s.question_count} 题，将按实际题量出卷）
                            </span>
                          )}
                        </>
                      )}
                    </div>
                  </div>
                  <Button
                    variant="secondary"
                    disabled={start.isPending || s.question_count === 0 || !examSizeValid || !examMinutesValid}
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
                    {start.isPending ? <Spinner className="h-3.5 w-3.5" /> : null} 开始模考
                  </Button>
                </div>
              </div>
              <ErrorText>{startError}</ErrorText>
            </div>
          </>
        );
      })()}

      <BankWrongPanel
        bank={bank}
        shuffle={shuffle}
        wrongBusy={start.isPending}
        onStartWrong={() => start.mutate({ mode: "wrong" })}
        onStartTodayWrong={() => start.mutate({ mode: "today_wrong" })}
      />

      <BankPromptModal
        open={promptOpen}
        bank={bank}
        onClose={() => setPromptOpen(false)}
      />
      <Modal
        open={bindOpen}
        onClose={() => setBindOpen(false)}
        title={`📚 归属题库课程 · ${bank.name}`}
        width="max-w-md"
      >
        <p className="mb-3 text-xs text-gray-500 dark:text-gray-400">
          归入题库课程后，本章节会参与该课程的汇总统计与跨章节全课刷题/模考；选择「不归入课程」则恢复为独立题库。
        </p>
        <BankCourseSelect
          courses={bankCourses ?? []}
          value={bank.bank_course_id ?? ""}
          disabled={moveCourse.isPending}
          onChange={(cid) => moveCourse.mutate(cid)}
        />
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="secondary" onClick={() => setBindOpen(false)}>
            取消
          </Button>
        </div>
      </Modal>
      <AddQuestionModal
        open={addModalOpen}
        bankId={bank.id}
        bankName={bank.name}
        onClose={() => setAddModalOpen(false)}
        onSuccess={handleAddSuccess}
      />
      <ReplaceBankModal
        open={replaceModalOpen}
        bankId={bank.id}
        bankName={bank.name}
        currentCount={bank.question_count}
        onClose={() => setReplaceModalOpen(false)}
        onSuccess={handleReplaceSuccess}
      />
      <BankAiFillModal
        open={aiFillOpen}
        bankId={bank.id}
        bankName={bank.name}
        onClose={() => setAiFillOpen(false)}
      />
      {printOpen && <BankPrintView bank={bank} onClose={() => setPrintOpen(false)} />}
      <Toast message={toastMsg} onDone={() => setToastMsg("")} />
    </div>
  );
}

function StatCard({ label, value, tone }: { label: string; value: string; tone?: "red" | "brand" }) {
  const toneClass =
    tone === "red"
      ? "text-red-600 dark:text-red-400"
      : tone === "brand"
      ? "text-brand-600 dark:text-brand-400"
      : "text-gray-900 dark:text-gray-100";
  return (
    <div className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-3">
      <div className={`text-lg font-bold ${toneClass}`}>
        {value}
      </div>
      <div className="mt-0.5 text-xs text-gray-400 dark:text-gray-500">{label}</div>
    </div>
  );
}

export function WrongQuestionItem({
  question,
  result,
  initialAiExplain,
  onAiExplained,
  onQuestionUpdated,
  onRegraded,
  bankId,
  shuffle,
  onMarked,
}: {
  question: BankQuestion;
  result?: BankAttemptResult;
  initialAiExplain?: string;
  onAiExplained?: (text: string) => void;
  onQuestionUpdated?: (updatedQ: BankQuestion, updatedRes?: BankAttemptResult | null) => void;
  onRegraded?: (qId: string, r: BankAttemptResult) => void;
  bankId: string;
  shuffle: boolean;
  onMarked?: (qId: string, updatedQ: BankQuestion) => void;
}) {
  const qc = useQueryClient();
  const [curQuestion, setCurQuestion] = useState(question);
  const [editModalOpen, setEditModalOpen] = useState(false);
  const [selfGrading, setSelfGrading] = useState(false);
  // 自评重试复用同一 attempt_id：断网/失败重试幂等，不重复计数
  const regradeAttemptIdsRef = useRef<Record<string, string>>({});
  // 改评冲突：同一 attempt_id 已按原自评落库时，先确认原结果再允许新开记录改评
  const [regradeConflict, setRegradeConflict] = useState<{
    requested: boolean;
    persisted: BankAttemptResult;
  } | null>(null);
  const [regradeError, setRegradeError] = useState("");
  useEffect(() => {
    setCurQuestion(question);
  }, [question]);

  const existingExplain = initialAiExplain || curQuestion.ai_explanation || "";
  const [aiOpen, setAiOpen] = useState(!!existingExplain);
  const [aiThinking, setAiThinking] = useState(false);
  const [aiStreaming, setAiStreaming] = useState(false);
  const [aiText, setAiText] = useState(existingExplain);
  const [aiError, setAiError] = useState("");
  const explainAbortRef = useRef<AbortController | null>(null);
  const opts = orderedOptions(curQuestion, bankId, shuffle);

  const cardRef = useRef<HTMLDivElement>(null);

  // 切换错题或卸载时中断进行中的 AI 解析流
  useEffect(() => {
    return () => {
      explainAbortRef.current?.abort();
    };
  }, [curQuestion.id]);

  // 错题卡片题干与选项公式渲染
  useEffect(() => {
    if (cardRef.current) {
      try {
        renderMathInElement(cardRef.current, {
          delimiters: KATEX_DELIMITERS,
          throwOnError: false,
        });
      } catch (err) {
        console.warn("KaTeX render error on wrong item card:", err);
      }
    }
  }, [curQuestion.id, curQuestion.title, curQuestion.options]);

  // AI 纠错建议检测（与 BankQuestionCard 同口径：结构化标记优先，回退分支收紧距离）
  const aiCorrectionMatch = useMemo(() => {
    if (!aiText) return null;
    const tagMatch = aiText.match(/\[AI纠错建议[:：]\s*正确答案应为\s*([A-Ha-h0-9,、正确错误对错]+)\]/i);
    if (tagMatch) return tagMatch[1].trim();
    const sentence = aiText.match(/[^。\n]*(?:原题|参考)答案[^。\n]{0,16}(?:有误|不准确|应为)[^。\n]*/);
    if (sentence) {
      const shouldBe = sentence[0].match(/(?:实际[是为]|应为|正确答案(?:应?为)?)\s*[:：]?\s*([A-Ha-h]|正确|错误)/i);
      return shouldBe ? shouldBe[1].toUpperCase() : "";
    }
    return null;
  }, [aiText]);

  const userPicked = useMemo(() => {
    // 优先使用实际作答字段 user_answer，兼容历史仅有 answer 的场景（判断题/单选等）
    const ans = result?.user_answer ?? result?.answer;
    if (!ans) return [];
    if (curQuestion.qtype === "essay") return [ans];
    return ans.split(/[,、]/).map((x) => x.trim()).filter(Boolean);
  }, [result, curQuestion.qtype]);

  // 主观题：核对参考答案后重新自评落库（复用 attempt_id 防断网重试重复计数；改评需先确认）
  async function regradeEssay(selfPassed: boolean, options?: { freshAttemptId?: boolean }) {
    if (selfGrading || !result?.user_answer) return;
    if (options?.freshAttemptId) {
      clearAttemptId(regradeAttemptIdsRef.current, curQuestion.id);
      setRegradeConflict(null);
    }
    setSelfGrading(true);
    setRegradeError("");
    const attemptId = getOrCreateAttemptId(regradeAttemptIdsRef.current, curQuestion.id);
    try {
      const r = await api.banks.attempt(
        curQuestion.id,
        [result.user_answer],
        false,
        attemptId,
        selfPassed,
      );
      clearAttemptId(regradeAttemptIdsRef.current, curQuestion.id);
      setRegradeConflict(null);
      onRegraded?.(curQuestion.id, r);
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-wrong", bankId] });
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        try {
          const persisted = await api.banks.getAttempt(attemptId, curQuestion.id);
          if (persisted.passed === selfPassed) {
            clearAttemptId(regradeAttemptIdsRef.current, curQuestion.id);
            onRegraded?.(curQuestion.id, persisted);
          } else {
            setRegradeConflict({ requested: selfPassed, persisted });
          }
        } catch (inner) {
          setRegradeError((inner as Error).message || "无法确认上次自评结果");
        }
        return;
      }
      setRegradeError((e as Error).message || "自评失败");
    } finally {
      setSelfGrading(false);
    }
  }

  const correctPicked = useMemo(() => {
    // 正确答案高亮取题目的标准答案字母串（answer 如 "A" 或 "A,C"）
    if (!result?.answer) return [];
    return result.answer.split(/[,、]/).map((x) => x.trim()).filter(Boolean);
  }, [result]);

  async function startAiExplain() {
    setAiThinking(true);
    setAiStreaming(true);
    setAiText("");
    setAiError("");

    let acc = "";
    // 流式增量缓冲：delta 只进 flusher，120ms 批量刷新进 state，避免每 token 全量重渲染
    const flusher = createStreamFlusher((text) => {
      setAiText(text);
      onAiExplained?.(text);
    });
    explainAbortRef.current?.abort();
    const ctrl = new AbortController();
    explainAbortRef.current = ctrl;
    try {
      await api.banks.explainSSE(
        question.id,
        userPicked,
        (ev) => {
          if (ev.type === "delta" && ev.text) {
            setAiThinking(false);
            acc += ev.text;
            flusher.push(acc);
          } else if (ev.type === "done") {
            flusher.flushNow();
            setAiThinking(false);
            setAiStreaming(false);
          } else if (ev.type === "error") {
            flusher.flushNow();
            setAiThinking(false);
            setAiStreaming(false);
            setAiError(ev.detail || "AI 解答遇到异常，请稍后重试");
          }
        },
        ctrl.signal
      );
    } catch (e) {
      if ((e as Error).name === "AbortError") {
        // 用户主动中止：丢弃缓冲，不把半截解析当终稿回调落草稿
        //（v0.5.2 体检 P2，与 BankQuestionCard 同口径）
        flusher.cancel();
      } else {
        flusher.flushNow();
        setAiThinking(false);
        setAiStreaming(false);
        setAiError(`网络或服务异常：${(e as Error).message}`);
      }
    } finally {
      // 服务端干净关流但没发 done/error 事件时不能永久卡在思考/流式态
      if (!ctrl.signal.aborted) {
        flusher.flushNow();
        setAiStreaming(false);
      }
      setAiThinking(false);
    }
  }

  return (
    <div ref={cardRef} className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
      <div className="flex items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
        <Badge color={curQuestion.qtype === "multi" ? "amber" : curQuestion.qtype === "judge" ? "blue" : "gray"}>
          {TYPE_LABEL[curQuestion.qtype] ?? curQuestion.qtype}
        </Badge>
        {curQuestion.difficulty && <span>难度：{curQuestion.difficulty}</span>}
        <button
          type="button"
          onClick={() => setEditModalOpen(true)}
          className="text-gray-400 hover:text-brand-600 dark:hover:text-brand-400 transition text-[11px] flex items-center gap-0.5 ml-1"
          title="题目/答案有误？点击修改"
        >
          <span>✏️</span>
          <span>纠错</span>
        </button>
        <span className="ml-auto flex flex-wrap items-center justify-end gap-2">
          <BankMarkButtons
            question={curQuestion}
            onUpdated={(updated) => {
              setCurQuestion((prev) => ({
                ...prev,
                is_favorite: updated.is_favorite,
                is_key: updated.is_key,
                is_slain: updated.is_slain,
                mastered: updated.mastered,
              }));
              onMarked?.(curQuestion.id, updated);
            }}
          />
          <span>第 {curQuestion.seq} 题</span>
        </span>
      </div>
      <p className="drill-question-title mt-2 leading-relaxed text-gray-900 dark:text-gray-100 font-medium">
        {curQuestion.title}
      </p>
      <BankQuestionImages images={curQuestion.images} />

      {/* 选项 */}
      <div className="mt-2.5 space-y-1.5">
        {opts.map((opt) => {
          const isUserPicked = userPicked.includes(opt.letter);
          const isCorrect = correctPicked.includes(opt.letter);
          return (
            <div
              key={opt.letter}
              className={`drill-option-btn flex items-center gap-2.5 rounded-lg border px-3 py-1.5 ${
                isCorrect
                  ? "border-green-400 dark:border-green-600 bg-green-50/70 dark:bg-green-950/30 text-green-800 dark:text-green-300 font-medium"
                  : isUserPicked
                  ? "border-red-400 dark:border-red-600 bg-red-50/70 dark:bg-red-950/30 text-red-800 dark:text-red-300 font-medium"
                  : "border-gray-200 dark:border-gray-700 bg-gray-50/40 dark:bg-gray-800/30 text-gray-600 dark:text-gray-400"
              }`}
            >
              <span
                className={`drill-option-badge flex shrink-0 items-center justify-center font-bold rounded ${
                  isCorrect
                    ? "bg-green-600 text-white"
                    : isUserPicked
                    ? "bg-red-500 text-white"
                    : "bg-gray-200 dark:bg-gray-700 text-gray-600 dark:text-gray-300"
                }`}
              >
                {opt.letter}
              </span>
              <span>{opt.text}</span>
            </div>
          );
        })}
      </div>

      {result && (
        <div className="drill-result-banner mt-3 rounded-lg bg-gray-50 dark:bg-gray-800/60 p-2.5">
          <div className="flex items-center justify-between flex-wrap gap-2 text-red-700 dark:text-red-400 font-semibold">
            <span>
              {curQuestion.qtype === "essay" ? "✗ 自评：答错了" : "✗ 回答错误"}
              ：
              {curQuestion.qtype === "judge"
                ? // 判断题与 correct_answer 同口径显示文案（否则一边 B 一边「正确」）
                  result.user_answer === "A"
                  ? "正确"
                  : result.user_answer === "B"
                  ? "错误"
                  : "未选"
                : curQuestion.qtype === "essay"
                ? result.user_answer || "（未作答）"
                : result.user_answer
                ? result.user_answer.replace(/,/g, "、")
                : "未选"}{" "}
              · {curQuestion.qtype === "essay" ? "参考答案：" : "正确答案："}
              {curQuestion.qtype === "essay" ? (
                <span className="font-normal whitespace-pre-wrap text-gray-700 dark:text-gray-300">
                  {result.correct_answer || "—"}
                </span>
              ) : (
                result.correct_answer
              )}
            </span>
            {curQuestion.qtype === "essay" && (
              <span className="inline-flex flex-wrap items-center gap-1.5 font-normal">
                {regradeConflict ? (
                  <>
                    <span className="text-xs text-amber-800 dark:text-amber-300">
                      已按「{regradeConflict.persisted.passed ? "答对" : "答错"}」落库，确认改为「
                      {regradeConflict.requested ? "答对" : "答错"}」？
                    </span>
                    <Button
                      variant="secondary"
                      className="!py-0.5 !px-2 text-[11px]"
                      disabled={selfGrading}
                      onClick={() =>
                        void regradeEssay(regradeConflict.requested, { freshAttemptId: true })
                      }
                    >
                      确认改评
                    </Button>
                    <Button
                      variant="secondary"
                      className="!py-0.5 !px-2 text-[11px]"
                      disabled={selfGrading}
                      onClick={() => {
                        clearAttemptId(regradeAttemptIdsRef.current, curQuestion.id);
                        onRegraded?.(curQuestion.id, regradeConflict.persisted);
                        setRegradeConflict(null);
                      }}
                    >
                      保持原结果
                    </Button>
                  </>
                ) : (
                  <>
                    <Button
                      variant="secondary"
                      className="!py-0.5 !px-2 text-[11px]"
                      disabled={selfGrading}
                      onClick={() => void regradeEssay(true)}
                    >
                      ✓ 我答对了
                    </Button>
                    <Button
                      variant="secondary"
                      className="!py-0.5 !px-2 text-[11px]"
                      disabled={selfGrading}
                      onClick={() => void regradeEssay(false)}
                    >
                      ✗ 我答错了
                    </Button>
                  </>
                )}
                {regradeError && <ErrorText>{regradeError}</ErrorText>}
              </span>
            )}
            <button
              type="button"
              onClick={() => setEditModalOpen(true)}
              className="inline-flex items-center gap-1 text-xs text-gray-400 hover:text-brand-600 dark:hover:text-brand-400 transition font-normal"
              title="如果发现题目参考答案或选项有误，可点击手动修改纠错"
            >
              <span>✏️</span>
              <span>改答案/选项</span>
            </button>
          </div>
          {result.explanation && (
            <div className="drill-explanation-text mt-1 leading-relaxed text-gray-600 dark:text-gray-400">
              <MarkdownLite
                text={result.explanation}
                className="msg-md prose prose-sm max-w-none dark:prose-invert"
              />
            </div>
          )}

          {/* AI 深度流式解答 */}
          <div className="mt-2.5 border-t border-gray-200/60 dark:border-gray-700/60 pt-2.5">
            {!aiOpen ? (
              <div className="flex items-center justify-between">
                <span className="text-xs text-gray-500 dark:text-gray-400">
                  💡 想看这道题的详细原理解析？
                </span>
                <Button
                  variant="secondary"
                  className="text-xs !py-1 text-brand-600 dark:text-brand-400 border-brand-200 dark:border-brand-800 hover:bg-brand-50 dark:hover:bg-brand-950/40"
                  onClick={() => {
                    setAiOpen(true);
                    if (!aiText) startAiExplain();
                  }}
                >
                  {aiText ? "🤖 查看已生成的 AI 解析" : "🤖 获取 AI 深度解析"}
                </Button>
              </div>
            ) : (
              <div className="drill-ai-box rounded-lg border border-brand-200 dark:border-brand-800 bg-brand-50/50 dark:bg-brand-950/20 p-3 shadow-sm">
                <div className="flex items-center justify-between pb-2 border-b border-brand-100 dark:border-brand-900/60">
                  <div className="flex items-center gap-1.5 font-semibold text-brand-800 dark:text-brand-300">
                    <span>🤖 AI 助教错题剖析</span>
                    {aiStreaming ? (
                      <span className="inline-block h-2 w-2 rounded-full bg-brand-500 animate-ping" />
                    ) : (
                      <span className="rounded bg-brand-100 dark:bg-brand-900/60 px-1 py-0.2 text-[10px] text-brand-700 dark:text-brand-300 font-normal">
                        已保留
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1">
                    {!aiStreaming && !aiThinking && (
                      <button
                        type="button"
                        className="text-[11px] text-gray-400 hover:text-brand-600 dark:hover:text-brand-400 px-1"
                        onClick={startAiExplain}
                        title="重新生成解答"
                      >
                        ↻ 重新生成
                      </button>
                    )}
                    <button
                      type="button"
                      className="text-gray-400 hover:text-gray-600 dark:hover:text-gray-300 px-1"
                      onClick={() => setAiOpen(false)}
                      title="收起 AI 解析"
                    >
                      ✕
                    </button>
                  </div>
                </div>

                {aiThinking && (
                  <div className="py-3 flex items-center justify-center gap-2 text-gray-500 dark:text-gray-400">
                    <div className="flex space-x-1">
                      <span className="h-1.5 w-1.5 rounded-full bg-brand-500 animate-bounce" style={{ animationDelay: "0ms" }} />
                      <span className="h-1.5 w-1.5 rounded-full bg-brand-500 animate-bounce" style={{ animationDelay: "150ms" }} />
                      <span className="h-1.5 w-1.5 rounded-full bg-brand-500 animate-bounce" style={{ animationDelay: "300ms" }} />
                    </div>
                    <span>AI 正在剖析错因与考点…</span>
                  </div>
                )}

                  {aiCorrectionMatch && (
                    <div className="mt-2 flex items-center justify-between gap-2 rounded-lg bg-amber-50 dark:bg-amber-950/40 p-2 border border-amber-200 dark:border-amber-800 text-amber-800 dark:text-amber-300 text-xs animate-fadeIn">
                      <span className="flex items-center gap-1.5 truncate">
                        <span>⚠️</span>
                        <span>
                          AI 助教提示本题答案可能有误
                          {aiCorrectionMatch ? `（建议答案：${aiCorrectionMatch}）` : ""}
                        </span>
                      </span>
                      <button
                        type="button"
                        onClick={() => setEditModalOpen(true)}
                        className="px-2 py-0.5 rounded bg-amber-600 hover:bg-amber-700 text-white font-medium text-[11px] shrink-0 shadow-xs transition"
                      >
                        手动改答案/选项
                      </button>
                    </div>
                  )}

                  {aiText && (
                  <div className="mt-2 text-gray-800 dark:text-gray-200 leading-relaxed overflow-x-auto">
                    <MarkdownLite
                      text={aiText}
                      deferMath={aiStreaming}
                      className="drill-ai-content prose prose-sm dark:prose-invert max-w-none leading-relaxed"
                    />
                    {aiStreaming && (
                      <span className="inline-block h-3.5 w-1.5 ml-0.5 align-middle bg-brand-500 animate-pulse rounded-sm" />
                    )}
                  </div>
                )}

                {aiError && (
                  <div className="mt-2 text-red-600 dark:text-red-400">
                    {aiError}
                    <button
                      type="button"
                      className="ml-2 underline font-medium"
                      onClick={startAiExplain}
                    >
                      重试
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}

      <EditQuestionModal
        open={editModalOpen}
        question={curQuestion}
        initialCorrectAnswer={result?.answer}
        initialExplanation={result?.explanation}
        suggestedAnswer={aiCorrectionMatch || undefined}
        onClose={() => setEditModalOpen(false)}
        onSuccess={(res) => {
          setCurQuestion(res.question);
          // 无重判结果时由父级 handleQuestionUpdated 统一同步 result 答案字段
          onQuestionUpdated?.(res.question, res.recalibrated_result);
        }}
      />
    </div>
  );
}
