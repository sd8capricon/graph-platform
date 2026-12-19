namespace GraphPlatform.Api.Models;

/// <summary>
/// A durable graph-cleanup request created when the API hard-deletes a Knowledge Base or an
/// organization. It deliberately has no foreign keys: the API rows are deleted in the same
/// transaction, so this outbox row is what survives for the ingestion worker to process.
/// </summary>
public class CleanupJob
{
    /// <summary>Maximum length of the id and other string columns.</summary>
    public const int IdMaxLength = 255;

    /// <summary>Stable resource id.</summary>
    public string Id { get; set; } = string.Empty;

    /// <summary>Organization whose graph/side-table rows to clean.</summary>
    public string OrganizationId { get; set; } = string.Empty;

    /// <summary>The Knowledge Base whose claims to release, or null for whole-organization cleanup.</summary>
    public string? KnowledgeBaseId { get; set; }

    /// <summary>Apache Age graph to clean.</summary>
    public string GraphName { get; set; } = string.Empty;

    /// <summary>Whether this removes one Knowledge Base's claim or the whole organization graph.</summary>
    public CleanupJobKind Kind { get; set; } = CleanupJobKind.KnowledgeBase;

    /// <summary>Current lifecycle status.</summary>
    public CleanupJobStatus Status { get; set; } = CleanupJobStatus.Queued;

    /// <summary>Terminal error message, set when Status is Failed.</summary>
    public string? Error { get; set; }

    /// <summary>When the cleanup request was created (UTC).</summary>
    public DateTimeOffset CreatedAtUtc { get; set; }

    /// <summary>When the worker claimed the request (UTC).</summary>
    public DateTimeOffset? StartedAtUtc { get; set; }

    /// <summary>When the request reached a terminal status (UTC).</summary>
    public DateTimeOffset? CompletedAtUtc { get; set; }
}

/// <summary>What a <see cref="CleanupJob"/> removes.</summary>
public enum CleanupJobKind
{
    /// <summary>Release one deleted Knowledge Base's graph claims and side-table rows.</summary>
    KnowledgeBase,

    /// <summary>Drop the deleted organization's whole graph and side-table rows.</summary>
    Organization,
}

/// <summary>Lifecycle states for a <see cref="CleanupJob"/>.</summary>
public enum CleanupJobStatus
{
    /// <summary>Created by the API, awaiting the worker's dispatcher.</summary>
    Queued,

    /// <summary>Claimed by the worker and in progress.</summary>
    Running,

    /// <summary>Graph and side-table cleanup completed.</summary>
    Completed,

    /// <summary>Cleanup failed terminally.</summary>
    Failed,
}
