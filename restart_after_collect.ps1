# Перезапуск RedCat Studio после завершения текущего сбора.
# 1. Ждём, пока живёт процесс сбора (redcat_scraper / redcat.collection).
# 2. Завершившийся сбор = разрешение на рестарт.
# 3. Останавливаем studio.py и запускаем его заново через studio.bat.
$root = "C:\redcat-studio-build-2026-10-18\data-studio1-dev-redcat-next"
$log  = Join-Path $root "restart_log.txt"

function Log($msg) {
    Add-Content -Path $log -Value ("{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg)
}

Log "старт: жду завершения сбора"

# ── 1. Ждём окончания сбора (максимум 2 часа, проверка каждые 10 сек) ──
$deadline = (Get-Date).AddHours(2)
while ((Get-Date) -lt $deadline) {
    $scrapers = Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -match 'redcat_scraper|redcat\.collection' -and
        $_.CommandLine -notmatch 'restart_after_collect'
    }
    if (-not $scrapers) { break }
    Start-Sleep -Seconds 10
}
if ((Get-Date) -ge $deadline) {
    Log "таймаут 2 ч: сбор всё ещё идёт, рестарт отменён"
    exit 1
}
Log "сбор завершён, перезапускаю studio"

# ── 2. Останавливаем текущую студию ──
$studios = Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -match 'studio\.py' -and $_.Name -match 'python'
}
foreach ($p in $studios) {
    Log ("останавливаю studio, pid={0}" -f $p.ProcessId)
    Stop-Process -Id $p.ProcessId -Force
    Start-Sleep -Seconds 2
}

# ── 3. Запускаем заново ──
Start-Process -FilePath (Join-Path $root "studio.bat") -WorkingDirectory $root
Log "studio запущена заново"
