# A text that moves on a Processor upgrade (#569)

Option A's undecided case ([CONTENT-PIPELINE.md](CONTENT-PIPELINE.md)): the
fingerprint moved, the bound spec did not, and the Processor version did.

Until #569 the extractor was always blamed: 13 of 107 moves in 20 days were
re-baselined silently, some of them probably real changes. Now the **previous
check's bytes** go through the new Processor (`src/workers/extractor_upgrade.py`):

| Verdict | Found | Outcome |
|---|---|---|
| `same_bytes` | The raw bytes are the previous check's; nothing is sent | silent |
| `extractor_only` | The previous bytes now give the new text | silent |
| `page_changed` | They still give the previous text | notify |
| `both_changed` | They give neither text, or none | notify |
| `no_previous_run` | No stored run of the previous text | notify |
| `previous_blob_expired` | Its `blob_expires_at` has passed (NULL is tried) | notify |
| `comparison_failed` | Any terminal failure, no answer in time, or one from another Processor version | notify |

- **Silent** is the old re-baseline: the revision is written and announced,
  nobody is notified, `last_changed_at` stays, `check.rebaselined` is audited.
  **Notify** is an ordinary change with no label. The verdict is in the journal
  line and in the check's audit (`upgrade_verdict`) either way.
- **The previous check** is the item's newest `SUCCEEDED` one with the previous
  text, not the one that recorded the revision: bytes can change under a text.
- **The comparison** is one `process_commands` row filed under the waiting
  check, `compares_command_id` naming the command it decides: the previous
  input and media type, the current spec. It chains no spec, re-fetches nothing
  and never fails a check.
- **The check stays `PROCESSING`** and nothing is written until it is answered,
  so a check superseded meanwhile loses no change.
- **Unanswered** `WATCHER_PROCESS_COMMAND_TIMEOUT_SECONDS` after it was issued,
  published or not, it expires at the next reaper pass and the check closes,
  notified. Not held or re-issued: the check already has its text.

**What it still gets wrong**, towards an extra notice: an item checked weekly or
less often has no previous bytes left (Replicator keeps blobs 7 days today), so
every move on an upgrade notifies. `both_changed` can't say how much of the
difference is the page's, and `change_detected` doesn't say an upgrade was
involved.

**What stays silent:** `extractor_only` proves the new Processor reads the same
text from both checks' bytes, not that the page is untouched. An edit only the
old version would have seen notifies nobody.

Journal, after an upgrade:
`journalctl -u watcher -o cat | grep -E 'under a new extractor|re-baselined'`.
