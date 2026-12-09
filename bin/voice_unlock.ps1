# Read one Home Assistant lock's state for pantheon/voice_endpoint.py unlock_open.
# Writes the raw JSON body of GET /api/states/<entity> to stdout, unchanged (not round-tripped
# through ConvertFrom-Json, which can rewrite dates). Any failure writes nothing and exits 1;
# a bad -Entity exits 2. The token (saved the way voice_say.ps1 documents) is never printed.
param(
  [Parameter(Mandatory)][string]$Entity,
  [string]$HaBaseUrl = 'http://homeassistant.local:8123',
  [string]$HaTokenStore = ''
)
$ErrorActionPreference = 'Stop'
if ($Entity -notmatch '^lock\.[a-z0-9_]+$') { exit 2 }
try {
  if (-not $env:LOCALAPPDATA) { $env:LOCALAPPDATA = [Environment]::GetFolderPath('LocalApplicationData') }
  if (-not $HaTokenStore) { $HaTokenStore = Join-Path $env:LOCALAPPDATA 'pantheon\ha-api-token.clixml' }
  $sec = Import-Clixml -LiteralPath $HaTokenStore
  $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
  try { $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
  $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 8 -Uri "$HaBaseUrl/api/states/$Entity" `
    -Headers @{ Authorization = "Bearer $token" }
  [Console]::Out.Write($r.Content)
} catch {
  exit 1
}
