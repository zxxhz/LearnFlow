// 与后端 app/schemas/* 一一对应的 API 类型契约
export type BlockType =
  | "heading"
  | "paragraph"
  | "code"
  | "list"
  | "table"
  | "quote"
  | "math";

export type AnnotationColor = "yellow" | "green" | "blue" | "pink";

export interface OutlineItem {
  index: number;
  title: string;
  points: string[];
}

export type CapabilityState =
  | "ready"
  | "needs_model"
  | "unavailable"
  | "disabled"
  | "connected"
  | "disconnected"
  | "not_applicable";

export interface CapabilityFeatures {
  course_import: CapabilityState;
  course_generate: CapabilityState;
  code_execution: CapabilityState;
  local_worker: CapabilityState;
}

export interface CapabilitiesResponse {
  deployment: "local" | "cloud";
  api_version: string;
  instance_id: string;
  auth_status: "anonymous" | "expired" | "authenticated";
  authenticated: boolean;
  access_scope: "local_admin" | "local_browser" | "lan_client" | "cloud_user" | null;
  user: { id: string; name: string; session_gen: number } | null;
  features: CapabilityFeatures;
}

export type CourseStatus = "draft" | "generating" | "ready" | "failed" | "archived";
export type DocStatus = "pending" | "generating" | "done" | "failed";

export interface Course {
  id: string;
  title: string;
  topic: string;
  level: string | null;
  scope: string | null;
  outline: OutlineItem[];
  status: CourseStatus;
  discipline?: "coding" | "math" | "theory";
  course_settings: { auto_create_cards?: boolean } | null;
  created_at: string;
  updated_at: string;
}

export interface ChapterProgress {
  document_id: string;
  chapter_index: number;
  title: string;
  status: DocStatus;
  version: number;
  error: string | null;
  source: "generated" | "imported";
}

export interface CompareHighlightItem {
  section_id: string;
  exact: string;
  prefix: string;
  suffix: string;
  start_offset: number;
  end_offset: number;
  note: string;
  color: AnnotationColor;
  is_matched: boolean;
}

export interface HighlightComparisonOut {
  user_highlight_count: number;
  ai_candidate_count: number;
  matched_count: number;
  missed_count: number;
  summary: string;
  candidates: CompareHighlightItem[];
}

export interface SectionReviseRequest {
  instruction: string;
  apply?: boolean;
  revised_markdown?: string | null;
  /** 预览阶段返回的文档基准版本；应用时回传用于并发冲突检测 */
  base_version?: number | null;
  /** 预览阶段返回的段落内容哈希；应用时回传用于检测段落已被改动 */
  section_hash?: string | null;
}

export interface SectionPracticeImpact {
  kp_id: string;
  kp_title: string;
  exercise_count: number;
  language: string;
}

export interface SectionReviseResponse {
  section_id: string;
  original_markdown: string;
  verification_status: "confirmed_error" | "improved" | "verified_correct" | string;
  explanation: string;
  revised_markdown: string;
  applied: boolean;
  updated_full_markdown?: string | null;
  /** 预览阶段返回：文档基准版本与段落内容哈希（应用时回传以检测并发修改） */
  document_version?: number | null;
  section_hash?: string | null;
  /** apply 成功后返回：该段落挂载的知识点及其练习数量（空 = 无下游练习） */
  affected_practice?: SectionPracticeImpact[];
}

export interface CourseDetail extends Course {
  documents: ChapterProgress[];
}

export interface CourseListItem extends Course {
  done_chapters: number;
  total_chapters: number;
  first_document_id?: string | null;
}

export interface DocumentMeta {
  id: string;
  course_id: string;
  chapter_index: number;
  title: string;
  version: number;
  status: DocStatus;
  source: "generated" | "imported";
  summary: string | null;
  updated_at: string;
}

export interface SectionBlock {
  id: string;
  order_index: number;
  block_type: BlockType;
  heading_path: string[];
}

export interface DocumentContent {
  document: DocumentMeta;
  markdown: string;
  blocks: SectionBlock[];
}

export interface Anchor {
  section_id: string;
  exact: string;
  prefix: string;
  suffix: string;
  start_offset: number;
  end_offset: number;
}

export interface Annotation extends Anchor {
  id: string;
  document_id: string;
  version: number;
  color: AnnotationColor;
  note: string | null;
  status: "active" | "orphan";
  created_at: string;
  updated_at: string;
}

export interface AnnotationCreated {
  annotation: Annotation;
  conversation_id: string;
}

export interface MessageToolTrace {
  name: string;
  label?: string;
  summary?: string;
  status?: string;
}

export interface MessageMeta {
  references?: AssistantReference[];
  plots?: string[];
  tool_calls?: MessageToolTrace[];
  partial?: boolean;
}

export interface Message {
  id: string;
  conversation_id: string;
  role: "user" | "assistant";
  content: string;
  meta?: MessageMeta;
  created_at: string;
}

// ===== v0.5.0 统一 AI 助教 =====
/** 助教会话归属域：document（同章讲义+练习共用）/ bank_question（题库单题）/ global（全局） */
export type AssistantContextType = "document" | "bank_question" | "global";

/** 每条消息附带的现场上下文：场景护栏按 kind 自动切换（未通过练习 → 苏格拉底启发） */
export interface AssistantSceneContext {
  kind: "reading" | "exercise" | "bank" | "global";
  document_id?: string;
  section_id?: string;
  selected_text?: string;
  /** 打开来源为划线高亮时的标注 ID（后端暂不消费，仅前端溯源） */
  annotation_id?: string;
  exercise_id?: string;
  user_code?: string;
  user_answer?: string;
  judge_status?: "passed" | "failed" | "pending";
  bank_question_id?: string;
}

export interface AssistantReference {
  label: string;
  href?: string;
}

/** 统一助教 SSE 事件：user_ack 对齐乐观气泡；reference 渲染旧知/错题跳转标签；tool_result.result.svg 为函数图像；tool_call.needs_confirm=true 时须弹授权卡并回发 /tool-confirm */
export interface AssistantSSEEvent {
  type: "user_ack" | "status" | "tool_call" | "tool_result" | "reference" | "delta" | "done" | "error";
  name?: string;
  args?: Record<string, unknown>;
  /** 工具中文名（v0.5.6，确认卡与展示用） */
  label?: string;
  /** 确认卡参数摘要（后端裁剪拼接） */
  summary?: string;
  /** 破坏性/覆盖性操作：确认卡红色警示 */
  destructive?: boolean;
  /** 仅沙箱代码运行允许本会话自动执行 */
  allow_remember?: boolean;
  /** 敏感工具：须学员授权后服务端才会执行 */
  needs_confirm?: boolean;
  confirm_seq?: number;
  result?: { svg?: string; [key: string]: unknown };
  /** 写工具成功后需要失效的 React Query key 前缀 */
  invalidate?: string[];
  references?: AssistantReference[];
  meta?: MessageMeta;
  text?: string;
  detail?: string;
  message?: Message;
  message_id?: string;
  content?: string;
}

export interface AssistantSessionInfo {
  conversation_id: string;
  context_type: AssistantContextType;
  context_id: string;
}

export interface LLMConfig {
  base_url: string;
  api_key: string;
  model: string;
}

export type AdhdMode = "off" | "a" | "b";

export interface Preferences {
  chapter_length: number;
  exercises_per_kp: number;
  highlight_colors: Partial<Record<AnnotationColor, string>>;
  auto_highlight?: boolean;
  adhd_mode?: AdhdMode;
  course_font_size?: number;
  drill_font_size?: number;
  /** 题库掌握阈值（1–5）：某题最近连续答对 N 遍（未撤回）自动进入已掌握 */
  bank_mastery_threshold?: number;
  /** 云端租户 AI 路由偏好：cloud（默认）/ local / auto */
  ai_mode?: RelayAiMode;
}


export interface SceneLLMConfig {
  base_url: string;
  api_key: string;
  model: string;
}

export type SceneName = "generation" | "chat" | "task" | "vision";

export interface ScenesConfig {
  generation: SceneLLMConfig;
  chat: SceneLLMConfig;
  task: SceneLLMConfig;
  vision?: SceneLLMConfig;
}

export interface SettingsData {
  llm: LLMConfig;
  scenes: ScenesConfig;
  preferences: Preferences;
}

export interface LLMTestResult {
  ok: boolean;
  model_reply: string | null;
  latency_ms: number | null;
  error: string | null;
}

export interface KnowledgePoint {
  id: string;
  document_id: string;
  title: string;
  summary: string;
  section_ids: string[];
  tags: string[];
  created_at: string;
}

export type ExerciseKind = "code" | "concept" | "choice" | "fill" | "math";

export interface ExerciseAttempt {
  id: string;
  exercise_id: string;
  content: string;
  status: string;
  exit_code: number | null;
  stdout: string;
  stderr: string;
  duration_ms: number | null;
  passed: boolean | null;
  is_doubtful?: boolean;
  feedback: string;
  created_at: string;
}

export interface Exercise {
  id: string;
  knowledge_point_id: string;
  document_id: string;
  kind: ExerciseKind;
  title: string;
  task_md: string;
  language: string;
  skeleton_code: string;
  expected_output: string;
  reference_answer: string;
  reference_code: string;
  options: string;
  answer: string;
  quiz_id: string;
  order_index: number;
  hints: string[];
  is_hard_bone?: boolean;
  parent_exercise_id?: string;
  /** 落库前沙箱自验结果：0 存量未验 / 1 已实测 / 2 输出已校准 */
  self_verified?: number;
  created_at: string;
  /** 闯关：同一知识点内前一关通过后才可作答（小测题/非代码题恒为 true） */
  unlocked: boolean;
  /** 闯关：曾通过过（任一次作答 passed） */
  ever_passed: boolean;
  kp_title: string | null;
  latest_attempt: ExerciseAttempt | null;
  // v0.6.4 §5.8 教学文件清单（仅文件名/用途/大小）
  teaching_files?: { name: string; purpose?: string; size?: number }[];
  // 复做状态（v0.6.4 §5.6.1）：仅入池/复做过的关卡有值
  revisit_status?: string;
  revisit_next_date?: string;
  revisit_streak?: number;
  revisit_interval_days?: number;
  revisit_done_count?: number;
  revisit_in_pool?: boolean;
}

export interface Quiz {
  id: string;
  document_id: string;
  course_id: string;
  title: string;
  kp_ids: string[];
  created_at: string;
  items: Exercise[];
  total: number;
  correct: number;
}

export interface DayCount {
  date: string;
  count: number;
}

export interface DashboardCourse {
  id: string;
  title: string;
  status: CourseStatus;
  done_chapters: number;
  total_chapters: number;
  updated_at: string;
}

export interface WeakPoint {
  knowledge_point_id: string;
  title: string;
  document_id: string;
  exercise_fail: number;
  /** 题库信号：最近一次未撤回作答失败或标存疑的关联题数 */
  bank_failed?: number;
  /** 题库信号：有未撤回作答记录的关联题数 */
  bank_answered?: number;
  mastery: number;
}

export interface StudyDayOut {
  date: string;
  minutes: number;
}

export interface SceneUsage {
  scene: string;
  calls: number;
  tokens: number;
}

export interface LLMUsageSummary {
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  by_scene: SceneUsage[];
}

export interface DashboardSummary {
  courses: DashboardCourse[];
  weak_points: WeakPoint[];
  heatmap: DayCount[];
  study_days: StudyDayOut[];
  study_minutes_7d: number;
  llm_usage: LLMUsageSummary | null;
}

export interface BankHeatmapDay {
  date: string;
  total: number;
  correct: number;
  wrong: number;
}

export interface BankTodayWrong {
  bank_id: string;
  bank_name: string;
  count: number;
}

export interface BankHeatmapOut {
  days: BankHeatmapDay[];
  today_wrong_count: number;
  today_wrong_banks: BankTodayWrong[];
}

export interface UsageDailyDay {
  date: string;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cache_hit_tokens: number;
  estimated_cost: number;
}

export interface UsageByModel {
  model: string;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cache_hit_tokens: number;
  estimated_cost: number;
}

export interface UsageDailyOut {
  days: UsageDailyDay[];
  by_model: UsageByModel[];
  cost_estimated: boolean;
  note: string;
  cache_hit_tokens: number;
  cache_hit_rate: number;
}

export interface SearchHit {
  course_id: string;
  course_title: string;
  document_id: string;
  document_title: string;
  section_id: string;
  heading: string;
  snippet: string;
  kind?: "document" | "annotation" | "bank" | "mindmap";
  href?: string;
  subtitle?: string;
}

export interface BackupItem {
  name: string;
  size: number;
  mtime: number;
}

export interface AccessInfo {
  host: string;
  port: number;
  lan_mode: boolean;
  lan_enabled?: boolean;
  lan_urls: string[];
  token: string;
  lan_urls_with_token: string[];
}

export type ExecStatus =
  | "success"
  | "runtime_error"
  | "timeout"
  | "compile_error"
  | "compiler_missing"
  | "error";

export interface CodeExecution {
  id: string;
  document_id: string;
  section_id: string;
  document_version: number;
  language: string;
  code: string;
  status: ExecStatus;
  exit_code: number | null;
  stdout: string;
  stderr: string;
  duration_ms: number | null;
  created_at: string;
}

// ===== Markdown 导入 =====
export interface ImportChapter {
  file_index: number;
  title: string;
  start_line: number;
  end_line: number;
  points: string[];
}

export interface ImportAnalysis {
  title: string;
  title_from_llm: boolean;
  llm_available: boolean;
  files: { name: string }[];
  chapters: ImportChapter[];
  import_id?: string;
  expires_at?: string;
}

export interface ImportSpec {
  title: string;
  chapters: { file_index: number; title: string; start_line: number; end_line: number }[];
}

export interface UpdateCheckResult {
  has_update: boolean;
  current: string;
  latest?: string;
  url?: string;
  accelerated_url?: string;
  active_mirror?: string;
  notes?: string;
  repo?: string;
  error?: string;
}

export interface DownloadMirrorItem {
  id: string;
  name: string;
  prefix: string;
  desc: string;
  is_custom?: boolean;
  ok: boolean | null;
  latency_ms: number | null;
  error: string | null;
}

export interface MirrorsStatus {
  tested_at: number;
  mode: "auto" | "manual";
  selected_id: string;
  fastest_id: string;
  active_mirror: {
    id: string;
    name: string;
    prefix: string;
    desc: string;
  };
  results: DownloadMirrorItem[];
}

// ===== 运行环境（代码沙箱工具链检测与便携安装） =====
export type RuntimeSource = "bundled" | "managed" | "system" | "none";
export type RuntimeComponentName = "python" | "cpp";

export interface RuntimeComponentInfo {
  installed: boolean;
  source: RuntimeSource;
  path: string;
  version: string;
}

export interface RuntimeStatus {
  python: RuntimeComponentInfo;
  cpp: RuntimeComponentInfo;
  platform: string;
  installable: boolean;
  toolchains_dir: string;
}

export type InstallPhase = "idle" | "downloading" | "extracting" | "done" | "error";

export interface InstallState {
  state: InstallPhase;
  percent: number;
  message: string;
  error: string | null;
  log: string[];
}

export interface InstallStatus {
  components: Record<RuntimeComponentName, InstallState>;
  active: RuntimeComponentName | null;
}

// ===== SSE 事件负载 =====
export interface ChatSSEEvent {
  type: "user_ack" | "delta" | "done" | "error";
  text?: string;
  message_id?: string;
  detail?: string;
  content?: string;              // done 事件携带完整回复
  message?: { id: string };      // user_ack 事件回传已持久化的用户消息（乐观气泡对齐 ID）
  suggest_evaluate?: boolean;
}

/** 拍照解题 SSE 事件（/solve/photo） */
export interface SolveSSEEvent {
  type: "delta" | "done" | "error";
  text?: string;
  detail?: string;
}

export interface ProgressSSEEvent {
  type:
    | "snapshot"
    | "chapter_start"
    | "chapter_done"
    | "chapter_failed"
    | "course_done"
    | "task_interrupted"
    | "task_resumed"
    | "task_cancelled"
    | "error";
  seq?: number;
  task_id?: string;
  index?: number;
  title?: string;
  document_id?: string;
  error?: string;
  detail?: string;
  status?: string;
  task_status?: string;
  documents?: {
    document_id: string;
    chapter_index: number;
    title: string;
    status: string;
    version: number;
    error?: string | null;
    source?: string;
  }[];
}

export interface CourseTaskStep {
  id: string;
  task_id: string;
  course_id: string;
  document_id: string;
  chapter_index: number;
  operation: string;
  input_version: number;
  round: number;
  status: string;
  attempt_count: number;
  error: string | null;
  summary: string | null;
  created_at: string;
  updated_at: string;
}

export interface CourseTask {
  id: string;
  kind: string;
  course_id: string;
  input_version: number;
  dedupe_key: string;
  status: string;
  error: string | null;
  last_seq: number;
  created_at: string;
  updated_at: string;
  started_at: string | null;
  finished_at: string | null;
  steps?: CourseTaskStep[];
}

export interface CourseTaskAttempt {
  id: string;
  task_id: string;
  step_id: string;
  chapter_index: number;
  operation: string;
  round: number;
  scene: string;
  model: string;
  status: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  usage_estimated: boolean;
  error: string | null;
  started_at: string;
  finished_at: string | null;
  duration_ms: number | null;
}

export interface CourseTaskUsage {
  attempts: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  estimated_attempts: number;
}

export interface CourseTaskResponse {
  task: CourseTask | null;
  steps: CourseTaskStep[];
  attempts: CourseTaskAttempt[];
  usage: CourseTaskUsage | Record<string, never>;
}

export type CourseGenerateResult = Course & { task?: CourseTask | null };

/** 题库 AI 错题深度解析 SSE（/banks/questions/:id/ai-explain） */
export interface BankExplainSSEEvent {
  type: "delta" | "done" | "error";
  text?: string;
  detail?: string;
}

/** 应用内更新安装 SSE（/update/in-app-install）：下载进度 → 就绪 → 静默安装 */
export interface InAppInstallSSEEvent {
  type: "start" | "progress" | "retry" | "ready" | "installing" | "error";
  downloaded?: number;
  total?: number;
  percent?: number;
  speed_mb?: number;
  message?: string;
  detail?: string;
}

// ===== 题库刷题（独立模块） =====

export type BankQuestionType = "single" | "multi" | "judge" | "essay";

export interface BankQuestion {
  id: string;
  seq: number;
  qtype: BankQuestionType;
  title: string;
  /** 按列位的选项数组（含空串），字母 = A + 下标；判断/主观题为 [] */
  options: string[];
  difficulty: string;
  /** v0.6.0 题干配图：data:image/...;base64 data URL 数组（最多 5 张） */
  images?: string[];
  ai_explanation?: string;
  /** 题目标记（周目内所有题均带，老数据缺失时按 false 处理） */
  is_favorite?: boolean;
  is_key?: boolean;
  is_slain?: boolean;
  mastered?: boolean;
  /** 关联知识点 id（空串或缺失 = 未关联） */
  knowledge_point_id?: string;
  /** 仅 mode=recite 的 round 响应会填充；其余模式为空串，绝不提前泄露答案 */
  answer?: string;
  answer_raw?: string;
  explanation?: string;
  /** 所属章节题库（跨章节抽轮/错题展示用） */
  bank_id?: string;
  bank_name?: string;
}

export interface BankWrongQuestion extends BankQuestion {
  answer: string;
  answer_raw: string;
  explanation: string;
  is_favorite: boolean;
  is_key: boolean;
  is_slain: boolean;
  mastered: boolean;
  is_doubtful?: boolean;
  /** 最近一次未撤回作答内容（主观题错题重新自评时作为作答原文） */
  last_answer?: string;
}

export interface BankAttemptResult {
  attempt_id: string;
  passed: boolean;
  is_doubtful?: boolean;
  user_answer?: string;
  answer: string;
  correct_answer: string;
  answer_raw: string;
  explanation: string;
  ai_explanation?: string;
  /** 主观题先核对参考答案、再由学员自评：此阶段尚未落库 */
  grade_pending?: boolean;
}

export interface BankStats {
  question_count: number;
  answered: number;
  new_count?: number;
  attempts: number;
  correct: number;
  accuracy: number;
  wrong_count: number;
  today_wrong_count?: number;
  by_type: Record<string, { total: number; wrong: number }>;
  mastered_count: number;
  key_count: number;
  favorite_count: number;
  slain_count: number;
}

export interface Bank {
  id: string;
  name: string;
  source_file: string;
  question_count: number;
  ai_prompt: string;
  created_at: string;
  stats: BankStats;
  /** 所属题库课程（空串或缺失 = 独立题库） */
  bank_course_id?: string;
  bank_course_name?: string;
  chapter_order?: number;
  sort_order?: number;
  /** 历史兼容字段（旧版章节刷题挂靠） */
  document_id?: string;
  document_title?: string;
  course_title?: string;
  chapter_label?: string;
}

export interface BankLinkedCourseOption {
  course_id: string;
  course_title: string;
  status: string;
}

export interface BankCourse {
  id: string;
  name: string;
  description: string;
  linked_course_id: string;
  linked_course_title: string;
  sort_order?: number;
  chapter_count: number;
  created_at: string;
  updated_at: string;
  stats: BankStats;
  chapters: Bank[];
}

export interface BankBundleAnalysis {
  key: string;
  name: string;
  question_count: number;
  skipped_total: number;
  by_type: Record<string, number>;
  samples: BankQuestion[];
}

export interface BankChapterOption {
  document_id: string;
  document_title: string;
  chapter_index: number;
  course_id: string;
  course_title: string;
}

export interface BankAnalysis {
  name: string;
  source_file: string;
  question_count: number;
  skipped_total: number;
  skipped: { row: number; reason: string }[];
  by_type: Record<string, number>;
  by_difficulty: Record<string, number>;
  samples: BankQuestion[];
  /** 多题库备份 JSON 拆出的全部非空题库；普通文件为空/缺失 */
  bundles?: BankBundleAnalysis[];
}

export type BankRoundMode =
  | "new"
  | "all"
  | "random"
  | "wrong"
  | "today_wrong"
  | "speed"
  | "recite"
  | "exam"
  | "essay";

export interface BankRound {
  bank_id: string;
  mode: BankRoundMode;
  questions: BankQuestion[];
  wrong_pool_size: number;
}

export type BankWrongGroup = "unmastered" | "mastered" | "key" | "favorite" | "slain" | "all";

export interface BankMarkIn {
  is_favorite?: boolean;
  is_key?: boolean;
  is_slain?: boolean;
}

export interface BankMarkOut {
  ok: boolean;
  question: BankWrongQuestion;
}

export type BankAiFillScope = "missing" | "all";
export type BankAiFillStyle = "minimal" | "normal";

export interface BankAiFillIn {
  scope?: BankAiFillScope;
  style?: BankAiFillStyle;
  limit?: number;
}

export interface BankAiFillOut {
  updated: number;
  failed: number;
  remaining: number;
  errors: string[];
}

/** 可关联知识点目标（KnowledgePoint → Document → Course 联表） */
export interface KnowledgePointTarget {
  id: string;
  title: string;
  document_id: string;
  document_title: string;
  course_id: string;
  course_title: string;
}

export interface BankQuestionKnowledgePointOut {
  ok: boolean;
  question: BankWrongQuestion;
}

export interface BankKnowledgeReportItem {
  knowledge_point_id: string;
  title: string;
  total_questions: number;
  answered: number;
  wrong: number;
  accuracy: number;
}

export interface BankKnowledgeReportOut {
  items: BankKnowledgeReportItem[];
}

export type BankAiLinkScope = "wrong_unlinked" | "unlinked" | "wrong";

export interface BankAiLinkIn {
  scope?: BankAiLinkScope;
  limit?: number;
}

export interface BankAiLinkOut {
  linked: number;
  failed: number;
  remaining: number;
  errors: string[];
}

export interface BankExportQuestion {
  qtype: BankQuestionType;
  title: string;
  options: string[];
  answer: string;
  answer_raw: string;
  explanation: string;
  difficulty: string;
  images?: string[];
}

export interface BankExportData {
  name: string;
  source_file: string;
  exported_at: string;
  questions: BankExportQuestion[];
}

export interface ParsedTextQuestionItem {
  qtype: "single" | "multi" | "judge" | "essay";
  title: string;
  options: string[];
  answer: string;
  difficulty: string;
  explanation: string;
}

export interface BankQuestionUpdateIn {
  title?: string;
  options?: string[];
  answer?: string;
  explanation?: string;
  difficulty?: string;
  images?: string[];
  recalibrate_attempts?: boolean;
}

export interface BankQuestionUpdateOut {
  ok: boolean;
  question: BankWrongQuestion;
  recalibrated_result?: BankAttemptResult | null;
}

export interface BankReplaceSampleItem {
  title: string;
  qtype: string;
  old_answer?: string | null;
  new_answer?: string | null;
  user_answer?: string | null;
  recalibrated_passed?: boolean | null;
}

export interface BankReplaceAnalyzeOut {
  bank_id: string;
  bank_name: string;
  new_source_file: string;
  current_total: number;
  new_total: number;
  matched_count: number;
  answered_retained: number;
  unanswered_retained: number;
  recalibrated_count: number;
  removed_count: number;
  added_count: number;
  skipped_total: number;
  samples_recalibrated: BankReplaceSampleItem[];
  samples_removed: string[];
  samples_added: string[];
}

export interface PasteParseResponse {
  bank_title: string;
  questions: ParsedTextQuestionItem[];
}

// ===== 学习者画像与认知特征 =====
export interface LearnerMisconception {
  id: string;
  topic: string;
  tag?: string | null;
  evidence?: string | null;
  status: string;
  created_at?: string;
  scope?: string | null;
  source_type?: string | null;
  source_id?: string | null;
  source_label?: string | null;
  source_href?: string | null;
}

export interface LearnerProfile {
  id: string;
  background_summary: string;
  socratic_mode: boolean;
  misconceptions: LearnerMisconception[];
}

export interface LearnerProfileUpdate {
  background_summary?: string;
  socratic_mode?: boolean;
}

export interface LastReadChapter {
  course_id: string;
  course_title: string;
  document_id: string;
  chapter_index: number;
  chapter_title: string;
  has_read_before?: boolean;
}

export interface HardBoneItem {
  id: string;
  title: string;
  document_id: string;
  kind: string;
}

export interface ActiveMisconceptionItem {
  id: string;
  topic: string;
  tag?: string | null;
  source_href?: string | null;
}

export interface RevisitItemOut {
  exercise_id: string;
  document_id: string;
  title: string;
  kind: string;
  language?: string;
  status: string;
  next_date: string;
  streak: number;
  interval_days: number;
  source?: string;
}

export interface RevisitSummaryOut {
  waiting: number;
  need_fix: number;
  consolidated: number;
  due_today: number;
  total_plans: number;
  events_total: number;
  independent_pass: number;
  assisted_pass: number;
  failed: number;
}

export interface TodayStudyHubOut {
  last_read?: LastReadChapter | null;
  hard_bones: HardBoneItem[];
  active_misconceptions: ActiveMisconceptionItem[];
  bank_wrong_count: number;
  today_read_seconds: number;
  // v0.6.4 §5.6.1 原关卡隔天复做
  revisit_items?: RevisitItemOut[];
  revisit_summary?: RevisitSummaryOut;
  revisit_daily_limit?: number;
  revisit_due_total?: number;
}

export interface RevisitEventOut {
  id: string;
  day: string;
  result: string;
  used_hint: boolean;
  used_answer: boolean;
  used_history: boolean;
  gap_days: number;
  status_after: string;
  created_at: string;
}

export interface RevisitPlanOut {
  status: string;
  next_date: string;
  streak: number;
  interval_days: number;
  source: string;
  last_done_date: string;
}

// ===== 思维导图 (Mind Map 独立模块) =====
export type MindMapNodeMastery = "unlearned" | "learning" | "mastered";

export interface MindMapNode {
  id: string;
  title: string;
  summary?: string;
  detail?: string;
  children?: MindMapNode[];
  collapsed?: boolean;
  mastery?: MindMapNodeMastery;
}

export interface MindMapSummary {
  id: string;
  title: string;
  topic: string;
  node_count: number;
  source?: "manual" | "import" | "generate" | "course";
  course_id?: string | null;
  version?: number;
  created_at: string;
  updated_at: string;
}

export interface MindMapCrossLink {
  id: string;
  sourceId: string;
  targetId: string;
  label: string;
}

export interface MindMapDetail {
  id: string;
  title: string;
  topic: string;
  root: MindMapNode;
  settings: {
    layout?: "lr" | "radial" | "tb";
    zoom?: number;
    cross_links?: MindMapCrossLink[];
    [key: string]: any;
  };
  source?: "manual" | "import" | "generate" | "course";
  course_id?: string | null;
  version?: number;
  created_at: string;
  updated_at: string;
  /** 云端详情是否含有真实树数据；false 表示 root 为服务端合成的空根 */
  has_tree?: boolean;
  node_count?: number;
}

export interface MindMapCreateInput {
  title?: string;
  topic?: string;
  root?: MindMapNode | Record<string, any>;
  settings?: Record<string, any>;
}

export interface MindMapUpdateInput {
  title?: string;
  topic?: string;
  root?: MindMapNode | Record<string, any>;
  settings?: Record<string, any>;
  /** 乐观并发控制：客户端最后已知的云端版本/更新时间，冲突时返回 409 VERSION_CONFLICT */
  base_version?: number;
  base_updated_at?: string;
}

export interface MindMapGenerateInput {
  prompt?: string;
  depth?: number;
  import_content?: string;
  course_id?: string;
  include_details?: boolean;
}

export interface MindMapImportInput {
  title?: string;
  content: string;
  format?: "auto" | "markdown" | "json";
}

export interface MindMapAgentChatInput {
  message: string;
  selected_node_id?: string | null;
  history?: Array<{ role: "user" | "assistant"; content: string }>;
}

export interface MindMapAgentSSEEvent {
  type: "tool_call" | "tool_result" | "tree_update" | "delta" | "done" | "error";
  name?: string;
  args?: any;
  needs_confirm?: boolean;
  confirm_seq?: number;
  summary?: string;
  success?: boolean;
  label?: string;
  text?: string;
  tree?: MindMapNode;
  version?: number;
  detail?: string;
}

export interface MindMapNodeDetailSSEEvent {
  type: "delta" | "done" | "error";
  text?: string;
  detail?: string;
  node_id?: string;
  persisted?: boolean;
  version?: number;
}

export interface MindMapNodeQASSEEvent {
  type: "delta" | "done" | "error";
  text?: string;
}

// ===== 云端自建中转 (Cloud Relay) =====

export type RelayConnectionState = "connected" | "connecting" | "disconnected" | "error";

export type RelayAiMode = "cloud" | "local" | "auto";
/** 服务端统一下发的实际生效模式；unavailable 表示当前配置无法提供 AI 服务 */
export type RelayEffectiveAiMode = "cloud" | "local" | "unavailable";

export interface RelayCurrentUser {
  id: string;
  name: string;
  key_prefix: string;
  note?: string;
}

export interface RelayProtocolSet {
  node: string[];
  sync: string[];
}

export interface RelayDeviceGrants {
  sync: boolean;
  inference: boolean;
}

export interface RelayDevice {
  device_id: string;
  account_id?: string;
  account_name?: string;
  device_name: string;
  auth_gen: number;
  grants: RelayDeviceGrants;
  sync_granted?: boolean;
  inference_granted?: boolean;
  account_session_gen?: number;
  created_at?: string;
  paired_at?: string;
  last_seen_at?: string | null;
  last_seen_ip?: string;
  revoked_at?: string | null;
  worker_online?: boolean;
  worker_info?: Record<string, unknown> | null;
}

export interface PairingCodeResult {
  ok: boolean;
  code: string;
  expires_at: string;
  created_at?: string;
  account: { id: string; name: string };
  supported_protocols?: RelayProtocolSet;
}

export interface RelayDevicesResponse {
  ok: boolean;
  account: { id: string; name: string };
  devices: RelayDevice[];
  supported_protocols?: RelayProtocolSet;
}

export interface RelayPairingStatus {
  ok: boolean;
  device_identity: { device_id: string; created_at?: string };
  supported_protocols?: RelayProtocolSet;
  status: RelayConfig;
}

export interface RelayConfig {
  enabled: boolean;
  server_url: string;
  token?: string;
  has_server_token?: boolean;
  server_token_masked?: string;
  auto_sync?: boolean;
  ai_mode?: RelayAiMode;
  effective_ai_mode?: RelayEffectiveAiMode;
  ai_available?: boolean;
  ai_unavailable_reason?: string;
  status?: RelayConnectionState;
  last_sync_at?: string | null;
  last_connected_at?: string | null;
  last_error?: string | null;
  latency_ms?: number | null;
  is_relay_server?: boolean;
  role?: string;
  service?: string;
  worker_online?: boolean;
  server_llm_configured?: boolean;
  server_llm_model?: string;
  server_llm_base_url?: string;
  current_user?: RelayCurrentUser | null;
  // 批次 5：固定设备身份、配对与分开授权
  paired?: boolean;
  account?: { id: string; name: string };
  device_id?: string;
  device_name?: string;
  device_gen?: number;
  grants?: RelayDeviceGrants;
  paired_at?: string | null;
  node_protocol?: string | null;
  sync_protocol?: string | null;
  negotiated_mode?: string | null;
  supported_protocols?: RelayProtocolSet;
}

export interface RelayStatus {
  enabled: boolean;
  status: RelayConnectionState;
  server_url?: string;
  connected?: boolean;
  ai_mode?: RelayAiMode;
  effective_ai_mode?: RelayEffectiveAiMode;
  ai_available?: boolean;
  ai_unavailable_reason?: string;
  last_sync_at?: string | null;
  last_error?: string | null;
  latency_ms?: number | null;
  message?: string;
  is_relay_server?: boolean;
  role?: string;
  service?: string;
  worker_online?: boolean;
  server_llm_configured?: boolean;
  current_user?: RelayCurrentUser | null;
  tunnel?: {
    worker_online?: boolean;
    worker_count?: number;
    worker_info?: any;
  };
  ai?: {
    mode?: RelayAiMode;
    effective_mode?: RelayEffectiveAiMode;
    ai_available?: boolean;
    ai_unavailable_reason?: string;
    server_llm_configured?: boolean;
    server_llm_model?: string;
    server_llm_base_url?: string;
  };
}

export interface RelayTestResult {
  ok: boolean;
  message: string;
  latency_ms?: number;
}

export interface RelaySyncUnsupportedItem {
  entity: string;
  count?: number;
  reason?: string;
}

export interface RelaySyncConflictItem {
  kind?: string;
  id?: string;
  resolution?: string;
  local_updated_at?: string;
  cloud_updated_at?: string;
  [key: string]: unknown;
}

export interface RelaySyncResult {
  ok: boolean;
  message: string;
  synced_at?: string;
  pulled_count?: number;
  pushed_count?: number;
  details?: Record<string, any>;
  action?: "pull" | "push" | "both";
  /** push/both 响应：云端暂不支持/未同步的实体列表 */
  unsupported_sync?: RelaySyncUnsupportedItem[];
  /** pull/both 响应：未同步实体列表（exercises / exercise_attempts 等） */
  unsupported?: RelaySyncUnsupportedItem[];
  /** pull/both 响应：同步冲突记录（保留本地较新版本待推送） */
  conflicts?: RelaySyncConflictItem[];
}

export interface RelayAiModeResult {
  ok: boolean;
  ai_mode: RelayAiMode;
  effective_ai_mode?: RelayEffectiveAiMode;
  ai_available?: boolean;
  ai_unavailable_reason?: string;
  message?: string;
}

export interface SyncRunCounts {
  written?: number;
  deleted?: number;
  conflicts?: number;
  resolutions?: number;
}

/** 新同步协议（lf-sync/1）结果：不再使用旧 HTTP 覆盖同步字段。 */
export interface SyncRunResult {
  ok: boolean;
  operation_id?: string;
  mode?: "pull" | "push" | "both" | string;
  auto?: boolean;
  cursor?: string;
  counts?: SyncRunCounts;
  conflicts?: number;
}

export interface SyncConflictEntry {
  exists: boolean;
  payload?: Record<string, unknown> | null;
  digest?: string | null;
  revision?: string | null;
  deleted_at?: string | null;
}

export interface SyncConflict {
  id: string;
  domain: string;
  entity_id: string;
  kind: string;
  status: string;
  local: SyncConflictEntry | null;
  remote: SyncConflictEntry | null;
  base?: SyncConflictEntry | null;
  base_revision?: string;
  local_revision?: string;
  remote_revision?: string;
  resolution?: string;
  created_at?: string;
  resolved_at?: string | null;
  resolved_revision?: string;
  resolved_uploaded?: boolean;
}

export interface ApiCompatRange {
  min: string;
  max: string;
}

export interface ServerComponentVersion {
  component: "server" | "web";
  current_version: string;
  latest_version: string;
  has_update: boolean;
  release_title?: string;
  release_notes?: string;
  published_at?: string;
  html_url?: string;
  image?: string;
  digest?: string;
  image_ref?: string;
  api_version?: string;
  supported_api?: ApiCompatRange | null;
  requires_server_api?: ApiCompatRange | null;
  order?: string[];
  published?: boolean;
  check_error?: string | null;
}

export interface ServerSystemVersion {
  component?: string;
  current_version: string;
  latest_version: string;
  has_update: boolean;
  release_title?: string;
  release_notes?: string;
  published_at?: string;
  html_url?: string;
  in_container: boolean;
  can_auto_update: boolean;
  update_driver: "disabled" | "manual";
  update_mode?: string;
  manifest_url?: string;
  web_manifest_url?: string;
  update_order?: string[];
  update_instructions?: string;
  deploy_command?: string;
  current_api_version?: string;
  supported_api?: ApiCompatRange | null;
  components?: Record<string, ServerComponentVersion>;
  web?: ServerComponentVersion;
  check_error?: string | null;
}

export interface ServerAIUsageBucket {
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  tokens: number;
}

export interface ServerAIUsageDay extends ServerAIUsageBucket {
  date: string;
}

export interface ServerAIUsageModel extends ServerAIUsageBucket {
  model: string;
}

export interface ServerAIUsageSummary {
  days: ServerAIUsageDay[];
  by_model: ServerAIUsageModel[];
  today: ServerAIUsageBucket;
  totals: ServerAIUsageBucket;
  window_days: number;
  note?: string;
}

export interface ServerLLMSceneConfig {
  base_url: string;
  model: string;
  has_api_key?: boolean;
  api_key_masked?: string;
  configured?: boolean;
}

export interface ServerLLMConfig {
  ok?: boolean;
  message?: string;
  ai_mode: RelayAiMode;
  effective_ai_mode?: RelayEffectiveAiMode;
  ai_available?: boolean;
  ai_unavailable_reason?: string;
  server_llm_configured: boolean;
  server_llm_model: string;
  server_llm_base_url: string;
  server_llm_api_key_masked?: string;
  worker_online?: boolean;
  scenes?: {
    vision?: ServerLLMSceneConfig;
    light?: ServerLLMSceneConfig;
  };
  ai_usage?: ServerAIUsageSummary | null;
}

export interface ServerLLMTestResult {
  ok: boolean;
  message: string;
  latency_ms?: number;
  model_reply?: string;
}


