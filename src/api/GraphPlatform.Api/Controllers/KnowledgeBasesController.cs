using GraphPlatform.Api.Data;
using GraphPlatform.Api.Dtos;
using GraphPlatform.Api.Models;
using GraphPlatform.Api.Services;
using GraphPlatform.Api.Services.Cache;
using Microsoft.AspNetCore.Mvc;
using Microsoft.EntityFrameworkCore;

namespace GraphPlatform.Api.Controllers;

/// <summary>CRUD and lifecycle operations for an organization's Knowledge Bases.</summary>
/// <remarks>
/// Any organization member may read Knowledge Bases. Contributors and Organization Admins may author
/// them. A publish request moves an editable (<see cref="KnowledgeBaseState.Draft"/> or
/// <see cref="KnowledgeBaseState.Failed"/>) Knowledge Base to
/// <see cref="KnowledgeBaseState.Indexing"/> and writes an <see cref="IndexJob"/> row (plus one
/// <see cref="IndexFile"/> per uploaded file) that the ingestion worker's Celery Beat dispatcher
/// picks up — this API never talks to RabbitMQ directly; the worker moves it on to
/// <see cref="KnowledgeBaseState.Published"/> or <see cref="KnowledgeBaseState.Failed"/>. An
/// unpublish request moves a published or failed Knowledge Base to
/// <see cref="KnowledgeBaseState.Unpublishing"/> with an <see cref="IndexJobKind.Unpublish"/> job,
/// which the worker completes by removing its graph data and returning it to
/// <see cref="KnowledgeBaseState.Draft"/>. Files are managed by <see cref="KnowledgeBaseFilesController"/>; deleting a Knowledge Base
/// deletes its files' stored content as well as their rows.
/// </remarks>
[Route("api/organizations/{organizationId}/knowledge-bases")]
public class KnowledgeBasesController(
    AppDbContext db,
    OrganizationAccessService access,
    FileService files,
    IApiCache cache
) : ApiControllerBase
{
    private static readonly TimeSpan ReadCacheLifetime = TimeSpan.FromSeconds(30);
    private static readonly TimeSpan JobCacheLifetime = TimeSpan.FromSeconds(2);

    /// <summary>Lists Knowledge Bases belonging to the organization.</summary>
    [HttpGet]
    [ProducesResponseType<List<KnowledgeBaseDto>>(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<ActionResult<List<KnowledgeBaseDto>>> GetKnowledgeBases(
        string organizationId,
        CancellationToken cancellationToken
    )
    {
        if (await access.GetRoleAsync(UserId, organizationId, cancellationToken) is null)
        {
            return NotFound();
        }

        var cacheKey = ApiCacheKeys.KnowledgeBases(organizationId);
        var cached = await cache.GetAsync<List<KnowledgeBaseDto>>(cacheKey);
        if (cached is not null)
        {
            return Ok(cached);
        }

        var knowledgeBases = await db
            .KnowledgeBases.Include(knowledgeBase => knowledgeBase.Files)
            .Where(knowledgeBase => knowledgeBase.OrganizationId == organizationId)
            .OrderBy(knowledgeBase => knowledgeBase.Name)
            .ToListAsync(cancellationToken);

        var result = knowledgeBases.Select(knowledgeBase => knowledgeBase.ToDto()).ToList();
        await cache.SetAsync(cacheKey, result, ReadCacheLifetime);
        return Ok(result);
    }

    /// <summary>Returns one Knowledge Base belonging to the organization.</summary>
    [HttpGet("{knowledgeBaseId}")]
    [ProducesResponseType<KnowledgeBaseDto>(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<ActionResult<KnowledgeBaseDto>> GetKnowledgeBase(
        string organizationId,
        string knowledgeBaseId,
        CancellationToken cancellationToken
    )
    {
        if (await access.GetRoleAsync(UserId, organizationId, cancellationToken) is null)
        {
            return NotFound();
        }

        var cacheKey = ApiCacheKeys.KnowledgeBase(organizationId, knowledgeBaseId);
        var cached = await cache.GetAsync<KnowledgeBaseDto>(cacheKey);
        if (cached is not null)
        {
            return Ok(cached);
        }

        var knowledgeBase = await FindKnowledgeBaseAsync(
            organizationId,
            knowledgeBaseId,
            cancellationToken
        );

        if (knowledgeBase is null)
        {
            return NotFound();
        }

        var result = knowledgeBase.ToDto();
        await cache.SetAsync(cacheKey, result, ReadCacheLifetime);
        return Ok(result);
    }

    /// <summary>Creates a draft Knowledge Base.</summary>
    /// <param name="organizationId">Owning organization.</param>
    /// <param name="request">Resource metadata.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>201 with the created Knowledge Base, or 409 when its id is already in use.</returns>
    [HttpPost]
    [ProducesResponseType<KnowledgeBaseDto>(StatusCodes.Status201Created)]
    [ProducesResponseType<ValidationProblemDetails>(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType<ProblemDetails>(StatusCodes.Status409Conflict)]
    public async Task<ActionResult<KnowledgeBaseDto>> CreateKnowledgeBase(
        string organizationId,
        CreateKnowledgeBaseRequest request,
        CancellationToken cancellationToken
    )
    {
        var role = await access.GetRoleAsync(UserId, organizationId, cancellationToken);
        if (role is null)
        {
            return NotFound();
        }

        if (!OrganizationAccessService.CanAuthor(role))
        {
            return Forbid();
        }

        var id = request.Id?.Trim() ?? Guid.NewGuid().ToString();
        if (await db.KnowledgeBases.AnyAsync(candidate => candidate.Id == id, cancellationToken))
        {
            return Conflict(
                CreateProblem(
                    StatusCodes.Status409Conflict,
                    "A Knowledge Base with that id already exists."
                )
            );
        }

        var now = DateTimeOffset.UtcNow;
        var knowledgeBase = new KnowledgeBase
        {
            Id = id,
            OrganizationId = organizationId,
            Name = request.Name.Trim(),
            State = KnowledgeBaseState.Draft,
            CreatedAtUtc = now,
            UpdatedAtUtc = now,
        };

        db.KnowledgeBases.Add(knowledgeBase);
        try
        {
            await db.SaveChangesAsync(cancellationToken);
        }
        catch (DbUpdateException)
        {
            return Conflict(
                CreateProblem(
                    StatusCodes.Status409Conflict,
                    "A Knowledge Base with that id already exists."
                )
            );
        }
        await InvalidateKnowledgeBaseReadsAsync(organizationId, id);

        return CreatedAtAction(
            nameof(GetKnowledgeBase),
            new { organizationId, knowledgeBaseId = id },
            knowledgeBase.ToDto()
        );
    }

    /// <summary>Replaces an editable Knowledge Base's name.</summary>
    [HttpPut("{knowledgeBaseId}")]
    [ProducesResponseType<KnowledgeBaseDto>(StatusCodes.Status200OK)]
    [ProducesResponseType<ValidationProblemDetails>(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType<ProblemDetails>(StatusCodes.Status409Conflict)]
    public async Task<ActionResult<KnowledgeBaseDto>> UpdateKnowledgeBase(
        string organizationId,
        string knowledgeBaseId,
        UpdateKnowledgeBaseRequest request,
        CancellationToken cancellationToken
    )
    {
        var role = await access.GetRoleAsync(UserId, organizationId, cancellationToken);
        if (role is null)
        {
            return NotFound();
        }

        if (!OrganizationAccessService.CanAuthor(role))
        {
            return Forbid();
        }

        var knowledgeBase = await FindKnowledgeBaseAsync(
            organizationId,
            knowledgeBaseId,
            cancellationToken
        );
        if (knowledgeBase is null)
        {
            return NotFound();
        }

        if (!knowledgeBase.IsEditable)
        {
            return EditableOnlyConflict();
        }

        var name = request.Name.Trim();
        knowledgeBase.Name = name;
        knowledgeBase.UpdatedAtUtc = DateTimeOffset.UtcNow;

        await db.SaveChangesAsync(cancellationToken);
        await InvalidateKnowledgeBaseReadsAsync(organizationId, knowledgeBaseId);

        return Ok(knowledgeBase.ToDto());
    }

    /// <summary>Deletes an editable Knowledge Base.</summary>
    [HttpDelete("{knowledgeBaseId}")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType<ProblemDetails>(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> DeleteKnowledgeBase(
        string organizationId,
        string knowledgeBaseId,
        CancellationToken cancellationToken
    )
    {
        var role = await access.GetRoleAsync(UserId, organizationId, cancellationToken);
        if (role is null)
        {
            return NotFound();
        }

        if (!OrganizationAccessService.CanAuthor(role))
        {
            return Forbid();
        }

        var knowledgeBase = await FindKnowledgeBaseAsync(
            organizationId,
            knowledgeBaseId,
            cancellationToken
        );
        if (knowledgeBase is null)
        {
            return NotFound();
        }

        if (!knowledgeBase.IsEditable)
        {
            return EditableOnlyConflict();
        }

        // The link rows cascade, but File rows and their stored content do not: FileService deletes
        // the content first, so a failure part-way leaves the Knowledge Base in place to retry.
        await files.RemoveAsync(knowledgeBase.Files, cancellationToken);

        // A failed publish may have committed graph nodes/edges/schema before failing. A cleanup
        // row without a foreign key outlives the API rows so the worker releases that claim.
        if (knowledgeBase.State == KnowledgeBaseState.Failed)
        {
            db.CleanupJobs.Add(
                new CleanupJob
                {
                    Id = Guid.NewGuid().ToString(),
                    OrganizationId = organizationId,
                    KnowledgeBaseId = knowledgeBase.Id,
                    GraphName = GraphNames.ForOrganization(organizationId),
                    Kind = CleanupJobKind.KnowledgeBase,
                    Status = CleanupJobStatus.Queued,
                    CreatedAtUtc = DateTimeOffset.UtcNow,
                }
            );
        }

        db.KnowledgeBases.Remove(knowledgeBase);
        await db.SaveChangesAsync(cancellationToken);
        await InvalidateKnowledgeBaseReadsAsync(organizationId, knowledgeBaseId);

        return NoContent();
    }

    /// <summary>
    /// Submits an editable Knowledge Base for ingestion: moves it to <c>indexing</c> and writes the
    /// <see cref="IndexJob"/>/<see cref="IndexFile"/> rows the ingestion worker's dispatcher polls for.
    /// </summary>
    /// <param name="organizationId">Owning organization.</param>
    /// <param name="knowledgeBaseId">Knowledge Base to publish.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>
    /// 202 with the Knowledge Base (now <c>indexing</c>) and a <c>Location</c> header pointing at the
    /// new job, 409 when the Knowledge Base is not editable or has no files, 409 when the organization
    /// has no active embedding model, or 409 when another job is already active for it (the partial
    /// unique index on <c>index_job</c>).
    /// </returns>
    [HttpPost("{knowledgeBaseId}/publish")]
    [ProducesResponseType<KnowledgeBaseDto>(StatusCodes.Status202Accepted)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType<ProblemDetails>(StatusCodes.Status409Conflict)]
    public async Task<ActionResult<KnowledgeBaseDto>> PublishKnowledgeBase(
        string organizationId,
        string knowledgeBaseId,
        CancellationToken cancellationToken
    )
    {
        var role = await access.GetRoleAsync(UserId, organizationId, cancellationToken);
        if (role is null)
        {
            return NotFound();
        }

        if (!OrganizationAccessService.CanAuthor(role))
        {
            return Forbid();
        }

        var knowledgeBase = await FindKnowledgeBaseAsync(
            organizationId,
            knowledgeBaseId,
            cancellationToken
        );
        if (knowledgeBase is null)
        {
            return NotFound();
        }

        if (!knowledgeBase.IsEditable)
        {
            return Conflict(
                CreateProblem(
                    StatusCodes.Status409Conflict,
                    "Only a draft or failed Knowledge Base can be published.",
                    "Publishing changes the state to indexing."
                )
            );
        }

        if (knowledgeBase.Files.Count == 0)
        {
            return Conflict(
                CreateProblem(
                    StatusCodes.Status409Conflict,
                    "The Knowledge Base has no files to ingest.",
                    "Upload at least one file before publishing."
                )
            );
        }

        var organization = await db.Organizations.FirstAsync(
            candidate => candidate.Id == organizationId,
            cancellationToken
        );

        // The worker needs an active, embedding-capable model stamped on the job;
        // reject here rather than let the job fail asynchronously. Verify the
        // referenced row still exists and still declares embedding (an edit can
        // otherwise have removed the capability while the id stayed active).
        var activeModel = organization.ActiveEmbeddingModelId is null
            ? null
            : await db.ModelConfigs.FirstOrDefaultAsync(
                candidate =>
                    candidate.Id == organization.ActiveEmbeddingModelId
                    && candidate.OrganizationId == organizationId,
                cancellationToken
            );

        if (
            activeModel is null
            || !activeModel.Supports(ModelType.Embedding)
            || activeModel.EmbeddingDimension is null
        )
        {
            return Conflict(
                CreateProblem(
                    StatusCodes.Status409Conflict,
                    "The organization has no active embedding model.",
                    "An Organization Admin must choose an active embedding model in organization settings before publishing."
                )
            );
        }

        var job = new IndexJob
        {
            Id = Guid.NewGuid().ToString(),
            OrganizationId = organizationId,
            KnowledgeBaseId = knowledgeBase.Id,
            GraphName = GraphNames.ForOrganization(organizationId),
            Kind = IndexJobKind.Publish,
            Status = IndexJobStatus.Queued,
            TotalFiles = knowledgeBase.Files.Count,
            EmbeddingModelId = activeModel.Id,
            RequestedBy = UserId,
            CreatedAt = DateTimeOffset.UtcNow,
        };
        job.Files =
        [
            .. knowledgeBase.Files.Select(file => new IndexFile
            {
                Id = Guid.NewGuid().ToString(),
                IndexJobId = job.Id,
                FileId = file.Id,
                Status = IndexFileStatus.Pending,
            }),
        ];

        return await QueueJobAsync(
            knowledgeBase,
            job,
            KnowledgeBaseState.Indexing,
            cancellationToken
        );
    }

    /// <summary>
    /// Submits a published or failed Knowledge Base for removal of its graph data: moves it to
    /// <c>unpublishing</c> and writes an <see cref="IndexJobKind.Unpublish"/> <see cref="IndexJob"/>
    /// (with no files) that the ingestion worker's dispatcher polls for. The worker deletes the
    /// Knowledge Base's nodes, relationships and embeddings, then returns it to <c>draft</c> with
    /// its files kept, or to <c>failed</c>.
    /// </summary>
    /// <param name="organizationId">Owning organization.</param>
    /// <param name="knowledgeBaseId">Knowledge Base to unpublish.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>
    /// 202 with the Knowledge Base (now <c>unpublishing</c>) and a <c>Location</c> header pointing at
    /// the new job, 409 when the Knowledge Base is not published or failed, or 409 when another job
    /// is already active for it.
    /// </returns>
    [HttpPost("{knowledgeBaseId}/unpublish")]
    [ProducesResponseType<KnowledgeBaseDto>(StatusCodes.Status202Accepted)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType<ProblemDetails>(StatusCodes.Status409Conflict)]
    public async Task<ActionResult<KnowledgeBaseDto>> UnpublishKnowledgeBase(
        string organizationId,
        string knowledgeBaseId,
        CancellationToken cancellationToken
    )
    {
        var role = await access.GetRoleAsync(UserId, organizationId, cancellationToken);
        if (role is null)
        {
            return NotFound();
        }

        if (!OrganizationAccessService.CanAuthor(role))
        {
            return Forbid();
        }

        var knowledgeBase = await FindKnowledgeBaseAsync(
            organizationId,
            knowledgeBaseId,
            cancellationToken
        );
        if (knowledgeBase is null)
        {
            return NotFound();
        }

        if (!knowledgeBase.CanUnpublish)
        {
            return Conflict(
                CreateProblem(
                    StatusCodes.Status409Conflict,
                    "Only a published or failed Knowledge Base can be unpublished.",
                    "Unpublishing changes the state to unpublishing."
                )
            );
        }

        var job = new IndexJob
        {
            Id = Guid.NewGuid().ToString(),
            OrganizationId = organizationId,
            KnowledgeBaseId = knowledgeBase.Id,
            GraphName = GraphNames.ForOrganization(organizationId),
            Kind = IndexJobKind.Unpublish,
            Status = IndexJobStatus.Queued,
            TotalFiles = 0,
            RequestedBy = UserId,
            CreatedAt = DateTimeOffset.UtcNow,
        };

        return await QueueJobAsync(
            knowledgeBase,
            job,
            KnowledgeBaseState.Unpublishing,
            cancellationToken
        );
    }

    /// <summary>Returns one publish or unpublish job's status and progress.</summary>
    [HttpGet("{knowledgeBaseId}/index-jobs/{jobId}")]
    [ProducesResponseType<IndexJobDto>(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<ActionResult<IndexJobDto>> GetIndexJob(
        string organizationId,
        string knowledgeBaseId,
        string jobId,
        CancellationToken cancellationToken
    )
    {
        if (await access.GetRoleAsync(UserId, organizationId, cancellationToken) is null)
        {
            return NotFound();
        }

        var cacheKey = ApiCacheKeys.IndexJob(organizationId, knowledgeBaseId, jobId);
        var cached = await cache.GetAsync<IndexJobDto>(cacheKey);
        if (cached is not null)
        {
            return Ok(cached);
        }

        var job = await db
            .IndexJobs.Include(entity => entity.Files)
            .FirstOrDefaultAsync(
                entity =>
                    entity.Id == jobId
                    && entity.KnowledgeBaseId == knowledgeBaseId
                    && entity.OrganizationId == organizationId,
                cancellationToken
            );

        if (job is null)
        {
            return NotFound();
        }

        var result = job.ToDto();
        await cache.SetAsync(cacheKey, result, JobCacheLifetime);
        return Ok(result);
    }

    /// <summary>
    /// Saves a queued <paramref name="job"/> and moves <paramref name="knowledgeBase"/> to
    /// <paramref name="state"/> in one save, then returns 202 pointing at the job.
    /// </summary>
    private async Task<ActionResult<KnowledgeBaseDto>> QueueJobAsync(
        KnowledgeBase knowledgeBase,
        IndexJob job,
        KnowledgeBaseState state,
        CancellationToken cancellationToken
    )
    {
        db.IndexJobs.Add(job);
        knowledgeBase.State = state;
        knowledgeBase.UpdatedAtUtc = job.CreatedAt;

        try
        {
            await db.SaveChangesAsync(cancellationToken);
        }
        catch (DbUpdateException)
        {
            // The partial unique index on index_job (one active job per Knowledge Base) rejects a
            // concurrent second publish/unpublish; treat it the same as the up-front state check.
            return Conflict(
                CreateProblem(
                    StatusCodes.Status409Conflict,
                    "A job is already active for this Knowledge Base.",
                    "Wait for the current job to finish before trying again."
                )
            );
        }

        await InvalidateKnowledgeBaseReadsAsync(job.OrganizationId, knowledgeBase.Id);

        return AcceptedAtAction(
            nameof(GetIndexJob),
            new
            {
                organizationId = job.OrganizationId,
                knowledgeBaseId = knowledgeBase.Id,
                jobId = job.Id,
            },
            knowledgeBase.ToDto()
        );
    }

    private Task<KnowledgeBase?> FindKnowledgeBaseAsync(
        string organizationId,
        string knowledgeBaseId,
        CancellationToken cancellationToken
    ) =>
        db
            .KnowledgeBases.Include(knowledgeBase => knowledgeBase.Files)
            .FirstOrDefaultAsync(
                knowledgeBase =>
                    knowledgeBase.Id == knowledgeBaseId
                    && knowledgeBase.OrganizationId == organizationId,
                cancellationToken
            );

    private ObjectResult EditableOnlyConflict() =>
        Conflict(
            CreateProblem(
                StatusCodes.Status409Conflict,
                "Only a draft or failed Knowledge Base can be modified or deleted.",
                "Create a new draft to make changes after indexing has started."
            )
        );

    private Task InvalidateKnowledgeBaseReadsAsync(string organizationId, string knowledgeBaseId) =>
        cache.RemoveAsync(
            ApiCacheKeys.KnowledgeBases(organizationId),
            ApiCacheKeys.KnowledgeBase(organizationId, knowledgeBaseId)
        );
}
