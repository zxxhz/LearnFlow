// 思维导图右下角交互式小地图：全图缩略预览 + 视口框 + 点击/拖拽快速漫游
import { useCallback, useRef, useState } from "react";
import { BRANCH_COLORS, type LayoutResult } from "./mindmapLayout";

interface Props {
  layout: LayoutResult;
  pan: { x: number; y: number };
  zoom: number;
  sideShift: number;
  viewportSize: { width: number; height: number };
  selectedNodeId: string | null;
  onPanTo: (worldX: number, worldY: number) => void;
  onCollapse?: () => void;
}

const MAP_W = 196;
const MAP_H = 124;
const PAD = 10;

export default function MindMapMinimap({
  layout,
  pan,
  zoom,
  sideShift,
  viewportSize,
  selectedNodeId,
  onPanTo,
  onCollapse,
}: Props) {
  const svgRef = useRef<SVGSVGElement>(null);
  const [dragging, setDragging] = useState(false);

  const { bounds, positionedNodes, connections } = layout;
  const worldW = Math.max(200, bounds.maxX - bounds.minX);
  const worldH = Math.max(140, bounds.maxY - bounds.minY);
  const worldPad = 40;
  const minX = bounds.minX - worldPad;
  const minY = bounds.minY - worldPad;
  const totalW = worldW + worldPad * 2;
  const totalH = worldH + worldPad * 2;

  const scale = Math.min((MAP_W - PAD * 2) / totalW, (MAP_H - PAD * 2) / totalH);
  const offsetX = (MAP_W - totalW * scale) / 2;
  const offsetY = (MAP_H - totalH * scale) / 2;

  const toMiniX = (wx: number) => (wx - minX) * scale + offsetX;
  const toMiniY = (wy: number) => (wy - minY) * scale + offsetY;

  const toWorldCoords = useCallback(
    (clientX: number, clientY: number) => {
      const rect = svgRef.current?.getBoundingClientRect();
      if (!rect) return null;
      const mx = clientX - rect.left;
      const my = clientY - rect.top;
      return {
        wx: (mx - offsetX) / scale + minX,
        wy: (my - offsetY) / scale + minY,
      };
    },
    [minX, minY, offsetX, offsetY, scale]
  );

  // 当前主画布视口在世界坐标系下的范围
  const safeZoom = Math.max(0.1, zoom);
  const viewWorldX = (0 - (pan.x + sideShift)) / safeZoom;
  const viewWorldY = (0 - pan.y) / safeZoom;
  const viewWorldW = (viewportSize.width || 800) / safeZoom;
  const viewWorldH = (viewportSize.height || 500) / safeZoom;

  const rectX = toMiniX(viewWorldX);
  const rectY = toMiniY(viewWorldY);
  const rectW = Math.max(8, viewWorldW * scale);
  const rectH = Math.max(6, viewWorldH * scale);

  const handlePointerDown = (e: React.PointerEvent<SVGSVGElement>) => {
    e.stopPropagation();
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
    const w = toWorldCoords(e.clientX, e.clientY);
    if (w) onPanTo(w.wx, w.wy);
  };

  const handlePointerMove = (e: React.PointerEvent<SVGSVGElement>) => {
    if (!dragging) return;
    e.stopPropagation();
    const w = toWorldCoords(e.clientX, e.clientY);
    if (w) onPanTo(w.wx, w.wy);
  };

  const handlePointerUp = (e: React.PointerEvent<SVGSVGElement>) => {
    if (dragging) {
      try {
        e.currentTarget.releasePointerCapture(e.pointerId);
      } catch {
        /* ignore */
      }
      setDragging(false);
    }
  };

  return (
    <div
      className="group relative rounded-xl border border-gray-200 dark:border-gray-700 bg-white/90 dark:bg-gray-900/90 backdrop-blur shadow-md overflow-hidden select-none"
      style={{ width: MAP_W, height: MAP_H }}
      title="点击或拖动小地图快速跳转视角"
    >
      <svg
        ref={svgRef}
        width={MAP_W}
        height={MAP_H}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
        className={`block ${dragging ? "cursor-grabbing" : "cursor-crosshair"}`}
      >
        {/* 连线骨架 */}
        {connections.map((c) => (
          <line
            key={c.id}
            x1={toMiniX(c.x1)}
            y1={toMiniY(c.y1)}
            x2={toMiniX(c.x2)}
            y2={toMiniY(c.y2)}
            stroke={c.color}
            strokeOpacity="0.45"
            strokeWidth="1"
          />
        ))}
        {/* 节点色块 */}
        {positionedNodes.map((p) => {
          const isRoot = p.depth === 0;
          const isSelected = p.node.id === selectedNodeId;
          const spec = BRANCH_COLORS[p.branchIndex] || BRANCH_COLORS[0];
          const fill = isRoot
            ? "#4f46e5"
            : isSelected
            ? "#2563eb"
            : p.depth === 1
            ? spec.hex
            : "#94a3b8";
          return (
            <rect
              key={p.node.id}
              x={toMiniX(p.x)}
              y={toMiniY(p.y)}
              width={Math.max(4, p.width * scale)}
              height={Math.max(2.5, p.height * scale)}
              rx="1.5"
              fill={fill}
              fillOpacity={isRoot || isSelected ? 0.95 : 0.72}
            />
          );
        })}
        {/* 当前视口框 */}
        <rect
          x={rectX}
          y={rectY}
          width={rectW}
          height={rectH}
          rx="2"
          fill="rgba(79, 70, 229, 0.08)"
          stroke="#4f46e5"
          strokeWidth="1.25"
        />
      </svg>

      {onCollapse && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onCollapse();
          }}
          aria-label="收起小地图"
          title="收起小地图"
          className="absolute right-1 top-1 flex h-5 w-5 items-center justify-center rounded bg-white/80 dark:bg-gray-800/80 text-[10px] text-gray-500 hover:text-gray-800 dark:hover:text-gray-100 opacity-0 group-hover:opacity-100 transition"
        >
          ✕
        </button>
      )}
    </div>
  );
}
