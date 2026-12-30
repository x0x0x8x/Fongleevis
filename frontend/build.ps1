# 把 _p1.._p5 拼成单文件 index.html（UTF-8 无 BOM）
# 用法：pwsh -File build.ps1
$ErrorActionPreference = 'Stop'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$utf8 = New-Object System.Text.UTF8Encoding($false)

$sb = New-Object System.Text.StringBuilder
foreach ($p in @('_p1.html', '_p2.html', '_p3.js', '_p4.js', '_p5.js')) {
    $path = Join-Path $dir $p
    if (-not (Test-Path -LiteralPath $path)) { throw "缺少源文件 $p" }
    [void]$sb.Append([IO.File]::ReadAllText($path, $utf8))
    [void]$sb.Append("`n")
}
[void]$sb.Append("</script>`n</body>`n</html>`n")

$out = Join-Path $dir 'index.html'
[IO.File]::WriteAllText($out, $sb.ToString(), $utf8)

# 抽出内联脚本做语法校验
$html = [IO.File]::ReadAllText($out, $utf8)
$start = $html.LastIndexOf('<script>')
$end = $html.LastIndexOf('</script>')
if ($start -ge 0 -and $end -gt $start) {
    $js = $html.Substring($start + 8, $end - $start - 8)
    $tmp = Join-Path $dir '_check.js'
    [IO.File]::WriteAllText($tmp, $js, $utf8)
    node --check $tmp
    if ($LASTEXITCODE -ne 0) { throw '内联脚本语法校验失败' }
}

$len = (Get-Item -LiteralPath $out).Length
Write-Output "已生成 index.html ($len 字节)"
