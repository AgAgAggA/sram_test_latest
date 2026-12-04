<#
.SYNOPSIS
  Download every file of a GitHub repository one by one (no git, no zip).

.DESCRIPTION
  1. Asks the GitHub API for the full file tree of one branch (a single request).
  2. Creates every folder locally.
  3. Downloads each file from raw.githubusercontent.com, retrying on failure.
  4. Verifies each file's size and git blob SHA-1 against the tree, so a
     damaged download is detected.

  Public repositories need no login. For a private repository, pass -Token
  with a GitHub personal access token that has read access to the repo.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\Download-GitHubRepo.ps1
  powershell -ExecutionPolicy Bypass -File .\Download-GitHubRepo.ps1 -Owner AgAgAggA -Repo sram_test_latest -Branch master -Dest C:\work\sram_test_latest
#>
[CmdletBinding()]
param(
    [string]$Owner  = "AgAgAggA",
    [string]$Repo   = "sram_test_latest",
    [string]$Branch = "master",
    [string]$Dest   = (Join-Path (Get-Location) "sram_test_latest"),
    [string]$Token  = "",
    [int]$Retries   = 4
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$headers = @{ "User-Agent" = "download-github-repo-ps1"; "Accept" = "application/vnd.github+json" }
if ($Token) { $headers["Authorization"] = "Bearer $Token" }

function Invoke-WithRetry([scriptblock]$Action, [string]$What) {
    for ($i = 1; $i -le $Retries; $i++) {
        try { return & $Action }
        catch {
            if ($i -eq $Retries) { throw "Failed after $Retries attempts: $What`n$($_.Exception.Message)" }
            $wait = [math]::Pow(2, $i)
            Write-Warning "Attempt $i failed for $What; retrying in ${wait}s..."
            Start-Sleep -Seconds $wait
        }
    }
}

# ---- 1. file list -----------------------------------------------------------
$treeUrl = "https://api.github.com/repos/$Owner/$Repo/git/trees/$($Branch)?recursive=1"
Write-Host "Listing files: $Owner/$Repo @ $Branch"
$tree = Invoke-WithRetry { Invoke-RestMethod -Uri $treeUrl -Headers $headers } "file list"

if ($tree.truncated) {
    throw "The repository tree is too large for one listing (GitHub truncated it). Clone it with git instead."
}

# Only regular files and folders; skip submodules (type 'commit').
$files = @($tree.tree | Where-Object { $_.type -eq "blob" })
$dirs  = @($tree.tree | Where-Object { $_.type -eq "tree" })
$skipped = @($tree.tree | Where-Object { $_.type -eq "commit" })
Write-Host ("Found {0} files, {1} folders" -f $files.Count, $dirs.Count)
if ($skipped.Count) {
    Write-Warning ("Skipping {0} submodule(s): {1}" -f $skipped.Count, (($skipped | ForEach-Object path) -join ", "))
}

# ---- 2. folders -------------------------------------------------------------
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
foreach ($d in $dirs) {
    New-Item -ItemType Directory -Force -Path (Join-Path $Dest ($d.path -replace "/", "\")) | Out-Null
}

# ---- 3 + 4. files -----------------------------------------------------------
function Get-GitBlobSha1([string]$Path) {
    # git blob hash = sha1("blob <size>\0" + content)
    $bytes = [System.IO.File]::ReadAllBytes($Path)
    $header = [Text.Encoding]::ASCII.GetBytes("blob $($bytes.Length)`0")
    $all = New-Object byte[] ($header.Length + $bytes.Length)
    [Array]::Copy($header, 0, $all, 0, $header.Length)
    [Array]::Copy($bytes, 0, $all, $header.Length, $bytes.Length)
    $sha = [System.Security.Cryptography.SHA1]::Create()
    return -join ($sha.ComputeHash($all) | ForEach-Object { $_.ToString("x2") })
}

$rawBase = "https://raw.githubusercontent.com/$Owner/$Repo/$Branch"
$failed = @()
$i = 0
foreach ($f in $files) {
    $i++
    $local = Join-Path $Dest ($f.path -replace "/", "\")
    Write-Progress -Activity "Downloading $Repo" -Status $f.path -PercentComplete (100 * $i / $files.Count)
    try {
        $url = "$rawBase/$([Uri]::EscapeUriString($f.path))"
        $dlHeaders = @{ "User-Agent" = "download-github-repo-ps1" }
        if ($Token) { $dlHeaders["Authorization"] = "Bearer $Token" }
        Invoke-WithRetry {
            Invoke-WebRequest -Uri $url -Headers $dlHeaders -OutFile $local -UseBasicParsing
        } $f.path | Out-Null

        $size = (Get-Item $local).Length
        $sha  = Get-GitBlobSha1 $local
        if ($size -ne $f.size -or $sha -ne $f.sha) {
            throw "verification failed (size $size vs $($f.size), sha $sha vs $($f.sha))"
        }
        Write-Host ("[{0,4}/{1}] ok  {2}" -f $i, $files.Count, $f.path)
    }
    catch {
        Write-Warning "$($f.path): $($_.Exception.Message)"
        $failed += $f.path
    }
}
Write-Progress -Activity "Downloading $Repo" -Completed

# ---- summary ----------------------------------------------------------------
Write-Host ""
if ($failed.Count -eq 0) {
    Write-Host "Done. $($files.Count) files verified in: $Dest" -ForegroundColor Green
} else {
    Write-Host "$($failed.Count) file(s) failed:" -ForegroundColor Red
    $failed | ForEach-Object { Write-Host "  $_" }
    Write-Host "Re-run the script to retry; files that already verified are downloaded again." -ForegroundColor Yellow
    exit 1
}
