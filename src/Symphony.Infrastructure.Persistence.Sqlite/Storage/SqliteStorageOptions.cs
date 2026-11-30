namespace Symphony.Infrastructure.Persistence.Sqlite.Storage;

public sealed class SqliteStorageOptions
{
    public const string SectionName = "Persistence";
    public const string DefaultConnectionString = "Data Source=./data/symphony.db;Cache=Private;Mode=ReadWriteCreate";

    public string ConnectionString { get; init; } = DefaultConnectionString;
}
