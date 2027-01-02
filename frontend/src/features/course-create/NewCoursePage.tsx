import { useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../../lib/api";
import { Button, Input, Select, Spinner, Textarea } from "../../components/ui";
import LlmSetupBanner from "../../components/LlmSetupBanner";
import { RequestKeyKeeper } from "../../lib/requestKey";

interface ManualChapterDraft {
  key: string;
  title: string;
  markdown: string;
}

function newChapterDraft(index: number): ManualChapterDraft {
  return {
    key: `${Date.now().toString(36)}-${index}-${Math.random().toString(36).slice(2, 8)}`,
    title: `第 ${index + 1} 章`,
    markdown: "",
  };
}

function ManualCoursePage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [title, setTitle] = useState("");
  const [topic, setTopic] = useState("");
  const [chapters, setChapters] = useState<ManualChapterDraft[]>(() => [newChapterDraft(0)]);
  const [submitErr, setSubmitErr] = useState("");
  const keyKeeper = useRef(new RequestKeyKeeper());

  const create = useMutation({
    mutationFn: () => {
      const payload = {
        title: title.trim(),
        topic: topic.trim() || null,
        chapters: chapters.map((c) => ({ title: c.title.trim(), markdown: c.markdown })),
      };
      const key = keyKeeper.current.keyFor(payload);
      return api.courses.createManual(payload, key);
    },
    onSuccess: (course) => {
      queryClient.invalidateQueries({ queryKey: ["courses"] });
      navigate(`/courses/${course.id}`);
    },
    onError: (e) => setSubmitErr((e as Error).message),
  });

  const updateChapter = (key: string, patch: Partial<ManualChapterDraft>) => {
    setChapters((prev) => prev.map((c) => (c.key === key ? { ...c, ...patch } : c)));
  };

  const addChapter = () => {
    setChapters((prev) => [...prev, newChapterDraft(prev.length)]);
  };

  const removeChapter = (key: string) => {
    setChapters((prev) => (prev.length <= 1 ? prev : prev.filter((c) => c.key !== key)));
  };

  const moveChapter = (index: number, delta: number) => {
    setChapters((prev) => {
      const target = index + delta;
      if (target < 0 || target >= prev.length) return prev;
      const next = [...prev];
      const [item] = next.splice(index, 1);
      next.splice(target, 0, item);
      return next;
    });
  };

  const valid = Boolean(
    title.trim() && chapters.length > 0 && chapters.every((c) => c.title.trim())
  );

  return (
    <div className="mx-auto max-w-5xl p-8">
      <Link to="/" className="text-sm text-gray-500 dark:text-gray-400 hover:text-brand-600">
        ← 返回首页
      </Link>
      <h1 className="mt-4 text-2xl font-bold text-gray-900 dark:text-gray-100">手动建课</h1>
      <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
        直接编写课程标题与多章 Markdown 正文，保存后即可阅读、搜索、批注与导出，不依赖模型。
      </p>
      <div className="mt-2 flex flex-wrap items-center justify-end gap-2 text-xs">
        <Link
          to="/courses/new"
          className="inline-flex items-center gap-1 rounded-lg border border-brand-200 bg-brand-50 px-3 py-1.5 font-medium text-brand-700 transition hover:border-brand-400 hover:bg-brand-100 dark:border-brand-800 dark:bg-brand-950/40 dark:text-brand-300"
        >
          ✨ 改用 AI 建课 →
        </Link>
        <span className="text-gray-500 dark:text-gray-400">已有 Markdown 教材？</span>
        <Link
          to="/import"
          className="inline-flex items-center gap-1 rounded-lg border border-brand-200 bg-brand-50 px-3 py-1.5 font-medium text-brand-700 transition hover:border-brand-400 hover:bg-brand-100 dark:border-brand-800 dark:bg-brand-950/40 dark:text-brand-300"
        >
          📥 改用导入 Markdown →
        </Link>
      </div>

      <div className="mt-6 space-y-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">
              课程标题 <span className="text-red-500 dark:text-red-400">*</span>
            </label>
            <Input
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="如：星图入门 / 高等数学笔记"
            />
          </div>
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">主题说明（可选）</label>
            <Input
              value={topic}
              onChange={(e) => setTopic(e.target.value)}
              placeholder="留空则使用课程标题"
            />
          </div>
        </div>

        <div className="border-t border-gray-100 pt-4 dark:border-gray-800">
          <div className="mb-3 flex items-center justify-between">
            <h2 className="text-sm font-semibold text-gray-900 dark:text-gray-100">
              章节（{chapters.length}）
            </h2>
            <Button variant="secondary" className="text-xs" onClick={addChapter}>
              ＋ 新增章节
            </Button>
          </div>
          <div className="space-y-4">
            {chapters.map((chapter, index) => (
              <div
                key={chapter.key}
                className="rounded-xl border border-gray-200 bg-gray-50/60 p-4 dark:border-gray-700 dark:bg-gray-800/40"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="w-6 text-center text-sm font-semibold text-gray-400 dark:text-gray-500">
                    {index + 1}
                  </span>
                  <Input
                    className="min-w-[180px] flex-1"
                    value={chapter.title}
                    onChange={(e) => updateChapter(chapter.key, { title: e.target.value })}
                    placeholder="章节标题"
                    aria-label={`第 ${index + 1} 章标题`}
                  />
                  <Button
                    variant="ghost"
                    className="text-xs"
                    disabled={index === 0}
                    onClick={() => moveChapter(index, -1)}
                    title="上移章节"
                  >
                    ↑
                  </Button>
                  <Button
                    variant="ghost"
                    className="text-xs"
                    disabled={index === chapters.length - 1}
                    onClick={() => moveChapter(index, 1)}
                    title="下移章节"
                  >
                    ↓
                  </Button>
                  <Button
                    variant="ghost"
                    className="text-xs text-red-500 hover:text-red-600 dark:text-red-400"
                    disabled={chapters.length <= 1}
                    onClick={() => removeChapter(chapter.key)}
                  >
                    删除
                  </Button>
                </div>
                <div className="mt-3">
                  <label className="mb-1 block text-xs font-medium text-gray-600 dark:text-gray-400">
                    Markdown 正文
                  </label>
                  <Textarea
                    rows={8}
                    className="font-mono text-xs"
                    value={chapter.markdown}
                    onChange={(e) => updateChapter(chapter.key, { markdown: e.target.value })}
                    placeholder={`# ${chapter.title || "章节标题"}\n\n在这里编写本章正文…`}
                  />
                </div>
              </div>
            ))}
          </div>
        </div>

        {submitErr && (
          <div className="rounded-lg bg-red-50 dark:bg-red-900/30 p-3 text-sm text-red-700 dark:text-red-400">
            {submitErr}
          </div>
        )}

        <Button
          className="w-full"
          disabled={!valid || create.isPending}
          onClick={() => {
            setSubmitErr("");
            create.mutate();
          }}
        >
          {create.isPending ? (
            <>
              <Spinner className="border-white/40" /> 保存课程中…
            </>
          ) : (
            "保存课程并开始学习"
          )}
        </Button>
      </div>
    </div>
  );
}

function AiCoursePage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const keyKeeper = useRef(new RequestKeyKeeper());
  const [topic, setTopic] = useState("");
  const [level, setLevel] = useState("");
  const [scope, setScope] = useState("");
  const [chapterCount, setChapterCount] = useState("");

  const create = useMutation({
    mutationFn: () => {
      const payload = {
        topic: topic.trim(),
        level: level || null,
        scope: scope.trim() || null,
        // 章节数钳制到 1~30（输入框无 min/max 约束，NaN/越界值直接发给后端）
        chapter_count: chapterCount
          ? Math.max(1, Math.min(30, Number(chapterCount) || 0)) || null
          : null,
      };
      const key = keyKeeper.current.keyFor(payload);
      return api.courses.create(payload, key);
    },
    onSuccess: (res) => {
      keyKeeper.current.reset();
      queryClient.invalidateQueries({ queryKey: ["courses"] });
      navigate(`/courses/${res.course.id}`);
    },
  });

  return (
    <div className="mx-auto max-w-5xl p-8">
      <Link to="/" className="text-sm text-gray-500 dark:text-gray-400 hover:text-brand-600">
        ← 返回首页
      </Link>
      <h1 className="mt-4 text-2xl font-bold text-gray-900 dark:text-gray-100">新建课程</h1>
      <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
        描述你想学的内容，AI 会先生成课程大纲供你确认，再逐章生成文档（约需几分钟）。
      </p>

      <LlmSetupBanner
        featureName="AI 生成课程大纲与章节"
        className="mt-4"
      />
      <div className="mt-2 flex flex-wrap items-center justify-end gap-2 text-xs">
        <Link
          to="/courses/new?mode=manual"
          className="inline-flex items-center gap-1 rounded-lg border border-brand-200 bg-brand-50 px-3 py-1.5 font-medium text-brand-700 transition hover:border-brand-400 hover:bg-brand-100 dark:border-brand-800 dark:bg-brand-950/40 dark:text-brand-300"
        >
          ✍️ 改用手动建课 →
        </Link>
        <span className="text-gray-500 dark:text-gray-400">想先免配置体验完整阅读？</span>
        <Link
          to="/import"
          className="inline-flex items-center gap-1 rounded-lg border border-brand-200 bg-brand-50 px-3 py-1.5 font-medium text-brand-700 transition hover:border-brand-400 hover:bg-brand-100 dark:border-brand-800 dark:bg-brand-950/40 dark:text-brand-300"
        >
          📥 改用导入文档 →
        </Link>
      </div>

      <div className="mt-6 space-y-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <div>
          <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">
            学习主题 <span className="text-red-500 dark:text-red-400">*</span>
          </label>
          <Input
            value={topic}
            onChange={(e) => setTopic(e.target.value)}
            placeholder="如：C++ 基础 / 高等数学-多元微积分"
          />
        </div>
        <div>
          <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">当前基础</label>
          <Select value={level} onChange={(e) => setLevel(e.target.value)}>
            <option value="">不填写</option>
            <option value="零基础">零基础</option>
            <option value="有其他语言基础">有其他语言基础</option>
            <option value="有相关课程基础">有相关课程基础</option>
            <option value="进阶">进阶</option>
          </Select>
        </div>
        <div>
          <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">范围与期望（可选）</label>
          <Textarea
            rows={4}
            value={scope}
            onChange={(e) => setScope(e.target.value)}
            placeholder="如：只讲到指针和结构体，多安排练习；或：期末考试范围，偏计算"
          />
        </div>
        <div>
          <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">期望章节数（可选）</label>
          <Input
            type="number"
            min={1}
            max={30}
            value={chapterCount}
            onChange={(e) => setChapterCount(e.target.value)}
            placeholder="留空由 AI 决定"
          />
        </div>

        {create.isError && (
          <div className="rounded-lg bg-red-50 dark:bg-red-900/30 p-3 text-sm text-red-700 dark:text-red-400">
            {create.error.message}
            {String(create.error.message).includes("尚未配置") && (
              <>
                {" "}
                <Link to="/settings" className="underline">
                  去设置 →
                </Link>
              </>
            )}
          </div>
        )}

        <Button
          className="w-full"
          disabled={!topic.trim() || create.isPending}
          onClick={() => create.mutate()}
        >
          {create.isPending ? (
            <>
              <Spinner className="border-white/40" /> 正在生成大纲（10-30 秒）…
            </>
          ) : (
            "生成课程大纲"
          )}
        </Button>
      </div>
    </div>
  );
}

export default function NewCoursePage() {
  const [params] = useSearchParams();
  return params.get("mode") === "manual" ? <ManualCoursePage /> : <AiCoursePage />;
}
