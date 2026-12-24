# Build the optional Windows x64 WebView2 reader from a local Microsoft WebView2 SDK.
# -SdkDir accepts an extracted Microsoft.Web.WebView2 NuGet or a directory with both DLLs.
param([Parameter(Mandatory=$true)][string]$SdkDir, [switch]$Portable)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$pythonDir = if ($Portable) { ".portable\py" } else { ".venv" }
$dest = Join-Path $root "$pythonDir\Scripts\strata-webview"
$compiler = Join-Path $env:SystemRoot "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$wrappers = @("Microsoft.Web.WebView2.Core.dll", "WebView2Loader.dll")
$paths = @("lib\net462", "runtimes\win-x64\native")
$sources = foreach ($i in 0,1) {
    $file = Join-Path (Join-Path $SdkDir $paths[$i]) $wrappers[$i]
    if (!(Test-Path -LiteralPath $file)) { $file = Join-Path $SdkDir $wrappers[$i] }
    $signature = Get-AuthenticodeSignature -LiteralPath $file
    if ($signature.Status -ne "Valid" -or $signature.SignerCertificate.Subject -notmatch "CN=Microsoft Corporation,") {
        throw "Expected Microsoft signed SDK file at $file"
    }
    $file
}
New-Item -ItemType Directory -Path $dest -Force | Out-Null
foreach ($file in $sources) { Copy-Item -LiteralPath $file -Destination $dest -Force }
& $compiler /nologo /target:exe /platform:x64 /optimize+ "/out:$dest\IsolatedReader.exe" "/reference:$dest\$($wrappers[0])" (Join-Path $root "serve\IsolatedReader.cs") (Join-Path $root "serve\DynamicPage.cs")
if ($LASTEXITCODE -ne 0) { throw "Building the isolated reader failed" }
