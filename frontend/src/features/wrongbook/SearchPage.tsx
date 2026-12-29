// 全局搜索：跨课程全文检索（支持中文与英文），命中片段直达阅读位置
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../../lib/api";
import { Button, EmptyState, Spinner } from "../../components/ui";

export default function SearchPage() {
  const [q, setQ] = useState("");
  const [submitted, setSubmitted] = useState("");
  const [courseFilter, setCourseFilter] = useState<string>("all");
  const { data, isFetching, isError, error, refetch } = useQuery({
    queryKey: ["search", submitted],
    queryFn: () => api.search(submitted),
    enabled: submitted.trim().length > 0,
  });

  const courses = useMemo(() => {
    const map = new Map<string, { id: string; title: string; count: number }>();
    for (const hit of data?.results ?? []) {
      const cur = map.get(hit.course_id);
      if (cur) cur.count += 1;
      else map.set(hit.course_id, { id: hit.course_id, title: hit.course_title, count: 1 });
    }
    return [...map.values()];
  }, [data?.results]);

  const filtered = useMemo(() => {
    const list = data?.results ?? [];
    if (courseFilter === "all") return list;
    return list.filter((h) => h.course_id === courseFilter);
  }, [data?.results, courseFilter]);

  // 片段含后端生成的 <mark> 标记：先整体转义再恢复标记，防止正文里的其他 HTML 被当标签渲染
  const safeSnippet = (snippet: string) =>
    snippet
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/&lt;mark&gt;/g, '<mark class="rounded bg-yellow-200 px-0.5 text-gray-900 dark:bg-yellow-500/40 dark:text-yellow-100">')
      .replace(/&lt;\/mark&gt;/g, "</mark>");

  return (
    <div className="mx-auto max-w-5xl p-8">
      <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">🔍 全局搜索</h1>
      <form
        className="mt-3 flex gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          setCourseFilter("all");
          setSubmitted(q.trim());
        }}
      >
        <div className="relative flex-1">
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="搜索所有课程的中英文内容（如：指针、递归、C++）…"
            autoFocus
            className="w-full rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-3 py-2 pr-8 text-sm text-gray-800 dark:text-gray-200 focus:border-brand-500 dark:focus:border-brand-400 focus:outline-none focus:ring-1 focus:ring-brand-500"
          />
          {q && (
            <button
              type="button"
              onClick={() => {
                setQ("");
                setSubmitted("");
                setCourseFilter("all");
              }}
              aria-label="清空搜索"
              className="absolute right-2.5 top-1/2 -translate-y-1/2 text-xs text-gray-400 hover:text-gray-600 dark:hover:text-gray-200"
            >
              ✕
            </button>
          )}
        </div>
        <Button type="submit" disabled={!q.trim() || isFetching}>
          搜索
        </Button>
      </form>

      {isFetching && (
        <div className="mt-10 flex justify-center">
          <Spinner />
        </div>
      )}
      {isError && submitted && (
        <EmptyState
          icon="⚠️"
          title="搜索失败"
          hint={(error as Error)?.message ?? "服务暂时不可用，请稍后重试"}
          action={
            <Button className="mt-2" variant="secondary" onClick={() => refetch()}>
              重试
            </Button>
          }
        />
      )}
      {!isFetching && submitted && data && data.results.length === 0 && (
        <EmptyState icon="🫥" title="没有找到相关内容" hint="换个关键词试试；只搜已生成/导入的章节正文。" />
      )}
      {data && data.results.length > 0 && (
        <div className="mt-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-xs text-gray-400 dark:text-gray-500">
              共 {filtered.length} 条结果{courseFilter !== "all" ? `（全部 ${data.results.length} 条）` : ""}
            </p>
            {courses.length > 1 && (
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setCourseFilter("all")}
                  className={`rounded-full px-2.5 py-0.5 text-xs transition ${
                    courseFilter === "all"
                      ? "bg-brand-600 text-white"
                      : "bg-gray-100 text-gray-600 hover:bg-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-700"
                  }`}
                >
                  全部 ({data.results.length})
                </button>
                {courses.map((c) => (
                  <button
                    key={c.id}
                    type="button"
                    onClick={() => setCourseFilter(c.id)}
                    className={`rounded-full px-2.5 py-0.5 text-xs transition ${
                      courseFilter === c.id
                        ? "bg-brand-600 text-white"
                        : "bg-gray-100 text-gray-600 hover:bg-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-700"
                    }`}
                  >
                    {c.title} ({c.count})
                  </button>
                ))}
              </div>
            )}
          </div>
          {filtered.map((hit, i) => (
            <Link
              key={`${hit.section_id}-${i}`}
              to={`/read/${hit.document_id}?section=${encodeURIComponent(hit.section_id)}`}
              className="block rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-3.5 transition hover:border-brand-400 hover:shadow-xs"
            >
              <div className="flex flex-wrap items-center gap-1.5 text-xs text-gray-500 dark:text-gray-400">
                <span className="font-medium text-brand-700 dark:text-brand-300">{hit.course_title}</span>
                <span>·</span>
                <span>{hit.document_title}</span>
                {hit.heading && (
                  <>
                    <span>·</span>
                    <span className="text-gray-400 dark:text-gray-500">{hit.heading}</span>
                  </>
                )}
              </div>
              <div
                className="mt-1.5 text-sm leading-relaxed text-gray-700 dark:text-gray-300"
                dangerouslySetInnerHTML={{ __html: safeSnippet(hit.snippet) }}
              />
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}
