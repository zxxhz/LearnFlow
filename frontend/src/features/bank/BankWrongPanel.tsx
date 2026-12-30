// 题库错题区五分组：未掌握 / 已掌握 / 重点 / 收藏 / 斩题墙；标记切换、答案解析、掌握阈值 1–5
import { useState, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Badge, Button, ErrorText, Select, Spinner } from "../../components/ui";
import MarkdownLite from "../../components/MarkdownLite";
import { ApiError, api } from "../../lib/api";
import { getOrCreateAttemptId, clearAttemptId } from "../../lib/attemptId";
import type {
  Bank,
  BankAiLinkOut,
  BankAttemptResult,
  BankWrongGroup,
  BankWrongQuestion,
  KnowledgePointTarget,
  SettingsData,
} from "../../lib/types";
import BankMarkButtons from "./BankMarkButtons";
import BankQuestionImages from "./BankQuestionImages";
import MathText from "./MathText";
import {
  TYPE_LABEL,
  answerLetters,
  correctAnswerLabel,
  orderedOptions,
} from "./bankUtils";

const GROUPS: {
  key: BankWrongGroup;
  label: string;
  icon: string;
  countField: "wrong_count" | "mastered_count" | "key_count" | "favorite_count" | "slain_count";
  activeClass: string;
  emptyText: string;
  desc: string;
}[] = [
  {
    key: "unmastered",
    label: "未掌握",
    icon: "📕",
    countField: "wrong_count",
    activeClass: "border-red-400 bg-red-50 text-red-700 dark:border-red-600 dark:bg-red-950/40 dark:text-red-300",
    emptyText: "错题池是空的，继续保持！",
    desc: "最近一次未撤回作答失败或存疑的题（错题池）",
  },
  {
    key: "mastered",
    label: "已掌握",
    icon: "✅",
    countField: "mastered_count",
    activeClass: "border-green-400 bg-green-50 text-green-700 dark:border-green-600 dark:bg-green-950/40 dark:text-green-300",
    emptyText: "还没有进入已掌握的题，连续答对达标后会自动出现在这里。",
    desc: "连续答对达到阈值（未撤回）自动进入已掌握",
  },
  {
    key: "key",
    label: "重点",
    icon: "🔥",
    countField: "key_count",
    activeClass: "border-purple-400 bg-purple-50 text-purple-700 dark:border-purple-600 dark:bg-purple-950/40 dark:text-purple-300",
    emptyText: "还没有标记重点题，可在刷题或分组里点「重点」。",
    desc: "人工标记为「重点」的题",
  },
  {
    key: "favorite",
    label: "收藏",
    icon: "⭐",
    countField: "favorite_count",
    activeClass: "border-amber-400 bg-amber-50 text-amber-700 dark:border-amber-600 dark:bg-amber-950/40 dark:text-amber-300",
    emptyText: "还没有收藏题，可在刷题或分组里点「收藏」。",
    desc: "人工收藏的题",
  },
  {
    key: "slain",
    label: "斩题墙",
    icon: "⚔️",
    countField: "slain_count",
    activeClass: "border-blue-400 bg-blue-50 text-blue-700 dark:border-blue-600 dark:bg-blue-950/40 dark:text-blue-300",
    emptyText: "斩题墙还是空的，把已经吃透的题标为「已斩」吧。",
    desc: "人工标记为「已斩」的题",
  },
];

export default function BankWrongPanel({
  bank,
  courseId,
  shuffle,
  onStartWrong,
  onStartTodayWrong,
  wrongBusy,
}: {
  bank: Bank;
  courseId?: string;
  shuffle: boolean;
  onStartWrong: () => void;
  onStartTodayWrong?: () => void;
  wrongBusy: boolean;
}) {
  const qc = useQueryClient();
  const [group, setGroup] = useState<BankWrongGroup>("unmastered");
  const activeMeta = GROUPS.find((g) => g.key === group) ?? GROUPS[0];

  const wrongQuery = useQuery({
    queryKey: courseId
      ? ["bank-course-wrong", courseId, group]
      : ["bank-wrong", bank.id, group],
    queryFn: () =>
      courseId
        ? api.banks.courseWrong(courseId, group)
        : api.banks.wrong(bank.id, group),
    staleTime: 10_000,
  });

  // 可关联知识点目标（课程 → 文档 → 知识点联表，供下拉与标签使用）
  const targetsQuery = useQuery({
    queryKey: ["bank-knowledge-targets"],
    queryFn: api.banks.knowledgeTargets,
    staleTime: 60_000,
  });
  const targets = targetsQuery.data ?? [];
  const targetMap = new Map<string, KnowledgePointTarget>(targets.map((t) => [t.id, t]));

  // 解析当前题库所属题库课程的关联课程 ID，用于下拉框优先分组显示关联课程知识点
  const bankCoursesQuery = useQuery({
    queryKey: ["bank-courses"],
    queryFn: () => api.banks.listCourses(),
    staleTime: 60_000,
  });
  const resolvedCourseId = courseId || bank.bank_course_id || "";
  const linkedCourseId =
    bankCoursesQuery.data?.find((c) => c.id === resolvedCourseId)?.linked_course_id || "";

  // 本题库按已关联知识点聚合的薄弱报告（仅单章节题库模式展示）
  const reportQuery = useQuery({
    queryKey: ["bank-knowledge-report", bank.id],
    queryFn: () => api.banks.knowledgeReport(bank.id),
    staleTime: 10_000,
    enabled: !courseId,
  });
  const reportItems = reportQuery.data?.items ?? [];

  const [aiLinkResult, setAiLinkResult] = useState<BankAiLinkOut | null>(null);
  const [aiLinkError, setAiLinkError] = useState("");
  const aiLink = useMutation({
    mutationFn: () =>
      api.banks.aiLinkKnowledgePoints(bank.id, { scope: "wrong_unlinked", limit: 20 }),
    onSuccess: (res) => {
      setAiLinkError("");
      setAiLinkResult(res);
      qc.invalidateQueries({ queryKey: ["bank-wrong", bank.id] });
      qc.invalidateQueries({ queryKey: ["banks"] });
      qc.invalidateQueries({ queryKey: ["bank-knowledge-report", bank.id] });
      qc.invalidateQueries({ queryKey: ["dashboard"] });
    },
    onError: (e) => {
      setAiLinkResult(null);
      setAiLinkError((e as Error).message || "AI 关联知识点失败");
    },
  });

  function handleKnowledgeChanged() {
    if (courseId) {
      qc.invalidateQueries({ queryKey: ["bank-course-wrong", courseId] });
      qc.invalidateQueries({ queryKey: ["bank-course", courseId] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
    } else {
      qc.invalidateQueries({ queryKey: ["bank-wrong", bank.id] });
      qc.invalidateQueries({ queryKey: ["bank-knowledge-report", bank.id] });
    }
    qc.invalidateQueries({ queryKey: ["banks"] });
    qc.invalidateQueries({ queryKey: ["dashboard"] });
  }

  const settingsQuery = useQuery({
    queryKey: ["settings"],
    queryFn: api.settings.get,
    staleTime: 60_000,
  });
  const threshold = settingsQuery.data?.preferences?.bank_mastery_threshold ?? 2;
  const [thresholdError, setThresholdError] = useState("");

  const saveThreshold = useMutation({
    mutationFn: async (n: number) => {
      // 读取旧设置并合并 bank_mastery_threshold 后提交，避免覆盖其他偏好
      const cur =
        qc.getQueryData<SettingsData>(["settings"]) ??
        settingsQuery.data ??
        (await api.settings.get());
      return api.settings.update({
        preferences: { ...cur.preferences, bank_mastery_threshold: n },
      });
    },
    onSuccess: () => {
      setThresholdError("");
      qc.invalidateQueries({ queryKey: ["settings"] });
      // 阈值变化会改变已掌握/未掌握判定（同时刷新单库与题库课程缓存）
      if (courseId) {
        qc.invalidateQueries({ queryKey: ["bank-course-wrong", courseId] });
        qc.invalidateQueries({ queryKey: ["bank-course", courseId] });
        qc.invalidateQueries({ queryKey: ["bank-courses"] });
      } else {
        qc.invalidateQueries({ queryKey: ["bank-wrong", bank.id] });
      }
      qc.invalidateQueries({ queryKey: ["banks"] });
    },
    onError: (e) => setThresholdError((e as Error).message),
  });

  function handleMarked() {
    qc.invalidateQueries({ queryKey: ["banks"] });
    if (courseId) {
      qc.invalidateQueries({ queryKey: ["bank-course-wrong", courseId] });
      qc.invalidateQueries({ queryKey: ["bank-course", courseId] });
      qc.invalidateQueries({ queryKey: ["bank-courses"] });
    } else {
      qc.invalidateQueries({ queryKey: ["bank-wrong", bank.id] });
    }
  }

  const items = wrongQuery.data ?? [];

  return (
    <div id="bank-wrong-panel" className="mt-6 rounded-xl border border-gray-200 bg-white p-4 dark:border-gray-700 dark:bg-gray-900">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
            🗂 错题与标记分组
          </h2>
          <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">{activeMeta.desc}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="text-gray-500 dark:text-gray-400">掌握阈值</span>
          <Select
            value={threshold}
            disabled={!settingsQuery.data || saveThreshold.isPending}
            onChange={(e) => saveThreshold.mutate(Number(e.target.value))}
            className="!w-auto !py-1 text-xs"
            title="连续答对 N 遍（未撤回）自动进入已掌握"
            aria-label="掌握阈值"
          >
            {[1, 2, 3, 4, 5].map((n) => (
              <option key={n} value={n}>
                连续答对 {n} 遍
              </option>
            ))}
          </Select>
          {saveThreshold.isPending && <Spinner className="h-3 w-3" />}
          {!courseId && (
            <Button
              variant="secondary"
              className="!py-1 text-xs"
              disabled={aiLink.isPending}
              onClick={() => aiLink.mutate()}
              title="AI 自动为尚未关联知识点的错题匹配知识点（每次最多 20 题）"
            >
              {aiLink.isPending ? (
                <>
                  <Spinner className="h-3 w-3" /> AI 关联中…
                </>
              ) : (
                "✨ AI 关联知识点"
              )}
            </Button>
          )}
        </div>
      </div>

      <div className="mt-1.5 text-[11px] text-gray-500 dark:text-gray-400">
        当前设置：连续答对 <span className="font-semibold text-brand-600 dark:text-brand-400">{threshold}</span> 遍自动进入已掌握（按最近未撤回作答倒序计算连续通过次数）。
      </div>
      {thresholdError && <ErrorText>阈值保存失败：{thresholdError}</ErrorText>}
      {aiLinkError && <ErrorText>{aiLinkError}</ErrorText>}
      {aiLinkResult && (
        <div className="mt-2 rounded-lg border border-brand-200 bg-brand-50/60 px-3 py-2 text-xs text-brand-800 dark:border-brand-800 dark:bg-brand-950/30 dark:text-brand-200">
          <div>
            ✨ 已关联 {aiLinkResult.linked} 题，失败 {aiLinkResult.failed} 题，剩余未关联{" "}
            {aiLinkResult.remaining} 题
          </div>
          {aiLinkResult.errors.length > 0 && (
            <details className="mt-1">
              <summary className="cursor-pointer text-[11px] text-amber-700 dark:text-amber-300">
                查看失败原因（{aiLinkResult.errors.length} 条）
              </summary>
              <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[11px] text-gray-600 dark:text-gray-400">
                {aiLinkResult.errors.slice(0, 10).map((err, i) => (
                  <li key={i}>{err}</li>
                ))}
                {aiLinkResult.errors.length > 10 && (
                  <li>… 其余 {aiLinkResult.errors.length - 10} 条已省略</li>
                )}
              </ul>
            </details>
          )}
        </div>
      )}

      <div className="mt-3 flex flex-wrap gap-1.5">
        {GROUPS.map((g) => {
          const count = bank.stats?.[g.countField] ?? 0;
          const active = group === g.key;
          return (
            <button
              key={g.key}
              type="button"
              onClick={() => setGroup(g.key)}
              className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-xs font-medium transition ${
                active
                  ? g.activeClass
                  : "border-gray-200 bg-white text-gray-600 hover:border-gray-300 hover:text-gray-800 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-400 dark:hover:border-gray-600 dark:hover:text-gray-200"
              }`}
            >
              <span>{g.icon}</span>
              <span>{g.label}</span>
              <span
                className={`rounded-full px-1.5 py-0 text-[10px] ${
                  active
                    ? "bg-white/70 dark:bg-gray-900/50"
                    : "bg-gray-100 text-gray-500 dark:bg-gray-800 dark:text-gray-400"
                }`}
              >
                {count}
              </span>
            </button>
          );
        })}
      </div>

      {group === "unmastered" && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg bg-red-50/60 px-3 py-2 text-xs text-red-700 dark:bg-red-950/20 dark:text-red-300">
          <span>未掌握错题池共 {bank.stats?.wrong_count ?? 0} 题，重刷答对可逐步移出活跃错题池。</span>
          <div className="flex flex-wrap items-center gap-2">
            {onStartTodayWrong && (
              <Button
                variant="secondary"
                className="!py-1 text-xs"
                disabled={wrongBusy || (bank.stats?.today_wrong_count ?? bank.stats?.wrong_count ?? 0) === 0}
                onClick={onStartTodayWrong}
                title={
                  (bank.stats?.today_wrong_count ?? bank.stats?.wrong_count ?? 0) === 0
                    ? "今日暂无错题"
                    : "只抽今天做错的题（最近一次未撤回作答失败或存疑）"
                }
              >
                {wrongBusy ? <Spinner className="h-3 w-3" /> : "📅"} 重刷今日错题
              </Button>
            )}
            <Button
              variant="secondary"
              className="!py-1 text-xs"
              disabled={wrongBusy || (bank.stats?.wrong_count ?? 0) === 0}
              onClick={onStartWrong}
            >
              {wrongBusy ? <Spinner className="h-3 w-3" /> : "🔁"} 重刷全部未掌握
            </Button>
          </div>
        </div>
      )}

      {/* 本题库薄弱知识点小报告：按已关联错题的知识点聚合（单章节模式展示） */}
      {!courseId && (
        <div className="mt-3 rounded-lg border border-gray-200 bg-gray-50/60 p-3 dark:border-gray-700 dark:bg-gray-800/30">
          <div className="flex items-center justify-between">
            <h3 className="text-xs font-semibold text-gray-800 dark:text-gray-200">
              📊 本题库薄弱知识点
            </h3>
            {reportQuery.isFetching && !reportQuery.isLoading && (
              <Spinner className="h-3 w-3" />
            )}
          </div>
          {reportQuery.isLoading ? (
            <div className="flex justify-center py-3">
              <Spinner className="h-4 w-4" />
            </div>
          ) : reportQuery.error ? (
            <ErrorText>{(reportQuery.error as Error).message}</ErrorText>
          ) : reportItems.length === 0 ? (
            <p className="mt-1.5 text-[11px] text-gray-500 dark:text-gray-400">
              把错题关联到知识点后，这里会按题库错题生成薄弱点报告
            </p>
          ) : (
            <div className="mt-2 space-y-2">
              {reportItems.map((it) => {
                const pct = Math.max(0, Math.min(100, it.accuracy));
                return (
                  <div
                    key={it.knowledge_point_id}
                    className="rounded-lg border border-gray-200 bg-white px-2.5 py-2 text-xs dark:border-gray-700 dark:bg-gray-900"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="truncate font-medium text-gray-800 dark:text-gray-200">
                        {it.title}
                      </span>
                      <span className="shrink-0 text-[11px] text-gray-500 dark:text-gray-400">
                        错题 {it.wrong} / 已答 {it.answered}（共关联 {it.total_questions} 题）
                      </span>
                    </div>
                    <div className="mt-1.5 flex items-center gap-2">
                      <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800">
                        <div
                          className={`h-full rounded-full ${
                            it.accuracy >= 80
                              ? "bg-green-500"
                              : it.accuracy >= 60
                                ? "bg-amber-500"
                                : "bg-red-500"
                          }`}
                          style={{ width: `${pct}%` }}
                        />
                      </div>
                      <span className="w-16 shrink-0 text-right text-[11px] text-gray-500 dark:text-gray-400">
                        正确率 {it.accuracy}%
                      </span>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      <div className="mt-3 space-y-2.5">
        {wrongQuery.isLoading ? (
          <div className="flex justify-center py-6">
            <Spinner />
          </div>
        ) : wrongQuery.error ? (
          <ErrorText>{(wrongQuery.error as Error).message}</ErrorText>
        ) : items.length === 0 ? (
          <div className="rounded-lg border border-dashed border-gray-200 py-6 text-center text-xs text-gray-500 dark:border-gray-700 dark:text-gray-400">
            {activeMeta.emptyText}
          </div>
        ) : (
          items.map((q) => (
            <WrongGroupItem
              key={q.id}
              q={q}
              bankId={bank.id}
              shuffle={shuffle}
              targets={targets}
              targetMap={targetMap}
              linkedCourseId={linkedCourseId}
              onMarked={handleMarked}
              onKnowledgeChanged={handleKnowledgeChanged}
            />
          ))
        )}
      </div>
    </div>
  );
}

function WrongGroupItem({
  q,
  bankId,
  shuffle,
  targets,
  targetMap,
  linkedCourseId = "",
  onMarked,
  onKnowledgeChanged,
}: {
  q: BankWrongQuestion;
  bankId: string;
  shuffle: boolean;
  targets: KnowledgePointTarget[];
  targetMap: Map<string, KnowledgePointTarget>;
  linkedCourseId?: string;
  onMarked: () => void;
  onKnowledgeChanged: () => void;
}) {
  const opts = orderedOptions(q, bankId, shuffle);
  const correctLetters = answerLetters(q.answer);
  const [kpError, setKpError] = useState("");
  const [selfGrading, setSelfGrading] = useState(false);
  // 自评重试复用同一 attempt_id：断网/失败重试幂等，不重复计数
  const regradeAttemptIdsRef = useRef<Record<string, string>>({});
  const [regradeConflict, setRegradeConflict] = useState<{
    requested: boolean;
    persisted: BankAttemptResult;
  } | null>(null);
  const [regradeError, setRegradeError] = useState("");
  const qc = useQueryClient();
  const setKp = useMutation({
    mutationFn: (kpId: string) => api.banks.setKnowledgePoint(q.id, kpId),
    onSuccess: () => {
      setKpError("");
      onKnowledgeChanged();
    },
    onError: (e) => setKpError((e as Error).message || "关联知识点失败"),
  });
  // 主观题（参考答案自查）在错题/分组面板直接重新自评：自评对即移出未掌握错题池
  const regradeEssay = async (selfPassed: boolean, options?: { freshAttemptId?: boolean }) => {
    if (selfGrading) return;
    if (options?.freshAttemptId) {
      clearAttemptId(regradeAttemptIdsRef.current, q.id);
      setRegradeConflict(null);
    }
    setSelfGrading(true);
    setKpError("");
    setRegradeError("");
    const attemptId = getOrCreateAttemptId(regradeAttemptIdsRef.current, q.id);
    try {
      await api.banks.attempt(
        q.id,
        [q.last_answer || "（重新自评）"],
        false,
        attemptId,
        selfPassed,
      );
      clearAttemptId(regradeAttemptIdsRef.current, q.id);
      setRegradeConflict(null);
      onKnowledgeChanged();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        try {
          const persisted = await api.banks.getAttempt(attemptId, q.id);
          if (persisted.passed === selfPassed) {
            clearAttemptId(regradeAttemptIdsRef.current, q.id);
            onKnowledgeChanged();
          } else {
            setRegradeConflict({ requested: selfPassed, persisted });
          }
        } catch (inner) {
          setRegradeError((inner as Error).message || "无法确认上次自评结果");
        }
        return;
      }
      setRegradeError((e as Error).message || "自评失败");
    } finally {
      setSelfGrading(false);
    }
  };
  const currentKpId = q.knowledge_point_id ?? "";
  const currentKpTitle = currentKpId
    ? targetMap.get(currentKpId)?.title ?? "（知识点已删除）"
    : "";
  return (
    <div className="rounded-xl border border-gray-200 bg-gray-50/40 p-3 dark:border-gray-700 dark:bg-gray-800/30">
      <div className="flex flex-wrap items-center gap-2 text-xs text-gray-400 dark:text-gray-500">
        <Badge color={q.qtype === "multi" ? "amber" : q.qtype === "judge" ? "blue" : "gray"}>
          {TYPE_LABEL[q.qtype] ?? q.qtype}
        </Badge>
        {q.bank_name && <Badge color="blue">📑 {q.bank_name}</Badge>}
        {q.difficulty && <span>难度：{q.difficulty}</span>}
        {q.mastered && <Badge color="green">已掌握</Badge>}
        {q.is_doubtful && <Badge color="amber">🤔 存疑</Badge>}
        {q.is_key && <Badge color="purple">重点</Badge>}
        {q.is_favorite && <Badge color="amber">收藏</Badge>}
        {q.is_slain && <Badge color="blue">已斩</Badge>}
        <span className="ml-auto flex items-center gap-2">
          <BankMarkButtons question={q} onUpdated={onMarked} />
          <span>第 {q.seq} 题</span>
        </span>
      </div>

      <div className="mt-2 text-sm font-medium text-gray-900 dark:text-gray-100">
        <MathText text={q.title} className="drill-question-title" />
      </div>
      <BankQuestionImages images={q.images} />

      <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
        <span className="text-gray-500 dark:text-gray-400">关联知识点：</span>
        {currentKpId ? (
          <Badge color="blue">🏷 {currentKpTitle}</Badge>
        ) : (
          <span className="text-gray-400 dark:text-gray-500">未关联知识点</span>
        )}
        <Select
          value={currentKpId}
          disabled={setKp.isPending}
          onChange={(e) => {
            const next = e.target.value;
            if (next !== currentKpId) setKp.mutate(next);
          }}
          className="!w-auto !py-1 text-xs max-w-[340px]"
          title="把本题关联到课程知识点"
          aria-label="关联知识点"
        >
          <option value="">未关联</option>
          {currentKpId && !targetMap.has(currentKpId) && (
            <option value={currentKpId}>（知识点已删除）</option>
          )}
          {linkedCourseId && targets.some((t) => t.course_id === linkedCourseId) ? (
            <>
              <optgroup label="当前关联课程知识点">
                {targets
                  .filter((t) => t.course_id === linkedCourseId)
                  .map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.title}（{t.document_title}）
                    </option>
                  ))}
              </optgroup>
              {targets.some((t) => t.course_id !== linkedCourseId) && (
                <optgroup label="其他课程知识点">
                  {targets
                    .filter((t) => t.course_id !== linkedCourseId)
                    .map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.title}（{t.course_title} / {t.document_title}）
                      </option>
                    ))}
                </optgroup>
              )}
            </>
          ) : (
            targets.map((t) => (
              <option key={t.id} value={t.id}>
                {t.title}（{t.course_title} / {t.document_title}）
              </option>
            ))
          )}
        </Select>
        {setKp.isPending && <Spinner className="h-3 w-3" />}
        {kpError && <ErrorText>{kpError}</ErrorText>}
      </div>

      <div className="mt-2 space-y-1">
        {opts.map((opt) => {
          const isCorrect = correctLetters.includes(opt.letter);
          return (
            <div
              key={opt.letter}
              className={`flex items-start gap-2 rounded-lg border px-2.5 py-1.5 text-xs ${
                isCorrect
                  ? "border-green-400 bg-green-50/70 font-medium text-green-800 dark:border-green-600 dark:bg-green-950/30 dark:text-green-300"
                  : "border-gray-200 bg-white text-gray-600 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-400"
              }`}
            >
              <span
                className={`flex h-5 w-5 shrink-0 items-center justify-center rounded text-[11px] font-bold ${
                  isCorrect
                    ? "bg-green-600 text-white"
                    : "bg-gray-100 text-gray-500 dark:bg-gray-800 dark:text-gray-400"
                }`}
              >
                {opt.letter}
              </span>
              <MathText text={opt.text} className="flex-1 leading-relaxed" />
            </div>
          );
        })}
      </div>

      <div className="mt-2.5 rounded-lg border border-gray-200 bg-white p-2.5 text-xs dark:border-gray-700 dark:bg-gray-900">
        {q.last_answer && (
          <div className="mb-1.5 whitespace-pre-wrap text-gray-700 dark:text-gray-300">
            <span className="font-semibold">你的作答：</span>
            {q.qtype === "judge"
              ? q.last_answer.toUpperCase() === "A"
                ? "正确"
                : q.last_answer.toUpperCase() === "B"
                  ? "错误"
                  : q.last_answer
              : q.qtype === "multi"
                ? q.last_answer.split(",").map((s) => s.trim()).filter(Boolean).join("、")
                : q.last_answer}
          </div>
        )}
        <div className="font-semibold text-green-700 dark:text-green-400">
          {q.qtype === "essay" ? "✅ 参考答案：" : "✅ 正确答案："}
          {q.qtype === "essay" ? (
            <span className="font-normal whitespace-pre-wrap text-gray-700 dark:text-gray-300">
              {correctAnswerLabel(q.qtype, q.answer, q.answer_raw)}
            </span>
          ) : (
            correctAnswerLabel(q.qtype, q.answer, q.answer_raw)
          )}
        </div>
        <div className="mt-1 text-gray-700 dark:text-gray-300">
          <span className="font-semibold">📖 解析：</span>
          {q.explanation && q.explanation.trim() ? (
            <div className="mt-1">
              <MarkdownLite
                text={q.explanation}
                className="msg-md prose prose-sm max-w-none dark:prose-invert"
              />
            </div>
          ) : (
            <span className="text-gray-400 dark:text-gray-500">（暂无解析）</span>
          )}
        </div>
      </div>

      {q.qtype === "essay" && (
        <div className="mt-2 flex flex-wrap items-center gap-2 rounded-lg border border-emerald-200 bg-emerald-50/50 px-2.5 py-2 text-xs dark:border-emerald-900/60 dark:bg-emerald-950/20">
          <span className="text-gray-600 dark:text-gray-400">
            ✍️ 自评题：核对参考答案后按你的实际作答重新自评
          </span>
          <Button
            variant="secondary"
            className="!py-0.5 !px-2 text-[11px]"
            disabled={selfGrading}
            onClick={() => void regradeEssay(true)}
          >
            ✓ 我答对了
          </Button>
          <Button
            variant="secondary"
            className="!py-0.5 !px-2 text-[11px]"
            disabled={selfGrading}
            onClick={() => void regradeEssay(false)}
          >
            ✗ 我答错了
          </Button>
          {selfGrading && <Spinner className="h-3 w-3" />}
          {regradeConflict && (
            <span className="flex w-full flex-wrap items-center gap-2 text-amber-800 dark:text-amber-300">
              已按「{regradeConflict.persisted.passed ? "答对" : "答错"}」落库，确认改为「
              {regradeConflict.requested ? "答对" : "答错"}」？
              <Button
                variant="secondary"
                className="!py-0.5 !px-2 text-[11px]"
                disabled={selfGrading}
                onClick={() => void regradeEssay(regradeConflict.requested, { freshAttemptId: true })}
              >
                确认改评
              </Button>
              <Button
                variant="secondary"
                className="!py-0.5 !px-2 text-[11px]"
                disabled={selfGrading}
                onClick={() => {
                  clearAttemptId(regradeAttemptIdsRef.current, q.id);
                  setRegradeConflict(null);
                  onKnowledgeChanged();
                }}
              >
                保持原结果
              </Button>
            </span>
          )}
          {regradeError && <ErrorText>{regradeError}</ErrorText>}
        </div>
      )}
    </div>
  );
}
