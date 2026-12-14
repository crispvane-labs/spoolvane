# Security Policy — SpoolVane

## Supported Versions

| Version | Supported |
| :--- | :--- |
| `0.1.x` | Yes |

## Security Architecture Controls

- **IAM-Authenticated Cloud Run Only:** Cloud Run relay deployments enforce `--no-allow-unauthenticated` and verify Google Cloud OIDC identity tokens on every invocation.
- **Strict SSRF Prevention:** Upstream video stream fetches strictly validate HTTPS hosts matching `^https://([a-z0-9-]+\.)*googleusercontent\.com/` with `=dv` download parameters, rejecting private IPs, metadata endpoints (`169.254.169.254`), redirects to untrusted hosts, and non-HTTPS schemes.
- **Zero-Dependency Local MCP Core:** The local MCP server uses the Python 3.11+ standard library only (`dependencies = []`), minimizing supply-chain CVE exposure.
- **Token Hygiene:** OAuth 2.0 authorization uses PKCE (`S256`), enforces `0600` file permissions inside `${PLUGIN_DATA}`, and scrubs bearer tokens from logs and error responses.

## Reporting a Vulnerability (EU CRA Art. 14 Aligned)

Please **do not** report security vulnerabilities through public GitHub issues.

Use **GitHub Private Vulnerability Reporting** on the repository's **Security -> Report a vulnerability** tab. Reports receive initial triage acknowledgement within **24–72 hours**, with coordinated remediation and advisory disclosure once a fix is verified.
