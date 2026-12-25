// 题干配图展示（v0.6.0）：仅渲染 data:image/... data URL，自适应最大宽高、圆角边框、点击放大、加载失败占位
import { useEffect, useState } from "react";

function validImages(images?: string[]): string[] {
  if (!Array.isArray(images)) return [];
  return images.filter((src) => typeof src === "string" && src.startsWith("data:image/"));
}

export default function BankQuestionImages({
  images,
  className = "",
  imgClassName = "",
}: {
  images?: string[];
  className?: string;
  imgClassName?: string;
}) {
  const [failed, setFailed] = useState<Record<string, boolean>>({});
  const [zoom, setZoom] = useState<string | null>(null);

  useEffect(() => {
    setFailed({});
  }, [images]);

  const list = validImages(images);
  if (list.length === 0) return null;

  return (
    <>
      <div className={`mt-2 flex flex-wrap items-start gap-2 ${className}`}>
        {list.map((src, i) =>
          failed[src] ? (
            <div
              key={i}
              className="flex h-16 items-center justify-center rounded-lg border border-dashed border-gray-300 px-3 text-[11px] text-gray-400 dark:border-gray-600 dark:text-gray-500"
            >
              图片加载失败
            </div>
          ) : (
            <img
              key={i}
              src={src}
              alt={`题干配图 ${i + 1}`}
              loading="lazy"
              onClick={() => setZoom(src)}
              onError={() => setFailed((prev) => ({ ...prev, [src]: true }))}
              className={`max-h-64 max-w-full cursor-zoom-in rounded-lg border border-gray-200 bg-white object-contain shadow-xs dark:border-gray-700 dark:bg-gray-800 ${imgClassName}`}
            />
          ),
        )}
      </div>
      {zoom && (
        <div
          className="fixed inset-0 z-[90] flex items-center justify-center bg-black/75 p-4"
          onClick={() => setZoom(null)}
          role="dialog"
          aria-label="查看题干配图大图"
        >
          <img
            src={zoom}
            alt="题干配图大图"
            className="max-h-[92vh] max-w-[94vw] rounded-lg bg-white object-contain shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          />
          <button
            type="button"
            onClick={() => setZoom(null)}
            className="absolute right-4 top-4 rounded-full bg-white/90 px-3 py-1 text-xs font-medium text-gray-800 hover:bg-white"
          >
            关闭 ✕
          </button>
        </div>
      )}
    </>
  );
}
