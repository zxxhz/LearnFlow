// 模考草稿持久化：独立 localStorage key，仅保存 exam 轮次题目（剥离答案/解析）与作答进度
import type { BankAttemptResult, BankQuestion, BankRound } from "../../lib/types";

export interface ExamDraft {
  round: BankRound;
  /** 仅记录原卷有图的题目。旧草稿没有此字段，恢复时才按卷内 ID 查询。 */
  imageQuestionIds?: string[];
  answers: Record<string, string[]>;
  idx: number;
  remaining: number;
  elapsed: number;
  durationSec: number;
  shuffle: boolean;
  /** 本次考试每道题的 attempt_id，恢复草稿后同 ID 幂等重试 */
  attemptIds?: Record<string, string>;
  /** 交卷过程中已成功落库题目的结果与失败信息 */
  results?: Record<string, BankAttemptResult>;
  submitErrors?: Record<string, string>;
  /** 是否已进入过自动交卷流程 */
  autoSubmit?: boolean;
  savedAt?: number;
}

import { scopedStorageKey } from "../../lib/userStorage";

const EXAM_DRAFT_PREFIX = "learnflow.bank-exam-draft.";
export const examDraftKey = (bankId: string) => scopedStorageKey(EXAM_DRAFT_PREFIX, bankId) || "";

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
    images: [],
    is_favorite: !!q.is_favorite,
    is_key: !!q.is_key,
    is_slain: !!q.is_slain,
    mastered: !!q.mastered,
    // 不保存 answer / answer_raw / explanation / ai_explanation
  };
}

/** 仅保留 exam 模式题目的展示字段，剥离答案与解析 */
export function sanitizeExamRound(round: BankRound): BankRound {
  const questions = (Array.isArray(round.questions) ? round.questions : [])
    .filter((q) => q && typeof q.id === "string" && q.id)
    .map(sanitizeQuestion);
  return {
    bank_id: round.bank_id,
    mode: "exam",
    questions,
    wrong_pool_size: Number(round.wrong_pool_size ?? 0),
  };
}

function pickByIds<T>(
  source: Record<string, T> | undefined,
  validIds: Set<string>,
): Record<string, T> {
  const out: Record<string, T> = {};
  if (!source || typeof source !== "object") return out;
  for (const [qid, val] of Object.entries(source)) {
    if (validIds.has(qid) && val !== undefined) out[qid] = val;
  }
  return out;
}

export function buildExamDraft(input: {
  round: BankRound;
  imageQuestionIds?: string[];
  answers: Record<string, string[]>;
  idx: number;
  remaining: number;
  elapsed: number;
  durationSec: number;
  shuffle: boolean;
  attemptIds?: Record<string, string>;
  results?: Record<string, BankAttemptResult>;
  submitErrors?: Record<string, string>;
  autoSubmit?: boolean;
}): ExamDraft {
  const round = sanitizeExamRound(input.round);
  const validIds = new Set(round.questions.map((q) => q.id));
  const attemptIds = pickByIds(input.attemptIds, validIds);
  const results = pickByIds(input.results, validIds);
  const submitErrors = pickByIds(input.submitErrors, validIds);
  return {
    round,
    imageQuestionIds:
      input.imageQuestionIds ??
      input.round.questions.filter((q) => q.images?.length).map((q) => q.id),
    answers: { ...input.answers },
    idx: Math.max(0, Math.floor(input.idx)),
    remaining: Math.max(0, Math.floor(input.remaining)),
    elapsed: Math.max(0, Math.floor(input.elapsed)),
    durationSec: Math.max(1, Math.floor(input.durationSec)),
    shuffle: !!input.shuffle,
    ...(Object.keys(attemptIds).length > 0 ? { attemptIds } : {}),
    ...(Object.keys(results).length > 0 ? { results } : {}),
    ...(Object.keys(submitErrors).length > 0 ? { submitErrors } : {}),
    ...(input.autoSubmit ? { autoSubmit: true } : {}),
    savedAt: Date.now(),
  };
}

/** 校验并归一化草稿（JSON 损坏 / 归属不符返回 null） */
export function normalizeExamDraft(raw: unknown, bankId: string): ExamDraft | null {
  if (!raw || typeof raw !== "object") return null;
  const d = raw as Partial<ExamDraft>;
  const round = d.round;
  if (
    !round ||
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
  if (!Number.isFinite(remaining) || !Number.isFinite(elapsed) || !Number.isFinite(durationSec) || durationSec <= 0) {
    return null;
  }

  const validIds = new Set(cleanRound.questions.map((q) => q.id));
  const answers = pickByIds(d.answers, validIds);
  const attemptIds = pickByIds(d.attemptIds, validIds);
  const results = pickByIds(d.results, validIds);
  const submitErrors = pickByIds(d.submitErrors, validIds);
  const rawIdx = Number(d.idx);
  return {
    round: cleanRound,
    imageQuestionIds: Array.isArray(d.imageQuestionIds)
      ? d.imageQuestionIds.filter((id) => validIds.has(id))
      : [...validIds],
    answers,
    idx: Number.isFinite(rawIdx) ? Math.max(0, Math.min(cleanRound.questions.length - 1, Math.floor(rawIdx))) : 0,
    remaining: Math.max(0, Math.floor(remaining)),
    elapsed: Math.max(0, Math.floor(elapsed)),
    durationSec: Math.max(1, Math.floor(durationSec)),
    shuffle: !!d.shuffle,
    ...(Object.keys(attemptIds).length > 0 ? { attemptIds } : {}),
    ...(Object.keys(results).length > 0 ? { results } : {}),
    ...(Object.keys(submitErrors).length > 0 ? { submitErrors } : {}),
    ...(d.autoSubmit ? { autoSubmit: true } : {}),
    savedAt: typeof d.savedAt === "number" ? d.savedAt : undefined,
  };
}

export function loadExamDraft(bankId: string): ExamDraft | null {
  try {
    const key = examDraftKey(bankId);
    if (!key) return null;
    const raw = localStorage.getItem(key);
    return raw ? normalizeExamDraft(JSON.parse(raw), bankId) : null;
  } catch {
    return null;
  }
}

export function saveExamDraft(bankId: string, draft: ExamDraft | null): boolean {
  try {
    const key = examDraftKey(bankId);
    if (!key) return false;
    if (!draft) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify(draft));
    return true;
  } catch {
    return false;
  }
}

export function clearExamDraft(bankId: string): void {
  saveExamDraft(bankId, null);
}
