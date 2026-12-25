// 题干预览：纯文本 + KaTeX 公式渲染（与题目卡同口径，不解析 Markdown，避免题干特殊字符被误解析）
import { useEffect, useRef } from "react";
import renderMathInElement from "katex/contrib/auto-render";

const KATEX_DELIMITERS = [
  { left: "$$", right: "$$", display: true },
  { left: "$", right: "$", display: false },
];

export default function MathText({
  text,
  className = "",
}: {
  text: string;
  className?: string;
}) {
  const ref = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    try {
      renderMathInElement(ref.current, {
        delimiters: KATEX_DELIMITERS,
        throwOnError: false,
      });
    } catch (err) {
      console.warn("KaTeX render error:", err);
    }
  }, [text]);
  return (
    <span ref={ref} className={`whitespace-pre-wrap ${className}`}>
      {text}
    </span>
  );
}
