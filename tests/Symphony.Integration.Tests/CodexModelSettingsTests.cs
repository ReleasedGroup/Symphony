using System.Text.Json;
using Symphony.Host.Services;
using Symphony.Infrastructure.Agent.Codex;

namespace Symphony.Integration.Tests;

[Trait("Spec", "17.5")]
public sealed class CodexModelSettingsTests
{
    [Fact]
    public void CatalogPreservesModelSlugsAndTheirOwnReasoningLevels()
    {
        using var response = JsonDocument.Parse("""
            {"result":{"data":[
              {"id":"preset","model":"model-a","displayName":"Model A","isDefault":true,"defaultReasoningEffort":"high",
               "supportedReasoningEfforts":[{"reasoningEffort":"high","description":"Deep thinking"},{"reasoningEffort":"high"},{}]},
              {"id":"model-b","supportedReasoningEfforts":[{"reasoningEffort":"low"}]},
              {"id":"older-model"}],"nextCursor":"more"}}
            """);
        var page = CodexModelSelector.ParsePage(response.RootElement)!;
        Assert.Equal("more", page.NextCursor);
        var options = page.Models;
        Assert.Equal("Model A", options[0].DisplayName);
        Assert.Equal("high", options[0].DefaultReasoningEffort);
        Assert.Equal(new CodexReasoningOption("high", "Deep thinking"), Assert.Single(options[0].ReasoningEfforts));
        Assert.Empty(options[2].ReasoningEfforts);
        Assert.Null(CodexModelSelector.SelectOverride([page], "model-a"));
        Assert.Equal("model-a", CodexModelSelector.SelectOverride([page], "missing"));
        new CodexModelDraft.Selection(null, "high").Validate(options);
        new CodexModelDraft.Selection("older-model", null).Validate(options);
        Assert.Throws<InvalidDataException>(() => new CodexModelDraft.Selection(null, "low").Validate(options));
        Assert.Throws<InvalidDataException>(() => new CodexModelDraft.Selection("model-b", "high").Validate(options));
        Assert.Throws<InvalidDataException>(() => new CodexModelDraft.Selection("unknown", null).Validate(options));
    }

    [Fact]
    public void ChangesOnlyRootStringsAndPreservesCommentsAndOtherDraftEdits()
    {
        const string rest = "[profiles.other]\r\nmodel = 'untouched'\r\n[mcp_servers.docs]\r\nurl = 'https://example.com/mcp'";
        const string original = "# 🚀 draft\r\n  'model' = '''old'''   # my model\r\n\"model_reasoning_effort\"= 'low'\r\n" + rest;
        var draft = new CodexModelDraft(original);
        var current = draft.Read();
        Assert.Equal(new("old", "low"), current);
        Assert.Equal(original, draft.Apply(current, current));
        var changed = draft.Apply(current, new("new", "high"));
        Assert.Equal("# 🚀 draft\r\n  'model' = \"new\"   # my model\r\n\"model_reasoning_effort\"= \"high\"\r\n" + rest, changed);
        var updated = new CodexModelDraft(changed);
        string cleared = updated.Apply(updated.Read(), new(null, null));
        Assert.Equal("# 🚀 draft\r\n  # my model\r\n" + rest, cleared);
        Assert.Equal(new(null, null), new CodexModelDraft(cleared).Read());
    }

    [Theory]
    [InlineData("", "")]
    [InlineData("# only a comment", "# only a comment\n")]
    [InlineData("# keep first\n[mcp_servers.docs]\nmodel = 'nested'\n", "# keep first\n")]
    [InlineData("model_reasoning_effort = 'low'\n", "")]
    public void AddsModelBeforeAnyTableAndClearsAnOverlappingOverride(string source, string prefix)
    {
        var draft = new CodexModelDraft(source);
        var requested = new CodexModelDraft.Selection("model-🌗", null);
        var result = draft.Apply(draft.Read(), requested);
        Assert.StartsWith(prefix + "model = \"model-🌗\"\n", result);
        Assert.DoesNotContain("model_reasoning_effort", result);
        if (source.Contains("[mcp_servers.docs]")) Assert.EndsWith("[mcp_servers.docs]\nmodel = 'nested'\n", result);
        Assert.Equal(requested, new CodexModelDraft(result).Read());
    }

    [Theory]
    [InlineData("model = [")]
    [InlineData("model = 7")]
    [InlineData("model = 'x'\nmodel = 'y'")]
    public void RejectsMalformedDrafts(string text) =>
        Assert.Throws<InvalidDataException>(() => new CodexModelDraft(text).Read());

    [Fact]
    public void PickerPreservesTheEditorsMaskedMcpCredentials()
    {
        const string source = "[mcp_servers.docs.http_headers]\nAuthorization = 'private-test-value'\n";
        var original = new ConfigText(source, true);
        var (masked, hasSecret) = original.Mask();
        Assert.True(hasSecret);
        var draft = new CodexModelDraft(masked);
        var updated = draft.Apply(draft.Read(), new("example", "high"));
        Assert.DoesNotContain("private-test-value", updated);
        Assert.Contains(ConfigText.KeepSecret, updated);
        var restored = new ConfigText(updated, true).RestoreFrom(original);
        Assert.Contains("private-test-value", restored);
        Assert.Equal(new("example", "high"), new CodexModelDraft(restored).Read());
    }
}
