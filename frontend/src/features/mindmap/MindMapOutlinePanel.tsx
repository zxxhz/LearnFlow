// 思维导图左侧同步大纲面板：掌握度进度条、状态筛选、折叠联动、整行定位与直达详解
import { useMemo } from "react";
import type { MindMapNode, MindMapNodeMastery } from "../../lib/types";
import { computeMasteryStats } from "./mindmapLayout";

export type MasteryFilter = "all" | MindMapNodeMastery;

interface Props {
  root: MindMapNode;
  selectedNodeId: string | null;
  masteryFilter: MasteryFilter;
  onMasteryFilterChange: (filter: MasteryFilter) => void;
  onFocusNode: (nodeId: string) => void;
  onOpenDetail: (nodeId: string) => void;
  onToggleCollapse: (nodeId: string) => void;
  onClose: () => void;
}

const FILTER_OPTIONS: Array<{ key: MasteryFilter; label: string }> = [
  { key: "all", label: "全部" },
  { key: "unlearned", label: "未学" },
  { key: "learning", label: "学习中" },
  { key: "mastered", label: "已掌握" },
];

function masteryDotClass(mastery: MindMapNodeMastery | undefined, isRoot: boolean): string {
  if (isRoot) return "bg-brand-500";
  if (mastery === "mastered") return "bg-emerald-500";
  if (mastery === "learning") return "bg-amber-400";
  return "bg-gray-300 dark:bg-gray-600";
}

function masteryTitle(mastery: MindMapNodeMastery | undefined): string {
  if (mastery === "mastered") return "已掌握";
  if (mastery === "learning") return "学习中";
  return "未学";
}

/** 筛选开启时判断节点自身或后代是否匹配 */
function matchesOrHasMatch(node: MindMapNode, filter: MasteryFilter, depth: number): boolean {
  if (filter === "all") return true;
  if (depth > 0 && (node.mastery ?? "unlearned") === filter) return true;
  return (node.children || []).some((c) => matchesOrHasMatch(c, filter, depth + 1));
}

export default function MindMapOutlinePanel({
  root,
  selectedNodeId,
  masteryFilter,
  onMasteryFilterChange,
  onFocusNode,
  onOpenDetail,
  onToggleCollapse,
  onClose,
}: Props) {
  const stats = useMemo(() => computeMasteryStats(root), [root]);
  const masteredPct = stats.total > 0 ? Math.round((stats.mastered / stats.total) * 100) : 0;
  const learningPct = stats.total > 0 ? Math.round((stats.learning / stats.total) * 100) : 0;

  const renderNode = (node: MindMapNode, depth: number) => {
    const isRoot = depth === 0;
    const nodeMastery: MindMapNodeMastery = node.mastery ?? "unlearned";
    const selfMatches =
      masteryFilter === "all" || (!isRoot && nodeMastery === masteryFilter);

    if (!isRoot && !matchesOrHasMatch(node, masteryFilter, depth)) {
      return null;
    }

    const children = node.children || [];
    const hasChildren = children.length > 0;
    const isFiltered = masteryFilter !== "all";
    // 筛选态展开全部匹配项且禁用折叠按钮，防止出现“画布已折叠但大纲仍展开”的双端分裂
    const isCollapsed = !isFiltered && Boolean(node.collapsed);
    const isSelected = selectedNodeId === node.id;
    const hasDetail = !!(node.detail && node.detail.trim());

    const handleRowToggle = (e: React.MouseEvent) => {
      e.stopPropagation();
      if (isFiltered) return;
      onToggleCollapse(node.id);
    };

    return (
      <div key={node.id}>
        <div
          style={{ paddingLeft: `${8 + Math.min(depth, 6) * 14}px` }}
          className={`group flex items-center gap-1 rounded-lg pr-1.5 py-0.5 text-xs transition ${
            isSelected
              ? "bg-brand-50 dark:bg-brand-950/50 text-brand-700 dark:text-brand-300 font-semibold"
              : selfMatches
              ? "text-gray-700 dark:text-gray-200 hover:bg-gray-100 dark:hover:bg-gray-800/70"
              : "text-gray-400 dark:text-gray-500 hover:bg-gray-50 dark:hover:bg-gray-800/40"
          }`}
        >
          {/* 折叠/展开三角（仅全部视图且含子节点时可点，热区独立） */}
          {hasChildren && !isFiltered ? (
            <button
              type="button"
              onClick={handleRowToggle}
              onKeyDown={(e) => e.stopPropagation()}
              aria-label={isCollapsed ? "展开子分支" : "折叠子分支"}
              className="flex h-4 w-4 shrink-0 items-center justify-center rounded text-[9px] text-gray-400 hover:bg-gray-200 dark:hover:bg-gray-700 hover:text-gray-700 dark:hover:text-gray-200 transition"
            >
              {isCollapsed ? "▸" : "▾"}
            </button>
          ) : (
            <span className="h-4 w-4 shrink-0" />
          )}

          {/* 独立标题按钮：避免嵌套交互元素 */}
          <button
            type="button"
            onClick={() => onFocusNode(node.id)}
            onKeyDown={(e) => {
              if (e.key === "Enter" || e.key === " ") {
                e.stopPropagation();
              }
            }}
            className="flex min-w-0 flex-1 items-center gap-1.5 rounded py-1 text-left outline-none focus-visible:ring-2 focus-visible:ring-brand-500"
            title={node.title}
          >
            {/* 掌握度状态圆点 */}
            <span
              className={`h-2 w-2 shrink-0 rounded-full ${masteryDotClass(node.mastery, isRoot)}`}
              title={isRoot ? "中心主题" : masteryTitle(node.mastery)}
            />

            {/* 节点标题 */}
            <span
              className={`flex-1 truncate ${isRoot ? "font-bold text-gray-900 dark:text-gray-100" : ""}`}
            >
              {node.title}
            </span>
          </button>

          {/* 已有深度剖析时展示低调直达入口 */}
          {hasDetail && (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation();
                onOpenDetail(node.id);
              }}
              onKeyDown={(e) => e.stopPropagation()}
              aria-label={`打开「${node.title}」详解`}
              title="查看节点详解与提问"
              className="shrink-0 rounded p-0.5 text-[11px] opacity-65 hover:opacity-100 hover:bg-gray-200 dark:hover:bg-gray-700 transition"
            >
              📖
            </button>
          )}
        </div>

        {hasChildren && !isCollapsed && (
          <div className="space-y-0.5">
            {children.map((child) => renderNode(child, depth + 1))}
          </div>
        )}
      </div>
    );
  };

  return (
    <aside
      aria-label="导图大纲"
      className="flex h-full w-[260px] shrink-0 flex-col border-r border-gray-200 dark:border-gray-800 bg-white dark:bg-gray-900 shadow-lg lg:shadow-none"
    >
      {/* 头部 */}
      <div className="flex items-center justify-between border-b border-gray-100 dark:border-gray-800 px-3 py-2.5 shrink-0">
        <span className="text-xs font-bold text-gray-800 dark:text-gray-100">大纲视图</span>
        <button
          type="button"
          onClick={onClose}
          aria-label="收起大纲"
          title="收起大纲"
          className="flex h-6 w-6 items-center justify-center rounded-md text-xs text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-800 hover:text-gray-600 dark:hover:text-gray-200 transition"
        >
          ✕
        </button>
      </div>

      {/* 掌握进度条 */}
      <div className="border-b border-gray-100 dark:border-gray-800 px-3 py-2.5 space-y-2 shrink-0">
        <div className="flex items-center justify-between text-[11px]">
          <span className="text-gray-500 dark:text-gray-400">掌握进度</span>
          <span className="font-mono font-medium text-gray-700 dark:text-gray-200">
            {stats.mastered} / {stats.total}（{masteredPct}%）
          </span>
        </div>
        <div className="flex h-1.5 w-full overflow-hidden rounded-full bg-gray-100 dark:bg-gray-800">
          {masteredPct > 0 && (
            <div
              className="h-full bg-emerald-500 transition-all duration-300"
              style={{ width: `${masteredPct}%` }}
            />
          )}
          {learningPct > 0 && (
            <div
              className="h-full bg-amber-400 transition-all duration-300"
              style={{ width: `${learningPct}%` }}
            />
          )}
        </div>

        {/* 掌握状态筛选 */}
        <div className="flex flex-wrap gap-1 pt-0.5">
          {FILTER_OPTIONS.map((opt) => {
            const active = masteryFilter === opt.key;
            const count =
              opt.key === "all"
                ? stats.total
                : opt.key === "mastered"
                ? stats.mastered
                : opt.key === "learning"
                ? stats.learning
                : stats.unlearned;
            return (
              <button
                key={opt.key}
                type="button"
                aria-pressed={active}
                onClick={() => onMasteryFilterChange(opt.key)}
                className={`rounded-md px-1.5 py-0.5 text-[10px] font-medium transition ${
                  active
                    ? "bg-brand-600 text-white"
                    : "bg-gray-100 dark:bg-gray-800 text-gray-600 dark:text-gray-300 hover:bg-gray-200 dark:hover:bg-gray-700"
                }`}
              >
                {opt.label} {count}
              </button>
            );
          })}
        </div>
      </div>

      {/* 递归大纲树 */}
      <div className="flex-1 overflow-y-auto px-2 py-2 space-y-0.5">
        {renderNode(root, 0)}
      </div>
    </aside>
  );
}
