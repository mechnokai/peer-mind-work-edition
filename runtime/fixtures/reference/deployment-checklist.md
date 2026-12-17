# Reference Cards

## Green Deployment Rollback Checklist

- Verify health check probes pass on green nodes before shifting traffic.
- Document explicit rollback criteria and target time before cutover.
- Keep blue node pool warm for 15 minutes during synthetic lab validation.

## Context Runtime Evaluation Notes

- Measure deterministic retrieval latency and token budget adherence on synthetic fixtures.
- Confirm historical superseded records stay out of active context windows.
