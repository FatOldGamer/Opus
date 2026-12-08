[CmdletBinding()]
param([Parameter(Mandatory)] [string] $Control)

$ErrorActionPreference = 'Stop'
$Control = [IO.Path]::GetFullPath($Control)
. (Join-Path $PSScriptRoot 'inventor_etw_window.ps1')
$profile = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot 'inventor_wait.wprp'))
$wpr = Join-Path $env:SystemRoot 'System32/wpr.exe'
$trace = Join-Path $Control 'inventor-defer-r7.etl'
$temp = Join-Path $Control 'wpr-temp'
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
$arm = $null
$owned = $false
$reason = 'startup_failed'
$status = [ordered]@{}

function Read-TraceSignal([string] $Name) {
    $path = Join-Path $Control $Name
    if (-not [IO.File]::Exists($path)) { return }
    $signal = Get-Content -LiteralPath $path -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($signal.nonce -cne $arm.nonce) { throw "Het ETW-signaal $Name hoort niet bij deze proef." }
    return $signal
}

try {
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'WPR vereist de bevestigde verhoging voor de gekozen kernelgebeurtenissen.'
    }
    if ([IO.File]::Exists($trace) -or [IO.Directory]::Exists($temp)) {
        throw 'Deze ETW-uitvoermap bevat al een opname of tijdelijke WPR-bestanden.'
    }
    $arm = Get-Content -LiteralPath (Join-Path $Control 'arm.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($arm.nonce -cnotmatch '^[0-9a-f]{32}$' -or $arm.action_limit_ms -ne 180000 -or
        $arm.qpc_frequency -ne [Diagnostics.Stopwatch]::Frequency -or $arm.gate_wait_ms -ne 480000 -or
        $arm.pid -le 0 -or $arm.window_tid -le 0 -or $arm.adapter_pid -le 0) {
        throw 'Het ETW-gatebewijs is ongeldig.'
    }
    $deadline = $arm.armed_qpc + [long]($arm.gate_wait_ms * $arm.qpc_frequency / 1000)
    if ($deadline -le [Diagnostics.Stopwatch]::GetTimestamp()) { throw 'Het ETW-gatebewijs is verlopen.' }
    if (Read-TraceSignal 'trace-expired.json') { throw 'De tekenproef wacht niet meer op ETW.' }
    $adapterProcess = Get-Process -Id $arm.adapter_pid -ErrorAction Stop
    $target = Get-Process -Id $arm.pid -ErrorAction Stop
    if ($target.ProcessName -ine 'Inventor' -or $target.SessionId -ne $adapterProcess.SessionId) {
        throw 'Het geregistreerde Inventor-proces is niet meer beschikbaar in de proefsessie.'
    }
    $instance = "OpusInventorR7-$($arm.nonce.Substring(0,12))"
    [void][IO.Directory]::CreateDirectory($temp)
    $status = [ordered]@{ nonce = $arm.nonce; pid = $arm.pid; window_tid = $arm.window_tid; instance = $instance
                         qpc_frequency = $arm.qpc_frequency; start_requested_qpc = [Diagnostics.Stopwatch]::GetTimestamp() }
    # Native stderr is retained in the receipt. Decide from the native exit code.
    $oldErrorPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $startOutput = & $wpr -start "$profile!InventorWait.Verbose" -filemode -recordtempto $temp -instancename $instance 2>&1
    $startCode = $LASTEXITCODE
    $ErrorActionPreference = $oldErrorPreference
    $status.start_exit_code = $startCode
    $status.start_output = @($startOutput | ForEach-Object { "$_" })
    if ($startCode -ne 0) { throw "De benoemde WPR-opname is geweigerd (exitcode $startCode)." }
    $owned = $true
    $status.ready_qpc = [Diagnostics.Stopwatch]::GetTimestamp()
    Write-InventorTraceReceipt $Control 'trace-ready.json' ([ordered]@{
        nonce = $arm.nonce; pid = $arm.pid; window_tid = $arm.window_tid; adapter_pid = $arm.adapter_pid
        qpc_frequency = $arm.qpc_frequency; ready_qpc = $status.ready_qpc; instance = $instance
    })
    $reason = 'capture_watchdog'
    $hostCutoff = $status.ready_qpc + [long](185 * $arm.qpc_frequency)
    $entry = $null
    while ([Diagnostics.Stopwatch]::GetTimestamp() -lt $hostCutoff) {
        if (Read-TraceSignal 'setter-exit.json') { $reason = 'setter_returned'; break }
        if (Read-TraceSignal 'action-returned.json') { $reason = 'action_returned'; break }
        if (Read-TraceSignal 'trace-expired.json') { $reason = 'arm_expired'; break }
        if ($adapterProcess.HasExited -or $target.HasExited) { $reason = 'process_exited'; break }
        if ($null -eq $entry) { $entry = Read-TraceSignal 'setter-enter.json' }
        if ($entry -and $entry.action_start_qpc -ge $status.ready_qpc -and
            [Diagnostics.Stopwatch]::GetTimestamp() -ge ($entry.action_start_qpc + [long](180 * $arm.qpc_frequency))) {
            $reason = 'action_limit'
            break
        }
        Start-Sleep -Milliseconds 40
    }
} catch {
    $record = [ordered]@{ nonce = if ($arm) { $arm.nonce } else { $null }
                         error = $_.Exception.Message; detail = $status }
    Write-InventorTraceReceipt $Control 'trace-failed.json' $record
    exit 1
} finally {
    if ($owned) {
        $status.stop_reason = $reason
        $status.stop_requested_qpc = [Diagnostics.Stopwatch]::GetTimestamp()
        $ErrorActionPreference = 'Continue'
        $stopOutput = & $wpr -stop $trace -skipPdbGen -instancename $instance 2>&1
        $stopCode = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        $status.stop_exit_code = $stopCode
        $status.stop_output = @($stopOutput | ForEach-Object { "$_" })
        $status.stop_finished_qpc = [Diagnostics.Stopwatch]::GetTimestamp()
        $status.etl_bytes = if ([IO.File]::Exists($trace)) { ([IO.FileInfo]::new($trace)).Length } else { 0 }
        Write-InventorTraceReceipt $Control 'trace-stopped.json' $status
    }
}
if ($stopCode -ne 0 -or $status.etl_bytes -le 0) { exit 2 }
