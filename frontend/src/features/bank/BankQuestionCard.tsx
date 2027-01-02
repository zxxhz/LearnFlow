// 题库题目作答卡片：单选/多选/判断三种作答形态，提交后即时出判分与解析；回答错误时支持 AI 流式深度解答
import { useEffect, useMemo, useRef, useState } from "react";
import MarkdownIt from "markdown-it";
import renderMathInElement from "katex/contrib/auto-render";
import { Badge, Button, ErrorText, Spinner } from "../../components/ui";
import MarkdownLite from "../../components/MarkdownLite";
import EditQuestionModal from "./EditQuestionModal";
import BankMarkButtons from "./BankMarkButtons";
import BankQuestionImages from "./BankQuestionImages";
import {
  blurMouseFocusedControl,
  isInsideModal,
  isKeyboardFocusedAction,
  isTextEditingTarget,
  orderedOptions,
  visibleOptions,
  TYPE_LABEL,
} from "./bankUtils";
import { ApiError, api } from "../../lib/api";
import { createStreamFlusher } from "../../lib/streamFlusher";
import { getOrCreateAttemptId, clearAttemptId } from "../../lib/attemptId";
import type { BankAttemptResult, BankQuestion, BankQuestionUpdateOut } from "../../lib/types";

export { visibleOptions };

const md = new MarkdownIt({ html: false, linkify: true, breaks: false });
const KATEX_DELIMITERS = [
  { left: "$$", right: "$$", display: true },
  { left: "$", right: "$", display: false },
];

export default function BankQuestionCard({
  question,
  onAnswered,
  initialAiExplain,
  initialResult,
  onAiExplained,
  onQuestionUpdated,
  onAskAssistant,
  onRevoked,
  bankId = "",
  shuffle = false,
  onMarked,
  onOverlayOpenChange,
  onNext,
  shortcutsDisabled = false,
}: {
  question: BankQuestion;
  onAnswered: (result: BankAttemptResult, picked: string[]) => void;
  initialAiExplain?: string;
  /** 草稿恢复：带入上次已提交的判分，锁定作答区防止对同一题重复提交（v0.5.5 体检） */
  initialResult?: BankAttemptResult | null;
  /** 撤回成功后通知页面清除该题本轮结果（下一题重新锁定，统计实时刷新） */
  onRevoked?: (questionId: string) => void;
  onAiExplained?: (text: string) => void;
  onQuestionUpdated?: (updatedQ: BankQuestion, updatedRes?: BankAttemptResult | null) => void;
  /** v0.5.0：唤起右侧统一 AI 助教（带上当前作答与判题状态，连续追问本题） */
  onAskAssistant?: (userAnswer: string[], judgeStatus: "passed" | "failed" | "pending") => void;
  /** 选项乱序：需配合 bankId 生成稳定顺序，仅影响展示，提交字母仍对应原题 */
  bankId?: string;
  shuffle?: boolean;
  /** 标记（收藏/重点/已斩）成功后的回调（不含答案字段泄露，父级只同步标记） */
  onMarked?: (updatedQ: BankQuestion) => void;
  /** 打开 AI 解析 / 纠错弹窗等浮层时通知父级（速刷倒计时据此暂停自动跳题） */
  onOverlayOpenChange?: (open: boolean) => void;
  /** 已判分后按 Enter/→ 快捷进入下一题 */
  onNext?: () => void;
  /** 外部浮层（如右侧 AI 助教面板）打开时禁用卡片快捷键 */
  shortcutsDisabled?: boolean;
}) {
  const [curQuestion, setCurQuestion] = useState(question);
  useEffect(() => {
    setCurQuestion(question);
  }, [question]);

  const multi = curQuestion.qtype === "multi";
  const essay = curQuestion.qtype === "essay";
  // 恢复草稿时回填上次提交的选项与存疑标记，配合 initialResult 直接呈现锁定态
  const [picked, setPicked] = useState<string[]>(() =>
    essay
      ? []
      : initialResult?.user_answer
      ? initialResult.user_answer
          .split(",")
          .map((s) => s.trim().toUpperCase())
          .filter(Boolean)
      : [],
  );
  // 主观题作答文本（参考答案自查前可编辑）
  const [essayText, setEssayText] = useState<string>(() =>
    essay ? initialResult?.user_answer || (curQuestion.answer ? "" : "") : "",
  );
  const [isDoubtful, setIsDoubtful] = useState(!!initialResult?.is_doubtful);
  const [result, setResult] = useState<BankAttemptResult | null>(initialResult ?? null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [selfGrading, setSelfGrading] = useState(false);
  // 改评冲突：同一 attempt_id 已按原自评落库，用户改选相反结果前先确认原结果
  const [regradeConflict, setRegradeConflict] = useState<{
    requested: boolean;
    persisted: BankAttemptResult;
  } | null>(null);
  // 本题当前待确认的 attempt_id：网络失败重试复用；切换选项/存疑状态/成功/撤回后清理
  const attemptIdsRef = useRef<Record<string, string>>({});
  const attemptKey = curQuestion.id;
  const [editModalOpen, setEditModalOpen] = useState(false);
  const opts = orderedOptions(curQuestion, bankId, shuffle);
  const explainAbortRef = useRef<AbortController | null>(null);

  // 切换题目或卸载时中断进行中的 AI 解析流，防止后台空烧 Token
  useEffect(() => {
    attemptIdsRef.current = {};
    return () => {
      explainAbortRef.current?.abort();
    };
  }, [curQuestion.id]);

  const cardRef = useRef<HTMLDivElement>(null);

  // 题目题干与选项公式渲染（当切换题目时自动识别渲染）
  useEffect(() => {
    if (cardRef.current) {
      try {
        renderMathInElement(cardRef.current, {
          delimiters: KATEX_DELIMITERS,
          throwOnError: false,
        });
      } catch (err) {
        console.warn("KaTeX card render error:", err);
      }
    }
  }, [curQuestion.id, curQuestion.title, curQuestion.options]);

  // AI 错题解答流式状态（优先复用已生成的解析）
  const existingAi = initialAiExplain || curQuestion.ai_explanation || "";
  const [aiOpen, setAiOpen] = useState(false);
  const [aiThinking, setAiThinking] = useState(false);
  const [aiStreaming, setAiStreaming] = useState(false);
  const [aiText, setAiText] = useState(existingAi);
  const [aiError, setAiError] = useState("");

  // 统一键盘快捷键：1-8/A-H 选选项，Enter 提交/下一题，→ 下一题（避开文本输入与浮层）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229 || e.ctrlKey || e.metaKey || e.altKey) return;
      if (shortcutsDisabled || editModalOpen || regradeConflict) return;
      const target = e.target;
      if (isInsideModal(target) || isTextEditingTarget(target)) return;
      if (!result && !pending && !essay) {
        const key = e.key.toUpperCase();
        let targetOptLetter: string | null = null;
        if (/^[1-8]$/.test(key)) {
          const optIdx = Number(key) - 1;
          if (optIdx >= 0 && optIdx < opts.length) targetOptLetter = opts[optIdx].letter;
        } else if (/^[A-H]$/.test(key)) {
          if (opts.some((o) => o.letter === key)) targetOptLetter = key;
        }
        if (targetOptLetter) {
          e.preventDefault();
          toggle(targetOptLetter);
          return;
        }
        if (e.key === "Enter") {
          if (isKeyboardFocusedAction(target)) return;
          e.preventDefault();
          if (picked.length > 0) {
            blurMouseFocusedControl();
            void submit();
          }
        }
        return;
      }
      if (result && !result.grade_pending && onNext && (e.key === "Enter" || e.key === "ArrowRight")) {
        if (e.key === "Enter" && isKeyboardFocusedAction(target)) return;
        e.preventDefault();
        blurMouseFocusedControl();
        onNext();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [result, pending, essay, picked, opts, editModalOpen, regradeConflict, onNext, shortcutsDisabled]);

  // 速刷模式：AI 解析展开或纠错弹窗打开时通知父级暂停自动下一题
  const overlayOpen = aiOpen || editModalOpen;
  useEffect(() => {
    onOverlayOpenChange?.(overlayOpen);
  }, [overlayOpen, onOverlayOpenChange]);
  useEffect(() => {
    return () => onOverlayOpenChange?.(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // AI 纠错建议检测：优先结构化标记 [AI纠错建议: 正确答案应为X]；回退分支收紧匹配距离
  // 与捕获范围（[A-H]），降低「原题答案C正确…D错误」这类跨距离误报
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

  const handleEditSuccess = (res: BankQuestionUpdateOut) => {
    setCurQuestion(res.question);
    if (res.recalibrated_result) {
      setResult(res.recalibrated_result);
    } else if (result) {
      // 未触发重判（如仅改难度）或用户取消自动重判：同步 result 的答案字段，
      // 保证选项高亮与再次打开纠错弹窗回填的是新答案而非旧值。
      // answer 为空时保留旧值（与父级 BankDrillPage 口径一致），replace 前保证是 string
      //（v0.5.9 体检 P3）
      const nextAnswer = res.question.answer ?? result.answer;
      setResult({
        ...result,
        answer: nextAnswer,
        correct_answer:
          res.question.answer_raw ||
          (res.question.qtype === "judge"
            ? nextAnswer === "A"
              ? "正确"
              : "错误"
            : nextAnswer.replace(/,/g, "、")),
        answer_raw: res.question.answer_raw ?? result.answer_raw,
        explanation: res.question.explanation ?? result.explanation,
      });
    }
    onQuestionUpdated?.(res.question, res.recalibrated_result ?? null);
  };

  function toggle(letter: string) {
    if (result) return;
    // 用户修改选项：旧 attempt_id 对应的提交不再代表当前答案，重试需生成新 ID
    clearAttemptId(attemptIdsRef.current, attemptKey);
    setPicked((p) =>
      multi
        ? p.includes(letter)
        ? p.filter((x) => x !== letter)
        : [...p, letter]
        : [letter],
    );
  }

  async function submit() {
    if (essay && !essayText.trim()) {
      setError("请先填写作答内容");
      return;
    }
    setPending(true);
    setError("");
    // 同一选项/存疑状态/自评状态网络失败后重试复用同一 attempt_id（后端幂等返回原结果）
    const attemptId = getOrCreateAttemptId(attemptIdsRef.current, attemptKey);
    try {
      const r = await api.banks.attempt(
        question.id,
        essay ? [essayText] : picked,
        isDoubtful,
        attemptId,
      );
      if (essay && r.grade_pending) {
        // 主观题先核对参考答案，尚未落库；学员自评后再提交（保留同一 attempt_id 供自评/重试复用）
        setResult(r);
        return;
      }
      clearAttemptId(attemptIdsRef.current, attemptKey);
      setResult(r);
      if (r.ai_explanation && !aiText) {
        setAiText(r.ai_explanation);
        onAiExplained?.(r.ai_explanation);
      }
      onAnswered(r, picked);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setPending(false);
    }
  }

  /** 主观题学员自评：核对参考答案后点「我答对了 / 我答错了」落库 */
  async function submitSelfGrade(selfPassed: boolean, options?: { freshAttemptId?: boolean }) {
    if (selfGrading) return;
    if (options?.freshAttemptId) {
      // 用户已确认改评：放弃旧 attempt_id，以新 ID 落库相反自评结果
      clearAttemptId(attemptIdsRef.current, attemptKey);
      setRegradeConflict(null);
    }
    setSelfGrading(true);
    setError("");
    // 提交期间锁定作答文本，忽略期间可能到达的旧响应覆盖新文本
    const submittedText = essayText;
    // 复用提交/上次自评已生成的 attempt_id：断网重试同 ID 幂等，不重复计数
    const attemptId = getOrCreateAttemptId(attemptIdsRef.current, attemptKey);
    try {
      const r = await api.banks.attempt(
        question.id,
        [submittedText],
        isDoubtful,
        attemptId,
        selfPassed,
      );
      if (r.grade_pending) {
        setError("尚未完成自评，未写入作答记录");
        return;
      }
      clearAttemptId(attemptIdsRef.current, attemptKey);
      setRegradeConflict(null);
      setResult(r);
      if (r.ai_explanation && !aiText) {
        setAiText(r.ai_explanation);
        onAiExplained?.(r.ai_explanation);
      }
      onAnswered(r, []);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        try {
          const persisted = await api.banks.getAttempt(attemptId, question.id);
          if (persisted.passed === selfPassed) {
            clearAttemptId(attemptIdsRef.current, attemptKey);
            setEssayText(persisted.user_answer || "");
            setResult(persisted);
            onAnswered(persisted, []);
          } else {
            setRegradeConflict({ requested: selfPassed, persisted });
          }
        } catch (inner) {
          setError((inner as Error).message || "无法确认上次自评结果");
        }
        return;
      }
      setError((e as Error).message);
    } finally {
      setSelfGrading(false);
    }
  }

  /** 改评冲突保持原结果：回填服务端已落库结果与原始作答文本并同步父级 */
  function keepPersistedSelfGrade() {
    if (!regradeConflict) return;
    clearAttemptId(attemptIdsRef.current, attemptKey);
    setEssayText(regradeConflict.persisted.user_answer || "");
    setResult(regradeConflict.persisted);
    onAnswered(regradeConflict.persisted, []);
    setRegradeConflict(null);
  }

  // 误触撤回：撤销本题最近一次作答（软删，不计入统计），卡片回到未作答态可重新提交
  const [revoking, setRevoking] = useState(false);
  async function revoke() {
    if (!result?.attempt_id || revoking) return;
    setRevoking(true);
    setError("");
    try {
      await api.banks.revokeAttempt(result.attempt_id);
      clearAttemptId(attemptIdsRef.current, attemptKey);
      setResult(null);
      setPicked([]);
      if (essay) setEssayText("");
      setIsDoubtful(false);
      onRevoked?.(curQuestion.id);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setRevoking(false);
    }
  }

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
        picked,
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
        // 用户主动中止：丢弃缓冲，不把半截解析当终稿回调落草稿（v0.5.2 体检 P2）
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
    <div ref={cardRef} className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4 transition-all">
      {regradeConflict && result?.grade_pending && (
        <div
          role="alert"
          className="mb-3 flex flex-wrap items-center gap-2 rounded-lg border border-amber-300 bg-amber-50/70 px-3 py-2 text-xs text-amber-800 dark:border-amber-700 dark:bg-amber-950/30 dark:text-amber-300"
        >
          <span>
            该作答已按「{regradeConflict.persisted.passed ? "答对" : "答错"}」落库，确认改为「
            {regradeConflict.requested ? "答对" : "答错"}」吗？
          </span>
          <Button
            className="!py-1 text-xs"
            disabled={selfGrading}
            onClick={() => void submitSelfGrade(regradeConflict.requested, { freshAttemptId: true })}
          >
            确认改为{regradeConflict.requested ? "答对" : "答错"}
          </Button>
          <Button
            variant="secondary"
            className="!py-1 text-xs"
            disabled={selfGrading}
            onClick={keepPersistedSelfGrade}
          >
            保持原结果
          </Button>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
        <Badge color={multi ? "amber" : curQuestion.qtype === "judge" ? "blue" : "gray"}>
          {TYPE_LABEL[curQuestion.qtype] ?? curQuestion.qtype}
        </Badge>
        {curQuestion.difficulty && <span>难度：{curQuestion.difficulty}</span>}
        {curQuestion.bank_name && <Badge color="blue">📑 {curQuestion.bank_name}</Badge>}
        {result && (
          <button
            type="button"
            onClick={() => setEditModalOpen(true)}
            className="text-gray-400 hover:text-brand-600 dark:hover:text-brand-400 transition text-[11px] flex items-center gap-0.5 ml-1"
            title="题目/答案有误？点击修改"
          >
            <span>✏️</span>
            <span>纠错</span>
          </button>
        )}
        {onAskAssistant && (
          <button
            type="button"
            onClick={() => {
              const judgeStatus = result
                ? result.passed
                  ? "passed"
                  : "failed"
                : "pending";
              onAskAssistant(essay ? [essayText] : picked, judgeStatus);
            }}
            className="text-gray-400 hover:text-brand-600 dark:hover:text-brand-400 transition text-[11px] flex items-center gap-0.5 ml-1"
            title="在右侧 AI 助教中连续追问本题（可让它画导图、关联你学过的课）"
          >
            <span>🤖</span>
            <span>问助教</span>
          </button>
        )}
        <span className="ml-auto flex flex-wrap items-center justify-end gap-2">
          <BankMarkButtons
            question={curQuestion}
            onUpdated={(updated) => {
              setCurQuestion(updated);
              onMarked?.(updated);
            }}
          />
          <span>第 {curQuestion.seq} 题</span>
        </span>
      </div>
      <p className="drill-question-title mt-2 whitespace-pre-wrap font-medium leading-relaxed text-gray-900 dark:text-gray-100">
        {curQuestion.title}
      </p>
      <BankQuestionImages images={curQuestion.images} />

      {essay ? (
        <div className="mt-3">
          <label className="mb-1 block text-xs font-medium text-gray-500 dark:text-gray-400">
            你的作答（核对参考答案后自评）
          </label>
          <textarea
            rows={4}
            value={essayText}
            disabled={
              pending ||
              selfGrading ||
              revoking ||
              !!regradeConflict ||
              (!!result && !result.grade_pending)
            }
            onChange={(e) => {
              // 修改作答内容：旧 attempt_id 不再代表当前答案，需重新生成
              clearAttemptId(attemptIdsRef.current, attemptKey);
              setEssayText(e.target.value);
            }}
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
                disabled={!!result || pending}
                onClick={() => toggle(opt.letter)}
                className={`drill-option-btn flex w-full items-center gap-2.5 rounded-lg border px-3 py-2 text-left transition ${
                  result && result.answer.includes(opt.letter)
                    ? "border-green-400 dark:border-green-600 bg-green-50 dark:bg-green-900/30 text-green-800 dark:text-green-300 font-medium"
                    : isPicked
                      ? "border-brand-500 bg-brand-50 dark:bg-brand-900/30 text-brand-800 dark:text-brand-300 font-medium"
                      : "border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 text-gray-700 dark:text-gray-300 hover:border-gray-300 dark:hover:border-gray-600"
                }`}
              >
                <span
                  className={`drill-option-badge flex shrink-0 items-center justify-center font-bold ${
                    multi ? "rounded" : "rounded-full"
                  } ${
                    isPicked
                      ? "bg-brand-600 text-white"
                      : "bg-gray-100 dark:bg-gray-800 text-gray-500 dark:text-gray-400"
                  }`}
                >
                  {opt.letter}
                </span>
                <span className="flex-1">{opt.text}</span>
              </button>
            );
          })}
        </div>
      )}

      {essay && result?.grade_pending ? (
        <div className="drill-result-banner mt-3 rounded-lg border border-amber-200 bg-amber-50/60 p-3 text-sm dark:border-amber-800 dark:bg-amber-950/20">
          <div className="font-semibold text-amber-800 dark:text-amber-300">
            📖 参考答案（请对照自查后选择）
          </div>
          <div className="mt-2 whitespace-pre-wrap rounded-lg border border-amber-200/70 bg-white/70 p-2.5 text-gray-800 dark:border-amber-900/60 dark:bg-gray-900/60 dark:text-gray-200">
            <MarkdownLite text={result.correct_answer || "（暂无参考答案）"} className="msg-md prose prose-sm max-w-none dark:prose-invert" />
          </div>
          {result.explanation && (
            <div className="drill-explanation-text mt-2 leading-relaxed text-gray-600 dark:text-gray-400">
              <MarkdownLite
                text={result.explanation}
                className="msg-md prose prose-sm max-w-none dark:prose-invert"
              />
            </div>
          )}
          <div className="mt-3 flex flex-wrap items-center gap-2">
                <Button disabled={selfGrading} onClick={() => submitSelfGrade(true)}>
                  ✓ 我答对了
                </Button>
                <Button variant="secondary" disabled={selfGrading} onClick={() => submitSelfGrade(false)}>
                  ✗ 我答错了
                </Button>
                <button
                  type="button"
                  disabled={selfGrading || !!regradeConflict}
                  onClick={() => {
                    // 返回修改作答：旧 attempt_id 不再代表新作答
                    clearAttemptId(attemptIdsRef.current, attemptKey);
                    setRegradeConflict(null);
                    setResult(null);
                  }}
                  className="ml-auto text-[11px] text-gray-400 hover:text-brand-600 dark:hover:text-brand-400 px-1 disabled:opacity-50 disabled:pointer-events-none"
                  title="返回修改作答"
                >
                  ← 修改作答
                </button>
          </div>
        </div>
      ) : result ? (
        <div className="drill-result-banner mt-3 rounded-lg bg-gray-50 dark:bg-gray-800/60 p-3">
          <div className="flex items-center gap-2 flex-wrap">
            <span className={result.passed ? "text-green-700 dark:text-green-400 font-semibold" : "text-red-700 dark:text-red-400 font-semibold"}>
              {essay
                ? result.passed
                  ? "✓ 自评：答对了"
                  : "✗ 自评：答错了"
                : result.passed
                ? "✓ 回答正确"
                : `✗ 回答错误 · 正确答案：${result.correct_answer}`}
            </span>
            {essay && (
              <span className="text-xs text-gray-500 dark:text-gray-400">
                参考答案：{result.correct_answer || "—"}
              </span>
            )}
            {result.is_doubtful && (
              <span className="rounded-full bg-amber-100 dark:bg-amber-950/60 border border-amber-300 dark:border-amber-800 px-2 py-0.5 text-xs text-amber-800 dark:text-amber-300 font-normal">
                🤔 存疑作答（已留存强化）
              </span>
            )}
            <button
              type="button"
              onClick={revoke}
              disabled={revoking}
              className="ml-auto text-[11px] text-gray-400 hover:text-brand-600 dark:hover:text-brand-400 disabled:opacity-50 px-1"
              title="误触提交？撤回本题这次作答（不计入统计，可重新作答）"
            >
              {revoking ? "撤回中…" : "↩ 撤回作答"}
            </button>
          </div>
          {result.explanation && (
            <div className="drill-explanation-text mt-1.5 leading-relaxed text-gray-600 dark:text-gray-400">
              <MarkdownLite
                text={result.explanation}
                className="msg-md prose prose-sm max-w-none dark:prose-invert"
              />
            </div>
          )}

          {/* 回答错误时：提供 AI 深度流式解答 */}
          {!result.passed && (
            <div className="mt-3 border-t border-gray-200/60 dark:border-gray-700/60 pt-3">
              {!aiOpen ? (
                <div className="flex items-center justify-between">
                  <span className="text-xs text-gray-500 dark:text-gray-400">
                    💡 想彻底搞懂为什么做错？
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
                    <div className="py-4 flex items-center justify-center gap-2 text-gray-500 dark:text-gray-400">
                      <div className="flex space-x-1">
                        <span className="h-1.5 w-1.5 rounded-full bg-brand-500 animate-bounce" style={{ animationDelay: "0ms" }} />
                        <span className="h-1.5 w-1.5 rounded-full bg-brand-500 animate-bounce" style={{ animationDelay: "150ms" }} />
                        <span className="h-1.5 w-1.5 rounded-full bg-brand-500 animate-bounce" style={{ animationDelay: "300ms" }} />
                      </div>
                      <span>AI 正在结合题库规则诊断错因与考点…</span>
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
          )}
        </div>
      ) : (
        <div className="mt-3 flex items-center justify-between gap-2 flex-wrap">
          <label className="inline-flex items-center gap-1.5 text-xs text-gray-500 dark:text-gray-400 select-none cursor-pointer">
            <input
              type="checkbox"
              checked={isDoubtful}
              onChange={(e) => {
                // 存疑标记变化同样视为一次新作答意图：不复用旧 attempt_id
                clearAttemptId(attemptIdsRef.current, attemptKey);
                setIsDoubtful(e.target.checked);
              }}
              className="rounded text-brand-600 focus:ring-brand-500"
            />
            <span>🤔 凭运气蒙的 / 不确定</span>
          </label>
          <div className="flex items-center gap-2">
            {multi && picked.length > 0 && !pending && (
              <span className="text-xs text-gray-400 dark:text-gray-500">
                已选 {[...picked].sort().join("、")}
              </span>
            )}
            <Button
              disabled={pending || (essay ? !essayText.trim() : picked.length === 0)}
              onClick={submit}
            >
              {pending ? (
                <>
                  <Spinner className="h-3.5 w-3.5" /> 判定中…
                </>
              ) : essay ? (
                "核对参考答案"
              ) : multi ? (
                "提交（可多选）"
              ) : (
                "提交"
              )}
            </Button>
          </div>
        </div>
      )}
      <ErrorText>{error}</ErrorText>
      {!essay && (
        <div className="mt-2.5 text-[11px] text-gray-400 dark:text-gray-500">
          快捷键：{result ? "Enter / → 下一题" : "1–8 或 A–H 选答案 · Enter 提交"}
        </div>
      )}

      <EditQuestionModal
        open={editModalOpen}
        question={curQuestion}
        initialCorrectAnswer={result?.answer}
        initialExplanation={result?.explanation}
        suggestedAnswer={aiCorrectionMatch || undefined}
        onClose={() => setEditModalOpen(false)}
        onSuccess={handleEditSuccess}
      />
    </div>
  );
}
