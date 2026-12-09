# Build, deploy and migrate the dev environment from Windows PowerShell.
#   .\scripts\deploy.ps1            build + deploy + migrate
#   .\scripts\deploy.ps1 -Migrate   migrate only
param([switch]$Migrate)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
$Region = "ap-south-1"
$Stack = "ratls-crm-dev"

function Run($label, [scriptblock]$cmd) {
    & $cmd
    if ($LASTEXITCODE -ne 0) { Write-Host "`n$label failed (exit $LASTEXITCODE). Stopping." -ForegroundColor Red; exit 1 }
}

# Fail fast if the AWS session has expired.
Run "AWS sign-in check" { aws sts get-caller-identity --region $Region --output text --query Account }

if (-not $Migrate) {
    Run "sam validate" { sam validate --lint }
    Run "sam build"    { sam build }
    Run "sam deploy"   { sam deploy }
}

$fn = aws cloudformation describe-stacks --stack-name $Stack --region $Region `
    --query "Stacks[0].Outputs[?OutputKey=='MigratorFunctionName'].OutputValue" --output text
if ($LASTEXITCODE -ne 0 -or -not $fn) { Write-Host "Couldn't find the stack output MigratorFunctionName." -ForegroundColor Red; exit 1 }

Write-Host "Running migrations with $fn ..."
Run "migrate" { aws lambda invoke --function-name $fn --region $Region --cli-binary-format raw-in-base64-out `
    --cli-read-timeout 900 --payload fileb://scripts/payloads/migrate.json migrate-result.json }
Get-Content migrate-result.json
