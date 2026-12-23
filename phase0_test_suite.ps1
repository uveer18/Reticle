
$ErrorActionPreference = "Continue"

$timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$logDir = "artifacts\physical-validation-$timestamp"

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Run-Test {
    param(
        [Parameter(Mandatory)]
        [string]$Name,

        [Parameter(Mandatory)]
        [string[]]$CommandArgs
    )

    Write-Host "`n========================================" -ForegroundColor Cyan
    Write-Host "TEST: $Name" -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan

    $logFile = Join-Path $logDir "$Name.log"

    & python @CommandArgs 2>&1 | Tee-Object -FilePath $logFile

    $exitCode = $LASTEXITCODE

    if ($exitCode -ne 0) {
        Write-Host "`nFAILED: $Name (exit code $exitCode)" -ForegroundColor Red
        Write-Host "Log: $logFile"
        exit $exitCode
    }

    Write-Host "`nPASSED: $Name" -ForegroundColor Green
}

Write-Host "Reticle Physical Camera Validation" -ForegroundColor Yellow
Write-Host "Logs: $logDir"

Run-Test -Name "01-aperture" -CommandArgs @(
    "phase0/run.py", "set", "--fnumber", "8.0"
)

Run-Test -Name "02-capture-1" -CommandArgs @(
    "phase0/run.py", "capture", "--shutter", "1/50"
)

Run-Test -Name "03-capture-2" -CommandArgs @(
    "phase0/run.py", "capture", "--shutter", "1/50"
)

Run-Test -Name "04-capture-3" -CommandArgs @(
    "phase0/run.py", "capture", "--shutter", "1/50"
)

Run-Test -Name "05-long-exposure" -CommandArgs @(
    "phase0/run.py", "capture", "--shutter", "5"
)

Write-Host "`n========================================" -ForegroundColor Green
Write-Host "ALL COMMANDS COMPLETED SUCCESSFULLY" -ForegroundColor Green
Write-Host "========================================" -ForegroundColor Green
Write-Host "Logs saved in: $logDir"

Write-Host "`nMANUAL SD CARD CHECK REQUIRED:" -ForegroundColor Yellow
Write-Host "1. Confirm all four photographs exist."
Write-Host "2. Confirm the 5-second exposure was saved."
Write-Host "3. Check matching .ARW and .JPG files."
