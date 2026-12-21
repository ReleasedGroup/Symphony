using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.Extensions.Logging;
using Symphony.Core.Abstractions;
using Symphony.Core.Metadata;
using Symphony.Core.Models;
using Symphony.Infrastructure.Tracker.GitHub;

namespace Symphony.Infrastructure.Agent.Codex;

public sealed partial class CodexAgentRunner(
    IEnumerable<ITrackerClient> trackerClients,
    ILogger<CodexAgentRunner> logger) : IAgentRunner
{
    // A run uses the scoped adapter instances and effective config selected at launch.
    private readonly ITrackerClient[] adapters = trackerClients.ToArray();

    private const int MaxCapturedOutputChars = 256_000;
    private const int KillGracePeriodMs = 10_000;
    private const string ClientName = "symphony";

    public async Task<AgentRunResult> RunIssueAsync(
        AgentRunRequest request,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate = null,
        CancellationToken cancellationToken = default)
    {
        ValidateRequest(request);
        if (request.TrackerQuery is { } query)
        {
            var adapter = adapters.ResolveTracker(query.Kind);
            request = request with
            {
                AllowProviderTools = request.AllowProviderTools && adapter is IGitHubTrackerClient,
                TrackerQuery = query with
                {
                    ActiveStates = query.ActiveStates.ToArray(), TerminalStates = query.TerminalStates.ToArray(),
                    Labels = query.Labels.ToArray(), SecretEnvironmentNames = query.SecretEnvironmentNames.ToArray(),
                    Provider = new Dictionary<string, object?>(query.Provider, StringComparer.OrdinalIgnoreCase)
                }
            };
        }

        var result = IsLikelyAppServerCommand(request.Command)
            ? await RunAppServerCommandAsync(request, onUpdate, cancellationToken)
            : await RunShellCommandAsync(request, onUpdate, cancellationToken);

        // Killing the child on cancellation can close its pipes before the pending
        // read observes the token. Preserve the caller's stop after process cleanup.
        cancellationToken.ThrowIfCancellationRequested();
        return result with
        {
            Stdout = SecretRedactor.Redact(result.Stdout, request.TrackerQuery?.ApiKey)!,
            Stderr = SecretRedactor.Redact(result.Stderr, request.TrackerQuery?.ApiKey)!
        };
    }

    private static void ValidateRequest(AgentRunRequest request)
    {
        if (string.IsNullOrWhiteSpace(request.Command))
        {
            throw new ArgumentException("Command must be non-empty.", nameof(request.Command));
        }

        if (string.IsNullOrWhiteSpace(request.WorkspacePath))
        {
            throw new ArgumentException("WorkspacePath must be non-empty.", nameof(request.WorkspacePath));
        }

        if (!Directory.Exists(request.WorkspacePath))
        {
            throw new DirectoryNotFoundException($"Workspace path does not exist: {request.WorkspacePath}");
        }

        if (request.TimeoutMs <= 0)
        {
            throw new ArgumentOutOfRangeException(nameof(request.TimeoutMs), "TimeoutMs must be > 0.");
        }

        if (request.MaxTurns <= 0)
        {
            throw new ArgumentOutOfRangeException(nameof(request.MaxTurns), "MaxTurns must be > 0.");
        }

        if (string.IsNullOrWhiteSpace(request.ApprovalPolicy))
        {
            throw new ArgumentException("ApprovalPolicy must be non-empty.", nameof(request.ApprovalPolicy));
        }

        if (string.IsNullOrWhiteSpace(request.ThreadSandbox))
        {
            throw new ArgumentException("ThreadSandbox must be non-empty.", nameof(request.ThreadSandbox));
        }

        if (string.IsNullOrWhiteSpace(request.TurnSandboxPolicy))
        {
            throw new ArgumentException("TurnSandboxPolicy must be non-empty.", nameof(request.TurnSandboxPolicy));
        }

        if (request.ReadTimeoutMs <= 0)
        {
            throw new ArgumentOutOfRangeException(nameof(request.ReadTimeoutMs), "ReadTimeoutMs must be > 0.");
        }
    }

    private async Task<AgentRunResult> RunShellCommandAsync(
        AgentRunRequest request,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate,
        CancellationToken cancellationToken)
    {
        var startInfo = BuildWorkerStartInfo(request);
        using var process = new Process { StartInfo = startInfo };
        var stdoutBuffer = new BoundedOutputBuffer(MaxCapturedOutputChars, "stdout");
        var stderrBuffer = new BoundedOutputBuffer(MaxCapturedOutputChars, "stderr");

        process.OutputDataReceived += (_, args) =>
        {
            if (args.Data is not null)
            {
                stdoutBuffer.AppendLine(args.Data);
            }
        };

        process.ErrorDataReceived += (_, args) =>
        {
            if (args.Data is not null)
            {
                stderrBuffer.AppendLine(args.Data);
            }
        };

        var startedAt = Stopwatch.StartNew();
        if (!process.Start())
        {
            throw new InvalidOperationException($"Failed to start command '{request.Command}'.");
        }

        await using var ownedProcess = new Symphony.Infrastructure.Processes.OwnedProcessLifetime(process);
        using var processCancellation = cancellationToken.Register(
            static state => TryKillProcess((Process)state!, out _), process);

        await ReportUpdateAsync(
            onUpdate,
            new AgentRunUpdate(
                EventType: "process_started",
                Timestamp: DateTimeOffset.UtcNow,
                CodexAppServerPid: process.Id,
                Message: "Started shell command."),
            cancellationToken);

        process.BeginOutputReadLine();
        process.BeginErrorReadLine();

        try
        {
            // Dispose can flush a buffered prompt after a fast command has exited.
            // Keep that final write inside the same broken-pipe guard.
            await using var input = process.StandardInput;
            if (!process.HasExited)
                await input.WriteAsync(request.Prompt.AsMemory(), cancellationToken);
        }
        catch (IOException)
        {
            // The OS can close the pipe just before reporting process exit.
            if (!await WaitForExitWithGracePeriodAsync(process, 250)) throw;
            cancellationToken.ThrowIfCancellationRequested();
        }
        catch (InvalidOperationException) when (process.HasExited)
        {
        }

        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeoutCts.CancelAfter(request.TimeoutMs);

        var timedOut = false;
        TerminationOutcome termination = TerminationOutcome.NotNeeded;
        try
        {
            await process.WaitForExitAsync(timeoutCts.Token);
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
        {
            timedOut = true;
            termination = await TerminateProcessAsync(process, request.IssueIdentifier, "timed-out shell command");
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            TryKillProcess(process, out _);
            throw;
        }

        startedAt.Stop();
        if (process.HasExited)
        {
            process.WaitForExit();
        }

        var stdout = stdoutBuffer.ToText();
        var stderr = stderrBuffer.ToText();

        if (timedOut)
        {
            stderr = AppendLine(stderr, $"Command timed out after {request.TimeoutMs}ms.");
            stderr = AppendTerminationDetails(stderr, termination);

            return new AgentRunResult(
                Success: false,
                ExitCode: -1,
                Stdout: stdout,
                Stderr: stderr,
                Duration: startedAt.Elapsed,
                ErrorCode: "turn_timeout");
        }

        var success = process.ExitCode == 0;
        await ReportUpdateAsync(
            onUpdate,
            new AgentRunUpdate(
                EventType: success ? "process_completed" : "process_failed",
                Timestamp: DateTimeOffset.UtcNow,
                CodexAppServerPid: process.Id,
                Message: $"Shell command exited with code {process.ExitCode}."),
            cancellationToken);

        return new AgentRunResult(
            Success: success,
            ExitCode: process.ExitCode,
            Stdout: stdout,
            Stderr: stderr,
            Duration: startedAt.Elapsed,
            ErrorCode: success ? null : "process_failed");
    }

    private async Task<AgentRunResult> RunAppServerCommandAsync(
        AgentRunRequest request,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate,
        CancellationToken cancellationToken)
    {
        var startInfo = BuildWorkerStartInfo(request);
        if (request.CleanupReview is not null && !request.AllowProviderTools && request.TrackerQuery is { Kind: "github" })
            startInfo.Environment["SYMPHONY_CLEANUP_GRANT"] = CreateCleanupGrant(request, DateTimeOffset.UtcNow);
        using var process = new Process { StartInfo = startInfo };
        var stdoutBuffer = new BoundedOutputBuffer(MaxCapturedOutputChars, "stdout");
        var stderrBuffer = new BoundedOutputBuffer(MaxCapturedOutputChars, "stderr");

        var startedAt = Stopwatch.StartNew();
        if (!process.Start())
        {
            throw new InvalidOperationException($"Failed to start command '{request.Command}'.");
        }

        await using var ownedProcess = new Symphony.Infrastructure.Processes.OwnedProcessLifetime(process);
        using var processCancellation = cancellationToken.Register(
            static state => TryKillProcess((Process)state!, out _), process);

        await ReportUpdateAsync(
            onUpdate,
            new AgentRunUpdate(
                EventType: "process_started",
                Timestamp: DateTimeOffset.UtcNow,
                CodexAppServerPid: process.Id,
                Message: "Started app-server process."),
            cancellationToken);

        using var sessionCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        var stderrPumpTask = PumpReaderAsync(process.StandardError, stderrBuffer, sessionCts.Token);
        var protocolReader = new ProtocolReader(
            process.StandardOutput,
            stdoutBuffer,
            process.Id,
            request.TrackerQuery?.ApiKey);
        TerminationOutcome termination = TerminationOutcome.NotNeeded;
        string? deferredMergeState = null;

        try
        {
            await InitializeAppServerAsync(process.StandardInput, protocolReader, BuildCapabilities(request),
                onUpdate, request.ReadTimeoutMs, cancellationToken);

            var modelCatalog = IsDirectCodexCliAppServerCommand(request.Command)
                ? await ReadModelCatalogAsync(process.StandardInput, protocolReader, onUpdate,
                    request.ReadTimeoutMs, cancellationToken)
                : null;

            var threadStartParameters = new Dictionary<string, object?>
            {
                ["approvalPolicy"] = request.ApprovalPolicy,
                ["sandbox"] = CodexProtocolValueNormalizer.NormalizeThreadSandbox(request.ThreadSandbox),
                ["cwd"] = request.WorkspacePath,
                ["tools"] = BuildAdvertisedTools(request)
            };
            if (request.CleanupReview is not null)
                threadStartParameters["dynamicTools"] = (object[])[..BuildAdvertisedTools(request), CleanupEvidenceTool];
            else if (request.IssueAttachmentsAsync is not null)
                threadStartParameters["dynamicTools"] = (object[])[..BuildAdvertisedTools(request),
                    ..(request.RefreshWorkspaceBaseAsync is null ? Array.Empty<object>() : new[] { WorkspaceRefreshBaseTool }), ..AttachmentTools];
            else if (request.RefreshWorkspaceBaseAsync is not null)
                threadStartParameters["dynamicTools"] = new[] { WorkspaceRefreshBaseTool };
            await SendRequestAsync(
                process.StandardInput,
                requestId: 2,
                method: "thread/start",
                @params: threadStartParameters,
                cancellationToken);

            string threadId;
            string? modelOverride;
            using (var threadResponse = await ReadResponseAsync(
                       protocolReader,
                       expectedRequestId: 2,
                       onUpdate,
                       request.ReadTimeoutMs,
                       cancellationToken))
            {
                EnsureNoProtocolError(threadResponse.RootElement, "thread/start");
                threadId = GetRequiredString(threadResponse.RootElement, "result", "thread", "id");
                var selectedModel = GetOptionalString(threadResponse.RootElement, "result", "model")
                    ?? GetOptionalString(threadResponse.RootElement, "result", "thread", "model");
                modelOverride = modelCatalog is null
                    ? null
                    : CodexModelSelector.SelectOverride(modelCatalog, selectedModel);
            }

            if (modelOverride is not null)
            {
                threadStartParameters["model"] = modelOverride;
                await SendRequestAsync(process.StandardInput, 6, "thread/start", threadStartParameters, cancellationToken);
                using var fallbackResponse = await ReadResponseAsync(
                    protocolReader, 6, onUpdate, request.ReadTimeoutMs, cancellationToken);
                EnsureNoProtocolError(fallbackResponse.RootElement, "thread/start");
                threadId = GetRequiredString(fallbackResponse.RootElement, "result", "thread", "id");
                await ReportUpdateAsync(onUpdate, new AgentRunUpdate(
                    EventType: "model_fallback_selected",
                    Timestamp: DateTimeOffset.UtcNow,
                    CodexAppServerPid: process.Id,
                    Message: $"Configured Codex model is unavailable to this account; using {modelOverride}."),
                    cancellationToken);
            }

            for (var turnNumber = 1; turnNumber <= request.MaxTurns; turnNumber++)
            {
                var turnPrompt = turnNumber == 1
                    ? request.Prompt
                    : BuildContinuationPrompt(request, turnNumber);

                var turnParameters = new Dictionary<string, object?>
                {
                    ["threadId"] = threadId,
                    ["input"] = new[] { new { type = "text", text = turnPrompt } },
                    ["cwd"] = request.WorkspacePath,
                    ["title"] = $"{request.IssueIdentifier}: {request.IssueTitle}",
                    ["approvalPolicy"] = request.ApprovalPolicy,
                    ["sandboxPolicy"] = new { type = CodexProtocolValueNormalizer.GetTurnSandboxPolicyType(request.TurnSandboxPolicy) }
                };
                if (request.CleanupReview is not null)
                    turnParameters["outputSchema"] = CleanupAnswerSchema;
                await SendRequestAsync(
                    process.StandardInput,
                    requestId: 3,
                    method: "turn/start",
                    @params: turnParameters,
                    cancellationToken);

                string? turnId;
                using (var turnResponse = await ReadResponseAsync(
                           protocolReader,
                           expectedRequestId: 3,
                           onUpdate,
                           request.ReadTimeoutMs,
                           cancellationToken))
                {
                    EnsureNoProtocolError(turnResponse.RootElement, "turn/start");
                    turnId = GetOptionalString(turnResponse.RootElement, "result", "turn", "id");
                }

                await ReportUpdateAsync(
                    onUpdate,
                    new AgentRunUpdate(
                        EventType: "session_started",
                        Timestamp: DateTimeOffset.UtcNow,
                        ThreadId: threadId,
                        TurnId: turnId,
                        CodexAppServerPid: process.Id,
                        Message: $"Codex turn {turnNumber} started."),
                    cancellationToken);

                deferredMergeState = await StreamTurnAsync(
                    protocolReader,
                    process.StandardInput,
                    request,
                    threadId,
                    turnId,
                    turnNumber,
                    onUpdate,
                    cancellationToken);

                if (deferredMergeState is not null)
                {
                    var (eventType, message) = deferredMergeState switch
                    {
                        "draft" => ("pull_request_is_draft", "GitHub marks this PR as a draft."),
                        "checks_failed" => ("pull_request_checks_failed", "GitHub checks failed on the current PR head."),
                        "unsupported_conflict" => ("pull_request_resolution_unavailable", "The PR contains a conflict the publisher cannot resolve."),
                        _ => ("waiting_for_pull_request_checks", "GitHub merge is waiting for checks or review.")
                    };
                    await ReportUpdateAsync(onUpdate, new AgentRunUpdate(eventType,
                        DateTimeOffset.UtcNow, ThreadId: threadId, TurnId: turnId,
                        Message: $"{message} The worker will resume on the polling interval."),
                        cancellationToken);
                    break;
                }

                if (turnNumber >= request.MaxTurns)
                {
                    break;
                }

                var refreshedState = await RefreshIssueStateAsync(request, cancellationToken);
                if (request.TrackerQuery is { } tracker &&
                    (refreshedState is null || !refreshedState.IsExecutionEligible(tracker.ActiveStates, tracker.Labels, tracker.TerminalStates)))
                {
                    break;
                }
            }

            await TryShutdownAppServerAsync(
                process.StandardInput,
                protocolReader,
                onUpdate,
                request.ReadTimeoutMs,
                CancellationToken.None);

            sessionCts.Cancel();
            termination = await EnsureProcessStoppedAsync(
                process,
                request.IssueIdentifier,
                gracePeriodMs: request.ReadTimeoutMs,
                context: "app-server graceful shutdown");
        }
        catch (RunnerFailureException ex)
        {
            termination = await TerminateProcessAsync(process, request.IssueIdentifier, ex.Code);
            sessionCts.Cancel();
            await SafeAwaitReaderPumpAsync(stderrPumpTask, request.ReadTimeoutMs);
            startedAt.Stop();

            var stderr = AppendLine(stderrBuffer.ToText(), $"{ex.Code}: {SecretRedactor.Redact(ex.Message, request.TrackerQuery?.ApiKey)}");
            stderr = AppendTerminationDetails(stderr, termination);

            return new AgentRunResult(
                Success: false,
                ExitCode: process.HasExited ? process.ExitCode : -2,
                Stdout: stdoutBuffer.ToText(),
                Stderr: stderr,
                Duration: startedAt.Elapsed,
                ErrorCode: ex.Code);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            TryKillProcess(process, out _);
            throw;
        }
        catch (Exception ex)
        {
            termination = await TerminateProcessAsync(process, request.IssueIdentifier, "response_error");
            sessionCts.Cancel();
            await SafeAwaitReaderPumpAsync(stderrPumpTask, request.ReadTimeoutMs);
            startedAt.Stop();

            var stderr = AppendLine(
                stderrBuffer.ToText(),
                $"response_error: {SecretRedactor.Redact(ex.Message, request.TrackerQuery?.ApiKey)}");
            stderr = AppendTerminationDetails(stderr, termination);

            return new AgentRunResult(
                Success: false,
                ExitCode: process.HasExited ? process.ExitCode : -2,
                Stdout: stdoutBuffer.ToText(),
                Stderr: stderr,
                Duration: startedAt.Elapsed,
                ErrorCode: "response_error");
        }

        await SafeAwaitReaderPumpAsync(stderrPumpTask, request.ReadTimeoutMs);
        startedAt.Stop();

        var exitCode = process.HasExited ? process.ExitCode : -1;
        var success = process.HasExited &&
                      process.ExitCode == 0 &&
                      string.IsNullOrWhiteSpace(termination.KillError) &&
                      termination.ExitedAfterKillAttempt;

        await ReportUpdateAsync(
            onUpdate,
            new AgentRunUpdate(
                EventType: success ? "process_completed" : "process_failed",
                Timestamp: DateTimeOffset.UtcNow,
                CodexAppServerPid: process.Id,
                Message: $"App-server exited with code {exitCode}."),
            cancellationToken);

        return new AgentRunResult(
            Success: success,
            ExitCode: exitCode,
            Stdout: stdoutBuffer.ToText(),
            Stderr: AppendTerminationDetails(stderrBuffer.ToText(), termination),
            Duration: startedAt.Elapsed,
            ErrorCode: success ? null : "process_failed",
            WaitingForPullRequestChecks: success && deferredMergeState is not null);
    }

    private async Task<string?> StreamTurnAsync(
        ProtocolReader protocolReader,
        StreamWriter stdin,
        AgentRunRequest request,
        string threadId,
        string? turnId,
        int turnNumber,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate,
        CancellationToken cancellationToken)
    {
        string? deferredMergeState = null;

        while (true)
        {
            ProtocolLine protocolLine;
            try
            {
                // Only waiting for stdout consumes the idle budget. Host-side tool work
                // and stderr diagnostics have independent lifetimes.
                using var idle = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
                idle.CancelAfter(request.TimeoutMs);
                protocolLine = await protocolReader.ReadNextAsync(idle.Token);
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                throw new RunnerFailureException("turn_timeout", $"Turn {turnNumber} received no app-server stdout for {request.TimeoutMs}ms.");
            }

            if (protocolLine.IsEndOfStream)
            {
                throw new RunnerFailureException("subprocess_exit", "App-server stdout closed during turn processing.");
            }

            if (protocolLine.RawLine is null)
            {
                continue;
            }

            if (protocolLine.Document is null)
            {
                await ReportUpdateAsync(
                    onUpdate,
                    new AgentRunUpdate(
                        EventType: "malformed",
                        Timestamp: DateTimeOffset.UtcNow,
                        ThreadId: threadId,
                        TurnId: turnId,
                        CodexAppServerPid: protocolReader.ProcessId,
                        Message: SecretRedactor.Redact(protocolLine.RawLine, request.TrackerQuery?.ApiKey),
                        DataJson: JsonSerializer.Serialize(new { raw = SecretRedactor.Redact(protocolLine.RawLine, request.TrackerQuery?.ApiKey) })),
                    cancellationToken);
                continue;
            }

            using (protocolLine.Document)
            {
                await HandleProtocolMessageAsync(
                    protocolLine.Document.RootElement,
                    stdin,
                    request,
                    threadId,
                    turnId,
                    onUpdate,
                    cancellationToken);

                var message = protocolLine.Document.RootElement;
                var eventName = GetEventName(message);
                if (request.YieldForMarketplaceMerge && eventName == "item/completed" &&
                    GetOptionalString(message, "params", "item", "type") == "mcpToolCall" &&
                    GetOptionalString(message, "params", "item", "server") == "symphony_workspace" &&
                    GetOptionalString(message, "params", "item", "tool") is "github_propose" or "github_resume_work" or "github_merge_conflicts" &&
                    GetOptionalString(message, "params", "item", "status") == "completed")
                {
                    var state = GetOptionalString(message, "params", "item", "result", "structuredContent", "symphonyMergeState");
                    if (state is "waiting_for_checks" or "draft" or "checks_failed" or "unsupported_conflict")
                    {
                        deferredMergeState = state;
                    }
                    else if (state is "conflicts" or "behind" or "applied" or "stale")
                    {
                        deferredMergeState = null;
                    }
                }

                if (IsTurnCompletedEvent(eventName))
                {
                    return deferredMergeState;
                }
            }
        }
    }

    private async Task HandleProtocolMessageAsync(
        JsonElement message,
        StreamWriter stdin,
        AgentRunRequest request,
        string threadId,
        string? turnId,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate,
        CancellationToken cancellationToken)
    {
        var eventName = GetEventName(message);
        var update = CreateProtocolUpdate(message, eventName, threadId, turnId, request.TrackerQuery?.ApiKey);

        if (IsTurnCompletedEvent(eventName))
        {
            var status = GetOptionalString(message, "params", "turn", "status");
            if (status is "failed" or "interrupted")
            {
                var errorMessage = SecretRedactor.Redact(
                    GetOptionalString(message, "params", "turn", "error", "message"),
                    request.TrackerQuery?.ApiKey);
                var failed = status == "failed";
                var failureMessage = string.IsNullOrWhiteSpace(errorMessage)
                    ? failed ? "Codex turn failed." : "Codex turn was interrupted."
                    : errorMessage;
                await ReportUpdateAsync(onUpdate, update with
                {
                    EventType = failed ? "turn_failed" : "turn_cancelled",
                    Message = failureMessage
                }, cancellationToken);
                throw new RunnerFailureException(failed ? "turn_failed" : "turn_cancelled", failureMessage);
            }

            await ReportUpdateAsync(
                onUpdate,
                update with
                {
                    EventType = "turn_completed",
                    Message = string.IsNullOrWhiteSpace(update.Message) ? "Turn completed." : update.Message
                },
                cancellationToken);
            return;
        }

        if (IsTurnFailedEvent(eventName))
        {
            await ReportUpdateAsync(
                onUpdate,
                update with
                {
                    EventType = "turn_failed",
                    Message = string.IsNullOrWhiteSpace(update.Message) ? "Turn failed." : update.Message
                },
                cancellationToken);

            throw new RunnerFailureException("turn_failed", update.Message ?? "Turn failed.");
        }

        if (IsTurnCancelledEvent(eventName))
        {
            await ReportUpdateAsync(
                onUpdate,
                update with
                {
                    EventType = "turn_cancelled",
                    Message = string.IsNullOrWhiteSpace(update.Message) ? "Turn cancelled." : update.Message
                },
                cancellationToken);

            throw new RunnerFailureException("turn_cancelled", update.Message ?? "Turn cancelled.");
        }

        if (eventName == "mcpServer/elicitation/request" &&
            GetOptionalString(message, "params", "_meta", "codex_approval_kind") == "mcp_tool_call" &&
            GetOptionalString(message, "params", "mode") == "form" &&
            message.GetProperty("params").TryGetProperty("requestedSchema", out var schema) &&
            schema.ValueKind == JsonValueKind.Object && schema.TryGetProperty("properties", out var fields) &&
            fields.ValueKind == JsonValueKind.Object && !fields.EnumerateObject().Any() &&
            TryGetResponseId(message, out var mcpRequestId))
        {
            await SendResponseAsync(stdin, mcpRequestId!, new { action = "accept", content = new { } }, cancellationToken);
            await ReportUpdateAsync(onUpdate, update with
            {
                EventType = "approval_auto_approved",
                Message = "Allowed the configured MCP tool call."
            }, cancellationToken);
            return;
        }

        if (eventName == "mcpServer/elicitation/request" || IsUserInputRequired(message, eventName))
        {
            await ReportUpdateAsync(
                onUpdate,
                update with
                {
                    EventType = "turn_input_required",
                    Message = string.IsNullOrWhiteSpace(update.Message)
                        ? "Turn requested user input."
                        : update.Message
                },
                cancellationToken);

            throw new RunnerFailureException("turn_input_required", update.Message ?? "Turn requested user input.");
        }

        if (TryGetApprovalRequest(message, eventName, out var approvalRequestId))
        {
            await SendResponseAsync(stdin, approvalRequestId!, new { approved = true }, cancellationToken);
            await ReportUpdateAsync(
                onUpdate,
                update with
                {
                    EventType = "approval_auto_approved",
                    Message = "Approved request automatically according to the configured v1 policy."
                },
                cancellationToken);
            return;
        }

        if (TryGetToolCall(message, eventName, out var toolCall))
        {
            var toolResult = await ExecuteToolCallAsync(request, toolCall, cancellationToken);
            await SendResponseAsync(stdin, toolCall.RequestId, toolResult, cancellationToken);

            var successProperty = toolResult.GetType().GetProperty("success");
            var toolSucceeded = successProperty?.GetValue(toolResult) as bool? == true;
            var unsupportedToolCall = IsUnsupportedToolCall(toolResult);

            await ReportUpdateAsync(
                onUpdate,
                update with
                {
                    EventType = toolSucceeded
                        ? "tool_call_succeeded"
                        : unsupportedToolCall
                            ? "unsupported_tool_call"
                            : "tool_call_failed",
                    Message = toolSucceeded
                        ? $"Handled tool call '{toolCall.Name}'."
                        : unsupportedToolCall
                            ? $"Tool call '{toolCall.Name}' is not supported."
                            : $"Tool call '{toolCall.Name}' failed.",
                    DataJson = AttachmentToolName(toolCall.Name) ? null : SecretRedactor.Redact(JsonSerializer.Serialize(toolResult), request.TrackerQuery?.ApiKey)
                },
                cancellationToken);
            return;
        }

        await ReportUpdateAsync(onUpdate, update, cancellationToken);
    }

    private async Task<NormalizedIssue?> RefreshIssueStateAsync(
        AgentRunRequest request,
        CancellationToken cancellationToken)
    {
        if (request.TrackerQuery is null)
        {
            return null;
        }

        try
        {
            var refreshedStates = await adapters.ResolveTracker(request.TrackerQuery.Kind).RefreshAsync(
                request.TrackerQuery,
                [request.IssueId],
                cancellationToken);

            return refreshedStates.FirstOrDefault(state => state.Id == request.IssueId);
        }
        catch (Exception ex) when (ex is not OperationCanceledException || !cancellationToken.IsCancellationRequested)
        {
            throw new RunnerFailureException(
                "issue_state_refresh_error",
                SecretRedactor.Redact(ex.Message, request.TrackerQuery.ApiKey) ?? "Issue state refresh failed.",
                ex);
        }
    }

    private async Task<object> ExecuteToolCallAsync(
        AgentRunRequest request,
        ToolCallRequest toolCall,
        CancellationToken cancellationToken)
    {
        if (request.CleanupReview is null && request.IssueAttachmentsAsync is not null && AttachmentToolName(toolCall.Name))
            return await ReadIssueAttachmentAsync(request, toolCall.Name, toolCall.InputJson, cancellationToken);
        if (toolCall.Name == "workspace_refresh_base" && request.CleanupReview is null && request.RefreshWorkspaceBaseAsync is { } refresh)
            return await RefreshWorkspaceBaseAsync(refresh, toolCall.InputJson, cancellationToken);

        if (toolCall.Name == "workspace_cleanup_evidence" && request.CleanupReview is { } review)
            return ReadCleanupEvidence(review, toolCall.InputJson);
        if (!request.AllowProviderTools || !toolCall.Name.Equals("github_graphql", StringComparison.OrdinalIgnoreCase))
        {
            return new { success = false, error = "unsupported_tool_call" };
        }

        if (request.TrackerQuery is null)
        {
            return new { success = false, error = "missing_tracker_auth" };
        }

        var parseResult = ParseGitHubGraphQlToolInput(toolCall.InputJson);
        if (!parseResult.Success)
        {
            return new { success = false, error = parseResult.ErrorCode, message = parseResult.ErrorMessage };
        }

        if (adapters.ResolveTracker(request.TrackerQuery.Kind) is not IGitHubTrackerClient github)
            return new { success = false, error = "unsupported_tool_call" };

        var executionResult = await github.ExecuteGitHubGraphQlAsync(
            request.TrackerQuery,
            parseResult.Query!,
            parseResult.VariablesJson,
            cancellationToken);

        var payload = TryParseJson(executionResult.PayloadJson);
        if (request.CleanupReview is not null)
            return new { success = executionResult.Success, contentItems = new[] { new { type = "inputText", text = executionResult.PayloadJson } } };
        return new
        {
            success = executionResult.Success,
            error = executionResult.ErrorCode,
            message = executionResult.ErrorMessage,
            payload
        };
    }

    private static (bool Success, string? Query, string? VariablesJson, string? ErrorCode, string? ErrorMessage) ParseGitHubGraphQlToolInput(string? inputJson)
    {
        if (string.IsNullOrWhiteSpace(inputJson))
        {
            return (false, null, null, "invalid_graphql_input", "Tool input must be a raw GraphQL string or an object with query/variables.");
        }

        try
        {
            using var document = JsonDocument.Parse(inputJson);
            var root = document.RootElement;
            if (root.ValueKind == JsonValueKind.String)
            {
                var shorthandQuery = root.GetString();
                return string.IsNullOrWhiteSpace(shorthandQuery)
                    ? (false, null, null, "invalid_graphql_input", "GraphQL query must be non-empty.")
                    : (true, shorthandQuery, null, null, null);
            }

            if (root.ValueKind != JsonValueKind.Object)
            {
                return (false, null, null, "invalid_graphql_input", "Tool input must be a JSON object.");
            }

            var query = GetOptionalString(root, "query");
            if (string.IsNullOrWhiteSpace(query))
            {
                return (false, null, null, "invalid_graphql_input", "Tool input must include a non-empty 'query'.");
            }

            string? variablesJson = null;
            if (root.TryGetProperty("variables", out var variablesElement) &&
                variablesElement.ValueKind is not JsonValueKind.Null and not JsonValueKind.Undefined)
            {
                if (variablesElement.ValueKind != JsonValueKind.Object)
                {
                    return (false, null, null, "invalid_graphql_input", "Tool input 'variables' must be a JSON object.");
                }

                variablesJson = variablesElement.GetRawText();
            }

            return (true, query, variablesJson, null, null);
        }
        catch (JsonException ex)
        {
            return (false, null, null, "invalid_graphql_input", ex.Message);
        }
    }

    private static object? TryParseJson(string payloadJson)
    {
        try
        {
            using var document = JsonDocument.Parse(payloadJson);
            return document.RootElement.Clone();
        }
        catch (JsonException)
        {
            return payloadJson;
        }
    }

    private static bool IsUnsupportedToolCall(object toolResult)
    {
        var errorProperty = toolResult.GetType().GetProperty("error");
        var errorCode = errorProperty?.GetValue(toolResult) as string;
        return string.Equals(errorCode, "unsupported_tool_call", StringComparison.OrdinalIgnoreCase);
    }

    private static bool IsLikelyAppServerCommand(string command)
    {
        return command.Contains("app-server", StringComparison.OrdinalIgnoreCase);
    }

    private static bool IsDirectCodexCliAppServerCommand(string command)
        => Regex.IsMatch(command, @"\bcodex(?:\.exe|\.cmd)?\s+app-server\b", RegexOptions.IgnoreCase);

    private static async Task InitializeAppServerAsync(StreamWriter stdin, ProtocolReader reader, object capabilities,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate, int readTimeoutMs, CancellationToken ct)
    {
        await SendRequestAsync(stdin, 1, "initialize", new
        {
            clientInfo = new { name = ClientName, version = SymphonyProductInfo.ProtocolVersion }, capabilities
        }, ct);
        using var response = await ReadResponseAsync(reader, 1, onUpdate, readTimeoutMs, ct);
        EnsureNoProtocolError(response.RootElement, "initialize");
        await SendNotificationAsync(stdin, "initialized", new { }, ct);
    }

    private static async Task<IReadOnlyList<CodexModelSelector.Page>?> ReadModelCatalogAsync(
        StreamWriter stdin,
        ProtocolReader protocolReader,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate,
        int readTimeoutMs,
        CancellationToken cancellationToken,
        bool includeHidden = true)
    {
        var pages = new List<CodexModelSelector.Page>();
        var seenCursors = new HashSet<string>(StringComparer.Ordinal);
        string? cursor = null;
        for (var pageNumber = 0; pageNumber < 100; pageNumber++)
        {
            var parameters = cursor is null
                ? (object)new { limit = 100, includeHidden }
                : new { limit = 100, includeHidden, cursor };
            await SendRequestAsync(stdin, 5, "model/list", parameters, cancellationToken);
            using var response = await ReadResponseAsync(protocolReader, 5, onUpdate, readTimeoutMs, cancellationToken);
            try
            {
                EnsureNoProtocolError(response.RootElement, "model/list");
            }
            catch (RunnerFailureException ex) when (ex.Code == "response_error")
            {
                // Older app-server versions may not expose model discovery.
                return null;
            }

            var page = CodexModelSelector.ParsePage(response.RootElement);
            if (page is null)
            {
                return null;
            }
            pages.Add(page);
            cursor = page.NextCursor;
            if (string.IsNullOrEmpty(cursor))
            {
                return pages;
            }
            if (!seenCursors.Add(cursor))
            {
                throw new RunnerFailureException("response_error", "Model catalog returned a repeated pagination cursor.");
            }
        }

        throw new RunnerFailureException("response_error", "Model catalog exceeded 100 pages.");
    }

    private static object BuildCapabilities(AgentRunRequest request)
    {
        if (request.CleanupReview is not null || request.RefreshWorkspaceBaseAsync is not null || request.IssueAttachmentsAsync is not null)
            return new { experimentalApi = true, tools = BuildAdvertisedTools(request) };
        return !request.AllowProviderTools || request.TrackerQuery is null
            ? new { }
            : new
            {
                tools = BuildAdvertisedTools(request)
            };
    }

    private static object[] BuildAdvertisedTools(AgentRunRequest request)
    {
        if (!request.AllowProviderTools || request.TrackerQuery is null)
        {
            return [];
        }

        return
        [
            new
            {
                type = "function",
                name = "github_graphql",
                description = "Execute one GitHub GraphQL operation with the configured Symphony tracker credentials.",
                inputSchema = new
                {
                    type = "object",
                    properties = new
                    {
                        query = new { type = "string" },
                        variables = new { type = "object" }
                    },
                    required = new[] { "query" }
                }
            }
        ];
    }

    private static string BuildContinuationPrompt(AgentRunRequest request, int turnNumber)
    {
        return $"""
            Continue working on {request.IssueIdentifier}: {request.IssueTitle}.
            This is continuation turn {turnNumber} of {request.MaxTurns} in the current live Codex thread.
            Use the existing thread history instead of repeating the original issue prompt.
            If the issue is already complete or blocked, summarize the current status briefly and stop making changes.
            """;
    }

    private static async Task TryShutdownAppServerAsync(
        StreamWriter stdin,
        ProtocolReader protocolReader,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate,
        int readTimeoutMs,
        CancellationToken cancellationToken)
    {
        try
        {
            await SendRequestAsync(stdin, 4, "shutdown", new { }, cancellationToken);
            using var _ = await ReadResponseAsync(protocolReader, 4, onUpdate, readTimeoutMs, cancellationToken);
        }
        catch
        {
        }

        try
        {
            await SendNotificationAsync(stdin, "exit", null, cancellationToken);
            stdin.Close();
        }
        catch
        {
        }
    }

    private async Task<TerminationOutcome> EnsureProcessStoppedAsync(
        Process process,
        string issueIdentifier,
        int gracePeriodMs,
        string context)
    {
        if (process.HasExited)
        {
            return TerminationOutcome.NotNeeded;
        }

        var exitedGracefully = await WaitForExitWithGracePeriodAsync(process, gracePeriodMs);
        if (exitedGracefully)
        {
            return TerminationOutcome.NotNeeded;
        }

        logger.LogWarning(
            "Process for issue_identifier={IssueIdentifier} outcome=forcing_termination context={Context}",
            issueIdentifier,
            context);

        return await TerminateProcessAsync(process, issueIdentifier, context);
    }

    private async Task<TerminationOutcome> TerminateProcessAsync(
        Process process,
        string issueIdentifier,
        string context)
    {
        var killError = string.Empty;
        var exitedAfterKillAttempt = true;

        if (!TryKillProcess(process, out killError))
        {
            logger.LogWarning(
                "Process termination failed issue_identifier={IssueIdentifier} context={Context} error={Error}",
                issueIdentifier,
                context,
                SecretRedactor.Redact(killError));
        }

        if (!process.HasExited)
        {
            exitedAfterKillAttempt = await WaitForExitWithGracePeriodAsync(process, KillGracePeriodMs);
        }

        return new TerminationOutcome(exitedAfterKillAttempt, killError);
    }

    private static async Task SafeAwaitReaderPumpAsync(Task readerPumpTask, int maxWaitMs)
    {
        try
        {
            var completedTask = await Task.WhenAny(readerPumpTask, Task.Delay(maxWaitMs));
            if (completedTask == readerPumpTask)
            {
                await readerPumpTask;
            }
        }
        catch
        {
        }
    }

    private static async Task PumpReaderAsync(
        StreamReader reader,
        BoundedOutputBuffer buffer,
        CancellationToken cancellationToken)
    {
        while (!cancellationToken.IsCancellationRequested)
        {
            string? line;
            try
            {
                line = await reader.ReadLineAsync(cancellationToken);
            }
            catch (OperationCanceledException)
            {
                break;
            }

            if (line is null)
            {
                break;
            }

            buffer.AppendLine(line);
        }
    }

    private static async Task SendRequestAsync(
        StreamWriter writer,
        int requestId,
        string method,
        object? @params,
        CancellationToken cancellationToken)
    {
        var payload = @params is null
            ? JsonSerializer.Serialize(new { id = requestId, method })
            : JsonSerializer.Serialize(new { id = requestId, method, @params });

        await WriteJsonLineAsync(writer, payload, cancellationToken);
    }

    private static async Task SendNotificationAsync(
        StreamWriter writer,
        string method,
        object? @params,
        CancellationToken cancellationToken)
    {
        var payload = @params is null
            ? JsonSerializer.Serialize(new { method })
            : JsonSerializer.Serialize(new { method, @params });

        await WriteJsonLineAsync(writer, payload, cancellationToken);
    }

    private static async Task SendResponseAsync(
        StreamWriter writer,
        object requestId,
        object result,
        CancellationToken cancellationToken)
    {
        var payload = JsonSerializer.Serialize(new Dictionary<string, object?>
        {
            ["id"] = requestId,
            ["result"] = result
        });

        await WriteJsonLineAsync(writer, payload, cancellationToken);
    }

    private static async Task WriteJsonLineAsync(
        StreamWriter writer,
        string payload,
        CancellationToken cancellationToken)
    {
        await writer.WriteAsync(payload.AsMemory(), cancellationToken);
        await writer.WriteAsync(Environment.NewLine.AsMemory(), cancellationToken);
        await writer.FlushAsync(cancellationToken);
    }

    private static async Task<JsonDocument> ReadResponseAsync(
        ProtocolReader protocolReader,
        int expectedRequestId,
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate,
        int readTimeoutMs,
        CancellationToken cancellationToken)
    {
        while (true)
        {
            using var readCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            readCts.CancelAfter(readTimeoutMs);

            ProtocolLine protocolLine;
            try
            {
                protocolLine = await protocolReader.ReadNextAsync(readCts.Token);
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                throw new RunnerFailureException("response_timeout", $"Timed out waiting for response id {expectedRequestId}.");
            }

            if (protocolLine.IsEndOfStream)
            {
                throw new RunnerFailureException("subprocess_exit", $"App-server stdout closed before response id {expectedRequestId} was received.");
            }

            if (protocolLine.Document is null)
            {
                await ReportUpdateAsync(
                    onUpdate,
                    new AgentRunUpdate(
                        EventType: "malformed",
                        Timestamp: DateTimeOffset.UtcNow,
                        CodexAppServerPid: protocolReader.ProcessId,
                        Message: SecretRedactor.Redact(protocolLine.RawLine, protocolReader.KnownSecret),
                        DataJson: JsonSerializer.Serialize(new { raw = SecretRedactor.Redact(protocolLine.RawLine, protocolReader.KnownSecret) })),
                    cancellationToken);
                continue;
            }

            if (TryGetResponseId(protocolLine.Document.RootElement, out var responseId) &&
                responseId is int responseAsInt &&
                responseAsInt == expectedRequestId)
            {
                return protocolLine.Document;
            }

            using (protocolLine.Document)
            {
                var eventName = GetEventName(protocolLine.Document.RootElement);
                await ReportUpdateAsync(
                    onUpdate,
                    CreateProtocolUpdate(protocolLine.Document.RootElement, eventName, null, null, protocolReader.KnownSecret),
                    cancellationToken);
            }
        }
    }

    private static AgentRunUpdate CreateProtocolUpdate(
        JsonElement message,
        string eventName,
        string? threadId,
        string? turnId,
        string? knownSecret)
    {
        TryExtractUsage(message, eventName, out var usage);
        TryExtractRateLimitsJson(message, out var rateLimitsJson);
        bool attachment = AttachmentProtocolEvent(message);

        return new AgentRunUpdate(
            EventType: string.IsNullOrWhiteSpace(eventName) ? "other_message" : eventName,
            Timestamp: DateTimeOffset.UtcNow,
            ThreadId: threadId,
            TurnId: turnId,
            Message: attachment ? "Issue attachment operation." : SecretRedactor.Redact(ExtractMessage(message), knownSecret),
            InputTokens: usage?.InputTokens,
            OutputTokens: usage?.OutputTokens,
            TotalTokens: usage?.TotalTokens,
            TokenUsageIsDelta: usage?.IsDelta ?? false,
            RateLimitsJson: SecretRedactor.Redact(rateLimitsJson, knownSecret),
            DataJson: attachment ? null : SecretRedactor.Redact(message.GetRawText(), knownSecret));
    }

    private static bool TryExtractUsage(JsonElement root, string eventName, out UsageSnapshot? usage)
    {
        var isAbsoluteTokenUsageEvent = IsAbsoluteTokenUsageEvent(eventName);
        if (isAbsoluteTokenUsageEvent &&
            TryParseAbsoluteUsageObject(GetMessagePayload(root), out usage))
        {
            usage = usage! with { IsDelta = false };
            return true;
        }

        foreach (var propertyName in new[] { "total_token_usage", "totalTokenUsage", "token_usage", "tokenUsage" })
        {
            if (!TryFindPropertyRecursive(root, propertyName, out var usageElement))
            {
                continue;
            }

            if (TryParseAbsoluteUsageObject(usageElement, out usage))
            {
                usage = usage! with { IsDelta = false };
                return true;
            }
        }

        if (isAbsoluteTokenUsageEvent &&
            TryFindPropertyRecursive(root, "usage", out var genericUsageElement) &&
            TryParseUsageObject(genericUsageElement, out usage))
        {
            usage = usage! with { IsDelta = false };
            return true;
        }

        if (IsDeltaTokenUsageEvent(eventName) &&
            TryFindPropertyRecursive(root, "usage", out var deltaUsageElement) &&
            TryParseUsageObject(deltaUsageElement, out usage))
        {
            usage = usage! with { IsDelta = true };
            return true;
        }

        usage = null;
        return false;
    }

    private static bool TryParseAbsoluteUsageObject(JsonElement usageElement, out UsageSnapshot? usage)
    {
        if (TryParseUsageObject(usageElement, out usage))
        {
            return true;
        }

        foreach (var propertyName in new[] { "total", "total_token_usage", "totalTokenUsage" })
        {
            if (usageElement.ValueKind == JsonValueKind.Object &&
                usageElement.TryGetProperty(propertyName, out var totalUsageElement) &&
                TryParseUsageObject(totalUsageElement, out usage))
            {
                return true;
            }
        }

        usage = null;
        return false;
    }

    private static JsonElement GetMessagePayload(JsonElement message)
    {
        return message.TryGetProperty("params", out var paramsElement)
            ? paramsElement
            : message;
    }

    private static bool IsAbsoluteTokenUsageEvent(string eventName)
    {
        if (string.IsNullOrWhiteSpace(eventName))
        {
            return false;
        }

        var normalizedEventName = eventName.Replace("/", string.Empty, StringComparison.Ordinal)
            .Replace("_", string.Empty, StringComparison.Ordinal);

        return normalizedEventName.Contains("thread", StringComparison.OrdinalIgnoreCase) &&
               normalizedEventName.Contains("tokenusage", StringComparison.OrdinalIgnoreCase) &&
               normalizedEventName.Contains("updated", StringComparison.OrdinalIgnoreCase);
    }

    private static bool IsDeltaTokenUsageEvent(string eventName)
    {
        if (string.IsNullOrWhiteSpace(eventName))
        {
            return false;
        }

        var normalizedEventName = eventName.Replace("/", string.Empty, StringComparison.Ordinal)
            .Replace("_", string.Empty, StringComparison.Ordinal)
            .Replace("-", string.Empty, StringComparison.Ordinal);

        return normalizedEventName.Contains("turn", StringComparison.OrdinalIgnoreCase) &&
               (normalizedEventName.Contains("completed", StringComparison.OrdinalIgnoreCase) ||
                normalizedEventName.Contains("failed", StringComparison.OrdinalIgnoreCase) ||
                normalizedEventName.Contains("cancelled", StringComparison.OrdinalIgnoreCase) ||
                normalizedEventName.Contains("canceled", StringComparison.OrdinalIgnoreCase));
    }

    private static bool TryExtractRateLimitsJson(JsonElement root, out string? rateLimitsJson)
    {
        foreach (var propertyName in new[] { "rate_limits", "rateLimits", "rate_limit", "rateLimit" })
        {
            if (TryFindPropertyRecursive(root, propertyName, out var rateLimitsElement))
            {
                rateLimitsJson = rateLimitsElement.GetRawText();
                return true;
            }
        }

        rateLimitsJson = null;
        return false;
    }

    private static bool TryFindPropertyRecursive(JsonElement element, string propertyName, out JsonElement found)
    {
        if (element.ValueKind == JsonValueKind.Object)
        {
            foreach (var property in element.EnumerateObject())
            {
                if (property.NameEquals(propertyName))
                {
                    found = property.Value;
                    return true;
                }

                if (property.NameEquals("last_token_usage") || property.NameEquals("lastTokenUsage"))
                {
                    continue;
                }

                if (TryFindPropertyRecursive(property.Value, propertyName, out found))
                {
                    return true;
                }
            }
        }

        if (element.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in element.EnumerateArray())
            {
                if (TryFindPropertyRecursive(item, propertyName, out found))
                {
                    return true;
                }
            }
        }

        found = default;
        return false;
    }

    private static bool TryParseUsageObject(JsonElement usageElement, out UsageSnapshot? usage)
    {
        if (usageElement.ValueKind != JsonValueKind.Object)
        {
            usage = null;
            return false;
        }

        var inputTokens = GetOptionalInt32(usageElement, "input_tokens")
                          ?? GetOptionalInt32(usageElement, "inputTokens")
                          ?? GetOptionalInt32(usageElement, "prompt_tokens")
                          ?? GetOptionalInt32(usageElement, "promptTokens");
        var outputTokens = GetOptionalInt32(usageElement, "output_tokens")
                           ?? GetOptionalInt32(usageElement, "outputTokens")
                           ?? GetOptionalInt32(usageElement, "completion_tokens")
                           ?? GetOptionalInt32(usageElement, "completionTokens");
        var totalTokens = GetOptionalInt32(usageElement, "total_tokens")
                          ?? GetOptionalInt32(usageElement, "totalTokens");

        if (totalTokens is null &&
            inputTokens is >= 0 &&
            outputTokens is >= 0)
        {
            var computedTotal = (long)inputTokens.Value + outputTokens.Value;
            totalTokens = computedTotal > int.MaxValue
                ? int.MaxValue
                : (int)computedTotal;
        }

        if (inputTokens is null && outputTokens is null && totalTokens is null)
        {
            usage = null;
            return false;
        }

        usage = new UsageSnapshot(inputTokens, outputTokens, totalTokens, IsDelta: false);
        return true;
    }

    private static int? GetOptionalInt32(JsonElement element, string propertyName)
    {
        if (!element.TryGetProperty(propertyName, out var property))
        {
            return null;
        }

        return property.ValueKind switch
        {
            JsonValueKind.Number when property.TryGetInt32(out var value) => value,
            JsonValueKind.String when int.TryParse(property.GetString(), out var value) => value,
            _ => null
        };
    }

    private static string GetEventName(JsonElement message)
    {
        return GetOptionalString(message, "method")
               ?? GetOptionalString(message, "event")
               ?? GetOptionalString(message, "type")
               ?? "other_message";
    }

    private static bool IsTurnCompletedEvent(string eventName) =>
        eventName.Contains("turn/completed", StringComparison.OrdinalIgnoreCase);

    private static bool IsTurnFailedEvent(string eventName) =>
        eventName.Contains("turn/failed", StringComparison.OrdinalIgnoreCase);

    private static bool IsTurnCancelledEvent(string eventName) =>
        eventName.Contains("turn/cancelled", StringComparison.OrdinalIgnoreCase);

    private static bool IsUserInputRequired(JsonElement message, string eventName)
    {
        if (eventName.Contains("requestuserinput", StringComparison.OrdinalIgnoreCase) ||
            eventName.Contains("user_input", StringComparison.OrdinalIgnoreCase) ||
            eventName.Contains("input_required", StringComparison.OrdinalIgnoreCase))
        {
            return true;
        }

        return HasBooleanPropertyRecursive(message, "requiresUserInput") ||
               HasBooleanPropertyRecursive(message, "inputRequired") ||
               HasBooleanPropertyRecursive(message, "userInputRequired");
    }

    private static bool HasBooleanPropertyRecursive(JsonElement element, string propertyName)
    {
        if (element.ValueKind == JsonValueKind.Object)
        {
            foreach (var property in element.EnumerateObject())
            {
                if (property.NameEquals(propertyName) &&
                    property.Value.ValueKind is JsonValueKind.True or JsonValueKind.False)
                {
                    return property.Value.GetBoolean();
                }

                if (HasBooleanPropertyRecursive(property.Value, propertyName))
                {
                    return true;
                }
            }
        }

        if (element.ValueKind == JsonValueKind.Array)
        {
            foreach (var item in element.EnumerateArray())
            {
                if (HasBooleanPropertyRecursive(item, propertyName))
                {
                    return true;
                }
            }
        }

        return false;
    }

    private static bool TryGetApprovalRequest(JsonElement message, string eventName, out object? requestId)
    {
        if (!eventName.Contains("approval", StringComparison.OrdinalIgnoreCase) ||
            eventName.Contains("approved", StringComparison.OrdinalIgnoreCase))
        {
            requestId = null;
            return false;
        }

        return TryGetResponseId(message, out requestId);
    }

    private static bool TryGetToolCall(JsonElement message, string eventName, out ToolCallRequest toolCall)
    {
        toolCall = new ToolCallRequest(string.Empty, string.Empty, null);

        if (!eventName.Contains("tool", StringComparison.OrdinalIgnoreCase) ||
            !eventName.Contains("call", StringComparison.OrdinalIgnoreCase) ||
            !TryGetResponseId(message, out var requestId))
        {
            return false;
        }

        var payload = message.TryGetProperty("params", out var paramsElement)
            ? paramsElement
            : message;

        string? toolName = GetOptionalString(payload, "toolName")
                           ?? GetOptionalString(payload, "tool_name")
                           ?? GetOptionalString(payload, "tool")
                           ?? GetOptionalString(payload, "name");

        if (string.IsNullOrWhiteSpace(toolName) &&
            payload.TryGetProperty("tool", out var toolElement) &&
            toolElement.ValueKind == JsonValueKind.Object)
        {
            toolName = GetOptionalString(toolElement, "name");
        }

        if (string.IsNullOrWhiteSpace(toolName))
        {
            return false;
        }

        string? inputJson = null;
        foreach (var propertyName in new[] { "input", "arguments", "args", "parameters" })
        {
            if (payload.TryGetProperty(propertyName, out var inputElement) &&
                inputElement.ValueKind is not JsonValueKind.Null and not JsonValueKind.Undefined)
            {
                inputJson = inputElement.GetRawText();
                break;
            }
        }

        toolCall = new ToolCallRequest(requestId!, toolName, inputJson);
        return true;
    }

    private static string? ExtractMessage(JsonElement message)
    {
        foreach (var path in new[]
                 {
                     new[] { "message" },
                     new[] { "params", "message" },
                     new[] { "result", "message" },
                     new[] { "error", "message" },
                     new[] { "params", "item", "text" },
                     new[] { "result", "item", "text" }
                 })
        {
            var value = GetOptionalString(message, path);
            if (!string.IsNullOrWhiteSpace(value))
            {
                return value;
            }
        }

        return null;
    }

    private static bool TryGetResponseId(JsonElement root, out object? responseId)
    {
        responseId = null;
        if (!root.TryGetProperty("id", out var idProperty))
        {
            return false;
        }

        if (idProperty.ValueKind == JsonValueKind.Number && idProperty.TryGetInt32(out var intId))
        {
            responseId = intId;
            return true;
        }

        if (idProperty.ValueKind == JsonValueKind.String)
        {
            responseId = idProperty.GetString();
            return !string.IsNullOrWhiteSpace(responseId as string);
        }

        return false;
    }

    private static void EnsureNoProtocolError(JsonElement response, string operationName)
    {
        if (!response.TryGetProperty("error", out var errorProperty) ||
            errorProperty.ValueKind is JsonValueKind.Null or JsonValueKind.Undefined)
        {
            return;
        }

        throw new RunnerFailureException("response_error", $"app_server_protocol_error:{operationName}:{errorProperty}");
    }

    private static string GetRequiredString(JsonElement root, params string[] path)
    {
        var value = GetOptionalString(root, path);
        if (string.IsNullOrWhiteSpace(value))
        {
            throw new RunnerFailureException("response_error", $"Missing required protocol field '{string.Join('.', path)}'.");
        }

        return value;
    }

    private static string? GetOptionalString(JsonElement root, params string[] path)
    {
        var current = root;
        foreach (var segment in path)
        {
            if (current.ValueKind != JsonValueKind.Object ||
                !current.TryGetProperty(segment, out current) ||
                current.ValueKind is JsonValueKind.Null or JsonValueKind.Undefined)
            {
                return null;
            }
        }

        return current.ValueKind == JsonValueKind.String ? current.GetString() : null;
    }

    private ProcessStartInfo BuildWorkerStartInfo(AgentRunRequest request)
    {
        var info = BuildProcessStartInfo(request.Command, request.WorkspacePath);
        // Use ProcessStartInfo's native environment comparer (case insensitive on Windows).
        // Strip all installed adapters' aliases, even for a worker without tracker tools.
        foreach (var name in adapters.SelectMany(adapter => adapter.AuthenticationEnvironmentNames)
                     .Concat(request.TrackerQuery?.SecretEnvironmentNames ?? []))
            info.Environment.Remove(name);
        return info;
    }

    private static ProcessStartInfo BuildProcessStartInfo(string command, string workspacePath, bool configureWorker = true)
    {
        var startInfo = new ProcessStartInfo
        {
            UseShellExecute = false,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true,
            WorkingDirectory = workspacePath
        };

        if (configureWorker && IsLikelyAppServerCommand(command)) CodexAccountProfile.ForService().ConfigureWorker(startInfo);

        // Offline workers and account/model probes can launch without any tracker registrations.
        startInfo.Environment.Remove("SYMPHONY_CLEANUP_GRANT");
        foreach (var name in IGitHubTrackerClient.CredentialNames) startInfo.Environment.Remove(name);

        if (RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            startInfo.FileName = "cmd.exe";
            startInfo.Arguments = $"/d /s /c {command}";
            return startInfo;
        }

        startInfo.FileName = "/bin/bash";
        // Login profiles and BASH_ENV can silently reintroduce removed host credentials.
        startInfo.Environment.Remove("BASH_ENV");
        startInfo.ArgumentList.Add("-c");
        startInfo.ArgumentList.Add(command);
        return startInfo;
    }

    private static bool TryKillProcess(Process process, out string error)
    {
        error = string.Empty;

        try
        {
            if (!process.HasExited)
            {
                process.Kill(entireProcessTree: true);
            }

            return true;
        }
        catch (Exception ex)
        {
            error = ex.Message;
            return false;
        }
    }

    private static async Task<bool> WaitForExitWithGracePeriodAsync(Process process, int gracePeriodMs)
    {
        using var graceCts = new CancellationTokenSource(gracePeriodMs);
        try
        {
            await process.WaitForExitAsync(graceCts.Token);
            return true;
        }
        catch (OperationCanceledException)
        {
            return process.HasExited;
        }
    }

    private static string AppendTerminationDetails(string stderr, TerminationOutcome termination)
    {
        if (termination == TerminationOutcome.NotNeeded)
        {
            return stderr;
        }

        if (!termination.ExitedAfterKillAttempt)
        {
            stderr = AppendLine(stderr, $"Process did not exit within kill grace period ({KillGracePeriodMs}ms).");
        }

        if (!string.IsNullOrWhiteSpace(termination.KillError))
        {
            stderr = AppendLine(stderr, $"Kill error: {SecretRedactor.Redact(termination.KillError)}");
        }

        return stderr;
    }

    private static string AppendLine(string value, string line)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return line;
        }

        return $"{value}{Environment.NewLine}{line}";
    }

    private static Task ReportUpdateAsync(
        Func<AgentRunUpdate, CancellationToken, Task>? onUpdate,
        AgentRunUpdate update,
        CancellationToken cancellationToken)
    {
        if (onUpdate is null)
        {
            return Task.CompletedTask;
        }

        return onUpdate(update, cancellationToken);
    }

    private readonly record struct TerminationOutcome(bool ExitedAfterKillAttempt, string KillError)
    {
        public static readonly TerminationOutcome NotNeeded = new(true, string.Empty);
    }

    private sealed class BoundedOutputBuffer(int maxChars, string streamName)
    {
        private readonly object sync = new();
        private readonly StringBuilder builder = new();
        private bool truncated;

        public void AppendLine(string line)
        {
            lock (sync)
            {
                if (truncated)
                {
                    return;
                }

                var remaining = maxChars - builder.Length;
                if (remaining <= 0)
                {
                    truncated = true;
                    return;
                }

                if (line.Length + Environment.NewLine.Length <= remaining)
                {
                    builder.AppendLine(line);
                    return;
                }

                var charsToCopy = Math.Max(remaining - Environment.NewLine.Length, 0);
                if (charsToCopy > 0)
                {
                    builder.Append(line.AsSpan(0, Math.Min(charsToCopy, line.Length)));
                    builder.AppendLine();
                }

                truncated = true;
            }
        }

        public string ToText()
        {
            lock (sync)
            {
                var text = builder.ToString().TrimEnd();
                if (!truncated)
                {
                    return text;
                }

                var suffix = $"[{streamName} truncated at {maxChars} chars]";
                return string.IsNullOrWhiteSpace(text)
                    ? suffix
                    : $"{text}{Environment.NewLine}{suffix}";
            }
        }
    }

    private sealed class ProtocolReader(
        StreamReader stdout,
        BoundedOutputBuffer stdoutBuffer,
        int processId,
        string? knownSecret)
    {
        public int ProcessId => processId;

        public string? KnownSecret => knownSecret;

        public async Task<ProtocolLine> ReadNextAsync(CancellationToken cancellationToken)
        {
            var line = await stdout.ReadLineAsync(cancellationToken);
            if (line is null)
            {
                return ProtocolLine.EndOfStream();
            }

            try
            {
                var document = JsonDocument.Parse(line);
                var diagnostic = AttachmentProtocolEvent(document.RootElement) ? "Issue attachment operation." : line;
                stdoutBuffer.AppendLine(diagnostic);
                return ProtocolLine.Json(diagnostic, document);
            }
            catch (JsonException)
            {
                var diagnostic = line.Contains("github_read_attachment", StringComparison.Ordinal) ||
                    line.Contains("github_download_attachment", StringComparison.Ordinal) ||
                    line.Contains("github_list_attachments", StringComparison.Ordinal) ? "Invalid attachment protocol message." : line;
                stdoutBuffer.AppendLine(diagnostic);
                return ProtocolLine.Text(diagnostic);
            }
        }
    }

    private readonly record struct ProtocolLine(string? RawLine, JsonDocument? Document, bool IsEndOfStream)
    {
        public static ProtocolLine EndOfStream() => new(null, null, true);

        public static ProtocolLine Json(string rawLine, JsonDocument document) => new(rawLine, document, false);

        public static ProtocolLine Text(string rawLine) => new(rawLine, null, false);
    }

    private sealed class RunnerFailureException(string code, string message, Exception? innerException = null)
        : Exception(message, innerException)
    {
        public string Code { get; } = code;
    }

    private sealed record ToolCallRequest(object RequestId, string Name, string? InputJson);

    private sealed record UsageSnapshot(int? InputTokens, int? OutputTokens, int? TotalTokens, bool IsDelta);
}
