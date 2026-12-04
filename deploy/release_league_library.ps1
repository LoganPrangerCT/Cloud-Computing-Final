param(
    [Parameter(Mandatory)][string]$Subscription,
    [string]$ResourceGroup = 'rg-fantasylabfinallp',
    [string]$App = 'fn-fantasylabfinallp',
    [string]$Storage = 'stfantasylabfinallp',
    [guid[]]$AllowUser = @(),
    [switch]$PublishPublicSite,
    [string]$AzureCli = 'az.cmd',
    [switch]$PythonCli
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$private = Join-Path $root 'timeline/private'
$release = Join-Path $private ('release-' + [guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $release -Force | Out-Null

function Invoke-Azure {
    if ($PythonCli) { & python -m azure.cli @args --only-show-errors }
    else { & $AzureCli @args --only-show-errors }
    if ($LASTEXITCODE -ne 0) { throw "Azure CLI failed: $($args[0..1] -join ' ')" }
}

function Write-Json($Data, $Path) {
    [IO.File]::WriteAllText($Path, ($Data | ConvertTo-Json -Depth 12 -Compress))
}

function Upload-Blob($File, $Name, $Mime, $Cache = 'no-cache') {
    Invoke-Azure storage blob upload --subscription $Subscription --account-name $Storage `
        --container-name '$web' --name $Name --file $File --content-type $Mime `
        --content-cache-control $Cache --overwrite true -o none
}

$credentialFile = Join-Path $release 'settings.json'
try {
    & python (Join-Path $PSScriptRoot 'package_api.py')
    if ($LASTEXITCODE -ne 0) { throw 'Build failed: package_api.py' }
    if ($PublishPublicSite) {
        $web = Join-Path $root 'web'
        foreach ($sheet in Get-ChildItem -LiteralPath (Join-Path $web 'data/facecards') -Filter 'faces-*.webp') {
            Upload-Blob $sheet.FullName "data/facecards/$($sheet.Name)" 'image/webp' 'public, max-age=31536000, immutable'
        }
        Upload-Blob (Join-Path $web 'data/rankings/REDRAFT-rankings.csv') 'data/rankings/REDRAFT-rankings.csv' 'text/csv'
        Upload-Blob (Join-Path $web 'data/demo-league.json') 'data/demo-league.json' 'application/json'
        Upload-Blob (Join-Path $web 'index.html') 'index.html' 'text/html'
        Write-Output 'Published the public dashboard.'
        return
    }
    $appInfo = Invoke-Azure resource show --subscription $Subscription -g $ResourceGroup -n $App `
        --resource-type Microsoft.Web/sites -o json | ConvertFrom-Json
    $tenant = Invoke-Azure account show --subscription $Subscription --query tenantId -o tsv
    $owner = Invoke-Azure ad signed-in-user show --query id -o tsv
    if (-not $tenant -or -not $owner) { throw 'Sign in as the Azure deployment user.' }
    $origin = 'https://' + $appInfo.properties.defaultHostName
    $authUri = $appInfo.id + '/config/authsettingsV2'
    $apiVersion = '?api-version=2025-05-01'
    $auth = Invoke-Azure rest --method get --url ($authUri + '/list' + $apiVersion) -o json | ConvertFrom-Json
    $issuer = "https://login.microsoftonline.com/$tenant/v2.0"
    $provider = $auth.properties.identityProviders.azureActiveDirectory
    if ($auth.properties.platform.enabled) {
        if (-not $provider.enabled -or $provider.registration.openIdIssuer -ne $issuer -or
            $auth.properties.globalValidation.requireAuthentication -ne $false) {
            throw 'Existing App Service authentication is incompatible. Inspect it before applying changes.'
        }
        $approved = @($auth.properties.login.allowedExternalRedirectUrls)
        if ($origin -notin $approved) {
            $approved = @($approved | Where-Object { $_ }) + @($origin)
            $auth.properties.login | Add-Member -NotePropertyName allowedExternalRedirectUrls -NotePropertyValue $approved -Force
            $authFile = Join-Path $release 'auth.json'
            Write-Json @{ properties = $auth.properties } $authFile
            Invoke-Azure rest --method put --url ($authUri + $apiVersion) --body "@$authFile" -o none
        }
    } else {
        $label = 'Fantasy Lab League Library'
        $apps = @(Invoke-Azure ad app list --display-name $label -o json | ConvertFrom-Json | Where-Object displayName -EQ $label)
        if ($apps.Count -gt 1) { throw 'Several matching Entra app registrations exist.' }
        $callback = "$origin/.auth/login/aad/callback"
        if ($apps.Count -eq 1) {
            $registration = $apps[0]
            if ($registration.signInAudience -ne 'AzureADMyOrg' -or $callback -notin $registration.web.redirectUris) {
                throw 'The existing Entra registration is incompatible.'
            }
            if (-not $registration.web.implicitGrantSettings.enableIdTokenIssuance) {
                Invoke-Azure ad app update --id $registration.appId --enable-id-token-issuance true -o none
            }
        } else {
            $registration = Invoke-Azure ad app create --display-name $label `
                --sign-in-audience AzureADMyOrg --web-redirect-uris $callback `
                --enable-id-token-issuance true -o json | ConvertFrom-Json
        }
        $client = $registration.appId
        if (-not $client) { throw 'Entra registration did not return a client ID.' }
        $principals = @(Invoke-Azure ad sp list --filter "appId eq '$client'" -o json | ConvertFrom-Json)
        if ($principals.Count -eq 0) { Invoke-Azure ad sp create --id $client -o none }
        $secret = Invoke-Azure ad app credential reset --id $client --append `
            --display-name 'Fantasy Lab Easy Auth' --years 1 --query password -o tsv
        if (-not $secret) { throw 'Entra did not return a client secret.' }
        $secretSetting = 'MICROSOFT_PROVIDER_AUTHENTICATION_SECRET'
        Write-Json @{ $secretSetting = $secret } $credentialFile
        Invoke-Azure functionapp config appsettings set --subscription $Subscription -g $ResourceGroup `
            -n $App --settings "@$credentialFile" -o none
        Remove-Item -LiteralPath $credentialFile
        $secret = $null
        $authFile = Join-Path $release 'auth.json'
        Write-Json @{ properties = @{
            platform = @{ enabled = $true }
            globalValidation = @{ requireAuthentication = $false; unauthenticatedClientAction = 'AllowAnonymous' }
            httpSettings = @{ requireHttps = $true }
            identityProviders = @{ azureActiveDirectory = @{
                enabled = $true
                registration = @{ clientId = $client; openIdIssuer = $issuer; clientSecretSettingName = $secretSetting }
            }}
            login = @{ tokenStore = @{ enabled = $false }; allowedExternalRedirectUrls = @($origin) }
        }} $authFile
        Invoke-Azure rest --method put --url ($authUri + $apiVersion) --body "@$authFile" -o none
    }

    $allowedOrigins = @(Invoke-Azure functionapp cors show --subscription $Subscription `
        -g $ResourceGroup -n $App --query allowedOrigins -o tsv)
    if ($origin -notin $allowedOrigins) {
        Invoke-Azure functionapp cors add --subscription $Subscription -g $ResourceGroup -n $App `
            --allowed-origins $origin -o none
    }
    $configured = Invoke-Azure functionapp config appsettings list --subscription $Subscription `
        -g $ResourceGroup -n $App --query "[?name=='DASHBOARD_ALLOWED_USERS'].value" -o tsv
    $users = @(($configured -split ',') + @($owner) + @($AllowUser | ForEach-Object { $_.ToString() })) |
        Where-Object { $_ -match '^[0-9a-fA-F-]{36}$' } | Sort-Object -Unique
    Invoke-Azure functionapp config appsettings set --subscription $Subscription -g $ResourceGroup -n $App `
        --settings "DASHBOARD_ORIGIN=$origin" "DASHBOARD_TENANT_ID=$tenant" "DASHBOARD_ALLOWED_USERS=$($users -join ',')" -o none
    Invoke-Azure functionapp deployment source config-zip --subscription $Subscription -g $ResourceGroup -n $App `
        --src (Join-Path $PSScriptRoot 'api.zip') --build-remote true -o none
    Write-Output "Function package deployed to $origin/app/dashboard. Verify sign-in and browser CRUD before publishing the static entry point."
} finally {
    if (Test-Path -LiteralPath $credentialFile) { Remove-Item -LiteralPath $credentialFile }
}
