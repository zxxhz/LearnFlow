// 错题本：最近一次作答未通过或标为存疑的练习（跨课程），重刷通过后自动出池
// v0.5.0：接入统一 AI 助教——错题卡「问 AI 助教」打开 document 会话，与对应章节阅读页上下文延续
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../../lib/api";
import { EmptyState, Spinner } from "../../components/ui";
import ExerciseCard from "../reader/ExerciseCard";
import AssistantPanel from "../../components/AssistantPanel";
import { ReaderAssistantContext } from "../reader/assistantContext";
import { markPageAssistantOpen } from "../../lib/pageAssistant";
import FontSizeControl from "../../components/FontSizeControl";
import { useFontSize } from "../../lib/fontSize";
import { showToast } from "../../lib/toast";
import type { AssistantSceneContext, ExerciseKind } from "../../lib/types";

const KIND_LABEL: Record<string, string> = {
  code: "代码题",
  choice: "单选",
  fill: "填空",
  math: "数学题",
  concept: "概念题",
};

export default function WrongBookPage() {
  const { data, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["exercises-wrongbook"],
    queryFn: api.exercises.wrongbook,
  });
  const banksQuery = useQuery({
    queryKey: ["banks"],
    queryFn: () => api.banks.list(),
    staleTime: 30_000,
  });
  const banksWithWrong = useMemo(() => {
    const list = banksQuery.data ?? [];
    return list
      .filter((b) => (b.stats?.wrong_count ?? 0) > 0)
      .sort((a, b) => (b.stats?.wrong_count ?? 0) - (a.stats?.wrong_count ?? 0));
  }, [banksQuery.data]);
  const bankWrongTotal = useMemo(
    () => banksWithWrong.reduce((sum, b) => sum + (b.stats?.wrong_count ?? 0), 0),
    [banksWithWrong]
  );

  // 轻量筛选：题型 / 知识点 / 仅看存疑 / 关键词
  const [kindFilter, setKindFilter] = useState<"all" | ExerciseKind>("all");
  const [kpFilter, setKpFilter] = useState<string>("all");
  const [doubtfulOnly, setDoubtfulOnly] = useState(false);
  const [keyword, setKeyword] = useState("");

  const kpOptions = useMemo(() => {
    const set = new Set<string>();
    for (const e of data ?? []) {
      set.add(e.kp_title ?? "（知识点已删除）");
    }
    return [...set];
  }, [data]);

  const filtered = useMemo(() => {
    const list = data ?? [];
    const kw = keyword.trim().toLowerCase();
    return list.filter((e) => {
      if (kindFilter !== "all" && e.kind !== kindFilter) return false;
      const kpLabel = e.kp_title ?? "（知识点已删除）";
      if (kpFilter !== "all" && kpLabel !== kpFilter) return false;
      if (doubtfulOnly && !e.latest_attempt?.is_doubtful) return false;
      if (kw) {
        const hay = `${e.title} ${e.task_md} ${kpLabel}`.toLowerCase();
        if (!hay.includes(kw)) return false;
      }
      return true;
    });
  }, [data, kindFilter, kpFilter, doubtfulOnly, keyword]);

  // 设置页口径：错题练习字号走 drill 档（与题库练习一致），course 档是阅读正文
  const { fontSize, setFontSize } = useFontSize("drill");

  // 统一助教：document 会话（与该题所属章节的阅读页共用连续上下文）
  const [assistant, setAssistant] = useState<{
    scene: AssistantSceneContext;
    label: string;
  } | null>(null);
  const [closing, setClosing] = useState(false);
  // 关闭动画定时器须可取消：关后 300ms 内再开时陈旧回调会把面板再次关掉（v0.5.1 体检 P2）
  const assistantCloseTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const closeAssistant = useCallback(() => {
    setClosing(true);
    if (assistantCloseTimerRef.current) clearTimeout(assistantCloseTimerRef.current);
    assistantCloseTimerRef.current = setTimeout(() => {
      assistantCloseTimerRef.current = null;
      setAssistant(null);
      markPageAssistantOpen(false);
      setClosing(false);
    }, 300);
  }, []);
  const assistantApi = useMemo(
    () => ({
      openAssistant: (scene: AssistantSceneContext, label: string) => {
        if (assistantCloseTimerRef.current) {
          clearTimeout(assistantCloseTimerRef.current);
          assistantCloseTimerRef.current = null;
        }
        setClosing(false);
        setAssistant({ scene, label });
        markPageAssistantOpen(true);
      },
    }),
    []
  );

  useEffect(() => {
    if (!assistant) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || e.keyCode === 229) return;
      if (closing) return;
      closeAssistant();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [assistant, closing, closeAssistant]);

  useEffect(() => {
    return () => markPageAssistantOpen(false);
  }, []);

  const hasCourseWrong = Boolean(data && data.length > 0);
  const hasFilters =
    kindFilter !== "all" || kpFilter !== "all" || doubtfulOnly || keyword.trim().length > 0;

  return (
    <ReaderAssistantContext.Provider value={assistantApi}>
      <div className="mx-auto max-w-5xl p-4 sm:p-8">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">📕 错题本</h1>
              {hasCourseWrong && (
                <span className="whitespace-nowrap rounded-full bg-red-50 px-2.5 py-0.5 text-xs font-medium text-red-700 dark:bg-red-950/50 dark:text-red-300">
                  共 {data!.length} 题
                </span>
              )}
            </div>
            <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
              收录课程章节练习与小测中最近一次未通过或标为存疑的题，重刷通过且取消存疑后自动移出。
            </p>
          </div>
          {hasCourseWrong && (
            <FontSizeControl value={fontSize} onChange={setFontSize} defaultValue={15} label="字号" />
          )}
        </div>

        {/* 题库错题引导卡：统一使用「待重刷错题」口径，胶囊直达错题分组区 */}
        <div className="mt-4 rounded-xl border border-gray-200 bg-white px-4 py-3 text-xs dark:border-gray-700 dark:bg-gray-900">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-gray-600 dark:text-gray-300">
              {banksQuery.isLoading ? (
                "题库刷题的错题单独保存在各题库中，正在读取题库错题数…"
              ) : banksQuery.isError ? (
                "题库刷题的错题单独保存在各题库中（错题数读取失败），可前往题库查看。"
              ) : bankWrongTotal > 0 ? (
                <>
                  题库刷题的错题单独保存在各题库中，当前共有{" "}
                  <strong className="font-semibold text-red-600 dark:text-red-400">
                    {bankWrongTotal}
                  </strong>{" "}
                  道待重刷错题（最近一次未通过或存疑，分布于 {banksWithWrong.length} 个题库）。
                </>
              ) : (
                "题库刷题的错题单独保存在各题库中，当前题库暂无待重刷错题。"
              )}
            </span>
            <Link
              to="/bank"
              className="shrink-0 font-medium text-brand-600 hover:underline dark:text-brand-400"
            >
              前往题库刷题 →
            </Link>
          </div>
          {!banksQuery.isLoading && !banksQuery.isError && banksWithWrong.length > 0 && (
            <div className="mt-2.5 flex flex-wrap items-center gap-2">
              {banksWithWrong.slice(0, 5).map((b) => (
                <Link
                  key={b.id}
                  to={`/bank/${b.id}?tab=wrong`}
                  className="inline-flex max-w-full items-center gap-1 rounded-full border border-gray-200 bg-gray-50 px-2.5 py-1 text-xs text-gray-700 transition hover:border-brand-300 hover:bg-brand-50 hover:text-brand-700 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-200 dark:hover:border-brand-700 dark:hover:bg-brand-950/40 dark:hover:text-brand-300"
                  title="直达该题库的错题分组区"
                >
                  <span className="truncate">
                    {b.bank_course_name ? `${b.bank_course_name} · ` : ""}
                    {b.name}
                  </span>
                  <span className="shrink-0 text-red-600 dark:text-red-400">
                    ({b.stats.wrong_count} 题)
                  </span>
                </Link>
              ))}
              {banksWithWrong.length > 5 && (
                <Link
                  to="/bank"
                  className="text-xs text-gray-500 hover:text-brand-600 hover:underline dark:text-gray-400 dark:hover:text-brand-400"
                >
                  查看全部 {banksWithWrong.length} 个题库
                </Link>
              )}
            </div>
          )}
        </div>

        {/* 课程错题轻量筛选栏 */}
        {hasCourseWrong && (
          <div className="mt-4 flex flex-wrap items-center gap-2 rounded-xl border border-gray-200 bg-gray-50/60 p-2.5 text-xs dark:border-gray-700 dark:bg-gray-900/60">
            <input
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              placeholder="搜索题目 / 知识点…"
              className="min-w-[160px] flex-1 rounded-lg border border-gray-200 bg-white px-2.5 py-1.5 text-xs text-gray-800 focus:border-brand-500 focus:outline-none dark:border-gray-700 dark:bg-gray-800 dark:text-gray-200"
            />
            <select
              value={kindFilter}
              onChange={(e) => setKindFilter(e.target.value as "all" | ExerciseKind)}
              aria-label="按题型筛选"
              className="rounded-lg border border-gray-200 bg-white px-2 py-1.5 text-xs text-gray-700 focus:border-brand-500 focus:outline-none dark:border-gray-700 dark:bg-gray-800 dark:text-gray-200"
            >
              <option value="all">全部题型</option>
              <option value="code">代码题</option>
              <option value="choice">单选</option>
              <option value="fill">填空</option>
              <option value="math">数学题</option>
              <option value="concept">概念题</option>
            </select>
            {kpOptions.length > 1 && (
              <select
                value={kpFilter}
                onChange={(e) => setKpFilter(e.target.value)}
                aria-label="按知识点筛选"
                className="max-w-[180px] rounded-lg border border-gray-200 bg-white px-2 py-1.5 text-xs text-gray-700 focus:border-brand-500 focus:outline-none dark:border-gray-700 dark:bg-gray-800 dark:text-gray-200"
              >
                <option value="all">全部知识点</option>
                {kpOptions.map((kp) => (
                  <option key={kp} value={kp}>
                    {kp}
                  </option>
                ))}
              </select>
            )}
            <label className="inline-flex cursor-pointer select-none items-center gap-1.5 rounded-lg border border-gray-200 bg-white px-2.5 py-1.5 text-gray-700 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-200">
              <input
                type="checkbox"
                checked={doubtfulOnly}
                onChange={(e) => setDoubtfulOnly(e.target.checked)}
                className="rounded text-amber-600 focus:ring-amber-500"
              />
              <span>仅看存疑</span>
            </label>
            {hasFilters && (
              <button
                type="button"
                onClick={() => {
                  setKindFilter("all");
                  setKpFilter("all");
                  setDoubtfulOnly(false);
                  setKeyword("");
                }}
                className="text-xs text-brand-600 hover:underline dark:text-brand-400"
              >
                清空筛选
              </button>
            )}
            {hasFilters && (
              <span className="ml-auto text-[11px] text-gray-400 dark:text-gray-500">
                显示 {filtered.length}/{data!.length}
              </span>
            )}
          </div>
        )}

        {isLoading ? (
          <div className="mt-10 flex justify-center">
            <Spinner />
          </div>
        ) : isError ? (
          <EmptyState
            icon="⚠️"
            title="错题本加载失败"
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
        ) : !hasCourseWrong ? (
          bankWrongTotal > 0 ? (
            <EmptyState
              icon="📚"
              title="暂无课程练习错题"
              hint={`课程章节练习与小测目前没有待重刷错题，可点击上方题库胶囊继续清零 ${bankWrongTotal} 道题库错题。`}
            />
          ) : (
            <EmptyState
              icon="🎉"
              title="暂无课程错题"
              hint="课程章节练习与小测里做错或标为存疑的题会自动收集到这里。"
            />
          )
        ) : filtered.length === 0 ? (
          <EmptyState icon="🔎" title="没有符合筛选条件的错题" hint="尝试调整题型、知识点或清空关键词。" />
        ) : (
          <div
            className="mt-4 space-y-4 exercise-drawer-root"
            style={{ "--course-font-size": `${fontSize}px` } as React.CSSProperties}
          >
            {filtered.map((e) => {
              const isDoubtfulPassed = Boolean(
                e.latest_attempt?.passed && e.latest_attempt?.is_doubtful
              );
              return (
                <div key={e.id}>
                  <div className="mb-1 flex flex-wrap items-center justify-between gap-2 text-xs text-gray-400 dark:text-gray-500">
                    <span className="flex flex-wrap items-center gap-1.5">
                      <span>
                        {e.kp_title ?? "（知识点已删除）"} · {KIND_LABEL[e.kind] ?? "概念题"}
                      </span>
                      {isDoubtfulPassed && (
                        <span className="rounded-full border border-amber-300 bg-amber-50 px-2 py-0.5 text-[10px] font-medium text-amber-800 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
                          🤔 存疑待确认
                        </span>
                      )}
                    </span>
                    <Link to={`/read/${e.document_id}`} className="text-brand-600 underline dark:text-brand-400">
                      前往章节 ↗
                    </Link>
                  </div>
                  <ExerciseCard
                    exercise={e}
                    documentId={e.document_id}
                    wrongBookMode
                    onPassed={() => showToast("✅ 答对了！已自动移出错题本")}
                  />
                </div>
              );
            })}
          </div>
        )}

        {/* 统一 AI 助教面板（错题本入口，仍归属对应章节 document 会话） */}
        {assistant && (
          <AssistantPanel
            open
            closing={closing}
            contextType="document"
            contextId={assistant.scene.document_id ?? ""}
            contextLabel={assistant.label}
            scene={assistant.scene}
            fontSize={fontSize}
            onClose={closeAssistant}
          />
        )}
      </div>
    </ReaderAssistantContext.Provider>
  );
}
