// 模考草稿持久化（v0.6.0）：独立 localStorage key，仅保存 exam 轮次题目（剥离答案/解析）与作答进度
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
  /** issue 07：本次考试每道题已生成（提交失败待重试）的 attempt_id，恢复草稿后同 ID 幂等重试 */
  attemptIds?: Record<string, string>;
  /**
   * 提交中断恢复：交卷过程中已成功落库题目的结果与失败信息。
   * 已成功的题保留原 attempt_id 且不会换新 ID 重复提交；失败题仍复用 attempt_id 幂等重试。
   */
  results?: Record<string, BankAttemptResult>;
  submitErrors?: Record<string, string>;
  /** 是否已进入过自动交卷（时间到自动交卷）流程，恢复后仍按自动交卷继续 */
  autoSubmit?: boolean;
  savedAt?: number;
}

/** 交卷进度的轻量持久化结构：只保存 attempt_id 与自动交卷标记，避免被长解析结果挤爆配额 */
export interface ExamSubmitState {
  attemptIds: Record<string, string>;
  autoSubmit?: boolean;
  savedAt?: number;
}

const EXAM_DRAFT_PREFIX = "learnflow.bank-exam-draft.";
const EXAM_SUBMIT_PREFIX = "learnflow.bank-exam-submit.";

export const examDraftKey = (bankId: string) => `${EXAM_DRAFT_PREFIX}${bankId}`;
export const examSubmitKey = (bankId: string) => `${EXAM_SUBMIT_PREFIX}${bankId}`;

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
    // 配图独立存放，localStorage 只保留 imageQuestionIds。
    images: [],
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
  const attemptIds: Record<string, string> = {};
  if (input.attemptIds && typeof input.attemptIds === "object") {
    for (const [qid, aid] of Object.entries(input.attemptIds)) {
      if (typeof aid === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(aid)) attemptIds[qid] = aid;
    }
  }
  const questionIds = new Set(
    (Array.isArray(input.round.questions) ? input.round.questions : [])
      .map((q) => (q && typeof q.id === "string" ? q.id : ""))
      .filter(Boolean),
  );
  // 仅保存属于本卷题目的结果/错误，避免草稿夹带其它题库或过期脏数据
  const results: Record<string, BankAttemptResult> = {};
  if (input.results && typeof input.results === "object") {
    for (const [qid, r] of Object.entries(input.results)) {
      if (questionIds.has(qid) && r && typeof r === "object" && typeof r.attempt_id === "string") {
        results[qid] = r;
      }
    }
  }
  const submitErrors: Record<string, string> = {};
  if (input.submitErrors && typeof input.submitErrors === "object") {
    for (const [qid, msg] of Object.entries(input.submitErrors)) {
      if (questionIds.has(qid) && typeof msg === "string" && msg) submitErrors[qid] = msg;
    }
  }
  return {
    round: sanitizeExamRound(input.round),
    imageQuestionIds: input.imageQuestionIds ??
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
  const results: Record<string, BankAttemptResult> = {};
  if (d.results && typeof d.results === "object") {
    for (const [qid, r] of Object.entries(d.results as Record<string, unknown>)) {
      if (!validIds.has(qid) || !r || typeof r !== "object") continue;
      const candidate = r as Partial<BankAttemptResult>;
      if (typeof candidate.attempt_id !== "string" || !candidate.attempt_id) continue;
      results[qid] = {
        attempt_id: candidate.attempt_id,
        passed: !!candidate.passed,
        is_doubtful: !!candidate.is_doubtful,
        user_answer: typeof candidate.user_answer === "string" ? candidate.user_answer : undefined,
        answer: typeof candidate.answer === "string" ? candidate.answer : "",
        correct_answer: typeof candidate.correct_answer === "string" ? candidate.correct_answer : "",
        answer_raw: typeof candidate.answer_raw === "string" ? candidate.answer_raw : "",
        explanation: typeof candidate.explanation === "string" ? candidate.explanation : "",
        ai_explanation:
          typeof candidate.ai_explanation === "string" ? candidate.ai_explanation : undefined,
      };
    }
  }
  const submitErrors: Record<string, string> = {};
  if (d.submitErrors && typeof d.submitErrors === "object") {
    for (const [qid, msg] of Object.entries(d.submitErrors as Record<string, unknown>)) {
      if (validIds.has(qid) && typeof msg === "string" && msg) submitErrors[qid] = msg;
    }
  }

  return {
    round: cleanRound,
    imageQuestionIds: Array.isArray(d.imageQuestionIds)
      ? [...new Set(d.imageQuestionIds.filter((id) => validIds.has(id)))]
      : [...validIds],
    answers,
    idx,
    remaining: Math.max(0, Math.floor(remaining)),
    elapsed: Math.max(0, Math.floor(elapsed)),
    durationSec: Math.max(1, Math.floor(durationSec)),
    shuffle: !!d.shuffle,
    ...(Object.keys(attemptIds).length > 0 ? { attemptIds } : {}),
    ...(Object.keys(results).length > 0 ? { results } : {}),
    ...(Object.keys(submitErrors).length > 0 ? { submitErrors } : {}),
    ...(d.autoSubmit ? { autoSubmit: true } : {}),
    savedAt: typeof d.savedAt === "number" && Number.isFinite(d.savedAt) ? d.savedAt : undefined,
  };
}

export function loadExamDraft(bankId: string): ExamDraft | null {
  try {
    const raw = localStorage.getItem(examDraftKey(bankId));
    if (!raw) return null;
    const draft = normalizeExamDraft(JSON.parse(raw), bankId);
    if (!draft) return null;
    const submitState = loadExamSubmitState(bankId);
    if (submitState) {
      return {
        ...draft,
        ...(Object.keys(attemptIdsOf(draft.attemptIds, submitState.attemptIds)).length > 0
          ? { attemptIds: attemptIdsOf(draft.attemptIds, submitState.attemptIds) }
          : {}),
        ...(submitState.autoSubmit ? { autoSubmit: true } : {}),
      };
    }
    return draft;
  } catch {
    // JSON 解析失败 / localStorage 不可用：静默忽略
    return null;
  }
}

function attemptIdsOf(
  a: Record<string, string> | undefined,
  b: Record<string, string> | undefined,
): Record<string, string> {
  const merged: Record<string, string> = {};
  for (const source of [a, b]) {
    if (!source || typeof source !== "object") continue;
    for (const [qid, aid] of Object.entries(source)) {
      if (typeof aid === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(aid)) merged[qid] = aid;
    }
  }
  return merged;
}

/** 保存模考草稿；返回是否成功（配额满/隐私模式失败时调用方需感知） */
export function saveExamDraft(bankId: string, draft: ExamDraft | null): boolean {
  try {
    if (!draft) localStorage.removeItem(examDraftKey(bankId));
    else localStorage.setItem(examDraftKey(bankId), JSON.stringify(draft));
    return true;
  } catch {
    // 隐私模式 / 配额满：返回失败由调用方决定是否继续
    return false;
  }
}

export function clearExamDraft(bankId: string): void {
  saveExamDraft(bankId, null);
  clearExamSubmitState(bankId);
}

export function loadExamSubmitState(bankId: string): ExamSubmitState | null {
  try {
    const raw = localStorage.getItem(examSubmitKey(bankId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<ExamSubmitState> | null;
    if (!parsed || typeof parsed !== "object") return null;
    const attemptIds = attemptIdsOf(parsed.attemptIds, undefined);
    if (Object.keys(attemptIds).length === 0 && !parsed.autoSubmit) return null;
    return {
      attemptIds,
      ...(parsed.autoSubmit ? { autoSubmit: true } : {}),
      savedAt:
        typeof parsed.savedAt === "number" && Number.isFinite(parsed.savedAt)
          ? parsed.savedAt
          : undefined,
    };
  } catch {
    return null;
  }
}

/** 保存轻量交卷进度（全部待提交 attempt_id）；返回是否成功，失败时调用方不得发请求 */
export function saveExamSubmitState(bankId: string, state: ExamSubmitState): boolean {
  try {
    const payload: ExamSubmitState = {
      attemptIds: { ...state.attemptIds },
      ...(state.autoSubmit ? { autoSubmit: true } : {}),
      savedAt: Date.now(),
    };
    localStorage.setItem(examSubmitKey(bankId), JSON.stringify(payload));
    return true;
  } catch {
    return false;
  }
}

/** 首次交卷原子保存：轻量进度与含最新作答/全部 attempt_id 的主草稿一起落盘。
 *  主草稿保存失败时回滚刚写入的轻量进度，避免刷新后恢复「旧答案 + 新 ID」自动续交。 */
export function saveExamSubmitStart(
  bankId: string,
  draft: ExamDraft,
  state: ExamSubmitState,
): boolean {
  if (!saveExamSubmitState(bankId, state)) return false;
  if (!saveExamDraft(bankId, draft)) {
    clearExamSubmitState(bankId);
    return false;
  }
  return true;
}

export function clearExamSubmitState(bankId: string): void {
  try {
    localStorage.removeItem(examSubmitKey(bankId));
  } catch {
    /* ignore */
  }
}
