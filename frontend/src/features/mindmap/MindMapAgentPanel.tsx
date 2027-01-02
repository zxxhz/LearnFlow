// 导图伴学 Agent 面板：自然语言指令交互，驱动思维导图动态增删改查修剪
import { useEffect, useRef, useState } from "react";
import type { MindMapAgentSSEEvent, MindMapNode } from "../../lib/types";
import { api } from "../../lib/api";
import { markPageAssistantOpen } from "../../lib/pageAssistant";
import { scopedStorageKey } from "../../lib/userStorage";
import { Button, Spinner , ConfirmDialog} from "../../components/ui";
import MarkdownLite from "../../components/MarkdownLite";
import { createStreamFlusher } from "../../lib/streamFlusher";

interface Props {
  mindmapId: string;
  selectedNode: MindMapNode | null;
  onTreeUpdate: (newTree: MindMapNode, version?: number) => void;
  closing?: boolean;
  onClose: () => void;
  /** 从节点右键/微工具条直连发起的待执行指令 */
  pendingPrompt?: { id: number; text: string } | null;
  onPendingPromptConsumed?: () => void;
}

interface MessageItem {
  id: string;
  role: "user" | "assistant";
  content: string;
  actions?: Array<{ name: string; args: any }>;
}

const INITIAL_MSG: MessageItem = {
  id: "init",
  role: "assistant",
  content: "选中画布节点或直接输入指令，我可以直接增删改导图结构。",
};

const AGENT_MSGS_PREFIX = "learnflow_mindmap_agent_msgs_";

function loadStoredMessages(mapId: string): MessageItem[] {
  try {
    const key = scopedStorageKey(AGENT_MSGS_PREFIX, mapId);
    const raw = key ? localStorage.getItem(key) : null;
    if (raw) {
      const parsed: unknown = JSON.parse(raw);
      const valid =
        Array.isArray(parsed) &&
        parsed.length > 0 &&
        parsed.every(
          (m) =>
            m !== null &&
            typeof m === "object" &&
            typeof (m as MessageItem).id === "string" &&
            ((m as MessageItem).role === "user" || (m as MessageItem).role === "assistant") &&
            typeof (m as MessageItem).content === "string"
        );
      if (valid) return parsed as MessageItem[];
    }
  } catch (e) {
    console.warn("加载 Agent 对话历史失败，已重置为欢迎语", e);
  }
  return [INITIAL_MSG];
}

export default function MindMapAgentPanel({
  mindmapId,
  selectedNode,
  onTreeUpdate,
  closing = false,
  onClose,
  pendingPrompt,
  onPendingPromptConsumed,
}: Props) {
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    const t = setTimeout(() => setMounted(true), 20);
    return () => clearTimeout(t);
  }, []);

  // 注册页内助教标记，避免与全局 Ctrl+J 助教抽屉重叠；
  // Esc 退栈统一交由 MindMapCanvasPage 按优先级处理，避免连关其他浮层与面板
  useEffect(() => {
    markPageAssistantOpen(!closing);
    return () => {
      markPageAssistantOpen(false);
    };
  }, [closing]);

  const [messages, setMessages] = useState<MessageItem[]>(() => loadStoredMessages(mindmapId));

  // mindmapId 变化时重新加载对应历史；pendingLoadRef 挡住紧随其后的持久化效应，
  // 避免它把切换前旧导图的消息写进新导图的存储键
  const pendingLoadRef = useRef(false);
  useEffect(() => {
    pendingLoadRef.current = true;
    setMessages(loadStoredMessages(mindmapId));
    setPendingConfirm(null);
  }, [mindmapId]);

  // 对话历史自动持久化存储
  useEffect(() => {
    if (pendingLoadRef.current) {
      pendingLoadRef.current = false;
      return;
    }
    try {
      // 持久化前裁剪至最近 20 条（与发送侧 history 口径一致）：历史无上限会撑爆 localStorage 配额
      const key = scopedStorageKey(AGENT_MSGS_PREFIX, mindmapId);
      if (key) {
        localStorage.setItem(key, JSON.stringify(messages.slice(-20)));
      }
    } catch (e) {
      console.warn("Agent 对话历史持久化失败（可能超出 localStorage 配额）", e);
    }
  }, [mindmapId, messages]);

  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [streamingText, setStreamingText] = useState("");
  const [currentActions, setCurrentActions] = useState<Array<{ name: string; args: any }>>([]);
  const [pendingConfirm, setPendingConfirm] = useState<{
    name: string;
    seq: number;
    summary: string;
    label: string;
    destructive: boolean;
  } | null>(null);
  const [confirmBusy, setConfirmBusy] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  // 卸载时中断进行中的流式请求：面板关闭后回复不再丢失出历史，后端也不再空烧 token
  useEffect(() => () => abortRef.current?.abort(), []);
  // 切换到另一张导图时同样中断旧流：防止旧导图的 done 事件追加进新导图的消息列表
  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, [mindmapId]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, streamingText, currentActions.length]);

  const consumedPromptIdRef = useRef<number | null>(null);
  useEffect(() => {
    if (!pendingPrompt || loading) return;
    if (consumedPromptIdRef.current === pendingPrompt.id) return;
    consumedPromptIdRef.current = pendingPrompt.id;
    onPendingPromptConsumed?.();
    void handleSend(pendingPrompt.text);
  });

  const [confirmClear, setConfirmClear] = useState(false);
  const handleClear = () => {
    if (messages.length <= 1) return;
    setConfirmClear(true);
  };

  const doClear = () => {
    abortRef.current?.abort();
    setMessages([INITIAL_MSG]);
    setStreamingText("");
    setCurrentActions([]);
    setLoading(false);
    try {
      localStorage.removeItem(`learnflow_mindmap_agent_msgs_${mindmapId}`);
    } catch {}
  };

  const confirmMetaOf = (name: string): { label: string; destructive: boolean } => {
    if (name === "delete_nodes") return { label: "删除节点", destructive: true };
    if (name === "add_nodes") return { label: "新增节点", destructive: false };
    if (name === "update_node") return { label: "修改节点", destructive: false };
    if (name === "expand_branch") return { label: "扩展分支", destructive: false };
    return { label: "修改导图", destructive: false };
  };

  const stopAgent = () => {
    if (pendingConfirm) {
      api.mindmaps
        .confirmAgentTool(mindmapId, { approve: false, confirm_seq: pendingConfirm.seq })
        .catch(() => {});
      setPendingConfirm(null);
    }
    abortRef.current?.abort();
    setLoading(false);
    setStreamingText("");
    setCurrentActions([]);
  };

  const answerConfirm = async (approve: boolean) => {
    if (!pendingConfirm || confirmBusy) return;
    setConfirmBusy(true);
    try {
      await api.mindmaps.confirmAgentTool(mindmapId, {
        approve,
        confirm_seq: pendingConfirm.seq,
      });
      setPendingConfirm(null);
    } catch {
      setPendingConfirm(null);
    } finally {
      setConfirmBusy(false);
    }
  };

  const handleSend = async (customPrompt?: string) => {
    const text = customPrompt || input.trim();
    if (!text || loading) return;

    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;

    const userMsg: MessageItem = {
      id: `user-${Date.now()}`,
      role: "user",
      content: text,
    };

    // 收集先前的多轮对话历史供 Agent 保持上下文连贯（指代词理解、前文修改追问等）；
    // 排除欢迎语与报错消息——报错不是模型的正常发言，回传会污染多轮上下文。
    // 从最新往前最多 10 轮（20 条）：历史无上限增长会撑爆请求体与 localStorage
    const historyToSend = messages
      .filter((m) => m.id !== "init" && !m.id.startsWith("err-") && m.content)
      .map((m) => ({ role: m.role, content: m.content }))
      .slice(-20);

    setMessages((prev) => [...prev, userMsg]);
    setInput("");
    setLoading(true);
    setStreamingText("");
    setCurrentActions([]);
    setPendingConfirm(null);

    let accText = "";
    const collectedActions: Array<{ name: string; args: any }> = [];
    // done/error 事件已把回复落历史时置 true：finally 里的"断流兜底"不再重复追加
    const messagesHandledRef = { current: false };
    const flusher = createStreamFlusher((streamText) => setStreamingText(streamText), 120);

    try {
      await api.mindmaps.agentSSE(
        mindmapId,
        {
          message: text,
          selected_node_id: selectedNode?.id ?? null,
          history: historyToSend,
        },
        (ev: MindMapAgentSSEEvent) => {
          if (ev.type === "tool_call" && ev.name) {
            if (ev.needs_confirm) {
              // 所有导图写操作（增/改/扩展/删除）均须单次 confirm_seq 确认；
              // 缺失或非法编号直接中止流，避免悬空等待或发送 422。
              const seq = Number(ev.confirm_seq);
              if (!Number.isSafeInteger(seq) || seq <= 0) {
                abortRef.current?.abort();
                setLoading(false);
                setStreamingText("");
                setCurrentActions([]);
                setMessages((prev) => [
                  ...prev,
                  {
                    id: `err-${Date.now()}`,
                    role: "assistant",
                    content: "⚠️ 导图操作确认编号缺失，请重试。",
                  },
                ]);
                return;
              }
              const meta = confirmMetaOf(ev.name);
              setPendingConfirm({
                name: ev.name,
                seq,
                summary: ev.summary || "",
                label: meta.label,
                destructive: meta.destructive,
              });
              return;
            }
            collectedActions.push({ name: ev.name, args: ev.args });
            setCurrentActions([...collectedActions]);
          } else if (ev.type === "tool_result") {
            setPendingConfirm(null);
          } else if (ev.type === "tree_update" && ev.tree) {
            onTreeUpdate(ev.tree, ev.version);
          } else if (ev.type === "delta" && ev.text) {
            accText += ev.text;
            flusher.push(accText);
          } else if (ev.type === "done") {
            flusher.flushNow();
            messagesHandledRef.current = true;
            if (ev.tree) {
              onTreeUpdate(ev.tree, ev.version);
            }
            setMessages((prev) => [
              ...prev,
              {
                id: `asst-${Date.now()}`,
                role: "assistant",
                content: accText || "已完成导图结构调整。",
                actions: collectedActions.length > 0 ? collectedActions : undefined,
              },
            ]);
            setStreamingText("");
            setCurrentActions([]);
            setLoading(false);
          } else if (ev.type === "error") {
            flusher.flushNow();
            messagesHandledRef.current = true;
            setMessages((prev) => [
              ...prev,
              {
                id: `err-${Date.now()}`,
                role: "assistant",
                content: `⚠️ Agent 执行遇到了问题：${ev.detail || "未知异常"}`,
              },
            ]);
            setStreamingText("");
            setCurrentActions([]);
            setLoading(false);
          }
        },
        ctrl.signal
      );
    } catch (err: any) {
      if (err.name === "AbortError") {
        flusher.cancel();
      } else {
        flusher.flushNow();
        setMessages((prev) => [
          ...prev,
          {
            id: `err-${Date.now()}`,
            role: "assistant",
            content: `⚠️ 连接错误: ${err.message}`,
          },
        ]);
      }
    } finally {
      // 流意外干净结束（无 done/error 事件，如代理切断连接）时，
      // 已生成的部分回答也要落进历史，不能整段丢弃
      if (accText && ctrl.signal.aborted === false) {
        const wasHandled = messagesHandledRef.current;
        if (!wasHandled) {
          setMessages((prev) => [
            ...prev,
            {
              id: `asst-${Date.now()}`,
              role: "assistant",
              content: accText + "\n\n（连接中断，回答可能不完整）",
              actions: collectedActions.length > 0 ? collectedActions : undefined,
            },
          ]);
        }
      }
      if (!ctrl.signal.aborted) {
        setLoading(false);
        setStreamingText("");
        setCurrentActions([]);
      }
    }
  };

  const getActionLabel = (act: { name: string; args: any }) => {
    if (act.name === "add_nodes") {
      const count = act.args?.nodes?.length || 1;
      return `➕ Agent 新增了 ${count} 个概念分支`;
    }
    if (act.name === "delete_nodes") {
      const count = act.args?.node_ids?.length || 1;
      return `🗑️ Agent 修剪了 ${count} 个分支`;
    }
    if (act.name === "update_node") {
      return `✏️ Agent 重命名/更新了节点概念`;
    }
    if (act.name === "expand_branch") {
      return `🔍 Agent 深度展开了分支子概念`;
    }
    return `⚙️ Agent 优化了导图结构`;
  };

  const isVisible = mounted && !closing;

  return (
    <div
      className={`fixed right-0 top-0 z-40 flex h-full w-full sm:w-[380px] md:w-[420px] flex-col border-l border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 shadow-2xl transition-transform duration-300 ease-out transform ${
        isVisible ? "translate-x-0" : "translate-x-full"
      }`}
    >
      {/* 头部 */}
      <div className="flex items-center justify-between border-b border-gray-100 dark:border-gray-800 px-4 py-3 shrink-0">
        <div className="flex items-center gap-2">
          <span className="text-lg">🧠</span>
          <div>
            <div className="text-sm font-bold text-gray-900 dark:text-gray-100">
              导图伴学 Agent
            </div>
            {selectedNode && (
              <p className="text-[10px] text-gray-400 dark:text-gray-500 truncate max-w-[220px]">
                当前焦点：{selectedNode.title}
              </p>
            )}
          </div>
        </div>
        <div className="flex items-center gap-1.5">
          {messages.length > 1 && (
            <button
              type="button"
              onClick={handleClear}
              className="flex items-center gap-1 rounded px-2 py-1 text-[11px] text-gray-400 hover:text-gray-600 dark:hover:text-gray-300 hover:bg-gray-100 dark:hover:bg-gray-800 transition"
              title="清空当前对话历史"
            >
              <span>↺</span>
              <span className="hidden sm:inline">清空</span>
            </button>
          )}
          <button
            type="button"
            onClick={onClose}
            className="flex h-7 w-7 items-center justify-center rounded-md text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-800 transition"
            title="收起 Agent 面板"
          >
            ✕
          </button>
        </div>
      </div>

      {/* 快捷推荐指令条 */}
      <div className="flex items-center gap-1.5 overflow-x-auto px-3 py-2 border-b border-gray-100 dark:border-gray-800 bg-gray-50/50 dark:bg-gray-800/30 text-[11px] shrink-0 no-scrollbar">
        <button
          type="button"
          disabled={loading}
          onClick={() => handleSend(selectedNode ? `围绕「${selectedNode.title}」深入拆解 2 级核心机制` : "围绕主要核心机制进一步深入拆解")}
          className="rounded-full bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 px-2.5 py-0.5 text-gray-600 dark:text-gray-300 hover:border-brand-500 hover:text-brand-600 shrink-0 transition"
        >
          🔍 深度拆解
        </button>
        <button
          type="button"
          disabled={loading}
          onClick={() => handleSend("帮我精简合并当前思维导图，去除冗余分支")}
          className="rounded-full bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 px-2.5 py-0.5 text-gray-600 dark:text-gray-300 hover:border-brand-500 hover:text-brand-600 shrink-0 transition"
        >
          ✂️ 精简分支
        </button>
        <button
          type="button"
          disabled={loading}
          onClick={() => handleSend("根据我的学习认知画像，补充易混淆的对比分支")}
          className="rounded-full bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 px-2.5 py-0.5 text-gray-600 dark:text-gray-300 hover:border-brand-500 hover:text-brand-600 shrink-0 transition"
        >
          🧑‍🎓 画像适配
        </button>
      </div>

      {/* 对话消息区 */}
      <div className="flex-1 space-y-3 overflow-y-auto p-4 text-xs">
        {messages.map((m) => (
          <div
            key={m.id}
            className={`flex ${m.role === "user" ? "justify-end" : "justify-start"}`}
          >
            <div
              className={`max-w-[90%] rounded-xl px-3.5 py-2 leading-relaxed ${
                m.role === "user"
                  ? "bg-brand-600 text-white shadow-xs"
                  : "border border-gray-200 dark:border-gray-700 bg-gray-50/80 dark:bg-gray-800/60 text-gray-800 dark:text-gray-200 shadow-xs"
              }`}
            >
              {m.actions && m.actions.length > 0 && (
                <div className="mb-2 space-y-1">
                  {m.actions.map((act, i) => (
                    <span
                      key={i}
                      className="inline-flex items-center gap-1 rounded bg-brand-50 dark:bg-brand-950/60 border border-brand-200 dark:border-brand-800/60 px-2 py-0.5 text-[10px] text-brand-700 dark:text-brand-300 font-medium mr-1.5 mb-1"
                    >
                      {getActionLabel(act)}
                    </span>
                  ))}
                </div>
              )}
              {m.role === "user" ? (
                <p className="whitespace-pre-wrap">{m.content}</p>
              ) : (
                <div className="msg-md">
                  <MarkdownLite text={m.content} />
                </div>
              )}
            </div>
          </div>
        ))}

        {/* AI 写操作确认卡：增/改/扩展/删除均需确认，按操作区分文案与警示色 */}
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
                className={`text-[12px] font-medium ${
                  pendingConfirm.destructive
                    ? "text-red-700 dark:text-red-300"
                    : "text-amber-800 dark:text-amber-200"
                }`}
              >
                {pendingConfirm.destructive
                  ? "确认删除导图节点？（不可撤销）"
                  : `确认${pendingConfirm.label}？`}
              </p>
              {pendingConfirm.summary && (
                <p className="mt-1 max-h-24 overflow-y-auto break-all text-[11px] leading-relaxed text-gray-600 dark:text-gray-300">
                  {pendingConfirm.summary}
                </p>
              )}
              <div className="mt-2 flex items-center gap-1.5">
                <Button
                  className={
                    pendingConfirm.destructive
                      ? "bg-red-600 text-white hover:bg-red-700 !px-2.5 !py-1 text-[11px]"
                      : "bg-amber-600 text-white hover:bg-amber-700 !px-2.5 !py-1 text-[11px]"
                  }
                  disabled={confirmBusy}
                  onClick={() => void answerConfirm(true)}
                >
                  {pendingConfirm.destructive ? "确认删除" : "确认应用"}
                </Button>
                <Button
                  variant="ghost"
                  className="!px-2.5 !py-1 text-[11px]"
                  disabled={confirmBusy}
                  onClick={() => void answerConfirm(false)}
                >
                  跳过
                </Button>
              </div>
            </div>
          </div>
        )}

        {/* 正在执行的动态工具操作回显 */}
        {currentActions.length > 0 && (
          <div className="flex justify-start">
            <div className="space-y-1">
              {currentActions.map((act, i) => (
                <div
                  key={i}
                  className="flex items-center gap-1.5 rounded-lg border border-brand-200 dark:border-brand-800 bg-brand-50/70 dark:bg-brand-950/40 px-3 py-1.5 text-[11px] text-brand-700 dark:text-brand-300 animate-pulse font-mono"
                >
                  <Spinner className="h-3 w-3 border-brand-600" />
                  <span>{getActionLabel(act)}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* 流式文本打字机 */}
        {streamingText && (
          <div className="flex justify-start">
            <div className="msg-md max-w-[90%] rounded-xl border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/60 px-3.5 py-2 leading-relaxed text-gray-800 dark:text-gray-200 shadow-xs">
              <MarkdownLite text={streamingText} deferMath={loading} />
              <span className="inline-block h-3.5 w-1.5 ml-0.5 align-middle bg-brand-500 animate-pulse rounded-sm" />
            </div>
          </div>
        )}

        {loading && !streamingText && currentActions.length === 0 && (
          <div className="flex justify-start">
            <div className="flex items-center gap-2 rounded-xl border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/60 px-3 py-2 text-gray-500 dark:text-gray-400">
              <Spinner className="h-3.5 w-3.5" />
              <span>Agent 正在分析导图上下文并规划调整…</span>
            </div>
          </div>
        )}

        <div ref={bottomRef} />
      </div>

      {/* 底部输入框 */}
      <div className="border-t border-gray-100 dark:border-gray-800 p-3 bg-white dark:bg-gray-900 shrink-0">
        <div className="flex items-center gap-1.5">
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                handleSend();
              }
            }}
            placeholder={
              selectedNode
                ? `针对「${selectedNode.title}」下达修改指令…`
                : "用自然语言对导图下达增删改指令…"
            }
            disabled={loading}
            className="flex-1 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-800 px-3 py-1.5 text-xs text-gray-800 dark:text-gray-200 focus:outline-none focus:border-brand-500"
          />
          {loading ? (
            <Button
              className="!px-3 !py-1.5 text-xs font-semibold bg-red-600 text-white hover:bg-red-700"
              onClick={stopAgent}
            >
              停止
            </Button>
          ) : (
            <Button
              className="!px-3 !py-1.5 text-xs font-semibold"
              disabled={!input.trim()}
              onClick={() => handleSend()}
            >
              执行
            </Button>
          )}
        </div>
        <p className="mt-1.5 text-[10px] text-gray-400 dark:text-gray-500 text-center">
          支持模糊语义，如“把网络模型展开到物理层”、“添加常见握手失败原因”
        </p>
      </div>
      <ConfirmDialog
        open={confirmClear}
        title="清空对话历史"
        message="确定清空当前的 Agent 对话历史？导图结构不会被删除。"
        onCancel={() => setConfirmClear(false)}
        onConfirm={() => {
          setConfirmClear(false);
          doClear();
        }}
      />
    </div>
  );
}