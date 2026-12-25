// 题目三标记切换：收藏 / 重点 / 已斩（调用 mark API，成功后同步父级状态，失败回显错误）
import { useEffect, useState } from "react";
import { api } from "../../lib/api";
import type { BankMarkIn, BankQuestion } from "../../lib/types";

type MarkField = keyof BankMarkIn;

const MARK_DEFS: {
  field: MarkField;
  label: string;
  icon: string;
  activeClass: string;
  title: string;
}[] = [
  {
    field: "is_favorite",
    label: "收藏",
    icon: "⭐",
    activeClass:
      "border-amber-400 bg-amber-50 text-amber-700 dark:border-amber-600 dark:bg-amber-950/40 dark:text-amber-300",
    title: "收藏本题（可在错题区「收藏」分组查看）",
  },
  {
    field: "is_key",
    label: "重点",
    icon: "🔥",
    activeClass:
      "border-purple-400 bg-purple-50 text-purple-700 dark:border-purple-600 dark:bg-purple-950/40 dark:text-purple-300",
    title: "标记为重点（可在错题区「重点」分组查看）",
  },
  {
    field: "is_slain",
    label: "已斩",
    icon: "⚔️",
    activeClass:
      "border-green-400 bg-green-50 text-green-700 dark:border-green-600 dark:bg-green-950/40 dark:text-green-300",
    title: "标记为已斩（收入斩题墙）",
  },
];

export default function BankMarkButtons({
  question,
  onUpdated,
  className = "",
}: {
  question: BankQuestion;
  /** 标记成功后的完整题目（BankWrongQuestionOut 形态） */
  onUpdated?: (question: BankQuestion) => void;
  className?: string;
}) {
  const [flags, setFlags] = useState({
    is_favorite: !!question.is_favorite,
    is_key: !!question.is_key,
    is_slain: !!question.is_slain,
  });
  const [pending, setPending] = useState<MarkField | null>(null);
  const [error, setError] = useState("");

  // 与父级题目状态同步（切题 / 纠错 / 外部刷新）
  useEffect(() => {
    setFlags({
      is_favorite: !!question.is_favorite,
      is_key: !!question.is_key,
      is_slain: !!question.is_slain,
    });
  }, [question.id, question.is_favorite, question.is_key, question.is_slain]);

  async function toggle(field: MarkField) {
    if (pending) return;
    const next = !flags[field];
    setPending(field);
    setError("");
    try {
      const res = await api.banks.markQuestion(question.id, { [field]: next });
      setFlags({
        is_favorite: !!res.question.is_favorite,
        is_key: !!res.question.is_key,
        is_slain: !!res.question.is_slain,
      });
      onUpdated?.(res.question);
    } catch (e) {
      setError((e as Error).message || "标记失败");
    } finally {
      setPending(null);
    }
  }

  return (
    <span className={`inline-flex flex-col gap-0.5 ${className}`}>
      <span className="inline-flex flex-wrap items-center gap-1">
        {MARK_DEFS.map((def) => {
          const active = flags[def.field];
          const busy = pending === def.field;
          return (
            <button
              key={def.field}
              type="button"
              title={def.title}
              disabled={!!pending}
              onClick={(e) => {
                e.stopPropagation();
                toggle(def.field);
              }}
              className={`inline-flex items-center gap-0.5 rounded-full border px-2 py-0.5 text-[11px] font-medium transition disabled:opacity-50 ${
                active
                  ? def.activeClass
                  : "border-gray-200 bg-white text-gray-500 hover:border-gray-300 hover:text-gray-700 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-400 dark:hover:border-gray-600 dark:hover:text-gray-200"
              }`}
            >
              <span>{def.icon}</span>
              <span>{busy ? "…" : def.label}</span>
            </button>
          );
        })}
      </span>
      {error && <span className="text-[11px] text-red-600 dark:text-red-400">标记失败：{error}</span>}
    </span>
  );
}
