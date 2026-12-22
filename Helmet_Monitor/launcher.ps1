# SafeOn 안전모 현장 관제 - 로컬 서버 실행기 (Windows PowerShell 5.1 호환, UTF-8 BOM 저장)
# 개발 폴더의 안전모_관리.bat 가 이 파일을 호출합니다.
#   -Action menu     (기본) 콘솔 메뉴. [1] 시작/열기  [2] 다시 시작(실행 중일 때만)  [0] 서버 종료 후 닫기
#   -Action start    서버 시작 후 브라우저 열기 (이미 켜져 있으면 열기만)
#   -Action open     start 와 같음
#   -Action restart  이 실행기가 관리하는 서버를 끄고 server.py 를 다시 시작 (브라우저는 새로 열지 않음)
#   -Action stop     runtime.json 토큰으로 서버 종료 (COM 포트 2개 모두 해제)
#   -Action status   RUNNING <주소> 또는 STOPPED
#   -Action setup    Python 환경과 패키지만 준비 (서버는 켜지 않음)
#   -NoBrowser       start/open 에서 브라우저를 열지 않음 (시험용)
param(
    [ValidateSet('menu','start','stop','status','open','setup','restart')]
    [string]$Action = 'menu',
    [switch]$NoBrowser
)
$ErrorActionPreference = 'Stop'
$projectDir = $PSScriptRoot
$venvDir = Join-Path $projectDir '.venv'
$venvPython = Join-Path $venvDir 'Scripts\python.exe'
$dataDir = Join-Path $projectDir 'data'
$runtimeFile = Join-Path $dataDir 'runtime.json'
$serverScript = Join-Path $projectDir 'server.py'
$outLog = Join-Path $dataDir 'server.log'
$errLog = Join-Path $dataDir 'server-error.log'
$shortcutTool = Join-Path $projectDir 'tools\create-shortcut.ps1'
$url = 'http://127.0.0.1:8877'
$minimumPython = [Version]'3.10'
$script:notice = ''
$script:noticeIsError = $false

# 메뉴 화면에 남길 마지막 작업 결과. 콘솔에도 바로 출력합니다.
function Set-HelmetNotice([string]$Text, [switch]$IsError) {
    $script:notice = $Text
    $script:noticeIsError = [bool]$IsError
    if ($IsError) { Write-Host $Text -ForegroundColor Red } else { Write-Host $Text }
}

function Get-HelmetHealth {
    try {
        $health = Invoke-RestMethod -Uri "$url/api/health" -TimeoutSec 2
        if ($health.app -eq 'helmet-monitor-local') { return $health }
    } catch { }
    return $null
}

# Runs an interpreter and returns its "major.minor" version only when the
# process really starts and reports Python >= 3.10. A missing base
# interpreter (broken venv), the Microsoft Store alias stub, or an old
# Python all return $null. Never throws.
function Get-HelmetPythonVersion([string]$Executable, [string[]]$Prefix = @()) {
    if ([string]::IsNullOrWhiteSpace($Executable)) { return $null }
    if (-not (Test-Path -LiteralPath $Executable -PathType Leaf)) { return $null }
    $ErrorActionPreference = 'Continue'
    try {
        # No double quotes here: Windows PowerShell 5.1 does not escape them for native commands.
        $probe = "import sys; print(sys.version_info[0], sys.version_info[1], sep='.')"
        $output = & $Executable @Prefix -I -c $probe 2>$null
        if ($LASTEXITCODE -ne 0) { return $null }
        $text = (@($output) | Where-Object { $_ -match '^\d+\.\d+$' } | Select-Object -Last 1)
        if (-not $text) { return $null }
        $version = [Version]$text
        if ($version -lt $minimumPython) { return $null }
        return $version
    } catch {
        return $null
    }
}

# Finds an installed Python >= 3.10 by actually invoking each candidate.
function Find-HelmetBasePython {
    $candidates = New-Object System.Collections.Generic.List[object]
    foreach ($name in @('py', 'python', 'python3')) {
        foreach ($command in @(Get-Command $name -CommandType Application -ErrorAction SilentlyContinue)) {
            if ($name -eq 'py') {
                $candidates.Add(@{ Path = $command.Source; Prefix = @('-3'); Label = 'py -3' })
            } else {
                $candidates.Add(@{ Path = $command.Source; Prefix = @(); Label = $name })
            }
        }
    }
    $roots = @()
    if ($env:LOCALAPPDATA) { $roots += Join-Path $env:LOCALAPPDATA 'Programs\Python' }
    if ($env:ProgramFiles) { $roots += $env:ProgramFiles }
    if (${env:ProgramFiles(x86)}) { $roots += ${env:ProgramFiles(x86)} }
    foreach ($root in $roots) {
        if (-not (Test-Path -LiteralPath $root)) { continue }
        $folders = Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match '^Python3\d+' } | Sort-Object Name -Descending
        foreach ($folder in $folders) {
            $exe = Join-Path $folder.FullName 'python.exe'
            if (Test-Path -LiteralPath $exe) { $candidates.Add(@{ Path = $exe; Prefix = @(); Label = $exe }) }
        }
    }
    foreach ($candidate in $candidates) {
        $version = Get-HelmetPythonVersion $candidate.Path $candidate.Prefix
        if ($version) {
            return @{ Path = $candidate.Path; Prefix = $candidate.Prefix; Version = $version; Label = $candidate.Label }
        }
    }
    return $null
}

# SHA-256 via .NET so the launcher does not depend on Get-FileHash module
# auto-loading (which can fail when PSModulePath is inherited from PowerShell 7).
function Get-HelmetFileDigest([string]$Path) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = [System.IO.File]::ReadAllBytes($Path)
        return ([System.BitConverter]::ToString($sha.ComputeHash($bytes))).Replace('-', '')
    } finally {
        $sha.Dispose()
    }
}

function Get-HelmetFullPath([string]$Path) {
    return [System.IO.Path]::GetFullPath($Path).TrimEnd('\')
}

function Test-HelmetPathInside([string]$Child, [string]$Root) {
    $childFull = Get-HelmetFullPath $Child
    $rootFull = Get-HelmetFullPath $Root
    return $childFull.StartsWith($rootFull + '\', [System.StringComparison]::OrdinalIgnoreCase)
}

# Returns the backup folder named in <base>\통합백업\current-task.txt when it
# exists and really lies inside that backup root; otherwise $null.
function Get-HelmetBackupDirectory {
    try {
        $backupRoot = Join-Path (Split-Path -Parent $projectDir) '통합백업'
        $taskFile = Join-Path $backupRoot 'current-task.txt'
        if (-not (Test-Path -LiteralPath $backupRoot -PathType Container)) { return $null }
        if (-not (Test-Path -LiteralPath $taskFile -PathType Leaf)) { return $null }
        $target = (Get-Content -LiteralPath $taskFile -Raw -Encoding UTF8)
        if ([string]::IsNullOrWhiteSpace($target)) { return $null }
        $target = $target.Trim()
        if (-not [System.IO.Path]::IsPathRooted($target)) { return $null }
        if (-not (Test-Path -LiteralPath $target -PathType Container)) { return $null }
        if (-not (Test-HelmetPathInside $target $backupRoot)) { return $null }
        return (Get-HelmetFullPath $target)
    } catch {
        return $null
    }
}

# Moves (never deletes) a broken .venv out of the way. The source must resolve
# exactly to <project>\.venv and look like a venv; the destination must stay
# inside the backup folder, or as a fallback inside the project folder.
function Move-HelmetBrokenEnvironment {
    $expected = Get-HelmetFullPath $venvDir
    $actual = Get-HelmetFullPath (Get-Item -LiteralPath $venvDir -Force).FullName
    if ($actual -ne $expected) { throw "예상하지 못한 폴더라 옮기지 않습니다: $actual" }
    if (-not (Test-Path -LiteralPath (Join-Path $venvDir 'pyvenv.cfg') -PathType Leaf)) {
        throw ".venv 가 Python 환경이 아닙니다(pyvenv.cfg 없음). 직접 이름을 바꾸거나 지우세요: $venvDir"
    }
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $backupDir = Get-HelmetBackupDirectory
    if ($backupDir) {
        $destination = Join-Path $backupDir ("broken-venv-$stamp")
        if (-not (Test-HelmetPathInside $destination $backupDir)) { throw '백업 대상 경로가 백업 폴더 밖입니다.' }
    } else {
        $destination = Join-Path $projectDir (".venv.broken-$stamp")
        if (-not (Test-HelmetPathInside $destination $projectDir)) { throw '대체 경로가 프로젝트 폴더 밖입니다.' }
    }
    if (Test-Path -LiteralPath $destination) { throw "대상 경로가 이미 있습니다: $destination" }
    Write-Host "실행되지 않는 Python 환경을 옮깁니다: $destination"
    Move-Item -LiteralPath $venvDir -Destination $destination
    if (Test-Path -LiteralPath $venvDir) { throw '.venv 를 옮기지 못했습니다. .venv 를 쓰는 프로그램을 닫고 다시 시도하세요.' }
}

function New-HelmetEnvironment {
    $base = Find-HelmetBasePython
    if (-not $base) {
        throw 'Python 3.10 이상을 찾지 못했습니다. python.org 에서 설치("Add to PATH" 체크)한 뒤 BAT 를 다시 실행하세요.'
    }
    Write-Host ("Python 환경 생성: {0} (Python {1})" -f $base.Label, $base.Version)
    $venvArguments = @($base.Prefix) + @('-m', 'venv', $venvDir)
    $ErrorActionPreference = 'Continue'
    & $base.Path @venvArguments
    $code = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($code -ne 0 -or -not (Get-HelmetPythonVersion $venvPython)) { throw 'Python 환경 생성에 실패했습니다.' }
}

function Initialize-HelmetEnvironment {
    $venvExists = Test-Path -LiteralPath $venvDir
    if ($venvExists -and -not (Get-HelmetPythonVersion $venvPython)) {
        Write-Host '.venv 를 실행할 수 없습니다(기준 Python 삭제 또는 3.10 미만). 다시 만듭니다...'
        Move-HelmetBrokenEnvironment
        $venvExists = $false
    }
    if (-not $venvExists) {
        Write-Host 'Python 환경 준비 중...'
        New-HelmetEnvironment
    }
    $requirements = Join-Path $projectDir 'requirements.lock'
    if (-not (Test-Path -LiteralPath $requirements)) { $requirements = Join-Path $projectDir 'requirements.txt' }
    if (-not (Test-Path -LiteralPath $requirements)) { throw 'requirements.lock / requirements.txt 가 없습니다.' }
    $stampFile = Join-Path $venvDir 'requirements.sha256'
    $digest = Get-HelmetFileDigest $requirements
    $savedDigest = if (Test-Path -LiteralPath $stampFile) { (Get-Content -LiteralPath $stampFile -Raw).Trim() } else { '' }
    $ErrorActionPreference = 'Continue'
    & $venvPython -c 'import fastapi, uvicorn, serial' 2>$null
    $importCode = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($importCode -ne 0 -or $digest -ne $savedDigest) {
        Write-Host '서버 패키지 설치 중 (처음 한 번은 인터넷 필요)...'
        & $venvPython -m pip install --disable-pip-version-check -r $requirements
        if ($LASTEXITCODE -ne 0) { throw '패키지 설치에 실패했습니다. 네트워크 연결을 확인하세요.' }
        & $venvPython -c 'import fastapi, uvicorn, serial'
        if ($LASTEXITCODE -ne 0) { throw '설치 후에도 서버 패키지를 불러올 수 없습니다.' }
        [System.IO.File]::WriteAllText($stampFile, $digest)
    }
}

# 개발 폴더의 "안전모 관제.lnk" 와 assets\helmet.ico 를 보조 스크립트로 맞춥니다.
# 보조 스크립트는 내용이 같으면 다시 쓰지 않으며, 실패해도 서버 실행을 막지 않습니다.
function Sync-HelmetShortcut {
    if (-not (Test-Path -LiteralPath $shortcutTool -PathType Leaf)) { return }
    try {
        & $shortcutTool -Quiet | Out-Null
    } catch {
        Write-Host ("바로가기 갱신 생략: {0}" -f $_.Exception.Message)
    }
}

function Open-HelmetBrowser {
    if ($NoBrowser) { return }
    try { Start-Process $url } catch { Write-Host "브라우저를 열지 못했습니다. 직접 여세요: $url" }
}

function Start-HelmetServerCore([switch]$SkipBrowser) {
    if (Get-HelmetHealth) {
        Set-HelmetNotice "서버가 이미 실행 중입니다: $url"
        if (-not $SkipBrowser) { Open-HelmetBrowser }
        return
    }
    Initialize-HelmetEnvironment
    Sync-HelmetShortcut
    [System.IO.Directory]::CreateDirectory($dataDir) | Out-Null
    $serverProcess = Start-Process -FilePath $venvPython -ArgumentList @('-u', ('"{0}"' -f $serverScript)) -WorkingDirectory $projectDir -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
    for ($attempt = 0; $attempt -lt 50; $attempt++) {
        if (Get-HelmetHealth) {
            Set-HelmetNotice "서버 시작 완료: $url"
            if (-not $SkipBrowser) { Open-HelmetBrowser }
            return
        }
        $serverProcess.Refresh()
        if ($serverProcess.HasExited) {
            if (Test-Path -LiteralPath $errLog) { Get-Content -LiteralPath $errLog -Tail 12 | Write-Host }
            throw "서버가 시작되지 않았습니다. 8877 포트 사용 여부와 로그를 확인하세요: $errLog"
        }
        Start-Sleep -Milliseconds 150
    }
    throw "서버 시작 대기 시간이 지났습니다. 로그를 확인하세요: $errLog"
}

function Stop-HelmetServerCore {
    if (-not (Get-HelmetHealth)) {
        Set-HelmetNotice '서버가 꺼져 있습니다.'
        return
    }
    if (-not (Test-Path -LiteralPath $runtimeFile)) { throw '실행 정보(runtime.json)가 없어 이 실행기가 관리하는 서버인지 확인할 수 없습니다. 아무 프로세스도 종료하지 않았습니다.' }
    $runtime = Get-Content -LiteralPath $runtimeFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($runtime.app -ne 'helmet-monitor-local' -or $runtime.port -ne 8877) { throw '서버 소유 정보를 확인할 수 없어 종료하지 않았습니다.' }
    Invoke-RestMethod -Method Post -Uri "$url/api/shutdown" -Headers @{ 'X-Local-Token' = $runtime.token } -TimeoutSec 3 | Out-Null
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        Start-Sleep -Milliseconds 150
        if (-not (Get-Process -Id $runtime.pid -ErrorAction SilentlyContinue)) { Set-HelmetNotice '서버 종료 완료. 안전모 COM 포트를 모두 해제했습니다.'; return }
    }
    throw "서버 종료가 예상보다 오래 걸립니다. 로그를 확인하세요: $errLog"
}

# 서버 시작/종료/재시작은 한 번에 하나만. 재시작은 같은 잠금 안에서 종료+시작을 이어서 수행합니다(중첩 잠금 없음).
function Invoke-HelmetServerOperation([scriptblock]$Operation) {
    $operationLock = New-Object System.Threading.Mutex($false, 'Local\HelmetMonitor8877')
    $acquired = $false
    try {
        try { $acquired = $operationLock.WaitOne(5000) } catch [System.Threading.AbandonedMutexException] { $acquired = $true }
        if (-not $acquired) { throw '다른 서버 작업이 진행 중입니다. 잠시 후 다시 시도하세요.' }
        & $Operation
    } finally {
        if ($acquired) { $operationLock.ReleaseMutex() }
        $operationLock.Dispose()
    }
}

function Start-HelmetServer { Invoke-HelmetServerOperation { Start-HelmetServerCore } }
function Stop-HelmetServer { Invoke-HelmetServerOperation { Stop-HelmetServerCore } }
function Restart-HelmetServer {
    Invoke-HelmetServerOperation {
        if (Get-HelmetHealth) { Stop-HelmetServerCore } else { Write-Host '서버가 꺼져 있어 바로 시작합니다.' }
        Start-HelmetServerCore -SkipBrowser
        Set-HelmetNotice "서버 다시 시작 완료: $url (열려 있는 웹 화면은 자동으로 다시 연결됩니다)"
    }
}
function Invoke-HelmetSetup {
    Invoke-HelmetServerOperation {
        Initialize-HelmetEnvironment
        Sync-HelmetShortcut
        $version = Get-HelmetPythonVersion $venvPython
        Set-HelmetNotice "Python 환경 준비 완료: $venvPython (Python $version)"
    }
}

# ----------------------------------------------------------------- 메뉴 -----
$helmetArt = @(
    '          .-------.          '
    '         /   | |   \         '
    '        /    | |    \        '
    '       |     | |     |       '
    '     __|_____|_|_____|__     '
    '    |___________________|    '
)

function Show-HelmetMenu([bool]$Running) {
    if (-not [Console]::IsOutputRedirected) { try { Clear-Host } catch { } }
    Write-Host ''
    Write-Host $helmetArt[0]
    Write-Host $helmetArt[1]
    Write-Host ($helmetArt[2] + '   SafeOn')
    Write-Host ($helmetArt[3] + '   안전모 현장 관제')
    Write-Host $helmetArt[4]
    Write-Host $helmetArt[5]
    Write-Host ''
    if ($Running) { Write-Host '  상태   : 실행 중' -ForegroundColor Green } else { Write-Host '  상태   : 꺼짐' }
    Write-Host "  주소   : $url"
    Write-Host "  로그   : $errLog"
    if ($script:notice) {
        if ($script:noticeIsError) { Write-Host "  결과   : $($script:notice)" -ForegroundColor Red } else { Write-Host "  결과   : $($script:notice)" }
    }
    Write-Host ''
    if ($Running) {
        Write-Host '  [1] 웹 열기'
        Write-Host '  [2] 서버 다시 시작'
    } else {
        Write-Host '  [1] 서버 시작 후 웹 열기'
    }
    Write-Host '  [0] 서버 종료 후 닫기'
    Write-Host ''
}

function Invoke-HelmetMenu {
    $emptyCount = 0
    while ($true) {
        $running = [bool](Get-HelmetHealth)
        Show-HelmetMenu $running
        try {
            if ([Console]::IsInputRedirected) {
                $selection = Read-Host '  선택'
            } else {
                Write-Host '  선택 (숫자 키): ' -NoNewline
                do {
                    $key = [Console]::ReadKey($true)
                } while ($key.Key -eq [ConsoleKey]::Enter)
                $selection = $key.KeyChar.ToString()
                Write-Host $selection
            }
        } catch {
            Write-Host '입력을 읽을 수 없어 메뉴를 닫습니다. 서버는 그대로 둡니다.'
            return 0
        }
        $selection = if ($null -eq $selection) { '' } else { $selection.Trim() }
        if ($selection -eq '') {
            $emptyCount++
            if ($emptyCount -ge 3) { Write-Host '입력이 없어 메뉴를 닫습니다. 서버는 그대로 둡니다.'; return 0 }
            continue
        }
        $emptyCount = 0
        if ($selection -eq '0') {
            try {
                Stop-HelmetServer
                return 0
            } catch {
                Write-Host ("[오류] {0}" -f $_.Exception.Message) -ForegroundColor Red
                Write-Host "로그: $errLog"
                Read-Host 'Enter 키를 누르면 닫습니다' | Out-Null
                return 1
            }
        }
        try {
            switch ($selection) {
                '1' { Start-HelmetServer }
                '2' { if ($running) { Restart-HelmetServer } else { Set-HelmetNotice '서버가 꺼져 있습니다. [1] 로 시작하세요.' } }
                default { Set-HelmetNotice '0, 1, 2 중에서 고르세요.' }
            }
        } catch {
            Set-HelmetNotice ("[오류] {0}  (로그: {1})" -f $_.Exception.Message, $errLog) -IsError
        }
    }
}

try {
    switch ($Action) {
        'start'   { Start-HelmetServer; exit 0 }
        'open'    { Start-HelmetServer; exit 0 }
        'stop'    { Stop-HelmetServer; exit 0 }
        'restart' { Restart-HelmetServer; exit 0 }
        'status'  { if (Get-HelmetHealth) { Write-Host "RUNNING $url" } else { Write-Host 'STOPPED' }; exit 0 }
        'setup'   { Invoke-HelmetSetup; exit 0 }
    }
    $code = @(Invoke-HelmetMenu) | Select-Object -Last 1
    exit ([int]$code)
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    Write-Host "로그: $errLog"
    if ($Action -eq 'menu') { Read-Host 'Enter 키를 누르면 닫습니다' | Out-Null }
    exit 1
}
