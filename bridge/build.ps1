param(
  [string]$DopeDir = $env:LF5504_DOPE_DIR,
  [string]$OutDir = (Join-Path $PSScriptRoot 'bin')
)
$ErrorActionPreference = 'Stop'
if (-not $DopeDir) { throw 'Set -DopeDir or LF5504_DOPE_DIR to the DynamicExpert folder containing DoPE10Net.dll / DoPE10.dll / netstandard.dll.' }
$DopeDir = (Resolve-Path $DopeDir).Path
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
if (-not (Test-Path $csc)) { throw "csc.exe not found: $csc" }
$sysWeb = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\System.Web.Extensions.dll'
$refs = @()
foreach ($p in @((Join-Path $DopeDir 'DoPE10Net.dll'), (Join-Path $DopeDir 'netstandard.dll'), $sysWeb)) {
  if (-not (Test-Path $p)) { throw "Required reference not found: $p" }
  $refs += ('-r:' + $p)
}
New-Item -ItemType Directory -Force $OutDir | Out-Null
$out = Join-Path $OutDir 'DoPEBridge.exe'
& $csc -nologo -platform:x86 -target:exe @refs -out:$out (Join-Path $PSScriptRoot 'DoPEBridge.cs') (Join-Path $PSScriptRoot 'SineWorker.cs') (Join-Path $PSScriptRoot 'MiniJson.cs')
if ($LASTEXITCODE -ne 0) { throw "csc failed with exit code $LASTEXITCODE" }
Write-Host "Built: $out"
# Copy the local DoPE runtime DLLs next to the bridge exe. They are proprietary and MUST NOT be committed.
# DoPE DLLs are not included in the repository; .gitignore excludes bridge/bin/.
$runtimeFiles = @('DoPE10Net.dll','DoPE10.dll','netstandard.dll','DoDpx10.dll','wpcap.dll','packet.dll','ftd2xx.dll')
foreach ($f in $runtimeFiles) {
  $src = Join-Path $DopeDir $f
  if (Test-Path $src) { Copy-Item -LiteralPath $src -Destination (Join-Path $OutDir $f) -Force; Write-Host "Runtime DLL: $f" }
  elseif ($f -in @('DoPE10Net.dll','DoPE10.dll','netstandard.dll')) { Write-Warning "Required runtime DLL missing in DopeDir: $f" }
}
Write-Host "Runtime: DoPEBridge.exe finds DoPE DLLs in its own folder (bridge/bin) or via --dope-dir. DoPE DLLs are NOT committed to git."
