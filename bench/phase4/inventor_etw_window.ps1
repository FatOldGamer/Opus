function Write-InventorTraceReceipt([string] $Directory, [string] $Name, [System.Collections.IDictionary] $Record) {
    $path = Join-Path $Directory $Name
    $temporary = "$path.pending"
    $stream = [IO.File]::Open($temporary, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try {
        $bytes = [Text.UTF8Encoding]::new($false).GetBytes(($Record | ConvertTo-Json -Depth 12) + "`n")
        $stream.Write($bytes, 0, $bytes.Length)
    } finally { $stream.Dispose() }
    [IO.File]::Move($temporary, $path)
}

function Wait-InventorTraceArm([string] $Directory, [int] $InventorId, [int] $WindowThreadId) {
    if ($InventorId -le 0 -or $WindowThreadId -le 0) { throw 'Het ETW-doelproces en de vensterthread moeten bekend zijn.' }
    $state = [ordered]@{
        nonce = [guid]::NewGuid().ToString('N'); pid = $InventorId; window_tid = $WindowThreadId; adapter_pid = $PID
        qpc_frequency = [Diagnostics.Stopwatch]::Frequency; armed_qpc = [Diagnostics.Stopwatch]::GetTimestamp()
        armed_utc = [DateTime]::UtcNow.ToString('o'); gate_wait_ms = 480000; action_limit_ms = 180000
    }
    Write-InventorTraceReceipt $Directory 'arm.json' $state
    Write-PairedAuditProgress 'ETW gate ready'
    $gate = [Diagnostics.Stopwatch]::StartNew()
    $ready = Join-Path $Directory 'trace-ready.json'
    $cancelled = Join-Path $Directory 'trace-cancelled.json'
    $failed = Join-Path $Directory 'trace-failed.json'
    while ($gate.ElapsedMilliseconds -lt $state.gate_wait_ms) {
        if ([IO.File]::Exists($cancelled) -or [IO.File]::Exists($failed)) {
            throw 'De ETW-voorbereiding is afgebroken voordat de tekenactie startte.'
        }
        if ([IO.File]::Exists($ready)) {
            $receipt = Get-Content -LiteralPath $ready -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($receipt.nonce -cne $state.nonce -or $receipt.pid -ne $InventorId -or
                $receipt.window_tid -ne $WindowThreadId -or $receipt.adapter_pid -ne $PID -or
                $receipt.qpc_frequency -ne $state.qpc_frequency -or
                $receipt.ready_qpc -lt $state.armed_qpc) {
                throw 'Het ETW-startbewijs wijkt af van het voorbereide Inventor-proces.'
            }
            return $state
        }
        Start-Sleep -Milliseconds 40
    }
    Write-InventorTraceReceipt $Directory 'trace-expired.json' $state
    throw 'De ETW-vensterbevestiging is niet op tijd ontvangen.'
}
