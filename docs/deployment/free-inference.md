# Free archive inference

Free mode sends transcript windows to approved external providers and saves private
chapter and topic candidates. An optional second model classifies names, suggests
duplicate labels and flags chapter evidence for an editor. It can only refer to
labels and chapters already in the candidate. It cannot merge subjects or publish.

## Before switching

Apply migration `20261218_free_inference`. Keep the production worker disabled or on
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

If a verified zero-cost answer fails validation at the output limit, the worker
tries two halves on the same model. It splits each original window at most once,
and only when both halves contain fewer transcript blocks. Each request must
reserve quota before sending. The failed request keeps its reservation. The
benchmark plan shows both the initial estimate and the maximum with splits.

The queue tries chapter routes in order, excluding the dedicated review models.
After the first successful window it stays on one model for the recording.
After a quota wait the worker can reuse a split decision and validated halves
for seven days when the recording, input, route and prompt still match.
Quota waits release the job without consuming its quality retry allowance.
A missing secondary review leaves the primary candidates available for editing.

A malformed answer or an exhausted retry parks just that recording as
`free_output_rejected` when the failed run confirms zero cost, positive token
counts and no saved chapter or model assignment. It still counts toward the
rolling failure limit. Three consecutive technical failures pause the queue.
Authentication failures, unverifiable usage and charges stop the queue
immediately. Updating the worker leaves existing pauses in place.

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
