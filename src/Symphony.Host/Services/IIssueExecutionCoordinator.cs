using Symphony.Core.Models;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host.Services;

public interface IIssueExecutionCoordinator
{
    Task<bool> TryStartAsync(IssueExecutionRequest request, CancellationToken cancellationToken = default);

    bool HasPendingWorkspaceCheck(string runId, DateTimeOffset nowUtc);

    Task<bool> TryStopAsync(string issueId, CancellationToken cancellationToken = default);
}

public sealed record IssueExecutionRequest(
    string RunId,
    string AttemptId,
    string InstanceId,
    int? Attempt,
    NormalizedIssue Issue,
    WorkflowDefinition WorkflowDefinition,
    TimeSpan? WorkerLeaseTtl = null,
    Task? DispatchCommitted = null);
