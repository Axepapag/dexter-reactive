param(
    [ValidateSet("pretty", "summary", "raw")]
    [string]$Format = "pretty",
    [int]$BootstrapLines = 80,
    [int]$PollMs = 120,
    [int]$WrapWidth = 120,
    [int]$SpacerLines = 1,
    [switch]$FromStart,
    [switch]$NoForge
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$traceScript = Join-Path $repoRoot "scripts\trace_terminal.py"
if (-not (Test-Path $traceScript)) {
    throw "Missing trace terminal script: $traceScript"
}

function Start-ToolTerminal {
    param(
        [string]$Title,
        [string]$Command
    )

    $shell = $null
    try {
        $shell = (Get-Command pwsh -ErrorAction Stop).Source
    }
    catch {
        try {
            $shell = (Get-Command powershell -ErrorAction Stop).Source
        }
        catch {
            $shell = $null
        }
    }
    if (-not $shell) {
        Write-Host "[trace-layout] Warning: no PowerShell executable found for '$Title'."
        return
    }

    $repoEsc = $repoRoot -replace "'", "''"
    $titleEsc = $Title -replace "'", "''"
    $inline = "`$Host.UI.RawUI.WindowTitle = '$titleEsc'; Set-Location -LiteralPath '$repoEsc'; $Command"
    Start-Process -FilePath $shell -ArgumentList @("-NoExit", "-ExecutionPolicy", "Bypass", "-Command", $inline) | Out-Null
}

$traceEsc = $traceScript -replace "'", "''"
$common = " --format $Format --poll-ms $PollMs --bootstrap-lines $BootstrapLines --wrap-width $WrapWidth --spacer-lines $SpacerLines"
if ($FromStart) {
    $common += " --from-start"
}

$subSpacing = [Math]::Max(2, $SpacerLines)

$cmdSubThoughts = "python '$traceEsc' --channel subconscious$common --event-type subconscious_insight --spacer-lines $subSpacing"
$cmdSubActions = "python '$traceEsc' --channel all$common --source subconscious_a --source subconscious_b --event-type forge_request --event-type dexter_direct_input --event-type subconscious_direct_input --event-type tool_result_received"
$cmdMemory = "python '$traceEsc' --channel memory$common --event-type structured_knowledge_ready --event-type memory_retrieval_ready --event-type memory_hard_error --event-type memory_processing_paused --event-type memory_processing_resumed"
$cmdBundle = "python '$traceEsc' --channel all$common --source context_injector_worker --event-type context_injection_ready_full --event-type context_injection_ready_diff"
$cmdForge = "python '$traceEsc' --channel forge$common"

Write-Host "[trace-layout] Opening trace windows..."
Start-ToolTerminal -Title "Trace - Subconscious Thoughts" -Command $cmdSubThoughts
Start-ToolTerminal -Title "Trace - Subconscious Actions" -Command $cmdSubActions
Start-ToolTerminal -Title "Trace - Memory Retrieval" -Command $cmdMemory
Start-ToolTerminal -Title "Trace - Context Bundle" -Command $cmdBundle
if (-not $NoForge) {
    Start-ToolTerminal -Title "Trace - Forge" -Command $cmdForge
}

Write-Host "[trace-layout] Done."
Write-Host "[trace-layout] Tip: use Ctrl+Shift+= in each terminal to increase font size."
