param(
    [Parameter(Mandatory = $true)]
    [string]$OutputPath,
    [string]$ResearchSource
)

$ErrorActionPreference = 'Stop'
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path -LiteralPath $csc)) {
    $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
}
if (-not (Test-Path -LiteralPath $csc)) {
    throw 'The Windows .NET Framework C# compiler was not found.'
}
$source = Join-Path $PSScriptRoot 'FxExec.cs'
$manifest = Join-Path $PSScriptRoot 'FxExec.manifest'
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputPath)
$sources = @($source)
if ($ResearchSource) {
    $research = (Resolve-Path -LiteralPath $ResearchSource -ErrorAction Stop).ProviderPath
    $sources = @('/define:WITH_RESEARCH', '/main:FxExec.Program', $source, $research)
}
& $csc /nologo /target:winexe /langversion:5 /codepage:65001 /optimize+ "/win32manifest:$manifest" "/out:$output" /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /reference:System.Web.Extensions.dll @sources
if ($LASTEXITCODE -ne 0) {
    throw "FxExec compilation failed (exit code $LASTEXITCODE)."
}
