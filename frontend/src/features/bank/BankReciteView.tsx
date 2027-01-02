// 背题模式：直接展示题目 / 选项 / 答案 / 解析，不提交作答，支持上一题 / 下一题浏览
import { useEffect, useState } from "react";
import type { CSSProperties } from "react";
import { Badge, Button } from "../../components/ui";
import MarkdownLite from "../../components/MarkdownLite";
import type { Bank, BankRound, BankQuestion } from "../../lib/types";
import BankMarkButtons from "./BankMarkButtons";
import MathText from "./MathText";
import BankQuestionImages from "./BankQuestionImages";
import {
  TYPE_LABEL,
  answerLetters,
  blurMouseFocusedControl,
  correctAnswerLabel,
  isInsideModal,
  isKeyboardFocusedAction,
  isTextEditingTarget,
  orderedOptions,
} from "./bankUtils";

export default function BankReciteView({
  bank,
  round,
  shuffle,
  fontSize,
  onExit,
}: {
  bank: Bank;
  round: BankRound;
  shuffle: boolean;
  fontSize: number;
  onExit: () => void;
}) {
  const [questions, setQuestions] = useState<BankQuestion[]>(round.questions);
  const [idx, setIdx] = useState(0);
  const current = questions[idx];
  const total = questions.length;

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229 || e.ctrlKey || e.metaKey || e.altKey) return;
      const target = e.target;
      if (isInsideModal(target) || isTextEditingTarget(target)) return;
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        blurMouseFocusedControl();
        setIdx((i) => Math.max(0, i - 1));
      } else if (e.key === "ArrowRight") {
        e.preventDefault();
        blurMouseFocusedControl();
        if (idx < total - 1) setIdx((i) => Math.min(total - 1, i + 1));
      } else if (e.key === "Enter") {
        if (isKeyboardFocusedAction(target)) return;
        e.preventDefault();
        blurMouseFocusedControl();
        if (idx < total - 1) setIdx((i) => Math.min(total - 1, i + 1));
        else onExit();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [idx, total, onExit]);

  if (!current) {
    return (
      <div className="mx-auto max-w-5xl p-8">
        <p className="text-sm text-gray-500 dark:text-gray-400">本轮没有可背诵的题目。</p>
        <Button variant="secondary" className="mt-3" onClick={onExit}>
          ← 返回模式选择
        </Button>
      </div>
    );
  }

  const opts = orderedOptions(current, bank.id, shuffle);
  const correctLetters = answerLetters(current.answer);
  const answerText = correctAnswerLabel(current.qtype, current.answer, current.answer_raw);
  const isEssay = current.qtype === "essay";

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

  return (
    <div className="mx-auto max-w-5xl p-8">
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <Button variant="secondary" onClick={onExit} title="返回模式选择（背题不记录作答）">
          ← 返回模式选择
        </Button>
        <h1 className="min-w-0 flex-1 truncate text-base font-bold text-gray-900 dark:text-gray-100">
          📖 背题模式 · {bank.name}
        </h1>
        <span className="shrink-0 text-xs text-gray-400 dark:text-gray-500">
          {idx + 1} / {total}
        </span>
      </div>
      <div className="mb-2 h-1.5 w-full overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800">
        <div
          className="h-full rounded-full bg-brand-500 transition-all"
          style={{ width: `${((idx + 1) / total) * 100}%` }}
        />
      </div>
      <p className="mb-4 text-xs text-gray-500 dark:text-gray-400">
        背题模式直接展示答案与解析，不提交作答、不影响统计与错题池；可用下方按钮逐题浏览（共 {total} 题）。
      </p>

      <div
        className="drill-content-root"
        style={{ "--drill-font-size": `${fontSize}px` } as CSSProperties}
      >
        <div className="rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-900">
          <div className="flex flex-wrap items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
            <Badge
              color={current.qtype === "multi" ? "amber" : current.qtype === "judge" ? "blue" : "gray"}
            >
              {TYPE_LABEL[current.qtype] ?? current.qtype}
            </Badge>
            {current.bank_name && <Badge color="blue">📑 {current.bank_name}</Badge>}
            {current.difficulty && <span>难度：{current.difficulty}</span>}
            <span className="ml-auto flex flex-wrap items-center justify-end gap-2">
              <BankMarkButtons question={current} onUpdated={handleMarked} />
              <span>第 {current.seq} 题</span>
            </span>
          </div>

          <div className="drill-question-title mt-2 font-medium leading-relaxed text-gray-900 dark:text-gray-100">
            <MathText text={current.title} />
          </div>
          <BankQuestionImages images={current.images} />

          <div className="mt-3 space-y-1.5">
            {opts.map((opt) => {
              const isCorrect = correctLetters.includes(opt.letter);
              return (
                <div
                  key={opt.letter}
                  className={`drill-option-btn flex items-start gap-2.5 rounded-lg border px-3 py-2 ${
                    isCorrect
                      ? "border-green-400 bg-green-50 font-medium text-green-800 dark:border-green-600 dark:bg-green-950/30 dark:text-green-300"
                      : "border-gray-200 bg-gray-50/50 text-gray-600 dark:border-gray-700 dark:bg-gray-800/40 dark:text-gray-400"
                  }`}
                >
                  <span
                    className={`drill-option-badge flex shrink-0 items-center justify-center rounded font-bold ${
                      isCorrect
                        ? "bg-green-600 text-white"
                        : "bg-gray-200 text-gray-600 dark:bg-gray-700 dark:text-gray-300"
                    }`}
                  >
                    {opt.letter}
                  </span>
                  <MathText text={opt.text} className="flex-1 leading-relaxed" />
                  {isCorrect && (
                    <span className="shrink-0 text-[11px] font-semibold text-green-700 dark:text-green-400">
                      ✓ 正确答案
                    </span>
                  )}
                </div>
              );
            })}
          </div>

          <div className="mt-3 rounded-lg border border-green-200 bg-green-50/60 p-3 text-sm dark:border-green-900/60 dark:bg-green-950/20">
            <div className="font-semibold text-green-800 dark:text-green-300">
              {isEssay ? "✅ 参考答案：" : "✅ 正确答案："}
              {isEssay ? (
                <div className="mt-1 whitespace-pre-wrap font-normal text-gray-800 dark:text-gray-200">
                  {answerText ? (
                    <MarkdownLite
                      text={answerText}
                      className="msg-md prose prose-sm max-w-none dark:prose-invert"
                    />
                  ) : (
                    <span className="text-xs text-gray-400 dark:text-gray-500">（暂无参考答案）</span>
                  )}
                </div>
              ) : (
                answerText
              )}
            </div>
            <div className="mt-2 border-t border-green-200/70 pt-2 text-gray-700 dark:border-green-900/60 dark:text-gray-300">
              <div className="mb-1 text-xs font-semibold text-gray-600 dark:text-gray-400">📖 解析</div>
              {current.explanation && current.explanation.trim() ? (
                <MarkdownLite
                  text={current.explanation}
                  className="msg-md prose prose-sm max-w-none dark:prose-invert"
                />
              ) : (
                <span className="text-xs text-gray-400 dark:text-gray-500">（暂无解析）</span>
              )}
            </div>
          </div>
        </div>
      </div>

      <div className="mt-4 flex items-center justify-between gap-2">
        <Button
          variant="secondary"
          disabled={idx <= 0}
          onClick={() => setIdx((i) => Math.max(0, i - 1))}
        >
          ← 上一题
        </Button>
        <span className="text-xs text-gray-400 dark:text-gray-500">
          {idx + 1} / {total} · 背题不记录作答 · 快捷键：← / → / Enter 切题
        </span>
        {idx < total - 1 ? (
          <Button onClick={() => setIdx((i) => Math.min(total - 1, i + 1))}>下一题 →</Button>
        ) : (
          <Button variant="secondary" onClick={onExit}>
            完成浏览 · 返回模式选择
          </Button>
        )}
      </div>
    </div>
  );
}
