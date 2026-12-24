# Runbook: Expired TLS certificate

## Symptoms
- "certificate verify failed: certificate has expired", "SSL handshake failed", 502 errors to a specific upstream host.
- Failures start abruptly at a specific time (the certificate's notAfter).

## Diagnosis
1. check_certificates: find certificates with status EXPIRED or negative days_remaining.
2. Match the expired domain to the host named in the SSL errors.

## Remediation
- renew_certificate(domain): renew via ACME/CA and redeploy to load balancers. Risk: medium.
- Do not disable certificate verification as a workaround.
- Longer term: automate renewal and alert 30/14/7 days before expiry.
