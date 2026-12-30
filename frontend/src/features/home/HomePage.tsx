import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, getRelayConfig, getRelayStatus } from "../../lib/api";
import { resolveRelayAiMode } from "../../lib/relayAiMode";
import { Badge, Button, EmptyState, Spinner } from "../../components/ui";
import LlmSetupBanner from "../../components/LlmSetupBanner";
import { TodayStudyHub } from "./TodayStudyHub";

const STATUS_BADGE: Record<string, { label: string; color: "gray" | "green" | "blue" | "amber" }> = {
  draft: { label: "草稿", color: "gray" },
  generating: { label: "生成中", color: "blue" },
  ready: { label: "可学习", color: "green" },
};

export default function HomePage() {
  const navigate = useNavigate();
  const { data: courses, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["courses"],
    queryFn: api.courses.list,
  });
  const { data: relayConfig } = useQuery({
    queryKey: ["relay-config"],
    queryFn: getRelayConfig,
    staleTime: 30_000,
    retry: 1,
  });
  const { data: relayStatus } = useQuery({
    queryKey: ["relay-status"],
    queryFn: getRelayStatus,
    enabled: Boolean(relayConfig?.is_relay_server || relayConfig?.service === "LearnFlow-Relay-Server"),
    staleTime: 15_000,
    retry: 1,
  });
  const isRelayServer = Boolean(
    relayConfig?.is_relay_server ||
      relayStatus?.is_relay_server ||
      relayConfig?.service === "LearnFlow-Relay-Server" ||
      relayStatus?.service === "LearnFlow-Relay-Server"
  );
  const resolvedAi = resolveRelayAiMode({
    config: relayConfig,
    status: relayStatus,
    isRelayServer,
  });
  const showCloudSetupBanner = isRelayServer && relayConfig !== undefined && !resolvedAi.available;

  const handleCourseClick = (c: { id: string; status: string; first_document_id?: string | null }) => {
    if (c.status === "ready" && c.first_document_id) {
      navigate(`/read/${c.first_document_id}`);
    } else {
      navigate(`/courses/${c.id}`);
    }
  };

  return (
    <div className="mx-auto max-w-5xl p-4 sm:p-8">
      <div className="mb-6 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">我的课程</h1>
          <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">学 · 问 · 练 · 错题重刷，一个闭环</p>
        </div>
        <div className="flex flex-wrap items-center gap-2 sm:gap-3">
          <Button variant="ghost" className="text-xs" onClick={() => navigate("/import")} title="上传 Markdown 或拍照导入教材内容">
            📥 导入课程
          </Button>
          <Button variant="secondary" onClick={() => navigate("/solve")} title="拍一道题，AI 直接给出答案与分步解析">
            📸 拍照解题
          </Button>
          <Button onClick={() => navigate("/courses/new")}>＋ 新建课程</Button>
        </div>
      </div>

      {/* 冷启动 LLM 引导：云端模式显示云端状态条；本地模式未配置时也给出清晰直达引导 */}
      {showCloudSetupBanner ? (
        <button
          type="button"
          onClick={() => navigate("/settings")}
          className="mb-5 flex w-full flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/90 px-4 py-3 text-left text-sm text-amber-900 transition hover:bg-amber-100/80 dark:border-amber-800/70 dark:bg-amber-950/30 dark:text-amber-200 dark:hover:bg-amber-900/40"
        >
          <span className="min-w-0 flex-1">
            {resolvedAi.unavailableReason || "尚未配置云端大模型 API Key，新建课程与 AI 答疑暂不可用。"}
          </span>
          <span className="shrink-0 text-xs font-semibold text-amber-800 dark:text-amber-300">
            去设置配置 →
          </span>
        </button>
      ) : (
        !isRelayServer && (
          <LlmSetupBanner
            featureName="AI 建课、答疑与拍题"
            note="仍可先导入本地 Markdown 或刷题库。"
            className="mb-5"
          />
        )
      )}

      {/* 首页「今天」学习行动中枢 */}
      <TodayStudyHub />

      {isLoading ? (
        <div className="flex justify-center py-20">
          <Spinner className="h-6 w-6" />
        </div>
      ) : isError ? (
        <EmptyState
          icon="⚠️"
          title="课程列表加载失败"
          hint={(error as Error)?.message ?? "服务暂时不可用，请稍后重试"}
          action={
            <Button className="mt-3" variant="secondary" onClick={() => refetch()}>
              重试
            </Button>
          }
        />
      ) : !courses || courses.length === 0 ? (
        <EmptyState
          icon="📚"
          title="还没有课程"
          hint="输入你想学的内容（如 C++ 基础、高等数学），AI 会生成大纲和逐章文档"
          action={
            <Button className="mt-3" onClick={() => navigate("/courses/new")}>
              创建第一门课程
            </Button>
          }
        />
      ) : (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {courses.map((c) => {
            const badge = STATUS_BADGE[c.status] ?? STATUS_BADGE.draft;
            const genPct = c.total_chapters > 0 ? Math.round((c.done_chapters / c.total_chapters) * 100) : 0;
            const allGenerated = c.total_chapters > 0 && c.done_chapters >= c.total_chapters;
            return (
              <div
                key={c.id}
                onClick={() => handleCourseClick(c)}
                className="cursor-pointer rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-5 transition hover:border-brand-500 hover:shadow-md"
              >
                <div className="flex items-start justify-between gap-3">
                  <h3 className="min-w-0 flex-1 break-words text-base font-semibold text-gray-900 dark:text-gray-100">
                    {c.title}
                  </h3>
                  <div className="flex items-center gap-1.5 shrink-0">
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        navigate(`/courses/${c.id}`);
                      }}
                      className="rounded px-2 py-0.5 text-xs text-gray-400 hover:text-brand-600 hover:bg-gray-100 dark:text-gray-500 dark:hover:text-brand-400 dark:hover:bg-gray-800 transition"
                      title="课程详情与设置"
                    >
                      详情
                    </button>
                    <Badge color={badge.color}>{badge.label}</Badge>
                  </div>
                </div>
                <p className="mt-1 line-clamp-2 text-sm text-gray-500 dark:text-gray-400">{c.topic}</p>
                <div className="mt-4 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-xs text-gray-400 dark:text-gray-500">
                  <span>
                    {c.total_chapters > 0
                      ? `已准备 ${c.done_chapters}/${c.total_chapters} 章${allGenerated ? "（点卡片进入研读）" : ""}`
                      : "尚未生成章节"}
                  </span>
                  <span>{new Date(c.updated_at).toLocaleDateString("zh-CN")}</span>
                </div>
                {c.total_chapters > 0 && !allGenerated && (
                  <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800" title={`章节准备进度 ${genPct}%`}>
                    <div
                      className="h-full rounded-full bg-emerald-500"
                      style={{ width: `${genPct}%` }}
                    />
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
