// 阅读器主页面：块渲染 + 划线提问 + 目录 + 标注管理 + 重生成（PRD §5.2/§5.3）
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api } from "../../lib/api";
import { subscribeSSE } from "../../lib/sse";
import { alignSections, parseBlocks } from "../../lib/markdown";
import { anchorFromSelection, type AnchorRange } from "../../lib/anchor";
import type {
  Annotation,
  AnnotationColor,
  AssistantSceneContext,
  CompareHighlightItem,
  ProgressSSEEvent,
  SectionPracticeImpact,
} from "../../lib/types";
import { Button, ConfirmDialog, DropdownMenu, Modal, Spinner, Textarea } from "../../components/ui";
import BlockView from "./BlockView";
import SelectionToolbar from "./SelectionToolbar";
import AssistantPanel from "../../components/AssistantPanel";
import { ReaderAssistantContext } from "./assistantContext";
import TocSidebar, { buildToc } from "./TocSidebar";
import AnnotationsDrawer from "./AnnotationsDrawer";
import ExerciseDrawer from "./ExerciseDrawer";
import { ChapterHighlightCompare } from "./ChapterHighlightCompare";
import { ChapterSummaryCard } from "./ChapterSummaryCard";
import { SectionReviseModal } from "./SectionReviseModal";
import { hlColorVars, useHlColors } from "./colors";
import { useTheme } from "../../lib/theme";
import { safeStorage } from "../../lib/safeStorage";
import { useAdhdMode } from "./adhd";
import { useFontSize } from "../../lib/fontSize";
import { FontSizeControl } from "../../components/FontSizeControl";
import ErrorBoundary from "../../components/ErrorBoundary";
import { showToast } from "../../lib/toast";
import { markPageAssistantOpen } from "../../lib/pageAssistant";
import { useCapabilities, useIsCloud } from "../../platform/CapabilitiesContext";
import { RequestKeyKeeper } from "../../lib/requestKey";

/** 小屏左侧抽屉壳：蒙层淡入 + 内容从左滑入/滑出（20ms 挂载 + 过渡 + 延迟卸载，与全站抽屉一致）。
 *  children 在出场动画期间保持挂载，动画结束后才真正卸载。 */
function SlideInDrawer({
  open,
  onClose,
  widthClass,
  children,
}: {
  open: boolean;
  onClose: () => void;
  widthClass: string;
  children: React.ReactNode;
}) {
  const [render, setRender] = useState(open);
  const [shown, setShown] = useState(false);

  useEffect(() => {
    if (open) {
      setRender(true);
      const t = setTimeout(() => setShown(true), 20);
      return () => clearTimeout(t);
    }
    setShown(false);
    const t = setTimeout(() => setRender(false), 200);
    return () => clearTimeout(t);
  }, [open]);

  if (!render) return null;
  return (
    <div className="fixed inset-0 z-40 md:hidden" onClick={onClose}>
      <div
        className={`absolute inset-0 bg-black/40 transition-opacity duration-200 ease-out ${
          shown ? "opacity-100" : "opacity-0"
        }`}
      />
      <div
        className={`absolute inset-y-0 left-0 flex flex-col bg-white dark:bg-gray-900 shadow-xl transition-transform duration-200 ease-out ${widthClass} ${
          shown ? "translate-x-0" : "-translate-x-full"
        }`}
        onClick={(e) => e.stopPropagation()}
      >
        {children}
      </div>
    </div>
  );
}

export default function ReaderPage() {
  const { documentId } = useParams<{ documentId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();
  const hlColors = useHlColors();
  const { theme, toggle: toggleTheme } = useTheme();
  const { adhdMode, setAdhdMode, prefsLoaded } = useAdhdMode();
  const { fontSize: courseFontSize, setFontSize: setCourseFontSize } = useFontSize("course");
  const isCloud = useIsCloud();
  const cap = useCapabilities();
  const canRun = !isCloud && cap?.access_scope === "local_admin" && cap.features.code_execution === "ready";
  const createAnnKeyKeeper = useRef(new RequestKeyKeeper());
  const updateAnnKeyKeeper = useRef(new RequestKeyKeeper());
  const deleteAnnKeyKeeper = useRef(new RequestKeyKeeper());
  const editKeyKeeper = useRef(new RequestKeyKeeper());
  const regenKeyKeeper = useRef(new RequestKeyKeeper());
  const progressTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const contentQuery = useQuery({
    queryKey: ["doc", documentId],
    queryFn: () => api.documents.getContent(documentId!),
    enabled: !!documentId,
  });
  const annsQuery = useQuery({
    queryKey: ["doc-anns", documentId],
    queryFn: () => api.annotations.listForDoc(documentId!),
    enabled: !!documentId,
  });
  const kpsQuery = useQuery({
    queryKey: ["doc-kps", documentId],
    queryFn: () => api.knowledgePoints.forDoc(documentId!),
    enabled: !!documentId,
  });
  const courseId = contentQuery.data?.document.course_id;
  const courseQuery = useQuery({
    queryKey: ["course", courseId],
    queryFn: () => api.courses.get(courseId!),
    enabled: !!courseId,
  });
  const execsQuery = useQuery({
    queryKey: ["execs", documentId],
    queryFn: () => api.documents.executions(documentId!),
    enabled: !!documentId && canRun,
  });
  const exercisesQuery = useQuery({
    queryKey: ["exercises", documentId],
    queryFn: () => api.exercises.list(documentId!),
    enabled: !!documentId,
  });

  // 阅读时长心跳：页面可见且近 2 分钟有交互时每 30s 上报一次（后端按本地日聚合，PRD §5.6 延伸）
  const lastActivityRef = useRef<number>(Date.now());
  useEffect(() => {
    const markActive = () => {
      lastActivityRef.current = Date.now();
    };
    const events: (keyof WindowEventMap)[] = [
      "mousemove",
      "keydown",
      "scroll",
      "pointerdown",
      "touchstart",
    ];
    events.forEach((ev) => window.addEventListener(ev, markActive, { passive: true }));
    const mainEl = scrollRef.current;
    mainEl?.addEventListener("scroll", markActive, { passive: true });
    return () => {
      events.forEach((ev) => window.removeEventListener(ev, markActive));
      mainEl?.removeEventListener("scroll", markActive);
    };
  }, [contentQuery.data]);

  useEffect(() => {
    if (!documentId) return;
    lastActivityRef.current = Date.now();
    const timer = setInterval(() => {
      const idleMs = Date.now() - lastActivityRef.current;
      if (document.visibilityState === "visible" && idleMs < 120_000) {
        api.study.ping(30).catch(() => {});
      }
    }, 30_000);
    return () => clearInterval(timer);
  }, [documentId]);

  const content = contentQuery.data;
  const annotations = annsQuery.data ?? [];
  const exercises = exercisesQuery.data ?? [];

  // 解析与块对齐（前后端同规则，PRD 实现备注 2）
  const parsed = useMemo(() => (content ? parseBlocks(content.markdown) : []), [content]);
  const sectionIdOf = useCallback(
    (i: number) => sectionMap.get(i),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [content]
  );
  const sectionMap = useMemo(
    () => (content ? alignSections(parsed, content.blocks) : new Map<number, string>()),
    [parsed, content]
  );
  const annsBySection = useMemo(() => {
    const m = new Map<string, Annotation[]>();
    for (const a of annotations) {
      const list = m.get(a.section_id) ?? [];
      list.push(a);
      m.set(a.section_id, list);
    }
    return m;
  }, [annotations]);
  const tocItems = useMemo(() => buildToc(parsed, sectionIdOf), [parsed, sectionIdOf]);
  const paragraphIndices = useMemo(() => {
    let count = 0;
    return parsed.map((b) => (b.type !== "heading" && b.type !== "code" ? count++ : -1));
  }, [parsed]);

  const readMinutes = useMemo(() => {
    if (!content?.markdown) return 1;
    return Math.max(1, Math.round(content.markdown.length / 380));
  }, [content]);

  const exerciseMinutes = useMemo(() => {
    return exercises.length * 4;
  }, [exercises.length]);


  // ===== UI 状态 =====
  const [selection, setSelection] = useState<{ anchor: AnchorRange; rect: DOMRect } | null>(null);
  const [toolbarColor, setToolbarColor] = useState<AnnotationColor>("yellow");
  const [creating, setCreating] = useState(false);
  const [activeAnn, setActiveAnn] = useState<Annotation | null>(null);
  const [isClosingCard, setIsClosingCard] = useState(false);
  const currentActiveAnn = useMemo(() => {
    if (!activeAnn) return null;
    return annotations.find((a) => a.id === activeAnn.id) ?? activeAnn;
  }, [activeAnn, annotations]);
  // v0.5.0 统一助教面板：划线提问与练习辅导共用 document 会话（上下文跨讲义/练习延续）
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [assistantScene, setAssistantScene] = useState<AssistantSceneContext | null>(null);
  const [assistantLabel, setAssistantLabel] = useState("");
  const isCardOpen = (assistantOpen || !!currentActiveAnn) && !isClosingCard;
  useEffect(() => {
    markPageAssistantOpen(isCardOpen);
    return () => markPageAssistantOpen(false);
  }, [isCardOpen]);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [isClosingDrawer, setIsClosingDrawer] = useState(false);
  const [kpOpen, setKpOpen] = useState(false);
  const [isClosingKp, setIsClosingKp] = useState(false);
  const [exerciseOpen, setExerciseOpen] = useState(false);
  const [isClosingExercise, setIsClosingExercise] = useState(false);
  const [exerciseFocus, setExerciseFocus] = useState<string | null>(null);
  const [revisitFocusExerciseId, setRevisitFocusExerciseId] = useState<string | null>(null);
  const [isExerciseFullscreen, setIsExerciseFullscreen] = useState(false);
  const [reAnchoring, setReAnchoring] = useState<Annotation | null>(null);
  const [flashSection, setFlashSection] = useState<string | null>(null);
  const [regenOpen, setRegenOpen] = useState(false);
  const [regenConfirmOpen, setRegenConfirmOpen] = useState(false);
  const [regenInstruction, setRegenInstruction] = useState("");
  const [regenAutoHighlight, setRegenAutoHighlight] = useState(false);
  const [regenMsg, setRegenMsg] = useState("");
  const [reviseTarget, setReviseTarget] = useState<{ sectionId: string; raw: string } | null>(null);
  const [runningSections, setRunningSections] = useState<Record<string, boolean>>({});
  // 每个代码块各自的最近一次运行错误：共用单值会让并发运行的失败信息互相吞掉，
  // 且运行结束后 runningSection 已清空，错误将永远无法显示
  const [runErrors, setRunErrors] = useState<Record<string, string>>({});
  const [tocOpen, setTocOpen] = useState(false);
  // 待确认删除的标注（替代原生 window.confirm，与全站 ConfirmDialog 风格统一）
  const [annToDelete, setAnnToDelete] = useState<Annotation | null>(null);
  // 讲义单段修订后波及的下游练习（非空时弹一致性提醒，§11）
  const [reviseImpact, setReviseImpact] = useState<SectionPracticeImpact[] | null>(null);
  // 正文编辑（云端与桌面共用）：409 时保留编辑稿并提示，可复制草稿或手动加载最新正文
  const [editOpen, setEditOpen] = useState(false);
  const [editDraft, setEditDraft] = useState("");
  const [editBaseVersion, setEditBaseVersion] = useState(1);
  const [editErr, setEditErr] = useState("");
  const [editConflict, setEditConflict] = useState("");
  const [editReloading, setEditReloading] = useState(false);
  const saveEdit = useMutation({
    mutationFn: () => {
      const payload = { markdown: editDraft, base_revision: editBaseVersion };
      const key = editKeyKeeper.current.keyFor({ documentId, ...payload });
      return api.documents.updateContent(documentId!, payload, key);
    },
    onSuccess: (updated) => {
      queryClient.setQueryData(["doc", documentId], updated);
      queryClient.invalidateQueries({ queryKey: ["doc-anns", documentId] });
      if (courseId) {
        queryClient.invalidateQueries({ queryKey: ["course", courseId] });
      }
      queryClient.invalidateQueries({ queryKey: ["courses"] });
      editKeyKeeper.current.reset();
      setEditOpen(false);
      setEditDraft("");
      setEditErr("");
      setEditConflict("");
      showToast("✅ 正文已保存");
    },
    onError: (err) => {
      if (err instanceof ApiError && err.status === 409) {
        setEditConflict(err.message);
        setEditErr("");
      } else {
        setEditErr((err as Error).message);
        setEditConflict("");
      }
    },
  });
  const openEditContent = () => {
    if (!content) return;
    editKeyKeeper.current.reset();
    setEditDraft(content.markdown);
    setEditBaseVersion(content.document.version);
    setEditErr("");
    setEditConflict("");
    setEditOpen(true);
  };
  const copyEditDraft = async () => {
    try {
      if (!navigator.clipboard?.writeText) throw new Error("no clipboard");
      await navigator.clipboard.writeText(editDraft);
      showToast("已复制当前草稿");
    } catch {
      showToast("当前浏览器不支持快捷复制，请手动选择文本复制");
    }
  };
  const reloadLatestContent = async () => {
    if (!documentId || editReloading) return;
    setEditReloading(true);
    try {
      const latest = await api.documents.getContent(documentId);
      queryClient.setQueryData(["doc", documentId], latest);
      setEditDraft(latest.markdown);
      setEditBaseVersion(latest.document.version);
      setEditConflict("");
      setEditErr("");
      editKeyKeeper.current.reset();
      showToast("已加载最新正文，可合并草稿后重新保存");
    } catch (e) {
      setEditErr((e as Error).message);
    } finally {
      setEditReloading(false);
    }
  };
  const [sidebarOpen, setSidebarOpen] = useState(() => {
    const saved = safeStorage.get("learnflow-reader-sidebar-open");
    return saved !== null ? saved === "true" : true;
  });

  const toggleSidebar = useCallback(() => {
    setSidebarOpen((prev) => {
      const next = !prev;
      safeStorage.set("learnflow-reader-sidebar-open", String(next));
      return next;
    });
  }, []);
  const contentRef = useRef<HTMLDivElement>(null);
  // 正文滚动容器：Layout 与本页根容器均为 overflow-hidden，真正的滚动发生在内部 main 上
  const scrollRef = useRef<HTMLElement | null>(null);
  // 右侧面板 300ms 关闭动画定时器：重开/卸载时须清除，防止旧定时器关闭新面板
  const closeTimerRef = useRef<Record<string, ReturnType<typeof setTimeout>>>({});

  const execBySection = useMemo(
    () => new Map((execsQuery.data ?? []).map((e) => [e.section_id, e])),
    [execsQuery.data]
  );

  // 运行代码块（PRD §5.8）：结果由后端持久化，查询刷新后回显。
  // 运行态按 sectionId 记录：两个代码块并发时不能共用单值，
  // 否则先完成者把后者的运行态与错误提示全部清掉
  const onRunCode = async (sectionId: string, lang: string, code: string) => {
    if (!documentId || !canRun) return;
    setRunningSections((prev) => ({ ...prev, [sectionId]: true }));
    setRunErrors((prev) => ({ ...prev, [sectionId]: "" }));
    try {
      await api.executions.run({
        document_id: documentId,
        section_id: sectionId,
        language: lang,
        code,
      });
      queryClient.invalidateQueries({ queryKey: ["execs", documentId] });
    } catch (e) {
      setRunErrors((prev) => ({ ...prev, [sectionId]: (e as Error).message }));
    } finally {
      setRunningSections((prev) => {
        if (!prev[sectionId]) return prev;
        const next = { ...prev };
        delete next[sectionId];
        return next;
      });
    }
  };

  const invalidate = useCallback(() => {
    queryClient.invalidateQueries({ queryKey: ["doc-anns", documentId] });
  }, [queryClient, documentId]);

  // ===== 选区 → 工具条 =====
  const captureSelection = useCallback(() => {
    if (reAnchoring) return; // 重挂载模式有自己的处理
    const anchor = anchorFromSelection();
    if (!anchor) {
      setSelection(null);
      return;
    }
    const sel = window.getSelection();
    const rect = sel && sel.rangeCount > 0 ? sel.getRangeAt(0).getBoundingClientRect() : null;
    if (!rect || (rect.width === 0 && rect.height === 0)) {
      setSelection(null);
      return;
    }
    setSelection({ anchor, rect });
  }, [reAnchoring]);

  // ===== 右侧面板平滑关闭与调度 =====
  const clearCloseTimer = (key: string) => {
    const t = closeTimerRef.current[key];
    if (t) {
      clearTimeout(t);
      delete closeTimerRef.current[key];
    }
  };

  const closeAnnotation = useCallback(() => {
    setIsClosingCard(true);
    clearCloseTimer("card");
    closeTimerRef.current.card = setTimeout(() => {
      setActiveAnn(null);
      setAssistantOpen(false);
      setAssistantScene(null);
      setIsClosingCard(false);
    }, 300);
  }, []);

  const closeDrawer = useCallback(() => {
    setIsClosingDrawer(true);
    clearCloseTimer("drawer");
    closeTimerRef.current.drawer = setTimeout(() => {
      setDrawerOpen(false);
      setIsClosingDrawer(false);
    }, 300);
  }, []);

  const closeExercise = useCallback(() => {
    setIsClosingExercise(true);
    clearCloseTimer("exercise");
    closeTimerRef.current.exercise = setTimeout(() => {
      setExerciseOpen(false);
      setExerciseFocus(null);
      setIsClosingExercise(false);
      setIsExerciseFullscreen(false);
    }, 300);
  }, []);

  const closeKp = useCallback(() => {
    setIsClosingKp(true);
    clearCloseTimer("kp");
    closeTimerRef.current.kp = setTimeout(() => {
      setKpOpen(false);
      setIsClosingKp(false);
    }, 300);
  }, []);

  // 中窄屏(<1280px)打开右侧面板时自动收起左侧目录，避免左右双栏同时展开压挤正文
  const collapseSidebarIfNarrow = useCallback(() => {
    if (typeof window !== "undefined" && window.innerWidth < 1280) {
      setSidebarOpen(false);
    }
  }, []);

  // 互斥打开
  const openDrawer = useCallback(() => {
    if (assistantOpen || activeAnn) closeAnnotation();
    if (exerciseOpen) closeExercise();
    if (kpOpen) closeKp();
    collapseSidebarIfNarrow();
    clearCloseTimer("drawer");
    setIsClosingDrawer(false);
    setDrawerOpen(true);
  }, [assistantOpen, activeAnn, exerciseOpen, kpOpen, closeAnnotation, closeExercise, closeKp, collapseSidebarIfNarrow]);

  const openExercise = useCallback(
    (focusId?: string | null) => {
      if (assistantOpen || activeAnn) closeAnnotation();
      if (drawerOpen) closeDrawer();
      if (kpOpen) closeKp();
      collapseSidebarIfNarrow();
      clearCloseTimer("exercise");
      setIsClosingExercise(false);
      setExerciseOpen(true);
      setExerciseFocus(focusId ?? null);
    },
    [assistantOpen, activeAnn, drawerOpen, kpOpen, closeAnnotation, closeDrawer, closeKp, collapseSidebarIfNarrow]
  );

  const openKp = useCallback(() => {
    if (assistantOpen || activeAnn) closeAnnotation();
    if (drawerOpen) closeDrawer();
    if (exerciseOpen) closeExercise();
    collapseSidebarIfNarrow();
    clearCloseTimer("kp");
    setIsClosingKp(false);
    setKpOpen(true);
  }, [assistantOpen, activeAnn, drawerOpen, exerciseOpen, closeAnnotation, closeDrawer, closeExercise, collapseSidebarIfNarrow]);

  // 统一助教面板打开（划线入口 / 练习卡入口共用）：与左侧抽屉互斥，练习抽屉保持
  const openAssistantPanel = useCallback(
    (scene: AssistantSceneContext, label: string, ann?: Annotation | null) => {
      if (drawerOpen) closeDrawer();
      if (kpOpen) closeKp();
      collapseSidebarIfNarrow();
      clearCloseTimer("card");
      setIsClosingCard(false);
      setActiveAnn(ann ?? null);
      setAssistantScene(scene);
      setAssistantLabel(label);
      setAssistantOpen(true);
    },
    [drawerOpen, kpOpen, closeDrawer, closeKp, collapseSidebarIfNarrow]
  );

  // 练习卡等子组件经上下文唤起：练习抽屉保持打开，助教面板浮于其上
  const openAssistantFromChild = useCallback(
    (scene: AssistantSceneContext, label: string) => {
      collapseSidebarIfNarrow();
      clearCloseTimer("card");
      setIsClosingCard(false);
      setActiveAnn(null);
      setAssistantScene(scene);
      setAssistantLabel(label);
      setAssistantOpen(true);
    },
    [collapseSidebarIfNarrow]
  );

  // Rules of Hooks：必须位于所有条件 return 之前（首个 hook 数须与数据到达后的完整渲染一致），
  // 否则首屏 isLoading 早退分支会触发「Rendered more hooks」整页崩溃（v0.5.1 体检 P0）
  const assistantApi = useMemo(
    () => ({ openAssistant: openAssistantFromChild }),
    [openAssistantFromChild]
  );

  const isRightPanelOpen = Boolean(
    isCardOpen ||
      (drawerOpen && !isClosingDrawer) ||
      (exerciseOpen && !isClosingExercise) ||
      (kpOpen && !isClosingKp)
  );

  useEffect(() => {
    let selTimer: ReturnType<typeof setTimeout> | null = null;
    const onMouseUp = (e: Event) => {
      // 点击划选悬浮工具条内部（如切到「批注」输入框）时保留工具条，不被清空选区误卸载
      const target = e.target as HTMLElement | null;
      if (target?.closest?.('[data-selection-toolbar="true"]')) return;
      if (selTimer) clearTimeout(selTimer);
      selTimer = setTimeout(captureSelection, 0);
    };
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "b") {
        if (e.repeat) return;
        const target = e.target as HTMLElement | null;
        if (
          target &&
          (target.tagName === "INPUT" ||
            target.tagName === "TEXTAREA" ||
            target.tagName === "SELECT" ||
            target.isContentEditable)
        ) {
          return;
        }
        e.preventDefault();
        toggleSidebar();
        return;
      }
      if (e.key === "Escape") {
        // 输入法合成态的 Esc 是取消候选词，不触发阅读页各级面板关闭（体检 P2）
        if (e.isComposing || e.keyCode === 229) return;
        if (tocOpen) {
          setTocOpen(false);
          return;
        }
        setSelection(null);
        setReAnchoring(null);
        if (activeAnn || assistantOpen) closeAnnotation();
        if (drawerOpen) closeDrawer();
        if (exerciseOpen) {
          // 全屏时 Esc 仅退出全屏（与 ExerciseDrawer 语义一致），非全屏才关闭抽屉
          if (isExerciseFullscreen) setIsExerciseFullscreen(false);
          else closeExercise();
        }
        if (kpOpen) closeKp();
      }
    };
    // 触屏：长按选择后 touchend 捕获选区（PRD §5.9 平板适配）
    document.addEventListener("mouseup", onMouseUp);
    document.addEventListener("touchend", onMouseUp);
    document.addEventListener("keydown", onKey);
    return () => {
      if (selTimer) clearTimeout(selTimer);
      document.removeEventListener("mouseup", onMouseUp);
      document.removeEventListener("touchend", onMouseUp);
      document.removeEventListener("keydown", onKey);
    };
  }, [
    captureSelection,
    activeAnn,
    assistantOpen,
    drawerOpen,
    exerciseOpen,
    isExerciseFullscreen,
    kpOpen,
    closeAnnotation,
    closeDrawer,
    closeExercise,
    closeKp,
    toggleSidebar,
  ]);

  const createAnnotation = useMutation({
    mutationFn: async (openCard: boolean) => {
      if (!selection || !documentId) return null;
      const anchor = selection.anchor;
      const payload = { ...anchor, color: toolbarColor };
      const key = createAnnKeyKeeper.current.keyFor({ documentId, ...payload });
      const res = await api.annotations.create(documentId, payload, key);
      return { res, openCard, anchor };
    },
    onSuccess: (data) => {
      if (!data) return;
      createAnnKeyKeeper.current.reset();
      window.getSelection()?.removeAllRanges();
      setSelection(null);
      invalidate();
      if (data.openCard) {
        openAssistantPanel(
          {
            kind: "reading",
            document_id: documentId ?? undefined,
            section_id: data.anchor.section_id,
            selected_text: data.anchor.exact,
            annotation_id: data.res.annotation.id,
          },
          "📖 划线提问",
          data.res.annotation
        );
      }
    },
    onError: (e) => showToast(`❌ ${(e as Error).message}`),
  });

  const handleAdoptHighlight = async (item: CompareHighlightItem) => {
    if (!documentId) return;
    const payload = {
      section_id: item.section_id,
      exact: item.exact,
      prefix: item.prefix,
      suffix: item.suffix,
      start_offset: item.start_offset,
      end_offset: item.end_offset,
      color: item.color || "yellow",
    };
    const key = createAnnKeyKeeper.current.keyFor({ documentId, ...payload });
    await api.annotations.create(documentId, payload, key);
    createAnnKeyKeeper.current.reset();
    await invalidate();
    queryClient.invalidateQueries({ queryKey: ["compare-highlights", documentId] });
  };

  const handleCreateNote = async (noteText: string) => {
    if (!selection || !documentId) return;
    try {
      setCreating(true);
      const payload = {
        ...selection.anchor,
        color: toolbarColor,
        note: noteText,
      };
      const key = createAnnKeyKeeper.current.keyFor({ documentId, ...payload });
      await api.annotations.create(documentId, payload, key);
      createAnnKeyKeeper.current.reset();
      window.getSelection()?.removeAllRanges();
      setSelection(null);
      await invalidate();
    } catch (e) {
      showToast(`❌ ${(e as Error).message}`);
    } finally {
      setCreating(false);
    }
  };

  // ===== 卡片与定位 =====
  const openAnnotation = async (a: Annotation) => {
    if (exerciseOpen) closeExercise();
    openAssistantPanel(
      {
        kind: "reading",
        document_id: documentId ?? undefined,
        section_id: a.section_id,
        selected_text: a.exact,
        annotation_id: a.id,
      },
      "📖 划线提问",
      a
    );
  };

  const jumpTo = (sectionId: string, annId?: string) => {
    const el = document.querySelector(`[data-section-id="${sectionId}"]`);
    if (el) {
      if (scrollRef.current) scrollRef.current.dataset.userScrolled = "1";
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      setFlashSection(sectionId);
      setTimeout(() => setFlashSection(null), 1600);
    }
    // annId 的闪示高亮由 BlockView 的 activeAnnId 处理（调用方会另行打开标注）
    void annId;
  };

  // URL ?section= 定位（知识点浮层跳转入口）
  useEffect(() => {
    const target = searchParams.get("section");
    if (!target || !content) return;
    const t = setTimeout(() => jumpTo(target), 400);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [content, searchParams]);

  // URL ?revisit=<exerciseId> 定位（首页「今天」复做入口，v0.6.4 §5.6.1）
  useEffect(() => {
    const target = searchParams.get("revisit");
    if (!target) return;
    setRevisitFocusExerciseId(target);
    // 等章节内容加载完成再打开抽屉：章节切换重置 effect 会在 content 到达时关闭抽屉
    if (!content) return;
    const t = setTimeout(() => openExercise(null), 300);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams, content]);

  // ===== 重新挂载（orphan → 重新划选，PRD §9.3） =====
  useEffect(() => {
    if (!reAnchoring) return;
    const onMouseUp = () => {
      setTimeout(() => {
        const anchor = anchorFromSelection();
        if (!anchor) return;
        const key = updateAnnKeyKeeper.current.keyFor({ id: reAnchoring.id, anchor });
        api.annotations
          .update(reAnchoring.id, { anchor }, key)
          .then(() => {
            updateAnnKeyKeeper.current.reset();
            setReAnchoring(null);
            window.getSelection()?.removeAllRanges();
            invalidate();
          })
          .catch((e) => showToast(`❌ ${(e as Error).message}`));
      }, 0);
    };
    document.addEventListener("mouseup", onMouseUp);
    return () => document.removeEventListener("mouseup", onMouseUp);
  }, [reAnchoring, invalidate]);

  // ===== 阅读进度记忆（滚动容器为内部 main，window.scrollY 恒为 0） =====
  // 存相对比例而非像素：字号 13–24px 可调 + 异步布局（Shiki/执行结果面板晚到）
  // 会让同一像素落在不同相对位置；比例在恢复后再补偿一次以覆盖晚到的布局变化
  useEffect(() => {
    if (!documentId || !content) return;
    const el = scrollRef.current;
    if (!el) return;
    const hasExplicitTarget = Boolean(searchParams.get("section") || searchParams.get("revisit"));
    const applyRatio = (ratio: number) => {
      const scrollable = el.scrollHeight - el.clientHeight;
      if (scrollable > 0) el.scrollTop = Math.round(ratio * scrollable);
    };
    if (hasExplicitTarget) {
      // 显式深链跳转（搜索定位小节 / 首页复做入口）：标记用户已接管滚动，跳过旧阅读进度恢复
      el.dataset.userScrolled = "1";
    } else {
      try {
        const saved = JSON.parse(localStorage.getItem(`reading-progress-${documentId}`) || "null");
        if (saved && typeof saved === "object" && typeof saved.ratio === "number") {
          applyRatio(saved.ratio);
        } else if (saved && typeof saved === "number") {
          el.scrollTop = saved; // 旧版本存的像素值
        }
      } catch {
        /* 损坏的进度记录忽略 */
      }
    }
    // 滚动进度写 localStorage 节流：300ms 尾沿合并写（滚动事件高频，逐事件同步写会卡顿）；
    // 卸载/换章时冲刷一次最终位置。键名与数据结构与旧版一致
    let progressTimer: ReturnType<typeof setTimeout> | null = null;
    let pendingProgress: { ratio: number; top: number } | null = null;
    const flushProgress = () => {
      progressTimer = null;
      if (pendingProgress) {
        safeStorage.set(
          `reading-progress-${documentId}`,
          JSON.stringify(pendingProgress)
        );
        pendingProgress = null;
      }
    };
    const onScroll = () => {
      const scrollable = el.scrollHeight - el.clientHeight;
      const ratio = scrollable > 0 ? el.scrollTop / scrollable : 0;
      pendingProgress = { ratio: Math.min(1, Math.max(0, ratio)), top: el.scrollTop };
      if (progressTimer == null) progressTimer = setTimeout(flushProgress, 300);
    };
    el.addEventListener("scroll", onScroll, { passive: true });
    // 晚到的布局变化（Shiki 高亮/运行结果/图片）会把已恢复位置推走：延迟补偿两次；
    // 用户已主动滚动（滚轮/触摸）或显式深链跳转后不再干预
    const reapply = () => {
      if (el.dataset.userScrolled) return;
      try {
        const saved = JSON.parse(localStorage.getItem(`reading-progress-${documentId}`) || "null");
        if (saved?.ratio != null) applyRatio(saved.ratio);
      } catch {}
    };
    const t1 = hasExplicitTarget ? null : setTimeout(reapply, 400);
    const t2 = hasExplicitTarget ? null : setTimeout(reapply, 1200);
    const markUser = () => {
      el.dataset.userScrolled = "1";
    };
    el.addEventListener("wheel", markUser, { once: true, passive: true });
    el.addEventListener("touchstart", markUser, { once: true, passive: true });
    return () => {
      el.removeEventListener("scroll", onScroll);
      // 冲刷未落盘的最终滚动位置（换章/卸载都不丢）
      if (progressTimer != null) clearTimeout(progressTimer);
      flushProgress();
      if (t1 != null) clearTimeout(t1);
      if (t2 != null) clearTimeout(t2);
      delete el.dataset.userScrolled;
    };
  }, [documentId, content, searchParams]);

  // ===== 切换章节时重置章节级 UI 状态，防止上一章的抽屉/卡片/错误提示残留 =====
  useEffect(() => {
    setActiveAnn(null);
    setAssistantOpen(false);
    setAssistantScene(null);
    setSelection(null);
    setDrawerOpen(false);
    setIsClosingDrawer(false);
    setKpOpen(false);
    setIsClosingKp(false);
    setExerciseOpen(false);
    setIsClosingExercise(false);
    setExerciseFocus(null);
    setIsExerciseFullscreen(false);
    setReAnchoring(null);
    setRegenMsg("");
    setRunErrors({});
    setRunningSections({});
    // 修订弹窗带着上一章的 sectionId/raw 跨章存活会提交必失败；进度订阅闭包里
    // 的 documentId 是旧章，不中断会误清新章的 regenMsg
    setReviseTarget(null);
    progressAbortRef.current?.abort();
    if (progressTimerRef.current) clearTimeout(progressTimerRef.current);
    setTocOpen(false);
    setRegenOpen(false);
    setRegenConfirmOpen(false);
    setRegenInstruction("");
    setEditOpen(false);
    setEditDraft("");
    setEditErr("");
    setEditConflict("");
    editKeyKeeper.current.reset();
    for (const key of Object.keys(closeTimerRef.current)) {
      clearTimeout(closeTimerRef.current[key]);
      delete closeTimerRef.current[key];
    }
  }, [documentId]);

  // ===== 重新生成本章 =====
  const progressAbortRef = useRef<AbortController | null>(null);
  // 卸载时中断章节生成进度订阅与重连定时器
  useEffect(() => {
    return () => {
      if (progressTimerRef.current) clearTimeout(progressTimerRef.current);
      progressAbortRef.current?.abort();
    };
  }, []);

  const regenerate = useMutation({
    mutationFn: (confirmRetry: boolean) => {
      const payload = {
        documentId,
        instruction: regenInstruction.trim() || undefined,
        autoHighlight: regenAutoHighlight,
        confirmRetry,
      };
      const key = regenKeyKeeper.current.keyFor(payload);
      return api.documents.regenerate(
        documentId!,
        regenInstruction.trim() || undefined,
        regenAutoHighlight,
        {
          ...(confirmRetry ? { confirm_retry: true } : {}),
          requestKey: key,
        }
      );
    },
    onSuccess: () => {
      regenKeyKeeper.current.reset();
      setRegenOpen(false);
      setRegenConfirmOpen(false);
      setRegenMsg("重新生成中…");
      queryClient.invalidateQueries({ queryKey: ["course-task", courseId] });
      progressAbortRef.current?.abort();
      if (progressTimerRef.current) clearTimeout(progressTimerRef.current);
      let disposed = false;
      let terminal = false;
      const refresh = () => {
        queryClient.invalidateQueries({ queryKey: ["doc", documentId] });
        invalidate();
        queryClient.invalidateQueries({ queryKey: ["doc-kps", documentId] });
        queryClient.invalidateQueries({ queryKey: ["course-task", courseId] });
        queryClient.invalidateQueries({ queryKey: ["course", courseId] });
        queryClient.invalidateQueries({ queryKey: ["courses"] });
      };
      const connect = () => {
        if (disposed || terminal) return;
        const ac = new AbortController();
        progressAbortRef.current = ac;
        subscribeSSE<ProgressSSEEvent>(
          `/courses/${courseId}/progress`,
          (ev) => {
            if (disposed || terminal) return;
            if (ev.type === "snapshot" && ev.documents) {
              const current = ev.documents.find((d) => d.document_id === documentId);
              if (current?.status === "done") {
                terminal = true;
                setRegenMsg("");
                refresh();
                ac.abort();
              } else if (current?.status === "failed") {
                terminal = true;
                setRegenMsg(`重新生成失败：${current.error ?? "未知错误"}`);
                refresh();
                ac.abort();
              }
              return;
            }
            // 只响应当前章节的事件，其他章节的重生成进度不干扰本页提示
            if (ev.document_id && ev.document_id !== documentId) return;
            if (ev.type === "chapter_done") {
              terminal = true;
              setRegenMsg("");
              refresh();
              ac.abort();
            } else if (ev.type === "chapter_failed") {
              terminal = true;
              setRegenMsg(`重新生成失败：${ev.error ?? "未知错误"}`);
              refresh();
              ac.abort();
            } else if (ev.type === "task_interrupted" || ev.type === "task_cancelled") {
              terminal = true;
              setRegenMsg("生成被中断，模型调用结果未知，可能已产生额外费用；请确认后重试。");
              refresh();
              ac.abort();
            } else if (ev.type === "course_done") {
              terminal = true;
              refresh();
              setRegenMsg("");
              ac.abort();
            }
          },
          ac.signal
        )
          .then(() => {
            if (disposed || terminal || ac.signal.aborted) return;
            progressTimerRef.current = setTimeout(connect, 1200);
          })
          .catch(() => {
            if (disposed || ac.signal.aborted) return;
            // 断流兜底：进度事件可能半途丢失，刷新正文并重连获取最新快照
            refresh();
            progressTimerRef.current = setTimeout(connect, 1500);
          });
      };
      connect();
      // 组件卸载或切章时通过 progressAbortRef + timer 清理
    },
    onError: (e, confirmRetry) => {
      if (
        !confirmRetry &&
        e instanceof ApiError &&
        e.status === 409 &&
        (e.data as { code?: string } | undefined)?.code === "CONFIRM_RETRY_REQUIRED"
      ) {
        setRegenConfirmOpen(true);
        return;
      }
      showToast(`❌ ${(e as Error).message}`);
    },
  });

  if (contentQuery.isLoading) {
    return (
      <div className="flex justify-center py-24">
        <Spinner className="h-6 w-6" />
      </div>
    );
  }
  if (contentQuery.error || !content) {
    return (
      <div className="p-10 text-center text-sm text-gray-500 dark:text-gray-400">
        {contentQuery.error ? contentQuery.error.message : "文档不存在"}
        <div className="mt-3">
          <Link to="/" className="text-brand-600 underline">
            返回首页
          </Link>
        </div>
      </div>
    );
  }

  const doc = content.document;
  const docs = courseQuery.data?.documents ?? [];
  const idx = docs.findIndex((d) => d.document_id === doc.id);
  const prevDoc = idx > 0 ? docs[idx - 1] : null;
  const nextDoc = idx >= 0 && idx < docs.length - 1 ? docs[idx + 1] : null;
  const activeKps = kpsQuery.data ?? [];
  const orphanCount = annotations.filter((a) => a.status === "orphan").length;

  return (
    <ReaderAssistantContext.Provider value={assistantApi}>
    <div
      className="flex h-full w-full bg-white dark:bg-gray-900 overflow-hidden"
      style={{
        ...hlColorVars(hlColors),
        "--course-font-size": `${courseFontSize}px`,
      } as React.CSSProperties}
    >
      {/* 目录：桌面左侧栏；固定不随文章滑动，支持丝滑折叠展开 */}
      <aside
        className={`hidden h-full w-72 shrink-0 flex-col border-r border-gray-100 dark:border-gray-800 bg-gray-50/80 dark:bg-gray-800/40 md:flex transition-all duration-300 ease-in-out ${
          // invisible 使子树退出 Tab 序与无障碍树：仅 opacity+pointer-events 会让隐形按钮仍可被键盘聚焦（v0.5.3 体检 P3，对齐 Layout 范式）
          sidebarOpen ? "ml-0 opacity-100 pointer-events-auto" : "-ml-72 invisible opacity-0 pointer-events-none border-r-0"
        }`}
        aria-hidden={!sidebarOpen}
      >
        {/* 顶部：返回首页、课程名、折叠按钮 */}
        <div className="border-b border-gray-200/60 dark:border-gray-700/60 p-4">
          <div className="mb-2 flex items-center justify-between">
            <Link
              to="/"
              className="inline-flex items-center gap-1 text-xs font-medium text-gray-500 hover:text-brand-600 dark:text-gray-400 dark:hover:text-brand-400 transition"
              title="返回应用首页"
            >
              <span>←</span>
              <span>返回首页</span>
            </Link>
            <div className="flex items-center gap-1.5">
              {courseId && (
                <Link
                  to={`/courses/${courseId}`}
                  className="text-xs text-gray-400 hover:text-brand-600 dark:hover:text-brand-400 transition mr-1"
                  title="课程详情与设置"
                >
                  课程详情
                </Link>
              )}
              <button
                type="button"
                onClick={toggleSidebar}
                className="flex h-6 w-6 items-center justify-center rounded text-xs text-gray-400 hover:bg-gray-200/60 dark:hover:bg-gray-700/60 hover:text-gray-600 dark:hover:text-gray-200 transition"
                title="折叠目录 (Ctrl+B)"
                aria-label="折叠目录"
              >
                ◀
              </button>
            </div>
          </div>
          <div className="truncate text-sm font-bold text-gray-900 dark:text-gray-100" title={courseQuery.data?.title}>
            {courseQuery.data?.title ?? "课程"}
          </div>
        </div>

        {/* 目录树：全课程章节 + 当前章小节（独立上下滚动） */}
        <div className="flex-1 overflow-y-auto px-2 py-3">
          <TocSidebar
            items={tocItems}
            chapters={docs}
            currentDocId={doc.id}
            onJump={(sid) => jumpTo(sid)}
            onSelectChapter={(docId) => navigate(`/read/${docId}`)}
          />
        </div>

        {/* 底部：进度与深浅色模式切换 */}
        <div className="border-t border-gray-200/60 dark:border-gray-700/60 p-3">
          <div className="flex items-center justify-between text-xs text-gray-500 dark:text-gray-400">
            <span>
              {docs.length > 0 ? `第 ${idx + 1} / ${docs.length} 章` : ""}
            </span>
            <button
              onClick={toggleTheme}
              className="flex items-center gap-1 rounded-md px-2 py-1 hover:bg-gray-200/60 dark:hover:bg-gray-700/60 transition"
              title="切换深浅色主题"
            >
              <span>{theme === "dark" ? "☀️" : "🌙"}</span>
              <span>{theme === "dark" ? "浅色" : "深色"}</span>
            </button>
          </div>
        </div>
      </aside>

      {/* 正文主区域：独立纵向滚动，仅宽屏(xl+)右侧面板打开时向左避让（闯关抽屉 500px，其余 420px），窄屏浮层覆盖不压碎正文与工具栏 */}
      <main
        ref={scrollRef}
        className={`flex-1 h-full overflow-y-auto min-w-0 transition-all duration-300 ease-out ${
          isExerciseFullscreen
            ? "mr-0"
            : exerciseOpen && !isClosingExercise
              ? "xl:mr-[500px]"
              : isRightPanelOpen
                ? "xl:mr-[420px]"
                : "mr-0"
        }`}
      >
        {/* 吸顶工具栏：全宽置顶于 main 内，避免受 max-w-3xl 限制导致 1280/1440px 下换行 */}
        <div className="sticky top-0 z-20 flex flex-wrap items-center justify-between gap-x-2 gap-y-1.5 border-b border-gray-100 dark:border-gray-800 bg-white/95 dark:bg-gray-900/90 px-4 py-2.5 backdrop-blur md:px-8">
          <div className="flex flex-wrap items-center gap-1 shrink-0">
            <Button
              variant="ghost"
              className="text-xs whitespace-nowrap shrink-0 md:hidden"
              onClick={() => setTocOpen(true)}
            >
              ☰ 目录
            </Button>
            <Button
              variant="ghost"
              className="hidden text-xs whitespace-nowrap shrink-0 md:inline-flex items-center gap-1"
              onClick={toggleSidebar}
              title={sidebarOpen ? "折叠目录 (Ctrl+B)" : "展开目录 (Ctrl+B)"}
            >
              <span>{sidebarOpen ? "◀" : "▶"}</span>
              <span>{sidebarOpen ? "折叠目录" : "展开目录"}</span>
            </Button>
            <Button
              variant="ghost"
              className="hidden text-xs whitespace-nowrap shrink-0 sm:inline-flex"
              disabled={!prevDoc}
              onClick={() => prevDoc && navigate(`/read/${prevDoc.document_id}`)}
            >
              ← 上一章
            </Button>
            <Button
              variant="ghost"
              className="hidden text-xs whitespace-nowrap shrink-0 sm:inline-flex"
              disabled={!nextDoc}
              onClick={() => nextDoc && navigate(`/read/${nextDoc.document_id}`)}
            >
              下一章 →
            </Button>
          </div>
          <div className="flex flex-wrap items-center gap-1">
            <Button
              variant="ghost"
              className={`text-xs whitespace-nowrap shrink-0 transition-colors ${
                kpOpen && !isClosingKp
                  ? "bg-brand-50 text-brand-700 dark:bg-brand-950/40 dark:text-brand-300 font-semibold"
                  : ""
              }`}
              onClick={() => (kpOpen ? closeKp() : openKp())}
            >
              💡 知识点 {activeKps.length > 0 && activeKps.length}
            </Button>
            <Button
              variant="ghost"
              className={`text-xs whitespace-nowrap shrink-0 transition-colors ${
                exerciseOpen && !isClosingExercise
                  ? "bg-brand-50 text-brand-700 dark:bg-brand-950/40 dark:text-brand-300 font-semibold"
                  : ""
              }`}
              onClick={() => (exerciseOpen ? closeExercise() : openExercise(null))}
            >
              🎮 闯关 {(exercisesQuery.data?.length ?? 0) > 0 && exercisesQuery.data!.length}
            </Button>
            <Button
              variant="ghost"
              className="text-xs whitespace-nowrap shrink-0"
              onClick={openEditContent}
              title="编辑本章 Markdown 正文（保存时校验版本）"
            >
              ✏️ 编辑正文
            </Button>
            <Button
              variant="ghost"
              className={`text-xs whitespace-nowrap shrink-0 transition-colors ${
                drawerOpen && !isClosingDrawer
                  ? "bg-brand-50 text-brand-700 dark:bg-brand-950/40 dark:text-brand-300 font-semibold"
                  : ""
              }`}
              onClick={() => (drawerOpen ? closeDrawer() : openDrawer())}
            >
              🖍 标注 {annotations.length > 0 && annotations.length}
            </Button>
            {/* ADHD 辅助阅读模式快捷切换按钮 */}
            <button
              type="button"
              disabled={!prefsLoaded}
              onClick={() => {
                const next = adhdMode === "off" ? "a" : adhdMode === "a" ? "b" : "off";
                setAdhdMode(next);
              }}
              className={`inline-flex items-center gap-1 whitespace-nowrap shrink-0 rounded-lg border px-2.5 py-1 text-xs font-medium transition disabled:opacity-50 ${
                adhdMode === "a"
                  ? "border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-300"
                  : adhdMode === "b"
                  ? "border-indigo-300 bg-indigo-50 text-indigo-800 dark:border-indigo-700 dark:bg-indigo-950/40 dark:text-indigo-300"
                  : "border-gray-200 dark:border-gray-700 bg-transparent text-gray-500 dark:text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-800"
              }`}
              title={`当前 ADHD 模式：${adhdMode === "off" ? "关闭" : adhdMode === "a" ? "A（交替底色）" : "B（悬停高亮）"}，点击快捷切换`}
            >
              <span>🧠 ADHD:</span>
              <span className="font-bold">
                {adhdMode === "off" ? "关" : adhdMode === "a" ? "A" : "B"}
              </span>
            </button>
            {/* 字号调节组件 */}
            <div className="shrink-0">
              <FontSizeControl
                value={courseFontSize}
                onChange={setCourseFontSize}
                defaultValue={16}
                label="字号"
              />
            </div>
            {doc.source === "imported" ? (
              <span className="whitespace-nowrap shrink-0 rounded-full bg-blue-100 px-2.5 py-1 text-xs text-blue-700 dark:bg-blue-950/60 dark:text-blue-300">
                导入 · 原文保留
              </span>
            ) : (
              <Button variant="ghost" className="text-xs whitespace-nowrap shrink-0" onClick={() => setRegenOpen(true)}>
                ♻️ 重新生成本章
              </Button>
            )}
          </div>
        </div>

        <div className="relative mx-auto w-full max-w-3xl px-4 py-6 md:px-10">

        {regenMsg && (
          <div className="mb-4 flex items-center gap-2 rounded-lg bg-blue-50 px-4 py-2 text-sm text-blue-700">
            {regenMsg.includes("失败") ? "❌" : <Spinner className="h-4 w-4" />} {regenMsg}
          </div>
        )}

        {/* 重新挂载模式提示条 */}
        {reAnchoring && (
          <div className="sticky top-14 z-20 mb-4 rounded-lg border border-amber-200 bg-amber-50 dark:bg-amber-900/30 px-4 py-2 text-sm text-amber-800 dark:text-amber-300">
            正在重新挂载标注「{reAnchoring.exact.slice(0, 24)}…」，请在正文中重新划选该内容，
            <button className="ml-1 underline" onClick={() => setReAnchoring(null)}>
              取消（Esc）
            </button>
          </div>
        )}

        {/* 章首精力与耗时预估 */}
        <div className="mb-6 flex flex-wrap items-center gap-2 rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50/70 dark:bg-gray-800/40 px-3.5 py-2 text-xs text-gray-500 dark:text-gray-400">
          <span className="inline-flex items-center gap-1 font-medium text-gray-700 dark:text-gray-300">
            <span>⏱</span> 预计阅读 ~{readMinutes} 分钟
          </span>
          <span>·</span>
          <span className="inline-flex items-center gap-1 font-medium text-gray-700 dark:text-gray-300">
            <span>🎮</span> 关卡 {exercises.length} 关{exerciseMinutes > 0 ? ` (约 ${exerciseMinutes} 分钟)` : ""}
          </span>
          <span>·</span>
          <span className="inline-flex items-center gap-1 font-medium text-gray-700 dark:text-gray-300">
            <span>🎯</span> 核心知识点 {activeKps.length} 项
          </span>
          {doc.summary && (
            <span className="hidden sm:inline text-gray-400 dark:text-gray-500 truncate max-w-xs ml-auto" title={doc.summary}>
              {doc.summary}
            </span>
          )}
        </div>

        {/* 文档块 */}
        <div
          ref={contentRef}
          className="pb-24 reader-content-root"
          style={{
            ...hlColorVars(hlColors),
            "--course-font-size": `${courseFontSize}px`,
          } as React.CSSProperties}
        >
          {parsed.map((b, i) => {
            const sid = sectionIdOf(i);
            return (
              <ErrorBoundary key={`${i}-${sid ?? "none"}`} compact>
                <BlockView
                  block={b}
                  sectionId={sid}
                  annotations={sid ? annsBySection.get(sid) ?? [] : []}
                  activeAnnId={activeAnn?.id ?? null}
                  onOpenAnnotation={(a) => openAnnotation(a)}
                  flashSectionId={flashSection}
                  execution={sid ? execBySection.get(sid) ?? null : null}
                  running={Boolean(sid && runningSections[sid])}
                  runError={(sid && runErrors[sid]) || ""}
                  onRun={onRunCode}
                  adhdMode={adhdMode}
                  pIndex={paragraphIndices[i]}
                  interactive={canRun}
                  canPlot={true}
                  onReviseSection={
                    doc.source === "imported"
                      ? undefined
                      : (sid, raw) => setReviseTarget({ sectionId: sid, raw })
                  }
                />
              </ErrorBoundary>
            );
          })}

          {/* 章末自主重点对比自测（桌面与云端共用云端生成模型 highlights） */}
          {documentId && (
            <ChapterHighlightCompare
              documentId={documentId}
              userAnnotationCount={annotations.length}
              onAdoptHighlight={handleAdoptHighlight}
              onJumpToSection={jumpTo}
            />
          )}

          {/* 章末学习达成与结构复盘卡片（桌面与云端均展示） */}
          <ChapterSummaryCard
            chapterIndex={doc.chapter_index}
            chapterTitle={doc.title}
            activeKps={activeKps}
            exercises={exercises}
            annotationsCount={annotations.length}
            nextChapter={nextDoc ? { chapter_index: nextDoc.chapter_index, title: nextDoc.title, document_id: nextDoc.document_id } : null}
            onNextChapter={() => nextDoc && navigate(`/read/${nextDoc.document_id}`)}
            onGoHome={() => navigate("/")}
          />

          {/* 底部章节翻页导航 */}
          <div className="mt-8 mb-16 pt-6 border-t border-gray-200 dark:border-gray-800 flex items-center justify-between">
            <Button
              variant="secondary"
              className="text-xs"
              disabled={!prevDoc}
              onClick={() => prevDoc && navigate(`/read/${prevDoc.document_id}`)}
            >
              ← 上一章
            </Button>
            <span className="text-xs text-gray-400 dark:text-gray-500">
              第 {doc.chapter_index} 章 / 共 {docs.length} 章
            </span>
            <Button
              variant="secondary"
              className="text-xs"
              disabled={!nextDoc}
              onClick={() => nextDoc && navigate(`/read/${nextDoc.document_id}`)}
            >
              下一章 →
            </Button>
          </div>
        </div>

      </div>
      </main>

      {/* 小屏目录浮层（带进出场动画） */}
      <SlideInDrawer open={tocOpen} onClose={() => setTocOpen(false)} widthClass="w-72">
        <div className="flex items-center justify-between border-b border-gray-100 dark:border-gray-800 p-4">
          <span className="truncate text-sm font-bold text-gray-900 dark:text-gray-100">
            {courseQuery.data?.title ?? doc.title}
          </span>
          <button className="text-gray-400 dark:text-gray-500" onClick={() => setTocOpen(false)}>
            ✕
          </button>
        </div>
        <div className="flex-1 overflow-y-auto p-2">
          <TocSidebar
            items={tocItems}
            chapters={docs}
            currentDocId={doc.id}
            onJump={(sid) => {
              jumpTo(sid);
              setTocOpen(false);
            }}
            onSelectChapter={(docId) => {
              navigate(`/read/${docId}`);
              setTocOpen(false);
            }}
          />
        </div>
      </SlideInDrawer>

      {/* 知识点抽屉：统一右侧 420px 滑入动效与正文平移避让 */}
      {kpOpen && (
        <div
          className={`fixed right-0 top-0 z-40 flex h-full w-full flex-col border-l border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 shadow-2xl sm:w-[420px] transition-transform duration-300 ease-out transform drawer-content-root ${
            !isClosingKp ? "translate-x-0" : "translate-x-full"
          }`}
          style={{
            "--course-font-size": `${courseFontSize}px`,
          } as React.CSSProperties}
        >
          <div className="flex items-center justify-between border-b border-gray-100 dark:border-gray-800 px-4 py-3 shrink-0">
            <div className="flex items-center gap-2">
              <span className="drawer-title font-semibold text-gray-900 dark:text-gray-100">💡 本章知识点</span>
              <span className="rounded-full bg-gray-100 dark:bg-gray-800 px-2 py-0.5 text-[0.8em] text-gray-500 dark:text-gray-400">
                {activeKps.length}
              </span>
            </div>
            <button
              className="text-gray-400 dark:text-gray-500 hover:text-gray-600 dark:hover:text-gray-300"
              onClick={closeKp}
              title="关闭"
            >
              ✕
            </button>
          </div>
          {activeKps.length === 0 ? (
            <p className="py-12 text-center text-[0.88em] text-gray-400 dark:text-gray-500">（本章暂无拆解出的知识点）</p>
          ) : (
            <div className="flex-1 space-y-3 overflow-y-auto p-4">
              {activeKps.map((kp) => (
                <div
                  key={kp.id}
                  className="rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800/40 p-3.5 shadow-sm hover:border-gray-300 dark:hover:border-gray-600 transition-colors"
                >
                  <div className="flex items-center justify-between">
                    <div className="drawer-item-title font-semibold text-gray-800 dark:text-gray-200">{kp.title}</div>
                    <Button
                      variant="ghost"
                      className="drawer-btn text-brand-600 dark:text-brand-400 hover:text-brand-700 !px-2 !py-0.5 text-xs"
                      onClick={() => {
                        closeKp();
                        openExercise(kp.id);
                      }}
                    >
                      🎮 关联闯关
                    </Button>
                  </div>
                  <p className="mt-1.5 drawer-item-sub text-gray-600 dark:text-gray-400 leading-relaxed">{kp.summary}</p>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* 练习抽屉 */}
      {exerciseOpen && (
        <ExerciseDrawer
          documentId={doc.id}
          course={courseQuery.data}
          kps={activeKps}
          exercises={exercisesQuery.data ?? []}
          focusKpId={exerciseFocus}
          focusExerciseId={revisitFocusExerciseId}
          closing={isClosingExercise}
          onClose={closeExercise}
          fontSize={courseFontSize}
          onFontSizeChange={setCourseFontSize}
          onFullscreenChange={setIsExerciseFullscreen}
        />
      )}

      {/* 划线工具条 */}
      {selection && !activeAnn && (
        <SelectionToolbar
          anchor={selection.anchor}
          rect={{ top: selection.rect.top, left: selection.rect.left, width: selection.rect.width }}
          color={toolbarColor}
          busy={creating || createAnnotation.isPending}
          onColorChange={setToolbarColor}
          onAsk={() => createAnnotation.mutate(true)}
          onHighlight={() => createAnnotation.mutate(false)}
          onNote={handleCreateNote}
          onDismiss={() => setSelection(null)}
          allowAsk
        />
      )}

      {/* 标注抽屉 */}
      {drawerOpen && (
        <AnnotationsDrawer
          annotations={annotations}
          activeAnnId={activeAnn?.id ?? null}
          reAnchoring={reAnchoring}
          closing={isClosingDrawer}
          onExportNotes={() => courseId && api.courses.exportNotesMd(courseId).catch((e) => showToast(`❌ ${e.message}`))}
          onOpen={(a) => {
            closeDrawer();
            openAnnotation(a);
            jumpTo(a.section_id, a.id);
          }}
          onStartReAnchor={setReAnchoring}
          onDelete={(a) => setAnnToDelete(a)}
          onClose={closeDrawer}
          fontSize={courseFontSize}
        />
      )}

      {/* 重新生成对话框（桌面与云端共用，云端确认后写模型 attempt 与任务） */}
      <Modal open={regenOpen} onClose={() => setRegenOpen(false)} title="重新生成本章">
        <p className="text-sm text-gray-600 dark:text-gray-400">
          将重新生成本章内容（当前版本会保留为历史快照，标注会尽力保留锚定）。
        </p>
        <Textarea
          className="mt-3"
          rows={3}
          value={regenInstruction}
          onChange={(e) => setRegenInstruction(e.target.value)}
          placeholder="可选：对重新生成的调整要求，如「推导再详细一点」「多举一个例子」"
        />
        <label className="mt-3 flex items-center gap-2 text-xs text-gray-700 dark:text-gray-300 select-none cursor-pointer">
          <input
            type="checkbox"
            checked={regenAutoHighlight}
            onChange={(e) => setRegenAutoHighlight(e.target.checked)}
            className="rounded border-gray-300 text-brand-600 focus:ring-brand-500"
          />
          <span>🖍 重新生成时自动划重点</span>
        </label>
        {orphanCount > 0 && (
          <p className="mt-2 text-xs text-amber-600 dark:text-amber-400">
            注意：本章有 {orphanCount} 条 orphan 标注，重新生成后可在标注抽屉中重新挂载。
          </p>
        )}
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="secondary" onClick={() => setRegenOpen(false)}>
            取消
          </Button>
          <Button disabled={regenerate.isPending} onClick={() => regenerate.mutate(false)}>
            {regenerate.isPending ? "提交中…" : "开始重新生成"}
          </Button>
        </div>
      </Modal>
      <ConfirmDialog
        open={regenConfirmOpen}
        title="确认重试本章生成？"
        message="上次生成失败或中断，结果未知；重试会重新调用云端模型，可能产生额外费用。确认后才会发起重试。"
        confirmText="确认重试"
        onCancel={() => setRegenConfirmOpen(false)}
        onConfirm={() => {
          setRegenConfirmOpen(false);
          regenerate.mutate(true);
        }}
      />

      {/* 正文编辑对话框（base_revision 冲突时保留草稿，不覆盖新版本） */}
      <Modal
        open={editOpen}
        onClose={() => {
          if (!saveEdit.isPending) setEditOpen(false);
        }}
        title="编辑正文"
        width="max-w-3xl"
      >
        <div className="space-y-3">
          <p className="text-xs text-gray-500 dark:text-gray-400">
            当前版本 v{editBaseVersion}。保存会创建新版本并重建段落索引，批注会尽力重新定位；若正文已被其他页面更新，将返回冲突并保留你的编辑稿。
          </p>
          {editConflict && (
            <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-xs text-amber-800 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-200">
              <p className="font-medium">⚠️ 版本冲突：{editConflict}</p>
              <p className="mt-1">你的草稿仍保留在下方编辑器中，未覆盖线上正文。</p>
              <div className="mt-2 flex flex-wrap gap-2">
                <Button variant="secondary" className="text-xs" onClick={() => void copyEditDraft()}>
                  复制草稿
                </Button>
                <Button
                  variant="secondary"
                  className="text-xs"
                  disabled={editReloading}
                  onClick={() => void reloadLatestContent()}
                >
                  {editReloading ? "加载中…" : "加载最新正文"}
                </Button>
              </div>
            </div>
          )}
          {editErr && <p className="text-sm text-red-600 dark:text-red-400">{editErr}</p>}
          <Textarea
            rows={18}
            className="font-mono text-xs"
            value={editDraft}
            onChange={(e) => setEditDraft(e.target.value)}
            aria-label="Markdown 正文"
          />
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs text-gray-400 dark:text-gray-500">
              草稿长度：{editDraft.length} 字符
            </span>
            <div className="flex items-center gap-2">
              <Button variant="secondary" disabled={saveEdit.isPending} onClick={() => setEditOpen(false)}>
                取消
              </Button>
              <Button
                disabled={saveEdit.isPending || editDraft === content.markdown}
                onClick={() => {
                  setEditErr("");
                  setEditConflict("");
                  saveEdit.mutate();
                }}
              >
                {saveEdit.isPending ? "保存中…" : "保存正文"}
              </Button>
            </div>
          </div>
        </div>
      </Modal>

      {/* 删除标注确认（替代原生 window.confirm，与全站弹窗风格统一） */}
      <ConfirmDialog
        open={!!annToDelete}
        title="删除标注"
        message="将删除该划线及其高亮与备注，对话记录保留在本章助教会话中，确定继续吗？"
        onConfirm={() => {
          const a = annToDelete;
          setAnnToDelete(null);
          if (!a) return;
          const key = deleteAnnKeyKeeper.current.keyFor({ id: a.id });
          api.annotations
            .remove(a.id, key)
            .then(() => {
              deleteAnnKeyKeeper.current.reset();
              invalidate();
              if (activeAnn?.id === a.id) {
                closeAnnotation();
              }
            })
            .catch((e) => showToast(`❌ ${e?.message || "删除失败"}`));
        }}
        onCancel={() => setAnnToDelete(null)}
      />

      {/* 讲义单段修订后的下游练习一致性提醒（§11 修订口径联动） */}
      <ConfirmDialog
        open={!!reviseImpact}
        title="本节讲义已修订"
        message={
          reviseImpact && reviseImpact.length > 0
            ? `修订内容涉及 ${reviseImpact.length} 个知识点的 ${reviseImpact.reduce(
                (n, it) => n + it.exercise_count,
                0,
              )} 道关联练习，这些练习的口径可能已过期。是否按新讲义重新生成本节练习？（重新生成将替换现有练习及其作答记录）`
            : "本节讲义已修订，关联练习可能需要复核口径。"
        }
        confirmText={reviseImpact && reviseImpact.length > 0 ? "🔄 重新生成本节练习" : "知道了"}
        onConfirm={() => {
          const impacted = reviseImpact;
          setReviseImpact(null);
          if (!impacted || impacted.length === 0 || !documentId) return;
          (async () => {
            try {
              for (const it of impacted) {
                if (it.exercise_count <= 0) continue;
                await api.exercises.generate({
                  knowledge_point_id: it.kp_id,
                  language: it.language || "python",
                  count: it.exercise_count,
                });
              }
              queryClient.invalidateQueries({ queryKey: ["exercises", documentId] });
              queryClient.invalidateQueries({ queryKey: ["exercises-wrongbook"] });
            } catch (e) {
              showToast(`❌ ${(e as Error)?.message || "重新生成练习失败"}`);
            }
          })();
        }}
        onCancel={() => setReviseImpact(null)}
      />

      {/* 单段落手术式重写与核验弹窗（桌面与云端共用；409 冲突保留修订稿） */}
      {reviseTarget && documentId && (
        <SectionReviseModal
          isOpen={true}
          onClose={() => setReviseTarget(null)}
          documentId={documentId}
          sectionId={reviseTarget.sectionId}
          sectionRaw={reviseTarget.raw}
          onSuccess={(updatedFullMd, affectedPractice) => {
            queryClient.invalidateQueries({ queryKey: ["doc", documentId] });
            invalidate();
            queryClient.invalidateQueries({ queryKey: ["doc-kps", documentId] });
            queryClient.invalidateQueries({ queryKey: ["compare-highlights", documentId] });
            setFlashSection(reviseTarget.sectionId);
            setTimeout(() => setFlashSection(null), 2500);
            // 下游一致性：仅当确实波及关联练习时提醒；云端暂无练习域不弹空提醒
            if (affectedPractice && affectedPractice.some((it) => it.exercise_count > 0)) {
              setReviseImpact(affectedPractice);
            } else {
              showToast("✅ 段落修订已应用");
            }
          }}
        />
      )}

      {/* 统一 AI 助教面板：本地与云端共用同一会话/流式/确认协议；划线入口同时承载标注管理 */}
      {(assistantOpen || currentActiveAnn) && (
        <AssistantPanel
          open={assistantOpen || !!currentActiveAnn}
          closing={isClosingCard}
          contextType="document"
          contextId={doc.id}
          contextLabel={assistantLabel || (currentActiveAnn ? "🖍 个人批注" : "📖 本章讲义")}
          scene={assistantScene}
          annotation={currentActiveAnn}
          fontSize={courseFontSize}
          onClose={closeAnnotation}
          onJumpAnnotation={(a) => jumpTo(a.section_id, a.id)}
          onColorChange={(a, c) => {
            const key = updateAnnKeyKeeper.current.keyFor({ id: a.id, color: c });
            api.annotations
              .update(a.id, { color: c }, key)
              .then(() => {
                updateAnnKeyKeeper.current.reset();
                invalidate();
              })
              .catch((e) => showToast(`❌ ${(e as Error).message}`));
          }}
          onNoteSave={(a, note) => {
            const key = updateAnnKeyKeeper.current.keyFor({ id: a.id, note });
            api.annotations
              .update(a.id, { note }, key)
              .then(() => {
                updateAnnKeyKeeper.current.reset();
                invalidate();
              })
              .catch((e) => showToast(`❌ ${(e as Error).message}`));
          }}
          onDeleteAnnotation={(a) => {
            const key = deleteAnnKeyKeeper.current.keyFor({ id: a.id });
            api.annotations
              .remove(a.id, key)
              .then(() => {
                deleteAnnKeyKeeper.current.reset();
                invalidate();
              })
              .catch((e) => showToast(`❌ ${(e as Error).message}`));
          }}
        />
      )}
    </div>
    </ReaderAssistantContext.Provider>
  );
}
