// 思维导图纯函数布局与树操作引擎
// 支持三种成熟布局：逻辑图(lr)、双向放射思维导图(radial)、组织架构图(tb)
// 以及动态文本尺寸估算、键盘漫游、拖拽换父/排序、路径高亮、搜索与掌握度统计
import type { MindMapNode } from "../../lib/types";

export type MindMapLayoutMode = "lr" | "radial" | "tb";
export type NodeSide = "root" | "right" | "left" | "bottom";

export interface BranchColorSpec {
  border: string;
  bg: string;
  text: string;
  line: string;
  hex: string;
  lightBg: string;
  darkBg: string;
  lightText: string;
  darkText: string;
}

// 一级分支调色板（循环用于区分不同主干领域，含内联色值供 SVG 导出与小地图复用）
export const BRANCH_COLORS: BranchColorSpec[] = [
  {
    border: "border-blue-500",
    bg: "bg-blue-50/75 dark:bg-blue-950/45",
    text: "text-blue-700 dark:text-blue-300",
    line: "#3b82f6",
    hex: "#3b82f6",
    lightBg: "#eff6ff",
    darkBg: "#172554",
    lightText: "#1d4ed8",
    darkText: "#93c5fd",
  },
  {
    border: "border-emerald-500",
    bg: "bg-emerald-50/75 dark:bg-emerald-950/45",
    text: "text-emerald-700 dark:text-emerald-300",
    line: "#10b981",
    hex: "#10b981",
    lightBg: "#ecfdf5",
    darkBg: "#022c22",
    lightText: "#047857",
    darkText: "#6ee7b7",
  },
  {
    border: "border-amber-500",
    bg: "bg-amber-50/75 dark:bg-amber-950/45",
    text: "text-amber-700 dark:text-amber-300",
    line: "#f59e0b",
    hex: "#f59e0b",
    lightBg: "#fffbeb",
    darkBg: "#451a03",
    lightText: "#b45309",
    darkText: "#fcd34d",
  },
  {
    border: "border-purple-500",
    bg: "bg-purple-50/75 dark:bg-purple-950/45",
    text: "text-purple-700 dark:text-purple-300",
    line: "#8b5cf6",
    hex: "#8b5cf6",
    lightBg: "#faf5ff",
    darkBg: "#2e1065",
    lightText: "#6d28d9",
    darkText: "#c4b5fd",
  },
  {
    border: "border-rose-500",
    bg: "bg-rose-50/75 dark:bg-rose-950/45",
    text: "text-rose-700 dark:text-rose-300",
    line: "#f43f5e",
    hex: "#f43f5e",
    lightBg: "#fff1f2",
    darkBg: "#4c0519",
    lightText: "#be123c",
    darkText: "#fda4af",
  },
  {
    border: "border-cyan-500",
    bg: "bg-cyan-50/75 dark:bg-cyan-950/45",
    text: "text-cyan-700 dark:text-cyan-300",
    line: "#06b6d4",
    hex: "#06b6d4",
    lightBg: "#ecfeff",
    darkBg: "#083344",
    lightText: "#0e7490",
    darkText: "#67e8f9",
  },
  {
    border: "border-indigo-500",
    bg: "bg-indigo-50/75 dark:bg-indigo-950/45",
    text: "text-indigo-700 dark:text-indigo-300",
    line: "#6366f1",
    hex: "#6366f1",
    lightBg: "#eef2ff",
    darkBg: "#1e1b4b",
    lightText: "#4338ca",
    darkText: "#a5b4fc",
  },
];

export interface PositionedNode {
  node: MindMapNode;
  x: number;
  y: number;
  width: number;
  height: number;
  depth: number;
  branchIndex: number;
  side: NodeSide;
  hasChildren: boolean;
  collapsed: boolean;
  totalDescendants: number;
}

export interface TreeConnection {
  id: string;
  parentId: string;
  childId: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
  color: string;
  depth: number;
  orientation: "horizontal" | "vertical";
  side: NodeSide;
}

export interface LayoutBounds {
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}

export interface LayoutResult {
  positionedNodes: PositionedNode[];
  connections: TreeConnection[];
  bounds: LayoutBounds;
}

// 间距常量
const HORIZONTAL_GAP = 72;
const VERTICAL_GAP = 26;
const H_SIBLING_GAP = 22;
const VERTICAL_LEVEL_GAP = 64;

/** 估算文本视觉宽度单元（CJK/全角字符按 1.85，ASCII 按 1.0） */
export function estimateVisualUnits(text: string): number {
  let units = 0;
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (
      code > 0x2e80 ||
      (code >= 0x3000 && code <= 0x303f) ||
      (code >= 0xff00 && code <= 0xffef)
    ) {
      units += 1.85;
    } else if (code >= 0x41 && code <= 0x5a) {
      units += 1.15;
    } else {
      units += 1.0;
    }
  }
  return units;
}

/** 递归统计所有后代节点数 */
export function countAllDescendants(node: MindMapNode): number {
  let total = 0;
  for (const c of node.children || []) {
    total += 1 + countAllDescendants(c);
  }
  return total;
}

/** 动态估算节点卡片宽高（支持标题最多 2 行 + 可选摘要 1 行，预留折叠按钮与详情图标空间） */
export function measureNodeSize(
  node: MindMapNode,
  depth: number
): { width: number; height: number } {
  const title = (node.title || "").trim() || "未命名概念";
  const summary = depth > 0 ? (node.summary || "").trim() : "";
  const hasChildren = !!(node.children && node.children.length > 0);
  const hasDetail = !!(node.detail && node.detail.trim().length > 0);
  const hasMastery = depth > 0 && (node.mastery === "mastered" || node.mastery === "learning");

  const titleUnits = estimateVisualUnits(title);
  const summaryUnits = summary ? estimateVisualUnits(summary) : 0;

  if (depth === 0) {
    const pxPerUnit = 8.4;
    const extraW = 48 + (hasChildren ? 28 : 0) + (hasDetail ? 22 : 0);
    const rawW = titleUnits * pxPerUnit + extraW;
    const width = Math.round(Math.min(310, Math.max(176, rawW)));
    const contentW = width - extraW;
    const lines = Math.max(1, Math.min(2, Math.ceil((titleUnits * pxPerUnit) / Math.max(88, contentW))));
    const height = lines > 1 ? 68 : 50;
    return { width, height };
  }

  if (depth === 1) {
    const pxPerUnit = 7.6;
    const extraW = 42 + (hasChildren ? 30 : 0) + (hasDetail ? 22 : 0) + (hasMastery ? 16 : 0);
    const titleRawW = titleUnits * pxPerUnit + extraW;
    const summaryRawW = summary ? Math.min(230, summaryUnits * 5.8) + extraW : 0;
    const width = Math.round(Math.min(280, Math.max(156, Math.max(titleRawW, summaryRawW))));
    const innerTitleW = Math.max(84, width - extraW);
    const titleLines = Math.max(1, Math.min(2, Math.ceil((titleUnits * pxPerUnit) / innerTitleW)));
    let height = titleLines > 1 ? 58 : 44;
    if (summary) height += 18;
    height = Math.min(82, height);
    return { width, height };
  }

  const pxPerUnit = 7.1;
  const extraW = 36 + (hasChildren ? 30 : 0) + (hasDetail ? 22 : 0) + (hasMastery ? 16 : 0);
  const titleRawW = titleUnits * pxPerUnit + extraW;
  const summaryRawW = summary ? Math.min(220, summaryUnits * 5.6) + extraW : 0;
  const width = Math.round(Math.min(272, Math.max(144, Math.max(titleRawW, summaryRawW))));
  const innerTitleW = Math.max(80, width - extraW);
  const titleLines = Math.max(1, Math.min(2, Math.ceil((titleUnits * pxPerUnit) / innerTitleW)));
  let height = titleLines > 1 ? 52 : 38;
  if (summary) height += 16;
  height = Math.min(76, height);
  return { width, height };
}

/** 计算给定节点集合的外接矩形 */
function computeBounds(nodes: PositionedNode[]): LayoutBounds {
  if (nodes.length === 0) {
    return { minX: 0, maxX: 0, minY: 0, maxY: 0 };
  }
  let minX = Infinity;
  let maxX = -Infinity;
  let minY = Infinity;
  let maxY = -Infinity;
  for (const n of nodes) {
    if (n.x < minX) minX = n.x;
    if (n.x + n.width > maxX) maxX = n.x + n.width;
    if (n.y < minY) minY = n.y;
    if (n.y + n.height > maxY) maxY = n.y + n.height;
  }
  return { minX, maxX, minY, maxY };
}

/** 三模式统一布局计算入口 */
export function computeMindMapLayout(
  root: MindMapNode,
  layout: MindMapLayoutMode = "lr"
): LayoutResult {
  const nodesList: PositionedNode[] = [];
  const connsList: TreeConnection[] = [];
  const sizeCache = new Map<string, { width: number; height: number }>();

  const getSize = (node: MindMapNode, depth: number) => {
    const key = `${depth}:${node.id}`;
    let sz = sizeCache.get(key);
    if (!sz) {
      sz = measureNodeSize(node, depth);
      sizeCache.set(key, sz);
    }
    return sz;
  };

  if (layout === "tb") {
    const widthCache = new Map<string, number>();

    const computeSubtreeWidth = (node: MindMapNode, depth: number): number => {
      const sz = getSize(node, depth);
      if (!node.children || node.children.length === 0 || node.collapsed) {
        widthCache.set(node.id, sz.width);
        return sz.width;
      }
      let total = 0;
      for (const child of node.children) {
        total += computeSubtreeWidth(child, depth + 1);
      }
      total += (node.children.length - 1) * H_SIBLING_GAP;
      const w = Math.max(sz.width, total);
      widthCache.set(node.id, w);
      return w;
    };

    const placeTB = (
      node: MindMapNode,
      startX: number,
      y: number,
      depth: number,
      branchIndex: number
    ) => {
      const sz = getSize(node, depth);
      const subtreeW = widthCache.get(node.id) ?? sz.width;
      const x = startX + (subtreeW - sz.width) / 2;

      nodesList.push({
        node,
        x,
        y,
        width: sz.width,
        height: sz.height,
        depth,
        branchIndex,
        side: depth === 0 ? "root" : "bottom",
        hasChildren: !!(node.children && node.children.length > 0),
        collapsed: !!node.collapsed,
        totalDescendants: countAllDescendants(node),
      });

      if (node.children && node.children.length > 0 && !node.collapsed) {
        const childrenTotalW =
          node.children.reduce((acc, c) => acc + (widthCache.get(c.id) ?? 0), 0) +
          (node.children.length - 1) * H_SIBLING_GAP;
        let childX = startX + Math.max(0, (subtreeW - childrenTotalW) / 2);
        const childY = y + sz.height + VERTICAL_LEVEL_GAP;
        const parentMidX = x + sz.width / 2;

        node.children.forEach((child, i) => {
          const childSz = getSize(child, depth + 1);
          const childSubW = widthCache.get(child.id) ?? childSz.width;
          const childBranchIdx = depth === 0 ? i % BRANCH_COLORS.length : branchIndex;
          const childMidX = childX + childSubW / 2;

          connsList.push({
            id: `${node.id}-${child.id}`,
            parentId: node.id,
            childId: child.id,
            x1: parentMidX,
            y1: y + sz.height,
            x2: childMidX,
            y2: childY,
            color: BRANCH_COLORS[childBranchIdx]?.line || "#94a3b8",
            depth,
            orientation: "vertical",
            side: "bottom",
          });

          placeTB(child, childX, childY, depth + 1, childBranchIdx);
          childX += childSubW + H_SIBLING_GAP;
        });
      }
    };

    computeSubtreeWidth(root, 0);
    placeTB(root, 0, 0, 0, 0);
    return {
      positionedNodes: nodesList,
      connections: connsList,
      bounds: computeBounds(nodesList),
    };
  }

  // 水平方向辅助（lr 与 radial 共用）
  const heightCache = new Map<string, number>();

  const computeSubtreeHeight = (node: MindMapNode, depth: number): number => {
    const sz = getSize(node, depth);
    if (!node.children || node.children.length === 0 || node.collapsed) {
      heightCache.set(node.id, sz.height);
      return sz.height;
    }
    let total = 0;
    for (const child of node.children) {
      total += computeSubtreeHeight(child, depth + 1);
    }
    total += (node.children.length - 1) * VERTICAL_GAP;
    const h = Math.max(sz.height, total);
    heightCache.set(node.id, h);
    return h;
  };

  const placeHorizontalSubtree = (
    node: MindMapNode,
    anchorX: number, // right 方向为节点左边缘 x；left 方向为节点右边缘 x
    startY: number,
    depth: number,
    branchIndex: number,
    side: "right" | "left"
  ) => {
    const sz = getSize(node, depth);
    const subtreeH = heightCache.get(node.id) ?? sz.height;
    const x = side === "right" ? anchorX : anchorX - sz.width;
    const y = startY + (subtreeH - sz.height) / 2;

    nodesList.push({
      node,
      x,
      y,
      width: sz.width,
      height: sz.height,
      depth,
      branchIndex,
      side,
      hasChildren: !!(node.children && node.children.length > 0),
      collapsed: !!node.collapsed,
      totalDescendants: countAllDescendants(node),
    });

    if (node.children && node.children.length > 0 && !node.collapsed) {
      const childrenTotalH =
        node.children.reduce((acc, c) => acc + (heightCache.get(c.id) ?? 0), 0) +
        (node.children.length - 1) * VERTICAL_GAP;
      let childY = startY + Math.max(0, (subtreeH - childrenTotalH) / 2);
      const childAnchorX =
        side === "right" ? x + sz.width + HORIZONTAL_GAP : x - HORIZONTAL_GAP;
      const parentMidY = y + sz.height / 2;

      node.children.forEach((child, i) => {
        const childSz = getSize(child, depth + 1);
        const childSubH = heightCache.get(child.id) ?? childSz.height;
        const childBranchIdx = depth === 0 ? i % BRANCH_COLORS.length : branchIndex;
        const childMidY = childY + (childSubH - childSz.height) / 2 + childSz.height / 2;

        connsList.push({
          id: `${node.id}-${child.id}`,
          parentId: node.id,
          childId: child.id,
          x1: side === "right" ? x + sz.width : x,
          y1: parentMidY,
          x2: childAnchorX,
          y2: childMidY,
          color: BRANCH_COLORS[childBranchIdx]?.line || "#94a3b8",
          depth,
          orientation: "horizontal",
          side,
        });

        placeHorizontalSubtree(child, childAnchorX, childY, depth + 1, childBranchIdx, side);
        childY += childSubH + VERTICAL_GAP;
      });
    }
  };

  computeSubtreeHeight(root, 0);

  if (layout === "lr") {
    placeHorizontalSubtree(root, 0, 0, 0, 0, "right");
    // 根节点 side 语义归一化
    if (nodesList.length > 0 && nodesList[0].depth === 0) {
      nodesList[0].side = "root";
    }
    return {
      positionedNodes: nodesList,
      connections: connsList,
      bounds: computeBounds(nodesList),
    };
  }

  // radial：根节点居中于 (0, 0)，一级分支按子树高度贪心均衡分配到左右两侧
  const rootSz = getSize(root, 0);
  const rootMidY = rootSz.height / 2;
  nodesList.push({
    node: root,
    x: 0,
    y: 0,
    width: rootSz.width,
    height: rootSz.height,
    depth: 0,
    branchIndex: 0,
    side: "root",
    hasChildren: !!(root.children && root.children.length > 0),
    collapsed: !!root.collapsed,
    totalDescendants: countAllDescendants(root),
  });

  if (root.children && root.children.length > 0 && !root.collapsed) {
    const rightGroup: Array<{ child: MindMapNode; branchIndex: number; h: number }> = [];
    const leftGroup: Array<{ child: MindMapNode; branchIndex: number; h: number }> = [];
    let rightTotalH = 0;
    let leftTotalH = 0;

    root.children.forEach((child, i) => {
      const h = heightCache.get(child.id) ?? getSize(child, 1).height;
      const entry = { child, branchIndex: i % BRANCH_COLORS.length, h };
      if (i === 0 || rightTotalH <= leftTotalH) {
        rightGroup.push(entry);
        rightTotalH += h + (rightGroup.length > 1 ? VERTICAL_GAP : 0);
      } else {
        leftGroup.push(entry);
        leftTotalH += h + (leftGroup.length > 1 ? VERTICAL_GAP : 0);
      }
    });

    const placeSideGroup = (
      group: Array<{ child: MindMapNode; branchIndex: number; h: number }>,
      totalH: number,
      side: "right" | "left"
    ) => {
      if (group.length === 0) return;
      let curY = rootMidY - totalH / 2;
      const childAnchorX =
        side === "right" ? rootSz.width + HORIZONTAL_GAP : -HORIZONTAL_GAP;

      for (const item of group) {
        const childSz = getSize(item.child, 1);
        const childMidY = curY + (item.h - childSz.height) / 2 + childSz.height / 2;
        connsList.push({
          id: `${root.id}-${item.child.id}`,
          parentId: root.id,
          childId: item.child.id,
          x1: side === "right" ? rootSz.width : 0,
          y1: rootMidY,
          x2: childAnchorX,
          y2: childMidY,
          color: BRANCH_COLORS[item.branchIndex]?.line || "#94a3b8",
          depth: 0,
          orientation: "horizontal",
          side,
        });
        placeHorizontalSubtree(item.child, childAnchorX, curY, 1, item.branchIndex, side);
        curY += item.h + VERTICAL_GAP;
      }
    };

    placeSideGroup(rightGroup, rightTotalH, "right");
    placeSideGroup(leftGroup, leftTotalH, "left");
  }

  return {
    positionedNodes: nodesList,
    connections: connsList,
    bounds: computeBounds(nodesList),
  };
}

// ==============================================================================
// 纯不可变树操作工具函数
// ==============================================================================

/** 生成客户端唯一新节点 ID */
export function createClientNodeId(): string {
  return `node_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 7)}`;
}

/** 收集从根节点到目标节点的完整路径 ID（含自身），用于高亮激活链路 */
export function collectAncestorIds(root: MindMapNode, targetId: string | null): Set<string> {
  const result = new Set<string>();
  if (!targetId) return result;
  const dfs = (cur: MindMapNode): boolean => {
    if (cur.id === targetId) {
      result.add(cur.id);
      return true;
    }
    for (const c of cur.children || []) {
      if (dfs(c)) {
        result.add(cur.id);
        return true;
      }
    }
    return false;
  };
  dfs(root);
  return result;
}

/** 将目标节点的所有祖先展开（搜索/大纲定位跳转） */
export function expandAncestors(root: MindMapNode, targetId: string): MindMapNode {
  const ancestors = collectAncestorIds(root, targetId);
  if (ancestors.size === 0) return root;
  const visit = (cur: MindMapNode): MindMapNode => {
    const needExpand = ancestors.has(cur.id) && cur.id !== targetId && cur.collapsed;
    const nextChildren = cur.children ? cur.children.map(visit) : undefined;
    const childrenChanged =
      nextChildren !== undefined &&
      cur.children !== undefined &&
      nextChildren.some((c, idx) => c !== cur.children![idx]);
    if (!needExpand && !childrenChanged) return cur;
    return {
      ...cur,
      collapsed: needExpand ? false : cur.collapsed,
      children: nextChildren ?? cur.children,
    };
  };
  return visit(root);
}

/** 检测 candidateId 是否是 ancestorId 的子孙节点（防环检查） */
export function isDescendant(
  root: MindMapNode,
  ancestorId: string,
  candidateId: string
): boolean {
  const find = (cur: MindMapNode): MindMapNode | null => {
    if (cur.id === ancestorId) return cur;
    for (const c of cur.children || []) {
      const f = find(c);
      if (f) return f;
    }
    return null;
  };
  const anc = find(root);
  if (!anc) return false;
  const contains = (cur: MindMapNode): boolean => {
    for (const c of cur.children || []) {
      if (c.id === candidateId || contains(c)) return true;
    }
    return false;
  };
  return contains(anc);
}

/** 查找目标节点的父节点及其下标 */
export function findParentAndIndex(
  root: MindMapNode,
  targetId: string
): { parent: MindMapNode; index: number } | null {
  const children = root.children || [];
  for (let i = 0; i < children.length; i++) {
    if (children[i].id === targetId) {
      return { parent: root, index: i };
    }
    const found = findParentAndIndex(children[i], targetId);
    if (found) return found;
  }
  return null;
}

/** 不可变更新节点字段 */
export function updateNodeInTree(
  root: MindMapNode,
  nodeId: string,
  updates: Partial<MindMapNode>
): MindMapNode {
  if (root.id === nodeId) {
    return { ...root, ...updates };
  }
  if (!root.children || root.children.length === 0) return root;
  const nextChildren = root.children.map((c) => updateNodeInTree(c, nodeId, updates));
  if (nextChildren.every((c, idx) => c === root.children![idx])) return root;
  return { ...root, children: nextChildren };
}

/** 向指定父节点追加子节点并自动展开父节点 */
export function addChildToNode(
  root: MindMapNode,
  parentId: string,
  newNode: MindMapNode
): MindMapNode {
  if (root.id === parentId) {
    return {
      ...root,
      collapsed: false,
      children: [...(root.children || []), newNode],
    };
  }
  if (!root.children || root.children.length === 0) return root;
  const nextChildren = root.children.map((c) => addChildToNode(c, parentId, newNode));
  if (nextChildren.every((c, idx) => c === root.children![idx])) return root;
  return { ...root, children: nextChildren };
}

/** 在目标节点后插入同级节点（目标为根节点时追加为子节点） */
export function addSiblingToNode(
  root: MindMapNode,
  targetId: string,
  newNode: MindMapNode
): MindMapNode {
  if (root.id === targetId) {
    return addChildToNode(root, root.id, newNode);
  }
  const visit = (cur: MindMapNode): MindMapNode => {
    const children = cur.children || [];
    const idx = children.findIndex((c) => c.id === targetId);
    if (idx >= 0) {
      const next = [...children];
      next.splice(idx + 1, 0, newNode);
      return { ...cur, collapsed: false, children: next };
    }
    if (children.length === 0) return cur;
    const nextChildren = children.map(visit);
    if (nextChildren.every((c, i) => c === children[i])) return cur;
    return { ...cur, children: nextChildren };
  };
  return visit(root);
}

/** 收集节点及其全部后代的 ID */
function collectSubtreeIds(node: MindMapNode, out: Set<string>): void {
  out.add(node.id);
  for (const c of node.children || []) {
    collectSubtreeIds(c, out);
  }
}

/** 删除非根节点，返回新树、被删子树 ID 集合以及推荐新焦点（优先相邻兄弟，否则父节点） */
export function deleteNodeFromTree(
  root: MindMapNode,
  targetId: string
): { tree: MindMapNode; removedIds: Set<string>; fallbackFocusId: string | null } | null {
  if (root.id === targetId) return null;
  const parentInfo = findParentAndIndex(root, targetId);
  if (!parentInfo) return null;

  const { parent, index } = parentInfo;
  const siblings = parent.children || [];
  const victim = siblings[index];
  const removedIds = new Set<string>();
  collectSubtreeIds(victim, removedIds);

  let fallbackFocusId: string | null = parent.id;
  if (siblings.length > 1) {
    fallbackFocusId = index < siblings.length - 1 ? siblings[index + 1].id : siblings[index - 1].id;
  }

  const removeVisit = (cur: MindMapNode): MindMapNode => {
    const children = cur.children || [];
    if (cur.id === parent.id) {
      return {
        ...cur,
        children: children.filter((c) => c.id !== targetId),
      };
    }
    if (children.length === 0) return cur;
    const nextChildren = children.map(removeVisit);
    if (nextChildren.every((c, i) => c === children[i])) return cur;
    return { ...cur, children: nextChildren };
  };

  return {
    tree: removeVisit(root),
    removedIds,
    fallbackFocusId,
  };
}

/** 拖拽换父与同级排序（含防环校验） */
export function reparentNode(
  root: MindMapNode,
  draggedId: string,
  targetId: string,
  position: "inside" | "before" | "after"
): MindMapNode | null {
  if (draggedId === root.id || draggedId === targetId) return null;
  if (isDescendant(root, draggedId, targetId)) return null;
  if (position !== "inside" && targetId === root.id) return null;

  const draggedInfo = findParentAndIndex(root, draggedId);
  if (!draggedInfo) return null;
  const draggedNode = draggedInfo.parent.children![draggedInfo.index];

  // 同位置无变化时提前返回 null 避免产生冗余历史与保存请求
  if (position === "inside" && draggedInfo.parent.id === targetId) {
    const targetChildren = draggedInfo.parent.children || [];
    if (draggedInfo.index === targetChildren.length - 1) return null;
  }
  if (position !== "inside") {
    const targetInfo = findParentAndIndex(root, targetId);
    if (!targetInfo) return null;
    if (targetInfo.parent.id === draggedInfo.parent.id) {
      const targetIdx = targetInfo.index;
      if (
        (position === "before" && draggedInfo.index === targetIdx - 1) ||
        (position === "after" && draggedInfo.index === targetIdx + 1)
      ) {
        return null;
      }
    }
  }

  // 1. 从原位置摘除
  const removeDragged = (cur: MindMapNode): MindMapNode => {
    const children = cur.children || [];
    if (children.some((c) => c.id === draggedId)) {
      return { ...cur, children: children.filter((c) => c.id !== draggedId) };
    }
    if (children.length === 0) return cur;
    const next = children.map(removeDragged);
    if (next.every((c, i) => c === children[i])) return cur;
    return { ...cur, children: next };
  };
  const pruned = removeDragged(root);

  // 2. 插入新位置
  if (position === "inside") {
    return addChildToNode(pruned, targetId, draggedNode);
  }

  const insertRelative = (cur: MindMapNode): MindMapNode => {
    const children = cur.children || [];
    const idx = children.findIndex((c) => c.id === targetId);
    if (idx >= 0) {
      const insertAt = position === "before" ? idx : idx + 1;
      const next = [...children];
      next.splice(insertAt, 0, draggedNode);
      return { ...cur, collapsed: false, children: next };
    }
    if (children.length === 0) return cur;
    const nextChildren = children.map(insertRelative);
    if (nextChildren.every((c, i) => c === children[i])) return cur;
    return { ...cur, children: nextChildren };
  };

  return insertRelative(pruned);
}

/** 展开全部节点 */
export function expandAllNodes(root: MindMapNode): MindMapNode {
  const nextChildren = root.children ? root.children.map(expandAllNodes) : undefined;
  const changed =
    !!root.collapsed ||
    (nextChildren !== undefined &&
      root.children !== undefined &&
      nextChildren.some((c, i) => c !== root.children![i]));
  if (!changed) return root;
  return { ...root, collapsed: false, children: nextChildren ?? root.children };
}

/** 折叠至指定展开深度（depth >= maxOpenDepth 且有子节点的置 collapsed=true，其余 false） */
export function collapseToDepth(
  root: MindMapNode,
  maxOpenDepth: number,
  depth = 0
): MindMapNode {
  const hasChildren = !!(root.children && root.children.length > 0);
  const nextCollapsed = hasChildren ? depth >= maxOpenDepth : false;
  const nextChildren = root.children
    ? root.children.map((c) => collapseToDepth(c, maxOpenDepth, depth + 1))
    : undefined;
  const changed =
    Boolean(root.collapsed) !== nextCollapsed ||
    (nextChildren !== undefined &&
      root.children !== undefined &&
      nextChildren.some((c, i) => c !== root.children![i]));
  if (!changed) return root;
  return { ...root, collapsed: nextCollapsed, children: nextChildren ?? root.children };
}

/** 深度优先搜索标题或摘要包含关键词的节点 ID 列表 */
export function searchTreeNodes(root: MindMapNode, query: string): string[] {
  const q = query.trim().toLowerCase();
  if (!q) return [];
  const hits: string[] = [];
  const dfs = (cur: MindMapNode) => {
    const titleMatch = (cur.title || "").toLowerCase().includes(q);
    const summaryMatch = (cur.summary || "").toLowerCase().includes(q);
    if (titleMatch || summaryMatch) hits.push(cur.id);
    for (const c of cur.children || []) dfs(c);
  };
  dfs(root);
  return hits;
}

/** 统计学习掌握度（默认排除根节点；仅根节点时按 1 计） */
export function computeMasteryStats(root: MindMapNode): {
  total: number;
  mastered: number;
  learning: number;
  unlearned: number;
} {
  let mastered = 0;
  let learning = 0;
  let unlearned = 0;
  const visit = (cur: MindMapNode, depth: number) => {
    if (depth > 0) {
      const m = cur.mastery ?? "unlearned";
      if (m === "mastered") mastered += 1;
      else if (m === "learning") learning += 1;
      else unlearned += 1;
    }
    for (const c of cur.children || []) visit(c, depth + 1);
  };
  visit(root, 0);
  const total = mastered + learning + unlearned;
  if (total === 0) {
    const m = root.mastery ?? "unlearned";
    return {
      total: 1,
      mastered: m === "mastered" ? 1 : 0,
      learning: m === "learning" ? 1 : 0,
      unlearned: m === "unlearned" ? 1 : 0,
    };
  }
  return { total, mastered, learning, unlearned };
}

/** 键盘方向键漫游：按布局方向与左右分支镜像语义计算下一个焦点节点 */
export function getKeyboardNavTarget(
  positionedNodes: PositionedNode[],
  root: MindMapNode,
  currentId: string | null,
  key: "ArrowUp" | "ArrowDown" | "ArrowLeft" | "ArrowRight",
  layout: MindMapLayoutMode
): string | null {
  if (positionedNodes.length === 0) return null;
  if (!currentId) return root.id;

  const posMap = new Map(positionedNodes.map((p) => [p.node.id, p]));
  const currentPos = posMap.get(currentId);
  if (!currentPos) return root.id;

  const parentInfo = findParentAndIndex(root, currentId);
  const visibleChildren =
    !currentPos.collapsed && currentPos.node.children ? currentPos.node.children : [];

  const pickNearestByCoord = (candidates: PositionedNode[], axis: "x" | "y"): string | null => {
    if (candidates.length === 0) return null;
    const targetVal =
      axis === "y"
        ? currentPos.y + currentPos.height / 2
        : currentPos.x + currentPos.width / 2;
    let best = candidates[0];
    let bestDist = Infinity;
    for (const c of candidates) {
      const val = axis === "y" ? c.y + c.height / 2 : c.x + c.width / 2;
      const dist = Math.abs(val - targetVal);
      if (dist < bestDist) {
        bestDist = dist;
        best = c;
      }
    }
    return best.node.id;
  };

  if (layout === "tb") {
    if (key === "ArrowUp") return parentInfo ? parentInfo.parent.id : null;
    if (key === "ArrowDown") {
      const childPos = visibleChildren
        .map((c) => posMap.get(c.id))
        .filter((p): p is PositionedNode => !!p);
      return pickNearestByCoord(childPos, "x");
    }
    if (!parentInfo) return null;
    const siblings = parentInfo.parent.children || [];
    const nextIdx = key === "ArrowLeft" ? parentInfo.index - 1 : parentInfo.index + 1;
    return siblings[nextIdx]?.id ?? null;
  }

  // lr / radial：根节点特殊处理
  if (currentPos.depth === 0) {
    if (layout === "radial") {
      if (key === "ArrowRight") {
        const rightKids = visibleChildren
          .map((c) => posMap.get(c.id))
          .filter((p): p is PositionedNode => !!p && p.side === "right");
        return pickNearestByCoord(rightKids, "y");
      }
      if (key === "ArrowLeft") {
        const leftKids = visibleChildren
          .map((c) => posMap.get(c.id))
          .filter((p): p is PositionedNode => !!p && p.side === "left");
        return pickNearestByCoord(leftKids, "y");
      }
      return null;
    }
    if (key === "ArrowRight") {
      const kids = visibleChildren
        .map((c) => posMap.get(c.id))
        .filter((p): p is PositionedNode => !!p);
      return pickNearestByCoord(kids, "y");
    }
    return null;
  }

  // 非根节点
  const isLeftSide = currentPos.side === "left";
  const towardChildren = isLeftSide ? "ArrowLeft" : "ArrowRight";
  const towardParent = isLeftSide ? "ArrowRight" : "ArrowLeft";

  if (key === towardChildren) {
    const kids = visibleChildren
      .map((c) => posMap.get(c.id))
      .filter((p): p is PositionedNode => !!p);
    return pickNearestByCoord(kids, "y");
  }
  if (key === towardParent) {
    return parentInfo ? parentInfo.parent.id : null;
  }

  // ArrowUp / ArrowDown：优先同侧兄弟，否则找同深度相邻节点
  if (parentInfo) {
    const sameSideSiblings = (parentInfo.parent.children || [])
      .map((c) => posMap.get(c.id))
      .filter((p): p is PositionedNode => !!p && p.side === currentPos.side)
      .sort((a, b) => a.y - b.y);
    const curSibIdx = sameSideSiblings.findIndex((p) => p.node.id === currentId);
    if (curSibIdx >= 0) {
      const delta = key === "ArrowUp" ? -1 : 1;
      if (sameSideSiblings[curSibIdx + delta]) {
        return sameSideSiblings[curSibIdx + delta].node.id;
      }
    }
  }

  const sameDepthNodes = positionedNodes
    .filter((p) => p.depth === currentPos.depth && p.side === currentPos.side)
    .sort((a, b) => a.y - b.y);
  const idx = sameDepthNodes.findIndex((p) => p.node.id === currentId);
  if (idx >= 0) {
    const delta = key === "ArrowUp" ? -1 : 1;
    return sameDepthNodes[idx + delta]?.node.id ?? null;
  }
  return null;
}
