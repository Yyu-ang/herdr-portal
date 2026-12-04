# 在 Herdr 里以 overlay 方式打开 TUI 看板（Windows 版，对应 scripts/open-board.sh）。
# 由 herdr-plugin.toml 的 open-board-win action 调用：
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/open-board.ps1
# HERDR_BIN_PATH 由 Herdr 注入，指向正在运行的 herdr 二进制（Windows 上走命名管道，
# 所以必须经它回调，不能把 socket 路径写死）；未注入时回退到 PATH 里的 herdr。
$ErrorActionPreference = "Stop"

$herdrBin = $env:HERDR_BIN_PATH
if (-not $herdrBin) { $herdrBin = "herdr" }

& $herdrBin plugin pane open `
  --plugin herdr-portal `
  --entrypoint board-win `
  --placement overlay `
  --focus
