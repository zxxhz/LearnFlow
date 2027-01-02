import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, exportRelayData } from "../../lib/api";
import { Badge, Button, EmptyState, Spinner } from "../../components/ui";
import LlmSetupBanner from "../../components/LlmSetupBanner";
import { TodayStudyHub } from "./TodayStudyHub";
import { useIsCloud } from "../../platform/CapabilitiesContext";
import { showToast } from "../../lib/toast";

const STATUS_BADGE: Record<string, { label: string; color: "gray" | "green" | "blue" | "amber" }> = {
  draft: { label: "草稿", color: "gray" },
  generating: { label: "生成中", color: "blue" },
  ready: { label: "可学习", color: "green" },
};

export default function HomePage() {
  const navigate = useNavigate();
  const isCloud = useIsCloud();
  const { data: courses, isLoading, isError, error, refetch } = useQuery({
    queryKey: ["courses"],
    queryFn: api.courses.list,
  });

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
          <Button variant="ghost" className="text-xs" onClick={() => navigate("/import")} title="上传 Markdown 导入教材内容">
            📥 导入课程
          </Button>
          {isCloud ? (
            <>
              <Button variant="secondary" onClick={() => navigate("/solve")} title="拍一道题，AI 直接给出答案与分步解析">
                📸 拍照解题
              </Button>
              <Button
                variant="ghost"
                className="text-xs"
                onClick={() => exportRelayData("zip").catch((e) => showToast(`❌ ${(e as Error).message}`))}
                title="导出当前账号的课程、正文、批注、思维导图与助教消息"
              >
                📦 导出账号数据
              </Button>
              <Button variant="secondary" onClick={() => navigate("/courses/new?mode=manual")}>✍️ 手动建课</Button>
              <Button onClick={() => navigate("/courses/new")}>＋ AI 建课</Button>
            </>
          ) : (
            <>
              <Button variant="secondary" onClick={() => navigate("/solve")} title="拍一道题，AI 直接给出答案与分步解析">
                📸 拍照解题
              </Button>
              <Button variant="secondary" onClick={() => navigate("/courses/new?mode=manual")}>手动建课</Button>
              <Button onClick={() => navigate("/courses/new")}>＋ AI 建课</Button>
            </>
          )}
        </div>
      </div>

      {/* 冷启动 LLM 引导：云端与本地在未配置模型时均给出设置直达入口；手动建课/文本导入不受影响 */}
      {isCloud ? (
        <LlmSetupBanner
          featureName="AI 建课、AI 助教、思维导图、拍照解题与 PDF/图片转写"
          note="仍可手动建课、导入 Markdown 或文本层 PDF。"
          className="mb-5"
        />
      ) : (
        <LlmSetupBanner
          featureName="AI 建课、答疑与拍题"
          note="仍可先导入本地 Markdown 或刷题库。"
          className="mb-5"
        />
      )}

      {/* 首页「今天」学习行动中枢（云端批次 1 未开放学习统计/复做接口，不请求） */}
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
          hint={
            isCloud
              ? "用主题 AI 生成大纲与章节，或手动建课、导入 Markdown / PDF / 拍照讲义；保存后即可阅读、搜索、批注与导出。"
              : "输入你想学的内容（如 C++ 基础、高等数学），AI 会生成大纲和逐章文档"
          }
          action={
            <div className="mt-3 flex flex-wrap justify-center gap-2">
              <Button onClick={() => navigate("/courses/new")}>
                {isCloud ? "＋ AI 建课" : "创建第一门课程"}
              </Button>
              {isCloud && (
                <>
                  <Button variant="secondary" onClick={() => navigate("/courses/new?mode=manual")}>
                    ✍️ 手动建课
                  </Button>
                  <Button variant="secondary" onClick={() => navigate("/import")}>
                    📥 导入讲义
                  </Button>
                </>
              )}
            </div>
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
