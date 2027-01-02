// 题库前端共用工具：题型文案、选项展示层乱序（按题库持久化）、答案格式化、时间格式化
import type { BankExportData, BankQuestion, BankQuestionType } from "../../lib/types";

export const TYPE_LABEL: Record<string, string> = {
  single: "单选",
  multi: "多选",
  judge: "判断",
  essay: "简答",
};
export const LETTERS = "ABCDEFGH".split("");

/** 导入题库支持的全部文件后缀（与后端 BANK_EXTENSIONS 对齐） */
export const BANK_FILE_ACCEPT = ".xls,.xlsx,.csv,.json,.md,.markdown,.txt,.pdf";
export const BANK_FILE_SUPPORT_TEXT = ".xls / .xlsx / .csv / .json / .md / .txt / .pdf";

export interface OptionItem {
  letter: string;
  text: string;
}

/** 可选项列表：判断题固定 A=正确 / B=错误；主观题无选项；选择题按列位映射字母并过滤空项。 */
export function visibleOptions(q: { qtype: BankQuestionType; options: string[] }): OptionItem[] {
  if (q.qtype === "essay") return [];
  if (q.qtype === "judge") {
    return [
      { letter: "A", text: "正确" },
      { letter: "B", text: "错误" },
    ];
  }
  return q.options
    .map((text, i) => ({ letter: LETTERS[i] ?? "", text }))
    .filter((o) => o.text && o.letter);
}

function hashString(s: string): number {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

function mulberry32(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/**
 * 展示层选项顺序：开启乱序时仅对单选/多选按 (bankId, questionId) 做确定性洗牌。
 * 字母始终跟随原选项（提交字母仍对应原题），判断题不洗牌；
 * 同一题在任何页面/重进后顺序稳定（固定 seed），避免每次渲染跳动。
 */
export function orderedOptions(
  q: BankQuestion,
  bankId: string,
  shuffle: boolean,
): OptionItem[] {
  const base = visibleOptions(q);
  if (!shuffle || q.qtype === "judge" || q.qtype === "essay" || base.length <= 1) return base;
  const rnd = mulberry32(hashString(`${bankId}:${q.id}`));
  const arr = [...base];
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(rnd() * (i + 1));
    [arr[i], arr[j]] = [arr[j], arr[i]];
  }
  // 洗牌后恰好与原顺序一致时，用户会以为开关失效；循环错位一位（仍确定、稳定）
  if (arr.every((item, i) => item.letter === base[i].letter)) {
    arr.push(arr.shift()!);
  }
  return arr;
}

const SHUFFLE_KEY_PREFIX = "learnflow.bank-shuffle.";
const SPEED_DELAY_KEY = "learnflow.bank-speed-delay";
const EXAM_SIZE_KEY = "learnflow.bank-exam-size";
const EXAM_DURATION_KEY = "learnflow.bank-exam-minutes";

export function getShuffleEnabled(bankId: string): boolean {
  try {
    return localStorage.getItem(SHUFFLE_KEY_PREFIX + bankId) === "1";
  } catch {
    return false;
  }
}

export function setShuffleEnabled(bankId: string, enabled: boolean): void {
  try {
    localStorage.setItem(SHUFFLE_KEY_PREFIX + bankId, enabled ? "1" : "0");
  } catch {
    /* 隐私模式 / 配额满：忽略 */
  }
}

export function getSpeedDelay(): number {
  try {
    const raw = localStorage.getItem(SPEED_DELAY_KEY);
    const n = raw ? parseInt(raw, 10) : NaN;
    if (!isNaN(n) && n >= 1 && n <= 10) return n;
  } catch {
    /* ignore */
  }
  return 3;
}

export function setSpeedDelay(sec: number): void {
  try {
    localStorage.setItem(SPEED_DELAY_KEY, String(Math.max(1, Math.min(10, sec))));
  } catch {
    /* ignore */
  }
}

export function getExamSize(): number {
  try {
    const raw = localStorage.getItem(EXAM_SIZE_KEY);
    const n = raw ? parseInt(raw, 10) : NaN;
    if (!isNaN(n) && n >= 1 && n <= 500) return n;
  } catch {
    /* ignore */
  }
  return 50;
}

export function setExamSize(size: number): void {
  try {
    localStorage.setItem(EXAM_SIZE_KEY, String(Math.max(1, Math.min(500, size))));
  } catch {
    /* ignore */
  }
}

/** 0 = 按题量估算（每题 1 分钟） */
export function getExamMinutes(): number {
  try {
    const raw = localStorage.getItem(EXAM_DURATION_KEY);
    const n = raw ? parseInt(raw, 10) : NaN;
    if (!isNaN(n) && n >= 0 && n <= 600) return n;
  } catch {
    /* ignore */
  }
  return 0;
}

export function setExamMinutes(min: number): void {
  try {
    localStorage.setItem(EXAM_DURATION_KEY, String(Math.max(0, Math.min(600, min))));
  } catch {
    /* ignore */
  }
}

/** 答案字母解析：兼容 "A,C" / "A、C" / "AC" 等写法 */
export function answerLetters(answer: string | undefined | null): string[] {
  if (!answer) return [];
  const raw = answer.toUpperCase().trim();
  if (/^[A-H]+$/.test(raw) && raw.length > 1) {
    // 判断题答案 "AB" 不会出现；多选答案 "AC" 拆成 A、C
    return raw.split("");
  }
  return raw
    .split(/[,，、\s]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/** 正确答案展示文案：优先原答案文本，否则按字母映射（判断 A=正确 / B=错误；主观题为参考答案） */
export function correctAnswerLabel(
  qtype: BankQuestionType | string,
  answer?: string | null,
  answerRaw?: string | null,
): string {
  if (answerRaw && answerRaw.trim()) return answerRaw.trim();
  if (qtype === "essay") return answer?.trim() || "—";
  const letters = answerLetters(answer);
  if (qtype === "judge") {
    if (letters.includes("A")) return "正确";
    if (letters.includes("B")) return "错误";
    return answer?.trim() || "—";
  }
  return letters.length > 0 ? letters.join("、") : "—";
}

export function formatDuration(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h > 0) return `${h} 小时 ${m} 分 ${sec} 秒`;
  if (m > 0) return `${m} 分 ${sec} 秒`;
  return `${sec} 秒`;
}

export function clockText(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  const mm = String(m).padStart(2, "0");
  const ss = String(sec).padStart(2, "0");
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

/** 交卷后为报告匹配缺失的参考答案与解析。 */
export function exportQuestionFor(exp: BankExportData, q: BankQuestion) {
  const bySeq = exp.questions[q.seq - 1];
  if (bySeq && bySeq.title === q.title && bySeq.qtype === q.qtype) return bySeq;
  return exp.questions.find((x) => x.title === q.title && x.qtype === q.qtype) ?? null;
}

const NON_TEXT_INPUT_TYPES = new Set(["checkbox", "radio", "button", "submit", "reset"]);

/** 仅将文本输入控件 / 下拉框 / 可编辑区视为打字目标；checkbox/radio 不阻断刷题快捷键。 */
export function isTextEditingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  if (target.tagName === "TEXTAREA" || target.tagName === "SELECT") return true;
  if (target.tagName === "INPUT") {
    const inputType = (target as HTMLInputElement).type.toLowerCase();
    return !NON_TEXT_INPUT_TYPES.has(inputType);
  }
  return false;
}

/** 焦点位于对话框/模态框内时，全局刷题快捷键应完全避让。 */
export function isInsideModal(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return Boolean(target.closest('[role="dialog"], [aria-modal="true"]'));
}

/** 仅当按钮/链接通过键盘导航获焦（:focus-visible）时放行 Enter；鼠标点击后的残留焦点不拦截。 */
export function isKeyboardFocusedAction(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const actionEl = target.closest("button, a, [role='button']");
  if (!actionEl) return false;
  try {
    return actionEl.matches(":focus-visible");
  } catch {
    return false;
  }
}

/** 执行键盘切题/提交后清理鼠标残留焦点，避免后续回车或空格误触旧按钮。 */
export function blurMouseFocusedControl(): void {
  const el = document.activeElement;
  if (!(el instanceof HTMLElement) || el === document.body) return;
  if (isTextEditingTarget(el) || isKeyboardFocusedAction(el)) return;
  el.blur();
}
