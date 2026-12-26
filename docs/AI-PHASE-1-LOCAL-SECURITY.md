# Phase 1 local resolver security setup

This guide describes local-only trust material for the internal AI-to-Express
session resolver. It does not create production credentials or change the public
API listener. Task 5 mounts files into the API and AI containers read-only and
places the services on the private Compose network. Do not put certificate or
credential contents in `.env` files, images, logs, or source control.

## Local certificate authority and server certificate

Use a trusted local OpenSSL installation. Keep all generated files below
`apps/api/.compose-data/ai-security/`; that directory is Git-ignored. The CA
private key belongs only on the developer machine. The API receives the leaf
server certificate and its private key. The AI service receives only the CA
certificate bundle. Do not mount the CA private key into either container.

From the repository root in PowerShell:

```powershell
$securityDir = Join-Path (Get-Location) 'apps/api/.compose-data/ai-security'
New-Item -ItemType Directory -Force -Path $securityDir | Out-Null
openssl req -x509 -newkey rsa:3072 -sha256 -nodes -days 365 `
  -keyout (Join-Path $securityDir 'local-ca.key') `
  -out (Join-Path $securityDir 'local-ca.pem') `
  -subj '/CN=AegisCore Local AI Resolver CA' `
  -addext 'basicConstraints=critical,CA:TRUE' `
  -addext 'keyUsage=critical,keyCertSign,cRLSign'
openssl req -new -newkey rsa:2048 -nodes `
  -keyout (Join-Path $securityDir 'express-internal.key') `
  -out (Join-Path $securityDir 'express-internal.csr') `
  -subj '/CN=aegiscore-api-internal'
@'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:aegiscore-api-internal
'@ | Set-Content -Encoding ascii (Join-Path $securityDir 'express-internal.ext')
openssl x509 -req -sha256 -days 90 `
  -in (Join-Path $securityDir 'express-internal.csr') `
  -CA (Join-Path $securityDir 'local-ca.pem') `
  -CAkey (Join-Path $securityDir 'local-ca.key') `
  -CAcreateserial `
  -extfile (Join-Path $securityDir 'express-internal.ext') `
  -out (Join-Path $securityDir 'express-internal.pem')
$account = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls $securityDir /inheritance:r /grant:r "${account}:(OI)(CI)F"
icacls (Join-Path $securityDir '*') /inheritance:e /T /C
```

The DNS Subject Alternative Name must be exactly
`aegiscore-api-internal`. The AI client verifies the chain, validity period,
and that hostname; a self-signed leaf, HTTP, redirects, and hostname override
are not accepted. Mount the server key and certificate only into the API
container, and mount `local-ca.pem` read-only into the AI container. Restrict
host file ACLs to the developer account. Never copy these generated files into
the repository.

## Service credential generation and rotation

Generate credentials locally without displaying them. The service value should
contain at least 32 random bytes encoded as unpadded base64url, stored in a file
with access limited to the developer account:

```powershell
function New-AegisResolverCredentialFile([string] $Path) {
  $bytes = [byte[]]::new(32)
  $generator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
  try {
    $generator.GetBytes($bytes)
    $value = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
    [System.IO.File]::WriteAllText($Path, $value, [System.Text.Encoding]::ASCII)
  }
  finally {
    $value = $null
    [Array]::Clear($bytes, 0, $bytes.Length)
    $generator.Dispose()
  }
}
New-AegisResolverCredentialFile (Join-Path $securityDir 'resolver-current')
New-AegisResolverCredentialFile (Join-Path $securityDir 'resolver-next')
```

In steady state, mount the current credential read-only into Express and the AI
service. During rotation, also mount the next credential read-only into Express
and mount that selected next credential into the AI service. Key IDs are
non-secret labels; credential contents must never be put in environment
variables. The API accepts current and next credentials only during the bounded
overlap, which must end within ten minutes.

For rotation, create a new credential and key ID. Configure Express to keep the
old credential as current and accept the new one as next until a short UTC
deadline. Update the AI service to send the new key ID and mount the new file,
then verify resolver calls. Promote the new credential to Express current and
remove the old credential and its mount. Test that the retired key is rejected.
Do not extend the overlap to compensate for an unavailable or unverified caller.

## Renewal and expiry checks

Renew the leaf certificate before expiry with the same exact DNS SAN, then
restart only the API/AI services during a planned local validation window so
they reload mounted trust files. For CA rollover, temporarily provide a bundle
containing both old and new CA certificates to the AI service, issue and verify
the replacement leaf, then remove the old CA after the new leaf is active.
Exercise expired, not-yet-valid, wrong-host, and untrusted certificates in the
transport tests. A failed certificate check must fail closed; there is no HTTP
fallback.

## Compose wiring

The Phase 1 Compose configuration reads the steady-state files created above
from `apps/api/.compose-data/ai-security/`. It mounts the API private key and
leaf certificate only into Express, the CA certificate only into FastAPI, and
the current resolver credential into both. The key ID comes from
`AI_RESOLVER_CURRENT_KEY_ID` in the root `.env`; it is a label, not a secret.
The API binds its resolver listener to its fixed private network address. Only
Express and FastAPI join that internal network; Nginx stays on the existing
application network and has no resolver route.

After local trust files and the existing root `.env` are in place, validate
Compose without printing the resolved environment, then build and start only
the API and AI services:

```powershell
docker compose config --quiet
docker compose build api ai-service
docker compose up -d api ai-service
```

Do not use `docker compose down -v`. The existing `aegiscore-postgres` named
volume is unrelated to the resolver and must remain in place.

The API's dedicated HTTPS resolver listener remains disabled unless all four
`AI_RESOLVER_INTERNAL_*` listener settings are supplied. The public Express API
and Nginx paths remain unchanged. The internal listener must bind only to the
private API container interface configured by the private Compose network.
