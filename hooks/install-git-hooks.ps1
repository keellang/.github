param(
  [string]$ProjectsRoot = 'D:\projects',
  [string]$HooksDir = 'D:/projects/keel-org-github/hooks'
)

$ErrorActionPreference = 'Stop'
$repos = Get-ChildItem -Path $ProjectsRoot -Directory -Filter 'keel*' | Where-Object {
  (Test-Path (Join-Path $_.FullName '.git')) -and ($_.Name -ne 'keel')
} | Sort-Object Name

foreach ($r in $repos) {
  git -C $r.FullName config --local core.hooksPath $HooksDir
  if ($LASTEXITCODE -ne 0) {
    throw "git config core.hooksPath failed on $($r.Name) (exit $LASTEXITCODE)"
  }
  Write-Output ("Configured core.hooksPath -> {0} on {1}" -f $HooksDir, $r.Name)
}
