# Fetch the pinned tla2tools.jar used by tracehound.
# Pinned release: tlaplus/tlaplus v1.8.0 (published 2026-12-26).
# Expected sha256 (verified 2026-12-27): cb415ca1d408c5201e7c039921969700e7829451ebc53605b3e500b866e7b04d
#
# The jar is committed to this repository (tools/tla2tools.jar); this script
# exists for re-acquisition / verification on other machines.
#
# Usage: powershell -ExecutionPolicy Bypass -File tools\fetch_tla2tools.ps1

$ErrorActionPreference = "Stop"
$Url = "https://github.com/tlaplus/tlaplus/releases/download/v1.8.0/tla2tools.jar"
$ExpectedSha256 = "cb415ca1d408c5201e7c039921969700e7829451ebc53605b3e500b866e7b04d"
$Out = Join-Path $PSScriptRoot "tla2tools.jar"

Invoke-WebRequest -Uri $Url -OutFile $Out -UseBasicParsing
$actual = (Get-FileHash -Algorithm SHA256 -Path $Out).Hash.ToLower()
if ($actual -ne $ExpectedSha256) {
    throw "sha256 mismatch: expected $ExpectedSha256, got $actual"
}
Write-Host "OK: $Out ($((Get-Item $Out).Length) bytes), sha256 verified."
