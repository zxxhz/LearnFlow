// 单块渲染：markdown HTML + KaTeX（同步）+ Shiki（代码，动态加载）+ 划线高亮 + 代码运行（PRD §5.8）
// 顺序约定：KaTeX 先于高亮（偏移以最终 textContent 为准，创建标注时同一 DOM）
// 代码块带头部栏：语言徽章区分（Python 绿 / C++ 靛 / Plot 紫）；代码默认就地可编辑（Jupyter
// 单元格式）——Shiki 高亮层在下、透明输入层叠在上，运行/持久化走既有执行链路，可一键重置回原文
import { useEffect, useMemo, useRef, useState } from "react";
import renderMathInElement from "katex/contrib/auto-render";
import { api } from "../../lib/api";
import type { AdhdMode, Annotation, CodeExecution, ExecStatus } from "../../lib/types";
import type { ParsedBlock } from "../../lib/markdown";
import { highlightCode } from "../../lib/highlight";
import { sanitizeSvg } from "../../lib/sanitize";
import { applyHighlights } from "./highlight";

const DELIMITERS = [
  { left: "$$", right: "$$", display: true },
  { left: "\\[", right: "\\]", display: true },
  { left: "$", right: "$", display: false },
  { left: "\\(", right: "\\)", display: false },
];

const RUNNABLE_LANGS = new Set(["python", "py", "python3", "cpp", "c++", "cxx", "cc"]);
const PLOT_LANGS = new Set(["plot", "math-plot", "绘图"]);

const EXEC_BADGE: Record<ExecStatus, { label: string; cls: string }> = {
  success: { label: "✅ 运行成功", cls: "text-green-700 dark:text-green-400" },
  runtime_error: { label: "❌ 运行出错", cls: "text-red-700 dark:text-red-400" },
  timeout: { label: "⏱ 运行超时（10s 上限）", cls: "text-amber-700 dark:text-amber-400" },
  compile_error: { label: "🔧 编译失败", cls: "text-red-700 dark:text-red-400" },
  compiler_missing: { label: "⚠️ 未安装编译器", cls: "text-amber-700 dark:text-amber-400" },
  error: { label: "❌ 沙箱异常", cls: "text-red-700 dark:text-red-400" },
};

// 语言徽章：视觉上区分代码块语言（也覆盖不可运行的普通代码块）
const LANG_BADGE: Record<string, { label: string; cls: string }> = {
  python: { label: "PYTHON", cls: "border-emerald-300 bg-emerald-50 text-emerald-700" },
  py: { label: "PYTHON", cls: "border-emerald-300 bg-emerald-50 text-emerald-700" },
  python3: { label: "PYTHON", cls: "border-emerald-300 bg-emerald-50 text-emerald-700" },
  cpp: { label: "C++", cls: "border-indigo-300 bg-indigo-50 text-indigo-700" },
  "c++": { label: "C++", cls: "border-indigo-300 bg-indigo-50 text-indigo-700" },
  cxx: { label: "C++", cls: "border-indigo-300 bg-indigo-50 text-indigo-700" },
  cc: { label: "C++", cls: "border-indigo-300 bg-indigo-50 text-indigo-700" },
  plot: { label: "PLOT", cls: "border-violet-300 bg-violet-50 text-violet-700" },
  "math-plot": { label: "PLOT", cls: "border-violet-300 bg-violet-50 text-violet-700" },
  绘图: { label: "PLOT", cls: "border-violet-300 bg-violet-50 text-violet-700" },
};
const LANG_FALLBACK = { label: "", cls: "border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/50 text-gray-500 dark:text-gray-400" };

interface Props {
  block: ParsedBlock;
  sectionId: string | undefined;
  annotations: Annotation[];
  activeAnnId: string | null;
  onOpenAnnotation: (a: Annotation) => void;
  flashSectionId: string | null;
  execution: CodeExecution | null;
  running: boolean;
  runError: string;
  onRun: (sectionId: string, lang: string, code: string) => void;
  adhdMode?: AdhdMode;
  pIndex?: number;
  onReviseSection?: (sectionId: string, raw: string) => void;
  /** 是否允许运行代码（沙箱执行）；云端与非桌面管理端为 false */
  interactive?: boolean;
  /** 是否允许调用数学绘图与 AI 修正（默认 true；云端/局域网均支持） */
  canPlot?: boolean;
}


function stripFence(raw: string): { lang: string; code: string } {
  const lines = raw.replace(/\r\n/g, "\n").split("\n");
  const first = lines[0] ?? "";
  const lang = first.replace(/^```/, "").trim().split(/\s+/)[0] || "text";
  let end = lines.length;
  if ((lines[end - 1] ?? "").trim() === "```") end -= 1;
  return { lang, code: lines.slice(1, end).join("\n") };
}

/** 收集划线 mark 的文本偏移区间（输入层接管点击后，用光标位置反查命中的标注）。 */
function collectMarkRanges(root: HTMLElement): { id: string; start: number; end: number }[] {
  const open = new Map<HTMLElement, { start: number; length: number }>();
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let offset = 0;
  let node: Node | null;
  while ((node = walker.nextNode())) {
    let el = node.parentElement;
    while (el && el !== root) {
      if (el.tagName === "MARK" && el.classList.contains("hl") && el.dataset.annId) {
        const cur = open.get(el) ?? { start: offset, length: 0 };
        cur.length += (node.textContent ?? "").length;
        open.set(el, cur);
        break;
      }
      el = el.parentElement;
    }
    offset += (node.textContent ?? "").length;
  }
  return [...open.entries()].map(([el, { start, length }]) => ({
    id: el.dataset.annId!,
    start,
    end: start + length,
  }));
}

function ExecResultPanel({ execution }: { execution: CodeExecution }) {
  const badge = EXEC_BADGE[execution.status] ?? EXEC_BADGE.error;
  return (
    <div className="mt-2 rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-900/95 p-3 text-xs">
      <div className="mb-1.5 flex items-center gap-3">
        <span className={`font-medium ${badge.cls} text-gray-100`}>{badge.label}</span>
        <span className="text-gray-400 dark:text-gray-500">
          退出码 {execution.exit_code ?? "-"} · {execution.duration_ms ?? 0}ms ·{" "}
          {new Date(execution.created_at).toLocaleTimeString("zh-CN")}
        </span>
      </div>
      {execution.stdout && (
        <pre className="max-h-60 overflow-auto whitespace-pre-wrap rounded bg-black/40 p-2 font-mono text-[12px] leading-5 text-green-200">
          {execution.stdout}
        </pre>
      )}
      {execution.stderr && (
        <pre className="mt-1.5 max-h-60 overflow-auto whitespace-pre-wrap rounded bg-black/40 p-2 font-mono text-[12px] leading-5 text-red-300">
          {execution.stderr}
        </pre>
      )}
    </div>
  );
}

/** compiler_missing 的就地补救：一键装便携版 g++（装在软件目录），装完提示重跑。 */
function CompilerInstallCta() {
  const [phase, setPhase] = useState<"idle" | "installing" | "done" | "error">("idle");
  const [percent, setPercent] = useState(0);
  const [message, setMessage] = useState("");

  useEffect(() => {
    if (phase !== "installing") return;
    let cancelled = false;
    const timer = setInterval(async () => {
      try {
        const st = (await api.runtime.installStatus()).components.cpp;
        if (cancelled) return;
        setPercent(st.percent);
        setMessage(st.message);
        if (st.state === "done") setPhase("done");
        if (st.state === "error") setPhase("error");
      } catch {
        /* 网络抖动等下个周期重试 */
      }
    }, 1200);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [phase]);

  const start = async () => {
    setPhase("installing");
    setPercent(0);
    setMessage("准备下载…");
    try {
      await api.runtime.install("cpp");
    } catch (e) {
      setPhase("error");
      setMessage((e as Error).message);
    }
  };

  if (phase === "done") {
    return (
      <p className="mt-1.5 rounded-lg border border-green-200 dark:border-green-800 bg-green-50 dark:bg-green-900/30 px-3 py-2 text-xs text-green-700 dark:text-green-400">
        ✅ {message}，重新点击上方「▶ 运行」即可。
      </p>
    );
  }
  if (phase === "installing") {
    return (
      <div className="mt-1.5 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-3 py-2">
        <div className="h-1.5 overflow-hidden rounded-full bg-gray-200 dark:bg-gray-700">
          <div className="h-full rounded-full bg-brand-500 transition-all" style={{ width: `${Math.max(2, percent)}%` }} />
        </div>
        <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">⬇ 正在安装便携版 g++（装在软件目录，不影响系统）：{message}</p>
      </div>
    );
  }
  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-2 rounded-lg border border-amber-200 bg-amber-50 dark:bg-amber-900/30 px-3 py-2">
      <span className="text-xs text-amber-700 dark:text-amber-400">
        {phase === "error" ? `❌ ${message}` : "缺少 C++ 编译器？可以一键安装便携版 g++（装在软件目录，不影响系统）。"}
      </span>
      <button
        onClick={start}
        className="rounded-md border border-amber-300 dark:border-amber-700 bg-white dark:bg-gray-900 px-2 py-1 text-xs font-medium text-amber-700 dark:text-amber-400 transition hover:bg-amber-100"
      >
        {phase === "error" ? "重试安装" : "⬇ 一键安装"}
      </button>
    </div>
  );
}

export default function BlockView({
  block,
  sectionId,
  annotations,
  activeAnnId,
  onOpenAnnotation,
  flashSectionId,
  execution,
  running,
  runError,
  onRun,
  adhdMode = "off",
  pIndex = 0,
  onReviseSection,
  interactive = true,
  canPlot = true,
}: Props) {
  const innerRef = useRef<HTMLDivElement>(null);
  const codeRef = useRef<HTMLDivElement>(null);
  const taRef = useRef<HTMLTextAreaElement>(null);
  const markRangesRef = useRef<{ id: string; start: number; end: number }[]>([]);
  const [plotSvg, setPlotSvg] = useState<string>("");
  const [plotBusy, setPlotBusy] = useState(false);
  const [plotErr, setPlotErr] = useState("");
  // 力扣/Jupyter 式编辑：draft 非空表示用户改过代码（运行即持久化，重开文档由 execution 回显）
  const [draft, setDraft] = useState<string | null>(null);
  const adoptedExecId = useRef<string | null>(null);
  const html = block.html;

  const isContentBlock = block.type !== "heading" && block.type !== "code";
  const adhdClass = useMemo(() => {
    if (!isContentBlock || adhdMode === "off") return "";
    if (adhdMode === "a") {
      return `adhd-para adhd-color-${(pIndex ?? 0) % 12} px-4 py-3 my-2.5`;
    }
    if (adhdMode === "b") {
      return "adhd-para adhd-mode-b px-4 py-3 my-2.5";
    }
    return "";
  }, [isContentBlock, adhdMode, pIndex]);


  const annKey = useMemo(
    // 指纹必须含 exact 全文：编辑标注后 exact 变了但长度相同（status/color 不变）时，
    // 仅长度指纹会漏判，旧高亮残留到新文本上
    () => annotations.map((a) => `${a.id}:${a.status}:${a.color}:${a.exact}`).join("|"),
    [annotations]
  );
  const isCode = block.type === "code";
  const { lang, code } = useMemo(() => (isCode ? stripFence(block.raw) : { lang: "", code: "" }), [block.raw, isCode]);
  const langKey = lang.toLowerCase();
  const runnable = interactive && isCode && RUNNABLE_LANGS.has(langKey);
  const plottable = canPlot && isCode && PLOT_LANGS.has(langKey);
  const displayCode = draft ?? code;
  const modified = draft !== null && draft !== code;
  const badge = LANG_BADGE[langKey] ?? LANG_FALLBACK;

  // 回显上次执行的代码（重开文档显示你上次提交的版本）
  useEffect(() => {
    if (!execution || adoptedExecId.current === execution.id) return;
    adoptedExecId.current = execution.id;
    if (draft === null && execution.code && execution.code !== code) {
      setDraft(execution.code);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [execution]);

  const doPlot = async () => {
    if (plotBusy || !plottable) return;
    setPlotBusy(true);
    setPlotErr("");
    try {
      // 使用编辑后的代码重绘，而非初始代码
      const res = await api.math.render({ expressions: displayCode });
      setPlotSvg(res.svg);
    } catch (e) {
      setPlotErr((e as Error).message);
    } finally {
      setPlotBusy(false);
    }
  };

  // 绘图失败后的一键 AI 自修：把原表达式与报错交给 LLM 只修正函数行，成功即就地替换
  const [fixBusy, setFixBusy] = useState(false);
  const doFixPlot = async () => {
    if (fixBusy || !plottable) return;
    setFixBusy(true);
    setPlotErr("");
    try {
      const res = await api.math.fix({ expressions: displayCode, error: plotErr });
      setDraft(res.expressions);
      setPlotSvg(res.svg);
    } catch (e) {
      setPlotErr((e as Error).message);
    } finally {
      setFixBusy(false);
    }
  };

  // 自动执行初次绘图：利用 IntersectionObserver 在滑到/接近该代码块（300px 提前量）时自动绘制；
  // 仅依赖源文本 code（不在用户每敲一个字时重触发绘图，编辑后通过「重新绘图」按钮按需渲染）。
  const plotSvgRef = useRef(plotSvg);
  plotSvgRef.current = plotSvg;
  useEffect(() => {
    if (!plottable || plotSvgRef.current) return;
    const target = innerRef.current || codeRef.current;
    if (!target) return;

    let cancelled = false;
    if (typeof IntersectionObserver === "undefined") {
      setPlotBusy(true);
      setPlotErr("");
      api.math
        .render({ expressions: code })
        .then((res) => {
          if (!cancelled) setPlotSvg(res.svg);
        })
        .catch((e) => {
          if (!cancelled) setPlotErr((e as Error).message);
        })
        .finally(() => {
          if (!cancelled) setPlotBusy(false);
        });
      return () => {
        cancelled = true;
      };
    }

    const observer = new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        if (entry && entry.isIntersecting) {
          observer.disconnect();
          if (cancelled || plotSvgRef.current) return;
          setPlotBusy(true);
          setPlotErr("");
          api.math
            .render({ expressions: code })
            .then((res) => {
              if (!cancelled) setPlotSvg(res.svg);
            })
            .catch((e) => {
              if (!cancelled) setPlotErr((e as Error).message);
            })
            .finally(() => {
              if (!cancelled) setPlotBusy(false);
            });
        }
      },
      { rootMargin: "300px" }
    );
    observer.observe(target);
    return () => {
      cancelled = true;
      observer.disconnect();
    };
  }, [plottable, code]);

  // KaTeX（非代码块，同步渲染）
  useEffect(() => {
    if (isCode || !innerRef.current) return;
    renderMathInElement(innerRef.current, { delimiters: DELIMITERS, throwOnError: false });
  }, [html, isCode]);

  // 划线高亮（非代码块，KaTeX 之后按 textContent 偏移定位）
  useEffect(() => {
    const el = innerRef.current;
    if (isCode || !el || !sectionId) return;
    applyHighlights(el, annotations);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [html, annKey, isCode, sectionId]);

  // 代码块：Shiki 高亮 + 划线 mark + 偏移区间，一次完成（编辑时随 displayCode 重跑）
  const activeAnnIdRef = useRef(activeAnnId);
  activeAnnIdRef.current = activeAnnId;
  useEffect(() => {
    const el = codeRef.current;
    if (!isCode || !el || !sectionId) return;
    let cancelled = false;
    (async () => {
      let inner: string;
      try {
        // 按需加载（shiki/core + 指定语言/主题）：`import("shiki")` 会拉全量
        // 279 个语言分块约 12MB 进安装包；正文代码块语言有限，未注册语言回落纯文本
        inner = await highlightCode(displayCode + "\n", lang);
      } catch {
        inner = `<pre><code>${escapeHtml(displayCode)}\n</code></pre>`;
      }
      if (cancelled) return;
      el.innerHTML = inner;
      el.classList.toggle("ann-code-flag", annotations.some((a) => a.status === "active"));
      applyHighlights(el, annotations);
      markRangesRef.current = collectMarkRanges(el);
      // 编辑代码重建 innerHTML 会抹掉活动标注高亮，重建完成后按最新 activeAnnId 补套
      if (activeAnnIdRef.current) {
        el.querySelector(`mark[data-ann-id="${activeAnnIdRef.current}"]`)?.classList.add("hl-active");
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [displayCode, lang, isCode, annKey, sectionId]);

  // 活动标注高亮：仅切换 mark 类名，避免因打开/关闭标注卡而整块重新 Shiki 高亮
  useEffect(() => {
    for (const el of [codeRef.current, innerRef.current]) {
      if (!el) continue;
      el.querySelector("mark.hl-active")?.classList.remove("hl-active");
      if (activeAnnId) {
        el.querySelector(`mark[data-ann-id="${activeAnnId}"]`)?.classList.add("hl-active");
      }
    }
  }, [activeAnnId, html, isCode, annKey]);

  // 输入层接管点击：光标位置落在某个 mark 区间 → 打开对应标注卡
  const onCodeClick = () => {
    const pos = taRef.current?.selectionStart;
    if (pos == null) return;
    const hit = markRangesRef.current.find((r) => pos >= r.start && pos <= r.end);
    if (!hit) return;
    const ann = annotations.find((a) => a.id === hit.id);
    if (ann) onOpenAnnotation(ann);
  };

  // Tab 键插入 4 空格（编辑体验）
  const onCodeKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key !== "Tab" || e.shiftKey) return;
    e.preventDefault();
    const ta = e.currentTarget;
    const { selectionStart, selectionEnd } = ta;
    const next = displayCode.slice(0, selectionStart) + "    " + displayCode.slice(selectionEnd);
    setDraft(next);
    requestAnimationFrame(() => ta.setSelectionRange(selectionStart + 4, selectionStart + 4));
  };

  const onClick = (e: React.MouseEvent) => {
    const target = (e.target as HTMLElement).closest("mark.hl") as HTMLElement | null;
    if (target?.dataset.annId) {
      const ann = annotations.find((a) => a.id === target.dataset.annId);
      if (ann) onOpenAnnotation(ann);
    }
  };

  if (!sectionId) {
    // 无锚定 code 块此前返回空壳 div：Shiki effect 对无 sectionId 早退永不填充，
    // 代码整块消失（体检 P2）。与普通块一样走 html 兜底（markdown-it 产出的
    // <pre><code> 至少内容可见），并加虚线弱标记提示该块未锚定（编辑/运行不可用）
    return isCode ? (
      <div
        className="code-block my-3 rounded-lg border border-dashed border-gray-300 dark:border-gray-700 opacity-90"
        dangerouslySetInnerHTML={{ __html: html }}
      />
    ) : (
      <div className={`doc-content ${adhdClass}`} dangerouslySetInnerHTML={{ __html: html }} />
    );
  }


  const flash = flashSectionId === sectionId;

  if (isCode) {
    return (
      <div className="relative my-3">
        <div className="flex items-center justify-between gap-2 rounded-t-lg border border-b-0 border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/50 px-3 py-1.5">
          <span
            className={`rounded border px-1.5 py-0.5 text-[10px] font-bold tracking-widest ${badge.cls}`}
          >
            {badge.label || lang.toUpperCase() || "CODE"}
          </span>
          <div className="flex items-center gap-1.5">
            {!interactive && RUNNABLE_LANGS.has(langKey) && (
              <span
                className="rounded border border-amber-200 dark:border-amber-800 bg-amber-50 dark:bg-amber-950/30 px-1.5 py-0.5 text-[10px] text-amber-700 dark:text-amber-300"
                title="当前环境仅支持代码展示与编辑，不提供代码运行"
              >
                当前不可运行
              </span>
            )}
            {modified && (
              <>
                <span className="text-[10px] text-amber-600 dark:text-amber-400">已修改</span>
                <button
                  onClick={() => setDraft(null)}
                  className="rounded-md border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-2 py-0.5 text-xs text-gray-600 dark:text-gray-400 transition hover:bg-gray-100 dark:hover:bg-gray-800"
                  title="放弃修改，恢复文档中的原始代码"
                >
                  ↺ 重置
                </button>
              </>
            )}
            {runnable && (
              <button
                onClick={() => onRun(sectionId, langKey, displayCode)}
                disabled={running}
                className="rounded-md bg-green-700/90 px-2.5 py-1 text-xs font-medium text-white transition hover:bg-green-700 disabled:opacity-50"
                title={`运行${modified ? "修改后的" : ""} ${lang} 代码（限时 10s）`}
              >
                {running ? "运行中…" : "▶ 运行"}
              </button>
            )}
            {plottable && (
              <button
                onClick={doPlot}
                disabled={plotBusy}
                className="rounded-md bg-violet-700/90 px-2.5 py-1 text-xs font-medium text-white transition hover:bg-violet-700 disabled:opacity-50 flex items-center gap-1.5"
                title="用 SymPy + Matplotlib 绘制函数图像（默认区间 [-10, 10]，可直接在代码块内编辑函数表达式）"
              >
                {plotBusy ? (
                  <>
                    <span className="inline-block h-3 w-3 animate-spin rounded-full border-2 border-white border-t-transparent" />
                    <span>绘制中…</span>
                  </>
                ) : plotSvg ? (
                  "📐 重新绘图"
                ) : (
                  "📐 绘图"
                )}
              </button>
            )}
            {onReviseSection && sectionId && (
              <button
                type="button"
                onClick={() => onReviseSection(sectionId, block.raw)}
                className="rounded-md border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 px-2 py-0.5 text-xs text-gray-500 hover:text-brand-600 dark:hover:text-brand-400 transition"
                title="对本代码块提出质疑或请求重写"
              >
                🚩 质疑/重写
              </button>
            )}
          </div>
        </div>
        {/* Jupyter 单元格：Shiki/划线渲染层在下定高度，透明 textarea 叠在上直接编辑 */}
        <div className={`code-cell relative ${flash ? "outline outline-2 outline-brand-400" : ""}`}>
          <div ref={codeRef} data-section-id={sectionId} className="code-block with-header" />
          <textarea
            ref={taRef}
            value={displayCode}
            onChange={(e) => setDraft(e.target.value)}
            onClick={onCodeClick}
            onKeyDown={onCodeKeyDown}
            spellCheck={false}
            aria-label={`${lang} 代码（可直接编辑）`}
          />
        </div>
        {plotBusy && !plotSvg && (
          <div className="mt-2 flex items-center gap-2 rounded-lg border border-violet-200 dark:border-violet-800/60 bg-violet-50/60 dark:bg-violet-950/30 px-3.5 py-3 text-xs text-violet-700 dark:text-violet-300">
            <span className="inline-block h-3.5 w-3.5 animate-spin rounded-full border-2 border-current border-t-transparent" />
            <span>📐 正在自动绘制坐标系曲线图…</span>
          </div>
        )}
        {runError && <p className="mt-1 text-xs text-red-600 dark:text-red-400">{runError}</p>}
        {plotErr && (
          <div className="mt-1 flex flex-wrap items-center gap-2">
            <p className="text-xs text-red-600 dark:text-red-400">{plotErr}</p>
            <button
              type="button"
              onClick={doFixPlot}
              disabled={fixBusy}
              className="rounded-md border border-violet-300 dark:border-violet-700 bg-violet-50 dark:bg-violet-950/40 px-2 py-0.5 text-[11px] font-medium text-violet-700 dark:text-violet-300 transition hover:bg-violet-100 dark:hover:bg-violet-900/40 disabled:opacity-50"
              title="让 AI 根据报错自动修正函数表达式并重绘"
            >
              {fixBusy ? "🤖 AI 修正中…" : "🤖 AI 修正"}
            </button>
          </div>
        )}
        {plotSvg && (
          <div className="mt-2 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-3 shadow-sm">
            <div className="mb-1.5 flex items-center justify-between text-xs text-gray-400 dark:text-gray-500">
              <span>📐 函数图像（SymPy + Matplotlib）</span>
              {modified && <span className="text-[11px] text-amber-600 dark:text-amber-400">代码已修改，可点击「重新绘图」刷新</span>}
            </div>
            <div className="plot-svg [&_svg]:h-auto [&_svg]:max-w-full dark:invert-[.9] dark:hue-rotate-180 dark:rounded" dangerouslySetInnerHTML={{ __html: sanitizeSvg(plotSvg) }} />
          </div>
        )}
        {execution && <ExecResultPanel execution={execution} />}
        {execution?.status === "compiler_missing" && <CompilerInstallCta />}
      </div>
    );
  }

  return (
    <div className="group relative">
      {onReviseSection && sectionId && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onReviseSection(sectionId, block.raw);
          }}
          className="opacity-0 group-hover:opacity-100 group-focus-within:opacity-100 focus-visible:opacity-100 transition-opacity absolute right-0 -top-5 z-10 inline-flex items-center gap-1 whitespace-nowrap rounded-md border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 px-2 py-0.5 text-[11px] text-gray-500 hover:text-brand-600 dark:text-gray-400 dark:hover:text-brand-400 shadow-xs select-none"
          title="对本段落提出质疑或重写建议"
        >
          <span>🚩</span>
          <span>质疑/重写</span>
        </button>
      )}
      <div
        ref={innerRef}
        data-section-id={sectionId}
        className={`doc-content ${adhdClass} ${flash ? "outline outline-2 outline-brand-400 rounded-lg" : ""}`}
        dangerouslySetInnerHTML={{ __html: html }}
        onClick={onClick}
      />
    </div>
  );

}

function escapeHtml(s: string): string {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
