# Minecraft 群组服管理脚本 (Windows PowerShell)
param(
    [Parameter(Position=0)][string]$Command = 'help',
    [Parameter(Position=1, ValueFromRemainingArguments=$true)][string[]]$Arguments = @()
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
function Protect-PrivateFile([string]$Path) {
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        $acl = New-Object System.Security.AccessControl.FileSecurity
        $acl.SetAccessRuleProtection($true, $false)
        $user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
        $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
            $user,
            [System.Security.AccessControl.FileSystemRights]::FullControl,
            [System.Security.AccessControl.AccessControlType]::Allow
        )
        $acl.SetAccessRule($rule)
        Set-Acl -Path $Path -AclObject $acl
    } elseif (Get-Command chmod -ErrorAction SilentlyContinue) {
        & chmod 600 $Path
    }
}
function Init {
    $envPath = Join-Path $PWD '.env'
    $existed = Test-Path $envPath
    $original = if ($existed) { [IO.File]::ReadAllText($envPath) } else { $null }
    $script:EnvText = if ($existed) { $original } else { [IO.File]::ReadAllText((Join-Path $PWD '.env.example')) }
    function Read-Value($Key) {
        $m = [regex]::Match($script:EnvText, "(?m)^$Key=(.*)$")
        if ($m.Success) { return $m.Groups[1].Value.Trim() }; return ''
    }
    function Set-Value($Key, $Value) {
        $pattern = "(?m)^$Key=.*$"
        if ([regex]::IsMatch($script:EnvText,$pattern)) {
            $script:EnvText = [regex]::Replace($script:EnvText,$pattern,[System.Text.RegularExpressions.MatchEvaluator]{ "$Key=$Value" })
        } else { $script:EnvText += "`n$Key=$Value`n" }
    }
    foreach ($item in @(@('VELOCITY_FORWARDING_SECRET','change-me-to-random-hex',24),@('RCON_PASSWORD','change-me-rcon',16))) {
        if ((Read-Value $item[0]) -in @('', $item[1])) {
            $bytes = New-Object byte[] $item[2]
            $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
            try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
            Set-Value $item[0] ([BitConverter]::ToString($bytes).Replace('-','').ToLower())
        }
    }
    if (-not (Read-Value 'ONLINE_MODE')) { Set-Value 'ONLINE_MODE' 'true' }
    if (-not (Read-Value 'WHITE_LIST')) { Set-Value 'WHITE_LIST' (Read-Value 'ONLINE_MODE') }
    if (-not (Read-Value 'MCSM_NODE_ADDRESS') -and -not (Read-Value 'MCSM_PUBLIC_URL')) {
        $address = '127.0.0.1'
        $udp = New-Object Net.Sockets.UdpClient
        try {
            $udp.Connect('8.8.8.8',80)
            $address = $udp.Client.LocalEndPoint.Address.ToString()
        } catch {
            $address = '127.0.0.1'
        } finally {
            $udp.Dispose()
        }
        Set-Value 'MCSM_NODE_ADDRESS' $address
    }
    if (-not $existed -or $script:EnvText -ne $original) {
        $tmpPath = Join-Path $PWD ('.env.' + [guid]::NewGuid().ToString('N') + '.tmp')
        try {
            [IO.File]::Create($tmpPath).Dispose()
            Protect-PrivateFile $tmpPath
            [IO.File]::WriteAllText($tmpPath, $script:EnvText, (New-Object Text.UTF8Encoding $false))
            Move-Item -Force $tmpPath $envPath
            Protect-PrivateFile $envPath
        } catch {
            if (Test-Path $tmpPath) { Remove-Item -Force $tmpPath -ErrorAction SilentlyContinue }
            throw
        }
    } else {
        Protect-PrivateFile $envPath
    }
    Write-Host '[init] 配置已就绪'
}
function Manager {
    Init
    $values = @{}
    Get-Content '.env' | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith('#') -and $line -match '^([^=]+)=(.*)$') {
            $values[$Matches[1].Trim()] = $Matches[2].Trim()
        }
    }
    $owner = if ($values['GHCR_OWNER']) { $values['GHCR_OWNER'] } else { 'abwuge' }
    $tag = if ($values['IMAGE_TAG']) { $values['IMAGE_TAG'] } else { 'latest' }
    $image = if ($values['IMAGE_PROXY']) { $values['IMAGE_PROXY'] } else { "ghcr.io/$owner/mc-proxy:$tag" }
    $network = if ($values['MCNET_NETWORK']) { $values['MCNET_NETWORK'] } else { 'mcnet' }
    $prevErrorAction = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        & docker network inspect $network 2>$null | Out-Null
        $networkMissing = ($LASTEXITCODE -ne 0)
    } finally {
        $ErrorActionPreference = $prevErrorAction
    }
    if ($networkMissing) {
        & docker network create $network | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Docker 网络创建失败: $network" }
    }
    if ($args[0] -eq 'update') {
        & docker pull $image
        if ($LASTEXITCODE -ne 0) { throw '管理镜像拉取失败' }
    }
    & docker run --rm --network $network --env-file .env --env "MCNET_HOST_TIMEZONE=$([TimeZoneInfo]::Local.Id)" -v "${PWD}:/mcnet-host" -v "${PWD}/data/whitelist:/whitelist" -v /var/run/docker.sock:/var/run/docker.sock --entrypoint python3 $image /mcnet-host/mcnet.py @args
    if ($LASTEXITCODE -ne 0) { throw "mcnet 执行失败 ($LASTEXITCODE)" }
}
function Refresh {
    $commit = Invoke-RestMethod 'https://api.github.com/repos/abwuge/minecraft-server/commits/main'
    $revision = if ($null -ne $commit -and $commit.PSObject.Properties['sha']) { [string]$commit.sha } else { '' }
    if ($revision -notmatch '^[0-9a-fA-F]{40}$') {
        throw "无效的提交哈希: $revision"
    }
    $sourceUrl = "https://raw.githubusercontent.com/abwuge/minecraft-server/$revision"
    $stage = Join-Path $PWD ('.mcnet-refresh-' + [guid]::NewGuid().ToString('N'))
    $files = @('.env.example', 'mcnet.py', 'mcnet.ps1', 'config/gateway/Caddyfile')
    try {
        New-Item -ItemType Directory -Force (Join-Path $stage 'config/gateway') | Out-Null
        foreach ($f in $files) {
            Invoke-WebRequest "$sourceUrl/$f" -OutFile (Join-Path $stage $f)
        }
        New-Item -ItemType Directory -Force 'config/gateway' | Out-Null
        foreach ($f in $files) {
            $dest = if ($f -eq 'config/gateway/Caddyfile' -and (Test-Path $f)) {
                'config/gateway/Caddyfile.example'
            } else {
                $f
            }
            Move-Item -Force (Join-Path $stage $f) $dest
        }
    } finally {
        if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
    }
}
switch ($Command) {
    'help' {
        @'
用法: .\mcnet.ps1 命令 [子命令]
  init / up [服务] / down [服务] / restart [服务] / ps
  logs [服务]                        跟随日志，默认 proxy
  console 服务                       控制台；Ctrl+P、Ctrl+Q 退出
  mode online|offline|status
  whitelist list|add|remove|on|off|sync
  update [服务]                      更新脚本和镜像；原安装命令也可更新
  clean-data                         删除全部数据（需输入 YES）
服务: proxy、main、mirror、create、mcsm-web、mcsm-daemon、gateway
'@
    }
    'init' { Init }
    {$_ -in 'up','down','restart','ps','mode','whitelist'} { Manager $Command @Arguments }
    'logs' {
        $service = if ($Arguments.Count) { $Arguments[0] } else { 'proxy' }
        & docker logs -f --tail=200 "mcnet-$service"
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    'console' {
        if ($Arguments.Count -ne 1) { throw '用法: console 服务' }
        & docker attach "mcnet-$($Arguments[0])"
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }
    'update' {
        if ($env:MCNET_SKIP_REFRESH -ne '1') {
            Refresh
            $prevSkip = $env:MCNET_SKIP_REFRESH
            $env:MCNET_SKIP_REFRESH = '1'
            try {
                & (Join-Path $PSScriptRoot 'mcnet.ps1') update @Arguments
            } finally {
                if ($null -eq $prevSkip) { Remove-Item Env:MCNET_SKIP_REFRESH -ErrorAction SilentlyContinue }
                else { $env:MCNET_SKIP_REFRESH = $prevSkip }
            }
        } else {
            Manager update @Arguments
        }
    }
    'clean-data' {
        if ((Read-Host '确认删除全部 data/？输入 YES') -ne 'YES') { exit 1 }
        if (Test-Path '.env') { Manager down }
        if (Test-Path 'data') { Remove-Item -Recurse -Force 'data' }
    }
    default { throw "未知命令: $Command；运行 .\mcnet.ps1 help 查看帮助" }
}
