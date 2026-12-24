param([Parameter(Mandatory = $true)][int] $AppProcessId)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$deadline = [Diagnostics.Stopwatch]::StartNew()
$previous = [IntPtr]::Zero

while ($deadline.Elapsed.TotalSeconds -lt 12) {
    $tree = Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId
    $own = New-Object 'System.Collections.Generic.HashSet[int]'
    $null = $own.Add($AppProcessId)
    do {
        $count = $own.Count
        foreach ($item in $tree) {
            if ($own.Contains([int] $item.ParentProcessId)) { $null = $own.Add([int] $item.ProcessId) }
        }
    } while ($own.Count -gt $count)

    $window = Get-Process -Id @($own) -ErrorAction SilentlyContinue |
        Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero -and $_.ProcessName -notin @('conhost', 'OpenConsole', 'WindowsTerminal') } |
        Select-Object -First 1
    if ($window -and $window.MainWindowHandle -eq $previous) {
        @{title = [string] $window.MainWindowTitle} | ConvertTo-Json -Compress
        exit 0
    }
    $previous = if ($window) { $window.MainWindowHandle } else { [IntPtr]::Zero }
    Start-Sleep -Milliseconds 350
}
exit 1
