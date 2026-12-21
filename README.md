# Facility schedules

This private repository tracks scheduled beamtime, not acquisitions. The
daily GitHub Action proposes changes to one LCLS cycle. A reviewer decides
what reaches `main`. Nothing here writes to Google Calendar or pief.

## First run

The 13 public Google iCalendar feeds need no API key or Google account.

1. Run **LCLS schedules** manually on `main`, or wait for 16:17 UTC.
   The workflow needs `contents: write` for the refresh job. It does not
   need permission to open or approve pull requests.
2. Open a PR from `review/lcls-run27` to `main`. Review added, moved and
   removed events against the [LCLS schedules](https://lcls.slac.stanford.edu/schedules).
   Check the latest diff before merging: the branch refreshes daily.
   GitHub automatically deletes the branch after merging so the next
   refresh starts from `main`.

## Reading accepted schedules

The syncer can poll the [GitHub REST API](https://docs.github.com/en/rest/repos/contents#get-repository-content)
with a GitHub App installation token scoped to this repository and
**Contents: read**. Read only `main`, never the review branch.

```text
GET /repos/slaclab/facility-schedules/commits/main                 -> sha
GET /repos/slaclab/facility-schedules/contents/lcls/active.json?ref=<sha>
GET /repos/slaclab/facility-schedules/contents/lcls/<cycle>.json?ref=<sha>
```

Use `Accept: application/vnd.github.raw+json` for the two contents requests.
Read `cycle` from the first file (for example `run27`). Pin both reads to
the same commit so a rollover cannot mix revisions. For historical imports
or corrections, list `contents/lcls?ref=<sha>` and read the accepted
`run*.json` files at that revision.

Check `schema_version` and `cycle` before replacing that cycle's events.
To skip questionable events, keep only rows with an empty `quality_flags`
array. Apply that filter to the full snapshot on every import so a newly
flagged event does not linger in the destination.
Each file is a full snapshot, not a delta. Save the commit SHA only when
the import succeeds. If a file is missing, invalid or unavailable, keep
the last good data and retry. A new cycle can be configured before its
first snapshot lands.

## Cycle metadata

Each `<facility>/<schedule>/cycles.json` lists reviewed periods for one
schedule. [X-ray](lcls/xray/cycles.json) and [MeV-UED](lcls/mev-ued/cycles.json)
both belong to LCLS. The directory identifies the schedule; `name` is its
display name. A cycle name is unique within that schedule only.

Read the [cycle metadata](schemas/cycles.json) at the same commit as the
snapshots. `lcls/run*.json` contains X-ray events only. A cycle can exist
without a snapshot. For example, both schedules have a `run1`, but neither
has a `run1.json` here.

Add a cycle by PR before or alongside its first snapshot or active
configuration. Include `start_time` and `end_time` only when the official
boundaries are known. Each is an RFC 3339 timestamp with an offset; either
can be omitted or null. If both are present, the start must precede the end.
Never infer a boundary from calendar events or a refresh window.

## Cycle review

[The active window](lcls/active.json) selects events starting from
September 1, 2026 through May 31, 2027, Pacific time. These are the months
in the [Run 27 schedule](https://lcls.slac.stanford.edu/sites/default/files/2026-11/LCLS_Run27_Schedule-v4.pdf),
**not verified transition instants**. Check boundary events before accepting
the file. Adjust the window by PR if needed. `end_exclusive` is the first
excluded local date. The refresh stops with an error outside the window.

Every refresh checks the pinned PDF before reading the calendar feeds.
If the download or parsing fails, or the distinct proposal/date pair count
differs from `pairs`, the job stops without replacing the snapshot. Review
new PDF versions and update `pdf` and `pairs` together by PR. The window
selects active events even when they are not yet on the printed grid.

At rollover, review the final snapshot, then change the cycle, window and
PDF settings by PR. The job only writes `lcls/<active cycle>.json`. Correct older snapshots
by PR. Keep changes to active data in the source calendar or the selection
rules; the next full snapshot replaces manual edits to the active file.

### Recovering an empty calendar

If a previously populated calendar disappears, check the source feed
and the active window first. For a temporary failure, fix the source
and rerun the workflow. Do not remove events to bypass a feed failure.

For a confirmed last cancellation or a retired calendar:

1. If `main` contains events from that calendar in the active snapshot,
   remove just those events by reviewed PR. For retirement, remove the
   calendar from [active.json](lcls/active.json) in the same PR.
   A cycle must still contain at least one event.
2. Preserve any pending edits, close the stale review PR and delete
   `review/lcls-<cycle>` if it exists. Otherwise the workflow uses that
   branch's snapshot instead of the corrected `main` baseline.
3. Run **LCLS schedules** on `main` and review the new diff.

## Review historical candidates

Run `uv run --locked python backfill.py` locally. It reads the
13 feeds once and compares them with the first-page timetables from the
[LCLS archive](https://lcls.slac.stanford.edu/schedules/past). The
[history manifest](lcls/history.json) pins the Run 12–26 PDF versions and
expected counts of distinct proposal/date pairs. Investigate a changed
count before updating it. This command never runs in the daily refresh.

The command creates a gitignored `review/` directory, separate from `lcls/`.
Move it aside before rerunning. If any cycle has no candidates, the command
writes only `report.json`, names the empty cycles and exits with an error.
A complete review contains:

- `run12.json` through `run26.json`: schedule candidates, not accepted history.
  The Pacific start date must fall in a printed month between the grid's
  first and last readable proposal labels, inclusive. Those limits are
  conservative, not official boundaries. A known proposal must also appear
  on the grid. With no unique proposal, the date alone must identify one
  grid and `proposal_id` stays `null`. One label can cover several shifts.
- `report.json`: per-cycle counts, `pdf_discrepancies` and `unassigned`.
  `date_only` counts candidates with no unique proposal. These events do
  not count as same-day PDF matches.
  The PDF check asks whether any feed has the same proposal and Pacific
  start date. It excludes MeV-UED rows, collapses repeated labels on a day,
  and does not verify the hutch, exact time or duration. A night shift
  starting before 06:00 the following day is flagged, not silently matched.
  Known proposals absent from the PDFs, dates outside eligible grids,
  ambiguous cycle assignments and duplicate normalized events remain in `unassigned`.

Review both lists and check instrument attribution against the PDFs before
copying an approved cycle file into `lcls/` for a PR. Never copy the full
report into the archive. The source labels `TMO-NC` and `TXI-NC` describe
today's feeds; through 2018 their instruments were AMO and SXR respectively.

Record instrument concerns under `instrument_flags` in the history manifest,
keyed by event UUID. Backfill reapplies those findings to matching candidates.
Recheck them when a feed or PDF changes: moving an event can preserve its ID.

## Data contract

- The schema defines `CycleEvidence` and `QualityFlag` as named string enums.
  Each event has one `cycle_evidence` value and zero or more `quality_flags`.
- [Schema version 1](schemas/schedule.json) identifies the facility, cycle,
  local `timezone` and the PDF checked (`source.schedule`). All timestamps
  are UTC. Dates on the grid use `America/Los_Angeles`.
- Each event carries the calendar label, instrument, nullable proposal ID,
  start, end, `id`, `last_modified`, `cycle_evidence` and `quality_flags`.
  `chemRIXS` and `qRIXS` map to `rix`; source labels distinguish them and
  NC/SC. The calendar IDs come from **Hutch Experiment Schedules**, not
  hutch activities.
- `id` is a UUIDv5 in the URL namespace. Its name is the Python
  `json.dumps` encoding of `[calendar_id, uid, original_start]`, using the
  full Google calendar ID. `original_start` is the UTC recurrence ID in
  ISO 8601 with `+00:00`, or `null` for a single event. Moving an event
  preserves its ID when the source keeps the UID and recurrence identity.
  `last_modified` comes from iCalendar `LAST-MODIFIED`, not the sync clock.
- `cycle_evidence` records what the grid corroborates. `pdf_date` means
  the proposal and Pacific start date match. `pdf_proposal` means the
  proposal appears elsewhere on the grid. `date_only` means only the
  window supports the assignment. No value verifies the exact shift.
- `quality_flags` records concerns independently of `cycle_evidence`.
  An empty array means no recorded concerns, not verified beamtime.
  Older snapshots without this field default to an empty array.
  Refresh and backfill flag both sides of a time overlap on the same
  calendar (`overlap`) and durations of at least 24 hours (`multi_day`).
  Historical review adds `roster_disagreement` or `grid_disagreement`
  when the PDF roster or grid color indicates a different instrument,
  and `no_instrument_confirmation` when neither confirms the instrument
  for an identified proposal. An event can have multiple flags.
- The sync downloads each complete `.ics` feed into memory and expands
  recurrences locally, including moved and excluded occurrences. Cancelling
  a series also removes its moved occurrences. The sync skips cancellations,
  all-day entries and zero-duration occurrences. It checks timed entries
  before expansion: missing offsets, reversed dates and negative durations
  block publication. Recurrences with `DTEND` keep the original elapsed
  duration across Pacific clock changes, unless an exception or an explicit
  `RDATE` period overrides it. Timed entries without a proposal are retained.
  A missing or ambiguous proposal is `null`. A proposal alone does not
  identify an experiment.
- Titles may contain names. Only the parsed proposal number survives.
  Never commit raw responses, titles, contact details, event links or API keys.
  Proposal numbers can still link to individuals. Keep the data private.
- A failed request, malformed feed, duplicate occurrence, invalid snapshot,
  wrong-cycle baseline or loss of a previously populated calendar blocks publication.
  Some calendars legitimately start empty. Smaller removals appear in the
  review diff. Identical snapshots produce no commit.

## Local checks

Run the same checks as CI from the repository root with [uv](https://docs.astral.sh/uv/):

```sh
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python -m unittest
```

Tests use synthetic iCalendar feeds and PDFs and validate existing cycle files.
To refresh the local active snapshot from live sources, run
`uv run --locked python sync.py`. It replaces the file only after validation.

[models.py](models.py) defines the configuration, cycle and snapshot models.
Run `uv run --locked python models.py` to regenerate the [schemas](schemas/)
after a contract change. The tests check that the schemas match.
Pydantic also checks cycle names and event IDs for uniqueness,
time ordering, instrument attribution and evidence rules beyond JSON Schema.
It never publishes changes.
