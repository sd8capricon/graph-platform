using GraphPlatform.Api.Models;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Identity.EntityFrameworkCore;
using Microsoft.EntityFrameworkCore;
using File = GraphPlatform.Api.Models.File;

namespace GraphPlatform.Api.Data;

/// <summary>
/// The API's Entity Framework Core context: ASP.NET Core Identity's tables plus the organization,
/// membership and model-config tables this API owns.
/// </summary>
/// <remarks>
/// <para>
/// This context knows <em>nothing</em> about the Python <c>common</c> project's tables
/// (<c>graph_registry</c>, <c>node_embedding</c>, <c>schema_embedding</c>) or Apache Age's
/// <c>ag_catalog</c>. Both stacks share one PostgreSQL database, so keeping this context's model
/// limited to the tables it owns is what stops a migration here from altering or dropping a table
/// Python created with <c>Base.metadata.create_all</c>.
/// </para>
/// <para>
/// Identity's own tables keep their default <c>AspNet*</c> names. In particular there is no
/// <c>AspNetRoles</c> usage: ADR-0002's roles are per organization, which Identity's global role
/// model cannot express — see <see cref="OrganizationRole"/>. The context therefore derives from
/// <see cref="IdentityUserContext{TUser}"/> rather than <see cref="IdentityDbContext{TUser}"/>:
/// the latter maps <c>IdentityRole</c>/<c>IdentityUserRole</c>/<c>IdentityRoleClaim</c> in its own
/// <c>OnModelCreating</c> before anything here can ignore them, which is why an earlier revision's
/// <c>builder.Ignore&lt;...&gt;()</c> calls logged "first mapped explicitly and then ignored"
/// warnings. <c>IdentityUserContext</c> never maps them in the first place, matching
/// <c>AddIdentityCore</c> without <c>AddRoles</c> leaving <c>IdentityBuilder.RoleType</c> null.
/// </para>
/// </remarks>
/// <param name="options">Context options supplied by dependency injection.</param>
public class AppDbContext(DbContextOptions<AppDbContext> options) : IdentityUserContext<AppUser>(options)
{
    /// <summary>
    /// Name of the configuration entry holding the Npgsql connection string, under the standard
    /// <c>ConnectionStrings</c> section — i.e. the key <c>ConnectionStrings:PgConnectionString</c>.
    /// </summary>
    /// <remarks>
    /// The context owns the key name because it owns the connection: both the web host
    /// (<c>Program.cs</c>) and the design-time factory read the value straight from configuration
    /// with this constant, so a rename cannot drift between them.
    /// </remarks>
    public const string ConnectionStringName = "PgConnectionString";

    /// <summary>Organizations, the tenancy boundary (ADR-0002, Decision 1).</summary>
    public DbSet<Organization> Organizations => Set<Organization>();

    /// <summary>Per-organization user memberships and roles.</summary>
    public DbSet<UserOrganization> UserOrganizations => Set<UserOrganization>();

    /// <summary>Configured LLM/embedding provider connections, owned by one organization each.</summary>
    public DbSet<ModelConfig> ModelConfigs => Set<ModelConfig>();

    /// <summary>Knowledge Bases and their graph JSON, owned by one organization each.</summary>
    public DbSet<KnowledgeBase> KnowledgeBases => Set<KnowledgeBase>();

    /// <summary>Stored files, owner-agnostic; the content itself lives in object storage.</summary>
    public DbSet<File> Files => Set<File>();

    /// <summary>Links between Knowledge Bases and their files.</summary>
    public DbSet<KnowledgeBaseFile> KnowledgeBaseFiles => Set<KnowledgeBaseFile>();

    /// <summary>
    /// Ingestion requests, one per Knowledge Base publish, claimed and advanced by the ingestion
    /// worker (ADR-0005).
    /// </summary>
    public DbSet<IndexJob> IndexJobs => Set<IndexJob>();

    /// <summary>Files tracked within an <see cref="IndexJob"/>.</summary>
    public DbSet<IndexFile> IndexFiles => Set<IndexFile>();

    /// <summary>Durable graph/side-table cleanup requests surviving API row deletion.</summary>
    public DbSet<CleanupJob> CleanupJobs => Set<CleanupJob>();

    /// <inheritdoc />
    protected override void OnModelCreating(ModelBuilder builder)
    {
        base.OnModelCreating(builder);

        builder.Entity<Organization>(organization =>
        {
            organization.ToTable("organization");
            organization.HasKey(entity => entity.Id);
            organization.Property(entity => entity.Id).HasMaxLength(Organization.IdMaxLength);
            organization
                .Property(entity => entity.Name)
                .HasMaxLength(Organization.NameMaxLength)
                .IsRequired();
            organization.Property(entity => entity.CreatedAtUtc).IsRequired();
            organization
                .Property(entity => entity.ActiveEmbeddingModelId)
                .HasMaxLength(Organization.IdMaxLength);

            // Names are how a human addresses an organization, so two organizations sharing one would
            // be an operational trap (and would make "add member by name" ambiguous later).
            organization.HasIndex(entity => entity.Name).IsUnique();

            // The active embedding model is a governance setting, not ownership: deleting the model
            // config must not delete the organization. The API additionally refuses to delete a model
            // that is currently active (409), so this SET NULL is a backstop, not the normal path.
            organization
                .HasOne<ModelConfig>()
                .WithMany()
                .HasForeignKey(entity => entity.ActiveEmbeddingModelId)
                .OnDelete(DeleteBehavior.SetNull);
        });

        builder.Entity<UserOrganization>(membership =>
        {
            membership.ToTable("user_organization");

            // Composite key, not a surrogate id: the same user twice in the same organization is
            // never a valid row, so let the database enforce it.
            membership.HasKey(entity => new { entity.UserId, entity.OrganizationId });
            membership
                .Property(entity => entity.Role)
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<OrganizationRole>())
                .IsRequired();
            membership.Property(entity => entity.JoinedAtUtc).IsRequired();
            membership.HasIndex(entity => entity.OrganizationId);

            membership
                .HasOne(entity => entity.User)
                .WithMany(user => user.Organizations)
                .HasForeignKey(entity => entity.UserId)
                .OnDelete(DeleteBehavior.Cascade);

            membership
                .HasOne(entity => entity.Organization)
                .WithMany(organization => organization.Members)
                .HasForeignKey(entity => entity.OrganizationId)
                .OnDelete(DeleteBehavior.Cascade);
        });

        builder.Entity<ModelConfig>(model =>
        {
            model.ToTable("model_config");
            model.HasKey(entity => entity.Id);
            model.Property(entity => entity.Id).HasMaxLength(ModelConfig.IdMaxLength);
            model
                .Property(entity => entity.OrganizationId)
                .HasMaxLength(Organization.IdMaxLength)
                .IsRequired();
            model
                .Property(entity => entity.DisplayName)
                .HasMaxLength(ModelConfig.NameMaxLength)
                .IsRequired();
            model
                .Property(entity => entity.Name)
                .HasMaxLength(ModelConfig.NameMaxLength)
                .IsRequired();
            model
                .Property(entity => entity.Provider)
                .HasMaxLength(ModelConfig.NameMaxLength)
                .IsRequired();
            model
                .Property(entity => entity.AuthMode)
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<AuthMode>())
                .IsRequired();
            model.Property(entity => entity.ReasoningEffort).HasMaxLength(ModelConfig.NameMaxLength);
            model.Property(entity => entity.CreatedAtUtc).IsRequired();
            model.Property(entity => entity.UpdatedAtUtc).IsRequired();
            model.HasIndex(entity => entity.OrganizationId);

            // jsonb, matching the "one JSON column per list" convention the Python models use for
            // graph_registry.knowledge_base_ids. A jsonb column cannot be indexed or compared the way
            // a text column can, but nothing queries into this list today.
            model
                .Property(entity => entity.Type)
                .HasConversion(Converters.ModelTypeList(), Converters.ModelTypeListComparer)
                .HasColumnType("jsonb")
                .IsRequired();

            // Every model config is owned by exactly one organization, so an organization delete
            // takes its model configs with it (ADR-0002, Decision 1).
            model
                .HasOne(entity => entity.Organization)
                .WithMany(organization => organization.Models)
                .HasForeignKey(entity => entity.OrganizationId)
                .OnDelete(DeleteBehavior.Cascade);
        });

        builder.Entity<KnowledgeBase>(knowledgeBase =>
        {
            knowledgeBase.ToTable("knowledge_base");
            knowledgeBase.HasKey(entity => entity.Id);
            knowledgeBase.Property(entity => entity.Id).HasMaxLength(KnowledgeBase.IdMaxLength);
            knowledgeBase
                .Property(entity => entity.OrganizationId)
                .HasMaxLength(Organization.IdMaxLength)
                .IsRequired();
            knowledgeBase
                .Property(entity => entity.Name)
                .HasMaxLength(KnowledgeBase.NameMaxLength)
                .IsRequired();
            knowledgeBase
                .Property(entity => entity.State)
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<KnowledgeBaseState>())
                .IsRequired();
            knowledgeBase.Property(entity => entity.CreatedAtUtc).IsRequired();
            knowledgeBase.Property(entity => entity.UpdatedAtUtc).IsRequired();
            knowledgeBase.HasIndex(entity => entity.OrganizationId);

            knowledgeBase
                .HasOne(entity => entity.Organization)
                .WithMany(organization => organization.KnowledgeBases)
                .HasForeignKey(entity => entity.OrganizationId)
                .OnDelete(DeleteBehavior.Cascade);
        });

        builder.Entity<File>(file =>
        {
            file.ToTable("file");
            file.HasKey(entity => entity.Id);
            file.Property(entity => entity.Id).HasMaxLength(File.IdMaxLength);
            file.Property(entity => entity.OrganizationId)
                .HasMaxLength(Organization.IdMaxLength)
                .IsRequired();
            file.Property(entity => entity.FileName)
                .HasMaxLength(File.FileNameMaxLength)
                .IsRequired();
            file.Property(entity => entity.ContentType)
                .HasMaxLength(File.ContentTypeMaxLength)
                .IsRequired();
            file.Property(entity => entity.Size).IsRequired();
            file.Property(entity => entity.StorageKey)
                .HasMaxLength(File.StorageKeyMaxLength)
                .IsRequired();
            file.Property(entity => entity.Status)
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<FileStatus>())
                .IsRequired();
            file.Property(entity => entity.CreatedAtUtc).IsRequired();
            file.Property(entity => entity.UpdatedAtUtc).IsRequired();
            file.HasIndex(entity => entity.OrganizationId);

            // One object per row: two rows sharing a key would mean deleting one deletes the other's
            // content.
            file.HasIndex(entity => entity.StorageKey).IsUnique();

            // The cascade removes rows only. The API deletes stored objects itself (FileService)
            // before deleting an organization, since the database cannot reach object storage.
            file.HasOne<Organization>()
                .WithMany()
                .HasForeignKey(entity => entity.OrganizationId)
                .OnDelete(DeleteBehavior.Cascade);
        });

        builder.Entity<IndexJob>(job =>
        {
            job.ToTable("index_job");
            job.HasKey(entity => entity.Id);
            job.Property(entity => entity.Id).HasColumnName("id").HasMaxLength(IndexJob.IdMaxLength);
            job.Property(entity => entity.OrganizationId)
                .HasColumnName("organization_id")
                .HasMaxLength(Organization.IdMaxLength)
                .IsRequired();
            job.Property(entity => entity.KnowledgeBaseId)
                .HasColumnName("knowledge_base_id")
                .HasMaxLength(KnowledgeBase.IdMaxLength)
                .IsRequired();
            job.Property(entity => entity.GraphName)
                .HasColumnName("graph_name")
                .HasMaxLength(IndexJob.IdMaxLength)
                .IsRequired();
            job.Property(entity => entity.Kind)
                .HasColumnName("kind")
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<IndexJobKind>())
                .IsRequired();
            job.Property(entity => entity.Status)
                .HasColumnName("status")
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<IndexJobStatus>())
                .IsRequired();
            job.Property(entity => entity.TotalFiles)
                .HasColumnName("total_files")
                .HasDefaultValue(0)
                .IsRequired();
            job.Property(entity => entity.ProcessedFiles)
                .HasColumnName("processed_files")
                .HasDefaultValue(0)
                .IsRequired();
            job.Property(entity => entity.FailedFiles)
                .HasColumnName("failed_files")
                .HasDefaultValue(0)
                .IsRequired();
            job.Property(entity => entity.GraphDispatched)
                .HasColumnName("graph_dispatched")
                .HasDefaultValue(false)
                .IsRequired();
            job.Property(entity => entity.EmbeddingModelId)
                .HasColumnName("embedding_model_id")
                .HasMaxLength(IndexJob.IdMaxLength);
            job.Property(entity => entity.RequestedBy)
                .HasColumnName("requested_by")
                .HasMaxLength(IndexJob.IdMaxLength);
            job.Property(entity => entity.Error).HasColumnName("error");
            job.Property(entity => entity.CreatedAt).HasColumnName("created_at").IsRequired();
            job.Property(entity => entity.StartedAt).HasColumnName("started_at");
            job.Property(entity => entity.CompletedAt).HasColumnName("completed_at");

            job.HasIndex(entity => entity.OrganizationId).HasDatabaseName("IX_index_job_organization_id");

            // A plain lookup index (every status) plus, separately, the partial unique index below,
            // over the same property. Passing a distinct name directly to each HasIndex call is
            // required: two calls with only a property list (and the name attached later via
            // HasDatabaseName) resolve to the same index by convention, so the second call's
            // uniqueness/filter would silently replace the first index instead of adding a second.
            job.HasIndex(
                entity => entity.KnowledgeBaseId,
                "IX_index_job_knowledge_base_id"
            );

            // One active (queued or running) job per Knowledge Base at a time: this is what closes
            // the double-publish race, since two concurrent publishes cannot both insert a row here.
            // The raw filter SQL is honoured by both Npgsql and SQLite (the test suite's provider).
            job.HasIndex(entity => entity.KnowledgeBaseId, "IX_index_job_KnowledgeBaseId_Active")
                .IsUnique()
                .HasFilter("status IN ('queued','running')");

            // Deleting the Knowledge Base (or its organization, cascading through it) takes its jobs
            // with it; the worker has no independent reason to keep a job whose source is gone.
            job.HasOne(entity => entity.KnowledgeBase)
                .WithMany()
                .HasForeignKey(entity => entity.KnowledgeBaseId)
                .OnDelete(DeleteBehavior.Cascade);
        });

        builder.Entity<CleanupJob>(job =>
        {
            job.ToTable("cleanup_job");
            job.HasKey(entity => entity.Id);
            job.Property(entity => entity.Id)
                .HasColumnName("id")
                .HasMaxLength(CleanupJob.IdMaxLength);
            job.Property(entity => entity.OrganizationId)
                .HasColumnName("organization_id")
                .HasMaxLength(Organization.IdMaxLength)
                .IsRequired();
            job.Property(entity => entity.KnowledgeBaseId)
                .HasColumnName("knowledge_base_id")
                .HasMaxLength(KnowledgeBase.IdMaxLength);
            job.Property(entity => entity.GraphName)
                .HasColumnName("graph_name")
                .HasMaxLength(CleanupJob.IdMaxLength)
                .IsRequired();
            job.Property(entity => entity.Kind)
                .HasColumnName("kind")
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<CleanupJobKind>())
                .IsRequired();
            job.Property(entity => entity.Status)
                .HasColumnName("status")
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<CleanupJobStatus>())
                .IsRequired();
            job.Property(entity => entity.Error).HasColumnName("error");
            job.Property(entity => entity.CreatedAtUtc).HasColumnName("created_at").IsRequired();
            job.Property(entity => entity.StartedAtUtc).HasColumnName("started_at");
            job.Property(entity => entity.CompletedAtUtc).HasColumnName("completed_at");

            job.HasIndex(entity => entity.OrganizationId)
                .HasDatabaseName("IX_cleanup_job_organization_id");
            job.HasIndex(entity => new { entity.Status, entity.CreatedAtUtc })
                .HasDatabaseName("IX_cleanup_job_status_created_at");
        });

        builder.Entity<IndexFile>(file =>
        {
            file.ToTable("index_file");
            file.HasKey(entity => entity.Id);
            file.Property(entity => entity.Id).HasColumnName("id").HasMaxLength(IndexFile.IdMaxLength);
            file.Property(entity => entity.IndexJobId)
                .HasColumnName("index_job_id")
                .HasMaxLength(IndexJob.IdMaxLength)
                .IsRequired();
            file.Property(entity => entity.FileId)
                .HasColumnName("file_id")
                .HasMaxLength(Models.File.IdMaxLength)
                .IsRequired();
            file.Property(entity => entity.Status)
                .HasColumnName("status")
                .HasMaxLength(Converters.EnumMaxLength)
                .HasConversion(Converters.SnakeCaseEnum<IndexFileStatus>())
                .IsRequired();
            file.Property(entity => entity.Attempts)
                .HasColumnName("attempts")
                .HasDefaultValue(0)
                .IsRequired();
            file.Property(entity => entity.Error).HasColumnName("error");
            file.Property(entity => entity.StartedAt).HasColumnName("started_at");
            file.Property(entity => entity.CompletedAt).HasColumnName("completed_at");

            file.HasIndex(entity => entity.IndexJobId);

            file.HasOne(entity => entity.IndexJob)
                .WithMany(entity => entity.Files)
                .HasForeignKey(entity => entity.IndexJobId)
                .OnDelete(DeleteBehavior.Cascade);
        });

        // Knowledge Base -> File, through the knowledge_base_file link table. The file side has no
        // navigation back, so File stays owner-agnostic, and another owner can add its own link table.
        builder
            .Entity<KnowledgeBase>()
            .HasMany(entity => entity.Files)
            .WithMany()
            .UsingEntity<KnowledgeBaseFile>(
                link =>
                    link.HasOne(entity => entity.File)
                        .WithMany()
                        .HasForeignKey(entity => entity.FileId)
                        .OnDelete(DeleteBehavior.Cascade),
                link =>
                    link.HasOne(entity => entity.KnowledgeBase)
                        .WithMany()
                        .HasForeignKey(entity => entity.KnowledgeBaseId)
                        .OnDelete(DeleteBehavior.Cascade),
                link =>
                {
                    link.ToTable("knowledge_base_file");

                    // Keyed by the file alone, so a file belongs to at most one Knowledge Base.
                    link.HasKey(entity => entity.FileId);
                    link.Property(entity => entity.FileId).HasMaxLength(File.IdMaxLength);
                    link.Property(entity => entity.KnowledgeBaseId)
                        .HasMaxLength(KnowledgeBase.IdMaxLength);
                    link.HasIndex(entity => entity.KnowledgeBaseId);
                }
            );
    }
}
