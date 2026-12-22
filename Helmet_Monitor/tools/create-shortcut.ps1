# SafeOn 안전모 관제 - 바로가기(.lnk)와 아이콘(helmet.ico) 생성 도구 (Windows PowerShell 5.1 호환)
#
# 하는 일
#   1. assets\helmet.ico 가 없으면(또는 -RebuildIcon) web\helmet.svg 와 같은 기하(반원 돔, 세로 리브 2개, 챙)를
#      .NET System.Drawing 으로 그려 16/32/48/256 크기의 ICO 로 저장합니다. 흰색 안전모 + 어두운 배경(현재 로고와 동일).
#      외부 라이브러리나 변환기는 쓰지 않습니다.
#   2. 개발 폴더(Helmet_Monitor 의 상위)에 "안전모 관제.lnk" 를 만들어 "안전모_관리.bat" 을 가리키게 합니다.
#      작업 폴더는 BAT 가 있는 폴더, 아이콘은 helmet.ico 입니다. 내용이 이미 같으면 다시 쓰지 않습니다(-Force 로 강제).
#
# 사용 예 (어느 폴더에서든):
#   powershell -NoProfile -ExecutionPolicy Bypass -File "Helmet_Monitor\tools\create-shortcut.ps1"
#   ... -RebuildIcon      아이콘을 다시 그림
#   ... -Force            바로가기를 무조건 다시 씀
#   ... -Quiet            결과 요약만 출력
#
# .bat 파일 연결/레지스트리/다른 바로가기는 건드리지 않습니다.
param(
    [string]$ProjectDir = '',
    [string]$BatPath = '',
    [string]$ShortcutPath = '',
    [string]$IconPath = '',
    [switch]$RebuildIcon,
    [switch]$Force,
    [switch]$Quiet
)
$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($ProjectDir)) { $ProjectDir = Split-Path -Parent $PSScriptRoot }
$ProjectDir = [System.IO.Path]::GetFullPath($ProjectDir).TrimEnd('\')
$parentDir = Split-Path -Parent $ProjectDir
if ([string]::IsNullOrWhiteSpace($BatPath)) { $BatPath = Join-Path $parentDir '안전모_관리.bat' }
if ([string]::IsNullOrWhiteSpace($ShortcutPath)) { $ShortcutPath = Join-Path $parentDir '안전모 관제.lnk' }
if ([string]::IsNullOrWhiteSpace($IconPath)) { $IconPath = Join-Path $ProjectDir 'assets\helmet.ico' }

function Write-Info([string]$Text) { if (-not $Quiet) { Write-Host $Text } }

# ---------------------------------------------------------------- icon -----
# web\helmet.svg (viewBox 0 0 40 40):
#   M7 26v-5a13 13 0 0 1 26 0v5   돔: (7,26)-(7,21), 중심 (20,21) 반지름 13 의 위쪽 반원, (33,21)-(33,26)
#   M16 9v11 / m8-11v11           세로 리브: x=16, x=24, y 9..20
#   M5 26h30v6H5z                 챙: (5,26) 30x6 사각형
function New-HelmetBitmap([int]$Size) {
    $bitmap = New-Object System.Drawing.Bitmap($Size, $Size, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
    try {
        $graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
        $graphics.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
        $graphics.Clear([System.Drawing.Color]::Transparent)

        # 어두운 배경 타일(현재 로고 스크린샷과 같은 거의 검정). 모서리는 살짝 둥글게.
        $background = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 11, 11, 11))
        $radius = [Math]::Max(1.0, $Size / 8.0)
        $tile = New-Object System.Drawing.Drawing2D.GraphicsPath
        $d = $radius * 2
        $w = [single]$Size
        $tile.AddArc(0, 0, $d, $d, 180, 90)
        $tile.AddArc($w - $d, 0, $d, $d, 270, 90)
        $tile.AddArc($w - $d, $w - $d, $d, $d, 0, 90)
        $tile.AddArc(0, $w - $d, $d, $d, 90, 90)
        $tile.CloseFigure()
        $graphics.FillPath($background, $tile)
        $tile.Dispose(); $background.Dispose()

        # 40 단위 좌표계를 Size 에 맞춰 축소. 작은 크기에서는 선이 사라지지 않게 최소 굵기를 둠.
        $scale = $Size / 40.0
        $strokeWidth = [Math]::Max(1.6, 2.4 * $scale)
        $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::FromArgb(255, 245, 245, 245), [single]$strokeWidth)
        $pen.StartCap = [System.Drawing.Drawing2D.LineCap]::Square
        $pen.EndCap = [System.Drawing.Drawing2D.LineCap]::Square
        $pen.LineJoin = [System.Drawing.Drawing2D.LineJoin]::Miter
        $graphics.ScaleTransform([single]$scale, [single]$scale)

        $dome = New-Object System.Drawing.Drawing2D.GraphicsPath
        $dome.AddLine([single]7, [single]26, [single]7, [single]21)
        $dome.AddArc([single]7, [single]8, [single]26, [single]26, [single]180, [single]180)
        $dome.AddLine([single]33, [single]21, [single]33, [single]26)
        $graphics.DrawPath($pen, $dome)
        $dome.Dispose()

        $graphics.DrawLine($pen, [single]16, [single]9, [single]16, [single]20)
        $graphics.DrawLine($pen, [single]24, [single]9, [single]24, [single]20)
        $graphics.DrawRectangle($pen, [single]5, [single]26, [single]30, [single]6)
        $pen.Dispose()
    } finally {
        $graphics.Dispose()
    }
    return $bitmap
}

# 32bpp BGRA DIB(아래→위) + AND 마스크. 16/32/48 은 전통 BMP 항목, 256 은 PNG 항목(Vista 이상 지원).
function Get-HelmetDibBytes([System.Drawing.Bitmap]$Bitmap) {
    $size = $Bitmap.Width
    $rect = New-Object System.Drawing.Rectangle(0, 0, $size, $size)
    $data = $Bitmap.LockBits($rect, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    try {
        $stride = $data.Stride
        $raw = New-Object byte[] ($stride * $size)
        [System.Runtime.InteropServices.Marshal]::Copy($data.Scan0, $raw, 0, $raw.Length)
    } finally {
        $Bitmap.UnlockBits($data)
    }
    $pixelBytes = $size * $size * 4
    $maskStride = [int][Math]::Ceiling($size / 32.0) * 4
    $maskBytes = $maskStride * $size
    $stream = New-Object System.IO.MemoryStream
    $writer = New-Object System.IO.BinaryWriter($stream)
    $writer.Write([int32]40)                 # biSize
    $writer.Write([int32]$size)              # biWidth
    $writer.Write([int32]($size * 2))        # biHeight (XOR + AND)
    $writer.Write([int16]1)                  # biPlanes
    $writer.Write([int16]32)                 # biBitCount
    $writer.Write([int32]0)                  # biCompression BI_RGB
    $writer.Write([int32]($pixelBytes + $maskBytes))
    $writer.Write([int32]0); $writer.Write([int32]0); $writer.Write([int32]0); $writer.Write([int32]0)
    for ($row = $size - 1; $row -ge 0; $row--) {
        $writer.Write($raw, $row * $stride, $size * 4)
    }
    $writer.Write((New-Object byte[] $maskBytes))   # 알파를 쓰므로 AND 마스크는 0
    $writer.Flush()
    [byte[]]$bytes = $stream.ToArray()
    $writer.Dispose(); $stream.Dispose()
    return ,$bytes   # 쉼표: PowerShell 이 byte[] 를 풀어 object[] 로 바꾸지 않게 함
}

function Get-HelmetPngBytes([System.Drawing.Bitmap]$Bitmap) {
    $stream = New-Object System.IO.MemoryStream
    $Bitmap.Save($stream, [System.Drawing.Imaging.ImageFormat]::Png)
    [byte[]]$bytes = $stream.ToArray()
    $stream.Dispose()
    return ,$bytes
}

function New-HelmetIcon([string]$Path) {
    Add-Type -AssemblyName System.Drawing
    $sizes = @(16, 32, 48, 256)
    $images = New-Object System.Collections.Generic.List[object]
    foreach ($size in $sizes) {
        $bitmap = New-HelmetBitmap $size
        try {
            if ($size -ge 256) { [byte[]]$bytes = Get-HelmetPngBytes $bitmap } else { [byte[]]$bytes = Get-HelmetDibBytes $bitmap }
        } finally {
            $bitmap.Dispose()
        }
        $images.Add(@{ Size = $size; Bytes = $bytes })
    }
    $stream = New-Object System.IO.MemoryStream
    $writer = New-Object System.IO.BinaryWriter($stream)
    $writer.Write([int16]0); $writer.Write([int16]1); $writer.Write([int16]$images.Count)
    $offset = 6 + 16 * $images.Count
    foreach ($image in $images) {
        $dimension = if ($image.Size -ge 256) { 0 } else { $image.Size }
        $writer.Write([byte]$dimension); $writer.Write([byte]$dimension)
        $writer.Write([byte]0); $writer.Write([byte]0)
        $writer.Write([int16]1); $writer.Write([int16]32)
        $writer.Write([int32]$image.Bytes.Length); $writer.Write([int32]$offset)
        $offset += $image.Bytes.Length
    }
    foreach ($image in $images) {
        [byte[]]$payload = $image.Bytes
        $writer.Write($payload, 0, $payload.Length)
    }
    $writer.Flush()
    $directory = Split-Path -Parent $Path
    [System.IO.Directory]::CreateDirectory($directory) | Out-Null
    [System.IO.File]::WriteAllBytes($Path, $stream.ToArray())
    $writer.Dispose(); $stream.Dispose()
}

# ------------------------------------------------------------ shortcut -----
function Get-HelmetShortcutInfo([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $shell = New-Object -ComObject WScript.Shell
    try {
        $link = $shell.CreateShortcut($Path)
        return @{ TargetPath = $link.TargetPath; WorkingDirectory = $link.WorkingDirectory; IconLocation = $link.IconLocation; Description = $link.Description }
    } finally {
        [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
    }
}

function Set-HelmetShortcut([string]$Path, [string]$Target, [string]$WorkingDirectory, [string]$Icon) {
    $shell = New-Object -ComObject WScript.Shell
    try {
        $link = $shell.CreateShortcut($Path)
        $link.TargetPath = $Target
        $link.WorkingDirectory = $WorkingDirectory
        $link.IconLocation = "$Icon,0"
        $link.Description = 'SafeOn 안전모 현장 관제 (로컬 서버 실행 메뉴)'
        $link.WindowStyle = 1
        $link.Save()
    } finally {
        [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
    }
}

if (-not (Test-Path -LiteralPath $BatPath -PathType Leaf)) { throw "BAT 파일이 없습니다: $BatPath" }

$iconWritten = $false
if ($RebuildIcon -or -not (Test-Path -LiteralPath $IconPath -PathType Leaf)) {
    New-HelmetIcon $IconPath
    $iconWritten = $true
    Write-Info "아이콘 생성: $IconPath"
} else {
    Write-Info "아이콘 유지: $IconPath"
}

$wantedWorkingDirectory = Split-Path -Parent $BatPath
$wantedIcon = "$IconPath,0"
$existing = Get-HelmetShortcutInfo $ShortcutPath
$upToDate = $false
if ($existing) {
    $upToDate = ($existing.TargetPath -eq $BatPath) -and ($existing.WorkingDirectory -eq $wantedWorkingDirectory) -and ($existing.IconLocation -eq $wantedIcon)
}
if ($Force -or -not $upToDate) {
    Set-HelmetShortcut $ShortcutPath $BatPath $wantedWorkingDirectory $IconPath
    Write-Info "바로가기 작성: $ShortcutPath"
} else {
    Write-Info "바로가기 유지: $ShortcutPath"
}

$final = Get-HelmetShortcutInfo $ShortcutPath
Write-Info ("  대상      : {0}" -f $final.TargetPath)
Write-Info ("  작업 폴더 : {0}" -f $final.WorkingDirectory)
Write-Info ("  아이콘    : {0}" -f $final.IconLocation)
if ($Quiet) { Write-Output ("shortcut={0} icon={1} iconWritten={2}" -f $ShortcutPath, $IconPath, $iconWritten) }
exit 0
