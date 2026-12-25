// AI 补答案弹窗：仅补缺 / 全部重写，极简 / 常规解析，展示 updated/failed/remaining/errors
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Button, ErrorText, Input, Modal, Select, Spinner } from "../../components/ui";
import { api } from "../../lib/api";
import type { BankAiFillOut, BankAiFillScope, BankAiFillStyle } from "../../lib/types";

export default function BankAiFillModal({
  open,
  bankId,
  bankName,
  onClose,
}: {
  open: boolean;
  bankId: string;
  bankName: string;
  onClose: () => void;
}) {
  const qc = useQueryClient();
  const [scope, setScope] = useState<BankAiFillScope>("missing");
  const [style, setStyle] = useState<BankAiFillStyle>("normal");
  const [limitText, setLimitText] = useState("20");
  const [result, setResult] = useState<BankAiFillOut | null>(null);
  const [error, setError] = useState("");

  const limit = Math.max(1, Math.min(20, parseInt(limitText, 10) || 20));

  const fill = useMutation({
    mutationFn: () => api.banks.aiFill(bankId, { scope, style, limit }),
    onSuccess: (r) => {
      setResult(r);
      setError("");
      // 补完后答案/解析/错题分组统计都可能变化
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-wrong", bankId] });
      qc.invalidateQueries({ queryKey: ["bank-export", bankId] });
    },
    onError: (e) => setError((e as Error).message),
  });

  function close() {
    // 关闭后重置反馈，避免下次打开误以为是本次结果；配置保留方便继续补
    if (!fill.isPending) {
      setResult(null);
      setError("");
      onClose();
    }
  }

  return (
    <Modal open={open} onClose={close} title="✨ AI 补答案 / 补解析" width="max-w-lg">
      <div className="space-y-3">
        <p className="text-xs text-gray-500 dark:text-gray-400">
          为题库「<span className="font-medium text-gray-700 dark:text-gray-200">{bankName}</span>」批量补全或重写答案与解析。
        </p>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label className="block text-xs text-gray-600 dark:text-gray-300">
            <span className="mb-1 block font-medium">补全范围</span>
            <Select
              value={scope}
              onChange={(e) => setScope(e.target.value as BankAiFillScope)}
              disabled={fill.isPending}
            >
              <option value="missing">仅补缺失（已有答案/解析不动）</option>
              <option value="all">全部重写（覆盖现有答案与解析）</option>
            </Select>
          </label>
          <label className="block text-xs text-gray-600 dark:text-gray-300">
            <span className="mb-1 block font-medium">解析风格</span>
            <Select
              value={style}
              onChange={(e) => setStyle(e.target.value as BankAiFillStyle)}
              disabled={fill.isPending}
            >
              <option value="minimal">极简（解析 ≤30 字依据）</option>
              <option value="normal">常规解析</option>
            </Select>
          </label>
        </div>

        <label className="block text-xs text-gray-600 dark:text-gray-300">
          <span className="mb-1 block font-medium">本次最多处理题数（1–20，超出会自动截断为 20）</span>
          <Input
            type="number"
            min={1}
            max={20}
            value={limitText}
            onChange={(e) => setLimitText(e.target.value)}
            disabled={fill.isPending}
            aria-label="本次最多处理题数"
          />
        </label>

        <div className="rounded-lg border border-amber-200 bg-amber-50/70 p-2.5 text-xs leading-relaxed text-amber-800 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-300">
          ⚠️ 将调用 AI 模型逐题生成答案与解析，可能耗时较久并消耗较多 token；单次最多处理 20 题，题量多时可分批多次点击补全（结果里的「仍缺答案/解析」会显示剩余题数）。
        </div>

        {fill.isPending && (
          <div className="flex items-center gap-2 rounded-lg bg-gray-50 p-3 text-xs text-gray-600 dark:bg-gray-800/60 dark:text-gray-300">
            <Spinner className="h-3.5 w-3.5" />
            AI 正在补全，请耐心等待（不要关闭弹窗）…
          </div>
        )}

        {result && (
          <div className="rounded-lg border border-gray-200 bg-gray-50 p-3 text-xs dark:border-gray-700 dark:bg-gray-800/60">
            <div className="flex flex-wrap gap-x-4 gap-y-1 font-medium text-gray-800 dark:text-gray-200">
              <span className="text-green-700 dark:text-green-400">✅ 成功更新 {result.updated} 题</span>
              <span className={result.failed > 0 ? "text-red-600 dark:text-red-400" : ""}>
                ❌ 失败 {result.failed} 题
              </span>
              <span className="text-gray-600 dark:text-gray-400">📌 仍缺答案/解析 {result.remaining} 题</span>
            </div>
            {result.errors.length > 0 && (
              <div className="mt-2">
                <div className="mb-1 font-medium text-red-600 dark:text-red-400">错误详情：</div>
                <ul className="max-h-36 space-y-0.5 overflow-auto rounded bg-white p-2 text-[11px] text-red-600 dark:bg-gray-900 dark:text-red-400">
                  {result.errors.map((msg, i) => (
                    <li key={i} className="break-words">
                      · {msg}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}

        <ErrorText>{error}</ErrorText>

        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={close} disabled={fill.isPending}>
            关闭
          </Button>
          <Button onClick={() => fill.mutate()} disabled={fill.isPending}>
            {fill.isPending ? (
              <>
                <Spinner className="h-3.5 w-3.5" /> 补全中…
              </>
            ) : (
              "开始 AI 补全"
            )}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
