// 节点右键快捷上下文菜单：防视口溢出定位，整合高频编辑与 AI 扩写动作
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { MindMapNode, MindMapNodeMastery } from "../../lib/types";

interface Props {
  node: MindMapNode;
  isRoot: boolean;
  x: number;
  y: number;
  onClose: () => void;
  onAddChild: () => void;
  onAddSibling: () => void;
  onRename: () => void;
  onOpenDetail: () => void;
  onAiExpand: () => void;
  onToggleCollapse: () => void;
  onSetMastery: (mastery: MindMapNodeMastery) => void;
  onStartLink: () => void;
  onDelete: () => void;
}

const MASTERY_CHOICES: Array<{ key: MindMapNodeMastery; label: string; activeCls: string }> = [
  {
    key: "unlearned",
    label: "未学",
    activeCls: "bg-gray-200 text-gray-800 dark:bg-gray-600 dark:text-white",
  },
  {
    key: "learning",
    label: "学习中",
    activeCls: "bg-amber-100 text-amber-800 dark:bg-amber-900/70 dark:text-amber-200",
  },
  {
    key: "mastered",
    label: "已掌握",
    activeCls: "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/70 dark:text-emerald-200",
  },
];

export default function MindMapContextMenu({
  node,
  isRoot,
  x,
  y,
  onClose,
  onAddChild,
  onAddSibling,
  onRename,
  onOpenDetail,
  onAiExpand,
  onToggleCollapse,
  onSetMastery,
  onStartLink,
  onDelete,
}: Props) {
  const menuRef = useRef<HTMLDivElement>(null);
  const [pos, setPos] = useState({ left: x, top: y });

  // 按实际渲染尺寸修正菜单位置，防止右侧或底部溢出视口
  useLayoutEffect(() => {
    const el = menuRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    const pad = 12;
    const nextLeft = Math.max(pad, Math.min(x, window.innerWidth - rect.width - pad));
    const nextTop = Math.max(pad, Math.min(y, window.innerHeight - rect.height - pad));
    setPos({ left: nextLeft, top: nextTop });
  }, [x, y]);

  useEffect(() => {
    const onPointerDown = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        onClose();
      }
    };
    const onDismiss = () => onClose();
    window.addEventListener("mousedown", onPointerDown, true);
    window.addEventListener("wheel", onDismiss, { passive: true, capture: true });
    window.addEventListener("resize", onDismiss);
    return () => {
      window.removeEventListener("mousedown", onPointerDown, true);
      window.removeEventListener("wheel", onDismiss, true);
      window.removeEventListener("resize", onDismiss);
    };
  }, [onClose]);

  const hasChildren = !!(node.children && node.children.length > 0);
  const currentMastery: MindMapNodeMastery = node.mastery ?? "unlearned";

  const itemCls =
    "flex w-full items-center justify-between gap-4 rounded-lg px-2.5 py-1.5 text-left text-xs text-gray-700 dark:text-gray-200 hover:bg-gray-100 dark:hover:bg-gray-800 transition";

  const run = (fn: () => void) => {
    fn();
    onClose();
  };

  return (
    <div
      ref={menuRef}
      role="menu"
      aria-label={`「${node.title}」节点操作`}
      style={{ left: pos.left, top: pos.top }}
      onContextMenu={(e) => e.preventDefault()}
      className="fixed z-50 w-56 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-1.5 shadow-xl select-none"
    >
      <button type="button" role="menuitem" className={itemCls} onClick={() => run(onAddChild)}>
        <span>添加子分支</span>
        <kbd className="font-mono text-[10px] text-gray-400">Tab</kbd>
      </button>

      {!isRoot && (
        <button type="button" role="menuitem" className={itemCls} onClick={() => run(onAddSibling)}>
          <span>添加同级分支</span>
          <kbd className="font-mono text-[10px] text-gray-400">Enter</kbd>
        </button>
      )}

      <button type="button" role="menuitem" className={itemCls} onClick={() => run(onRename)}>
        <span>编辑名称</span>
        <kbd className="font-mono text-[10px] text-gray-400">F2</kbd>
      </button>

      <button type="button" role="menuitem" className={itemCls} onClick={() => run(onOpenDetail)}>
        <span>查看详解与提问</span>
        <kbd className="font-mono text-[10px] text-gray-400">Space</kbd>
      </button>

      <button
        type="button"
        role="menuitem"
        className="flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs font-medium text-brand-700 dark:text-brand-300 hover:bg-brand-50 dark:hover:bg-brand-950/50 transition"
        onClick={() => run(onAiExpand)}
      >
        <span>✨ AI 扩写此分支</span>
      </button>

      <div className="my-1 border-t border-gray-100 dark:border-gray-800" role="separator" />

      {hasChildren && (
        <button type="button" role="menuitem" className={itemCls} onClick={() => run(onToggleCollapse)}>
          <span>{node.collapsed ? "展开子分支" : "折叠子分支"}</span>
          <kbd className="font-mono text-[10px] text-gray-400">Ctrl+/</kbd>
        </button>
      )}

      {!isRoot && (
        <div className="px-2.5 py-1.5">
          <div className="mb-1 text-[10px] text-gray-400">掌握状态</div>
          <div className="grid grid-cols-3 gap-1">
            {MASTERY_CHOICES.map((ch) => (
              <button
                key={ch.key}
                type="button"
                aria-pressed={currentMastery === ch.key}
                onClick={() => run(() => onSetMastery(ch.key))}
                className={`rounded-md py-1 text-[11px] font-medium transition ${
                  currentMastery === ch.key
                    ? ch.activeCls
                    : "bg-gray-50 dark:bg-gray-800 text-gray-500 dark:text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-700"
                }`}
              >
                {ch.label}
              </button>
            ))}
          </div>
        </div>
      )}

      <button type="button" role="menuitem" className={itemCls} onClick={() => run(onStartLink)}>
        <span>建立横向连线</span>
      </button>

      {!isRoot && (
        <>
          <div className="my-1 border-t border-gray-100 dark:border-gray-800" role="separator" />
          <button
            type="button"
            role="menuitem"
            className="flex w-full items-center justify-between gap-4 rounded-lg px-2.5 py-1.5 text-left text-xs text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950/40 transition"
            onClick={() => run(onDelete)}
          >
            <span>删除此分支</span>
            <kbd className="font-mono text-[10px] text-red-400">Del</kbd>
          </button>
        </>
      )}
    </div>
  );
}
