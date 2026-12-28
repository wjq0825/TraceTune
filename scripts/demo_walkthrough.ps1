# TraceTune Live Demo Walkthrough Script (for screen recording)
# Usage: .\scripts\demo_walkthrough.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$env:PYTHONPATH = "$Root\src"

function Step($Title) {
    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Cyan
    Write-Host "  $Title" -ForegroundColor Yellow
    Write-Host "============================================================" -ForegroundColor Cyan
    Start-Sleep -Milliseconds 800
}

Step "1. Analyze Case 1: DDR Byte Lane (DDR_BYTE0)"
py -m tracetune.cli analyze examples/case1_ddr_byte_lane/ddr_byte0.epcb2

Step "2. Auto-Tune DDR_BYTE0 with 45-deg Obstacle-Avoiding Meanders"
py -m tracetune.cli tune examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --group DDR_BYTE0 -o outputs/demo_case1_tuned.epcb2

Step "3. Semantic PCB Diff (Verify 100% Lossless Non-LINE Records)"
py -m tracetune.cli diff examples/case1_ddr_byte_lane/ddr_byte0.epcb2 outputs/demo_case1_tuned.epcb2

Step "4. Official JLCEDA Pro CLI Verification (lceda-pro format validate)"
py -m tracetune.cli verify-live outputs/demo_case1_tuned.epcb2

Step "5. Analyze Case 2: MIPI Diff Pair + 3W Crosstalk + Split-Plane Crossing"
py -m tracetune.cli analyze examples/case2_diff_pair_si/mipi_diff.epcb2

Step "6. Tune Case 3: Dense 8-Via BGA Stress Test + Locked Net Degradation"
py -m tracetune.cli tune examples/case3_bga_dense_obstacle/bga_stress.epcb2 --group QSPI_BUS -o outputs/demo_case3_tuned.epcb2

Step "7. One-Command Judge Verification Scorecard (11 Tests + 3 Cases + HTML Dashboards)"
py scripts/verify_all.py

Write-Host ""
Write-Host "Demo complete! Open outputs\benchmarks\case1_ddr_byte_lane\dashboard.html in browser to showcase side-by-side SVG." -ForegroundColor Green
