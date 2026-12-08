# Build, deploy and migrate the dev environment from Windows PowerShell.
#   .\scripts\deploy.ps1            build + deploy + migrate
#   .\scripts\deploy.ps1 -Migrate   migrate only
param([switch]$Migrate)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

if (-not $Migrate) {
    sam validate --lint
    sam build
    sam deploy
}

$fn = aws cloudformation describe-stacks --stack-name ratls-crm-dev --region ap-south-1 `
    --query "Stacks[0].Outputs[?OutputKey=='MigratorFunctionName'].OutputValue" --output text
Write-Host "Running migrations with $fn ..."
aws lambda invoke --function-name $fn --region ap-south-1 --cli-binary-format raw-in-base64-out `
    --cli-read-timeout 900 --payload fileb://scripts/payloads/migrate.json migrate-result.json | Out-Null
Get-Content migrate-result.json
