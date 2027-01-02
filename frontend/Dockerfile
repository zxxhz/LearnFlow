# syntax=docker/dockerfile:1
# LearnFlow Web 镜像：静态公开首页 + /app/ 学习应用 + Nginx 分流代理
# 构建上下文为仓库根目录（dockerfile: frontend/Dockerfile）

FROM node:20-alpine AS web-builder
WORKDIR /app/frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

# Web 独立版本源与 API 兼容声明（构建产物写入 /app/version.json）
COPY web /app/web
COPY frontend/ ./
RUN npm run build:web

FROM nginx:1.30-alpine

ENV SITE_ICP_NUMBER="" \
    SITE_ICP_URL="https://beian.miit.gov.cn/" \
    SITE_POLICE_NUMBER="" \
    SITE_POLICE_URL="https://beian.mps.gov.cn/" \
    SITE_SHOW_APP_ENTRY="1"

RUN rm -f /etc/nginx/conf.d/default.conf && mkdir -p /etc/nginx/snippets
COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
RUN touch /etc/nginx/snippets/lf-realip.conf
COPY frontend/docker/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY frontend/docker/proxy-headers.conf /etc/nginx/snippets/proxy-headers.conf
COPY frontend/docker/entrypoint.sh /docker-entrypoint.d/40-render-homepage.sh
COPY frontend/docker/home.template.html /usr/share/nginx/html/home/home.template.html
COPY --from=web-builder /app/frontend/dist /usr/share/nginx/html/app

RUN chmod +x /docker-entrypoint.d/40-render-homepage.sh

EXPOSE 80
