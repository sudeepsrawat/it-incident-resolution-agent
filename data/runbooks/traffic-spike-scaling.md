# Runbook: Traffic spike and CPU saturation

## Symptoms
- CPU at 95-100% on all replicas of a service; request queue depth warnings; load shedding.
- Requests per second several times above normal (campaigns, launches, bots).
- Database and dependencies healthy.

## Diagnosis
1. get_host_metrics(service): CPU and rps trends; replica count.
2. search_logs: identify the traffic source (utm campaign, user agent, bot patterns).
3. Rule out a CPU-heavy deployment (rps would be flat in that case).

## Remediation
- scale_service(service, replicas): scale out (e.g. 3 -> 9 replicas for 3x headroom). Risk: medium.
- If traffic is abusive (bots), apply rate limits at the edge instead.
- Longer term: autoscaling on CPU/rps.
