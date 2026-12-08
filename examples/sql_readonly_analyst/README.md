# Governed Read-Only SQL Analyst (`examples/sql_readonly_analyst`)

An analytical SQL agent (`assist` profile) that inspects schema metadata (`analytics.describe_schema`) and answers revenue/operations questions via bounded read-only queries (`analytics.run_select_query`, enforcing single-statement `SELECT`/`WITH` and a 100-row ceiling).

Validate offline:

```bash
.venv/bin/agentogami check --client-root examples/sql_readonly_analyst --env dev
```
