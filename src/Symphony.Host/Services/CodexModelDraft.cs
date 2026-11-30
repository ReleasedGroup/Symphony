using Symphony.Infrastructure.Agent.Codex;
using Tomlyn.Model;
using Tomlyn.Syntax;

namespace Symphony.Host.Services;

internal sealed class CodexModelDraft(string text)
{
    internal sealed record Selection(string? Model, string? ReasoningEffort)
    {
        internal void Validate(IReadOnlyList<CodexModelOption> options)
        {
            var selected = Model is null ? options.FirstOrDefault(m => m.IsDefault) : options.FirstOrDefault(m => m.Model == Model);
            if (Model is not null && selected is null)
                throw new InvalidDataException("Choose a model from the current Codex catalog.");
            if (ReasoningEffort is not null && selected?.ReasoningEfforts.Any(e => e.Effort == ReasoningEffort) != true)
                throw new InvalidDataException("Choose a reasoning level supported by this model.");
        }
    }

    private readonly (DocumentSyntax Syntax, TomlTable Table) document = ConfigText.ParseToml(text);

    internal Selection Read()
    {
        string? Setting(string key) => !document.Table.TryGetValue(key, out var value) ? null : value as string
            ?? throw new InvalidDataException($"Set {key} to a string in the TOML source.");
        return new(Setting("model"), Setting("model_reasoning_effort"));
    }

    internal string Apply(Selection current, Selection next)
    {
        string newline = text.Contains("\r\n", StringComparison.Ordinal) ? "\r\n" : "\n";
        var edits = new List<(int Start, int End, string Replacement)>();
        var additions = new List<string>();
        Change("model", current.Model, next.Model);
        Change("model_reasoning_effort", current.ReasoningEffort, next.ReasoningEffort);
        if (additions.Count > 0)
        {
            // Insert before the first TOML declaration, after any introductory comments.
            var first = document.Syntax.KeyValues.FirstOrDefault()?.Span.Offset ?? document.Syntax.Tables.FirstOrDefault()?.Span.Offset;
            int start = first is int offset ? LineStart(offset) : text.Length;
            string gap = start > 0 && text[start - 1] != '\n' ? newline : "";
            edits.Add((start, start, gap + string.Join(newline, additions) + newline));
        }

        var result = text;
        foreach (var (start, end, replacement) in edits.OrderByDescending(edit => edit.Start).ThenByDescending(edit => edit.End))
            result = result.Remove(start, end - start).Insert(start, replacement);
        return result;

        void Change(string key, string? original, string? value)
        {
            if (value == original) return;
            var field = document.Syntax.KeyValues.FirstOrDefault(item => item.Key is { } name && !name.DotKeys.Any() &&
                (name.Key switch { BareKeySyntax bare => bare.Key?.Text, StringValueSyntax quoted => quoted.Value, _ => null }) == key);
            string literal = value is null ? "" : new StringValueSyntax(value).Token!.Text!;
            if (field?.Value is null)
            {
                if (value is not null) additions.Add($"{key} = {literal}");
                return;
            }
            int start = field.Value.Span.Offset, end = start + field.Value.Span.Length;
            if (value is not null)
            {
                edits.Add((start, end, literal));
                return;
            }
            // A trailing comment belongs to the operator. Keep it as a comment when clearing the override.
            int nextLine = text.IndexOf('\n', end);
            nextLine = nextLine < 0 ? text.Length : nextLine + 1;
            int comment = text.IndexOf('#', end, nextLine - end);
            edits.Add(comment < 0 ? (LineStart(field.Span.Offset), nextLine, "") : (field.Span.Offset, comment, ""));
        }
    }

    private int LineStart(int offset) => offset == 0 ? 0 : text.LastIndexOf('\n', offset - 1) + 1;
}
