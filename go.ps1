<#
.SYNOPSIS
  一键把剥离任务推到 GitHub Actions 上跑，产物拉回本地，仓库转 archive。

.DESCRIPTION
  依赖 gh CLI 已登录（gh auth login）。
  做的事：建 public 仓库 → 塞入 aaa.zip + peel.py + workflow → push 触发 Actions
         → 等跑完 → 下载 artifact 到 -OutDir → 可选 archive 仓库。

.EXAMPLE
  .\go.ps1 -Repo aaa-peel
.EXAMPLE
  .\go.ps1 -Repo aaa-peel -Source "D:\Downloads\aaa.zip" -OutDir "D:\Downloads\peeled"
#>
[CmdletBinding()]
param(
    [string]$Repo = 'aaa-peel',
    [string]$Source = 'D:\Downloads\aaa.zip',
    [string]$OutDir = 'D:\Downloads\peeled',
    [string]$Owner,
    [switch]$NoWait,
    [switch]$Archive
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

# ---- 前置检查 ----
foreach ($c in 'gh', 'git') {
    if (-not (Get-Command $c -ErrorAction SilentlyContinue)) { throw "缺少 $c，请先安装。" }
}
& gh auth status 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { throw "gh 未登录：先跑 gh auth login" }
if (-not (Test-Path -LiteralPath $Source)) { throw "找不到源文件：$Source" }

# git 全局配了个已失效的 127.0.0.1:7890 代理，这里显式绕过
$gitOverride = @('-c', 'http.proxy=', '-c', 'https.proxy=', '-c', 'http.sslverify=true')

Write-Host "[1/6] 准备仓库 $Repo" -ForegroundColor Cyan
$full = if ($Owner) { "$Owner/$Repo" } else { $null }
if ($full) {
    if (-not (& gh repo view $full 2>$null)) {
        & gh repo create $full --public --description "aaa.zip 逐层剥离" | Out-Null
    }
} else {
    if (-not (& gh repo view $Repo 2>$null)) {
        & gh repo create $Repo --public --description "aaa.zip 逐层剥离" | Out-Null
    }
    $full = (& gh repo view $Repo --json nameWithOwner -q .nameWithOwner)
}

Write-Host "[2/6] 同步文件" -ForegroundColor Cyan
Copy-Item -LiteralPath $Source -Destination (Join-Path $PSScriptRoot 'aaa.zip') -Force
if (-not (Test-Path .git)) { & git init -q -b main }
& git add -A
& git @gitOverride -c user.name='peel-bot' -c user.email='peel@local' commit -q -m "peel: aaa.zip + 剥离脚本" 2>$null
& git @gitOverride branch -M main

Write-Host "[3/6] 推送（会占用上行带宽，约 40MB）" -ForegroundColor Cyan
$pushUrl = "https://github.com/$full.git"
& gh auth setup-git 2>$null
& git @gitOverride remote remove origin 2>$null
& git @gitOverride remote add origin $pushUrl
& git @gitOverride push -u origin main --force

if ($NoWait) {
    Write-Host "已推送。去 https://github.com/$full/actions 看进度。" -ForegroundColor Yellow
    return
}

Write-Host "[4/6] 等待 Actions 跑完…" -ForegroundColor Cyan
& gh run watch --repo $full --exit-status
$ok = ($LASTEXITCODE -eq 0)

Write-Host "[5/6] 下载产物" -ForegroundColor Cyan
New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
& gh run download --repo $full -n peel-result -D $OutDir
if (-not $ok) { Write-Warning "工作流没成功，但仍尝试取回了日志，去 $OutDir 看 peel.log" }

Write-Host "[6/6] 收尾" -ForegroundColor Cyan
if ($Archive) { & gh repo archive $full --yes; Write-Host "仓库已 archive。" -ForegroundColor Green }
Get-ChildItem -LiteralPath $OutDir -Recurse -File | Select-Object Length, FullName | Format-Table -AutoSize
