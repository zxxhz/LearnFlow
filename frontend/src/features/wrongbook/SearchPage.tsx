// 全局搜索：跨模块全文检索（讲义 / 批注 / 题库 / 思维导图），URL ?q= 同步保留状态
import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../../lib/api";
import type { SearchHit } from "../../lib/types";
import { Button, EmptyState, Spinner } from "../../components/ui";


type HitKind = "all" | "document" | "annotation" | "bank" | "mindmap";

const KIND_META: Record<
  Exclude<HitKind, "all">,
  { label: string; badgeClass: string }
> = {
  document: {
    label: "讲义",
    badgeClass: "bg-blue-50 text-blue-700 border-blue-200 dark:bg-blue-950/40 dark:text-blue-300 dark:border-blue-800",
  },
  annotation: {
    label: "批注",
    badgeClass: "bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-950/40 dark:text-amber-300 dark:border-amber-800",
  },
  bank: {
    label: "题库",
    badgeClass: "bg-rose-50 text-rose-700 border-rose-200 dark:bg-rose-950/40 dark:text-rose-300 dark:border-rose-800",
  },
  mindmap: {
    label: "导图",
    badgeClass: "bg-purple-50 text-purple-700 border-purple-200 dark:bg-purple-950/40 dark:text-purple-300 dark:border-purple-800",
  },
};

function hitKindOf(hit: SearchHit): Exclude<HitKind, "all"> {
  if (hit.kind === "annotation" || hit.kind === "bank" || hit.kind === "mindmap") {
    return hit.kind;
  }
  return "document";
}

function hitHrefOf(hit: SearchHit): string {
  if (hit.href) return hit.href;
  return `/read/${hit.document_id}?section=${encodeURIComponent(hit.section_id)}`;
}

export default function SearchPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const urlQ = (searchParams.get("q") ?? "").trim();
  const urlKindRaw = (searchParams.get("kind") ?? "all").trim();
  const urlKind: HitKind =
    urlKindRaw === "document" ||
    urlKindRaw === "annotation" ||
    urlKindRaw === "bank" ||
    urlKindRaw === "mindmap"
      ? urlKindRaw
      : "all";

  const [q, setQ] = useState(urlQ);
  const [courseFilter, setCourseFilter] = useState<string>("all");

  // 前进/后退时同步输入框
  useEffect(() => {
    setQ(urlQ);
    setCourseFilter("all");
  }, [urlQ]);

  const { data, isFetching, isError, error, refetch } = useQuery({
    queryKey: ["search", urlQ],
    queryFn: () => api.search(urlQ),
    enabled: urlQ.length > 0,
  });

  const allResults = data?.results ?? [];

  const kindCounts = useMemo(() => {
    const counts: Record<HitKind, number> = {
      all: allResults.length,
      document: 0,
      annotation: 0,
      bank: 0,
      mindmap: 0,
    };
    for (const hit of allResults) {
      counts[hitKindOf(hit)] += 1;
    }
    return counts;
  }, [allResults]);

  const kindFiltered = useMemo(() => {
    if (urlKind === "all") return allResults;
    return allResults.filter((h) => hitKindOf(h) === urlKind);
  }, [allResults, urlKind]);

  const courses = useMemo(() => {
    const map = new Map<string, { id: string; title: string; count: number }>();
    for (const hit of kindFiltered) {
      const k = hitKindOf(hit);
      if (k !== "document" && k !== "annotation") continue;
      const cur = map.get(hit.course_id);
      if (cur) cur.count += 1;
      else map.set(hit.course_id, { id: hit.course_id, title: hit.course_title, count: 1 });
    }
    return [...map.values()];
  }, [kindFiltered]);

  const filtered = useMemo(() => {
    if (courseFilter === "all") return kindFiltered;
    return kindFiltered.filter((h) => h.course_id === courseFilter);
  }, [kindFiltered, courseFilter]);

  const updateParams = (nextQ: string, nextKind: HitKind) => {
    const params = new URLSearchParams();
    if (nextQ.trim()) params.set("q", nextQ.trim());
    if (nextKind !== "all") params.set("kind", nextKind);
    setSearchParams(params);
  };

  // 片段含后端生成的 <mark> 标记：先整体转义再恢复标记，防止正文里的其他 HTML 被当标签渲染
  const safeSnippet = (snippet: string) =>
    snippet
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(
        /&lt;mark&gt;/g,
        '<mark class="rounded bg-yellow-200 px-0.5 text-gray-900 dark:bg-yellow-500/40 dark:text-yellow-100">'
      )
      .replace(/&lt;\/mark&gt;/g, "</mark>");

  return (
    <div className="mx-auto max-w-5xl p-4 sm:p-8">
      <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">🔍 全局搜索</h1>
      <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
        支持检索课程讲义、个人批注、题库题目与思维导图节点（支持中文与 C++ / O(n) 等符号）
      </p>
      <form
        className="mt-3 flex gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          setCourseFilter("all");
          updateParams(q, "all");
        }}
      >
        <div className="relative flex-1">
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="搜索讲义、批注、题库题目、导图节点（如：指针、极限、C++）…"
            autoFocus
            className="w-full rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-3 py-2 pr-8 text-sm text-gray-800 dark:text-gray-200 focus:border-brand-500 dark:focus:border-brand-400 focus:outline-none focus:ring-1 focus:ring-brand-500"
          />
          {q && (
            <button
              type="button"
              onClick={() => {
                setQ("");
                setCourseFilter("all");
                setSearchParams(new URLSearchParams());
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

      {!urlQ && !isFetching && (
        <div className="mt-6 rounded-xl border border-dashed border-gray-200 bg-gray-50/50 p-5 text-xs text-gray-500 dark:border-gray-700 dark:bg-gray-900/40 dark:text-gray-400">
          <div className="font-medium text-gray-700 dark:text-gray-300">可以搜什么？</div>
          <ul className="mt-2 grid gap-1.5 sm:grid-cols-2">
            <li>• <strong>讲义正文</strong>：已生成/导入的章节段落与代码</li>
            <li>• <strong>个人批注</strong>：划词原文与手写备注笔记</li>
            <li>• <strong>题库题目</strong>：题干、选项、解析与 AI 解析</li>
            <li>• <strong>思维导图</strong>：导图标题、节点名称与节点笔记</li>
          </ul>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <span>试试搜索：</span>
            {["指针", "C++", "极限", "内存"].map((kw) => (
              <button
                key={kw}
                type="button"
                onClick={() => {
                  setQ(kw);
                  updateParams(kw, "all");
                }}
                className="rounded-full border border-gray-200 bg-white px-2.5 py-0.5 text-xs text-gray-700 transition hover:border-brand-400 hover:text-brand-600 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-300"
              >
                {kw}
              </button>
            ))}
          </div>
        </div>
      )}

      {isFetching && (
        <div className="mt-10 flex justify-center">
          <Spinner />
        </div>
      )}
      {isError && urlQ && (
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
      {!isFetching && urlQ && data && allResults.length === 0 && (
        <EmptyState
          icon="🫥"
          title="没有找到相关内容"
          hint="已检索课程讲义、批注、题库题目和思维导图；试试缩短关键词或换用同义词。"
        />
      )}
      {!isFetching && data && allResults.length > 0 && (
        <div className="mt-4 space-y-3">
          {/* 类型筛选标签 */}
          <div className="flex flex-wrap items-center gap-1.5">
            {(
              [
                ["all", "全部"],
                ["document", "讲义"],
                ["annotation", "批注"],
                ["bank", "题库"],
                ["mindmap", "导图"],
              ] as [HitKind, string][]
            ).map(([k, label]) => (
              <button
                key={k}
                type="button"
                onClick={() => {
                  setCourseFilter("all");
                  updateParams(urlQ, k);
                }}
                disabled={k !== "all" && kindCounts[k] === 0}
                className={`rounded-full px-2.5 py-1 text-xs font-medium transition ${
                  urlKind === k
                    ? "bg-brand-600 text-white"
                    : kindCounts[k] === 0 && k !== "all"
                      ? "bg-gray-100 text-gray-300 dark:bg-gray-800/50 dark:text-gray-600 cursor-not-allowed"
                      : "bg-gray-100 text-gray-600 hover:bg-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-700"
                }`}
              >
                {label} ({kindCounts[k]})
              </button>
            ))}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-xs text-gray-400 dark:text-gray-500">
              共 {filtered.length} 条结果
              {urlKind !== "all" || courseFilter !== "all"
                ? `（全部 ${allResults.length} 条）`
                : ""}
            </p>
            {courses.length > 1 && (
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => setCourseFilter("all")}
                  className={`rounded-full px-2.5 py-0.5 text-xs transition ${
                    courseFilter === "all"
                      ? "bg-gray-800 text-white dark:bg-gray-200 dark:text-gray-900"
                      : "bg-gray-100 text-gray-600 hover:bg-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-700"
                  }`}
                >
                  全部课程
                </button>
                {courses.map((c) => (
                  <button
                    key={c.id}
                    type="button"
                    onClick={() => setCourseFilter(c.id)}
                    className={`rounded-full px-2.5 py-0.5 text-xs transition ${
                      courseFilter === c.id
                        ? "bg-gray-800 text-white dark:bg-gray-200 dark:text-gray-900"
                        : "bg-gray-100 text-gray-600 hover:bg-gray-200 dark:bg-gray-800 dark:text-gray-300 dark:hover:bg-gray-700"
                    }`}
                  >
                    {c.title} ({c.count})
                  </button>
                ))}
              </div>
            )}
          </div>

          {filtered.length === 0 ? (
            <EmptyState icon="🔎" title="该分类下暂无匹配结果" hint="切换上方标签查看其他模块的命中内容。" />
          ) : (
            filtered.map((hit, i) => {
              const kind = hitKindOf(hit);
              const meta = KIND_META[kind];
              return (
                <Link
                  key={`${kind}-${hit.section_id}-${i}`}
                  to={hitHrefOf(hit)}
                  className="block rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-3.5 transition hover:border-brand-400 hover:shadow-xs"
                >
                  <div className="flex flex-wrap items-center gap-1.5 text-xs text-gray-500 dark:text-gray-400">
                    <span className={`rounded border px-1.5 py-0.5 text-[10px] font-medium ${meta.badgeClass}`}>
                      {meta.label}
                    </span>
                    {hit.subtitle ? (
                      <span className="text-gray-600 dark:text-gray-300">{hit.subtitle}</span>
                    ) : (
                      <>
                        <span className="font-medium text-brand-700 dark:text-brand-300">
                          {hit.course_title}
                        </span>
                        <span>·</span>
                        <span>{hit.document_title}</span>
                        {hit.heading && (
                          <>
                            <span>·</span>
                            <span className="text-gray-400 dark:text-gray-500">{hit.heading}</span>
                          </>
                        )}
                      </>
                    )}
                  </div>
                  <div
                    className="mt-1.5 text-sm leading-relaxed text-gray-700 dark:text-gray-300 break-words"
                    dangerouslySetInnerHTML={{ __html: safeSnippet(hit.snippet) }}
                  />
                </Link>
              );
            })
          )}
        </div>
      )}
    </div>
  );
}
