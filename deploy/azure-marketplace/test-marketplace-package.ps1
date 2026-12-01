[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$PackagePath,
    [string]$ToolkitManifest
)

$ErrorActionPreference = 'Stop'
$temporary = [System.IO.Directory]::CreateTempSubdirectory('symphony-arm-ttk-').FullName
try {
    if (-not $ToolkitManifest) {
        $zip = Join-Path $temporary 'arm-ttk.zip'
        $version = '20260213'
        $expectedHash = '2a2d21f17cc31299ba2c78caf97def3c1f9f37eb3a7bab7900cda18c95d4c657'
        $url = "https://github.com/Azure/arm-ttk/releases/download/$version/arm-ttk.zip"
        try {
            Invoke-WebRequest -Uri $url -OutFile $zip
        }
        catch {
            if ([int]$_.Exception.Response.StatusCode -ne 618) { throw }
            # A cached GitHub redirect can point to an expired asset URL. Obtain a fresh redirect for the same pinned file.
            Invoke-WebRequest -Uri ("${url}?retry=" + [guid]::NewGuid().ToString('N')) -OutFile $zip
        }
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $expectedHash) {
            throw 'The downloaded Microsoft ARM test toolkit does not match the pinned release checksum.'
        }
        Expand-Archive -LiteralPath $zip -DestinationPath $temporary
        $ToolkitManifest = Join-Path $temporary 'arm-ttk/arm-ttk/arm-ttk.psd1'
    }
    Import-Module (Resolve-Path -LiteralPath $ToolkitManifest) -Force
    $templates = Join-Path $temporary 'submission'
    Expand-Archive -LiteralPath $PackagePath -DestinationPath $templates
    foreach ($name in 'mainTemplate.json', 'createUiDefinition.json') {
        if (-not (Test-Path -LiteralPath (Join-Path $templates $name) -PathType Leaf)) {
            throw "The submission ZIP is missing $name at its root."
        }
    }

    $results = @(Test-AzTemplate -TemplatePath $templates -ErrorAction Continue)
    foreach ($name in 'Credential Confirmation Should Not Be Hidden', 'Password params must be secure',
        'DeploymentTemplate Must Not Contain Hardcoded Uri', 'Tooltips Should Be Present', 'Textboxes Are Well Formed') {
        if ($name -notin $results.Name) {
            throw "The ARM test toolkit did not run the required test '$name'."
        }
    }
    $results | Out-Host
    $failed = @($results | Where-Object { $_.Errors.Count -gt 0 })
    if ($failed.Count) {
        throw "$($failed.Count) ARM toolkit results failed in $PackagePath."
    }
    Write-Host "Passed all $($results.Count) ARM toolkit results for $PackagePath."
}
finally {
    Remove-Item -LiteralPath $temporary -Recurse -Force
}
