### Fixes

- With the new way of working on, a workstream that was only waiting for its own job could be marked blocked and wake the Bot Chat over nothing: once it had run for four hours, after 32 jobs, when its reply ended in `[SILENT]`, when a job ended as its turn did, or after a failed job it already knew about. Marked that way, it also missed the retry that recovers a job's lost notice.
- A finished workstream could keep saying Waiting: when it did one more thing after saying it was done, or when a job it had started ended while it wrote its report. It now says Done, and cards left that way by the first cause are corrected when Hermes starts.
