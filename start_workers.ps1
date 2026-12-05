# 多 Agent 任务队列启动脚本
# 用法：
#   .\start_workers.ps1                      # 只起控制器（8765，真实 inbox），外部 agent 自行接入
#   .\start_workers.ps1 -Port 8766 -InboxDir D:\temp\inbox   # 测试实例
#   .\start_workers.ps1 -WithBuiltInWorkers  # 控制器 + 4 答题 Worker + merger（需 OPENAI_API_KEY）
#   .\start_workers.ps1 -WithBuiltInWorkers -Mock            # 仅协议联调，禁止用于真实讨论
param(
    [int]$Port = 8765,
    [string]$InboxDir = "D:\Documents\knowledge\inbox",
    [string]$Python = "python",
    [switch]$WithBuiltInWorkers,
    [switch]$Mock
)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$env:BOARD_PORT = "$Port"
$env:OBSIDIAN_INBOX_DIR = $InboxDir

Write-Host "启动控制器: port=$Port inbox=$InboxDir"
$server = Start-Process -FilePath $Python -ArgumentList "`"$root\board_server.py`"" -WorkingDirectory $root -PassThru -NoNewWindow
Start-Sleep -Seconds 2

$worker = $null
if ($WithBuiltInWorkers) {
    if ($Mock) {
        Write-Host "警告：--Mock 仅用于协议联调，真实讨论请配置 OPENAI_API_KEY 后去掉 -Mock"
        $args = @("`"$root\agent_worker.py`"", "--all", "--mock", "--server", "http://127.0.0.1:$Port")
    } else {
        if (-not $env:OPENAI_API_KEY) { throw "未设置 OPENAI_API_KEY，无法启动真实 Worker；联调请加 -Mock" }
        $args = @("`"$root\agent_worker.py`"", "--all", "--server", "http://127.0.0.1:$Port")
    }
    $worker = Start-Process -FilePath $Python -ArgumentList $args -WorkingDirectory $root -PassThru -NoNewWindow
}

Write-Host "控制器 PID=$($server.Id)；控制台 http://127.0.0.1:$Port/"
if ($worker) { Write-Host "内置 Worker PID=$($worker.Id)" }
Write-Host "外部 agent 接入示例见 examples\doubao_worker_bridge.py；停止请手动结束对应 PID。"