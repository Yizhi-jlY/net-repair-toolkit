param(
  [Parameter(Mandatory = $true)][string]$Remote,
  [string]$Drive = 'Y:',
  [string]$ProbePath = 'Y:\',
  [int]$MountTimeoutSeconds = 45
)
$ErrorActionPreference = 'Continue'
$SshfsWin = 'C:\Program Files\SSHFS-Win\bin\sshfs-win.exe'
if (-not (Test-Path -LiteralPath $SshfsWin)) {
  Write-Output "ERROR SSHFS-Win not found: $SshfsWin"
  exit 2
}
$net = Join-Path $env:SystemRoot 'System32\net.exe'
& $net use $Drive /delete /y 2>$null | Out-Null
Start-Process -FilePath $SshfsWin -ArgumentList @('svc', $Remote, $Drive) -WindowStyle Hidden | Out-Null
$deadline = (Get-Date).AddSeconds($MountTimeoutSeconds)
while ((Get-Date) -lt $deadline) {
  Start-Sleep -Seconds 2
  if (Test-Path -LiteralPath $ProbePath) {
    Write-Output "MOUNTED $Drive probe=$ProbePath"
    exit 0
  }
}
Write-Output "ERROR failed to mount $Drive remote=$Remote"
exit 1
