param(
    [Parameter(Mandatory)][ValidatePattern('^[a-z0-9]{5,18}$')][string]$Prefix,
    [Parameter(Mandatory)][string]$Subscription,
    [Parameter(Mandatory)][string]$Location,
    [ValidatePattern('^[^\s@]+@[^\s@]+\.[^\s@]+$')][string]$Recipient,
    [string]$OutlookConnectionId,
    [string]$AzureCli = 'az.cmd'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$group = "rg-$Prefix"
$storage = "st$Prefix"
$app = "fn-$Prefix"
$vault = "kv-$Prefix"
$workflow = "validate-$Prefix"

function Invoke-Azure {
    & $AzureCli @args --subscription $Subscription --only-show-errors
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI failed: $($args[0..1] -join ' ')" }
}

$null = Get-Command $AzureCli -ErrorAction Stop
python (Join-Path $PSScriptRoot 'package_api.py')
if ($LASTEXITCODE -ne 0) { throw 'Function package build failed.' }
$zip = Join-Path $PSScriptRoot 'api.zip'

if ([bool]$Recipient -ne [bool]$OutlookConnectionId) {
    throw 'Supply both Recipient and OutlookConnectionId, or omit both to provision the API and static site first.'
}
$regions = Invoke-Azure functionapp list-flexconsumption-locations --query '[].name' -o tsv
if ($Location -notin $regions) { throw "Flex Consumption is not listed in $Location for this subscription." }
$owner = Invoke-Azure rest --method get --url 'https://graph.microsoft.com/v1.0/me' --query id -o tsv
if (-not $owner) { throw 'Sign in to Azure CLI with the deployment account.' }

if ($OutlookConnectionId) {
    $connection = Invoke-Azure resource show --ids $OutlookConnectionId -o json | ConvertFrom-Json
    if ($connection.type -ne 'Microsoft.Web/connections' -or
        $connection.location -ne $Location -or $connection.properties.api.id -notlike '*/managedApis/office365' -or
        'Connected' -notin $connection.properties.statuses.status) {
        throw 'Supply an authorized Office 365 Outlook API connection in the deployment region.'
    }
}

Invoke-Azure group create -n $group -l $Location -o none
Invoke-Azure storage account create -g $group -n $storage -l $Location --sku Standard_LRS --kind StorageV2 --https-only true --min-tls-version TLS1_2 --allow-blob-public-access false -o none
Invoke-Azure storage table create --account-name $storage -n FantasyLeagues -o none
$storageId = Invoke-Azure storage account show -g $group -n $storage --query id -o tsv
$tableEndpoint = Invoke-Azure storage account show -g $group -n $storage --query primaryEndpoints.table -o tsv
Invoke-Azure storage blob service-properties update --account-name $storage --static-website true --index-document index.html -o none
$web = Join-Path $root 'web'
Invoke-Azure storage blob upload-batch --account-name $storage --destination '$web' --source $web --pattern 'data/facecards/faces-*.webp' --content-type 'image/webp' --content-cache-control 'public, max-age=31536000, immutable' --overwrite true -o none
Invoke-Azure storage blob upload --account-name $storage --container-name '$web' --name 'data/rankings/REDRAFT-rankings.csv' --file (Join-Path $web 'data/rankings/REDRAFT-rankings.csv') --content-type 'text/csv' --content-cache-control 'no-cache' --overwrite true -o none
Invoke-Azure storage blob upload --account-name $storage --container-name '$web' --name 'data/demo-league.json' --file (Join-Path $web 'data/demo-league.json') --content-type 'application/json' --content-cache-control 'no-cache' --overwrite true -o none
Invoke-Azure storage blob upload --account-name $storage --container-name '$web' --name 'index.html' --file (Join-Path $web 'index.html') --content-type 'text/html' --content-cache-control 'no-cache' --overwrite true -o none

Invoke-Azure keyvault create -g $group -n $vault -l $Location --enable-rbac-authorization true -o none
$vaultId = Invoke-Azure keyvault show -g $group -n $vault --query id -o tsv
$vaultUri = Invoke-Azure keyvault show -g $group -n $vault --query properties.vaultUri -o tsv
$secretScope = "$vaultId/secrets/fantasy-api-key"
function Grant-Role($Principal, $PrincipalType, $Role, $Scope) {
    $roles = (Invoke-Azure role assignment list --scope $Scope -o json | ConvertFrom-Json) |
        Where-Object principalId -EQ $Principal | Select-Object -ExpandProperty roleDefinitionName
    if ($Role -notin $roles) {
        Invoke-Azure role assignment create --assignee-object-id $Principal --assignee-principal-type $PrincipalType --role $Role --scope $Scope -o none
    }
}
Grant-Role $owner User 'Key Vault Secrets Officer' $vaultId
for ($attempt = 1; $attempt -le 12; $attempt++) {
    $names = & $AzureCli keyvault secret list --vault-name $vault --subscription $Subscription --query '[].name' -o tsv --only-show-errors 2>$null
    if ($LASTEXITCODE -eq 0) { break }
    if ($attempt -eq 12) { throw 'Key Vault role did not become usable. Check the assignment and rerun.' }
    Start-Sleep -Seconds 10
}
if ('fantasy-api-key' -notin $names) {
    $secretDir = Join-Path $root 'timeline/private'
    New-Item -ItemType Directory -Path $secretDir -Force | Out-Null
    $secretFile = Join-Path $secretDir ([guid]::NewGuid().ToString() + '.secret')
    $random = [Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $bytes = New-Object byte[] 32
        $random.GetBytes($bytes)
        [IO.File]::WriteAllText($secretFile, [Convert]::ToBase64String($bytes))
        Invoke-Azure keyvault secret set --vault-name $vault -n fantasy-api-key --file $secretFile -o none
    } finally {
        $random.Dispose()
        if (Test-Path -LiteralPath $secretFile) { Remove-Item -LiteralPath $secretFile }
    }
}

$existing = (Invoke-Azure functionapp list -g $group -o json | ConvertFrom-Json) | Where-Object name -EQ $app
if (-not $existing) {
    Invoke-Azure functionapp create -g $group -n $app --storage-account $storage --flexconsumption-location $Location --runtime python --runtime-version 3.12 --functions-version 4 --instance-memory 2048 -o none
}
Invoke-Azure functionapp update -g $group -n $app --set httpsOnly=true -o none
$appPrincipal = Invoke-Azure functionapp identity assign -g $group -n $app --query principalId -o tsv
Grant-Role $appPrincipal ServicePrincipal 'Key Vault Secrets User' $secretScope
Grant-Role $appPrincipal ServicePrincipal 'Storage Table Data Contributor' "$storageId/tableServices/default/tables/FantasyLeagues"
Invoke-Azure functionapp config appsettings set -g $group -n $app --settings "KEY_VAULT_URL=$vaultUri" "TABLE_ENDPOINT=$tableEndpoint" -o none
Invoke-Azure functionapp deployment source config-zip -g $group -n $app --src $zip --build-remote true -o none
$apiHost = Invoke-Azure resource show -g $group -n $app --resource-type Microsoft.Web/sites --query properties.defaultHostName -o tsv
if (-not $apiHost) { throw 'Azure did not return the Function App hostname.' }
$site = Invoke-Azure storage account show -g $group -n $storage --query primaryEndpoints.web -o tsv

if ($OutlookConnectionId) {
    $template = Join-Path $PSScriptRoot 'workflow.json'
    $settings = @("workflowName=$workflow", "location=$Location", "vaultUri=$vaultUri",
                  "apiHost=$apiHost", "recipient=$Recipient", "outlookConnection=$OutlookConnectionId")
    $workflowPrincipal = Invoke-Azure deployment group create -g $group --template-file $template --parameters @settings enabled=false --query properties.outputs.workflowPrincipal.value -o tsv
    Grant-Role $workflowPrincipal ServicePrincipal 'Key Vault Secrets User' $secretScope
    Invoke-Azure deployment group create -g $group --template-file $template --parameters @settings enabled=true -o none
    $insights = (Invoke-Azure resource list -g $group --resource-type Microsoft.Insights/components -o json | ConvertFrom-Json) |
        Where-Object name -EQ $app | Select-Object -First 1
    if (-not $insights) { throw 'Locate Function Application Insights and use dashboard.json with its resource ID.' }
    $dashboard = (Invoke-Azure resource list -g $group --resource-type Microsoft.Portal/dashboards -o json | ConvertFrom-Json) |
        Where-Object name -EQ 'FinalProject-LoganPranger'
    if (-not $dashboard) {
        $workflowId = Invoke-Azure resource show -g $group -n $workflow --resource-type Microsoft.Logic/workflows --query id -o tsv
        Invoke-Azure deployment group create -g $group --template-file (Join-Path $PSScriptRoot 'dashboard.json') --parameters "location=$Location" "insightsId=$($insights.id)" "tableServiceId=$storageId/tableServices/default" "vaultId=$vaultId" "workflowId=$workflowId" -o none
    }
}
Write-Output "Fantasy Lab $site"
Write-Output "API https://$apiHost/api"
Write-Output "Resource group $group"
