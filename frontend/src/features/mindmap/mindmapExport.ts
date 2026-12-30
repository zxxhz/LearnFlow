// 纯前端思维导图导出引擎：自包含矢量 SVG 与 2x 高清 PNG
import { saveBlobAs } from "../../lib/api";
import type { MindMapCrossLink } from "../../lib/types";
import {
  BRANCH_COLORS,
  estimateVisualUnits,
  type LayoutResult,
  type PositionedNode,
  type TreeConnection,
} from "./mindmapLayout";

function escapeXml(str: string): string {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

export function sanitizeFilename(title: string): string {
  const cleaned = (title || "思维导图").replace(/[\\/:*?"<>|]+/g, "_").trim();
  return cleaned || "思维导图";
}

export interface CrossLinkGeometry {
  d: string;
  midX: number;
  midY: number;
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}

/** 计算跨分支连线 Bezier 路径与 t=0.5 标签锚点：
 *  - 水平分离明显时走正向平滑贝塞尔；
 *  - 同列/横向区间重叠时向外侧拱出（左侧分支向左拱，其余向右拱），避免穿卡与 S 形回环。 */
export function buildCrossLinkGeometry(
  src: PositionedNode,
  tgt: PositionedNode
): CrossLinkGeometry {
  const srcRight = src.x + src.width;
  const tgtRight = tgt.x + tgt.width;
  const y1 = src.y + src.height / 2;
  const y2 = tgt.y + tgt.height / 2;

  let x1: number;
  let x2: number;
  let cx1: number;
  let cx2: number;

  if (srcRight + 24 <= tgt.x) {
    x1 = srcRight;
    x2 = tgt.x;
    const dx = Math.max(44, (x2 - x1) * 0.45);
    cx1 = x1 + dx;
    cx2 = x2 - dx;
  } else if (tgtRight + 24 <= src.x) {
    x1 = src.x;
    x2 = tgtRight;
    const dx = Math.max(44, (x1 - x2) * 0.45);
    cx1 = x1 - dx;
    cx2 = x2 + dx;
  } else {
    // 同列或横向重叠：向外侧拱出
    const archLeft = src.side === "left" && tgt.side === "left";
    const dy = Math.abs(y2 - y1);
    const offset = Math.min(180, Math.max(68, dy * 0.28));
    if (archLeft) {
      const anchorX = Math.min(src.x, tgt.x) - offset;
      x1 = src.x;
      x2 = tgt.x;
      cx1 = anchorX;
      cx2 = anchorX;
    } else {
      const anchorX = Math.max(srcRight, tgtRight) + offset;
      x1 = srcRight;
      x2 = tgtRight;
      cx1 = anchorX;
      cx2 = anchorX;
    }
  }

  // 三次贝塞尔 t=0.5 精确中点
  const midX = 0.125 * x1 + 0.375 * cx1 + 0.375 * cx2 + 0.125 * x2;
  const midY = 0.125 * y1 + 0.375 * y1 + 0.375 * y2 + 0.125 * y2;
  const d = `M ${x1} ${y1} C ${cx1} ${y1}, ${cx2} ${y2}, ${x2} ${y2}`;

  return {
    d,
    midX,
    midY,
    minX: Math.min(x1, x2, cx1, cx2, midX - 60),
    maxX: Math.max(x1, x2, cx1, cx2, midX + 60),
    minY: Math.min(y1, y2, midY - 16),
    maxY: Math.max(y1, y2, midY + 16),
  };
}

/** 按视觉宽度把标题拆为 1-2 行（导出 SVG 用，超出部分末尾省略） */
function wrapText(text: string, maxUnits: number, maxLines: number): string[] {
  const raw = (text || "").trim();
  if (!raw) return [];
  const lines: string[] = [];
  let cur = "";
  let curUnits = 0;

  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    const u = estimateVisualUnits(ch);
    if (curUnits + u > maxUnits && cur.length > 0) {
      if (lines.length === maxLines - 1) {
        lines.push(cur.slice(0, Math.max(1, cur.length - 1)) + "…");
        return lines;
      }
      lines.push(cur);
      cur = ch;
      curUnits = u;
    } else {
      cur += ch;
      curUnits += u;
    }
  }
  if (cur) lines.push(cur);
  return lines;
}

/** 构建连接线的 SVG Bezier 路径 */
export function buildConnectionPath(c: TreeConnection): string {
  if (c.orientation === "vertical") {
    const dy = Math.max(24, Math.abs(c.y2 - c.y1) * 0.5);
    return `M ${c.x1} ${c.y1} C ${c.x1} ${c.y1 + dy}, ${c.x2} ${c.y2 - dy}, ${c.x2} ${c.y2}`;
  }
  const dir = c.side === "left" ? -1 : 1;
  const dx = Math.max(28, Math.abs(c.x2 - c.x1) * 0.48);
  return `M ${c.x1} ${c.y1} C ${c.x1 + dir * dx} ${c.y1}, ${c.x2 - dir * dx} ${c.y2}, ${c.x2} ${c.y2}`;
}

/** 按深度渐细线宽 */
export function connectionStrokeWidth(depth: number): number {
  if (depth === 0) return 3.2;
  if (depth === 1) return 2.2;
  return 1.6;
}

/** 构建标准自包含 SVG 字符串（全部内联样式，不依赖页面 CSS） */
export function buildMindMapSvgString(
  layout: LayoutResult,
  crossLinks: MindMapCrossLink[],
  options: { dark: boolean; title: string }
): { svg: string; width: number; height: number } {
  const { dark, title } = options;
  const padding = 48;
  const posMap = new Map<string, PositionedNode>(
    layout.positionedNodes.map((p) => [p.node.id, p])
  );

  // 预先计算跨分支连线几何并纳入 viewBox 边界，防止外拱曲线被裁切
  let minX = layout.bounds.minX;
  let maxX = layout.bounds.maxX;
  let minY = layout.bounds.minY;
  let maxY = layout.bounds.maxY;
  const resolvedLinks: Array<{ link: MindMapCrossLink; geo: CrossLinkGeometry; labelText: string; pillW: number }> = [];
  for (const link of crossLinks) {
    const src = posMap.get(link.sourceId);
    const tgt = posMap.get(link.targetId);
    if (!src || !tgt) continue;
    const geo = buildCrossLinkGeometry(src, tgt);
    const labelText = (link.label || "关联").slice(0, 14);
    const pillW = Math.max(48, Math.round(estimateVisualUnits(labelText) * 6.5 + 16));
    minX = Math.min(minX, geo.minX, geo.midX - pillW / 2 - 4);
    maxX = Math.max(maxX, geo.maxX, geo.midX + pillW / 2 + 4);
    minY = Math.min(minY, geo.minY);
    maxY = Math.max(maxY, geo.maxY);
    resolvedLinks.push({ link, geo, labelText, pillW });
  }

  const vbX = Math.floor(minX - padding);
  const vbY = Math.floor(minY - padding);
  const width = Math.max(320, Math.ceil(maxX - minX + padding * 2));
  const height = Math.max(220, Math.ceil(maxY - minY + padding * 2));

  const bgColor = dark ? "#0b1120" : "#f8fafc";
  const fontFamily =
    "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif";

  const parts: string[] = [];
  parts.push(
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="${vbX} ${vbY} ${width} ${height}" font-family="${fontFamily}">`
  );
  parts.push(`<title>${escapeXml(title || "思维导图")}</title>`);
  parts.push(
    `<defs>` +
      `<linearGradient id="lf-root-grad" x1="0%" y1="0%" x2="100%" y2="0%">` +
      `<stop offset="0%" stop-color="#4f46e5"/>` +
      `<stop offset="100%" stop-color="#6366f1"/>` +
      `</linearGradient>` +
      `<marker id="lf-cross-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">` +
      `<path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="#f59e0b"/>` +
      `</marker>` +
      `</defs>`
  );
  parts.push(`<rect x="${vbX}" y="${vbY}" width="${width}" height="${height}" fill="${bgColor}"/>`);

  // 1. 树分支贝塞尔曲线（渐细）
  for (const c of layout.connections) {
    const sw = connectionStrokeWidth(c.depth);
    parts.push(
      `<path d="${buildConnectionPath(c)}" fill="none" stroke="${c.color || "#94a3b8"}" stroke-width="${sw}" stroke-opacity="${dark ? "0.85" : "0.78"}" stroke-linecap="round"/>`
    );
  }

  // 2. 节点卡片
  for (const p of layout.positionedNodes) {
    const isRoot = p.depth === 0;
    const isBranch = p.depth === 1;
    const spec = BRANCH_COLORS[p.branchIndex] || BRANCH_COLORS[0];

    let fill = dark ? "#1e293b" : "#ffffff";
    let stroke = dark ? "#334155" : "#e2e8f0";
    let strokeW = 1;
    let titleFill = dark ? "#f1f5f9" : "#1e293b";
    let summaryFill = dark ? "#94a3b8" : "#64748b";

    if (isRoot) {
      fill = "url(#lf-root-grad)";
      stroke = "#4338ca";
      strokeW = 0;
      titleFill = "#ffffff";
    } else if (isBranch) {
      fill = dark ? spec.darkBg : spec.lightBg;
      stroke = spec.hex;
      strokeW = 2;
      titleFill = dark ? spec.darkText : spec.lightText;
    }

    parts.push(
      `<rect x="${p.x}" y="${p.y}" width="${p.width}" height="${p.height}" rx="12" fill="${fill}"${strokeW > 0 ? ` stroke="${stroke}" stroke-width="${strokeW}"` : ""}/>`
    );

    const hasMasteryDot =
      !isRoot && (p.node.mastery === "mastered" || p.node.mastery === "learning");
    let textStartX = p.x + (isRoot ? 16 : 12);
    const dotCenterX = textStartX + 4;
    if (hasMasteryDot) {
      textStartX += 14;
    }

    const fontSize = isRoot ? 14 : isBranch ? 13 : 12;
    const fontWeight = isRoot ? "700" : isBranch ? "600" : "500";
    const rightReserve = p.hasChildren && p.collapsed ? 30 : 12;
    const availW = Math.max(50, p.x + p.width - rightReserve - textStartX);
    const maxUnits = Math.max(8, availW / (fontSize * 0.54));
    const titleLines = wrapText(p.node.title || "未命名概念", maxUnits, 2);
    const summaryText = !isRoot ? (p.node.summary || "").trim() : "";
    const summaryLines = summaryText ? wrapText(summaryText, Math.max(8, availW / 5.4), 1) : [];

    const lineH = fontSize * 1.32;
    const blockH =
      titleLines.length * lineH + (summaryLines.length > 0 ? 14 : 0);
    const firstTitleY = p.y + (p.height - blockH) / 2 + fontSize * 0.88;
    let textY = firstTitleY;

    if (hasMasteryDot) {
      const dotColor = p.node.mastery === "mastered" ? "#10b981" : "#f59e0b";
      // 掌握度圆点与首行标题垂直居中对齐
      const dotCy = firstTitleY - fontSize * 0.35;
      parts.push(
        `<circle cx="${dotCenterX}" cy="${dotCy.toFixed(1)}" r="4" fill="${dotColor}"/>`
      );
    }

    for (const line of titleLines) {
      parts.push(
        `<text x="${textStartX}" y="${textY.toFixed(1)}" font-size="${fontSize}" font-weight="${fontWeight}" fill="${titleFill}">${escapeXml(line)}</text>`
      );
      textY += lineH;
    }
    if (summaryLines.length > 0) {
      parts.push(
        `<text x="${textStartX}" y="${(textY + 1).toFixed(1)}" font-size="10" fill="${summaryFill}">${escapeXml(summaryLines[0])}</text>`
      );
    }

    // 折叠计数胶囊
    if (p.hasChildren && p.collapsed) {
      const badgeLabel = `+${p.totalDescendants}`;
      const badgeW = Math.max(22, badgeLabel.length * 6.5 + 8);
      const bx = p.x + p.width - badgeW - 6;
      const by = p.y + p.height / 2 - 9;
      parts.push(
        `<rect x="${bx}" y="${by}" width="${badgeW}" height="18" rx="9" fill="${spec.hex}"/>`
      );
      parts.push(
        `<text x="${bx + badgeW / 2}" y="${by + 12.5}" text-anchor="middle" font-size="10" font-weight="700" fill="#ffffff">${escapeXml(badgeLabel)}</text>`
      );
    }
  }

  // 3. 跨分支虚线连线与关系标签（置于节点卡片之上，避免被节点遮挡）
  for (const { geo, labelText, pillW } of resolvedLinks) {
    parts.push(
      `<path d="${geo.d}" fill="none" stroke="#f59e0b" stroke-width="2" stroke-dasharray="6,4" stroke-opacity="0.92" marker-end="url(#lf-cross-arrow)"/>`
    );
    parts.push(
      `<rect x="${(geo.midX - pillW / 2).toFixed(1)}" y="${(geo.midY - 10).toFixed(1)}" width="${pillW}" height="20" rx="10" fill="${dark ? "#451a03" : "#fffbeb"}" stroke="#f59e0b" stroke-width="1.2"/>`
    );
    parts.push(
      `<text x="${geo.midX.toFixed(1)}" y="${(geo.midY + 3.5).toFixed(1)}" text-anchor="middle" font-size="10" font-weight="700" fill="${dark ? "#fcd34d" : "#92400e"}">${escapeXml(labelText)}</text>`
    );
  }

  parts.push(`</svg>`);
  return { svg: parts.join("\n"), width, height };
}

/** 导出矢量 SVG 文件 */
export async function exportMindMapSvg(
  layout: LayoutResult,
  crossLinks: MindMapCrossLink[],
  title: string,
  dark: boolean
): Promise<void> {
  const { svg } = buildMindMapSvgString(layout, crossLinks, { dark, title });
  const blob = new Blob([svg], { type: "image/svg+xml;charset=utf-8" });
  await saveBlobAs(blob, `${sanitizeFilename(title)}.svg`);
}

/** 导出 2x 高清 PNG 位图文件（单边限制 <= 8192px 防显存溢出） */
export async function exportMindMapPng(
  layout: LayoutResult,
  crossLinks: MindMapCrossLink[],
  title: string,
  dark: boolean
): Promise<void> {
  const { svg: svgStr, width: rawW, height: rawH } = buildMindMapSvgString(layout, crossLinks, { dark, title });

  const desiredScale = Math.min(2, Math.max(2, window.devicePixelRatio || 2));
  const maxSide = 8192;
  const scale = Math.min(desiredScale, maxSide / rawW, maxSide / rawH);
  const canvasW = Math.max(1, Math.round(rawW * scale));
  const canvasH = Math.max(1, Math.round(rawH * scale));

  const svgBlob = new Blob([svgStr], { type: "image/svg+xml;charset=utf-8" });
  const url = URL.createObjectURL(svgBlob);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("SVG 渲染为位图失败"));
      el.src = url;
    });

    const canvas = document.createElement("canvas");
    canvas.width = canvasW;
    canvas.height = canvasH;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("无法创建绘图上下文");
    ctx.scale(scale, scale);
    ctx.drawImage(img, 0, 0, rawW, rawH);

    const pngBlob = await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob(
        (b) => (b ? resolve(b) : reject(new Error("PNG 编码失败"))),
        "image/png"
      );
    });
    await saveBlobAs(pngBlob, `${sanitizeFilename(title)}.png`);
  } finally {
    URL.revokeObjectURL(url);
  }
}
