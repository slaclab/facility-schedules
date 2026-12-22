# Facility schedules

Reviewed LCLS beamtime, built from the 13 public **Hutch Experiment Schedules**
Google calendars and the public [LCLS schedule PDFs](https://lcls.slac.stanford.edu/schedules).
The daily **LCLS schedules** workflow reads the schedules page for the newest
run's PDF and the calendars, then adds a commit to `bot/lcls-refresh` and
its one open PR; a reviewer decides what reaches `main`. A new run takes
over when its PDF appears, and the previous run keeps refreshing until its last
printed month ends. When both print a month, the newer run's first X-ray slot
splits it.

The workflow pushes with the `LCLS_REFRESH_KEY` secret, the private half of a
deploy key with write access. A deploy key cannot open a PR, so when none is
open the workflow files an issue with a link that does. Closing the PR unmerged
drops its branch's data; the next run starts again from `main`.

| File | Contents |
| --- | --- |
| `lcls/xray/cycles/run<N>.json` | One X-ray cycle: its dates and events ([schema](schemas/schedule.json)) |
| `lcls/xray/grids/run<N>.json` | That cycle's PDF grid as dated shift slots, colored by instrument ([schema](schemas/grid.json)) |
| `lcls/xray/rosters/run<N>.json` | The proposal table printed under that X-ray cycle's PDF grid, including any MeV-UED proposals it lists ([schema](schemas/roster.json)) |
| `lcls/people.json` | ORCID and Google Scholar IDs for people the rosters print ([schema](schemas/people.json)). Confirmed people take ORCID's name; everyone else keeps the roster's and carries no IDs. The refresh adds newly printed names last, as `unreviewed`. `roster_names` lists each exact printed spelling, to join roster rows |
| `lcls/history.json` | Pinned PDFs for the Runs 12–26 backfill |

Event and cycle times are UTC; grid days are Pacific. A cycle runs from the
first to the last shift its grid and calendars agree on, for its roster's
proposals.

Runs 1–11 predate the calendars, so they have no events and take their dates
from the grid alone. Their PDFs vary too much to parse: the grids and rosters
were read once by hand, and the rebuild commands skip them. A bar that prints
only a spokesperson's name carries that person's proposal, and "LA11/LA86"
becomes one slot for each.

- Run 1 worked three 8-hour shifts. Its `day` is 08:00–16:00 and its `night`
  16:00–08:00. Runs 2–11 change over at 09:00 and 21:00; Runs 3 and 4 don't
  print those times, so theirs are assumed.
- Run 3 prints no proposal table, so it has no roster.
- Run 4's roster leaves out the contacts, which name two people per row.

A roster entry has `point_of_contact` and `category` only when that run's PDF
prints the column. `null` means a blank cell.

Skip events with any `quality_flags`. To read one commit, download
`https://github.com/slaclab/facility-schedules/archive/refs/heads/main.tar.gz`.

Calendar titles may contain names. Keep only proposal numbers; never commit
titles, contact details or event links. Rosters copy the PDF's public tables,
names included.

```sh
uv run --locked python -m unittest
uv run --locked pyrefly check
uv run --locked python sync.py      # discover, then refresh snapshots, rosters and cycle dates
uv run --locked python backfill.py  # Runs 12–26 candidates into review/
uv run --locked python rosters.py   # rewrite lcls/xray/rosters/ from the pinned PDFs
uv run --locked python grids.py     # rewrite lcls/xray/grids/ from the pinned PDFs
uv run --locked python models.py    # regenerate schemas/
```
