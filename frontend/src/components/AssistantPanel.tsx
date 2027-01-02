// 统一「AI 助教」面板（v0.5.0）：全站唯一的答疑交互面。
// 阅读页（讲义+练习共用 document 会话）/ 题库单题 / 全局呼出，同一张脸、同一套流式协议。
// 顶部自动挂当前场景上下文标签；支持旧知/错题来源跳转标签、函数图像、思维导图与随堂微测卡（经 MarkdownLite）。
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { ApiError, api } from "../lib/api";
import type {
  Annotation,
  AnnotationColor,
  AssistantContextType,
  AssistantReference,
  AssistantSceneContext,
  AssistantSSEEvent,
  Message,
  MessageMeta,
} from "../lib/types";
import { Button, ConfirmDialog, Spinner, Textarea } from "./ui";
import MarkdownLite from "./MarkdownLite";
import LlmSetupBanner from "./LlmSetupBanner";
import { useLlmStatus } from "../lib/useLlmStatus";
import { createStreamFlusher } from "../lib/streamFlusher";
import { sanitizeSvg } from "../lib/sanitize";
import { HL_COLOR_KEYS, useHlColors } from "../features/reader/colors";
import { useFontSize } from "../lib/fontSize";

interface Props {
  open: boolean;
  closing?: boolean;
  contextType: AssistantContextType;
  contextId: string;
  /** 场景标签文案，如「📖 当前章节：《计网》第2节」 */
  contextLabel: string;
  /** 本轮消息附带的现场上下文（划选片段/练习代码与判题/题库作答） */
  scene: AssistantSceneContext | null;
  /** 从划线高亮打开时携带的标注（头部展示颜色/备注/定位/删除管理） */
  annotation?: Annotation | null;
  fontSize?: number;
  onClose: () => void;
  onJumpAnnotation?: (a: Annotation) => void;
  onColorChange?: (a: Annotation, c: AnnotationColor) => void;
  onNoteSave?: (a: Annotation, note: string) => void;
  onDeleteAnnotation?: (a: Annotation) => void;
  /** 仅展示/编辑划线批注，不创建 AI 会话、不请求未开放模型接口（云端模式） */
  annotationOnly?: boolean;
}

/** 工具中文名（与后端 registry.TOOL_LABELS 对齐）：状态行与确认卡展示 */
const TOOL_LABELS: Record<string, string> = {
  run_sandbox_code: "沙箱运行代码",
  render_math_plot: "绘制函数图像",
  inspect_exercise: "查看练习详情",
  lookup_learned_section: "检索已学小节",
  lookup_past_mistakes: "检索历史错题",
  search_learned_content: "全文搜索已学内容",
  list_courses: "查看课程列表",
  get_course_detail: "查看课程详情",
  read_document: "阅读章节讲义",
  list_exercises: "查看章节练习",
  list_wrong_questions: "查看错题本",
  get_study_report: "查看学习报告",
  get_learner_profile: "查看学习者画像",
  list_banks: "查看题库列表",
  draw_bank_round: "题库抽题预览",
  list_mindmaps: "查看导图列表",
  get_mindmap: "查看思维导图",
  list_annotations: "查看划线批注",
  check_app_update: "检查应用更新",
  list_backups: "查看备份列表",
  get_sync_status: "查看同步状态",
  create_course: "创建课程",
  import_course_material: "导入材料建课",
  regenerate_document: "重新生成本章",
  revise_section: "修订小节",
  generate_exercises: "生成练习关卡",
  generate_quiz: "生成随堂小测",
  generate_bridge_exercises: "生成搭桥小题",
  toggle_hard_bone: "切换硬骨头标记",
  add_bank_questions: "题库追加题目",
  correct_bank_question: "题库纠错改题",
  set_bank_prompt: "设置题库提示词",
  create_mindmap: "生成思维导图",
  edit_mindmap: "编辑思维导图",
  create_annotation: "新建划线批注",
  update_annotation: "修改划线批注",
  update_course_outline: "重写课程大纲",
  update_learner_profile: "更新学习者画像",
  resolve_misconception: "移除认知盲区",
  create_backup: "创建备份",
  trigger_sync: "触发云端同步",
  delete_resource: "删除资源",
  update_resource_title: "重命名资源",
};

const TOOL_STATUS: Record<string, string> = {
  run_sandbox_code: "⚙️ 助教正在沙箱中实测代码…",
  render_math_plot: "📐 助教正在绘制函数图像…",
  lookup_learned_section: "🔍 助教正在翻阅你学过的课程…",
  lookup_past_mistakes: "📖 助教正在翻查你的历史错题…",
  inspect_exercise: "🛠️ 助教正在查看题目信息…",
};

function toolLabel(name: string): string {
  return TOOL_LABELS[name] ?? name;
}

/** 引用标签跳转：/read/{docId}?section=… 与 /bank 等应用内路由直跳 */
function ReferenceChips({ refs }: { refs: AssistantReference[] }) {
  const navigate = useNavigate();
  if (refs.length === 0) return null;
  return (
    <div className="mb-1.5 flex flex-wrap gap-1.5">
      {refs.map((r, i) => (
        <button
          key={`${r.label}-${i}`}
          type="button"
          onClick={() => {
            if (r.href && r.href.startsWith("/")) navigate(r.href);
          }}
          title={r.href ? "点击跳转查看" : undefined}
          className="max-w-full truncate rounded-full border border-sky-200 bg-sky-50 px-2 py-0.5 text-[0.78em] text-sky-700 transition hover:bg-sky-100 dark:border-sky-800 dark:bg-sky-950/50 dark:text-sky-300 dark:hover:bg-sky-900/50"
        >
          🔗 {r.label}
        </button>
      ))}
    </div>
  );
}

export default function AssistantPanel({
  open,
  closing = false,
  contextType,
  contextId,
  contextLabel,
  scene,
  annotation = null,
  fontSize: propFontSize,
  onClose,
  onJumpAnnotation,
  onColorChange,
  onNoteSave,
  onDeleteAnnotation,
  annotationOnly = false,
}: Props) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const hlColors = useHlColors();
  const { fontSize: fallbackFontSize } = useFontSize("course");
  const currentFontSize = propFontSize ?? fallbackFontSize;
  const { isLoaded: llmLoaded, isConfigured: llmConfigured } = useLlmStatus();

  const [input, setInput] = useState("");
  const [localMsgs, setLocalMsgs] = useState<Message[]>([]);
  const [isThinking, setIsThinking] = useState(false);
  const [streaming, setStreaming] = useState("");
  const [streamErr, setStreamErr] = useState("");
  const [streamErrGoSettings, setStreamErrGoSettings] = useState(false);
  const [toolStatus, setToolStatus] = useState<string | null>(null);
  const [turnPlots, setTurnPlots] = useState<string[]>([]);
  const [turnRefs, setTurnRefs] = useState<AssistantReference[]>([]);
  // 模型自主执行敏感工具（沙箱/写操作/删除）的一次性授权卡：后端挂起等待，超时/拒绝即跳过
  const [pendingConfirm, setPendingConfirm] = useState<{
    name: string;
    seq: number;
    label: string;
    summary: string;
    destructive: boolean;
    allowRemember: boolean;
  } | null>(null);
  const [confirmBusy, setConfirmBusy] = useState(false);
  const [confirmError, setConfirmError] = useState("");
  const [confirmClearOpen, setConfirmClearOpen] = useState(false);
  const [clearBusy, setClearBusy] = useState(false);
  // 标注管理（仅阅读页划线入口）：有个人备注时自动展开编辑区
  const [noteOpen, setNoteOpen] = useState(Boolean(annotation?.note));
  const [noteDraft, setNoteDraft] = useState(annotation?.note ?? "");
  const [currentColor, setCurrentColor] = useState<AnnotationColor>(annotation?.color ?? "yellow");
  const [confirmDel, setConfirmDel] = useState(false);

  const bottomRef = useRef<HTMLDivElement>(null);
  const sseAbortRef = useRef<AbortController | null>(null);
  // 会话随归属域幂等：contextType+contextId 变化即切换/创建对应连续会话
  const sessionKey = open ? `${contextType}:${contextId}` : "";

  const session = useQuery({
    queryKey: ["assistant-session", sessionKey],
    queryFn: () =>
      api.assistant.session({ context_type: contextType, context_id: contextId }),
    enabled: !!sessionKey && !annotationOnly,
    staleTime: Infinity,
    gcTime: 0,
  });
  const convId = annotationOnly ? null : session.data?.conversation_id ?? null;

  const { data: serverMsgs, isLoading } = useQuery({
    queryKey: ["assistant-conv", convId],
    queryFn: () => api.assistant.messages(convId as string),
    enabled: !!convId && !annotationOnly,
  });

  // 切换会话/标注时清空本地流式与乐观状态，并中断上一目标的在途流
  useEffect(() => {
    setLocalMsgs([]);
    setStreaming("");
    setStreamErr("");
    setStreamErrGoSettings(false);
    setIsThinking(false);
    setToolStatus(null);
    setTurnPlots([]);
    setTurnRefs([]);
    setPendingConfirm(null);
    setConfirmError("");
    setNoteDraft(annotation?.note ?? "");
    setCurrentColor(annotation?.color ?? "yellow");
    setNoteOpen(Boolean(annotation?.note));
  }, [convId, annotation?.id]);

  useEffect(() => {
    return () => {
      sseAbortRef.current?.abort();
    };
  }, [convId, annotation?.id, scene?.exercise_id, scene?.bank_question_id]);

  // 自动跟随仅在用户本来就贴底时生效（距底 <80px）：连续流式刷新把正在上翻
  // 阅读的用户拽回底部是反交互的（v0.5.3 体检 P3）
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const followScrollRef = useRef(true);
  useEffect(() => {
    if (open) {
      if (followScrollRef.current) bottomRef.current?.scrollIntoView({ behavior: "smooth" });
    } else {
      followScrollRef.current = true;
    }
  }, [localMsgs.length, isThinking, streaming, toolStatus, turnPlots.length, open]);

  const displayMsgs = useMemo(() => {
    const list = [...(serverMsgs ?? [])];
    const serverIds = new Set(list.map((m) => m.id));
    const serverUserContents = list.filter((m) => m.role === "user").map((m) => m.content.trim());
    const matched = new Set<number>();
    for (const lm of localMsgs) {
      // done 事件回传的 assistant 消息已带服务端 ID，服务端列表刷新后按 ID 去重
      if (serverIds.has(lm.id)) continue;
      if (lm.role === "user") {
        // 与服务端消息按内容 FIFO 配对去重（相同内容重复提问不被误吞）
        const idx = serverUserContents.findIndex((c, i) => c === lm.content.trim() && !matched.has(i));
        if (idx >= 0) {
          matched.add(idx);
          continue;
        }
      }
      list.push(lm);
    }
    return list;
  }, [serverMsgs, localMsgs]);

  const invalidateCaches = (keys?: string[]) => {
    if (!keys || keys.length === 0) return;
    for (const k of keys) {
      if (k) queryClient.invalidateQueries({ queryKey: [k] });
    }
    if (keys.includes("dashboard")) {
      window.dispatchEvent(new CustomEvent("learnflow:profile-updated"));
    }
  };

  const stopGeneration = () => {
    if (pendingConfirm && convId) {
      api.assistant
        .confirmTool(convId, { approve: false, remember: false, confirm_seq: pendingConfirm.seq })
        .catch(() => {});
      setPendingConfirm(null);
    }
    sseAbortRef.current?.abort();
    setIsThinking(false);
    setToolStatus(null);
    setStreaming("");
  };

  const clearSession = async () => {
    if (!convId || clearBusy) return;
    setClearBusy(true);
    try {
      stopGeneration();
      await api.assistant.clearMessages(convId);
      setLocalMsgs([]);
      setTurnPlots([]);
      setTurnRefs([]);
      setStreamErr("");
      queryClient.setQueryData(["assistant-conv", convId], []);
      await queryClient.invalidateQueries({ queryKey: ["assistant-conv", convId] });
      setConfirmClearOpen(false);
    } catch (e) {
      setStreamErr(`清空失败：${(e as Error).message}`);
      setConfirmClearOpen(false);
    } finally {
      setClearBusy(false);
    }
  };

  const send = async () => {
    const content = input.trim();
    if (!content || !convId || streaming || isThinking) return;
    const tempId = `temp-user-${Date.now()}`;
    setLocalMsgs((prev) => [
      ...prev,
      { id: tempId, conversation_id: convId, role: "user", content, created_at: new Date().toISOString() },
    ]);
    setInput("");
    setStreamErr("");
    setStreamErrGoSettings(false);
    setIsThinking(true);
    setStreaming("");
    setTurnPlots([]);
    setTurnRefs([]);

    let acc = "";
    // 流式增量缓冲：delta 只进 flusher，120ms 批量刷新进 state，避免每 token 全量重渲染
    const flusher = createStreamFlusher((text) => setStreaming(text));
    sseAbortRef.current?.abort();
    const ctrl = new AbortController();
    sseAbortRef.current = ctrl;
    try {
      await api.assistant.streamSSE(
        convId,
        { content, scene: scene ?? undefined },
        (ev: AssistantSSEEvent) => {
          if (ev.type === "user_ack" && ev.message?.id) {
            const acked = ev.message.id;
            setLocalMsgs((prev) => prev.map((m) => (m.id === tempId ? { ...m, id: acked } : m)));
          } else if (ev.type === "tool_call" && ev.name) {
            if (ev.needs_confirm) {
              // 写类/删除类/沙箱等敏感工具：后端已挂起等待授权，弹卡而非状态行。
              // 确认必须携带服务端下发的单次调用编号（52 位整数），缺失时中止流避免悬空等待。
              const seq = Number(ev.confirm_seq);
              if (!Number.isSafeInteger(seq) || seq <= 0) {
                setStreamErr("工具确认编号缺失，请重试");
                sseAbortRef.current?.abort();
                setIsThinking(false);
                return;
              }
              setConfirmError("");
              setPendingConfirm({
                name: ev.name,
                seq,
                label: ev.label || toolLabel(ev.name),
                summary: ev.summary || "",
                destructive: ev.destructive === true,
                allowRemember: ev.allow_remember === true,
              });
              return;
            }
            setToolStatus(TOOL_STATUS[ev.name] ?? `🛠️ 助教正在${toolLabel(ev.name)}…`);
          } else if (ev.type === "tool_result") {
            // 授权卡要么已处理、要么超时被服务端跳过：一律收起
            setPendingConfirm(null);
            setToolStatus(null);
            const svg = ev.result?.svg;
            if (ev.name === "render_math_plot" && typeof svg === "string" && svg) {
              setTurnPlots((prev) => [...prev, sanitizeSvg(svg)]);
            }
            if (Array.isArray(ev.invalidate) && ev.invalidate.length > 0) {
              invalidateCaches(ev.invalidate);
            }
          } else if (ev.type === "reference" && Array.isArray(ev.references)) {
            const refs: AssistantReference[] = ev.references;
            setTurnRefs((prev) => [...prev, ...refs]);
          } else if (ev.type === "delta" && ev.text) {
            setIsThinking(false);
            setToolStatus(null);
            acc += ev.text;
            flusher.push(acc);
          } else if (ev.type === "error") {
            flusher.cancel();
            setIsThinking(false);
            setToolStatus(null);
            const detail = ev.detail ?? "生成失败，请重试";
            setStreamErr(detail);
            setStreamErrGoSettings(/设置|LLM|API Key|模型/i.test(detail));
            if (acc) {
              setLocalMsgs((prev) => [
                ...prev,
                {
                  id: `partial-asst-${Date.now()}`,
                  conversation_id: convId,
                  role: "assistant",
                  content: `${acc}

> ⚠️ 回复在此中断（${detail}），以上为已完成部分。`,
                  created_at: new Date().toISOString(),
                },
              ]);
            } else {
              setLocalMsgs((prev) => prev.filter((m) => m.id !== tempId));
              setInput((cur) => (cur.trim() ? cur : content));
            }
            setStreaming("");
          } else if (ev.type === "done") {
            flusher.cancel();
            const assistantText = acc || ev.content || "";
            const finalMeta: MessageMeta | undefined =
              ev.meta && Object.keys(ev.meta).length > 0 ? ev.meta : undefined;
            if (assistantText || finalMeta) {
              setLocalMsgs((prev) => [
                ...prev,
                {
                  id: ev.message_id || `temp-asst-${Date.now()}`,
                  conversation_id: convId,
                  role: "assistant",
                  content: assistantText,
                  meta: finalMeta,
                  created_at: new Date().toISOString(),
                },
              ]);
            }
            // 元数据已随 done.meta 写入消息气泡，清掉临时回合渲染区避免重复
            setTurnRefs([]);
            setTurnPlots([]);
            setStreaming("");
            setIsThinking(false);
            setToolStatus(null);
            if (Array.isArray(ev.invalidate) && ev.invalidate.length > 0) {
              invalidateCaches(ev.invalidate);
            }
            queryClient.invalidateQueries({ queryKey: ["assistant-conv", convId] });
          }
        },
        ctrl.signal
      );
    } catch (e) {
      if ((e as Error).name !== "AbortError") {
        // v0.5.8 体检 P3：网络级异常与 SSE error 事件分支同口径——半截文本（acc）
        // 压入 localMsgs 以 deferMath=false 完整渲染，否则公式永久停在 deferMath 占位
        flusher.cancel();
        setIsThinking(false);
        setToolStatus(null);
        const msg = (e as Error).message || "请求失败";
        const isClientErr = e instanceof ApiError && e.status >= 400 && e.status < 500;
        const needsConfig =
          (isClientErr && /LLM|设置|API Key|模型|配置/i.test(msg)) ||
          /尚未配置 LLM/.test(msg);
        setStreamErr(isClientErr ? msg : `网络错误：${msg}`);
        setStreamErrGoSettings(needsConfig);
        if (acc && acc.trim()) {
          setLocalMsgs((prev) => [
            ...prev,
            {
              id: `partial-asst-${Date.now()}`,
              conversation_id: convId,
              role: "assistant",
              content: `${acc}

> ⚠️ 网络连接中断，以上为已完成部分。`,
              created_at: new Date().toISOString(),
            },
          ]);
        } else {
          // 未落库/未生成回复时保留用户输入到草稿框，避免关闭重开丢失问题
          setLocalMsgs((prev) => prev.filter((m) => m.id !== tempId));
          setInput((cur) => (cur.trim() ? cur : content));
        }
        setStreaming("");
      } else {
        // 中止流：取消残留 flush 定时器，防止 ≤120ms 后旧残文闪入新回合（v0.5.2 体检 P3）
        flusher.cancel();
      }
    } finally {
      // 服务端干净关流但未发 done/error（如静默断连）时不能永久卡在思考态
      setIsThinking(false);
      setToolStatus(null);
    }
  };

  /** 落学员的敏感工具授权决定（remember 仅 run_sandbox_code 生效） */
  const answerConfirm = async (approve: boolean, remember: boolean) => {
    if (!convId || !pendingConfirm || confirmBusy) return;
    setConfirmBusy(true);
    setConfirmError("");
    try {
      await api.assistant.confirmTool(convId, {
        approve,
        remember: pendingConfirm.allowRemember ? remember : false,
        confirm_seq: pendingConfirm.seq,
      });
      setPendingConfirm(null);
    } catch (e) {
      // 仅 409（超时已被服务端跳过）静默收起；网络/服务异常保留卡片提示重试，
      // 否则表现为「点了没反应、AI 卡 3 分钟超时」（v0.5.2 体检 P2）
      if (e instanceof ApiError && e.status === 409) {
        setPendingConfirm(null);
        setConfirmError("");
      } else {
        setConfirmError("授权提交失败，请重试");
      }
    }
    setConfirmBusy(false);
  };

  const isVisible = open && !closing;
  const displayContextLabel =
    annotation && annotation.note && (!annotation.exact?.trim() || contextLabel === "个人批注")
      ? "📝 个人批注"
      : contextLabel;

  return (
    <div
      className={`fixed right-0 top-0 z-40 flex h-full w-full flex-col border-l border-gray-200 bg-white shadow-2xl transition-transform duration-300 ease-out sm:w-[440px] drawer-content-root ${
        isVisible ? "translate-x-0" : "translate-x-full"
      } dark:border-gray-700 dark:bg-gray-900`}
      style={{ "--course-font-size": `${currentFontSize}px` } as React.CSSProperties}
    >
      {/* 头部：场景标签 + 关闭 */}
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-gray-100 px-4 py-3 dark:border-gray-800">
        <div className="flex min-w-0 items-center gap-2">
          <span className="text-base">{annotationOnly ? "🖍" : "🤖"}</span>
          <span className="drawer-title shrink-0 font-semibold text-gray-900 dark:text-gray-100">
            {annotationOnly ? "标注" : "AI 助教"}
          </span>
          <span className="min-w-0 truncate rounded-full bg-brand-50 px-2 py-0.5 text-[0.78em] text-brand-700 dark:bg-brand-900/40 dark:text-brand-300">
            {displayContextLabel}
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-1">
          {!annotationOnly && convId && displayMsgs.length > 0 && (
            <button
              type="button"
              onClick={() => setConfirmClearOpen(true)}
              className="rounded px-2 py-0.5 text-xs text-gray-400 transition hover:bg-gray-100 hover:text-gray-600 dark:hover:bg-gray-800 dark:hover:text-gray-300"
              title="清空当前会话对话记录"
            >
              清空
            </button>
          )}
          <button onClick={onClose} className="shrink-0 text-gray-400 hover:text-gray-600 dark:hover:text-gray-300" title="关闭">
            ✕
          </button>
        </div>
      </div>

      {/* 划线管理头部（仅阅读页划线入口） */}
      {annotation && (
        <div className="shrink-0 border-b border-gray-100 bg-gray-50/50 px-4 py-3 dark:border-gray-800 dark:bg-gray-800/30">
          <div className="flex gap-2">
            <span className="w-1 shrink-0 rounded" style={{ backgroundColor: hlColors[currentColor] }} />
            <p className="line-clamp-5 flex-1 text-[0.92em] leading-relaxed text-gray-600 dark:text-gray-300">
              {annotation.exact}
            </p>
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-1 text-[0.85em]">
            {HL_COLOR_KEYS.map((c) => (
              <button
                key={c}
                onClick={() => {
                  setCurrentColor(c);
                  onColorChange?.(annotation, c);
                }}
                className={`h-3.5 w-3.5 rounded-full border transition-transform ${
                  currentColor === c ? "scale-110 ring-2 ring-brand-500 ring-offset-1" : "hover:scale-105"
                }`}
                style={{ backgroundColor: hlColors[c] }}
                title="更换颜色"
              />
            ))}
            {onJumpAnnotation && (
              <Button variant="ghost" className="ml-1 text-xs" onClick={() => onJumpAnnotation(annotation)}>
                📍 定位原文
              </Button>
            )}
            <Button variant="ghost" className="text-xs" onClick={() => setNoteOpen((v) => !v)}>
              📝 备注
            </Button>
            {onDeleteAnnotation && (
              <Button
                variant="ghost"
                className="ml-auto text-xs text-red-500 hover:text-red-600 dark:text-red-400"
                onClick={() => setConfirmDel(true)}
              >
                删除
              </Button>
            )}
          </div>
          {noteOpen && (
            <div className="mt-2">
              <Textarea
                rows={2}
                value={noteDraft}
                onChange={(e) => setNoteDraft(e.target.value)}
                placeholder="私有备注（不进入对话）"
                className="text-[0.9em]"
              />
              <div className="mt-1 text-right">
                <Button
                  variant="secondary"
                  className="text-xs"
                  onClick={() => {
                    onNoteSave?.(annotation, noteDraft);
                    setNoteOpen(false);
                  }}
                >
                  保存备注
                </Button>
              </div>
            </div>
          )}
        </div>
      )}

      {/* 对话区（云端批注模式不挂载 AI 会话/输入，避免请求未开放接口） */}
      {!annotationOnly && (
      <div
        ref={scrollContainerRef}
        onScroll={() => {
          const el = scrollContainerRef.current;
          if (!el) return;
          followScrollRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
        }}
        className="flex-1 space-y-3 overflow-auto px-4 py-3"
      >
        {llmLoaded && !llmConfigured && (
          <LlmSetupBanner featureName="AI 助教" onNavigate={onClose} />
        )}
        {session.isLoading && <Spinner className="mx-auto mt-8 h-5 w-5" />}
        {session.isError && (
          <div className="rounded-lg border border-red-200 bg-red-50 p-2 text-center text-[0.85em] text-red-600 dark:border-red-800 dark:bg-red-950/40 dark:text-red-400">
            {(session.error as Error).message}
          </div>
        )}
        {!session.isLoading &&
          displayMsgs.map((m) => (
            <div key={m.id} className={`flex ${m.role === "user" ? "justify-end" : "justify-start"}`}>
              <div
                className={`max-w-[90%] rounded-xl px-3.5 py-2 leading-relaxed shadow-sm ${
                  m.role === "user"
                    ? "bg-brand-600 text-white"
                    : "border border-gray-200 bg-gray-50 text-gray-800 dark:border-gray-700 dark:bg-gray-800/60 dark:text-gray-200"
                }`}
              >
                {m.role === "user" ? (
                  <p className="whitespace-pre-wrap break-words text-[0.95em] leading-relaxed">{m.content}</p>
                ) : (
                  <div className="text-[0.95em] leading-relaxed">
                    {m.meta?.tool_calls && m.meta.tool_calls.length > 0 && (
                      <div className="mb-1.5 flex flex-wrap gap-1">
                        {m.meta.tool_calls.map((tc, ti) => (
                          <span
                            key={`${tc.name}-${ti}`}
                            title={tc.summary || undefined}
                            className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[0.72em] ${
                              tc.status === "error"
                                ? "border-red-200 bg-red-50 text-red-700 dark:border-red-800 dark:bg-red-950/40 dark:text-red-300"
                                : tc.status === "skipped"
                                ? "border-gray-200 bg-gray-100 text-gray-500 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-400"
                                : "border-amber-200/80 bg-amber-50/70 text-amber-800 dark:border-amber-800/60 dark:bg-amber-950/30 dark:text-amber-300"
                            }`}
                          >
                            <span>{tc.status === "error" ? "⚠️" : tc.status === "skipped" ? "⏭" : "🛠️"}</span>
                            <span>{tc.label || toolLabel(tc.name)}</span>
                          </span>
                        ))}
                      </div>
                    )}
                    {m.meta?.references && m.meta.references.length > 0 && (
                      <ReferenceChips refs={m.meta.references} />
                    )}
                    <MarkdownLite text={m.content} />
                    {m.meta?.plots && m.meta.plots.length > 0 && (
                      <div className="mt-2 space-y-2">
                        {m.meta.plots.map((svg, pi) => (
                          <div
                            key={pi}
                            className="rounded-lg border border-violet-100 bg-white p-2 dark:border-violet-900/50 dark:bg-gray-900/80 [&_svg]:h-auto [&_svg]:max-w-full"
                            dangerouslySetInnerHTML={{ __html: sanitizeSvg(svg) }}
                          />
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          ))}

        {/* 敏感操作授权卡：写操作/删除/沙箱运行须学员放行（v0.5.1 建立，v0.5.6 全量工具泛化） */}
        {pendingConfirm && (
          <div className="flex justify-start">
            <div
              className={`max-w-[92%] rounded-xl border p-3 shadow-sm ${
                pendingConfirm.destructive
                  ? "border-red-300 bg-red-50 dark:border-red-700 dark:bg-red-950/40"
                  : "border-amber-300 bg-amber-50 dark:border-amber-700 dark:bg-amber-950/40"
              }`}
            >
              <p
                className={`text-[0.9em] font-medium ${
                  pendingConfirm.destructive
                    ? "text-red-700 dark:text-red-300"
                    : "text-amber-800 dark:text-amber-200"
                }`}
              >
                {pendingConfirm.destructive
                  ? `🛑 AI 助教请求执行「${pendingConfirm.label}」（不可轻易撤销）`
                  : `⚠️ AI 助教请求执行「${pendingConfirm.label}」`}
              </p>
              {pendingConfirm.summary && (
                <p className="mt-1 max-h-24 overflow-y-auto break-all text-[0.8em] leading-relaxed text-gray-600 dark:text-gray-400">
                  {pendingConfirm.summary}
                </p>
              )}
              <p className="mt-1 text-[0.82em] leading-relaxed text-gray-600 dark:text-gray-400">
                经你授权后才会执行；3 分钟未确认将自动跳过。
              </p>
              {confirmError && <p className="mt-1 text-[0.82em] font-medium text-red-600 dark:text-red-400">{confirmError}</p>}
              <div className="mt-2 flex flex-wrap items-center gap-1.5">
                <Button
                  className={
                    pendingConfirm.destructive
                      ? "bg-red-600 text-white hover:bg-red-700"
                      : "bg-amber-600 text-white hover:bg-amber-700"
                  }
                  disabled={confirmBusy}
                  onClick={() => answerConfirm(true, false)}
                >
                  ▶ 确认执行
                </Button>
                {pendingConfirm.allowRemember && (
                  <Button variant="secondary" disabled={confirmBusy} onClick={() => answerConfirm(true, true)}>
                    ✓ 本会话自动执行
                  </Button>
                )}
                <Button variant="ghost" disabled={confirmBusy} onClick={() => answerConfirm(false, false)}>
                  跳过
                </Button>
              </div>
            </div>
          </div>
        )}

        {/* 本轮来源引用标签（旧知/历史错题跳转）——回复结束后保留至下次提问（v0.5.1 体检 P2） */}
        {turnRefs.length > 0 && (
          <div className="flex justify-start">
            <ReferenceChips refs={turnRefs} />
          </div>
        )}
        {/* 本轮工具绘制的函数图像——回复结束后保留至下次提问（v0.5.1 体检 P2） */}
        {turnPlots.length > 0 && (
          <div className="flex justify-start">
            <div className="max-w-[95%] space-y-2">
              {turnPlots.map((svg, i) => (
                <div
                  key={i}
                  className="rounded-lg border border-violet-100 bg-white p-2 dark:border-violet-900/50 dark:bg-gray-900/80 [&_svg]:h-auto [&_svg]:max-w-full"
                  dangerouslySetInnerHTML={{ __html: svg }}
                />
              ))}
            </div>
          </div>
        )}

        {/* 工具调用状态行 */}
        {toolStatus && (
          <div className="flex items-center gap-1.5 py-1 font-mono text-[0.85em] text-amber-600 dark:text-amber-300">
            <Spinner className="h-3 w-3 border-amber-400 border-t-transparent" />
            <span className="animate-pulse">{toolStatus}</span>
          </div>
        )}

        {/* AI 思考中动效 */}
        {isThinking && !streaming && !toolStatus && (
          <div className="flex justify-start">
            <div className="flex items-center gap-2 rounded-xl border border-gray-200 bg-gray-50 px-3.5 py-2 text-[0.85em] text-gray-500 dark:border-gray-700 dark:bg-gray-800/60 dark:text-gray-400">
              <div className="flex items-center space-x-1">
                <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-brand-500" style={{ animationDelay: "0ms" }} />
                <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-brand-500" style={{ animationDelay: "150ms" }} />
                <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-brand-500" style={{ animationDelay: "300ms" }} />
              </div>
              <span>AI 助教正在思考解答…</span>
            </div>
          </div>
        )}

        {/* 流式打字机输出 */}
        {streaming && (
          <div className="flex justify-start">
            <div className="msg-md max-w-[90%] rounded-xl border border-gray-200 bg-gray-50 px-3.5 py-2 text-[0.95em] text-gray-800 shadow-sm dark:border-gray-700 dark:bg-gray-800/60 dark:text-gray-200">
              <MarkdownLite text={streaming} deferMath />
              <span className="ml-0.5 inline-block h-3.5 w-1.5 animate-pulse rounded-sm bg-brand-500 align-middle" />
            </div>
          </div>
        )}

        {streamErr && (
          <div className="rounded-lg border border-red-200 bg-red-50 p-2.5 text-center text-[0.85em] text-red-600 dark:border-red-800 dark:bg-red-950/40 dark:text-red-400">
            <p>{streamErr}</p>
            {streamErrGoSettings && (
              <button
                type="button"
                onClick={() => {
                  onClose();
                  navigate("/settings");
                }}
                className="mt-1.5 inline-flex items-center text-xs font-semibold text-brand-700 underline underline-offset-2 hover:text-brand-800 dark:text-brand-300"
              >
                去设置配置 →
              </button>
            )}
          </div>
        )}
        <div ref={bottomRef} />
      </div>
      )}

      {/* 输入区 */}
      {!annotationOnly && (
      <div className="shrink-0 border-t border-gray-100 bg-white p-3 dark:border-gray-800 dark:bg-gray-900">
        <Textarea
          rows={2}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              send();
            }
          }}
          placeholder="向 AI 助教提问…（Enter 发送，Shift+Enter 换行）"
          disabled={!!streaming || isThinking || !convId}
          className="text-[0.92em]"
        />
        <div className="mt-2 flex items-center justify-between">
          <span className="text-[0.78em] text-gray-400 dark:text-gray-500">
            {scene?.kind === "exercise"
              ? "已随附当前练习与你的作答 · Enter 发送"
              : scene?.kind === "bank"
              ? "已随附当前题目与你的作答 · Enter 发送"
              : scene?.kind === "reading"
              ? "已随附当前章节上下文 · Enter 发送"
              : "Enter 发送 / Shift+Enter 换行"}
          </span>
          {streaming || isThinking ? (
            <Button
              className="bg-red-600 text-white hover:bg-red-700"
              onClick={stopGeneration}
            >
              停止
            </Button>
          ) : (
            <Button disabled={!input.trim() || !convId} onClick={send}>
              发送
            </Button>
          )}
        </div>
      </div>
      )}

      {!annotationOnly && (
      <ConfirmDialog
        open={confirmClearOpen}
        title="清空对话记录"
        message="将清空当前会话下的全部助教对话记录，并重置本会话沙箱自动执行授权，确定？"
        confirmText="清空"
        onCancel={() => setConfirmClearOpen(false)}
        onConfirm={() => {
          void clearSession();
        }}
      />
      )}

      <ConfirmDialog
        open={confirmDel}
        title="删除标注"
        message="将删除该划线及其高亮与备注，对话记录保留在本章助教会话中，确定？"
        onCancel={() => setConfirmDel(false)}
        onConfirm={() => {
          setConfirmDel(false);
          if (annotation) onDeleteAnnotation?.(annotation);
          onClose();
        }}
      />
    </div>
  );
}
