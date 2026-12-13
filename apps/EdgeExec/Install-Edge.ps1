# 安裝「FX Edge Executor」：登入時自動啟動 FxExec.exe（面板兼看門狗）。
# 不需要管理員權限，不改防火牆，不動其他排程任務或 MT4。
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$exe = Join-Path $root 'FxExec.exe'
if (-not (Test-Path -LiteralPath $exe)) {
    Write-Host ('找不到 FxExec.exe：' + $exe + '（安裝檔要和 FxExec.exe 放在同一個資料夾）')
    exit 1
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskName = 'FX Edge Executor'
$notes = @()
$shortcuts = @()
$startup = $null

try {
    $action = New-ScheduledTaskAction -Execute $exe -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
    $principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
    $startup = '登入自啟排程任務'
} catch {
    $notes += ('排程任務建立失敗：' + $_.Exception.Message)
}

if (-not $startup) {
    try {
        $shell = New-Object -ComObject WScript.Shell
        $destination = [Environment]::GetFolderPath('Startup', 'Create')
        if (-not $destination) { throw '找不到使用者的「啟動」資料夾' }
        $shortcut = $shell.CreateShortcut((Join-Path $destination ($taskName + '.lnk')))
        $shortcut.TargetPath = $exe
        $shortcut.WorkingDirectory = $root
        $shortcut.Save()
        $startup = '「啟動」資料夾捷徑'
    } catch {
        $notes += ('啟動捷徑建立失敗：' + $_.Exception.Message)
    }
}

try {
    $shell = New-Object -ComObject WScript.Shell
    $desktop = [Environment]::GetFolderPath('DesktopDirectory', 'Create')
    if (-not $desktop) { throw '找不到桌面資料夾' }
    $shortcut = $shell.CreateShortcut((Join-Path $desktop ($taskName + '.lnk')))
    $shortcut.TargetPath = $exe
    $shortcut.WorkingDirectory = $root
    $shortcut.Save()
    $shortcuts += '桌面'
} catch {
    $notes += ('桌面捷徑建立失敗：' + $_.Exception.Message)
}

# 立即啟動一次（面板已在運行時，新的一份會自動退出）。
$launched = $false
try {
    Start-Process -FilePath $exe -WorkingDirectory $root
    $launched = $true
} catch {
    $notes += ('啟動失敗：' + $_.Exception.Message)
}

Write-Host ''
Write-Host '===== FX Edge Executor 安裝結果 ====='
Write-Host ('身分　　：' + $identity)
Write-Host ('程式　　：' + $exe)
if ($startup) { Write-Host ('登入自啟：已設定（' + $startup + '）') } else { Write-Host '登入自啟：未設定成功' }
if ($shortcuts.Count -gt 0) { Write-Host ('捷徑　　：' + ($shortcuts -join '、')) }
if ($launched) { Write-Host '立即啟動：已啟動，請看右下角系統匣圖示' } else { Write-Host '立即啟動：未成功' }
foreach ($n in $notes) { Write-Host ('注意　　：' + $n) }
if (-not $startup -or -not $launched) { exit 1 }
exit 0
