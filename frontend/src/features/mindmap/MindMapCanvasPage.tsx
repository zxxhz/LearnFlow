// 思维导图核心画布工作台：
// 多布局引擎（逻辑图/双向放射/组织架构图）、动态节点尺寸、渐细贝塞尔连线与路径高亮、
// 原地内联编辑、标准键盘流（Tab/Enter/F2/Space/方向键/Ctrl+Z/Ctrl+F）、拖拽换父与排序、
// 同步大纲侧栏、交互式小地图、右键快捷菜单、SVG/PNG/MD/JSON 导出与伴学 Agent
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api, downloadFile, saveBlobAs } from "../../lib/api";
import type {
  MindMapCrossLink,
  MindMapDetail,
  MindMapNode,
  MindMapNodeMastery,
} from "../../lib/types";
import {
  findNodeInTree,
  getMindmapLocalSnapshot,
  markMindmapSnapshotSynced,
  rememberMindmapLocalSnapshot,
  resolveMindmapDetail,
} from "../../lib/mindmap";
import { MindmapAutosaver, type MindmapSaveStatus } from "../../lib/mindmapSave";
import { notify } from "../../lib/notify";
import { showToast } from "../../lib/toast";
import {
  Button,
  ConfirmDialog,
  DropdownMenu,
  Input,
  Modal,
  Spinner,
  isModalOpen,
} from "../../components/ui";
import {
  BRANCH_COLORS,
  addChildToNode,
  addSiblingToNode,
  collapseToDepth,
  collectAncestorIds,
  computeMindMapLayout,
  createClientNodeId,
  deleteNodeFromTree,
  estimateVisualUnits,
  expandAllNodes,
  expandAncestors,
  getKeyboardNavTarget,
  isDescendant,
  reparentNode,
  searchTreeNodes,
  updateNodeInTree,
  type MindMapLayoutMode,
} from "./mindmapLayout";
import {
  buildConnectionPath,
  buildCrossLinkGeometry,
  connectionStrokeWidth,
  exportMindMapPng,
  exportMindMapSvg,
  sanitizeFilename,
} from "./mindmapExport";
import MindMapOutlinePanel, { type MasteryFilter } from "./MindMapOutlinePanel";
import MindMapMinimap from "./MindMapMinimap";
import MindMapContextMenu from "./MindMapContextMenu";
import NodeDetailDrawer from "./NodeDetailDrawer";
import MindMapAgentPanel from "./MindMapAgentPanel";

const MAX_HISTORY = 50;
const DRAG_THRESHOLD_PX = 6;

const LAYOUT_OPTIONS: Array<{ key: MindMapLayoutMode; label: string; title: string }> = [
  { key: "lr", label: "逻辑图", title: "向右展开逻辑图" },
  { key: "radial", label: "思维导图", title: "左右双向放射思维导图" },
  { key: "tb", label: "架构图", title: "向下展开组织架构图" },
];

const SHORTCUT_ITEMS: Array<{ keys: string; desc: string }> = [
  { keys: "Tab", desc: "添加子分支并编辑" },
  { keys: "Enter", desc: "添加同级分支并编辑" },
  { keys: "F2 / 双击", desc: "原地编辑节点名称" },
  { keys: "Space", desc: "打开或关闭节点详解" },
  { keys: "Delete / Backspace", desc: "删除选中分支（可撤销）" },
  { keys: "方向键", desc: "按布局方向移动焦点" },
  { keys: "Ctrl + Z", desc: "撤销" },
  { keys: "Ctrl + Shift + Z / Ctrl + Y", desc: "重做" },
  { keys: "Ctrl + F", desc: "画布内搜索定位" },
  { keys: "Ctrl + /", desc: "折叠或展开子分支" },
  { keys: "Ctrl + 0", desc: "自适应居中显示" },
  { keys: "拖拽非根节点", desc: "换父节点或调整顺序" },
];

interface HistorySnapshot {
  tree: MindMapNode;
  crossLinks: MindMapCrossLink[];
}

function areCrossLinksEqual(a: MindMapCrossLink[], b: MindMapCrossLink[]): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    if (
      a[i].id !== b[i].id ||
      a[i].sourceId !== b[i].sourceId ||
      a[i].targetId !== b[i].targetId ||
      a[i].label !== b[i].label
    ) {
      return false;
    }
  }
  return true;
}

function isInteractiveElement(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  return Boolean(el.closest('button, a, [role="button"], [role="menuitem"], summary'));
}

type DropPosition = "before" | "inside" | "after";

interface DragState {
  draggedId: string;
  draggedTitle: string;
  cursorX: number;
  cursorY: number;
  targetId: string | null;
  position: DropPosition | null;
}

interface ContextMenuState {
  nodeId: string;
  x: number;
  y: number;
}

function isValidLayout(v: unknown): v is MindMapLayoutMode {
  return v === "lr" || v === "radial" || v === "tb";
}

function isEditableElement(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  const tag = el.tagName;
  return (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    el.isContentEditable
  );
}

export default function MindMapCanvasPage() {
  const { mapId } = useParams<{ mapId: string }>();
  const [searchParams, setSearchParams] = useSearchParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const consumedUrlNodeRef = useRef<string | null>(null);

  // 视口与尺寸
  const containerRef = useRef<HTMLDivElement>(null);
  const [viewportSize, setViewportSize] = useState({ width: 1024, height: 640 });
  const [pan, setPan] = useState({ x: 80, y: 160 });
  const [zoom, setZoom] = useState(1);
  const [isDraggingCanvas, setIsDraggingCanvas] = useState(false);
  const [dragStart, setDragStart] = useState({ x: 0, y: 0 });
  const panRef = useRef(pan);
  panRef.current = pan;
  const zoomRef = useRef(zoom);
  zoomRef.current = zoom;
  const sideShiftRef = useRef(0);

  // 布局模式（持久化至 settings.layout）
  const [layoutMode, setLayoutMode] = useState<MindMapLayoutMode>("lr");
  const layoutModeRef = useRef<MindMapLayoutMode>(layoutMode);
  layoutModeRef.current = layoutMode;
  const hasAutoFittedMapIdRef = useRef<string | null>(null);
  const pendingRefitRef = useRef(false);

  // 面板开关
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const selectedNodeIdRef = useRef<string | null>(null);
  selectedNodeIdRef.current = selectedNodeId;
  const [detailDrawerOpen, setDetailDrawerOpen] = useState(false);
  const [isClosingDetail, setIsClosingDetail] = useState(false);
  const [agentPanelOpen, setAgentPanelOpen] = useState(false);
  const [isClosingAgent, setIsClosingAgent] = useState(false);
  const [outlineOpen, setOutlineOpen] = useState(false);
  const [masteryFilter, setMasteryFilter] = useState<MasteryFilter>("all");
  const [minimapOpen, setMinimapOpen] = useState(() =>
    typeof window !== "undefined" ? window.innerWidth >= 768 : true
  );
  const [shortcutsOpen, setShortcutsOpen] = useState(false);

  // 直连伴学 Agent 的待执行指令
  const promptSeqRef = useRef(0);
  const [pendingAgentPrompt, setPendingAgentPrompt] = useState<{
    id: number;
    text: string;
  } | null>(null);

  // 搜索状态
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchIndex, setSearchIndex] = useState(0);
  const searchInputRef = useRef<HTMLInputElement>(null);

  // 原地内联编辑状态
  const [editingNodeId, setEditingNodeId] = useState<string | null>(null);
  const [editingDraft, setEditingDraft] = useState("");
  const inlineInputRef = useRef<HTMLInputElement>(null);
  const isComposingRef = useRef(false);
  const cancelInlineRef = useRef(false);

  // 右键菜单
  const [contextMenu, setContextMenu] = useState<ContextMenuState | null>(null);

  // 节点拖拽换父/排序
  const [dragState, setDragState] = useState<DragState | null>(null);
  const pendingDragRef = useRef<{
    nodeId: string;
    title: string;
    startX: number;
    startY: number;
  } | null>(null);
  const dragStateRef = useRef<DragState | null>(null);
  dragStateRef.current = dragState;
  const suppressNextClickRef = useRef(false);

  // 本地树缓存 + 撤销/重做历史（同步快照 tree 与 crossLinks，避免删节点撤销丢失横向连线） + 自动串行保存
  const [treeData, setTreeData] = useState<MindMapNode | null>(null);
  const treeDataRef = useRef<MindMapNode | null>(null);
  treeDataRef.current = treeData;
  const [undoStack, setUndoStack] = useState<HistorySnapshot[]>([]);
  const [redoStack, setRedoStack] = useState<HistorySnapshot[]>([]);
  const undoStackRef = useRef<HistorySnapshot[]>([]);
  undoStackRef.current = undoStack;
  const redoStackRef = useRef<HistorySnapshot[]>([]);
  redoStackRef.current = redoStack;
  const [saveStatus, setSaveStatus] = useState<MindmapSaveStatus>("saved");
  const autosaverRef = useRef<MindmapAutosaver<MindMapNode> | null>(null);
  const saveStatusRef = useRef<MindmapSaveStatus>("saved");
  const mapDetailRef = useRef<MindMapDetail | null>(null);
  const loadedMapIdRef = useRef<string | null>(null);
  const [conflict, setConflict] = useState<{
    localTree: MindMapNode;
    localSettings: Record<string, any>;
    currentVersion?: number;
    updatedAt?: string;
    message: string;
  } | null>(null);
  const [conflictBusy, setConflictBusy] = useState(false);

  // 导出状态
  const [exportingFormat, setExportingFormat] = useState<string | null>(null);

  // 详情查询
  const { data: rawMapDetail, isLoading, error } = useQuery({
    queryKey: ["mindmap", mapId],
    queryFn: () => api.mindmaps.get(mapId!) as unknown,
    enabled: !!mapId,
  });

  const mapDetail = useMemo<MindMapDetail | null>(
    () =>
      resolveMindmapDetail(
        rawMapDetail,
        mapId ? getMindmapLocalSnapshot(mapId) : null
      ),
    [rawMapDetail, mapId]
  );
  mapDetailRef.current = mapDetail;

  const applyMapMeta = useCallback(
    (patch: Partial<MindMapDetail>) => {
      if (mapDetailRef.current) {
        mapDetailRef.current = { ...mapDetailRef.current, ...patch };
      }
      if (mapId) {
        queryClient.setQueryData<MindMapDetail>(["mindmap", mapId], (old) =>
          old ? { ...old, ...patch } : old
        );
      }
    },
    [mapId, queryClient]
  );

  const enterConflict = useCallback(
    (
      error: unknown,
      localTree: MindMapNode | null,
      localSettings: Record<string, any> | undefined
    ): boolean => {
      if (!(error instanceof ApiError) || error.status !== 409) return false;
      const data = (error.data || {}) as {
        current_version?: number;
        updated_at?: string;
        detail?: string;
      };
      const fallbackTree = mapDetailRef.current?.root;
      const tree = localTree ?? fallbackTree;
      if (!tree) return false;
      const settings = localSettings ?? mapDetailRef.current?.settings ?? {};
      if (mapId) {
        rememberMindmapLocalSnapshot(mapId, {
          root: tree,
          settings,
          pending: true,
          baseVersion: mapDetailRef.current?.version,
        });
      }
      saveStatusRef.current = "unsaved";
      setSaveStatus("unsaved");
      setConflict({
        localTree: tree,
        localSettings: settings,
        currentVersion: data.current_version,
        updatedAt: data.updated_at,
        message:
          data.detail ||
          error.message ||
          "思维导图已被其他操作修改（版本冲突），请重新加载或另存。",
      });
      showToast("导图已被其他操作修改，已保留本地草稿");
      return true;
    },
    [mapId]
  );

  const handleSaveAsCopy = useCallback(async () => {
    if (!conflict || conflictBusy) return;
    setConflictBusy(true);
    try {
      const baseTitle = mapDetailRef.current?.title || "思维导图";
      const created = await api.mindmaps.create({
        title: `${baseTitle}（另存）`,
        topic: mapDetailRef.current?.topic || "",
        root: conflict.localTree,
        settings: conflict.localSettings,
      });
      autosaverRef.current?.reset();
      if (mapId) {
        rememberMindmapLocalSnapshot(mapId, {
          root: conflict.localTree,
          settings: conflict.localSettings,
          pending: false,
        });
        markMindmapSnapshotSynced(mapId, conflict.localTree);
      }
      queryClient.invalidateQueries({ queryKey: ["mindmaps"] });
      setConflict(null);
      showToast("已另存为新导图");
      navigate(`/mindmap/${created.id}`);
    } catch (e) {
      showToast(`另存失败：${(e as Error).message}`);
    } finally {
      setConflictBusy(false);
    }
  }, [conflict, conflictBusy, mapId, navigate, queryClient]);

  const handleReloadCloud = useCallback(async () => {
    if (!mapId || conflictBusy) return;
    setConflictBusy(true);
    try {
      const fresh = await api.mindmaps.get(mapId);
      const detail = resolveMindmapDetail(fresh);
      if (!detail) throw new Error("云端导图不存在");
      autosaverRef.current?.reset();
      rememberMindmapLocalSnapshot(mapId, {
        root: detail.root,
        settings: detail.settings,
        pending: false,
      });
      markMindmapSnapshotSynced(mapId, detail.root);
      queryClient.setQueryData(["mindmap", mapId], fresh);
      mapDetailRef.current = detail;
      treeDataRef.current = detail.root;
      setTreeData(detail.root);
      const links = Array.isArray(detail.settings?.cross_links)
        ? detail.settings.cross_links
        : [];
      crossLinksRef.current = links;
      setCrossLinks(links);
      saveStatusRef.current = "saved";
      setSaveStatus("saved");
      setConflict(null);
      showToast("已重新加载云端最新版本");
    } catch (e) {
      showToast(`加载云端版本失败：${(e as Error).message}`);
    } finally {
      setConflictBusy(false);
    }
  }, [conflictBusy, mapId, queryClient]);

  // 横向语义连线
  const [crossLinks, setCrossLinks] = useState<MindMapCrossLink[]>([]);
  const crossLinksRef = useRef<MindMapCrossLink[]>([]);
  crossLinksRef.current = crossLinks;
  const [linkingFromId, setLinkingFromId] = useState<string | null>(null);
  const [pendingLinkTarget, setPendingLinkTarget] = useState<{
    sourceId: string;
    targetId: string;
  } | null>(null);
  const [linkRelationLabel, setLinkRelationLabel] = useState("底层基于");
  const [pendingDeleteLinkId, setPendingDeleteLinkId] = useState<string | null>(null);

  // 监听容器尺寸变化供小地图视口框与居中计算使用
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const updateSize = () => {
      setViewportSize({
        width: el.clientWidth || 800,
        height: el.clientHeight || 500,
      });
    };
    updateSize();
    const ro = new ResizeObserver(updateSize);
    ro.observe(el);
    return () => ro.disconnect();
  }, [isLoading, mapDetail?.id]);

  // 切换导图时重置历史/交互态并加载树与 settings
  useEffect(() => {
    if (!mapDetail || !mapId) return;
    const switchingMap = loadedMapIdRef.current !== mapId;
    setTreeData((prev) => {
      if (prev && !switchingMap && saveStatusRef.current !== "saved") {
        return prev;
      }
      loadedMapIdRef.current = mapId;
      rememberMindmapLocalSnapshot(mapId, {
        root: mapDetail.root,
        settings: mapDetail.settings,
      });
      return mapDetail.root;
    });
    if (switchingMap) {
      setUndoStack([]);
      setRedoStack([]);
      setEditingNodeId(null);
      setContextMenu(null);
      setLinkingFromId(null);
      setSearchOpen(false);
      setSearchQuery("");
      setSearchIndex(0);
      setSelectedNodeId(mapDetail.root.id);
      hasAutoFittedMapIdRef.current = null;
      if (isValidLayout(mapDetail.settings?.layout)) {
        setLayoutMode(mapDetail.settings.layout);
      } else {
        setLayoutMode("lr");
      }
    }
    if (switchingMap || saveStatusRef.current === "saved") {
      if (Array.isArray(mapDetail.settings?.cross_links)) {
        setCrossLinks(mapDetail.settings.cross_links);
        crossLinksRef.current = mapDetail.settings.cross_links;
      } else {
        setCrossLinks([]);
        crossLinksRef.current = [];
      }
    }
  }, [mapDetail, mapId]);

  // 持久化 settings 局部字段（含回滚保护）
  const saveCrossLinks = useCallback(
    async (nextLinks: MindMapCrossLink[]) => {
      const prevLinks = crossLinksRef.current;
      crossLinksRef.current = nextLinks;
      setCrossLinks(nextLinks);
      if (!mapId) return;
      const newSettings = {
        ...(mapDetailRef.current?.settings || {}),
        cross_links: nextLinks,
      };
      if (mapDetailRef.current) {
        mapDetailRef.current = { ...mapDetailRef.current, settings: newSettings };
      }
      try {
        const baseVersion = mapDetailRef.current?.version;
        const updated = await api.mindmaps.update(mapId, {
          settings: newSettings,
          ...(baseVersion !== undefined ? { base_version: baseVersion } : {}),
        });
        rememberMindmapLocalSnapshot(mapId, {
          settings: updated.settings ?? newSettings,
        });
        applyMapMeta({
          settings: updated.settings ?? newSettings,
          version: updated.version,
          updated_at: updated.updated_at,
        });
      } catch (e) {
        if (enterConflict(e, treeDataRef.current, newSettings)) {
          return;
        }
        console.error("Failed to save cross links:", e);
        crossLinksRef.current = prevLinks;
        setCrossLinks(prevLinks);
        showToast("❌ 横向连线保存失败，请稍后重试");
      }
    },
    [applyMapMeta, enterConflict, mapId, queryClient]
  );

  const handleLayoutChange = useCallback(
    async (nextMode: MindMapLayoutMode) => {
      if (nextMode === layoutModeRef.current) return;
      setLayoutMode(nextMode);
      pendingRefitRef.current = true;
      if (!mapId) return;
      const newSettings = {
        ...(mapDetailRef.current?.settings || {}),
        layout: nextMode,
      };
      try {
        const baseVersion = mapDetailRef.current?.version;
        const updated = await api.mindmaps.update(mapId, {
          settings: newSettings,
          ...(baseVersion !== undefined ? { base_version: baseVersion } : {}),
        });
        rememberMindmapLocalSnapshot(mapId, {
          settings: updated.settings ?? newSettings,
        });
        applyMapMeta({
          settings: updated.settings ?? newSettings,
          version: updated.version,
          updated_at: updated.updated_at,
        });
      } catch (e) {
        if (enterConflict(e, treeDataRef.current, newSettings)) {
          return;
        }
        console.warn("布局偏好保存失败:", e);
      }
    },
    [applyMapMeta, enterConflict, mapId, queryClient]
  );

  // 本地树快照镜像
  useEffect(() => {
    treeDataRef.current = treeData;
    if (!treeData || !mapId) return;
    rememberMindmapLocalSnapshot(mapId, {
      root: treeData,
      settings: mapDetailRef.current?.settings,
    });
  }, [treeData, mapId]);

  // 串行自动保存控制器：每次落盘同步携带最新 settings.cross_links，确保删节点/撤销时 root 与连线原子一致
  useEffect(() => {
    if (!mapId) return;
    saveStatusRef.current = "saved";
    setSaveStatus("saved");
    let saver: MindmapAutosaver<MindMapNode> | null = null;
    saver = new MindmapAutosaver<MindMapNode>({
      debounceMs: 800,
      persist: async (tree, version) => {
        const atomicSettings = {
          ...(mapDetailRef.current?.settings || {}),
          cross_links: crossLinksRef.current,
        };
        try {
          const baseVersion = mapDetailRef.current?.version;
          const updated = await api.mindmaps.update(mapId, {
            root: tree,
            settings: atomicSettings,
            ...(baseVersion !== undefined ? { base_version: baseVersion } : {}),
          });
          applyMapMeta({
            root: tree,
            settings: updated.settings ?? atomicSettings,
            version: updated.version,
            updated_at: updated.updated_at,
          });
          if (saver?.isLatestVersion(version)) {
            markMindmapSnapshotSynced(mapId, tree);
            rememberMindmapLocalSnapshot(mapId, {
              root: tree,
              settings: atomicSettings,
              pending: false,
            });
          }
          queryClient.invalidateQueries({ queryKey: ["mindmaps"] });
        } catch (error) {
          if (enterConflict(error, tree, atomicSettings)) {
            throw error;
          }
          throw error;
        }
      },
      shouldRetry: (error) => !(error instanceof ApiError && error.status === 409),
      onStatus: (status) => {
        if (autosaverRef.current !== saver) return;
        saveStatusRef.current = status;
        setSaveStatus(status);
      },
    });
    autosaverRef.current = saver;
    const recovered = getMindmapLocalSnapshot(mapId);
    if (recovered?.pending && recovered.root) {
      const cloudVersion = mapDetailRef.current?.version;
      if (
        typeof recovered.baseVersion === "number" &&
        typeof cloudVersion === "number" &&
        recovered.baseVersion !== cloudVersion
      ) {
        saveStatusRef.current = "unsaved";
        setSaveStatus("unsaved");
        setConflict({
          localTree: recovered.root,
          localSettings: recovered.settings ?? mapDetailRef.current?.settings ?? {},
          currentVersion: cloudVersion,
          updatedAt: mapDetailRef.current?.updated_at,
          message:
            "思维导图已被其他操作修改（版本冲突）。你的本地草稿已保留，请选择另存为新导图或重新加载云端版本。",
        });
      } else {
        saver.markDirty(recovered.root);
      }
    }
    return () => {
      saver?.dispose();
      if (autosaverRef.current === saver) autosaverRef.current = null;
    };
  }, [applyMapMeta, enterConflict, mapId, queryClient]);

  const flushPendingSave = useCallback((): Promise<void> => {
    return autosaverRef.current ? autosaverRef.current.flush() : Promise.resolve();
  }, []);

  const saveTreeDebounced = useCallback(
    (newTree: MindMapNode) => {
      treeDataRef.current = newTree;
      autosaverRef.current?.markDirty(newTree);
      if (mapId) {
        rememberMindmapLocalSnapshot(mapId, {
          root: newTree,
          settings: mapDetailRef.current?.settings,
          pending: true,
          baseVersion: mapDetailRef.current?.version,
        });
        queryClient.setQueryData<MindMapDetail>(["mindmap", mapId], (old) =>
          old ? { ...old, root: newTree } : old
        );
      }
    },
    [mapId, queryClient]
  );

  // 统一树变更入口：副作用移出 setTreeData updater，防 StrictMode 双调
  const commitTreeChange = useCallback(
    (
      updater: (prev: MindMapNode) => MindMapNode,
      options?: { recordHistory?: boolean }
    ) => {
      const recordHistory = options?.recordHistory ?? true;
      const prev = treeDataRef.current;
      if (!prev) return;
      const next = updater(prev);
      if (next === prev) return;
      if (recordHistory) {
        const snapshot: HistorySnapshot = {
          tree: prev,
          crossLinks: crossLinksRef.current,
        };
        const appended = [...undoStackRef.current, snapshot];
        const trimmed =
          appended.length > MAX_HISTORY
            ? appended.slice(appended.length - MAX_HISTORY)
            : appended;
        undoStackRef.current = trimmed;
        setUndoStack(trimmed);
        redoStackRef.current = [];
        setRedoStack([]);
      }
      setTreeData(next);
      saveTreeDebounced(next);
    },
    [saveTreeDebounced]
  );

  const saveTreeAndLinksAtomically = useCallback(
    (newTree: MindMapNode, nextLinks: MindMapCrossLink[]) => {
      crossLinksRef.current = nextLinks;
      setCrossLinks(nextLinks);
      treeDataRef.current = newTree;
      setTreeData(newTree);
      const nextSettings = {
        ...(mapDetailRef.current?.settings || {}),
        cross_links: nextLinks,
      };
      if (mapDetailRef.current) {
        mapDetailRef.current = { ...mapDetailRef.current, root: newTree, settings: nextSettings };
      }
      if (mapId) {
        rememberMindmapLocalSnapshot(mapId, {
          root: newTree,
          settings: nextSettings,
          pending: true,
          baseVersion: mapDetailRef.current?.version,
        });
        queryClient.setQueryData<MindMapDetail>(["mindmap", mapId], (old) =>
          old ? { ...old, root: newTree, settings: nextSettings } : old
        );
      }
      autosaverRef.current?.markDirty(newTree);
      void flushPendingSave();
    },
    [flushPendingSave, mapId, queryClient]
  );

  // 撤销 / 重做（副作用完全移出 state updater，且 root 与 crossLinks 单次原子 PUT 保存）
  const handleUndo = useCallback(() => {
    const prevUndo = undoStackRef.current;
    if (prevUndo.length === 0) return;
    const previous = prevUndo[prevUndo.length - 1];
    const nextUndo = prevUndo.slice(0, -1);
    const currentTree = treeDataRef.current;
    const currentLinks = crossLinksRef.current;

    undoStackRef.current = nextUndo;
    setUndoStack(nextUndo);
    if (currentTree) {
      const nextRedo = [
        ...redoStackRef.current.slice(-(MAX_HISTORY - 1)),
        { tree: currentTree, crossLinks: currentLinks },
      ];
      redoStackRef.current = nextRedo;
      setRedoStack(nextRedo);
    }

    if (!areCrossLinksEqual(previous.crossLinks, currentLinks)) {
      saveTreeAndLinksAtomically(previous.tree, previous.crossLinks);
    } else {
      setTreeData(previous.tree);
      saveTreeDebounced(previous.tree);
    }
  }, [saveTreeAndLinksAtomically, saveTreeDebounced]);

  const handleRedo = useCallback(() => {
    const prevRedo = redoStackRef.current;
    if (prevRedo.length === 0) return;
    const next = prevRedo[prevRedo.length - 1];
    const nextRedo = prevRedo.slice(0, -1);
    const currentTree = treeDataRef.current;
    const currentLinks = crossLinksRef.current;

    redoStackRef.current = nextRedo;
    setRedoStack(nextRedo);
    if (currentTree) {
      const nextUndo = [
        ...undoStackRef.current.slice(-(MAX_HISTORY - 1)),
        { tree: currentTree, crossLinks: currentLinks },
      ];
      undoStackRef.current = nextUndo;
      setUndoStack(nextUndo);
    }

    if (!areCrossLinksEqual(next.crossLinks, currentLinks)) {
      saveTreeAndLinksAtomically(next.tree, next.crossLinks);
    } else {
      setTreeData(next.tree);
      saveTreeDebounced(next.tree);
    }
  }, [saveTreeAndLinksAtomically, saveTreeDebounced]);

  // 基础节点修改
  const updateTreeNode = useCallback(
    (nodeId: string, updates: Partial<MindMapNode>, version?: number) => {
      if (typeof version === "number" && Number.isFinite(version)) {
        applyMapMeta({ version });
      }
      commitTreeChange((prev) => updateNodeInTree(prev, nodeId, updates), {
        recordHistory: true,
      });
    },
    [applyMapMeta, commitTreeChange]
  );

  const handleToggleCollapse = useCallback(
    (nodeId: string) => {
      commitTreeChange(
        (prev) => {
          const target = findNodeInTree(prev, nodeId);
          if (!target) return prev;
          return updateNodeInTree(prev, nodeId, { collapsed: !target.collapsed });
        },
        { recordHistory: false }
      );
    },
    [commitTreeChange]
  );

  const handleExpandAll = useCallback(() => {
    commitTreeChange((prev) => expandAllNodes(prev), { recordHistory: false });
    pendingRefitRef.current = true;
  }, [commitTreeChange]);

  const handleCollapseToLevel2 = useCallback(() => {
    commitTreeChange((prev) => collapseToDepth(prev, 2), { recordHistory: false });
    pendingRefitRef.current = true;
  }, [commitTreeChange]);

  // 右侧抽屉 / Agent 平滑开闭
  const closeTimerRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  const clearCloseTimer = (key: string) => {
    const t = closeTimerRef.current[key];
    if (t) {
      clearTimeout(t);
      delete closeTimerRef.current[key];
    }
  };
  useEffect(() => {
    const timers = closeTimerRef.current;
    return () => {
      for (const key of Object.keys(timers)) clearTimeout(timers[key]);
    };
  }, []);

  const closeDetailDrawer = useCallback(() => {
    setIsClosingDetail(true);
    clearCloseTimer("detail");
    closeTimerRef.current.detail = setTimeout(() => {
      setDetailDrawerOpen(false);
      setIsClosingDetail(false);
    }, 300);
  }, []);

  const openDetailDrawer = useCallback(
    (nodeId: string) => {
      if (typeof window !== "undefined" && window.innerWidth < 1280) {
        setOutlineOpen(false);
      }
      if (agentPanelOpen && !isClosingAgent) {
        clearCloseTimer("agent");
        setIsClosingAgent(true);
        closeTimerRef.current.agent = setTimeout(() => {
          setAgentPanelOpen(false);
          setIsClosingAgent(false);
        }, 300);
      }
      setSelectedNodeId(nodeId);
      clearCloseTimer("detail");
      setIsClosingDetail(false);
      setDetailDrawerOpen(true);
    },
    [agentPanelOpen, isClosingAgent]
  );

  const openAgent = useCallback(() => {
    if (typeof window !== "undefined" && window.innerWidth < 1280) {
      setOutlineOpen(false);
    }
    if (detailDrawerOpen && !isClosingDetail) {
      clearCloseTimer("detail");
      setIsClosingDetail(true);
      closeTimerRef.current.detail = setTimeout(() => {
        setDetailDrawerOpen(false);
        setIsClosingDetail(false);
      }, 300);
    }
    clearCloseTimer("agent");
    setIsClosingAgent(false);
    setAgentPanelOpen(true);
  }, [detailDrawerOpen, isClosingDetail]);

  const closeAgent = useCallback(() => {
    setIsClosingAgent(true);
    clearCloseTimer("agent");
    closeTimerRef.current.agent = setTimeout(() => {
      setAgentPanelOpen(false);
      setIsClosingAgent(false);
    }, 300);
  }, []);

  // 一键直连伴学 Agent 扩写某分支
  const handleAiExpandNode = useCallback(
    (nodeId: string) => {
      const root = treeDataRef.current;
      const target = root ? findNodeInTree(root, nodeId) : null;
      if (!target) return;
      setSelectedNodeId(nodeId);
      openAgent();
      promptSeqRef.current += 1;
      setPendingAgentPrompt({
        id: promptSeqRef.current,
        text: `围绕「${target.title}」深入拆解 2 级核心子概念与关键机制`,
      });
    },
    [openAgent]
  );

  // 原地内联编辑
  const startInlineEdit = useCallback((nodeId: string) => {
    const root = treeDataRef.current;
    const node = root ? findNodeInTree(root, nodeId) : null;
    if (!node) return;
    cancelInlineRef.current = false;
    setSelectedNodeId(nodeId);
    setEditingNodeId(nodeId);
    setEditingDraft(node.title);
    setContextMenu(null);
  }, []);

  useEffect(() => {
    if (!editingNodeId) return;
    const raf = requestAnimationFrame(() => {
      inlineInputRef.current?.focus();
      inlineInputRef.current?.select();
    });
    return () => cancelAnimationFrame(raf);
  }, [editingNodeId]);

  const commitInlineEdit = useCallback(() => {
    if (!editingNodeId) return;
    if (cancelInlineRef.current) {
      cancelInlineRef.current = false;
      setEditingNodeId(null);
      return;
    }
    const targetId = editingNodeId;
    const trimmed = editingDraft.trim();
    setEditingNodeId(null);
    if (!trimmed) return;
    commitTreeChange(
      (prev) => {
        const cur = findNodeInTree(prev, targetId);
        if (!cur || cur.title === trimmed) return prev;
        return updateNodeInTree(prev, targetId, { title: trimmed });
      },
      { recordHistory: true }
    );
  }, [editingNodeId, editingDraft, commitTreeChange]);

  const cancelInlineEdit = useCallback(() => {
    cancelInlineRef.current = true;
    setEditingNodeId(null);
  }, []);

  // 快速添加子节点 / 同级节点并立即进入内联编辑
  const handleQuickAddChild = useCallback(
    (parentId: string) => {
      const newNode: MindMapNode = {
        id: createClientNodeId(),
        title: "新分支",
        summary: "",
        detail: "",
        children: [],
        collapsed: false,
      };
      commitTreeChange((prev) => addChildToNode(prev, parentId, newNode), {
        recordHistory: true,
      });
      setSelectedNodeId(newNode.id);
      cancelInlineRef.current = false;
      setEditingDraft("新分支");
      setEditingNodeId(newNode.id);
    },
    [commitTreeChange]
  );

  const handleQuickAddSibling = useCallback(
    (targetId: string) => {
      const newNode: MindMapNode = {
        id: createClientNodeId(),
        title: "新分支",
        summary: "",
        detail: "",
        children: [],
        collapsed: false,
      };
      commitTreeChange((prev) => addSiblingToNode(prev, targetId, newNode), {
        recordHistory: true,
      });
      setSelectedNodeId(newNode.id);
      cancelInlineRef.current = false;
      setEditingDraft("新分支");
      setEditingNodeId(newNode.id);
    },
    [commitTreeChange]
  );

  // 删除非根节点（即时生效 + Toast 提示可撤销）
  const handleDeleteNode = useCallback(
    (nodeId: string) => {
      const root = treeDataRef.current;
      if (!root) return;
      if (root.id === nodeId) {
        showToast("根节点不可删除");
        return;
      }
      const victim = findNodeInTree(root, nodeId);
      const res = deleteNodeFromTree(root, nodeId);
      if (!res) return;

      const currentLinks = crossLinksRef.current;
      const nextUndo = [
        ...undoStackRef.current.slice(-(MAX_HISTORY - 1)),
        { tree: root, crossLinks: currentLinks },
      ];
      undoStackRef.current = nextUndo;
      setUndoStack(nextUndo);
      redoStackRef.current = [];
      setRedoStack([]);

      // 清理悬空横向连线并与新树单次原子保存（撤销时会从快照同步恢复）
      const validLinks = currentLinks.filter(
        (l) => !res.removedIds.has(l.sourceId) && !res.removedIds.has(l.targetId)
      );
      if (validLinks.length !== currentLinks.length) {
        saveTreeAndLinksAtomically(res.tree, validLinks);
      } else {
        setTreeData(res.tree);
        saveTreeDebounced(res.tree);
      }

      if (selectedNodeIdRef.current && res.removedIds.has(selectedNodeIdRef.current)) {
        setSelectedNodeId(res.fallbackFocusId);
        if (!res.fallbackFocusId) setDetailDrawerOpen(false);
      }
      if (editingNodeId === nodeId) setEditingNodeId(null);

      showToast(`已删除「${victim?.title ?? "分支"}」，按 Ctrl+Z 可撤销`);
    },
    [editingNodeId, saveTreeAndLinksAtomically, saveTreeDebounced]
  );

  // 布局计算
  const layoutResult = useMemo(() => {
    if (!treeData) {
      return {
        positionedNodes: [],
        connections: [],
        bounds: { minX: 0, maxX: 0, minY: 0, maxY: 0 },
      };
    }
    return computeMindMapLayout(treeData, layoutMode);
  }, [treeData, layoutMode]);

  const { positionedNodes, connections, bounds } = layoutResult;

  const nodePosMap = useMemo(
    () => new Map(positionedNodes.map((p) => [p.node.id, p])),
    [positionedNodes]
  );

  // 激活路径祖先 ID（根到当前选中节点）
  const activePathIds = useMemo(() => {
    if (!treeData || !selectedNodeId) return new Set<string>();
    return collectAncestorIds(treeData, selectedNodeId);
  }, [treeData, selectedNodeId]);

  const linkedPartnerIds = useMemo(() => {
    if (!selectedNodeId) return new Set<string>();
    const partners = new Set<string>();
    for (const l of crossLinks) {
      if (l.sourceId === selectedNodeId) partners.add(l.targetId);
      if (l.targetId === selectedNodeId) partners.add(l.sourceId);
    }
    return partners;
  }, [selectedNodeId, crossLinks]);

  // 搜索匹配
  const searchMatches = useMemo(() => {
    if (!treeData || !searchQuery.trim()) return [];
    return searchTreeNodes(treeData, searchQuery);
  }, [treeData, searchQuery]);
  const searchMatchSet = useMemo(() => new Set(searchMatches), [searchMatches]);
  const activeSearchNodeId =
    searchMatches.length > 0 ? searchMatches[searchIndex % searchMatches.length] : null;

  // 当右侧面板展开时，保留轻微平移偏移让画布中心落在剩余可视区
  const sideShift =
    agentPanelOpen && !isClosingAgent
      ? -120
      : detailDrawerOpen && !isClosingDetail
      ? -140
      : 0;
  sideShiftRef.current = sideShift;

  // 视口自适应居中
  const handleFitScreen = useCallback(() => {
    const el = containerRef.current;
    if (!el || positionedNodes.length === 0) return;
    const padX = 72;
    const padY = 72;
    const cw = Math.max(240, el.clientWidth - padX * 2);
    const ch = Math.max(200, el.clientHeight - padY * 2);
    const treeW = Math.max(160, bounds.maxX - bounds.minX);
    const treeH = Math.max(120, bounds.maxY - bounds.minY);
    const scale = Math.min(1.25, Math.max(0.32, Math.min(cw / treeW, ch / treeH)));
    setZoom(scale);
    setPan({
      x: (el.clientWidth - treeW * scale) / 2 - bounds.minX * scale - sideShiftRef.current,
      y: (el.clientHeight - treeH * scale) / 2 - bounds.minY * scale,
    });
  }, [bounds, positionedNodes.length]);

  // 首次加载或切换布局/批量展开折叠后自动居中（若 URL 带 ?node= 则让位给目标节点聚焦）
  const urlNodeId = searchParams.get("node");
  useEffect(() => {
    if (!mapId || positionedNodes.length === 0) return;
    if (hasAutoFittedMapIdRef.current !== mapId && urlNodeId && !pendingRefitRef.current) {
      return;
    }
    if (hasAutoFittedMapIdRef.current !== mapId || pendingRefitRef.current) {
      hasAutoFittedMapIdRef.current = mapId;
      pendingRefitRef.current = false;
      requestAnimationFrame(() => {
        handleFitScreen();
      });
    }
  }, [mapId, positionedNodes.length, layoutMode, handleFitScreen, urlNodeId]);

  // 平滑居中定位到指定节点（必要时自动展开祖先）
  const pendingFocusIdRef = useRef<string | null>(null);
  const focusNodeInView = useCallback(
    (nodeId: string, options?: { openDetailIfClosed?: boolean }) => {
      const root = treeDataRef.current;
      if (!root) return;
      const expanded = expandAncestors(root, nodeId);
      setSelectedNodeId(nodeId);
      if (options?.openDetailIfClosed) {
        openDetailDrawer(nodeId);
      }
      if (expanded !== root) {
        pendingFocusIdRef.current = nodeId;
        commitTreeChange(() => expanded, { recordHistory: false });
        return;
      }
      const pos = nodePosMap.get(nodeId);
      const el = containerRef.current;
      if (!pos || !el) return;
      const cx = pos.x + pos.width / 2;
      const cy = pos.y + pos.height / 2;
      const z = zoomRef.current;
      setPan({
        x: el.clientWidth / 2 - cx * z - sideShiftRef.current,
        y: el.clientHeight / 2 - cy * z,
      });
    },
    [commitTreeChange, nodePosMap, openDetailDrawer]
  );

  // 祖先展开后补齐聚焦平移
  useEffect(() => {
    const pid = pendingFocusIdRef.current;
    if (!pid) return;
    const pos = nodePosMap.get(pid);
    const el = containerRef.current;
    if (!pos || !el) return;
    pendingFocusIdRef.current = null;
    const cx = pos.x + pos.width / 2;
    const cy = pos.y + pos.height / 2;
    const z = zoomRef.current;
    setPan({
      x: el.clientWidth / 2 - cx * z - sideShiftRef.current,
      y: el.clientHeight / 2 - cy * z,
    });
  }, [nodePosMap]);

  // 响应 URL 查询参数 ?node=<nodeId>（如全局搜索跳转导图节点）
  useEffect(() => {
    if (!urlNodeId) {
      consumedUrlNodeRef.current = null;
      return;
    }
    if (!mapId || loadedMapIdRef.current !== mapId || !treeData || positionedNodes.length === 0) {
      return;
    }
    const consumeKey = `${mapId}:${urlNodeId}`;
    if (consumedUrlNodeRef.current === consumeKey) return;
    consumedUrlNodeRef.current = consumeKey;

    const targetExists = Boolean(findNodeInTree(treeData, urlNodeId));
    if (targetExists) {
      hasAutoFittedMapIdRef.current = mapId;
      focusNodeInView(urlNodeId);
    }
    // 消费后用 replace: true 清除 node 参数，防止刷新或后续编辑重复跳回
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("node");
        return next;
      },
      { replace: true }
    );
  }, [urlNodeId, mapId, treeData, positionedNodes.length, focusNodeInView, setSearchParams]);

  // 搜索结果跳转
  const jumpToSearchMatch = useCallback(
    (nextIdx: number) => {
      if (searchMatches.length === 0) return;
      const normalized =
        ((nextIdx % searchMatches.length) + searchMatches.length) % searchMatches.length;
      setSearchIndex(normalized);
      focusNodeInView(searchMatches[normalized]);
    },
    [focusNodeInView, searchMatches]
  );

  useEffect(() => {
    setSearchIndex(0);
    if (searchOpen && searchQuery.trim() && searchMatches.length > 0) {
      focusNodeInView(searchMatches[0]);
    }
    // 仅在关键词变化时自动跳到第一条
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchQuery]);

  // ============================================================================
  // 节点拖拽换父 / 同级排序（window 监听 + 6px 阈值防误触）
  // ============================================================================
  const handleNodeMouseDown = (
    e: React.MouseEvent,
    nodeId: string,
    title: string,
    isRoot: boolean
  ) => {
    if (e.button !== 0 || isRoot || linkingFromId || editingNodeId === nodeId) return;
    if ((e.target as HTMLElement).closest("button, input")) return;
    e.stopPropagation();
    pendingDragRef.current = {
      nodeId,
      title,
      startX: e.clientX,
      startY: e.clientY,
    };
  };

  useEffect(() => {
    const onMove = (e: MouseEvent) => {
      const pending = pendingDragRef.current;
      if (!pending && !dragStateRef.current) return;

      if (pending && !dragStateRef.current) {
        if (Math.hypot(e.clientX - pending.startX, e.clientY - pending.startY) < DRAG_THRESHOLD_PX) {
          return;
        }
        setContextMenu(null);
      }

      const draggedId = dragStateRef.current?.draggedId ?? pending!.nodeId;
      const draggedTitle = dragStateRef.current?.draggedTitle ?? pending!.title;
      const root = treeDataRef.current;

      let targetId: string | null = null;
      let position: DropPosition | null = null;

      if (root) {
        const els = document.querySelectorAll<HTMLElement>("[data-mindmap-node-id]");
        for (const el of els) {
          const rect = el.getBoundingClientRect();
          if (
            e.clientX >= rect.left - 4 &&
            e.clientX <= rect.right + 4 &&
            e.clientY >= rect.top - 4 &&
            e.clientY <= rect.bottom + 4
          ) {
            const candidateId = el.dataset.mindmapNodeId || null;
            if (
              candidateId &&
              candidateId !== draggedId &&
              !isDescendant(root, draggedId, candidateId)
            ) {
              targetId = candidateId;
              const isTargetRoot = candidateId === root.id;
              if (isTargetRoot) {
                position = "inside";
              } else if (layoutModeRef.current === "tb") {
                const ratioX = (e.clientX - rect.left) / Math.max(1, rect.width);
                position = ratioX < 0.26 ? "before" : ratioX > 0.74 ? "after" : "inside";
              } else {
                const ratioY = (e.clientY - rect.top) / Math.max(1, rect.height);
                position = ratioY < 0.26 ? "before" : ratioY > 0.74 ? "after" : "inside";
              }
            }
            break;
          }
        }
      }

      setDragState({
        draggedId,
        draggedTitle,
        cursorX: e.clientX,
        cursorY: e.clientY,
        targetId,
        position,
      });
    };

    const onUp = () => {
      const curDrag = dragStateRef.current;
      pendingDragRef.current = null;
      if (!curDrag) return;
      suppressNextClickRef.current = true;
      setTimeout(() => {
        suppressNextClickRef.current = false;
      }, 60);

      if (curDrag.targetId && curDrag.position) {
        const nextRoot = treeDataRef.current
          ? reparentNode(
              treeDataRef.current,
              curDrag.draggedId,
              curDrag.targetId,
              curDrag.position
            )
          : null;
        if (nextRoot) {
          commitTreeChange(() => nextRoot, { recordHistory: true });
          setSelectedNodeId(curDrag.draggedId);
        }
      }
      setDragState(null);
    };

    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }, [commitTreeChange]);

  // ============================================================================
  // 全局标准键盘流（避开 IME、模态框与输入框）
  // ============================================================================
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (isModalOpen()) return;

      const mod = e.ctrlKey || e.metaKey;

      // Esc 统一按优先级退栈
      if (e.key === "Escape") {
        if (editingNodeId) return; // 由内联输入框自行处理
        if (contextMenu) {
          setContextMenu(null);
          return;
        }
        if (dragStateRef.current) {
          pendingDragRef.current = null;
          setDragState(null);
          return;
        }
        if (linkingFromId) {
          setLinkingFromId(null);
          return;
        }
        if (shortcutsOpen) {
          setShortcutsOpen(false);
          return;
        }
        if (searchOpen) {
          setSearchOpen(false);
          return;
        }
        if (agentPanelOpen && !isClosingAgent) {
          closeAgent();
          return;
        }
        if (detailDrawerOpen && !isClosingDetail) {
          closeDetailDrawer();
          return;
        }
        if (selectedNodeIdRef.current) {
          setSelectedNodeId(null);
        }
        return;
      }

      // Ctrl/Cmd+F 全局唤起画布搜索
      if (mod && e.key.toLowerCase() === "f") {
        e.preventDefault();
        setSearchOpen(true);
        requestAnimationFrame(() => searchInputRef.current?.focus());
        return;
      }

      // 正在输入或内联编辑时屏蔽画布快捷键
      if (editingNodeId || isEditableElement(e.target)) return;

      if (mod && e.key.toLowerCase() === "z") {
        e.preventDefault();
        if (e.shiftKey) handleRedo();
        else handleUndo();
        return;
      }
      if (mod && e.key.toLowerCase() === "y") {
        e.preventDefault();
        handleRedo();
        return;
      }
      if (mod && e.key === "0") {
        e.preventDefault();
        handleFitScreen();
        return;
      }
      if (mod && e.key === "/") {
        e.preventDefault();
        if (selectedNodeIdRef.current) {
          handleToggleCollapse(selectedNodeIdRef.current);
        }
        return;
      }

      const curId = selectedNodeIdRef.current;
      const root = treeDataRef.current;
      if (!root) return;

      if (e.key === "Tab") {
        e.preventDefault();
        handleQuickAddChild(curId ?? root.id);
        return;
      }

      if (e.key === "Enter" && !e.shiftKey && curId) {
        if (isInteractiveElement(e.target)) return;
        e.preventDefault();
        handleQuickAddSibling(curId);
        return;
      }

      if (e.key === "F2" && curId) {
        e.preventDefault();
        startInlineEdit(curId);
        return;
      }

      if (e.key === " " && curId) {
        if (isInteractiveElement(e.target)) return;
        e.preventDefault();
        if (detailDrawerOpen && !isClosingDetail && selectedNodeIdRef.current === curId) {
          closeDetailDrawer();
        } else {
          openDetailDrawer(curId);
        }
        return;
      }

      if ((e.key === "Delete" || e.key === "Backspace") && curId) {
        e.preventDefault();
        handleDeleteNode(curId);
        return;
      }

      if (
        e.key === "ArrowUp" ||
        e.key === "ArrowDown" ||
        e.key === "ArrowLeft" ||
        e.key === "ArrowRight"
      ) {
        e.preventDefault();
        const nextId = getKeyboardNavTarget(
          positionedNodes,
          root,
          curId,
          e.key,
          layoutModeRef.current
        );
        if (nextId) {
          setSelectedNodeId(nextId);
          // 节点超出视口时自动柔和跟焦
          const pos = nodePosMap.get(nextId);
          const el = containerRef.current;
          if (pos && el) {
            const z = zoomRef.current;
            const sx = pos.x * z + panRef.current.x + sideShiftRef.current;
            const sy = pos.y * z + panRef.current.y;
            const margin = 48;
            const outOfView =
              sx < margin ||
              sy < margin ||
              sx + pos.width * z > el.clientWidth - margin ||
              sy + pos.height * z > el.clientHeight - margin;
            if (outOfView) {
              focusNodeInView(nextId);
            }
          }
          if (detailDrawerOpen && !isClosingDetail) {
            openDetailDrawer(nextId);
          }
        }
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [
    agentPanelOpen,
    closeAgent,
    closeDetailDrawer,
    contextMenu,
    detailDrawerOpen,
    editingNodeId,
    focusNodeInView,
    handleDeleteNode,
    handleFitScreen,
    handleQuickAddChild,
    handleQuickAddSibling,
    handleRedo,
    handleToggleCollapse,
    handleUndo,
    isClosingAgent,
    isClosingDetail,
    linkingFromId,
    nodePosMap,
    openDetailDrawer,
    positionedNodes,
    searchOpen,
    shortcutsOpen,
    startInlineEdit,
  ]);

  // ============================================================================
  // 画布平移与滚轮/双指缩放手势
  // ============================================================================
  const handleCanvasMouseDown = (e: React.MouseEvent) => {
    if (e.button !== 0) return;
    if ((e.target as HTMLElement).closest(".mindmap-node-card")) return;
    setContextMenu(null);
    setShortcutsOpen(false);
    setIsDraggingCanvas(true);
    setDragStart({ x: e.clientX - pan.x, y: e.clientY - pan.y });
  };

  const handleCanvasMouseMove = (e: React.MouseEvent) => {
    if (!isDraggingCanvas) return;
    if (e.buttons === 0) {
      setIsDraggingCanvas(false);
      return;
    }
    setPan({ x: e.clientX - dragStart.x, y: e.clientY - dragStart.y });
  };

  const handleCanvasMouseUp = () => setIsDraggingCanvas(false);

  const touchPinchRef = useRef<{
    isPinching: boolean;
    initialDist: number;
    initialZoom: number;
    initialPan: { x: number; y: number };
    midX: number;
    midY: number;
  } | null>(null);

  const handleTouchStart = (e: React.TouchEvent) => {
    if (e.touches.length === 1) {
      if ((e.target as HTMLElement).closest(".mindmap-node-card")) return;
      const t = e.touches[0];
      setIsDraggingCanvas(true);
      setDragStart({ x: t.clientX - pan.x, y: t.clientY - pan.y });
      touchPinchRef.current = null;
    } else if (e.touches.length === 2) {
      const t1 = e.touches[0];
      const t2 = e.touches[1];
      const dist = Math.hypot(t1.clientX - t2.clientX, t1.clientY - t2.clientY);
      const rect = containerRef.current?.getBoundingClientRect();
      const midX = (t1.clientX + t2.clientX) / 2 - (rect?.left || 0);
      const midY = (t1.clientY + t2.clientY) / 2 - (rect?.top || 0);
      setIsDraggingCanvas(true);
      touchPinchRef.current = {
        isPinching: true,
        initialDist: dist,
        initialZoom: zoom,
        initialPan: { ...pan },
        midX,
        midY,
      };
    }
  };

  const handleTouchMove = (e: React.TouchEvent) => {
    if (e.touches.length === 1 && !touchPinchRef.current?.isPinching && isDraggingCanvas) {
      const t = e.touches[0];
      setPan({ x: t.clientX - dragStart.x, y: t.clientY - dragStart.y });
    } else if (e.touches.length === 2 && touchPinchRef.current?.isPinching) {
      const t1 = e.touches[0];
      const t2 = e.touches[1];
      const dist = Math.hypot(t1.clientX - t2.clientX, t1.clientY - t2.clientY);
      const { initialDist, initialZoom, initialPan, midX, midY } = touchPinchRef.current;
      if (initialDist > 0) {
        const newZoom = Math.min(2.5, Math.max(0.3, initialZoom * (dist / initialDist)));
        const currentX = initialPan.x + sideShift;
        const newCurrentX = midX - (midX - currentX) * (newZoom / initialZoom);
        const newY = midY - (midY - initialPan.y) * (newZoom / initialZoom);
        setZoom(newZoom);
        setPan({ x: newCurrentX - sideShift, y: newY });
      }
    }
  };

  const handleTouchEnd = (e: React.TouchEvent) => {
    if (e.touches.length === 0) {
      setIsDraggingCanvas(false);
      touchPinchRef.current = null;
    } else if (e.touches.length === 1) {
      const t = e.touches[0];
      touchPinchRef.current = null;
      setDragStart({ x: t.clientX - pan.x, y: t.clientY - pan.y });
    }
  };

  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      const zoomFactor = e.deltaY < 0 ? 1.08 : 0.92;
      const newZoom = Math.min(2.5, Math.max(0.3, zoomRef.current * zoomFactor));
      const rect = el.getBoundingClientRect();
      const mouseX = e.clientX - rect.left;
      const mouseY = e.clientY - rect.top;
      const currentX = panRef.current.x + sideShiftRef.current;
      const newCurrentX = mouseX - (mouseX - currentX) * (newZoom / zoomRef.current);
      setPan({
        x: newCurrentX - sideShiftRef.current,
        y: mouseY - (mouseY - panRef.current.y) * (newZoom / zoomRef.current),
      });
      setZoom(newZoom);
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, []);

  const zoomAroundCenter = useCallback((factor: number) => {
    const el = containerRef.current;
    const oldZoom = zoomRef.current;
    const newZoom = Math.min(2.5, Math.max(0.3, oldZoom * factor));
    if (!el) {
      setZoom(newZoom);
      return;
    }
    const anchorX = el.clientWidth / 2;
    const anchorY = el.clientHeight / 2;
    const currentX = panRef.current.x + sideShiftRef.current;
    const newCurrentX = anchorX - (anchorX - currentX) * (newZoom / oldZoom);
    setPan({
      x: newCurrentX - sideShiftRef.current,
      y: anchorY - (anchorY - panRef.current.y) * (newZoom / oldZoom),
    });
    setZoom(newZoom);
  }, []);

  const handleZoomIn = () => zoomAroundCenter(1.15);
  const handleZoomOut = () => zoomAroundCenter(0.85);

  // 导出功能
  const handleExport = async (format: "png" | "svg" | "md" | "json") => {
    if (!mapDetail) return;
    const title = mapDetail.title || treeData?.title || "思维导图";
    const isDark = document.documentElement.classList.contains("dark");
    setExportingFormat(format);
    try {
      if (format === "png") {
        await exportMindMapPng(layoutResult, crossLinks, title, isDark);
        showToast("已导出高清 PNG 图片");
      } else if (format === "svg") {
        await exportMindMapSvg(layoutResult, crossLinks, title, isDark);
        showToast("已导出矢量 SVG 文件");
      } else if (format === "md") {
        const res = await api.mindmaps.exportMarkdown(mapDetail.id);
        const blob = new Blob([res.markdown], { type: "text/markdown;charset=utf-8" });
        await saveBlobAs(blob, `${sanitizeFilename(title)}.md`);
      } else if (format === "json") {
        await downloadFile(`/mindmaps/${mapDetail.id}/export.json`);
      }
    } catch (err) {
      showToast(`❌ 导出失败: ${(err as Error).message}`);
    } finally {
      setExportingFormat(null);
    }
  };

  const selectedNode = useMemo(() => {
    if (!treeData || !selectedNodeId) return null;
    return findNodeInTree(treeData, selectedNodeId);
  }, [treeData, selectedNodeId]);

  const contextMenuNode = useMemo(() => {
    if (!treeData || !contextMenu) return null;
    return findNodeInTree(treeData, contextMenu.nodeId);
  }, [treeData, contextMenu]);

  if (isLoading) {
    return (
      <div className="flex h-full w-full items-center justify-center bg-gray-50 dark:bg-gray-900">
        <Spinner className="h-8 w-8 text-brand-600" />
      </div>
    );
  }

  if (error || !mapDetail || !treeData) {
    return (
      <div className="flex h-full w-full flex-col items-center justify-center gap-3 bg-gray-50 dark:bg-gray-900 p-8 text-center">
        <p className="text-sm text-red-600 dark:text-red-400">导图不存在或加载失败</p>
        <Link to="/mindmap" className="text-xs text-brand-600 underline">
          返回思维导图列表
        </Link>
      </div>
    );
  }

  const hasRightPanel =
    (agentPanelOpen && !isClosingAgent) || (detailDrawerOpen && !isClosingDetail);
  // 窄画布容器下隐藏小地图，避免与左下角视口工具栏相互覆盖
  const showMinimap =
    minimapOpen && positionedNodes.length > 0 && viewportSize.width >= (hasRightPanel ? 680 : 600);

  return (
    <div className="relative flex h-full w-full select-none overflow-hidden bg-gray-50/60 dark:bg-gray-950">
      {/* 小地图开启时将全局 Toast 避让至顶部居中，防止遮挡右下角小地图 */}
      {showMinimap && (
        <style>{`@media (min-width:640px){body:has([data-mindmap-minimap-open]) .fixed.bottom-6.right-6[role="status"]{top:4.5rem;bottom:auto;right:50%;transform:translateX(50%);}}`}</style>
      )}
      {/* 左侧同步大纲侧栏（桌面端内联，窄屏悬浮覆盖） */}
      {outlineOpen && (
        <div className="fixed inset-y-0 left-0 z-30 lg:static lg:z-auto">
          <MindMapOutlinePanel
            root={treeData}
            selectedNodeId={selectedNodeId}
            masteryFilter={masteryFilter}
            onMasteryFilterChange={setMasteryFilter}
            onFocusNode={(nid) => {
              focusNodeInView(nid);
              if (detailDrawerOpen && !isClosingDetail) {
                openDetailDrawer(nid);
              }
            }}
            onOpenDetail={(nid) => {
              focusNodeInView(nid, { openDetailIfClosed: true });
            }}
            onToggleCollapse={handleToggleCollapse}
            onClose={() => setOutlineOpen(false)}
          />
        </div>
      )}

      {/* 画布主工作区 */}
      <div
        className={`relative flex-1 h-full min-w-0 overflow-hidden flex flex-col transition-all duration-300 ease-out ${
          agentPanelOpen && !isClosingAgent
            ? "mr-0 xl:mr-[420px]"
            : detailDrawerOpen && !isClosingDetail
            ? "mr-0 xl:mr-[500px]"
            : "mr-0"
        }`}
      >
        {/* 顶部可访问工具栏 */}
        <header
          role="toolbar"
          aria-label="思维导图工具栏"
          className="z-20 flex flex-wrap items-center justify-between gap-2 border-b border-gray-200/80 dark:border-gray-800 bg-white/95 dark:bg-gray-900/95 px-3 py-1.5 backdrop-blur shrink-0"
        >
          {/* 左：返回与标题 */}
          <div className="flex items-center gap-2 min-w-0">
            <Link
              to="/mindmap"
              className="flex shrink-0 whitespace-nowrap items-center gap-1 rounded-md px-1.5 py-1 text-xs font-medium text-gray-500 hover:bg-gray-100 hover:text-gray-900 dark:text-gray-400 dark:hover:bg-gray-800 dark:hover:text-gray-100 transition"
              title="返回导图列表"
            >
              <span>←</span>
              <span className="hidden sm:inline">列表</span>
            </Link>
            <span className="shrink-0 text-gray-300 dark:text-gray-700" role="separator" aria-orientation="vertical">|</span>
            <h1 className="text-sm font-bold text-gray-900 dark:text-gray-100 truncate max-w-[160px] sm:max-w-[240px]">
              {mapDetail.title || treeData.title}
            </h1>
            <span
              className={`shrink-0 whitespace-nowrap text-[10px] rounded px-1.5 py-0.5 transition ${
                saveStatus === "saving"
                  ? "bg-amber-50 text-amber-700 dark:bg-amber-950/50 dark:text-amber-300 font-medium"
                  : saveStatus === "unsaved"
                  ? "bg-red-50 text-red-600 dark:bg-red-950/50 dark:text-red-300 font-medium"
                  : "text-gray-400 dark:text-gray-500"
              }`}
            >
              {saveStatus === "saving" ? "保存中…" : saveStatus === "unsaved" ? "未保存" : "已保存"}
            </span>
          </div>

          {/* 右：分组操作控制 */}
          <div className="flex flex-wrap items-center gap-1.5 shrink-0">
            {/* 布局切换 */}
            <div
              role="group"
              aria-label="布局模式"
              className="inline-flex items-center rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50/80 dark:bg-gray-800/80 p-0.5"
            >
              {LAYOUT_OPTIONS.map((opt) => {
                const active = layoutMode === opt.key;
                return (
                  <button
                    key={opt.key}
                    type="button"
                    aria-pressed={active}
                    onClick={() => void handleLayoutChange(opt.key)}
                    title={opt.title}
                    className={`rounded-md px-2 py-1 text-[11px] font-medium transition whitespace-nowrap ${
                      active
                        ? "bg-white dark:bg-gray-900 text-brand-700 dark:text-brand-300 shadow-2xs"
                        : "text-gray-500 dark:text-gray-400 hover:text-gray-800 dark:hover:text-gray-200"
                    }`}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>

            <span className="hidden sm:inline text-gray-200 dark:text-gray-700" role="separator" aria-orientation="vertical">|</span>

            {/* 撤销 / 重做 */}
            <div role="group" aria-label="撤销重做" className="inline-flex items-center gap-0.5">
              <button
                type="button"
                aria-label="撤销"
                aria-disabled={undoStack.length === 0}
                onClick={() => undoStack.length > 0 && handleUndo()}
                title="撤销 (Ctrl+Z)"
                className={`flex h-7 w-7 items-center justify-center rounded-md text-xs transition ${
                  undoStack.length === 0
                    ? "text-gray-300 dark:text-gray-600 cursor-not-allowed"
                    : "text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-800"
                }`}
              >
                ↶
              </button>
              <button
                type="button"
                aria-label="重做"
                aria-disabled={redoStack.length === 0}
                onClick={() => redoStack.length > 0 && handleRedo()}
                title="重做 (Ctrl+Shift+Z)"
                className={`flex h-7 w-7 items-center justify-center rounded-md text-xs transition ${
                  redoStack.length === 0
                    ? "text-gray-300 dark:text-gray-600 cursor-not-allowed"
                    : "text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-800"
                }`}
              >
                ↷
              </button>
            </div>

            <span className="hidden sm:inline text-gray-200 dark:text-gray-700" role="separator" aria-orientation="vertical">|</span>

            {/* 大纲 / 搜索 / 导出 */}
            <div role="group" aria-label="视图与导出" className="inline-flex items-center gap-1">
              <button
                type="button"
                aria-pressed={outlineOpen}
                onClick={() => setOutlineOpen((v) => !v)}
                title="切换左侧同步大纲"
                className={`inline-flex h-7 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition whitespace-nowrap ${
                  outlineOpen
                    ? "border-brand-500 bg-brand-50 text-brand-700 dark:bg-brand-950/50 dark:text-brand-300"
                    : "border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-200 hover:border-gray-300"
                }`}
              >
                <span>☰</span>
                <span className="hidden md:inline">大纲</span>
              </button>

              <button
                type="button"
                aria-label="搜索节点"
                aria-pressed={searchOpen}
                onClick={() => {
                  setSearchOpen((v) => !v);
                  if (!searchOpen) {
                    requestAnimationFrame(() => searchInputRef.current?.focus());
                  }
                }}
                title="画布内搜索 (Ctrl+F)"
                className={`flex h-7 w-7 items-center justify-center rounded-md border text-xs transition ${
                  searchOpen
                    ? "border-brand-500 bg-brand-50 text-brand-700 dark:bg-brand-950/50 dark:text-brand-300"
                    : "border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-200 hover:border-gray-300"
                }`}
              >
                🔍
              </button>

              <DropdownMenu
                label={exportingFormat ? "导出中…" : "导出 ▾"}
                title="导出思维导图"
                triggerClassName="inline-flex h-7 items-center rounded-md border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 px-2 text-[11px] font-medium text-gray-700 dark:text-gray-200 hover:border-gray-300 transition whitespace-nowrap"
                items={[
                  { label: "高清 PNG (2x)", icon: "🖼️", onSelect: () => void handleExport("png") },
                  { label: "矢量 SVG", icon: "📐", onSelect: () => void handleExport("svg") },
                  { label: "Markdown 大纲", icon: "📄", onSelect: () => void handleExport("md") },
                  { label: "JSON 数据", icon: "🗂️", onSelect: () => void handleExport("json") },
                ]}
              />
            </div>

            <span className="hidden sm:inline text-gray-200 dark:text-gray-700" role="separator" aria-orientation="vertical">|</span>

            {/* 横向连线 & 伴学 Agent */}
            <div role="group" aria-label="关联与AI" className="inline-flex items-center gap-1">
              <button
                type="button"
                aria-pressed={!!linkingFromId}
                onClick={() => {
                  if (linkingFromId) {
                    setLinkingFromId(null);
                  } else if (selectedNodeId) {
                    setLinkingFromId(selectedNodeId);
                  } else {
                    showToast("请先点击选中一个起点节点，再开启横向连线");
                  }
                }}
                className={`inline-flex h-7 shrink-0 whitespace-nowrap items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition ${
                  linkingFromId
                    ? "border-amber-500 bg-amber-50 text-amber-700 dark:bg-amber-950/60 dark:text-amber-300 ring-2 ring-amber-400"
                    : "border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-200 hover:border-amber-400"
                }`}
                title="连接两个跨分支节点建立概念横向关联"
              >
                <span>🔗</span>
                <span className="hidden md:inline">{linkingFromId ? "选目标…" : "连线"}</span>
              </button>

              <button
                type="button"
                aria-pressed={agentPanelOpen && !isClosingAgent}
                onClick={() => {
                  if (agentPanelOpen && !isClosingAgent) closeAgent();
                  else openAgent();
                }}
                className={`inline-flex h-7 shrink-0 whitespace-nowrap items-center gap-1 rounded-md border px-2.5 text-[11px] font-semibold transition ${
                  agentPanelOpen && !isClosingAgent
                    ? "border-brand-500 bg-brand-50 text-brand-700 dark:bg-brand-950/50 dark:text-brand-300"
                    : "border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-200 hover:border-brand-400"
                }`}
              >
                <span>✨</span>
                <span className="hidden sm:inline">伴学 Agent</span>
              </button>
            </div>
          </div>
        </header>

        {/* 画布内悬浮搜索栏 */}
        {searchOpen && (
          <div className="absolute top-14 right-4 z-30 flex items-center gap-1.5 rounded-xl border border-gray-200 dark:border-gray-700 bg-white/95 dark:bg-gray-900/95 px-2.5 py-1.5 shadow-lg backdrop-blur">
            <span className="text-xs text-gray-400">🔍</span>
            <input
              ref={searchInputRef}
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing) return;
                if (e.key === "Enter") {
                  e.preventDefault();
                  jumpToSearchMatch(searchIndex + (e.shiftKey ? -1 : 1));
                } else if (e.key === "Escape") {
                  e.preventDefault();
                  setSearchOpen(false);
                }
              }}
              placeholder="搜索概念或摘要…"
              className="w-40 bg-transparent text-xs text-gray-800 dark:text-gray-100 outline-none"
            />
            {searchQuery.trim() && (
              <span className="font-mono text-[10px] text-gray-400 whitespace-nowrap">
                {searchMatches.length === 0 ? "0/0" : `${searchIndex + 1}/${searchMatches.length}`}
              </span>
            )}
            <button
              type="button"
              disabled={searchMatches.length === 0}
              onClick={() => jumpToSearchMatch(searchIndex - 1)}
              aria-label="上一个匹配"
              className="rounded px-1 text-xs text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-800 disabled:opacity-30"
            >
              ↑
            </button>
            <button
              type="button"
              disabled={searchMatches.length === 0}
              onClick={() => jumpToSearchMatch(searchIndex + 1)}
              aria-label="下一个匹配"
              className="rounded px-1 text-xs text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-800 disabled:opacity-30"
            >
              ↓
            </button>
            <button
              type="button"
              onClick={() => {
                setSearchQuery("");
                setSearchOpen(false);
              }}
              aria-label="关闭搜索"
              className="rounded px-1 text-xs text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-800 hover:text-gray-700"
            >
              ✕
            </button>
          </div>
        )}

        {/* 连线模式提示条 */}
        {linkingFromId && (
          <div className="absolute top-14 left-1/2 -translate-x-1/2 z-30 rounded-xl border border-amber-300 dark:border-amber-700 bg-amber-50/95 dark:bg-amber-950/95 backdrop-blur px-4 py-2 text-xs text-amber-800 dark:text-amber-200 shadow-lg flex items-center gap-3">
            <span>
              <strong>连线模式</strong>：点击目标节点完成横向关联
            </span>
            <button
              type="button"
              onClick={() => setLinkingFromId(null)}
              className="underline text-amber-900 dark:text-amber-100 hover:text-red-600 font-medium"
            >
              取消 (Esc)
            </button>
          </div>
        )}

        {/* 视口容器 */}
        <div
          ref={containerRef}
          onMouseDown={handleCanvasMouseDown}
          onMouseMove={handleCanvasMouseMove}
          onMouseUp={handleCanvasMouseUp}
          onTouchStart={handleTouchStart}
          onTouchMove={handleTouchMove}
          onTouchEnd={handleTouchEnd}
          onTouchCancel={handleTouchEnd}
          className={`relative flex-1 h-full w-full overflow-hidden ${
            dragState ? "cursor-grabbing" : isDraggingCanvas ? "cursor-grabbing" : "cursor-grab"
          }`}
          style={{
            touchAction: "none",
            backgroundImage:
              "radial-gradient(circle, rgba(148, 163, 184, 0.16) 1px, transparent 1px)",
            backgroundSize: "24px 24px",
          }}
        >
          {/* 缩放与平移根 */}
          <div
            className={`absolute origin-top-left ${
              isDraggingCanvas ? "transition-none" : "transition-transform duration-300 ease-out"
            }`}
            style={{
              transform: `translate(${pan.x + sideShift}px, ${pan.y}px) scale(${zoom})`,
              transformOrigin: "0 0",
            }}
          >
            {/* 1. SVG 树分支渐细贝塞尔曲线层（位于节点卡片下方） */}
            <svg
              className="absolute left-0 top-0 overflow-visible pointer-events-none"
              style={{ width: "1px", height: "1px" }}
            >
              {connections.map((c) => {
                const onActivePath =
                  activePathIds.size > 0 &&
                  activePathIds.has(c.parentId) &&
                  activePathIds.has(c.childId);
                const dimmed = activePathIds.size > 1 && !onActivePath;
                const baseSW = connectionStrokeWidth(c.depth);
                const sw = onActivePath ? baseSW + 0.9 : baseSW;
                return (
                  <path
                    key={c.id}
                    d={buildConnectionPath(c)}
                    fill="none"
                    stroke={c.color || "#94a3b8"}
                    strokeWidth={sw}
                    strokeOpacity={dimmed ? 0.25 : onActivePath ? 0.98 : 0.78}
                    strokeLinecap="round"
                    className="transition-all duration-200"
                  />
                );
              })}
            </svg>

            {/* 2. HTML 动态节点卡片层 */}
            {positionedNodes.map((p) => {
              const isRoot = p.depth === 0;
              const isBranch = p.depth === 1;
              const isSelected = selectedNodeId === p.node.id;
              const isEditing = editingNodeId === p.node.id;
              const branchStyle = BRANCH_COLORS[p.branchIndex] || BRANCH_COLORS[0];
              const isLinkedPartner = linkedPartnerIds.has(p.node.id);
              const isLinkingSource = linkingFromId === p.node.id;
              const isSearchHit = searchMatchSet.has(p.node.id);
              const isActiveSearch = activeSearchNodeId === p.node.id;
              const hasDetail = !!(p.node.detail && p.node.detail.trim());
              const isDragged = dragState?.draggedId === p.node.id;
              const isDropTarget = dragState?.targetId === p.node.id;
              const dropPos = isDropTarget ? dragState?.position : null;

              const filteredOut =
                masteryFilter !== "all" &&
                !isRoot &&
                (p.node.mastery ?? "unlearned") !== masteryFilter;

              return (
                <div
                  key={p.node.id}
                  data-mindmap-node-id={p.node.id}
                  onMouseDown={(e) => handleNodeMouseDown(e, p.node.id, p.node.title, isRoot)}
                  onClick={(e) => {
                    e.stopPropagation();
                    if (suppressNextClickRef.current) return;
                    if (isEditing) return;
                    setContextMenu(null);
                    if (linkingFromId) {
                      if (p.node.id === linkingFromId) {
                        setLinkingFromId(null);
                        return;
                      }
                      setPendingLinkTarget({ sourceId: linkingFromId, targetId: p.node.id });
                      setLinkingFromId(null);
                      return;
                    }
                    setSelectedNodeId(p.node.id);
                    if (detailDrawerOpen && !isClosingDetail) {
                      openDetailDrawer(p.node.id);
                    }
                  }}
                  onDoubleClick={(e) => {
                    e.stopPropagation();
                    if (linkingFromId) return;
                    startInlineEdit(p.node.id);
                  }}
                  onContextMenu={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    setSelectedNodeId(p.node.id);
                    setContextMenu({ nodeId: p.node.id, x: e.clientX, y: e.clientY });
                  }}
                  className={`mindmap-node-card group hover:z-40 absolute flex items-center justify-between rounded-xl transition-shadow select-none cursor-pointer ${
                    isRoot
                      ? "bg-gradient-to-r from-brand-600 to-indigo-600 text-white font-bold shadow-md px-4 py-2"
                      : isBranch
                      ? `border-2 ${branchStyle.border} ${branchStyle.bg} ${branchStyle.text} font-semibold shadow-xs hover:shadow-md px-3 py-1.5`
                      : "border border-gray-200 dark:border-gray-700/80 bg-white dark:bg-gray-800 text-gray-800 dark:text-gray-200 shadow-2xs hover:border-brand-400 hover:shadow-xs px-2.5 py-1.5"
                  } ${
                    isDropTarget && dropPos === "inside"
                      ? "ring-2 ring-brand-500 ring-offset-2 dark:ring-offset-gray-900 z-20"
                      : isActiveSearch
                      ? "ring-2 ring-amber-500 ring-offset-2 dark:ring-offset-gray-900 z-20"
                      : isSearchHit
                      ? "ring-2 ring-amber-300 dark:ring-amber-600 z-10"
                      : isSelected
                      ? "ring-2 ring-brand-500 ring-offset-2 dark:ring-offset-gray-900 z-10"
                      : isLinkingSource
                      ? "ring-2 ring-amber-500 ring-offset-2 dark:ring-offset-gray-900 z-10 animate-pulse"
                      : isLinkedPartner
                      ? "ring-2 ring-amber-400 dark:ring-amber-500 z-5"
                      : "z-1"
                  } ${isDragged ? "opacity-40" : filteredOut ? "opacity-35" : "opacity-100"}`}
                  style={{
                    left: `${p.x}px`,
                    top: `${p.y}px`,
                    width: `${p.width}px`,
                    minHeight: `${p.height}px`,
                  }}
                >
                  {/* 拖拽排序插入指示线 */}
                  {isDropTarget && dropPos === "before" && layoutMode !== "tb" && (
                    <div className="pointer-events-none absolute -top-2.5 left-1 right-1 h-1 rounded-full bg-brand-500 shadow-xs" />
                  )}
                  {isDropTarget && dropPos === "after" && layoutMode !== "tb" && (
                    <div className="pointer-events-none absolute -bottom-2.5 left-1 right-1 h-1 rounded-full bg-brand-500 shadow-xs" />
                  )}
                  {isDropTarget && dropPos === "before" && layoutMode === "tb" && (
                    <div className="pointer-events-none absolute -left-2.5 top-1 bottom-1 w-1 rounded-full bg-brand-500 shadow-xs" />
                  )}
                  {isDropTarget && dropPos === "after" && layoutMode === "tb" && (
                    <div className="pointer-events-none absolute -right-2.5 top-1 bottom-1 w-1 rounded-full bg-brand-500 shadow-xs" />
                  )}

                  {/* 节点内容 / 原地内联编辑输入框 */}
                  <div className="flex-1 min-w-0 pr-1">
                    {isEditing ? (
                      <input
                        ref={inlineInputRef}
                        type="text"
                        value={editingDraft}
                        onChange={(e) => setEditingDraft(e.target.value)}
                        onCompositionStart={() => {
                          isComposingRef.current = true;
                        }}
                        onCompositionEnd={() => {
                          isComposingRef.current = false;
                        }}
                        onKeyDown={(e) => {
                          e.stopPropagation();
                          if (isComposingRef.current || e.nativeEvent.isComposing) return;
                          if (e.key === "Enter") {
                            e.preventDefault();
                            commitInlineEdit();
                          } else if (e.key === "Escape") {
                            e.preventDefault();
                            cancelInlineEdit();
                          }
                        }}
                        onBlur={commitInlineEdit}
                        onMouseDown={(e) => e.stopPropagation()}
                        className={`w-full rounded px-1 py-0.5 outline-none ring-2 ring-brand-500 ${
                          isRoot
                            ? "bg-white text-gray-900 text-sm font-bold"
                            : "bg-white dark:bg-gray-900 text-gray-900 dark:text-gray-100 text-xs font-medium"
                        }`}
                      />
                    ) : (
                      <>
                        <div className="flex items-start gap-1.5 min-w-0">
                          {!isRoot && p.node.mastery === "mastered" && (
                            <span
                              className="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-emerald-500"
                              title="已掌握"
                            />
                          )}
                          {!isRoot && p.node.mastery === "learning" && (
                            <span
                              className="mt-1.5 h-2 w-2 shrink-0 rounded-full bg-amber-400"
                              title="学习中"
                            />
                          )}
                          <span
                            className={`flex-1 line-clamp-2 leading-snug break-words ${
                              isRoot
                                ? "text-[14px] text-white"
                                : isBranch
                                ? "text-[13px]"
                                : "text-[12px]"
                            }`}
                            title={p.node.title}
                          >
                            {p.node.title}
                          </span>
                          {hasDetail && (
                            <button
                              type="button"
                              onMouseDown={(e) => e.stopPropagation()}
                              onClick={(e) => {
                                e.stopPropagation();
                                openDetailDrawer(p.node.id);
                              }}
                              title="查看节点深度剖析"
                              aria-label="查看节点深度剖析"
                              className={`shrink-0 rounded p-0.5 text-[11px] leading-none transition ${
                                isRoot
                                  ? "opacity-80 hover:opacity-100 hover:bg-white/20"
                                  : "opacity-60 hover:opacity-100 hover:bg-gray-100 dark:hover:bg-gray-700"
                              }`}
                            >
                              📖
                            </button>
                          )}
                        </div>
                        {p.node.summary && !isRoot && (
                          <span
                            className="mt-0.5 block truncate text-[10px] font-normal text-gray-500/80 dark:text-gray-400/90"
                            title={p.node.summary}
                          >
                            {p.node.summary}
                          </span>
                        )}
                      </>
                    )}
                  </div>

                  {/* 折叠按钮：折叠态常显 +子孙总数胶囊；展开态悬停/选中时显示低调 − */}
                  {p.hasChildren && !isEditing && (
                    <button
                      type="button"
                      onMouseDown={(e) => e.stopPropagation()}
                      onPointerDown={(e) => e.stopPropagation()}
                      onClick={(e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        handleToggleCollapse(p.node.id);
                      }}
                      className={`flex items-center justify-center rounded-full text-[10px] font-bold h-5 min-w-[22px] px-1.5 transition shrink-0 ${
                        p.collapsed
                          ? "text-white shadow-xs hover:brightness-110"
                          : isRoot
                          ? "bg-white/20 text-white hover:bg-white/30 opacity-0 group-hover:opacity-100"
                          : `bg-gray-100 dark:bg-gray-700 text-gray-500 dark:text-gray-300 hover:bg-gray-200 dark:hover:bg-gray-600 ${
                              isSelected ? "opacity-90" : "opacity-0 group-hover:opacity-100"
                            }`
                      }`}
                      style={
                        p.collapsed
                          ? { backgroundColor: isRoot ? "#4f46e5" : branchStyle.hex }
                          : undefined
                      }
                      title={
                        p.collapsed
                          ? `展开子分支（共 ${p.totalDescendants} 个子概念）`
                          : "折叠子分支"
                      }
                    >
                      {p.collapsed ? `+${p.totalDescendants}` : "−"}
                    </button>
                  )}

                  {/* 节点上方浮动微工具条（选中或悬停显示，紧凑排布避让上方相邻节点边框） */}
                  {!isEditing && !dragState && (
                    <div
                      className={`absolute -top-[26px] left-1/2 -translate-x-1/2 items-center gap-0.5 rounded-lg border border-gray-200 dark:border-gray-700 bg-white/95 dark:bg-gray-800/95 p-0.5 h-6 shadow-md backdrop-blur z-40 ${
                        isSelected ? "flex" : "hidden group-hover:flex"
                      }`}
                      onMouseDown={(e) => e.stopPropagation()}
                    >
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          openDetailDrawer(p.node.id);
                        }}
                        className="flex h-5 w-5 items-center justify-center rounded text-[11px] text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700 hover:text-brand-600"
                        title="详解与提问 (Space)"
                        aria-label="详解与提问"
                      >
                        📖
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleQuickAddChild(p.node.id);
                        }}
                        className="flex h-5 w-5 items-center justify-center rounded text-[11px] font-bold text-gray-600 dark:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-700 hover:text-brand-600"
                        title="添加子分支 (Tab)"
                        aria-label="添加子分支"
                      >
                        ＋
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleAiExpandNode(p.node.id);
                        }}
                        className="flex h-5 w-5 items-center justify-center rounded text-[11px] text-brand-600 dark:text-brand-400 hover:bg-brand-50 dark:hover:bg-brand-950/60"
                        title="AI 扩写此分支"
                        aria-label="AI 扩写此分支"
                      >
                        ✨
                      </button>
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation();
                          setLinkingFromId(p.node.id);
                        }}
                        className="flex h-5 w-5 items-center justify-center rounded text-[11px] text-gray-600 dark:text-gray-300 hover:bg-amber-50 dark:hover:bg-amber-950/50 hover:text-amber-600"
                        title="建立横向连线"
                        aria-label="建立横向连线"
                      >
                        🔗
                      </button>
                      {!isRoot && (
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleDeleteNode(p.node.id);
                          }}
                          className="flex h-5 w-5 items-center justify-center rounded text-[11px] text-gray-500 hover:bg-red-50 dark:hover:bg-red-950/50 hover:text-red-600"
                          title="删除此分支 (Del)"
                          aria-label="删除此分支"
                        >
                          🗑
                        </button>
                      )}
                    </div>
                  )}
                </div>
              );
            })}

            {/* 3. 顶层 SVG 跨分支语义连线与关系标签（置于节点卡片之上，避免被遮挡） */}
            {crossLinks.length > 0 && (
              <svg
                className="absolute left-0 top-0 overflow-visible pointer-events-none z-20"
                style={{ width: "1px", height: "1px" }}
              >
                <defs>
                  <marker
                    id="cross-link-arrow"
                    viewBox="0 0 10 10"
                    refX="8"
                    refY="5"
                    markerWidth="6"
                    markerHeight="6"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="#f59e0b" />
                  </marker>
                  <marker
                    id="cross-link-arrow-active"
                    viewBox="0 0 10 10"
                    refX="8"
                    refY="5"
                    markerWidth="6"
                    markerHeight="6"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="#ea580c" />
                  </marker>
                </defs>
                {crossLinks.map((link) => {
                  const src = nodePosMap.get(link.sourceId);
                  const tgt = nodePosMap.get(link.targetId);
                  if (!src || !tgt) return null;

                  const isRelated =
                    selectedNodeId === link.sourceId || selectedNodeId === link.targetId;
                  const geo = buildCrossLinkGeometry(src, tgt);
                  const labelText = link.label || "关联";
                  const pillW = Math.min(
                    180,
                    Math.max(68, Math.round(estimateVisualUnits(labelText) * 6.4 + 34))
                  );

                  return (
                    <g key={link.id} className="pointer-events-none">
                      <path
                        d={geo.d}
                        fill="none"
                        stroke={isRelated ? "#ea580c" : "#f59e0b"}
                        strokeWidth={isRelated ? "2.8" : "2"}
                        strokeDasharray="6,4"
                        strokeOpacity={isRelated ? "1" : "0.85"}
                        markerEnd={`url(#${
                          isRelated ? "cross-link-arrow-active" : "cross-link-arrow"
                        })`}
                        className="transition-all duration-200"
                      />
                      <foreignObject
                        x={geo.midX - pillW / 2}
                        y={geo.midY - 12}
                        width={pillW}
                        height={24}
                        className="pointer-events-auto"
                      >
                        <div
                          onMouseDown={(e) => e.stopPropagation()}
                          onClick={(e) => {
                            e.stopPropagation();
                            setPendingDeleteLinkId(link.id);
                          }}
                          className={`flex h-full items-center justify-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-bold select-none shadow-sm transition cursor-pointer ${
                            isRelated
                              ? "border-orange-400 bg-orange-100 dark:bg-orange-950 text-orange-800 dark:text-orange-200 ring-2 ring-orange-300"
                              : "border-amber-300 dark:border-amber-700 bg-amber-50 dark:bg-amber-950 text-amber-800 dark:text-amber-200 hover:scale-105"
                          }`}
                          title={`点击删除「${link.label}」关联`}
                        >
                          <span className="truncate">{labelText}</span>
                          <span className="text-[9px] text-gray-400 hover:text-red-500 shrink-0">✕</span>
                        </div>
                      </foreignObject>
                    </g>
                  );
                })}
              </svg>
            )}
          </div>
        </div>

        {/* 拖拽中的浮动预览胶囊 */}
        {dragState && (
          <div
            className="pointer-events-none fixed z-50 rounded-lg border border-brand-500 bg-white/95 dark:bg-gray-900/95 px-3 py-1 text-xs font-medium text-brand-700 dark:text-brand-300 shadow-lg"
            style={{
              left: dragState.cursorX + 14,
              top: dragState.cursorY + 14,
            }}
          >
            {dragState.draggedTitle}
            {dragState.targetId && dragState.position === "inside" && (
              <span className="ml-1.5 text-[10px] text-gray-500">→ 成为子分支</span>
            )}
            {dragState.targetId && dragState.position === "before" && (
              <span className="ml-1.5 text-[10px] text-gray-500">→ 移到前面</span>
            )}
            {dragState.targetId && dragState.position === "after" && (
              <span className="ml-1.5 text-[10px] text-gray-500">→ 移到后面</span>
            )}
          </div>
        )}

        {/* 左下角浮动视口控制器 */}
        <div className="absolute bottom-5 left-5 z-20 flex items-center gap-1 rounded-xl border border-gray-200 dark:border-gray-800 bg-white/95 dark:bg-gray-900/95 px-2.5 py-1.5 backdrop-blur shadow-md text-xs text-gray-600 dark:text-gray-300">
          <button
            type="button"
            onClick={handleZoomOut}
            aria-label="缩小"
            className="flex h-6 w-6 items-center justify-center rounded hover:bg-gray-100 dark:hover:bg-gray-800"
            title="缩小"
          >
            −
          </button>
          <span className="font-mono text-[11px] w-10 text-center">
            {Math.round(zoom * 100)}%
          </span>
          <button
            type="button"
            onClick={handleZoomIn}
            aria-label="放大"
            className="flex h-6 w-6 items-center justify-center rounded hover:bg-gray-100 dark:hover:bg-gray-800"
            title="放大"
          >
            ＋
          </button>
          <span className="text-gray-200 dark:text-gray-700 mx-0.5">|</span>
          <button
            type="button"
            onClick={handleFitScreen}
            className="rounded px-1.5 py-1 text-[11px] hover:bg-gray-100 dark:hover:bg-gray-800"
            title="自适应居中 (Ctrl+0)"
          >
            ⊡ 居中
          </button>
          <button
            type="button"
            onClick={handleExpandAll}
            className="hidden sm:inline rounded px-1.5 py-1 text-[11px] hover:bg-gray-100 dark:hover:bg-gray-800"
            title="展开全部节点"
          >
            展开
          </button>
          <button
            type="button"
            onClick={handleCollapseToLevel2}
            className="hidden sm:inline rounded px-1.5 py-1 text-[11px] hover:bg-gray-100 dark:hover:bg-gray-800"
            title="折叠到二级分支"
          >
            收起
          </button>
          <span className="text-gray-200 dark:text-gray-700 mx-0.5">|</span>
          <button
            type="button"
            aria-pressed={minimapOpen}
            onClick={() => setMinimapOpen((v) => !v)}
            className={`rounded px-1.5 py-1 text-[11px] transition ${
              minimapOpen
                ? "bg-brand-50 text-brand-700 dark:bg-brand-950/60 dark:text-brand-300"
                : "hover:bg-gray-100 dark:hover:bg-gray-800"
            }`}
            title="显示或隐藏小地图"
          >
            小地图
          </button>
          <button
            type="button"
            aria-label="快捷键帮助"
            aria-pressed={shortcutsOpen}
            onClick={() => setShortcutsOpen((v) => !v)}
            className="flex h-6 w-6 items-center justify-center rounded text-[11px] font-bold hover:bg-gray-100 dark:hover:bg-gray-800"
            title="查看快捷键"
          >
            ?
          </button>
        </div>

        {/* 快捷键速查浮层 */}
        {shortcutsOpen && (
          <div className="absolute bottom-16 left-5 z-30 w-64 rounded-xl border border-gray-200 dark:border-gray-700 bg-white/95 dark:bg-gray-900/95 p-3 shadow-xl backdrop-blur text-xs">
            <div className="mb-2 flex items-center justify-between">
              <span className="font-bold text-gray-800 dark:text-gray-100">快捷键</span>
              <button
                type="button"
                onClick={() => setShortcutsOpen(false)}
                className="text-gray-400 hover:text-gray-700 dark:hover:text-gray-200"
              >
                ✕
              </button>
            </div>
            <div className="space-y-1.5">
              {SHORTCUT_ITEMS.map((item) => (
                <div key={item.keys} className="flex items-center justify-between gap-2">
                  <span className="text-gray-600 dark:text-gray-300">{item.desc}</span>
                  <kbd className="rounded border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800 px-1.5 py-0.5 font-mono text-[10px] text-gray-500 dark:text-gray-400 whitespace-nowrap">
                    {item.keys}
                  </kbd>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* 右下角交互式小地图 */}
        {showMinimap && (
          <div
            data-mindmap-minimap-open=""
            className="absolute bottom-5 right-5 z-20 hidden sm:block"
          >
            <MindMapMinimap
              layout={layoutResult}
              pan={pan}
              zoom={zoom}
              sideShift={sideShift}
              viewportSize={viewportSize}
              selectedNodeId={selectedNodeId}
              onPanTo={(wx, wy) => {
                const el = containerRef.current;
                if (!el) return;
                const z = zoomRef.current;
                setPan({
                  x: el.clientWidth / 2 - wx * z - sideShiftRef.current,
                  y: el.clientHeight / 2 - wy * z,
                });
              }}
              onCollapse={() => setMinimapOpen(false)}
            />
          </div>
        )}
      </div>

      {/* 节点右键菜单 */}
      {contextMenu && contextMenuNode && (
        <MindMapContextMenu
          node={contextMenuNode}
          isRoot={contextMenuNode.id === treeData.id}
          x={contextMenu.x}
          y={contextMenu.y}
          onClose={() => setContextMenu(null)}
          onAddChild={() => handleQuickAddChild(contextMenuNode.id)}
          onAddSibling={() => handleQuickAddSibling(contextMenuNode.id)}
          onRename={() => startInlineEdit(contextMenuNode.id)}
          onOpenDetail={() => openDetailDrawer(contextMenuNode.id)}
          onAiExpand={() => handleAiExpandNode(contextMenuNode.id)}
          onToggleCollapse={() => handleToggleCollapse(contextMenuNode.id)}
          onSetMastery={(m: MindMapNodeMastery) =>
            updateTreeNode(contextMenuNode.id, { mastery: m })
          }
          onStartLink={() => setLinkingFromId(contextMenuNode.id)}
          onDelete={() => handleDeleteNode(contextMenuNode.id)}
        />
      )}

      {/* 右侧节点详情抽屉 */}
      {detailDrawerOpen && selectedNode && (
        <NodeDetailDrawer
          mindmapId={mapDetail.id}
          rootNode={treeData}
          nodeId={selectedNode.id}
          closing={isClosingDetail}
          onClose={closeDetailDrawer}
          onNodeUpdate={updateTreeNode}
          onAddChild={(nid) => handleQuickAddChild(nid)}
          onDelete={(nid) => handleDeleteNode(nid)}
          crossLinks={crossLinks}
          onStartLink={(nid) => setLinkingFromId(nid)}
          onUpdateLink={(lid, label) =>
            void saveCrossLinks(
              crossLinks.map((l) => (l.id === lid ? { ...l, label } : l))
            )
          }
          onDeleteLink={(lid) => void saveCrossLinks(crossLinks.filter((l) => l.id !== lid))}
          onSelectNode={(nid) => {
            focusNodeInView(nid);
            openDetailDrawer(nid);
          }}
        />
      )}

      {/* 右侧导图伴学 Agent 面板 */}
      {agentPanelOpen && (
        <MindMapAgentPanel
          mindmapId={mapDetail.id}
          selectedNode={selectedNode}
          closing={isClosingAgent}
          pendingPrompt={pendingAgentPrompt}
          onPendingPromptConsumed={() => setPendingAgentPrompt(null)}
          onTreeUpdate={(newTree, version) => {
            const hadUnsaved = saveStatusRef.current !== "saved";
            void flushPendingSave().then(() => {
              if (hadUnsaved) {
                notify("思维导图", "AI 修改已应用，你在生成期间的手动改动已保存");
              }
              const prevTree = treeDataRef.current;
              const currentLinks = crossLinksRef.current;
              if (prevTree && prevTree !== newTree) {
                setUndoStack((stack) => [
                  ...stack.slice(-(MAX_HISTORY - 1)),
                  { tree: prevTree, crossLinks: currentLinks },
                ]);
                setRedoStack([]);
              }
              if (selectedNodeIdRef.current && !findNodeInTree(newTree, selectedNodeIdRef.current)) {
                setSelectedNodeId(null);
                setDetailDrawerOpen(false);
              }
              if (typeof version === "number" && Number.isFinite(version)) {
                applyMapMeta({ version, root: newTree });
              }
              setTreeData(newTree);
              saveTreeDebounced(newTree);
              const validLinks = currentLinks.filter(
                (l) => findNodeInTree(newTree, l.sourceId) && findNodeInTree(newTree, l.targetId)
              );
              if (validLinks.length !== currentLinks.length) {
                void saveCrossLinks(validLinks);
              }
              if (mapId) {
                queryClient.setQueryData<MindMapDetail>(["mindmap", mapId], (old) =>
                  old ? { ...old, root: newTree } : old
                );
                queryClient.invalidateQueries({ queryKey: ["mindmaps"] });
              }
            });
          }}
          onClose={closeAgent}
        />
      )}

      {/* 建立横向概念关联连线模态框 */}
      {pendingLinkTarget && (
        <Modal
          open={true}
          onClose={() => setPendingLinkTarget(null)}
          title="建立横向概念关联"
        >
          <div className="space-y-4">
            <div className="rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50 dark:bg-gray-800/50 p-3 text-xs space-y-1.5">
              <div className="flex items-center gap-1.5">
                <span className="text-gray-400">起点：</span>
                <span className="font-semibold text-gray-800 dark:text-gray-200">
                  {nodePosMap.get(pendingLinkTarget.sourceId)?.node.title ?? "起点"}
                </span>
              </div>
              <div className="flex items-center gap-1.5">
                <span className="text-gray-400">目标：</span>
                <span className="font-semibold text-gray-800 dark:text-gray-200">
                  {nodePosMap.get(pendingLinkTarget.targetId)?.node.title ?? "目标"}
                </span>
              </div>
            </div>

            <div>
              <label className="text-xs font-semibold text-gray-700 dark:text-gray-300">
                关联关系标签
              </label>
              <div className="flex flex-wrap gap-1.5 my-2">
                {["底层基于", "容易混淆", "前置依赖", "协同实现", "概念延伸"].map((preset) => (
                  <button
                    key={preset}
                    type="button"
                    onClick={() => setLinkRelationLabel(preset)}
                    className={`rounded-lg border px-2 py-1 text-xs transition ${
                      linkRelationLabel === preset
                        ? "border-brand-500 bg-brand-50 text-brand-700 dark:bg-brand-950/50 dark:text-brand-300 font-bold"
                        : "border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-300"
                    }`}
                  >
                    {preset}
                  </button>
                ))}
              </div>
              <Input
                value={linkRelationLabel}
                onChange={(e) => setLinkRelationLabel(e.target.value)}
                placeholder="自定义关系标签，如「对立对比」「替代方案」…"
                className="text-xs mt-1"
                autoFocus
              />
            </div>

            <div className="flex justify-end gap-2 pt-2">
              <Button variant="secondary" onClick={() => setPendingLinkTarget(null)} className="text-xs">
                取消
              </Button>
              <Button
                variant="primary"
                disabled={!linkRelationLabel.trim()}
                onClick={() => {
                  const { sourceId, targetId } = pendingLinkTarget;
                  if (sourceId === targetId) {
                    showToast("❌ 起点与终点不能是同一个节点");
                    return;
                  }
                  if (crossLinks.some((l) => l.sourceId === sourceId && l.targetId === targetId)) {
                    showToast("❌ 这两个概念之间已存在同方向的横向连线");
                    return;
                  }
                  if (crossLinks.length >= 200) {
                    showToast("❌ 横向连线数量已达上限（200）");
                    return;
                  }
                  const newLink: MindMapCrossLink = {
                    id: `link-${Date.now()}`,
                    sourceId,
                    targetId,
                    label: linkRelationLabel.trim() || "关联",
                  };
                  void saveCrossLinks([...crossLinks, newLink]);
                  setPendingLinkTarget(null);
                }}
                className="text-xs font-medium"
              >
                建立连线
              </Button>
            </div>
          </div>
        </Modal>
      )}

      <ConfirmDialog
        open={pendingDeleteLinkId !== null}
        title="删除关联关系"
        message={`删除横向关联关系「${
          crossLinks.find((l) => l.id === pendingDeleteLinkId)?.label ?? ""
        }」？`}
        onCancel={() => setPendingDeleteLinkId(null)}
        onConfirm={() => {
          void saveCrossLinks(crossLinks.filter((l) => l.id !== pendingDeleteLinkId));
          setPendingDeleteLinkId(null);
        }}
      />

      {/* 版本冲突：保留本地草稿，由用户选择另存为新导图或重新加载云端版本 */}
      <Modal
        open={!!conflict}
        onClose={() => {}}
        title="⚠️ 思维导图版本冲突"
      >
        <div className="space-y-3 text-xs">
          <p className="leading-relaxed text-gray-700 dark:text-gray-300">
            {conflict?.message ||
              "思维导图已被其他操作修改（版本冲突）。你的本地修改已保留为草稿，请选择另存为新导图或重新加载云端版本。"}
          </p>
          {conflict?.currentVersion !== undefined && (
            <p className="text-gray-400 dark:text-gray-500">
              云端最新版本：v{conflict.currentVersion}
              {conflict.updatedAt ? ` · ${new Date(conflict.updatedAt).toLocaleString("zh-CN")}` : ""}
            </p>
          )}
          <div className="rounded-lg border border-amber-200 bg-amber-50/70 p-2 text-amber-800 dark:border-amber-800 dark:bg-amber-950/30 dark:text-amber-200">
            本地草稿不会丢失；选择「重新加载云端版本」会放弃本地草稿并载入云端最新内容。
          </div>
          <div className="flex flex-wrap justify-end gap-2 pt-2">
            <Button
              variant="secondary"
              disabled={conflictBusy}
              onClick={() => void handleReloadCloud()}
            >
              {conflictBusy ? "处理中…" : "重新加载云端版本"}
            </Button>
            <Button
              disabled={conflictBusy}
              onClick={() => void handleSaveAsCopy()}
            >
              {conflictBusy ? "处理中…" : "另存为新导图"}
            </Button>
          </div>
        </div>
      </Modal>
    </div>
  );
}
