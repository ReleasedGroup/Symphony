using Microsoft.EntityFrameworkCore;
using Symphony.Infrastructure.Persistence.Sqlite;
using Symphony.Infrastructure.Persistence.Sqlite.Entities;

namespace Symphony.Host.Services;

internal static class DashboardEventPresentation
{
    // Filter before paging. For legacy completions with blank messages, use the
    // protocol payload to distinguish routine activity from tool outcomes.
    internal static IQueryable<EventLogEntity> Significant(SymphonyDbContext db) =>
        db.EventLog.FromSqlRaw("""
            SELECT * FROM event_log
            WHERE CASE
                WHEN EventName COLLATE NOCASE IN ('item/completed', 'turn/started')
                     AND Message COLLATE NOCASE = EventName THEN 0
                WHEN Level COLLATE NOCASE IN ('Warning', 'Error', 'Critical') THEN 1
                WHEN Level COLLATE NOCASE IN ('Trace', 'Debug') THEN 0
                WHEN EventName COLLATE NOCASE IN (
                    'thread/status/changed', 'thread/tokenUsage/updated', 'account/rateLimits/updated',
                    'rate_limits_updated', 'item/mcpToolCall/progress', 'serverRequest/resolved',
                    'approval_auto_approved', 'remoteControl/status/changed') OR EventName LIKE 'item/%delta' THEN 0
                WHEN EventName COLLATE NOCASE NOT IN ('other_message', 'item/started', 'item/completed') THEN 1
                WHEN trim(Message, char(9, 10, 11, 12, 13, 32)) <> '' AND Message COLLATE NOCASE <> EventName THEN 1
                WHEN EventName COLLATE NOCASE <> 'item/completed' THEN 0
                WHEN json_valid(DataJson) IS NOT 1 THEN 1
                WHEN json_extract(DataJson, '$.params.item.error') IS NOT NULL
                     OR json_extract(DataJson, '$.params.item.result.isError') THEN 1
                WHEN json_extract(DataJson, '$.params.item.type') IN ('reasoning', 'userMessage', 'webSearch')
                     AND coalesce(json_extract(DataJson, '$.params.item.status'), 'completed') = 'completed' THEN 0
                WHEN json_extract(DataJson, '$.params.item.type') = 'mcpToolCall'
                     AND json_extract(DataJson, '$.params.item.status') = 'completed'
                     AND json_extract(DataJson, '$.params.item.server') = 'symphony_workspace'
                     AND json_extract(DataJson, '$.params.item.tool') IN (
                         'read_file', 'list_directory', 'read_web', 'github_issue', 'github_pull_request',
                         'github_base_branch', 'list_tool_catalog', 'read_tool_config') THEN 0
                ELSE 1
            END
            """).AsNoTracking();

    public static string? GetVisibleMessage(string? eventName, string? message) =>
        IsFallbackOtherMessage(eventName, message) ? null : message;

    private static bool IsFallbackOtherMessage(string? eventName, string? message)
    {
        if (!string.Equals(eventName, "other_message", StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        return string.IsNullOrWhiteSpace(message) ||
               string.Equals(message, eventName, StringComparison.OrdinalIgnoreCase);
    }
}
