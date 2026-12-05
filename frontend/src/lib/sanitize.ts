// SVG 字符串净化（defense-in-depth）：使用 DOMParser + 白名单过滤，
// 剔除 <script>/<foreignObject>/<iframe>/<object>/<embed>、所有 on* 事件属性与危险协议 URI，
// 仅保留安全的数学/Matplotlib SVG 元素与属性。
const ALLOWED_SVG_TAGS = new Set([
  "svg",
  "g",
  "defs",
  "clippath",
  "path",
  "rect",
  "circle",
  "ellipse",
  "line",
  "polyline",
  "polygon",
  "text",
  "tspan",
  "use",
  "style",
  "title",
  "desc",
  "lineargradient",
  "radialgradient",
  "stop",
  "pattern",
  "mask",
  "marker",
  "image",
  "symbol",
  "switch",
  "a",
]);

const FORBIDDEN_SVG_TAGS = new Set([
  "script",
  "foreignobject",
  "iframe",
  "object",
  "embed",
  "audio",
  "video",
  "canvas",
  "frame",
  "frameset",
  "meta",
  "link",
  "base",
  "form",
  "input",
  "button",
  "textarea",
  "select",
]);

const URI_ATTRS = new Set(["href", "xlink:href", "src", "action", "formaction"]);
const DANGEROUS_STYLE_RE = /(expression\s*\(|javascript:|vbscript:|data\s*:\s*text\/html)/i;

function isSafeSvgUri(raw: string): boolean {
  const normalized = raw.replace(/[\x00-\x20]+/g, "").toLowerCase();
  if (!normalized) return false;
  if (normalized.startsWith("#")) return true;
  if (normalized.startsWith("http://") || normalized.startsWith("https://")) return true;
  // 仅放行常见光栅图片 data URI，拦截 data:text/html 与 data:image/svg+xml
  return (
    normalized.startsWith("data:image/png;") ||
    normalized.startsWith("data:image/jpeg;") ||
    normalized.startsWith("data:image/webp;") ||
    normalized.startsWith("data:image/gif;")
  );
}

function sanitizeSvgTree(root: Element): void {
  const children = Array.from(root.children);
  for (const el of children) {
    const tag = el.localName.toLowerCase();
    if (FORBIDDEN_SVG_TAGS.has(tag) || !ALLOWED_SVG_TAGS.has(tag)) {
      el.remove();
      continue;
    }

    for (const attr of Array.from(el.attributes)) {
      const name = attr.name.toLowerCase();
      if (name.startsWith("on")) {
        el.removeAttribute(attr.name);
        continue;
      }
      if (URI_ATTRS.has(name) && !isSafeSvgUri(attr.value)) {
        el.removeAttribute(attr.name);
        continue;
      }
      if (name === "style" && DANGEROUS_STYLE_RE.test(attr.value)) {
        el.removeAttribute(attr.name);
      }
    }

    if (tag === "style" && DANGEROUS_STYLE_RE.test(el.textContent ?? "")) {
      el.textContent = "";
    }

    sanitizeSvgTree(el);
  }
}

export function sanitizeSvg(svg: string): string {
  if (!svg || typeof DOMParser === "undefined") return "";
  const parser = new DOMParser();
  let svgRoot: Element | null = null;

  const xmlDoc = parser.parseFromString(svg, "image/svg+xml");
  if (!xmlDoc.querySelector("parsererror") && xmlDoc.documentElement?.localName.toLowerCase() === "svg") {
    svgRoot = xmlDoc.documentElement;
  } else {
    const htmlDoc = parser.parseFromString(svg, "text/html");
    svgRoot = htmlDoc.body.querySelector("svg");
  }

  if (!svgRoot) return "";
  for (const attr of Array.from(svgRoot.attributes)) {
    const name = attr.name.toLowerCase();
    if (name.startsWith("on")) {
      svgRoot.removeAttribute(attr.name);
    } else if (URI_ATTRS.has(name) && !isSafeSvgUri(attr.value)) {
      svgRoot.removeAttribute(attr.name);
    } else if (name === "style" && DANGEROUS_STYLE_RE.test(attr.value)) {
      svgRoot.removeAttribute(attr.name);
    }
  }
  sanitizeSvgTree(svgRoot);
  return new XMLSerializer().serializeToString(svgRoot);
}
