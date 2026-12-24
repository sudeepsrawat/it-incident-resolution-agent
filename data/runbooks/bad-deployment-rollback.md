# Runbook: Errors after a deployment

## Symptoms
- Error rate jumps sharply within minutes of a deployment to the affected service.
- New exception types in logs (KeyError, AttributeError, NullPointerException, config not found).
- Latency often normal - requests fail fast.

## Diagnosis
1. get_recent_deployments: find deployments to the alerting service shortly before the error spike (minutes_before_alert small).
2. get_error_summary: check first_seen of the new error signature matches the deploy time.
3. Ignore deployments to unrelated services or hours earlier unless they are dependencies.

## Remediation
- rollback_deployment(service) to the last known good version. Risk: high - requires approval.
- After rollback, verify error rate returns to baseline; open a bug for the faulty change.

## Escalation
Notify the author/team of the deployment.
