; LearnFlow NSIS 安装/卸载钩子（tauri.conf.json → bundle.windows.nsis.installerHooks 引用）
; 背景：桌面壳退出后后端子进程 learnflow-backend.exe 可能残留（孤儿进程），
; 它会锁住 backend\_internal 下的文件（如 PIL 的 .pyd），导致覆盖安装失败。
; 仅终止「安装目录（$INSTDIR）下、且属于当前用户」的 LearnFlow 进程：
; 先结束桌面壳（learnflow-desktop.exe / LearnFlow.exe），再结束后端（learnflow-backend.exe）。
; 通过写入 $PLUGINSDIR\lf_kill.ps1 规避 NSIS_MAX_STRLEN=1024 截断，
; 并使用 Invoke-CimMethod -MethodName GetOwner（Get-CimInstance 返回的 CimInstance 无 .GetOwner() 方法）。

!macro LEARNFLOW_KILL_OWN_PROCESSES
  DetailPrint "正在结束当前用户的 LearnFlow 进程..."
  InitPluginsDir
  FileOpen $1 "$PLUGINSDIR\lf_kill.ps1" w
  FileWrite $1 "$$dir = [string]$$env:LF_INSTDIR$\r$\n"
  FileWrite $1 "if (-not $$dir) { exit 0 }$\r$\n"
  FileWrite $1 "$$dirPrefix = $$dir.TrimEnd('\').ToLower() + '\'$\r$\n"
  FileWrite $1 "$$me = [string]$$env:USERNAME$\r$\n"
  FileWrite $1 "if (-not $$me) { exit 0 }$\r$\n"
  FileWrite $1 "$$groups = @($\r$\n"
  FileWrite $1 "  @('learnflow-desktop.exe', 'LearnFlow.exe'),$\r$\n"
  FileWrite $1 "  @('learnflow-backend.exe')$\r$\n"
  FileWrite $1 ")$\r$\n"
  FileWrite $1 "foreach ($$names in $$groups) {$\r$\n"
  FileWrite $1 "  $$killed = @()$\r$\n"
  FileWrite $1 "  $$procs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $$names -contains $$_.Name })$\r$\n"
  FileWrite $1 "  foreach ($$p in $$procs) {$\r$\n"
  FileWrite $1 "    if ($$p.ProcessId -eq $$PID) { continue }$\r$\n"
  FileWrite $1 "    $$path = [string]$$p.ExecutablePath$\r$\n"
  FileWrite $1 "    if (-not $$path -or -not $$path.ToLower().StartsWith($$dirPrefix)) { continue }$\r$\n"
  FileWrite $1 "    $$owner = ''$\r$\n"
  FileWrite $1 "    try { $$owner = (Invoke-CimMethod -InputObject $$p -MethodName GetOwner -ErrorAction SilentlyContinue).User } catch {}$\r$\n"
  FileWrite $1 "    if ($$owner -and ($$owner -ieq $$me)) {$\r$\n"
  FileWrite $1 "      Stop-Process -Id $$p.ProcessId -Force -ErrorAction SilentlyContinue$\r$\n"
  FileWrite $1 "      $$killed += [int]$$p.ProcessId$\r$\n"
  FileWrite $1 "    }$\r$\n"
  FileWrite $1 "  }$\r$\n"
  FileWrite $1 "  if ($$killed.Count -gt 0) {$\r$\n"
  FileWrite $1 "    Wait-Process -Id $$killed -Timeout 5 -ErrorAction SilentlyContinue$\r$\n"
  FileWrite $1 "  }$\r$\n"
  FileWrite $1 "}$\r$\n"
  FileClose $1
  System::Call 'Kernel32::SetEnvironmentVariable(t "LF_INSTDIR", t "$INSTDIR")'
  nsExec::ExecToLog 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$PLUGINSDIR\lf_kill.ps1"'
  Pop $0
  Delete "$PLUGINSDIR\lf_kill.ps1"
  Sleep 500
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro LEARNFLOW_KILL_OWN_PROCESSES
!macroend

!macro NSIS_HOOK_POSTINSTALL
  ; 清理旧版本可能残留的 matplotlib 示例图片与工具栏图标，防止出现在用户的 Windows 图片/照片中
  RMDir /r "$INSTDIR\backend\_internal\matplotlib\mpl-data\sample_data"
  RMDir /r "$INSTDIR\backend\_internal\matplotlib\mpl-data\images"
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro LEARNFLOW_KILL_OWN_PROCESSES
!macroend
