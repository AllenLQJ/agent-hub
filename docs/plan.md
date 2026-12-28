# Automation center delivery

1. Review the design. Develop calendar logic and status rendering independently against one base. Integrate a controller with file locking, scheduled-slot identity, bounded retries, catch-up and privacy-safe receipts.
2. Test config drift, injection, quotas, concurrency, snapshot changes, restart and no-op behavior. Run a subscription synthesis probe with fake input, plus a real read-only bridge check. No synthetic publication to user repositories.
3. Review and run full checks on the same commit. Deploy a separate user job with activation after installation, verify it and only then pause the previous automation. Keep the original manual entry and daily local backups.
