using System.Security.Cryptography;
using System.Text;
using Microsoft.EntityFrameworkCore;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;
using Symphony.Infrastructure.Workflows;
using Symphony.Infrastructure.Workflows.Models;

namespace Symphony.Host.Services;

internal static class ProjectAppearance
{
    internal sealed record Colour(string Id, string Name, string Hex);
    internal sealed record Edit(string ProjectId, string ExpectedColour, string PrimaryColour);
    private sealed record Project(string Id, string Repository);

    private const string DefaultColour = "forest";
    private static readonly Colour[] Colours =
    [
        new(DefaultColour, "Forest", "#247956"), new("teal", "Teal", "#087e80"),
        new("ocean", "Ocean", "#1976a0"), new("cobalt", "Cobalt", "#4166bb"),
        new("violet", "Violet", "#8056ae"), new("plum", "Plum", "#9a4687"),
        new("rose", "Rose", "#b64567"), new("terracotta", "Terracotta", "#ad5840"),
        new("amber", "Amber", "#a37122"), new("olive", "Olive", "#70813c")
    ];

    internal static void Map(WebApplication app)
    {
        var routes = app.MapGroup("/api/v1/appearance");
        routes.MapGet("", ReadAsync);
        routes.MapPut("", SaveAsync).AddEndpointFilter(OperatorAccess.Filter);
    }

    private static async Task<IResult> ReadAsync(HttpContext http, IWorkflowDefinitionProvider workflows,
        SymphonyDbContext db, CancellationToken ct)
    {
        http.Response.Headers.CacheControl = "no-store";
        var project = await CurrentProjectAsync(workflows, ct);
        if (project is null) return Unavailable();
        var colour = await db.ProjectAppearances.Where(x => x.ProjectId == project.Id)
            .Select(x => x.PrimaryColour).SingleOrDefaultAsync(ct);
        return State(project, colour ?? DefaultColour, http.Request);
    }

    private static async Task<IResult> SaveAsync(Edit edit, HttpContext http, IWorkflowDefinitionProvider workflows,
        SymphonyDbContext db, CancellationToken ct)
    {
        if (!Colours.Any(colour => colour.Id == edit.PrimaryColour) ||
            !Colours.Any(colour => colour.Id == edit.ExpectedColour))
            return Results.BadRequest(new { error = new { code = "invalid_project_colour", message = "Choose a colour from the project palette." } });

        var project = await CurrentProjectAsync(workflows, ct);
        if (project is null) return Unavailable();
        if (project.Id != edit.ProjectId)
            return Results.Conflict(new { error = new { code = "project_changed", message = "The configured repository changed. Reopen Project colour for the current repository." } });

        await using var transaction = await db.Database.BeginTransactionAsync(ct);
        var row = await db.ProjectAppearances.FindAsync([project.Id], ct);
        var current = row?.PrimaryColour ?? DefaultColour;
        if (current == edit.PrimaryColour) return State(project, current, http.Request);
        if (current != edit.ExpectedColour)
            return Results.Conflict(new { error = new { code = "project_colour_changed", message = "Another operator changed the project colour. Review the latest selection and try again." } });

        if (row is null)
            db.ProjectAppearances.Add(new ProjectAppearanceEntity { ProjectId = project.Id, PrimaryColour = edit.PrimaryColour });
        else
            row.PrimaryColour = edit.PrimaryColour;
        await db.SaveChangesAsync(ct);
        await transaction.CommitAsync(ct);
        return State(project, edit.PrimaryColour, http.Request);
    }

    private static async Task<Project?> CurrentProjectAsync(IWorkflowDefinitionProvider workflows, CancellationToken ct)
    {
        WorkflowDefinition workflow;
        try { workflow = await workflows.GetCurrentAsync(ct); }
        catch (WorkflowLoadException) { return null; }
        var tracker = workflow.Runtime.Tracker;
        if (string.IsNullOrWhiteSpace(tracker.Owner) || string.IsNullOrWhiteSpace(tracker.Repo)) return null;

        var repo = $"{tracker.Owner}/{tracker.Repo}";
        var server = Uri.TryCreate(tracker.Endpoint, UriKind.Absolute, out var uri)
            ? uri.GetComponents(UriComponents.SchemeAndServer | UriComponents.Path, UriFormat.UriEscaped).TrimEnd('/')
            : tracker.Endpoint;
        var id = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes($"{server}\n{repo.ToLowerInvariant()}")));
        return new Project(id, repo);
    }

    private static IResult State(Project project, string colour, HttpRequest request) => Results.Ok(new
    {
        projectId = project.Id, repository = project.Repository, primaryColour = colour, colours = Colours,
        canEdit = OperatorAccess.IsAllowed(request, write: false)
    });

    private static IResult Unavailable() => Results.Json(new { error = new
    {
        code = "project_unavailable", message = "Configure a tracker repository to choose its project colour."
    } }, statusCode: StatusCodes.Status503ServiceUnavailable);
}
