// 思维导图自动保存控制器（框架无关，便于单测）
// 设计要点：
// 1. 每次编辑分配严格递增的版本号；
// 2. 同一时刻只允许一个保存请求在途，串行发送最新快照；
// 3. 只有最新版本保存成功才把状态置为 saved，迟到的旧回包不能清掉后续编辑的未保存状态；
// 4. 卸载（dispose）与 Agent 回包前冲刷（flush）都会把最新快照排入串行队列，避免旧请求晚到覆盖新树。
export type MindmapSaveStatus = "saved" | "saving" | "unsaved";

export interface MindmapAutosaverOptions<T> {
  debounceMs?: number;
  retryMs?: number;
  /** 真正落库一个快照；version 为该快照对应的编辑版本 */
  persist: (tree: T, version: number) => Promise<void>;
  onStatus?: (status: MindmapSaveStatus) => void;
  /** 返回 false 表示该错误不可重试（如 409 版本冲突），保持未保存状态并停止自动重试 */
  shouldRetry?: (error: unknown) => boolean;
}

export class MindmapAutosaver<T> {
  private editVersion = 0;
  private savedVersion = 0;
  private latestTree: T | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private running: Promise<void> | null = null;
  private disposed = false;
  private readonly debounceMs: number;
  private readonly retryMs: number;
  private readonly persist: (tree: T, version: number) => Promise<void>;
  private readonly onStatus?: (status: MindmapSaveStatus) => void;
  private readonly shouldRetry: (error: unknown) => boolean;

  constructor(options: MindmapAutosaverOptions<T>) {
    this.debounceMs = options.debounceMs ?? 800;
    this.retryMs = options.retryMs ?? 3000;
    this.persist = options.persist;
    this.onStatus = options.onStatus;
    this.shouldRetry = options.shouldRetry ?? (() => true);
  }

  get hasUnsavedChanges(): boolean {
    return this.latestTree !== null && this.savedVersion < this.editVersion;
  }

  /** 该版本是否仍是当前最新编辑（迟到的旧回包不得覆盖后续编辑） */
  isLatestVersion(version: number): boolean {
    return version >= this.editVersion;
  }

  /** 记录一次新编辑（调用方传入本次编辑后的完整树快照） */
  markDirty(tree: T): number {
    this.editVersion += 1;
    this.latestTree = tree;
    this.clearRetryTimer();
    this.setStatus("saving");
    this.clearDebounceTimer();
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.kick();
    }, this.debounceMs);
    return this.editVersion;
  }

  /** 丢弃未保存快照（版本冲突后选择重新加载云端或另存时使用） */
  reset(): void {
    this.clearDebounceTimer();
    this.clearRetryTimer();
    this.latestTree = null;
    this.editVersion = 0;
    this.savedVersion = 0;
    this.setStatus("saved");
  }

  /** 立即把最新待存快照按串行队列落库，并等待本轮队列结束 */
  flush(): Promise<void> {
    this.clearDebounceTimer();
    this.clearRetryTimer();
    if (this.hasUnsavedChanges) {
      return this.kick();
    }
    return (this.running ?? Promise.resolve()).catch(() => {});
  }

  /** 组件卸载：取消计时器并把未保存的最新快照排入串行队列（fire-and-forget） */
  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.clearDebounceTimer();
    this.clearRetryTimer();
    if (this.hasUnsavedChanges) {
      void this.kick().catch(() => {});
    }
  }

  private kick(): Promise<void> {
    if (this.running) {
      this.clearDebounceTimer();
      this.clearRetryTimer();
      return this.running;
    }
    this.clearDebounceTimer();
    this.clearRetryTimer();
    let run: Promise<void>;
    run = this.runLoop().finally(() => {
      if (this.running === run) this.running = null;
    });
    this.running = run;
    return run;
  }

  private async runLoop(): Promise<void> {
    while (this.latestTree !== null && this.savedVersion < this.editVersion) {
      const version = this.editVersion;
      const tree = this.latestTree;
      // 即将落库最新快照，取消此前等待触发的防抖计时器，避免重复调度
      this.clearDebounceTimer();
      try {
        await this.persist(tree, version);
      } catch (error) {
        this.setStatus("unsaved");
        if (version < this.editVersion && this.latestTree !== null) {
          // 旧快照失败不应阻塞后续新编辑：继续串行尝试最新快照
          continue;
        }
        if (!this.disposed && this.hasUnsavedChanges && this.shouldRetry(error)) {
          this.scheduleRetry();
        }
        return;
      }
      if (version > this.savedVersion) {
        this.savedVersion = version;
      }
      if (this.savedVersion >= this.editVersion) {
        this.setStatus("saved");
      } else {
        // 在途期间又有新编辑：保持未保存状态，由循环继续串行发送最新快照
        this.setStatus("saving");
      }
    }
  }

  private scheduleRetry(): void {
    this.clearRetryTimer();
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      void this.kick();
    }, this.retryMs);
  }

  private setStatus(status: MindmapSaveStatus): void {
    if (this.disposed) return;
    this.onStatus?.(status);
  }

  private clearDebounceTimer(): void {
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }

  private clearRetryTimer(): void {
    if (this.retryTimer) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
  }
}
