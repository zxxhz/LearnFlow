// 本地构建入口：桌面壳、本机浏览器、局域网浏览器共用；不注册 Service Worker
import { startApp } from "../app/bootstrap";

startApp({ deployment: "local" });
