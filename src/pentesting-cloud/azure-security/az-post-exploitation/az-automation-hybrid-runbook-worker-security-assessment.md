# Azure Automation Hybrid Runbook Worker Security Assessment

> **Contribution status:** Draft for review. This page documents an assessment workflow and security considerations for Azure Automation extension-based Hybrid Runbook Workers. It is not a claim of a newly discovered vulnerability. Check the current HackTricks Cloud tree for overlap before submitting; maintainers decide whether the material is sufficiently novel and in scope.

## Overview

An Azure Automation Hybrid Runbook Worker executes runbooks on a machine in an Azure or Arc-connected environment. Unlike a cloud-only runbook, a Hybrid Worker can interact with resources available to its host. The effective impact therefore depends on the worker's local execution context, the machine's managed identity, credentials available to the runbook, and the permissions assigned to those identities.

This makes the worker a useful assessment point during an authorized Azure security review: determine which identity executes the job, what that identity can access, and whether runbook authors or Automation Account operators can influence execution on a sensitive worker.

## Relevant components and trust boundaries

- **Automation Account:** stores runbooks, schedules, variables, credentials, certificates, and worker-group configuration.
- **Hybrid Worker Group:** associates one or more machines with an execution group.
- **Worker host:** the Azure VM or Arc-enabled server that runs the job.
- **Execution identity:** depending on configuration, jobs can execute using the worker's default system context or a configured credential asset.
- **Managed identity:** the worker VM may have a system-assigned or user-assigned identity used to request Azure tokens.

Treat the Automation Account, the worker host, and the Azure control plane as separate trust boundaries. A permission to edit a runbook is not automatically equivalent to Azure subscription ownership, but it may become high impact when the runbook executes on a worker with powerful local or cloud permissions.

## Assessment workflow

Perform these checks only in a subscription and environment where you have explicit authorization.

### 1. Inventory Automation Accounts and worker groups

```powershell
Connect-AzAccount
Get-AzAutomationAccount

Get-AzAutomationAccount | ForEach-Object {
    $account = $_
    Get-AzAutomationHybridRunbookWorkerGroup `
        -ResourceGroupName $account.ResourceGroupName `
        -AutomationAccountName $account.AutomationAccountName |
        Select-Object @{Name='AutomationAccount';Expression={$account.AutomationAccountName}}, Name, Credential
}
```

Review whether worker groups contain production systems, domain-connected servers, or machines with access to sensitive networks.

### 2. Review runbook and schedule permissions

Identify principals that can create, modify, publish, or start runbooks, and principals that can modify worker-group membership or Automation Account credentials. Review effective RBAC at the Automation Account, resource-group, subscription, and management-group scopes.

Useful read-only Azure CLI inventory commands:

```bash
az role assignment list --scope <automation-account-resource-id> --include-inherited --all -o table
az automation runbook list --automation-account-name <automation-account> --resource-group <resource-group> -o table
az automation schedule list --automation-account-name <automation-account> --resource-group <resource-group> -o table
```

Do not assume that a role name alone describes effective access; inspect inherited assignments and custom role definitions.

### 3. Establish the worker execution context

For each worker group, document:

- Whether the worker uses the default local system context or a custom credential asset.
- Which local groups and filesystem locations the execution identity can access.
- Whether the worker has a system-assigned or user-assigned managed identity.
- Which Azure roles are assigned to that managed identity and at what scope.
- Whether secrets are exposed to runbooks through Automation variables, credentials, certificates, Key Vault, or environment configuration.

Avoid printing secret values or access tokens during assessment. Record metadata and permission scope instead.

### 4. Review managed identity permissions

For each worker managed identity, enumerate role assignments and determine whether permissions are broader than the runbook's business requirement. Pay particular attention to write permissions over role assignments, key vaults, storage accounts, virtual machines, and Automation resources.

A managed identity token is a bearer credential. Do not copy it into reports, shell history, tickets, or screenshots. If token acquisition is part of an approved validation, use a controlled test resource and avoid accessing production data.

### 5. Validate separation of duties

Check whether the same principal can both:

1. Modify or publish a runbook (or change its schedule), and
2. Configure the worker group, its credentials, or the worker host's privileged execution context.

Where this combination exists, assess whether it creates an unintended path to execute code with privileges beyond the principal's intended role. Demonstrate impact with a harmless proof, such as writing a unique marker to an approved test location, rather than dumping secrets or modifying production resources.

## Potential security impact

A compromised or over-privileged Automation Account, runbook author, or worker host may allow an attacker to execute actions within the worker's local security context. If the worker's managed identity or stored credentials have excessive permissions, the impact may extend to other Azure resources or connected on-premises systems.

The impact is configuration-dependent. Runbook modification rights alone do not prove privilege escalation; the worker's execution context and reachable permissions must be established.

## Detection and logging

Review and correlate:

- Azure Activity Log events for Automation Account, runbook, worker-group, credential, and RBAC changes.
- Automation job creation, start, stop, and completion records.
- Microsoft Entra sign-in and service-principal activity for managed identities where available.
- VM or Arc host process, PowerShell, and endpoint telemetry for unexpected runbook execution.
- Changes to runbook content, schedules, worker membership, and credential configuration.

Alert on unexpected publishers, changes to privileged runbooks, unusual job execution patterns, and role assignments granted to worker identities.

## Hardening recommendations

- Apply least-privilege RBAC separately to runbook authors, job operators, Automation Account administrators, and worker-host administrators.
- Separate development and production Automation Accounts and worker groups.
- Use dedicated worker hosts; avoid placing Hybrid Workers on domain controllers or broadly trusted administration servers unless there is a documented requirement.
- Prefer narrowly scoped managed identities over long-lived stored credentials where supported.
- Restrict managed identity permissions to the exact resources and actions required by each runbook.
- Protect runbook publishing and worker-group changes with approval, change control, and alerting.
- Keep the Hybrid Worker extension and host operating system updated.
- Restrict network access from worker hosts and monitor outbound connections.
- Store secrets in an appropriate secret-management service and avoid logging secret material.
- Periodically review Automation Account assets, role assignments, schedules, and worker-group membership.

## References

1. Microsoft Learn — Run runbooks on a Hybrid Runbook Worker: https://learn.microsoft.com/azure/automation/automation-hrw-run-runbooks
2. Microsoft Learn — Extension-based Hybrid Runbook Worker installation: https://learn.microsoft.com/azure/automation/extension-based-hybrid-runbook-worker-install
3. Microsoft Learn — Troubleshoot extension-based Hybrid Runbook Worker: https://learn.microsoft.com/azure/automation/troubleshoot/extension-based-hybrid-runbook-worker
4. HackTricks Cloud repository: https://github.com/HackTricks-wiki/hacktricks-cloud

## Suggested placement

Proposed location (confirm against the current repository tree before opening the PR):

`src/pentesting-cloud/azure-security/az-post-exploitation/`

Suggested filename:

`az-automation-hybrid-runbook-worker-security-assessment.md`

## Suggested pull request title

`azrte-balrampatra1909 - Add Azure Automation Hybrid Runbook Worker security assessment`

## Suggested pull request description

This contribution adds an assessment workflow for Azure Automation extension-based Hybrid Runbook Workers. It covers worker and runbook inventory, execution identity review, managed identity permissions, separation-of-duties risks, relevant telemetry, and hardening recommendations. The checks are intended for authorized assessments and avoid exposing secrets or modifying production resources.

Please review the proposed placement and confirm that the material does not duplicate an existing page.
