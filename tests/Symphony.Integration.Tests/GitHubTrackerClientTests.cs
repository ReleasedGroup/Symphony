using System.Net;
using System.Text;
using Symphony.Core.Models;
using Symphony.Infrastructure.Tracker.GitHub;

namespace Symphony.Integration.Tests;

public sealed class GitHubTrackerClientTests
{
    [Fact]
    [Trait("Spec", "17.3")]
    public async Task RefreshDistinguishesMissingAndMalformedNodes()
    {
        var query = new TrackerQuery("https://example.invalid/graphql", "fixture", "org", "repo", ["Open"], [], null);
        using var http = new HttpClient(new StaticJsonHandler("""{"data":{"nodes":[null]}}"""));
        Assert.Empty(await new GitHubTrackerClient(http).FetchIssuesByIdsAsync(query, ["opaque"]));
        using var broken = new HttpClient(new StaticJsonHandler("""
            {"data":{"nodes":[{"id":"opaque","number":1,"title":"Fixture",
              "repository":{"owner":{"login":"org"},"name":"repo"}}]}}
            """));
        var client = new GitHubTrackerClient(broken);
        Assert.Empty(await client.FetchIssuesByIdsAsync(query, []));
        Assert.Empty(await client.FetchIssuesByStatesAsync(query, []));
        var error = await Assert.ThrowsAsync<GitHubTrackerException>(() => client.FetchIssuesByIdsAsync(query, ["opaque"]));
        Assert.Equal("github_invalid_issue", error.Code);
    }

    [Theory]
    [InlineData("symphony-test", "Sprint 1", true)]
    [InlineData("SYMPHONY-TEST", "7", true)]
    [InlineData("removed", "Sprint 1", false)]
    [InlineData("symphony-test,missing", "Sprint 1", false)]
    [InlineData("symphony-test", "Sprint 2", false)]
    [InlineData("", null, true)]
    [Trait("Spec", "17.3")]
    public async Task FetchIssuesByIdsAsync_ShouldApplyCandidateLabelAndMilestoneSemantics(
        string labels, string? milestone, bool expected)
    {
        const string payload = """
            {"data":{"nodes":[{"id":"I_1","number":1,"title":"Fixture","state":"OPEN",
              "repository":{"name":"symphony","owner":{"login":"released"}},
              "labels":{"nodes":[{"name":"symphony-test"}]},
              "milestone":{"title":"Sprint 1","number":7}}]}}
            """;
        using var httpClient = new HttpClient(new StaticJsonHandler(payload));
        var client = new GitHubTrackerClient(httpClient);
        var query = new TrackerQuery("https://api.github.com/graphql", "token", "released", "symphony",
            ["Open"], labels.Split(',', StringSplitOptions.RemoveEmptyEntries), milestone);

        var snapshot = Assert.Single(await client.FetchIssuesByIdsAsync(query, ["I_1"]));

        Assert.Equal("Open", snapshot.State);
        Assert.Equal(expected, snapshot.IsExecutionEligible(query.ActiveStates, query.Labels, query.TerminalStates));
    }

    [Fact]
    public async Task FetchCandidateIssuesAsync_ShouldApplyMilestoneAndLabelFilters()
    {
        const string payload = """
            {
              "data": {
                "repository": {
                  "issues": {
                    "pageInfo": {
                      "hasNextPage": false,
                      "endCursor": null
                    },
                    "nodes": [
                      {
                        "id": "I_001",
                        "number": 101,
                        "title": "Issue one",
                        "body": "Body one",
                        "state": "OPEN",
                        "url": "https://example/1",
                        "createdAt": "2026-03-05T00:00:00Z",
                        "updatedAt": "2026-03-05T01:00:00Z",
                        "milestone": { "title": "Sprint 1", "number": 1 },
                        "labels": { "nodes": [ { "name": "backend" }, { "name": "priority1" } ] },
                        "linkedBranches": {
                          "nodes": [
                            {
                              "ref": { "name": "feature/issue-101" }
                            }
                          ]
                        },
                        "closedByPullRequestsReferences": {
                          "nodes": [
                            {
                              "id": "PR_1",
                              "number": 501,
                              "state": "OPEN",
                              "url": "https://example/pr/1",
                              "headRefName": "feature/1",
                              "baseRefName": "main"
                            }
                          ]
                        },
                        "blockedBy": {
                          "nodes": [
                            {
                              "id": "I_099",
                              "number": 99,
                              "state": "OPEN"
                            }
                          ]
                        }
                      },
                      {
                        "id": "I_002",
                        "number": 102,
                        "title": "Issue two",
                        "body": "Body two",
                        "state": "OPEN",
                        "url": "https://example/2",
                        "createdAt": "2026-03-05T00:00:00Z",
                        "updatedAt": "2026-03-05T01:00:00Z",
                        "milestone": { "title": "Sprint 2", "number": 2 },
                        "labels": { "nodes": [ { "name": "frontend" } ] },
                        "linkedBranches": { "nodes": [] },
                        "closedByPullRequestsReferences": { "nodes": [] },
                        "blockedBy": { "nodes": [] }
                      }
                    ]
                  }
                }
              }
            }
            """;

        using var httpClient = new HttpClient(new StaticJsonHandler(payload))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var issues = await client.FetchCandidateIssuesAsync(new TrackerQuery(
            Endpoint: "https://api.github.com/graphql",
            ApiKey: "token",
            Owner: "released",
            Repo: "symphony",
            ActiveStates: ["Open", "In Progress"],
            Labels: ["backend"],
            Milestone: "Sprint 1"));

        var issue = Assert.Single(issues);
        Assert.Equal("#101", issue.Identifier);
        Assert.Equal("Issue one", issue.Title);
        Assert.Equal("Open", issue.State);
        Assert.Equal("feature/issue-101", issue.BranchName);
        Assert.Equal("Sprint 1", issue.Milestone);
        Assert.Contains("backend", issue.Labels);
        Assert.Single(issue.PullRequests);
        Assert.Collection(
            issue.BlockedBy,
            blocker =>
            {
                Assert.Equal("I_099", blocker.Id);
                Assert.Equal("#99", blocker.Identifier);
                Assert.Equal("Open", blocker.State);
            });
    }

    [Fact]
    public async Task FetchCandidateIssuesAsync_ShouldOmitPullRequestMetadataWhenDisabled()
    {
        const string payload = """
            {
              "data": {
                "repository": {
                  "issues": {
                    "pageInfo": {
                      "hasNextPage": false,
                      "endCursor": null
                    },
                    "nodes": [
                      {
                        "id": "I_001",
                        "number": 101,
                        "title": "Issue one",
                        "body": "Body one",
                        "state": "OPEN",
                        "url": "https://example/1",
                        "createdAt": "2026-03-05T00:00:00Z",
                        "updatedAt": "2026-03-05T01:00:00Z",
                        "milestone": null,
                        "labels": { "nodes": [] },
                        "linkedBranches": {
                          "nodes": [
                            {
                              "ref": { "name": "feature/linked-branch" }
                            }
                          ]
                        },
                        "blockedBy": { "nodes": [] }
                      }
                    ]
                  }
                }
              }
            }
            """;

        var handler = new CapturingJsonHandler(payload);
        using var httpClient = new HttpClient(handler)
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var issues = await client.FetchCandidateIssuesAsync(new TrackerQuery(
            Endpoint: "https://api.github.com/graphql",
            ApiKey: "token",
            Owner: "released",
            Repo: "symphony",
            ActiveStates: ["Open"],
            Labels: [],
            Milestone: null,
            IncludePullRequests: false));

        var issue = Assert.Single(issues);
        Assert.Empty(issue.PullRequests);
        Assert.Equal("feature/linked-branch", issue.BranchName);
        Assert.Contains("@include(if: $includePullRequests)", handler.RequestBody, StringComparison.Ordinal);
        Assert.Contains("\"includePullRequests\":false", handler.RequestBody, StringComparison.OrdinalIgnoreCase);
    }

    [Theory]
    [InlineData("Closed")]
    [InlineData("Done")]
    [InlineData("Resolved")]
    [InlineData("Completed")]
    public async Task FetchIssuesByStatesAsync_ShouldReturnIssuesMatchingRequestedStates(string requestedState)
    {
        const string payload = """
            {
              "data": {
                "repository": {
                  "issues": {
                    "pageInfo": {
                      "hasNextPage": false,
                      "endCursor": null
                    },
                    "nodes": [
                      {
                        "id": "I_010",
                        "number": 110,
                        "title": "Open issue",
                        "body": "Body open",
                        "state": "OPEN",
                        "url": "https://example/10",
                        "createdAt": "2026-03-05T00:00:00Z",
                        "updatedAt": "2026-03-05T01:00:00Z",
                        "milestone": null,
                        "labels": { "nodes": [] },
                        "linkedBranches": { "nodes": [] },
                        "closedByPullRequestsReferences": { "nodes": [] },
                        "blockedBy": { "nodes": [] }
                      },
                      {
                        "id": "I_011",
                        "number": 111,
                        "title": "Closed issue",
                        "body": "Body closed",
                        "state": "CLOSED",
                        "url": "https://example/11",
                        "createdAt": "2026-03-05T00:00:00Z",
                        "updatedAt": "2026-03-05T01:00:00Z",
                        "milestone": null,
                        "labels": { "nodes": [] },
                        "linkedBranches": { "nodes": [] },
                        "closedByPullRequestsReferences": { "nodes": [] },
                        "blockedBy": { "nodes": [] }
                      }
                    ]
                  }
                }
              }
            }
            """;

        using var httpClient = new HttpClient(new StaticJsonHandler(payload))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var issues = await client.FetchIssuesByStatesAsync(
            new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: ["backend"],
                Milestone: "Sprint 1"),
            states: [requestedState]);

        var issue = Assert.Single(issues);
        Assert.Equal("#111", issue.Identifier);
        Assert.Equal("Closed", issue.State);
    }

    [Fact]
    public async Task FetchCandidateIssuesAsync_ShouldFailWhenNextPageCursorMissing()
    {
        const string payload = """
            {
              "data": {
                "repository": {
                  "issues": {
                    "pageInfo": {
                      "hasNextPage": true,
                      "endCursor": null
                    },
                    "nodes": []
                  }
                }
              }
            }
            """;

        using var httpClient = new HttpClient(new StaticJsonHandler(payload))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var ex = await Assert.ThrowsAsync<GitHubTrackerException>(() =>
            client.FetchCandidateIssuesAsync(new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null)));

        Assert.Equal("github_missing_end_cursor", ex.Code);
    }

    [Fact]
    public async Task FetchIssuesByIdsAsync_ShouldReturnOnlyScopedIssueStates()
    {
        const string payload = """
            {
              "data": {
                "nodes": [
                  {
                    "id": "I_100",
                    "number": 100, "title": "Fixture",
                    "state": "OPEN",
                    "repository": {
                      "name": "symphony",
                      "owner": { "login": "released" }
                    }
                  },
                  {
                    "id": "I_200",
                    "number": 200, "title": "Fixture",
                    "state": "CLOSED",
                    "repository": {
                      "name": "symphony",
                      "owner": { "login": "released" }
                    }
                  },
                  {
                    "id": "I_999",
                    "state": "CLOSED",
                    "repository": {
                      "name": "other",
                      "owner": { "login": "released" }
                    }
                  }
                ]
              }
            }
            """;

        using var httpClient = new HttpClient(new StaticJsonHandler(payload))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var states = await client.FetchIssuesByIdsAsync(
            new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null),
            issueIds: ["I_200", "I_100", "I_999", "I_404"]);

        Assert.Collection(
            states,
            state =>
            {
                Assert.Equal("I_200", state.Id);
                Assert.Equal("Closed", state.State);
                Assert.Equal("#200", state.Identifier);
            },
            state =>
            {
                Assert.Equal("I_100", state.Id);
                Assert.Equal("Open", state.State);
                Assert.Equal("#100", state.Identifier);
            });
    }

    [Fact]
    public async Task FetchIssuesByStatesAsync_ShouldReturnImmediatelyWhenStateFilterIsEmpty()
    {
        var handler = new CountingHandler();
        using var httpClient = new HttpClient(handler)
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var issues = await client.FetchIssuesByStatesAsync(
            new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null),
            states: []);

        Assert.Empty(issues);
        Assert.Equal(0, handler.RequestCount);
    }

    [Theory]
    [InlineData(HttpStatusCode.BadGateway, "github_api_status")]
    [InlineData(HttpStatusCode.Unauthorized, "github_api_status")]
    public async Task FetchCandidateIssuesAsync_ShouldMapNonSuccessStatusCodes(HttpStatusCode statusCode, string expectedCode)
    {
        using var httpClient = new HttpClient(new StaticStatusCodeHandler(statusCode))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var ex = await Assert.ThrowsAsync<GitHubTrackerException>(() =>
            client.FetchCandidateIssuesAsync(new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null)));

        Assert.Equal(expectedCode, ex.Code);
    }

    [Fact]
    public async Task FetchCandidateIssuesAsync_ShouldMapGraphQlErrors()
    {
        const string payload = """
            {
              "errors": [
                { "message": "boom" }
              ]
            }
            """;

        using var httpClient = new HttpClient(new StaticJsonHandler(payload))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var ex = await Assert.ThrowsAsync<GitHubTrackerException>(() =>
            client.FetchCandidateIssuesAsync(new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null)));

        Assert.Equal("github_graphql_errors", ex.Code);
    }

    [Fact]
    public async Task FetchCandidateIssuesAsync_ShouldMapMalformedPayloads()
    {
        const string payload = """
            {
              "data": {
                "repository": {
                  "issues": "not-an-object"
                }
              }
            }
            """;

        using var httpClient = new HttpClient(new StaticJsonHandler(payload))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var ex = await Assert.ThrowsAsync<GitHubTrackerException>(() =>
            client.FetchCandidateIssuesAsync(new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null)));

        Assert.Equal("github_unknown_payload", ex.Code);
    }

    [Fact]
    public async Task ExecuteGitHubGraphQlAsync_ShouldReturnSuccessForSingleOperation()
    {
        const string payload = """
            {
              "data": {
                "viewer": {
                  "login": "nick"
                }
              }
            }
            """;

        using var httpClient = new HttpClient(new StaticJsonHandler(payload))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var result = await client.ExecuteGitHubGraphQlAsync(
            new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null),
            "query { viewer { login } }",
            null);

        Assert.True(result.Success);
        Assert.Contains("\"viewer\"", result.PayloadJson, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task ExecuteGitHubGraphQlAsync_ShouldPreserveGraphQlErrorBody()
    {
        const string payload = """
            {
              "errors": [
                { "message": "boom" }
              ]
            }
            """;

        using var httpClient = new HttpClient(new StaticJsonHandler(payload))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var result = await client.ExecuteGitHubGraphQlAsync(
            new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null),
            "query { viewer { login } }",
            null);

        Assert.False(result.Success);
        Assert.Equal("github_graphql_errors", result.ErrorCode);
        Assert.Contains("\"errors\"", result.PayloadJson, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public async Task ExecuteGitHubGraphQlAsync_ShouldRejectMultipleOperations()
    {
        using var httpClient = new HttpClient(new StaticJsonHandler("{\"data\":{}}"))
        {
            BaseAddress = new Uri("https://api.github.com/graphql")
        };

        var client = new GitHubTrackerClient(httpClient);
        var result = await client.ExecuteGitHubGraphQlAsync(
            new TrackerQuery(
                Endpoint: "https://api.github.com/graphql",
                ApiKey: "token",
                Owner: "released",
                Repo: "symphony",
                ActiveStates: ["Open"],
                Labels: [],
                Milestone: null),
            "query One { viewer { login } } mutation Two { closeIssue(input: {}) { clientMutationId } }",
            null);

        Assert.False(result.Success);
        Assert.Equal("invalid_graphql_document", result.ErrorCode);
    }

    private sealed class StaticJsonHandler(string json) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var response = new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(json, Encoding.UTF8, "application/json")
            };
            return Task.FromResult(response);
        }
    }

    private sealed class CapturingJsonHandler(string json) : HttpMessageHandler
    {
        public string RequestBody { get; private set; } = string.Empty;

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            RequestBody = request.Content is null
                ? string.Empty
                : await request.Content.ReadAsStringAsync(cancellationToken);

            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(json, Encoding.UTF8, "application/json")
            };
        }
    }

    private sealed class CountingHandler : HttpMessageHandler
    {
        public int RequestCount { get; private set; }

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            RequestCount++;
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("{}", Encoding.UTF8, "application/json")
            });
        }
    }

    private sealed class StaticStatusCodeHandler(HttpStatusCode statusCode) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            return Task.FromResult(new HttpResponseMessage(statusCode)
            {
                Content = new StringContent(string.Empty, Encoding.UTF8, "application/json")
            });
        }
    }
}
