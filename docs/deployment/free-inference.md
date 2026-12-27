# Free archive inference

Free mode sends transcript windows to approved external providers and saves private
chapter and topic candidates. An optional second model classifies names, suggests
duplicate labels and flags chapter evidence for an editor. It can only refer to
labels and chapters already in the candidate. It cannot merge subjects or publish.

## Before switching

Apply migrations through `20261219_free_diagnostics` before deploying the worker.
The new nullable column on `archive_free_requests` leaves past usage intact.
Keep the production worker disabled or on
its existing configuration during evaluation. Run the
[benchmark](../product/topic-enrichment-benchmark.md#free-provider-canary) first.
Its default plan needs no credentials. An explicit run requires the migrated
database, the selected route in `ARCHIVE_FREE_ROUTES` and its provider credentials.
Use the same database and daily limits across workers and benchmarks.

* GLM-5.3 uses `OPENROUTER_API_KEY` and the pinned Decart free endpoint. A negative
  account balance can block free requests. The local default is 50 requests per
  UTC day with a 20-request rolling minute cap. Increase the daily cap only after
  confirming the account's allowance. See [OpenRouter limits](https://openrouter.ai/pricing).
* For Workers AI, use a dedicated **Workers Free** account without paid overages.
  Verify the account in Cloudflare before setting
  `ARCHIVE_FREE_CLOUDFLARE_FREE_PLAN=true`. This is an operator assertion. The
  worker cannot inspect billing plans. Set `ARCHIVE_FREE_CLOUDFLARE_ACCOUNT_ID`
  and `ARCHIVE_FREE_CLOUDFLARE_API_TOKEN` in the deployment secret store. The
  three Cloudflare models share the local 10,000-neuron daily limit. Allow for
  other applications using the same account. Review
  [provider pricing](https://developers.cloudflare.com/workers-ai/platform/pricing/)
  if the models or limits change.

## Configure the continuous worker

Use the following example only after the listed routes pass review. Remove
unavailable models from both lists. For Cloudflare alone, omit `glm-5.3`.
An empty review list skips the second pass. Use the same nonsecret configuration
for the admin API so Archive health shows the intended queue and quotas.

```dotenv
ARCHIVE_ENRICHMENT_PROVIDER=free
ARCHIVE_ENRICHMENT_MODEL=free-v1
ARCHIVE_ENRICHMENT_ENABLED=true
ARCHIVE_ENRICHMENT_PUBLISH=false
ARCHIVE_ENRICHMENT_AUTO_APPROVE=false
ARCHIVE_ENRICHMENT_QUEUE_MODE=--continuous
ARCHIVE_ENRICHMENT_QUEUE_RESTART_POLICY=unless-stopped
ARCHIVE_ENRICHMENT_MAX_WINDOW_MINUTES=90
ARCHIVE_ENRICHMENT_MAX_COST_USD_PER_VIDEO=1.00
ARCHIVE_FREE_ROUTES=glm-5.3,qwen3.8-27b,gpt-oss-120b,glm-4.7-flash
ARCHIVE_FREE_REVIEW_ROUTES=gpt-oss-120b,glm-4.7-flash
ARCHIVE_FREE_OPENROUTER_REQUESTS=50
ARCHIVE_FREE_CLOUDFLARE_NEURONS=10000
```

The inherited per-video budget is required by the shared deployment checks. Free
mode has no paid route. An unexpected nonzero reported cost stops processing and
requires investigation. The queue uses a separate `free-v1` job history and the
existing exclusive worker lock. Switching modes leaves the paid queue's pause
and attempt history in place. Existing chapters, editorial changes and LLM
assignments prevent automatic replacement.

## Window size and retries

The shared deployment setting stays at 90 minutes. Free chapter generation and
its benchmark use balanced windows of at most 30 minutes. For example, a
100-minute recording gets four 25-minute windows. Paid generation keeps its
configured limit.

On `glm-4.7-flash`, each window has two requests. The first produces only
chapters with supporting block indexes. The second reads the original
transcript to identify subjects, keywords and categories. It cannot rewrite the
chapters. Both requests send `chat_template_kwargs.enable_thinking=false` and
stop at 1,500 output tokens. With thinking on, chapter requests often spent the
former 8,000-token limit without answering.
The worker checks citations and transcript matches before saving
drafts. Each stage reserves quota separately. Allow for two requests per
window and up to 14 if every part has to be split twice. Other chapter
models still use one combined request per window.

If a verified zero-cost answer is cut off or fails validation, the worker tries
two halves on the same model. It can split each half once more, and only when
both parts contain fewer transcript blocks. Each request must reserve quota
before sending. A failed request is charged the tokens it reported. The
benchmark plan shows both the initial estimate and the maximum with splits.

The queue tries chapter routes in order, excluding the dedicated review models.
After the first successful window it stays on one model for the recording.
If the transcript starts late, the first chapter is moved to the window's start.
After a quota wait or an isolated output rejection, the worker can reuse
validated chapters, complete windows and parent split decisions for seven days.
Reuse requires the same recording, input, route and prompt. A parked recording
still requires an explicit retry. Only the unfinished stage needs a new request.
A successful recording or a safety stop clears cached work. Each free queue
discovery also clears expired drafts, leaving request counts and charges intact.
Quota waits release the job without consuming its quality retry allowance.
A missing secondary review leaves the primary candidates available for editing.

A malformed answer or an exhausted retry parks just that recording as
`free_output_rejected` when the failed run confirms zero cost, positive token
counts and no saved chapter or model assignment. It still counts toward the
rolling failure limit. Three consecutive technical failures pause the queue.
Authentication failures, unverifiable usage and charges stop the queue
immediately. Updating the worker leaves existing pauses in place.

## Filter one-off topics

Free models often return passing remarks as search phrases. A free run can attach
a recording to an already published topic after the normal transcript check. Any
other topic needs at least three transcript blocks that contain the phrase, and
must not contain explicit wording. Candidate topics from earlier runs follow the
same rule, so an old junk draft does not let the phrase back in. Paid runs are
unchanged.

The run's `metrics.filtered_topics` lists what was removed. The filter can drop a
real name that is mentioned once or twice, and it keeps a misheard name that the
transcript repeats. Review drafts before approving them.

```sql
SELECT video_id, metrics->'labels' AS kept, metrics->'filtered_topics' AS removed
FROM archive_extraction_runs
WHERE model_name = 'free-v1' AND status = 'completed'
ORDER BY started_at DESC LIMIT 10;
```

## Diagnose output limits

Read `archive_free_requests.diagnostics` for each generation request. The
benchmark also includes these fields in `request_diagnostics`. The worker
records the stage, output limit, verified token counts, recognized finish
reason, visible character count and whether the message included a reasoning
field. It never saves reasoning text in diagnostics. A null `reasoning_tokens`
means the provider omitted the count or returned an invalid value. Only an
explicit zero means the provider reported zero. Reasoning tokens are part of
completion usage and never count twice against quota.

```sql
SELECT started_at, status, reason, units, diagnostics
FROM archive_free_requests
WHERE route = 'glm-4.7-flash'
ORDER BY started_at DESC LIMIT 20;
```

For Flash labels, `thinking_requested` records the setting sent to the provider.
A value of `false` does not confirm the provider honored the request. Check
the finish reason, visible output and reported usage together.

A length stop with empty content alone cannot identify where the model spent
its tokens. Compare both stages on the [same interval](../product/topic-enrichment-benchmark.md#free-provider-canary)
before testing a whole recording.

## Monitor and recover

Archive health reports this installation's UTC usage, including benchmark
reservations. It cannot see calls from other clients. Workers AI reservations
use the serialized request length and maximum output tokens, then settle from
reported usage. Missing usage or an interrupted request retains the reservation.
Savings are an estimate based on completed free recordings in the past day and
the median cost of up to 100 recent successful DeepSeek runs.

Inspect the active worker with
`python scripts/run_archive_enrichment_queue.py --once --queue-status`. Let
temporary provider cooldowns expire. Investigate authentication, charges and
uncertain work before using the existing reviewed recovery procedure. To stop
free processing, disable the worker and let the current recording finish.
Revert the configuration with processing disabled. Re-enabling a paid worker
is a separate spending decision. Keep the ledger for the full quota period.
