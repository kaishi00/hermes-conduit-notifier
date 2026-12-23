### Fixes

- A workstream's report longer than 2,000 characters no longer reaches the Bot Chat cut with no way to get the rest: `work_read` now says the result was cut and its full length, and `work_read` with `full` returns the whole report.
