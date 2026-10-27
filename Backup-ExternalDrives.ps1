[CmdletBinding()]
param(
    [string[]]$SourceDrives = @('E:', 'F:', 'G:', 'H:', 'I:'),
    [string]$DestinationRoot = 'Y:\备份',
    [ValidateRange(1, 128)]
    [int]$ThreadsPerDrive = 16,
    [ValidateRange(1, 5)]
    [int]$MaxParallelDrives = 5,
    [ValidateRange(0, 100)]
    [int]$RetryCount = 2,
    [ValidateRange(1, 60)]
    [int]$RetryWaitSeconds = 3,
    [switch]$Preview
)

$ErrorActionPreference = 'Stop'

function ConvertTo-WindowsArgument {
    param([Parameter(Mandatory = $true)][string]$Value)

    if ($Value -notmatch '[\s"]') { return $Value }

    # Quote according to the Windows command-line parsing rules, including
    # paths that end in a backslash.
    $builder = New-Object System.Text.StringBuilder
    [void]$builder.Append('"')
    $slashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq '\') {
            $slashes++
            continue
        }
        if ($character -eq '"') {
            [void]$builder.Append(('\' * (($slashes * 2) + 1)))
            [void]$builder.Append('"')
            $slashes = 0
            continue
        }
        if ($slashes -gt 0) {
            [void]$builder.Append(('\' * $slashes))
            $slashes = 0
        }
        [void]$builder.Append($character)
    }
    if ($slashes -gt 0) { [void]$builder.Append(('\' * ($slashes * 2))) }
    [void]$builder.Append('"')
    return $builder.ToString()
}

function Start-DriveCopy {
    param(
        [Parameter(Mandatory = $true)][string]$Drive,
        [Parameter(Mandatory = $true)][string]$RunLogDirectory
    )

    $driveName = $Drive.TrimEnd(':')
    $source = "$driveName`:\"
    $destination = Join-Path $DestinationRoot $driveName
    $logFile = Join-Path $RunLogDirectory "$driveName-robocopy.log"
    $arguments = @(
        $source,
        $destination,
        '/E',
        '/Z',
        "/MT:$ThreadsPerDrive",
        "/R:$RetryCount",
        "/W:$RetryWaitSeconds",
        '/COPY:DAT',
        '/DCOPY:DAT',
        '/XJ',
        '/FFT'
    )

    if ($Preview) { $arguments += '/L' }

    $arguments += "/UNILOG+:$logFile"
    $arguments += @('/XD')
    foreach ($folder in @('Windows', 'Program Files', 'Program Files (x86)', 'System Volume Information', '$RECYCLE.BIN', 'Recovery', 'PerfLogs')) {
        $arguments += (Join-Path $source $folder)
    }
    $arguments += @('/XF', 'pagefile.sys', 'hiberfil.sys', 'swapfile.sys')

    $quotedArguments = ($arguments | ForEach-Object { ConvertTo-WindowsArgument -Value $_ }) -join ' '
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = "$env:SystemRoot\System32\robocopy.exe"
    $startInfo.Arguments = $quotedArguments
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $startInfo
    [void]$process.Start()

    [pscustomobject]@{
        Drive       = $driveName
        Source      = $source
        Destination = $destination
        Log         = $logFile
        Process     = $process
        StartedAt   = Get-Date
    }
}

# Validate all sources and the network destination before starting any copy.
$normalizedDrives = @()
foreach ($drive in $SourceDrives) {
    $normalized = $drive.Trim().TrimEnd('\')
    if ($normalized -notmatch '^[A-Za-z]:$') {
        throw "无效的源盘符 '$drive'。请使用类似 E: 的盘符。"
    }
    $normalized = $normalized.ToUpperInvariant()
    if ($normalizedDrives -contains $normalized) {
        throw "源盘符重复：$normalized"
    }
    if ($DestinationRoot.StartsWith($normalized, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "目标目录位于源盘 $normalized 上，已停止以避免把备份复制回源盘。"
    }
    if (-not (Test-Path -LiteralPath "$normalized\" -PathType Container)) {
        throw "找不到源盘 $normalized。请连接硬盘并确认盘符后重试。"
    }
    $normalizedDrives += $normalized
}

if ($normalizedDrives.Count -eq 0) { throw '没有指定任何源盘。' }
if (-not (Test-Path -LiteralPath ([System.IO.Path]::GetPathRoot($DestinationRoot)) -PathType Container)) {
    throw "找不到目标盘 $([System.IO.Path]::GetPathRoot($DestinationRoot))。请先连接服务器网络盘并确认映射可用。"
}

if (-not $Preview) {
    New-Item -ItemType Directory -Path $DestinationRoot -Force | Out-Null
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$runLogDirectory = Join-Path $PSScriptRoot "备份日志\$stamp"
New-Item -ItemType Directory -Path $runLogDirectory -Force | Out-Null
$summaryLog = Join-Path $runLogDirectory '运行摘要.log'

function Write-RunLog {
    param([string]$Message)
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Message"
    Write-Host $line
    Add-Content -LiteralPath $summaryLog -Value $line -Encoding UTF8
}

$modeText = if ($Preview) { '预览模式（不会复制文件）' } else { '正式备份' }
Write-RunLog "开始：$modeText；目标：$DestinationRoot；每盘线程：$ThreadsPerDrive；同时处理盘数：$MaxParallelDrives。"
Write-RunLog "源盘：$($normalizedDrives -join ', ')。日志目录：$runLogDirectory"
Write-RunLog '排除系统目录：Windows、Program Files、Program Files (x86)、System Volume Information、$RECYCLE.BIN、Recovery、PerfLogs，以及 pagefile/hiberfil/swapfile。'

$pending = New-Object System.Collections.Generic.Queue[string]
foreach ($drive in $normalizedDrives) { $pending.Enqueue($drive) }
$active = New-Object System.Collections.ArrayList
$results = New-Object System.Collections.ArrayList
$lastStatusAt = Get-Date

while ($pending.Count -gt 0 -or $active.Count -gt 0) {
    while ($pending.Count -gt 0 -and $active.Count -lt $MaxParallelDrives) {
        $drive = $pending.Dequeue()
        $job = Start-DriveCopy -Drive $drive -RunLogDirectory $runLogDirectory
        [void]$active.Add($job)
        Write-RunLog "已启动 $($job.Source) -> $($job.Destination)（PID $($job.Process.Id)）；日志：$($job.Log)"
    }

    for ($index = $active.Count - 1; $index -ge 0; $index--) {
        $job = $active[$index]
        $job.Process.Refresh()
        if ($job.Process.HasExited) {
            $job.Process.WaitForExit()
            $exitCode = $job.Process.ExitCode
            if ($null -eq $exitCode) {
                $exitCode = 16
                Write-RunLog "错误：无法读取 $($job.Source) 的 Robocopy 退出码，按失败处理。"
            }
            $elapsed = (Get-Date) - $job.StartedAt
            $status = if ($exitCode -lt 8) { '完成' } else { '失败' }
            Write-RunLog "$status：$($job.Source) -> $($job.Destination)；Robocopy 退出码 $exitCode；用时 $([int]$elapsed.TotalMinutes) 分钟；日志：$($job.Log)"
            [void]$results.Add([pscustomobject]@{ Drive = $job.Drive; ExitCode = $exitCode; Log = $job.Log })
            $job.Process.Dispose()
            $active.RemoveAt($index)
        }
    }

    if (((Get-Date) - $lastStatusAt).TotalSeconds -ge 10 -and $active.Count -gt 0) {
        $statusParts = foreach ($job in $active) {
            $elapsed = (Get-Date) - $job.StartedAt
            "$($job.Drive): 运行中 $([int]$elapsed.TotalMinutes) 分钟（PID $($job.Process.Id)）"
        }
        Write-RunLog "状态：$($statusParts -join '；')"
        $lastStatusAt = Get-Date
    }

    if ($active.Count -gt 0) { Start-Sleep -Seconds 2 }
}

$failed = @($results | Where-Object { $_.ExitCode -ge 8 })
if ($failed.Count -eq 0) {
    Write-RunLog '全部任务结束。Robocopy 退出码 0–7 均表示成功（包括有文件被复制或存在差异）。再次运行同一命令可继续未完成的备份。'
    exit 0
}

Write-RunLog "有 $($failed.Count) 个盘复制失败。Robocopy 退出码 8 或更高表示存在复制错误；请查看对应盘符日志，修复问题后重新运行本脚本。"
exit 1
