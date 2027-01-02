"""重计算子进程入口：读取输入文件，按 kind 调用共享解析实现，写 JSON 结果文件。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .media import (
    MAX_OCR_PAGES,
    MediaError,
    compress_image_bytes_to_data_url,
    extract_pdf_text,
    pdf_needs_ocr,
    rasterize_pdf_to_data_urls,
)


def _run(kind: str, data: bytes, meta: dict) -> dict:
    if kind == "bank_parse":
        from .bank import BankParseError, parse_bank, parse_bank_bundles
        parser = parse_bank_bundles if meta.get("bundles") else parse_bank
        try:
            return {"result": parser(data, meta["filename"])}
        except BankParseError as exc:
            raise MediaError(str(exc)) from exc
    if kind == "pdf_extract":
        text, page_count = extract_pdf_text(data)
        return {
            "text": text,
            "page_count": page_count,
            "needs_ocr": pdf_needs_ocr(text, page_count),
        }
    if kind == "pdf_rasterize":
        max_pages = int(meta.get("max_pages") or MAX_OCR_PAGES)
        return {"data_urls": rasterize_pdf_to_data_urls(data, max_pages=max_pages)}
    if kind == "image_parse":
        index = int(meta.get("index") or 0)
        return {"data_url": compress_image_bytes_to_data_url(data, index=index)}
    if kind == "math_render":
        from .math_plot import render_math_svg

        expressions = data.decode("utf-8", errors="replace")
        try:
            svg = render_math_svg(
                expressions,
                float(meta.get("x_min", -10.0)),
                float(meta.get("x_max", 10.0)),
            )
        except ValueError as exc:
            raise MediaError(str(exc)) from exc
        return {"svg": svg}
    raise MediaError(f"当前未支持的重计算类型：{kind}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--kind", required=True)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--meta", default="{}")
    args = parser.parse_args(argv)
    output_path = Path(args.output)
    try:
        data = Path(args.input).read_bytes()
        try:
            meta = json.loads(args.meta or "{}")
        except Exception:  # noqa: BLE001
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        result = _run(args.kind, data, meta)
        payload = {"ok": True, "output": result}
    except MediaError as exc:
        payload = {"ok": False, "error": str(exc)}
    except Exception:  # noqa: BLE001
        # 不向调用方泄露内部对象地址/堆栈
        payload = {"ok": False, "error": "解析失败，请确认文件有效"}
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
