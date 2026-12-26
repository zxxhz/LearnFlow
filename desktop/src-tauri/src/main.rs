#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! LearnFlow 桌面壳（PRD §5.9 / §7.1）：
//! 启动时拉起本地后端，就绪后加载 127.0.0.1:8420；
//! 托盘常驻（显示窗口 / 退出），关窗最小化到托盘，退出时回收后端进程树。
//! 打包版（release）：拉起随包分发的 PyInstaller 后端（resources/backend/）；
//! 开发版（debug）：uv run python -m app.main（需已安装 uv）。

use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Duration;

use tauri::menu::{Menu, MenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Manager, RunEvent};
use tauri_plugin_autostart::{ManagerExt, MacosLauncher};

static EXITING: AtomicBool = AtomicBool::new(false);

#[cfg(windows)]
mod win_job {
    use std::ffi::c_void;
    use std::os::windows::io::AsRawHandle;
    use std::process::Child;

    const JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS: u32 = 9;
    const JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE: u32 = 0x2000;

    #[repr(C)]
    struct JobObjectBasicLimitInformation {
        per_process_user_time_limit: i64,
        per_job_user_time_limit: i64,
        limit_flags: u32,
        minimum_working_set_size: usize,
        maximum_working_set_size: usize,
        active_process_limit: u32,
        affinity: usize,
        priority_class: u32,
        scheduling_class: u32,
    }

    #[repr(C)]
    struct JobObjectExtendedLimitInformation {
        basic_limit_information: JobObjectBasicLimitInformation,
        io_info: [u64; 6],
        process_memory_limit: usize,
        job_memory_limit: usize,
        peak_process_memory_used: usize,
        peak_job_memory_used: usize,
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn CreateJobObjectW(lp_job_attributes: *const c_void, lp_name: *const u16) -> isize;
        fn SetInformationJobObject(
            h_job: isize,
            job_object_information_class: u32,
            lp_job_object_information: *const c_void,
            cb_job_object_information_length: u32,
        ) -> i32;
        fn AssignProcessToJobObject(h_job: isize, h_process: isize) -> i32;
        fn CloseHandle(h_object: isize) -> i32;
    }

    pub struct JobHandle(isize);

    impl Drop for JobHandle {
        fn drop(&mut self) {
            if self.0 != 0 {
                unsafe {
                    CloseHandle(self.0);
                }
            }
        }
    }

    pub fn attach_kill_on_close(child: &Child) -> Option<JobHandle> {
        unsafe {
            let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if job == 0 {
                return None;
            }
            let handle = JobHandle(job);
            let mut info: JobObjectExtendedLimitInformation = std::mem::zeroed();
            info.basic_limit_information.limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                handle.0,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                &info as *const _ as *const c_void,
                std::mem::size_of::<JobObjectExtendedLimitInformation>() as u32,
            );
            if ok == 0 {
                eprintln!("[learnflow] SetInformationJobObject 失败");
                return None;
            }
            let assigned = AssignProcessToJobObject(handle.0, child.as_raw_handle() as isize);
            if assigned == 0 {
                eprintln!("[learnflow] AssignProcessToJobObject 失败");
                return None;
            }
            Some(handle)
        }
    }
}

struct BackendProcess {
    child: Child,
    #[cfg(windows)]
    _job: Option<win_job::JobHandle>,
}

struct Backend(Mutex<Option<BackendProcess>>);

#[derive(Debug, PartialEq, Eq)]
enum WatchdogDecision {
    Healthy,
    Observe,
    Restart,
}

/// 后台常驻看护的判定（纯函数便于单测）：
/// - 健康检查成功：清零失败计数（Healthy）。
/// - 进程已退出：立即 Restart（不需要等连续失败）。
/// - 进程仍在运行但健康检查失败：累计到阈值 threshold 才 Restart，否则 Observe。
fn watchdog_decision(child_exited: bool, healthy: bool, failures: u32, threshold: u32) -> WatchdogDecision {
    if healthy {
        return WatchdogDecision::Healthy;
    }
    if child_exited {
        return WatchdogDecision::Restart;
    }
    if failures >= threshold.max(1) {
        WatchdogDecision::Restart
    } else {
        WatchdogDecision::Observe
    }
}

fn port() -> u16 {
    std::env::var("LEARNFLOW_PORT")
        .ok()
        .and_then(|p| p.parse().ok())
        .unwrap_or(8420)
}

fn backend_dir() -> PathBuf {
    if let Ok(p) = std::env::var("LEARNFLOW_BACKEND_DIR") {
        return PathBuf::from(p);
    }
    // 从 exe 向上找包含 backend/app 的目录（开发期 target/debug 在项目深处）
    if let Ok(exe) = std::env::current_exe() {
        let mut dir = exe.parent().map(|p| p.to_path_buf());
        while let Some(d) = dir {
            if d.join("backend").join("app").exists() {
                return d.join("backend");
            }
            dir = d.parent().map(|p| p.to_path_buf());
        }
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")).join("backend")
}

fn backend_ready(port: u16) -> bool {
    // TCP 可连只说明端口被占用；必须验证是 LearnFlow 后端：HTTP /api/system/access-info 返回 200
    // 且响应体是含 "port" 或 "lan_mode" 字段的 JSON——防止同端口的无关 SPA/静态服务
    // 用 200 空页把壳骗进别人的页面。回环来源免令牌（_AccessGuard）。
    let Ok(mut s) = TcpStream::connect(("127.0.0.1", port)) else {
        return false;
    };
    let _ = s.set_read_timeout(Some(Duration::from_secs(2)));
    let _ = s.set_write_timeout(Some(Duration::from_secs(2)));
    if s.write_all(b"GET /api/system/access-info HTTP/1.0\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        .is_err()
    {
        return false;
    }
    // HTTP/1.0 + Connection: close：读到对端关闭即完整响应；设上限防恶意服务灌数据
    let mut raw = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        match s.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                raw.extend_from_slice(&chunk[..n]);
                if raw.len() > 64 * 1024 {
                    return false;
                }
            }
            Err(_) => break,
        }
    }
    let text = String::from_utf8_lossy(&raw);
    if !text.starts_with("HTTP/") || !text.contains(" 200 ") {
        return false;
    }
    // 头与体以空行分隔；无体或解析不出 JSON 对象均视为未就绪
    let Some(body) = text.split_once("\r\n\r\n").map(|(_, b)| b) else {
        return false;
    };
    let Ok(v) = serde_json::from_str::<serde_json::Value>(body.trim()) else {
        return false;
    };
    // B1（v0.5.10 体检）：身份断言加强——除 port/lan_mode 外必须命中 /access-info
    // 的固定应用标识 learnflow，防同端口抢占者返回任意 JSON 骗过就绪探测后
    // 借壳 IPC 能力（notification/updater/process）实施钓鱼
    v.get("app").and_then(|x| x.as_str()) == Some("learnflow")
        && (v.get("port").is_some() || v.get("lan_mode").is_some())
}

fn packaged_backend_exe(app: &AppHandle) -> Option<PathBuf> {
    let exe = app
        .path()
        .resource_dir()
        .ok()?
        .join("backend")
        .join("learnflow-backend.exe");
    if exe.exists() {
        Some(exe)
    } else {
        eprintln!("[learnflow] 未找到内置后端：{}", exe.display());
        None
    }
}

/// 打包版后端日志文件：`<app_data_dir>/logs/backend.log`（追加写）。
/// 超过 5MB 先轮转为 backend.log.1（覆盖旧 .1，仅保留一份历史）。
/// 目录/文件打开失败返回 None，调用方降级 Stdio::null()——日志不能影响后端启动。
fn open_backend_log(app_data: &PathBuf) -> Option<std::fs::File> {
    const MAX_LOG_BYTES: u64 = 5 * 1024 * 1024;
    let logs_dir = app_data.join("logs");
    std::fs::create_dir_all(&logs_dir).ok()?;
    let log = logs_dir.join("backend.log");
    if let Ok(meta) = std::fs::metadata(&log) {
        if meta.len() > MAX_LOG_BYTES {
            let _ = std::fs::rename(&log, logs_dir.join("backend.log.1"));
        }
    }
    std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log)
        .ok()
}

fn spawn_backend(app: &AppHandle, port: u16) -> Option<BackendProcess> {
    // 打包版拉起 PyInstaller 后端（exe 同目录为只读安装区，数据走系统应用数据目录）；
    // LEARNFLOW_BACKEND_EXE 可在开发期显式指定打包后端联调。
    let backend: Option<PathBuf> = if let Ok(p) = std::env::var("LEARNFLOW_BACKEND_EXE") {
        Some(PathBuf::from(p))
    } else if cfg!(debug_assertions) {
        None
    } else {
        packaged_backend_exe(app)
    };

    let mut cmd = match backend {
        Some(exe) => {
            let mut c = Command::new(&exe);
            if let Some(dir) = exe.parent() {
                c.current_dir(dir);
            }
            if let Ok(data) = app.path().app_data_dir() {
                let _ = std::fs::create_dir_all(&data);
                c.env("APP_DATA_DIR", &data);
                // 打包版无控制台可看：stdout/stderr 追加重定向到 logs/backend.log，
                // 便于排查发布版后端崩溃；打不开日志则丢弃输出，照常启动
                match open_backend_log(&data) {
                    Some(f) => {
                        let stderr_f = f.try_clone().ok();
                        c.stdout(Stdio::from(f));
                        c.stderr(match stderr_f {
                            Some(sf) => Stdio::from(sf),
                            None => Stdio::null(),
                        });
                    }
                    None => {
                        c.stdout(Stdio::null());
                        c.stderr(Stdio::null());
                    }
                }
            }
            c
        }
        None => {
            let mut c = Command::new("uv");
            c.args(["run", "python", "-m", "app.main"])
                .current_dir(backend_dir());
            c
        }
    };
    cmd.env("APP_OPEN_BROWSER", "0")
        .env("APP_PORT", port.to_string());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW：不弹控制台
    }
    match cmd.spawn() {
        Ok(child) => {
            #[cfg(windows)]
            let job = win_job::attach_kill_on_close(&child);
            Some(BackendProcess {
                child,
                #[cfg(windows)]
                _job: job,
            })
        }
        Err(e) => {
            eprintln!("[learnflow] 后端进程启动失败（打包版应含内置后端，开发版需已安装 uv）: {e}");
            None
        }
    }
}

fn terminate_backend_process(mut proc_wrap: BackendProcess) {
    let already_exited = matches!(proc_wrap.child.try_wait(), Ok(Some(_)));
    if !already_exited {
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            let _ = Command::new("taskkill")
                .args(["/F", "/T", "/PID", &proc_wrap.child.id().to_string()])
                .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
                .spawn();
        }
        #[cfg(not(windows))]
        {
            let _ = proc_wrap.child.kill();
        }
    }
    let deadline = std::time::Instant::now() + Duration::from_secs(3);
    loop {
        match proc_wrap.child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if std::time::Instant::now() >= deadline {
                    break;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(_) => break,
        }
    }
}

fn main() {
    let port = port();

    tauri::Builder::default()
        // 单实例（须最先注册）：二次启动立即退出并唤起主实例窗口——后端只应有一个
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            show_main(app);
        }))
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec![]),
        ))
        // 每日复习提醒的系统通知（前端经 @tauri-apps/plugin-notification 调用）
        .plugin(tauri_plugin_notification::init())
        // 应用内自动更新（前端经 @tauri-apps/plugin-updater 检查/下载/安装，
        // 端点指向 GitHub Releases 的 latest.json，签名见 tauri.conf.json plugins.updater）
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_process::init())
        .manage(Backend(Mutex::new(None)))
        .setup(move |app| {
            let handle = app.handle().clone();

            // 启动时确保禁用开机自启（不再提供自启功能，清理历史残留注册表）
            let _ = handle.autolaunch().disable();

            // ---- 托盘菜单：显示窗口 / 退出 ----
            let show = MenuItem::with_id(app, "show", "显示窗口", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "退出", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&show, &quit])?;

            TrayIconBuilder::with_id("main-tray")
                .icon(app.default_window_icon().expect("missing icon").clone())
                .tooltip("LearnFlow · 学习 Agent")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_tray_icon_event(|tray, event| match event {
                    TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    }
                    | TrayIconEvent::DoubleClick {
                        button: MouseButton::Left,
                        ..
                    } => {
                        let app = tray.app_handle();
                        show_main(app);
                    }
                    _ => {}
                })
                .on_menu_event(move |app, event| match event.id().as_ref() {
                    "show" => show_main(app),
                    "quit" => app.exit(0),
                    _ => {}
                })
                .build(app)?;

            // ---- 后端就绪等待（独立线程，避免阻塞 setup） ----
            // 主窗口由 tauri.conf.json 定义（label=main，加载 start.html 启动页）
            std::thread::spawn(move || {
                let mut spawned = false;
                if !backend_ready(port) {
                    let proc_wrap = spawn_backend(&handle, port);
                    if let Ok(mut guard) = handle.state::<Backend>().0.lock() {
                        *guard = proc_wrap;
                    }
                    spawned = true;
                }
                let mut ready = backend_ready(port);
                for _ in 0..100 {
                    if ready || EXITING.load(Ordering::Acquire) {
                        break;
                    }
                    // 后端进程已闪退（如缺依赖）时提前报错，不必等满 60s
                    if spawned {
                        let died = {
                            let state = handle.state::<Backend>();
                            let res = match state.0.lock() {
                                Ok(mut guard) => match guard.as_mut() {
                                    Some(pw) => pw
                                        .child
                                        .try_wait()
                                        .map(|o| o.is_some())
                                        .unwrap_or(false),
                                    None => true,
                                },
                                Err(_) => true,
                            };
                            res
                        };
                        if died {
                            break;
                        }
                    }
                    std::thread::sleep(Duration::from_millis(600));
                    ready = backend_ready(port);
                }
                if let Some(win) = handle.get_webview_window("main") {
                    if ready {
                        let _ = win.eval(&format!(
                            "location.replace('http://127.0.0.1:{port}/')"
                        ));
                    } else {
                        let _ = win.eval(
                            "document.getElementById('msg').style.display='none';\
                             document.querySelector('.spin')?.remove();\
                             document.getElementById('err').style.display='block';",
                        );
                    }
                }
                // 运行期 watchdog：区分「进程已退出」与「暂时无响应」。
                // - 进程退出（try_wait 有子进程且已结束）：立即清理并重拉。
                // - 进程仍在工作但健康检查连续失败达到阈值（默认 3 次；每轮 3s 间隔 +
                //   最多 2s 探测超时，连续失败约 15s）：
                //   才判定失联并重启，避免大表格同步解析等短暂阻塞事件循环被单次 2s
                //   读超时误杀正在工作的后端。
                const HEALTH_FAIL_THRESHOLD: u32 = 3;
                let mut consecutive_health_failures: u32 = 0;
                std::thread::spawn(move || loop {
                    std::thread::sleep(Duration::from_secs(3));
                    if EXITING.load(Ordering::Acquire) {
                        break;
                    }
                    let child_state = {
                        let state = handle.state::<Backend>();
                        let res = match state.0.lock() {
                            Ok(mut guard) => match guard.as_mut() {
                                Some(pw) => match pw.child.try_wait() {
                                    Ok(Some(_)) => 2u8, // 已退出
                                    Ok(None) => 0u8,    // 仍在运行
                                    Err(_) => 1u8,      // 查询异常：按健康检查判断
                                },
                                None => 3u8, // 无子进程句柄（如首次就绪由外部启动）
                            },
                            Err(_) => 3u8,
                        };
                        res
                    };
                    let child_exited = child_state == 2;
                    let healthy = backend_ready(port);
                    if healthy {
                        consecutive_health_failures = 0;
                        continue;
                    }
                    let decision = if child_exited {
                        WatchdogDecision::Restart
                    } else {
                        consecutive_health_failures = consecutive_health_failures.saturating_add(1);
                        watchdog_decision(false, healthy, consecutive_health_failures, HEALTH_FAIL_THRESHOLD)
                    };
                    if decision == WatchdogDecision::Observe {
                        eprintln!(
                            "[learnflow] 后端健康检查暂时无响应（{}/{}），继续观察…",
                            consecutive_health_failures, HEALTH_FAIL_THRESHOLD
                        );
                        continue;
                    }
                    if EXITING.load(Ordering::Acquire) {
                        break;
                    }
                    consecutive_health_failures = 0;
                    if child_exited {
                        eprintln!("[learnflow] 后端进程已退出，尝试清理并重新拉起…");
                    } else {
                        eprintln!("[learnflow] 后端连续健康检查失败，判定失联，尝试清理并重新拉起…");
                    }
                    let old_proc = handle
                        .state::<Backend>()
                        .0
                        .lock()
                        .ok()
                        .and_then(|mut g| g.take());
                    if let Some(old) = old_proc {
                        terminate_backend_process(old);
                    }
                    if EXITING.load(Ordering::Acquire) {
                        break;
                    }
                    let new_proc = spawn_backend(&handle, port);
                    if let Ok(mut guard) = handle.state::<Backend>().0.lock() {
                        *guard = new_proc;
                    }
                    for _ in 0..20 {
                        if EXITING.load(Ordering::Acquire) {
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(600));
                        if backend_ready(port) {
                            break;
                        }
                    }
                    if !EXITING.load(Ordering::Acquire) && backend_ready(port) {
                        eprintln!("[learnflow] 后端已恢复");
                        if let Some(win) = handle.get_webview_window("main") {
                            let _ = win.eval(&format!(
                                "if(!location.href.startsWith('http://127.0.0.1:{port}'))location.replace('http://127.0.0.1:{port}/');"
                            ));
                        }
                    }
                });
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            // 关窗 → 隐藏到托盘（退出请走托盘菜单）
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                let _ = window.hide();
                api.prevent_close();
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        .run(|app, event| {
            if let RunEvent::Exit = event {
                EXITING.store(true, Ordering::Release);
                if let Some(proc_wrap) = app.state::<Backend>().0.lock().ok().and_then(|mut g| g.take()) {
                    terminate_backend_process(proc_wrap);
                }
            }
        });
}

fn show_main(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.show();
        let _ = win.unminimize();
        let _ = win.set_focus();
    }
}

#[cfg(test)]
mod tests {
    use super::{watchdog_decision, WatchdogDecision};

    #[test]
    fn single_timeout_does_not_restart_but_process_exit_does() {
        // 单次健康检查超时（进程仍在运行）：只观察，不重启
        assert_eq!(watchdog_decision(false, false, 1, 3), WatchdogDecision::Observe);
        // 连续失败达到阈值：判定失联并重启
        assert_eq!(watchdog_decision(false, false, 2, 3), WatchdogDecision::Observe);
        assert_eq!(watchdog_decision(false, false, 3, 3), WatchdogDecision::Restart);
        // 健康检查恢复成功：重置为 Healthy
        assert_eq!(watchdog_decision(false, true, 2, 3), WatchdogDecision::Healthy);
        // 进程真正退出：即使没有连续健康失败也立即重启
        assert_eq!(watchdog_decision(true, false, 1, 3), WatchdogDecision::Restart);
        assert_eq!(watchdog_decision(true, true, 0, 3), WatchdogDecision::Healthy);
    }
}
