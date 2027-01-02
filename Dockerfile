# LearnFlow Server 镜像：云端 FastAPI、共享 Python 包、管理后台、同步与隧道
# 静态首页与 /app/ 学习应用由 learnflow-web 镜像（frontend/Dockerfile）提供

FROM python:3.12-slim
WORKDIR /app

# 共享核心包源码（构建期安装进镜像，运行时不依赖仓库源码路径）
COPY packages/learnflow_core /app/packages/learnflow_core

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SERVER_PORT=8421 \
    DATA_DIR=/app/data

# 安装基础运维小工具（curl 用于健康探针与容器内外通信）
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 安装服务端 Python 依赖（共享核心包 + 服务端依赖）
COPY server/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt /app/packages/learnflow_core

# 拷贝服务端源代码（server/__init__.py 兜底源码启动时的共享包导入路径）
COPY server/ /app/server/

# 创建非 root 运行用户与持久化数据目录
RUN groupadd -r learnflow && useradd -r -g learnflow -d /app -s /sbin/nologin learnflow \
    && mkdir -p /app/data \
    && chown -R learnflow:learnflow /app/data /app/server

USER learnflow

VOLUME ["/app/data"]
EXPOSE 8421

# 启动服务（python -m server.main 显式关闭 uvicorn 代理头解析，由 TRUSTED_PROXIES 统一处理）
CMD ["python", "-m", "server.main"]
