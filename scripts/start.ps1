param(
    [switch]$BackendOnly,
    [switch]$UiOnly
)

$ErrorActionPreference = "Stop"

[Console]::InputEncoding = [System.Text.UTF8Encoding]::new()
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new()
$OutputEncoding = [System.Text.UTF8Encoding]::new()
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

function Test-PythonWorks([string]$Exe) {
    try {
        & $Exe -c "import fastapi, uvicorn" | Out-Null
        return $LASTEXITCODE -eq 0
    }
    catch {
        return $false
    }
}

function Get-PythonExe {
    $candidates = @(
        (Join-Path $ProjectRoot ".venv\Scripts\python.exe"),
        (Join-Path $ProjectRoot "venv\Scripts\python.exe")
    )
    foreach ($item in $candidates) {
        if ((Test-Path $item) -and (Test-PythonWorks $item)) { return $item }
        if (Test-Path $item) {
            Write-Host "检测到 $item，但无法导入 fastapi/uvicorn。虚拟环境可能从其他机器拷贝，解释器路径已失效。"
        }
    }
    return $null
}

function Test-HttpOk([string]$Url, [hashtable]$Headers = $null) {
    try {
        $params = @{
            Uri             = $Url
            UseBasicParsing = $true
            TimeoutSec      = 2
        }
        if ($Headers) { $params.Headers = $Headers }
        $response = Invoke-WebRequest @params
        return $response.StatusCode -ge 200 -and $response.StatusCode -lt 300
    }
    catch {
        return $false
    }
}

function Test-PortListening([int]$Port) {
    try {
        $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        return $null -ne $conns
    }
    catch {
        return $false
    }
}

function Test-ArhBackend {
    try {
        $health = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 2
        return $health.name -eq "ARH" -and $health.ok -eq $true
    }
    catch { return $false }
}

function Wait-ArhBackend($Process) {
    for ($i = 0; $i -lt 60; $i++) {
        if ($Process.HasExited) { return $false }
        if (Test-ArhBackend) { return $true }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Test-ArhUi {
    try {
        $ui = Invoke-RestMethod -Uri "http://$HostAddress`:$UiPort/__arh_ui_health" -TimeoutSec 2
        return $ui.name -eq "ARH" -and $ui.frontend -eq "react" -and $ui.backend -eq $env:VITE_DASHBOARD_API_BASE_URL
    }
    catch { return $false }
}

function Wait-ArhUi($Process) {
    for ($i = 0; $i -lt 45; $i++) {
        if ($Process.HasExited) { return $false }
        if (Test-ArhUi) { return $true }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Write-PidFile([string]$Name, $Process) {
    if ($null -eq $Process) { return }
    $path = Join-Path $RuntimeDir $Name
    Set-Content -Path $path -Value $Process.Id -Encoding ascii
}

function Remove-PidFile([string]$Name) {
    $path = Join-Path $RuntimeDir $Name
    if (Test-Path $path) { Remove-Item $path -Force -ErrorAction SilentlyContinue }
}

function Stop-ManagedProcess($Process, [string]$PidName) {
    if ($PidName) { Remove-PidFile $PidName }
    if ($null -eq $Process) { return }
    try {
        if (-not $Process.HasExited) {
            & taskkill.exe /PID $Process.Id /T /F 2>$null | Out-Null
        }
    }
    catch { }
}

function ConvertTo-ProcessArgumentLine([string[]]$Arguments) {
    # Windows PowerShell 的 Start-Process -ArgumentList 不会给含空格参数加引号。
    $quoted = foreach ($arg in $Arguments) {
        if ($arg -match '[\s"]') {
            '"' + ($arg -replace '\\', '\\' -replace '"', '\"') + '"'
        }
        else {
            $arg
        }
    }
    return ($quoted -join ' ')
}

function Start-ManagedProcess {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$ArgumentList,
        [Parameter(Mandatory = $true)][string]$WorkingDirectory
    )
    return Start-Process -FilePath $FilePath -ArgumentList (ConvertTo-ProcessArgumentLine $ArgumentList) -WorkingDirectory $WorkingDirectory -PassThru -NoNewWindow
}

function Start-ViteProcess {
    $uiRoot = Join-Path $ProjectRoot "ui"
    $viteJs = Join-Path $uiRoot "node_modules\vite\bin\vite.js"
    if (-not (Test-Path $viteJs)) {
        throw "前端依赖缺失。请在 ui 目录执行 npm ci。"
    }
    # 使用相对路径，避免把含空格的绝对路径拆成多个参数。
    return Start-ManagedProcess -FilePath "node" -ArgumentList @(".\node_modules\vite\bin\vite.js", "dev", "--host", $HostAddress, "--port", "$UiPort") -WorkingDirectory $uiRoot
}

function Open-ArhUi([string]$Token) {
    $url = "http://$HostAddress`:$UiPort/#arh_token=$Token"
    Start-Process $url | Out-Null
    Write-Host "已打开 ARH 界面 http://$HostAddress`:$UiPort/"
}

$Python = Get-PythonExe
if (-not $Python) {
    Write-Host "未找到可用的项目虚拟环境 Python。请在 $ProjectRoot 重建 .venv 并安装依赖，例如："
    Write-Host "  py -3.14 -m venv .venv"
    Write-Host "  .\.venv\Scripts\python.exe -m pip install -e ."
    exit 1
}

try {
    $configJson = & $Python -c 'import json; from agent.core import settings as s; print(json.dumps(dict(host=s.HOST, port=s.PORT, ui_port=s.UI_PORT, data_dir=str(s.ARH_DATA_DIR))))'
    if ($LASTEXITCODE -ne 0) { throw "无法读取 ARH 启动配置。请检查环境变量和 .env。" }
    $config = $configJson | ConvertFrom-Json
    if ($config.host -ne "127.0.0.1") { throw "ARH 只允许监听 127.0.0.1。" }
    if ($config.port -lt 1 -or $config.port -gt 65535 -or $config.ui_port -lt 1 -or $config.ui_port -gt 65535) {
        throw "ARH_PORT 和 ARH_UI_PORT 必须在 1 到 65535 之间。"
    }
    if ($UiOnly -and $BackendOnly) { throw "不能同时指定 UiOnly 和 BackendOnly。" }
}
catch {
    Write-Host $_
    exit 1
}

$HostAddress = $config.host
$BackendPort = $config.port
$UiPort = $config.ui_port
$env:VITE_DASHBOARD_API_BASE_URL = "http://$HostAddress`:$BackendPort"
$HealthUrl = "$env:VITE_DASHBOARD_API_BASE_URL/health"
$SessionUrl = "$env:VITE_DASHBOARD_API_BASE_URL/dashboard/api/session"
$RuntimeDir = Join-Path $config.data_dir "runtime"
$TokenPath = Join-Path $RuntimeDir "session-token"

$backend = $null
$vite = $null
$startedBackend = $false
$startedVite = $false

try {
    if ($UiOnly) {
        if (Test-PortListening $UiPort) { throw "界面端口 $UiPort 已被占用。" }
        $vite = Start-ViteProcess
        $startedVite = $true
        if (-not (Wait-ArhUi $vite)) { throw "Vite 未能在时限内就绪。" }
    }
    elseif (Test-ArhBackend) {
        if (-not (Test-Path $TokenPath)) {
            Write-Host "端口 $BackendPort 上已有服务，但找不到当前数据目录的令牌文件。请不要结束未知进程；确认 ARH_DATA_DIR 后重试。"
            exit 1
        }
        $token = (Get-Content -Path $TokenPath -Encoding utf8 -ErrorAction Stop | Select-Object -First 1).Trim()
        if (-not $token) {
            Write-Host "已有实例的令牌文件为空，无法校验。请不要结束未知进程。"
            exit 1
        }
        $sessionOk = Test-HttpOk $SessionUrl @{ Authorization = "Bearer $token" }
        if (-not $sessionOk) {
            Write-Host "已有 ARH 实例，但当前令牌无法校验。请不要为重新授权而结束未知进程。"
            exit 1
        }
        if ($BackendOnly) {
            Write-Host "ARH 后端已在运行。"
            exit 0
        }
        $uiUp = Test-ArhUi
        if (-not $uiUp) {
            if (Test-PortListening $UiPort) {
                throw "界面端口 $UiPort 已被占用，或运行的界面未连接当前后端。请检查端口配置。"
            }
            Write-Host "后端已在运行，正在启动界面..."
            try {
                $vite = Start-ViteProcess
            }
            catch {
                Write-Host $_
                exit 1
            }
            $startedVite = $true
            Write-PidFile "vite.pid" $vite
            if (-not (Wait-ArhUi $vite)) {
                throw "Vite 未能在时限内就绪。"
            }
        }
        Open-ArhUi $token
        if (-not $startedVite) { exit 0 }
    }
    else {
        if (Test-PortListening $BackendPort) {
            Write-Host "端口 $BackendPort 已被其他程序占用。ARH 不会结束未知进程，请改端口或释放该端口后重试。"
            exit 1
        }
        if (-not $BackendOnly) {
            if (Test-PortListening $UiPort) {
                throw "界面端口 $UiPort 已被占用。请检查端口配置。"
            }
            $viteJs = Join-Path $ProjectRoot "ui\node_modules\vite\bin\vite.js"
            if (-not (Test-Path $viteJs)) {
                Write-Host "前端依赖缺失。请在 ui 目录执行 npm ci。"
                exit 1
            }
        }

        New-Item -ItemType Directory -Force -Path $RuntimeDir | Out-Null
        Write-Host "正在启动 ARH 后端..."
        $backend = Start-ManagedProcess -FilePath $Python -ArgumentList @("-m", "uvicorn", "agent.app:app", "--host", $HostAddress, "--port", "$BackendPort") -WorkingDirectory $ProjectRoot
        $startedBackend = $true
        Write-PidFile "backend.pid" $backend
        if (-not (Wait-ArhBackend $backend)) {
            throw "后端健康检查失败：$HealthUrl"
        }
        if (-not (Test-Path $TokenPath)) {
            throw "后端已启动，但未找到令牌文件。"
        }
        $token = (Get-Content -Path $TokenPath -Encoding utf8 | Select-Object -First 1).Trim()
        if (-not $token) {
            throw "令牌文件为空。"
        }

        if (-not $BackendOnly) {
            Write-Host "正在启动 ARH 界面..."
            $vite = Start-ViteProcess
            $startedVite = $true
            Write-PidFile "vite.pid" $vite
            if (-not (Wait-ArhUi $vite)) {
                throw "Vite 未能在时限内就绪。"
            }
            Open-ArhUi $token
        }
        else {
            Write-Host "ARH 后端已就绪 $HealthUrl"
        }
    }

    Write-Host "按 Ctrl+C 停止本次启动器创建的进程。"
    while ($true) {
        if ($startedBackend -and $backend -and $backend.HasExited) {
            throw "backend exited $($backend.ExitCode)"
        }
        if ($startedVite -and $vite -and $vite.HasExited) {
            throw "vite exited $($vite.ExitCode)"
        }
        Start-Sleep -Seconds 1
    }
}
catch {
    Write-Host $_
    exit 1
}
finally {
    if ($startedVite) { Stop-ManagedProcess $vite "vite.pid" }
    if ($startedBackend) { Stop-ManagedProcess $backend "backend.pid" }
}
