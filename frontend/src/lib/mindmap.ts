// 思维导图树结构工具：画布页 / 节点详情抽屉共用的递归查找与详情归一化
import type { MindMapDetail, MindMapNode } from "./types";

/** 深度优先在树中查找指定 id 的节点（含根节点），未命中返回 null */
export function findNodeInTree(node: MindMapNode, targetId: string): MindMapNode | null {
  if (node.id === targetId) return node;
  for (const c of node.children || []) {
    const f = findNodeInTree(c, targetId);
    if (f) return f;
  }
  return null;
}

type UnknownRecord = Record<string, unknown>;

function isRecord(value: unknown): value is UnknownRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseMaybeJson(value: unknown): unknown {
  if (typeof value !== "string") return value;
  const text = value.trim();
  if (!text) return null;
  if (text[0] !== "{" && text[0] !== "[") return null;
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

const MAX_NODE_DEPTH = 64;

function normalizeNode(
  raw: unknown,
  fallbackTitle = "中心主题",
  depth = 0,
  path = "0"
): MindMapNode | null {
  const parsed = parseMaybeJson(raw);
  if (!isRecord(parsed) || depth > MAX_NODE_DEPTH) return null;

  const rawChildren = parsed.children;
  const hasSignal =
    ["id", "title", "text", "name", "label", "children"].some((key) => {
      const v = parsed[key];
      return v !== undefined && v !== null && v !== "";
    });
  if (!hasSignal) return null;

  // 缺 id 时生成稳定 id（按树位推导），避免每次详情归一化都换 id 导致选中态丢失
  const id = String(parsed.id ?? "").trim() || (depth === 0 ? "node_root" : `node_${path}`);
  const rawTitle = parsed.title ?? parsed.text ?? parsed.name ?? parsed.label;
  const title = String(rawTitle ?? "").trim() || (depth === 0 ? fallbackTitle : "分支主题");
  const summary = typeof parsed.summary === "string" ? parsed.summary : "";
  const detail = typeof parsed.detail === "string" ? parsed.detail : "";
  const collapsed = Boolean(parsed.collapsed);
  const rawMastery = parsed.mastery;
  const mastery =
    rawMastery === "unlearned" || rawMastery === "learning" || rawMastery === "mastered"
      ? rawMastery
      : undefined;

  const children: MindMapNode[] = [];
  if (Array.isArray(rawChildren)) {
    rawChildren.forEach((child, index) => {
      const normalizedChild = normalizeNode(child, "分支主题", depth + 1, `${path}_${index}`);
      if (normalizedChild) children.push(normalizedChild);
    });
  }

  return mastery ? { id, title, summary, detail, children, collapsed, mastery } : { id, title, summary, detail, children, collapsed };
}

/**
 * 兼容旧数据 nodes：
 * - 数组：按云端旧格式包装为根节点 { id: "root", title, children: nodes }
 * - 对象：直接按节点归一化
 * - 字符串：先尝试解析 JSON
 */
function nodesToRoot(nodes: unknown, title: string): MindMapNode | null {
  const parsed = parseMaybeJson(nodes);
  if (Array.isArray(parsed)) {
    if (parsed.length === 0) return null;
    const children: MindMapNode[] = [];
    parsed.forEach((item, index) => {
      const child = normalizeNode(item, "分支主题", 1, `root_${index}`);
      if (child) children.push(child);
    });
    if (children.length === 0) return null;
    return {
      id: "root",
      title: title || "中心主题",
      summary: "",
      detail: "",
      children,
      collapsed: false,
    };
  }
  if (isRecord(parsed)) {
    return normalizeNode(parsed, title || "中心主题");
  }
  return null;
}

function extractRoot(detail: UnknownRecord, title: string): MindMapNode | null {
  // 契约优先级（与 server/db.py 对齐）：
  // 顶层 root -> raw_json.root -> 旧 nodes（顶层或 raw_json.nodes）
  const topRootParsed = parseMaybeJson(detail.root);
  const topRoot =
    normalizeNode(topRootParsed, title) ||
    (Array.isArray(topRootParsed) ? nodesToRoot(topRootParsed, title) : null);
  if (topRoot) return topRoot;

  const rawJson = parseMaybeJson(detail.raw_json);
  if (isRecord(rawJson)) {
    const rawRoot = normalizeNode(parseMaybeJson(rawJson.root), title);
    if (rawRoot) return rawRoot;
    const rawNodesRoot = nodesToRoot(parseMaybeJson(rawJson.nodes), title);
    if (rawNodesRoot) return rawNodesRoot;
  }

  return nodesToRoot(parseMaybeJson(detail.nodes), title);
}

/**
 * 判断云端返回的 root 是否为服务端对“无任何树数据”旧记录生成的合成空根：
 * { id: "root", title, summary: "", detail: "", children: [], collapsed: false }
 * 旧服务端未返回 has_tree 时用于兜底识别，避免把合成空根当成真实导图。
 */
function isSyntheticEmptyRoot(root: MindMapNode | null): boolean {
  if (!root) return false;
  return (
    root.id === "root" &&
    !(root.children && root.children.length > 0) &&
    !root.summary &&
    !root.detail &&
    !root.collapsed
  );
}

/** 本地节点是否包含可回退的真实内容（不只是空根/占位节点） */
function isMeaningfulLocalRoot(root: MindMapNode | null): boolean {
  if (!root) return false;
  if (root.children && root.children.length > 0) return true;
  if (root.summary || root.detail) return true;
  return root.id !== "root";
}

export interface MindmapLocalFallback {
  root?: MindMapNode | null;
  settings?: MindMapDetail["settings"];
  /** 本地有尚未确认保存成功的修改：云端旧树不得覆盖，重开时优先本地待存快照 */
  pending?: boolean;
  /** 本地草稿所基于的云端版本：重开时若云端版本已前进，继续提示版本冲突而非静默覆盖 */
  baseVersion?: number;
}

const localFallbacks = new Map<string, MindmapLocalFallback>();
const LOCAL_SNAPSHOT_PREFIX = "learnflow_mindmap_local_snapshot_";

function readPersistedSnapshot(mapId: string): MindmapLocalFallback | null {
  try {
    const raw = localStorage.getItem(LOCAL_SNAPSHOT_PREFIX + mapId);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!isRecord(parsed)) return null;
    const snapshot: MindmapLocalFallback = {};
    if (isRecord(parsed.root)) snapshot.root = normalizeNode(parsed.root, "中心主题") || undefined;
    if (isRecord(parsed.settings)) snapshot.settings = parsed.settings as MindMapDetail["settings"];
    if (parsed.pending === true) snapshot.pending = true;
    if (typeof parsed.baseVersion === "number" && Number.isFinite(parsed.baseVersion)) {
      snapshot.baseVersion = parsed.baseVersion;
    }
    return snapshot.root || snapshot.settings || snapshot.pending ? snapshot : null;
  } catch {
    return null;
  }
}

function writePersistedSnapshot(mapId: string, snapshot: MindmapLocalFallback): void {
  try {
    localStorage.setItem(LOCAL_SNAPSHOT_PREFIX + mapId, JSON.stringify(snapshot));
  } catch {
    /* 存储配额不足或隐私模式：仅保留内存回退 */
  }
}

/** 记录本地已加载/已编辑的导图快照：云端记录缺少树或 settings 时回退使用 */
export function rememberMindmapLocalSnapshot(
  mapId: string,
  snapshot: MindmapLocalFallback
): void {
  if (!mapId) return;
  const prev = localFallbacks.get(mapId) || {};
  const next: MindmapLocalFallback = { ...prev };
  // 显式传入 pending=false 表示确认已落库，必须清除旧的待存标记；
  // 未传入 pending 的普通加载/快照更新则沿用旧标记（不把未保存编辑误判为已存）
  if (snapshot.root) next.root = snapshot.root;
  if (snapshot.settings !== undefined) next.settings = snapshot.settings;
  if (snapshot.pending !== undefined) next.pending = snapshot.pending;
  if (snapshot.baseVersion !== undefined) next.baseVersion = snapshot.baseVersion;
  localFallbacks.set(mapId, next);
  writePersistedSnapshot(mapId, next);
}

/** 最新版本已成功落库：清除本地待存标记（仅由最新版本的成功回包调用） */
export function markMindmapSnapshotSynced(mapId: string, _savedRoot: MindMapNode): void {
  void _savedRoot;
  if (!mapId) return;
  const snapshot = getMindmapLocalSnapshot(mapId);
  if (!snapshot || !snapshot.pending) return;
  const next: MindmapLocalFallback = { ...snapshot, pending: false };
  localFallbacks.set(mapId, next);
  writePersistedSnapshot(mapId, next);
}

export function getMindmapLocalSnapshot(mapId: string): MindmapLocalFallback | null {
  if (!mapId) return null;
  const inMemory = localFallbacks.get(mapId);
  if (inMemory) return inMemory;
  const persisted = readPersistedSnapshot(mapId);
  if (persisted) localFallbacks.set(mapId, persisted);
  return persisted;
}

export function clearMindmapLocalSnapshots(): void {
  localFallbacks.clear();
}

function extractSettings(
  detail: UnknownRecord,
  fallbackSettings?: MindMapDetail["settings"]
): MindMapDetail["settings"] {
  // 契约优先级：顶层 settings（非空）-> raw_json.settings（非空）-> 本地缓存 settings -> {}
  const topSettings = parseMaybeJson(detail.settings);
  if (isRecord(topSettings) && Object.keys(topSettings).length > 0) {
    return topSettings as MindMapDetail["settings"];
  }
  const rawJson = parseMaybeJson(detail.raw_json);
  if (isRecord(rawJson)) {
    const rawSettings = parseMaybeJson(rawJson.settings);
    if (isRecord(rawSettings) && Object.keys(rawSettings).length > 0) {
      return rawSettings as MindMapDetail["settings"];
    }
  }
  if (fallbackSettings && Object.keys(fallbackSettings).length > 0) {
    return fallbackSettings;
  }
  if (isRecord(topSettings)) return topSettings as MindMapDetail["settings"];
  return {};
}

/**
 * 将云端/本地返回的导图详情统一为画布可用的 MindMapDetail。
 * - 优先恢复完整树（root）与 settings（含 cross_links），兼容旧 nodes 数据；
 * - 云端命中但缺少树/settings 时，回退调用方提供的本地缓存节点与设置；
 * - 仍无可用节点时返回 null，由页面展示加载失败。
 */
export function resolveMindmapDetail(
  raw: unknown,
  fallback?: MindMapNode | MindmapLocalFallback | null
): MindMapDetail | null {
  const detail = parseMaybeJson(raw);
  if (!isRecord(detail)) return null;

  const fallbackObj: MindmapLocalFallback = (() => {
    if (
      fallback &&
      typeof fallback === "object" &&
      ("root" in fallback || "settings" in fallback || "pending" in fallback)
    ) {
      return fallback as MindmapLocalFallback;
    }
    if (fallback) {
      return { root: (fallback as MindMapNode | null | undefined) || null };
    }
    const detailId = String(detail.id ?? "");
    return detailId ? getMindmapLocalSnapshot(detailId) || {} : {};
  })();
  const title = String(detail.title ?? detail.topic ?? "").trim() || "新建思维导图";
  const cloudRoot = extractRoot(detail, title);
  const localRoot = fallbackObj.root ? normalizeNode(fallbackObj.root, title) : null;
  const declaredHasTree =
    typeof detail.has_tree === "boolean" ? (detail.has_tree as boolean) : undefined;
  // 服务端对无树旧记录返回合成空根 + has_tree=false：云端 root 视为无效，
  // 即使本地没有 pending 编辑也要优先回退本地真实节点/持久化快照
  const cloudRootValid =
    declaredHasTree === false
      ? false
      : declaredHasTree === true
      ? Boolean(cloudRoot)
      : !(isSyntheticEmptyRoot(cloudRoot) && isMeaningfulLocalRoot(localRoot));
  // 本地存在待存编辑时优先本地最新树（防止重开瞬间读到云端旧树覆盖第二次修改）；
  // has_tree=false 时忽略合成空根并回退本地；其余情况优先云端完整树，缺失时回退本地
  const root =
    (fallbackObj.pending && localRoot) ||
    (cloudRootValid && cloudRoot ? cloudRoot : null) ||
    localRoot ||
    cloudRoot;
  if (!root) return null;

  return {
    id: String(detail.id ?? ""),
    title: String(detail.title ?? ""),
    topic: String(detail.topic ?? ""),
    root,
    settings: extractSettings(detail, fallbackObj.settings),
    source: detail.source as MindMapDetail["source"],
    course_id: (detail.course_id as string | null | undefined) ?? null,
    version: typeof detail.version === "number" ? (detail.version as number) : undefined,
    created_at: String(detail.created_at ?? ""),
    updated_at: String(detail.updated_at ?? ""),
  };
}
