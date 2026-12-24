# Runbook: Disk full on a service host

## Symptoms
- "No space left on device" (Errno 28) in logs; failed writes/uploads.
- disk_pct at or near 100% on the host.

## Diagnosis
1. get_host_metrics(service): confirm disk_pct trend (steadily rising to 100%).
2. Look for causes: verbose/debug logging enabled, log rotation broken, temp files not cleaned.

## Remediation
- cleanup_disk(service): rotate and compress logs, delete temp files. Risk: low - can run without approval.
- Disable verbose logging feature flags that caused the growth.
- Longer term: alert at 80% disk, enforce log rotation, ship logs off-host.

## Escalation
Platform team if the volume needs resizing.
