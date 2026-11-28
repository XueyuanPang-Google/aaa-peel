<#
.SYNOPSIS
  把文件直接传上 GitHub release，并触发 peel 工作流（不经过 Cloudflare）。

.EXAMPLE
  .\send-gh.ps1 -File "D:\Downloads\文本 - 已保存到第 515 层.tar"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$File,
    [string]$Tag = 'inbox',
    [string]$Repo = 'XueyuanPang-Google/aaa-peel',
    [switch]$NoWait
)

$ErrorActionPreference = 'Stop'
$env:PATH = "C:\Program Files\GitHub CLI;" + $env:PATH

$item = Get-Item -LiteralPath $File
$name = $item.Name
$mb = $item.Length / 1MB
Write-Host ("文件 : {0}  ({1:N1} MB)" -f $name, $mb) -ForegroundColor Cyan

# 复用同一个 inbox release，避免每次新建
& gh release view $Tag --repo $Repo *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "创建 release: $Tag" -ForegroundColor DarkGray
    & gh release create $Tag --repo $Repo --title 'inbox' --notes '上传暂存区，跑完可删' | Out-Null
}

Write-Host "上传中（走 GitHub，别中断）…" -ForegroundColor Cyan
$sw = [Diagnostics.Stopwatch]::StartNew()
& gh release upload $Tag $item.FullName --repo $Repo --clobber
if ($LASTEXITCODE -ne 0) { throw "上传失败" }
$sw.Stop()

$speed = if ($sw.Elapsed.TotalSeconds -gt 0) { $mb / $sw.Elapsed.TotalSeconds } else { 0 }
Write-Host ("上传完成：{0:N0} s，平均 {1:N2} MB/s" -f $sw.Elapsed.TotalSeconds, $speed) -ForegroundColor Green

$url = "https://github.com/$Repo/releases/download/$Tag/$([uri]::EscapeDataString($name))"
Write-Host "触发 Actions…" -ForegroundColor Cyan
& gh workflow run peel.yml --repo $Repo --ref main -f src_url="$url" -f src_name="$name"
if ($LASTEXITCODE -ne 0) { throw "派发失败" }

Start-Sleep -Seconds 6
$run = & gh run list --repo $Repo --workflow peel.yml --limit 1 --json databaseId,url,status | ConvertFrom-Json
if ($run) {
    Write-Host ("运行: {0}  ({1})" -f $run[0].url, $run[0].status) -ForegroundColor Green
    if (-not $NoWait) {
        & gh run watch $run[0].databaseId --repo $Repo --exit-status
        if ($LASTEXITCODE -eq 0) {
            Write-Host "跑完了。清掉上传的源文件释放配额…" -ForegroundColor DarkGray
            & gh release delete-asset $Tag $name --repo $Repo --yes 2>$null
            Write-Host "产物在 release：https://github.com/$Repo/releases" -ForegroundColor Green
        }
    }
}
