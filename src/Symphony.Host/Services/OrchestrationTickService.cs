using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.Options;
using Symphony.Core.Abstractions;
using Symphony.Core.Configuration;
using Symphony.Core.Models;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Agent.Codex;
using Symphony.Infrastructure.Tracker.GitHub;
using Symphony.Infrastructure.Workflows;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host.Services;

public sealed partial class OrchestrationTickService
{
    private readonly IWorkflowDefinitionProvider workflowDefinitionProvider;
    private readonly IGitHubTrackerClient trackerClient;
    private readonly IOrchestrationCoordinationStore coordinationStore;
    private readonly SymphonyDbContext dbContext;
    private readonly IWorkspaceManager workspaceManager;
    private readonly IIssueExecutionCoordinator issueExecutionCoordinator;
    private readonly ManagedControlService managedControlService;
    private readonly OrchestrationOptions orchestrationOptions;
    private readonly TimeProvider timeProvider;
    private readonly bool marketplace;
    private readonly WorkspaceCleanupWorker? cleanupWorker;
    private readonly ILogger<OrchestrationTickService> logger;

    public OrchestrationTickService(
        IWorkflowDefinitionProvider workflowDefinitionProvider,
        IGitHubTrackerClient trackerClient,
        IOrchestrationCoordinationStore coordinationStore,
        SymphonyDbContext dbContext,
        IWorkspaceManager workspaceManager,
        IIssueExecutionCoordinator issueExecutionCoordinator,
        ManagedControlService managedControlService,
        IOptions<OrchestrationOptions> orchestrationOptions,
        TimeProvider timeProvider,
        ILogger<OrchestrationTickService> logger,
        IConfiguration? configuration = null,
        WorkspaceCleanupWorker? cleanupWorker = null)
    {
        this.workflowDefinitionProvider = workflowDefinitionProvider;
        this.trackerClient = trackerClient;
        this.coordinationStore = coordinationStore;
        this.dbContext = dbContext;
        this.workspaceManager = workspaceManager;
        this.issueExecutionCoordinator = issueExecutionCoordinator;
        this.managedControlService = managedControlService;
        this.orchestrationOptions = orchestrationOptions.Value;
        this.timeProvider = timeProvider;
        this.logger = logger;
        this.cleanupWorker = cleanupWorker;
        marketplace = configuration?["MarketplaceReporting:InstalledCodexPath"] is not null;
    }

    public async Task<bool> RunStartupCleanupAsync(CancellationToken cancellationToken)
    {
        var workflowDefinition = await workflowDefinitionProvider.GetCurrentAsync(cancellationToken);
        var startupLeaseDecision = await managedControlService.GetDispatchDecisionAsync(cancellationToken);
        if (!startupLeaseDecision.Allowed)
        {
            logger.LogWarning("Skipping startup cleanup: managed lease denied. Reason={DeniedReason} Epoch={Epoch}",
                startupLeaseDecision.DeniedReason, startupLeaseDecision.Epoch);
            return false;
        }

        await PersistWorkflowSnapshotAsync(workflowDefinition, cancellationToken);

        string apiKey;
        try
        {
            apiKey = WorkflowDispatchPreflightValidator.ValidateAndResolveApiKey(workflowDefinition);
        }
        catch (WorkflowLoadException ex)
        {
            logger.LogWarning(
                ex,
                "Skipping startup terminal cleanup because workflow preflight validation failed with code {Code} for {WorkflowPath}.",
                ex.Code,
                workflowDefinition.SourcePath);
            return false;
        }

        var instanceId = ResolveInstanceId();
        var hasLease = await coordinationStore.AcquireOrRenewLeaseAsync(
            ResolveLeaseName(),
            instanceId,
            ResolveLeaseTtl(),
            cancellationToken);

        if (!hasLease)
        {
            logger.LogDebug(
                "Skipping startup terminal cleanup because lease '{LeaseName}' is owned by another instance. InstanceId={InstanceId}",
                ResolveLeaseName(),
                instanceId);
            return false;
        }

        try
        {
            await RunStartupCleanupCoreAsync(workflowDefinition, apiKey, instanceId, cancellationToken);
            return true;
        }
        finally
        {
            await coordinationStore.ReleaseLeaseAsync(ResolveLeaseName(), instanceId, CancellationToken.None);
        }
    }

    public async Task<int?> RunTickAsync(CancellationToken cancellationToken)
    {
        var workflowDefinition = await workflowDefinitionProvider.GetCurrentAsync(cancellationToken);
        var tickLeaseDecision = await managedControlService.GetDispatchDecisionAsync(cancellationToken);
        if (!tickLeaseDecision.Allowed)
        {
            logger.LogWarning("Skipping tick: managed lease denied. Reason={DeniedReason} Epoch={Epoch}",
                tickLeaseDecision.DeniedReason, tickLeaseDecision.Epoch);
            return workflowDefinition.Runtime.Polling.IntervalMs;
        }

        await PersistWorkflowSnapshotAsync(workflowDefinition, cancellationToken);

        string? apiKey = null;
        WorkflowLoadException? preflightError = null;
        try
        {
            apiKey = WorkflowDispatchPreflightValidator.ValidateAndResolveApiKey(workflowDefinition);
        }
        catch (WorkflowLoadException ex)
        {
            preflightError = ex;
        }

        var instanceId = ResolveInstanceId();
        var hasLease = await coordinationStore.AcquireOrRenewLeaseAsync(
            ResolveLeaseName(),
            instanceId,
            ResolveLeaseTtl(),
            cancellationToken);

        if (!hasLease)
        {
            logger.LogDebug(
                "Skipping tick because lease '{LeaseName}' is owned by another instance. InstanceId={InstanceId}",
                ResolveLeaseName(),
                instanceId);
            return workflowDefinition.Runtime.Polling.IntervalMs;
        }

        try
        {
            await RecoverOrphanedStateAsync(instanceId, workflowDefinition, cancellationToken);
            await ReconcileRunningIssuesAsync(workflowDefinition, apiKey, preflightError, instanceId, cancellationToken);
            if (preflightError is null && !string.IsNullOrWhiteSpace(apiKey))
            {
                await RefreshTrackedIssueCacheStatesAsync(workflowDefinition, apiKey, instanceId, cancellationToken);
                // Discover worktrees whose preparation was interrupted before a record was saved.
                // Unknown directories are not deleted: repository tracker identities remain authoritative.
                if (Directory.Exists(workflowDefinition.Runtime.Workspace.WorktreesRoot) &&
                    Directory.EnumerateDirectories(workflowDefinition.Runtime.Workspace.WorktreesRoot).Any())
                {
                    await RunStartupCleanupCoreAsync(workflowDefinition, apiKey, instanceId, cancellationToken, onlyExistingWorkspaces: true);
                }
            }

            if (preflightError is not null || string.IsNullOrWhiteSpace(apiKey))
            {
                logger.LogError(
                    preflightError,
                    "Skipping dispatch for workflow {WorkflowPath} because preflight validation failed with code {Code}.",
                    workflowDefinition.SourcePath,
                    preflightError?.Code ?? "missing_tracker_api_key");
                return workflowDefinition.Runtime.Polling.IntervalMs;
            }

            if (await managedControlService.IsPausedAsync(cancellationToken))
            {
                logger.LogInformation("Managed dispatch is paused; skipping new issues and retries.");
                return workflowDefinition.Runtime.Polling.IntervalMs;
            }

            var profile = CodexAccountProfile.ForService();
            var account = profile.Selected();
            if (account is not null ? !profile.HasCredential(account.Id) :
                marketplace && string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable("OPENAI_API_KEY")))
            {
                logger.LogInformation("Waiting for a Codex account. Connect ChatGPT in the Codex settings to dispatch issues.");
                return workflowDefinition.Runtime.Polling.IntervalMs;
            }

            var leaseDecision = await managedControlService.GetDispatchDecisionAsync(cancellationToken);
            if (!leaseDecision.Allowed)
            {
                logger.LogWarning(
                    "Managed dispatch denied. Reason={DeniedReason} Epoch={Epoch}",
                    leaseDecision.DeniedReason, leaseDecision.Epoch);
                return workflowDefinition.Runtime.Polling.IntervalMs;
            }

            await DispatchCandidatesAsync(workflowDefinition, apiKey, instanceId, cancellationToken);
            return workflowDefinition.Runtime.Polling.IntervalMs;
        }
        finally
        {
            await coordinationStore.ReleaseLeaseAsync(ResolveLeaseName(), instanceId, CancellationToken.None);
        }
    }

    private string ResolveInstanceId()
    {
        if (!string.IsNullOrWhiteSpace(orchestrationOptions.InstanceId))
        {
            return orchestrationOptions.InstanceId;
        }

        return $"{Environment.MachineName}-{Environment.ProcessId}";
    }

    private string ResolveLeaseName()
    {
        return string.IsNullOrWhiteSpace(orchestrationOptions.LeaseName)
            ? "poll-dispatch"
            : orchestrationOptions.LeaseName;
    }

    private TimeSpan ResolveLeaseTtl() => TimeSpan.FromSeconds(orchestrationOptions.LeaseTtlSeconds);
}
