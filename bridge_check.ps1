# bridge_check.ps1 - one-click ras-https-bridge check (started by bridge_check.bat)
# Read-only: only GET calls (enumerateComponents / isConnected / isSequenceRunning / GetSequenceError).
# Nothing is staged or started on the sequencer.
# Settings come from station_schedule.json in this folder (bridge, component, launcher_dir).

param([switch]$NoPause)

$ErrorActionPreference = "Continue"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Bridge = "https://localhost:8443/v1"
$Component = "vw_zonals/socket0/pzm_sequencer"
$LauncherDirs = @("D:\RVTech\RASLauncher", "C:\RVTech\RASLauncher")
$SeqPattern = '^[\w-]+/socket\d+/\w+_sequencer(-\w+)?$'
$MqttPort = 5001

$LogDir = Join-Path $Here "bridge_check_logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir ("bridge_check_{0}.txt" -f (Get-Date -Format "yyyyMMdd_HHmmss"))
$Results = New-Object System.Collections.ArrayList

function Log([string]$Text, [string]$Color = "Gray") {
    Write-Host $Text -ForegroundColor $Color
    Add-Content -Path $LogFile -Value $Text -Encoding UTF8
}
function Result([string]$Name, [bool]$Ok, [string]$Detail, [string]$Fix = "") {
    [void]$Results.Add([pscustomobject]@{ Name = $Name; Ok = $Ok; Detail = $Detail; Fix = $Fix })
    if ($Ok) { Log ("  [PASS] {0}: {1}" -f $Name, $Detail) "Green" }
    else { Log ("  [FAIL] {0}: {1}" -f $Name, $Detail) "Red"; if ($Fix) { Log ("         -> " + $Fix) "Yellow" } }
}
function Section([string]$Title) { Log ""; Log ("== " + $Title + " ==") "Cyan" }

function Get-ListenInfo([int]$Port) {
    # returns list of "address (process pid)" that listen on the port
    $out = @()
    try {
        $conns = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction Stop
        foreach ($c in $conns) {
            $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
            $out += ("{0} ({1} pid {2})" -f $c.LocalAddress, $(if ($p) { $p.ProcessName } else { "?" }), $c.OwningProcess)
        }
    } catch {
        try {
            foreach ($line in (netstat -ano -p TCP 2>$null)) {
                if ($line -match "^\s*TCP\s+(\S+):$Port\s+\S+\s+LISTENING\s+(\d+)") {
                    $p = Get-Process -Id ([int]$Matches[2]) -ErrorAction SilentlyContinue
                    $out += ("{0} ({1} pid {2})" -f $Matches[1], $(if ($p) { $p.ProcessName } else { "?" }), $Matches[2])
                }
            }
        } catch { }
    }
    if (-not $out) {
        # last resort: try to connect
        $tc = New-Object Net.Sockets.TcpClient
        try {
            if ($tc.ConnectAsync("127.0.0.1", $Port).Wait(2000) -and $tc.Connected) { $out += "127.0.0.1 (process unknown)" }
        } catch { } finally { $tc.Close() }
    }
    return $out
}

$CurlExe = (Get-Command curl.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source

function Invoke-Bridge([string]$Url) {
    # GET the url, ignore the self-signed certificate (same as curl -k), no proxy.
    # returns @{ Ok; Status; Body; Ms; Error }
    $sw = [Diagnostics.Stopwatch]::StartNew()
    if ($CurlExe) {
        $tmp = [IO.Path]::GetTempFileName()
        $code = & $CurlExe -k -s -S --ssl-no-revoke --noproxy "*" --max-time 40 -o $tmp -w "%{http_code}" $Url 2>&1
        $exit = $LASTEXITCODE
        $sw.Stop()
        $body = ""
        if (Test-Path $tmp) { $body = [IO.File]::ReadAllText($tmp, [Text.Encoding]::UTF8); Remove-Item $tmp -Force }
        if ($exit -ne 0) {
            $msg = ($code | Out-String).Trim()
            switch ($exit) {
                7 { $msg = "connection refused (nothing listens on the port) - curl exit 7. $msg" }
                28 { $msg = "timeout after 40 s - curl exit 28. $msg" }
                35 { $msg = "TLS handshake failed - curl exit 35. $msg" }
                default { $msg = "curl exit $exit. $msg" }
            }
            return @{ Ok = $false; Status = 0; Body = $body; Ms = $sw.ElapsedMilliseconds; Error = $msg }
        }
        $status = [int]("$code".Trim() -replace '\D', '')
        return @{ Ok = ($status -ge 200 -and $status -lt 300); Status = $status; Body = $body; Ms = $sw.ElapsedMilliseconds; Error = "" }
    }
    # fallback without curl.exe
    if ($PSVersionTable.PSVersion.Major -ge 6) {
        try {
            $resp = Invoke-WebRequest -Uri $Url -SkipCertificateCheck -NoProxy -TimeoutSec 40 -UseBasicParsing -SkipHttpErrorCheck
            $sw.Stop()
            $st = [int]$resp.StatusCode
            return @{ Ok = ($st -ge 200 -and $st -lt 300); Status = $st; Body = [string]$resp.Content; Ms = $sw.ElapsedMilliseconds; Error = "" }
        } catch {
            $sw.Stop()
            return @{ Ok = $false; Status = 0; Body = ""; Ms = $sw.ElapsedMilliseconds; Error = $_.Exception.Message }
        }
    }
    # Windows PowerShell 5.1: .NET WebClient
    try {
        [Net.ServicePointManager]::ServerCertificateValidationCallback = { $true }
        try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor 12288 } catch {
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 }
        $wc = New-Object Net.WebClient
        $wc.Proxy = $null
        $wc.Encoding = [Text.Encoding]::UTF8
        $body = $wc.DownloadString($Url)
        $sw.Stop()
        return @{ Ok = $true; Status = 200; Body = $body; Ms = $sw.ElapsedMilliseconds; Error = "" }
    } catch [Net.WebException] {
        $sw.Stop()
        $resp = $_.Exception.Response
        if ($resp) {
            $sr = New-Object IO.StreamReader($resp.GetResponseStream())
            return @{ Ok = $false; Status = [int]$resp.StatusCode; Body = $sr.ReadToEnd(); Ms = $sw.ElapsedMilliseconds; Error = "" }
        }
        return @{ Ok = $false; Status = 0; Body = ""; Ms = $sw.ElapsedMilliseconds; Error = $_.Exception.Message }
    }
}

function Parse-Json([string]$Text) {
    if (-not $Text -or -not $Text.Trim()) { return $null }
    $t = $Text.Trim()
    if ($t -eq "true") { return $true }
    if ($t -eq "false") { return $false }
    if ($t -eq "null") { return $null }
    try { return ($t | ConvertFrom-Json) } catch { return $t }
}
function Is-ErrorReply($Obj) {
    return ($Obj -is [psobject] -and $Obj.PSObject.Properties.Name -contains "code" -and $Obj.PSObject.Properties.Name -contains "error")
}
function Call([string]$Method, [string]$Route = $Component) {
    $url = "{0}/{1}/{2}" -f $Bridge.TrimEnd('/'), $Route.Trim('/'), $Method
    $r = Invoke-Bridge $url
    $obj = Parse-Json $r.Body
    $r.Obj = $obj
    $r.Url = $url
    $r.ApiError = $(if (Is-ErrorReply $obj) { "[{0}] {1}" -f $obj.code, $obj.error } else { "" })
    $short = $r.Body
    if ($short -and $short.Length -gt 300) { $short = $short.Substring(0, 300) + " ..." }
    Log ("  GET {0}  ->  HTTP {1}, {2} ms  {3}" -f $url, $r.Status, $r.Ms, $(if ($r.Error) { $r.Error } else { $short })) "DarkGray"
    return $r
}

# ---------------------------------------------------------------- 1. settings
Log ("ESS bridge check  {0}  on {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $env:COMPUTERNAME) "White"
Section "1. Settings"
$schedFile = Join-Path $Here "station_schedule.json"
if (Test-Path $schedFile) {
    try {
        $sched = [IO.File]::ReadAllText($schedFile, [Text.Encoding]::UTF8) | ConvertFrom-Json
        if ($sched.bridge) { $Bridge = [string]$sched.bridge }
        if ($sched.component) { $Component = [string]$sched.component }
        if ($sched.launcher_dir) { $LauncherDirs = @([string]$sched.launcher_dir) + $LauncherDirs }
        Log "  station_schedule.json read"
    } catch { Log ("  [WARN] station_schedule.json cannot be read: " + $_.Exception.Message) "Yellow" }
} else { Log "  [WARN] station_schedule.json not found next to this tool - using defaults" "Yellow" }
$uri = [Uri]$Bridge
$Port = $uri.Port
Log ("  bridge    = {0}" -f $Bridge)
Log ("  component = {0}" -f $Component)
Log ("  curl.exe  = {0}" -f $(if ($CurlExe) { $CurlExe } else { "not found (using .NET)" }))
$proxy = @(Get-ChildItem env: | Where-Object { $_.Name -match 'proxy' } | ForEach-Object { "$($_.Name)=$($_.Value)" })
Log ("  proxy env = {0}" -f $(if ($proxy) { $proxy -join "; " } else { "none" }))
if ($uri.Scheme -ne "https" -or $Port -ne 8443) {
    Result "Bridge URL" $false $Bridge "Bridge doc SIQ-MTE-TPR-00005 Rev1.1: use https://localhost:8443/v1"
}

# ---------------------------------------------------------------- 2. processes and ports
Section "2. Processes and ports"
$bridgeProc = @(Get-Process -Name "ras-https-bridge" -ErrorAction SilentlyContinue)
if ($bridgeProc) {
    $paths = ($bridgeProc | ForEach-Object { try { $_.Path } catch { "?" } }) -join ", "
    Result "Bridge process" $true ("ras-https-bridge running (pid {0}) {1}" -f (($bridgeProc | ForEach-Object Id) -join ","), $paths)
} else {
    Result "Bridge process" $false "ras-https-bridge.exe is not running" "Start RAS / LTA Tester, then run launch.bat in the Launcher folder (keep the bridge window open)"
}

$listen = @(Get-ListenInfo $Port)
if ($listen) {
    $other = @($listen | Where-Object { $_ -notmatch 'ras-https-bridge' -and $_ -notmatch 'process unknown' -and $_ -notmatch '\(\? ' })
    if ($other -and -not ($listen | Where-Object { $_ -match 'ras-https-bridge' })) {
        Result "Port $Port" $false ("used by another program: " + ($listen -join ", ")) "Close that program or ask IT; the bridge needs port $Port"
    } else {
        Result "Port $Port" $true ("listening: " + ($listen -join ", "))
    }
} else {
    Result "Port $Port" $false "nothing listens on port $Port (this is WinError 10061 / connection refused)" "The bridge is not running or failed to start - read its window and ras-https-bridge-logs\"
}

$mqtt = @(Get-ListenInfo $MqttPort)
if ($mqtt) { Result "RAS MQTT broker $MqttPort" $true ("listening: " + ($mqtt -join ", ")) }
else { Result "RAS MQTT broker $MqttPort" $false "nothing listens on 127.0.0.1:$MqttPort" "Start RAS / LTA Tester and load the station configuration (the bridge talks to RAS through this broker)" }

# offer to start the bridge
if (-not $listen) {
    $launchDir = $LauncherDirs | Where-Object { $_ -and (Test-Path -LiteralPath ([IO.Path]::Combine($_, "ras-https-bridge.exe"))) } | Select-Object -First 1
    if ($launchDir -and -not $NoPause) {
        Log ""
        $ans = Read-Host ("  Bridge found in {0}. Start it now? (Y/N)" -f $launchDir)
        if ($ans -match '^[Yy]') {
            Start-Process -FilePath ([IO.Path]::Combine($launchDir, "ras-https-bridge.exe")) -WorkingDirectory $launchDir
            Log "  Started - waiting up to 15 s for port $Port ..."
            for ($i = 0; $i -lt 15 -and -not $listen; $i++) { Start-Sleep -Seconds 1; $listen = @(Get-ListenInfo $Port) }
            if ($listen) {
                foreach ($x in @($Results | Where-Object { $_.Name -in @("Bridge process", "Port $Port") })) { $Results.Remove($x) }
                Result "Bridge start" $true ("listening: " + ($listen -join ", "))
            }
            else { Result "Bridge start" $false "still not listening after 15 s" "Read the bridge window / ras-https-bridge-logs\ in $launchDir" }
        }
    } elseif (-not $launchDir) {
        Log ("  (ras-https-bridge.exe not found in: {0} - add ""launcher_dir"" to station_schedule.json to enable auto start)" -f ($LauncherDirs -join ", ")) "DarkGray"
    }
}

# ---------------------------------------------------------------- 3. bridge calls
Section "3. Bridge calls (read-only)"
$enum = Call "enumerateComponents" "IOManager"
$names = @()
if ($enum.Ok -and -not $enum.ApiError -and $enum.Obj) {
    $names = @($enum.Obj)
    $seqs = @($names | Where-Object { $_ -match $SeqPattern })
    Result "IOManager/enumerateComponents" $true ("{0} components, sequencers: {1}" -f $names.Count, $(if ($seqs) { $seqs -join ", " } else { "(none)" }))
    if ($enum.Ms -gt 1500) {
        Log ("  [WARN] {0} ms per call. If localhost is slow, try bridge https://127.0.0.1:{1}/v1 (doc 5.6: IPv6 ::1 first)" -f $enum.Ms, $Port) "Yellow"
    }
    if ($names -contains $Component.Trim('/')) {
        Result "Component" $true "$Component is on this tester"
    } else {
        Result "Component" $false "$Component is NOT on this tester" ("Set ""component"" in station_schedule.json to one of: " + $(if ($seqs) { $seqs -join ", " } else { "(no sequencer - check the RAS configuration)" }))
    }
} else {
    $why = $(if ($enum.Error) { $enum.Error } elseif ($enum.ApiError) { $enum.ApiError } else { "HTTP $($enum.Status) $($enum.Body)" })
    $fix = "Start the bridge (launch.bat) and RAS / LTA Tester"
    if ($why -match 'TLS|SSL|schannel|certificate') { $fix = "TLS problem: restart the bridge from the Launcher folder (launch.bat)" }
    elseif ($why -match '510002|504') { $fix = "The bridge runs but RAS does not answer: start RAS / LTA Tester" }
    Result "IOManager/enumerateComponents" $false $why $fix
}

if ($names -contains $Component.Trim('/')) {
    $c = Call "isConnected"
    if ($c.Ok -and -not $c.ApiError -and $c.Obj -eq $true) { Result "isConnected" $true "true" }
    else { Result "isConnected" $false $(if ($c.ApiError) { $c.ApiError } elseif ($c.Error) { $c.Error } else { [string]$c.Body }) "Sequencer not up on the bus: check RAS / LTA Tester and that the sequencer package is installed" }

    $r = Call "isSequenceRunning"
    if ($r.Ok -and -not $r.ApiError -and $r.Obj -eq $false) { Result "isSequenceRunning" $true "false (idle, ready to start)" }
    elseif ($r.Obj -eq $true) { Result "isSequenceRunning" $false "true - a sequence is running now" "Wait for it to finish or abort it in LTA Tester UI / Launcher" }
    else { Result "isSequenceRunning" $false $(if ($r.ApiError) { $r.ApiError } elseif ($r.Error) { $r.Error } else { [string]$r.Body }) }

    $e = Call "GetSequenceError"
    if ($e.Ok -and -not $e.ApiError) {
        if ($null -eq $e.Obj) { Log "  [INFO] GetSequenceError: null" }
        else { Log ("  [INFO] GetSequenceError (previous run, warning only): {0}" -f $e.Body) "Yellow" }
    }
}

# ---------------------------------------------------------------- summary
# the bridge answered -> process-name / port-lookup results are not real failures
$okNames = @($Results | Where-Object { $_.Ok } | ForEach-Object Name)
if ($okNames -contains "IOManager/enumerateComponents") {
    foreach ($x in @($Results | Where-Object { -not $_.Ok -and $_.Name -in @("Bridge process", "Port $Port", "Bridge start") })) { $Results.Remove($x) }
}
if ($okNames -contains "isConnected") {
    foreach ($x in @($Results | Where-Object { -not $_.Ok -and $_.Name -eq "RAS MQTT broker $MqttPort" })) { $Results.Remove($x) }
}
Section "Summary"
$fails = @($Results | Where-Object { -not $_.Ok })
if (-not $fails) {
    Log "  ALL PASS - the bridge and the sequencer are ready. ESS_STATION can run." "Green"
} else {
    Log ("  {0} check(s) failed. Fix the first one first:" -f $fails.Count) "Red"
    $n = 1
    foreach ($f in $fails) {
        Log ("   {0}. {1}: {2}" -f $n, $f.Name, $f.Detail) "Red"
        if ($f.Fix) { Log ("      -> " + $f.Fix) "Yellow" }
        $n++
    }
}
Log ""
Log ("Report saved: " + $LogFile) "White"
if (-not $NoPause) { [void](Read-Host "Press Enter to close") }
if ($fails) { exit 1 } else { exit 0 }
