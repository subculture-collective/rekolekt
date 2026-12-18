# Maintain archive topics

The archive intelligence refresher recognizes existing canonical aliases for up to five recently updated, transcript-ready videos per cycle. This matching uses PostgreSQL transcripts and runs independently of the paid OpenRouter queue. Full names can produce timed transcript mentions. Title evidence must establish participation before a person becomes a VOD guest, host, or caller.

Run these commands from the core checkout with its Python environment and the intended database connection. The recognition command previews the selected videos by default. A batch selects at most 100 videos without a completed canonical recognition pass. An explicit video ID can be used to rerun recognition after an alias change.

```bash
python scripts/maintain_archive_topics.py recognize --limit 20
python scripts/maintain_archive_topics.py recognize --limit 20 --apply
```

## Plan paid enrichment

```bash
python scripts/maintain_archive_topics.py plan --limit 30 --include-caption-only
```

The planner uses the selected model and prompt, skips existing enrichment or editorial chapter work, and runs transcript preflight checks. It reports the observed median cost from up to 100 recent completed runs and budget estimates for one attempt per selected video and for all remaining attempts. The provider reports charges after a response, so billing can exceed the budget estimate. The planner issues zero provider requests, queue writes, and label writes.

The paid queue continues to use its existing guardrails. Setting ARCHIVE_ENRICHMENT_ALLOW_CAPTION_ONLY=true expands an enabled queue to videos with completed YouTube caption ingestion and stored caption segments. Successful generation can include bronze chapter topic assignments with the matched quote and its transcript block times. Machine approval leaves those assignments pending for editorial review even if the corresponding chapter and VOD tags are published.

## Quarantine a reviewed ambiguous alias

```bash
python scripts/maintain_archive_topics.py quarantine-alias --label-slug will-neff --alias will
python scripts/maintain_archive_topics.py quarantine-alias --label-slug will-neff --alias will --apply --reason 'Reviewed ambiguous alias in historical automatic extraction'
```

Review the dry-run counts before applying. The command disables the selected alias and shadows only automatically published transcript-window assignments whose recorded evidence came exclusively from that alias. Assignments with editorial feedback, title-based guest associations, and assignments with other evidence stay available. The command stores the affected rows in the existing maintenance audit tables and returns the batch ID. The database transaction must succeed before cache invalidation starts.

To restore the recorded alias and assignment statuses, run the restore-alias subcommand with the batch UUID returned by quarantine as --batch-id, and supply the restoration reason as --reason. Restore is atomic and refuses to overwrite rows changed since quarantine.

## Release and check the catalog

Apply the Alembic migration through the release workflow. It adds indexes for merged labels and editorial approvals. It does not move assignments, change queue state or run a backfill. Run the normal named-period refresh after the API rollout so stored period summaries pick up the narrower matching rules.

1. Check the admin report at `GET /admin/archive/intelligence` before scheduling work. Usage includes the configured model's recorded and reserved costs in the last 24 hours. The report uses the same calculation as the queue guardrails. A ready queue can still be idle or limited by its budget.
2. In the label editor, publish a reviewed subject and separately promote evidence to silver or gold. Approving a subject leaves its candidates private. A merge keeps the original assignment IDs and evidence. Undo targets the most recent eligible change and checks the stored values first.
3. Check `GET /archive/discovery?kind=topics&q=will%20neff` and `GET /archive/entities/will-neff`. The directory counts distinct broadcasts before selecting sample citations. Subject coverage counts each transcribed recording once per month, based on its broadcast date. It omits incomplete months. A name in a transcript alone cannot establish a guest appearance.
4. Follow a timestamp and compare it with the transcript. Check a recording suggestion and its explanation. Check an old slug after a merge and a hidden subject after withdrawal. Public subject lookup returns 404 for an unresolved or ambiguous name.

The topic directory uses a cursor tied to the search. Start over when changing the query. The separate moments feed still samples the top 101 topic cards.
