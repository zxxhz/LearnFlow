import { Route, Routes, useLocation, Link } from "react-router-dom";
import Layout from "./components/Layout";
import ErrorBoundary from "./components/ErrorBoundary";
import AuthGate from "./components/AuthGate";
import HomePage from "./features/home/HomePage";
import NewCoursePage from "./features/course-create/NewCoursePage";
import ImportPage from "./features/import-course/ImportPage";
import CourseDetailPage from "./features/course-create/CourseDetailPage";
import ReaderPage from "./features/reader/ReaderPage";
import DashboardPage from "./features/dashboard/DashboardPage";
import SettingsPage from "./features/settings/SettingsPage";
import WrongBookPage from "./features/wrongbook/WrongBookPage";
import SearchPage from "./features/wrongbook/SearchPage";
import BankListPage from "./features/bank/BankListPage";
import BankCourseDetailPage from "./features/bank/BankCourseDetailPage";
import BankDrillPage from "./features/bank/BankDrillPage";
import MindMapListPage from "./features/mindmap/MindMapListPage";
import MindMapCanvasPage from "./features/mindmap/MindMapCanvasPage";
import SnapSolvePage from "./features/solve/SnapSolvePage";
import { useParams } from "react-router-dom";

/** 读路由参数并以 key 重挂载做题页：bankId 切换时整套做题状态正确重置 */
function BankDrillRoute() {
  const { bankId } = useParams<{ bankId: string }>();
  return <BankDrillPage key={bankId} />;
}

/** 读路由参数并以 key 重挂载题库课程页：courseId 切换时整套状态正确重置 */
function BankCourseRoute() {
  const { courseId } = useParams<{ courseId: string }>();
  return <BankCourseDetailPage key={courseId} />;
}

/** 路由粒度错误边界（v0.5.2 体检 P1）：key 随路径变化强制重挂载，
 * 任一页面渲染崩溃后站内导航即可自救，不再瘫痪整个 Layout 外壳；全局兜底边界保留。 */
function RoutedErrorBoundary({ children }: { children: React.ReactNode }) {
  const location = useLocation();
  return <ErrorBoundary key={location.pathname}>{children}</ErrorBoundary>;
}

/** 404 兜底：给迷路用户一个回得去的入口 */
function NotFoundRoute() {
  return (
    <div className="flex min-h-[60vh] flex-col items-center justify-center p-10 text-center">
      <div className="text-5xl">🧭</div>
      <h1 className="mt-4 text-xl font-bold text-gray-900 dark:text-gray-100">
        页面走丢了（404）
      </h1>
      <p className="mt-2 max-w-sm text-sm text-gray-500 dark:text-gray-400">
        你访问的地址不存在，可能已被移动或输入有误。你可以返回首页继续学习，或使用搜索查找课程与笔记。
      </p>
      <div className="mt-5 flex flex-wrap items-center justify-center gap-3">
        <Link
          to="/"
          className="inline-flex items-center rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-brand-700"
        >
          返回首页
        </Link>
        <Link
          to="/search"
          className="inline-flex items-center rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50 dark:border-gray-600 dark:bg-gray-900 dark:text-gray-300 dark:hover:bg-gray-800"
        >
          搜索内容
        </Link>
      </div>
    </div>
  );
}

export default function App() {
  return (
    <ErrorBoundary>
      <AuthGate>
      <Routes>
        <Route element={<Layout />}>
          <Route
            path="/"
            element={
              <RoutedErrorBoundary>
                <HomePage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/mindmap"
            element={
              <RoutedErrorBoundary>
                <MindMapListPage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/mindmap/:mapId"
            element={
              <RoutedErrorBoundary>
                <MindMapCanvasPage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/courses/new"
            element={
              <RoutedErrorBoundary>
                <NewCoursePage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/import"
            element={
              <RoutedErrorBoundary>
                <ImportPage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/solve"
            element={
              <RoutedErrorBoundary>
                <SnapSolvePage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/courses/:courseId"
            element={
              <RoutedErrorBoundary>
                <CourseDetailPage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/read/:documentId"
            element={
              <RoutedErrorBoundary>
                <ReaderPage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/dashboard"
            element={
              <RoutedErrorBoundary>
                <DashboardPage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/wrongbook"
            element={
              <RoutedErrorBoundary>
                <WrongBookPage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/search"
            element={
              <RoutedErrorBoundary>
                <SearchPage />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/bank"
            element={
              <RoutedErrorBoundary>
                <BankListPage />
              </RoutedErrorBoundary>
            }
          />
          {/* 题库课程详情页（须先于 /bank/:bankId 注册） */}
          <Route
            path="/bank/course/:courseId"
            element={
              <RoutedErrorBoundary>
                <BankCourseRoute />
              </RoutedErrorBoundary>
            }
          />
          {/* bankId 变化时强制重挂载：做题草稿/轮次/错题解析等整套状态不跨题库残留 */}
          <Route
            path="/bank/:bankId"
            element={
              <RoutedErrorBoundary>
                <BankDrillRoute />
              </RoutedErrorBoundary>
            }
          />
          <Route
            path="/settings"
            element={
              <RoutedErrorBoundary>
                <SettingsPage />
              </RoutedErrorBoundary>
            }
          />
          <Route path="*" element={<NotFoundRoute />} />
        </Route>
      </Routes>
      </AuthGate>
    </ErrorBoundary>
  );
}
