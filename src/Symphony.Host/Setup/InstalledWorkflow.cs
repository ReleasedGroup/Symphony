using System.Globalization;
using System.Text.Json;
using Symphony.Core.Defaults;

namespace Symphony.Host.Setup;

internal sealed record InstalledWorkflow(string Owner, string Repo, string BaseBranch)
{
    internal int? Port { get; init; }
    private string WorkspaceRoot { get; init; } = "./workspaces";
    private string CodexCommand { get; init; } = "codex app-server";
    private string Sandbox { get; init; } = "danger-full-access";
    private string[] Labels { get; init; } = [];
    private int PollIntervalMs { get; init; } = SymphonyDefaults.PollIntervalMs;
    private int MaxAgents { get; init; } = SymphonyDefaults.MaxConcurrentAgents;
    private int MaxTurns { get; init; } = 20;
    private int TurnTimeoutMs { get; init; } = 3_600_000;
    private int StallTimeoutMs { get; init; } = 300_000;
    private string Instructions { get; init; } = DefaultInstructions;

    private static readonly string DefaultInstructions = ReadDefaultInstructions();

    private static string ReadDefaultInstructions()
    {
        using var stream = typeof(InstalledWorkflow).Assembly.GetManifestResourceStream("Symphony.DefaultInstructions.md")!;
        using var reader = new StreamReader(stream);
        return reader.ReadToEnd().Trim();
    }

    internal static InstalledWorkflow FromMarketplace(JsonElement config)
    {
        return new InstalledWorkflow(config.GetProperty("githubOwner").GetString()!,
            config.GetProperty("githubRepo").GetString()!, config.GetProperty("baseBranch").GetString()!)
        {
            WorkspaceRoot = "/var/lib/symphony/workspaces",
            Sandbox = "workspace-write",
            CodexCommand = "/opt/symphony/marketplace-codex app-server",
            Labels = config.GetProperty("labels").Deserialize<string[]>()!,
            PollIntervalMs = checked(config.GetProperty("pollSeconds").GetInt32() * 1000),
            MaxAgents = config.GetProperty("maxAgents").GetInt32(),
            // Deployment records written before maxTurns was configurable used ten turns.
            MaxTurns = config.TryGetProperty("maxTurns", out var turns) ? turns.GetInt32() : 10,
            TurnTimeoutMs = checked(config.GetProperty("turnSeconds").GetInt32() * 1000),
            StallTimeoutMs = checked(config.GetProperty("stallSeconds").GetInt32() * 1000),
            Instructions = config.TryGetProperty("workflowInstructions", out var prompt)
                ? prompt.GetString()! : DefaultInstructions
        };
    }

    internal string Render()
    {
        return $$"""
            ---
            tracker:
              kind: github
              endpoint: https://api.github.com/graphql
              api_key: $GITHUB_TOKEN
              owner: {{YamlQuote(Owner)}}
              repo: {{YamlQuote(Repo)}}
              milestone: null
              include_pull_requests: true
              labels: {{JsonSerializer.Serialize(Labels)}}
              active_states:
                - Open
                - In Progress
              terminal_states:
                - Closed
            polling:
              interval_ms: {{PollIntervalMs}}
            agent:
              max_concurrent_agents: {{MaxAgents}}
              max_turns: {{MaxTurns}}
              max_retry_backoff_ms: 300000
              max_concurrent_agents_by_state: {}
            server:
              port: {{Port?.ToString(CultureInfo.InvariantCulture) ?? "null"}}
            codex:
              command: {{CodexCommand}}
              turn_timeout_ms: {{TurnTimeoutMs}}
              approval_policy: never
              thread_sandbox: {{Sandbox}}
              turn_sandbox_policy: {{Sandbox}}
              read_timeout_ms: 5000
              stall_timeout_ms: {{StallTimeoutMs}}
            workspace:
              root: {{WorkspaceRoot}}
              shared_clone_path: {{WorkspaceRoot}}/repo
              worktrees_root: {{WorkspaceRoot}}/worktrees
              base_branch: {{YamlQuote(BaseBranch)}}
              remote_url: {{YamlQuote($"https://github.com/{Owner}/{Repo}.git")}}
            hooks:
              after_create: null
              before_run: null
              after_run: null
              before_remove: null
              timeout_ms: 60000
            ---

            {{Instructions}}
            """;
    }

    private static string YamlQuote(string value)
    {
        return $"'{value.Replace("'", "''", StringComparison.Ordinal)}'";
    }
}
