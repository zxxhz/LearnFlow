// 打印 / 存为 PDF 视图：A4 纸面排版，表格线框风格，MarkdownLite + KaTeX 渲染题干/选项/答案解析
// 不依赖外部 CDN；打印时通过 visibility 技巧只保留纸面内容，并隐藏工具栏及其他应用 UI
import { useEffect } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { Button, ErrorText, Spinner } from "../../components/ui";
import MarkdownLite from "../../components/MarkdownLite";
import { api } from "../../lib/api";
import type { Bank, BankExportQuestion } from "../../lib/types";
import BankQuestionImages from "./BankQuestionImages";
import { correctAnswerLabel, TYPE_LABEL, visibleOptions } from "./bankUtils";

const PRINT_CSS = `
.bank-print-root { background: #ffffff; color: #111827; }
.bank-print-root .msg-md p { margin: 0.15rem 0; line-height: 1.6; }
.bank-print-root .msg-md ul, .bank-print-root .msg-md ol { margin: 0.25rem 0; }
.bank-print-root .msg-md pre { background: #f3f4f6; color: #111827; }
.bank-print-root .msg-md code { background: #f3f4f6; color: #111827; }
@media print {
  @page { size: A4; margin: 12mm; }
  html, body { background: #ffffff !important; height: auto !important; overflow: visible !important; }
  #root { display: none !important; }
  .bank-print-overlay {
    position: static !important;
    inset: auto !important;
    overflow: visible !important;
    background: #ffffff !important;
    padding: 0 !important;
  }
  .bank-print-toolbar { display: none !important; }
  .bank-print-root {
    position: static !important;
    width: auto !important;
    max-width: none !important;
    margin: 0 !important;
    padding: 0 !important;
    box-shadow: none !important;
    border: none !important;
    border-radius: 0 !important;
  }
  .bank-print-root .msg-md, .bank-print-root .msg-md * {
    color: #111827 !important;
    background-color: transparent !important;
    box-shadow: none !important;
  }
  .bank-print-root .katex, .bank-print-root .katex * { color: #111827 !important; }
  .bank-print-question { break-inside: avoid; page-break-inside: avoid; }
}
`;

export default function BankPrintView({
  bank,
  onClose,
}: {
  bank: Bank;
  onClose: () => void;
}) {
  const { data, isLoading, error } = useQuery({
    queryKey: ["bank-export", bank.id],
    queryFn: () => api.banks.getExportData(bank.id),
    staleTime: 0,
  });

  // Esc 关闭（输入法合成态不关闭；打印对话框打开时浏览器自行处理）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || e.keyCode === 229) return;
      if (window.matchMedia && window.matchMedia("print").matches) return;
      onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return createPortal(
    <div className="bank-print-overlay fixed inset-0 z-[70] overflow-auto bg-gray-100 dark:bg-gray-950">
      <style>{PRINT_CSS}</style>
      <div className="bank-print-toolbar sticky top-0 z-10 flex flex-wrap items-center justify-between gap-2 border-b border-gray-200 bg-white/95 px-4 py-2.5 shadow-sm backdrop-blur dark:border-gray-700 dark:bg-gray-900/95">
        <div className="min-w-0">
          <div className="truncate text-sm font-semibold text-gray-900 dark:text-gray-100">
            🖨 打印预览 · {bank.name}
          </div>
          <div className="text-[11px] text-gray-500 dark:text-gray-400">
            A4 排版，打印对话框中目标选择「另存为 PDF」即可保存为 PDF 文件
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Button
            onClick={() => window.print()}
            disabled={isLoading || !data || data.questions.length === 0}
            className="text-xs"
          >
            🖨 打印 / 存为 PDF
          </Button>
          <Button variant="secondary" onClick={onClose} className="text-xs">
            关闭
          </Button>
        </div>
      </div>

      <div className="flex justify-center p-4">
        <div className="bank-print-page bank-print-root w-full max-w-[210mm] rounded-lg bg-white p-[15mm] text-gray-900 shadow-xl">
          {isLoading ? (
            <div className="flex items-center justify-center gap-2 py-16 text-sm text-gray-500">
              <Spinner /> 正在准备打印内容…
            </div>
          ) : error ? (
            <ErrorText>{(error as Error).message}</ErrorText>
          ) : !data || data.questions.length === 0 ? (
            <div className="py-16 text-center text-sm text-gray-500">题库暂无题目可打印</div>
          ) : (
            <>
              <header className="mb-4 border-b-2 border-gray-800 pb-2">
                <h1 className="text-xl font-bold text-gray-900">{data.name || bank.name}</h1>
                <div className="mt-1 flex flex-wrap justify-between gap-2 text-[11px] text-gray-500">
                  <span>来源：{data.source_file || bank.source_file}</span>
                  <span>
                    共 {data.questions.length} 题 · 导出时间{" "}
                    {(data.exported_at || "").replace("T", " ").slice(0, 19)}
                  </span>
                </div>
              </header>

              {data.questions.map((q, i) => (
                <PrintQuestion key={i} index={i + 1} q={q} />
              ))}
            </>
          )}
        </div>
      </div>
    </div>,
    document.body,
  );
}

function PrintQuestion({ index, q }: { index: number; q: BankExportQuestion }) {
  const opts = visibleOptions(q);
  const answerLabel = correctAnswerLabel(q.qtype, q.answer, q.answer_raw);
  return (
    <section className="bank-print-question mb-3 border border-gray-800 p-3">
      <div className="flex flex-wrap items-baseline gap-2 text-[13px] font-semibold text-gray-900">
        <span>
          {index}. [{TYPE_LABEL[q.qtype] ?? q.qtype}]
          {q.difficulty ? `（难度：${q.difficulty}）` : ""}
        </span>
      </div>
      <div className="mt-1.5 text-[13px]">
        <MarkdownLite text={q.title} className="msg-md" />
      </div>
      <BankQuestionImages
        images={q.images}
        className="!mt-1.5 print:block"
        imgClassName="max-h-[420px]"
      />

      {opts.length > 0 && (
        <table className="mt-2 w-full border-collapse text-[12px]">
          <tbody>
            {opts.map((opt) => (
              <tr key={opt.letter}>
                <td className="w-8 border border-gray-700 px-2 py-1 text-center font-semibold text-gray-900">
                  {opt.letter}
                </td>
                <td className="border border-gray-700 px-2 py-1">
                  <MarkdownLite text={opt.text} className="msg-md" />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <div className="mt-2 border-t border-dashed border-gray-400 pt-1.5 text-[12px]">
        <div className="font-semibold text-gray-900">
          {q.qtype === "essay" ? "✅ 参考答案：" : "✅ 正确答案："}
          {q.qtype === "essay" ? (
            answerLabel && answerLabel !== "—" ? (
              <div className="mt-0.5 whitespace-pre-wrap font-normal">
                <MarkdownLite text={answerLabel} className="msg-md" />
              </div>
            ) : (
              <span className="font-normal text-gray-500">（暂无参考答案）</span>
            )
          ) : (
            <>
              {answerLabel}
              {q.answer && q.answer_raw && q.qtype !== "judge" ? (
                <span className="ml-2 font-normal text-gray-600">（选项 {q.answer.replace(/,/g, "、")}）</span>
              ) : null}
            </>
          )}
        </div>
        <div className="mt-1 text-gray-900">
          <span className="font-semibold">📖 解析：</span>
          {q.explanation && q.explanation.trim() ? (
            <div className="mt-0.5 inline-block w-full align-top">
              <MarkdownLite text={q.explanation} className="msg-md" />
            </div>
          ) : (
            <span className="text-gray-500">（暂无解析）</span>
          )}
        </div>
      </div>
    </section>
  );
}
