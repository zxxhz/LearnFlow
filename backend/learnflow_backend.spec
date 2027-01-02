# -*- mode: python ; coding: utf-8 -*-
"""LearnFlow 后端 PyInstaller 打包配置（onedir）。

产物：dist/learnflow-backend/{learnflow-backend.exe, _internal/}
- _internal/app/static      前端构建产物（需先构建前端，见 scripts/build_backend.py）
- _internal/python-runtime  用户代码沙箱用的独立 Python（scripts/build_backend.py 从
                            uv 管理的解释器精简复制而来）

构建：cd backend && uv run python scripts/build_backend.py
"""
from PyInstaller.utils.hooks import collect_submodules
import os

SHARED_PROMPTS_DIR = os.path.abspath(
    os.path.join(SPECPATH, "..", "packages", "learnflow_core", "learnflow_core", "prompts")
)

hiddenimports = [
    "aiosqlite",
    # 题库导入（services/bank.py 函数内 import）：显式声明防漏收
    "xlrd",
    "openpyxl",
    # 拍照导入/拍照解题（services/images.py）：图片缩放压缩
    "PIL",
    "PIL.ImageOps",
    # 轻量 PDF 导入（services/pdf_extract.py 函数内 import）：pdfium 二进制随包分发
    "pypdfium2",
    "pypdfium2.raw",
    "pypdfium2_raw",
    "anyio._backends._asyncio",
    # Windows 原生证书信任链注入，消除 GitHub API SSL 校验失败
    "truststore",
    # matplotlib 后端运行时才选定（math.py 里 matplotlib.use("Agg")），钩子收集不到：
    # 渲染走 Agg，savefig(format="svg") 走 backend_svg
    "matplotlib.backends.backend_agg",
    "matplotlib.backends.backend_svg",
]
# uvicorn 程序化启动按需动态导入 loops/protocols/lifespan 子模块，全量收进去
hiddenimports += collect_submodules("uvicorn")
hiddenimports += collect_submodules("openai")
# 共享核心包：源码/安装版已随包发布；冻结过程显式收集其模块与 prompts 资源
hiddenimports += collect_submodules("learnflow_core")
# 工具链一键安装解压 7z 用（py7zr 内部动态加载编解码器，全量收；LZMA2 需要 pyppmd + Cryptodome）
hiddenimports += collect_submodules("py7zr")
hiddenimports += ["pyppmd", "Cryptodome.Cipher.AES"]

a = Analysis(
    ["run_backend.py"],
    pathex=[SPECPATH, os.path.dirname(os.path.dirname(SHARED_PROMPTS_DIR))],
    binaries=[],
    datas=[
        ("app/static", "app/static"),
        # prompt 模板由共享包 learnflow_core.prompts 发布：
        # 源码/包安装由 importlib.resources 读取，这里把共享包数据一并收集进打包产物，
        # 保证冻结环境任意 cwd 可加载且不再维护第二份 app/prompts 副本。
        (SHARED_PROMPTS_DIR, "learnflow_core/prompts"),
        ("build/python-runtime", "python-runtime"),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)

# 过滤掉 matplotlib 自带的 sample_data 示例数据（如 grace_hopper.jpg 等图片）以及 GUI 工具栏 images 图标：
# 1. LearnFlow 高数绘图走 Agg + backend_svg 无头渲染，完全不需要 sample_data 和 GUI 工具栏图片。
# 2. 如果打包进去，Windows 照片/图片应用（Photos）会递归扫描索引该目录，导致用户的系统照片中莫名出现 Grace Hopper 等示例图片。
a.datas = [
    d
    for d in a.datas
    if not (
        ("matplotlib" in d[0].lower() or "matplotlib" in str(d[1]).lower())
        and (
            "sample_data" in d[0].replace("\\", "/").lower()
            or "mpl-data/images" in d[0].replace("\\", "/").lower()
            or "sample_data" in str(d[1]).replace("\\", "/").lower()
            or "mpl-data/images" in str(d[1]).replace("\\", "/").lower()
        )
    )
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="learnflow-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="learnflow-backend",
)
