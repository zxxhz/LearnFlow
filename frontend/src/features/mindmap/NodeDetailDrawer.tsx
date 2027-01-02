// 节点详情抽屉：面包屑层级定位、Markdown 知识深入剖析、AI Agent 针对性生成与多轮专属追问
import { useEffect, useMemo, useRef, useState } from "react";
import type { MindMapCrossLink, MindMapNode, MindMapNodeDetailSSEEvent, MindMapNodeQASSEEvent } from "../../lib/types";
import { api } from "../../lib/api";
import { findNodeInTree } from "../../lib/mindmap";
import { Button, ConfirmDialog, Spinner, Textarea } from "../../components/ui";
import LlmSetupBanner from "../../components/LlmSetupBanner";
import MarkdownLite from "../../components/MarkdownLite";
import FontSizeControl from "../../components/FontSizeControl";
import { useFontSize } from "../../lib/fontSize";
import { createStreamFlusher } from "../../lib/streamFlusher";

const DETAIL_FOCUS_PRESETS = [
  { label: "通俗类比", instruction: "多用生活或工程类比把抽象概念讲透，并扣回严谨定义。" },
  { label: "推导与代码", instruction: "给出完整的公式推导步骤或可运行的精炼代码示例。" },
  { label: "易错点对比", instruction: "重点列出易混淆的相邻概念对比表与常见踩坑点。" },
];

interface Props {
  mindmapId: string;
  rootNode: MindMapNode;
  nodeId: string | null;
  closing?: boolean;
  onClose: () => void;
  onNodeUpdate: (nodeId: string, updates: Partial<MindMapNode>, version?: number) => void;
  /** 打开"添加子分支"模态框（画布 hover 工具栏在触屏上不可达，抽屉内提供常显入口） */
  onAddChild?: (nodeId: string) => void;
  /** 删除该分支（含确认） */
  onDelete?: (nodeId: string) => void;
  crossLinks?: MindMapCrossLink[];
  onStartLink?: (nodeId: string) => void;
  onUpdateLink?: (linkId: string, label: string) => void;
  onDeleteLink?: (linkId: string) => void;
  onSelectNode?: (nodeId: string) => void;
}

function getNodePath(node: MindMapNode, targetId: string, current: string[] = []): string[] | null {
  const next = [...current, node.title];
  if (node.id === targetId) return next;
  for (const c of node.children || []) {
    const p = getNodePath(c, targetId, next);
    if (p) return p;
  }
  return null;
}

export default function NodeDetailDrawer({
  mindmapId,
  rootNode,
  nodeId,
  closing = false,
  onClose,
  onNodeUpdate,
  onAddChild,
  onDelete,
  crossLinks = [],
  onStartLink,
  onUpdateLink,
  onDeleteLink,
  onSelectNode,
}: Props) {
  const [mounted, setMounted] = useState(false);
  const { fontSize, setFontSize } = useFontSize("course");

  const targetNode = useMemo(() => {
    if (!nodeId) return null;
    return findNodeInTree(rootNode, nodeId);
  }, [rootNode, nodeId]);

  const breadcrumbs = useMemo(() => {
    if (!nodeId) return [];
    return getNodePath(rootNode, nodeId) || [];
  }, [rootNode, nodeId]);

  const connectedLinks = useMemo(() => {
    if (!nodeId || !crossLinks) return [];
    return crossLinks.filter((l) => l.sourceId === nodeId || l.targetId === nodeId);
  }, [nodeId, crossLinks]);

  // 编辑态
  const [isEditingTitle, setIsEditingTitle] = useState(false);
  const [titleDraft, setTitleDraft] = useState("");
  const [summaryDraft, setSummaryDraft] = useState("");

  // AI 深度生成解析状态
  const [generatingDetail, setGeneratingDetail] = useState(false);
  const [genInstruction, setGenInstruction] = useState("");
  const [streamingDetailText, setStreamingDetailText] = useState("");
  const [detailErr, setDetailErr] = useState("");
  const detailAbortRef = useRef<AbortController | null>(null);

  // 专属追问状态
  const [qaInput, setQaInput] = useState("");
  const [qaLoading, setQaLoading] = useState(false);
  const [qaStreaming, setQaStreaming] = useState("");
  const [qaHistory, setQaHistory] = useState<Array<{ role: "user" | "assistant"; content: string }>>([]);
  const qaAbortRef = useRef<AbortController | null>(null);
  const qaBottomRef = useRef<HTMLDivElement>(null);

  // 横向连线编辑 / 删除确认
  const [editingLinkId, setEditingLinkId] = useState<string | null>(null);
  const [editingLinkLabel, setEditingLinkLabel] = useState("");
  const [pendingDeleteLink, setPendingDeleteLink] = useState<MindMapCrossLink | null>(null);

  useEffect(() => {
    const t = setTimeout(() => setMounted(true), 20);
    return () => clearTimeout(t);
  }, []);

  useEffect(() => {
    if (targetNode) {
      setTitleDraft(targetNode.title);
      setSummaryDraft(targetNode.summary || "");
      setIsEditingTitle(false);
      setStreamingDetailText("");
      setDetailErr("");
      setQaHistory([]);
      setQaStreaming("");
    }
  }, [targetNode?.id]);

  // 切换目标节点或卸载时中断进行中的流，防止节点 A 的解析串台写入节点 B
  useEffect(() => {
    return () => {
      detailAbortRef.current?.abort();
      qaAbortRef.current?.abort();
    };
  }, [targetNode?.id]);

  useEffect(() => {
    qaBottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [qaHistory.length, qaStreaming]);

  // Esc 快捷键由 MindMapCanvasPage 统一处理（优先收起抽屉/Agent 面板），此处不再重复监听

  if (!targetNode || !nodeId) return null;

  const isVisible = mounted && !closing;

  // 触发 AI 深度生成
  const handleGenerateDetail = async () => {
    detailAbortRef.current?.abort();
    const ctrl = new AbortController();
    detailAbortRef.current = ctrl;

    setGeneratingDetail(true);
    setStreamingDetailText("");
    setDetailErr("");

    let acc = "";
    const flusher = createStreamFlusher((text) => setStreamingDetailText(text), 120);
    try {
      await api.mindmaps.nodeDetailSSE(
        mindmapId,
        nodeId,
        { instruction: genInstruction.trim() },
        (ev: MindMapNodeDetailSSEEvent) => {
          if (ev.type === "delta" && ev.text) {
            acc += ev.text;
            flusher.push(acc);
          } else if (ev.type === "done") {
            flusher.flushNow();
            // 仅用累计正文落节点：ev.detail 可能是错误说明等非正文文案，
            // acc 为空时保持节点原值，不把兜底文案写进正文
            if (acc) {
              onNodeUpdate(nodeId, { detail: acc }, ev.version);
            }
            setStreamingDetailText("");
            setGeneratingDetail(false);
          } else if (ev.type === "error") {
            flusher.flushNow();
            setDetailErr(ev.detail || "生成解析失败");
            setGeneratingDetail(false);
          }
        },
        ctrl.signal
      );
    } catch (err: any) {
      flusher.cancel();
      if (err.name !== "AbortError") {
        setDetailErr(err.message || "请求失败");
      }
    } finally {
      setGeneratingDetail(false);
    }
  };

  // 触发专属追问
  const handleSendQa = async () => {
    const q = qaInput.trim();
    if (!q || qaLoading) return;

    qaAbortRef.current?.abort();
    const ctrl = new AbortController();
    qaAbortRef.current = ctrl;

    setQaInput("");
    setQaLoading(true);
    setQaStreaming("");

    const newHist = [...qaHistory, { role: "user" as const, content: q }];
    setQaHistory(newHist);

    let acc = "";
    const flusher = createStreamFlusher((text) => setQaStreaming(text), 120);
    try {
      await api.mindmaps.nodeQASSE(
        mindmapId,
        nodeId,
        { question: q, history: qaHistory },
        (ev: MindMapNodeQASSEEvent) => {
          if (ev.type === "delta" && ev.text) {
            acc += ev.text;
            flusher.push(acc);
          } else if (ev.type === "done") {
            flusher.flushNow();
            if (acc) {
              setQaHistory([...newHist, { role: "assistant", content: acc }]);
            }
            setQaStreaming("");
            setQaLoading(false);
          } else if (ev.type === "error") {
            flusher.flushNow();
            setQaHistory([...newHist, { role: "assistant", content: "⚠️ 问答遇到异常，请稍后重试。" }]);
            setQaStreaming("");
            setQaLoading(false);
          }
        },
        ctrl.signal
      );
    } catch (err: any) {
      flusher.cancel();
      if (err.name !== "AbortError") {
        setQaHistory([...newHist, { role: "assistant", content: `⚠️ 连接错误: ${err.message}` }]);
      }
    } finally {
      setQaLoading(false);
      setQaStreaming("");
    }
  };

  const currentDetail = streamingDetailText || targetNode.detail;

  return (
    <div
      className={`fixed right-0 top-0 z-40 flex h-full w-full flex-col border-l border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 shadow-2xl sm:w-[460px] xl:w-[500px] transition-transform duration-300 ease-out transform drawer-content-root ${
        isVisible ? "translate-x-0" : "translate-x-full"
      }`}
      style={{
        "--course-font-size": `${fontSize}px`,
      } as React.CSSProperties}
    >
      {/* 头部：面包屑定位、字号控制与关闭按钮 */}
      <div className="flex items-center justify-between gap-2 border-b border-gray-100 dark:border-gray-800 px-4 py-2.5 shrink-0">
        <div className="flex items-center gap-1.5 overflow-hidden text-xs text-gray-500 dark:text-gray-400 min-w-0">
          <span className="shrink-0 text-brand-600 dark:text-brand-400 font-semibold">节点详情</span>
          <span>·</span>
          <div className="truncate font-mono text-[11px]" title={breadcrumbs.join(" > ")}>
            {breadcrumbs.join(" > ")}
          </div>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          <FontSizeControl
            value={fontSize}
            onChange={setFontSize}
            defaultValue={16}
            className="!shadow-none"
          />
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭节点详情"
            className="flex h-7 w-7 items-center justify-center rounded-md text-gray-400 dark:text-gray-500 hover:bg-gray-100 dark:hover:bg-gray-800 hover:text-gray-600 dark:hover:text-gray-300 transition"
            title="关闭 (Esc)"
          >
            ✕
          </button>
        </div>
      </div>

      {/* 滚动容器 */}
      <div className="flex-1 space-y-4 overflow-y-auto p-4">
        {/* 概念标题卡片 */}
        <div className="rounded-xl border border-gray-200 dark:border-gray-700/80 bg-gray-50/60 dark:bg-gray-800/40 p-3.5">
          <div className="mb-2 flex flex-wrap items-center gap-1.5">
            {onAddChild && nodeId && (
              <button
                type="button"
                onClick={() => onAddChild(nodeId)}
                className="rounded-lg border border-brand-200 dark:border-brand-800 bg-white dark:bg-gray-800 px-2 py-1 text-[11px] font-medium text-brand-700 dark:text-brand-300 hover:bg-brand-50 dark:hover:bg-brand-900/40 transition"
              >
                ＋ 添加子分支
              </button>
            )}
            {onStartLink && nodeId && (
              <button
                type="button"
                onClick={() => {
                  onClose();
                  onStartLink(nodeId);
                }}
                className="rounded-lg border border-amber-200 dark:border-amber-800 bg-white dark:bg-gray-800 px-2 py-1 text-[11px] font-medium text-amber-700 dark:text-amber-300 hover:bg-amber-50 dark:hover:bg-amber-900/40 transition"
                title="以此概念为起点，连接到其他分支概念"
              >
                🔗 建立横向连线
              </button>
            )}
            {onDelete && nodeId && rootNode.id !== nodeId && (
              <button
                type="button"
                onClick={() => onDelete(nodeId)}
                className="rounded-lg border border-red-200 dark:border-red-900/60 bg-white dark:bg-gray-800 px-2 py-1 text-[11px] font-medium text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950/40 transition"
              >
                🗑 删除此分支
              </button>
            )}
          </div>
          {/* 学习掌握状态三态切换 */}
          <div className="mb-2.5 flex flex-wrap items-center gap-1.5 text-[11px]">
            <span className="text-gray-500 dark:text-gray-400 mr-0.5">掌握状态：</span>
            {(
              [
                { key: "unlearned", label: "未学", cls: "border-gray-300 bg-gray-100 text-gray-700 dark:border-gray-600 dark:bg-gray-700 dark:text-gray-200" },
                { key: "learning", label: "学习中", cls: "border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-700 dark:bg-amber-950/50 dark:text-amber-300" },
                { key: "mastered", label: "已掌握", cls: "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300" },
              ] as const
            ).map((st) => {
              const active = (targetNode.mastery ?? "unlearned") === st.key;
              return (
                <button
                  key={st.key}
                  type="button"
                  onClick={() => onNodeUpdate(nodeId, { mastery: st.key })}
                  className={`rounded-full border px-2 py-0.5 font-medium transition ${
                    active
                      ? st.cls
                      : "border-gray-200 bg-white text-gray-400 hover:text-gray-700 dark:border-gray-700 dark:bg-gray-800 dark:text-gray-500 dark:hover:text-gray-300"
                  }`}
                >
                  {st.label}
                </button>
              );
            })}
          </div>
          {isEditingTitle ? (
            <div className="space-y-2">
              <input
                type="text"
                value={titleDraft}
                onChange={(e) => setTitleDraft(e.target.value)}
                placeholder="概念名称"
                className="w-full rounded-md border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-2.5 py-1 text-sm font-semibold text-gray-900 dark:text-gray-100 focus:outline-none focus:border-brand-500"
              />
              <input
                type="text"
                value={summaryDraft}
                onChange={(e) => setSummaryDraft(e.target.value)}
                placeholder="简明要点说明（可选）"
                className="w-full rounded-md border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-2.5 py-1 text-xs text-gray-600 dark:text-gray-300 focus:outline-none focus:border-brand-500"
              />
              <div className="flex justify-end gap-1.5 pt-1">
                <Button
                  variant="ghost"
                  className="!px-2 !py-0.5 text-xs"
                  onClick={() => setIsEditingTitle(false)}
                >
                  取消
                </Button>
                <Button
                  className="!px-2.5 !py-0.5 text-xs"
                  onClick={() => {
                    onNodeUpdate(nodeId, {
                      title: titleDraft.trim() || targetNode.title,
                      summary: summaryDraft.trim(),
                    });
                    setIsEditingTitle(false);
                  }}
                >
                  保存
                </Button>
              </div>
            </div>
          ) : (
            <div>
              <div className="flex items-start justify-between gap-2">
                <h2 className="text-base font-bold text-gray-900 dark:text-gray-100">
                  {targetNode.title}
                </h2>
                <button
                  type="button"
                  onClick={() => setIsEditingTitle(true)}
                  className="text-xs text-gray-400 hover:text-brand-600 dark:hover:text-brand-400"
                  title="修改名称与摘要"
                >
                  ✏️
                </button>
              </div>
              {targetNode.summary ? (
                <p className="mt-1 text-xs text-gray-500 dark:text-gray-400 leading-relaxed">
                  {targetNode.summary}
                </p>
              ) : (
                <p className="mt-1 text-[11px] text-gray-400 dark:text-gray-500 italic">
                  （暂无简明要点，可点击编辑添加）
                </p>
              )}
            </div>
          )}
        </div>

        {/* 跨分支横向网状关联关系 */}
        {connectedLinks.length > 0 && (
          <div className="rounded-xl border border-amber-200/80 dark:border-amber-900/50 bg-amber-50/40 dark:bg-amber-950/20 p-3.5 text-xs space-y-2">
            <div className="flex items-center justify-between font-semibold text-amber-900 dark:text-amber-200">
              <span className="flex items-center gap-1.5">
                <span>🔗</span>
                <span>跨分支横向概念网络 ({connectedLinks.length})</span>
              </span>
            </div>
            <div className="space-y-1.5">
              {connectedLinks.map((l) => {
                const isSource = l.sourceId === nodeId;
                const partnerId = isSource ? l.targetId : l.sourceId;
                const partnerNode = findNodeInTree(rootNode, partnerId);
                const isEditingLink = editingLinkId === l.id;
                return (
                  <div
                    key={l.id}
                    className="flex items-center justify-between gap-2 rounded-lg bg-white/90 dark:bg-gray-800/90 border border-amber-200/60 dark:border-amber-900/40 px-2.5 py-1.5 shadow-2xs"
                  >
                    {isEditingLink ? (
                      <div className="flex flex-1 items-center gap-1.5">
                        <input
                          type="text"
                          value={editingLinkLabel}
                          onChange={(e) => setEditingLinkLabel(e.target.value)}
                          onKeyDown={(e) => {
                            e.stopPropagation();
                            if (e.key === "Enter" && editingLinkLabel.trim()) {
                              onUpdateLink?.(l.id, editingLinkLabel.trim());
                              setEditingLinkId(null);
                            } else if (e.key === "Escape") {
                              setEditingLinkId(null);
                            }
                          }}
                          placeholder="关系标签"
                          autoFocus
                          className="min-w-0 flex-1 rounded border border-amber-400 bg-white dark:bg-gray-900 px-2 py-0.5 text-[11px] text-gray-800 dark:text-gray-100 outline-none"
                        />
                        <button
                          type="button"
                          disabled={!editingLinkLabel.trim()}
                          onClick={() => {
                            if (editingLinkLabel.trim()) {
                              onUpdateLink?.(l.id, editingLinkLabel.trim());
                            }
                            setEditingLinkId(null);
                          }}
                          className="rounded bg-amber-500 px-1.5 py-0.5 text-[10px] font-medium text-white hover:bg-amber-600 disabled:opacity-50"
                        >
                          保存
                        </button>
                        <button
                          type="button"
                          onClick={() => setEditingLinkId(null)}
                          className="text-[10px] text-gray-400 hover:text-gray-600"
                        >
                          取消
                        </button>
                      </div>
                    ) : (
                      <>
                        <div className="flex items-center gap-1.5 truncate">
                          <span className="rounded bg-amber-100 dark:bg-amber-900/60 px-1.5 py-0.5 text-[10px] font-bold text-amber-800 dark:text-amber-300 shrink-0">
                            {l.label}
                          </span>
                          <span className="text-[11px] text-gray-400">
                            {isSource ? "➔" : "⬅"}
                          </span>
                          <button
                            type="button"
                            onClick={() => onSelectNode?.(partnerId)}
                            className="truncate text-gray-800 dark:text-gray-200 hover:text-brand-600 dark:hover:text-brand-400 font-medium hover:underline text-left"
                            title="点击聚焦该关联概念"
                          >
                            {partnerNode?.title ?? "关联概念"}
                          </button>
                        </div>
                        <div className="flex items-center gap-0.5 shrink-0">
                          {onUpdateLink && (
                            <button
                              type="button"
                              onClick={() => {
                                setEditingLinkId(l.id);
                                setEditingLinkLabel(l.label);
                              }}
                              className="text-gray-400 hover:text-amber-600 text-[11px] px-1"
                              title="编辑关联标签"
                              aria-label="编辑关联标签"
                            >
                              ✏️
                            </button>
                          )}
                          {onDeleteLink && (
                            <button
                              type="button"
                              onClick={() => setPendingDeleteLink(l)}
                              className="text-gray-400 hover:text-red-600 text-xs px-1"
                              title="删除关联连线"
                              aria-label="删除关联连线"
                            >
                              ✕
                            </button>
                          )}
                        </div>
                      </>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        )}

        {/* 详细知识点剖析板块 */}
        <div className="rounded-xl border border-gray-200 dark:border-gray-700/80 bg-white dark:bg-gray-800/40 p-4 shadow-2xs space-y-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-gray-800 dark:text-gray-200">
              <span>📖</span>
              <span>深度知识点剖析</span>
            </div>
            <Button
              variant="secondary"
              className="!px-2.5 !py-1 text-xs font-medium text-brand-700 dark:text-brand-300 shadow-2xs"
              disabled={generatingDetail}
              onClick={handleGenerateDetail}
            >
              {generatingDetail ? (
                <>
                  <Spinner className="mr-1 h-3 w-3" /> 正在生成…
                </>
              ) : currentDetail ? (
                "重新生成剖析"
              ) : (
                "✨ 生成深度剖析"
              )}
            </Button>
          </div>

          {/* 剖析侧重点引导芯片与自定义要求 */}
          <div className="space-y-1.5">
            <div className="flex flex-wrap items-center gap-1.5">
              {DETAIL_FOCUS_PRESETS.map((preset) => {
                const active = genInstruction.trim() === preset.instruction;
                return (
                  <button
                    key={preset.label}
                    type="button"
                    aria-pressed={active}
                    disabled={generatingDetail}
                    onClick={() =>
                      setGenInstruction((prev) =>
                        prev.trim() === preset.instruction ? "" : preset.instruction
                      )
                    }
                    className={`rounded-full border px-2.5 py-0.5 text-[11px] transition disabled:opacity-50 ${
                      active
                        ? "border-brand-500 bg-brand-50 text-brand-700 dark:bg-brand-950/60 dark:text-brand-300 font-medium"
                        : "border-gray-200 dark:border-gray-700 bg-gray-50/70 dark:bg-gray-800/60 text-gray-600 dark:text-gray-300 hover:border-brand-400"
                    }`}
                  >
                    {preset.label}
                  </button>
                );
              })}
            </div>
            <input
              type="text"
              value={genInstruction}
              disabled={generatingDetail}
              onChange={(e) => setGenInstruction(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  handleGenerateDetail();
                }
              }}
              placeholder="可选：指定剖析侧重点，如偏重面试 / 底层实现…"
              className="w-full rounded-md border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-2.5 py-1 text-[11px] text-gray-700 dark:text-gray-200 focus:outline-none focus:border-brand-500 disabled:opacity-60"
            />
          </div>

          {detailErr && (
            <div className="rounded-lg bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-800 p-2 text-xs text-red-600 dark:text-red-400">
              {detailErr}
            </div>
          )}

          <LlmSetupBanner featureName="AI 节点深入剖析与追问" className="!py-2 !text-xs" />

          {currentDetail ? (
            <div className="msg-md text-xs leading-relaxed text-gray-800 dark:text-gray-200 bg-gray-50/50 dark:bg-gray-900/40 rounded-lg p-3 border border-gray-100 dark:border-gray-800">
              <MarkdownLite text={currentDetail} deferMath={generatingDetail} />
              {generatingDetail && (
                <span className="inline-block h-3.5 w-1.5 ml-0.5 align-middle bg-brand-500 animate-pulse rounded-sm" />
              )}
            </div>
          ) : (
            <div className="rounded-lg border border-dashed border-gray-200 dark:border-gray-700 p-5 text-center text-xs text-gray-400 dark:text-gray-500">
              <p>该节点尚未生成剖析文档，可选择上方侧重点后点击「生成深度剖析」。</p>
            </div>
          )}
        </div>

        {/* 专属节点问答互动区 */}
        <div className="rounded-xl border border-gray-200 dark:border-gray-700/80 bg-white dark:bg-gray-800/40 p-4 shadow-2xs space-y-3">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-gray-800 dark:text-gray-200">
            <span>💬</span>
            <span>关于「{targetNode.title}」专属问答</span>
          </div>

          <div className="space-y-2.5 max-h-72 overflow-y-auto pr-1">
            {qaHistory.length === 0 && !qaStreaming && (
              <p className="text-[11px] text-gray-400 dark:text-gray-500 italic py-2">
                对这个概念有什么卡点或疑问？随时在下方输入向伴学助教提问。
              </p>
            )}
            {qaHistory.map((msg, i) => (
              <div
                key={i}
                className={`flex ${msg.role === "user" ? "justify-end" : "justify-start"}`}
              >
                <div
                  className={`max-w-[90%] rounded-xl px-3 py-1.5 text-xs leading-relaxed ${
                    msg.role === "user"
                      ? "bg-brand-600 text-white"
                      : "border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/60 text-gray-800 dark:text-gray-200"
                  }`}
                >
                  {msg.role === "user" ? (
                    <p className="whitespace-pre-wrap">{msg.content}</p>
                  ) : (
                    <MarkdownLite text={msg.content} />
                  )}
                </div>
              </div>
            ))}
            {qaStreaming && (
              <div className="flex justify-start">
                <div className="msg-md max-w-[90%] rounded-xl border border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/60 px-3 py-1.5 text-xs text-gray-800 dark:text-gray-200">
                  <MarkdownLite text={qaStreaming} deferMath={qaLoading} />
                  <span className="inline-block h-3 w-1.5 ml-0.5 align-middle bg-brand-500 animate-pulse rounded-sm" />
                </div>
              </div>
            )}
            <div ref={qaBottomRef} />
          </div>

          <div className="flex items-center gap-1.5 pt-1 border-t border-gray-100 dark:border-gray-800">
            <input
              type="text"
              value={qaInput}
              onChange={(e) => setQaInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  handleSendQa();
                }
              }}
              placeholder="就该概念向助教提问…"
              disabled={qaLoading}
              className="flex-1 rounded-md border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-2.5 py-1 text-xs text-gray-800 dark:text-gray-200 focus:outline-none focus:border-brand-500"
            />
            <Button
              className="!px-3 !py-1 text-xs"
              disabled={qaLoading || !qaInput.trim()}
              onClick={handleSendQa}
            >
              {qaLoading ? <Spinner className="h-3 w-3 border-white/40" /> : "提问"}
            </Button>
          </div>
        </div>
      </div>

      <ConfirmDialog
        open={pendingDeleteLink !== null}
        title="删除关联关系"
        message={`删除横向关联关系「${pendingDeleteLink?.label ?? ""}」？`}
        onCancel={() => setPendingDeleteLink(null)}
        onConfirm={() => {
          if (pendingDeleteLink) onDeleteLink?.(pendingDeleteLink.id);
          setPendingDeleteLink(null);
        }}
      />
    </div>
  );
}
