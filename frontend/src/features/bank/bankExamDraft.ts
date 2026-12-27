// 模考草稿持久化（v0.6.0）：独立 localStorage key，仅保存 exam 轮次题目（剥离答案/解析）与作答进度
import type { BankQuestion, BankRound } from "../../lib/types";

export interface ExamDraft {
  round: BankRound;
  answers: Record<string, string[]>;
  idx: number;
  remaining: number;
  elapsed: number;
  durationSec: number;
  shuffle: boolean;
  /** issue 07：本次考试每道题已生成（提交失败待重试）的 attempt_id，恢复草稿后同 ID 幂等重试 */
  attemptIds?: Record<string, string>;
  savedAt?: number;
}

const EXAM_DRAFT_PREFIX = "learnflow.bank-exam-draft.";

export const examDraftKey = (bankId: string) => `${EXAM_DRAFT_PREFIX}${bankId}`;

function sanitizeQuestion(q: Partial<BankQuestion>): BankQuestion {
  return {
    id: String(q.id ?? ""),
    seq: Number(q.seq ?? 0),
    qtype:
      q.qtype === "multi" || q.qtype === "judge" || q.qtype === "essay"
        ? q.qtype
        : "single",
    title: String(q.title ?? ""),
    options: Array.isArray(q.options) ? q.options.map((x) => String(x ?? "")) : [],
    difficulty: String(q.difficulty ?? ""),
    images: Array.isArray(q.images)
      ? q.images.filter((s): s is string => typeof s === "string" && s.startsWith("data:image/"))
      : [],
    is_favorite: !!q.is_favorite,
    is_key: !!q.is_key,
    is_slain: !!q.is_slain,
    mastered: !!q.mastered,
    // 明确不保存 answer / answer_raw / explanation / ai_explanation
  };
}

/** 仅保留 exam 模式题目的展示字段，彻底剥离答案与解析，避免草稿泄露或夹带大段解析 */
export function sanitizeExamRound(round: BankRound): BankRound {
  const questions = (Array.isArray(round.questions) ? round.questions : [])
    .filter((q) => q && typeof q === "object" && typeof q.id === "string" && q.id)
    .map((q) => sanitizeQuestion(q));
  return {
    bank_id: round.bank_id,
    mode: "exam",
    questions,
    wrong_pool_size: Number(round.wrong_pool_size ?? 0),
  };
}

export function buildExamDraft(input: {
  round: BankRound;
  answers: Record<string, string[]>;
  idx: number;
  remaining: number;
  elapsed: number;
  durationSec: number;
  shuffle: boolean;
  attemptIds?: Record<string, string>;
}): ExamDraft {
  const attemptIds: Record<string, string> = {};
  if (input.attemptIds && typeof input.attemptIds === "object") {
    for (const [qid, aid] of Object.entries(input.attemptIds)) {
      if (typeof aid === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(aid)) attemptIds[qid] = aid;
    }
  }
  return {
    round: sanitizeExamRound(input.round),
    answers: { ...input.answers },
    idx: Math.max(0, Math.floor(input.idx)),
    remaining: Math.max(0, Math.floor(input.remaining)),
    elapsed: Math.max(0, Math.floor(input.elapsed)),
    durationSec: Math.max(1, Math.floor(input.durationSec)),
    shuffle: !!input.shuffle,
    ...(Object.keys(attemptIds).length > 0 ? { attemptIds } : {}),
    savedAt: Date.now(),
  };
}

/** 校验并归一化读到的草稿（JSON 损坏 / 字段缺失 / 归属不符一律返回 null） */
export function normalizeExamDraft(raw: unknown, bankId: string): ExamDraft | null {
  if (!raw || typeof raw !== "object") return null;
  const d = raw as Partial<ExamDraft>;
  const round = d.round;
  if (
    !round ||
    typeof round !== "object" ||
    round.bank_id !== bankId ||
    round.mode !== "exam" ||
    !Array.isArray(round.questions) ||
    round.questions.length === 0
  ) {
    return null;
  }
  const cleanRound = sanitizeExamRound(round);
  if (cleanRound.questions.length === 0) return null;

  const remaining = Number(d.remaining);
  const elapsed = Number(d.elapsed);
  const durationSec = Number(d.durationSec);
  if (
    !Number.isFinite(remaining) ||
    !Number.isFinite(elapsed) ||
    !Number.isFinite(durationSec) ||
    durationSec <= 0
  ) {
    return null;
  }
  const rawIdx = Number(d.idx);
  const idx = Number.isFinite(rawIdx)
    ? Math.max(0, Math.min(cleanRound.questions.length - 1, Math.floor(rawIdx)))
    : 0;

  const validIds = new Set(cleanRound.questions.map((q) => q.id));
  const qtypeById = new Map(cleanRound.questions.map((q) => [q.id, q.qtype]));
  const answers: Record<string, string[]> = {};
  if (d.answers && typeof d.answers === "object") {
    for (const [qid, val] of Object.entries(d.answers as Record<string, unknown>)) {
      if (!validIds.has(qid) || !Array.isArray(val)) continue;
      const isEssay = qtypeById.get(qid) === "essay";
      const letters = val
        .filter((x): x is string => typeof x === "string")
        .map((x) => (isEssay ? x.trim() : x.trim().toUpperCase()))
        .filter(Boolean);
      if (letters.length > 0) answers[qid] = letters;
    }
  }

  const attemptIds: Record<string, string> = {};
  if (d.attemptIds && typeof d.attemptIds === "object") {
    for (const [qid, aid] of Object.entries(d.attemptIds as Record<string, unknown>)) {
      if (!validIds.has(qid) || typeof aid !== "string") continue;
      if (/^[A-Za-z0-9_-]{1,64}$/.test(aid)) attemptIds[qid] = aid;
    }
  }

  return {
    round: cleanRound,
    answers,
    idx,
    remaining: Math.max(0, Math.floor(remaining)),
    elapsed: Math.max(0, Math.floor(elapsed)),
    durationSec: Math.max(1, Math.floor(durationSec)),
    shuffle: !!d.shuffle,
    ...(Object.keys(attemptIds).length > 0 ? { attemptIds } : {}),
    savedAt: typeof d.savedAt === "number" && Number.isFinite(d.savedAt) ? d.savedAt : undefined,
  };
}

export function loadExamDraft(bankId: string): ExamDraft | null {
  try {
    const raw = localStorage.getItem(examDraftKey(bankId));
    if (!raw) return null;
    return normalizeExamDraft(JSON.parse(raw), bankId);
  } catch {
    // JSON 解析失败 / localStorage 不可用：静默忽略
    return null;
  }
}

export function saveExamDraft(bankId: string, draft: ExamDraft | null): void {
  try {
    if (!draft) localStorage.removeItem(examDraftKey(bankId));
    else localStorage.setItem(examDraftKey(bankId), JSON.stringify(draft));
  } catch {
    // 隐私模式 / 配额满：静默忽略，不影响答题
  }
}

export function clearExamDraft(bankId: string): void {
  saveExamDraft(bankId, null);
}
