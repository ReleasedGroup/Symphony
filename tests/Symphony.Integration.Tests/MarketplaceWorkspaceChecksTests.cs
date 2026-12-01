using System.Text.Json;
using Symphony.Core.Models;
using Symphony.Host.Services;

namespace Symphony.Integration.Tests;

public class MarketplaceWorkspaceChecksTests
{
    [Fact]
    [Trait("Spec", "9.6")]
    public void LongWorkspaceChecksDeferStallDetectionUntilTheirBrokerDeadline()
    {
        var checks = new MarketplaceWorkspaceChecks();
        var start = DateTimeOffset.UtcNow;
        void Report(string id, string name, string server = "symphony_workspace", string method = "item/started", int minutes = 0)
        {
            var item = new { id, type = "mcpToolCall", server, tool = "run_check", arguments = new { check = name } };
            checks.Observe(new AgentRunUpdate(method, start.AddMinutes(minutes), DataJson: JsonSerializer.Serialize(new { @params = new { item } })));
        }

        Report("node", "node_test");
        Report("external", "dotnet_test", "external_server");
        Assert.False(checks.IsPending(start));
        Report("first", "dotnet_build");
        Report("second", "dotnet_test", minutes: 1);
        Report("first", "dotnet_build", method: "item/completed");
        Assert.True(checks.IsPending(start.AddMinutes(15)));
        Report("second", "dotnet_test", minutes: 12);
        Assert.False(checks.IsPending(start.AddMinutes(16)));
        Report("third", "playwright_test", minutes: 17);
        Assert.True(checks.IsPending(start.AddMinutes(31)));
        Report("unit", "npm_script", minutes: 20);
        Assert.True(checks.IsPending(start.AddMinutes(34)));
        Report("unit", "npm_script", method: "item/completed", minutes: 34);
        Assert.False(checks.IsPending(start.AddMinutes(34)));
        checks.Observe(new AgentRunUpdate("turn_completed", start.AddMinutes(18)));
        Assert.False(checks.IsPending(start.AddMinutes(18)));
    }
}
