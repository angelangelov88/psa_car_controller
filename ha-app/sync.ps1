# Copy the HA app (this folder plus the source) to Home Assistant over the Samba share:
# - the app folder, which HA builds the image from
# - the source again into the app's config folder, where run.sh runs it from
# Then it says what to do in HA: Restart the app if only the code changed, Rebuild if the image would change.
param(
    [string]$Target = '\\192.168.8.242\addons\psacc_fork',
    [string]$Live = '\\192.168.8.242\addon_configs\local_psacc_fork\src'
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$stage = Join-Path ([IO.Path]::GetTempPath()) 'psacc_fork_stage'
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
New-Item -ItemType Directory $stage | Out-Null

Copy-Item (Join-Path $PSScriptRoot '*') $stage -Exclude 'sync.ps1'

# Only files git tracks, so nothing local (config, logs, tokens) can end up in the image.
$files = @(git -C $repo ls-files -- psa_car_controller pyproject.toml LICENSE)
if ($files.Count -eq 0) { throw 'git ls-files found no source files' }
foreach ($file in $files) {
    $dest = Join-Path $stage "src\$file"
    New-Item -ItemType Directory (Split-Path $dest) -Force | Out-Null
    Copy-Item (Join-Path $repo $file) $dest
}

# Pin the image to the package versions in the dev venv.
& (Join-Path $repo '.venv\Scripts\python.exe') -m pip freeze --exclude-editable |
    Set-Content (Join-Path $stage 'constraints.txt') -Encoding ascii

# The files the image is built from, apart from the code. If one differs from the last copy, HA must rebuild.
$imageFiles = 'Dockerfile', 'run.sh', 'config.yaml', 'constraints.txt', 'src\pyproject.toml'
$changed = @($imageFiles | Where-Object {
    $old = Join-Path $Target $_
    -not (Test-Path $old) -or
        (Get-FileHash $old).Hash -ne (Get-FileHash (Join-Path $stage $_)).Hash
})

robocopy $stage $Target /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy to $Target failed with code $LASTEXITCODE" }
# Mirror only the package folder: the rest of the config folder holds the app's tokens and data.
robocopy (Join-Path $stage 'src\psa_car_controller') (Join-Path $Live 'psa_car_controller') /MIR /NFL /NDL /NJH /NJS /NP |
    Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy to $Live failed with code $LASTEXITCODE" }

"Copied the app and $($files.Count) source files to $Target and $Live"
if ($changed.Count -gt 0) {
    "Rebuild the app in HA: $($changed -join ', ') changed."
} else {
    "Restart the app in HA (no rebuild needed)."
}
exit 0  # robocopy's 1-7 mean success
