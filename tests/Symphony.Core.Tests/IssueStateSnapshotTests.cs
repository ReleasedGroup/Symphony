using Symphony.Core.Models;

namespace Symphony.Core.Tests;

public sealed class IssueStateSnapshotTests
{
    [Theory]
    [InlineData("Open", true, true)]
    [InlineData("Open", false, false)]
    [InlineData("Closed", true, false)]
    [InlineData("Closed", false, false)]
    public void ExecutionEligibilityRequiresActiveStateAndCandidateFilters(string state, bool matchesFilters, bool expected)
    {
        Assert.Equal(expected, new NormalizedIssue("issue-1", "#1", "Title", null, null, state, null, null, null, [], [], [], null, null, matchesFilters)
            .IsExecutionEligible(["Open"], [], ["Closed"]));
    }
}
