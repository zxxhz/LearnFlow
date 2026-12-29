// 仪表盘：课程进度 / 薄弱知识点 / 学习热力图（PRD §5.6）
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../../lib/api";
import { Badge, EmptyState, ErrorText, Spinner } from "../../components/ui";

const STATUS_BADGE: Record<string, { label: string; color: "gray" | "blue" | "green" }> = {
  draft: { label: "草稿", color: "gray" },
  generating: { label: "生成中", color: "blue" },
  ready: { label: "可学习", color: "green" },
};

function MasteryPill({ mastery }: { mastery: number }) {
  const cls =
    mastery >= 80
      ? "bg-green-100 dark:bg-green-900/40 text-green-700 dark:text-green-400"
      : mastery >= 60
        ? "bg-amber-100 dark:bg-amber-900/40 text-amber-700 dark:text-amber-400"
        : "bg-red-100 dark:bg-red-900/40 text-red-700 dark:text-red-400";
  return (
    <span className={`rounded-full px-2 py-0.5 text-[10px] font-bold ${cls}`} title="掌握度：闯关练习通过率">
      掌握 {mastery}%
    </span>
  );
}

function formatCost(cost: number): string {
  if (!Number.isFinite(cost) || cost <= 0) return "¥0.00";
  if (cost < 0.01) return `¥${cost.toFixed(4)}`;
  return `¥${cost.toFixed(2)}`;
}

/** 日期升序数组 → 按周一开列对齐的周列（首列前补空格） */
function toWeekColumns(dates: string[]): (string | null)[][] {
  const firstDow = dates.length
    ? (new Date(dates[0] + "T00:00:00").getDay() + 6) % 7
    : 0;
  const cells: (string | null)[] = [...Array<null>(firstDow), ...dates];
  const cols: (string | null)[][] = [];
  for (let i = 0; i < cells.length; i += 7) cols.push(cells.slice(i, i + 7));
  return cols;
}

export default function DashboardPage() {
  const navigate = useNavigate();
  const [bankWeeks, setBankWeeks] = useState<8 | 16 | 32>(32);
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["dashboard"],
    queryFn: api.dashboard.summary,
  });
  const {
    data: bankData,
    isLoading: bankLoading,
    isError: bankIsError,
    error: bankError,
    refetch: refetchBank,
  } = useQuery({
    queryKey: ["dashboard", "bank-heatmap", bankWeeks],
    queryFn: () => api.dashboard.bankHeatmap(bankWeeks),
  });
  const {
    data: usageData,
    isLoading: usageLoading,
    isError: usageIsError,
    error: usageError,
    refetch: refetchUsage,
  } = useQuery({
    queryKey: ["dashboard", "usage-daily", 30],
    queryFn: () => api.dashboard.usageDaily(30),
  });

  if (isError) {
    return (
      <EmptyState
        icon="⚠️"
        title="仪表盘加载失败"
        hint={(error as Error)?.message ?? "服务暂时不可用，请稍后重试"}
        action={
          <button
            type="button"
            onClick={() => refetch()}
            className="mt-2 rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-1.5 text-sm text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800"
          >
            重试
          </button>
        }
      />
    );
  }

  if (isLoading || !data) {
    return (
      <div className="flex justify-center py-24">
        <Spinner className="h-6 w-6" />
      </div>
    );
  }

  // 题库作答热力图：后端返回本地日升序零填充，按周一开列对齐
  const bankDays = bankData?.days ?? [];
  const bankWeekCols = toWeekColumns(bankDays.map((d) => d.date));
  const bankByDate = new Map(bankDays.map((d) => [d.date, d]));
  const bankToday = bankDays.length ? bankDays[bankDays.length - 1] : null;
  const bankWindowTotal = bankDays.reduce((s, d) => s + d.total, 0);
  const todayWrongCount = bankData?.today_wrong_count ?? 0;
  const todayWrongBanks = bankData?.today_wrong_banks ?? [];
  const bankHeatColor = (date: string | null) => {
    if (!date) return "bg-transparent";
    const total = bankByDate.get(date)?.total ?? 0;
    if (total === 0) return "bg-gray-100 dark:bg-gray-800";
    if (total <= 2) return "bg-green-200";
    if (total <= 5) return "bg-green-400";
    if (total <= 10) return "bg-green-500";
    return "bg-green-700";
  };

  // LLM 用量与费用估算（近 30 天）
  const usageDays = usageData?.days ?? [];
  const usageTotalCalls = usageDays.reduce((s, d) => s + d.calls, 0);
  const usagePromptTokens = usageDays.reduce((s, d) => s + d.prompt_tokens, 0);
  const usageCompletionTokens = usageDays.reduce((s, d) => s + d.completion_tokens, 0);
  const usageCacheHitTokens =
    usageData?.cache_hit_tokens ??
    usageDays.reduce((s, d) => s + (d.cache_hit_tokens ?? 0), 0);
  const usageCacheHitRate =
    usageData?.cache_hit_rate ??
    (usagePromptTokens > 0 ? (usageCacheHitTokens / usagePromptTokens) * 100 : 0);
  const usageTotalCost = usageDays.reduce((s, d) => s + d.estimated_cost, 0);
  const usageMaxTokens = Math.max(
    1,
    ...usageDays.map((d) => d.prompt_tokens + d.completion_tokens),
  );

  // 热力图：83 天补齐并对齐到周一开列
  const days = [...data.heatmap];
  const firstDow = days.length ? (new Date(days[0].date + "T00:00:00").getDay() + 6) % 7 : 0;
  const cells: (string | null)[] = [...Array<null>(firstDow), ...days.map((d) => d.date)];
  const countBy = new Map(days.map((d) => [d.date, d.count]));
  const weeks: (string | null)[][] = [];
  for (let i = 0; i < cells.length; i += 7) weeks.push(cells.slice(i, i + 7));

  const heatColor = (date: string | null) => {
    if (!date) return "bg-transparent";
    const c = countBy.get(date) ?? 0;
    if (c === 0) return "bg-gray-100 dark:bg-gray-800";
    if (c <= 2) return "bg-green-200";
    if (c <= 5) return "bg-green-400";
    if (c <= 10) return "bg-green-500";
    return "bg-green-700";
  };

  // 计算连续学习天数（合并阅读时长日、学习热力图与题库作答活动日）
  const activeDateSet = new Set<string>();
  for (const d of data.study_days) if (d.minutes > 0) activeDateSet.add(d.date);
  for (const d of data.heatmap) if (d.count > 0) activeDateSet.add(d.date);
  for (const d of bankDays) if (d.total > 0) activeDateSet.add(d.date);
  const todayLocal = new Date();
  const fmtLocal = (dt: Date) =>
    `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, "0")}-${String(dt.getDate()).padStart(2, "0")}`;
  let currentStreak = 0;
  const cursor = new Date(todayLocal.getFullYear(), todayLocal.getMonth(), todayLocal.getDate());
  if (!activeDateSet.has(fmtLocal(cursor))) {
    cursor.setDate(cursor.getDate() - 1);
  }
  while (activeDateSet.has(fmtLocal(cursor))) {
    currentStreak += 1;
    cursor.setDate(cursor.getDate() - 1);
  }
  const sortedActive = [...activeDateSet].sort();
  let longestStreak = 0;
  let runStreak = 0;
  let prevTime: number | null = null;
  for (const ds of sortedActive) {
    const t = new Date(`${ds}T00:00:00`).getTime();
    if (prevTime !== null && Math.round((t - prevTime) / 86_400_000) === 1) {
      runStreak += 1;
    } else {
      runStreak = 1;
    }
    if (runStreak > longestStreak) longestStreak = runStreak;
    prevTime = t;
  }

  return (
    <div className="mx-auto max-w-5xl p-8">
      <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">学习仪表盘</h1>

      {/* 课程进度 */}
      <h2 className="mt-8 mb-3 text-base font-semibold text-gray-900 dark:text-gray-100">课程进度</h2>
      {data.courses.length === 0 ? (
        <EmptyState icon="📚" title="还没有课程" hint="从首页创建一门课程开始学习" />
      ) : (
        <div className="space-y-2">
          {data.courses.map((c) => {
            const badge = STATUS_BADGE[c.status] ?? STATUS_BADGE.draft;
            return (
              <Link
                key={c.id}
                to={`/courses/${c.id}`}
                className="block rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-4 py-3 transition hover:border-brand-500"
              >
                <div className="flex items-center justify-between gap-3">
                  <span className="min-w-0 flex-1 truncate text-sm font-medium text-gray-800 dark:text-gray-200">
                    {c.title}
                  </span>
                  <Badge color={badge.color}>{badge.label}</Badge>
                </div>
                <div className="mt-2 flex items-center gap-3">
                  <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800">
                    <div
                      className="h-full rounded-full bg-brand-500"
                      style={{
                        width: `${c.total_chapters ? Math.round((c.done_chapters / c.total_chapters) * 100) : 0}%`,
                      }}
                    />
                  </div>
                  <span className="shrink-0 text-xs text-gray-400 dark:text-gray-500">
                    {c.done_chapters}/{c.total_chapters} 章
                  </span>
                </div>
              </Link>
            );
          })}
        </div>
      )}

      {/* 薄弱知识点（按掌握度升序：闯关练习 + 题库作答综合通过率） */}
      <h2 className="mt-8 mb-3 text-base font-semibold text-gray-900 dark:text-gray-100">薄弱知识点</h2>
      {data.weak_points.length === 0 ? (
        <p className="text-sm text-gray-400 dark:text-gray-500">暂无数据（闯关练习出错或题库错题关联知识点后在这里出现）</p>
      ) : (
        <div className="space-y-2">
          {data.weak_points.map((w, i) => (
            <div
              key={w.knowledge_point_id}
              className="flex items-center justify-between rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-4 py-3"
            >
              <Link to={`/read/${w.document_id}`} className="flex min-w-0 items-center gap-3 hover:text-brand-600">
                <span className="w-5 text-sm font-semibold text-gray-300 dark:text-gray-600">{i + 1}</span>
                <span className="truncate text-sm font-medium text-gray-800 dark:text-gray-200">{w.title}</span>
              </Link>
              <div className="flex shrink-0 items-center gap-2">
                <span
                  title={
                    (w.bank_answered ?? 0) > 0
                      ? `综合掌握度（含题库已作答 ${w.bank_answered} 题${
                          (w.bank_failed ?? 0) > 0 ? `，其中错题 ${w.bank_failed} 题` : ""
                        }）`
                      : "综合掌握度（练习通过率）"
                  }
                >
                  <MasteryPill mastery={w.mastery} />
                </span>
                <div className="flex gap-1.5 text-xs">
                  {w.exercise_fail > 0 && <Badge color="red">错题 {w.exercise_fail} 道</Badge>}
                  {(w.bank_failed ?? 0) > 0 && (
                    <Badge
                      color="amber"
                      title={`题库已作答 ${w.bank_answered ?? 0} 题，最近一次未撤回作答失败或存疑 ${w.bank_failed} 题`}
                    >
                      题库错题 {w.bank_failed} 道
                    </Badge>
                  )}
                </div>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* 学习时长与连续学习天数 */}
      <div className="mt-8 grid gap-4 md:grid-cols-2">
        <div className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
          <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100">阅读时长</h3>
          <div className="mt-1 flex items-baseline gap-2">
            <span className="text-2xl font-bold text-brand-600 dark:text-brand-400">{data.study_minutes_7d}</span>
            <span className="text-xs text-gray-400 dark:text-gray-500">分钟 / 近 7 天</span>
          </div>
          <div className="mt-2 flex h-12 items-end gap-0.5">
            {data.study_days.slice(-30).map((d) => {
              const h = Math.min(100, Math.round((d.minutes / Math.max(30, ...data.study_days.map((x) => x.minutes))) * 100));
              return (
                <div
                  key={d.date}
                  className={`flex-1 rounded-sm ${d.minutes > 0 ? "bg-brand-400" : "bg-gray-100 dark:bg-gray-800"}`}
                  style={{ height: `${d.minutes > 0 ? Math.max(8, h) : 6}%` }}
                  title={`${d.date}：${d.minutes} 分钟`}
                />
              );
            })}
          </div>
        </div>
        <div className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
          <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100">连续学习天数</h3>
          <div className="mt-1 flex items-baseline gap-2">
            <span className="text-2xl font-bold text-emerald-600 dark:text-emerald-400">{currentStreak}</span>
            <span className="text-xs text-gray-400 dark:text-gray-500">天当前连击</span>
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-x-5 gap-y-1 text-xs text-gray-500 dark:text-gray-400">
            <span>
              历史最长 <strong className="text-gray-800 dark:text-gray-200">{longestStreak}</strong> 天
            </span>
            <span>
              累计活跃 <strong className="text-gray-800 dark:text-gray-200">{activeDateSet.size}</strong> 天
            </span>
          </div>
        </div>
      </div>

      {/* LLM Token 用量 */}
      {data.llm_usage ? (
        <div className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
          <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100">Token 用量（近 30 天）</h3>
          <div className="mt-2 flex flex-wrap items-baseline gap-x-6 gap-y-1 text-sm">
            <span className="text-gray-700 dark:text-gray-300">
              输入 <strong>{data.llm_usage.prompt_tokens.toLocaleString()}</strong>
            </span>
            <span className="text-gray-700 dark:text-gray-300">
              输出 <strong>{data.llm_usage.completion_tokens.toLocaleString()}</strong>
            </span>
            <span className="text-gray-400 dark:text-gray-500">共 {data.llm_usage.calls} 次调用</span>
          </div>
          <div className="mt-1.5 flex flex-wrap gap-2 text-[10px] text-gray-400 dark:text-gray-500">
            {data.llm_usage.by_scene.map((s) => (
              <span key={s.scene} className="rounded bg-gray-100 dark:bg-gray-800 px-1.5 py-0.5">
                {s.scene === "generation" ? "生成" : "答疑"} {s.tokens.toLocaleString()}
              </span>
            ))}
          </div>
        </div>
      ) : (
        <div className="mt-4 rounded-xl border border-dashed border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
          <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100">Token 用量（近 30 天）</h3>
          <p className="mt-1 text-xs text-gray-400 dark:text-gray-500">
            暂无用量记录——配置模型并开始生成/答疑后，这里会展示消耗统计。
          </p>
        </div>
      )}

      {/* LLM 用量与费用估算（近 30 天，独立接口与错误分支） */}
      <div className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
            LLM 用量与费用估算（近 30 天）
          </h3>
          {usageData && usageTotalCalls > 0 && (
            <span className="text-[10px] text-gray-400 dark:text-gray-500">
              {usageData.cost_estimated ? "费用为本地估算" : "费用统计"}
            </span>
          )}
        </div>

        {usageIsError ? (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <ErrorText>
              {(usageError as Error)?.message ?? "用量统计加载失败"}
            </ErrorText>
            <button
              type="button"
              onClick={() => refetchUsage()}
              className="rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-2 py-0.5 text-xs text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800"
            >
              重试
            </button>
          </div>
        ) : usageLoading || !usageData ? (
          <div className="mt-3 flex items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
            <Spinner className="h-4 w-4" /> 正在加载用量统计…
          </div>
        ) : usageTotalCalls === 0 ? (
          <p className="mt-1 text-xs text-gray-400 dark:text-gray-500">
            暂无 LLM 用量记录——配置模型并开始生成/答疑后，这里会展示近 30
            天的调用次数、Token 与费用估算。
          </p>
        ) : (
          <>
            <div className="mt-2 flex flex-wrap items-baseline gap-x-6 gap-y-1 text-sm">
              <span className="text-gray-700 dark:text-gray-300">
                调用 <strong>{usageTotalCalls.toLocaleString()}</strong> 次
              </span>
              <span className="text-gray-700 dark:text-gray-300">
                输入 <strong>{usagePromptTokens.toLocaleString()}</strong>
              </span>
              <span className="text-gray-700 dark:text-gray-300">
                输出 <strong>{usageCompletionTokens.toLocaleString()}</strong>
              </span>
              <span className="text-gray-700 dark:text-gray-300">
                缓存命中 <strong>{usageCacheHitTokens.toLocaleString()}</strong>
              </span>
              <span
                className="text-gray-700 dark:text-gray-300"
                title="缓存命中 tokens / 输入 tokens × 100（供应商口径；旧数据按 0 计）"
              >
                缓存命中率{" "}
                <strong>
                  {usageCacheHitTokens > 0 ? `${usageCacheHitRate.toFixed(1)}%` : "—"}
                </strong>
              </span>
              <span className="text-gray-700 dark:text-gray-300">
                估算费用{" "}
                <strong className="text-brand-600">{formatCost(usageTotalCost)}</strong>
              </span>
            </div>

            <div className="mt-3 flex h-16 items-end gap-0.5">
              {usageDays.map((d) => {
                const tokens = d.prompt_tokens + d.completion_tokens;
                const h = Math.min(100, Math.round((tokens / usageMaxTokens) * 100));
                return (
                  <div
                    key={d.date}
                    className={`flex-1 rounded-sm ${
                      tokens > 0
                        ? "bg-brand-400 hover:bg-brand-500"
                        : "bg-gray-100 dark:bg-gray-800"
                    }`}
                    style={{ height: `${tokens > 0 ? Math.max(8, h) : 6}%` }}
                    title={`${d.date}：${d.calls} 次调用 · ${tokens.toLocaleString()} tokens · 缓存命中 ${(
                      d.cache_hit_tokens ?? 0
                    ).toLocaleString()} · 估算 ${formatCost(d.estimated_cost)}`}
                  />
                );
              })}
            </div>
            <div className="mt-1 flex items-center justify-between text-[10px] text-gray-400 dark:text-gray-500">
              <span>{usageDays[0]?.date}</span>
              <span>按日 Token 用量</span>
              <span>{usageDays[usageDays.length - 1]?.date}</span>
            </div>

            <div className="mt-3 overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead>
                  <tr className="border-b border-gray-200 dark:border-gray-700 text-gray-500 dark:text-gray-400">
                    <th className="py-1.5 pr-2 font-medium">模型</th>
                    <th className="py-1.5 pr-2 text-right font-medium">调用</th>
                    <th className="py-1.5 pr-2 text-right font-medium">输入 + 输出 tokens</th>
                    <th className="py-1.5 pr-2 text-right font-medium">缓存命中</th>
                    <th className="py-1.5 text-right font-medium">估算费用 ¥</th>
                  </tr>
                </thead>
                <tbody>
                  {usageData.by_model.map((m) => {
                    const tokens = m.prompt_tokens + m.completion_tokens;
                    return (
                      <tr
                        key={m.model || "unknown"}
                        className="border-b border-gray-100 dark:border-gray-800 last:border-0"
                      >
                        <td className="py-1.5 pr-2 font-medium break-all text-gray-700 dark:text-gray-200">
                          {m.model || "未知模型"}
                        </td>
                        <td className="py-1.5 pr-2 text-right text-gray-600 dark:text-gray-300">
                          {m.calls.toLocaleString()}
                        </td>
                        <td className="py-1.5 pr-2 text-right">
                          <div className="text-gray-700 dark:text-gray-200">
                            {tokens.toLocaleString()}
                          </div>
                          <div className="text-[10px] text-gray-400 dark:text-gray-500">
                            入 {m.prompt_tokens.toLocaleString()} / 出{" "}
                            {m.completion_tokens.toLocaleString()}
                          </div>
                        </td>
                        <td className="py-1.5 pr-2 text-right text-gray-600 dark:text-gray-300">
                          <div>{(m.cache_hit_tokens ?? 0).toLocaleString()}</div>
                          {m.prompt_tokens > 0 && (m.cache_hit_tokens ?? 0) > 0 && (
                            <div className="text-[10px] text-gray-400 dark:text-gray-500">
                              {(((m.cache_hit_tokens ?? 0) / m.prompt_tokens) * 100).toFixed(1)}%
                            </div>
                          )}
                        </td>
                        <td className="py-1.5 text-right font-medium text-gray-700 dark:text-gray-200">
                          {formatCost(m.estimated_cost)}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </>
        )}

        <p className="mt-2 text-[10px] leading-relaxed text-gray-400 dark:text-gray-500">
          说明：
          {usageData?.note ||
            "估算费用为本地估算，仅供参考，以各模型官方账单为准。"}
          {" "}
          （口径与上方「Token 用量（近 30 天）」一致，本卡片补充按日 / 按模型明细与费用估算）
        </p>
      </div>

      {/* 热力图 */}
      <h2 className="mt-8 mb-3 text-base font-semibold text-gray-900 dark:text-gray-100">学习热力图（近 12 周）</h2>
      <div className="overflow-x-auto rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
        <div className="flex gap-1">
          {weeks.map((week, wi) => (
            <div key={wi} className="flex flex-col gap-1">
              {week.map((date, di) => (
                <div
                  key={di}
                  className={`h-3.5 w-3.5 rounded-sm ${heatColor(date)}`}
                  title={date ? `${date}：${countBy.get(date) ?? 0} 次学习动作` : ""}
                />
              ))}
            </div>
          ))}
        </div>
        <div className="mt-2 flex items-center gap-1 text-[10px] text-gray-400 dark:text-gray-500">
          少
          <span className="ml-1 h-3 w-3 rounded-sm bg-gray-100 dark:bg-gray-800" />
          <span className="h-3 w-3 rounded-sm bg-green-200" />
          <span className="h-3 w-3 rounded-sm bg-green-400" />
          <span className="h-3 w-3 rounded-sm bg-green-500" />
          <span className="h-3 w-3 rounded-sm bg-green-700" />
          多
        </div>
      </div>

      {/* 题库作答热力图（独立接口与错误分支） */}
      <h2 className="mt-8 mb-3 text-base font-semibold text-gray-900 dark:text-gray-100">
        题库作答热力图
      </h2>
      <div className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
            题库作答热力图（近 {bankWeeks} 周）
          </h3>
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex overflow-hidden rounded-lg border border-gray-300 dark:border-gray-600">
              {([8, 16, 32] as const).map((w) => (
                <button
                  key={w}
                  type="button"
                  onClick={() => setBankWeeks(w)}
                  className={`px-2 py-0.5 text-xs transition ${
                    bankWeeks === w
                      ? "bg-brand-500 text-white"
                      : "bg-white dark:bg-gray-900 text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800"
                  }`}
                >
                  {w} 周
                </button>
              ))}
            </div>
            <Link
              to="/bank"
              className="text-xs font-medium text-brand-600 hover:underline"
              title="去题库重刷错题"
            >
              去题库重刷错题 →
            </Link>
          </div>
        </div>

        {bankIsError ? (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <ErrorText>
              {(bankError as Error)?.message ?? "题库热力图加载失败"}
            </ErrorText>
            <button
              type="button"
              onClick={() => refetchBank()}
              className="rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-2 py-0.5 text-xs text-gray-600 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-800"
            >
              重试
            </button>
          </div>
        ) : bankLoading || !bankData ? (
          <div className="mt-3 flex items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
            <Spinner className="h-4 w-4" /> 正在加载题库作答…
          </div>
        ) : (
          <>
            <div className="mt-3 flex flex-col gap-4 lg:flex-row lg:items-start">
              <div className="min-w-0 flex-1 overflow-x-auto">
              <div className="flex gap-1">
                {bankWeekCols.map((week, wi) => (
                  <div key={wi} className="flex flex-col gap-1">
                    {week.map((date, di) => {
                      const day = date ? bankByDate.get(date) : null;
                      return (
                        <div
                          key={di}
                          className={`h-3.5 w-3.5 rounded-sm ${bankHeatColor(date)}`}
                          title={
                            date
                              ? `${date}：共 ${day?.total ?? 0} 题 · 答对 ${
                                  day?.correct ?? 0
                                } · 答错 ${day?.wrong ?? 0}`
                              : ""
                          }
                        />
                      );
                    })}
                  </div>
                ))}
              </div>
              <div className="mt-2 flex items-center gap-1 text-[10px] text-gray-400 dark:text-gray-500">
                少
                <span className="ml-1 h-3 w-3 rounded-sm bg-gray-100 dark:bg-gray-800" />
                <span className="h-3 w-3 rounded-sm bg-green-200" />
                <span className="h-3 w-3 rounded-sm bg-green-400" />
                <span className="h-3 w-3 rounded-sm bg-green-500" />
                <span className="h-3 w-3 rounded-sm bg-green-700" />
                多
              </div>
              {bankWindowTotal === 0 && (
                <p className="mt-1.5 text-xs text-gray-400 dark:text-gray-500">
                  近 {bankWeeks} 周暂无题库作答记录——去题库刷一轮试试。
                </p>
              )}
            </div>

            <div className="shrink-0 rounded-lg border border-gray-100 dark:border-gray-800 bg-gray-50/60 dark:bg-gray-800/40 px-3 py-2 lg:w-44">
              <div className="text-xs font-medium text-gray-500 dark:text-gray-400">
                今日题库作答
              </div>
              <div className="mt-2 grid grid-cols-3 gap-2 text-center lg:gap-1">
                <div>
                  <div className="text-base font-bold text-gray-800 dark:text-gray-100">
                    {bankToday?.total ?? 0}
                  </div>
                  <div className="text-[10px] text-gray-400 dark:text-gray-500">总</div>
                </div>
                <div>
                  <div className="text-base font-bold text-green-600 dark:text-green-400">
                    {bankToday?.correct ?? 0}
                  </div>
                  <div className="text-[10px] text-gray-400 dark:text-gray-500">对</div>
                </div>
                <div>
                  <div className="text-base font-bold text-red-600 dark:text-red-400">
                    {bankToday?.wrong ?? 0}
                  </div>
                  <div className="text-[10px] text-gray-400 dark:text-gray-500">错</div>
                </div>
              </div>
              <div className="mt-2 text-[10px] leading-relaxed text-gray-400 dark:text-gray-500">
                按本地日统计未撤回作答；错题可去题库重刷清零。
              </div>
            </div>
            </div>

            <div className="mt-4 border-t border-gray-100 pt-3 dark:border-gray-800">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="text-xs font-medium text-gray-600 dark:text-gray-300">
                  📅 今日错题{" "}
                  <span className="font-bold text-red-600 dark:text-red-400">
                    {todayWrongCount}
                  </span>{" "}
                  题
                </div>
                <span className="text-[10px] text-gray-400 dark:text-gray-500">
                  仅统计最近一次未撤回作答发生在今天且答错/存疑的题，点击题库一键重刷
                </span>
              </div>
              {todayWrongBanks.length > 0 ? (
                <div className="mt-2 flex flex-wrap gap-2">
                  {todayWrongBanks.map((b) => (
                    <button
                      key={b.bank_id}
                      type="button"
                      onClick={() => navigate(`/bank/${b.bank_id}?mode=today_wrong`)}
                      className="inline-flex items-center gap-1 rounded-lg border border-red-200 bg-red-50/70 px-2.5 py-1 text-xs font-medium text-red-700 transition hover:border-red-400 hover:bg-red-100 dark:border-red-900/60 dark:bg-red-950/30 dark:text-red-300 dark:hover:border-red-700 dark:hover:bg-red-950/50"
                      title={`重刷《${b.bank_name}》今日错题`}
                    >
                      <span>📅</span>
                      <span>
                        重刷《{b.bank_name}》今日错题 ({b.count})
                      </span>
                      <span aria-hidden>→</span>
                    </button>
                  ))}
                </div>
              ) : (
                <p className="mt-1.5 text-xs text-gray-400 dark:text-gray-500">
                  今天还没有做错的题，继续保持！去题库刷一轮后这里会出现一键重刷入口。
                </p>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
