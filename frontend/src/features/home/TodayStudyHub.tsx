import { Link, useNavigate } from "react-router-dom";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../lib/api";
import { Button, Spinner } from "../../components/ui";

export function TodayStudyHub() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { data, isLoading, isError } = useQuery({
    queryKey: ["today-study-hub"],
    queryFn: api.study.today,
    staleTime: 10_000,
    // 全局 refetchOnWindowFocus=false、桌面壳常驻首页：不单独开窗口聚焦刷新，
    // 过夜后「今日聚焦/专注 X 分钟」会一直显示昨天数据
    refetchOnWindowFocus: true,
    refetchInterval: 5 * 60 * 1000,
  });

  // 复做操作：跳过今日提示 / 手动加练（hooks 必须在任何条件 return 之前，PRD 前端约定）
  const skipRevisit = useMutation({
    mutationFn: (exerciseId: string) => api.revisit.skip(exerciseId),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["today-study-hub"] }),
  });
  const [showAllRevisit, setShowAllRevisit] = useState(false);
  const addMoreQuery = useQuery({
    queryKey: ["revisit-today-more", showAllRevisit],
    queryFn: () =>
      api.revisit.today(
        showAllRevisit ? Math.max(50, data?.revisit_daily_limit ?? 5) : (data?.revisit_daily_limit ?? 5)
      ),
    enabled: showAllRevisit,
    staleTime: 10_000,
  });

  if (isLoading) {
    return (
      <div className="mb-6 rounded-2xl border border-gray-100 dark:border-gray-800 bg-white/70 dark:bg-gray-800/40 p-4 shadow-2xs flex items-center justify-center gap-2 text-xs text-gray-400">
        <Spinner className="h-4 w-4" /> 正在汇总今日学情行动…
      </div>
    );
  }

  if (isError || !data) return null;

  const hasAction =
    !!data.last_read ||
    (data.hard_bones?.length ?? 0) > 0 ||
    data.bank_wrong_count > 0 ||
    (data.active_misconceptions?.length ?? 0) > 0 ||
    (data.revisit_items?.length ?? 0) > 0;

  const revisitSummary = data.revisit_summary;
  const revisitItems = data.revisit_items ?? [];
  const revisitDueTotal = data.revisit_due_total ?? revisitItems.length;
  const revisitLimit = data.revisit_daily_limit ?? 5;
  const moreItems = addMoreQuery.data?.items ?? [];
  const hasReadBefore = Boolean(data.last_read?.has_read_before);

  return (
    <div className="mb-8 rounded-2xl border border-brand-200/70 dark:border-brand-800/50 bg-gradient-to-br from-brand-50/40 via-white to-indigo-50/30 dark:from-gray-900/60 dark:via-gray-900/40 dark:to-brand-950/30 p-4 sm:p-5 shadow-sm transition-all">
      <div className="flex items-center justify-between pb-3.5 border-b border-gray-100 dark:border-gray-800/80 flex-wrap gap-2">
        <div className="flex items-center gap-2">
          <span className="text-base">✨</span>
          <h2 className="text-sm font-bold text-gray-900 dark:text-gray-100">
            「今天」学习行动中枢
          </h2>
          <span className="rounded-full bg-brand-100 dark:bg-brand-950/60 border border-brand-200 dark:border-brand-800 px-2 py-0.2 text-[10px] font-semibold text-brand-700 dark:text-brand-300">
            今日聚焦
          </span>
        </div>
        {data.today_read_seconds > 0 && (
          <span
            className="text-xs font-medium text-emerald-700 dark:text-emerald-400 bg-emerald-50 dark:bg-emerald-950/40 border border-emerald-200 dark:border-emerald-800 rounded-full px-2.5 py-0.5"
            title="仅统计讲义阅读页活跃时长（含闲置暂停检测）"
          >
            ⏱ 今日阅读专注投入 {Math.round(data.today_read_seconds / 60)} 分钟
          </span>
        )}
      </div>

      <div className="mt-3.5 space-y-3">
        {/* 0. 原关卡隔天复做（v0.6.4 §5.6.1） */}
        {(revisitItems.length > 0 || (revisitSummary?.due_today ?? 0) > 0) && (
          <div className="bg-sky-50/50 dark:bg-sky-950/20 p-3 rounded-xl border border-sky-200/80 dark:border-sky-900/40 text-xs">
            <div className="flex items-center justify-between mb-2 font-semibold text-sky-900 dark:text-sky-200 flex-wrap gap-1.5">
              <span className="flex items-center gap-1.5">
                <span>🔁</span>
                <span>今日复做（到期 {revisitDueTotal} 关，今日推荐上限 {revisitLimit} 道）</span>
              </span>
              <span className="flex items-center gap-1.5 text-[11px] font-normal text-sky-700/80 dark:text-sky-300/80">
                {revisitSummary && (
                  <>
                    <span>待复做 {revisitSummary.waiting}</span>
                    <span>· 需加强 {revisitSummary.need_fix}</span>
                    <span>· 已巩固 {revisitSummary.consolidated}</span>
                  </>
                )}
              </span>
            </div>
            <div className="space-y-1.5">
              {(showAllRevisit && moreItems.length > 0 ? moreItems : revisitItems).map((it) => (
                <div
                  key={it.exercise_id}
                  className="flex flex-wrap items-center justify-between gap-2 bg-white dark:bg-gray-800/90 p-2 rounded-lg border border-sky-100 dark:border-gray-700 shadow-2xs"
                >
                  <button
                    onClick={() => navigate(`/read/${it.document_id}?revisit=${it.exercise_id}`)}
                    className="flex min-w-0 flex-1 items-center gap-2 text-left text-gray-800 dark:text-gray-200 hover:text-sky-700 dark:hover:text-sky-300"
                    title="进入原关卡复做（代码题默认清空编辑区，保留历史提交）"
                  >
                    <span className="shrink-0">{it.status === "need_fix" ? "⚠" : "🔁"}</span>
                    <span className="min-w-0 break-words font-medium">{it.title}</span>
                    <span className="text-[10px] text-gray-400 dark:text-gray-500 whitespace-nowrap shrink-0">
                      连续 {it.streak}/3 · {it.next_date || "—"}
                    </span>
                  </button>
                  <button
                    onClick={() => skipRevisit.mutate(it.exercise_id)}
                    disabled={skipRevisit.isPending}
                    className="text-[11px] text-gray-400 hover:text-gray-600 dark:hover:text-gray-300 underline shrink-0"
                    title="跳过今天这道复做提示（不阻塞新课，逾期保留）"
                  >
                    跳过
                  </button>
                </div>
              ))}
            </div>
            {revisitDueTotal > revisitItems.length && !showAllRevisit && (
              <button
                onClick={() => {
                  setShowAllRevisit(true);
                  queryClient.invalidateQueries({ queryKey: ["revisit-today-more"] });
                }}
                className="mt-2 text-[11px] text-sky-600 dark:text-sky-400 hover:underline font-medium"
              >
                今日还有 {revisitDueTotal - revisitItems.length} 道到期 · 加练查看全部
              </button>
            )}
            {showAllRevisit && (
              <button
                onClick={() => setShowAllRevisit(false)}
                className="mt-2 text-[11px] text-gray-500 dark:text-gray-400 hover:underline"
              >
                收起加练列表
              </button>
            )}
          </div>
        )}

        {/* 1. 继续阅读上次章节 / 冷启动开始研读 */}
        {data.last_read && (
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2.5 bg-white dark:bg-gray-800/90 p-3 rounded-xl border border-gray-100 dark:border-gray-700 shadow-2xs">
            <div className="flex min-w-0 items-start sm:items-center gap-2.5">
              <span className="text-lg shrink-0">📖</span>
              <div className="min-w-0">
                <div className="text-[10px] text-gray-400 dark:text-gray-500">
                  {hasReadBefore ? "继续未完研读" : "开始第一步研读"}
                </div>
                <div className="text-xs font-bold text-gray-900 dark:text-gray-100 break-words">
                  《{data.last_read.course_title}》第 {data.last_read.chapter_index} 章 《{data.last_read.chapter_title}》
                </div>
              </div>
            </div>
            <Button
              variant="primary"
              className="self-end sm:self-auto text-xs !py-1 !px-3 shrink-0 !bg-brand-600 hover:!bg-brand-700 text-white font-medium shadow-2xs"
              onClick={() => navigate(`/read/${data.last_read!.document_id}`)}
            >
              {hasReadBefore ? "秒回阅读 ➔" : "开始研读 ➔"}
            </Button>
          </div>
        )}

        {/* 2. 待攻克硬骨头关卡 */}
        {(data.hard_bones?.length ?? 0) > 0 && (
          <div className="bg-amber-50/50 dark:bg-amber-950/20 p-3 rounded-xl border border-amber-200/80 dark:border-amber-900/40 text-xs">
            <div className="flex items-center justify-between mb-2 font-semibold text-amber-900 dark:text-amber-200">
              <span className="flex items-center gap-1.5">
                <span>🦴</span>
                <span>暂存待攻克硬骨头 ({data.hard_bones?.length ?? 0} 关)</span>
              </span>
            </div>
            <div className="flex flex-wrap gap-2">
              {(data.hard_bones ?? []).map((hb) => (
                <button
                  key={hb.id}
                  onClick={() => navigate(`/read/${hb.document_id}?revisit=${hb.id}`)}
                  className="max-w-full rounded-lg bg-white dark:bg-gray-800 border border-amber-300 dark:border-amber-700 px-2.5 py-1 text-[11px] text-gray-800 dark:text-gray-200 hover:border-amber-500 transition flex items-center gap-1.5 shadow-2xs font-medium"
                  title="直达该关卡并展开练习抽屉"
                >
                  <span className="shrink-0">🎯</span>
                  <span className="break-words text-left">{hb.title}</span>
                  <span className="text-[10px] text-amber-600 shrink-0">➔</span>
                </button>
              ))}
            </div>
          </div>
        )}

        {/* 3. 题库错题待清零 */}
        {data.bank_wrong_count > 0 && (
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2.5 bg-rose-50/40 dark:bg-rose-950/20 p-3 rounded-xl border border-rose-200/60 dark:border-rose-900/40 text-xs">
            <div className="flex min-w-0 items-start sm:items-center gap-2">
              <span className="text-base shrink-0">🎯</span>
              <span className="min-w-0 text-gray-800 dark:text-gray-200 break-words leading-relaxed">
                题库错题待清零：当前共有{" "}
                <strong className="text-rose-600 dark:text-rose-400 font-bold">
                  {data.bank_wrong_count}
                </strong>{" "}
                道待重刷错题
              </span>
            </div>
            <Button
              variant="secondary"
              className="self-end sm:self-auto text-xs !py-1 !px-2.5 border-rose-300 dark:border-rose-800 text-rose-700 dark:text-rose-300 hover:bg-rose-50 dark:hover:bg-rose-900/40 shrink-0 font-medium"
              onClick={() => navigate("/wrongbook")}
            >
              前往错题本 ➔
            </Button>
          </div>
        )}

        {/* 4. 活跃认知盲区 */}
        {(data.active_misconceptions?.length ?? 0) > 0 && (
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2 bg-indigo-50/40 dark:bg-indigo-950/20 p-2.5 rounded-xl border border-indigo-200/60 dark:border-indigo-900/40 text-xs">
            <div className="flex items-center gap-1.5 flex-wrap">
              <span className="font-semibold text-indigo-900 dark:text-indigo-200 flex items-center gap-1">
                <span>🧑‍🎓</span>
                <span>待攻坚认知盲区：</span>
              </span>
              {(data.active_misconceptions ?? []).map((m) =>
                m.source_href ? (
                  <Link
                    key={m.id}
                    to={m.source_href}
                    className="inline-flex items-center gap-1 rounded-md bg-white dark:bg-gray-800 border border-indigo-200 dark:border-indigo-800 px-2 py-0.5 text-[11px] font-medium text-indigo-800 dark:text-indigo-300 transition hover:border-indigo-400 hover:bg-indigo-50 dark:hover:bg-indigo-900/40"
                    title="点击跳转到该盲区出处巩固"
                  >
                    <span>{m.topic}</span>
                    <span className="text-[10px] opacity-70" aria-hidden>↗</span>
                  </Link>
                ) : (
                  <span
                    key={m.id}
                    className="rounded-md bg-white dark:bg-gray-800 border border-indigo-200 dark:border-indigo-800 px-2 py-0.5 text-[11px] font-medium text-indigo-800 dark:text-indigo-300"
                  >
                    {m.topic}
                  </span>
                )
              )}
            </div>
            <button
              onClick={() => navigate("/settings")}
              className="self-end sm:self-auto text-[11px] text-indigo-600 dark:text-indigo-400 hover:underline shrink-0"
            >
              管理档案
            </button>
          </div>
        )}

        {/* 5. 暂无任务时的鼓励提示 */}
        {!hasAction && (
          <div className="py-2 text-center text-xs text-gray-500 dark:text-gray-400">
            🎉 当前无积压任务与硬骨头，状态极佳！继续学习或探索新课程吧。
          </div>
        )}
      </div>
    </div>
  );
}
