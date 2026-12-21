# 安装或更新 MCSManager 管理的 Minecraft 群组服。
param([string]$InstallDir = '.')
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw '请先安装 Docker Desktop' }
New-Item -ItemType Directory -Force $InstallDir | Out-Null
Set-Location $InstallDir
$commit = Invoke-RestMethod 'https://api.github.com/repos/abwuge/minecraft-server/commits/main'
$revision = if ($null -ne $commit -and $commit.PSObject.Properties['sha']) { [string]$commit.sha } else { '' }
if ($revision -notmatch '^[0-9a-fA-F]{40}$') {
    throw "无效的提交哈希: $revision"
}
$sourceUrl = "https://raw.githubusercontent.com/abwuge/minecraft-server/$revision"
$stage = Join-Path $PWD ('.mcnet-install-' + [guid]::NewGuid().ToString('N'))
$files = @('.env.example', 'mcnet.ps1', 'mcnet.py', 'config/gateway/Caddyfile')
try {
    New-Item -ItemType Directory -Force (Join-Path $stage 'config/gateway') | Out-Null
    foreach ($file in $files) {
        Invoke-WebRequest "$sourceUrl/$file" -OutFile (Join-Path $stage $file)
    }
    New-Item -ItemType Directory -Force 'config/gateway' | Out-Null
    foreach ($file in $files) {
        $dest = if ($file -eq 'config/gateway/Caddyfile' -and (Test-Path $file)) {
            'config/gateway/Caddyfile.example'
        } else {
            $file
        }
        Move-Item -Force (Join-Path $stage $file) $dest
    }
} finally {
    if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
}
$prevSkip = $env:MCNET_SKIP_REFRESH
$env:MCNET_SKIP_REFRESH = '1'
try {
    .\mcnet.ps1 update
} finally {
    if ($null -eq $prevSkip) { Remove-Item Env:MCNET_SKIP_REFRESH -ErrorAction SilentlyContinue }
    else { $env:MCNET_SKIP_REFRESH = $prevSkip }
}
Write-Host "[install] 已就绪: $PWD"
