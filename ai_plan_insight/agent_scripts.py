"""Dynamic install script generators (`install.sh` & `install.ps1`) and base URL helpers."""
from __future__ import annotations

import re

from fastapi import Request

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]+$")


def resolve_public_base_url(request: Request, configured_base_url: str = "") -> str:
    """Resolve the externally reachable base URL for install scripts and manifests.

    Uses `agent_public_base_url` when configured, otherwise derives safely from
    `X-Forwarded-Proto` / `X-Forwarded-Host` / `Host` / `request.url`.
    """
    configured = (configured_base_url or "").strip().rstrip("/")
    if configured:
        return configured

    raw_proto = (
        request.headers.get("x-forwarded-proto")
        or request.url.scheme
        or "http"
    )
    proto = raw_proto.split(",", 1)[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "http"

    raw_host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
        or "localhost"
    )
    host = raw_host.split(",", 1)[0].strip()
    if not host or not _SAFE_HOST_RE.fullmatch(host):
        host = request.url.netloc or "localhost"
    return f"{proto}://{host}".rstrip("/")


def _sh_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_install_commands(base_url: str, enroll_token: str) -> dict[str, str]:
    """Build copy-pasteable Unix and Windows one-liner install commands."""
    clean_base = base_url.rstrip("/")
    return {
        "unix": f"curl -fsSL {clean_base}/agent/install.sh | bash -s -- --enroll {enroll_token}",
        "windows": (
            f"& ([scriptblock]::Create((irm '{clean_base}/agent/install.ps1'))) "
            f"-Enroll '{enroll_token}'"
        ),
    }


_INSTALL_SH_TEMPLATE = r"""#!/usr/bin/env bash
set -euo pipefail

BASE_URL=__BASE_URL__
ENROLL_TOKEN=""
SOURCE_ID=""
NO_AUTO_UPDATE="0"
NO_ACTIVATE="0"
SKIP_INITIAL_RUN="0"

usage() {
  cat <<'EOF'
Usage: install.sh --enroll <token> [options]

Options:
  --enroll <token>        One-time or multi-use enrollment token (required)
  --source-id <id>        Override source_id instead of enrolled default/hostname
  --server-url <url>      Override platform base URL
  --no-auto-update        Disable server-driven auto-updates
  --no-activate           Install binaries & config without activating OS scheduler
  --skip-initial-run      Skip the initial usage report test run during activation
  -h, --help              Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --enroll)
      [[ $# -ge 2 ]] || { echo "Error: --enroll requires a value" >&2; exit 1; }
      ENROLL_TOKEN="$2"
      shift 2
      ;;
    --source-id)
      [[ $# -ge 2 ]] || { echo "Error: --source-id requires a value" >&2; exit 1; }
      SOURCE_ID="$2"
      shift 2
      ;;
    --source-label)
      [[ $# -ge 2 ]] || { echo "Error: --source-label requires a value" >&2; exit 1; }
      echo "Device display names are managed in the admin page; ignoring --source-label." >&2
      shift 2
      ;;
    --server-url)
      [[ $# -ge 2 ]] || { echo "Error: --server-url requires a value" >&2; exit 1; }
      BASE_URL="${2%/}"
      shift 2
      ;;
    --no-auto-update)
      NO_AUTO_UPDATE="1"
      shift
      ;;
    --no-activate)
      NO_ACTIVATE="1"
      shift
      ;;
    --skip-initial-run)
      SKIP_INITIAL_RUN="1"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -z "$ENROLL_TOKEN" ]]; then
  echo "Error: --enroll <token> is required" >&2
  usage >&2
  exit 1
fi

CONFIG_PATH="${XDG_CONFIG_HOME:-$HOME/.config}/ai-usage-reporter/config.json"
if [[ -e "$CONFIG_PATH" || -L "$CONFIG_PATH" ]]; then
  echo "Error: agent config already exists at $CONFIG_PATH. Use ai-usage-reporter update to upgrade the existing installation." >&2
  exit 1
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "Error: curl is required" >&2
  exit 1
fi

if ! command -v tar >/dev/null 2>&1; then
  echo "Error: tar is required" >&2
  exit 1
fi

detect_platform() {
  local raw_os raw_arch os arch
  raw_os="$(uname -s)"
  raw_arch="$(uname -m)"
  case "$raw_os" in
    Darwin) os="darwin" ;;
    Linux)  os="linux" ;;
    *)
      echo "Error: unsupported OS: $raw_os" >&2
      exit 1
      ;;
  esac
  case "$raw_arch" in
    arm64|aarch64) arch="arm64" ;;
    x86_64|amd64)  arch="amd64" ;;
    *)
      echo "Error: unsupported architecture: $raw_arch" >&2
      exit 1
      ;;
  esac
  printf '%s-%s' "$os" "$arch"
}

sha256_file() {
  local path="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$path" | awk '{print tolower($1)}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$path" | awk '{print tolower($1)}'
  elif command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha256 "$path" | awk '{print tolower($NF)}'
  else
    echo "Error: no SHA-256 tool found (need sha256sum, shasum, or openssl)" >&2
    exit 1
  fi
}

sha512_file() {
  local path="$1"
  if command -v sha512sum >/dev/null 2>&1; then
    sha512sum "$path" | awk '{print tolower($1)}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 512 "$path" | awk '{print tolower($1)}'
  elif command -v openssl >/dev/null 2>&1; then
    openssl dgst -sha512 "$path" | awk '{print tolower($NF)}'
  else
    echo "Error: no SHA-512 tool found (need sha512sum, shasum, or openssl)" >&2
    exit 1
  fi
}

to_lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

verify_hash() {
  local path="$1"
  local expected_256 expected_512
  expected_256="$(to_lower "$2")"
  expected_512="$(to_lower "$3")"
  local checked="0"
  local actual

  if [[ -n "$expected_256" ]]; then
    actual="$(sha256_file "$path")"
    if [[ "$actual" != "$expected_256" ]]; then
      echo "Error: SHA-256 mismatch for $path (expected $expected_256, got $actual)" >&2
      exit 1
    fi
    checked="1"
  fi
  if [[ -n "$expected_512" ]]; then
    actual="$(sha512_file "$path")"
    if [[ "$actual" != "$expected_512" ]]; then
      echo "Error: SHA-512 mismatch for $path (expected $expected_512, got $actual)" >&2
      exit 1
    fi
    checked="1"
  fi
  if [[ "$checked" != "1" ]]; then
    echo "Error: refusing to install $path without SHA-256 or SHA-512 checksum" >&2
    exit 1
  fi
}

atomic_symlink() {
  local target="$1"
  local link_path="$2"
  local tmp_link="${link_path}.tmp.$$"
  rm -f "$tmp_link"
  ln -s "$target" "$tmp_link"
  if mv -Tf "$tmp_link" "$link_path" 2>/dev/null; then
    return 0
  fi
  rm -f "$tmp_link"
  ln -sfn "$target" "$link_path"
}

PLATFORM="$(detect_platform)"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/ai-usage-reporter"
mkdir -p "$DATA_DIR/versions" "$DATA_DIR/staging"

TMP_DIR="$(mktemp -d "$DATA_DIR/staging/install.XXXXXX")"
AGENT_TMP=""
TOKSCALE_TMP=""
cleanup() {
  rm -rf "$TMP_DIR"
  if [[ -n "$AGENT_TMP" && -d "$AGENT_TMP" ]]; then
    rm -rf "$AGENT_TMP"
  fi
  if [[ -n "$TOKSCALE_TMP" && -d "$TOKSCALE_TMP" ]]; then
    rm -rf "$TOKSCALE_TMP"
  fi
}
trap cleanup EXIT

MANIFEST_ENV="$TMP_DIR/manifest.env"
echo "==> Fetching release manifest for ${PLATFORM} from ${BASE_URL}..."
curl -fsSL "${BASE_URL}/api/agent/manifest.env?platform=${PLATFORM}" -o "$MANIFEST_ENV"

AGENT_VERSION=""
AGENT_FILENAME=""
AGENT_URL=""
AGENT_SHA256=""
TOKSCALE_VERSION=""
TOKSCALE_FILENAME=""
TOKSCALE_URL=""
TOKSCALE_SHA256=""
TOKSCALE_SHA512=""

while IFS='=' read -r key val || [[ -n "$key" ]]; do
  val="${val%$'\r'}"
  case "$key" in
    AGENT_VERSION)     AGENT_VERSION="$val" ;;
    AGENT_FILENAME)    AGENT_FILENAME="$val" ;;
    AGENT_URL)         AGENT_URL="$val" ;;
    AGENT_SHA256)      AGENT_SHA256="$val" ;;
    TOKSCALE_VERSION)  TOKSCALE_VERSION="$val" ;;
    TOKSCALE_FILENAME) TOKSCALE_FILENAME="$val" ;;
    TOKSCALE_URL)      TOKSCALE_URL="$val" ;;
    TOKSCALE_SHA256)   TOKSCALE_SHA256="$val" ;;
    TOKSCALE_SHA512)   TOKSCALE_SHA512="$val" ;;
  esac
done < "$MANIFEST_ENV"

if [[ -z "$AGENT_VERSION" || -z "$AGENT_FILENAME" || -z "$AGENT_URL" || -z "$AGENT_SHA256" ]]; then
  echo "Error: manifest missing required agent fields for ${PLATFORM}" >&2
  exit 1
fi

echo "==> Downloading ai-usage-reporter ${AGENT_VERSION} (${PLATFORM})..."
AGENT_ARCHIVE="$TMP_DIR/$AGENT_FILENAME"
curl -fsSL "$AGENT_URL" -o "$AGENT_ARCHIVE"
verify_hash "$AGENT_ARCHIVE" "$AGENT_SHA256" ""

AGENT_EXTRACT="$TMP_DIR/agent-extract"
mkdir -p "$AGENT_EXTRACT"
tar -xzf "$AGENT_ARCHIVE" -C "$AGENT_EXTRACT"

AGENT_BIN_SRC=""
if [[ -f "$AGENT_EXTRACT/ai-usage-reporter" ]]; then
  AGENT_BIN_SRC="$AGENT_EXTRACT/ai-usage-reporter"
else
  AGENT_BIN_SRC="$(find "$AGENT_EXTRACT" -maxdepth 3 -type f -name 'ai-usage-reporter' | head -n 1 || true)"
fi
if [[ -z "$AGENT_BIN_SRC" || ! -f "$AGENT_BIN_SRC" ]]; then
  echo "Error: ai-usage-reporter binary not found in archive $AGENT_FILENAME" >&2
  exit 1
fi

AGENT_TMP="$DATA_DIR/versions/agent-${AGENT_VERSION}.tmp.$$"
AGENT_DEST="$DATA_DIR/versions/agent-${AGENT_VERSION}"
mkdir -p "$AGENT_TMP"
cp -p "$AGENT_BIN_SRC" "$AGENT_TMP/ai-usage-reporter"
chmod 755 "$AGENT_TMP/ai-usage-reporter"
echo "==> Verifying ai-usage-reporter binary..."
"$AGENT_TMP/ai-usage-reporter" --version
rm -rf "$AGENT_DEST"
mv "$AGENT_TMP" "$AGENT_DEST"
AGENT_TMP=""

if [[ -n "$TOKSCALE_VERSION" && -n "$TOKSCALE_FILENAME" && -n "$TOKSCALE_URL" ]]; then
  echo "==> Downloading tokscale ${TOKSCALE_VERSION} (${PLATFORM})..."
  TOKSCALE_ARCHIVE="$TMP_DIR/$TOKSCALE_FILENAME"
  curl -fsSL "$TOKSCALE_URL" -o "$TOKSCALE_ARCHIVE"
  verify_hash "$TOKSCALE_ARCHIVE" "$TOKSCALE_SHA256" "$TOKSCALE_SHA512"

  TOKSCALE_EXTRACT="$TMP_DIR/tokscale-extract"
  mkdir -p "$TOKSCALE_EXTRACT"
  tar -xzf "$TOKSCALE_ARCHIVE" -C "$TOKSCALE_EXTRACT"

  if [[ ! -d "$TOKSCALE_EXTRACT/package/bin" ]]; then
    echo "Error: tokscale archive missing package/bin directory" >&2
    exit 1
  fi

  TOKSCALE_TMP="$DATA_DIR/versions/tokscale-${TOKSCALE_VERSION}.tmp.$$"
  TOKSCALE_DEST="$DATA_DIR/versions/tokscale-${TOKSCALE_VERSION}"
  mkdir -p "$TOKSCALE_TMP/bin"
  cp -RPp "$TOKSCALE_EXTRACT/package/bin/." "$TOKSCALE_TMP/bin/"
  if [[ ! -f "$TOKSCALE_TMP/bin/tokscale" ]]; then
    echo "Error: tokscale binary not found under package/bin" >&2
    exit 1
  fi
  chmod 755 "$TOKSCALE_TMP/bin/tokscale"
  echo "==> Verifying tokscale binary..."
  "$TOKSCALE_TMP/bin/tokscale" --version
  rm -rf "$TOKSCALE_DEST"
  mv "$TOKSCALE_TMP" "$TOKSCALE_DEST"
  TOKSCALE_TMP=""

  atomic_symlink "versions/tokscale-${TOKSCALE_VERSION}" "$DATA_DIR/tokscale-current"
fi

atomic_symlink "versions/agent-${AGENT_VERSION}" "$DATA_DIR/current"

if mkdir -p "$HOME/.local/bin" 2>/dev/null; then
  atomic_symlink "$DATA_DIR/current/ai-usage-reporter" "$HOME/.local/bin/ai-usage-reporter" || true
fi

INSTALL_ARGS=(install --enroll "$ENROLL_TOKEN" --server-url "$BASE_URL")
if [[ -n "$SOURCE_ID" ]]; then
  INSTALL_ARGS+=(--source-id "$SOURCE_ID")
fi
if [[ "$NO_AUTO_UPDATE" == "1" ]]; then
  INSTALL_ARGS+=(--no-auto-update)
fi
if [[ "$NO_ACTIVATE" != "1" ]]; then
  INSTALL_ARGS+=(--activate)
fi
if [[ "$SKIP_INITIAL_RUN" == "1" ]]; then
  INSTALL_ARGS+=(--skip-initial-run)
fi

echo "==> Enrolling and configuring ai-usage-reporter..."
"$DATA_DIR/current/ai-usage-reporter" "${INSTALL_ARGS[@]}"
"""


_INSTALL_PS1_TEMPLATE = r"""param(
    [string]$Enroll = "",
    [string]$SourceId = "",
    [string]$SourceLabel = "",
    [switch]$NoAutoUpdate,
    [switch]$NoActivate,
    [switch]$SkipInitialRun,
    [string]$ServerUrl = ""
)

$ErrorActionPreference = "Stop"

if ($PSBoundParameters.ContainsKey('SourceLabel')) {
    Write-Warning "Device display names are managed in the admin page; ignoring -SourceLabel."
}

try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
}

$BaseUrl = __BASE_URL__
if (-not [string]::IsNullOrWhiteSpace($ServerUrl)) {
    $BaseUrl = $ServerUrl.TrimEnd('/')
}

if ([string]::IsNullOrWhiteSpace($Enroll)) {
    throw "Parameter -Enroll <token> is required."
}

$ConfigRoot = $env:XDG_CONFIG_HOME
if ([string]::IsNullOrEmpty($ConfigRoot)) {
    $ConfigHome = $env:HOME
    if ([string]::IsNullOrEmpty($ConfigHome)) { $ConfigHome = $env:USERPROFILE }
    if ([string]::IsNullOrEmpty($ConfigHome)) { $ConfigHome = "." }
    $ConfigRoot = Join-Path $ConfigHome ".config"
}
$ConfigPath = Join-Path (Join-Path $ConfigRoot "ai-usage-reporter") "config.json"
if (Get-Item -LiteralPath $ConfigPath -Force -ErrorAction SilentlyContinue) {
    throw "Agent config already exists at $ConfigPath. Use ai-usage-reporter update to upgrade the existing installation."
}

function Get-WindowsPlatform {
    $arch = $null
    try {
        $arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
    } catch {
        $arch = $env:PROCESSOR_ARCHITEW6432
        if ([string]::IsNullOrWhiteSpace($arch)) {
            $arch = $env:PROCESSOR_ARCHITECTURE
        }
    }
    switch ($arch.ToUpperInvariant()) {
        "ARM64" { return "windows-arm64" }
        "X64"   { return "windows-amd64" }
        "AMD64" { return "windows-amd64" }
        default { throw "Unsupported Windows architecture: $arch" }
    }
}

function Assert-FileHash {
    param(
        [string]$Path,
        [string]$ExpectedSha256,
        [string]$ExpectedSha512
    )
    $checked = $false
    if (-not [string]::IsNullOrWhiteSpace($ExpectedSha256)) {
        $actual = (Get-FileHash -Path $Path -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $ExpectedSha256.Trim().ToLowerInvariant()) {
            throw "SHA-256 mismatch for ${Path}: expected $ExpectedSha256, got $actual"
        }
        $checked = $true
    }
    if (-not [string]::IsNullOrWhiteSpace($ExpectedSha512)) {
        $actual = (Get-FileHash -Path $Path -Algorithm SHA512).Hash.ToLowerInvariant()
        if ($actual -ne $ExpectedSha512.Trim().ToLowerInvariant()) {
            throw "SHA-512 mismatch for ${Path}: expected $ExpectedSha512, got $actual"
        }
        $checked = $true
    }
    if (-not $checked) {
        throw "Refusing to install $Path without SHA-256 or SHA-512 checksum"
    }
}

function Write-PointerFileAtomic {
    param(
        [string]$Path,
        [string]$Value
    )
    $tmp = "$Path.tmp.$([guid]::NewGuid().ToString('N'))"
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($tmp, "$Value`n", $utf8NoBom)
    Move-Item -Path $tmp -Destination $Path -Force
}

$Platform = Get-WindowsPlatform
$DataDir = Join-Path $env:LOCALAPPDATA "ai-usage-reporter"
$VersionsDir = Join-Path $DataDir "versions"
$StagingDir = Join-Path $DataDir "staging"
New-Item -ItemType Directory -Path $VersionsDir -Force | Out-Null
New-Item -ItemType Directory -Path $StagingDir -Force | Out-Null

$TmpDir = Join-Path $StagingDir ("install-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null

try {
    Write-Host "==> Fetching release manifest for $Platform from $BaseUrl..."
    $manifest = Invoke-RestMethod -Uri "$BaseUrl/api/agent/manifest.json" -UseBasicParsing

    $agentVer = $manifest.agent.version
    $agentAssetProp = $manifest.agent.assets.PSObject.Properties[$Platform]
    if ([string]::IsNullOrWhiteSpace($agentVer) -or $null -eq $agentAssetProp -or $null -eq $agentAssetProp.Value) {
        throw "Manifest missing agent asset for $Platform"
    }
    $agentAsset = $agentAssetProp.Value
    $agentSha256 = ""
    if ($null -ne $agentAsset.PSObject.Properties["sha256"]) { $agentSha256 = [string]$agentAsset.sha256 }

    Write-Host "==> Downloading ai-usage-reporter $agentVer ($Platform)..."
    $agentArchive = Join-Path $TmpDir $agentAsset.filename
    Invoke-WebRequest -Uri $agentAsset.url -OutFile $agentArchive -UseBasicParsing
    Assert-FileHash -Path $agentArchive -ExpectedSha256 $agentSha256 -ExpectedSha512 ""

    $agentExtract = Join-Path $TmpDir "agent-extract"
    Expand-Archive -Path $agentArchive -DestinationPath $agentExtract -Force
    $agentExeSrc = Get-ChildItem -Path $agentExtract -Filter "ai-usage-reporter.exe" -Recurse -File | Select-Object -First 1
    if ($null -eq $agentExeSrc) {
        throw "ai-usage-reporter.exe not found in $($agentAsset.filename)"
    }

    $agentTmpDir = Join-Path $VersionsDir ("agent-$agentVer.tmp." + [guid]::NewGuid().ToString("N"))
    $agentDestDir = Join-Path $VersionsDir "agent-$agentVer"
    New-Item -ItemType Directory -Path $agentTmpDir -Force | Out-Null
    Copy-Item -Path $agentExeSrc.FullName -Destination (Join-Path $agentTmpDir "ai-usage-reporter.exe") -Force

    Write-Host "==> Verifying ai-usage-reporter.exe..."
    & (Join-Path $agentTmpDir "ai-usage-reporter.exe") --version
    if ($LASTEXITCODE -ne 0) {
        throw "ai-usage-reporter.exe --version failed with exit code $LASTEXITCODE"
    }
    if (Test-Path $agentDestDir) {
        Remove-Item -Path $agentDestDir -Recurse -Force
    }
    Move-Item -Path $agentTmpDir -Destination $agentDestDir -Force

    $tokVer = ""
    $tokAsset = $null
    if ($null -ne $manifest.PSObject.Properties["tokscale"] -and $null -ne $manifest.tokscale) {
        $tokVer = [string]$manifest.tokscale.version
        if ($null -ne $manifest.tokscale.assets) {
            $tokProp = $manifest.tokscale.assets.PSObject.Properties[$Platform]
            if ($null -ne $tokProp) { $tokAsset = $tokProp.Value }
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($tokVer) -and $null -ne $tokAsset) {
        $tokSha256 = ""
        $tokSha512 = ""
        if ($null -ne $tokAsset.PSObject.Properties["sha256"]) { $tokSha256 = [string]$tokAsset.sha256 }
        if ($null -ne $tokAsset.PSObject.Properties["sha512"]) { $tokSha512 = [string]$tokAsset.sha512 }

        Write-Host "==> Downloading tokscale $tokVer ($Platform)..."
        $tokArchive = Join-Path $TmpDir $tokAsset.filename
        Invoke-WebRequest -Uri $tokAsset.url -OutFile $tokArchive -UseBasicParsing
        Assert-FileHash -Path $tokArchive -ExpectedSha256 $tokSha256 -ExpectedSha512 $tokSha512

        $tokExtract = Join-Path $TmpDir "tokscale-extract"
        New-Item -ItemType Directory -Path $tokExtract -Force | Out-Null
        & tar.exe -xzf $tokArchive -C $tokExtract
        if ($LASTEXITCODE -ne 0) {
            throw "tar.exe extraction failed for $($tokAsset.filename) with exit code $LASTEXITCODE"
        }

        $pkgBin = Join-Path (Join-Path $tokExtract "package") "bin"
        if (-not (Test-Path $pkgBin)) {
            throw "tokscale archive missing package\bin directory"
        }

        $tokTmpDir = Join-Path $VersionsDir ("tokscale-$tokVer.tmp." + [guid]::NewGuid().ToString("N"))
        $tokDestDir = Join-Path $VersionsDir "tokscale-$tokVer"
        New-Item -ItemType Directory -Path (Join-Path $tokTmpDir "bin") -Force | Out-Null
        Copy-Item -Path (Join-Path $pkgBin "*") -Destination (Join-Path $tokTmpDir "bin") -Recurse -Force

        $tokExe = Join-Path (Join-Path $tokTmpDir "bin") "tokscale.exe"
        if (-not (Test-Path $tokExe)) {
            throw "tokscale.exe not found under package\bin"
        }
        Write-Host "==> Verifying tokscale.exe..."
        & $tokExe --version
        if ($LASTEXITCODE -ne 0) {
            throw "tokscale.exe --version failed with exit code $LASTEXITCODE"
        }
        if (Test-Path $tokDestDir) {
            Remove-Item -Path $tokDestDir -Recurse -Force
        }
        Move-Item -Path $tokTmpDir -Destination $tokDestDir -Force
        Write-PointerFileAtomic -Path (Join-Path $DataDir "tokscale-current.txt") -Value "versions\tokscale-$tokVer"
    }

    Write-PointerFileAtomic -Path (Join-Path $DataDir "current.txt") -Value "versions\agent-$agentVer"

    $installArgs = @("install", "--enroll", $Enroll, "--server-url", $BaseUrl)
    if (-not [string]::IsNullOrWhiteSpace($SourceId)) {
        $installArgs += @("--source-id", $SourceId)
    }
    if ($NoAutoUpdate.IsPresent) {
        $installArgs += "--no-auto-update"
    }
    if (-not $NoActivate.IsPresent) {
        $installArgs += "--activate"
    }
    if ($SkipInitialRun.IsPresent) {
        $installArgs += "--skip-initial-run"
    }

    Write-Host "==> Enrolling and configuring ai-usage-reporter..."
    $agentExe = Join-Path $agentDestDir "ai-usage-reporter.exe"
    & $agentExe @installArgs
    if ($LASTEXITCODE -ne 0) {
        throw "ai-usage-reporter.exe install failed with exit code $LASTEXITCODE"
    }
} finally {
    if (Test-Path $TmpDir) {
        Remove-Item -Path $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
"""


def render_install_sh(base_url: str) -> str:
    """Render POSIX/bash install script with shell-safely baked BASE_URL."""
    return _INSTALL_SH_TEMPLATE.replace("__BASE_URL__", _sh_single_quote(base_url.rstrip("/")))


def render_install_ps1(base_url: str) -> str:
    """Render PowerShell 5.1+ install script with safely baked BaseUrl."""
    return _INSTALL_PS1_TEMPLATE.replace("__BASE_URL__", _ps_single_quote(base_url.rstrip("/")))
