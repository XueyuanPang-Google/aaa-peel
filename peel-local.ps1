<#
.SYNOPSIS
  本地逐层剥离，分段执行 + 断点接力（不吃 Actions 的 350 分钟上限，也不用反复上传中间层）。

.DESCRIPTION
  每段跑 chunkMinutes 分钟就停手，把当前层存成 carry 文件，下一段从它继续。
  Ctrl+C 随时可停：已完成的段不会重来，重跑同一条命令即从最后一个 carry 接着干。

.EXAMPLE
  .\peel-local.ps1 -File "D:\OneDrive\Desktop\文本 - 已保存到第 515 层.tar"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$File,
    [string]$Out = 'D:\peel-out',
    [int]$ChunkMinutes = 90,
    [string]$Carry = 'D:\peel-out\_carry.bin'
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
New-Item -ItemType Directory -Force -Path $Out | Out-Null
New-Item -ItemType Directory -Force -Path (Split-Path $Carry) | Out-Null

# 上次中断留下的 carry 优先
$cur = if (Test-Path -LiteralPath $Carry) {
    Write-Host "发现上次的接力文件，从这里继续：$Carry" -ForegroundColor Yellow
    $Carry
} else {
    (Resolve-Path -LiteralPath $File).ProviderPath
}

$round = 0
$totalStart = Get-Date
while ($true) {
    $round++
    $tmp = Join-Path $env:TEMP ("peelwork-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
    Write-Host ""
    Write-Host ("===== 第 {0} 段 | 输入 {1:N0} MB | 预算 {2} 分钟 =====" -f `
        $round, ((Get-Item -LiteralPath $cur).Length / 1MB), $ChunkMinutes) -ForegroundColor Cyan

    $sw = [Diagnostics.Stopwatch]::StartNew()
    & python .\peel2.py $cur $Out $tmp --max-seconds ($ChunkMinutes * 60) --carry-out $Carry
    $sw.Stop()

    if (Test-Path -LiteralPath $Carry) {
        # 超时接力：carry 就是下一段的输入
        if ($cur -ne $Carry -and (Split-Path -Leaf $cur) -like 'carry*') {
            Remove-Item -LiteralPath $cur -Force -ErrorAction SilentlyContinue
        }
        $cur = $Carry
        Write-Host ("段结束：{0:N0} 秒，已存接力点，继续下一段（总耗时 {1:N1} 小时）" -f `
            $sw.Elapsed.TotalSeconds, ((Get-Date) - $totalStart).TotalHours) -ForegroundColor Yellow
        continue
    }

    Write-Host ("完成：{0:N0} 分钟，总耗时 {1:N1} 小时" -f `
        $sw.Elapsed.TotalMinutes, ((Get-Date) - $totalStart).TotalHours) -ForegroundColor Green
    Write-Host "产物在: $Out" -ForegroundColor Green
    break
}
