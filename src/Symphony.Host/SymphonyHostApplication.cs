using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Diagnostics.HealthChecks;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.DependencyInjection.Extensions;
using Microsoft.Extensions.FileProviders;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Options;
using System.Text.Json;
using System.Text.RegularExpressions;
using Symphony.Core.Configuration;
using Symphony.Core.Metadata;
using Symphony.Host.Services;
using Symphony.Host.Setup;
using Symphony.Host.Workers;
using Symphony.Infrastructure.Agent.Codex;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Storage;
using Symphony.Infrastructure.Tracker.GitHub;
using Symphony.Infrastructure.Workspaces;
using Symphony.Infrastructure.Workflows;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host;

internal static class SymphonyHostApplication
{
    internal static async Task<int> RunCliAsync(
        string[] args,
        TextWriter standardError,
        TextReader? standardInput = null,
        TextWriter? standardOutput = null,
        Action<WebApplicationBuilder>? configureBuilder = null,
        Action<IServiceCollection>? configureServices = null,
        Func<WebApplication, CancellationToken, Task>? runApplicationAsync = null,
        CancellationToken cancellationToken = default)
    {
        standardInput ??= Console.In;
        standardOutput ??= Console.Out;

        try
        {
            if (args is ["install", "--marketplace-workflow"])
            {
                using var config = JsonDocument.Parse(await standardInput.ReadToEndAsync(cancellationToken));
                var workflow = InstalledWorkflow.FromMarketplace(config.RootElement).Render();
                MarketplaceWorkflowPolicy.ValidateSettings(new WorkflowLoader().ParseContent(workflow, "WORKFLOW.md"));
                await standardOutput.WriteLineAsync(workflow);
                return 0;
            }

            if (args.Length >= 2 &&
                args[0].Equals("install", StringComparison.OrdinalIgnoreCase) &&
                args[1].Equals("--managed", StringComparison.OrdinalIgnoreCase))
            {
                return await SymphonyManagedInstallCommand.RunAsync(
                    args.Skip(2).ToArray(), standardOutput, cancellationToken);
            }

            var commandLine = HostCommandLineOptions.Parse(args);
            if (commandLine.Mode is HostCommandMode.Version)
            {
                await standardOutput.WriteLineAsync($"{SymphonyProductInfo.Name} {SymphonyProductInfo.ReleaseTag ?? SymphonyProductInfo.DisplayVersion}");
                return 0;
            }

            if (commandLine.Mode is HostCommandMode.Install)
            {
                return await SymphonyInstallCommand.RunAsync(
                    commandLine.InstallOptions!,
                    standardInput,
                    standardOutput,
                    standardError,
                    cancellationToken);
            }

            var builder = CreateBuilder(commandLine, configureBuilder);
            ConfigureServices(builder.Services, builder.Configuration);
            var loader = new WorkflowLoader();
            if (builder.Configuration["MarketplaceReporting:InstalledWorkflowPath"] is { } installedPath)
            {
                if (builder.Configuration["MarketplaceReporting:ProofHash"] is null)
                    throw new InvalidOperationException("Marketplace workflow edits require the operator gateway.");
                var policy = new MarketplaceWorkflowPolicy(await loader.LoadAsync(installedPath, cancellationToken));
                loader = new WorkflowLoader(policy.Validate);
                builder.Services.AddSingleton(policy);
                builder.Services.Replace(ServiceDescriptor.Singleton(loader));
            }
            configureServices?.Invoke(builder.Services);
            await ApplyHttpPortConfigurationAsync(builder, commandLine, loader, cancellationToken);

            await using var app = await BuildApplicationAsync(builder, cancellationToken);
            if (runApplicationAsync is null)
            {
                await app.RunAsync(cancellationToken);
            }
            else
            {
                await runApplicationAsync(app, cancellationToken);
            }

            return 0;
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            return 0;
        }
        catch (Exception ex)
        {
            await standardError.WriteLineAsync(FormatStartupFailure(ex));
            return 1;
        }
    }

    private static WebApplicationBuilder CreateBuilder(
        HostCommandLineOptions commandLine,
        Action<WebApplicationBuilder>? configureBuilder)
    {
        var builder = WebApplication.CreateBuilder(commandLine.RemainingArgs);

        if (Environment.GetEnvironmentVariable("SYMPHONY_HOST_SETTINGS") is { Length: > 0 } settingsPath)
        {
            var path = Path.GetFullPath(settingsPath);
            if (File.Exists(path))
                InstanceConfigFiles.ValidateHost(File.ReadAllText(path), builder.Configuration["MarketplaceReporting:ProofHash"] is not null);
            // Put the persisted file next to the built-in JSON providers. Environment and CLI
            // values keep their normal precedence, including identity and Key Vault references.
            var sources = builder.Configuration.Sources;
            var index = sources.Select((source, i) => (source, i))
                .Where(pair => pair.source is Microsoft.Extensions.Configuration.Json.JsonConfigurationSource)
                .Select(pair => pair.i + 1).DefaultIfEmpty(0).Max();
            var source = new Microsoft.Extensions.Configuration.Json.JsonConfigurationSource
            {
                Path = path, Optional = true, ReloadOnChange = true
            };
            source.ResolveFileProvider();
            sources.Insert(index, source);
        }

        builder.Host.UseWindowsService(options =>
        {
            options.ServiceName = SymphonyProductInfo.Name;
        });

        configureBuilder?.Invoke(builder);

        if (!string.IsNullOrWhiteSpace(commandLine.WorkflowPath))
        {
            builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
            {
                [$"{WorkflowLoaderOptions.SectionName}:Path"] = commandLine.WorkflowPath
            });
        }

        return builder;
    }

    private static void ConfigureServices(IServiceCollection services, IConfiguration configuration)
    {
        services.AddProblemDetails();
        services.AddEndpointsApiExplorer();

        services
            .AddOptions<SymphonyRuntimeOptions>()
            .Bind(configuration.GetSection(SymphonyRuntimeOptions.SectionName))
            .ValidateDataAnnotations()
            .Validate(ValidateRuntimeOptions, "Symphony runtime options are invalid.")
            .ValidateOnStart();

        services
            .AddOptions<OrchestrationOptions>()
            .Bind(configuration.GetSection(OrchestrationOptions.SectionName))
            .ValidateDataAnnotations()
            .ValidateOnStart();

        services
            .AddOptions<ManagedLeaseOptions>()
            .Bind(configuration.GetSection(ManagedLeaseOptions.SectionName))
            .ValidateDataAnnotations()
            .Validate(ValidateManagedLeaseOptions, "Managed lease settings or signing key reference are invalid.")
            .ValidateOnStart();

        services.AddSymphonySqlitePersistence(configuration);
        services.AddSymphonyWorkflowServices(configuration);
        services.AddSymphonyGitHubTrackerClient();
        services.AddSymphonyCodexAgentRunner();
        services.AddSymphonyWorkspaceServices();
        services.AddSingleton<IIssueExecutionCoordinator, IssueExecutionCoordinator>();
        services.AddSingleton<RefreshSignalService>();
        services.AddSingleton<MarketplaceUpdates>();
        services.AddSingleton<WorkspaceCleanupWorker>();
        services.AddHostedService(provider => provider.GetRequiredService<WorkspaceCleanupWorker>());
        services.AddSingleton<ManagedLeaseRuntime>();
        services.AddScoped<ManagedLeaseService>();
        services.AddScoped<OrchestrationTickService>();
        services.AddScoped<ManagedControlService>();
        services.AddScoped<RuntimeStateService>();
        services.AddSingleton<InstanceConfigFiles>();
        services.AddSingleton<CodexAccountService>();
        services.AddSingleton<HostLogWriter>();
        services.AddSingleton<ILoggerProvider>(sp => sp.GetRequiredService<HostLogWriter>());
        services.AddHostedService(sp => sp.GetRequiredService<HostLogWriter>());

        services
            .AddHealthChecks()
            .AddDbContextCheck<SymphonyDbContext>("sqlite");

        services.AddHostedService<OrchestratorWorker>();
        services.AddHostedService<ManagedLeaseMonitor>();
    }

    private static async Task ApplyHttpPortConfigurationAsync(
        WebApplicationBuilder builder,
        HostCommandLineOptions commandLine,
        WorkflowLoader loader,
        CancellationToken cancellationToken)
    {
        var port = commandLine.Port;
        if (!port.HasValue)
        {
            try
            {
                var configuredWorkflowPath = builder.Configuration[$"{WorkflowLoaderOptions.SectionName}:Path"];
                var workflowPath = WorkflowPathResolver.Resolve(configuredWorkflowPath);
                var definition = await loader.LoadAsync(workflowPath, cancellationToken);
                port = definition.Runtime.Server.Port;
            }
            catch (WorkflowLoadException)
            {
                return;
            }
        }

        if (port.HasValue)
        {
            builder.WebHost.UseUrls($"http://127.0.0.1:{port.Value}");
        }
    }

    private static async Task<WebApplication> BuildApplicationAsync(
        WebApplicationBuilder builder,
        CancellationToken cancellationToken)
    {
        var proofHash = builder.Configuration["MarketplaceReporting:ProofHash"];
        if (proofHash is not null)
        {
            if (!Regex.IsMatch(proofHash, "^[0-9a-f]{64}$"))
                throw new InvalidOperationException("Invalid Marketplace reporting gateway configuration.");
            var origin = builder.Configuration["MarketplaceReporting:Origin"] ?? throw new InvalidOperationException("Missing Marketplace origin.");
            builder.Services.AddSingleton(new MarketplaceGateway(origin, proofHash));
            builder.Services.AddSingleton(new MarketplaceWorkflowOptions("/var/lib/symphony/data/reporting-options.db"));
        }
        var app = builder.Build();
        if (proofHash is not null)
            MarketplaceWorkflowOptions.Map(app, app.Services.GetRequiredService<MarketplaceWorkflowOptions>(),
                app.Services.GetRequiredService<MarketplaceGateway>(),
                WorkflowPathResolver.Resolve(app.Services.GetRequiredService<IOptions<WorkflowLoaderOptions>>().Value.Path));

        await ValidateWorkflowDispatchPreflightAsync(app.Services, cancellationToken);
        await app.Services.ApplySymphonyMigrationsAsync();

        ConfigureStaticAssets(app);
        MapRoutes(app);
        return app;
    }

    private static void ConfigureStaticAssets(WebApplication app)
    {
        var webRootPath = ResolveWebRootPath();
        if (!Directory.Exists(webRootPath))
        {
            return;
        }

        var fileProvider = new PhysicalFileProvider(webRootPath);
        app.UseDefaultFiles(new DefaultFilesOptions
        {
            FileProvider = fileProvider
        });
        app.UseStaticFiles(new StaticFileOptions
        {
            FileProvider = fileProvider
        });
    }

    private static string ResolveWebRootPath()
    {
        var candidates = new List<string>
        {
            Path.Combine(AppContext.BaseDirectory, "wwwroot"),
            Path.Combine(Path.GetDirectoryName(typeof(Program).Assembly.Location) ?? AppContext.BaseDirectory, "wwwroot"),
            Path.Combine(Directory.GetCurrentDirectory(), "wwwroot"),
            Path.Combine(Directory.GetCurrentDirectory(), "src", "Symphony.Host", "wwwroot")
        };

        var probe = new DirectoryInfo(AppContext.BaseDirectory);
        while (probe is not null)
        {
            candidates.Add(Path.Combine(probe.FullName, "wwwroot"));
            candidates.Add(Path.Combine(probe.FullName, "src", "Symphony.Host", "wwwroot"));
            probe = probe.Parent;
        }

        return candidates.FirstOrDefault(Directory.Exists)
            ?? candidates[0];
    }

    private static void MapRoutes(WebApplication app)
    {
        app.MapHealthChecks("/api/v1/health", new HealthCheckOptions
        {
            AllowCachingResponses = false
        });

        app.MapGet("/api/v1/runtime", async (
            IOptions<SymphonyRuntimeOptions> runtimeOptions,
            IOptions<SqliteStorageOptions> storageOptions,
            IOptions<OrchestrationOptions> orchestrationOptions,
            IOptions<ManagedLeaseOptions> managedLeaseOptions,
            IWorkflowDefinitionProvider workflowProvider,
            CancellationToken cancellationToken) =>
        {
            var options = runtimeOptions.Value;

            object? workflow = null;
            string? workflowError = null;
            try
            {
                var definition = await workflowProvider.GetCurrentAsync(cancellationToken);
                workflow = new
                {
                    definition.SourcePath,
                    definition.LoadedAtUtc,
                    tracker = new
                    {
                        definition.Runtime.Tracker.Kind,
                        definition.Runtime.Tracker.Owner,
                        definition.Runtime.Tracker.Repo,
                        definition.Runtime.Tracker.Milestone,
                        definition.Runtime.Tracker.IncludePullRequests,
                        labels = definition.Runtime.Tracker.Labels,
                        activeStates = definition.Runtime.Tracker.ActiveStates,
                        terminalStates = definition.Runtime.Tracker.TerminalStates
                    },
                    polling = new
                    {
                        definition.Runtime.Polling.IntervalMs
                    },
                    agent = new
                    {
                        definition.Runtime.Agent.MaxConcurrentAgents,
                        definition.Runtime.Agent.MaxTurns,
                        definition.Runtime.Agent.MaxRetryBackoffMs,
                        maxConcurrentAgentsByState = definition.Runtime.Agent.MaxConcurrentAgentsByState
                    },
                    codex = new
                    {
                        definition.Runtime.Codex.Command,
                        definition.Runtime.Codex.TurnTimeoutMs,
                        definition.Runtime.Codex.ApprovalPolicy,
                        definition.Runtime.Codex.ThreadSandbox,
                        definition.Runtime.Codex.TurnSandboxPolicy,
                        definition.Runtime.Codex.ReadTimeoutMs,
                        definition.Runtime.Codex.StallTimeoutMs
                    },
                    server = new
                    {
                        definition.Runtime.Server.Port
                    },
                    workspace = new
                    {
                        definition.Runtime.Workspace.Root,
                        definition.Runtime.Workspace.SharedClonePath,
                        definition.Runtime.Workspace.WorktreesRoot,
                        definition.Runtime.Workspace.BaseBranch,
                        definition.Runtime.Workspace.RemoteUrl
                    },
                    hooks = new
                    {
                        hasAfterCreate = !string.IsNullOrWhiteSpace(definition.Runtime.Hooks.AfterCreate),
                        hasBeforeRun = !string.IsNullOrWhiteSpace(definition.Runtime.Hooks.BeforeRun),
                        hasAfterRun = !string.IsNullOrWhiteSpace(definition.Runtime.Hooks.AfterRun),
                        hasBeforeRemove = !string.IsNullOrWhiteSpace(definition.Runtime.Hooks.BeforeRemove),
                        beforeRemoveSupported = true,
                        definition.Runtime.Hooks.TimeoutMs
                    }
                };
            }
            catch (Exception)
            {
                workflowError = "Workflow load failed. Review the workflow configuration.";
            }

            return Results.Ok(new
            {
                application = new
                {
                    name = SymphonyProductInfo.Name,
                    version = SymphonyProductInfo.DisplayVersion,
                    releaseTag = SymphonyProductInfo.ReleaseTag,
                    azureMarketplace = app.Services.GetService<MarketplaceWorkflowPolicy>() is not null
                },
                runtimeDefaults = new
                {
                    polling = new { options.Polling.IntervalMs },
                    agent = new { options.Agent.MaxConcurrentAgents }
                },
                orchestration = new
                {
                    managedLeaseOptions.Value.DispatchMode,
                    orchestrationOptions.Value.InstanceId,
                    orchestrationOptions.Value.LeaseName,
                    orchestrationOptions.Value.LeaseTtlSeconds
                },
                persistence = new
                {
                    provider = "sqlite",
                    isConfigured = !string.IsNullOrWhiteSpace(storageOptions.Value.ConnectionString)
                },
                workflow,
                workflowError
            });
        });

        ProjectAppearance.Map(app);
        MarketplaceUpdates.Map(app);
        LogRoutes.Map(app);
        var configs = app.MapGroup("/api/v1/config").AddEndpointFilter(OperatorAccess.Filter)
            .WithMetadata(new Microsoft.AspNetCore.Mvc.RequestSizeLimitAttribute(2 * 1024 * 1024));
        CodexAccountService.Map(configs);
        configs.MapGet("", (InstanceConfigFiles files) => Results.Ok(files.Available));
        configs.MapPost("/codex/model-options", (InstanceConfigFiles.ModelEdit edit, InstanceConfigFiles files, CancellationToken ct) =>
            files.ModelOptions(edit, ct));
        configs.MapGet("/{kind}", (string kind, InstanceConfigFiles files, CancellationToken ct) =>
            files.Access(kind, null, false, ct));
        configs.MapPut("/{kind}", async (string kind, InstanceConfigFiles.Edit edit, InstanceConfigFiles files, ILogger<InstanceConfigFiles> logger, CancellationToken ct) =>
        {
            var result = await files.Access(kind, edit, true, ct);
            if (result is IStatusCodeHttpResult { StatusCode: 200 })
                logger.LogInformation(new EventId(1, "configuration_saved"), "Saved the {File} configuration.", kind);
            return result;
        });
        configs.MapPost("/{kind}/validate", (string kind, InstanceConfigFiles.Edit edit, InstanceConfigFiles files, CancellationToken ct) =>
            files.Access(kind, edit, false, ct));

        var workflowRoutes = app.MapGroup("/api/v1/workflow").AddEndpointFilter(OperatorAccess.Filter);
        if (app.Services.GetService<MarketplaceGateway>() is { } gateway)
        {
            var editable = app.Services.GetService<MarketplaceWorkflowPolicy>() is not null;
            workflowRoutes.AddEndpointFilter(async (context, next) =>
            {
                var request = context.HttpContext.Request;
                if (HttpMethods.IsGet(request.Method))
                    context.HttpContext.Response.Headers["X-Symphony-Workflow-Access"] = editable ? "scoped" : "read-only";
                else if (!editable || !gateway.AuthorizedWrite(request))
                    return Results.StatusCode(StatusCodes.Status403Forbidden);
                return await next(context);
            });
        }

        workflowRoutes.MapGet("", async (
            WorkflowEditorService workflowEditorService,
            CancellationToken cancellationToken) =>
        {
            try
            {
                var payload = await workflowEditorService.GetCurrentAsync(cancellationToken);
                return Results.Ok(payload);
            }
            catch (WorkflowLoadException ex)
            {
                return Results.BadRequest(new
                {
                    error = new
                    {
                        code = ex.Code,
                        message = "Workflow operation failed. Review the workflow configuration and prompt syntax."
                    }
                });
            }
        });

        workflowRoutes.MapPut("", async (
            WorkflowEditorDocument document,
            WorkflowEditorService workflowEditorService,
            ILogger<WorkflowEditorService> logger,
            CancellationToken cancellationToken) =>
        {
            try
            {
                var payload = await workflowEditorService.SaveAsync(document, cancellationToken);
                logger.LogInformation(new EventId(1, "configuration_saved"), "Saved WORKFLOW.md.");
                return Results.Ok(payload);
            }
            catch (WorkflowEditorConflictException ex)
            {
                return Results.Conflict(new
                {
                    error = new
                    {
                        code = "workflow_revision_conflict",
                        message = "Workflow content changed since it was loaded.",
                        ex.ExpectedRevision,
                        ex.CurrentRevision
                    }
                });
            }
            catch (WorkflowLoadException ex)
            {
                if (ex.Code == "missing_workflow_revision")
                {
                    return Results.Json(new
                    {
                        error = new { code = ex.Code, message = "A workflow revision is required to save." }
                    }, statusCode: 428);
                }

                return Results.BadRequest(new
                {
                    error = new
                    {
                        code = ex.Code,
                        message = ex.Code.StartsWith("marketplace_", StringComparison.Ordinal)
                            ? ex.Message : "Workflow operation failed. Review the workflow configuration and prompt syntax."
                    }
                });
            }
        });

        workflowRoutes.MapPost("/validate", async (
            WorkflowEditorDocument document,
            WorkflowEditorService workflowEditorService,
            CancellationToken cancellationToken) =>
        {
            try
            {
                return Results.Ok(await workflowEditorService.ValidateAsync(document, cancellationToken));
            }
            catch (WorkflowLoadException ex)
            {
                return Results.BadRequest(new
                {
                    error = new
                    {
                        code = ex.Code,
                        message = "Workflow validation failed. Review the workflow configuration and prompt syntax."
                    }
                });
            }
        });

        app.MapGet("/api/v1/state", async (
            RuntimeStateService runtimeStateService,
            CancellationToken cancellationToken) =>
        {
            var payload = await runtimeStateService.GetStateAsync(cancellationToken);
            return Results.Ok(payload);
        });

        app.MapGet("/api/v1/management/status", async (
            ManagedControlService control,
            CancellationToken cancellationToken) =>
            Results.Ok(await control.GetStatusAsync(cancellationToken)));

        app.MapPost("/api/v1/management/pause", async (
            ManagedControlService control,
            CancellationToken cancellationToken) =>
            Results.Ok(await control.SetPausedAsync(true, cancellationToken)));

        app.MapPost("/api/v1/management/resume", async (
            ManagedControlService control,
            MarketplaceUpdates updates,
            RefreshSignalService refreshSignal,
            CancellationToken cancellationToken) =>
        {
            if (updates.SwitchingImage)
                return Results.Conflict(new { error = new { code = "update_in_progress",
                    message = "The Marketplace updater is verifying the installation. Dispatch can resume after verification." } });
            try
            {
                var status = await control.SetPausedAsync(false, cancellationToken);
                refreshSignal.RequestRefresh();
                return Results.Ok(status);
            }
            catch (ManagedLeaseDeniedException ex)
            {
                return Results.Conflict(new { error = new
                {
                    code = "lease_required",
                    reason = ex.Reason,
                    message = "A current managed dispatch lease is required to resume."
                } });
            }
        });

        app.MapPut("/api/v1/management/lease", async (
            ManagedLeaseRequest request,
            ManagedLeaseService leaseService,
            CancellationToken cancellationToken) =>
        {
            var result = await leaseService.RenewAsync(request, cancellationToken);
            if (result.Accepted)
            {
                return Results.Ok(result.Decision);
            }

            var error = new { error = new
            {
                code = result.ErrorCode,
                message = "Managed lease renewal was rejected."
            } };
            return result.ErrorCode switch
            {
                "invalid_signature" => Results.Json(error, statusCode: StatusCodes.Status403Forbidden),
                "invalid_lease" => Results.BadRequest(error),
                _ => Results.Conflict(error)
            };
        });

        app.MapPost("/api/v1/management/drain", async (
            HttpRequest request,
            ManagedControlService control,
            CancellationToken cancellationToken) =>
        {
            var rawTimeout = request.Query["timeout_ms"].ToString();
            var timeoutMs = 30_000;
            if (!string.IsNullOrEmpty(rawTimeout) &&
                (!int.TryParse(rawTimeout, out timeoutMs) || timeoutMs is < 0 or > 300_000))
            {
                return Results.BadRequest(new { error = new
                {
                    code = "invalid_drain_timeout",
                    message = "timeout_ms must be between 0 and 300000."
                } });
            }

            var status = await control.DrainAsync(
                TimeSpan.FromMilliseconds(timeoutMs), cancellationToken);
            return status.Quiescent ? Results.Ok(status) : Results.Accepted(value: status);
        });

        app.MapGet("/api/v1/{issueIdentifier}", async (
            string issueIdentifier,
            RuntimeStateService runtimeStateService,
            CancellationToken cancellationToken) =>
        {
            var result = await runtimeStateService.GetIssueStateAsync(issueIdentifier, cancellationToken);
            return result.Found
                ? Results.Ok(result.Payload)
                : Results.NotFound(new
                {
                    error = new
                    {
                        code = "issue_not_found",
                        message = $"Issue '{issueIdentifier}' was not found in runtime state."
                    }
                });
        });

        app.MapPost("/api/v1/refresh", (
            RefreshSignalService refreshSignalService) =>
        {
            var request = refreshSignalService.RequestRefresh();
            return Results.Accepted(value: new
            {
                queued = request.Queued,
                coalesced = request.Coalesced,
                requested_at = request.RequestedAt,
                operations = new[] { "poll", "reconcile" }
            });
        });

        app.MapGet("/", () =>
        {
            var dashboardPath = Path.Combine(ResolveWebRootPath(), "index.html");
            return File.Exists(dashboardPath)
                ? Results.File(dashboardPath, "text/html; charset=utf-8")
                : Results.Redirect("/api/v1/health");
        });
    }

    private static bool ValidateRuntimeOptions(SymphonyRuntimeOptions options)
    {
        return options.Polling.IntervalMs >= 1_000 && options.Agent.MaxConcurrentAgents > 0;
    }

    private static bool ValidateManagedLeaseOptions(ManagedLeaseOptions options)
    {
        if (!options.Enabled)
        {
            return true;
        }

        if (options.InstanceId is null ||
            options.GenerationId is null ||
            options.SigningKeyReference is null ||
            !Regex.IsMatch(options.InstanceId, @"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$") ||
            !Regex.IsMatch(options.GenerationId, @"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$") ||
            !Regex.IsMatch(options.SigningKeyReference, @"^\$[A-Za-z_][A-Za-z0-9_]*$"))
        {
            return false;
        }

        var key = Environment.GetEnvironmentVariable(options.SigningKeyReference[1..]);
        return key is { Length: >= 32 };
    }

    private static async Task ValidateWorkflowDispatchPreflightAsync(
        IServiceProvider services,
        CancellationToken cancellationToken)
    {
        await using var scope = services.CreateAsyncScope();
        var workflowProvider = scope.ServiceProvider.GetRequiredService<IWorkflowDefinitionProvider>();
        var definition = await workflowProvider.GetCurrentAsync(cancellationToken);
        WorkflowDispatchPreflightValidator.ValidateAndResolveApiKey(definition);
    }

    private static string FormatStartupFailure(Exception ex)
    {
        return ex switch
        {
            SymphonyCliException => $"Startup failed: {ex.Message}",
            WorkflowLoadException workflowEx => $"Startup failed ({workflowEx.Code}): {workflowEx.Message}",
            OptionsValidationException => $"Startup failed: {ex.Message}",
            _ => $"Startup failed: {ex.Message}"
        };
    }

    private enum HostCommandMode
    {
        Run,
        Install,
        Version
    }

    private sealed record HostCommandLineOptions(
        HostCommandMode Mode,
        string[] RemainingArgs,
        string? WorkflowPath,
        int? Port,
        InstallCommandOptions? InstallOptions)
    {
        public static HostCommandLineOptions Parse(IReadOnlyList<string> args)
        {
            if (args.Count > 0)
            {
                var first = args[0];
                if (first.Equals("install", StringComparison.OrdinalIgnoreCase))
                {
                    return new HostCommandLineOptions(
                        HostCommandMode.Install,
                        [],
                        WorkflowPath: null,
                        Port: null,
                        InstallCommandOptions.Parse(args.Skip(1).ToArray()));
                }

                if (first.Equals("--version", StringComparison.OrdinalIgnoreCase) ||
                    first.Equals("version", StringComparison.OrdinalIgnoreCase))
                {
                    return new HostCommandLineOptions(
                        HostCommandMode.Version,
                        [],
                        WorkflowPath: null,
                        Port: null,
                        InstallOptions: null);
                }
            }

            var remainingArgs = new List<string>(args.Count);
            string? workflowPath = null;
            int? port = null;

            for (var index = 0; index < args.Count; index++)
            {
                var current = args[index];
                if (current.Equals("--port", StringComparison.OrdinalIgnoreCase))
                {
                    if (index + 1 >= args.Count)
                    {
                        throw new SymphonyCliException("The --port option requires an integer value.");
                    }

                    port = ParsePort(args[++index]);
                    continue;
                }

                if (current.StartsWith("--port=", StringComparison.OrdinalIgnoreCase))
                {
                    port = ParsePort(current["--port=".Length..]);
                    continue;
                }

                if (current.StartsWith("-", StringComparison.Ordinal))
                {
                    remainingArgs.Add(current);

                    if (index + 1 < args.Count)
                    {
                        var next = args[index + 1];
                        if (!next.StartsWith("-", StringComparison.Ordinal))
                        {
                            remainingArgs.Add(next);
                            index++;
                        }
                    }

                    continue;
                }

                if (workflowPath is null)
                {
                    workflowPath = current;
                    continue;
                }

                throw new SymphonyCliException("Only one positional workflow path may be provided.");
            }

            return new HostCommandLineOptions(HostCommandMode.Run, remainingArgs.ToArray(), workflowPath, port, InstallOptions: null);
        }

        private static int ParsePort(string value)
        {
            if (!int.TryParse(value, out var port) || port < 0)
            {
                throw new SymphonyCliException($"The --port option must be an integer greater than or equal to 0. Received '{value}'.");
            }

            return port;
        }
    }
}
