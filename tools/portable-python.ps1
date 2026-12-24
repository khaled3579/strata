# Bootstrap only inside this checkout. No Python registration or persistent PATH change.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$base = Join-Path (Split-Path $PSScriptRoot -Parent) '.portable'
New-Item -Path $base -ItemType Directory -Force | Out-Null
$venv = Join-Path $base 'py'
$python = $null
$dir = Join-Path $base 'python'
if (Test-Path -LiteralPath $dir) {
    $python = Get-ChildItem -LiteralPath $dir -Directory -Filter 'cpython-3.13*' | ForEach-Object {Join-Path $_.FullName 'python.exe'} | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}
foreach ($name in 'py.exe','python.exe') {
    if ($python) {break}
    $found = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $found -or ($name -eq 'python.exe' -and $found.Source -like '*\WindowsApps\python.exe')) {continue}
    $choice = @()
    if ($name -eq 'py.exe') { $choice = @('-3') }
    $candidate = & $found.Source @choice -I -B -X utf8 -c 'import sys;print(sys.executable) if (3,10)<=sys.version_info[:2]<=(3,14) and sys.maxsize>2**32 else sys.exit(1)'
    if ($LASTEXITCODE -eq 0 -and $candidate -and (Test-Path -LiteralPath $candidate)) {$python=$candidate;break}
}
if (-not $python) {
    if ($env:STRATA_BOOTSTRAP_OFFLINE) {throw 'No local Python found. Complete the first setup online.'}
    $uv = Join-Path $base 'uv.exe'
    $expected = '0d051779fbcb173b183efeae1c3e96148764fd82709bbbf0966df3efe48b67c5'
    if (-not (Test-Path -LiteralPath $uv)) {
        $zip = Join-Path $base 'uv.zip'
        Invoke-WebRequest -UseBasicParsing 'https://github.com/astral-sh/uv/releases/download/0.8.17/uv-x86_64-pc-windows-msvc.zip' -OutFile $zip
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $expected) {throw 'uv download failed integrity verification'}
        Expand-Archive -LiteralPath $zip -DestinationPath $base -Force
    }
    $env:UV_CACHE_DIR = Join-Path $base 'cache'
    & $uv python install 3.13 --install-dir $dir --no-bin --no-registry --no-config
    if ($LASTEXITCODE) {throw 'Local Python download failed'}
    $python = (Get-ChildItem -LiteralPath $dir -Directory -Filter 'cpython-3.13*' | ForEach-Object {Join-Path $_.FullName 'python.exe'} | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1)
}
if (-not $python) {throw 'Cannot locate a compatible 64-bit Python installation.'}
if (Test-Path -LiteralPath $venv) {
    Rename-Item -LiteralPath $venv -NewName ('py.previous-' + [Guid]::NewGuid().ToString('N'))
}
& $python -I -B -X utf8 -m venv $venv
if ($LASTEXITCODE) {throw 'Cannot create the local Python environment.'}
