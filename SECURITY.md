# Security

Report suspected vulnerabilities privately through the repository's security advisory channel when available. If private reporting is unavailable, request a confidential channel without disclosing the issue publicly. Include the version, synthetic reproduction and expected behavior. Never attach real account data, credentials, cookies, logs or database files.

## Deployment boundary

Use a dedicated local account, trusted machine, local filesystem and encrypted disk. Data is stored in plain SQLite files. Passwords use salted scrypt. Only ledger owners and trusted system administrators should have host access. Never run the service as root. File permissions are 0700 for private directories and 0600 for databases. Do not share a book across hosts or services.

Keep the default loopback publication. Container mode binds 0.0.0.0 inside the container. Do not publish that listener to the LAN or place untrusted services on the same network. Demo access is deliberately available to any peer that can reach the listener and pass the origin checks.

Proxy mode is for experienced operators. Set an exact HTTPS origin such as `https://ledger.example.invalid` and use a dedicated authenticating reverse proxy on the same trusted host. Forward the exact Host and original browser Origin. Strip all forwarded identity headers. Reject ambiguous request framing, disable request body and URL logging, and restrict the backend listener to the proxy. The backend binds to loopback and rejects forwarded headers. Demo mode does not support proxy transport.

Browser mutations require exact Host, Origin, a single application marker and bounded JSON. Authenticated reads and writes are bound to the current viewer. Anonymous readiness returns only service and database booleans. The privacy display is intended to reduce accidental visual disclosure. It cannot protect against a compromised browser or access to an authenticated session.

## Release checks

Use the Git hygiene gate before any publication. Validate a candidate using a separately reviewed scanner and path policy. Protect CI changes with independent review. Use an additional offline secret scanner before distribution. A local scan cannot certify licensing rights, guarantee removal of every identifier or withdraw an already published commit.
